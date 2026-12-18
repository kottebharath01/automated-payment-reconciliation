"""Comprehensive PostgreSQL integration, accuracy, timezone, RBAC, and query tests for reports."""

from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APITransactionTestCase

from apps.exceptions.services import AUDIT_ACTION_REOPENED, EXCEPTION_AUDIT_ENTITY_TYPE
from apps.imports.models import ImportBatch
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.reports.services import (
    get_exception_summary_report,
    get_financial_summary_report,
    get_import_summary_report,
    get_reconciliation_summary_report,
)
from apps.users.audit_services import record_audit_log
from apps.users.models import AuditLog, User

KOLKATA_TZ = ZoneInfo("Asia/Kolkata")


class ReportsAPITests(APITransactionTestCase):
    """Phase 8 test suite verifying formulas, currency isolation, snapshots, dates, RBAC, and SQL counts."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            username="rpt_admin",
            email="rpt_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="rpt_finance",
            email="rpt_finance@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_admin = User.objects.create_user(
            username="rpt_inactive_admin",
            email="rpt_inactive_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
            is_active=False,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.finance_token = Token.objects.create(user=self.finance)

        self.admin_client = APIClient()
        self.admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        self.finance_client = APIClient()
        self.finance_client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")

        self.recon_url = reverse("report-reconciliation-summary")
        self.financial_url = reverse("report-financial-summary")
        self.exception_url = reverse("report-exception-summary")
        self.import_url = reverse("report-import-summary")

    def _create_batch(
        self,
        *,
        source_type: str,
        import_status: str = ImportBatch.ImportStatus.COMPLETED,
        total_records: int = 1,
        successful_records: int = 1,
        failed_records: int = 0,
        suffix: str = "1",
    ) -> ImportBatch:
        return ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=source_type,
            file_name=f"{source_type.lower()}_{suffix}.csv",
            file_hash=hashlib.sha256(f"{source_type}-{suffix}".encode()).hexdigest(),
            import_status=import_status,
            total_records=total_records,
            successful_records=successful_records,
            failed_records=failed_records,
        )

    def test_empty_datasets_all_reports_return_clean_zeros(self) -> None:
        """All 4 report endpoints handle empty database cleanly with zero counts and '0.00' strings."""
        recon_res = self.admin_client.get(self.recon_url)
        self.assertEqual(recon_res.status_code, status.HTTP_200_OK)
        self.assertEqual(recon_res.data["runs"]["total_runs"], 0)
        self.assertIsNone(recon_res.data["results"]["scope_run_id"])
        self.assertEqual(recon_res.data["results"]["fully_matched_orders"], 0)

        fin_res = self.finance_client.get(self.financial_url)
        self.assertEqual(fin_res.status_code, status.HTTP_200_OK)
        for curr in ("INR", "USD"):
            curr_src = fin_res.data["source_totals"]["currencies"][curr]
            self.assertEqual(curr_src["business_transactions"]["total_amount"], "0.00")
            self.assertEqual(curr_src["gateway_transactions"]["total_amount"], "0.00")
            self.assertEqual(curr_src["bank_settlements"]["net_amount"], "0.00")
            self.assertEqual(curr_src["same_currency_settlement_items"]["total_item_amount"], "0.00")
            curr_diff = fin_res.data["reconciliation_differences"]["currencies"][curr]
            self.assertEqual(curr_diff["stage1_payment"]["net_signed_difference"], "0.00")
            self.assertEqual(curr_diff["stage1_payment"]["sum_absolute_differences"], "0.00")
            self.assertEqual(curr_diff["stage2_order_settlement"]["excluded_currency_mismatch_count"], 0)
            self.assertEqual(curr_diff["stage2_settlement_gross"]["sum_absolute_differences"], "0.00")

        exc_res = self.admin_client.get(self.exception_url)
        self.assertEqual(exc_res.status_code, status.HTTP_200_OK)
        self.assertIsNone(exc_res.data["scope_run_id"])
        self.assertEqual(exc_res.data["totals"]["total_exceptions"], 0)
        self.assertEqual(exc_res.data["resolution_statistics"]["resolution_rate_percent"], "0.00")
        self.assertIsNone(exc_res.data["resolution_statistics"]["avg_resolution_seconds"])
        self.assertEqual(exc_res.data["by_mismatch_reason"], [])

        imp_res = self.finance_client.get(self.import_url)
        self.assertEqual(imp_res.status_code, status.HTTP_200_OK)
        self.assertEqual(imp_res.data["batches"]["total_batches"], 0)
        self.assertEqual(imp_res.data["duplicate_rejection_events"]["duplicate_upload_rejections"], 0)

    def test_authentication_and_role_permissions_api_and_services(self) -> None:
        """Unauthenticated -> 401; inactive or VIEWER -> 403; active ADMIN & FINANCE -> 200."""
        anon = APIClient()
        for url in (self.recon_url, self.financial_url, self.exception_url, self.import_url):
            self.assertEqual(anon.get(url).status_code, status.HTTP_401_UNAUTHORIZED)

        inactive_client = APIClient()
        inactive_client.force_authenticate(user=self.inactive_admin)
        viewer = SimpleNamespace(
            id=999111,
            username="rpt_viewer",
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
        )
        viewer_client = APIClient()
        viewer_client.force_authenticate(user=viewer)

        for bad_client in (inactive_client, viewer_client):
            for url in (self.recon_url, self.financial_url, self.exception_url, self.import_url):
                self.assertEqual(bad_client.get(url).status_code, status.HTTP_403_FORBIDDEN)

        for good_client in (self.admin_client, self.finance_client):
            for url in (self.recon_url, self.financial_url, self.exception_url, self.import_url):
                self.assertEqual(good_client.get(url).status_code, status.HTTP_200_OK)

        # Direct service-layer authorization checks
        to_deactivate = User.objects.create_user(
            username="rpt_stale_inactive",
            email="rpt_stale_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_inactive = User.objects.get(pk=to_deactivate.pk)
        User.objects.filter(pk=to_deactivate.pk).update(is_active=False)

        to_delete = User.objects.create_user(
            username="rpt_deleted_actor",
            email="rpt_deleted_actor@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        stale_deleted = User.objects.get(pk=to_delete.pk)
        to_delete.delete()

        unsaved_actor = User(
            username="rpt_unsaved_actor",
            email="rpt_unsaved_actor@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_admin = SimpleNamespace(
            id=self.admin.id,
            pk=self.admin.pk,
            username=self.admin.username,
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
        )
        report_services = (
            get_reconciliation_summary_report,
            get_financial_summary_report,
            get_exception_summary_report,
            get_import_summary_report,
        )
        domain_tables = (
            "reconciliation_runs",
            "reconciliation_results",
            "import_batches",
            "business_transactions",
            "gateway_transactions",
            "bank_settlements",
            "bank_settlement_items",
            "audit_logs",
        )

        # Active ADMIN & FINANCE succeed directly at the service layer
        for good_user in (self.admin, self.finance):
            for svc in report_services:
                payload = svc(user=good_user)
                self.assertIn("filters", payload)

        # Invalid, inactive, stale, deleted, unsaved, and spoofed actors fail without report queries
        for bad_user in (
            None,
            AnonymousUser(),
            self.inactive_admin,
            stale_inactive,
            stale_deleted,
            unsaved_actor,
            viewer,
            spoofed_admin,
        ):
            for svc in report_services:
                with CaptureQueriesContext(connection) as ctx:
                    with self.assertRaises(PermissionDenied):
                        svc(user=bad_user)
                for q in ctx:
                    for table in domain_tables:
                        self.assertNotIn(f'"{table}"', q["sql"])

        # Persisted non-ADMIN/non-FINANCE (e.g., VIEWER) role rejected without executing report queries
        viewer_db_record = User(
            pk=self.finance.pk,
            username="rpt_db_viewer",
            email="rpt_db_viewer@example.com",
            role="VIEWER",
            is_active=True,
        )
        with patch("apps.users.permissions.User.objects.filter") as mock_filter:
            mock_filter.return_value.first.return_value = viewer_db_record
            for svc in report_services:
                with CaptureQueriesContext(connection) as ctx:
                    with self.assertRaises(PermissionDenied):
                        svc(user=self.finance)
                for q in ctx:
                    for table in domain_tables:
                        self.assertNotIn(f'"{table}"', q["sql"])

    def test_reconciliation_summary_formulas_runs_and_rerun_deduplication(self) -> None:
        """
        Verify distinct match categories (excluding NOT_CHECKED & SETTLEMENT_GROSS from
        fully_matched_orders), latest COMPLETED default selection, rerun deduplication,
        and 400/404 explicit run guards.
        """
        now = dj_timezone.now()
        old_completed = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"rpt-old-run").hexdigest(),
            total_records=1,
            matched_count=1,
            mismatched_count=0,
            triggered_by=self.admin,
            completed_at=now - timedelta(hours=2),
        )
        # Seed result inside old run to confirm default report does NOT double-count historical reruns.
        ReconciliationResult.objects.create(
            reconciliation_run=old_completed,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-OLD-RERUN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
        )

        latest_completed = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"rpt-latest-run").hexdigest(),
            is_rerun=True,
            has_partial_bank_import=True,
            total_records=12,
            matched_count=4,
            mismatched_count=8,
            triggered_by=self.admin,
            completed_at=now - timedelta(hours=1),
        )
        running_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(b"rpt-running-run").hexdigest(),
            triggered_by=self.admin,
        )
        failed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"rpt-failed-run").hexdigest(),
            error_message="Simulated failure",
            triggered_by=self.admin,
            completed_at=now,
        )

        bank_batch = self._create_batch(source_type=ImportBatch.SourceType.BANK, suffix="rec-sum")
        stl_a = BankSettlement.objects.create(
            settlement_reference="STL-RS-1",
            settlement_date=date(2026, 11, 30),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        stl_b = BankSettlement.objects.create(
            settlement_reference="STL-RS-2",
            settlement_date=date(2026, 11, 30),
            currency="INR",
            gross_amount=Decimal("200.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("200.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        stl_c = BankSettlement.objects.create(
            settlement_reference="STL-RS-3",
            settlement_date=date(2026, 11, 30),
            currency="USD",
            gross_amount=Decimal("50.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("50.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )

        OrderType = ReconciliationResult.RecordType.ORDER_TRANSACTION
        GrossType = ReconciliationResult.RecordType.SETTLEMENT_GROSS
        Pay = ReconciliationResult.PaymentMatchStatus
        Stl = ReconciliationResult.SettlementMatchStatus
        Rev = ReconciliationResult.ReviewStatus

        # 2 fully matched orders (MATCHED + INCLUDED)
        for i in (1, 2):
            ReconciliationResult.objects.create(
                reconciliation_run=latest_completed,
                record_type=OrderType,
                order_id=f"ORD-FM-{i}",
                payment_match_status=Pay.MATCHED,
                settlement_match_status=Stl.INCLUDED,
                review_status=Rev.NOT_REQUIRED,
            )
        # 1 NOT_CHECKED matched order (NOT fully_matched_orders!)
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-NC-1",
            payment_match_status=Pay.MATCHED,
            settlement_match_status=Stl.NOT_CHECKED,
            review_status=Rev.NOT_REQUIRED,
        )
        # 3 payment mismatches (AMOUNT, STATUS, CURRENCY)
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-PM-1",
            payment_match_status=Pay.AMOUNT_MISMATCH,
            settlement_match_status=Stl.INCLUDED,
            review_status=Rev.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-PM-2",
            payment_match_status=Pay.STATUS_MISMATCH,
            settlement_match_status=Stl.NOT_CHECKED,
            review_status=Rev.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-PM-3",
            payment_match_status=Pay.CURRENCY_MISMATCH,
            settlement_match_status=Stl.NOT_CHECKED,
            review_status=Rev.OPEN,
        )
        # Missing business & missing gateway
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-MB-1",
            payment_match_status=Pay.MISSING_IN_BUSINESS,
            settlement_match_status=Stl.NOT_CHECKED,
            review_status=Rev.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-MG-1",
            payment_match_status=Pay.MISSING_IN_GATEWAY,
            settlement_match_status=Stl.NOT_CHECKED,
            review_status=Rev.OPEN,
        )
        # Stage 2 order mismatches (payment MATCHED in Stage 1, failed Stage 2)
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-S2-MISS",
            payment_match_status=Pay.MATCHED,
            settlement_match_status=Stl.MISSING_FROM_SETTLEMENT,
            review_status=Rev.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=OrderType,
            order_id="ORD-S2-AMT",
            payment_match_status=Pay.MATCHED,
            settlement_match_status=Stl.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=Rev.OPEN,
        )
        # Clean & mismatched SETTLEMENT_GROSS records (NOT counted in matched_payment_transactions!)
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=GrossType,
            bank_settlement=stl_a,
            payment_match_status=None,
            settlement_match_status=Stl.INCLUDED,
            review_status=Rev.NOT_REQUIRED,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=GrossType,
            bank_settlement=stl_b,
            payment_match_status=None,
            settlement_match_status=Stl.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=Rev.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_completed,
            record_type=GrossType,
            bank_settlement=stl_c,
            payment_match_status=None,
            settlement_match_status=Stl.SETTLEMENT_CURRENCY_MISMATCH,
            review_status=Rev.OPEN,
        )

        # Default picks latest COMPLETED run cleanly
        res = self.finance_client.get(self.recon_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.data["runs"],
            {
                "total_runs": 4,
                "completed_runs": 2,
                "running_runs": 1,
                "failed_runs": 1,
                "rerun_count": 1,
                "partial_import_runs": 1,
            },
        )
        self.assertEqual(
            res.data["results"],
            {
                "scope_run_id": latest_completed.id,
                "scope_run_status": "COMPLETED",
                "total_results": 13,
                "fully_matched_orders": 2,
                "payment_matched_settlement_not_checked": 1,
                "matched_payment_transactions": 5,  # 2 INCLUDED + 1 NOT_CHECKED + 1 MISSING_FROM_SETTLEMENT + 1 STL_AMT
                "payment_mismatches": 3,
                "missing_business_transactions": 1,
                "missing_gateway_transactions": 1,
                "missing_from_settlement": 1,
                "order_settlement_mismatches": 1,
                "clean_settlement_gross_records": 1,
                "settlement_gross_mismatches": 2,
            },
        )

        # Explicit older COMPLETED run
        old_res = self.admin_client.get(
            self.recon_url,
            {"reconciliation_run": old_completed.id},
        )
        self.assertEqual(old_res.status_code, status.HTTP_200_OK)
        self.assertEqual(old_res.data["results"]["scope_run_id"], old_completed.id)
        self.assertEqual(old_res.data["results"]["fully_matched_orders"], 1)

        # Filtered by record_type=SETTLEMENT_GROSS
        gross_res = self.admin_client.get(self.recon_url, {"record_type": "SETTLEMENT_GROSS"})
        self.assertEqual(gross_res.status_code, status.HTTP_200_OK)
        self.assertEqual(gross_res.data["results"]["total_results"], 3)
        self.assertEqual(gross_res.data["results"]["clean_settlement_gross_records"], 1)
        self.assertEqual(gross_res.data["results"]["settlement_gross_mismatches"], 2)
        self.assertEqual(gross_res.data["results"]["fully_matched_orders"], 0)

        # Non-COMPLETED runs -> 400; missing run -> 404
        for bad_run in (running_run.id, failed_run.id):
            bad_res = self.admin_client.get(self.recon_url, {"reconciliation_run": bad_run})
            self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.admin_client.get(self.recon_url, {"reconciliation_run": 99999999}).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_financial_summary_currency_isolation_signed_abs_multi_settlement_and_snapshot(self) -> None:
        """
        Verify strict INR/USD separation, zero multi-settlement double counting, signed & absolute
        variance sums, currency-side exclusion counts, and explicit snapshot isolation.
        """
        dt = datetime(2026, 11, 20, 12, 0, tzinfo=KOLKATA_TZ)
        bus_batch = self._create_batch(source_type=ImportBatch.SourceType.BUSINESS, suffix="fin-bus")
        gw_batch = self._create_batch(source_type=ImportBatch.SourceType.GATEWAY, suffix="fin-gw")
        bank_batch = self._create_batch(source_type=ImportBatch.SourceType.BANK, suffix="fin-bank")

        # INR transactions inside snapshot
        bus_inr_1 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-FIN-1",
            order_id="ORD-FIN-1",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        # Gateway txn linked to TWO settlements (must NOT be double-counted!)
        gw_inr_1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FIN-1",
            order_id="ORD-FIN-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        bus_inr_2 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-FIN-2",
            order_id="ORD-FIN-2",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        gw_inr_2 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FIN-2",
            order_id="ORD-FIN-2",
            amount=Decimal("150.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )

        # USD transactions + cross-currency INR gateway under USD settlement
        bus_usd = BusinessTransaction.objects.create(
            business_transaction_id="BUS-FIN-USD",
            order_id="ORD-FIN-USD",
            amount=Decimal("75.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        gw_usd = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FIN-USD",
            order_id="ORD-FIN-USD",
            amount=Decimal("75.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        # Extra INR gateway settled inside USD bank settlement to test cross-currency exclusion
        gw_cross = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-FIN-CROSS",
            order_id="ORD-FIN-CROSS",
            amount=Decimal("30.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )

        stl_inr_1 = BankSettlement.objects.create(
            settlement_reference="STL-FIN-INR-1",
            settlement_date=date(2026, 11, 20),
            currency="INR",
            gross_amount=Decimal("60.00"),
            fee_amount=Decimal("5.00"),
            refund_amount=Decimal("2.00"),
            adjustment_amount=Decimal("-1.00"),
            net_amount=Decimal("52.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        stl_inr_2 = BankSettlement.objects.create(
            settlement_reference="STL-FIN-INR-2",
            settlement_date=date(2026, 11, 20),
            currency="INR",
            gross_amount=Decimal("200.00"),
            fee_amount=Decimal("10.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("190.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        stl_usd = BankSettlement.objects.create(
            settlement_reference="STL-FIN-USD-1",
            settlement_date=date(2026, 11, 20),
            currency="USD",
            gross_amount=Decimal("75.00"),
            fee_amount=Decimal("2.50"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("72.50"),
            import_batch=bank_batch,
            created_by=self.finance,
        )

        # Two INR settlement items referencing the same gw_inr_1 (60 + 40 = 100) + gw_inr_2 (140)
        item_1 = BankSettlementItem.objects.create(
            settlement=stl_inr_1,
            gateway_transaction=gw_inr_1,
            item_amount=Decimal("60.00"),
            row_number=2,
        )
        item_2 = BankSettlementItem.objects.create(
            settlement=stl_inr_2,
            gateway_transaction=gw_inr_1,
            item_amount=Decimal("40.00"),
            row_number=2,
        )
        item_3 = BankSettlementItem.objects.create(
            settlement=stl_inr_2,
            gateway_transaction=gw_inr_2,
            item_amount=Decimal("140.00"),
            row_number=3,
        )
        item_usd = BankSettlementItem.objects.create(
            settlement=stl_usd,
            gateway_transaction=gw_usd,
            item_amount=Decimal("75.00"),
            row_number=2,
        )
        # Cross-currency item (INR gateway in USD settlement) -> excluded from same_currency_settlement_items!
        item_cross = BankSettlementItem.objects.create(
            settlement=stl_usd,
            gateway_transaction=gw_cross,
            item_amount=Decimal("30.00"),
            row_number=3,
        )

        snapshot_scope = {
            "business_transaction_ids": [bus_inr_1.id, bus_inr_2.id, bus_usd.id],
            "gateway_transaction_ids": [gw_inr_1.id, gw_inr_2.id, gw_usd.id, gw_cross.id],
            "bank_settlement_ids": [stl_inr_1.id, stl_inr_2.id, stl_usd.id],
            "bank_settlement_item_ids": [item_1.id, item_2.id, item_3.id, item_usd.id, item_cross.id],
        }
        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"rpt-fin-run").hexdigest(),
            snapshot_scope=snapshot_scope,
            total_records=5,
            matched_count=1,
            mismatched_count=4,
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )

        # Stage 1 offsetting diffs: +100.00 and -100.00 -> net="0.00", abs="200.00"
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-FIN-1",
            business_transaction=bus_inr_1,
            gateway_transaction=gw_inr_1,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("200.00"),
            business_currency="INR",
            gateway_amount=Decimal("100.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("100.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("100.00"),
            stage2_amount_difference=Decimal("0.00"),
            amount_difference=Decimal("100.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-FIN-2",
            business_transaction=bus_inr_2,
            gateway_transaction=gw_inr_2,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("50.00"),
            business_currency="INR",
            gateway_amount=Decimal("150.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("140.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("-100.00"),
            stage2_amount_difference=Decimal("10.00"),
            amount_difference=Decimal("-100.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # Stage 2 cross-currency mismatch (INR gateway vs USD settlement)
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-FIN-CROSS",
            gateway_transaction=gw_cross,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
            gateway_amount=Decimal("30.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("30.00"),
            settlement_currency="USD",
            stage1_amount_difference=None,
            stage2_amount_difference=None,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # SETTLEMENT_GROSS diff: stl_inr_2 gross=200 vs items=180 => +20.00
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_inr_2,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_item_amount=Decimal("180.00"),
            settlement_currency="INR",
            stage2_amount_difference=Decimal("20.00"),
            amount_difference=Decimal("20.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # SETTLEMENT_GROSS cross-currency mismatch on stl_usd
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_usd,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
            settlement_currency="USD",
            stage2_amount_difference=None,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )

        # Create newer transaction AFTER run snapshot to prove explicit run respects snapshot_scope!
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-POST-SNAP",
            order_id="ORD-POST-SNAP",
            amount=Decimal("999.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt + timedelta(days=1),
            import_batch=bus_batch,
            created_by=self.finance,
        )

        # 1. Explicit run query must strictly respect snapshot_scope (excludes BUS-POST-SNAP 999.00!)
        snap_res = self.admin_client.get(self.financial_url, {"reconciliation_run": run.id})
        self.assertEqual(snap_res.status_code, status.HTTP_200_OK)
        self.assertEqual(snap_res.data["source_totals"]["scope_mode"], "explicit_run_snapshot")
        self.assertEqual(snap_res.data["source_totals"]["scope_run_id"], run.id)

        inr_src = snap_res.data["source_totals"]["currencies"]["INR"]
        self.assertEqual(inr_src["business_transactions"], {"count": 2, "total_amount": "250.00"})
        # gw_inr_1 (100) + gw_inr_2 (150) + gw_cross (30) = 280.00 (no double-count of gw_inr_1!)
        self.assertEqual(inr_src["gateway_transactions"], {"count": 3, "total_amount": "280.00"})
        self.assertEqual(
            inr_src["bank_settlements"],
            {
                "count": 2,
                "gross_amount": "260.00",
                "fee_amount": "15.00",
                "refund_amount": "2.00",
                "adjustment_amount": "-1.00",
                "net_amount": "242.00",
            },
        )
        self.assertEqual(
            inr_src["same_currency_settlement_items"],
            {"item_count": 3, "total_item_amount": "240.00"},
        )

        usd_src = snap_res.data["source_totals"]["currencies"]["USD"]
        self.assertEqual(usd_src["business_transactions"], {"count": 1, "total_amount": "75.00"})
        self.assertEqual(usd_src["gateway_transactions"], {"count": 1, "total_amount": "75.00"})
        self.assertEqual(usd_src["same_currency_settlement_items"], {"item_count": 1, "total_item_amount": "75.00"})

        # Check differences & currency-side exclusion counts
        inr_diff = snap_res.data["reconciliation_differences"]["currencies"]["INR"]
        self.assertEqual(inr_diff["stage1_payment"]["net_signed_difference"], "0.00")
        self.assertEqual(inr_diff["stage1_payment"]["sum_absolute_differences"], "200.00")
        self.assertEqual(inr_diff["stage2_order_settlement"]["net_signed_difference"], "10.00")
        self.assertEqual(inr_diff["stage2_order_settlement"]["sum_absolute_differences"], "10.00")
        self.assertEqual(inr_diff["stage2_order_settlement"]["excluded_currency_mismatch_count"], 1)
        self.assertEqual(inr_diff["stage2_settlement_gross"]["net_signed_difference"], "20.00")

        usd_diff = snap_res.data["reconciliation_differences"]["currencies"]["USD"]
        # Cross-currency INR->USD mismatch increments USD currency-side count as well!
        self.assertEqual(usd_diff["stage2_order_settlement"]["excluded_currency_mismatch_count"], 1)
        self.assertEqual(usd_diff["stage2_settlement_gross"]["excluded_currency_mismatch_count"], 1)

        # 2. Unscoped query includes newer BUS-POST-SNAP (250 + 999 = 1249.00)
        unscoped = self.admin_client.get(self.financial_url)
        self.assertEqual(unscoped.status_code, status.HTTP_200_OK)
        self.assertEqual(unscoped.data["source_totals"]["scope_mode"], "all_source_records")
        self.assertEqual(
            unscoped.data["source_totals"]["currencies"]["INR"]["business_transactions"],
            {"count": 3, "total_amount": "1249.00"},
        )

        # 3. Currency filter returns only selected currency block
        usd_only = self.finance_client.get(self.financial_url, {"currency": "USD"})
        self.assertEqual(usd_only.status_code, status.HTTP_200_OK)
        self.assertEqual(set(usd_only.data["source_totals"]["currencies"].keys()), {"USD"})
        self.assertEqual(set(usd_only.data["reconciliation_differences"]["currencies"].keys()), {"USD"})

        # 4. RUNNING/FAILED run with valid snapshot_scope is allowed on financial-summary
        failed_with_scope = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"rpt-fin-failed-snap").hexdigest(),
            snapshot_scope={"business_transaction_ids": [bus_usd.id]},
            error_message="Stopped early",
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )
        failed_fin = self.admin_client.get(
            self.financial_url,
            {"reconciliation_run": failed_with_scope.id},
        )
        self.assertEqual(failed_fin.status_code, status.HTTP_200_OK)
        self.assertEqual(
            failed_fin.data["source_totals"]["currencies"]["USD"]["business_transactions"]["total_amount"],
            "75.00",
        )
        self.assertEqual(
            failed_fin.data["source_totals"]["currencies"]["INR"]["business_transactions"]["total_amount"],
            "0.00",
        )
        self.assertEqual(
            failed_fin.data["reconciliation_differences"]["currencies"]["USD"]["stage1_payment"]["net_signed_difference"],
            "0.00",
        )
        self.assertEqual(
            self.admin_client.get(self.financial_url, {"reconciliation_run": 99999999}).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_exception_summary_workflow_stats_timings_and_reasons(self) -> None:
        """Verify workflow counts, exact JSONB reason tally, Decimal resolution durations, and audit reopens."""
        base_dt = datetime(2026, 11, 25, 10, 0, tzinfo=KOLKATA_TZ)
        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"rpt-exc-run").hexdigest(),
            total_records=5,
            matched_count=1,
            mismatched_count=4,
            triggered_by=self.admin,
            completed_at=base_dt,
        )
        running_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(b"rpt-exc-running").hexdigest(),
            triggered_by=self.admin,
        )

        # Clean NOT_REQUIRED row (must be excluded)
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-ES-CLEAN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
        )
        exc_open = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-ES-OPEN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            mismatch_reasons=["Reason A", "Reason B"],
        )
        ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-ES-INV",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.STATUS_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
            investigated_by=self.finance,
            investigated_at=base_dt + timedelta(minutes=10),
            investigation_notes="Active review",
            resolved_by=self.admin,
            resolved_at=base_dt + timedelta(minutes=20),
            resolution_notes="Prior resolved",
            reopened_by=self.finance,
            reopened_at=base_dt + timedelta(minutes=30),
            reopen_reason="Reopened check",
            mismatch_reasons=["Reason A"],
        )
        exc_res_1 = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-ES-RES1",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.finance,
            investigated_at=base_dt + timedelta(minutes=5),
            investigation_notes="Checked 1",
            resolved_by=self.admin,
            resolved_at=base_dt + timedelta(seconds=120),
            resolution_notes="Resolved in 120s",
            mismatch_reasons=["Reason A", "Reason C"],
        )
        exc_res_2 = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-ES-RES2",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.finance,
            investigated_at=base_dt + timedelta(minutes=5),
            investigation_notes="Checked 2",
            resolved_by=self.admin,
            resolved_at=base_dt + timedelta(seconds=300),
            resolution_notes="Resolved in 300s",
            reopened_by=self.admin,
            reopened_at=base_dt + timedelta(seconds=200),
            reopen_reason="Reopened earlier",
            mismatch_reasons=["Reason B"],
        )
        # Pin exact created_at values so DurationField math is deterministic (120s and 300s -> avg 210s)
        ReconciliationResult.objects.filter(
            id__in=[exc_open.id, exc_res_1.id, exc_res_2.id]
        ).update(created_at=base_dt)

        # Record 3 historical EXCEPTION_REOPENED audit events across 2 exceptions
        for target_id in (exc_res_2.id, exc_res_2.id):
            record_audit_log(
                user=self.admin,
                action=AUDIT_ACTION_REOPENED,
                entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
                entity_id=str(target_id),
                description="Reopen history event",
            )
        record_audit_log(
            user=self.finance,
            action=AUDIT_ACTION_REOPENED,
            entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
            entity_id=str(exc_open.id),
            description="Ignored on CLOSED" if False else "Reopen history event",
        )

        res = self.admin_client.get(self.exception_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["scope_run_id"], run.id)
        self.assertEqual(
            res.data["totals"],
            {
                "total_exceptions": 4,
                "open_count": 1,
                "investigating_count": 1,
                "resolved_count": 2,
                "has_reopen_history_count": 2,
                "currently_reopened_count": 1,
                "audit_reopen_events_count": 3,
            },
        )
        self.assertEqual(
            res.data["resolution_statistics"],
            {
                "resolution_rate_percent": "50.00",
                "resolved_sample_count": 2,
                "avg_resolution_seconds": "210.00",
                "min_resolution_seconds": "120.00",
                "max_resolution_seconds": "300.00",
            },
        )
        self.assertEqual(
            res.data["by_mismatch_reason"],
            [
                {"reason": "Reason A", "count": 3},
                {"reason": "Reason B", "count": 2},
                {"reason": "Reason C", "count": 1},
            ],
        )

        # Exact JSONB mismatch_reason filter vs substring
        exact_res = self.finance_client.get(self.exception_url, {"mismatch_reason": "Reason B"})
        self.assertEqual(exact_res.data["totals"]["total_exceptions"], 2)
        sub_res = self.finance_client.get(self.exception_url, {"mismatch_reason": "Reason"})
        self.assertEqual(sub_res.data["totals"]["total_exceptions"], 0)

        # review_status=OPEN returns null durations cleanly when 0 resolved match
        open_only = self.finance_client.get(self.exception_url, {"review_status": "OPEN"})
        self.assertEqual(open_only.status_code, status.HTTP_200_OK)
        self.assertIsNone(open_only.data["resolution_statistics"]["avg_resolution_seconds"])

        # Reject NOT_REQUIRED review_status & non-COMPLETED run -> 400; missing run -> 404
        self.assertEqual(
            self.admin_client.get(self.exception_url, {"review_status": "NOT_REQUIRED"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.admin_client.get(self.exception_url, {"reconciliation_run": running_run.id}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.admin_client.get(self.exception_url, {"reconciliation_run": 99999999}).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_import_summary_batches_and_duplicate_audit_events(self) -> None:
        """
        Verify ImportBatch source/status counts, imported/rejected rows, AuditLog duplicate events,
        and non-silent null behavior when import_batch or import_status is supplied.
        """
        b1 = self._create_batch(
            source_type=ImportBatch.SourceType.BUSINESS,
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=10,
            successful_records=10,
            failed_records=0,
            suffix="imp1",
        )
        b2 = self._create_batch(
            source_type=ImportBatch.SourceType.BANK,
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=20,
            successful_records=15,
            failed_records=5,
            suffix="imp2",
        )
        self._create_batch(
            source_type=ImportBatch.SourceType.BANK,
            import_status=ImportBatch.ImportStatus.FAILED,
            total_records=8,
            successful_records=0,
            failed_records=8,
            suffix="imp3",
        )
        self._create_batch(
            source_type=ImportBatch.SourceType.GATEWAY,
            import_status=ImportBatch.ImportStatus.PROCESSING,
            total_records=0,
            successful_records=0,
            failed_records=0,
            suffix="imp4",
        )

        record_audit_log(
            user=self.finance,
            action="IMPORT_DUPLICATE_REJECTED",
            entity_type="IMPORT_BATCH",
            entity_id="",
            description="Dup bank upload",
            metadata={"source_type": "BANK"},
        )
        record_audit_log(
            user=self.finance,
            action="IMPORT_DUPLICATE_REJECTED",
            entity_type="IMPORT_BATCH",
            entity_id="",
            description="Dup bus upload",
            metadata={"source_type": "BUSINESS"},
        )
        record_audit_log(
            user=self.finance,
            action="BUSINESS_TRANSACTION_DUPLICATE_REJECTED",
            entity_type="BUSINESS_TRANSACTION",
            entity_id="",
            description="Dup bus txn",
            metadata={"order_id": "O1"},
        )
        record_audit_log(
            user=self.finance,
            action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED",
            entity_type="GATEWAY_TRANSACTION",
            entity_id="",
            description="Dup gw txn",
            metadata={"order_id": "O2"},
        )
        record_audit_log(
            user=self.finance,
            action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED",
            entity_type="GATEWAY_TRANSACTION",
            entity_id="",
            description="Dup gw txn 2",
            metadata={"order_id": "O3"},
        )

        res = self.admin_client.get(self.import_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.data["batches"],
            {
                "total_batches": 4,
                "queued_batches": 0,
                "completed_batches": 2,
                "processing_batches": 1,
                "failed_batches": 1,
                "partial_batches": 1,
                "total_records": 38,
                "imported_records": 25,
                "rejected_records": 13,
            },
        )
        self.assertEqual(res.data["by_source_type"]["BANK"]["partial_batches"], 1)
        self.assertEqual(res.data["by_source_type"]["BANK"]["rejected_records"], 13)
        self.assertEqual(
            res.data["duplicate_rejection_events"],
            {
                "filter_applied_note": None,
                "duplicate_upload_rejections": 2,
                "duplicate_business_transaction_rejections": 1,
                "duplicate_gateway_transaction_rejections": 2,
            },
        )

        # Filtering by source_type=BANK scopes upload dupes to BANK and zeroes BUS/GW API txn dupes
        bank_res = self.finance_client.get(self.import_url, {"source_type": "BANK"})
        self.assertEqual(bank_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            bank_res.data["duplicate_rejection_events"],
            {
                "filter_applied_note": None,
                "duplicate_upload_rejections": 1,
                "duplicate_business_transaction_rejections": 0,
                "duplicate_gateway_transaction_rejections": 0,
            },
        )

        # Filtering by import_batch or import_status must return null (NOT silent 0) + explanatory note
        for filter_params in ({"import_batch": b2.id}, {"import_status": "COMPLETED"}):
            batch_res = self.admin_client.get(self.import_url, filter_params)
            self.assertEqual(batch_res.status_code, status.HTTP_200_OK)
            dup_block = batch_res.data["duplicate_rejection_events"]
            self.assertIsNotNone(dup_block["filter_applied_note"])
            self.assertIsNone(dup_block["duplicate_upload_rejections"])
            self.assertIsNone(dup_block["duplicate_business_transaction_rejections"])
            self.assertIsNone(dup_block["duplicate_gateway_transaction_rejections"])

        self.assertEqual(
            self.admin_client.get(self.import_url, {"import_batch": b1.id}).data["batches"]["imported_records"],
            10,
        )

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_timezone_date_boundaries_and_invalid_query_params(self) -> None:
        """
        Verify YYYY-MM-DD Asia/Kolkata boundary accuracy (23:59:59 IST included; next 00:00:00 IST
        excluded) across started_at, transaction_date, settlement_date, created_at, uploaded_at,
        plus HTTP 400 rejection of malformed dates, inverted ranges, and unsupported params.
        """
        in_boundary_ist = datetime(2026, 11, 10, 23, 59, 59, tzinfo=KOLKATA_TZ)
        next_day_ist = datetime(2026, 11, 11, 0, 0, 0, tzinfo=KOLKATA_TZ)

        bus_batch = self._create_batch(source_type=ImportBatch.SourceType.BUSINESS, suffix="tz1")
        ImportBatch.objects.filter(pk=bus_batch.id).update(uploaded_at=in_boundary_ist)
        bus_batch_late = self._create_batch(source_type=ImportBatch.SourceType.BUSINESS, suffix="tz2")
        ImportBatch.objects.filter(pk=bus_batch_late.id).update(uploaded_at=next_day_ist)

        BusinessTransaction.objects.create(
            business_transaction_id="BUS-TZ-IN",
            order_id="ORD-TZ-IN",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=in_boundary_ist,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-TZ-OUT",
            order_id="ORD-TZ-OUT",
            amount=Decimal("900.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=next_day_ist,
            import_batch=bus_batch_late,
            created_by=self.finance,
        )
        bank_batch = self._create_batch(source_type=ImportBatch.SourceType.BANK, suffix="tz-b")
        ImportBatch.objects.filter(pk=bank_batch.id).update(uploaded_at=next_day_ist)
        BankSettlement.objects.create(
            settlement_reference="STL-TZ-IN",
            settlement_date=date(2026, 11, 10),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        BankSettlement.objects.create(
            settlement_reference="STL-TZ-OUT",
            settlement_date=date(2026, 11, 11),
            currency="INR",
            gross_amount=Decimal("500.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("500.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )

        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"tz-run-1").hexdigest(),
            triggered_by=self.admin,
            completed_at=in_boundary_ist,
        )
        ReconciliationRun.objects.filter(pk=run.id).update(started_at=in_boundary_ist)
        run_late = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"tz-run-2").hexdigest(),
            triggered_by=self.admin,
            completed_at=next_day_ist,
        )
        ReconciliationRun.objects.filter(pk=run_late.id).update(started_at=next_day_ist)

        exc_in = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-TZ-IN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.filter(pk=exc_in.id).update(created_at=in_boundary_ist)
        exc_out = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-TZ-OUT",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.filter(pk=exc_out.id).update(created_at=next_day_ist)

        window = {"date_from": "2026-11-10", "date_to": "2026-11-10"}
        self.assertEqual(self.admin_client.get(self.recon_url, window).data["runs"]["total_runs"], 1)
        fin = self.admin_client.get(self.financial_url, window).data["source_totals"]["currencies"]["INR"]
        self.assertEqual(fin["business_transactions"]["total_amount"], "100.00")
        self.assertEqual(fin["bank_settlements"]["gross_amount"], "100.00")
        self.assertEqual(self.admin_client.get(self.exception_url, window).data["totals"]["total_exceptions"], 1)
        self.assertEqual(self.admin_client.get(self.import_url, window).data["batches"]["total_batches"], 1)

        # Invalid dates, inverted range, invalid choices, and unsupported query params -> 400
        for url in (self.recon_url, self.financial_url, self.exception_url, self.import_url):
            for bad_params in (
                {"date_from": "2026-11-10T00:00:00Z"},
                {"date_from": "2026-02-30"},
                {"date_to": "not-a-date"},
                {"date_from": "2026-11-12", "date_to": "2026-11-10"},
                {"unsupported_param": "xyz"},
            ):
                self.assertEqual(
                    self.admin_client.get(url, bad_params).status_code,
                    status.HTTP_400_BAD_REQUEST,
                    msg=f"{url} {bad_params}",
                )

        self.assertEqual(
            self.admin_client.get(self.financial_url, {"currency": "EUR"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.admin_client.get(self.recon_url, {"reconciliation_run": "0"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.admin_client.get(self.import_url, {"source_type": "UNKNOWN"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_query_count_constant_on_large_dataset(self) -> None:
        """All 4 report endpoints run in O(1) bounded queries independent of row count."""
        dt = datetime(2026, 11, 29, 10, 0, tzinfo=KOLKATA_TZ)
        bus_batch = self._create_batch(
            source_type=ImportBatch.SourceType.BUSINESS,
            total_records=30,
            successful_records=30,
            suffix="scale-bus",
        )
        gw_batch = self._create_batch(
            source_type=ImportBatch.SourceType.GATEWAY,
            total_records=30,
            successful_records=30,
            suffix="scale-gw",
        )
        bank_batch = self._create_batch(
            source_type=ImportBatch.SourceType.BANK,
            total_records=30,
            successful_records=30,
            suffix="scale-bank",
        )

        BusinessTransaction.objects.bulk_create(
            [
                BusinessTransaction(
                    business_transaction_id=f"BUS-SC-{i}",
                    order_id=f"ORD-SC-{i}",
                    amount=Decimal("100.00"),
                    currency="INR" if i % 2 == 0 else "USD",
                    payment_status="SUCCESS",
                    transaction_date=dt,
                    import_batch=bus_batch,
                    created_by=self.finance,
                )
                for i in range(30)
            ]
        )
        gw_objs = GatewayTransaction.objects.bulk_create(
            [
                GatewayTransaction(
                    gateway_transaction_id=f"GW-SC-{i}",
                    order_id=f"ORD-SC-{i}",
                    amount=Decimal("95.00"),
                    currency="INR" if i % 2 == 0 else "USD",
                    payment_status="SUCCESS",
                    transaction_date=dt,
                    import_batch=gw_batch,
                    created_by=self.finance,
                )
                for i in range(30)
            ]
        )
        stl = BankSettlement.objects.create(
            settlement_reference="STL-SC-1",
            settlement_date=date(2026, 11, 29),
            currency="INR",
            gross_amount=Decimal("1425.00"),
            fee_amount=Decimal("15.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("1410.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        BankSettlementItem.objects.bulk_create(
            [
                BankSettlementItem(
                    settlement=stl,
                    gateway_transaction=gw,
                    item_amount=Decimal("95.00"),
                    row_number=idx + 2,
                )
                for idx, gw in enumerate(gw_objs[:15])
            ]
        )

        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"scale-run").hexdigest(),
            total_records=30,
            matched_count=10,
            mismatched_count=20,
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )
        results = ReconciliationResult.objects.bulk_create(
            [
                ReconciliationResult(
                    reconciliation_run=run,
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id=f"ORD-SC-{i}",
                    payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
                    business_currency="INR" if i % 2 == 0 else "USD",
                    gateway_currency="INR" if i % 2 == 0 else "USD",
                    settlement_currency="INR",
                    stage1_amount_difference=Decimal("5.00"),
                    stage2_amount_difference=Decimal("0.00"),
                    amount_difference=Decimal("5.00"),
                    review_status=(
                        ReconciliationResult.ReviewStatus.RESOLVED
                        if i < 10
                        else ReconciliationResult.ReviewStatus.OPEN
                    ),
                    investigated_by=self.finance if i < 10 else None,
                    investigated_at=dj_timezone.now() if i < 10 else None,
                    resolved_by=self.admin if i < 10 else None,
                    resolved_at=(dj_timezone.now() + timedelta(seconds=60)) if i < 10 else None,
                    resolution_notes="Resolved" if i < 10 else "",
                    mismatch_reasons=[f"Mismatch bucket {i % 3}"],
                )
                for i in range(30)
            ]
        )
        for idx in range(5):
            record_audit_log(
                user=self.admin,
                action=AUDIT_ACTION_REOPENED,
                entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
                entity_id=str(results[idx].id),
                description="Scale reopen audit",
            )

        # Query counts stay O(1) across 30+ objects:
        # reconciliation-summary: TokenAuth(1) + ActorAuth(1) + target_run(1) + runs_agg(1) + results_agg(1) = 5 queries
        with self.assertNumQueries(5):
            r_rec = self.admin_client.get(self.recon_url)
        self.assertEqual(r_rec.status_code, status.HTTP_200_OK)

        # financial-summary: TokenAuth(1) + ActorAuth(1) + 4 grouped source aggs + diff_run(1) + 1 combined diff_agg = 8 queries
        with self.assertNumQueries(8):
            r_fin = self.admin_client.get(self.financial_url)
        self.assertEqual(r_fin.status_code, status.HTTP_200_OK)

        # Date-filtered financial-summary also runs in exactly 8 queries
        with self.assertNumQueries(8):
            r_fin_dated = self.admin_client.get(
                self.financial_url,
                {"date_from": "2026-11-29", "date_to": "2026-11-29"},
            )
        self.assertEqual(r_fin_dated.status_code, status.HTTP_200_OK)

        # exception-summary: TokenAuth(1) + ActorAuth(1) + target_run(1) + exc_agg(1) + values_list(1) + audit_reopen_count(1) = 6 queries
        with self.assertNumQueries(6):
            r_exc = self.admin_client.get(self.exception_url)
        self.assertEqual(r_exc.status_code, status.HTTP_200_OK)

        # import-summary: TokenAuth(1) + ActorAuth(1) + ImportBatch grouped agg(1) + AuditLog dup_agg(1) = 4 queries
        with self.assertNumQueries(4):
            r_imp = self.admin_client.get(self.import_url)
        self.assertEqual(r_imp.status_code, status.HTTP_200_OK)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_exception_summary_reopen_audit_events_date_filtering(self) -> None:
        """
        Verify audit_reopen_events_count applies date_from/date_to to AuditLog.created_at
        and counts every matching EXCEPTION_REOPENED event without collapsing to distinct IDs.
        """
        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"reopen-audit-date-run").hexdigest(),
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )

        # Case A: Exception created inside 2026-11-10 IST, reopen event pinned after 2026-11-10.
        in_nov10 = datetime(2026, 11, 10, 14, 0, tzinfo=KOLKATA_TZ)
        after_nov10 = datetime(2026, 11, 11, 0, 0, 0, tzinfo=KOLKATA_TZ)

        exc_a = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-REOPEN-OUT",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.filter(pk=exc_a.id).update(created_at=in_nov10)

        ev_after = record_audit_log(
            user=self.admin,
            action=AUDIT_ACTION_REOPENED,
            entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
            entity_id=str(exc_a.id),
            description="Reopened after window",
        )
        AuditLog.objects.filter(pk=ev_after.id).update(created_at=after_nov10)

        res_a = self.admin_client.get(
            self.exception_url,
            {"date_from": "2026-11-10", "date_to": "2026-11-10"},
        )
        self.assertEqual(res_a.status_code, status.HTTP_200_OK)
        self.assertEqual(res_a.data["totals"]["total_exceptions"], 1)
        self.assertEqual(res_a.data["totals"]["audit_reopen_events_count"], 0)

        # Case B: Exception created inside 2026-11-12 IST, reopen event inside 2026-11-12 (23:59:59 IST).
        in_nov12 = datetime(2026, 11, 12, 9, 0, tzinfo=KOLKATA_TZ)
        end_nov12 = datetime(2026, 11, 12, 23, 59, 59, tzinfo=KOLKATA_TZ)
        exc_b = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-REOPEN-IN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.filter(pk=exc_b.id).update(created_at=in_nov12)
        ev_in = record_audit_log(
            user=self.finance,
            action=AUDIT_ACTION_REOPENED,
            entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
            entity_id=str(exc_b.id),
            description="Reopened inside window",
        )
        AuditLog.objects.filter(pk=ev_in.id).update(created_at=end_nov12)

        res_b = self.admin_client.get(
            self.exception_url,
            {"date_from": "2026-11-12", "date_to": "2026-11-12"},
        )
        self.assertEqual(res_b.status_code, status.HTTP_200_OK)
        self.assertEqual(res_b.data["totals"]["total_exceptions"], 1)
        self.assertEqual(res_b.data["totals"]["audit_reopen_events_count"], 1)

        # Case C: Multiple reopen events for the same exception within 2026-11-14 IST (+1 outside on Nov 15).
        in_nov14 = datetime(2026, 11, 14, 10, 0, tzinfo=KOLKATA_TZ)
        out_nov15 = datetime(2026, 11, 15, 0, 0, 0, tzinfo=KOLKATA_TZ)
        exc_c = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-REOPEN-MULTI",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.filter(pk=exc_c.id).update(created_at=in_nov14)

        for minute in (15, 30, 45):
            ev_multi = record_audit_log(
                user=self.admin,
                action=AUDIT_ACTION_REOPENED,
                entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
                entity_id=str(exc_c.id),
                description=f"Reopen cycle minute {minute}",
            )
            AuditLog.objects.filter(pk=ev_multi.id).update(
                created_at=datetime(2026, 11, 14, 11, minute, tzinfo=KOLKATA_TZ)
            )
        ev_c_out = record_audit_log(
            user=self.admin,
            action=AUDIT_ACTION_REOPENED,
            entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
            entity_id=str(exc_c.id),
            description="Reopen outside Nov 14",
        )
        AuditLog.objects.filter(pk=ev_c_out.id).update(created_at=out_nov15)

        res_c = self.admin_client.get(
            self.exception_url,
            {"date_from": "2026-11-14", "date_to": "2026-11-14"},
        )
        self.assertEqual(res_c.status_code, status.HTTP_200_OK)
        self.assertEqual(res_c.data["totals"]["total_exceptions"], 1)
        self.assertEqual(res_c.data["totals"]["audit_reopen_events_count"], 3)

        # Unfiltered across the whole run counts all 1 + 1 + 4 = 6 reopen events cleanly.
        res_all = self.admin_client.get(self.exception_url)
        self.assertEqual(res_all.status_code, status.HTTP_200_OK)
        self.assertEqual(res_all.data["totals"]["audit_reopen_events_count"], 6)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_financial_summary_date_filtering_across_differences_and_runs(self) -> None:
        """
        Verify F-05 date filtering across source_totals and reconciliation_differences:
        Coalesce(bus_date, gw_date), SETTLEMENT_GROSS settlement_date, Asia/Kolkata bounds,
        single-ended ranges, empty ranges preserving latest run metadata, explicit/non-COMPLETED
        runs, combined currency/import_batch filters, and 8-query O(1) execution.
        """
        nov10_mid = datetime(2026, 11, 10, 12, 0, 0, tzinfo=KOLKATA_TZ)
        nov10_end = datetime(2026, 11, 10, 23, 59, 59, tzinfo=KOLKATA_TZ)
        nov11_start = datetime(2026, 11, 11, 0, 0, 0, tzinfo=KOLKATA_TZ)
        nov11_after = datetime(2026, 11, 11, 0, 15, 0, tzinfo=KOLKATA_TZ)

        bus_b1 = self._create_batch(source_type=ImportBatch.SourceType.BUSINESS, suffix="f05-b1")
        bus_b2 = self._create_batch(source_type=ImportBatch.SourceType.BUSINESS, suffix="f05-b2")
        gw_batch = self._create_batch(source_type=ImportBatch.SourceType.GATEWAY, suffix="f05-gw")
        bank_batch = self._create_batch(source_type=ImportBatch.SourceType.BANK, suffix="f05-bank")

        # 1. Nov 10 end-boundary (23:59:59 IST) INR txn in bus_b1: Stage 1 +10.00, Stage 2 order +5.00
        bus_n10 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-F05-N10",
            order_id="ORD-F05-N10",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=nov10_end,
            import_batch=bus_b1,
            created_by=self.finance,
        )
        gw_n10 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F05-N10",
            order_id="ORD-F05-N10",
            amount=Decimal("90.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=nov10_end,
            import_batch=gw_batch,
            created_by=self.finance,
        )

        # 2. Cross-day order: Business on Nov 10 (23:59:59 IST), Gateway on Nov 11 (00:15:00 IST) -> Nov 10 only!
        bus_cross = BusinessTransaction.objects.create(
            business_transaction_id="BUS-F05-XDAY",
            order_id="ORD-F05-XDAY",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=nov10_end,
            import_batch=bus_b2,
            created_by=self.finance,
        )
        gw_cross = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F05-XDAY",
            order_id="ORD-F05-XDAY",
            amount=Decimal("180.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=nov11_after,
            import_batch=gw_batch,
            created_by=self.finance,
        )

        # 3. MISSING_IN_BUSINESS fallback to GatewayTransaction.transaction_date on Nov 10 (USD)
        gw_n10_usd = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F05-USD10",
            order_id="ORD-F05-USD10",
            amount=Decimal("40.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=nov10_mid,
            import_batch=gw_batch,
            created_by=self.finance,
        )

        # 4. Nov 11 start-boundary (00:00:00 IST) INR txn: Stage 1 -30.00, Stage 2 order -7.00
        bus_n11 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-F05-N11",
            order_id="ORD-F05-N11",
            amount=Decimal("120.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=nov11_start,
            import_batch=bus_b1,
            created_by=self.finance,
        )
        gw_n11 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F05-N11",
            order_id="ORD-F05-N11",
            amount=Decimal("150.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=nov11_start,
            import_batch=gw_batch,
            created_by=self.finance,
        )

        stl_n10 = BankSettlement.objects.create(
            settlement_reference="STL-F05-N10",
            settlement_date=date(2026, 11, 10),
            currency="INR",
            gross_amount=Decimal("85.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("85.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        stl_n10_usd = BankSettlement.objects.create(
            settlement_reference="STL-F05-USD10",
            settlement_date=date(2026, 11, 10),
            currency="USD",
            gross_amount=Decimal("45.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("45.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        stl_n11 = BankSettlement.objects.create(
            settlement_reference="STL-F05-N11",
            settlement_date=date(2026, 11, 11),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )

        # Older historical COMPLETED run (completed on Nov 10; later run completed on Dec 5 outside Nov 10-11)
        old_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"f05-old-run").hexdigest(),
            snapshot_scope={
                "business_transaction_ids": [bus_n10.id],
                "gateway_transaction_ids": [gw_n10.id],
                "bank_settlement_ids": [stl_n10.id],
                "bank_settlement_item_ids": [],
            },
            total_records=2,
            matched_count=0,
            mismatched_count=2,
            triggered_by=self.admin,
            completed_at=datetime(2026, 11, 10, 23, 59, 0, tzinfo=KOLKATA_TZ),
        )
        ReconciliationResult.objects.create(
            reconciliation_run=old_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-F05-N10",
            business_transaction=bus_n10,
            gateway_transaction=gw_n10,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("100.00"),
            business_currency="INR",
            gateway_amount=Decimal("90.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("90.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("99.00"),
            stage2_amount_difference=Decimal("0.00"),
            amount_difference=Decimal("99.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=old_run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_n10,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_currency="INR",
            stage2_amount_difference=Decimal("12.00"),
            amount_difference=Decimal("12.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )

        # Latest global COMPLETED run completed on Dec 5 (different month from Nov 10-11 transactions)
        latest_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"f05-latest-run").hexdigest(),
            snapshot_scope={
                "business_transaction_ids": [bus_n10.id, bus_cross.id, bus_n11.id],
                "gateway_transaction_ids": [gw_n10.id, gw_cross.id, gw_n10_usd.id, gw_n11.id],
                "bank_settlement_ids": [stl_n10.id, stl_n10_usd.id, stl_n11.id],
                "bank_settlement_item_ids": [],
            },
            total_records=7,
            matched_count=0,
            mismatched_count=7,
            triggered_by=self.admin,
            completed_at=datetime(2026, 12, 5, 10, 0, tzinfo=KOLKATA_TZ),
        )
        ReconciliationRun.objects.filter(pk=latest_run.id).update(
            started_at=datetime(2026, 12, 5, 9, 59, tzinfo=KOLKATA_TZ)
        )

        # Latest run rows:
        # Nov 10 INR ORDER_TRANSACTION #1 (bus_b1): Stage 1 +10.00, Stage 2 +5.00
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-F05-N10",
            business_transaction=bus_n10,
            gateway_transaction=gw_n10,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("100.00"),
            business_currency="INR",
            gateway_amount=Decimal("90.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("85.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("10.00"),
            stage2_amount_difference=Decimal("5.00"),
            amount_difference=Decimal("10.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # Nov 10 INR cross-day ORDER_TRANSACTION #2 (bus_b2, gw on Nov 11): Stage 1 +20.00, Stage 2 +0.00
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-F05-XDAY",
            business_transaction=bus_cross,
            gateway_transaction=gw_cross,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("200.00"),
            business_currency="INR",
            gateway_amount=Decimal("180.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("180.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("20.00"),
            stage2_amount_difference=Decimal("0.00"),
            amount_difference=Decimal("20.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # Nov 10 USD MISSING_IN_BUSINESS -> falls back to Gateway date: Stage 2 -5.00 USD
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-F05-USD10",
            business_transaction=None,
            gateway_transaction=gw_n10_usd,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            gateway_amount=Decimal("40.00"),
            gateway_currency="USD",
            settlement_item_amount=Decimal("45.00"),
            settlement_currency="USD",
            stage1_amount_difference=None,
            stage2_amount_difference=Decimal("-5.00"),
            amount_difference=Decimal("-5.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # Nov 11 INR ORDER_TRANSACTION (00:00:00 IST): Stage 1 -30.00, Stage 2 -7.00
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-F05-N11",
            business_transaction=bus_n11,
            gateway_transaction=gw_n11,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("120.00"),
            business_currency="INR",
            gateway_amount=Decimal("150.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("157.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("-30.00"),
            stage2_amount_difference=Decimal("-7.00"),
            amount_difference=Decimal("-30.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # SETTLEMENT_GROSS Nov 10 INR (+15.00), Nov 10 USD (+4.00), Nov 11 INR (-25.00)
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_n10,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_currency="INR",
            stage2_amount_difference=Decimal("15.00"),
            amount_difference=Decimal("15.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_n10_usd,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_currency="USD",
            stage2_amount_difference=Decimal("4.00"),
            amount_difference=Decimal("4.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        ReconciliationResult.objects.create(
            reconciliation_run=latest_run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_n11,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_currency="INR",
            stage2_amount_difference=Decimal("-25.00"),
            amount_difference=Decimal("-25.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )

        # A. Nov 10 only (includes 23:59:59 IST + cross-day business-date row + USD gateway fallback + Nov 10 gross)
        with self.assertNumQueries(8):
            r_nov10 = self.admin_client.get(
                self.financial_url,
                {"date_from": "2026-11-10", "date_to": "2026-11-10"},
            )
        self.assertEqual(r_nov10.status_code, status.HTTP_200_OK)
        self.assertEqual(r_nov10.data["reconciliation_differences"]["scope_mode"], "latest_completed_run")
        self.assertEqual(r_nov10.data["reconciliation_differences"]["scope_run_id"], latest_run.id)

        nov10_inr_src = r_nov10.data["source_totals"]["currencies"]["INR"]
        self.assertEqual(nov10_inr_src["business_transactions"], {"count": 2, "total_amount": "300.00"})
        # Cross-day gw_cross is on Nov 11, so Nov 10 gateway source_total is only gw_n10 (90.00)
        self.assertEqual(nov10_inr_src["gateway_transactions"], {"count": 1, "total_amount": "90.00"})
        self.assertEqual(nov10_inr_src["bank_settlements"]["gross_amount"], "85.00")

        nov10_inr_diff = r_nov10.data["reconciliation_differences"]["currencies"]["INR"]
        self.assertEqual(nov10_inr_diff["stage1_payment"]["comparable_count"], 2)
        self.assertEqual(nov10_inr_diff["stage1_payment"]["discrepancy_count"], 2)
        self.assertEqual(nov10_inr_diff["stage1_payment"]["net_signed_difference"], "30.00")
        self.assertEqual(nov10_inr_diff["stage1_payment"]["sum_absolute_differences"], "30.00")
        self.assertEqual(nov10_inr_diff["stage2_order_settlement"]["comparable_count"], 2)
        self.assertEqual(nov10_inr_diff["stage2_order_settlement"]["discrepancy_count"], 1)
        self.assertEqual(nov10_inr_diff["stage2_order_settlement"]["net_signed_difference"], "5.00")
        self.assertEqual(nov10_inr_diff["stage2_order_settlement"]["sum_absolute_differences"], "5.00")
        self.assertEqual(nov10_inr_diff["stage2_settlement_gross"]["comparable_count"], 1)
        self.assertEqual(nov10_inr_diff["stage2_settlement_gross"]["discrepancy_count"], 1)
        self.assertEqual(nov10_inr_diff["stage2_settlement_gross"]["net_signed_difference"], "15.00")

        nov10_usd_diff = r_nov10.data["reconciliation_differences"]["currencies"]["USD"]
        self.assertEqual(nov10_usd_diff["stage1_payment"]["comparable_count"], 0)
        self.assertEqual(nov10_usd_diff["stage2_order_settlement"]["net_signed_difference"], "-5.00")
        self.assertEqual(nov10_usd_diff["stage2_order_settlement"]["sum_absolute_differences"], "5.00")
        self.assertEqual(nov10_usd_diff["stage2_settlement_gross"]["net_signed_difference"], "4.00")

        # B. Nov 11 only (00:00:00 IST included; Nov 10 cross-day gateway NOT double-counted in differences)
        r_nov11 = self.finance_client.get(
            self.financial_url,
            {"date_from": "2026-11-11", "date_to": "2026-11-11"},
        )
        self.assertEqual(r_nov11.status_code, status.HTTP_200_OK)
        nov11_inr_src = r_nov11.data["source_totals"]["currencies"]["INR"]
        self.assertEqual(nov11_inr_src["business_transactions"], {"count": 1, "total_amount": "120.00"})
        # source_totals includes both gw_cross (180) and gw_n11 (150) on Nov 11
        self.assertEqual(nov11_inr_src["gateway_transactions"], {"count": 2, "total_amount": "330.00"})
        nov11_inr_diff = r_nov11.data["reconciliation_differences"]["currencies"]["INR"]
        self.assertEqual(nov11_inr_diff["stage1_payment"]["comparable_count"], 1)
        self.assertEqual(nov11_inr_diff["stage1_payment"]["net_signed_difference"], "-30.00")
        self.assertEqual(nov11_inr_diff["stage1_payment"]["sum_absolute_differences"], "30.00")
        self.assertEqual(nov11_inr_diff["stage2_order_settlement"]["net_signed_difference"], "-7.00")
        self.assertEqual(nov11_inr_diff["stage2_settlement_gross"]["net_signed_difference"], "-25.00")
        # Zero USD activity on Nov 11
        self.assertEqual(
            r_nov11.data["reconciliation_differences"]["currencies"]["USD"]["stage2_order_settlement"]["net_signed_difference"],
            "0.00",
        )

        # C. Single-ended bounds: date_from only (>= Nov 11) and date_to only (<= Nov 10)
        r_from_only = self.admin_client.get(self.financial_url, {"date_from": "2026-11-11"})
        self.assertEqual(
            r_from_only.data["reconciliation_differences"]["currencies"]["INR"]["stage1_payment"]["net_signed_difference"],
            "-30.00",
        )
        self.assertEqual(
            r_from_only.data["reconciliation_differences"]["currencies"]["INR"]["stage2_settlement_gross"]["net_signed_difference"],
            "-25.00",
        )
        r_to_only = self.admin_client.get(self.financial_url, {"date_to": "2026-11-10"})
        self.assertEqual(
            r_to_only.data["reconciliation_differences"]["currencies"]["INR"]["stage1_payment"]["net_signed_difference"],
            "30.00",
        )
        self.assertEqual(
            r_to_only.data["reconciliation_differences"]["currencies"]["USD"]["stage2_order_settlement"]["net_signed_difference"],
            "-5.00",
        )

        # D. Empty date range preserves scope_mode/scope_run_id/scope_run_status and returns clean zeros
        r_empty = self.admin_client.get(
            self.financial_url,
            {"date_from": "2026-12-20", "date_to": "2026-12-21"},
        )
        self.assertEqual(r_empty.status_code, status.HTTP_200_OK)
        self.assertEqual(r_empty.data["reconciliation_differences"]["scope_mode"], "latest_completed_run")
        self.assertEqual(r_empty.data["reconciliation_differences"]["scope_run_id"], latest_run.id)
        self.assertEqual(r_empty.data["reconciliation_differences"]["scope_run_status"], "COMPLETED")
        for curr in ("INR", "USD"):
            self.assertEqual(
                r_empty.data["source_totals"]["currencies"][curr]["business_transactions"]["total_amount"],
                "0.00",
            )
            for stage in ("stage1_payment", "stage2_order_settlement", "stage2_settlement_gross"):
                blk = r_empty.data["reconciliation_differences"]["currencies"][curr][stage]
                self.assertEqual(blk["comparable_count"], 0)
                self.assertEqual(blk["discrepancy_count"], 0)
                self.assertEqual(blk["net_signed_difference"], "0.00")
                self.assertEqual(blk["sum_absolute_differences"], "0.00")

        # E. Explicit historical COMPLETED run & explicit non-COMPLETED run under date filters
        r_old_match = self.admin_client.get(
            self.financial_url,
            {"reconciliation_run": old_run.id, "date_from": "2026-11-10", "date_to": "2026-11-10"},
        )
        self.assertEqual(r_old_match.data["reconciliation_differences"]["scope_mode"], "explicit_run")
        self.assertEqual(r_old_match.data["reconciliation_differences"]["scope_run_id"], old_run.id)
        self.assertEqual(
            r_old_match.data["reconciliation_differences"]["currencies"]["INR"]["stage1_payment"]["net_signed_difference"],
            "99.00",
        )
        self.assertEqual(
            r_old_match.data["reconciliation_differences"]["currencies"]["INR"]["stage2_settlement_gross"]["net_signed_difference"],
            "12.00",
        )
        r_old_miss = self.admin_client.get(
            self.financial_url,
            {"reconciliation_run": old_run.id, "date_from": "2026-11-11", "date_to": "2026-11-11"},
        )
        self.assertEqual(r_old_miss.data["reconciliation_differences"]["scope_run_id"], old_run.id)
        self.assertEqual(
            r_old_miss.data["reconciliation_differences"]["currencies"]["INR"]["stage1_payment"]["net_signed_difference"],
            "0.00",
        )

        failed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"f05-failed-run").hexdigest(),
            snapshot_scope={"business_transaction_ids": [bus_n10.id]},
            error_message="Aborted",
            triggered_by=self.admin,
        )
        r_failed = self.admin_client.get(
            self.financial_url,
            {"reconciliation_run": failed_run.id, "date_from": "2026-11-10", "date_to": "2026-11-10"},
        )
        self.assertEqual(r_failed.status_code, status.HTTP_200_OK)
        self.assertEqual(r_failed.data["reconciliation_differences"]["scope_run_id"], failed_run.id)
        self.assertEqual(r_failed.data["reconciliation_differences"]["scope_run_status"], "FAILED")
        self.assertEqual(
            r_failed.data["source_totals"]["currencies"]["INR"]["business_transactions"]["total_amount"],
            "100.00",
        )
        self.assertEqual(
            r_failed.data["reconciliation_differences"]["currencies"]["INR"]["stage1_payment"]["net_signed_difference"],
            "0.00",
        )

        # F. Combined currency + import_batch + date filters
        r_combo = self.finance_client.get(
            self.financial_url,
            {
                "currency": "INR",
                "import_batch": bus_b2.id,
                "date_from": "2026-11-10",
                "date_to": "2026-11-10",
            },
        )
        self.assertEqual(r_combo.status_code, status.HTTP_200_OK)
        self.assertEqual(set(r_combo.data["reconciliation_differences"]["currencies"].keys()), {"INR"})
        self.assertEqual(
            r_combo.data["source_totals"]["currencies"]["INR"]["business_transactions"],
            {"count": 1, "total_amount": "200.00"},
        )
        self.assertEqual(
            r_combo.data["reconciliation_differences"]["currencies"]["INR"]["stage1_payment"]["net_signed_difference"],
            "20.00",
        )

        # G. Unfiltered report preserves full all-date aggregation
        r_all = self.admin_client.get(self.financial_url)
        self.assertEqual(r_all.status_code, status.HTTP_200_OK)
        all_inr_diff = r_all.data["reconciliation_differences"]["currencies"]["INR"]
        # Stage 1: +10 + 20 - 30 = 0.00 net, 60.00 abs
        self.assertEqual(all_inr_diff["stage1_payment"]["net_signed_difference"], "0.00")
        self.assertEqual(all_inr_diff["stage1_payment"]["sum_absolute_differences"], "60.00")
        # Stage 2 order: +5 + 0 - 7 = -2.00 net, 12.00 abs
        self.assertEqual(all_inr_diff["stage2_order_settlement"]["net_signed_difference"], "-2.00")
        self.assertEqual(all_inr_diff["stage2_order_settlement"]["sum_absolute_differences"], "12.00")
        # Stage 2 gross: +15 - 25 = -10.00 net, 40.00 abs
        self.assertEqual(all_inr_diff["stage2_settlement_gross"]["net_signed_difference"], "-10.00")
        self.assertEqual(all_inr_diff["stage2_settlement_gross"]["sum_absolute_differences"], "40.00")

    def test_f05_import_summary_queued_batches_empty_queued_only_and_mixed(self) -> None:
        """Verify queued_batches counts accurately across empty, queued-only, and mixed datasets."""
        # 1. Empty dataset
        empty_res = self.admin_client.get(self.import_url)
        self.assertEqual(empty_res.status_code, status.HTTP_200_OK)
        self.assertEqual(empty_res.data["batches"]["total_batches"], 0)
        self.assertEqual(empty_res.data["batches"]["queued_batches"], 0)
        for src in ("BUSINESS", "GATEWAY", "BANK"):
            self.assertEqual(empty_res.data["by_source_type"][src]["queued_batches"], 0)

        # 2. Queued-only dataset across sources
        q_bus = self._create_batch(
            source_type=ImportBatch.SourceType.BUSINESS,
            import_status=ImportBatch.ImportStatus.QUEUED,
            total_records=15,
            successful_records=0,
            failed_records=0,
            suffix="q-only-1",
        )
        self._create_batch(
            source_type=ImportBatch.SourceType.BANK,
            import_status=ImportBatch.ImportStatus.QUEUED,
            total_records=25,
            successful_records=0,
            failed_records=0,
            suffix="q-only-2",
        )
        q_only_res = self.finance_client.get(self.import_url)
        self.assertEqual(q_only_res.status_code, status.HTTP_200_OK)
        q_batches = q_only_res.data["batches"]
        self.assertEqual(q_batches["total_batches"], 2)
        self.assertEqual(q_batches["queued_batches"], 2)
        self.assertEqual(q_batches["completed_batches"], 0)
        self.assertEqual(q_batches["processing_batches"], 0)
        self.assertEqual(q_batches["failed_batches"], 0)
        self.assertEqual(q_batches["total_records"], 40)
        self.assertEqual(q_only_res.data["by_source_type"]["BUSINESS"]["queued_batches"], 1)
        self.assertEqual(q_only_res.data["by_source_type"]["GATEWAY"]["queued_batches"], 0)
        self.assertEqual(q_only_res.data["by_source_type"]["BANK"]["queued_batches"], 1)

        # Filtering by import_status=QUEUED works cleanly
        q_filter_res = self.admin_client.get(self.import_url, {"import_status": "QUEUED"})
        self.assertEqual(q_filter_res.status_code, status.HTTP_200_OK)
        self.assertEqual(q_filter_res.data["batches"]["total_batches"], 2)
        self.assertEqual(q_filter_res.data["batches"]["queued_batches"], 2)

        # 3. Mixed dataset reconciles sum of all statuses == total_batches
        self._create_batch(
            source_type=ImportBatch.SourceType.GATEWAY,
            import_status=ImportBatch.ImportStatus.PROCESSING,
            total_records=10,
            successful_records=0,
            failed_records=0,
            suffix="mix-proc",
        )
        self._create_batch(
            source_type=ImportBatch.SourceType.BUSINESS,
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=12,
            successful_records=12,
            failed_records=0,
            suffix="mix-comp",
        )
        self._create_batch(
            source_type=ImportBatch.SourceType.BANK,
            import_status=ImportBatch.ImportStatus.FAILED,
            total_records=8,
            successful_records=0,
            failed_records=8,
            suffix="mix-fail",
        )
        mix_res = self.admin_client.get(self.import_url)
        self.assertEqual(mix_res.status_code, status.HTTP_200_OK)
        mix = mix_res.data["batches"]
        self.assertEqual(mix["total_batches"], 5)
        self.assertEqual(mix["queued_batches"], 2)
        self.assertEqual(mix["processing_batches"], 1)
        self.assertEqual(mix["completed_batches"], 1)
        self.assertEqual(mix["failed_batches"], 1)
        self.assertEqual(
            mix["queued_batches"] + mix["processing_batches"] + mix["completed_batches"] + mix["failed_batches"],
            mix["total_batches"],
        )
        self.assertEqual(
            self.admin_client.get(self.import_url, {"import_batch": q_bus.id}).data["batches"]["queued_batches"],
            1,
        )

    def test_f02_reports_handle_over_65535_ids_without_pg_bind_parameter_overflow(self) -> None:
        """
        Regression test for F-02: financial-summary and exception-summary must chunk
        scopes/IDs exceeding PostgreSQL's 65,535 bind-parameter ceiling at <= 5,000 per query.
        """
        txn_dt = datetime(2026, 12, 1, 12, 0, tzinfo=KOLKATA_TZ)
        stl_dt = date(2026, 12, 1)

        # Create real records spaced across distant IDs (>70,000 range) + empty scope edge test
        bus_a = BusinessTransaction.objects.create(
            business_transaction_id="BUS-BIG-1",
            order_id="ORD-BIG-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=txn_dt,
            created_by=self.finance,
        )
        bus_b = BusinessTransaction.objects.create(
            business_transaction_id="BUS-BIG-2",
            order_id="ORD-BIG-2",
            amount=Decimal("250.50"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=txn_dt,
            created_by=self.finance,
        )
        gw_a = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-BIG-1",
            order_id="ORD-BIG-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=txn_dt,
            created_by=self.finance,
        )
        bank_batch = self._create_batch(
            source_type=ImportBatch.SourceType.BANK,
            suffix="big",
        )
        stl_a = BankSettlement.objects.create(
            settlement_reference="STL-BIG-1",
            settlement_date=stl_dt,
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("2.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("98.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        item_a = BankSettlementItem.objects.create(
            settlement=stl_a,
            gateway_transaction=gw_a,
            item_amount=Decimal("100.00"),
            row_number=2,
        )

        # Construct snapshot_scope with > 65,535 distinct integer IDs per entity list
        filler_ids = list(range(1_000_000, 1_070_000))  # 70,000 distinct IDs
        big_scope = {
            "business_transaction_ids": [bus_a.id] + filler_ids + [bus_b.id],
            "gateway_transaction_ids": [gw_a.id] + filler_ids,
            "bank_settlement_ids": [stl_a.id] + filler_ids,
            "bank_settlement_item_ids": [item_a.id] + filler_ids,
        }
        big_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"f02-over-65535-scope").hexdigest(),
            snapshot_scope=big_scope,
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )

        fin_res = self.admin_client.get(self.financial_url, {"reconciliation_run": big_run.id})
        self.assertEqual(fin_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            fin_res.data["source_totals"]["currencies"]["INR"]["business_transactions"],
            {"count": 1, "total_amount": "100.00"},
        )
        self.assertEqual(
            fin_res.data["source_totals"]["currencies"]["USD"]["business_transactions"],
            {"count": 1, "total_amount": "250.50"},
        )
        self.assertEqual(
            fin_res.data["source_totals"]["currencies"]["INR"]["gateway_transactions"],
            {"count": 1, "total_amount": "100.00"},
        )
        self.assertEqual(
            fin_res.data["source_totals"]["currencies"]["INR"]["bank_settlements"]["net_amount"],
            "98.00",
        )
        self.assertEqual(
            fin_res.data["source_totals"]["currencies"]["INR"]["same_currency_settlement_items"],
            {"item_count": 1, "total_item_amount": "100.00"},
        )

        # Empty snapshot_scope lists execute cleanly returning zeros without SQL IN () errors
        empty_scope_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"f02-empty-scope").hexdigest(),
            snapshot_scope={
                "business_transaction_ids": [],
                "gateway_transaction_ids": [],
                "bank_settlement_ids": [],
                "bank_settlement_item_ids": [],
            },
            triggered_by=self.admin,
        )
        empty_fin = self.admin_client.get(self.financial_url, {"reconciliation_run": empty_scope_run.id})
        self.assertEqual(empty_fin.status_code, status.HTTP_200_OK)
        self.assertEqual(
            empty_fin.data["source_totals"]["currencies"]["INR"]["business_transactions"],
            {"count": 0, "total_amount": "0.00"},
        )

        # Bulk-insert 70,000 real exception ReconciliationResult rows for exception-summary > 65,535 test
        total_exc = 70_000
        exc_objs = [
            ReconciliationResult(
                reconciliation_run=big_run,
                record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                order_id=f"ORD-EXC-{idx}",
                payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY,
                settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
                comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
                business_currency="INR",
                mismatch_reasons=["MISSING_IN_GATEWAY"],
                review_status=ReconciliationResult.ReviewStatus.OPEN,
            )
            for idx in range(total_exc)
        ]
        ReconciliationResult.objects.bulk_create(exc_objs, batch_size=5000)

        sample_ids = list(
            ReconciliationResult.objects.filter(reconciliation_run=big_run)
            .order_by("id")
            .values_list("id", flat=True)
        )
        for idx in (0, 35_000, 69_999):
            record_audit_log(
                user=self.admin,
                action=AUDIT_ACTION_REOPENED,
                entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
                entity_id=str(sample_ids[idx]),
                description=f"Scale reopen {idx}",
            )

        exc_res = self.admin_client.get(self.exception_url, {"reconciliation_run": big_run.id})
        self.assertEqual(exc_res.status_code, status.HTTP_200_OK)
        self.assertEqual(exc_res.data["totals"]["total_exceptions"], total_exc)
        self.assertEqual(exc_res.data["totals"]["open_count"], total_exc)
        self.assertEqual(exc_res.data["totals"]["audit_reopen_events_count"], 3)
        self.assertEqual(
            exc_res.data["by_mismatch_reason"],
            [{"reason": "MISSING_IN_GATEWAY", "count": total_exc}],
        )
