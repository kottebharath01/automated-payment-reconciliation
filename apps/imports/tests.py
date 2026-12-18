"""Automated tests for ImportBatch, shared CSV/financial validators, and batch APIs."""

import hashlib
import io
import threading
import time
import tracemalloc
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DataError, DatabaseError, IntegrityError, OperationalError, connection, connections, router, transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import path, reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase
from rest_framework.views import APIView

from apps.imports.admin import ImportBatchAdmin, ImportJobAdmin, ImportStagedFileAdmin
from apps.imports.models import (
    ImmutableJobConfigurationError,
    ImportBatch,
    ImportJob,
    ImportStagedFile,
)
from apps.imports.recovery_services import (
    ImportBatchRecoveryConflictError,
    _is_lock_not_available,
    recover_stale_processing_batch,
)
from apps.imports.serializers import (
    BankSettlementCsvUploadSerializer,
    BusinessTransactionCsvUploadSerializer,
    GatewayTransactionCsvUploadSerializer,
)
from apps.imports.services import (
    build_batch_result_summary,
    complete_import_batch,
    fail_import_batch,
    start_import_batch,
)
from apps.imports.validators import (
    CsvValidationError,
    iter_csv_structure,
    parse_csv_structure,
    validate_aware_datetime,
    validate_csv_upload,
    validate_csv_upload_stream,
    validate_currency,
    validate_decimal_amount,
    validate_payment_status,
    validate_settlement_date,
)
from apps.payments import settlement_services, transaction_import_services
from apps.payments.business_import_services import import_business_transactions_csv
from apps.payments.gateway_import_services import import_gateway_transactions_csv
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.payments.settlement_services import (
    BankRowValidationError,
    _fetch_existing_settlement_item_pairs,
    _process_settlement_row,
    import_bank_settlements_csv,
)
from apps.users.models import AuditLog, User
from apps.users.permissions import IsAdminOrFinanceRole


class _TestDuplicateUploadView(APIView):
    """Test-only endpoint exercising DRF's HTTP 409 exception handling."""

    permission_classes = [IsAdminOrFinanceRole]

    def post(self, request: Request) -> Response:
        batch = start_import_batch(
            user=request.user,
            source_type=request.data["source_type"],
            file_name=request.data["file_name"],
            file_hash=request.data["file_hash"],
        )
        return Response({"batch_id": batch.id}, status=status.HTTP_201_CREATED)


urlpatterns = [
    path("test-duplicate-upload/", _TestDuplicateUploadView.as_view(), name="test-dup-upload"),
]


class ImportBatchModelAndConstraintTests(TestCase):
    """Verify ImportBatch constraints, PROTECT rule, eligibility, and Admin permissions."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="batch_uploader",
            email="batch_uploader@example.com",
            password="StrongPassword#2026",
        )
        self.sample_hash = hashlib.sha256(b"sample-csv-bytes").hexdigest()

    def test_protect_prevents_deleting_user_with_import_batches(self) -> None:
        """Deleting a User who owns an ImportBatch raises ProtectedError."""
        ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="business.csv",
            file_hash=self.sample_hash,
        )
        with self.assertRaises(ProtectedError):
            self.user.delete()

    def test_conditional_unique_constraint_allows_failed_retry_and_other_sources(self) -> None:
        """DB blocks PROCESSING/COMPLETED duplicates, allows FAILED retries and other sources."""
        failed_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="retry.csv",
            file_hash=self.sample_hash,
            import_status=ImportBatch.ImportStatus.FAILED,
        )
        self.assertIsNotNone(failed_batch.id)

        # Retry after FAILED succeeds
        active_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="retry.csv",
            file_hash=self.sample_hash,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        self.assertIsNotNone(active_batch.id)

        # Second PROCESSING or COMPLETED for same source_type + file_hash fails at DB level
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportBatch.objects.create(
                    uploaded_by=self.user,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="retry.csv",
                    file_hash=self.sample_hash,
                    import_status=ImportBatch.ImportStatus.COMPLETED,
                )

        # Same file_hash for a different source_type is allowed
        gateway_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="retry.csv",
            file_hash=self.sample_hash,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.assertIsNotNone(gateway_batch.id)

    def test_check_constraints_reject_invalid_status_source_and_counts(self) -> None:
        """Database CheckConstraints reject invalid enums or mismatched record totals."""
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportBatch.objects.create(
                    uploaded_by=self.user,
                    source_type="INVALID_SRC",
                    file_name="bad.csv",
                    file_hash=self.sample_hash,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportBatch.objects.create(
                    uploaded_by=self.user,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="bad_status.csv",
                    file_hash=self.sample_hash,
                    import_status="UNKNOWN",
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportBatch.objects.create(
                    uploaded_by=self.user,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="bad_counts.csv",
                    file_hash=self.sample_hash,
                    total_records=5,
                    successful_records=4,
                    failed_records=2,
                )

    def test_reconciliation_eligibility_all_combinations(self) -> None:
        """Verify eligibility across COMPLETED, partial, zero-success, PROCESSING, FAILED."""
        completed_clean = ImportBatch(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="clean.csv",
            file_hash="a" * 64,
            total_records=10,
            successful_records=10,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.assertTrue(completed_clean.is_eligible_for_reconciliation)

        completed_partial = ImportBatch(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="partial.csv",
            file_hash="b" * 64,
            total_records=10,
            successful_records=7,
            failed_records=3,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.assertTrue(completed_partial.is_eligible_for_reconciliation)

        completed_zero = ImportBatch(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="zero.csv",
            file_hash="c" * 64,
            total_records=5,
            successful_records=0,
            failed_records=5,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.assertFalse(completed_zero.is_eligible_for_reconciliation)

        processing = ImportBatch(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="proc.csv",
            file_hash="d" * 64,
            total_records=5,
            successful_records=5,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        self.assertFalse(processing.is_eligible_for_reconciliation)

        failed = ImportBatch(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="fail.csv",
            file_hash="e" * 64,
            total_records=0,
            successful_records=0,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.FAILED,
        )
        self.assertFalse(failed.is_eligible_for_reconciliation)

    def test_import_batch_admin_is_strictly_read_only(self) -> None:
        """Authorized staff can view ImportBatch; unauthorized cannot; writes disabled."""
        admin = User.objects.create_superuser(
            username="batch_admin",
            email="batch_admin@example.com",
            password="AdminStrongPassword#2026",
        )
        viewer = User.objects.create_user(
            username="batch_viewer",
            email="batch_viewer@example.com",
            password="StaffStrongPassword#2026",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        viewer.user_permissions.add(Permission.objects.get(codename="view_importbatch"))
        unauth_staff = User.objects.create_user(
            username="batch_no_perm",
            email="batch_no_perm@example.com",
            password="StaffStrongPassword#2026",
            role=User.Role.ADMIN,
            is_staff=True,
        )

        model_admin = ImportBatchAdmin(ImportBatch, AdminSite())
        factory = RequestFactory()

        for allowed in (admin, viewer):
            req = factory.get("/admin/imports/importbatch/")
            req.user = allowed
            self.assertTrue(model_admin.has_view_permission(req))
            self.assertFalse(model_admin.has_add_permission(req))
            self.assertFalse(model_admin.has_change_permission(req))
            self.assertFalse(model_admin.has_delete_permission(req))

        req_denied = factory.get("/admin/imports/importbatch/")
        req_denied.user = unauth_staff
        self.assertFalse(model_admin.has_view_permission(req_denied))


class CsvValidatorsTests(TestCase):
    """Verify upload, header/row structure, Decimal, currency, status, and date validators."""

    def test_validate_csv_upload_accepts_utf8_and_utf8_bom_and_sanitizes_name(self) -> None:
        """Accepts valid UTF-8 and BOM-prefixed CSVs and returns SHA-256 hash."""
        bom_content = "\ufeffcol_a,col_b\n1,2\n".encode("utf-8")
        uploaded = SimpleUploadedFile("../../nested/test_data.csv", bom_content, content_type="text/csv")

        file_name, file_hash, decoded = validate_csv_upload(uploaded)
        self.assertEqual(file_name, "test_data.csv")
        self.assertEqual(file_hash, hashlib.sha256(bom_content).hexdigest())
        self.assertTrue(decoded.startswith("col_a,col_b"))

    def test_validate_csv_upload_rejects_invalid_files(self) -> None:
        """Rejects missing file, bad extension, empty, >10MB, binary spoof, and bad UTF-8."""
        with self.assertRaises(CsvValidationError):
            validate_csv_upload(None)

        with self.assertRaises(CsvValidationError):
            validate_csv_upload(SimpleUploadedFile("data.xlsx", b"a,b\n1,2\n"))

        with self.assertRaises(CsvValidationError):
            validate_csv_upload(SimpleUploadedFile("empty.csv", b""))

        with self.assertRaises(CsvValidationError):
            validate_csv_upload(SimpleUploadedFile("spaces.csv", b"   \n  "))

        with self.assertRaises(CsvValidationError):
            validate_csv_upload(SimpleUploadedFile("binary.csv", b"a,b\x00c,d\n"))

        with self.assertRaises(CsvValidationError):
            validate_csv_upload(SimpleUploadedFile("bad_utf8.csv", b"\xff\xfe\xfd"))

        oversized = SimpleUploadedFile(
            "huge.csv",
            b"a" * (settings.MAX_CSV_UPLOAD_SIZE_BYTES + 1),
        )
        with self.assertRaises(CsvValidationError):
            validate_csv_upload(oversized)

        # File-like stream without .size attribute exceeding 10 MB is rejected in chunks
        stream_without_size = io.BytesIO(b"a" * (settings.MAX_CSV_UPLOAD_SIZE_BYTES + 100))
        stream_without_size.name = "no_size_huge.csv"
        with self.assertRaises(CsvValidationError):
            validate_csv_upload(stream_without_size)

        empty_stream = io.BytesIO(b"")
        empty_stream.name = "empty_stream.csv"
        with self.assertRaises(CsvValidationError):
            validate_csv_upload(empty_stream)

    def test_parse_csv_structure_header_and_row_cases(self) -> None:
        """Validates missing, extra, duplicate, blank headers, header-only, and empty rows."""
        required = ("order_id", "amount", "currency")

        # Valid rows including an empty middle row and mismatched column count row
        csv_text = "order_id,amount,currency\nORD1,100.00,INR\n,,\nORD2,200.00\n"
        rows = parse_csv_structure(csv_text, required)
        self.assertEqual(rows[0], (2, {"order_id": "ORD1", "amount": "100.00", "currency": "INR"}))
        self.assertEqual(rows[1], (3, None))
        self.assertIn("__row_error__", rows[2][1])

        # Header-only CSV rejected cleanly
        with self.assertRaisesMessage(CsvValidationError, "zero data rows"):
            parse_csv_structure("order_id,amount,currency\n", required)

        # Missing required header
        with self.assertRaisesMessage(CsvValidationError, "Missing required CSV headers"):
            parse_csv_structure("order_id,amount\nORD1,100\n", required)

        # Extra unexpected header
        with self.assertRaisesMessage(CsvValidationError, "Unexpected extra CSV headers"):
            parse_csv_structure("order_id,amount,currency,extra\n1,2,INR,x\n", required)

        # Duplicate header
        with self.assertRaisesMessage(CsvValidationError, "Duplicate CSV headers"):
            parse_csv_structure("order_id,amount,amount\n1,2,3\n", required)

        # Blank header name
        with self.assertRaisesMessage(CsvValidationError, "blank column names"):
            parse_csv_structure("order_id,,currency\n1,2,INR\n", required)

    def test_validate_csv_upload_stream_accepts_utf8_and_utf8_bom_and_rewinds_without_closing(self) -> None:
        """Accepts UTF-8 and BOM streams, computes SHA-256, rewinds, and leaves stream open."""
        for label, raw_bytes in (
            ("utf8", "col_a,col_b\n1,café\n".encode("utf-8")),
            ("bom", "\ufeffcol_a,col_b\n1,café\n".encode("utf-8")),
        ):
            with self.subTest(encoding=label):
                uploaded = SimpleUploadedFile(
                    "../../nested/stream_data.csv",
                    raw_bytes,
                    content_type="text/csv",
                )
                file_name, file_hash, binary_stream = validate_csv_upload_stream(uploaded)

                self.assertEqual(file_name, "stream_data.csv")
                self.assertEqual(file_hash, hashlib.sha256(raw_bytes).hexdigest())
                self.assertIs(binary_stream, uploaded)
                self.assertFalse(uploaded.closed)
                self.assertEqual(binary_stream.tell(), 0)

                wrapper = io.TextIOWrapper(binary_stream, encoding="utf-8-sig", newline="")
                try:
                    rows = list(iter_csv_structure(wrapper, ("col_a", "col_b")))
                finally:
                    wrapper.detach()

                self.assertEqual(rows, [(2, {"col_a": "1", "col_b": "café"})])
                self.assertFalse(uploaded.closed)

    def test_validate_csv_upload_stream_incremental_utf8_chunk_boundaries_and_eof(self) -> None:
        """Handles multibyte UTF-8 & BOM across chunk boundaries and rejects truncated EOF UTF-8."""
        bom_and_multibyte = "\ufeffcol_a,col_b\n₹100,🚀\n".encode("utf-8")
        uploaded = SimpleUploadedFile("multibyte.csv", bom_and_multibyte, content_type="text/csv")

        with patch("apps.imports.validators.CSV_READ_CHUNK_SIZE", 2):
            file_name, file_hash, binary_stream = validate_csv_upload_stream(uploaded)

        self.assertEqual(file_name, "multibyte.csv")
        self.assertEqual(file_hash, hashlib.sha256(bom_and_multibyte).hexdigest())
        self.assertEqual(binary_stream.tell(), 0)

        wrapper = io.TextIOWrapper(binary_stream, encoding="utf-8-sig", newline="")
        try:
            rows = list(iter_csv_structure(wrapper, ("col_a", "col_b")))
        finally:
            wrapper.detach()
        self.assertEqual(rows, [(2, {"col_a": "₹100", "col_b": "🚀"})])

        # Truncated 3-byte UTF-8 character right at EOF must fail incremental final decoding.
        truncated_eof = "col_a,col_b\n1,".encode("utf-8") + "₹".encode("utf-8")[:2]
        bad_uploaded = SimpleUploadedFile("truncated.csv", truncated_eof, content_type="text/csv")
        with patch("apps.imports.validators.CSV_READ_CHUNK_SIZE", 4):
            with self.assertRaisesMessage(CsvValidationError, "valid UTF-8"):
                validate_csv_upload_stream(bad_uploaded)

    def test_validate_csv_upload_stream_rejects_later_nul_over_10mb_and_whitespace(self) -> None:
        """Rejects NUL bytes in later chunks, >10 MB uploads without .size, and whitespace-only inputs."""
        nul_later = b"col_a,col_b\n1,2\n" + b"3,4\n" + b"bad\x00row\n"
        uploaded_nul = SimpleUploadedFile("nul_later.csv", nul_later, content_type="text/csv")
        with patch("apps.imports.validators.CSV_READ_CHUNK_SIZE", 8):
            with self.assertRaisesMessage(CsvValidationError, "binary data is not allowed"):
                validate_csv_upload_stream(uploaded_nul)
        self.assertFalse(uploaded_nul.closed)

        # Unsized stream exceeding configured 10 MB limit (simulated cleanly via setting override).
        class UnsizedSeekableStream(io.BytesIO):
            name = "huge.csv"

        oversized_stream = UnsizedSeekableStream(b"col_a,col_b\n" + b"1,2\n" * 40)
        with override_settings(MAX_CSV_UPLOAD_SIZE_BYTES=100):
            with patch("apps.imports.validators.CSV_READ_CHUNK_SIZE", 32):
                with self.assertRaisesMessage(CsvValidationError, "exceeds the 10 MB size limit"):
                    validate_csv_upload_stream(oversized_stream)
        self.assertFalse(oversized_stream.closed)

        for label, payload in (
            ("empty", b""),
            ("whitespace_only", b"   \r\n\t   \n"),
            ("bom_whitespace_only", "\ufeff  \t\r\n ".encode("utf-8")),
        ):
            with self.subTest(case=label):
                ws_file = SimpleUploadedFile("blank.csv", payload, content_type="text/csv")
                with self.assertRaisesMessage(CsvValidationError, "empty"):
                    validate_csv_upload_stream(ws_file)
                self.assertFalse(ws_file.closed)

    def test_validate_csv_upload_stream_spools_unseekable_streams_and_rolls_over_past_2mb(self) -> None:
        """Spools unseekable streams up to 2 MB in memory and rolls over to disk cleanly without closing source."""

        class UnseekableBinaryStream:
            def __init__(self, payload: bytes, name: str = "stream.csv") -> None:
                self._buf = io.BytesIO(payload)
                self.name = name
                self.closed = False

            def seekable(self) -> bool:
                return False

            def seek(self, *_args, **_kwargs):
                raise io.UnsupportedOperation("Stream is not seekable.")

            def read(self, size: int = -1) -> bytes:
                return self._buf.read(size)

            def close(self) -> None:
                self.closed = True

        small_payload = "col_a,col_b\n1,alpha\n2,beta\n".encode("utf-8")
        source_small = UnseekableBinaryStream(small_payload)
        file_name, file_hash, spooled = validate_csv_upload_stream(source_small)
        try:
            self.assertEqual(file_name, "stream.csv")
            self.assertEqual(file_hash, hashlib.sha256(small_payload).hexdigest())
            self.assertFalse(source_small.closed)
            self.assertIsNot(spooled, source_small)
            self.assertEqual(spooled.tell(), 0)
            self.assertFalse(getattr(spooled, "_rolled", False))

            wrapper = io.TextIOWrapper(spooled, encoding="utf-8-sig", newline="")
            try:
                rows = list(iter_csv_structure(wrapper, ("col_a", "col_b")))
            finally:
                wrapper.detach()
            self.assertEqual(
                rows,
                [
                    (2, {"col_a": "1", "col_b": "alpha"}),
                    (3, {"col_a": "2", "col_b": "beta"}),
                ],
            )
            self.assertFalse(source_small.closed)
        finally:
            spooled.close()

        # > 2 MB unseekable stream exercises SpooledTemporaryFile disk rollover.
        row_chunk = b"1,val\n" * 400000  # 2.4 MB
        large_payload = b"col_a,col_b\n" + row_chunk
        source_large = UnseekableBinaryStream(large_payload, name="large_unseekable.csv")
        _, large_hash, large_spooled = validate_csv_upload_stream(source_large)
        try:
            self.assertEqual(large_hash, hashlib.sha256(large_payload).hexdigest())
            self.assertFalse(source_large.closed)
            self.assertTrue(getattr(large_spooled, "_rolled", False))
            self.assertEqual(large_spooled.tell(), 0)
        finally:
            large_spooled.close()

        # Invalid unseekable stream cleans up without closing the caller's stream.
        bad_source = UnseekableBinaryStream(b"col_a,col_b\n1,\xff\n", name="bad_unseekable.csv")
        with self.assertRaisesMessage(CsvValidationError, "valid UTF-8"):
            validate_csv_upload_stream(bad_source)
        self.assertFalse(bad_source.closed)

    def test_iter_csv_structure_lazy_yielding_edge_cases_and_open_stream(self) -> None:
        """Yields rows lazily, handles blank/malformed/multiline/CRLF/LF rows, and keeps stream open."""
        required = ("order_id", "amount", "currency")
        csv_text = (
            "order_id,amount,currency\r\n"
            "ORD-1,100.00,INR\r\n"
            "   ,  ,\n"
            "ORD-2,200.00\r\n"
            'ORD-3,"300.00","USD"\n'
            '"ORD-4\nLINE2","400.00","EUR"\r\n'
            '"ORD-5\r\nLINE2",500.00,GBP\n'
        )
        stream = io.StringIO(csv_text, newline="")
        rows_iter = iter_csv_structure(stream, required)

        # Headers + first data row are validated eagerly, remaining rows stay unread lazily.
        position_before_iteration = stream.tell()
        self.assertLess(position_before_iteration, len(csv_text))
        self.assertFalse(stream.closed)

        first_row = next(rows_iter)
        self.assertEqual(first_row, (2, {"order_id": "ORD-1", "amount": "100.00", "currency": "INR"}))
        self.assertLess(stream.tell(), len(csv_text))

        remaining_rows = list(rows_iter)
        self.assertFalse(stream.closed)
        self.assertEqual(
            remaining_rows,
            [
                (3, None),
                (4, {"__row_error__": "Expected 3 columns, found 2."}),
                (5, {"order_id": "ORD-3", "amount": "300.00", "currency": "USD"}),
                (6, {"order_id": "ORD-4\nLINE2", "amount": "400.00", "currency": "EUR"}),
                (7, {"order_id": "ORD-5\r\nLINE2", "amount": "500.00", "currency": "GBP"}),
            ],
        )

        # Header-only rejects immediately when iter_csv_structure is called while keeping stream open.
        header_only_stream = io.StringIO("order_id,amount,currency\r\n", newline="")
        with self.assertRaisesMessage(
            CsvValidationError,
            "CSV file contains headers only and has zero data rows.",
        ):
            iter_csv_structure(header_only_stream, required)
        self.assertFalse(header_only_stream.closed)

        # Empty stream rejects while keeping stream open.
        empty_stream = io.StringIO("", newline="")
        with self.assertRaisesMessage(CsvValidationError, "Uploaded CSV file is empty."):
            iter_csv_structure(empty_stream, required)
        self.assertFalse(empty_stream.closed)

        # Duplicate / missing / extra / blank headers match parse_csv_structure errors.
        for bad_csv, expected_msg in (
            ("order_id,amount\n1,2\n", "Missing required CSV headers"),
            ("order_id,amount,currency,extra\n1,2,INR,x\n", "Unexpected extra CSV headers"),
            ("order_id,amount,amount\n1,2,3\n", "Duplicate CSV headers"),
            ("order_id,,currency\n1,2,INR\n", "blank column names"),
        ):
            with self.subTest(expected=expected_msg):
                bad_stream = io.StringIO(bad_csv, newline="")
                with self.assertRaisesMessage(CsvValidationError, expected_msg):
                    iter_csv_structure(bad_stream, required)
                self.assertFalse(bad_stream.closed)

    def test_validate_decimal_amount_rules(self) -> None:
        """Accepts <=2 meaningful decimals; rejects >2 decimals, NaN, Infinity, invalid signs."""
        self.assertEqual(validate_decimal_amount("10", field_name="amount"), Decimal("10.00"))
        self.assertEqual(validate_decimal_amount("10.5", field_name="amount"), Decimal("10.50"))
        self.assertEqual(validate_decimal_amount("10.50", field_name="amount"), Decimal("10.50"))
        self.assertEqual(validate_decimal_amount("10.500", field_name="amount"), Decimal("10.50"))

        # Fee / refund allow zero
        self.assertEqual(
            validate_decimal_amount("0", field_name="fee_amount", allow_zero=True),
            Decimal("0.00"),
        )
        # Adjustment allows negative, zero, positive
        self.assertEqual(
            validate_decimal_amount("-25.5", field_name="adjustment_amount", allow_zero=True, allow_negative=True),
            Decimal("-25.50"),
        )

        # Boundary max matching DecimalField(max_digits=12, decimal_places=2)
        self.assertEqual(
            validate_decimal_amount("9999999999.99", field_name="amount"),
            Decimal("9999999999.99"),
        )
        self.assertEqual(
            validate_decimal_amount(
                "-9999999999.99",
                field_name="adjustment_amount",
                allow_zero=True,
                allow_negative=True,
            ),
            Decimal("-9999999999.99"),
        )

        for bad_val in (
            "",
            "abc",
            "NaN",
            "Infinity",
            "-Infinity",
            "10.555",
            "0",
            "-1.00",
            "10000000000.00",
            "1e50",
            "9" * 35,
        ):
            with self.assertRaises(CsvValidationError):
                validate_decimal_amount(bad_val, field_name="amount")

        with self.assertRaises(CsvValidationError):
            validate_decimal_amount(
                "-10000000000.00",
                field_name="adjustment_amount",
                allow_zero=True,
                allow_negative=True,
            )

        with self.assertRaises(CsvValidationError):
            validate_decimal_amount("-0.01", field_name="fee_amount", allow_zero=True)

    def test_validate_currency_status_and_dates(self) -> None:
        """Enforces INR/USD currency, valid statuses, aware datetimes, and YYYY-MM-DD dates."""
        self.assertEqual(validate_currency("INR"), "INR")
        self.assertEqual(validate_currency("USD"), "USD")
        for bad_cur in ("", "EUR", "GBP", "inr", "usd"):
            with self.assertRaises(CsvValidationError):
                validate_currency(bad_cur)

        for st in ("SUCCESS", "FAILED", "PENDING"):
            self.assertEqual(validate_payment_status(st), st)
        for bad_st in ("", "CANCELLED", "success"):
            with self.assertRaises(CsvValidationError):
                validate_payment_status(bad_st)

        dt = validate_aware_datetime("2026-11-27T10:30:00+05:30")
        self.assertIsNotNone(dt.tzinfo)
        dt_utc = validate_aware_datetime("2026-11-27T10:30:00Z")
        self.assertEqual(dt_utc.tzinfo, timezone.utc)

        for bad_dt in ("", "2026-11-27T10:30:00", "not-a-date"):
            with self.assertRaises(CsvValidationError):
                validate_aware_datetime(bad_dt)

        self.assertEqual(validate_settlement_date("2026-11-28"), date(2026, 11, 28))
        for bad_date in ("", "2026-11-28T10:00:00", "2026-02-30", "28-11-2026"):
            with self.assertRaises(CsvValidationError):
                validate_settlement_date(bad_date)


@override_settings(ROOT_URLCONF="apps.imports.tests")
class DuplicateUploadConflictAPITests(APITestCase):
    """Verify HTTP 409 Conflict across all 4 duplicate-file cases and race recovery."""

    def setUp(self) -> None:
        self.finance_user = User.objects.create_user(
            username="dup_fin",
            email="dup_fin@example.com",
            password="StrongPassword#2026",
        )
        self.token = Token.objects.create(user=self.finance_user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        self.file_hash = hashlib.sha256(b"unique-payload").hexdigest()

    def test_duplicate_processing_returns_409_and_audit_log(self) -> None:
        """Case a: Same source_type + existing PROCESSING batch returns HTTP 409."""
        ImportBatch.objects.create(
            uploaded_by=self.finance_user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="dup.csv",
            file_hash=self.file_hash,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        resp = self.client.post(
            reverse("test-dup-upload"),
            {
                "source_type": "BUSINESS",
                "file_name": "dup.csv",
                "file_hash": self.file_hash,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(ImportBatch.objects.count(), 1)
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_DUPLICATE_REJECTED").exists())

    def test_duplicate_completed_returns_409_and_audit_log(self) -> None:
        """Case b: Same source_type + existing COMPLETED batch returns HTTP 409."""
        ImportBatch.objects.create(
            uploaded_by=self.finance_user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="done.csv",
            file_hash=self.file_hash,
            total_records=3,
            successful_records=3,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        resp = self.client.post(
            reverse("test-dup-upload"),
            {
                "source_type": "BUSINESS",
                "file_name": "done.csv",
                "file_hash": self.file_hash,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(ImportBatch.objects.count(), 1)
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_DUPLICATE_REJECTED").exists())

    def test_retry_after_failed_returns_201_and_preserves_failed_history(self) -> None:
        """Case c: Same source_type + existing FAILED batch allows retry (201)."""
        failed_batch = ImportBatch.objects.create(
            uploaded_by=self.finance_user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="failed.csv",
            file_hash=self.file_hash,
            import_status=ImportBatch.ImportStatus.FAILED,
        )
        resp = self.client.post(
            reverse("test-dup-upload"),
            {
                "source_type": "BUSINESS",
                "file_name": "failed.csv",
                "file_hash": self.file_hash,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ImportBatch.objects.count(), 2)
        self.assertTrue(ImportBatch.objects.filter(id=failed_batch.id, import_status="FAILED").exists())

    def test_different_source_same_hash_returns_201(self) -> None:
        """Case d: Different source_type + same file_hash is allowed (201)."""
        ImportBatch.objects.create(
            uploaded_by=self.finance_user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="shared.csv",
            file_hash=self.file_hash,
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        resp = self.client.post(
            reverse("test-dup-upload"),
            {
                "source_type": "GATEWAY",
                "file_name": "shared.csv",
                "file_hash": self.file_hash,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ImportBatch.objects.filter(source_type="GATEWAY").count(), 1)

    def test_concurrent_integrity_error_handled_outside_atomic_returns_409(self) -> None:
        """Simulated concurrent race hitting DB IntegrityError returns 409 and logs audit."""
        ImportBatch.objects.create(
            uploaded_by=self.finance_user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="race.csv",
            file_hash=self.file_hash,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        with patch("apps.imports.services.ImportBatch.objects.filter") as mock_filter:
            mock_filter.return_value.exists.return_value = False
            resp = self.client.post(
                reverse("test-dup-upload"),
                {
                    "source_type": "BUSINESS",
                    "file_name": "race.csv",
                    "file_hash": self.file_hash,
                },
                format="json",
            )
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_DUPLICATE_REJECTED").exists())

    def test_start_import_batch_audit_failure_leaves_no_orphan_processing_batch(self) -> None:
        """Failure persisting IMPORT_STARTED AuditLog rolls back PROCESSING batch atomically."""
        with patch("apps.imports.services.record_audit_log", side_effect=RuntimeError("audit boom")):
            with self.assertRaises(RuntimeError):
                start_import_batch(
                    user=self.finance_user,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="audit_fail.csv",
                    file_hash=self.file_hash,
                )

        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="IMPORT_STARTED").count(), 0)

        # Unrelated IntegrityError inside start_import_batch also rolls back batch and propagates
        with patch(
            "apps.imports.services.record_audit_log",
            side_effect=IntegrityError("unrelated audit FK failure"),
        ):
            with self.assertRaises(IntegrityError):
                start_import_batch(
                    user=self.finance_user,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="audit_fk_fail.csv",
                    file_hash=self.file_hash,
                )

        self.assertEqual(ImportBatch.objects.count(), 0)


class ImportBatchAPITests(APITestCase):
    """Verify shared batch listing, filtering, details, results, and permissions."""

    def setUp(self) -> None:
        self.admin_user = User.objects.create_superuser(
            username="imp_admin",
            email="imp_admin@example.com",
            password="AdminStrongPassword#2026",
        )
        self.finance_a = User.objects.create_user(
            username="fin_a",
            email="fin_a@example.com",
            password="FinanceStrongPassword#2026",
        )
        self.finance_b = User.objects.create_user(
            username="fin_b",
            email="fin_b@example.com",
            password="FinanceStrongPassword#2026",
        )
        self.admin_token = Token.objects.create(user=self.admin_user)
        self.fin_a_token = Token.objects.create(user=self.finance_a)
        self.fin_b_token = Token.objects.create(user=self.finance_b)

        self.batch_clean = start_import_batch(
            user=self.finance_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="biz_clean.csv",
            file_hash="1" * 64,
        )
        complete_import_batch(
            batch=self.batch_clean,
            total_records=10,
            successful_records=10,
            failed_records=0,
            user=self.finance_a,
        )

        self.batch_partial = start_import_batch(
            user=self.admin_user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_partial.csv",
            file_hash="2" * 64,
        )
        complete_import_batch(
            batch=self.batch_partial,
            total_records=10,
            successful_records=8,
            failed_records=2,
            user=self.admin_user,
        )

        self.batch_failed = start_import_batch(
            user=self.finance_a,
            source_type=ImportBatch.SourceType.BANK,
            file_name="bank_failed.csv",
            file_hash="3" * 64,
        )
        fail_import_batch(
            batch=self.batch_failed,
            reason="Missing required headers",
            user=self.finance_a,
            total_records=0,
            failed_records=0,
        )

    def test_unauthenticated_and_inactive_users_rejected_with_401(self) -> None:
        """Unauthenticated and inactive users receive 401 on batch endpoints."""
        unauth = self.client.get(reverse("import-batch-list"))
        self.assertEqual(unauth.status_code, status.HTTP_401_UNAUTHORIZED)

        self.finance_b.is_active = False
        self.finance_b.save(update_fields=["is_active"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_b_token.key}")
        inactive = self.client.get(reverse("import-batch-list"))
        self.assertEqual(inactive.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_shared_batches_visible_across_finance_and_admin_without_n_plus_1(self) -> None:
        """Finance B can view batches uploaded by Finance A and Admin in constant queries."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_b_token.key}")
        with self.assertNumQueries(3):  # 1 token auth + 1 COUNT(*) + 1 SELECT JOIN users
            resp = self.client.get(reverse("import-batch-list"))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["count"], 3)
        uploaders = {item["uploaded_by"]["username"] for item in resp.data["results"]}
        self.assertEqual(uploaders, {"fin_a", "imp_admin"})

        # Filter by source_type and import_status (including case-insensitive normalization)
        filtered = self.client.get(
            reverse("import-batch-list"),
            {"source_type": "gateway", "import_status": "completed"},
        )
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(filtered.data["count"], 1)
        self.assertEqual(filtered.data["results"][0]["id"], self.batch_partial.id)

        # Invalid enum values, blank filters, and unsupported query parameters -> 400
        for bad_query in (
            {"source_type": "INVALID"},
            {"source_type": ""},
            {"import_status": "DONE"},
            {"import_status": "   "},
            {"file_name": "gw_partial.csv"},
            {"unknown": "1"},
        ):
            bad_resp = self.client.get(reverse("import-batch-list"), bad_query)
            self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST, bad_query)

    def test_batch_detail_and_results_summary_all_states(self) -> None:
        """Detail and results endpoints report accurate counts, warnings, and eligibility."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")

        detail = self.client.get(reverse("import-batch-detail", args=[self.batch_partial.id]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertTrue(detail.data["is_eligible_for_reconciliation"])
        self.assertEqual(detail.data["uploaded_by"]["username"], "imp_admin")

        missing = self.client.get(reverse("import-batch-detail", args=[99999]))
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

        clean_res = self.client.get(reverse("import-batch-results", args=[self.batch_clean.id]))
        self.assertEqual(clean_res.status_code, status.HTTP_200_OK)
        self.assertTrue(clean_res.data["is_eligible_for_reconciliation"])
        self.assertIsNone(clean_res.data["warning"])

        partial_res = self.client.get(reverse("import-batch-results", args=[self.batch_partial.id]))
        self.assertEqual(partial_res.status_code, status.HTTP_200_OK)
        self.assertTrue(partial_res.data["is_eligible_for_reconciliation"])
        self.assertIn("2 record(s) failed", partial_res.data["warning"])

        failed_res = self.client.get(reverse("import-batch-results", args=[self.batch_failed.id]))
        self.assertEqual(failed_res.status_code, status.HTTP_200_OK)
        self.assertFalse(failed_res.data["is_eligible_for_reconciliation"])

        # Zero successful records summary check
        zero_batch = ImportBatch.objects.create(
            uploaded_by=self.finance_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="all_bad.csv",
            file_hash="4" * 64,
            total_records=3,
            successful_records=0,
            failed_records=3,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        zero_res = self.client.get(reverse("import-batch-results", args=[zero_batch.id]))
        self.assertEqual(zero_res.status_code, status.HTTP_200_OK)
        self.assertFalse(zero_res.data["is_eligible_for_reconciliation"])
        self.assertIn("Zero data records were imported", zero_res.data["message"])

        proc_batch = ImportBatch.objects.create(
            uploaded_by=self.finance_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="in_prog.csv",
            file_hash="5" * 64,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        proc_summary = build_batch_result_summary(proc_batch)
        self.assertFalse(proc_summary["is_eligible_for_reconciliation"])
        self.assertIn("still processing", proc_summary["message"])


class BankSettlementCsvImportTests(APITestCase):
    """Verify Phase 5 Bank CSV ingestion, validation rules, partial imports, and rollback."""

    CSV_HEADER = (
        "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
        "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount"
    )

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="bank_admin",
            email="bank_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="bank_fin",
            email="bank_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.fin_token = Token.objects.create(user=self.finance)
        self.inactive_user = User.objects.create_user(
            username="bank_inactive",
            email="bank_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        self.inactive_token = Token.objects.create(user=self.inactive_user)
        self.upload_url = reverse("import-bank-settlements")
        self.aware_dt = datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)

        self.gw1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-BNK-1",
            order_id="ORD-BNK-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            created_by=self.finance,
        )
        self.gw2 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-BNK-2",
            order_id="ORD-BNK-2",
            amount=Decimal("200.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            created_by=self.finance,
        )

    def _upload_csv(
        self,
        csv_text: str,
        filename: str = "settlement.csv",
        token: Token | None = None,
        extra_data: dict | None = None,
    ):
        if token is not None:
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        uploaded = SimpleUploadedFile(filename, csv_text.encode("utf-8"), content_type="text/csv")
        payload: dict = {"file": uploaded}
        if extra_data:
            payload.update(extra_data)
        return self.client.post(self.upload_url, data=payload, format="multipart")

    def _upload_and_drain(
        self,
        csv_text: str,
        filename: str = "settlement.csv",
        token: Token | None = None,
    ):
        from apps.imports.worker_services import drain_queued_import_jobs

        enqueue_res = self._upload_csv(csv_text, filename=filename, token=token)
        if enqueue_res.status_code != status.HTTP_202_ACCEPTED:
            return enqueue_res
        drain_queued_import_jobs(worker_id="test-bank-worker")
        poll_res = self.client.get(enqueue_res.data["status_url"])
        self.assertEqual(poll_res.status_code, status.HTTP_200_OK, poll_res.data)
        hydrated = dict(poll_res.data)
        hydrated["errors"] = hydrated.get("error_summary", [])
        poll_res.data = hydrated
        return poll_res

    def test_valid_multi_item_cross_currency_and_discrepancies_allowed(self) -> None:
        """Accepts multi-item settlement, 10.500, negative adjustment/net, cross-currency, sum mismatch."""
        csv_body = "\n".join(
            [
                "\ufeff" + self.CSV_HEADER,
                # Positive settlement with 2 items, differing item_amount & SUM != gross, and USD txn inside INR batch!
                "STL-MULTI-1,2026-11-28,INR,500.500,10.50,20,5.00,475.00,GW-BNK-1,150.00",
                "STL-MULTI-1,2026-11-28,INR,500.50,10.5,20.00,5,475.00,GW-BNK-2,300.00",
                # Negative adjustment yielding negative net_amount
                "STL-NEG-1,2026-11-27,USD,100.00,5.00,80.00,-25.00,-10.00,GW-BNK-2,100.00",
            ]
        )
        res = self._upload_and_drain(csv_body, filename="valid_bom.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["settlements_created"], 2)
        self.assertEqual(res.data["successful_records"], 3)
        self.assertEqual(res.data["failed_records"], 0)
        self.assertTrue(res.data["is_eligible_for_reconciliation"])

        stl_multi = BankSettlement.objects.get(settlement_reference="STL-MULTI-1")
        self.assertEqual(stl_multi.gross_amount, Decimal("500.50"))
        self.assertEqual(stl_multi.items.count(), 2)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-NEG-1").net_amount, Decimal("-10.00"))
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 2)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_IMPORTED").count(), 1)

        # Duplicate COMPLETED file upload -> 409 Conflict
        dup_res = self._upload_csv(csv_body, filename="valid_bom.csv", token=self.fin_token)
        self.assertEqual(dup_res.status_code, status.HTTP_409_CONFLICT)

    def test_invalid_file_headers_empty_and_all_rows_failed_no_orphan_headers(self) -> None:
        """Bad file/headers or all-rows-failed leaves 0 orphan headers and allows retry after FAILED."""
        self.assertEqual(self.client.post(self.upload_url, {}).status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        self.assertEqual(self.client.post(self.upload_url, {}).status_code, status.HTTP_400_BAD_REQUEST)

        # Bad headers -> rejected before staging (400, zero batches created)
        bad_hdr_res = self._upload_csv("settlement_reference,currency\nSTL-1,INR\n", "bad_hdr.csv")
        self.assertEqual(bad_hdr_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ImportBatch.objects.count(), 0)

        # Header-only CSV -> rejected before staging (400, zero batches created)
        hdr_only = self._upload_csv(self.CSV_HEADER + "\n", "hdr_only.csv")
        self.assertEqual(hdr_only.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ImportBatch.objects.count(), 0)

        # All rows fail (unknown GW-FUTURE, 10.555, negative fee, bad formula, bad date, bad currency)
        all_fail_csv = "\n".join(
            [
                self.CSV_HEADER,
                "STL-RETRY,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-FUTURE,100.00",
                "STL-BAD1,2026-11-28,INR,10.555,0.00,0.00,0.00,10.555,GW-BNK-1,10.00",
                "STL-BAD2,2026-11-28,INR,100.00,-1.00,0.00,0.00,101.00,GW-BNK-1,100.00",
                "STL-BAD3,2026-11-28,INR,100.00,5.00,0.00,0.00,90.00,GW-BNK-1,100.00",
                "STL-BAD4,28-11-2026,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                "STL-BAD5,2026-11-28,EUR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
            ]
        )
        fail_res = self._upload_and_drain(all_fail_csv, "will_retry.csv")
        self.assertEqual(fail_res.data["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(fail_res.data["successful_records"], 0)
        self.assertEqual(fail_res.data["failed_records"], 6)
        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)

        # Retry exact same CSV after adding GW-FUTURE (Row 1 succeeds -> partial import COMPLETED!)
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FUTURE",
            order_id="ORD-FUTURE",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            created_by=self.finance,
        )
        retry_res = self._upload_and_drain(all_fail_csv, "will_retry.csv")
        self.assertEqual(retry_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(retry_res.data["successful_records"], 1)
        self.assertEqual(retry_res.data["failed_records"], 5)
        self.assertTrue(retry_res.data["is_eligible_for_reconciliation"])

    def test_partial_import_preserves_header_and_blocks_header_mismatch_or_overwrite(self) -> None:
        """Unknown item before/after valid sibling keeps valid header; mismatched/duplicate/20+ errors fail cleanly."""
        # First item unknown GW, second item valid -> header preserved + valid item kept!
        csv_partial = "\n".join(
            [
                self.CSV_HEADER,
                "STL-PART-1,2026-11-28,INR,300.00,5.00,0.00,0.00,295.00,GW-UNKNOWN,100.00",
                "STL-PART-1,2026-11-28,INR,300.00,5.00,0.00,0.00,295.00,GW-BNK-1,100.00",
                # Inconsistent header gross_amount for same STL-PART-1 -> row fails
                "STL-PART-1,2026-11-28,INR,999.00,5.00,0.00,0.00,994.00,GW-BNK-2,200.00",
                # Duplicate (STL-PART-1, GW-BNK-1) -> row fails
                "STL-PART-1,2026-11-28,INR,300.00,5.00,0.00,0.00,295.00,GW-BNK-1,100.00",
                # Empty row and bad column count row -> row fails cleanly
                ",,,,,,,,,",
                "STL-PART-1,2026-11-28,INR",
            ]
        )
        res = self._upload_and_drain(csv_partial, "partial.csv", token=self.fin_token)
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["successful_records"], 1)
        self.assertEqual(res.data["failed_records"], 5)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-PART-1").items.count(), 1)

        # Separate CSV attempting to overwrite existing STL-PART-1 -> fails row, keeps batch 1 history
        overwrite_csv = "\n".join(
            [
                self.CSV_HEADER,
                "STL-PART-1,2026-11-28,INR,300.00,5.00,0.00,0.00,295.00,GW-BNK-2,100.00",
            ]
        )
        ov_res = self._upload_and_drain(overwrite_csv, "overwrite.csv", token=self.fin_token)
        self.assertEqual(ov_res.data["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-PART-1").items.count(), 1)

        # Error list capped at settings.MAX_IMPORT_ERROR_DETAILS (20)
        many_rows = [self.CSV_HEADER, "STL-CAP,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00"]
        for idx in range(25):
            many_rows.append(
                f"STL-CAP,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-MISS-{idx},10.00"
            )
        cap_res = self._upload_and_drain("\n".join(many_rows), "cap_errors.csv", token=self.fin_token)
        self.assertEqual(cap_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(cap_res.data["failed_records"], 25)
        self.assertEqual(len(cap_res.data["errors"]), settings.MAX_IMPORT_ERROR_DETAILS)

    def test_unexpected_db_or_audit_failure_rolls_back_entire_batch_and_marks_failed(self) -> None:
        """Row 4 unexpected DatabaseError or AuditLog failure rolls back Rows 1-2 and marks FAILED."""
        from apps.payments.settlement_services import import_bank_settlements_csv

        csv_two_rows = "\n".join(
            [
                self.CSV_HEADER,
                "STL-RB-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                "STL-RB-2,2026-11-28,USD,200.00,0.00,0.00,0.00,200.00,GW-BNK-2,200.00",
            ]
        )

        # Simulate unexpected DatabaseError on Chunk 2 after Chunk 1 already committed its savepoint
        original_bulk_create = BankSettlementItem.objects.bulk_create
        call_counter = {"count": 0}

        def _fail_second_item_bulk_create(objs, *args, **kwargs):
            call_counter["count"] += 1
            if call_counter["count"] == 2:
                raise DatabaseError("simulated unexpected PostgreSQL crash on row 2")
            return original_bulk_create(objs, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 1),
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_second_item_bulk_create),
        ):
            with self.assertRaises(DatabaseError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("crash_midway.csv", csv_two_rows.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        failed_batch = ImportBatch.objects.get(file_name="crash_midway.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        # Retry exact same CSV after simulated crash resolves -> succeeds cleanly!
        retry_ok = self._upload_and_drain(csv_two_rows, "crash_midway.csv", token=self.fin_token)
        self.assertEqual(retry_ok.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(BankSettlement.objects.count(), 2)

        # Failure inside BANK_SETTLEMENT_IMPORTED AuditLog rolls back entire new batch
        csv_audit_fail = "\n".join(
            [
                self.CSV_HEADER,
                "STL-AUD-FAIL,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
            ]
        )
        orig_audit = AuditLog.objects.create

        def _fail_settlement_imported_audit(**kwargs):
            if kwargs.get("action") == "BANK_SETTLEMENT_IMPORTED":
                raise RuntimeError("simulated audit failure at batch end")
            return orig_audit(**kwargs)

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_settlement_imported_audit):
            with self.assertRaises(RuntimeError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("audit_end_fail.csv", csv_audit_fail.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(BankSettlement.objects.filter(settlement_reference="STL-AUD-FAIL").exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="audit_end_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_bank_csv_start_audit_failure_leaves_no_orphan_processing_batch(self) -> None:
        """IMPORT_STARTED AuditLog failure during Bank CSV upload leaves zero orphan PROCESSING batches."""
        from apps.payments.settlement_services import import_bank_settlements_csv

        csv_body = "\n".join(
            [
                self.CSV_HEADER,
                "STL-START-FAIL,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
            ]
        )
        orig_audit = AuditLog.objects.create

        def _fail_bank_start_audit(**kwargs):
            if kwargs.get("action") == "IMPORT_STARTED":
                raise RuntimeError("simulated start audit failure")
            return orig_audit(**kwargs)

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_bank_start_audit):
            with self.assertRaises(RuntimeError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bank_start_audit_fail.csv", csv_body.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(ImportBatch.objects.filter(file_name="bank_start_audit_fail.csv").exists())

    def test_upload_serializer_and_multipart_security_validation(self) -> None:
        """BankSettlementCsvUploadSerializer validates multipart requests before importer runs."""
        ok_file = SimpleUploadedFile("bank_ok.csv", b"a,b\n1,2\n", content_type="text/csv")
        empty_file = SimpleUploadedFile("bank_empty.csv", b"", content_type="text/csv")

        for bad_data, expected_key in (
            ({}, "file"),
            ({"file": None}, "file"),
            ({"file": "not-an-uploaded-file"}, "file"),
            ({"file": empty_file}, "file"),
            ({"file": ok_file, "created_by": "1"}, "non_field_errors"),
        ):
            ser = BankSettlementCsvUploadSerializer(data=bad_data)
            self.assertFalse(ser.is_valid())
            self.assertIn(expected_key, ser.errors)

        valid_ser = BankSettlementCsvUploadSerializer(data={"file": ok_file})
        self.assertTrue(valid_ser.is_valid(), valid_ser.errors)
        self.assertIs(valid_ser.validated_data["file"], ok_file)

        valid_csv = "\n".join(
            [
                self.CSV_HEADER,
                "STL-AUTH-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
            ]
        )

        # Unauthenticated -> 401; inactive token -> 401; unauthorized role -> 403
        self.client.credentials()
        self.assertEqual(self._upload_csv(valid_csv).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            self._upload_csv(valid_csv, token=self.inactive_token).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        viewer = SimpleNamespace(
            pk=999999,
            username="bank_csv_viewer",
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
        )
        self.client.force_authenticate(user=viewer)
        self.assertEqual(self._upload_csv(valid_csv).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=None)

        # Endpoint rejects missing, invalid non-file, empty, and extra fields before service call
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        with patch("apps.imports.views.enqueue_csv_import") as mock_importer:
            for bad_payload in (
                {},
                {"file": "not-an-uploaded-file"},
                {"file": SimpleUploadedFile("bank_empty_api.csv", b"", content_type="text/csv")},
                {
                    "file": SimpleUploadedFile("bank_extra_created_by.csv", valid_csv.encode("utf-8"), content_type="text/csv"),
                    "created_by": str(self.admin.id),
                },
                {
                    "file": SimpleUploadedFile("bank_extra_batch.csv", valid_csv.encode("utf-8"), content_type="text/csv"),
                    "import_batch": "999",
                },
                {
                    "file": SimpleUploadedFile("bank_extra_batch_id.csv", valid_csv.encode("utf-8"), content_type="text/csv"),
                    "import_batch_id": "999",
                },
                {
                    "file": SimpleUploadedFile("bank_extra_id.csv", valid_csv.encode("utf-8"), content_type="text/csv"),
                    "id": "12345",
                },
                {
                    "file": SimpleUploadedFile("bank_extra_unknown.csv", valid_csv.encode("utf-8"), content_type="text/csv"),
                    "unknown_flag": "true",
                },
            ):
                res = self.client.post(self.upload_url, data=bad_payload, format="multipart")
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
            mock_importer.assert_not_called()

        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(
            AuditLog.objects.filter(
                action__in=(
                    "IMPORT_STARTED",
                    "IMPORT_COMPLETED",
                    "IMPORT_FAILED",
                    "IMPORT_DUPLICATE_REJECTED",
                    "BANK_SETTLEMENT_CREATED",
                    "BANK_SETTLEMENT_IMPORTED",
                )
            ).count(),
            0,
        )

        # Valid ADMIN upload returns 202 Accepted cleanly and completes via worker
        admin_res = self._upload_and_drain(valid_csv, filename="bank_admin_valid.csv", token=self.admin_token)
        self.assertEqual(admin_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(admin_res.data["settlements_created"], 1)
        self.assertEqual(BankSettlement.objects.count(), 1)
        self.assertEqual(BankSettlementItem.objects.count(), 1)

    def test_all_eight_check_constraints_rejected_as_row_errors_preserving_valid_rows(self) -> None:
        """All 8 CHECK constraint violations fail at row level in Python without aborting the batch."""
        csv_rows = "\n".join(
            [
                self.CSV_HEADER,
                # Valid row before
                "STL-CHK-OK-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                # 1. payments_bank_settle_valid_currency (wrong case + unsupported currency)
                "STL-CHK-C1,2026-11-28,inr,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                "STL-CHK-C2,2026-11-28,EUR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                # 2. payments_bank_settle_non_empty_ref
                ",2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                "   ,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                # 3. payments_bank_settle_pos_gross
                "STL-CHK-G0,2026-11-28,INR,0.00,0.00,0.00,0.00,0.00,GW-BNK-1,100.00",
                "STL-CHK-GN,2026-11-28,INR,-10.00,0.00,0.00,0.00,-10.00,GW-BNK-1,100.00",
                # 4. payments_bank_settle_nonneg_fee
                "STL-CHK-FN,2026-11-28,INR,100.00,-1.00,0.00,0.00,101.00,GW-BNK-1,100.00",
                # 5. payments_bank_settle_nonneg_refund
                "STL-CHK-RN,2026-11-28,INR,100.00,0.00,-1.00,0.00,101.00,GW-BNK-1,100.00",
                # 6. payments_bank_settle_valid_net_formula
                "STL-CHK-NF,2026-11-28,INR,100.00,5.00,0.00,0.00,90.00,GW-BNK-1,100.00",
                # 7. payments_bank_item_pos_amount
                "STL-CHK-I0,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,0.00",
                "STL-CHK-IN,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,-5.00",
                # Valid row after
                "STL-CHK-OK-2,2026-11-29,USD,200.00,0.00,0.00,0.00,200.00,GW-BNK-2,200.00",
            ]
        )
        res = self._upload_and_drain(csv_rows, filename="check_coverage.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["successful_records"], 2)
        self.assertEqual(res.data["failed_records"], 11)
        self.assertEqual(res.data["settlements_created"], 2)
        self.assertTrue(BankSettlement.objects.filter(settlement_reference="STL-CHK-OK-1").exists())
        self.assertTrue(BankSettlement.objects.filter(settlement_reference="STL-CHK-OK-2").exists())

        # 8. payments_bank_item_valid_row_num (row_number < 2 fails via full_clean_for_import -> BankRowValidationError)
        dummy_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="row_num_unit.csv",
            file_hash=hashlib.sha256(b"row-num-unit").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        with self.assertRaises(BankRowValidationError) as row_exc:
            _process_settlement_row(
                row_number=1,
                raw_row={
                    "settlement_reference": "STL-ROWNUM-1",
                    "settlement_date": "2026-11-28",
                    "currency": "INR",
                    "gross_amount": "100.00",
                    "fee_amount": "0.00",
                    "refund_amount": "0.00",
                    "adjustment_amount": "0.00",
                    "net_amount": "100.00",
                    "gateway_transaction_id": "GW-BNK-1",
                    "item_amount": "100.00",
                },
                batch=dummy_batch,
                user=self.finance,
                gateway_txns_by_id={"GW-BNK-1": self.gw1},
                settlement_cache={},
                seen_settlement_gw_pairs=set(),
                conflicted_settlement_refs=set(),
            )
        self.assertIn("row_number", row_exc.exception.message)

    def test_cache_consistency_after_item_insert_failure_and_sibling_recovery(self) -> None:
        """Failed item.save() rolls back header+audit without poisoning cache or marking ref conflicted."""
        gw3 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-BNK-3",
            order_id="ORD-BNK-3",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            created_by=self.finance,
        )

        class _ItemUniqueConflict(psycopg.errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="payments_bank_item_unique_settle_gw")

        item_unique_err = IntegrityError("simulated item unique constraint conflict")
        item_unique_err.__cause__ = _ItemUniqueConflict("duplicate (settlement_id, gateway_transaction_id)")

        # Case 1: Row 1 creates settlement -> chunk bulk_create fails with item unique error -> chunk rolls back and replays
        # row-by-row; Row 1's item.save() fails -> cache must NOT retain rolled-back header; Row 2 succeeds.
        csv_case1 = "\n".join(
            [
                self.CSV_HEADER,
                "STL-ITEM-RB-1,2026-11-28,INR,300.00,0.00,0.00,0.00,300.00,GW-BNK-1,100.00",
                "STL-ITEM-RB-1,2026-11-28,INR,300.00,0.00,0.00,0.00,300.00,GW-BNK-2,200.00",
            ]
        )
        observed_caches_1: list[set[str]] = []
        orig_process = settlement_services._process_settlement_row
        orig_item_bulk_create = BankSettlementItem.objects.bulk_create
        orig_item_save = BankSettlementItem.save
        calls_1 = {"bulk_count": 0, "save_count": 0}

        def _fail_first_item_bulk_create_1(objs, *args, **kwargs):
            calls_1["bulk_count"] += 1
            if calls_1["bulk_count"] == 1:
                raise item_unique_err
            return orig_item_bulk_create(objs, *args, **kwargs)

        def _spy_process_1(*, settlement_cache, **kwargs):
            try:
                return orig_process(settlement_cache=settlement_cache, **kwargs)
            finally:
                observed_caches_1.append(set(settlement_cache.keys()))

        def _fail_first_item_save(item_self, *args, **kwargs):
            calls_1["save_count"] += 1
            if calls_1["save_count"] == 1:
                raise item_unique_err
            return orig_item_save(item_self, *args, **kwargs)

        from apps.payments.settlement_services import import_bank_settlements_csv

        with (
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_first_item_bulk_create_1),
            patch("apps.payments.settlement_services._process_settlement_row", side_effect=_spy_process_1),
            patch.object(BankSettlementItem, "save", _fail_first_item_save),
        ):
            res1_data = import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("cache_rb_case1.csv", csv_case1.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(res1_data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res1_data["total_records"], 2)
        self.assertEqual(res1_data["successful_records"], 1)
        self.assertEqual(res1_data["failed_records"], 1)
        self.assertEqual(res1_data["settlements_created"], 1)
        self.assertNotIn("STL-ITEM-RB-1", observed_caches_1[0])
        self.assertIn("STL-ITEM-RB-1", observed_caches_1[1])

        stl1 = BankSettlement.objects.get(settlement_reference="STL-ITEM-RB-1")
        self.assertEqual(stl1.items.count(), 1)
        self.assertEqual(stl1.items.first().gateway_transaction_id, self.gw2.id)
        self.assertEqual(
            AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED", entity_id=str(stl1.id)).count(),
            1,
        )
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 1)

        # Case 2: Chunk replays after item unique error; Row 1 succeeds -> Row 2 fails on item.save() ->
        # Row 3 reuses original valid cached settlement.
        csv_case2 = "\n".join(
            [
                self.CSV_HEADER,
                "STL-ITEM-RB-2,2026-11-28,INR,350.00,0.00,0.00,0.00,350.00,GW-BNK-1,100.00",
                "STL-ITEM-RB-2,2026-11-28,INR,350.00,0.00,0.00,0.00,350.00,GW-BNK-2,200.00",
                "STL-ITEM-RB-2,2026-11-28,INR,350.00,0.00,0.00,0.00,350.00,GW-BNK-3,50.00",
            ]
        )
        observed_caches_2: list[set[str]] = []
        calls_2 = {"bulk_count": 0, "save_count": 0}

        def _fail_first_item_bulk_create_2(objs, *args, **kwargs):
            calls_2["bulk_count"] += 1
            if calls_2["bulk_count"] == 1:
                raise item_unique_err
            return orig_item_bulk_create(objs, *args, **kwargs)

        def _spy_process_2(*, settlement_cache, **kwargs):
            try:
                return orig_process(settlement_cache=settlement_cache, **kwargs)
            finally:
                observed_caches_2.append(set(settlement_cache.keys()))

        def _fail_second_item_save(item_self, *args, **kwargs):
            calls_2["save_count"] += 1
            if calls_2["save_count"] == 2:
                raise item_unique_err
            return orig_item_save(item_self, *args, **kwargs)

        with (
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_first_item_bulk_create_2),
            patch("apps.payments.settlement_services._process_settlement_row", side_effect=_spy_process_2),
            patch.object(BankSettlementItem, "save", _fail_second_item_save),
        ):
            res2_data = import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("cache_rb_case2.csv", csv_case2.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(res2_data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res2_data["total_records"], 3)
        self.assertEqual(res2_data["successful_records"], 2)
        self.assertEqual(res2_data["failed_records"], 1)
        self.assertEqual(res2_data["settlements_created"], 1)
        self.assertIn("STL-ITEM-RB-2", observed_caches_2[0])
        self.assertIn("STL-ITEM-RB-2", observed_caches_2[1])
        self.assertIn("STL-ITEM-RB-2", observed_caches_2[2])

        stl2 = BankSettlement.objects.get(settlement_reference="STL-ITEM-RB-2")
        self.assertEqual(stl2.items.count(), 2)
        self.assertEqual(
            set(stl2.items.values_list("gateway_transaction_id", flat=True)),
            {self.gw1.id, gw3.id},
        )
        self.assertEqual(
            AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED", entity_id=str(stl2.id)).count(),
            1,
        )

    def test_query_counts_and_chunked_preloading_for_bank_settlement_csv(self) -> None:
        """Bounded bulk preloading keeps SELECT counts constant for <=5,000 candidates and chunks cleanly."""
        perf_gws = [
            GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-PERF-{i}",
                order_id=f"ORD-PERF-{i}",
                amount=Decimal("10.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=self.aware_dt,
                created_by=self.finance,
            )
            for i in range(25)
        ]

        from apps.payments.settlement_services import import_bank_settlements_csv

        # Seed prior-batch settlement for repeated prior-batch ref measurement
        prior_res = import_bank_settlements_csv(
            user=self.finance,
            uploaded_file=SimpleUploadedFile(
                "prior_fixed.csv",
                "\n".join(
                    [
                        self.CSV_HEADER,
                        "STL-PRIOR-FIXED,2026-11-27,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                    ]
                ).encode("utf-8"),
                content_type="text/csv",
            ),
        )
        self.assertEqual(prior_res["import_status"], ImportBatch.ImportStatus.COMPLETED)

        def _measure_upload(csv_text: str, fname: str) -> tuple[int, int, dict[str, int]]:
            with CaptureQueriesContext(connection) as ctx:
                res = import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile(fname, csv_text.encode("utf-8"), content_type="text/csv"),
                )
            self.assertEqual(res["import_status"], ImportBatch.ImportStatus.COMPLETED, res)
            selects = [q["sql"] for q in ctx if q["sql"].lstrip().startswith("SELECT")]
            select_tables: dict[str, int] = {}
            for sql in selects:
                if 'FROM "' in sql:
                    tbl = sql.split('FROM "', 1)[1].split('"', 1)[0]
                elif 'COALESCE(' in sql or '1 AS "_check"' in sql:
                    tbl = "<check_constraint>"
                else:
                    tbl = "<other>"
                select_tables[tbl] = select_tables.get(tbl, 0) + 1
            return len(selects), len(ctx), select_tables

        csv_3 = "\n".join(
            [
                self.CSV_HEADER,
                *[
                    f"STL-P3,2026-11-28,INR,30.00,0.00,0.00,0.00,30.00,{perf_gws[i].gateway_transaction_id},10.00"
                    for i in range(3)
                ],
            ]
        )
        csv_25_single = "\n".join(
            [
                self.CSV_HEADER,
                *[
                    f"STL-P25-ONE,2026-11-28,INR,250.00,0.00,0.00,0.00,250.00,{perf_gws[i].gateway_transaction_id},10.00"
                    for i in range(25)
                ],
            ]
        )
        csv_25_multi = "\n".join(
            [
                self.CSV_HEADER,
                *[
                    f"STL-P25-M-{i},2026-11-28,INR,10.00,0.00,0.00,0.00,10.00,{perf_gws[i].gateway_transaction_id},10.00"
                    for i in range(25)
                ],
            ]
        )
        csv_prior_repeated = "\n".join(
            [
                self.CSV_HEADER,
                "STL-PRIOR-OK,2026-11-28,INR,10.00,0.00,0.00,0.00,10.00,GW-PERF-0,10.00",
                *[
                    "STL-PRIOR-FIXED,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-PERF-1,10.00"
                    for _ in range(20)
                ],
            ]
        )

        s3, t3, tbl3 = _measure_upload(csv_3, "perf_3.csv")
        s25_one, t25_one, tbl25_one = _measure_upload(csv_25_single, "perf_25_one.csv")
        s25_mul, t25_mul, tbl25_mul = _measure_upload(csv_25_multi, "perf_25_multi.csv")
        s_rep, t_rep, tbl_rep = _measure_upload(csv_prior_repeated, "perf_prior_rep.csv")

        for selects, total, tbls in (
            (s3, t3, tbl3),
            (s25_one, t25_one, tbl25_one),
            (s25_mul, t25_mul, tbl25_mul),
            (s_rep, t_rep, tbl_rep),
        ):
            self.assertEqual(tbls.get("gateway_transactions"), 1)
            self.assertEqual(tbls.get("bank_settlements"), 1)
            self.assertEqual(tbls.get("bank_settlement_items", 0), 0)
            self.assertEqual(tbls.get("<check_constraint>", 0), 0)
            self.assertGreater(total, selects)

        # Identical constant SELECT count across 3-row, 25-row single, 25-row multi, and 20x repeated prior ref
        self.assertEqual(s3, s25_one)
        self.assertEqual(s3, s25_mul)
        self.assertEqual(s3, s_rep)

        # Chunk boundary verification (_LOOKUP_CHUNK_SIZE = 2 over 5 distinct IDs/refs -> ceil(5/2) = 3 IN queries)
        csv_chunk = "\n".join(
            [
                self.CSV_HEADER,
                *[
                    f"STL-CHK-B-{i},2026-11-28,INR,10.00,0.00,0.00,0.00,10.00,{perf_gws[i].gateway_transaction_id},10.00"
                    for i in range(5)
                ],
            ]
        )
        with patch("apps.payments.settlement_services._LOOKUP_CHUNK_SIZE", 2):
            with CaptureQueriesContext(connection) as chunk_ctx:
                chunk_res = import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("perf_chunk2.csv", csv_chunk.encode("utf-8"), content_type="text/csv"),
                )
        self.assertEqual(chunk_res["import_status"], ImportBatch.ImportStatus.COMPLETED)
        gw_selects = [
            q["sql"]
            for q in chunk_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "gateway_transactions"' in q["sql"]
        ]
        stl_selects = [
            q["sql"]
            for q in chunk_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "bank_settlements"' in q["sql"]
        ]
        self.assertEqual(len(gw_selects), 3)
        self.assertEqual(len(stl_selects), 3)


class BankSettlementConcurrencyAndRecoveryTests(TransactionTestCase):
    """Real PostgreSQL concurrency tests using separate connections for select_for_update() & 55P03."""

    def setUp(self) -> None:
        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            username="rec_admin",
            email="rec_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="rec_fin",
            email="rec_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.fin_token = Token.objects.create(user=self.finance)

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=200, STALE_IMPORT_AGE_MINUTES=5)
    def test_real_postgres_lock_timeout_55p03_returns_409_and_unrelated_operational_error_propagates(self) -> None:
        """Active FOR UPDATE lock on another connection causes SQLSTATE 55P03 -> 409; unrelated OperationalError propagates."""
        locked_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="locked_active.csv",
            file_hash=hashlib.sha256(b"locked-active").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        ImportBatch.objects.filter(pk=locked_batch.pk).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=10)
        )

        mark_failed_url = reverse("import-batch-mark-failed", args=[locked_batch.id])
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")

        conn_params = connection.get_connection_params()
        with psycopg.connect(**conn_params, autocommit=False) as lock_conn:
            try:
                with lock_conn.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM import_batches WHERE id = %s FOR UPDATE",
                        [locked_batch.id],
                    )
                    self.assertIsNotNone(cur.fetchone())

                # While lock_conn holds FOR UPDATE, recovery waits <=200ms and hits SQLSTATE 55P03 -> 409
                res = self.client.post(mark_failed_url, data={"reason": "Stale check"}, format="json")
                self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

                locked_batch.refresh_from_db()
                self.assertEqual(locked_batch.import_status, ImportBatch.ImportStatus.PROCESSING)

                # Simulate the active import completing before releasing its lock
                with lock_conn.cursor() as cur:
                    cur.execute(
                        "UPDATE import_batches SET import_status = 'COMPLETED', total_records = 1, successful_records = 1 WHERE id = %s",
                        [locked_batch.id],
                    )
                lock_conn.commit()
            finally:
                lock_conn.rollback()

        # Now unlocked, recovery sees COMPLETED and rejects -> 409
        after_res = self.client.post(mark_failed_url, data={}, format="json")
        self.assertEqual(after_res.status_code, status.HTTP_409_CONFLICT)

        # Unrelated OperationalError (not SQLSTATE 55P03) must propagate unchanged
        self.assertFalse(_is_lock_not_available(OperationalError("plain error without cause")))
        unrelated_op_err = OperationalError("connection dropped")
        unrelated_op_err.__cause__ = Exception("generic error")
        self.assertFalse(_is_lock_not_available(unrelated_op_err))

        with patch(
            "apps.imports.recovery_services.ImportBatch.objects.select_for_update",
            side_effect=unrelated_op_err,
        ):
            with self.assertRaises(OperationalError):
                self.client.post(mark_failed_url, data={}, format="json")

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=500, STALE_IMPORT_AGE_MINUTES=5)
    def test_stale_batch_recovery_rbac_age_linked_records_idempotency_and_retry(self) -> None:
        """Verify IsAdminRole RBAC, 5m age safeguard, zero-linked-records check, 409 repeat, and retry."""
        stale_hash = hashlib.sha256(b"stale-retry-file").hexdigest()
        stale_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="stale.csv",
            file_hash=stale_hash,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        url = reverse("import-batch-mark-failed", args=[stale_batch.id])

        # FINANCE forbidden -> 403; unauthenticated -> 401; missing -> 404
        self.assertEqual(self.client.post(url, {}, format="json").status_code, status.HTTP_401_UNAUTHORIZED)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        self.assertEqual(self.client.post(url, {}, format="json").status_code, status.HTTP_403_FORBIDDEN)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        self.assertEqual(
            self.client.post(reverse("import-batch-mark-failed", args=[999999]), {}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Fresh PROCESSING batch (< 5 minutes) -> 400
        self.assertEqual(self.client.post(url, {}, format="json").status_code, status.HTTP_400_BAD_REQUEST)

        # Age batch >= 5 minutes; block if linked BankSettlement exists -> 409
        ImportBatch.objects.filter(pk=stale_batch.id).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=6)
        )
        linked_stl = BankSettlement.objects.create(
            settlement_reference="STL-LINKED",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("50.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("50.00"),
            import_batch=stale_batch,
            created_by=self.finance,
        )
        self.assertEqual(self.client.post(url, {}, format="json").status_code, status.HTTP_409_CONFLICT)

        # Linked settlement still blocks recovery on stale_batch -> 409 and remains intact
        self.assertEqual(self.client.post(url, {}, format="json").status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(BankSettlement.objects.filter(pk=linked_stl.pk).exists())

        # A second clean, aged PROCESSING batch can be recovered cleanly -> 200; repeat -> 409
        clean_stale_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="clean_stale.csv",
            file_hash=hashlib.sha256(b"clean-stale-retry-file").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        ImportBatch.objects.filter(pk=clean_stale_batch.id).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=6)
        )
        clean_url = reverse("import-batch-mark-failed", args=[clean_stale_batch.id])
        self.assertEqual(self.client.post(clean_url, {}, format="json").status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.post(clean_url, {}, format="json").status_code, status.HTTP_409_CONFLICT)

        # Aged stuck upload with matching hash blocks duplicate CSV until Admin recovers, then retry -> 201
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-REC-1",
            order_id="ORD-REC-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        csv_text = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
            "STL-RECOVERED,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-REC-1,100.00\n"
        )
        csv_hash = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
        stuck_upload = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="recover_retry.csv",
            file_hash=csv_hash,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        ImportBatch.objects.filter(pk=stuck_upload.id).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=10)
        )

        # Before recovery: same CSV upload gets 409
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile("recover_retry.csv", csv_text.encode("utf-8"), content_type="text/csv")
        self.assertEqual(
            self.client.post(reverse("import-bank-settlements"), data={"file": uploaded}, format="multipart").status_code,
            status.HTTP_409_CONFLICT,
        )

        # Admin recovers stale batch -> 200; repeat -> 409
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        rec_url = reverse("import-batch-mark-failed", args=[stuck_upload.id])
        rec_res = self.client.post(rec_url, {"reason": "DB outage cleanup"}, format="json")
        self.assertEqual(rec_res.status_code, status.HTTP_200_OK)
        self.assertEqual(rec_res.data["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(self.client.post(rec_url, {}, format="json").status_code, status.HTTP_409_CONFLICT)

        # Retry exact same CSV -> 202 Accepted -> worker completes cleanly!
        from apps.imports.worker_services import drain_queued_import_jobs

        uploaded_retry = SimpleUploadedFile("recover_retry.csv", csv_text.encode("utf-8"), content_type="text/csv")
        retry_res = self.client.post(
            reverse("import-bank-settlements"),
            data={"file": uploaded_retry},
            format="multipart",
        )
        self.assertEqual(retry_res.status_code, status.HTTP_202_ACCEPTED)
        drain_queued_import_jobs(worker_id="rec-retry-worker")
        self.assertEqual(BankSettlement.objects.filter(settlement_reference="STL-RECOVERED").count(), 1)

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=2000, STALE_IMPORT_AGE_MINUTES=5)
    def test_paused_import_resuming_after_admin_mark_failed_aborts_with_409_and_zero_writes(self) -> None:
        """If Admin recovers batch BEFORE import acquires select_for_update(), import aborts with 409."""
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-RACE-ABORT",
            order_id="ORD-RACE-ABORT",
            amount=Decimal("150.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        valid_csv = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
            "STL-SHOULD-NOT-EXIST,2026-11-28,INR,150.00,0.00,0.00,0.00,150.00,GW-RACE-ABORT,150.00\n"
        )
        csv_hash = hashlib.sha256(valid_csv.encode("utf-8")).hexdigest()

        original_select_for_update = ImportBatch.objects.select_for_update
        admin_recovery_reason = "Admin recovered stale paused import"
        hook_state = {"triggered": False, "recovery_status": None, "thread_error": None}

        def _recover_on_separate_connection(target_hash: str) -> None:
            try:
                batch_obj = ImportBatch.objects.get(
                    source_type=ImportBatch.SourceType.BANK,
                    file_hash=target_hash,
                    import_status=ImportBatch.ImportStatus.PROCESSING,
                )
                ImportBatch.objects.filter(pk=batch_obj.pk).update(
                    uploaded_at=dj_timezone.now() - timedelta(minutes=10)
                )
                admin_client = APIClient()
                admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
                rec_res = admin_client.post(
                    reverse("import-batch-mark-failed", args=[batch_obj.id]),
                    {"reason": admin_recovery_reason},
                    format="json",
                )
                hook_state["recovery_status"] = rec_res.status_code
            except Exception as exc:  # pragma: no cover - surfaced by test assertions below
                hook_state["thread_error"] = exc
            finally:
                connections.close_all()

        def _paused_select_for_update(*args, **kwargs):
            # Trigger Admin recovery in a separate DB-connection thread right when the import
            # request is about to acquire FOR UPDATE (without intercepting the recovery thread itself).
            if not hook_state["triggered"]:
                hook_state["triggered"] = True
                worker = threading.Thread(
                    target=_recover_on_separate_connection,
                    args=(csv_hash,),
                )
                worker.start()
                worker.join(timeout=10)
            return original_select_for_update(*args, **kwargs)

        from apps.payments.settlement_services import StaleImportAbortedError, import_bank_settlements_csv

        uploaded = SimpleUploadedFile("paused_race.csv", valid_csv.encode("utf-8"), content_type="text/csv")

        with patch(
            "apps.payments.settlement_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_select_for_update,
        ):
            with self.assertRaises(StaleImportAbortedError):
                import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded)

        self.assertIsNone(hook_state["thread_error"])
        self.assertEqual(hook_state["recovery_status"], status.HTTP_200_OK)

        batch = ImportBatch.objects.get(file_name="paused_race.csv")
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.FAILED)
        self.assertEqual(BankSettlement.objects.filter(import_batch=batch).count(), 0)
        self.assertEqual(BankSettlementItem.objects.filter(settlement__import_batch=batch).count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_IMPORTED").count(), 0)

        failed_logs = AuditLog.objects.filter(action="IMPORT_FAILED", entity_id=str(batch.id))
        self.assertEqual(failed_logs.count(), 1)
        self.assertIn(admin_recovery_reason, failed_logs.first().metadata["reason"])

        # Also verify the CSV structural-failure path aborts cleanly with 409 without duplicate logs
        bad_hdr_csv = "settlement_reference,currency\nSTL-BAD,INR\n"
        bad_hash = hashlib.sha256(bad_hdr_csv.encode("utf-8")).hexdigest()
        hdr_hook = {"triggered": False, "recovery_status": None, "thread_error": None}

        def _recover_bad_hdr_thread() -> None:
            try:
                batch_obj = ImportBatch.objects.get(
                    source_type=ImportBatch.SourceType.BANK,
                    file_hash=bad_hash,
                    import_status=ImportBatch.ImportStatus.PROCESSING,
                )
                ImportBatch.objects.filter(pk=batch_obj.pk).update(
                    uploaded_at=dj_timezone.now() - timedelta(minutes=10)
                )
                admin_client = APIClient()
                admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
                rec_res = admin_client.post(
                    reverse("import-batch-mark-failed", args=[batch_obj.id]),
                    {"reason": "Admin recovered structural paused batch"},
                    format="json",
                )
                hdr_hook["recovery_status"] = rec_res.status_code
            except Exception as exc:  # pragma: no cover
                hdr_hook["thread_error"] = exc
            finally:
                connections.close_all()

        def _paused_hdr_select_for_update(*args, **kwargs):
            if not hdr_hook["triggered"]:
                hdr_hook["triggered"] = True
                worker = threading.Thread(target=_recover_bad_hdr_thread)
                worker.start()
                worker.join(timeout=10)
            return original_select_for_update(*args, **kwargs)

        uploaded_bad = SimpleUploadedFile("paused_bad_hdr.csv", bad_hdr_csv.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.settlement_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_hdr_select_for_update,
        ):
            with self.assertRaises(StaleImportAbortedError):
                import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded_bad)

        self.assertIsNone(hdr_hook["thread_error"])
        self.assertEqual(hdr_hook["recovery_status"], status.HTTP_200_OK)

        hdr_batch = ImportBatch.objects.get(file_name="paused_bad_hdr.csv")
        self.assertEqual(hdr_batch.import_status, ImportBatch.ImportStatus.FAILED)
        hdr_failed_logs = AuditLog.objects.filter(action="IMPORT_FAILED", entity_id=str(hdr_batch.id))
        self.assertEqual(hdr_failed_logs.count(), 1)
        self.assertIn("Admin recovered structural paused batch", hdr_failed_logs.first().metadata["reason"])

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=2000, STALE_IMPORT_AGE_MINUTES=5)
    def test_admin_recovery_between_rollback_and_fallback_lock_preserves_recovery_and_reraises_db_error(
        self,
    ) -> None:
        """
        If an unexpected DatabaseError rolls back the outer txn and an Admin marks the batch FAILED
        before the fallback handler acquires select_for_update(), fallback must not overwrite it.
        """
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FB-1",
            order_id="ORD-FB-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FB-2",
            order_id="ORD-FB-2",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 9, 5, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        csv_two_rows = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
            "STL-FB-1,2026-11-28,INR,300.00,0.00,0.00,0.00,300.00,GW-FB-1,100.00\n"
            "STL-FB-1,2026-11-28,INR,300.00,0.00,0.00,0.00,300.00,GW-FB-2,200.00\n"
        )
        csv_hash = hashlib.sha256(csv_two_rows.encode("utf-8")).hexdigest()
        admin_reason = "Admin recovered batch during rollback window"

        original_bulk_create = BankSettlementItem.objects.bulk_create
        original_select_for_update = ImportBatch.objects.select_for_update
        state = {
            "item_bulks": 0,
            "lock_calls": 0,
            "recovery_status": None,
            "thread_error": None,
        }

        def _fail_second_item_bulk_create(objs, *args, **kwargs):
            state["item_bulks"] += 1
            if state["item_bulks"] == 2:
                raise DatabaseError("simulated unexpected PostgreSQL error after row 1")
            return original_bulk_create(objs, *args, **kwargs)

        def _admin_recover_between_rollback_and_fallback() -> None:
            try:
                target = ImportBatch.objects.get(
                    source_type=ImportBatch.SourceType.BANK,
                    file_hash=csv_hash,
                    import_status=ImportBatch.ImportStatus.PROCESSING,
                )
                ImportBatch.objects.filter(pk=target.pk).update(
                    uploaded_at=dj_timezone.now() - timedelta(minutes=10)
                )
                admin_client = APIClient()
                admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
                rec_res = admin_client.post(
                    reverse("import-batch-mark-failed", args=[target.id]),
                    {"reason": admin_reason},
                    format="json",
                )
                state["recovery_status"] = rec_res.status_code
            except Exception as exc:  # pragma: no cover
                state["thread_error"] = exc
            finally:
                connections.close_all()

        def _intercept_fallback_select_for_update(*args, **kwargs):
            if threading.current_thread() is threading.main_thread():
                state["lock_calls"] += 1
                # Call #1 acquires outer batch lock; Call #2 is inside except Exception fallback after rollback.
                if state["lock_calls"] == 2:
                    worker = threading.Thread(target=_admin_recover_between_rollback_and_fallback)
                    worker.start()
                    worker.join(timeout=10)
            return original_select_for_update(*args, **kwargs)

        from apps.payments.settlement_services import import_bank_settlements_csv

        uploaded = SimpleUploadedFile("fallback_race.csv", csv_two_rows.encode("utf-8"), content_type="text/csv")

        with (
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 1),
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_second_item_bulk_create),
            patch(
                "apps.payments.settlement_services.ImportBatch.objects.select_for_update",
                side_effect=_intercept_fallback_select_for_update,
            ),
        ):
            with self.assertRaisesMessage(
                DatabaseError,
                "simulated unexpected PostgreSQL error after row 1",
            ):
                import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded)

        self.assertIsNone(state["thread_error"])
        self.assertEqual(state["recovery_status"], status.HTTP_200_OK)
        self.assertEqual(state["lock_calls"], 2)

        batch = ImportBatch.objects.get(file_name="fallback_race.csv")
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.FAILED)
        self.assertEqual(batch.total_records, 0)
        self.assertEqual(batch.successful_records, 0)
        self.assertEqual(batch.failed_records, 0)

        self.assertEqual(BankSettlement.objects.filter(import_batch=batch).count(), 0)
        self.assertEqual(BankSettlementItem.objects.filter(settlement__import_batch=batch).count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_IMPORTED").count(), 0)

        failed_logs = AuditLog.objects.filter(action="IMPORT_FAILED", entity_id=str(batch.id))
        self.assertEqual(failed_logs.count(), 1)
        self.assertIn(admin_reason, failed_logs.first().metadata["reason"])

    def test_multipart_csv_retains_10mb_limit_while_mark_failed_enforces_1mb_json_limit(
        self,
    ) -> None:
        """CSV uploads > 1 MB and <= 10 MB still succeed via multipart, while JSON endpoints reject > 1 MB."""
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-LARGE-CSV-1",
            order_id="ORD-LARGE-CSV-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        # Valid row followed by padding rows exceeding 1 MB (approx ~1.2 MB, well under 10 MB)
        header = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
        )
        valid_row = "STL-LARGE-CSV,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-LARGE-CSV-1,100.00\n"
        # Repeat invalid-ref rows (only first fails up to MAX_IMPORT_ERROR_DETAILS) or repeat comments?
        # Wait: valid single settlement + many lightweight rows > 1 MB parses fast; use ~15k 90-byte rows = 1.35 MB
        # Actually use 1,200 1000-byte blank-error or bad rows -> fast CSV parsing!
        filler_row = "STL-SKIP," + ("X" * 950) + ",INR,10.00,0.00,0.00,0.00,10.00,MISSING-GW,10.00\n"
        large_csv_bytes = (header + valid_row + (filler_row * 1200)).encode("utf-8")
        self.assertGreater(len(large_csv_bytes), settings.MAX_JSON_BODY_SIZE_BYTES)
        self.assertLess(len(large_csv_bytes), settings.MAX_CSV_UPLOAD_SIZE_BYTES)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile(
            "over_1mb_valid.csv",
            large_csv_bytes,
            content_type="text/csv",
        )
        from apps.imports.worker_services import drain_queued_import_jobs

        csv_res = self.client.post(
            reverse("import-bank-settlements"),
            data={"file": uploaded},
            format="multipart",
        )
        self.assertEqual(csv_res.status_code, status.HTTP_202_ACCEPTED, csv_res.data)
        drain_queued_import_jobs(worker_id="limit-1mb-worker")
        poll_1mb = self.client.get(csv_res.data["status_url"])
        self.assertEqual(poll_1mb.status_code, status.HTTP_200_OK, poll_1mb.data)
        self.assertEqual(poll_1mb.data["successful_records"], 1)

        # Uploading > 10 MB CSV still fails cleanly with HTTP 400
        too_big_csv = (header + (filler_row * 11500)).encode("utf-8")
        self.assertGreater(len(too_big_csv), settings.MAX_CSV_UPLOAD_SIZE_BYTES)
        oversized_csv = SimpleUploadedFile(
            "over_10mb.csv",
            too_big_csv,
            content_type="text/csv",
        )
        big_csv_res = self.client.post(
            reverse("import-bank-settlements"),
            data={"file": oversized_csv},
            format="multipart",
        )
        self.assertEqual(big_csv_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("10 MB", str(big_csv_res.data))

        # Meanwhile mark-failed JSON endpoint enforces 1 MB limit under TokenAuth
        stale_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="json_limit_check.csv",
            file_hash=hashlib.sha256(b"json-limit-check").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        oversized_json = '{"reason": "' + ("R" * ((1024 * 1024) + 50)) + '"}'
        mark_res = self.client.post(
            reverse("import-batch-mark-failed", args=[stale_batch.id]),
            data=oversized_json,
            content_type="application/json",
        )
        self.assertEqual(mark_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("1 MB", str(mark_res.data))

    def test_concurrent_settlement_reference_conflict_and_sibling_rejection(self) -> None:
        """
        Real concurrent PostgreSQL conflict on bank_settlements_settlement_reference_key rolls
        back only the conflicting row savepoint, rejects remaining siblings for that conflicted
        reference, and preserves both the winner's record and valid sibling rows.
        """
        for idx in range(1, 5):
            GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-STL-RACE-{idx}",
                order_id=f"ORD-STL-RACE-{idx}",
                amount=Decimal("100.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 11, 28, 9, idx, tzinfo=timezone.utc),
                created_by=self.finance,
            )

        header = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
        )
        winner_csv = header + "STL-LIVE-RACE,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-STL-RACE-1,100.00\n"
        loser_csv = header + "".join(
            [
                "STL-BEFORE-OK,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-STL-RACE-1,100.00\n",
                "STL-LIVE-RACE,2026-11-28,INR,200.00,0.00,0.00,0.00,200.00,GW-STL-RACE-2,100.00\n",
                "STL-LIVE-RACE,2026-11-28,INR,200.00,0.00,0.00,0.00,200.00,GW-STL-RACE-3,100.00\n",
                "STL-AFTER-OK,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-STL-RACE-4,100.00\n",
            ]
        )

        loser_preloaded = threading.Event()
        winner_committed = threading.Event()
        state: dict[str, object] = {"winner_status": None, "winner_err": None}

        orig_fetch_stl = settlement_services._fetch_bank_settlements_by_ref

        def _sync_fetch_stl(candidates: set[str]):
            res = orig_fetch_stl(candidates)
            if threading.current_thread() is threading.main_thread():
                loser_preloaded.set()
                self.assertTrue(winner_committed.wait(timeout=10))
            return res

        from apps.payments.settlement_services import import_bank_settlements_csv

        def _run_winner() -> None:
            try:
                self.assertTrue(loser_preloaded.wait(timeout=10))
                up = SimpleUploadedFile("winner_race.csv", winner_csv.encode("utf-8"), content_type="text/csv")
                resp = import_bank_settlements_csv(user=self.admin, uploaded_file=up)
                state["winner_status"] = resp["import_status"]
            except Exception as exc:  # pragma: no cover
                state["winner_err"] = exc
            finally:
                winner_committed.set()
                connections.close_all()

        winner_thread = threading.Thread(target=_run_winner)
        winner_thread.start()

        loser_file = SimpleUploadedFile("loser_race.csv", loser_csv.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.settlement_services._fetch_bank_settlements_by_ref",
            side_effect=_sync_fetch_stl,
        ):
            loser_res = import_bank_settlements_csv(user=self.finance, uploaded_file=loser_file)
        winner_thread.join(timeout=10)

        self.assertIsNone(state["winner_err"])
        self.assertEqual(state["winner_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(loser_res["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(loser_res["successful_records"], 2)
        self.assertEqual(loser_res["failed_records"], 2)
        self.assertEqual(loser_res["settlements_created"], 2)
        self.assertEqual(len(loser_res["errors"]), 2)

        # Winner's STL-LIVE-RACE stays attached to winner batch; loser kept STL-BEFORE-OK and STL-AFTER-OK
        winner_stl = BankSettlement.objects.get(settlement_reference="STL-LIVE-RACE")
        self.assertEqual(winner_stl.import_batch.file_name, "winner_race.csv")
        self.assertEqual(winner_stl.items.count(), 1)
        self.assertTrue(BankSettlement.objects.filter(settlement_reference="STL-BEFORE-OK").exists())
        self.assertTrue(BankSettlement.objects.filter(settlement_reference="STL-AFTER-OK").exists())

    def test_item_unique_violation_in_savepoint_preserves_siblings(self) -> None:
        """Real PostgreSQL UniqueViolation on payments_bank_item_unique_settle_gw rolls back only that row."""
        for idx in (1, 2):
            GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-IUV-{idx}",
                order_id=f"ORD-IUV-{idx}",
                amount=Decimal("100.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 11, 28, 10, idx, tzinfo=timezone.utc),
                created_by=self.finance,
            )

        csv_body = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
            "STL-IUV-1,2026-11-28,INR,200.00,0.00,0.00,0.00,200.00,GW-IUV-1,100.00\n"
            "STL-IUV-1,2026-11-28,INR,200.00,0.00,0.00,0.00,200.00,GW-IUV-1,100.00\n"
            "STL-IUV-2,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-IUV-2,100.00\n"
        )

        # Bypass in-memory seen_settlement_gw_pairs & chunk_seen_pairs on row 2 so PostgreSQL enforces
        # payments_bank_item_unique_settle_gw on chunk bulk_create and again during row-by-row replay.
        orig_prepare = settlement_services._prepare_settlement_row_candidate
        orig_process = settlement_services._process_settlement_row

        class _NeverContainsSet(set):
            def __contains__(self, item) -> bool:
                return False

        def _with_bypassed_prepare_seen(*, seen_settlement_gw_pairs, chunk_seen_pairs, **kwargs):
            return orig_prepare(
                seen_settlement_gw_pairs=_NeverContainsSet(seen_settlement_gw_pairs),
                chunk_seen_pairs=_NeverContainsSet(chunk_seen_pairs),
                **kwargs,
            )

        def _with_bypassed_seen(*, seen_settlement_gw_pairs, **kwargs):
            return orig_process(seen_settlement_gw_pairs=_NeverContainsSet(seen_settlement_gw_pairs), **kwargs)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile("item_uv_race.csv", csv_body.encode("utf-8"), content_type="text/csv")
        from apps.payments.settlement_services import import_bank_settlements_csv

        with (
            patch(
                "apps.payments.settlement_services._prepare_settlement_row_candidate",
                side_effect=_with_bypassed_prepare_seen,
            ),
            patch(
                "apps.payments.settlement_services._process_settlement_row",
                side_effect=_with_bypassed_seen,
            ),
        ):
            res = import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded)

        self.assertEqual(res["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res["successful_records"], 2)
        self.assertEqual(res["failed_records"], 1)
        self.assertEqual(res["settlements_created"], 2)
        self.assertEqual(BankSettlement.objects.count(), 2)
        self.assertEqual(BankSettlementItem.objects.count(), 2)

    def test_unexpected_integrity_error_propagates_and_rolls_back_entire_batch(self) -> None:
        """Unrelated IntegrityError (non-target constraint) is never masked as row duplicate and rolls back batch."""
        for idx in (1, 2):
            GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-UIE-{idx}",
                order_id=f"ORD-UIE-{idx}",
                amount=Decimal("100.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 11, 28, 11, idx, tzinfo=timezone.utc),
                created_by=self.finance,
            )

        class _UnrelatedUniqueViolation(psycopg.errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="unrelated_table_unique_key")

        unrelated_err = IntegrityError("unexpected unrelated integrity violation")
        unrelated_err.__cause__ = _UnrelatedUniqueViolation("unrelated key conflict")

        orig_item_bulk_create = BankSettlementItem.objects.bulk_create
        calls = {"count": 0}

        def _fail_second_with_unrelated_integrity(objs, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise unrelated_err
            return orig_item_bulk_create(objs, *args, **kwargs)

        csv_body = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
            "STL-UIE-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-UIE-1,100.00\n"
            "STL-UIE-2,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-UIE-2,100.00\n"
        )
        from apps.payments.settlement_services import import_bank_settlements_csv

        uploaded = SimpleUploadedFile("unrelated_ie.csv", csv_body.encode("utf-8"), content_type="text/csv")

        with (
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 1),
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_second_with_unrelated_integrity),
        ):
            with self.assertRaises(IntegrityError):
                import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded)

        batch = ImportBatch.objects.get(file_name="unrelated_ie.csv")
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.FAILED)
        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_IMPORTED").count(), 0)


class StaleImportBatchRecoveryAuthorizationTests(APITransactionTestCase):
    """Verify DB-backed ADMIN validation, fresh attribution, and lock-timeout mapping on batch recovery."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="imp_sec_admin",
            email="imp_sec_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="imp_sec_finance",
            email="imp_sec_finance@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
        )

    def _create_stale_batch(self, suffix: str) -> ImportBatch:
        batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name=f"stale_{suffix}.csv",
            file_hash=hashlib.sha256(f"stale-{suffix}".encode("utf-8")).hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        ImportBatch.objects.filter(pk=batch.pk).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=10)
        )
        batch.refresh_from_db()
        return batch

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=500, STALE_IMPORT_AGE_MINUTES=5)
    def test_recover_stale_processing_batch_rejects_invalid_and_stale_actors_without_side_effects(
        self,
    ) -> None:
        """Reject None, AnonymousUser, FINANCE, unsaved, spoofed, deleted, inactive, and demoted actors."""
        batch = self._create_stale_batch("auth")

        unsaved_admin = User(
            username="unsaved_imp_admin",
            email="unsaved_imp_admin@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_actor = SimpleNamespace(
            pk=self.admin.pk,
            id=self.admin.id,
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
            username="spoofed_imp_admin",
        )

        # Inactive stale ADMIN in DB
        inactive_admin = User.objects.create_user(
            username="imp_inactive_admin",
            email="imp_inactive_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_inactive = User.objects.get(pk=inactive_admin.pk)
        User.objects.filter(pk=inactive_admin.pk).update(is_active=False)

        # Demoted stale ADMIN in DB
        demoted_admin = User.objects.create_user(
            username="imp_demoted_admin",
            email="imp_demoted_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_demoted = User.objects.get(pk=demoted_admin.pk)
        User.objects.filter(pk=demoted_admin.pk).update(role=User.Role.FINANCE)

        # Deleted stale ADMIN in DB
        deleted_admin = User.objects.create_user(
            username="imp_deleted_admin",
            email="imp_deleted_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_deleted = User.objects.get(pk=deleted_admin.pk)
        deleted_admin.delete()

        for bad_actor in (
            None,
            AnonymousUser(),
            self.finance,
            unsaved_admin,
            spoofed_actor,
            stale_inactive,
            stale_demoted,
            stale_deleted,
        ):
            with self.assertRaises(PermissionDenied):
                recover_stale_processing_batch(
                    batch_id=batch.id,
                    acting_admin=bad_actor,
                    reason="Should be rejected",
                )

        batch.refresh_from_db()
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.PROCESSING)
        self.assertEqual(
            AuditLog.objects.filter(action="IMPORT_FAILED", entity_id=str(batch.id)).count(),
            0,
        )

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=500, STALE_IMPORT_AGE_MINUTES=5)
    def test_recover_stale_processing_batch_uses_fresh_db_username_for_attribution(self) -> None:
        """Stale in-memory username is ignored; fresh DB username is used in batch reason and AuditLog."""
        batch = self._create_stale_batch("fresh-attr")
        stale_admin = User.objects.get(pk=self.admin.pk)
        self.assertEqual(stale_admin.username, "imp_sec_admin")

        User.objects.filter(pk=self.admin.pk).update(username="imp_sec_admin_renamed")

        recovered = recover_stale_processing_batch(
            batch_id=batch.id,
            acting_admin=stale_admin,
            reason="Fresh actor attribution check",
        )
        self.assertEqual(recovered.import_status, ImportBatch.ImportStatus.FAILED)

        audit = AuditLog.objects.get(action="IMPORT_FAILED", entity_id=str(batch.id))
        self.assertEqual(audit.user_id, self.admin.id)
        self.assertIn("imp_sec_admin_renamed", audit.description)
        self.assertIn("imp_sec_admin_renamed", audit.metadata["reason"])
        self.assertNotIn("admin 'imp_sec_admin')", audit.metadata["reason"])

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=150, STALE_IMPORT_AGE_MINUTES=5)
    def test_recover_stale_processing_batch_actor_lock_timeout_returns_409_without_side_effects(
        self,
    ) -> None:
        """Contention on acting_admin's users row raises ImportBatchRecoveryConflictError (409)."""
        batch = self._create_stale_batch("actor-lock")

        conn_params = connection.get_connection_params()
        with psycopg.connect(**conn_params, autocommit=False) as lock_conn:
            try:
                with lock_conn.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM users WHERE id = %s FOR UPDATE",
                        [self.admin.id],
                    )
                    self.assertIsNotNone(cur.fetchone())

                with self.assertRaises(ImportBatchRecoveryConflictError) as ctx:
                    recover_stale_processing_batch(
                        batch_id=batch.id,
                        acting_admin=self.admin,
                        reason="Actor lock timeout test",
                    )
                self.assertEqual(ctx.exception.status_code, status.HTTP_409_CONFLICT)
            finally:
                lock_conn.rollback()

        batch.refresh_from_db()
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.PROCESSING)
        self.assertEqual(
            AuditLog.objects.filter(action="IMPORT_FAILED", entity_id=str(batch.id)).count(),
            0,
        )


class BusinessTransactionCsvImportTests(APITestCase):
    """Comprehensive tests for Business Transactions CSV ingestion, validation, lifecycle, and security."""

    CSV_HEADER = "business_transaction_id,order_id,amount,currency,payment_status,transaction_date"

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="bus_csv_admin",
            email="bus_csv_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="bus_csv_fin",
            email="bus_csv_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_user = User.objects.create_user(
            username="bus_csv_inactive",
            email="bus_csv_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.fin_token = Token.objects.create(user=self.finance)
        self.inactive_token = Token.objects.create(user=self.inactive_user)
        self.upload_url = reverse("import-business-transactions")

    def _upload_csv(
        self,
        csv_text: str,
        *,
        filename: str = "business.csv",
        token: Token | None = None,
        extra_data: dict | None = None,
    ):
        if token is not None:
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        uploaded = SimpleUploadedFile(filename, csv_text.encode("utf-8"), content_type="text/csv")
        payload: dict = {"file": uploaded}
        if extra_data:
            payload.update(extra_data)
        return self.client.post(self.upload_url, data=payload, format="multipart")

    def _upload_and_drain(
        self,
        csv_text: str,
        *,
        filename: str = "business.csv",
        token: Token | None = None,
    ):
        from apps.imports.worker_services import drain_queued_import_jobs

        enqueue_res = self._upload_csv(csv_text, filename=filename, token=token)
        if enqueue_res.status_code != status.HTTP_202_ACCEPTED:
            return enqueue_res
        drain_queued_import_jobs(worker_id="test-bus-worker")
        poll_res = self.client.get(enqueue_res.data["status_url"])
        self.assertEqual(poll_res.status_code, status.HTTP_200_OK, poll_res.data)
        summary_res = self.client.get(reverse("import-batch-results", args=[enqueue_res.data["batch_id"]]))
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK, summary_res.data)
        hydrated = dict(poll_res.data)
        hydrated["transactions_created"] = hydrated.get("successful_records", 0)
        hydrated["errors"] = hydrated.get("error_summary", [])
        hydrated["warning"] = summary_res.data.get("warning")
        poll_res.data = hydrated
        return poll_res

    def test_security_rbac_inactive_user_and_mass_assignment_blocked(self) -> None:
        """Unauthenticated/inactive get 401; VIEWER gets 403; multipart/CSV mass assignment gets 400."""
        valid_csv = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-SEC-1,ORD-SEC-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )

        # Unauthenticated -> 401
        self.client.credentials()
        self.assertEqual(self._upload_csv(valid_csv).status_code, status.HTTP_401_UNAUTHORIZED)

        # Inactive token user -> 401
        self.assertEqual(
            self._upload_csv(valid_csv, token=self.inactive_token).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Disallowed role -> 403
        viewer = SimpleNamespace(
            pk=999999,
            username="csv_viewer",
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
        )
        self.client.force_authenticate(user=viewer)
        self.assertEqual(self._upload_csv(valid_csv).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=None)

        # Mass-assignment / unknown multipart fields -> 400 before creating batch
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        for bad_field in (
            {"created_by": str(self.admin.id)},
            {"import_batch": "999"},
            {"import_batch_id": "999"},
            {"id": "12345"},
            {"unknown_flag": "true"},
        ):
            res = self._upload_csv(valid_csv, extra_data=bad_field)
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(BusinessTransaction.objects.count(), 0)

        # Mass-assignment CSV headers (created_by / import_batch / id) -> 400 + batch FAILED + 0 rows
        for extra_col in ("created_by", "import_batch", "id"):
            bad_header_csv = "\n".join(
                [
                    f"{self.CSV_HEADER},{extra_col}",
                    "BUS-MA-1,ORD-MA-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z,999",
                ]
            )
            res = self._upload_csv(bad_header_csv, filename=f"ma_{extra_col}.csv")
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(BusinessTransaction.objects.count(), 0)

    def test_upload_serializer_rejects_missing_invalid_empty_file_and_unexpected_fields(self) -> None:
        """BusinessTransactionCsvUploadSerializer validates required FileField before importer runs."""
        ok_file = SimpleUploadedFile("ok.csv", b"a,b\n1,2\n", content_type="text/csv")
        empty_file = SimpleUploadedFile("empty.csv", b"", content_type="text/csv")

        for bad_data, expected_key in (
            ({}, "file"),
            ({"file": None}, "file"),
            ({"file": "not-an-uploaded-file"}, "file"),
            ({"file": empty_file}, "file"),
            ({"file": ok_file, "created_by": "1"}, "non_field_errors"),
        ):
            ser = BusinessTransactionCsvUploadSerializer(data=bad_data)
            self.assertFalse(ser.is_valid())
            self.assertIn(expected_key, ser.errors)

        valid_ser = BusinessTransactionCsvUploadSerializer(data={"file": ok_file})
        self.assertTrue(valid_ser.is_valid(), valid_ser.errors)
        self.assertIs(valid_ser.validated_data["file"], ok_file)

        # Endpoint rejects missing/invalid/empty/extra fields at serializer layer before enqueue call
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        with patch("apps.imports.views.enqueue_csv_import") as mock_importer:
            for bad_payload in (
                {},
                {"file": "not-an-uploaded-file"},
                {"file": SimpleUploadedFile("empty_api.csv", b"", content_type="text/csv")},
                {
                    "file": SimpleUploadedFile("ok_api.csv", b"a\n1\n", content_type="text/csv"),
                    "import_batch": "999",
                },
            ):
                res = self.client.post(self.upload_url, data=bad_payload, format="multipart")
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
            mock_importer.assert_not_called()

    def test_file_and_csv_structure_validation_rejections(self) -> None:
        """Missing, wrong extension, empty, oversized, bad UTF-8, binary, and invalid headers fail cleanly."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        # Missing file
        self.assertEqual(self.client.post(self.upload_url, {}, format="multipart").status_code, status.HTTP_400_BAD_REQUEST)

        # Wrong extension
        txt_file = SimpleUploadedFile("bad.txt", b"a,b\n1,2\n", content_type="text/plain")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": txt_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Empty file (0 bytes) and whitespace-only file
        empty_file = SimpleUploadedFile("empty.csv", b"", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": empty_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        ws_file = SimpleUploadedFile("ws.csv", b"   \n\r\n ", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": ws_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Oversized file
        with override_settings(MAX_CSV_UPLOAD_SIZE_BYTES=128):
            big_csv = self.CSV_HEADER + "\n" + ("A" * 200)
            self.assertEqual(
                self._upload_csv(big_csv, filename="oversized.csv").status_code,
                status.HTTP_400_BAD_REQUEST,
            )

        # Invalid UTF-8 encoding
        bad_utf8 = SimpleUploadedFile("bad_enc.csv", b"\xff\xfe\xfd", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": bad_utf8}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Binary content (\x00 byte)
        binary_file = SimpleUploadedFile("binary.csv", b"col1,col2\x00\nval1,val2\n", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": binary_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # None of the file-level rejections should have created an ImportBatch
        self.assertEqual(ImportBatch.objects.count(), 0)

        # Structural rejections fail synchronously with 400 before staging any ImportBatch
        structural_cases = (
            ("missing_hdr.csv", "business_transaction_id,order_id,amount\nB1,O1,10.00\n"),
            ("extra_hdr.csv", f"{self.CSV_HEADER},extra_col\nB1,O1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z,x\n"),
            ("dup_hdr.csv", f"{self.CSV_HEADER},order_id\nB1,O1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z,O1\n"),
            ("blank_hdr.csv", "business_transaction_id,order_id,,currency,payment_status,transaction_date\nB1,O1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z\n"),
            ("headers_only.csv", f"{self.CSV_HEADER}\n"),
        )
        for fname, content in structural_cases:
            res = self._upload_csv(content, filename=fname)
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, fname)

        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(BusinessTransaction.objects.count(), 0)

    def test_all_rows_valid_lifecycle_audit_and_duplicate_upload_409(self) -> None:
        """All-valid CSV imports COMPLETED batch, exact attribution, audit logs, and blocks dup upload."""
        csv_body = "\n".join(
            [
                "\ufeff" + self.CSV_HEADER,
                "BUS-001,ORD-001,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "BUS-002,ORD-002,250.500,USD,FAILED,2026-12-01T11:30:00+05:30",
                "BUS-003,ORD-003,150,INR,PENDING,2026-12-01T12:30:00Z",
            ]
        )
        res = self._upload_and_drain(csv_body, filename="valid_bus.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["source_type"], ImportBatch.SourceType.BUSINESS)
        self.assertEqual(res.data["file_name"], "valid_bus.csv")
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["total_records"], 3)
        self.assertEqual(res.data["successful_records"], 3)
        self.assertEqual(res.data["failed_records"], 0)
        self.assertEqual(res.data["transactions_created"], 3)
        self.assertTrue(res.data["is_eligible_for_reconciliation"])
        self.assertEqual(res.data["errors"], [])

        batch = ImportBatch.objects.get(pk=res.data["batch_id"])
        self.assertEqual(batch.uploaded_by_id, self.finance.id)
        txns = BusinessTransaction.objects.filter(import_batch=batch).order_by("business_transaction_id")
        self.assertEqual(txns.count(), 3)
        for txn in txns:
            self.assertEqual(txn.created_by_id, self.finance.id)
            self.assertEqual(txn.import_batch_id, batch.id)
        self.assertEqual(txns.get(business_transaction_id="BUS-002").amount, Decimal("250.50"))
        self.assertEqual(txns.get(business_transaction_id="BUS-003").amount, Decimal("150.00"))

        self.assertEqual(AuditLog.objects.filter(action="IMPORT_STARTED", entity_id=str(batch.id)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="IMPORT_COMPLETED", entity_id=str(batch.id)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="BUSINESS_TRANSACTION_IMPORTED", entity_id=str(batch.id)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="BUSINESS_TRANSACTION_CREATED").count(), 3)

        # Batch results endpoint also reflects summary accurately
        summary_res = self.client.get(reverse("import-batch-results", args=[batch.id]))
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertTrue(summary_res.data["is_eligible_for_reconciliation"])

        # Duplicate COMPLETED upload returns 409 and records IMPORT_DUPLICATE_REJECTED
        dup_res = self._upload_csv(csv_body, filename="valid_bus.csv", token=self.fin_token)
        self.assertEqual(dup_res.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_DUPLICATE_REJECTED").exists())

    def test_field_validation_duplicates_partial_zero_success_and_error_capping(self) -> None:
        """Exhaustive row field validation, DB/in-CSV duplicates, 0-success FAILED, and partial COMPLETED."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        # Seed existing DB record to test existing order_id and existing business_transaction_id
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-EXIST",
            order_id="ORD-EXIST",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            created_by=self.admin,
        )

        # Zero-success CSV exercising every required invalid field, bad row structure, and DB duplicate
        zero_success_csv = "\n".join(
            [
                self.CSV_HEADER,
                ",ORD-V1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # blank txn id
                "BUS-V2,,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # blank order id
                "BUS-V3,ORD-V3,not_num,INR,SUCCESS,2026-12-01T10:30:00Z",  # invalid amount
                "BUS-V4,ORD-V4,0.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # zero amount
                "BUS-V5,ORD-V5,-5.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # negative amount
                "BUS-V6,ORD-V6,NaN,INR,SUCCESS,2026-12-01T10:30:00Z",  # NaN
                "BUS-V7,ORD-V7,Infinity,INR,SUCCESS,2026-12-01T10:30:00Z",  # Infinity
                "BUS-V8,ORD-V8,10.555,INR,SUCCESS,2026-12-01T10:30:00Z",  # >2 decimals
                "BUS-V9,ORD-V9,10.00,EUR,SUCCESS,2026-12-01T10:30:00Z",  # unsupported currency
                "BUS-V10,ORD-V10,10.00,INR,REFUNDED,2026-12-01T10:30:00Z",  # invalid status
                "BUS-V11,ORD-V11,10.00,INR,SUCCESS,not-a-date",  # invalid datetime
                "BUS-V12,ORD-V12,10.00,INR,SUCCESS,2026-12-01T10:30:00",  # naive datetime
                "BUS-V13,ORD-EXIST,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # existing DB order_id
                "BUS-EXIST,ORD-V14,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # existing DB business_txn_id
                "BUS-V15,ORD-V15,10.00",  # incorrect column count
                ",,,,,",  # empty row
            ]
        )
        zero_res = self._upload_and_drain(zero_success_csv, filename="zero_success.csv")
        self.assertEqual(zero_res.data["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(zero_res.data["total_records"], 16)
        self.assertEqual(zero_res.data["successful_records"], 0)
        self.assertEqual(zero_res.data["failed_records"], 16)
        self.assertEqual(zero_res.data["transactions_created"], 0)
        self.assertFalse(zero_res.data["is_eligible_for_reconciliation"])
        self.assertEqual(len(zero_res.data["errors"]), 16)
        self.assertEqual(BusinessTransaction.objects.count(), 1)

        # Partial import: valid rows + in-CSV duplicate order_id + in-CSV duplicate txn_id + invalid rows
        partial_csv = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-P1,ORD-P1,120.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "BUS-P2,ORD-P1,130.00,INR,SUCCESS,2026-12-01T10:35:00Z",  # dup order_id in CSV
                "BUS-P1,ORD-P2,140.00,USD,PENDING,2026-12-01T10:40:00Z",  # dup txn_id in CSV
                "BUS-P3,ORD-P3,200.00,USD,FAILED,2026-12-01T10:45:00Z",  # valid
                "BUS-P4,ORD-P4,0.00,INR,SUCCESS,2026-12-01T10:50:00Z",  # invalid
            ]
        )
        part_res = self._upload_and_drain(partial_csv, filename="partial_bus.csv")
        self.assertEqual(part_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(part_res.data["total_records"], 5)
        self.assertEqual(part_res.data["successful_records"], 2)
        self.assertEqual(part_res.data["failed_records"], 3)
        self.assertEqual(part_res.data["transactions_created"], 2)
        self.assertTrue(part_res.data["is_eligible_for_reconciliation"])
        self.assertIsNotNone(part_res.data["warning"])
        self.assertTrue(BusinessTransaction.objects.filter(business_transaction_id="BUS-P1", order_id="ORD-P1").exists())
        self.assertTrue(BusinessTransaction.objects.filter(business_transaction_id="BUS-P3", order_id="ORD-P3").exists())

        # Bounded error details capped at settings.MAX_IMPORT_ERROR_DETAILS (20)
        cap_rows = [self.CSV_HEADER, "BUS-CAP-OK,ORD-CAP-OK,10.00,INR,SUCCESS,2026-12-01T10:30:00Z"]
        for i in range(25):
            cap_rows.append(f"BUS-CAP-{i},ORD-CAP-{i},-1.00,INR,SUCCESS,2026-12-01T10:30:00Z")
        cap_res = self._upload_and_drain("\n".join(cap_rows), filename="cap_bus.csv")
        self.assertEqual(cap_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(cap_res.data["failed_records"], 25)
        self.assertEqual(len(cap_res.data["errors"]), settings.MAX_IMPORT_ERROR_DETAILS)

    def test_unexpected_db_or_audit_failure_rolls_back_batch_and_allows_retry(self) -> None:
        """Persistence crash, row AuditLog failure, or batch AuditLog failure rolls back all rows and marks FAILED."""
        csv_two = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-RB-1,ORD-RB-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "BUS-RB-2,ORD-RB-2,200.00,USD,SUCCESS,2026-12-01T11:30:00Z",
            ]
        )
        orig_bulk_create = BusinessTransaction.objects.bulk_create
        counter = {"n": 0}

        def _crash_second_bulk_create(objs, *args, **kwargs):
            counter["n"] += 1
            if counter["n"] == 2:
                raise DatabaseError("simulated DB failure on row 2")
            return orig_bulk_create(objs, *args, **kwargs)

        from apps.payments.business_import_services import import_business_transactions_csv

        with (
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 1),
            patch.object(BusinessTransaction.objects, "bulk_create", side_effect=_crash_second_bulk_create),
        ):
            with self.assertRaises(DatabaseError):
                import_business_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("crash_bus.csv", csv_two.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(BusinessTransaction.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BUSINESS_TRANSACTION_CREATED").count(), 0)
        failed_batch = ImportBatch.objects.get(file_name="crash_bus.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        # Retry exact same CSV after crash resolves -> 202 Accepted + worker COMPLETED, keeping old FAILED batch
        retry_res = self._upload_and_drain(csv_two, filename="crash_bus.csv", token=self.fin_token)
        self.assertEqual(retry_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(BusinessTransaction.objects.count(), 2)
        self.assertEqual(ImportBatch.objects.filter(file_name="crash_bus.csv").count(), 2)

        # Failure persisting row-level BUSINESS_TRANSACTION_CREATED bulk AuditLogs on chunk 2 rolls back chunk 1 too
        csv_row_audit = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-AUD-1,ORD-AUD-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "BUS-AUD-2,ORD-AUD-2,110.00,INR,SUCCESS,2026-12-01T10:35:00Z",
            ]
        )
        orig_audit_create = AuditLog.objects.create
        orig_audit_bulk_create = AuditLog.objects.bulk_create
        created_counter = {"n": 0}

        def _fail_second_row_audit_bulk(objs, *args, **kwargs):
            created_counter["n"] += 1
            if created_counter["n"] == 2:
                raise RuntimeError("simulated row AuditLog failure")
            return orig_audit_bulk_create(objs, *args, **kwargs)

        with (
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 1),
            patch("apps.users.audit_services.AuditLog.objects.bulk_create", side_effect=_fail_second_row_audit_bulk),
        ):
            with self.assertRaises(RuntimeError):
                import_business_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("row_audit_fail.csv", csv_row_audit.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(BusinessTransaction.objects.filter(order_id__in=["ORD-AUD-1", "ORD-AUD-2"]).exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="row_audit_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

        # Failure persisting batch-level BUSINESS_TRANSACTION_IMPORTED AuditLog rolls back entire batch
        csv_end_audit = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-END-1,ORD-END-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )

        def _fail_end_audit(**kwargs):
            if kwargs.get("action") == "BUSINESS_TRANSACTION_IMPORTED":
                raise RuntimeError("simulated batch-end AuditLog failure")
            return orig_audit_create(**kwargs)

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_end_audit):
            with self.assertRaises(RuntimeError):
                import_business_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("end_audit_fail.csv", csv_end_audit.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(BusinessTransaction.objects.filter(order_id="ORD-END-1").exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="end_audit_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_duplicate_lookup_query_count_remains_o1_across_batch_sizes(self) -> None:
        """
        Total SELECT query counts stay constant within the preload chunk size: zero per-row FK
        or CheckConstraint SELECTs, exactly 2 bulk IN queries, and exact chunk boundaries.
        """
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        small_rows = [
            self.CSV_HEADER,
            *[
                f"BUS-Q-S-{i},ORD-Q-S-{i},10.00,INR,SUCCESS,2026-12-01T10:30:00Z"
                for i in range(3)
            ],
        ]
        large_rows = [
            self.CSV_HEADER,
            *[
                f"BUS-Q-L-{i},ORD-Q-L-{i},10.00,INR,SUCCESS,2026-12-01T10:30:00Z"
                for i in range(25)
            ],
        ]

        from apps.payments.business_import_services import import_business_transactions_csv

        def _measure_bus_upload(csv_text: str, fname: str) -> tuple[int, dict[str, int]]:
            with CaptureQueriesContext(connection) as ctx:
                res = import_business_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile(fname, csv_text.encode("utf-8"), content_type="text/csv"),
                )
            self.assertEqual(res["import_status"], ImportBatch.ImportStatus.COMPLETED, res)
            selects = [q["sql"] for q in ctx if q["sql"].lstrip().startswith("SELECT")]
            select_tables: dict[str, int] = {}
            for sql in selects:
                if 'FROM "' in sql:
                    tbl = sql.split('FROM "', 1)[1].split('"', 1)[0]
                elif 'COALESCE(' in sql or '1 AS "_check"' in sql:
                    tbl = "<check_constraint>"
                else:
                    tbl = "<other>"
                select_tables[tbl] = select_tables.get(tbl, 0) + 1
            return len(selects), select_tables

        small_select_count, small_tables = _measure_bus_upload("\n".join(small_rows), "small_q.csv")
        large_select_count, large_tables = _measure_bus_upload("\n".join(large_rows), "large_q.csv")

        for tbls in (small_tables, large_tables):
            self.assertEqual(tbls.get("business_transactions"), 2)
            self.assertEqual(tbls.get("<check_constraint>", 0), 0)
            self.assertEqual(tbls.get("import_batches", 0), 2)
        self.assertEqual(small_tables.get("users"), large_tables.get("users"))
        self.assertEqual(small_select_count, large_select_count)

        # Chunk boundary verification (_DUPLICATE_LOOKUP_CHUNK_SIZE=2 over 5 distinct rows -> 3+3=6 IN queries)
        chunk_rows = [
            self.CSV_HEADER,
            *[
                f"BUS-CHK-{i},ORD-CHK-{i},10.00,INR,SUCCESS,2026-12-01T10:30:00Z"
                for i in range(5)
            ],
        ]
        with patch("apps.payments.transaction_import_services._DUPLICATE_LOOKUP_CHUNK_SIZE", 2):
            with CaptureQueriesContext(connection) as chunk_ctx:
                chunk_res = import_business_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bus_chunk2.csv", "\n".join(chunk_rows).encode("utf-8"), content_type="text/csv"),
                )
        self.assertEqual(chunk_res["import_status"], ImportBatch.ImportStatus.COMPLETED)
        bus_chunk_selects = [
            q["sql"]
            for q in chunk_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "business_transactions"' in q["sql"]
        ]
        self.assertEqual(len(bus_chunk_selects), 6)

    def test_oversized_identifiers_excluded_from_preload_and_rejected_at_row_level(self) -> None:
        """
        Identifiers >100 chars are excluded from preload IN queries while preserving partial valid
        siblings; when all IDs are oversized, zero transaction-table preload SELECTs execute.
        """
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        long_txn_id = "B" * 101
        long_order_id = "O" * 101

        mixed_csv = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-OVR-OK1,ORD-OVR-OK1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                f"{long_txn_id},ORD-OVR-BADTXN,20.00,INR,SUCCESS,2026-12-01T10:31:00Z",
                f"BUS-OVR-BADORD,{long_order_id},30.00,USD,SUCCESS,2026-12-01T10:32:00Z",
                "BUS-OVR-OK2,ORD-OVR-OK2,40.00,USD,PENDING,2026-12-01T10:33:00Z",
            ]
        )
        from apps.payments.business_import_services import import_business_transactions_csv

        with CaptureQueriesContext(connection) as mixed_ctx:
            mixed_res = import_business_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bus_oversized_mixed.csv", mixed_csv.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(mixed_res["import_status"], ImportBatch.ImportStatus.COMPLETED, mixed_res)
        self.assertEqual(mixed_res["successful_records"], 2)
        self.assertEqual(mixed_res["failed_records"], 2)
        self.assertTrue(any("must not exceed 100 characters." in e["error"] for e in mixed_res["errors"]))
        self.assertTrue(BusinessTransaction.objects.filter(order_id="ORD-OVR-OK1").exists())
        self.assertTrue(BusinessTransaction.objects.filter(order_id="ORD-OVR-OK2").exists())

        mixed_preload_sql = [
            q["sql"]
            for q in mixed_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "business_transactions"' in q["sql"]
        ]
        self.assertEqual(len(mixed_preload_sql), 2)
        for sql in mixed_preload_sql:
            self.assertNotIn(long_txn_id, sql)
            self.assertNotIn(long_order_id, sql)

        # When all candidate IDs are oversized, zero transaction-table preload SELECTs execute
        all_oversized_csv = "\n".join(
            [
                self.CSV_HEADER,
                f"{long_txn_id},{long_order_id},10.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                f"{'X' * 105},{'Y' * 105},20.00,USD,FAILED,2026-12-01T10:31:00Z",
            ]
        )
        with CaptureQueriesContext(connection) as empty_ctx:
            all_bad_res = import_business_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bus_all_oversized.csv", all_oversized_csv.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(all_bad_res["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(all_bad_res["failed_records"], 2)
        self.assertTrue(all("must not exceed 100 characters." in e["error"] for e in all_bad_res["errors"]))
        bus_preload_on_all_bad = [
            q["sql"]
            for q in empty_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "business_transactions"' in q["sql"]
        ]
        self.assertEqual(len(bus_preload_on_all_bad), 0)


class BusinessTransactionCsvConcurrencyAndRecoveryTests(APITransactionTestCase):
    """Verify PostgreSQL savepoint UniqueViolation isolation, stale-batch recovery, and reconciliation."""

    CSV_HEADER = "business_transaction_id,order_id,amount,currency,payment_status,transaction_date"

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="bus_conc_admin",
            email="bus_conc_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="bus_conc_fin",
            email="bus_conc_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.fin_token = Token.objects.create(user=self.finance)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        self.upload_url = reverse("import-business-transactions")

    def test_concurrent_unique_constraint_conflict_rolled_back_to_savepoint_only(self) -> None:
        """Real PostgreSQL UniqueViolation inside a row savepoint rejects only that row, preserving siblings."""
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-RACE-1",
            order_id="ORD-RACE-1",
            amount=Decimal("25.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            created_by=self.admin,
        )
        csv_body = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-OK-BEFORE,ORD-OK-BEFORE,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "BUS-NEW-DUP-ORD,ORD-RACE-1,50.00,INR,SUCCESS,2026-12-01T10:05:00Z",
                "BUS-RACE-1,ORD-NEW-DUP-TXN,60.00,INR,SUCCESS,2026-12-01T10:10:00Z",
                "BUS-OK-AFTER,ORD-OK-AFTER,200.00,USD,PENDING,2026-12-01T10:15:00Z",
            ]
        )
        uploaded = SimpleUploadedFile("race_unique.csv", csv_body.encode("utf-8"), content_type="text/csv")

        from apps.payments.business_import_services import import_business_transactions_csv

        # Bypass bulk precheck to force real DB UniqueViolation inside row savepoints
        with patch(
            "apps.payments.business_import_services._fetch_existing_field_values",
            return_value=set(),
        ):
            res = import_business_transactions_csv(user=self.finance, uploaded_file=uploaded)

        self.assertEqual(res["import_status"], ImportBatch.ImportStatus.COMPLETED, res)
        self.assertEqual(res["successful_records"], 2)
        self.assertEqual(res["failed_records"], 2)
        self.assertEqual(res["transactions_created"], 2)
        self.assertTrue(BusinessTransaction.objects.filter(order_id="ORD-OK-BEFORE").exists())
        self.assertTrue(BusinessTransaction.objects.filter(order_id="ORD-OK-AFTER").exists())

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=2000, STALE_IMPORT_AGE_MINUTES=5)
    def test_paused_business_import_after_admin_stale_recovery_aborts_with_409_and_blocks_linked_recovery(
        self,
    ) -> None:
        """Stale recovery interacts cleanly with BUSINESS batches: aborts paused worker with 409; blocks when linked."""
        csv_body = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-STALE-1,ORD-STALE-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )
        csv_hash = hashlib.sha256(csv_body.encode("utf-8")).hexdigest()
        original_select_for_update = ImportBatch.objects.select_for_update
        hook_state = {"triggered": False, "recovery_status": None, "thread_error": None}

        def _recover_on_thread() -> None:
            try:
                batch_obj = ImportBatch.objects.get(
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_hash=csv_hash,
                    import_status=ImportBatch.ImportStatus.PROCESSING,
                )
                ImportBatch.objects.filter(pk=batch_obj.pk).update(
                    uploaded_at=dj_timezone.now() - timedelta(minutes=10)
                )
                admin_client = APIClient()
                admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
                rec_res = admin_client.post(
                    reverse("import-batch-mark-failed", args=[batch_obj.id]),
                    {"reason": "Stale BUSINESS recovery check"},
                    format="json",
                )
                hook_state["recovery_status"] = rec_res.status_code
            except Exception as exc:  # pragma: no cover
                hook_state["thread_error"] = exc
            finally:
                connections.close_all()

        def _paused_select_for_update(*args, **kwargs):
            if not hook_state["triggered"]:
                hook_state["triggered"] = True
                t = threading.Thread(target=_recover_on_thread)
                t.start()
                t.join(timeout=10)
            return original_select_for_update(*args, **kwargs)

        from apps.payments.business_import_services import import_business_transactions_csv
        from apps.payments.settlement_services import StaleImportAbortedError

        uploaded = SimpleUploadedFile("paused_bus.csv", csv_body.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.business_import_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_select_for_update,
        ):
            with self.assertRaises(StaleImportAbortedError):
                import_business_transactions_csv(user=self.finance, uploaded_file=uploaded)

        self.assertIsNone(hook_state["thread_error"])
        self.assertEqual(hook_state["recovery_status"], status.HTTP_200_OK)
        self.assertFalse(BusinessTransaction.objects.filter(order_id="ORD-STALE-1").exists())

        # Linked BusinessTransaction blocks Admin stale recovery -> 409 Conflict
        linked_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="linked_bus.csv",
            file_hash=hashlib.sha256(b"linked-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        ImportBatch.objects.filter(pk=linked_batch.pk).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=10)
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-LINKED-BLK",
            order_id="ORD-LINKED-BLK",
            amount=Decimal("40.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            import_batch=linked_batch,
            created_by=self.finance,
        )
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        blk_res = admin_client.post(
            reverse("import-batch-mark-failed", args=[linked_batch.id]),
            {},
            format="json",
        )
        self.assertEqual(blk_res.status_code, status.HTTP_409_CONFLICT)

    def test_completed_business_csv_batch_participates_in_reconciliation(self) -> None:
        """Eligible COMPLETED BUSINESS CSV batch is picked up cleanly by reconciliation."""
        from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
        from apps.reconciliation.services import trigger_reconciliation

        csv_body = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-REC-E2E-1,ORD-REC-E2E-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )
        from apps.imports.worker_services import drain_queued_import_jobs

        uploaded = SimpleUploadedFile("e2e_rec_bus.csv", csv_body.encode("utf-8"), content_type="text/csv")
        upload_res = self.client.post(self.upload_url, {"file": uploaded}, format="multipart")
        self.assertEqual(upload_res.status_code, status.HTTP_202_ACCEPTED, upload_res.data)
        drain_queued_import_jobs(worker_id="bus-rec-e2e-worker")
        poll_res = self.client.get(upload_res.data["status_url"])
        self.assertEqual(poll_res.status_code, status.HTTP_200_OK, poll_res.data)
        self.assertTrue(poll_res.data["is_eligible_for_reconciliation"])

        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-REC-E2E-1",
            order_id="ORD-REC-E2E-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 10, 31, tzinfo=timezone.utc),
            created_by=self.finance,
        )

        run = trigger_reconciliation(user=self.finance)
        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(run.business_batch_count, 1)
        result = ReconciliationResult.objects.get(reconciliation_run=run, order_id="ORD-REC-E2E-1")
        self.assertEqual(result.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(result.business_transaction.import_batch_id, upload_res.data["batch_id"])


class GatewayTransactionCsvImportTests(APITestCase):
    """Comprehensive tests for Gateway Transactions CSV ingestion, validation, lifecycle, and security."""

    CSV_HEADER = "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date"

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="gw_csv_admin",
            email="gw_csv_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="gw_csv_fin",
            email="gw_csv_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_user = User.objects.create_user(
            username="gw_csv_inactive",
            email="gw_csv_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.fin_token = Token.objects.create(user=self.finance)
        self.inactive_token = Token.objects.create(user=self.inactive_user)
        self.upload_url = reverse("import-gateway-transactions")

    def _upload_csv(
        self,
        csv_text: str,
        *,
        filename: str = "gateway.csv",
        token: Token | None = None,
        extra_data: dict | None = None,
    ):
        if token is not None:
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        uploaded = SimpleUploadedFile(filename, csv_text.encode("utf-8"), content_type="text/csv")
        payload: dict = {"file": uploaded}
        if extra_data:
            payload.update(extra_data)
        return self.client.post(self.upload_url, data=payload, format="multipart")

    def _upload_and_drain(
        self,
        csv_text: str,
        *,
        filename: str = "gateway.csv",
        token: Token | None = None,
    ):
        from apps.imports.worker_services import drain_queued_import_jobs

        enqueue_res = self._upload_csv(csv_text, filename=filename, token=token)
        if enqueue_res.status_code != status.HTTP_202_ACCEPTED:
            return enqueue_res
        drain_queued_import_jobs(worker_id="test-gw-worker")
        poll_res = self.client.get(enqueue_res.data["status_url"])
        self.assertEqual(poll_res.status_code, status.HTTP_200_OK, poll_res.data)
        summary_res = self.client.get(reverse("import-batch-results", args=[enqueue_res.data["batch_id"]]))
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK, summary_res.data)
        hydrated = dict(poll_res.data)
        hydrated["transactions_created"] = hydrated.get("successful_records", 0)
        hydrated["errors"] = hydrated.get("error_summary", [])
        hydrated["warning"] = summary_res.data.get("warning")
        poll_res.data = hydrated
        return poll_res

    def test_security_rbac_admin_finance_and_mass_assignment_blocked(self) -> None:
        """Unauthenticated/inactive get 401; disallowed role gets 403; ADMIN/FINANCE succeed; extra fields blocked."""
        valid_csv_fin = "\n".join(
            [
                self.CSV_HEADER,
                "GW-SEC-FIN-1,ORD-GW-SEC-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )
        valid_csv_admin = "\n".join(
            [
                self.CSV_HEADER,
                "GW-SEC-ADM-1,ORD-GW-SEC-2,200.00,USD,SUCCESS,2026-12-01T11:30:00Z",
            ]
        )

        # Unauthenticated -> 401
        self.client.credentials()
        self.assertEqual(self._upload_csv(valid_csv_fin).status_code, status.HTTP_401_UNAUTHORIZED)

        # Inactive token user -> 401
        self.assertEqual(
            self._upload_csv(valid_csv_fin, token=self.inactive_token).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Unauthorized role -> 403
        viewer = SimpleNamespace(
            pk=999999,
            username="gw_csv_viewer",
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
        )
        self.client.force_authenticate(user=viewer)
        self.assertEqual(self._upload_csv(valid_csv_fin).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=None)
        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(GatewayTransaction.objects.count(), 0)

        # Mass-assignment / unknown multipart fields -> 400 with zero DB writes
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        for bad_field in (
            {"created_by": str(self.admin.id)},
            {"import_batch": "999"},
            {"import_batch_id": "999"},
            {"id": "12345"},
            {"unknown_flag": "true"},
        ):
            res = self._upload_csv(valid_csv_fin, extra_data=bad_field)
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(GatewayTransaction.objects.count(), 0)

        # Mass-assignment CSV headers (created_by / import_batch / id) -> 400 + 0 rows created
        for extra_col in ("created_by", "import_batch", "id"):
            bad_header_csv = "\n".join(
                [
                    f"{self.CSV_HEADER},{extra_col}",
                    "GW-MA-1,ORD-GW-MA-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z,999",
                ]
            )
            res = self._upload_csv(bad_header_csv, filename=f"gw_ma_{extra_col}.csv")
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(GatewayTransaction.objects.count(), 0)

        # ADMIN and FINANCE uploads both accept async (202) and complete via worker
        fin_res = self._upload_and_drain(valid_csv_fin, filename="gw_fin_ok.csv", token=self.fin_token)
        self.assertEqual(fin_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        admin_res = self._upload_and_drain(valid_csv_admin, filename="gw_admin_ok.csv", token=self.admin_token)
        self.assertEqual(admin_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(GatewayTransaction.objects.count(), 2)

    def test_upload_serializer_rejects_missing_invalid_empty_file_and_unexpected_fields(self) -> None:
        """GatewayTransactionCsvUploadSerializer validates required FileField before importer runs."""
        ok_file = SimpleUploadedFile("gw_ok.csv", b"a,b\n1,2\n", content_type="text/csv")
        empty_file = SimpleUploadedFile("gw_empty.csv", b"", content_type="text/csv")

        for bad_data, expected_key in (
            ({}, "file"),
            ({"file": None}, "file"),
            ({"file": "not-an-uploaded-file"}, "file"),
            ({"file": empty_file}, "file"),
            ({"file": ok_file, "created_by": "1"}, "non_field_errors"),
        ):
            ser = GatewayTransactionCsvUploadSerializer(data=bad_data)
            self.assertFalse(ser.is_valid())
            self.assertIn(expected_key, ser.errors)

        valid_ser = GatewayTransactionCsvUploadSerializer(data={"file": ok_file})
        self.assertTrue(valid_ser.is_valid(), valid_ser.errors)
        self.assertIs(valid_ser.validated_data["file"], ok_file)

        # Endpoint rejects invalid serializer payloads before calling gateway enqueue service
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        with patch("apps.imports.views.enqueue_csv_import") as mock_importer:
            for bad_payload in (
                {},
                {"file": "not-an-uploaded-file"},
                {"file": SimpleUploadedFile("gw_empty_api.csv", b"", content_type="text/csv")},
                {
                    "file": SimpleUploadedFile("gw_ok_api.csv", b"a\n1\n", content_type="text/csv"),
                    "import_batch": "999",
                },
            ):
                res = self.client.post(self.upload_url, data=bad_payload, format="multipart")
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
            mock_importer.assert_not_called()

    def test_file_and_csv_structure_validation_rejections(self) -> None:
        """Missing, wrong extension, empty, oversized, bad UTF-8, binary, and invalid headers fail cleanly."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        self.assertEqual(self.client.post(self.upload_url, {}, format="multipart").status_code, status.HTTP_400_BAD_REQUEST)

        txt_file = SimpleUploadedFile("gw_bad.txt", b"a,b\n1,2\n", content_type="text/plain")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": txt_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        empty_file = SimpleUploadedFile("gw_empty.csv", b"", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": empty_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        ws_file = SimpleUploadedFile("gw_ws.csv", b"   \n\r\n ", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": ws_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        with override_settings(MAX_CSV_UPLOAD_SIZE_BYTES=128):
            big_csv = self.CSV_HEADER + "\n" + ("A" * 200)
            self.assertEqual(
                self._upload_csv(big_csv, filename="gw_oversized.csv").status_code,
                status.HTTP_400_BAD_REQUEST,
            )

        bad_utf8 = SimpleUploadedFile("gw_bad_enc.csv", b"\xff\xfe\xfd", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": bad_utf8}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        binary_file = SimpleUploadedFile("gw_binary.csv", b"col1,col2\x00\nval1,val2\n", content_type="text/csv")
        self.assertEqual(
            self.client.post(self.upload_url, {"file": binary_file}, format="multipart").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        self.assertEqual(ImportBatch.objects.count(), 0)

        structural_cases = (
            ("gw_missing_hdr.csv", "gateway_transaction_id,order_id,amount\nG1,O1,10.00\n"),
            ("gw_extra_hdr.csv", f"{self.CSV_HEADER},extra_col\nG1,O1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z,x\n"),
            ("gw_dup_hdr.csv", f"{self.CSV_HEADER},order_id\nG1,O1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z,O1\n"),
            ("gw_blank_hdr.csv", "gateway_transaction_id,order_id,,currency,payment_status,transaction_date\nG1,O1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z\n"),
            ("gw_headers_only.csv", f"{self.CSV_HEADER}\n"),
        )
        for fname, content in structural_cases:
            res = self._upload_csv(content, filename=fname)
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, fname)

        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(GatewayTransaction.objects.count(), 0)

    def test_all_rows_valid_lifecycle_audit_and_duplicate_upload_409(self) -> None:
        """All-valid Gateway CSV imports COMPLETED batch, exact attribution, audit logs, and blocks dup upload."""
        csv_body = "\n".join(
            [
                "\ufeff" + self.CSV_HEADER,
                "GW-001,ORD-GW-001,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "GW-002,ORD-GW-002,250.500,USD,FAILED,2026-12-01T11:30:00+05:30",
                "GW-003,ORD-GW-003,150,INR,PENDING,2026-12-01T12:30:00Z",
            ]
        )
        res = self._upload_and_drain(csv_body, filename="valid_gw.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data["source_type"], ImportBatch.SourceType.GATEWAY)
        self.assertEqual(res.data["file_name"], "valid_gw.csv")
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["total_records"], 3)
        self.assertEqual(res.data["successful_records"], 3)
        self.assertEqual(res.data["failed_records"], 0)
        self.assertEqual(res.data["transactions_created"], 3)
        self.assertTrue(res.data["is_eligible_for_reconciliation"])
        self.assertEqual(res.data["errors"], [])

        batch = ImportBatch.objects.get(pk=res.data["batch_id"])
        self.assertEqual(batch.uploaded_by_id, self.finance.id)
        txns = GatewayTransaction.objects.filter(import_batch=batch).order_by("gateway_transaction_id")
        self.assertEqual(txns.count(), 3)
        for txn in txns:
            self.assertEqual(txn.created_by_id, self.finance.id)
            self.assertEqual(txn.import_batch_id, batch.id)
        self.assertEqual(txns.get(gateway_transaction_id="GW-002").amount, Decimal("250.50"))
        self.assertEqual(txns.get(gateway_transaction_id="GW-003").amount, Decimal("150.00"))

        self.assertEqual(AuditLog.objects.filter(action="IMPORT_STARTED", entity_id=str(batch.id)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="IMPORT_COMPLETED", entity_id=str(batch.id)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="GATEWAY_TRANSACTION_IMPORTED", entity_id=str(batch.id)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="GATEWAY_TRANSACTION_CREATED").count(), 3)

        summary_res = self.client.get(reverse("import-batch-results", args=[batch.id]))
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertTrue(summary_res.data["is_eligible_for_reconciliation"])

        # Duplicate COMPLETED upload returns 409 and records IMPORT_DUPLICATE_REJECTED
        dup_res = self._upload_csv(csv_body, filename="valid_gw.csv", token=self.fin_token)
        self.assertEqual(dup_res.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_DUPLICATE_REJECTED").exists())

    def test_field_validation_duplicates_partial_zero_success_and_error_capping(self) -> None:
        """Exhaustive Gateway row validation, DB/in-CSV duplicates, 0-success FAILED, and partial COMPLETED."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-EXIST",
            order_id="ORD-GW-EXIST",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            created_by=self.admin,
        )

        zero_success_csv = "\n".join(
            [
                self.CSV_HEADER,
                ",ORD-GW-V1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # blank txn id
                "GW-V2,,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # blank order id
                "GW-V3,ORD-GW-V3,not_num,INR,SUCCESS,2026-12-01T10:30:00Z",  # invalid amount
                "GW-V4,ORD-GW-V4,0.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # zero amount
                "GW-V5,ORD-GW-V5,-5.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # negative amount
                "GW-V6,ORD-GW-V6,NaN,INR,SUCCESS,2026-12-01T10:30:00Z",  # NaN
                "GW-V7,ORD-GW-V7,Infinity,INR,SUCCESS,2026-12-01T10:30:00Z",  # Infinity
                "GW-V8,ORD-GW-V8,10.555,INR,SUCCESS,2026-12-01T10:30:00Z",  # >2 decimals
                "GW-V9,ORD-GW-V9,10.00,EUR,SUCCESS,2026-12-01T10:30:00Z",  # unsupported currency
                "GW-V10,ORD-GW-V10,10.00,INR,REFUNDED,2026-12-01T10:30:00Z",  # invalid status
                "GW-V11,ORD-GW-V11,10.00,INR,SUCCESS,not-a-date",  # invalid datetime
                "GW-V12,ORD-GW-V12,10.00,INR,SUCCESS,2026-12-01T10:30:00",  # naive datetime
                "GW-V13,ORD-GW-EXIST,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # existing DB order_id
                "GW-EXIST,ORD-GW-V14,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",  # existing DB gateway_txn_id
                "GW-V15,ORD-GW-V15,10.00",  # incorrect column count
                ",,,,,",  # empty row
            ]
        )
        zero_res = self._upload_and_drain(zero_success_csv, filename="gw_zero_success.csv")
        self.assertEqual(zero_res.data["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(zero_res.data["total_records"], 16)
        self.assertEqual(zero_res.data["successful_records"], 0)
        self.assertEqual(zero_res.data["failed_records"], 16)
        self.assertEqual(zero_res.data["transactions_created"], 0)
        self.assertFalse(zero_res.data["is_eligible_for_reconciliation"])
        self.assertEqual(len(zero_res.data["errors"]), 16)
        self.assertEqual(GatewayTransaction.objects.count(), 1)

        # Partial import: valid rows before and after duplicate & invalid rows
        partial_csv = "\n".join(
            [
                self.CSV_HEADER,
                "GW-P1,ORD-GW-P1,120.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "GW-P2,ORD-GW-P1,130.00,INR,SUCCESS,2026-12-01T10:35:00Z",  # dup order_id in CSV
                "GW-P1,ORD-GW-P2,140.00,USD,PENDING,2026-12-01T10:40:00Z",  # dup txn_id in CSV
                "GW-P3,ORD-GW-P3,200.00,USD,FAILED,2026-12-01T10:45:00Z",  # valid after failures
                "GW-P4,ORD-GW-P4,0.00,INR,SUCCESS,2026-12-01T10:50:00Z",  # invalid
            ]
        )
        part_res = self._upload_and_drain(partial_csv, filename="gw_partial.csv")
        self.assertEqual(part_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(part_res.data["total_records"], 5)
        self.assertEqual(part_res.data["successful_records"], 2)
        self.assertEqual(part_res.data["failed_records"], 3)
        self.assertEqual(part_res.data["transactions_created"], 2)
        self.assertTrue(part_res.data["is_eligible_for_reconciliation"])
        self.assertIsNotNone(part_res.data["warning"])
        self.assertTrue(GatewayTransaction.objects.filter(gateway_transaction_id="GW-P1", order_id="ORD-GW-P1").exists())
        self.assertTrue(GatewayTransaction.objects.filter(gateway_transaction_id="GW-P3", order_id="ORD-GW-P3").exists())

        # Bounded error details capped at settings.MAX_IMPORT_ERROR_DETAILS (20)
        cap_rows = [self.CSV_HEADER, "GW-CAP-OK,ORD-GW-CAP-OK,10.00,INR,SUCCESS,2026-12-01T10:30:00Z"]
        for i in range(25):
            cap_rows.append(f"GW-CAP-{i},ORD-GW-CAP-{i},-1.00,INR,SUCCESS,2026-12-01T10:30:00Z")
        cap_res = self._upload_and_drain("\n".join(cap_rows), filename="gw_cap.csv")
        self.assertEqual(cap_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(cap_res.data["failed_records"], 25)
        self.assertEqual(len(cap_res.data["errors"]), settings.MAX_IMPORT_ERROR_DETAILS)

    def test_unexpected_db_or_audit_failure_rolls_back_batch_and_allows_retry(self) -> None:
        """Start audit failure, DB crash, row audit failure, and batch audit failure roll back cleanly."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        # 1. IMPORT_STARTED audit failure leaves zero orphan PROCESSING batch
        orig_audit_create = AuditLog.objects.create

        def _fail_gw_start_audit(**kwargs):
            if kwargs.get("action") == "IMPORT_STARTED":
                raise RuntimeError("simulated gw start audit failure")
            return orig_audit_create(**kwargs)

        csv_start_fail = "\n".join(
            [
                self.CSV_HEADER,
                "GW-START-FAIL,ORD-GW-SF-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )
        from apps.payments.gateway_import_services import import_gateway_transactions_csv

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_gw_start_audit):
            with self.assertRaises(RuntimeError):
                import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("gw_start_fail.csv", csv_start_fail.encode("utf-8"), content_type="text/csv"),
                )
        self.assertFalse(ImportBatch.objects.filter(file_name="gw_start_fail.csv").exists())

        # 2. DB failure on row 2 rolls back row 1 + audit logs, marks FAILED, and allows retry
        csv_two = "\n".join(
            [
                self.CSV_HEADER,
                "GW-RB-1,ORD-GW-RB-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "GW-RB-2,ORD-GW-RB-2,200.00,USD,SUCCESS,2026-12-01T11:30:00Z",
            ]
        )
        orig_bulk_create = GatewayTransaction.objects.bulk_create
        counter = {"n": 0}

        def _crash_second_bulk_create(objs, *args, **kwargs):
            counter["n"] += 1
            if counter["n"] == 2:
                raise DatabaseError("simulated GW DB failure on row 2")
            return orig_bulk_create(objs, *args, **kwargs)

        with (
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 1),
            patch.object(GatewayTransaction.objects, "bulk_create", side_effect=_crash_second_bulk_create),
        ):
            with self.assertRaises(DatabaseError):
                import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("gw_crash.csv", csv_two.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(GatewayTransaction.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="GATEWAY_TRANSACTION_CREATED").count(), 0)
        failed_batch = ImportBatch.objects.get(file_name="gw_crash.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        retry_res = self._upload_and_drain(csv_two, filename="gw_crash.csv")
        self.assertEqual(retry_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(GatewayTransaction.objects.count(), 2)
        self.assertEqual(ImportBatch.objects.filter(file_name="gw_crash.csv").count(), 2)

        # 3. Row AuditLog bulk_create failure on chunk 2 rolls back chunk 1 and entire batch
        csv_row_audit = "\n".join(
            [
                self.CSV_HEADER,
                "GW-AUD-1,ORD-GW-AUD-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "GW-AUD-2,ORD-GW-AUD-2,110.00,INR,SUCCESS,2026-12-01T10:35:00Z",
            ]
        )
        orig_audit_bulk_create = AuditLog.objects.bulk_create
        created_counter = {"n": 0}

        def _fail_second_row_audit_bulk(objs, *args, **kwargs):
            created_counter["n"] += 1
            if created_counter["n"] == 2:
                raise RuntimeError("simulated GW row AuditLog failure")
            return orig_audit_bulk_create(objs, *args, **kwargs)

        with (
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 1),
            patch("apps.users.audit_services.AuditLog.objects.bulk_create", side_effect=_fail_second_row_audit_bulk),
        ):
            with self.assertRaises(RuntimeError):
                import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("gw_row_audit_fail.csv", csv_row_audit.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(GatewayTransaction.objects.filter(order_id__in=["ORD-GW-AUD-1", "ORD-GW-AUD-2"]).exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="gw_row_audit_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

        # 4. Batch-end AuditLog failure rolls back entire batch
        csv_end_audit = "\n".join(
            [
                self.CSV_HEADER,
                "GW-END-1,ORD-GW-END-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )

        def _fail_end_audit(**kwargs):
            if kwargs.get("action") == "GATEWAY_TRANSACTION_IMPORTED":
                raise RuntimeError("simulated GW batch-end AuditLog failure")
            return orig_audit_create(**kwargs)

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_end_audit):
            with self.assertRaises(RuntimeError):
                import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("gw_end_audit_fail.csv", csv_end_audit.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(GatewayTransaction.objects.filter(order_id="ORD-GW-END-1").exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="gw_end_audit_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_duplicate_lookup_query_count_remains_o1_across_batch_sizes(self) -> None:
        """
        Total SELECT query counts stay constant within the preload chunk size: zero per-row FK
        or CheckConstraint SELECTs, exactly 2 bulk IN queries, and exact chunk boundaries.
        """
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        small_rows = [
            self.CSV_HEADER,
            *[
                f"GW-Q-S-{i},ORD-GW-Q-S-{i},10.00,INR,SUCCESS,2026-12-01T10:30:00Z"
                for i in range(3)
            ],
        ]
        large_rows = [
            self.CSV_HEADER,
            *[
                f"GW-Q-L-{i},ORD-GW-Q-L-{i},10.00,INR,SUCCESS,2026-12-01T10:30:00Z"
                for i in range(25)
            ],
        ]

        from apps.payments.gateway_import_services import import_gateway_transactions_csv

        def _measure_gw_upload(csv_text: str, fname: str) -> tuple[int, dict[str, int]]:
            with CaptureQueriesContext(connection) as ctx:
                res = import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile(fname, csv_text.encode("utf-8"), content_type="text/csv"),
                )
            self.assertEqual(res["import_status"], ImportBatch.ImportStatus.COMPLETED, res)
            selects = [q["sql"] for q in ctx if q["sql"].lstrip().startswith("SELECT")]
            select_tables: dict[str, int] = {}
            for sql in selects:
                if 'FROM "' in sql:
                    tbl = sql.split('FROM "', 1)[1].split('"', 1)[0]
                elif 'COALESCE(' in sql or '1 AS "_check"' in sql:
                    tbl = "<check_constraint>"
                else:
                    tbl = "<other>"
                select_tables[tbl] = select_tables.get(tbl, 0) + 1
            return len(selects), select_tables

        small_select_count, small_tables = _measure_gw_upload("\n".join(small_rows), "gw_small_q.csv")
        large_select_count, large_tables = _measure_gw_upload("\n".join(large_rows), "gw_large_q.csv")

        for tbls in (small_tables, large_tables):
            self.assertEqual(tbls.get("gateway_transactions"), 2)
            self.assertEqual(tbls.get("<check_constraint>", 0), 0)
            self.assertEqual(tbls.get("import_batches", 0), 2)
        self.assertEqual(small_tables.get("users"), large_tables.get("users"))
        self.assertEqual(small_select_count, large_select_count)

        # Chunk boundary verification (_DUPLICATE_LOOKUP_CHUNK_SIZE=2 over 5 distinct rows -> 3+3=6 IN queries)
        chunk_rows = [
            self.CSV_HEADER,
            *[
                f"GW-CHK-{i},ORD-GW-CHK-{i},10.00,INR,SUCCESS,2026-12-01T10:30:00Z"
                for i in range(5)
            ],
        ]
        with patch("apps.payments.transaction_import_services._DUPLICATE_LOOKUP_CHUNK_SIZE", 2):
            with CaptureQueriesContext(connection) as chunk_ctx:
                chunk_res = import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("gw_chunk2.csv", "\n".join(chunk_rows).encode("utf-8"), content_type="text/csv"),
                )
        self.assertEqual(chunk_res["import_status"], ImportBatch.ImportStatus.COMPLETED)
        gw_chunk_selects = [
            q["sql"]
            for q in chunk_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "gateway_transactions"' in q["sql"]
        ]
        self.assertEqual(len(gw_chunk_selects), 6)

    def test_oversized_identifiers_excluded_from_preload_and_rejected_at_row_level(self) -> None:
        """
        Identifiers >100 chars are excluded from preload IN queries while preserving partial valid
        siblings; when all IDs are oversized, zero transaction-table preload SELECTs execute.
        """
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        long_txn_id = "G" * 101
        long_order_id = "O" * 101

        mixed_csv = "\n".join(
            [
                self.CSV_HEADER,
                "GW-OVR-OK1,ORD-GW-OVR-OK1,10.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                f"{long_txn_id},ORD-GW-OVR-BADTXN,20.00,INR,SUCCESS,2026-12-01T10:31:00Z",
                f"GW-OVR-BADORD,{long_order_id},30.00,USD,SUCCESS,2026-12-01T10:32:00Z",
                "GW-OVR-OK2,ORD-GW-OVR-OK2,40.00,USD,PENDING,2026-12-01T10:33:00Z",
            ]
        )
        from apps.payments.gateway_import_services import import_gateway_transactions_csv

        with CaptureQueriesContext(connection) as mixed_ctx:
            mixed_res = import_gateway_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("gw_oversized_mixed.csv", mixed_csv.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(mixed_res["import_status"], ImportBatch.ImportStatus.COMPLETED, mixed_res)
        self.assertEqual(mixed_res["successful_records"], 2)
        self.assertEqual(mixed_res["failed_records"], 2)
        self.assertTrue(any("must not exceed 100 characters." in e["error"] for e in mixed_res["errors"]))
        self.assertTrue(GatewayTransaction.objects.filter(order_id="ORD-GW-OVR-OK1").exists())
        self.assertTrue(GatewayTransaction.objects.filter(order_id="ORD-GW-OVR-OK2").exists())

        mixed_preload_sql = [
            q["sql"]
            for q in mixed_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "gateway_transactions"' in q["sql"]
        ]
        self.assertEqual(len(mixed_preload_sql), 2)
        for sql in mixed_preload_sql:
            self.assertNotIn(long_txn_id, sql)
            self.assertNotIn(long_order_id, sql)

        # When all candidate IDs are oversized, zero transaction-table preload SELECTs execute
        all_oversized_csv = "\n".join(
            [
                self.CSV_HEADER,
                f"{long_txn_id},{long_order_id},10.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                f"{'W' * 105},{'Z' * 105},20.00,USD,FAILED,2026-12-01T10:31:00Z",
            ]
        )
        with CaptureQueriesContext(connection) as empty_ctx:
            all_bad_res = import_gateway_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("gw_all_oversized.csv", all_oversized_csv.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(all_bad_res["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(all_bad_res["failed_records"], 2)
        self.assertTrue(all("must not exceed 100 characters." in e["error"] for e in all_bad_res["errors"]))
        gw_preload_on_all_bad = [
            q["sql"]
            for q in empty_ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "gateway_transactions"' in q["sql"]
        ]
        self.assertEqual(len(gw_preload_on_all_bad), 0)


class GatewayTransactionCsvConcurrencyAndRecoveryTests(APITransactionTestCase):
    """Verify PostgreSQL savepoint UniqueViolation isolation, stale recovery, and reconciliation."""

    CSV_HEADER = "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date"

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="gw_conc_admin",
            email="gw_conc_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="gw_conc_fin",
            email="gw_conc_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.fin_token = Token.objects.create(user=self.finance)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        self.upload_url = reverse("import-gateway-transactions")

    def test_concurrent_unique_constraint_conflict_rolled_back_to_savepoint_only(self) -> None:
        """Real PostgreSQL UniqueViolation inside a row savepoint rejects only that row, preserving siblings."""
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-RACE-1",
            order_id="ORD-GW-RACE-1",
            amount=Decimal("25.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            created_by=self.admin,
        )
        csv_body = "\n".join(
            [
                self.CSV_HEADER,
                "GW-OK-BEFORE,ORD-GW-OK-BEFORE,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "GW-NEW-DUP-ORD,ORD-GW-RACE-1,50.00,INR,SUCCESS,2026-12-01T10:05:00Z",
                "GW-RACE-1,ORD-GW-NEW-DUP-TXN,60.00,INR,SUCCESS,2026-12-01T10:10:00Z",
                "GW-OK-AFTER,ORD-GW-OK-AFTER,200.00,USD,PENDING,2026-12-01T10:15:00Z",
            ]
        )
        uploaded = SimpleUploadedFile("gw_race_unique.csv", csv_body.encode("utf-8"), content_type="text/csv")

        from apps.payments.gateway_import_services import import_gateway_transactions_csv

        with patch(
            "apps.payments.gateway_import_services._fetch_existing_field_values",
            return_value=set(),
        ):
            res = import_gateway_transactions_csv(user=self.finance, uploaded_file=uploaded)

        self.assertEqual(res["import_status"], ImportBatch.ImportStatus.COMPLETED, res)
        self.assertEqual(res["successful_records"], 2)
        self.assertEqual(res["failed_records"], 2)
        self.assertEqual(res["transactions_created"], 2)
        self.assertTrue(GatewayTransaction.objects.filter(order_id="ORD-GW-OK-BEFORE").exists())
        self.assertTrue(GatewayTransaction.objects.filter(order_id="ORD-GW-OK-AFTER").exists())

    @override_settings(IMPORT_LOCK_TIMEOUT_MS=2000, STALE_IMPORT_AGE_MINUTES=5)
    def test_paused_gateway_import_after_admin_stale_recovery_aborts_with_409_and_blocks_linked_recovery(
        self,
    ) -> None:
        """Stale recovery interacts cleanly with GATEWAY batches: aborts paused worker with 409; blocks when linked."""
        csv_body = "\n".join(
            [
                self.CSV_HEADER,
                "GW-STALE-1,ORD-GW-STALE-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )
        csv_hash = hashlib.sha256(csv_body.encode("utf-8")).hexdigest()
        original_select_for_update = ImportBatch.objects.select_for_update
        hook_state = {"triggered": False, "recovery_status": None, "thread_error": None}

        def _recover_on_thread() -> None:
            try:
                batch_obj = ImportBatch.objects.get(
                    source_type=ImportBatch.SourceType.GATEWAY,
                    file_hash=csv_hash,
                    import_status=ImportBatch.ImportStatus.PROCESSING,
                )
                ImportBatch.objects.filter(pk=batch_obj.pk).update(
                    uploaded_at=dj_timezone.now() - timedelta(minutes=10)
                )
                admin_client = APIClient()
                admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
                rec_res = admin_client.post(
                    reverse("import-batch-mark-failed", args=[batch_obj.id]),
                    {"reason": "Stale GATEWAY recovery check"},
                    format="json",
                )
                hook_state["recovery_status"] = rec_res.status_code
            except Exception as exc:  # pragma: no cover
                hook_state["thread_error"] = exc
            finally:
                connections.close_all()

        def _paused_select_for_update(*args, **kwargs):
            if not hook_state["triggered"]:
                hook_state["triggered"] = True
                t = threading.Thread(target=_recover_on_thread)
                t.start()
                t.join(timeout=10)
            return original_select_for_update(*args, **kwargs)

        from apps.payments.gateway_import_services import import_gateway_transactions_csv
        from apps.payments.settlement_services import StaleImportAbortedError

        uploaded = SimpleUploadedFile("paused_gw.csv", csv_body.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.transaction_import_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_select_for_update,
        ):
            with self.assertRaises(StaleImportAbortedError):
                import_gateway_transactions_csv(user=self.finance, uploaded_file=uploaded)

        self.assertIsNone(hook_state["thread_error"])
        self.assertEqual(hook_state["recovery_status"], status.HTTP_200_OK)
        self.assertFalse(GatewayTransaction.objects.filter(order_id="ORD-GW-STALE-1").exists())

        # Linked GatewayTransaction blocks Admin stale recovery -> 409 Conflict
        linked_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="linked_gw.csv",
            file_hash=hashlib.sha256(b"linked-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        ImportBatch.objects.filter(pk=linked_batch.pk).update(
            uploaded_at=dj_timezone.now() - timedelta(minutes=10)
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-LINKED-BLK",
            order_id="ORD-GW-LINKED-BLK",
            amount=Decimal("40.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            import_batch=linked_batch,
            created_by=self.finance,
        )
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        blk_res = admin_client.post(
            reverse("import-batch-mark-failed", args=[linked_batch.id]),
            {},
            format="json",
        )
        self.assertEqual(blk_res.status_code, status.HTTP_409_CONFLICT)

    def test_completed_gateway_csv_batch_participates_in_reconciliation(self) -> None:
        """Eligible COMPLETED GATEWAY CSV batch links records properly and participates in reconciliation."""
        from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
        from apps.reconciliation.services import trigger_reconciliation

        from apps.imports.worker_services import drain_queued_import_jobs

        bus_csv = "\n".join(
            [
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date",
                "BUS-GW-REC-1,ORD-GW-REC-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
            ]
        )
        bus_res = self.client.post(
            reverse("import-business-transactions"),
            {"file": SimpleUploadedFile("e2e_rec_bus_for_gw.csv", bus_csv.encode("utf-8"), content_type="text/csv")},
            format="multipart",
        )
        self.assertEqual(bus_res.status_code, status.HTTP_202_ACCEPTED, bus_res.data)

        gw_csv = "\n".join(
            [
                self.CSV_HEADER,
                "GW-REC-E2E-2,ORD-GW-REC-1,100.00,INR,SUCCESS,2026-12-01T10:31:00Z",
            ]
        )
        gw_upload = SimpleUploadedFile("e2e_rec_gw.csv", gw_csv.encode("utf-8"), content_type="text/csv")
        gw_res = self.client.post(self.upload_url, {"file": gw_upload}, format="multipart")
        self.assertEqual(gw_res.status_code, status.HTTP_202_ACCEPTED, gw_res.data)
        drain_queued_import_jobs(worker_id="gw-rec-e2e-worker")
        gw_poll = self.client.get(gw_res.data["status_url"])
        self.assertEqual(gw_poll.status_code, status.HTTP_200_OK, gw_poll.data)
        self.assertTrue(gw_poll.data["is_eligible_for_reconciliation"])

        run = trigger_reconciliation(user=self.finance)
        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(run.business_batch_count, 1)
        self.assertEqual(run.gateway_batch_count, 1)
        result = ReconciliationResult.objects.get(reconciliation_run=run, order_id="ORD-GW-REC-1")
        self.assertEqual(result.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(result.business_transaction.import_batch_id, bus_res.data["batch_id"])
        self.assertEqual(result.gateway_transaction.import_batch_id, gw_res.data["batch_id"])


class CsvImportServiceActorValidationTests(TestCase):
    """Verify service-layer actor validation across all CSV import entrypoints."""

    BUS_HEADER = "business_transaction_id,order_id,amount,currency,payment_status,transaction_date"
    GW_HEADER = "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date"
    BANK_HEADER = (
        "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
        "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount"
    )
    IMPORT_AUDIT_ACTIONS = (
        "IMPORT_STARTED",
        "IMPORT_COMPLETED",
        "IMPORT_FAILED",
        "IMPORT_DUPLICATE_REJECTED",
        "BUSINESS_TRANSACTION_CREATED",
        "BUSINESS_TRANSACTION_IMPORTED",
        "GATEWAY_TRANSACTION_CREATED",
        "GATEWAY_TRANSACTION_IMPORTED",
        "BANK_SETTLEMENT_CREATED",
        "BANK_SETTLEMENT_IMPORTED",
    )

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="svc_csv_admin",
            email="svc_csv_admin@example.com",
            password="AdminStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="svc_csv_fin",
            email="svc_csv_fin@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_finance = User.objects.create_user(
            username="svc_csv_inactive",
            email="svc_csv_inactive@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )

        # Stale in-memory actor deactivated in DB after fetch
        stale_target = User.objects.create_user(
            username="svc_csv_stale_inactive",
            email="svc_csv_stale_inactive@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.stale_inactive = User.objects.get(pk=stale_target.pk)
        User.objects.filter(pk=stale_target.pk).update(is_active=False)

        # Deleted persisted actor
        deleted_target = User.objects.create_user(
            username="svc_csv_deleted",
            email="svc_csv_deleted@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.stale_deleted = User.objects.get(pk=deleted_target.pk)
        deleted_target.delete()

        self.unsaved_user = User(
            username="svc_csv_unsaved",
            email="svc_csv_unsaved@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.unsaved_viewer = User(
            username="svc_csv_unsaved_viewer",
            email="svc_csv_unsaved_viewer@example.com",
            role="VIEWER",
            is_active=True,
        )
        self.spoofed_actor = SimpleNamespace(
            pk=self.admin.pk,
            id=self.admin.id,
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
            username="spoofed_admin",
        )
        self.viewer_actor = SimpleNamespace(
            pk=self.finance.pk,
            id=self.finance.id,
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
            username="viewer_actor",
        )

        # Seed a GatewayTransaction referenced by Bank Settlement CSV tests
        self.gw_seed = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-SVC-AUTH-SEED",
            order_id="ORD-SVC-AUTH-SEED",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            created_by=self.admin,
        )

    def _invalid_actors(self) -> tuple:
        return (
            None,
            AnonymousUser(),
            self.viewer_actor,
            self.unsaved_viewer,
            self.inactive_finance,
            self.stale_inactive,
            self.stale_deleted,
            self.unsaved_user,
            self.spoofed_actor,
        )

    def _assert_zero_import_side_effects(
        self,
        *,
        expected_batches: int = 0,
        expected_bus: int = 0,
        expected_gw: int = 1,
        expected_settlements: int = 0,
        expected_items: int = 0,
        expected_audits: int = 0,
    ) -> None:
        self.assertEqual(ImportBatch.objects.count(), expected_batches)
        self.assertEqual(BusinessTransaction.objects.count(), expected_bus)
        self.assertEqual(GatewayTransaction.objects.count(), expected_gw)
        self.assertEqual(BankSettlement.objects.count(), expected_settlements)
        self.assertEqual(BankSettlementItem.objects.count(), expected_items)
        self.assertEqual(
            AuditLog.objects.filter(action__in=self.IMPORT_AUDIT_ACTIONS).count(),
            expected_audits,
        )

    def test_start_import_batch_allows_admin_and_finance_with_fresh_db_attribution(self) -> None:
        """Valid ADMIN and FINANCE actors can start batches using fresh DB user state."""
        stale_admin = User.objects.get(pk=self.admin.pk)
        User.objects.filter(pk=self.admin.pk).update(username="svc_csv_admin_renamed")

        admin_batch = start_import_batch(
            user=stale_admin,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="admin_start.csv",
            file_hash="a" * 64,
        )
        fin_batch = start_import_batch(
            user=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="fin_start.csv",
            file_hash="b" * 64,
        )
        self.assertEqual(admin_batch.uploaded_by_id, self.admin.id)
        self.assertEqual(fin_batch.uploaded_by_id, self.finance.id)
        admin_audit = AuditLog.objects.get(
            action="IMPORT_STARTED",
            entity_id=str(admin_batch.id),
        )
        self.assertIn("svc_csv_admin_renamed", admin_audit.description)

    def test_start_import_batch_rejects_invalid_actors_without_batches_or_audit_logs(self) -> None:
        """Invalid actors are rejected before duplicate checks, batch inserts, or audit writes."""
        existing = start_import_batch(
            user=self.admin,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="existing_dup.csv",
            file_hash="c" * 64,
        )
        complete_import_batch(
            batch=existing,
            total_records=1,
            successful_records=1,
            failed_records=0,
            user=self.admin,
        )
        initial_audit_count = AuditLog.objects.filter(
            action__in=self.IMPORT_AUDIT_ACTIONS
        ).count()

        for bad_actor in self._invalid_actors():
            for target_hash in ("d" * 64, "c" * 64):
                with self.assertRaises(PermissionDenied) as exc_ctx:
                    start_import_batch(
                        user=bad_actor,
                        source_type=ImportBatch.SourceType.BUSINESS,
                        file_name="blocked.csv",
                        file_hash=target_hash,
                    )
                self.assertEqual(str(exc_ctx.exception), IsAdminOrFinanceRole.message)

        self._assert_zero_import_side_effects(
            expected_batches=1,
            expected_audits=initial_audit_count,
        )

    def test_import_business_transactions_csv_actor_validation(self) -> None:
        """Business CSV service allows ADMIN/FINANCE and rejects all invalid actors cleanly."""
        for bad_actor in self._invalid_actors():
            uploaded = SimpleUploadedFile(
                "bus_bad_actor.csv",
                f"{self.BUS_HEADER}\nBUS-BAD-1,ORD-BAD-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z".encode("utf-8"),
                content_type="text/csv",
            )
            with self.assertRaises(PermissionDenied) as exc_ctx:
                import_business_transactions_csv(user=bad_actor, uploaded_file=uploaded)
            self.assertEqual(str(exc_ctx.exception), IsAdminOrFinanceRole.message)

        self._assert_zero_import_side_effects()

        admin_file = SimpleUploadedFile(
            "bus_admin_ok.csv",
            f"{self.BUS_HEADER}\nBUS-ADM-OK,ORD-BUS-ADM,100.00,INR,SUCCESS,2026-12-01T10:00:00Z".encode("utf-8"),
            content_type="text/csv",
        )
        fin_file = SimpleUploadedFile(
            "bus_fin_ok.csv",
            f"{self.BUS_HEADER}\nBUS-FIN-OK,ORD-BUS-FIN,120.00,USD,SUCCESS,2026-12-01T10:05:00Z".encode("utf-8"),
            content_type="text/csv",
        )
        admin_summary = import_business_transactions_csv(user=self.admin, uploaded_file=admin_file)
        fin_summary = import_business_transactions_csv(user=self.finance, uploaded_file=fin_file)
        self.assertEqual(admin_summary["transactions_created"], 1)
        self.assertEqual(fin_summary["transactions_created"], 1)
        self.assertEqual(BusinessTransaction.objects.count(), 2)

    def test_import_gateway_transactions_csv_actor_validation(self) -> None:
        """Gateway CSV service allows ADMIN/FINANCE and rejects all invalid actors cleanly."""
        for bad_actor in self._invalid_actors():
            uploaded = SimpleUploadedFile(
                "gw_bad_actor.csv",
                f"{self.GW_HEADER}\nGW-BAD-1,ORD-GW-BAD-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z".encode("utf-8"),
                content_type="text/csv",
            )
            with self.assertRaises(PermissionDenied) as exc_ctx:
                import_gateway_transactions_csv(user=bad_actor, uploaded_file=uploaded)
            self.assertEqual(str(exc_ctx.exception), IsAdminOrFinanceRole.message)

        self._assert_zero_import_side_effects()

        admin_file = SimpleUploadedFile(
            "gw_admin_ok.csv",
            f"{self.GW_HEADER}\nGW-ADM-OK,ORD-GW-ADM,100.00,INR,SUCCESS,2026-12-01T10:00:00Z".encode("utf-8"),
            content_type="text/csv",
        )
        fin_file = SimpleUploadedFile(
            "gw_fin_ok.csv",
            f"{self.GW_HEADER}\nGW-FIN-OK,ORD-GW-FIN,120.00,USD,SUCCESS,2026-12-01T10:05:00Z".encode("utf-8"),
            content_type="text/csv",
        )
        admin_summary = import_gateway_transactions_csv(user=self.admin, uploaded_file=admin_file)
        fin_summary = import_gateway_transactions_csv(user=self.finance, uploaded_file=fin_file)
        self.assertEqual(admin_summary["transactions_created"], 1)
        self.assertEqual(fin_summary["transactions_created"], 1)
        self.assertEqual(GatewayTransaction.objects.count(), 3)

    def test_import_bank_settlements_csv_actor_validation(self) -> None:
        """Bank Settlement CSV service allows ADMIN/FINANCE and rejects all invalid actors cleanly."""
        for bad_actor in self._invalid_actors():
            uploaded = SimpleUploadedFile(
                "bank_bad_actor.csv",
                f"{self.BANK_HEADER}\nSTL-BAD-1,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-SVC-AUTH-SEED,100.00".encode("utf-8"),
                content_type="text/csv",
            )
            with self.assertRaises(PermissionDenied) as exc_ctx:
                import_bank_settlements_csv(user=bad_actor, uploaded_file=uploaded)
            self.assertEqual(str(exc_ctx.exception), IsAdminOrFinanceRole.message)

        self._assert_zero_import_side_effects()

        admin_file = SimpleUploadedFile(
            "bank_admin_ok.csv",
            f"{self.BANK_HEADER}\nSTL-ADM-OK,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-SVC-AUTH-SEED,100.00".encode("utf-8"),
            content_type="text/csv",
        )
        fin_file = SimpleUploadedFile(
            "bank_fin_ok.csv",
            f"{self.BANK_HEADER}\nSTL-FIN-OK,2026-12-02,INR,100.00,0.00,0.00,0.00,100.00,GW-SVC-AUTH-SEED,100.00".encode("utf-8"),
            content_type="text/csv",
        )
        admin_summary = import_bank_settlements_csv(user=self.admin, uploaded_file=admin_file)
        fin_summary = import_bank_settlements_csv(user=self.finance, uploaded_file=fin_file)
        self.assertEqual(admin_summary["settlements_created"], 1)
        self.assertEqual(fin_summary["settlements_created"], 1)
        self.assertEqual(BankSettlement.objects.count(), 2)
        self.assertEqual(BankSettlementItem.objects.count(), 2)

    def test_unauthorized_persisted_role_is_rejected_across_all_csv_entrypoints(self) -> None:
        """Persisted User records with non-ADMIN/FINANCE roles (e.g., VIEWER) are rejected."""
        viewer_db_record = User(
            pk=self.finance.pk,
            username="db_viewer_role",
            email="db_viewer_role@example.com",
            role="VIEWER",
            is_active=True,
        )
        bus_file = SimpleUploadedFile(
            "bus_viewer.csv",
            f"{self.BUS_HEADER}\nBUS-VW-1,ORD-VW-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z".encode("utf-8"),
            content_type="text/csv",
        )
        gw_file = SimpleUploadedFile(
            "gw_viewer.csv",
            f"{self.GW_HEADER}\nGW-VW-1,ORD-VW-2,100.00,INR,SUCCESS,2026-12-01T10:00:00Z".encode("utf-8"),
            content_type="text/csv",
        )
        bank_file = SimpleUploadedFile(
            "bank_viewer.csv",
            f"{self.BANK_HEADER}\nSTL-VW-1,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-SVC-AUTH-SEED,100.00".encode("utf-8"),
            content_type="text/csv",
        )

        with patch("apps.users.permissions.User.objects.filter") as mock_filter:
            mock_filter.return_value.first.return_value = viewer_db_record

            with self.assertRaises(PermissionDenied):
                start_import_batch(
                    user=self.finance,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="viewer_start.csv",
                    file_hash="e" * 64,
                )
            with self.assertRaises(PermissionDenied):
                import_business_transactions_csv(user=self.finance, uploaded_file=bus_file)
            with self.assertRaises(PermissionDenied):
                import_gateway_transactions_csv(user=self.finance, uploaded_file=gw_file)
            with self.assertRaises(PermissionDenied):
                import_bank_settlements_csv(user=self.finance, uploaded_file=bank_file)

        self._assert_zero_import_side_effects()


class Perf01BulkImportTests(APITestCase):
    """PERF-01 regression tests for chunked bulk CSV imports, fallback replay, audit parity, and SQL bounds."""

    BUS_HEADER = "business_transaction_id,order_id,amount,currency,payment_status,transaction_date"
    GW_HEADER = "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date"
    BANK_HEADER = (
        "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
        "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount"
    )

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="perf01_fin",
            email="perf01_fin@example.com",
            password="StrongPassword!123",
            role=User.Role.FINANCE,
        )

    @staticmethod
    def _capture_sql(callback):
        executed_sql: list[str] = []

        def _wrapper(execute, sql, params, many, context):
            executed_sql.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(_wrapper):
            result = callback()
        return result, executed_sql

    @staticmethod
    def _count_table_inserts(sql_statements: list[str], table_name: str) -> int:
        prefix = f'INSERT INTO "{table_name.upper()}"'
        return sum(1 for sql in sql_statements if sql.lstrip().upper().startswith(prefix))

    @staticmethod
    def _count_savepoints(sql_statements: list[str]) -> int:
        return sum(1 for sql in sql_statements if sql.lstrip().upper().startswith("SAVEPOINT "))

    def test_business_and_gateway_multi_chunk_imports_duplicates_errors_and_audit_parity(self) -> None:
        """Multi-chunk Business and Gateway imports handle same/cross-chunk/DB duplicates, invalid rows, and 1:1 audits."""
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-DB-EXIST",
            order_id="ORD-BUS-DB-EXIST",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-DB-EXIST",
            order_id="ORD-GW-DB-EXIST",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )

        bus_csv = "\n".join(
            [
                self.BUS_HEADER,
                # Chunk 1 (valid=2: row 1, row 2)
                "BUS-MC-1,ORD-MC-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "BUS-MC-2,ORD-MC-1,110.00,INR,SUCCESS,2026-12-01T10:01:00Z",  # same-chunk dup order_id
                "BUS-MC-3,ORD-MC-3,120.00,USD,PENDING,2026-12-01T10:02:00Z",
                # Chunk 2 (valid=1: row 4) + cross-chunk dup + DB dup + invalid
                "BUS-MC-1,ORD-MC-4,130.00,INR,SUCCESS,2026-12-01T10:03:00Z",  # cross-chunk dup txn_id
                "BUS-DB-EXIST,ORD-MC-5,140.00,INR,SUCCESS,2026-12-01T10:04:00Z",  # pre-existing DB dup txn_id
                "BUS-MC-6,ORD-MC-6,0.00,INR,SUCCESS,2026-12-01T10:05:00Z",  # invalid non-positive amount
                "BUS-MC-4,ORD-MC-3,150.00,INR,SUCCESS,2026-12-01T10:06:00Z",  # cross-chunk dup order_id
                "BUS-MC-7,ORD-MC-7,160.00,INR,FAILED,2026-12-01T10:07:00Z",
            ]
        )
        gw_csv = "\n".join(
            [
                self.GW_HEADER,
                "GW-MC-1,ORD-GWMC-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "GW-MC-1,ORD-GWMC-2,110.00,INR,SUCCESS,2026-12-01T10:01:00Z",  # same-chunk dup gw_txn_id
                "GW-MC-3,ORD-GWMC-3,120.00,USD,PENDING,2026-12-01T10:02:00Z",
                "GW-MC-4,ORD-GWMC-1,130.00,INR,SUCCESS,2026-12-01T10:03:00Z",  # cross-chunk dup order_id
                "GW-MC-5,ORD-GW-DB-EXIST,140.00,INR,SUCCESS,2026-12-01T10:04:00Z",  # pre-existing DB dup order_id
                "GW-MC-6,ORD-GWMC-6,-5.00,INR,SUCCESS,2026-12-01T10:05:00Z",  # invalid amount
                "GW-MC-7,ORD-GWMC-7,160.00,INR,SUCCESS,2026-12-01T10:06:00Z",
            ]
        )

        with patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 2):
            bus_summary = import_business_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bus_multi.csv", bus_csv.encode("utf-8"), content_type="text/csv"),
            )
            gw_summary = import_gateway_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("gw_multi.csv", gw_csv.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(bus_summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(bus_summary["total_records"], 8)
        self.assertEqual(bus_summary["successful_records"], 3)
        self.assertEqual(bus_summary["failed_records"], 5)
        self.assertEqual(bus_summary["transactions_created"], 3)
        self.assertTrue(bus_summary["is_eligible_for_reconciliation"])
        self.assertEqual(len(bus_summary["errors"]), 5)
        self.assertEqual(
            BusinessTransaction.objects.filter(import_batch_id=bus_summary["batch_id"]).count(),
            3,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action="BUSINESS_TRANSACTION_CREATED",
                user=self.finance,
                metadata__import_batch_id=bus_summary["batch_id"],
            ).count(),
            3,
        )

        self.assertEqual(gw_summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(gw_summary["total_records"], 7)
        self.assertEqual(gw_summary["successful_records"], 3)
        self.assertEqual(gw_summary["failed_records"], 4)
        self.assertEqual(gw_summary["transactions_created"], 3)
        self.assertTrue(gw_summary["is_eligible_for_reconciliation"])
        self.assertEqual(
            GatewayTransaction.objects.filter(import_batch_id=gw_summary["batch_id"]).count(),
            3,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action="GATEWAY_TRANSACTION_CREATED",
                user=self.finance,
                metadata__import_batch_id=gw_summary["batch_id"],
            ).count(),
            3,
        )

    def test_payment_chunk_unique_conflict_replays_only_conflicted_chunk_preserving_earlier_chunks(self) -> None:
        """Expected UniqueViolation in Chunk 2 replays ONLY Chunk 2 row-by-row without replaying Chunk 1."""
        csv_body = "\n".join(
            [
                self.BUS_HEADER,
                "BUS-ISO-1,ORD-ISO-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "BUS-ISO-2,ORD-ISO-2,100.00,INR,SUCCESS,2026-12-01T10:01:00Z",
                "BUS-ISO-3,ORD-ISO-3,100.00,INR,SUCCESS,2026-12-01T10:02:00Z",
                "BUS-ISO-4,ORD-ISO-4,100.00,INR,SUCCESS,2026-12-01T10:03:00Z",
            ]
        )

        class _OrderConflict(psycopg.errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="business_transactions_order_id_key")

        conflict_err = IntegrityError("concurrent order_id unique conflict")
        conflict_err.__cause__ = _OrderConflict("duplicate key value violates unique constraint")

        orig_bulk = BusinessTransaction.objects.bulk_create
        orig_save = BusinessTransaction.save
        orig_replay_row = transaction_import_services._process_transaction_row
        counts = {"bulk_calls": 0, "save_calls": 0, "replayed_order_ids": []}

        def _fail_second_chunk_bulk(objs, *args, **kwargs):
            counts["bulk_calls"] += 1
            if counts["bulk_calls"] == 2:
                raise conflict_err
            return orig_bulk(objs, *args, **kwargs)

        def _spy_replay_row(*, raw_row, **kwargs):
            counts["replayed_order_ids"].append(raw_row["order_id"])
            return orig_replay_row(raw_row=raw_row, **kwargs)

        def _fail_row4_save(txn_self, *args, **kwargs):
            counts["save_calls"] += 1
            if txn_self.business_transaction_id == "BUS-ISO-4":
                raise conflict_err
            return orig_save(txn_self, *args, **kwargs)

        with (
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 2),
            patch.object(BusinessTransaction.objects, "bulk_create", side_effect=_fail_second_chunk_bulk),
            patch(
                "apps.payments.transaction_import_services._process_transaction_row",
                side_effect=_spy_replay_row,
            ),
            patch.object(BusinessTransaction, "save", _fail_row4_save),
        ):
            summary = import_business_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bus_replay_iso.csv", csv_body.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(summary["successful_records"], 3)
        self.assertEqual(summary["failed_records"], 1)
        # Only Chunk 2 (rows 3 & 4) was replayed; Chunk 1 (rows 1 & 2) stayed purely on bulk path.
        self.assertEqual(counts["replayed_order_ids"], ["ORD-ISO-3", "ORD-ISO-4"])
        self.assertEqual(
            set(BusinessTransaction.objects.values_list("business_transaction_id", flat=True)),
            {"BUS-ISO-1", "BUS-ISO-2", "BUS-ISO-3"},
        )
        self.assertEqual(
            AuditLog.objects.filter(action="BUSINESS_TRANSACTION_CREATED").count(),
            3,
        )

    def test_bank_multi_chunk_headers_cross_chunk_items_and_audit_parity(self) -> None:
        """Multi-chunk Bank imports handle multiple/existing/cross-chunk headers, duplicate items, and failed siblings."""
        for idx in range(1, 8):
            GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-BM-{idx}",
                order_id=f"ORD-BM-{idx}",
                amount=Decimal("100.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 12, 1, 8, idx, tzinfo=timezone.utc),
                created_by=self.finance,
            )

        prior_batch = ImportBatch.objects.create(
            source_type=ImportBatch.SourceType.BANK,
            file_name="prior_bank.csv",
            file_hash="a" * 64,
            uploaded_by=self.finance,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        existing_stl = BankSettlement.objects.create(
            settlement_reference="STL-PRIOR-EXIST",
            settlement_date=date(2026, 11, 27),
            currency="INR",
            gross_amount=Decimal("200.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("200.00"),
            import_batch=prior_batch,
            created_by=self.finance,
        )
        BankSettlementItem.objects.create(
            settlement=existing_stl,
            gateway_transaction=GatewayTransaction.objects.get(gateway_transaction_id="GW-BM-1"),
            item_amount=Decimal("100.00"),
            row_number=2,
        )

        bank_csv = "\n".join(
            [
                self.BANK_HEADER,
                # Chunk 1: STL-B1 (item 1) + STL-B2 (only item)
                "STL-B1,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-BM-2,100.00",
                "STL-B2,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BM-3,100.00",
                # Chunk 2: STL-B1 continues across chunk boundary + bad sibling row on STL-B3
                "STL-B1,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-BM-4,100.00",
                "STL-B3,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-MISSING,100.00",  # unknown gateway -> fail
                # Chunk 3: STL-B3 valid sibling + dup item on STL-B1 + prior existing header item
                "STL-B3,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-BM-5,100.00",
                "STL-B1,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-BM-2,100.00",  # cross-chunk dup item
                "STL-PRIOR-EXIST,2026-11-27,INR,200.00,0.00,0.00,0.00,200.00,GW-BM-1,100.00",  # prior batch conflict
                "STL-PRIOR-EXIST,2026-11-27,INR,200.00,0.00,0.00,0.00,200.00,GW-BM-6,100.00",  # prior batch conflict
            ]
        )

        with patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2):
            summary = import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bank_multi.csv", bank_csv.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(summary["total_records"], 8)
        self.assertEqual(summary["successful_records"], 4)
        self.assertEqual(summary["failed_records"], 4)
        self.assertEqual(summary["settlements_created"], 3)
        self.assertEqual(BankSettlement.objects.count(), 4)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-B1").items.count(), 2)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-B2").items.count(), 1)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-B3").items.count(), 1)
        # Re-referencing a prior batch header must fail safely without modifying existing items.
        self.assertEqual(existing_stl.items.count(), 1)
        self.assertTrue(any("STL-PRIOR-EXIST" in err["error"] for err in summary["errors"]))
        # Exactly 3 new headers created -> 3 BANK_SETTLEMENT_CREATED audit logs (none for reused STL-PRIOR-EXIST)
        self.assertEqual(
            AuditLog.objects.filter(
                action="BANK_SETTLEMENT_CREATED",
                metadata__import_batch_id=summary["batch_id"],
            ).count(),
            3,
        )

    def test_bank_chunk_unique_conflict_and_mid_chunk_failures_preserve_rollback_guarantees(self) -> None:
        """Bank Chunk 2 unique conflict replays only Chunk 2; Chunk 2 DB/bulk-audit error rolls back Chunk 1."""
        for idx in range(1, 5):
            GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-BCK-{idx}",
                order_id=f"ORD-BCK-{idx}",
                amount=Decimal("100.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 12, 1, 9, idx, tzinfo=timezone.utc),
                created_by=self.finance,
            )

        csv_body = "\n".join(
            [
                self.BANK_HEADER,
                "STL-BCK-1,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BCK-1,100.00",
                "STL-BCK-2,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BCK-2,100.00",
                "STL-BCK-3,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BCK-3,100.00",
                "STL-BCK-4,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BCK-4,100.00",
            ]
        )

        # 1. Expected unique conflict on Chunk 2 replays ONLY Chunk 2 (STL-BCK-3 & STL-BCK-4)
        class _RefConflict(psycopg.errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="bank_settlements_settlement_reference_key")

        conflict_err = IntegrityError("concurrent bank settlement ref conflict")
        conflict_err.__cause__ = _RefConflict("duplicate settlement_reference")

        orig_header_bulk = BankSettlement.objects.bulk_create
        orig_header_save = BankSettlement.save
        orig_bank_replay = settlement_services._process_settlement_row
        state = {"bulk_calls": 0, "replayed_refs": []}

        def _fail_second_header_bulk(objs, *args, **kwargs):
            state["bulk_calls"] += 1
            if state["bulk_calls"] == 2:
                raise conflict_err
            return orig_header_bulk(objs, *args, **kwargs)

        def _spy_bank_replay(*, raw_row, **kwargs):
            state["replayed_refs"].append(raw_row["settlement_reference"])
            return orig_bank_replay(raw_row=raw_row, **kwargs)

        def _fail_ref4_save(stl_self, *args, **kwargs):
            if stl_self.settlement_reference == "STL-BCK-4":
                raise conflict_err
            return orig_header_save(stl_self, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2),
            patch.object(BankSettlement.objects, "bulk_create", side_effect=_fail_second_header_bulk),
            patch("apps.payments.settlement_services._process_settlement_row", side_effect=_spy_bank_replay),
            patch.object(BankSettlement, "save", _fail_ref4_save),
        ):
            summary = import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bank_replay_iso.csv", csv_body.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(summary["successful_records"], 3)
        self.assertEqual(summary["failed_records"], 1)
        self.assertEqual(state["replayed_refs"], ["STL-BCK-3", "STL-BCK-4"])
        self.assertEqual(
            set(BankSettlement.objects.values_list("settlement_reference", flat=True)),
            {"STL-BCK-1", "STL-BCK-2", "STL-BCK-3"},
        )
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 3)

        # 2. Bulk audit failure on Chunk 2 rolls back Chunk 1 headers/items/audits and marks FAILED
        csv_fail = "\n".join(
            [
                self.BANK_HEADER,
                "STL-BAUD-1,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BCK-1,100.00",
                "STL-BAUD-2,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-BCK-2,100.00",
            ]
        )
        orig_audit_bulk = AuditLog.objects.bulk_create
        audit_calls = {"n": 0}

        def _fail_second_bank_audit_bulk(objs, *args, **kwargs):
            audit_calls["n"] += 1
            if audit_calls["n"] == 2:
                raise OperationalError("simulated DB failure during chunk 2 bank audit bulk_create")
            return orig_audit_bulk(objs, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 1),
            patch("apps.users.audit_services.AuditLog.objects.bulk_create", side_effect=_fail_second_bank_audit_bulk),
        ):
            with self.assertRaises(OperationalError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bank_audit_bulk_fail.csv", csv_fail.encode("utf-8"), content_type="text/csv"),
                )

        self.assertFalse(BankSettlement.objects.filter(settlement_reference="STL-BAUD-1").exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="bank_audit_bulk_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_large_1000_row_bulk_sql_counts_and_savepoints(self) -> None:
        """1,000-row Business, Gateway, and Bank CSV uploads execute <= 4 chunk bulk INSERTs and <= 4 savepoints."""
        row_count = 1000
        start_ts = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

        bus_rows = [self.BUS_HEADER]
        gw_rows = [self.GW_HEADER]
        bank_single_rows = [self.BANK_HEADER]
        bank_multi_rows = [self.BANK_HEADER]
        multi_gateway_objs = []

        for idx in range(1, row_count + 1):
            ts_dt = start_ts + timedelta(seconds=idx)
            ts_iso = ts_dt.isoformat().replace("+00:00", "Z")
            bus_rows.append(f"BUS-1K-{idx:04d},ORD-1K-{idx:04d},100.00,INR,SUCCESS,{ts_iso}")
            gw_rows.append(f"GW-1K-{idx:04d},ORD-1K-{idx:04d},100.00,INR,SUCCESS,{ts_iso}")
            bank_single_rows.append(
                f"STL-SINGLE-1K,2026-12-01,INR,100000.00,0.00,0.00,0.00,100000.00,GW-1K-{idx:04d},100.00"
            )
            multi_gateway_objs.append(
                GatewayTransaction(
                    gateway_transaction_id=f"GW-2K-{idx:04d}",
                    order_id=f"ORD-2K-{idx:04d}",
                    amount=Decimal("100.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=ts_dt,
                    created_by=self.finance,
                )
            )
            header_idx = (idx + 1) // 2
            bank_multi_rows.append(
                f"STL-MULTI-{header_idx:03d},2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-2K-{idx:04d},100.00"
            )

        # 1. Business 1,000 rows
        bus_summary, bus_sql = self._capture_sql(
            lambda: import_business_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile(
                    "bus_1k.csv",
                    "\n".join(bus_rows).encode("utf-8"),
                    content_type="text/csv",
                ),
            )
        )
        self.assertEqual(bus_summary["successful_records"], row_count)
        self.assertEqual(BusinessTransaction.objects.count(), row_count)
        self.assertLessEqual(self._count_table_inserts(bus_sql, "business_transactions"), 4)
        self.assertLessEqual(self._count_table_inserts(bus_sql, "audit_logs"), 5)
        self.assertLessEqual(self._count_savepoints(bus_sql), 4)
        self.assertEqual(
            AuditLog.objects.filter(
                action="BUSINESS_TRANSACTION_CREATED",
                metadata__import_batch_id=bus_summary["batch_id"],
            ).count(),
            row_count,
        )

        # 2. Gateway 1,000 rows
        gw_summary, gw_sql = self._capture_sql(
            lambda: import_gateway_transactions_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile(
                    "gw_1k.csv",
                    "\n".join(gw_rows).encode("utf-8"),
                    content_type="text/csv",
                ),
            )
        )
        self.assertEqual(gw_summary["successful_records"], row_count)
        self.assertEqual(GatewayTransaction.objects.count(), row_count)
        self.assertLessEqual(self._count_table_inserts(gw_sql, "gateway_transactions"), 4)
        self.assertLessEqual(self._count_table_inserts(gw_sql, "audit_logs"), 5)
        self.assertLessEqual(self._count_savepoints(gw_sql), 4)
        self.assertEqual(
            AuditLog.objects.filter(
                action="GATEWAY_TRANSACTION_CREATED",
                metadata__import_batch_id=gw_summary["batch_id"],
            ).count(),
            row_count,
        )

        # 3. Bank single-header 1,000-item upload
        bank_single_summary, bank_single_sql = self._capture_sql(
            lambda: import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile(
                    "bank_single_1k.csv",
                    "\n".join(bank_single_rows).encode("utf-8"),
                    content_type="text/csv",
                ),
            )
        )
        self.assertEqual(bank_single_summary["successful_records"], row_count)
        self.assertEqual(bank_single_summary["settlements_created"], 1)
        self.assertEqual(
            BankSettlementItem.objects.filter(settlement__import_batch_id=bank_single_summary["batch_id"]).count(),
            row_count,
        )
        self.assertLessEqual(self._count_table_inserts(bank_single_sql, "bank_settlements"), 4)
        self.assertLessEqual(self._count_table_inserts(bank_single_sql, "bank_settlement_items"), 4)
        self.assertLessEqual(self._count_table_inserts(bank_single_sql, "audit_logs"), 5)
        self.assertLessEqual(self._count_savepoints(bank_single_sql), 4)

        # 4. Bank multi-header (500 headers x 2 items = 1,000 items) upload
        GatewayTransaction.objects.bulk_create(multi_gateway_objs, batch_size=1000)
        bank_multi_summary, bank_multi_sql = self._capture_sql(
            lambda: import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile(
                    "bank_multi_1k.csv",
                    "\n".join(bank_multi_rows).encode("utf-8"),
                    content_type="text/csv",
                ),
            )
        )
        self.assertEqual(bank_multi_summary["successful_records"], row_count)
        self.assertEqual(bank_multi_summary["settlements_created"], 500)
        self.assertEqual(
            BankSettlementItem.objects.filter(settlement__import_batch_id=bank_multi_summary["batch_id"]).count(),
            row_count,
        )
        self.assertLessEqual(self._count_table_inserts(bank_multi_sql, "bank_settlements"), 4)
        self.assertLessEqual(self._count_table_inserts(bank_multi_sql, "bank_settlement_items"), 4)
        self.assertLessEqual(self._count_table_inserts(bank_multi_sql, "audit_logs"), 5)
        self.assertLessEqual(self._count_savepoints(bank_multi_sql), 4)
        self.assertEqual(
            AuditLog.objects.filter(
                action="BANK_SETTLEMENT_CREATED",
                metadata__import_batch_id=bank_multi_summary["batch_id"],
            ).count(),
            500,
        )


class Perf05aStage2PaymentStreamingTests(APITestCase):
    """PERF-05A Stage 2 tests for bounded streaming CSV parsing, cross-parse-chunk duplicates, and rollbacks."""

    BUS_HEADER = "business_transaction_id,order_id,amount,currency,payment_status,transaction_date"
    GW_HEADER = "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date"

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="perf05a_s2_fin",
            email="perf05a_s2_fin@example.com",
            password="StrongPassword!123",
            role=User.Role.FINANCE,
        )

    def test_business_streaming_cross_parse_chunk_duplicates_precedence_partial_flush_and_mixed_invalid(self) -> None:
        """
        With CSV_PARSE_CHUNK_SIZE=3 and PAYMENT_IMPORT_BULK_CHUNK_SIZE=2, verifies:
        - Pre-existing DB duplicates & cross-parse-chunk duplicate order_id / business_transaction_id via real PostgreSQL
        - Flush-before-clear on trailing partial DB chunk (3rd valid row in parse chunk 1 visible to parse chunk 2)
        - Exact duplicate error messages & precedence (field validation > duplicate order_id > duplicate txn_id)
        - Mixed invalid rows alongside duplicates + unclosed caller stream
        """
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-PRE-EXIST",
            order_id="ORD-PRE-EXIST",
            amount=Decimal("25.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )

        # Parse Chunk 1 (rows 2-4): 3 valid rows -> DB chunk [2] + partial trailing DB chunk [1]
        # Parse Chunk 2 (rows 5-7): cross-chunk dup order_id against trailing row 4, cross-chunk dup txn_id, pre-existing DB dup
        # Parse Chunk 3 (rows 8-10): dual dup (order_id precedence), invalid amount on dup IDs (field precedence), valid row
        # Parse Chunk 4 (rows 11-12): blank row + malformed column count row
        csv_body = "\n".join(
            [
                self.BUS_HEADER,
                "BUS-P1-1,ORD-P1-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",  # row 2 (ok, DB chunk 1)
                "BUS-P1-2,ORD-P1-2,100.00,INR,SUCCESS,2026-12-01T10:01:00Z",  # row 3 (ok, DB chunk 1)
                "BUS-P1-3,ORD-P1-3,100.00,INR,SUCCESS,2026-12-01T10:02:00Z",  # row 4 (ok, trailing partial DB chunk)
                "BUS-P2-1,ORD-P1-3,100.00,INR,SUCCESS,2026-12-01T10:03:00Z",  # row 5 (cross-chunk dup order_id vs row 4)
                "BUS-P1-1,ORD-P2-2,100.00,INR,SUCCESS,2026-12-01T10:04:00Z",  # row 6 (cross-chunk dup txn_id vs row 2)
                "BUS-P2-3,ORD-PRE-EXIST,100.00,INR,SUCCESS,2026-12-01T10:05:00Z",  # row 7 (pre-existing DB dup order_id)
                "BUS-P1-2,ORD-P1-2,100.00,INR,SUCCESS,2026-12-01T10:06:00Z",  # row 8 (both dup -> order_id precedence)
                "BUS-P1-1,ORD-P1-1,0.00,INR,SUCCESS,2026-12-01T10:07:00Z",  # row 9 (invalid amount beats dup check)
                "BUS-P3-OK,ORD-P3-OK,150.50,USD,PENDING,2026-12-01T10:08:00Z",  # row 10 (ok)
                "   , , ",  # row 11 (blank row)
                "BUS-BAD-COLS,ORD-BAD-COLS,100.00",  # row 12 (malformed row)
            ]
        )
        uploaded = SimpleUploadedFile("bus_stream_s2.csv", csv_body.encode("utf-8"), content_type="text/csv")

        with (
            patch("apps.payments.transaction_import_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 2),
        ):
            summary = import_business_transactions_csv(user=self.finance, uploaded_file=uploaded)

        self.assertFalse(uploaded.closed)
        self.assertEqual(summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(summary["total_records"], 11)
        self.assertEqual(summary["successful_records"], 4)
        self.assertEqual(summary["failed_records"], 7)
        self.assertEqual(summary["transactions_created"], 4)
        self.assertEqual(
            BusinessTransaction.objects.filter(import_batch_id=summary["batch_id"]).count(),
            4,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action="BUSINESS_TRANSACTION_CREATED",
                metadata__import_batch_id=summary["batch_id"],
            ).count(),
            4,
        )

        errors_by_row = {err["row"]: err["error"] for err in summary["errors"]}
        self.assertEqual(errors_by_row[5], "Duplicate order_id 'ORD-P1-3'.")
        self.assertEqual(errors_by_row[6], "Duplicate business_transaction_id 'BUS-P1-1'.")
        self.assertEqual(errors_by_row[7], "Duplicate order_id 'ORD-PRE-EXIST'.")
        self.assertEqual(errors_by_row[8], "Duplicate order_id 'ORD-P1-2'.")
        self.assertIn("greater than zero", errors_by_row[9])
        self.assertEqual(errors_by_row[11], "Row is empty.")
        self.assertEqual(errors_by_row[12], "Expected 6 columns, found 3.")

    def test_gateway_streaming_cross_parse_chunk_duplicates_precedence_partial_flush_and_mixed_invalid(self) -> None:
        """
        With CSV_PARSE_CHUNK_SIZE=3 and PAYMENT_IMPORT_BULK_CHUNK_SIZE=2, verifies Gateway
        cross-parse-chunk duplicate order_id / gateway_transaction_id, pre-existing DB dups,
        trailing partial chunk flush-before-clear, precedence, and mixed invalid rows.
        """
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-PRE-EXIST",
            order_id="ORD-GW-PRE-EXIST",
            amount=Decimal("25.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )

        csv_body = "\n".join(
            [
                self.GW_HEADER,
                "GW-P1-1,ORD-GW-P1-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",  # row 2 (ok, DB chunk 1)
                "GW-P1-2,ORD-GW-P1-2,100.00,INR,SUCCESS,2026-12-01T10:01:00Z",  # row 3 (ok, DB chunk 1)
                "GW-P1-3,ORD-GW-P1-3,100.00,INR,SUCCESS,2026-12-01T10:02:00Z",  # row 4 (ok, trailing partial DB chunk)
                "GW-P2-1,ORD-GW-P1-3,100.00,INR,SUCCESS,2026-12-01T10:03:00Z",  # row 5 (cross-chunk dup order_id vs row 4)
                "GW-P1-1,ORD-GW-P2-2,100.00,INR,SUCCESS,2026-12-01T10:04:00Z",  # row 6 (cross-chunk dup gw_txn_id vs row 2)
                "GW-PRE-EXIST,ORD-GW-P2-3,100.00,INR,SUCCESS,2026-12-01T10:05:00Z",  # row 7 (pre-existing DB dup gw_txn_id)
                "GW-P1-2,ORD-GW-P1-2,100.00,INR,SUCCESS,2026-12-01T10:06:00Z",  # row 8 (both dup -> order_id precedence)
                "GW-P3-INV,ORD-GW-P3-INV,100.00,EUR,SUCCESS,2026-12-01T10:07:00Z",  # row 9 (invalid currency)
                "GW-P3-OK,ORD-GW-P3-OK,250.00,USD,FAILED,2026-12-01T10:08:00Z",  # row 10 (ok)
            ]
        )
        uploaded = SimpleUploadedFile("gw_stream_s2.csv", csv_body.encode("utf-8"), content_type="text/csv")

        with (
            patch("apps.payments.transaction_import_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 2),
        ):
            summary = import_gateway_transactions_csv(user=self.finance, uploaded_file=uploaded)

        self.assertFalse(uploaded.closed)
        self.assertEqual(summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(summary["total_records"], 9)
        self.assertEqual(summary["successful_records"], 4)
        self.assertEqual(summary["failed_records"], 5)
        self.assertEqual(summary["transactions_created"], 4)
        self.assertEqual(
            GatewayTransaction.objects.filter(import_batch_id=summary["batch_id"]).count(),
            4,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action="GATEWAY_TRANSACTION_CREATED",
                metadata__import_batch_id=summary["batch_id"],
            ).count(),
            4,
        )

        errors_by_row = {err["row"]: err["error"] for err in summary["errors"]}
        self.assertEqual(errors_by_row[5], "Duplicate order_id 'ORD-GW-P1-3'.")
        self.assertEqual(errors_by_row[6], "Duplicate gateway_transaction_id 'GW-P1-1'.")
        self.assertEqual(errors_by_row[7], "Duplicate gateway_transaction_id 'GW-PRE-EXIST'.")
        self.assertEqual(errors_by_row[8], "Duplicate order_id 'ORD-GW-P1-2'.")
        self.assertIn("Unsupported currency", errors_by_row[9])

    def test_streaming_later_parse_chunk_db_and_bulk_audit_failures_roll_back_entire_import(self) -> None:
        """Unexpected DB error or bulk audit failure in Parse Chunk 2 rolls back Parse Chunk 1 cleanly."""
        bus_csv = "\n".join(
            [
                self.BUS_HEADER,
                # Parse Chunk 1 (3 rows -> DB chunk [2] + [1])
                "BUS-S2RB-1,ORD-S2RB-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "BUS-S2RB-2,ORD-S2RB-2,100.00,INR,SUCCESS,2026-12-01T10:01:00Z",
                "BUS-S2RB-3,ORD-S2RB-3,100.00,INR,SUCCESS,2026-12-01T10:02:00Z",
                # Parse Chunk 2 (2 rows -> DB chunk 3)
                "BUS-S2RB-4,ORD-S2RB-4,100.00,INR,SUCCESS,2026-12-01T10:03:00Z",
                "BUS-S2RB-5,ORD-S2RB-5,100.00,INR,SUCCESS,2026-12-01T10:04:00Z",
            ]
        )
        orig_bus_bulk = BusinessTransaction.objects.bulk_create
        db_calls = {"n": 0}

        def _fail_third_db_bulk(objs, *args, **kwargs):
            db_calls["n"] += 1
            if db_calls["n"] == 3:
                raise DatabaseError("simulated PostgreSQL failure in parse chunk 2")
            return orig_bus_bulk(objs, *args, **kwargs)

        with (
            patch("apps.payments.transaction_import_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 2),
            patch.object(BusinessTransaction.objects, "bulk_create", side_effect=_fail_third_db_bulk),
        ):
            with self.assertRaises(DatabaseError):
                import_business_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bus_pc2_db_fail.csv", bus_csv.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(BusinessTransaction.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BUSINESS_TRANSACTION_CREATED").count(), 0)
        self.assertEqual(
            ImportBatch.objects.get(file_name="bus_pc2_db_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

        # Gateway Parse Chunk 2 bulk AuditLog failure rolls back Parse Chunk 1 cleanly too.
        gw_csv = "\n".join(
            [
                self.GW_HEADER,
                "GW-S2RB-1,ORD-GW-S2RB-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "GW-S2RB-2,ORD-GW-S2RB-2,100.00,INR,SUCCESS,2026-12-01T10:01:00Z",
                "GW-S2RB-3,ORD-GW-S2RB-3,100.00,INR,SUCCESS,2026-12-01T10:02:00Z",
                "GW-S2RB-4,ORD-GW-S2RB-4,100.00,INR,SUCCESS,2026-12-01T10:03:00Z",
                "GW-S2RB-5,ORD-GW-S2RB-5,100.00,INR,SUCCESS,2026-12-01T10:04:00Z",
            ]
        )
        orig_audit_bulk = AuditLog.objects.bulk_create
        audit_calls = {"n": 0}

        def _fail_third_audit_bulk(objs, *args, **kwargs):
            audit_calls["n"] += 1
            if audit_calls["n"] == 3:
                raise OperationalError("simulated bulk audit failure in parse chunk 2")
            return orig_audit_bulk(objs, *args, **kwargs)

        with (
            patch("apps.payments.transaction_import_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.transaction_import_services.PAYMENT_IMPORT_BULK_CHUNK_SIZE", 2),
            patch("apps.users.audit_services.AuditLog.objects.bulk_create", side_effect=_fail_third_audit_bulk),
        ):
            with self.assertRaises(OperationalError):
                import_gateway_transactions_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("gw_pc2_audit_fail.csv", gw_csv.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(GatewayTransaction.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="GATEWAY_TRANSACTION_CREATED").count(), 0)
        self.assertEqual(
            ImportBatch.objects.get(file_name="gw_pc2_audit_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_streaming_unseekable_upload_spool_closed_on_success_and_error(self) -> None:
        """Closes spooled temporary stream on both success and failure paths while leaving caller stream open."""

        class _UnseekableUploadStream:
            def __init__(self, payload: bytes, name: str) -> None:
                self._buf = io.BytesIO(payload)
                self.name = name
                self.closed = False

            def seekable(self) -> bool:
                return False

            def seek(self, *_args, **_kwargs):
                raise io.UnsupportedOperation("not seekable")

            def read(self, size: int = -1) -> bytes:
                return self._buf.read(size)

            def close(self) -> None:
                self.closed = True

        # 1. Success path closes spool, keeps caller stream open
        created_spools = []
        orig_validate_stream = transaction_import_services.validate_csv_upload_stream

        def _capture_spool(uploaded):
            name, digest, stream = orig_validate_stream(uploaded)
            created_spools.append(stream)
            return name, digest, stream

        ok_csv = "\n".join(
            [
                self.BUS_HEADER,
                "BUS-US-1,ORD-US-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
            ]
        ).encode("utf-8")
        ok_source = _UnseekableUploadStream(ok_csv, "ok_unseekable.csv")
        with patch("apps.payments.transaction_import_services.validate_csv_upload_stream", side_effect=_capture_spool):
            summary = import_business_transactions_csv(user=self.finance, uploaded_file=ok_source)

        self.assertEqual(summary["successful_records"], 1)
        self.assertFalse(ok_source.closed)
        self.assertEqual(len(created_spools), 1)
        self.assertTrue(created_spools[0].closed)

        # 2. Structural failure path closes spool cleanly too
        bad_header_csv = b"wrong_col,order_id\n1,2\n"
        bad_source = _UnseekableUploadStream(bad_header_csv, "bad_hdr_unseekable.csv")
        with patch("apps.payments.transaction_import_services.validate_csv_upload_stream", side_effect=_capture_spool):
            with self.assertRaises(Exception):
                import_business_transactions_csv(user=self.finance, uploaded_file=bad_source)

        self.assertFalse(bad_source.closed)
        self.assertEqual(len(created_spools), 2)
        self.assertTrue(created_spools[1].closed)


class Perf05aStage3BankStreamingTests(APITestCase):
    """PERF-05A Stage 3 tests for streaming Bank Settlement CSV imports, cross-chunk state, and scale metrics."""

    BANK_HEADER = (
        "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
        "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount"
    )

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="perf05a_s3_fin",
            email="perf05a_s3_fin@example.com",
            password="StrongPassword!123",
            role=User.Role.FINANCE,
        )

    def _create_gateways(self, prefix: str, count: int) -> list[GatewayTransaction]:
        objs = [
            GatewayTransaction(
                gateway_transaction_id=f"{prefix}-{idx}",
                order_id=f"ORD-{prefix}-{idx}",
                amount=Decimal("10.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc) + timedelta(seconds=idx),
                created_by=self.finance,
            )
            for idx in range(1, count + 1)
        ]
        return GatewayTransaction.objects.bulk_create(objs, batch_size=1000)

    def test_bank_streaming_cross_chunk_header_items_mismatch_dup_pair_prior_conflict_and_mixed_invalid(self) -> None:
        """
        With CSV_PARSE_CHUNK_SIZE=3 and BANK_IMPORT_BULK_CHUNK_SIZE=2 using real PostgreSQL:
        - Flush-before-clear persists Parse Chunk 1 headers/items cleanly for Parse Chunk 2+
        - Header created in Parse Chunk 1 accepts items in Parse Chunk 2 without duplicate headers/audits
        - Cross-chunk header mismatch, cross-chunk duplicate item pair exact error, prior-batch ref conflict,
          and mixed invalid rows are all rejected accurately while leaving caller stream open
        """
        self._create_gateways("GW-S3", 6)

        prior_batch = ImportBatch.objects.create(
            source_type=ImportBatch.SourceType.BANK,
            file_name="prior_s3.csv",
            file_hash="b" * 64,
            uploaded_by=self.finance,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        BankSettlement.objects.create(
            settlement_reference="STL-PRIOR-S3",
            settlement_date=date(2026, 11, 30),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=prior_batch,
            created_by=self.finance,
        )

        # Parse Chunk 1 (rows 2-4): STL-SPAN-1 (row 2), STL-SPAN-2 (row 3), STL-SPAN-1 (row 4 trailing partial flush)
        # Parse Chunk 2 (rows 5-7): cross-chunk item on STL-SPAN-1, cross-chunk dup pair (row 4), header mismatch
        # Parse Chunk 3 (rows 8-10): prior-batch ref conflict, unknown gateway, blank row
        # Parse Chunk 4 (rows 11-13): malformed row, bad net formula, valid cross-chunk item for STL-SPAN-2
        csv_body = "\n".join(
            [
                self.BANK_HEADER,
                "STL-SPAN-1,2026-12-01,INR,300.00,0.00,0.00,0.00,300.00,GW-S3-1,100.00",  # row 2 ok
                "STL-SPAN-2,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-S3-2,100.00",  # row 3 ok
                "STL-SPAN-1,2026-12-01,INR,300.00,0.00,0.00,0.00,300.00,GW-S3-3,100.00",  # row 4 ok (partial flush)
                "STL-SPAN-1,2026-12-01,INR,300.00,0.00,0.00,0.00,300.00,GW-S3-4,100.00",  # row 5 ok cross-chunk item
                "STL-SPAN-1,2026-12-01,INR,300.00,0.00,0.00,0.00,300.00,GW-S3-3,100.00",  # row 6 cross-chunk dup pair
                "STL-SPAN-1,2026-12-01,INR,350.00,0.00,0.00,0.00,350.00,GW-S3-5,100.00",  # row 7 header mismatch
                "STL-PRIOR-S3,2026-11-30,INR,100.00,0.00,0.00,0.00,100.00,GW-S3-6,100.00",  # row 8 prior batch conflict
                "STL-SPAN-2,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-S3-UNKNOWN,100.00",  # row 9 unknown gw
                "  , , , , , , , , , ",  # row 10 blank row
                "STL-SPAN-2,2026-12-01",  # row 11 malformed columns
                "STL-SPAN-1,2026-12-01,INR,300.00,0.00,0.00,0.00,999.00,GW-S3-6,100.00",  # row 12 bad formula
                "STL-SPAN-2,2026-12-01,INR,200.00,0.00,0.00,0.00,200.00,GW-S3-5,100.00",  # row 13 ok cross-chunk item
            ]
        )
        uploaded = SimpleUploadedFile("bank_stream_s3.csv", csv_body.encode("utf-8"), content_type="text/csv")

        with (
            patch("apps.payments.settlement_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2),
        ):
            summary = import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded)

        self.assertFalse(uploaded.closed)
        self.assertEqual(summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(summary["total_records"], 12)
        self.assertEqual(summary["successful_records"], 5)
        self.assertEqual(summary["failed_records"], 7)
        self.assertEqual(summary["settlements_created"], 2)
        self.assertEqual(
            AuditLog.objects.filter(
                action="BANK_SETTLEMENT_CREATED",
                metadata__import_batch_id=summary["batch_id"],
            ).count(),
            2,
        )

        stl1 = BankSettlement.objects.get(settlement_reference="STL-SPAN-1")
        stl2 = BankSettlement.objects.get(settlement_reference="STL-SPAN-2")
        self.assertEqual(
            set(stl1.items.values_list("gateway_transaction__gateway_transaction_id", flat=True)),
            {"GW-S3-1", "GW-S3-3", "GW-S3-4"},
        )
        self.assertEqual(
            set(stl2.items.values_list("gateway_transaction__gateway_transaction_id", flat=True)),
            {"GW-S3-2", "GW-S3-5"},
        )

        errors_by_row = {err["row"]: err["error"] for err in summary["errors"]}
        self.assertEqual(
            errors_by_row[6],
            "Duplicate gateway_transaction_id 'GW-S3-3' within settlement 'STL-SPAN-1'.",
        )
        self.assertEqual(
            errors_by_row[7],
            "Settlement header values for 'STL-SPAN-1' do not match earlier rows in this file.",
        )
        self.assertIn(f"was already imported in batch #{prior_batch.id}", errors_by_row[8])
        self.assertEqual(errors_by_row[9], "Unknown gateway_transaction_id 'GW-S3-UNKNOWN'.")
        self.assertEqual(errors_by_row[10], "Row is empty.")
        self.assertEqual(errors_by_row[11], "Expected 10 columns, found 2.")
        self.assertIn("does not match expected formula", errors_by_row[12])

    def test_bank_streaming_later_parse_chunk_failures_roll_back_entire_import(self) -> None:
        """Parse Chunk 2 header, item, and bulk audit failures roll back Parse Chunk 1 completely."""
        self._create_gateways("GW-S3RB", 5)

        csv_body = "\n".join(
            [
                self.BANK_HEADER,
                # Parse Chunk 1 (rows 2-4 -> DB chunk [2] + trailing [1])
                "STL-S3RB-1,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RB-1,100.00",
                "STL-S3RB-2,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RB-2,100.00",
                "STL-S3RB-3,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RB-3,100.00",
                # Parse Chunk 2 (rows 5-6 -> DB chunk 3)
                "STL-S3RB-4,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RB-4,100.00",
                "STL-S3RB-5,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RB-5,100.00",
            ]
        )

        # 1. Header bulk_create failure in Parse Chunk 2
        orig_header_bulk = BankSettlement.objects.bulk_create
        hdr_calls = {"n": 0}

        def _fail_third_header_bulk(objs, *args, **kwargs):
            hdr_calls["n"] += 1
            if hdr_calls["n"] == 3:
                raise DatabaseError("simulated BankSettlement bulk failure in parse chunk 2")
            return orig_header_bulk(objs, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2),
            patch.object(BankSettlement.objects, "bulk_create", side_effect=_fail_third_header_bulk),
        ):
            with self.assertRaises(DatabaseError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bank_pc2_hdr_fail.csv", csv_body.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        self.assertEqual(
            ImportBatch.objects.get(file_name="bank_pc2_hdr_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

        # 2. Item bulk_create failure in Parse Chunk 2
        orig_item_bulk = BankSettlementItem.objects.bulk_create
        item_calls = {"n": 0}

        def _fail_third_item_bulk(objs, *args, **kwargs):
            item_calls["n"] += 1
            if item_calls["n"] == 3:
                raise DatabaseError("simulated BankSettlementItem bulk failure in parse chunk 2")
            return orig_item_bulk(objs, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2),
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_third_item_bulk),
        ):
            with self.assertRaises(DatabaseError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bank_pc2_item_fail.csv", csv_body.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        self.assertEqual(
            ImportBatch.objects.get(file_name="bank_pc2_item_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

        # 3. Bulk audit failure in Parse Chunk 2
        orig_audit_bulk = AuditLog.objects.bulk_create
        audit_calls = {"n": 0}

        def _fail_third_audit_bulk(objs, *args, **kwargs):
            audit_calls["n"] += 1
            if audit_calls["n"] == 3:
                raise OperationalError("simulated Bank audit bulk failure in parse chunk 2")
            return orig_audit_bulk(objs, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2),
            patch("apps.users.audit_services.AuditLog.objects.bulk_create", side_effect=_fail_third_audit_bulk),
        ):
            with self.assertRaises(OperationalError):
                import_bank_settlements_csv(
                    user=self.finance,
                    uploaded_file=SimpleUploadedFile("bank_pc2_audit_fail.csv", csv_body.encode("utf-8"), content_type="text/csv"),
                )

        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        self.assertEqual(
            ImportBatch.objects.get(file_name="bank_pc2_audit_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_bank_streaming_chunk_replay_isolation_and_cache_consistency_across_parse_chunks(self) -> None:
        """
        Parse Chunk 2 expected item unique violation replays only the failed Parse Chunk 2 DB chunk
        (never Parse Chunk 1) and preserves cache consistency without retaining failed headers.
        """
        self._create_gateways("GW-S3RPL", 5)

        class _ItemUniqueConflict(psycopg.errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="payments_bank_item_unique_settle_gw")

        item_unique_err = IntegrityError("simulated chunk 2 item unique conflict")
        item_unique_err.__cause__ = _ItemUniqueConflict("duplicate (settlement_id, gateway_transaction_id)")

        csv_body = "\n".join(
            [
                self.BANK_HEADER,
                # Parse Chunk 1 (rows 2-4 -> bulk DB chunks [2] + [1], no replay)
                "STL-S3RPL-1,2026-12-01,INR,400.00,0.00,0.00,0.00,400.00,GW-S3RPL-1,100.00",
                "STL-S3RPL-1,2026-12-01,INR,400.00,0.00,0.00,0.00,400.00,GW-S3RPL-2,100.00",
                "STL-S3RPL-1,2026-12-01,INR,400.00,0.00,0.00,0.00,400.00,GW-S3RPL-3,100.00",
                # Parse Chunk 2 (rows 5-6 -> DB chunk 3 fails bulk_create, replays row 5 ok + row 6 item fail)
                "STL-S3RPL-1,2026-12-01,INR,400.00,0.00,0.00,0.00,400.00,GW-S3RPL-4,100.00",
                "STL-S3RPL-2,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RPL-5,100.00",
                # Parse Chunk 3 (row 7 -> STL-S3RPL-2 must NOT be poisoned in cache/ref set; creates cleanly)
                "STL-S3RPL-2,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3RPL-5,100.00",
            ]
        )

        orig_item_bulk = BankSettlementItem.objects.bulk_create
        orig_item_save = BankSettlementItem.save
        orig_process = settlement_services._process_settlement_row
        state = {"bulk_calls": 0, "replayed_rows": [], "observed_caches": []}

        def _fail_third_bulk(objs, *args, **kwargs):
            state["bulk_calls"] += 1
            if state["bulk_calls"] == 3:
                raise item_unique_err
            return orig_item_bulk(objs, *args, **kwargs)

        def _spy_process(*, row_number, settlement_cache, **kwargs):
            state["replayed_rows"].append(row_number)
            try:
                return orig_process(row_number=row_number, settlement_cache=settlement_cache, **kwargs)
            finally:
                state["observed_caches"].append(set(settlement_cache.keys()))

        def _fail_row6_save(item_self, *args, **kwargs):
            if item_self.row_number == 6:
                raise item_unique_err
            return orig_item_save(item_self, *args, **kwargs)

        with (
            patch("apps.payments.settlement_services.CSV_PARSE_CHUNK_SIZE", 3),
            patch("apps.payments.settlement_services.BANK_IMPORT_BULK_CHUNK_SIZE", 2),
            patch.object(BankSettlementItem.objects, "bulk_create", side_effect=_fail_third_bulk),
            patch("apps.payments.settlement_services._process_settlement_row", side_effect=_spy_process),
            patch.object(BankSettlementItem, "save", _fail_row6_save),
        ):
            summary = import_bank_settlements_csv(
                user=self.finance,
                uploaded_file=SimpleUploadedFile("bank_s3_replay.csv", csv_body.encode("utf-8"), content_type="text/csv"),
            )

        self.assertEqual(summary["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(summary["settlements_created"], 2)
        self.assertEqual(summary["successful_records"], 5)
        self.assertEqual(summary["failed_records"], 1)
        # Only rows 5 & 6 from failed DB chunk in Parse Chunk 2 were replayed.
        self.assertEqual(state["replayed_rows"], [5, 6])
        self.assertEqual(state["observed_caches"][0], {"STL-S3RPL-1"})
        self.assertEqual(state["observed_caches"][1], {"STL-S3RPL-1"})
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-S3RPL-1").items.count(), 4)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-S3RPL-2").items.count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(
                action="BANK_SETTLEMENT_CREATED",
                metadata__import_batch_id=summary["batch_id"],
            ).count(),
            2,
        )

    def test_bank_streaming_spool_cleanup_across_success_structural_error_and_batch_start_failure(self) -> None:
        """Closes spooled stream on success, CSV structure error, and start_import_batch failure without closing source."""
        self._create_gateways("GW-S3SP", 1)

        class _UnseekableUploadStream:
            def __init__(self, payload: bytes, name: str) -> None:
                self._buf = io.BytesIO(payload)
                self.name = name
                self.closed = False

            def seekable(self) -> bool:
                return False

            def seek(self, *_args, **_kwargs):
                raise io.UnsupportedOperation("not seekable")

            def read(self, size: int = -1) -> bytes:
                return self._buf.read(size)

            def close(self) -> None:
                self.closed = True

        created_spools = []
        orig_validate_stream = settlement_services.validate_csv_upload_stream

        def _capture_spool(uploaded):
            name, digest, stream = orig_validate_stream(uploaded)
            created_spools.append(stream)
            return name, digest, stream

        ok_csv = (
            self.BANK_HEADER
            + "\nSTL-S3SP-1,2026-12-01,INR,100.00,0.00,0.00,0.00,100.00,GW-S3SP-1,100.00\n"
        ).encode("utf-8")

        # 1. Success
        src_ok = _UnseekableUploadStream(ok_csv, "bank_sp_ok.csv")
        with patch("apps.payments.settlement_services.validate_csv_upload_stream", side_effect=_capture_spool):
            summary = import_bank_settlements_csv(user=self.finance, uploaded_file=src_ok)
        self.assertEqual(summary["successful_records"], 1)
        self.assertFalse(src_ok.closed)
        self.assertTrue(created_spools[0].closed)

        # 2. Structural error
        src_bad_hdr = _UnseekableUploadStream(b"wrong,header\n1,2\n", "bank_sp_bad.csv")
        with patch("apps.payments.settlement_services.validate_csv_upload_stream", side_effect=_capture_spool):
            with self.assertRaises(Exception):
                import_bank_settlements_csv(user=self.finance, uploaded_file=src_bad_hdr)
        self.assertFalse(src_bad_hdr.closed)
        self.assertTrue(created_spools[1].closed)

        # 3. start_import_batch failure
        src_start_fail = _UnseekableUploadStream(ok_csv, "bank_sp_start_fail.csv")
        with (
            patch("apps.payments.settlement_services.validate_csv_upload_stream", side_effect=_capture_spool),
            patch("apps.payments.settlement_services.start_import_batch", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaisesMessage(RuntimeError, "boom"):
                import_bank_settlements_csv(user=self.finance, uploaded_file=src_start_fail)
        self.assertFalse(src_start_fail.closed)
        self.assertTrue(created_spools[2].closed)

    def test_fetch_existing_settlement_item_pairs_chunking_and_batch_isolation(self) -> None:
        """Chunks both ID dimensions cleanly within _LOOKUP_CHUNK_SIZE and filters strictly by batch_id."""
        gws = self._create_gateways("GW-PAIR", 3)
        batch_a = ImportBatch.objects.create(
            source_type=ImportBatch.SourceType.BANK,
            file_name="pair_a.csv",
            file_hash="c" * 64,
            uploaded_by=self.finance,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        batch_b = ImportBatch.objects.create(
            source_type=ImportBatch.SourceType.BANK,
            file_name="pair_b.csv",
            file_hash="d" * 64,
            uploaded_by=self.finance,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        stls_a = [
            BankSettlement.objects.create(
                settlement_reference=f"STL-PA-{i}",
                settlement_date=date(2026, 12, 1),
                currency="INR",
                gross_amount=Decimal("100.00"),
                fee_amount=Decimal("0.00"),
                refund_amount=Decimal("0.00"),
                adjustment_amount=Decimal("0.00"),
                net_amount=Decimal("100.00"),
                import_batch=batch_a,
                created_by=self.finance,
            )
            for i in range(1, 4)
        ]
        stl_other = BankSettlement.objects.create(
            settlement_reference="STL-PB-1",
            settlement_date=date(2026, 12, 1),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=batch_b,
            created_by=self.finance,
        )
        BankSettlementItem.objects.create(
            settlement=stls_a[0],
            gateway_transaction=gws[0],
            item_amount=Decimal("10.00"),
            row_number=2,
        )
        BankSettlementItem.objects.create(
            settlement=stls_a[2],
            gateway_transaction=gws[2],
            item_amount=Decimal("10.00"),
            row_number=3,
        )
        BankSettlementItem.objects.create(
            settlement=stl_other,
            gateway_transaction=gws[1],
            item_amount=Decimal("10.00"),
            row_number=2,
        )

        # Empty input dimension short-circuits with 0 SQL queries.
        with CaptureQueriesContext(connection) as empty_ctx:
            self.assertEqual(
                _fetch_existing_settlement_item_pairs(
                    batch_id=batch_a.id,
                    settlement_ids=set(),
                    gateway_txn_ids={gws[0].id},
                ),
                set(),
            )
        self.assertEqual(len(empty_ctx), 0)

        # _LOOKUP_CHUNK_SIZE=5 -> dim_chunk_size=(5-1)//2=2 -> 3x3 IDs split into ceil(3/2)*ceil(3/2)=4 queries
        with (
            patch("apps.payments.settlement_services._LOOKUP_CHUNK_SIZE", 5),
            CaptureQueriesContext(connection) as ctx,
        ):
            pairs = _fetch_existing_settlement_item_pairs(
                batch_id=batch_a.id,
                settlement_ids={s.id for s in stls_a} | {stl_other.id},
                gateway_txn_ids={g.id for g in gws},
            )
        self.assertEqual(len(ctx), 4)
        self.assertEqual(
            pairs,
            {
                ("STL-PA-1", gws[0].id),
                ("STL-PA-3", gws[2].id),
            },
        )

    def test_bank_streaming_scale_sql_counts_runtime_and_memory_benchmarks(self) -> None:
        """
        Measures real PostgreSQL SQL counts, INSERTs, savepoints, item-pair lookups, runtime, and
        tracemalloc peak across 1,000 rows, 5,001 rows (parse-chunk boundary), 6,000 single-header
        rows, and 6,000 multi-header rows spanning multiple parse chunks.
        """
        def _run_measured(label: str, csv_text: str, fname: str) -> dict[str, object]:
            sql_statements: list[str] = []

            def _wrapper(execute, sql, params, many, context):
                sql_statements.append(sql)
                return execute(sql, params, many, context)

            uploaded = SimpleUploadedFile(fname, csv_text.encode("utf-8"), content_type="text/csv")
            tracemalloc.start()
            t0 = time.perf_counter()
            try:
                with connection.execute_wrapper(_wrapper):
                    summary = import_bank_settlements_csv(user=self.finance, uploaded_file=uploaded)
            finally:
                elapsed = time.perf_counter() - t0
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

            selects = [s for s in sql_statements if s.lstrip().upper().startswith("SELECT")]
            item_selects = [s for s in selects if 'FROM "bank_settlement_items"' in s]
            stl_inserts = sum(
                1 for s in sql_statements if s.lstrip().upper().startswith('INSERT INTO "BANK_SETTLEMENTS"')
            )
            item_inserts = sum(
                1 for s in sql_statements if s.lstrip().upper().startswith('INSERT INTO "BANK_SETTLEMENT_ITEMS"')
            )
            audit_inserts = sum(
                1 for s in sql_statements if s.lstrip().upper().startswith('INSERT INTO "AUDIT_LOGS"')
            )
            savepoints = sum(1 for s in sql_statements if s.lstrip().upper().startswith("SAVEPOINT "))

            metrics = {
                "label": label,
                "successful_records": summary["successful_records"],
                "settlements_created": summary["settlements_created"],
                "total_sql": len(sql_statements),
                "selects": len(selects),
                "item_selects": len(item_selects),
                "stl_inserts": stl_inserts,
                "item_inserts": item_inserts,
                "audit_inserts": audit_inserts,
                "savepoints": savepoints,
                "elapsed_sec": round(elapsed, 4),
                "peak_kib": round(peak_bytes / 1024.0, 2),
            }
            print(f"[STAGE3_BENCH] {metrics}")
            return metrics

        # 1. 1,000 rows single header (within 1 parse chunk -> 0 item SELECTs)
        gws_1k = self._create_gateways("GW-BMK-1K", 1000)
        rows_1k = [
            self.BANK_HEADER,
            *[
                f"STL-BMK-1K,2026-12-01,INR,10000.00,0.00,0.00,0.00,10000.00,{gws_1k[i].gateway_transaction_id},10.00"
                for i in range(1000)
            ],
        ]
        m_1k = _run_measured("1000_single", "\n".join(rows_1k), "bmk_1k.csv")
        self.assertEqual(m_1k["successful_records"], 1000)
        self.assertEqual(m_1k["settlements_created"], 1)
        self.assertEqual(m_1k["item_selects"], 0)
        self.assertEqual(m_1k["item_inserts"], 1)
        self.assertEqual(m_1k["stl_inserts"], 1)
        self.assertLessEqual(m_1k["savepoints"], 4)

        # 2. 5,001 rows single settlement spanning 2 parse chunks (5000 + 1)
        gws_5001 = self._create_gateways("GW-BMK-5K", 5001)
        rows_5001 = [
            self.BANK_HEADER,
            *[
                f"STL-BMK-5001,2026-12-01,INR,50010.00,0.00,0.00,0.00,50010.00,{gws_5001[i].gateway_transaction_id},10.00"
                for i in range(5001)
            ],
        ]
        m_5001 = _run_measured("5001_single", "\n".join(rows_5001), "bmk_5001.csv")
        self.assertEqual(m_5001["successful_records"], 5001)
        self.assertEqual(m_5001["settlements_created"], 1)
        self.assertEqual(m_5001["stl_inserts"], 1)
        self.assertEqual(m_5001["item_inserts"], 6)
        self.assertEqual(m_5001["item_selects"], 1)
        self.assertEqual(m_5001["savepoints"], 9)

        # 3. 6,000 rows single settlement spanning 2 parse chunks (5000 + 1000)
        gws_6ks = self._create_gateways("GW-BMK-6KS", 6000)
        rows_6k_single = [
            self.BANK_HEADER,
            *[
                f"STL-BMK-6KS,2026-12-01,INR,60000.00,0.00,0.00,0.00,60000.00,{gws_6ks[i].gateway_transaction_id},10.00"
                for i in range(6000)
            ],
        ]
        m_6ks = _run_measured("6000_single", "\n".join(rows_6k_single), "bmk_6k_single.csv")
        self.assertEqual(m_6ks["successful_records"], 6000)
        self.assertEqual(m_6ks["settlements_created"], 1)
        self.assertEqual(m_6ks["stl_inserts"], 1)
        self.assertEqual(m_6ks["item_inserts"], 6)
        self.assertEqual(m_6ks["item_selects"], 1)
        self.assertEqual(m_6ks["savepoints"], 9)

        # 4. 6,000 rows multi-header (3,000 headers x 2 items each, second item of every header in Parse Chunk 2)
        gws_6km = self._create_gateways("GW-BMK-6KM", 6000)
        rows_6k_multi = [self.BANK_HEADER]
        for idx in range(3000):
            rows_6k_multi.append(
                f"STL-BMK-M-{idx:04d},2026-12-01,INR,20.00,0.00,0.00,0.00,20.00,{gws_6km[idx].gateway_transaction_id},10.00"
            )
        for idx in range(3000):
            rows_6k_multi.append(
                f"STL-BMK-M-{idx:04d},2026-12-01,INR,20.00,0.00,0.00,0.00,20.00,{gws_6km[3000 + idx].gateway_transaction_id},10.00"
            )
        m_6km = _run_measured("6000_multi", "\n".join(rows_6k_multi), "bmk_6k_multi.csv")
        self.assertEqual(m_6km["successful_records"], 6000)
        self.assertEqual(m_6km["settlements_created"], 3000)
        self.assertEqual(m_6km["stl_inserts"], 3)
        self.assertEqual(m_6km["item_inserts"], 6)
        self.assertEqual(m_6km["item_selects"], 1)
        self.assertEqual(m_6km["savepoints"], 9)
        self.assertEqual(
            AuditLog.objects.filter(
                action="BANK_SETTLEMENT_CREATED",
                metadata__import_batch_id=ImportBatch.objects.get(file_name="bmk_6k_multi.csv").id,
            ).count(),
            3000,
        )


class Perf05BPhase1ModelAndAdminTests(TestCase):
    """Verify PERF-05B Phase 1 ImportBatch updates, ImportJob, ImportStagedFile, and Admin."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="phase1_importer",
            email="phase1_importer@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )

    def _make_batch(self, *, suffix: str, import_status: str = ImportBatch.ImportStatus.QUEUED) -> ImportBatch:
        return ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name=f"phase1_{suffix}.csv",
            file_hash=hashlib.sha256(f"phase1-{suffix}".encode("utf-8")).hexdigest(),
            import_status=import_status,
        )

    def test_import_batch_queued_status_fields_and_uniqueness(self) -> None:
        """ImportBatch supports QUEUED uniqueness blocking and persisted result/error metadata."""
        queued = self._make_batch(suffix="queued", import_status=ImportBatch.ImportStatus.QUEUED)
        self.assertFalse(queued.is_eligible_for_reconciliation)
        self.assertEqual(queued.settlements_created, 0)
        self.assertEqual(queued.error_summary, [])
        self.assertEqual(queued.failure_reason, "")

        # Duplicate QUEUED / PROCESSING / COMPLETED for same source_type + file_hash must fail
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportBatch.objects.create(
                    uploaded_by=self.user,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    file_name="phase1_queued_dup.csv",
                    file_hash=queued.file_hash,
                    import_status=ImportBatch.ImportStatus.QUEUED,
                )

        # Updating new summary fields persists cleanly
        queued.import_status = ImportBatch.ImportStatus.FAILED
        queued.failure_reason = "All rows rejected."
        queued.error_summary = [{"row": 2, "error": "Invalid amount"}]
        queued.save(update_fields=["import_status", "failure_reason", "error_summary"])
        queued.refresh_from_db()
        self.assertEqual(queued.failure_reason, "All rows rejected.")
        self.assertEqual(queued.error_summary, [{"row": 2, "error": "Invalid amount"}])

        # Re-upload after FAILED is allowed
        reupload = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="phase1_queued_reupload.csv",
            file_hash=queued.file_hash,
            import_status=ImportBatch.ImportStatus.QUEUED,
        )
        self.assertIsNotNone(reupload.id)

    def test_import_job_valid_counter_and_status_combinations(self) -> None:
        """Verify valid ImportJob retry_count/attempt_count progressions through terminal states."""
        batch = self._make_batch(suffix="valid_prog")
        job = ImportJob.objects.create(import_batch=batch)
        self.assertEqual(job.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual(job.attempt_count, 0)
        self.assertEqual(job.retry_count, 0)
        self.assertEqual(job.max_attempts, 3)

        # Attempt 1 -> PROCESSING -> Retry #1 QUEUED -> Attempt 2 -> Retry #2 QUEUED -> Attempt 3 -> COMPLETED
        lease = dj_timezone.now() + timedelta(seconds=90)
        job.status = ImportJob.JobStatus.PROCESSING
        job.attempt_count = 1
        job.retry_count = 0
        job.execution_token = uuid.uuid4()
        job.lease_expires_at = lease
        job.current_phase = ImportJob.Phase.PARSING_AND_INGESTING
        job.save()

        job.status = ImportJob.JobStatus.QUEUED
        job.retry_count = 1
        job.execution_token = None
        job.lease_expires_at = None
        job.save()

        job.status = ImportJob.JobStatus.PROCESSING
        job.attempt_count = 2
        job.execution_token = uuid.uuid4()
        job.lease_expires_at = lease
        job.save()

        job.status = ImportJob.JobStatus.QUEUED
        job.retry_count = 2
        job.execution_token = None
        job.lease_expires_at = None
        job.save()

        job.status = ImportJob.JobStatus.PROCESSING
        job.attempt_count = 3
        job.execution_token = uuid.uuid4()
        job.lease_expires_at = lease
        job.save()

        job.status = ImportJob.JobStatus.COMPLETED
        job.current_phase = ImportJob.Phase.COMPLETED
        job.completed_at = dj_timezone.now()
        job.save()
        job.refresh_from_db()
        self.assertEqual((job.attempt_count, job.retry_count), (3, 2))

        # FAILED while still QUEUED (both initial 0/0 and waiting retry 1/1)
        b_fail_q0 = self._make_batch(suffix="fq0")
        ImportJob.objects.create(
            import_batch=b_fail_q0,
            status=ImportJob.JobStatus.FAILED,
            current_phase=ImportJob.Phase.FAILED,
            attempt_count=0,
            retry_count=0,
        )
        b_fail_q1 = self._make_batch(suffix="fq1")
        ImportJob.objects.create(
            import_batch=b_fail_q1,
            status=ImportJob.JobStatus.FAILED,
            current_phase=ImportJob.Phase.FAILED,
            attempt_count=1,
            retry_count=1,
        )

        # FAILED during PROCESSING (both initial 1/0 and final exhausted 3/2)
        b_fail_p = self._make_batch(suffix="fp3")
        ImportJob.objects.create(
            import_batch=b_fail_p,
            status=ImportJob.JobStatus.FAILED,
            current_phase=ImportJob.Phase.FAILED,
            attempt_count=3,
            retry_count=2,
        )

    def test_import_job_invalid_counters_and_constraints_rejected(self) -> None:
        """Database CheckConstraints reject invalid counter relations, enums, tokens, and duplicates."""
        lease = dj_timezone.now() + timedelta(seconds=90)
        invalid_cases = [
            # QUEUED with attempt != retry
            dict(status=ImportJob.JobStatus.QUEUED, attempt_count=1, retry_count=0, max_attempts=3),
            # QUEUED with retry_count == max_attempts (no more retries allowed)
            dict(status=ImportJob.JobStatus.QUEUED, attempt_count=3, retry_count=3, max_attempts=3),
            # PROCESSING missing execution_token
            dict(status=ImportJob.JobStatus.PROCESSING, attempt_count=1, retry_count=0, lease_expires_at=lease),
            # PROCESSING missing lease_expires_at
            dict(status=ImportJob.JobStatus.PROCESSING, attempt_count=1, retry_count=0, execution_token=uuid.uuid4()),
            # PROCESSING with attempt_count == 0
            dict(status=ImportJob.JobStatus.PROCESSING, attempt_count=0, retry_count=0, execution_token=uuid.uuid4(), lease_expires_at=lease),
            # PROCESSING with attempt_count != retry_count + 1
            dict(status=ImportJob.JobStatus.PROCESSING, attempt_count=2, retry_count=0, execution_token=uuid.uuid4(), lease_expires_at=lease),
            # COMPLETED with attempt_count == 0
            dict(status=ImportJob.JobStatus.COMPLETED, attempt_count=0, retry_count=0),
            # attempt_count > max_attempts
            dict(status=ImportJob.JobStatus.FAILED, attempt_count=4, retry_count=3, max_attempts=3),
            # max_attempts < 1
            dict(status=ImportJob.JobStatus.QUEUED, attempt_count=0, retry_count=0, max_attempts=0),
            # negative bytes_processed
            dict(status=ImportJob.JobStatus.QUEUED, attempt_count=0, retry_count=0, bytes_processed=-1),
            # invalid status
            dict(status="PAUSED", attempt_count=0, retry_count=0),
            # invalid current_phase
            dict(status=ImportJob.JobStatus.QUEUED, current_phase="UNKNOWN_PHASE", attempt_count=0, retry_count=0),
        ]
        for idx, kwargs in enumerate(invalid_cases):
            batch = self._make_batch(suffix=f"invalid_job_{idx}")
            with self.assertRaises(IntegrityError, msg=f"Case {idx} did not raise IntegrityError: {kwargs}"):
                with transaction.atomic():
                    ImportJob.objects.create(import_batch=batch, **kwargs)

        # PROTECT blocks deleting referenced batch & OneToOne blocks duplicate ImportJob
        protected_batch = self._make_batch(suffix="protected_job")
        ImportJob.objects.create(import_batch=protected_batch)
        with self.assertRaises(ProtectedError):
            protected_batch.delete()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportJob.objects.create(import_batch=protected_batch)

    def test_import_job_max_attempts_immutable_across_all_orm_paths(self) -> None:
        """max_attempts is initialized once at creation and cannot be mutated via ORM."""
        with override_settings(IMPORT_JOB_MAX_ATTEMPTS=4):
            batch1 = self._make_batch(suffix="imm_1")
            job1 = ImportJob.objects.create(import_batch=batch1)
        self.assertEqual(job1.max_attempts, 4)

        # Changing settings later does NOT change existing job1, only new jobs
        with override_settings(IMPORT_JOB_MAX_ATTEMPTS=2):
            batch2 = self._make_batch(suffix="imm_2")
            job2 = ImportJob.objects.create(import_batch=batch2)
            self.assertEqual(job2.max_attempts, 2)
            job1.refresh_from_db()
            self.assertEqual(job1.max_attempts, 4)

            # Mutating immediately after create() / refresh_from_db() raises on save()
            job1.max_attempts = 2
            with self.assertRaises(ImmutableJobConfigurationError):
                job1.save()
            with self.assertRaises(ImmutableJobConfigurationError):
                job1.save(update_fields=["max_attempts"])
            job1.refresh_from_db()
            self.assertEqual(job1.max_attempts, 4)

            # Normal unrelated field update after refresh_from_db() works
            job1.processed_records = 100
            job1.save(update_fields=["processed_records"])

            # Deferred max_attempts path blocks mutation while allowing explicit update_fields
            deferred = ImportJob.objects.defer("max_attempts").get(pk=job1.pk)
            deferred.processed_records = 200
            deferred.save(update_fields=["processed_records"])

            deferred.max_attempts = 99
            with self.assertRaises(ImmutableJobConfigurationError):
                deferred.save()
            with self.assertRaises(ImmutableJobConfigurationError):
                deferred.save(update_fields=["max_attempts"])

        # QuerySet bulk paths reject max_attempts updates
        with self.assertRaises(ImmutableJobConfigurationError):
            ImportJob.objects.filter(pk=job1.pk).update(max_attempts=9)
        with self.assertRaises(ImmutableJobConfigurationError):
            ImportJob.objects.bulk_update([job1], ["max_attempts"])
        with self.assertRaises(ImmutableJobConfigurationError):
            ImportJob.objects.bulk_create(
                [job1],
                update_conflicts=True,
                update_fields=["max_attempts"],
                unique_fields=["id"],
            )

        # Unrelated QuerySet.update() succeeds cleanly
        updated_rows = ImportJob.objects.filter(pk=job1.pk).update(processed_records=300)
        self.assertEqual(updated_rows, 1)

        # Unpersisted instance targeting existing PK via force_update=True or pk_set UPDATE must NOT bypass immutability
        bypass_force_update = ImportJob(
            pk=job1.pk,
            import_batch=batch1,
            max_attempts=9,
        )
        with self.assertRaises(ImmutableJobConfigurationError):
            bypass_force_update.save(force_update=True)

        bypass_matching_value = ImportJob(
            pk=job1.pk,
            import_batch=batch1,
            max_attempts=4,
        )
        with self.assertRaises(ImmutableJobConfigurationError):
            bypass_matching_value.save(force_update=True)

        bypass_with_update_fields = ImportJob(
            pk=job1.pk,
            import_batch=batch1,
            processed_records=777,
            max_attempts=9,
        )
        with self.assertRaises(ImmutableJobConfigurationError):
            bypass_with_update_fields.save(
                force_update=True,
                update_fields=["processed_records", "max_attempts"],
            )

        bypass_pk_set = ImportJob(
            pk=job1.pk,
            import_batch=batch1,
            max_attempts=9,
        )
        with self.assertRaises(ImmutableJobConfigurationError):
            bypass_pk_set.save()

        job1.refresh_from_db()
        self.assertEqual(job1.max_attempts, 4)

        # Safe force_update with explicit update_fields omitting max_attempts works without altering max_attempts
        safe_partial = ImportJob(
            pk=job1.pk,
            import_batch=batch1,
            processed_records=777,
        )
        safe_partial.save(force_update=True, update_fields=["processed_records"])
        job1.refresh_from_db()
        self.assertEqual(job1.processed_records, 777)
        self.assertEqual(job1.max_attempts, 4)

        # Newly created instance with manual unused PK succeeds cleanly and stays immutable afterward
        manual_batch = self._make_batch(suffix="imm_manual_pk")
        manual_job = ImportJob(
            pk=job1.pk + 50000,
            import_batch=manual_batch,
            max_attempts=5,
        )
        manual_job.save()
        manual_job.max_attempts = 6
        with self.assertRaises(ImmutableJobConfigurationError):
            manual_job.save()

    def test_import_job_save_immutability_lookup_respects_database_alias(self) -> None:
        """
        Existing-row max_attempts lookup uses save()'s target database alias (`using` or
        `router.db_for_write()`), without extra queries on normal create/save paths.
        """
        batch = self._make_batch(suffix="db_alias")
        # Normal creation (pk=None) and normal loaded update execute zero max_attempts lookup SELECTs
        with CaptureQueriesContext(connection) as create_ctx:
            with override_settings(IMPORT_JOB_MAX_ATTEMPTS=4):
                job = ImportJob.objects.create(import_batch=batch)
        selects_on_create = [
            q["sql"] for q in create_ctx if q["sql"].lstrip().upper().startswith("SELECT")
        ]
        self.assertEqual(selects_on_create, [])

        with CaptureQueriesContext(connection) as update_ctx:
            job.processed_records = 50
            job.save(using="default", update_fields=["processed_records"])
            job.processed_records = 75
            job.save()
        selects_on_loaded_save = [
            q["sql"] for q in update_ctx if q["sql"].lstrip().upper().startswith("SELECT")
        ]
        self.assertEqual(selects_on_loaded_save, [])

        # Project DATABASES defines only 'default'; spy on ImportJobQuerySet.using to verify
        # exact non-default alias propagation through both explicit `using=` and `router.db_for_write()`.
        from apps.imports.models import ImportJobQuerySet

        recorded_aliases: list[str] = []
        orig_using = ImportJobQuerySet.using

        def _spy_using(qs_self, alias):
            recorded_aliases.append(alias)
            # Route actual SQL check to 'default' because only 'default' is configured in settings.DATABASES
            return orig_using(qs_self, "default")

        # 1. Explicit using="secondary_alias"
        unpersisted_explicit = ImportJob(
            pk=job.pk,
            import_batch=batch,
            max_attempts=9,
        )
        with (
            patch.object(ImportJobQuerySet, "using", autospec=True, side_effect=_spy_using),
            patch.object(router, "db_for_write", return_value="should_not_use_router") as mock_router,
        ):
            with self.assertRaises(ImmutableJobConfigurationError):
                unpersisted_explicit.save(force_update=True, using="secondary_alias")

        self.assertEqual(recorded_aliases, ["secondary_alias"])
        mock_router.assert_not_called()

        # 2. Implicit alias resolved via router.db_for_write(ImportJob, instance=...)
        recorded_aliases.clear()
        unpersisted_routed = ImportJob(
            pk=job.pk,
            import_batch=batch,
            max_attempts=9,
        )
        with (
            patch.object(ImportJobQuerySet, "using", autospec=True, side_effect=_spy_using),
            patch.object(router, "db_for_write", return_value="routed_write_alias") as mock_router,
        ):
            with self.assertRaises(ImmutableJobConfigurationError):
                unpersisted_routed.save(force_update=True)

        self.assertEqual(recorded_aliases, ["routed_write_alias"])
        mock_router.assert_called_once_with(ImportJob, instance=unpersisted_routed)

        # Confirm DB record remained completely unchanged
        job.refresh_from_db()
        self.assertEqual(job.max_attempts, 4)
        self.assertEqual(job.processed_records, 75)

    async def test_import_job_max_attempts_immutable_async_orm_paths(self) -> None:
        """Async QuerySet ORM paths reject attempts to mutate max_attempts."""
        from asgiref.sync import sync_to_async

        batch, job = await sync_to_async(
            lambda: (
                b := self._make_batch(suffix="async_imm"),
                ImportJob.objects.create(import_batch=b),
            )
        )()
        original_max = job.max_attempts

        with self.assertRaises(ImmutableJobConfigurationError):
            await ImportJob.objects.filter(pk=job.pk).aupdate(max_attempts=9)

        with self.assertRaises(ImmutableJobConfigurationError):
            await ImportJob.objects.abulk_update([job], ["max_attempts"])

        with self.assertRaises(ImmutableJobConfigurationError):
            await ImportJob.objects.abulk_create(
                [job],
                update_conflicts=True,
                update_fields=["max_attempts"],
                unique_fields=["id"],
            )

        updated = await ImportJob.objects.filter(pk=job.pk).aupdate(processed_records=456)
        self.assertEqual(updated, 1)
        await sync_to_async(job.refresh_from_db)()
        self.assertEqual(job.processed_records, 456)
        self.assertEqual(job.max_attempts, original_max)

    def test_import_staged_file_constraints_protect_and_safe_delete(self) -> None:
        """ImportStagedFile enforces BYTEA size, octet_length parity, 64-hex SHA-256, and cleanup."""
        batch = self._make_batch(suffix="staged")
        payload = b"business_transaction_id,order_id,amount,currency,payment_status,transaction_date\nB1,O1,10.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
        expires = dj_timezone.now() + timedelta(hours=24)
        staged = ImportStagedFile.objects.create(
            import_batch=batch,
            file=payload,
            file_hash=batch.file_hash,
            file_size=len(payload),
            expires_at=expires,
        )
        staged.full_clean(exclude={"import_batch"})
        self.assertEqual(bytes(staged.file), payload)

        # Boundary tests: exact 1-byte minimum and exact 10 MiB maximum pass cleanly
        min_batch = self._make_batch(suffix="staged_min_1b")
        min_staged = ImportStagedFile.objects.create(
            import_batch=min_batch,
            file=b"x",
            file_hash=hashlib.sha256(b"x").hexdigest(),
            file_size=1,
            expires_at=expires,
        )
        min_staged.clean()

        max_batch = self._make_batch(suffix="staged_max_10mb")
        max_payload = b"x" * (10 * 1024 * 1024)
        max_staged = ImportStagedFile.objects.create(
            import_batch=max_batch,
            file=max_payload,
            file_hash=hashlib.sha256(max_payload).hexdigest(),
            file_size=len(max_payload),
            expires_at=expires,
        )
        max_staged.clean()

        # Deleting referenced batch is blocked by PROTECT
        with self.assertRaises(ProtectedError):
            batch.delete()

        # Deleting staged row independently succeeds leaving ImportBatch intact
        ImportStagedFile.objects.filter(pk=staged.pk).delete()
        self.assertTrue(ImportBatch.objects.filter(pk=batch.pk).exists())

        # Invalid file_size (0, >10MB), payload length mismatches, and malformed hashes fail DB + clean()
        valid_hash = "a" * 64
        invalid_cases = [
            dict(file=b"", file_hash=valid_hash, file_size=0, expires_at=expires),
            dict(
                file=b"x" * ((10 * 1024 * 1024) + 1),
                file_hash=valid_hash,
                file_size=(10 * 1024 * 1024) + 1,
                expires_at=expires,
            ),
            # Mismatched file_size vs actual stored payload length
            dict(file=b"abc", file_hash=valid_hash, file_size=2, expires_at=expires),
            dict(file=b"abc", file_hash=valid_hash, file_size=4, expires_at=expires),
            # Malformed file_hash values (empty, short, non-hex, uppercase) -> CheckConstraint IntegrityError
            dict(file=b"x", file_hash="", file_size=1, expires_at=expires),
            dict(file=b"x", file_hash="abc", file_size=1, expires_at=expires),
            dict(file=b"x", file_hash="a" * 63, file_size=1, expires_at=expires),
            dict(file=b"x", file_hash="g" * 64, file_size=1, expires_at=expires),
            dict(file=b"x", file_hash="A" * 64, file_size=1, expires_at=expires),
        ]
        for idx, kwargs in enumerate(invalid_cases):
            bad_batch = self._make_batch(suffix=f"staged_bad_{idx}")
            bad_instance = ImportStagedFile(import_batch=bad_batch, **kwargs)
            with self.assertRaises(DjangoValidationError, msg=f"clean() failed to reject case {idx}"):
                bad_instance.clean()
            with self.assertRaises(IntegrityError, msg=f"DB failed to reject case {idx}"):
                with transaction.atomic():
                    ImportStagedFile.objects.create(import_batch=bad_batch, **kwargs)

        # >64 char hash fails clean() + PostgreSQL VARCHAR(64) DataError
        long_hash_batch = self._make_batch(suffix="staged_bad_65")
        long_hash_kwargs = dict(file=b"x", file_hash="a" * 65, file_size=1, expires_at=expires)
        with self.assertRaises(DjangoValidationError):
            ImportStagedFile(import_batch=long_hash_batch, **long_hash_kwargs).clean()
        with self.assertRaises(DataError):
            with transaction.atomic():
                ImportStagedFile.objects.create(import_batch=long_hash_batch, **long_hash_kwargs)

        # Duplicate ImportStagedFile for the same ImportBatch fails OneToOne UNIQUE constraint
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ImportStagedFile.objects.create(
                    import_batch=min_batch,
                    file=b"y",
                    file_hash=hashlib.sha256(b"y").hexdigest(),
                    file_size=1,
                    expires_at=expires,
                )

    def test_imports_admins_are_strictly_read_only_and_exclude_staged_blob(self) -> None:
        """ImportBatchAdmin, ImportJobAdmin, and ImportStagedFileAdmin forbid writes."""
        superuser = User.objects.create_superuser(
            username="p1_admin",
            email="p1_admin@example.com",
            password="AdminStrongPassword#2026",
        )
        factory = RequestFactory()
        req = factory.get("/admin/imports/")
        req.user = superuser

        batch_admin = ImportBatchAdmin(ImportBatch, AdminSite())
        job_admin = ImportJobAdmin(ImportJob, AdminSite())
        staged_admin = ImportStagedFileAdmin(ImportStagedFile, AdminSite())

        for model_admin in (batch_admin, job_admin, staged_admin):
            self.assertTrue(model_admin.has_view_permission(req))
            self.assertFalse(model_admin.has_add_permission(req))
            self.assertFalse(model_admin.has_change_permission(req))
            self.assertFalse(model_admin.has_delete_permission(req))

        self.assertIn("settlements_created", batch_admin.readonly_fields)
        self.assertIn("error_summary", batch_admin.readonly_fields)
        self.assertIn("failure_reason", batch_admin.readonly_fields)
        self.assertIn("max_attempts", job_admin.readonly_fields)
        self.assertIn("file", staged_admin.exclude)
        self.assertIn("file", staged_admin.get_queryset(req).query.deferred_loading[0])


class Perf05BPhase2Module1Tests(TransactionTestCase):
    """Verify Module 1 error classification, lc_messages guard, retry orchestration, and enqueue quotas."""

    def setUp(self) -> None:
        self.finance_a = User.objects.create_user(
            username="m1_fin_a",
            email="m1_fin_a@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.finance_b = User.objects.create_user(
            username="m1_fin_b",
            email="m1_fin_b@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_finance = User.objects.create_user(
            username="m1_inactive",
            email="m1_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )

    @staticmethod
    def _business_csv(order_id: str = "ORD-M1-1") -> SimpleUploadedFile:
        content = (
            "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
            f"BUS-{order_id},{order_id},100.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
        ).encode("utf-8")
        return SimpleUploadedFile(f"{order_id}.csv", content, content_type="text/csv")

    def test_postgresql_lc_messages_check_and_error_classification(self) -> None:
        """Verify live PostgreSQL lc_messages, SQLSTATE mapping, and fail-closed 57014 rules."""
        from datetime import timedelta
        from types import SimpleNamespace
        import time
        from unittest.mock import MagicMock
        from django.db import IntegrityError, connection
        from django.test import override_settings
        import psycopg
        from apps.imports.error_classification import (
            StagedFileChecksumMismatchError,
            StaleExecutionTokenError,
            UnsupportedPostgresLocaleError,
            WorkerShutdownRequestedError,
            ZeroSuccessfulRowsImportError,
            classify_import_exception,
            verify_postgresql_lc_messages,
        )

        # Live PostgreSQL lc_messages must pass on configured English locale
        detected_locale = verify_postgresql_lc_messages(connection)
        self.assertTrue(detected_locale)

        # Fail closed if SHOW lc_messages returns a localized locale
        fake_cursor = MagicMock()
        fake_cursor.__enter__.return_value = fake_cursor
        fake_cursor.fetchone.return_value = ("fr_FR.UTF-8",)
        fake_conn = SimpleNamespace(vendor="postgresql", cursor=lambda: fake_cursor)
        with self.assertRaises(UnsupportedPostgresLocaleError):
            verify_postgresql_lc_messages(fake_conn)

        # Live PostgreSQL 57014 statement_timeout test
        captured_57014 = None
        start = time.monotonic()
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '40ms'")
                try:
                    cursor.execute("SELECT pg_sleep(0.25)")
                except Exception as exc:
                    captured_57014 = exc
        elapsed_ms = (time.monotonic() - start) * 1000.0
        self.assertIsNotNone(captured_57014)

        timeout_ok = classify_import_exception(
            captured_57014,
            statement_timeout_ms=40,
            statement_elapsed_ms=max(elapsed_ms, 40.0),
        )
        self.assertTrue(timeout_ok.is_retryable)
        self.assertFalse(timeout_ok.is_deferral)
        self.assertEqual(timeout_ok.error_code, "PG_STATEMENT_TIMEOUT")
        self.assertEqual(timeout_ok.sqlstate, "57014")

        # Same 57014 with short elapsed (<0.9*timeout) or timeout=0 fails closed
        too_early = classify_import_exception(
            captured_57014,
            statement_timeout_ms=1000,
            statement_elapsed_ms=200,
        )
        self.assertFalse(too_early.is_retryable)
        self.assertEqual(too_early.error_code, "PG_QUERY_CANCELLED_UNCLASSIFIED")

        zero_timeout = classify_import_exception(
            captured_57014,
            statement_timeout_ms=0,
            statement_elapsed_ms=500,
        )
        self.assertFalse(zero_timeout.is_retryable)

        # User cancel vs localized 57014
        class _PgWrapper(Exception):
            def __init__(self, msg: str, sqlstate: str | None = None, primary: str | None = None):
                super().__init__(msg)
                self.sqlstate = sqlstate
                self.diag = SimpleNamespace(message_primary=primary) if primary is not None else None

        w_user = _PgWrapper("canceled")
        w_user.__cause__ = _PgWrapper(
            "inner",
            sqlstate="57014",
            primary="canceling statement due to user request",
        )
        res_user = classify_import_exception(w_user, statement_timeout_ms=60000, statement_elapsed_ms=60000)
        self.assertFalse(res_user.is_retryable)
        self.assertEqual(res_user.error_code, "PG_USER_CANCELLED")

        # 40P01, 40001, 55P03, 08006, socket reset, IntegrityError, fencing
        for state, expected_retry, expected_defer, expected_code in [
            ("40P01", True, False, "PG_DEADLOCK"),
            ("40001", True, False, "PG_SERIALIZATION_FAILURE"),
            ("55P03", True, True, "DEFERRED_LOCK_CONTENTION"),
            ("08006", True, False, "PG_TRANSIENT_CONNECTION"),
            ("57P01", True, False, "PG_TRANSIENT_CONNECTION"),
        ]:
            wrapper = _PgWrapper(f"pg {state}")
            wrapper.__cause__ = _PgWrapper("inner", sqlstate=state)
            cls_res = classify_import_exception(wrapper)
            self.assertEqual(cls_res.is_retryable, expected_retry, state)
            self.assertEqual(cls_res.is_deferral, expected_defer, state)
            self.assertEqual(cls_res.error_code, expected_code, state)

        sock_err = psycopg.OperationalError("consuming input failed")
        sock_err.__cause__ = ConnectionResetError("reset by peer")
        self.assertTrue(classify_import_exception(sock_err).is_retryable)
        self.assertEqual(classify_import_exception(sock_err).error_code, "DB_CONNECTION_LOST")

        self.assertFalse(classify_import_exception(IntegrityError("dup")).is_retryable)
        self.assertFalse(classify_import_exception(StagedFileChecksumMismatchError("bad")).is_retryable)
        self.assertFalse(classify_import_exception(ZeroSuccessfulRowsImportError("z", summary={})).is_retryable)
        self.assertTrue(classify_import_exception(StaleExecutionTokenError("lost")).is_fencing_abort)
        self.assertTrue(classify_import_exception(WorkerShutdownRequestedError("stop")).is_deferral)

    def test_enqueue_validation_quotas_and_duplicate_isolation(self) -> None:
        """Verify enqueue validates actor/headers pre-DB, stages BYTEA, and enforces 429/503 quotas."""
        from django.test import override_settings
        from rest_framework.exceptions import PermissionDenied as DrfPermissionDenied
        from apps.imports.enqueue_services import QueueCapacityExceededError, enqueue_csv_import
        from apps.imports.services import DuplicateImportError
        from apps.imports.validators import CsvValidationError

        # Inactive user rejected before DB write
        with self.assertRaises(DrfPermissionDenied):
            enqueue_csv_import(
                user=self.inactive_finance,
                source_type=ImportBatch.SourceType.BUSINESS,
                uploaded_file=self._business_csv("ORD-PERM"),
            )
        self.assertEqual(ImportBatch.objects.count(), 0)

        # Wrong CSV headers rejected before creating batch/staged/job rows
        bad_headers = SimpleUploadedFile("bad.csv", b"wrong,cols\n1,2\n", content_type="text/csv")
        with self.assertRaises(CsvValidationError):
            enqueue_csv_import(
                user=self.finance_a,
                source_type=ImportBatch.SourceType.BUSINESS,
                uploaded_file=bad_headers,
            )
        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertEqual(ImportStagedFile.objects.count(), 0)
        self.assertEqual(ImportJob.objects.count(), 0)

        # Header-only CSV rejected before enqueue
        header_only = SimpleUploadedFile(
            "hdr.csv",
            b"business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n",
            content_type="text/csv",
        )
        with self.assertRaises(CsvValidationError):
            enqueue_csv_import(
                user=self.finance_a,
                source_type=ImportBatch.SourceType.BUSINESS,
                uploaded_file=header_only,
            )
        self.assertEqual(ImportBatch.objects.count(), 0)

        # Happy enqueue
        res = enqueue_csv_import(
            user=self.finance_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-OK-1"),
        )
        batch = res["import_batch"]
        job = res["import_job"]
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.QUEUED)
        self.assertEqual(job.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual(job.attempt_count, 0)
        self.assertEqual(job.retry_count, 0)
        self.assertEqual(job.max_attempts, 3)
        staged = ImportStagedFile.objects.get(import_batch=batch)
        self.assertEqual(staged.file_hash, batch.file_hash)
        self.assertEqual(staged.file_size, len(bytes(staged.file)))

        # Duplicate active/queued upload -> DuplicateImportError + IMPORT_DUPLICATE_REJECTED
        with self.assertRaises(DuplicateImportError):
            enqueue_csv_import(
                user=self.finance_a,
                source_type=ImportBatch.SourceType.BUSINESS,
                uploaded_file=self._business_csv("ORD-OK-1"),
            )
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_DUPLICATE_REJECTED").exists())

        # Per-user limit (1) -> 429; another user still succeeds; global limit (2) -> 503
        with override_settings(IMPORT_USER_ACTIVE_LIMIT=1, IMPORT_GLOBAL_ACTIVE_LIMIT=2):
            with self.assertRaises(QueueCapacityExceededError) as user_cap:
                enqueue_csv_import(
                    user=self.finance_a,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    uploaded_file=self._business_csv("ORD-USER-CAP"),
                )
            self.assertEqual(user_cap.exception.status_code, 429)

            res_b = enqueue_csv_import(
                user=self.finance_b,
                source_type=ImportBatch.SourceType.BUSINESS,
                uploaded_file=self._business_csv("ORD-OK-B"),
            )
            self.assertEqual(res_b["import_job"].status, ImportJob.JobStatus.QUEUED)

            fin_c = User.objects.create_user(
                username="m1_fin_c",
                email="m1_fin_c@example.com",
                password="StrongPassword#2026",
                role=User.Role.FINANCE,
            )
            with self.assertRaises(QueueCapacityExceededError) as global_cap:
                enqueue_csv_import(
                    user=fin_c,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    uploaded_file=self._business_csv("ORD-GLOBAL-CAP"),
                )
            self.assertEqual(global_cap.exception.status_code, 503)

        # Storage capacity limit -> 503
        with override_settings(IMPORT_MAX_STAGED_STORAGE_BYTES=200):
            with self.assertRaises(QueueCapacityExceededError) as storage_cap:
                enqueue_csv_import(
                    user=self.finance_b,
                    source_type=ImportBatch.SourceType.BUSINESS,
                    uploaded_file=self._business_csv("ORD-STORAGE-CAP"),
                )
            self.assertEqual(storage_cap.exception.status_code, 503)
            self.assertEqual(storage_cap.exception.code, "STAGED_STORAGE_CAPACITY_EXCEEDED")

    def test_enqueue_duplicate_integrity_error_fallback_orders_by_uploaded_at_and_id(self) -> None:
        """Concurrent IntegrityError race fallback resolves existing ImportBatch using uploaded_at and id."""
        import hashlib
        import threading
        from django.db import connections
        from django.test.utils import CaptureQueriesContext
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.services import DuplicateImportError, start_import_batch
        from apps.users.models import AuditLog

        csv_bytes = (
            b"business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
            b"BUS-RACE-1,ORD-RACE-1,100.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
        )
        file_hash = hashlib.sha256(csv_bytes).hexdigest()
        raced_batch: dict[str, ImportBatch] = {}
        orig_create = ImportBatch.objects.create
        triggered = False

        def _create_with_concurrent_race(*args, **kwargs):
            nonlocal triggered
            if not triggered and kwargs.get("file_hash") == file_hash:
                triggered = True

                def _peer_start():
                    try:
                        raced_batch["batch"] = start_import_batch(
                            user=self.finance_b,
                            source_type=ImportBatch.SourceType.BUSINESS,
                            file_name="race_peer.csv",
                            file_hash=file_hash,
                        )
                    finally:
                        connections.close_all()

                peer = threading.Thread(target=_peer_start)
                peer.start()
                peer.join(timeout=10)
                assert not peer.is_alive()

            return orig_create(*args, **kwargs)

        uploaded = SimpleUploadedFile("race_main.csv", csv_bytes, content_type="text/csv")
        with CaptureQueriesContext(connection) as captured:
            with patch.object(ImportBatch.objects, "create", side_effect=_create_with_concurrent_race):
                with self.assertRaises(DuplicateImportError) as exc_ctx:
                    enqueue_csv_import(
                        user=self.finance_a,
                        source_type=ImportBatch.SourceType.BUSINESS,
                        uploaded_file=uploaded,
                    )

        competing = raced_batch["batch"]
        self.assertIn(f"batch #{competing.id}", str(exc_ctx.exception.detail))
        self.assertIn(competing.import_status, str(exc_ctx.exception.detail))

        db_table = ImportBatch._meta.db_table
        fallback_selects = [
            q["sql"]
            for q in captured
            if db_table in q["sql"]
            and "ORDER BY" in q["sql"]
            and "uploaded_at" in q["sql"]
        ]
        self.assertGreaterEqual(len(fallback_selects), 2)
        self.assertIn(
            f'ORDER BY "{db_table}"."uploaded_at" DESC, "{db_table}"."id" DESC',
            fallback_selects[-1],
        )

        dup_audit = AuditLog.objects.filter(
            action="IMPORT_DUPLICATE_REJECTED",
            entity_id=str(competing.id),
        ).order_by("-id").first()
        self.assertIsNotNone(dup_audit)
        self.assertEqual(dup_audit.metadata["existing_batch_id"], competing.id)

    def test_retry_orchestration_deferral_fencing_and_exhaustion(self) -> None:
        """Verify retry progression, 55P03 deferral on final attempt, fencing, and staged cleanup on FAILED."""
        from datetime import timedelta
        from types import SimpleNamespace
        import uuid
        from django.db import IntegrityError
        from django.utils import timezone
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.retry_services import handle_worker_execution_failure

        res = enqueue_csv_import(
            user=self.finance_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-RETRY-1"),
        )
        batch = res["import_batch"]
        job = res["import_job"]

        class _PgRetryErr(Exception):
            def __init__(self, msg: str, sqlstate: str | None = None):
                super().__init__(msg)
                self.sqlstate = sqlstate
                self.diag = None

        deadlock_exc = _PgRetryErr("deadlock")
        deadlock_exc.__cause__ = _PgRetryErr("inner", sqlstate="40P01")

        lock_55p03 = _PgRetryErr("lock")
        lock_55p03.__cause__ = _PgRetryErr("inner", sqlstate="55P03")

        # Simulate attempt 1 -> deadlock -> RETRY_SCHEDULED (retry_count=1, attempt_count=1)
        tok1 = uuid.uuid4()
        ImportJob.objects.filter(pk=job.pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=1,
            execution_token=tok1,
            lease_expires_at=timezone.now() + timedelta(seconds=60),
        )
        ImportBatch.objects.filter(pk=batch.pk).update(import_status=ImportBatch.ImportStatus.PROCESSING)

        # Wrong token is fenced and touches nothing
        fenced = handle_worker_execution_failure(
            job_id=job.pk,
            execution_token=uuid.uuid4(),
            exc=deadlock_exc,
        )
        self.assertEqual(fenced.outcome, "FENCED")

        dec1 = handle_worker_execution_failure(
            job_id=job.pk,
            execution_token=tok1,
            exc=deadlock_exc,
        )
        self.assertEqual(dec1.outcome, "RETRY_SCHEDULED")
        job.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(job.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual(job.attempt_count, 1)
        self.assertEqual(job.retry_count, 1)
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.QUEUED)
        self.assertTrue(ImportStagedFile.objects.filter(import_batch=batch).exists())

        # Attempt 2 -> RETRY_SCHEDULED (retry_count=2, attempt_count=2)
        tok2 = uuid.uuid4()
        ImportJob.objects.filter(pk=job.pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=2,
            execution_token=tok2,
            lease_expires_at=timezone.now() + timedelta(seconds=60),
        )
        ImportBatch.objects.filter(pk=batch.pk).update(import_status=ImportBatch.ImportStatus.PROCESSING)
        dec2 = handle_worker_execution_failure(job_id=job.pk, execution_token=tok2, exc=deadlock_exc)
        self.assertEqual(dec2.outcome, "RETRY_SCHEDULED")
        job.refresh_from_db()
        self.assertEqual((job.attempt_count, job.retry_count), (2, 2))

        # Attempt 3 (at max_attempts=3) encountering 55P03 MUST defer cleanly without burning retry budget or failing!
        tok3 = uuid.uuid4()
        ImportJob.objects.filter(pk=job.pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=3,
            execution_token=tok3,
            lease_expires_at=timezone.now() + timedelta(seconds=60),
        )
        ImportBatch.objects.filter(pk=batch.pk).update(import_status=ImportBatch.ImportStatus.PROCESSING)
        dec_defer = handle_worker_execution_failure(job_id=job.pk, execution_token=tok3, exc=lock_55p03)
        self.assertEqual(dec_defer.outcome, "DEFERRED")
        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual((job.attempt_count, job.retry_count), (2, 2))
        self.assertTrue(ImportStagedFile.objects.filter(import_batch=batch).exists())

        # Re-run Attempt 3 -> another retryable error at max_attempts=3 exhausts retries -> FAILED & staged file deleted
        tok4 = uuid.uuid4()
        ImportJob.objects.filter(pk=job.pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=3,
            execution_token=tok4,
            lease_expires_at=timezone.now() + timedelta(seconds=60),
        )
        ImportBatch.objects.filter(pk=batch.pk).update(import_status=ImportBatch.ImportStatus.PROCESSING)
        dec_fail = handle_worker_execution_failure(job_id=job.pk, execution_token=tok4, exc=deadlock_exc)
        self.assertEqual(dec_fail.outcome, "FAILED")
        job.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(job.status, ImportJob.JobStatus.FAILED)
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.FAILED)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=batch).exists())
        self.assertTrue(AuditLog.objects.filter(action="IMPORT_FAILED", entity_id=str(batch.id)).exists())

        # Permanent error on first attempt marks FAILED immediately without retrying
        res2 = enqueue_csv_import(
            user=self.finance_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-PERM-FAIL"),
        )
        tok_p = uuid.uuid4()
        ImportJob.objects.filter(pk=res2["import_job"].pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=1,
            execution_token=tok_p,
            lease_expires_at=timezone.now() + timedelta(seconds=60),
        )
        ImportBatch.objects.filter(pk=res2["import_batch"].pk).update(
            import_status=ImportBatch.ImportStatus.PROCESSING
        )
        dec_perm = handle_worker_execution_failure(
            job_id=res2["import_job"].pk,
            execution_token=tok_p,
            exc=IntegrityError("constraint violation"),
        )
        self.assertEqual(dec_perm.outcome, "FAILED")
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=res2["import_batch"]).exists())


class Perf05BPhase2Module2Tests(TransactionTestCase):
    """Verify secondary heartbeat/keepalive, lease recovery sweep, admin recovery fencing, and staged cleanup."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="m2_admin",
            email="m2_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="m2_fin",
            email="m2_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )

    @staticmethod
    def _business_csv(order_id: str = "ORD-M2-1") -> SimpleUploadedFile:
        content = (
            "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
            f"BUS-{order_id},{order_id},100.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
        ).encode("utf-8")
        return SimpleUploadedFile(f"{order_id}.csv", content, content_type="text/csv")

    def test_secondary_autocommit_heartbeat_keepalive_and_token_fencing(self) -> None:
        """Secondary heartbeat updates DB independently of primary transaction C and detects token loss."""
        from datetime import timedelta
        import uuid
        from django.db import connections
        from django.utils import timezone
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.error_classification import StaleExecutionTokenError
        from apps.imports.lease_services import JobExecutionLeaseGuard

        res = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-HB-1"),
        )
        job = res["import_job"]
        batch = res["import_batch"]
        token = uuid.uuid4()
        ImportJob.objects.filter(pk=job.pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=1,
            execution_token=token,
            lease_expires_at=timezone.now() + timedelta(seconds=30),
        )
        ImportBatch.objects.filter(pk=batch.pk).update(import_status=ImportBatch.ImportStatus.PROCESSING)

        # Open primary transaction C without committing yet; secondary autocommit commits progress independently
        with transaction.atomic():
            with JobExecutionLeaseGuard(
                job_id=job.pk,
                execution_token=token,
                lease_seconds=90,
                heartbeat_interval_seconds=1,
                keepalive_interval_seconds=1,
            ) as guard:
                guard.checkpoint(
                    current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                    processed_records=42,
                    bytes_processed=1024,
                    force_heartbeat=True,
                    force_keepalive=True,
                )
                self.assertEqual(guard.heartbeat_updates_count, 1)
                self.assertEqual(guard.keepalive_queries_count, 1)

                # Inspect committed heartbeat via a fresh connection while primary atomic C is still uncommitted
                probe_conn = connections.create_connection("default")
                try:
                    with probe_conn.cursor() as cur:
                        cur.execute(
                            "SELECT processed_records, bytes_processed, current_phase FROM import_jobs WHERE id = %s",
                            [job.pk],
                        )
                        row = cur.fetchone()
                finally:
                    probe_conn.close()
                self.assertEqual(row, (42, 1024, ImportJob.Phase.PARSING_AND_INGESTING))

                # Preempt token externally on an independent connection (simulating recovery);
                # primary C itself holds no lock on import_jobs until Finalization.
                preempt_conn = connections.create_connection("default")
                try:
                    preempt_conn.set_autocommit(True)
                    with preempt_conn.cursor() as cur:
                        cur.execute(
                            "UPDATE import_jobs SET execution_token = %s WHERE id = %s",
                            [uuid.uuid4(), job.pk],
                        )
                finally:
                    preempt_conn.close()

                with self.assertRaises(StaleExecutionTokenError):
                    guard.checkpoint(
                        current_phase=ImportJob.Phase.PARSING_AND_INGESTING,
                        processed_records=50,
                        bytes_processed=1200,
                        force_heartbeat=True,
                    )

    def test_expired_lease_recovery_sweep_and_lock_contention_deferral(self) -> None:
        """Expired leases retry or permanently fail independently of admission quotas, deferring on 55P03."""
        from datetime import timedelta
        import uuid
        from django.db import connections
        from django.test import override_settings
        from django.utils import timezone
        from apps.imports.cleanup_services import recover_expired_import_leases
        from apps.imports.enqueue_services import enqueue_csv_import

        now = timezone.now()
        r1 = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-EXP-1"),
        )
        r2 = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-EXP-2"),
        )
        r3 = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-EXP-3"),
        )

        # j1 expired attempt 1/3 -> should requeue even with saturated global quota override
        ImportJob.objects.filter(pk=r1["import_job"].pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=1,
            retry_count=0,
            execution_token=uuid.uuid4(),
            lease_expires_at=now - timedelta(seconds=15),
        )
        ImportBatch.objects.filter(pk=r1["import_batch"].pk).update(
            import_status=ImportBatch.ImportStatus.PROCESSING
        )

        # j2 expired on final attempt 3/3 -> should permanently FAIL and delete staged file
        ImportJob.objects.filter(pk=r2["import_job"].pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=3,
            retry_count=2,
            execution_token=uuid.uuid4(),
            lease_expires_at=now - timedelta(seconds=15),
        )
        ImportBatch.objects.filter(pk=r2["import_batch"].pk).update(
            import_status=ImportBatch.ImportStatus.PROCESSING
        )

        # j3 expired attempt 1/3, but batch row is locked externally -> must defer (55P03), NOT fail
        ImportJob.objects.filter(pk=r3["import_job"].pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=1,
            retry_count=0,
            execution_token=uuid.uuid4(),
            lease_expires_at=now - timedelta(seconds=15),
        )
        ImportBatch.objects.filter(pk=r3["import_batch"].pk).update(
            import_status=ImportBatch.ImportStatus.PROCESSING
        )

        lock_conn = connections.create_connection("default")
        try:
            lock_conn.set_autocommit(False)
            with lock_conn.cursor() as cur:
                cur.execute("SELECT id FROM import_batches WHERE id = %s FOR UPDATE", [r3["import_batch"].pk])
            with override_settings(IMPORT_GLOBAL_ACTIVE_LIMIT=1, IMPORT_USER_ACTIVE_LIMIT=1):
                stats = recover_expired_import_leases(limit=20)
            lock_conn.rollback()
        finally:
            lock_conn.close()

        self.assertEqual(stats["requeued"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["deferred_lock_contention"], 1)

        j1 = ImportJob.objects.get(pk=r1["import_job"].pk)
        self.assertEqual(j1.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual((j1.attempt_count, j1.retry_count), (1, 1))
        self.assertTrue(ImportStagedFile.objects.filter(import_batch=r1["import_batch"]).exists())

        j2 = ImportJob.objects.get(pk=r2["import_job"].pk)
        self.assertEqual(j2.status, ImportJob.JobStatus.FAILED)
        self.assertEqual(j2.last_error_code, "LEASE_EXPIRED")
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=r2["import_batch"]).exists())

        j3 = ImportJob.objects.get(pk=r3["import_job"].pk)
        self.assertEqual(j3.status, ImportJob.JobStatus.PROCESSING)

    def test_admin_recovery_respects_active_lease_and_cleanup_preserves_retryable_files(self) -> None:
        """Admin recovery refuses active leases, succeeds when expired, and cleanup never drops QUEUED files."""
        from datetime import timedelta
        import uuid
        from django.db import connections
        from django.utils import timezone
        from apps.imports.cleanup_services import cleanup_staged_import_files
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.recovery_services import ImportBatchRecoveryConflictError, recover_stale_processing_batch

        now = timezone.now()
        res = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-M2-REC"),
        )
        batch = res["import_batch"]
        job = res["import_job"]

        # Active lease + aged batch -> still refused with 409 Conflict!
        ImportBatch.objects.filter(pk=batch.pk).update(
            import_status=ImportBatch.ImportStatus.PROCESSING,
            uploaded_at=now - timedelta(minutes=10),
        )
        ImportJob.objects.filter(pk=job.pk).update(
            status=ImportJob.JobStatus.PROCESSING,
            attempt_count=1,
            execution_token=uuid.uuid4(),
            lease_expires_at=now + timedelta(seconds=60),
        )
        with self.assertRaises(ImportBatchRecoveryConflictError):
            recover_stale_processing_batch(batch_id=batch.pk, acting_admin=self.admin)

        # Even if staged expires_at is past, cleanup MUST preserve QUEUED / retryable payloads
        res_queued = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-M2-QUEUED"),
        )
        ImportStagedFile.objects.filter(import_batch=res_queued["import_batch"]).update(
            expires_at=now - timedelta(hours=2)
        )
        cleanup_active = cleanup_staged_import_files(limit=50)
        self.assertTrue(ImportStagedFile.objects.filter(import_batch=res_queued["import_batch"]).exists())
        self.assertEqual(cleanup_active["deleted"], 0)

        # Once lease expires, admin recovery marks both batch and job FAILED and deletes staged file
        ImportJob.objects.filter(pk=job.pk).update(lease_expires_at=now - timedelta(seconds=5))
        recovered = recover_stale_processing_batch(
            batch_id=batch.pk,
            acting_admin=self.admin,
            reason="Dead worker cleanup",
        )
        self.assertEqual(recovered.import_status, ImportBatch.ImportStatus.FAILED)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.JobStatus.FAILED)
        self.assertEqual(job.last_error_code, "ADMIN_MARKED_FAILED")
        self.assertIsNone(job.execution_token)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=batch).exists())

        # Completed batch with leftover staged file is cleaned up safely
        res_done = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-M2-DONE"),
        )
        ImportBatch.objects.filter(pk=res_done["import_batch"].pk).update(
            import_status=ImportBatch.ImportStatus.COMPLETED
        )
        ImportJob.objects.filter(pk=res_done["import_job"].pk).update(
            status=ImportJob.JobStatus.COMPLETED,
            current_phase=ImportJob.Phase.COMPLETED,
            attempt_count=1,
            retry_count=0,
        )
        cleanup_done = cleanup_staged_import_files(limit=50)
        self.assertGreaterEqual(cleanup_done["deleted"], 1)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=res_done["import_batch"]).exists())


class Perf05BPhase2Module3Tests(TransactionTestCase):
    """Verify worker execution, SKIP LOCKED claim concurrency, shutdown rollback, and command runner."""

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="m3_fin",
            email="m3_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )

    def test_worker_drains_business_gateway_bank_and_updates_batch_job_and_staged_files(self) -> None:
        """Management command run_import_worker --once processes Business, Gateway, and Bank jobs atomically."""
        from django.core.management import call_command
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.payments.models import BankSettlement, BankSettlementItem, BusinessTransaction, GatewayTransaction

        bus_csv = SimpleUploadedFile(
            "bus.csv",
            (
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "BUS-W3-1,ORD-W3-1,100.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
                "BUS-W3-BAD,ORD-W3-BAD,-5.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        gw_csv = SimpleUploadedFile(
            "gw.csv",
            (
                "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "GW-W3-1,ORD-W3-1,100.00,INR,SUCCESS,2026-11-28T10:05:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        bank_csv = SimpleUploadedFile(
            "bank.csv",
            (
                "settlement_reference,settlement_date,currency,gross_amount,fee_amount,refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
                "STL-W3-1,2026-11-28,INR,100.00,2.00,0.00,0.00,98.00,GW-W3-1,100.00\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )

        bus_enq = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.BUSINESS, uploaded_file=bus_csv)
        gw_enq = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.GATEWAY, uploaded_file=gw_csv)

        call_command("run_import_worker", once=True, concurrency=1, poll_interval=0.1)

        bus_batch = ImportBatch.objects.get(pk=bus_enq["import_batch"].pk)
        bus_job = ImportJob.objects.get(pk=bus_enq["import_job"].pk)
        self.assertEqual(bus_batch.import_status, ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(bus_batch.total_records, 2)
        self.assertEqual(bus_batch.successful_records, 1)
        self.assertEqual(bus_batch.failed_records, 1)
        self.assertEqual(len(bus_batch.error_summary), 1)
        self.assertEqual(bus_job.status, ImportJob.JobStatus.COMPLETED)
        self.assertEqual(bus_job.current_phase, ImportJob.Phase.COMPLETED)
        self.assertIsNone(bus_job.execution_token)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=bus_batch).exists())

        gw_job = ImportJob.objects.get(pk=gw_enq["import_job"].pk)
        self.assertEqual(gw_job.status, ImportJob.JobStatus.COMPLETED)
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-W3-1").count(), 1)
        self.assertEqual(GatewayTransaction.objects.filter(order_id="ORD-W3-1").count(), 1)

        # Bank settlement import via worker after gateway txn exists
        bank_enq = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.BANK, uploaded_file=bank_csv)
        call_command("run_import_worker", once=True, concurrency=1, poll_interval=0.1)

        bank_batch = ImportBatch.objects.get(pk=bank_enq["import_batch"].pk)
        self.assertEqual(bank_batch.import_status, ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(bank_batch.settlements_created, 1)
        self.assertEqual(BankSettlement.objects.filter(settlement_reference="STL-W3-1").count(), 1)
        self.assertEqual(BankSettlementItem.objects.filter(gateway_transaction__gateway_transaction_id="GW-W3-1").count(), 1)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=bank_batch).exists())

    def test_zero_valid_rows_checksum_mismatch_deactivated_actor_and_graceful_shutdown(self) -> None:
        """Verify permanent worker failures (zero rows, checksum, deactivated actor) and shutdown rollback."""
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import drain_queued_import_jobs, process_one_import_job
        from apps.payments.models import BusinessTransaction

        # 1. Zero valid rows -> rolls back C cleanly, marks batch & job FAILED, stores error_summary
        all_bad = SimpleUploadedFile(
            "all_bad.csv",
            (
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "BUS-B1,ORD-B1,-10.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        enq_bad = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.BUSINESS, uploaded_file=all_bad)
        res_bad = process_one_import_job(worker_id="w3-bad")
        self.assertEqual(res_bad["outcome"], "FAILED")
        self.assertEqual(res_bad["error_code"], "ZERO_SUCCESSFUL_ROWS")
        b_bad = ImportBatch.objects.get(pk=enq_bad["import_batch"].pk)
        j_bad = ImportJob.objects.get(pk=enq_bad["import_job"].pk)
        self.assertEqual(b_bad.import_status, ImportBatch.ImportStatus.FAILED)
        self.assertEqual(b_bad.successful_records, 0)
        self.assertEqual(b_bad.failed_records, 1)
        self.assertEqual(len(b_bad.error_summary), 1)
        self.assertEqual(j_bad.status, ImportJob.JobStatus.FAILED)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=b_bad).exists())

        # 2. Checksum mismatch before C -> fails permanently with STAGED_FILE_CHECKSUM_MISMATCH
        good_1 = SimpleUploadedFile(
            "chk.csv",
            (
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "BUS-CHK1,ORD-CHK1,50.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        enq_chk = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.BUSINESS, uploaded_file=good_1)
        ImportBatch.objects.filter(pk=enq_chk["import_batch"].pk).update(file_hash="0" * 64)
        res_chk = process_one_import_job(worker_id="w3-chk")
        self.assertEqual(res_chk["outcome"], "FAILED")
        self.assertEqual(res_chk["error_code"], "STAGED_FILE_CHECKSUM_MISMATCH")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CHK1").count(), 0)

        # 3. Graceful shutdown request mid-import rolls back C and yields cleanly without consuming retries
        good_stop = SimpleUploadedFile(
            "stop.csv",
            (
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "BUS-STOP1,ORD-STOP1,75.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        enq_stop = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.BUSINESS, uploaded_file=good_stop)
        stop_calls = {"count": 0}

        def _stop_on_checkpoint() -> bool:
            stop_calls["count"] += 1
            # Return False on pre-C check, True on initial PARSING_AND_INGESTING checkpoint inside C
            return stop_calls["count"] >= 2

        res_stop = process_one_import_job(worker_id="w3-stop", shutdown_requested_fn=_stop_on_checkpoint)
        self.assertEqual(res_stop["outcome"], "DEFERRED")
        self.assertEqual(res_stop["error_code"], "WORKER_SHUTDOWN")
        j_stop = ImportJob.objects.get(pk=enq_stop["import_job"].pk)
        b_stop = ImportBatch.objects.get(pk=enq_stop["import_batch"].pk)
        self.assertEqual(j_stop.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual((j_stop.attempt_count, j_stop.retry_count), (0, 0))
        self.assertEqual(b_stop.import_status, ImportBatch.ImportStatus.QUEUED)
        self.assertTrue(ImportStagedFile.objects.filter(import_batch=b_stop).exists())
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-STOP1").count(), 0)

        # Draining with normal worker completes the interrupted job cleanly
        drained = drain_queued_import_jobs(worker_id="w3-resume")
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-STOP1").count(), 1)

        # 4. Deactivated actor while queued fails permanently with ACTOR_PERMISSION_DENIED
        good_deact = SimpleUploadedFile(
            "deact.csv",
            (
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "BUS-DEACT,ORD-DEACT,80.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        enq_deact = enqueue_csv_import(user=self.finance, source_type=ImportBatch.SourceType.BUSINESS, uploaded_file=good_deact)
        self.finance.is_active = False
        self.finance.save(update_fields=["is_active"])
        res_deact = process_one_import_job(worker_id="w3-deact")
        self.assertEqual(res_deact["outcome"], "FAILED")
        self.assertEqual(res_deact["error_code"], "ACTOR_PERMISSION_DENIED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-DEACT").count(), 0)

    def test_concurrent_workers_skip_locked_claim_disjoint_jobs(self) -> None:
        """Concurrent PostgreSQL worker threads via SKIP LOCKED process every queued job once."""
        from django.test import override_settings
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import run_import_worker_loop
        from apps.payments.models import BusinessTransaction

        batch_ids = []
        with override_settings(IMPORT_USER_ACTIVE_LIMIT=10, IMPORT_GLOBAL_ACTIVE_LIMIT=10):
            for idx in range(6):
                f = SimpleUploadedFile(
                    f"conc_{idx}.csv",
                    (
                        "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                        f"BUS-C-{idx},ORD-C-{idx},120.00,INR,SUCCESS,2026-11-28T10:00:00Z\n"
                    ).encode("utf-8"),
                    content_type="text/csv",
                )
                batch_ids.append(
                    enqueue_csv_import(
                        user=self.finance,
                        source_type=ImportBatch.SourceType.BUSINESS,
                        uploaded_file=f,
                    )["import_batch"].pk
                )

        summary = run_import_worker_loop(
            concurrency=3,
            poll_interval_seconds=0.05,
            once=True,
            close_worker_connections_on_exit=True,
        )
        self.assertEqual(summary["completed"], 6)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(
            ImportJob.objects.filter(import_batch_id__in=batch_ids, status=ImportJob.JobStatus.COMPLETED).count(),
            6,
        )
        self.assertEqual(
            BusinessTransaction.objects.filter(import_batch_id__in=batch_ids).count(),
            6,
        )

    def test_run_import_worker_cli_rejects_zero_and_negative_keepalive_and_statement_timeout(self) -> None:
        """run_import_worker validates positive CLI bounds including keepalive and statement timeout."""
        from django.core.management import CommandError, call_command

        invalid_cases = [
            ({"keepalive_interval": 0}, "--keepalive-interval must be >= 1."),
            ({"keepalive_interval": -5}, "--keepalive-interval must be >= 1."),
            ({"statement_timeout_ms": 0}, "--statement-timeout-ms must be >= 1."),
            ({"statement_timeout_ms": -100}, "--statement-timeout-ms must be >= 1."),
            ({"concurrency": 0}, "--concurrency must be >= 1."),
            ({"poll_interval": 0}, "--poll-interval must be > 0."),
            ({"lease_seconds": 9}, "--lease-seconds must be >= 10."),
            ({"heartbeat_interval": 0}, "--heartbeat-interval must be >= 1."),
            ({"max_jobs": 0}, "--max-jobs must be >= 1."),
        ]
        for kwargs, expected_msg in invalid_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesMessage(CommandError, expected_msg):
                    call_command("run_import_worker", once=True, **kwargs)


class Perf05BPhase2Module4ApiAndConcurrencyTests(APITransactionTestCase):
    """Verify Async 202 APIs, quota 429/503, job ownership isolation, and live PG 40P01/55P03/57014 handling."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="m4_admin",
            email="m4_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.fin_a = User.objects.create_user(
            username="m4_fin_a",
            email="m4_fin_a@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.fin_b = User.objects.create_user(
            username="m4_fin_b",
            email="m4_fin_b@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.token_admin = Token.objects.create(user=self.admin)
        self.token_a = Token.objects.create(user=self.fin_a)
        self.token_b = Token.objects.create(user=self.fin_b)

    def test_async_submission_202_quotas_job_isolation_and_sensitive_field_exclusion(self) -> None:
        """Submission returns 202 + polling URLs, enforces 429/503 Retry-After, and isolates jobs per user."""
        from django.test import override_settings
        from apps.imports.worker_services import drain_queued_import_jobs

        bus_csv = SimpleUploadedFile(
            "api_bus.csv",
            (
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                "BUS-API-1,ORD-API-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
            ).encode("utf-8"),
            content_type="text/csv",
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token_a.key}")
        sub_res = self.client.post(
            reverse("import-business-transactions"),
            data={"file": bus_csv},
            format="multipart",
        )
        self.assertEqual(sub_res.status_code, status.HTTP_202_ACCEPTED, sub_res.data)
        self.assertEqual(sub_res.data["import_status"], ImportBatch.ImportStatus.QUEUED)
        self.assertEqual(sub_res.data["job_status"], ImportJob.JobStatus.QUEUED)
        self.assertEqual(sub_res.data["current_phase"], ImportJob.Phase.QUEUED)
        self.assertIn("Location", sub_res)
        self.assertEqual(sub_res["Location"], sub_res.data["status_url"])

        job_id = sub_res.data["job_id"]
        batch_id = sub_res.data["batch_id"]

        # Quota 429 per-user active & 503 global active include Retry-After header
        with override_settings(IMPORT_USER_ACTIVE_LIMIT=1):
            extra_csv = SimpleUploadedFile(
                "api_bus_2.csv",
                (
                    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                    "BUS-API-2,ORD-API-2,100.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
                ).encode("utf-8"),
                content_type="text/csv",
            )
            cap_res = self.client.post(
                reverse("import-business-transactions"),
                data={"file": extra_csv},
                format="multipart",
            )
            self.assertEqual(cap_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
            self.assertIn("Retry-After", cap_res)

        with override_settings(IMPORT_GLOBAL_ACTIVE_LIMIT=1):
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token_b.key}")
            b_csv = SimpleUploadedFile(
                "api_bus_b.csv",
                (
                    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                    "BUS-API-B,ORD-API-B,100.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
                ).encode("utf-8"),
                content_type="text/csv",
            )
            global_cap_res = self.client.post(
                reverse("import-business-transactions"),
                data={"file": b_csv},
                format="multipart",
            )
            self.assertEqual(global_cap_res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
            self.assertIn("Retry-After", global_cap_res)

        # Cross-user access control: neither Finance B nor even Admin can access Finance A's job endpoints
        for other_token in (self.token_b, self.token_admin):
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {other_token.key}")
            self.assertEqual(
                self.client.get(reverse("import-job-detail", args=[job_id])).status_code,
                status.HTTP_404_NOT_FOUND,
            )
            self.assertEqual(
                self.client.get(reverse("import-batch-status", args=[batch_id])).status_code,
                status.HTTP_404_NOT_FOUND,
            )
            list_other = self.client.get(reverse("import-job-list"))
            self.assertEqual(list_other.status_code, status.HTTP_200_OK)
            self.assertEqual(list_other.data["count"], 0)

        # Drain worker and inspect completed job status payload as Finance A
        drain_queued_import_jobs(worker_id="m4-api-worker")
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token_a.key}")
        job_detail = self.client.get(sub_res.data["status_url"])
        self.assertEqual(job_detail.status_code, status.HTTP_200_OK, job_detail.data)
        self.assertEqual(job_detail.data["job_status"], ImportJob.JobStatus.COMPLETED)
        self.assertEqual(job_detail.data["successful_records"], 1)
        self.assertTrue(job_detail.data["is_eligible_for_reconciliation"])

        # Never expose sensitive/internal fields
        for forbidden_key in ("execution_token", "file", "worker_id", "worker_db_pid", "worker_db_session_start"):
            self.assertNotIn(forbidden_key, job_detail.data)

        batch_status_res = self.client.get(sub_res.data["batch_status_url"])
        self.assertEqual(batch_status_res.status_code, status.HTTP_200_OK)
        self.assertEqual(batch_status_res.data["job_id"], job_id)

        list_own = self.client.get(reverse("import-job-list"), {"status": "completed", "source_type": "business"})
        self.assertEqual(list_own.status_code, status.HTTP_200_OK)
        self.assertEqual(list_own.data["count"], 1)

    def test_real_postgresql_40p01_deadlock_retry_and_recovery(self) -> None:
        """Real two-connection PostgreSQL 40P01 deadlock rolls back C cleanly, schedules retry, then completes."""
        from django.db import connections
        from django.utils import timezone
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import drain_queued_import_jobs, process_one_import_job
        from apps.payments.models import BusinessTransaction

        # Seed a second independent row to lock in opposite order for genuine PostgreSQL deadlock detection
        other_batch = ImportBatch.objects.create(
            uploaded_by=self.fin_b,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="deadlock_other.csv",
            file_hash="a" * 64,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        enq = enqueue_csv_import(
            user=self.fin_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=SimpleUploadedFile(
                "deadlock_target.csv",
                (
                    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                    "BUS-DL-1,ORD-DL-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
                ).encode("utf-8"),
                content_type="text/csv",
            ),
        )
        target_batch = enq["import_batch"]
        target_job = enq["import_job"]

        other_locked = threading.Event()
        target_locked = threading.Event()
        bg_err = {"exc": None}

        def _contend_other_order() -> None:
            conn = connections.create_connection("default")
            try:
                conn.set_autocommit(False)
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM import_batches WHERE id = %s FOR UPDATE", [other_batch.id])
                    other_locked.set()
                    target_locked.wait(timeout=10)
                    # Sleep briefly so main enters lock wait FIRST; main's deadlock_timeout fires first
                    # and PostgreSQL deterministically picks main's worker session as the 40P01 victim.
                    time.sleep(0.25)
                    cur.execute("SELECT id FROM import_batches WHERE id = %s FOR UPDATE", [target_batch.id])
                conn.commit()
            except Exception as exc:
                bg_err["exc"] = exc
                conn.rollback()
            finally:
                conn.close()

        orig_complete = __import__(
            "apps.payments.transaction_import_services", fromlist=["complete_import_batch"]
        ).complete_import_batch
        injected = {"done": False}

        def _induce_real_deadlock_before_commit(*args, **kwargs):
            if not injected["done"]:
                injected["done"] = True
                other_locked.wait(timeout=10)
                target_locked.set()
                with __import__("django.db", fromlist=["connection"]).connection.cursor() as cur:
                    cur.execute("SELECT id FROM import_batches WHERE id = %s FOR UPDATE", [other_batch.id])
            return orig_complete(*args, **kwargs)

        t = threading.Thread(target=_contend_other_order)
        t.start()
        try:
            with patch(
                "apps.payments.transaction_import_services.complete_import_batch",
                side_effect=_induce_real_deadlock_before_commit,
            ):
                outcome1 = process_one_import_job(worker_id="m4-dl-w1")
        finally:
            target_locked.set()
            other_locked.set()
            t.join(timeout=10)

        self.assertEqual(outcome1["outcome"], "RETRY_SCHEDULED")
        self.assertEqual(outcome1["error_code"], "PG_DEADLOCK")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-DL-1").count(), 0)
        target_job.refresh_from_db()
        self.assertEqual(target_job.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual((target_job.attempt_count, target_job.retry_count), (1, 1))
        self.assertTrue(ImportStagedFile.objects.filter(import_batch=target_batch).exists())

        # Advance available_at and drain -> second attempt succeeds completely!
        ImportJob.objects.filter(pk=target_job.pk).update(available_at=timezone.now() - timedelta(seconds=1))
        drained = drain_queued_import_jobs(worker_id="m4-dl-w2")
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-DL-1").count(), 1)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=target_batch).exists())

    def test_real_postgresql_55p03_deferral_and_57014_timeout_vs_pg_cancel_backend(self) -> None:
        """Real PG 55P03 defers cleanly; real 57014 statement_timeout retries while pg_cancel_backend fails closed."""
        from django.db import connection, connections
        from django.utils import timezone
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import drain_queued_import_jobs, process_one_import_job
        from apps.payments.models import BusinessTransaction

        # 1. Real 55P03 LockNotAvailable on final attempt 3/3 MUST defer cleanly (never mark FAILED)
        locked_row = ImportBatch.objects.create(
            uploaded_by=self.fin_b,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="contended_row.csv",
            file_hash="b" * 64,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        enq_55 = enqueue_csv_import(
            user=self.fin_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=SimpleUploadedFile(
                "defer_55p03.csv",
                (
                    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                    "BUS-55P,ORD-55P,90.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
                ).encode("utf-8"),
                content_type="text/csv",
            ),
        )
        job_55 = enq_55["import_job"]
        # Simulate final retry budget already reached (retry=2, max=3) -> claim makes attempt=3
        ImportJob.objects.filter(pk=job_55.pk).update(attempt_count=2, retry_count=2)

        orig_complete = __import__(
            "apps.payments.transaction_import_services", fromlist=["complete_import_batch"]
        ).complete_import_batch

        def _hit_real_55p03(*args, **kwargs):
            with connection.cursor() as cur:
                cur.execute("SELECT id FROM import_batches WHERE id = %s FOR UPDATE NOWAIT", [locked_row.id])
            return orig_complete(*args, **kwargs)

        lock_conn = connections.create_connection("default")
        try:
            lock_conn.set_autocommit(False)
            with lock_conn.cursor() as lcur:
                lcur.execute("SELECT id FROM import_batches WHERE id = %s FOR UPDATE", [locked_row.id])
            with patch(
                "apps.payments.transaction_import_services.complete_import_batch",
                side_effect=_hit_real_55p03,
            ):
                res_55 = process_one_import_job(worker_id="m4-55p03")
            lock_conn.rollback()
        finally:
            lock_conn.close()

        self.assertEqual(res_55["outcome"], "DEFERRED")
        self.assertEqual(res_55["error_code"], "DEFERRED_LOCK_CONTENTION")
        job_55.refresh_from_db()
        self.assertEqual(job_55.status, ImportJob.JobStatus.QUEUED)
        self.assertEqual((job_55.attempt_count, job_55.retry_count), (2, 2))
        self.assertTrue(ImportStagedFile.objects.filter(import_batch_id=enq_55["import_batch"].pk).exists())

        ImportJob.objects.filter(pk=job_55.pk).update(available_at=timezone.now() - timedelta(seconds=1))
        done_55 = drain_queued_import_jobs(worker_id="m4-55p03-resume")
        self.assertEqual(done_55[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-55P").count(), 1)

        # 2. Real 57014 statement_timeout -> confirmed retryable PG_STATEMENT_TIMEOUT
        enq_to = enqueue_csv_import(
            user=self.fin_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=SimpleUploadedFile(
                "stmt_timeout.csv",
                (
                    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                    "BUS-TO-1,ORD-TO-1,60.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
                ).encode("utf-8"),
                content_type="text/csv",
            ),
        )

        def _sleep_for_timeout(*args, **kwargs):
            with connection.cursor() as cur:
                cur.execute("SELECT pg_sleep(0.25)")
            return orig_complete(*args, **kwargs)

        with patch(
            "apps.payments.transaction_import_services.complete_import_batch",
            side_effect=_sleep_for_timeout,
        ):
            res_to = process_one_import_job(worker_id="m4-timeout", statement_timeout_ms=60)
        self.assertEqual(res_to["outcome"], "RETRY_SCHEDULED")
        self.assertEqual(res_to["error_code"], "PG_STATEMENT_TIMEOUT")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-TO-1").count(), 0)

        ImportJob.objects.filter(pk=enq_to["import_job"].pk).update(available_at=timezone.now() - timedelta(seconds=1))
        done_to = drain_queued_import_jobs(worker_id="m4-timeout-resume")
        self.assertEqual(done_to[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-TO-1").count(), 1)

        # 3. Real 57014 pg_cancel_backend() -> fails CLOSED permanently (PG_USER_CANCELLED, zero retries)
        enq_cancel = enqueue_csv_import(
            user=self.fin_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=SimpleUploadedFile(
                "pg_cancel.csv",
                (
                    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
                    "BUS-CAN-1,ORD-CAN-1,65.00,INR,SUCCESS,2026-12-01T10:00:00Z\n"
                ).encode("utf-8"),
                content_type="text/csv",
            ),
        )

        def _sleep_and_get_cancelled(*args, **kwargs):
            with connection.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pid = int(cur.fetchone()[0])

                def _cancel_peer():
                    time.sleep(0.1)
                    cc = connections.create_connection("default")
                    try:
                        cc.set_autocommit(True)
                        with cc.cursor() as c2:
                            c2.execute("SELECT pg_cancel_backend(%s)", [pid])
                    finally:
                        cc.close()

                threading.Thread(target=_cancel_peer, daemon=True).start()
                cur.execute("SELECT pg_sleep(2.0)")
            return orig_complete(*args, **kwargs)

        with patch(
            "apps.payments.transaction_import_services.complete_import_batch",
            side_effect=_sleep_and_get_cancelled,
        ):
            res_cancel = process_one_import_job(worker_id="m4-cancel", statement_timeout_ms=5000)

        self.assertEqual(res_cancel["outcome"], "FAILED")
        self.assertEqual(res_cancel["error_code"], "PG_USER_CANCELLED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CAN-1").count(), 0)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch_id=enq_cancel["import_batch"].pk).exists())


class Perf05BPhase2ConnectionAndAmbiguousCommitTests(TransactionTestCase):
    """Real PostgreSQL tests for 08*/08007 connection drops, ambiguous commits, and worker crashes."""

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="conn_fin",
            email="conn_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )

    @staticmethod
    def _business_csv(order_id: str, amount: str = "100.00") -> SimpleUploadedFile:
        content = (
            "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
            f"BUS-{order_id},{order_id},{amount},INR,SUCCESS,2026-12-01T10:00:00Z\n"
        ).encode("utf-8")
        return SimpleUploadedFile(f"{order_id}.csv", content, content_type="text/csv")

    def test_08007_and_commit_in_flight_classification_always_require_outcome_reconciliation(self) -> None:
        """08007, 08006, 57P01, and broken sockets must require fresh-connection outcome inspection."""
        import psycopg
        from apps.imports.error_classification import classify_import_exception

        class _Err(Exception):
            def __init__(self, msg: str, sqlstate: str):
                super().__init__(msg)
                self.sqlstate = sqlstate
                self.diag = None

        cls_08007 = classify_import_exception(_Err("res unknown", "08007"))
        self.assertEqual(cls_08007.error_code, "PG_TRANSACTION_RESOLUTION_UNKNOWN")
        self.assertTrue(cls_08007.requires_outcome_reconciliation)
        self.assertTrue(cls_08007.is_retryable)

        cls_08006_commit = classify_import_exception(_Err("conn lost", "08006"), commit_in_flight=True)
        self.assertEqual(cls_08006_commit.error_code, "AMBIGUOUS_COMMIT_CONNECTION_LOST")
        self.assertTrue(cls_08006_commit.requires_outcome_reconciliation)

        sock = psycopg.OperationalError("server closed the connection unexpectedly")
        cls_sock = classify_import_exception(sock, commit_in_flight=True)
        self.assertEqual(cls_sock.error_code, "AMBIGUOUS_COMMIT_CONNECTION_LOST")
        self.assertTrue(cls_sock.requires_outcome_reconciliation)

    def test_connection_loss_before_and_during_execution_uses_fresh_conn_and_retries_without_duplicates(
        self,
    ) -> None:
        """
        Real pg_terminate_backend before C and mid-C guarantees rollback, inspects persisted state
        over a fresh PostgreSQL session (new pg_backend_pid), and completes cleanly on retry.
        """
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import (
            claim_next_import_job,
            drain_queued_import_jobs,
            execute_claimed_import_job,
        )
        from apps.payments.models import BusinessTransaction

        def _terminate_connection_pid(target_pid: int) -> None:
            killer = connections.create_connection("default")
            try:
                killer.set_autocommit(True)
                with killer.cursor() as cur:
                    cur.execute("SELECT pg_terminate_backend(%s)", [target_pid])
            finally:
                killer.close()

        # Case A: Real PostgreSQL backend termination BEFORE transaction C enters BEGIN
        enq_before = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-CONN-PRE"),
        )
        claimed_before = claim_next_import_job(worker_id="conn-pre-w")
        self.assertIsNotNone(claimed_before)

        killed_before = {"done": False}
        orig_load = __import__(
            "apps.imports.worker_services", fromlist=["_load_verified_staged_stream"]
        )._load_verified_staged_stream

        def _kill_before_tx(c):
            if not killed_before["done"]:
                killed_before["done"] = True
                _terminate_connection_pid(c.db_pid)
            return orig_load(c)

        with patch("apps.imports.worker_services._load_verified_staged_stream", side_effect=_kill_before_tx):
            res_before = execute_claimed_import_job(claimed_before)

        self.assertEqual(res_before["outcome"], "RETRY_SCHEDULED")
        self.assertIsNotNone(res_before["reconciled_db_pid"])
        self.assertNotEqual(res_before["reconciled_db_pid"], claimed_before.db_pid)
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CONN-PRE").count(), 0)
        self.assertTrue(ImportStagedFile.objects.filter(import_batch_id=enq_before["import_batch"].pk).exists())

        # Retry succeeds once without duplicates
        ImportJob.objects.filter(pk=claimed_before.job_id).update(available_at=dj_timezone.now() - timedelta(seconds=1))
        drained_a = drain_queued_import_jobs(worker_id="conn-pre-resume")
        self.assertEqual(len(drained_a), 1)
        self.assertEqual(drained_a[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CONN-PRE").count(), 1)

        # Case B: Real PostgreSQL pg_terminate_backend DURING C after financial rows flushed (uncommitted)
        enq_mid = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-CONN-MID"),
        )
        claimed_mid = claim_next_import_job(worker_id="conn-mid-w")
        self.assertIsNotNone(claimed_mid)

        orig_complete = __import__(
            "apps.payments.transaction_import_services", fromlist=["complete_import_batch"]
        ).complete_import_batch
        killed_mid = {"done": False}

        def _kill_inside_c_after_inserts(*args, **kwargs):
            if not killed_mid["done"]:
                killed_mid["done"] = True
                # Verify uncommitted BusinessTransaction is already written inside C prior to kill
                self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CONN-MID").count(), 1)
                _terminate_connection_pid(claimed_mid.db_pid)
            return orig_complete(*args, **kwargs)

        with patch(
            "apps.payments.transaction_import_services.complete_import_batch",
            side_effect=_kill_inside_c_after_inserts,
        ):
            res_mid = execute_claimed_import_job(claimed_mid)

        self.assertEqual(res_mid["outcome"], "RETRY_SCHEDULED")
        self.assertIsNotNone(res_mid["reconciled_db_pid"])
        self.assertNotEqual(res_mid["reconciled_db_pid"], claimed_mid.db_pid)
        # PG rolled back uncommitted C cleanly; staged payload preserved
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CONN-MID").count(), 0)
        self.assertTrue(ImportStagedFile.objects.filter(import_batch_id=enq_mid["import_batch"].pk).exists())

        ImportJob.objects.filter(pk=claimed_mid.job_id).update(available_at=dj_timezone.now() - timedelta(seconds=1))
        drained_b = drain_queued_import_jobs(worker_id="conn-mid-resume")
        self.assertEqual(len(drained_b), 1)
        self.assertEqual(drained_b[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-CONN-MID").count(), 1)

    def test_ambiguous_commit_when_pg_committed_recovers_as_completed_without_duplicate(self) -> None:
        """
        Lost COMMIT confirmation (08007 / 08006) when PostgreSQL actually COMMITTED C
        must confirm COMPLETED on a fresh DB connection, skip retry/failure, and never duplicate rows.
        """
        import psycopg
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.retry_services import handle_worker_execution_failure
        from apps.imports.worker_services import (
            claim_next_import_job,
            drain_queued_import_jobs,
            execute_claimed_import_job,
        )
        from apps.payments.models import BusinessTransaction

        enq = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-AMB-COMMIT"),
        )
        claimed = claim_next_import_job(worker_id="amb-commit-w")
        self.assertIsNotNone(claimed)

        # Let real PostgreSQL COMMIT C completely on outer _commit, then raise SQLSTATE 08007 before returning ack!
        orig_commit = connection._commit
        injected = {"done": False}

        class _Pg08007(psycopg.OperationalError):
            sqlstate = "08007"
            diag = None

        def _commit_then_drop_ack(*args, **kwargs):
            orig_commit(*args, **kwargs)
            if not injected["done"] and not connection.in_atomic_block:
                injected["done"] = True
                raise _Pg08007("connection lost waiting for COMMIT response (08007)")

        with patch.object(connection, "_commit", side_effect=_commit_then_drop_ack):
            res = execute_claimed_import_job(claimed)

        self.assertEqual(res["outcome"], "COMPLETED")
        self.assertTrue(res["recovered_from_ambiguous_commit"])
        self.assertEqual(res["error_code"], "AMBIGUOUS_COMMIT_CONFIRMED_COMMITTED")
        self.assertIsNotNone(res["reconciled_db_pid"])
        self.assertNotEqual(res["reconciled_db_pid"], claimed.db_pid)

        # Exactly 1 financial record persisted, job & batch COMPLETED, staged file deleted, zero retry/fail logs
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-AMB-COMMIT").count(), 1)
        job = ImportJob.objects.get(pk=claimed.job_id)
        batch = ImportBatch.objects.get(pk=claimed.batch_id)
        self.assertEqual(job.status, ImportJob.JobStatus.COMPLETED)
        self.assertIsNone(job.execution_token)
        self.assertEqual(batch.import_status, ImportBatch.ImportStatus.COMPLETED)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch=batch).exists())
        self.assertEqual(
            AuditLog.objects.filter(
                entity_id=str(batch.id),
                action__in=("IMPORT_RETRY_SCHEDULED", "IMPORT_FAILED"),
            ).count(),
            0,
        )
        # Subsequent worker drain must find 0 queued work -> zero duplicate import
        self.assertEqual(drain_queued_import_jobs(worker_id="amb-noop"), [])
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-AMB-COMMIT").count(), 1)

        # Direct retry orchestrator call with 08007 on already-committed job also returns COMPLETED
        direct = handle_worker_execution_failure(
            job_id=claimed.job_id,
            execution_token=claimed.execution_token,
            exc=_Pg08007("direct 08007 check"),
            commit_in_flight=True,
        )
        self.assertEqual(direct.outcome, "COMPLETED")
        self.assertTrue(direct.recovered_from_ambiguous_commit)

    def test_ambiguous_commit_when_pg_rolled_back_schedules_retry_and_completes_once(self) -> None:
        """
        Lost connection during COMMIT (08007/08006) when PostgreSQL actually rolled back C
        verifies zero linked records on a fresh connection, retries once, and commits 1 row.
        """
        import psycopg
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import (
            claim_next_import_job,
            drain_queued_import_jobs,
            execute_claimed_import_job,
        )
        from apps.payments.models import BusinessTransaction

        enq = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-AMB-RB"),
        )
        claimed = claim_next_import_job(worker_id="amb-rb-w")
        self.assertIsNotNone(claimed)

        # Force real PostgreSQL ROLLBACK instead of COMMIT and raise SQLSTATE 08007
        class _Pg08007(psycopg.OperationalError):
            sqlstate = "08007"
            diag = None

        injected = {"done": False}
        orig_commit = connection._commit

        def _rollback_and_raise_08007(*args, **kwargs):
            if not injected["done"] and not connection.in_atomic_block:
                injected["done"] = True
                connection._rollback()
                raise _Pg08007("connection dropped during COMMIT (transaction rolled back)")
            return orig_commit(*args, **kwargs)

        with patch.object(connection, "_commit", side_effect=_rollback_and_raise_08007):
            res = execute_claimed_import_job(claimed)

        self.assertEqual(res["outcome"], "RETRY_SCHEDULED")
        self.assertEqual(res["error_code"], "PG_TRANSACTION_RESOLUTION_UNKNOWN")
        self.assertFalse(res["recovered_from_ambiguous_commit"])
        self.assertIsNotNone(res["reconciled_db_pid"])
        self.assertNotEqual(res["reconciled_db_pid"], claimed.db_pid)
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-AMB-RB").count(), 0)
        self.assertTrue(ImportStagedFile.objects.filter(import_batch_id=claimed.batch_id).exists())

        ImportJob.objects.filter(pk=claimed.job_id).update(available_at=dj_timezone.now() - timedelta(seconds=1))
        drained = drain_queued_import_jobs(worker_id="amb-rb-resume")
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-AMB-RB").count(), 1)
        self.assertFalse(ImportStagedFile.objects.filter(import_batch_id=claimed.batch_id).exists())

    def test_worker_termination_around_commit_and_inconsistent_state_fail_closed(self) -> None:
        """
        Verify worker crash right before vs right after COMMIT, plus fail-closed defense when
        linked financial rows already exist on a PROCESSING batch during reconciliation.
        """
        import psycopg
        from apps.imports.cleanup_services import cleanup_staged_import_files, recover_expired_import_leases
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.retry_services import handle_worker_execution_failure
        from apps.imports.worker_services import claim_next_import_job, drain_queued_import_jobs
        from apps.payments.models import BusinessTransaction

        # 1. Worker crashes BEFORE COMMIT (uncommitted PG session dies) -> lease expires -> recovery retries -> 1 row
        enq_pre = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-KILL-PRE"),
        )
        claimed_pre = claim_next_import_job(worker_id="kill-pre-w", lease_seconds=30)
        self.assertIsNotNone(claimed_pre)

        crashed_conn = connections.create_connection("default")
        try:
            crashed_conn.set_autocommit(False)
            with crashed_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO business_transactions
                        (business_transaction_id, order_id, amount, currency, payment_status,
                         transaction_date, import_batch_id, created_by_id, created_at, updated_at)
                    VALUES (%s, %s, 100.00, 'INR', 'SUCCESS', NOW(), %s, %s, NOW(), NOW())
                    """,
                    ["BUS-KILL-UNCOM", "ORD-KILL-PRE", claimed_pre.batch_id, self.finance.id],
                )
            # Simulate abrupt worker crash before COMMIT (socket closes without commit)
            crashed_conn.close()
        finally:
            try:
                crashed_conn.close()
            except Exception:
                pass

        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-KILL-PRE").count(), 0)
        ImportJob.objects.filter(pk=claimed_pre.job_id).update(lease_expires_at=dj_timezone.now() - timedelta(seconds=5))
        rec_stats = recover_expired_import_leases(limit=20)
        self.assertEqual(rec_stats["requeued"], 1)

        ImportJob.objects.filter(pk=claimed_pre.job_id).update(available_at=dj_timezone.now() - timedelta(seconds=1))
        done_pre = drain_queued_import_jobs(worker_id="kill-pre-resume")
        self.assertEqual(len(done_pre), 1)
        self.assertEqual(done_pre[0]["outcome"], "COMPLETED")
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-KILL-PRE").count(), 1)

        # 2. Worker dies right AFTER COMMIT -> recovery & cleanup & subsequent drain leave exact 1 COMPLETED batch
        rec_after = recover_expired_import_leases(limit=20)
        cln_after = cleanup_staged_import_files(limit=20)
        self.assertEqual(rec_after["requeued"], 0)
        self.assertEqual(rec_after["failed"], 0)
        self.assertEqual(cln_after["deleted"], 0)
        self.assertEqual(BusinessTransaction.objects.filter(order_id="ORD-KILL-PRE").count(), 1)

        # 3. Inconsistent state check: PROCESSING batch already having linked financial record must FAIL CLOSED
        enq_inc = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._business_csv("ORD-INC-FAIL"),
        )
        claimed_inc = claim_next_import_job(worker_id="inc-w")
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-INC-PREEXIST",
            order_id="ORD-INC-FAIL",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dj_timezone.now(),
            import_batch_id=claimed_inc.batch_id,
            created_by=self.finance,
        )

        class _Pg08007(psycopg.OperationalError):
            sqlstate = "08007"
            diag = None

        dec_inc = handle_worker_execution_failure(
            job_id=claimed_inc.job_id,
            execution_token=claimed_inc.execution_token,
            exc=_Pg08007("08007 on inconsistent batch"),
            commit_in_flight=True,
        )
        self.assertEqual(dec_inc.outcome, "FAILED")
        self.assertEqual(dec_inc.error_code, "INCONSISTENT_COMMIT_STATE")
        self.assertFalse(ImportStagedFile.objects.filter(import_batch_id=enq_inc["import_batch"].pk).exists())


class WorkerHealthAndObservabilityTests(APITransactionTestCase):
    """Phase 9 F-01 verification for authenticated worker-health telemetry and worker logging."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="wh_admin",
            email="wh_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="wh_finance",
            email="wh_finance@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_user = User.objects.create_user(
            username="wh_inactive",
            email="wh_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.finance_token = Token.objects.create(user=self.finance)

        self.admin_client = APIClient()
        self.admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        self.finance_client = APIClient()
        self.finance_client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")
        self.worker_health_url = reverse("import-worker-health")

    def _csv_file(self, name: str, order_id: str) -> SimpleUploadedFile:
        now_iso = dj_timezone.now().isoformat()
        payload = (
            "business_transaction_id,order_id,amount,currency,payment_status,transaction_date\n"
            f"BUS-{order_id},{order_id},125.00,INR,SUCCESS,{now_iso}\n"
        ).encode("utf-8")
        return SimpleUploadedFile(name, payload, content_type="text/csv")

    def test_worker_health_permissions_methods_and_query_allowlist(self) -> None:
        """Verify 401/403/405/400/200 enforcement on GET /api/imports/worker-health/."""
        anon = APIClient()
        self.assertEqual(anon.get(self.worker_health_url).status_code, status.HTTP_401_UNAUTHORIZED)

        inactive_client = APIClient()
        inactive_client.force_authenticate(user=self.inactive_user)
        self.assertEqual(
            inactive_client.get(self.worker_health_url).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        viewer = SimpleNamespace(
            id=999888,
            username="wh_viewer",
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
        )
        viewer_client = APIClient()
        viewer_client.force_authenticate(user=viewer)
        self.assertEqual(
            viewer_client.get(self.worker_health_url).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.assertEqual(
            self.admin_client.post(self.worker_health_url, {}).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.finance_client.get(self.worker_health_url, {"unexpected": "1"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        for client in (self.admin_client, self.finance_client):
            res = client.get(self.worker_health_url)
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertEqual(res.data["status"], "ok")
            self.assertEqual(res.data["worker_liveness"], "idle")
            self.assertEqual(res.data["queued_jobs"], 0)
            self.assertEqual(res.data["processing_jobs"], 0)
            self.assertEqual(res.data["failed_jobs"], 0)
            self.assertEqual(res.data["expired_leases"], 0)
            self.assertIsNone(res.data["oldest_queued_job_age_seconds"])
            self.assertIsNone(res.data["oldest_claimable_job_age_seconds"])

    def test_worker_health_reports_queue_active_stalled_states_without_leaking_secrets(self) -> None:
        """Verify active, stalled (expired lease / stale queue), and non-sensitive schema."""
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import claim_next_import_job

        secret_token_text = str(uuid.uuid4())
        enq_q = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._csv_file("sensitive_queued_name.csv", "ORD-WH-Q"),
        )
        enq_p = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._csv_file("sensitive_proc_name.csv", "ORD-WH-P"),
        )
        enq_f = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._csv_file("sensitive_fail_name.csv", "ORD-WH-F"),
        )
        ImportJob.objects.filter(pk=enq_f["import_job"].pk).update(
            status=ImportJob.JobStatus.FAILED,
            current_phase=ImportJob.Phase.FAILED,
            attempt_count=1,
            retry_count=0,
            failure_reason="Sensitive internal traceback token=" + secret_token_text,
            last_error_code="UNEXPECTED_IMPORT_ERROR",
        )
        ImportBatch.objects.filter(pk=enq_f["import_batch"].pk).update(
            import_status=ImportBatch.ImportStatus.FAILED,
        )

        # Claim enq_q? Notice FIFO claims enq_q first, leaving enq_p queued!
        claimed = claim_next_import_job(worker_id="internal-secret-host:99999:t1", lease_seconds=90)
        self.assertIsNotNone(claimed)

        active_res = self.admin_client.get(self.worker_health_url)
        self.assertEqual(active_res.status_code, status.HTTP_200_OK)
        self.assertEqual(active_res.data["status"], "ok")
        self.assertEqual(active_res.data["worker_liveness"], "active")
        self.assertEqual(active_res.data["queued_jobs"], 1)
        self.assertEqual(active_res.data["claimable_queued_jobs"], 1)
        self.assertEqual(active_res.data["processing_jobs"], 1)
        self.assertEqual(active_res.data["active_leased_jobs"], 1)
        self.assertEqual(active_res.data["recent_heartbeat_jobs"], 1)
        self.assertEqual(active_res.data["failed_jobs"], 1)
        self.assertEqual(active_res.data["expired_leases"], 0)
        self.assertGreaterEqual(active_res.data["oldest_queued_job_age_seconds"], 0.0)
        self.assertGreaterEqual(active_res.data["oldest_claimable_job_age_seconds"], 0.0)
        self.assertEqual(active_res.data["staged_files_count"], 3)
        self.assertGreater(active_res.data["staged_storage_bytes"], 0)

        serialized = active_res.content.decode("utf-8")
        for forbidden in (
            str(claimed.execution_token),
            "internal-secret-host",
            "sensitive_queued_name.csv",
            "sensitive_proc_name.csv",
            secret_token_text,
            "worker_db_pid",
            "execution_token",
            "worker_id",
        ):
            self.assertNotIn(forbidden, serialized)

        # Simulate expired lease -> degraded / stalled
        now = dj_timezone.now()
        ImportJob.objects.filter(pk=claimed.job_id).update(
            lease_expires_at=now - timedelta(seconds=5),
        )
        expired_res = self.finance_client.get(self.worker_health_url)
        self.assertEqual(expired_res.status_code, status.HTTP_200_OK)
        self.assertEqual(expired_res.data["status"], "degraded")
        self.assertEqual(expired_res.data["worker_liveness"], "stalled")
        self.assertEqual(expired_res.data["expired_leases"], 1)

        # Clear expired job to COMPLETED, make remaining queued job older than lease_seconds -> stalled
        ImportJob.objects.filter(pk=claimed.job_id).update(
            status=ImportJob.JobStatus.COMPLETED,
            current_phase=ImportJob.Phase.COMPLETED,
            lease_expires_at=None,
            execution_token=None,
        )
        ImportJob.objects.filter(pk=enq_p["import_job"].pk).update(
            available_at=now - timedelta(seconds=120),
            created_at=now - timedelta(seconds=120),
        )
        stale_q_res = self.admin_client.get(self.worker_health_url)
        self.assertEqual(stale_q_res.status_code, status.HTTP_200_OK)
        self.assertEqual(stale_q_res.data["status"], "degraded")
        self.assertEqual(stale_q_res.data["worker_liveness"], "stalled")
        self.assertGreater(stale_q_res.data["oldest_claimable_job_age_seconds"], 90.0)

    def test_worker_loop_emits_operational_logs_without_sensitive_tokens(self) -> None:
        """Verify worker loop emits startup, claim/completion, and exit logs safely."""
        from apps.imports.enqueue_services import enqueue_csv_import
        from apps.imports.worker_services import run_import_worker_loop

        enq = enqueue_csv_import(
            user=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            uploaded_file=self._csv_file("op_log_bus.csv", "ORD-LOG-1"),
        )
        with self.assertLogs("apps.imports.worker_services", level="INFO") as captured:
            summary = run_import_worker_loop(
                concurrency=1,
                poll_interval_seconds=0.05,
                once=True,
                close_worker_connections_on_exit=False,
            )
        self.assertEqual(summary["completed"], 1, msg=f"summary={summary}, logs={captured.output}")
        joined = "\n".join(captured.output)
        self.assertIn("Import worker loop started", joined)
        self.assertIn(f"Worker claimed job_id={enq['import_job'].id}", joined)
        self.assertIn(f"Worker completed job_id={enq['import_job'].id}", joined)
        self.assertIn("Import worker loop exited cleanly", joined)
        self.assertNotIn("execution_token", joined)
        self.assertNotIn("BUS-ORD-LOG-1", joined)
