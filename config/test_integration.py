"""Phase 9.3 cross-module integration and end-to-end workflow tests."""

import hashlib
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.db.models.deletion import ProtectedError
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITransactionTestCase

from apps.imports.models import ImportBatch
from apps.imports.services import complete_import_batch, start_import_batch
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
    ImmutableSourceRecordError,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.users.models import AuditLog, User

BANK_CSV_HEADER = (
    "settlement_reference,settlement_date,currency,gross_amount,fee_amount,"
    "refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount"
)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class EndToEndWorkflowIntegrationTests(APITransactionTestCase):
    """Exercise full HTTP API workflows across users, imports, payments, reconciliation, exceptions, and reports."""

    def setUp(self) -> None:
        cache.clear()
        self.admin_password = "AdminStrongPassword#2026"
        self.finance_password = "FinanceStrongPassword#2026"
        self.admin_user = User.objects.create_superuser(
            username="e2e_admin",
            email="e2e_admin@example.com",
            password=self.admin_password,
        )

    def tearDown(self) -> None:
        cache.clear()

    def _login_client(self, *, username: str, password: str) -> tuple[APIClient, dict]:
        """Authenticate through /api/auth/login/ and return an authenticated APIClient + payload."""
        anon_client = APIClient()
        resp = anon_client.post(
            reverse("auth-login"),
            {"username": username, "password": password},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        token_client = APIClient()
        token_client.credentials(HTTP_AUTHORIZATION=f"Token {resp.data['token']}")
        return token_client, resp.data

    def _create_finance_user_via_api(
        self,
        admin_client: APIClient,
        *,
        username: str = "e2e_finance",
        email: str = "e2e_finance@example.com",
    ) -> tuple[APIClient, User]:
        """Create an active FINANCE user through /api/users/ and authenticate it via /api/auth/login/."""
        create_resp = admin_client.post(
            reverse("user-list-create"),
            {
                "username": username,
                "email": email,
                "password": self.finance_password,
                "first_name": "E2E",
                "last_name": "Finance",
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED, create_resp.data)
        self.assertEqual(create_resp.data["role"], User.Role.FINANCE)
        finance_user = User.objects.get(pk=create_resp.data["id"])
        finance_client, _ = self._login_client(
            username=username,
            password=self.finance_password,
        )
        return finance_client, finance_user

    def _prepare_completed_source_batch(
        self,
        *,
        user: User,
        source_type: str,
        file_name: str,
        record_count: int,
    ) -> ImportBatch:
        """Prepare an eligible COMPLETED BUSINESS or GATEWAY ImportBatch via existing import services."""
        batch = start_import_batch(
            user=user,
            source_type=source_type,
            file_name=file_name,
            file_hash=hashlib.sha256(file_name.encode("utf-8")).hexdigest(),
        )
        return complete_import_batch(
            batch=batch,
            total_records=record_count,
            successful_records=record_count,
            failed_records=0,
            user=user,
        )

    def _post_business_txn(
        self,
        client: APIClient,
        *,
        txn_id: str,
        order_id: str,
        amount: str,
        currency: str,
        payment_status: str = "SUCCESS",
        transaction_date: str = "2026-11-28T10:00:00Z",
        import_batch_id: int | None = None,
        expected_status: int = status.HTTP_201_CREATED,
    ):
        payload = {
            "business_transaction_id": txn_id,
            "order_id": order_id,
            "amount": amount,
            "currency": currency,
            "payment_status": payment_status,
            "transaction_date": transaction_date,
        }
        if import_batch_id is not None:
            payload["import_batch_id"] = import_batch_id
        resp = client.post(
            reverse("business-transaction-list-create"),
            payload,
            format="json",
        )
        self.assertEqual(resp.status_code, expected_status, resp.data)
        return resp

    def _post_gateway_txn(
        self,
        client: APIClient,
        *,
        txn_id: str,
        order_id: str,
        amount: str,
        currency: str,
        payment_status: str = "SUCCESS",
        transaction_date: str = "2026-11-28T10:05:00Z",
        import_batch_id: int | None = None,
        expected_status: int = status.HTTP_201_CREATED,
    ):
        payload = {
            "gateway_transaction_id": txn_id,
            "order_id": order_id,
            "amount": amount,
            "currency": currency,
            "payment_status": payment_status,
            "transaction_date": transaction_date,
        }
        if import_batch_id is not None:
            payload["import_batch_id"] = import_batch_id
        resp = client.post(
            reverse("gateway-transaction-list-create"),
            payload,
            format="json",
        )
        self.assertEqual(resp.status_code, expected_status, resp.data)
        return resp

    def _upload_bank_csv(
        self,
        client: APIClient,
        *,
        csv_text: str,
        file_name: str,
        expected_status: int | None = status.HTTP_201_CREATED,
    ):
        uploaded = SimpleUploadedFile(
            file_name,
            csv_text.encode("utf-8"),
            content_type="text/csv",
        )
        resp = client.post(
            reverse("import-bank-settlements"),
            data={"file": uploaded},
            format="multipart",
        )
        if expected_status is not None:
            self.assertEqual(resp.status_code, expected_status, resp.data)
        return resp

    def test_complete_end_to_end_workflow_inr_usd_and_all_four_reports(self) -> None:
        """Execute auth -> user creation -> ingestion -> bank CSV -> reconciliation -> exceptions -> 4 reports."""
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, finance_user = self._create_finance_user_via_api(admin_client)

        bus_batch = self._prepare_completed_source_batch(
            user=finance_user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="e2e_business.csv",
            record_count=6,
        )
        gw_batch = self._prepare_completed_source_batch(
            user=finance_user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="e2e_gateway.csv",
            record_count=6,
        )

        # INR transactions
        self._post_business_txn(
            finance_client,
            txn_id="BUS-INR-CLEAN",
            order_id="ORD-INR-CLEAN",
            amount="100.00",
            currency="INR",
            import_batch_id=bus_batch.id,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-INR-CLEAN",
            order_id="ORD-INR-CLEAN",
            amount="100.00",
            currency="INR",
            import_batch_id=gw_batch.id,
        )

        self._post_business_txn(
            finance_client,
            txn_id="BUS-INR-MISMATCH",
            order_id="ORD-INR-MISMATCH",
            amount="250.00",
            currency="INR",
            import_batch_id=bus_batch.id,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-INR-MISMATCH",
            order_id="ORD-INR-MISMATCH",
            amount="200.00",
            currency="INR",
            import_batch_id=gw_batch.id,
        )

        self._post_business_txn(
            finance_client,
            txn_id="BUS-INR-STL-DIFF",
            order_id="ORD-INR-STL-DIFF",
            amount="150.00",
            currency="INR",
            import_batch_id=bus_batch.id,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-INR-STL-DIFF",
            order_id="ORD-INR-STL-DIFF",
            amount="150.00",
            currency="INR",
            import_batch_id=gw_batch.id,
        )

        # USD transactions
        self._post_business_txn(
            finance_client,
            txn_id="BUS-USD-CLEAN",
            order_id="ORD-USD-CLEAN",
            amount="75.50",
            currency="USD",
            import_batch_id=bus_batch.id,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-USD-CLEAN",
            order_id="ORD-USD-CLEAN",
            amount="75.50",
            currency="USD",
            import_batch_id=gw_batch.id,
        )

        self._post_business_txn(
            finance_client,
            txn_id="BUS-USD-STAT",
            order_id="ORD-USD-STAT",
            amount="40.00",
            currency="USD",
            payment_status="SUCCESS",
            import_batch_id=bus_batch.id,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-USD-STAT",
            order_id="ORD-USD-STAT",
            amount="40.00",
            currency="USD",
            payment_status="FAILED",
            import_batch_id=gw_batch.id,
        )

        # Cross-currency order: INR Business vs USD Gateway (must NOT convert currencies)
        self._post_business_txn(
            finance_client,
            txn_id="BUS-CROSS-1",
            order_id="ORD-CROSS-1",
            amount="30.00",
            currency="INR",
            import_batch_id=bus_batch.id,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-CROSS-1",
            order_id="ORD-CROSS-1",
            amount="30.00",
            currency="USD",
            import_batch_id=gw_batch.id,
        )

        # Bank settlement CSV covering INR & USD payouts
        csv_text = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-E2E-INR,2026-11-28,INR,440.00,0.00,0.00,0.00,440.00,GW-INR-CLEAN,100.00",
                "STL-E2E-INR,2026-11-28,INR,440.00,0.00,0.00,0.00,440.00,GW-INR-MISMATCH,200.00",
                "STL-E2E-INR,2026-11-28,INR,440.00,0.00,0.00,0.00,440.00,GW-INR-STL-DIFF,140.00",
                "STL-E2E-USD,2026-11-28,USD,75.50,0.00,0.00,0.00,75.50,GW-USD-CLEAN,75.50",
            ]
        )
        csv_resp = self._upload_bank_csv(
            finance_client,
            csv_text=csv_text,
            file_name="e2e_bank.csv",
        )
        self.assertEqual(csv_resp.data["settlements_created"], 2)
        self.assertEqual(csv_resp.data["successful_records"], 4)

        # Trigger reconciliation via API
        run_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run_resp.status_code, status.HTTP_201_CREATED, run_resp.data)
        run_id = run_resp.data["id"]
        self.assertEqual(run_resp.data["run_status"], "COMPLETED")
        self.assertEqual(run_resp.data["total_records"], 8)
        self.assertEqual(run_resp.data["matched_count"], 4)
        self.assertEqual(run_resp.data["mismatched_count"], 4)

        # Retrieve results and verify currency-mismatch non-conversion
        results_resp = finance_client.get(
            reverse("reconciliation-result-list"),
            {"reconciliation_run": str(run_id)},
        )
        self.assertEqual(results_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(results_resp.data["count"], 8)

        cross_res = finance_client.get(
            reverse("reconciliation-result-list"),
            {"reconciliation_run": str(run_id), "order_id": "ORD-CROSS-1"},
        )
        self.assertEqual(cross_res.status_code, status.HTTP_200_OK)
        self.assertEqual(cross_res.data["results"][0]["payment_match_status"], "CURRENCY_MISMATCH")
        self.assertIsNone(cross_res.data["results"][0]["stage1_amount_difference"])

        # Retrieve generated exceptions
        exc_list_resp = finance_client.get(
            reverse("exception-list"),
            {"reconciliation_run": str(run_id)},
        )
        self.assertEqual(exc_list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(exc_list_resp.data["count"], 4)
        exc_by_order = {row["order_id"]: row["id"] for row in exc_list_resp.data["results"]}

        # Investigate -> update notes -> resolve -> reopen -> re-investigate -> resolve ORD-INR-MISMATCH
        mismatch_exc_id = exc_by_order["ORD-INR-MISMATCH"]
        self.assertEqual(
            finance_client.post(
                reverse("exception-investigate", args=[mismatch_exc_id]),
                {"investigation_notes": "Checking payment discrepancy"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            finance_client.patch(
                reverse("exception-notes", args=[mismatch_exc_id]),
                {"investigation_notes": "Confirmed merchant partial discount"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            admin_client.post(
                reverse("exception-resolve", args=[mismatch_exc_id]),
                {"resolution_notes": "Approved variance"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            finance_client.post(
                reverse("exception-reopen", args=[mismatch_exc_id]),
                {"reopen_reason": "Need second finance signoff"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            finance_client.post(
                reverse("exception-investigate", args=[mismatch_exc_id]),
                {"investigation_notes": "Second review verified"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        resolved_resp = admin_client.post(
            reverse("exception-resolve", args=[mismatch_exc_id]),
            {"resolution_notes": "Final signoff complete"},
            format="json",
        )
        self.assertEqual(resolved_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resolved_resp.data["review_status"], "RESOLVED")
        self.assertEqual(len(resolved_resp.data["audit_history"]), 6)

        # Leave ORD-USD-STAT in INVESTIGATING
        stat_exc_id = exc_by_order["ORD-USD-STAT"]
        self.assertEqual(
            finance_client.post(
                reverse("exception-investigate", args=[stat_exc_id]),
                {"investigation_notes": "Reviewing gateway failure"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )

        # Retrieve and verify all four report endpoints
        recon_report = finance_client.get(reverse("report-reconciliation-summary"))
        self.assertEqual(recon_report.status_code, status.HTTP_200_OK, recon_report.data)
        self.assertEqual(recon_report.data["runs"]["total_runs"], 1)
        self.assertEqual(recon_report.data["runs"]["completed_runs"], 1)
        self.assertEqual(recon_report.data["results"]["scope_run_id"], run_id)
        self.assertEqual(recon_report.data["results"]["fully_matched_orders"], 2)
        self.assertEqual(recon_report.data["results"]["payment_mismatches"], 3)
        self.assertEqual(recon_report.data["results"]["order_settlement_mismatches"], 1)
        self.assertEqual(recon_report.data["results"]["clean_settlement_gross_records"], 2)

        fin_report = finance_client.get(reverse("report-financial-summary"))
        self.assertEqual(fin_report.status_code, status.HTTP_200_OK, fin_report.data)
        src_inr = fin_report.data["source_totals"]["currencies"]["INR"]
        src_usd = fin_report.data["source_totals"]["currencies"]["USD"]
        self.assertEqual(src_inr["business_transactions"]["total_amount"], "530.00")
        self.assertEqual(src_inr["gateway_transactions"]["total_amount"], "450.00")
        self.assertEqual(src_inr["bank_settlements"]["gross_amount"], "440.00")
        self.assertEqual(src_usd["business_transactions"]["total_amount"], "115.50")
        self.assertEqual(src_usd["gateway_transactions"]["total_amount"], "145.50")
        self.assertEqual(src_usd["bank_settlements"]["gross_amount"], "75.50")

        diff_inr = fin_report.data["reconciliation_differences"]["currencies"]["INR"]
        diff_usd = fin_report.data["reconciliation_differences"]["currencies"]["USD"]
        self.assertEqual(diff_inr["stage1_payment"]["excluded_currency_mismatch_count"], 1)
        self.assertEqual(diff_inr["stage1_payment"]["net_signed_difference"], "50.00")
        self.assertEqual(diff_inr["stage2_order_settlement"]["net_signed_difference"], "10.00")
        self.assertEqual(diff_usd["stage1_payment"]["excluded_currency_mismatch_count"], 1)
        self.assertEqual(diff_usd["stage1_payment"]["net_signed_difference"], "0.00")
        self.assertEqual(diff_usd["stage2_order_settlement"]["net_signed_difference"], "0.00")

        exc_report = finance_client.get(reverse("report-exception-summary"))
        self.assertEqual(exc_report.status_code, status.HTTP_200_OK, exc_report.data)
        self.assertEqual(exc_report.data["scope_run_id"], run_id)
        self.assertEqual(exc_report.data["totals"]["total_exceptions"], 4)
        self.assertEqual(exc_report.data["totals"]["resolved_count"], 1)
        self.assertEqual(exc_report.data["totals"]["investigating_count"], 1)
        self.assertEqual(exc_report.data["totals"]["open_count"], 2)
        self.assertEqual(exc_report.data["totals"]["has_reopen_history_count"], 1)
        self.assertEqual(exc_report.data["totals"]["currently_reopened_count"], 0)
        self.assertEqual(exc_report.data["totals"]["audit_reopen_events_count"], 1)
        self.assertEqual(exc_report.data["resolution_statistics"]["resolution_rate_percent"], "25.00")

        imp_report = finance_client.get(reverse("report-import-summary"))
        self.assertEqual(imp_report.status_code, status.HTTP_200_OK, imp_report.data)
        self.assertEqual(imp_report.data["batches"]["total_batches"], 3)
        self.assertEqual(imp_report.data["batches"]["completed_batches"], 3)
        self.assertEqual(imp_report.data["by_source_type"]["BUSINESS"]["imported_records"], 6)
        self.assertEqual(imp_report.data["by_source_type"]["GATEWAY"]["imported_records"], 6)
        self.assertEqual(imp_report.data["by_source_type"]["BANK"]["imported_records"], 4)

    def test_rerun_and_incremental_run_preserve_history_and_avoid_double_counting(self) -> None:
        """Complete Run 1 -> resolve exceptions -> duplicate/explicit rerun -> Run 3 -> check historical isolation."""
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, finance_user = self._create_finance_user_via_api(
            admin_client,
            username="rerun_fin",
            email="rerun_fin@example.com",
        )

        self._post_business_txn(
            finance_client,
            txn_id="BUS-R1",
            order_id="ORD-R1",
            amount="120.00",
            currency="INR",
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-R1",
            order_id="ORD-R1",
            amount="100.00",
            currency="INR",
        )
        csv_1 = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-R1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-R1,100.00",
            ]
        )
        self._upload_bank_csv(finance_client, csv_text=csv_1, file_name="stl_r1.csv")

        # Run 1 + resolve exception
        run1_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run1_resp.status_code, status.HTTP_201_CREATED)
        run1_id = run1_resp.data["id"]

        run1_excs = finance_client.get(
            reverse("exception-list"),
            {"reconciliation_run": str(run1_id)},
        )
        exc_id = run1_excs.data["results"][0]["id"]
        self.assertEqual(
            finance_client.post(
                reverse("exception-investigate", args=[exc_id]),
                {"investigation_notes": "Investigating Run 1 exception"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            admin_client.post(
                reverse("exception-resolve", args=[exc_id]),
                {"resolution_notes": "Resolved in Run 1"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )

        # Duplicate scope without confirm_rerun=true -> 409
        dup_run_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(dup_run_resp.status_code, status.HTTP_409_CONFLICT)

        # Explicit rerun confirm_rerun=true -> Run 2 preserves Run 1 results & audit history
        run2_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": True},
            format="json",
        )
        self.assertEqual(run2_resp.status_code, status.HTTP_201_CREATED)
        run2_id = run2_resp.data["id"]
        self.assertTrue(run2_resp.data["is_rerun"])
        self.assertEqual(run2_resp.data["scope_hash"], run1_resp.data["scope_hash"])

        run1_exc_detail = finance_client.get(reverse("exception-detail", args=[exc_id]))
        self.assertEqual(run1_exc_detail.data["review_status"], "RESOLVED")
        self.assertEqual(len(run1_exc_detail.data["audit_history"]), 2)

        run2_excs = finance_client.get(
            reverse("exception-list"),
            {"reconciliation_run": str(run2_id)},
        )
        self.assertEqual(run2_excs.data["results"][0]["review_status"], "OPEN")

        # Add new transactions + second CSV -> Run 3 with confirm_rerun=false
        self._post_business_txn(
            finance_client,
            txn_id="BUS-R3",
            order_id="ORD-R3",
            amount="80.00",
            currency="USD",
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-R3",
            order_id="ORD-R3",
            amount="80.00",
            currency="USD",
        )
        csv_3 = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-R3,2026-11-29,USD,80.00,0.00,0.00,0.00,80.00,GW-R3,80.00",
            ]
        )
        self._upload_bank_csv(finance_client, csv_text=csv_3, file_name="stl_r3.csv")

        run3_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run3_resp.status_code, status.HTTP_201_CREATED)
        run3_id = run3_resp.data["id"]
        self.assertFalse(run3_resp.data["is_rerun"])
        self.assertEqual(run3_resp.data["total_records"], 4)

        # Default reports use Run 3 only (no double counting across Runs 1, 2, 3)
        latest_summary = finance_client.get(reverse("report-reconciliation-summary"))
        self.assertEqual(latest_summary.status_code, status.HTTP_200_OK)
        self.assertEqual(latest_summary.data["runs"]["total_runs"], 3)
        self.assertEqual(latest_summary.data["runs"]["rerun_count"], 1)
        self.assertEqual(latest_summary.data["results"]["scope_run_id"], run3_id)
        self.assertEqual(latest_summary.data["results"]["total_results"], 4)

        # Explicit historical filtering returns Run 1 cleanly
        hist_summary = finance_client.get(
            reverse("report-reconciliation-summary"),
            {"reconciliation_run": str(run1_id)},
        )
        self.assertEqual(hist_summary.status_code, status.HTTP_200_OK)
        self.assertEqual(hist_summary.data["results"]["scope_run_id"], run1_id)
        self.assertEqual(hist_summary.data["results"]["total_results"], 2)

        hist_exc_summary = finance_client.get(
            reverse("report-exception-summary"),
            {"reconciliation_run": str(run1_id)},
        )
        self.assertEqual(hist_exc_summary.status_code, status.HTTP_200_OK)
        self.assertEqual(hist_exc_summary.data["totals"]["resolved_count"], 1)

    def test_duplicate_rejections_and_partial_and_failed_imports_in_reports_and_reconciliation(self) -> None:
        """Exercise invalid/partial/duplicate bank CSVs + duplicate payment POSTs and verify summary reports."""
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, _ = self._create_finance_user_via_api(
            admin_client,
            username="dup_partial_fin",
            email="dup_partial_fin@example.com",
        )

        self._post_business_txn(
            finance_client,
            txn_id="BUS-DP-1",
            order_id="ORD-DP-1",
            amount="100.00",
            currency="INR",
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-DP-1",
            order_id="ORD-DP-1",
            amount="100.00",
            currency="INR",
        )

        # Duplicate payment POSTs -> 409 Conflict + duplicate audit logs
        self._post_business_txn(
            finance_client,
            txn_id="BUS-DP-1-NEW",
            order_id="ORD-DP-1",
            amount="100.00",
            currency="INR",
            expected_status=status.HTTP_409_CONFLICT,
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-DP-1",
            order_id="ORD-DP-1-NEW",
            amount="100.00",
            currency="INR",
            expected_status=status.HTTP_409_CONFLICT,
        )

        # Invalid bank CSV -> 400 FAILED batch
        self._upload_bank_csv(
            finance_client,
            csv_text="settlement_reference,currency\nSTL-BAD,INR\n",
            file_name="invalid_headers.csv",
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        # Partial bank CSV (1 valid row + 1 invalid unknown gateway row) -> 201 COMPLETED & eligible
        partial_csv = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-PARTIAL-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-DP-1,100.00",
                "STL-PARTIAL-BAD,2026-11-28,INR,50.00,0.00,0.00,0.00,50.00,GW-DOES-NOT-EXIST,50.00",
            ]
        )
        partial_resp = self._upload_bank_csv(
            finance_client,
            csv_text=partial_csv,
            file_name="partial_bank.csv",
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertTrue(partial_resp.data["is_eligible_for_reconciliation"])
        self.assertEqual(partial_resp.data["successful_records"], 1)
        self.assertEqual(partial_resp.data["failed_records"], 1)

        # Duplicate upload of same partial CSV -> 409 Conflict + IMPORT_DUPLICATE_REJECTED
        self._upload_bank_csv(
            finance_client,
            csv_text=partial_csv,
            file_name="partial_bank_copy.csv",
            expected_status=status.HTTP_409_CONFLICT,
        )

        # Reconciliation includes partial batch, sets warning flag, excludes FAILED batch
        run_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run_resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(run_resp.data["has_partial_bank_import"])
        self.assertEqual(run_resp.data["bank_batch_count"], 1)
        self.assertEqual(run_resp.data["matched_count"], 2)

        recon_summary = finance_client.get(reverse("report-reconciliation-summary"))
        self.assertEqual(recon_summary.status_code, status.HTTP_200_OK)
        self.assertEqual(recon_summary.data["runs"]["partial_import_runs"], 1)
        self.assertEqual(recon_summary.data["results"]["fully_matched_orders"], 1)

        import_summary = finance_client.get(reverse("report-import-summary"))
        self.assertEqual(import_summary.status_code, status.HTTP_200_OK)
        self.assertEqual(import_summary.data["batches"]["total_batches"], 2)
        self.assertEqual(import_summary.data["batches"]["completed_batches"], 1)
        self.assertEqual(import_summary.data["batches"]["failed_batches"], 1)
        self.assertEqual(import_summary.data["batches"]["partial_batches"], 1)
        dup_events = import_summary.data["duplicate_rejection_events"]
        self.assertEqual(dup_events["duplicate_upload_rejections"], 1)
        self.assertEqual(dup_events["duplicate_business_transaction_rejections"], 1)
        self.assertEqual(dup_events["duplicate_gateway_transaction_rejections"], 1)

    def test_failure_rollback_preserves_completed_run_and_recovers_cleanly(self) -> None:
        """Simulated CSV and Tier 2 DB failures roll back cleanly, preserve prior COMPLETED run for reports, and retry cleanly."""
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, _ = self._create_finance_user_via_api(
            admin_client,
            username="fail_rec_fin",
            email="fail_rec_fin@example.com",
        )

        self._post_business_txn(
            finance_client,
            txn_id="BUS-FR-1",
            order_id="ORD-FR-1",
            amount="100.00",
            currency="INR",
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-FR-1",
            order_id="ORD-FR-1",
            amount="100.00",
            currency="INR",
        )
        csv_1 = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-FR-1,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-FR-1,100.00",
            ]
        )
        self._upload_bank_csv(finance_client, csv_text=csv_1, file_name="stl_fr_1.csv")

        run1_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run1_resp.status_code, status.HTTP_201_CREATED)
        run1_id = run1_resp.data["id"]

        # Prepare second transaction + simulated mid-CSV upload DatabaseError -> rollback + FAILED batch
        self._post_business_txn(
            finance_client,
            txn_id="BUS-FR-2",
            order_id="ORD-FR-2",
            amount="50.00",
            currency="USD",
        )
        self._post_gateway_txn(
            finance_client,
            txn_id="GW-FR-2",
            order_id="ORD-FR-2",
            amount="50.00",
            currency="USD",
        )
        csv_2 = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-FR-2,2026-11-29,USD,50.00,0.00,0.00,0.00,50.00,GW-FR-2,50.00",
            ]
        )
        with patch.object(
            BankSettlementItem,
            "save",
            side_effect=DatabaseError("simulated settlement item crash"),
        ):
            with self.assertRaisesMessage(DatabaseError, "simulated settlement item crash"):
                self._upload_bank_csv(
                    finance_client,
                    csv_text=csv_2,
                    file_name="stl_fr_2.csv",
                    expected_status=None,
                )

        self.assertFalse(BankSettlement.objects.filter(settlement_reference="STL-FR-2").exists())
        failed_batch = ImportBatch.objects.get(file_name="stl_fr_2.csv")
        self.assertEqual(failed_batch.import_status, ImportBatch.ImportStatus.FAILED)

        # Retry exact same CSV succeeds
        retry_csv_resp = self._upload_bank_csv(
            finance_client,
            csv_text=csv_2,
            file_name="stl_fr_2.csv",
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(retry_csv_resp.data["settlements_created"], 1)

        # Simulated Tier 2 ReconciliationResult bulk_create failure -> marks Run 2 FAILED without orphans
        with patch(
            "apps.reconciliation.services.ReconciliationResult.objects.bulk_create",
            side_effect=DatabaseError("simulated tier 2 persistence failure"),
        ):
            with self.assertRaisesMessage(DatabaseError, "simulated tier 2 persistence failure"):
                finance_client.post(
                    reverse("reconciliation-run-list-create"),
                    {"confirm_rerun": False},
                    format="json",
                )

        failed_run = ReconciliationRun.objects.filter(run_status=ReconciliationRun.RunStatus.FAILED).get()
        self.assertEqual(ReconciliationResult.objects.filter(reconciliation_run=failed_run).count(), 0)
        self.assertTrue(
            AuditLog.objects.filter(
                action="RECONCILIATION_RUN_FAILED",
                entity_id=str(failed_run.id),
            ).exists()
        )

        # Prior COMPLETED Run 1 remains active default for reports while Run 2 is FAILED
        summary_while_failed = finance_client.get(reverse("report-reconciliation-summary"))
        self.assertEqual(summary_while_failed.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_while_failed.data["runs"]["total_runs"], 2)
        self.assertEqual(summary_while_failed.data["runs"]["completed_runs"], 1)
        self.assertEqual(summary_while_failed.data["runs"]["failed_runs"], 1)
        self.assertEqual(summary_while_failed.data["results"]["scope_run_id"], run1_id)

        # Retry reconciliation succeeds in Run 3 and updates reports
        run3_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run3_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(run3_resp.data["matched_count"], 4)

        summary_recovered = finance_client.get(reverse("report-reconciliation-summary"))
        self.assertEqual(summary_recovered.data["results"]["scope_run_id"], run3_resp.data["id"])
        self.assertEqual(summary_recovered.data["results"]["fully_matched_orders"], 2)

    def test_post_reconciliation_source_immutability_and_protect_constraints(self) -> None:
        """Enforce 405/ORM source immutability, PROTECT user deletion blocks, and invariant history post-exception."""
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, finance_user = self._create_finance_user_via_api(
            admin_client,
            username="immut_fin",
            email="immut_fin@example.com",
        )

        bus_resp = self._post_business_txn(
            finance_client,
            txn_id="BUS-IMM-1",
            order_id="ORD-IMM-1",
            amount="300.00",
            currency="INR",
        )
        gw_resp = self._post_gateway_txn(
            finance_client,
            txn_id="GW-IMM-1",
            order_id="ORD-IMM-1",
            amount="280.00",
            currency="INR",
        )
        csv_text = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-IMM-1,2026-11-28,INR,280.00,0.00,0.00,0.00,280.00,GW-IMM-1,280.00",
            ]
        )
        self._upload_bank_csv(finance_client, csv_text=csv_text, file_name="stl_imm_1.csv")

        run_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        run_id = run_resp.data["id"]
        original_snapshot = dict(run_resp.data["snapshot_scope"])

        # Resolve the generated mismatch exception
        exc_id = finance_client.get(
            reverse("exception-list"),
            {"reconciliation_run": str(run_id)},
        ).data["results"][0]["id"]
        finance_client.post(
            reverse("exception-investigate", args=[exc_id]),
            {"investigation_notes": "Checking immutability"},
            format="json",
        )
        admin_client.post(
            reverse("exception-resolve", args=[exc_id]),
            {"resolution_notes": "Resolved cleanly"},
            format="json",
        )

        # API PATCH/DELETE blocked with 405 across protected financial source endpoints
        bus_id = bus_resp.data["id"]
        gw_id = gw_resp.data["id"]
        stl_id = BankSettlement.objects.get(settlement_reference="STL-IMM-1").id

        for detail_url in (
            reverse("business-transaction-detail", args=[bus_id]),
            reverse("gateway-transaction-detail", args=[gw_id]),
            reverse("bank-settlement-detail", args=[stl_id]),
        ):
            self.assertEqual(
                admin_client.patch(detail_url, {}, format="json").status_code,
                status.HTTP_405_METHOD_NOT_ALLOWED,
            )
            self.assertEqual(
                admin_client.delete(detail_url).status_code,
                status.HTTP_405_METHOD_NOT_ALLOWED,
            )

        # ORM update/delete protections remain enforced on all source models
        bus_obj = BusinessTransaction.objects.get(pk=bus_id)
        gw_obj = GatewayTransaction.objects.get(pk=gw_id)
        stl_obj = BankSettlement.objects.get(pk=stl_id)
        stl_item = BankSettlementItem.objects.get(settlement=stl_obj)

        for model_cls, obj in (
            (BusinessTransaction, bus_obj),
            (GatewayTransaction, gw_obj),
            (BankSettlement, stl_obj),
            (BankSettlementItem, stl_item),
        ):
            with self.assertRaises(ImmutableSourceRecordError):
                obj.delete()
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.filter(pk=obj.pk).delete()

        # Exception transitions did not alter source amounts or Run 1 snapshot/counters
        bus_obj.refresh_from_db()
        gw_obj.refresh_from_db()
        self.assertEqual(str(bus_obj.amount), "300.00")
        self.assertEqual(str(gw_obj.amount), "280.00")

        run_after = finance_client.get(reverse("reconciliation-run-detail", args=[run_id])).data
        self.assertEqual(run_after["snapshot_scope"], original_snapshot)
        self.assertEqual(run_after["matched_count"], run_resp.data["matched_count"])
        self.assertEqual(run_after["mismatched_count"], run_resp.data["mismatched_count"])

        # User deletion blocked by PROTECT relationships across imports/payments/reconciliation/exceptions
        with self.assertRaises(ProtectedError):
            finance_user.delete()
        with self.assertRaises(ProtectedError):
            self.admin_user.delete()
