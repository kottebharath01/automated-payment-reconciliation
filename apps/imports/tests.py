"""Automated tests for ImportBatch, shared CSV/financial validators, and batch APIs."""

import hashlib
import io
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, OperationalError, connection, connections, transaction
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

from apps.imports.admin import ImportBatchAdmin
from apps.imports.models import ImportBatch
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
    parse_csv_structure,
    validate_aware_datetime,
    validate_csv_upload,
    validate_currency,
    validate_decimal_amount,
    validate_payment_status,
    validate_settlement_date,
)
from apps.payments import settlement_services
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
        res = self._upload_csv(csv_body, filename="valid_bom.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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

        # Bad headers -> batch FAILED -> 400
        bad_hdr_res = self._upload_csv("settlement_reference,currency\nSTL-1,INR\n", "bad_hdr.csv")
        self.assertEqual(bad_hdr_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ImportBatch.objects.filter(import_status=ImportBatch.ImportStatus.FAILED).count(), 1)

        # Header-only CSV -> FAILED -> 400
        hdr_only = self._upload_csv(self.CSV_HEADER + "\n", "hdr_only.csv")
        self.assertEqual(hdr_only.status_code, status.HTTP_400_BAD_REQUEST)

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
        fail_res = self._upload_csv(all_fail_csv, "will_retry.csv")
        self.assertEqual(fail_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(fail_res.data["import_status"], ImportBatch.ImportStatus.FAILED)
        self.assertEqual(fail_res.data["successful_records"], 0)
        self.assertEqual(fail_res.data["failed_records"], 6)
        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)

        # Retry exact same CSV after adding GW-FUTURE (Row 1 succeeds -> partial import 201!)
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FUTURE",
            order_id="ORD-FUTURE",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            created_by=self.finance,
        )
        retry_res = self._upload_csv(all_fail_csv, "will_retry.csv")
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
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
        res = self._upload_csv(csv_partial, "partial.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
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
        ov_res = self._upload_csv(overwrite_csv, "overwrite.csv", token=self.fin_token)
        self.assertEqual(ov_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(BankSettlement.objects.get(settlement_reference="STL-PART-1").items.count(), 1)

        # Error list capped at settings.MAX_IMPORT_ERROR_DETAILS (20)
        many_rows = [self.CSV_HEADER, "STL-CAP,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00"]
        for idx in range(25):
            many_rows.append(
                f"STL-CAP,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-MISS-{idx},10.00"
            )
        cap_res = self._upload_csv("\n".join(many_rows), "cap_errors.csv", token=self.fin_token)
        self.assertEqual(cap_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(cap_res.data["failed_records"], 25)
        self.assertEqual(len(cap_res.data["errors"]), settings.MAX_IMPORT_ERROR_DETAILS)

    def test_unexpected_db_or_audit_failure_rolls_back_entire_batch_and_marks_failed(self) -> None:
        """Row 4 unexpected DatabaseError or AuditLog failure rolls back Rows 1-2 and marks FAILED."""
        csv_two_rows = "\n".join(
            [
                self.CSV_HEADER,
                "STL-RB-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                "STL-RB-2,2026-11-28,USD,200.00,0.00,0.00,0.00,200.00,GW-BNK-2,200.00",
            ]
        )

        # Simulate unexpected DatabaseError after Row 1 created settlement & item
        original_create = BankSettlementItem.save
        call_counter = {"count": 0}

        def _fail_second_item_save(item_self, *args, **kwargs):
            call_counter["count"] += 1
            if call_counter["count"] == 2:
                raise DatabaseError("simulated unexpected PostgreSQL crash on row 2")
            return original_create(item_self, *args, **kwargs)

        with patch.object(BankSettlementItem, "save", _fail_second_item_save):
            with self.assertRaises(DatabaseError):
                self._upload_csv(csv_two_rows, "crash_midway.csv", token=self.fin_token)

        self.assertEqual(BankSettlement.objects.count(), 0)
        self.assertEqual(BankSettlementItem.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BANK_SETTLEMENT_CREATED").count(), 0)
        failed_batch = ImportBatch.objects.get(file_name="crash_midway.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        # Retry exact same CSV after simulated crash resolves -> succeeds cleanly!
        retry_ok = self._upload_csv(csv_two_rows, "crash_midway.csv", token=self.fin_token)
        self.assertEqual(retry_ok.status_code, status.HTTP_201_CREATED)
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
                self._upload_csv(csv_audit_fail, "audit_end_fail.csv", token=self.fin_token)

        self.assertFalse(BankSettlement.objects.filter(settlement_reference="STL-AUD-FAIL").exists())
        self.assertEqual(
            ImportBatch.objects.get(file_name="audit_end_fail.csv").import_status,
            ImportBatch.ImportStatus.FAILED,
        )

    def test_bank_csv_start_audit_failure_leaves_no_orphan_processing_batch(self) -> None:
        """IMPORT_STARTED AuditLog failure during Bank CSV upload leaves zero orphan PROCESSING batches."""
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
                self._upload_csv(csv_body, "bank_start_audit_fail.csv", token=self.fin_token)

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
        with patch("apps.imports.views.import_bank_settlements_csv") as mock_importer:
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

        # Valid ADMIN upload continues to succeed cleanly through serializer + view
        admin_res = self._upload_csv(valid_csv, filename="bank_admin_valid.csv", token=self.admin_token)
        self.assertEqual(admin_res.status_code, status.HTTP_201_CREATED, admin_res.data)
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
        res = self._upload_csv(csv_rows, filename="check_coverage.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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

        # Case 1: Row 1 creates settlement -> item.save() fails -> cache must NOT retain rolled-back header; Row 2 succeeds.
        csv_case1 = "\n".join(
            [
                self.CSV_HEADER,
                "STL-ITEM-RB-1,2026-11-28,INR,300.00,0.00,0.00,0.00,300.00,GW-BNK-1,100.00",
                "STL-ITEM-RB-1,2026-11-28,INR,300.00,0.00,0.00,0.00,300.00,GW-BNK-2,200.00",
            ]
        )
        observed_caches_1: list[set[str]] = []
        orig_process = settlement_services._process_settlement_row
        orig_item_save = BankSettlementItem.save
        calls_1 = {"save_count": 0}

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

        with (
            patch("apps.payments.settlement_services._process_settlement_row", side_effect=_spy_process_1),
            patch.object(BankSettlementItem, "save", _fail_first_item_save),
        ):
            res1 = self._upload_csv(csv_case1, filename="cache_rb_case1.csv", token=self.fin_token)

        self.assertEqual(res1.status_code, status.HTTP_201_CREATED, res1.data)
        self.assertEqual(res1.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res1.data["total_records"], 2)
        self.assertEqual(res1.data["successful_records"], 1)
        self.assertEqual(res1.data["failed_records"], 1)
        self.assertEqual(res1.data["settlements_created"], 1)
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

        # Case 2: Row 1 succeeds -> Row 2 fails on item.save() -> Row 3 reuses original valid cached settlement.
        csv_case2 = "\n".join(
            [
                self.CSV_HEADER,
                "STL-ITEM-RB-2,2026-11-28,INR,350.00,0.00,0.00,0.00,350.00,GW-BNK-1,100.00",
                "STL-ITEM-RB-2,2026-11-28,INR,350.00,0.00,0.00,0.00,350.00,GW-BNK-2,200.00",
                "STL-ITEM-RB-2,2026-11-28,INR,350.00,0.00,0.00,0.00,350.00,GW-BNK-3,50.00",
            ]
        )
        observed_caches_2: list[set[str]] = []
        calls_2 = {"save_count": 0}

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
            patch("apps.payments.settlement_services._process_settlement_row", side_effect=_spy_process_2),
            patch.object(BankSettlementItem, "save", _fail_second_item_save),
        ):
            res2 = self._upload_csv(csv_case2, filename="cache_rb_case2.csv", token=self.fin_token)

        self.assertEqual(res2.status_code, status.HTTP_201_CREATED, res2.data)
        self.assertEqual(res2.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res2.data["total_records"], 3)
        self.assertEqual(res2.data["successful_records"], 2)
        self.assertEqual(res2.data["failed_records"], 1)
        self.assertEqual(res2.data["settlements_created"], 1)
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

        # Seed prior-batch settlement for repeated prior-batch ref measurement
        prior_res = self._upload_csv(
            "\n".join(
                [
                    self.CSV_HEADER,
                    "STL-PRIOR-FIXED,2026-11-27,INR,100.00,0.00,0.00,0.00,100.00,GW-BNK-1,100.00",
                ]
            ),
            filename="prior_fixed.csv",
            token=self.fin_token,
        )
        self.assertEqual(prior_res.status_code, status.HTTP_201_CREATED)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        def _measure_upload(csv_text: str, fname: str) -> tuple[int, int, dict[str, int]]:
            with CaptureQueriesContext(connection) as ctx:
                res = self._upload_csv(csv_text, filename=fname)
            self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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
                chunk_res = self._upload_csv(csv_chunk, filename="perf_chunk2.csv")
        self.assertEqual(chunk_res.status_code, status.HTTP_201_CREATED)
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

        # Retry exact same CSV -> 201 Created!
        uploaded_retry = SimpleUploadedFile("recover_retry.csv", csv_text.encode("utf-8"), content_type="text/csv")
        retry_res = self.client.post(
            reverse("import-bank-settlements"),
            data={"file": uploaded_retry},
            format="multipart",
        )
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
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

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile("paused_race.csv", valid_csv.encode("utf-8"), content_type="text/csv")

        with patch(
            "apps.payments.settlement_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_select_for_update,
        ):
            res = self.client.post(
                reverse("import-bank-settlements"),
                data={"file": uploaded},
                format="multipart",
            )

        self.assertIsNone(hook_state["thread_error"])
        self.assertEqual(hook_state["recovery_status"], status.HTTP_200_OK)
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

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
            hdr_res = self.client.post(
                reverse("import-bank-settlements"),
                data={"file": uploaded_bad},
                format="multipart",
            )

        self.assertIsNone(hdr_hook["thread_error"])
        self.assertEqual(hdr_hook["recovery_status"], status.HTTP_200_OK)
        self.assertEqual(hdr_res.status_code, status.HTTP_409_CONFLICT)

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

        original_item_save = BankSettlementItem.save
        original_select_for_update = ImportBatch.objects.select_for_update
        state = {
            "item_saves": 0,
            "lock_calls": 0,
            "recovery_status": None,
            "thread_error": None,
        }

        def _fail_second_item_save(item_self, *args, **kwargs):
            state["item_saves"] += 1
            if state["item_saves"] == 2:
                raise DatabaseError("simulated unexpected PostgreSQL error after row 1")
            return original_item_save(item_self, *args, **kwargs)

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

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile("fallback_race.csv", csv_two_rows.encode("utf-8"), content_type="text/csv")

        with (
            patch.object(BankSettlementItem, "save", _fail_second_item_save),
            patch(
                "apps.payments.settlement_services.ImportBatch.objects.select_for_update",
                side_effect=_intercept_fallback_select_for_update,
            ),
        ):
            with self.assertRaisesMessage(
                DatabaseError,
                "simulated unexpected PostgreSQL error after row 1",
            ):
                self.client.post(
                    reverse("import-bank-settlements"),
                    data={"file": uploaded},
                    format="multipart",
                )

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
        csv_res = self.client.post(
            reverse("import-bank-settlements"),
            data={"file": uploaded},
            format="multipart",
        )
        self.assertEqual(csv_res.status_code, status.HTTP_201_CREATED, csv_res.data)
        self.assertEqual(csv_res.data["successful_records"], 1)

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

        def _run_winner() -> None:
            try:
                self.assertTrue(loser_preloaded.wait(timeout=10))
                winner_client = APIClient()
                winner_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
                up = SimpleUploadedFile("winner_race.csv", winner_csv.encode("utf-8"), content_type="text/csv")
                resp = winner_client.post(
                    reverse("import-bank-settlements"),
                    data={"file": up},
                    format="multipart",
                )
                state["winner_status"] = resp.status_code
            except Exception as exc:  # pragma: no cover
                state["winner_err"] = exc
            finally:
                winner_committed.set()
                connections.close_all()

        winner_thread = threading.Thread(target=_run_winner)
        winner_thread.start()

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        loser_file = SimpleUploadedFile("loser_race.csv", loser_csv.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.settlement_services._fetch_bank_settlements_by_ref",
            side_effect=_sync_fetch_stl,
        ):
            loser_res = self.client.post(
                reverse("import-bank-settlements"),
                data={"file": loser_file},
                format="multipart",
            )
        winner_thread.join(timeout=10)

        self.assertIsNone(state["winner_err"])
        self.assertEqual(state["winner_status"], status.HTTP_201_CREATED)
        self.assertEqual(loser_res.status_code, status.HTTP_201_CREATED, loser_res.data)
        self.assertEqual(loser_res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(loser_res.data["successful_records"], 2)
        self.assertEqual(loser_res.data["failed_records"], 2)
        self.assertEqual(loser_res.data["settlements_created"], 2)
        self.assertEqual(len(loser_res.data["errors"]), 2)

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

        # Bypass in-memory seen_settlement_gw_pairs on row 2 so PostgreSQL enforces payments_bank_item_unique_settle_gw
        orig_process = settlement_services._process_settlement_row

        class _NeverContainsSet(set):
            def __contains__(self, item) -> bool:
                return False

        def _with_bypassed_seen(*, seen_settlement_gw_pairs, **kwargs):
            return orig_process(seen_settlement_gw_pairs=_NeverContainsSet(seen_settlement_gw_pairs), **kwargs)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile("item_uv_race.csv", csv_body.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.settlement_services._process_settlement_row",
            side_effect=_with_bypassed_seen,
        ):
            res = self.client.post(
                reverse("import-bank-settlements"),
                data={"file": uploaded},
                format="multipart",
            )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["successful_records"], 2)
        self.assertEqual(res.data["failed_records"], 1)
        self.assertEqual(res.data["settlements_created"], 2)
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

        orig_item_save = BankSettlementItem.save
        calls = {"count": 0}

        def _fail_second_with_unrelated_integrity(item_self, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise unrelated_err
            return orig_item_save(item_self, *args, **kwargs)

        csv_body = (
            "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
            "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount\n"
            "STL-UIE-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-UIE-1,100.00\n"
            "STL-UIE-2,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-UIE-2,100.00\n"
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        uploaded = SimpleUploadedFile("unrelated_ie.csv", csv_body.encode("utf-8"), content_type="text/csv")

        with patch.object(BankSettlementItem, "save", _fail_second_with_unrelated_integrity):
            with self.assertRaises(IntegrityError):
                self.client.post(
                    reverse("import-bank-settlements"),
                    data={"file": uploaded},
                    format="multipart",
                )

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

        # Endpoint rejects missing/invalid/empty/extra fields at serializer layer before service call
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        with patch("apps.imports.views.import_business_transactions_csv") as mock_importer:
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

        # Structural rejections (create FAILED batch cleanly with zero BusinessTransactions)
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
            batch = ImportBatch.objects.get(file_name=fname)
            self.assertEqual(batch.source_type, ImportBatch.SourceType.BUSINESS)
            self.assertEqual(batch.import_status, ImportBatch.ImportStatus.FAILED)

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
        res = self._upload_csv(csv_body, filename="valid_bus.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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
        zero_res = self._upload_csv(zero_success_csv, filename="zero_success.csv")
        self.assertEqual(zero_res.status_code, status.HTTP_400_BAD_REQUEST)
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
        part_res = self._upload_csv(partial_csv, filename="partial_bus.csv")
        self.assertEqual(part_res.status_code, status.HTTP_201_CREATED)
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
        cap_res = self._upload_csv("\n".join(cap_rows), filename="cap_bus.csv")
        self.assertEqual(cap_res.status_code, status.HTTP_201_CREATED)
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
        orig_save = BusinessTransaction.save
        counter = {"n": 0}

        def _crash_second_save(txn_self, *args, **kwargs):
            counter["n"] += 1
            if counter["n"] == 2:
                raise DatabaseError("simulated DB failure on row 2")
            return orig_save(txn_self, *args, **kwargs)

        with patch.object(BusinessTransaction, "save", _crash_second_save):
            with self.assertRaises(DatabaseError):
                self._upload_csv(csv_two, filename="crash_bus.csv", token=self.fin_token)

        self.assertEqual(BusinessTransaction.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="BUSINESS_TRANSACTION_CREATED").count(), 0)
        failed_batch = ImportBatch.objects.get(file_name="crash_bus.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        # Retry exact same CSV after crash resolves -> 201 Created, keeping old FAILED batch
        retry_res = self._upload_csv(csv_two, filename="crash_bus.csv", token=self.fin_token)
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(BusinessTransaction.objects.count(), 2)
        self.assertEqual(ImportBatch.objects.filter(file_name="crash_bus.csv").count(), 2)

        # Failure persisting row-level BUSINESS_TRANSACTION_CREATED AuditLog rolls back entire batch
        csv_row_audit = "\n".join(
            [
                self.CSV_HEADER,
                "BUS-AUD-1,ORD-AUD-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "BUS-AUD-2,ORD-AUD-2,110.00,INR,SUCCESS,2026-12-01T10:35:00Z",
            ]
        )
        orig_audit_create = AuditLog.objects.create
        created_counter = {"n": 0}

        def _fail_second_row_audit(**kwargs):
            if kwargs.get("action") == "BUSINESS_TRANSACTION_CREATED":
                created_counter["n"] += 1
                if created_counter["n"] == 2:
                    raise RuntimeError("simulated row AuditLog failure")
            return orig_audit_create(**kwargs)

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_second_row_audit):
            with self.assertRaises(RuntimeError):
                self._upload_csv(csv_row_audit, filename="row_audit_fail.csv", token=self.fin_token)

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
                self._upload_csv(csv_end_audit, filename="end_audit_fail.csv", token=self.fin_token)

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

        def _measure_bus_upload(csv_text: str, fname: str) -> tuple[int, dict[str, int]]:
            with CaptureQueriesContext(connection) as ctx:
                res = self._upload_csv(csv_text, filename=fname)
            self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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
                chunk_res = self._upload_csv("\n".join(chunk_rows), filename="bus_chunk2.csv")
        self.assertEqual(chunk_res.status_code, status.HTTP_201_CREATED)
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
        with CaptureQueriesContext(connection) as mixed_ctx:
            mixed_res = self._upload_csv(mixed_csv, filename="bus_oversized_mixed.csv")

        self.assertEqual(mixed_res.status_code, status.HTTP_201_CREATED, mixed_res.data)
        self.assertEqual(mixed_res.data["successful_records"], 2)
        self.assertEqual(mixed_res.data["failed_records"], 2)
        self.assertTrue(any("must not exceed 100 characters." in e["error"] for e in mixed_res.data["errors"]))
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
            all_bad_res = self._upload_csv(all_oversized_csv, filename="bus_all_oversized.csv")

        self.assertEqual(all_bad_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(all_bad_res.data["failed_records"], 2)
        self.assertTrue(all("must not exceed 100 characters." in e["error"] for e in all_bad_res.data["errors"]))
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

        # Bypass bulk precheck to force real DB UniqueViolation inside row savepoints
        with patch(
            "apps.payments.business_import_services._fetch_existing_field_values",
            return_value=set(),
        ):
            res = self.client.post(self.upload_url, {"file": uploaded}, format="multipart")

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["successful_records"], 2)
        self.assertEqual(res.data["failed_records"], 2)
        self.assertEqual(res.data["transactions_created"], 2)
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

        uploaded = SimpleUploadedFile("paused_bus.csv", csv_body.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.business_import_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_select_for_update,
        ):
            res = self.client.post(self.upload_url, {"file": uploaded}, format="multipart")

        self.assertIsNone(hook_state["thread_error"])
        self.assertEqual(hook_state["recovery_status"], status.HTTP_200_OK)
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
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
        uploaded = SimpleUploadedFile("e2e_rec_bus.csv", csv_body.encode("utf-8"), content_type="text/csv")
        upload_res = self.client.post(self.upload_url, {"file": uploaded}, format="multipart")
        self.assertEqual(upload_res.status_code, status.HTTP_201_CREATED, upload_res.data)
        self.assertTrue(upload_res.data["is_eligible_for_reconciliation"])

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

        # ADMIN and FINANCE uploads both succeed
        fin_res = self._upload_csv(valid_csv_fin, filename="gw_fin_ok.csv", token=self.fin_token)
        self.assertEqual(fin_res.status_code, status.HTTP_201_CREATED)
        admin_res = self._upload_csv(valid_csv_admin, filename="gw_admin_ok.csv", token=self.admin_token)
        self.assertEqual(admin_res.status_code, status.HTTP_201_CREATED)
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

        # Endpoint rejects invalid serializer payloads before calling gateway importer service
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        with patch("apps.imports.views.import_gateway_transactions_csv") as mock_importer:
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
            batch = ImportBatch.objects.get(file_name=fname)
            self.assertEqual(batch.source_type, ImportBatch.SourceType.GATEWAY)
            self.assertEqual(batch.import_status, ImportBatch.ImportStatus.FAILED)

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
        res = self._upload_csv(csv_body, filename="valid_gw.csv", token=self.fin_token)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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
        zero_res = self._upload_csv(zero_success_csv, filename="gw_zero_success.csv")
        self.assertEqual(zero_res.status_code, status.HTTP_400_BAD_REQUEST)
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
        part_res = self._upload_csv(partial_csv, filename="gw_partial.csv")
        self.assertEqual(part_res.status_code, status.HTTP_201_CREATED)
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
        cap_res = self._upload_csv("\n".join(cap_rows), filename="gw_cap.csv")
        self.assertEqual(cap_res.status_code, status.HTTP_201_CREATED)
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
        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_gw_start_audit):
            with self.assertRaises(RuntimeError):
                self._upload_csv(csv_start_fail, filename="gw_start_fail.csv")
        self.assertFalse(ImportBatch.objects.filter(file_name="gw_start_fail.csv").exists())

        # 2. DB failure on row 2 rolls back row 1 + audit logs, marks FAILED, and allows retry
        csv_two = "\n".join(
            [
                self.CSV_HEADER,
                "GW-RB-1,ORD-GW-RB-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "GW-RB-2,ORD-GW-RB-2,200.00,USD,SUCCESS,2026-12-01T11:30:00Z",
            ]
        )
        orig_save = GatewayTransaction.save
        counter = {"n": 0}

        def _crash_second_save(txn_self, *args, **kwargs):
            counter["n"] += 1
            if counter["n"] == 2:
                raise DatabaseError("simulated GW DB failure on row 2")
            return orig_save(txn_self, *args, **kwargs)

        with patch.object(GatewayTransaction, "save", _crash_second_save):
            with self.assertRaises(DatabaseError):
                self._upload_csv(csv_two, filename="gw_crash.csv")

        self.assertEqual(GatewayTransaction.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="GATEWAY_TRANSACTION_CREATED").count(), 0)
        failed_batch = ImportBatch.objects.get(file_name="gw_crash.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        retry_res = self._upload_csv(csv_two, filename="gw_crash.csv")
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(GatewayTransaction.objects.count(), 2)
        self.assertEqual(ImportBatch.objects.filter(file_name="gw_crash.csv").count(), 2)

        # 3. Row AuditLog failure rolls back entire batch
        csv_row_audit = "\n".join(
            [
                self.CSV_HEADER,
                "GW-AUD-1,ORD-GW-AUD-1,100.00,INR,SUCCESS,2026-12-01T10:30:00Z",
                "GW-AUD-2,ORD-GW-AUD-2,110.00,INR,SUCCESS,2026-12-01T10:35:00Z",
            ]
        )
        created_counter = {"n": 0}

        def _fail_second_row_audit(**kwargs):
            if kwargs.get("action") == "GATEWAY_TRANSACTION_CREATED":
                created_counter["n"] += 1
                if created_counter["n"] == 2:
                    raise RuntimeError("simulated GW row AuditLog failure")
            return orig_audit_create(**kwargs)

        with patch("apps.users.audit_services.AuditLog.objects.create", side_effect=_fail_second_row_audit):
            with self.assertRaises(RuntimeError):
                self._upload_csv(csv_row_audit, filename="gw_row_audit_fail.csv")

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
                self._upload_csv(csv_end_audit, filename="gw_end_audit_fail.csv")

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

        def _measure_gw_upload(csv_text: str, fname: str) -> tuple[int, dict[str, int]]:
            with CaptureQueriesContext(connection) as ctx:
                res = self._upload_csv(csv_text, filename=fname)
            self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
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
                chunk_res = self._upload_csv("\n".join(chunk_rows), filename="gw_chunk2.csv")
        self.assertEqual(chunk_res.status_code, status.HTTP_201_CREATED)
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
        with CaptureQueriesContext(connection) as mixed_ctx:
            mixed_res = self._upload_csv(mixed_csv, filename="gw_oversized_mixed.csv")

        self.assertEqual(mixed_res.status_code, status.HTTP_201_CREATED, mixed_res.data)
        self.assertEqual(mixed_res.data["successful_records"], 2)
        self.assertEqual(mixed_res.data["failed_records"], 2)
        self.assertTrue(any("must not exceed 100 characters." in e["error"] for e in mixed_res.data["errors"]))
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
            all_bad_res = self._upload_csv(all_oversized_csv, filename="gw_all_oversized.csv")

        self.assertEqual(all_bad_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(all_bad_res.data["failed_records"], 2)
        self.assertTrue(all("must not exceed 100 characters." in e["error"] for e in all_bad_res.data["errors"]))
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

        with patch(
            "apps.payments.gateway_import_services._fetch_existing_field_values",
            return_value=set(),
        ):
            res = self.client.post(self.upload_url, {"file": uploaded}, format="multipart")

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        self.assertEqual(res.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(res.data["successful_records"], 2)
        self.assertEqual(res.data["failed_records"], 2)
        self.assertEqual(res.data["transactions_created"], 2)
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

        uploaded = SimpleUploadedFile("paused_gw.csv", csv_body.encode("utf-8"), content_type="text/csv")
        with patch(
            "apps.payments.transaction_import_services.ImportBatch.objects.select_for_update",
            side_effect=_paused_select_for_update,
        ):
            res = self.client.post(self.upload_url, {"file": uploaded}, format="multipart")

        self.assertIsNone(hook_state["thread_error"])
        self.assertEqual(hook_state["recovery_status"], status.HTTP_200_OK)
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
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
        self.assertEqual(bus_res.status_code, status.HTTP_201_CREATED, bus_res.data)

        gw_csv = "\n".join(
            [
                self.CSV_HEADER,
                "GW-REC-E2E-2,ORD-GW-REC-1,100.00,INR,SUCCESS,2026-12-01T10:31:00Z",
            ]
        )
        gw_upload = SimpleUploadedFile("e2e_rec_gw.csv", gw_csv.encode("utf-8"), content_type="text/csv")
        gw_res = self.client.post(self.upload_url, {"file": gw_upload}, format="multipart")
        self.assertEqual(gw_res.status_code, status.HTTP_201_CREATED, gw_res.data)
        self.assertTrue(gw_res.data["is_eligible_for_reconciliation"])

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
