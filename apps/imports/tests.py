"""Automated tests for ImportBatch, shared CSV/financial validators, and batch APIs."""

import hashlib
import io
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import path, reverse
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APITestCase
from rest_framework.views import APIView

from apps.imports.admin import ImportBatchAdmin
from apps.imports.models import ImportBatch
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

        # Filter by source_type and import_status
        filtered = self.client.get(
            reverse("import-batch-list"),
            {"source_type": "GATEWAY", "import_status": "COMPLETED"},
        )
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(filtered.data["count"], 1)
        self.assertEqual(filtered.data["results"][0]["id"], self.batch_partial.id)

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
