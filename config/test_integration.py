"""Phase 9.3 cross-module integration and end-to-end workflow tests."""

import hashlib
from decimal import Decimal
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
BUSINESS_CSV_HEADER = (
    "business_transaction_id,order_id,amount,currency,payment_status,transaction_date"
)
GATEWAY_CSV_HEADER = (
    "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date"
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

    def _upload_csv_endpoint(
        self,
        client: APIClient,
        *,
        url_name: str,
        csv_text: str,
        file_name: str,
        expected_status: int | None = status.HTTP_201_CREATED,
    ):
        from apps.imports.worker_services import drain_queued_import_jobs

        uploaded = SimpleUploadedFile(
            file_name,
            csv_text.encode("utf-8"),
            content_type="text/csv",
        )
        resp = client.post(
            reverse(url_name),
            data={"file": uploaded},
            format="multipart",
        )
        if expected_status is not None and expected_status != status.HTTP_201_CREATED:
            self.assertEqual(resp.status_code, expected_status, resp.data)
            return resp

        if expected_status == status.HTTP_201_CREATED:
            self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED, resp.data)

        if resp.status_code != status.HTTP_202_ACCEPTED:
            return resp

        drain_queued_import_jobs(worker_id="integration-test-worker")
        poll_resp = client.get(resp.data["status_url"])
        self.assertEqual(poll_resp.status_code, status.HTTP_200_OK, poll_resp.data)
        hydrated = dict(poll_resp.data)
        hydrated["transactions_created"] = hydrated.get("successful_records", 0)
        hydrated["errors"] = hydrated.get("error_summary", [])
        poll_resp.data = hydrated
        return poll_resp

    def _upload_business_csv(
        self,
        client: APIClient,
        *,
        csv_text: str,
        file_name: str,
        expected_status: int | None = status.HTTP_201_CREATED,
    ):
        return self._upload_csv_endpoint(
            client,
            url_name="import-business-transactions",
            csv_text=csv_text,
            file_name=file_name,
            expected_status=expected_status,
        )

    def _upload_gateway_csv(
        self,
        client: APIClient,
        *,
        csv_text: str,
        file_name: str,
        expected_status: int | None = status.HTTP_201_CREATED,
    ):
        return self._upload_csv_endpoint(
            client,
            url_name="import-gateway-transactions",
            csv_text=csv_text,
            file_name=file_name,
            expected_status=expected_status,
        )

    def _upload_bank_csv(
        self,
        client: APIClient,
        *,
        csv_text: str,
        file_name: str,
        expected_status: int | None = status.HTTP_201_CREATED,
    ):
        return self._upload_csv_endpoint(
            client,
            url_name="import-bank-settlements",
            csv_text=csv_text,
            file_name=file_name,
            expected_status=expected_status,
        )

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

        # Invalid structural headers rejected synchronously with 400 before staging
        self._upload_bank_csv(
            finance_client,
            csv_text="settlement_reference,currency\nSTL-BAD,INR\n",
            file_name="invalid_headers.csv",
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        # Bank CSV with all invalid rows -> accepted async (202), marked FAILED by worker
        all_bad_resp = self._upload_bank_csv(
            finance_client,
            csv_text=f"{BANK_CSV_HEADER}\nSTL-BAD,2026-11-28,INR,100.00,0.00,0.00,0.00,100.00,GW-NOPE,100.00\n",
            file_name="all_invalid_rows.csv",
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(all_bad_resp.data["import_status"], ImportBatch.ImportStatus.FAILED)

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
            BankSettlementItem.objects,
            "bulk_create",
            side_effect=DatabaseError("simulated settlement item crash"),
        ):
            crash_resp = self._upload_bank_csv(
                finance_client,
                csv_text=csv_2,
                file_name="stl_fr_2.csv",
                expected_status=None,
            )
            self.assertEqual(crash_resp.data["import_status"], ImportBatch.ImportStatus.FAILED)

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

    def test_three_csv_imports_through_reconciliation_exceptions_and_all_reports(self) -> None:
        """
        Execute full CSV-only API pipeline without ORM source seeding:
        Business CSV + Gateway CSV + Bank CSV -> Reconciliation -> Results -> Exceptions -> 4 Reports.
        """
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, finance_user = self._create_finance_user_via_api(
            admin_client,
            username="csv_e2e_finance",
            email="csv_e2e_finance@example.com",
        )

        # 1. Business Transactions CSV upload (3 INR + 1 USD)
        business_csv = "\n".join(
            [
                BUSINESS_CSV_HEADER,
                "BUS-CSV-1,ORD-CSV-E2E-1,100.00,INR,SUCCESS,2026-12-01T10:00:00Z",
                "BUS-CSV-2,ORD-CSV-E2E-2,250.00,INR,SUCCESS,2026-12-01T11:00:00Z",
                "BUS-CSV-3,ORD-CSV-E2E-3,150.00,INR,SUCCESS,2026-12-01T12:00:00Z",
                "BUS-CSV-4,ORD-CSV-E2E-4,75.50,USD,SUCCESS,2026-12-01T13:00:00Z",
            ]
        )
        bus_resp = self._upload_business_csv(
            finance_client,
            csv_text=business_csv,
            file_name="business_e2e.csv",
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(bus_resp.data["source_type"], ImportBatch.SourceType.BUSINESS)
        self.assertEqual(bus_resp.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(bus_resp.data["total_records"], 4)
        self.assertEqual(bus_resp.data["successful_records"], 4)
        self.assertEqual(bus_resp.data["failed_records"], 0)
        self.assertEqual(bus_resp.data["transactions_created"], 4)
        self.assertTrue(bus_resp.data["is_eligible_for_reconciliation"])
        self.assertEqual(bus_resp.data["errors"], [])

        bus_batch_id = bus_resp.data["batch_id"]
        bus_batch_detail = finance_client.get(reverse("import-batch-detail", args=[bus_batch_id]))
        self.assertEqual(bus_batch_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(bus_batch_detail.data["uploaded_by"]["id"], finance_user.id)

        bus_qs = BusinessTransaction.objects.filter(import_batch_id=bus_batch_id)
        self.assertEqual(bus_qs.count(), 4)
        self.assertTrue(all(t.created_by_id == finance_user.id for t in bus_qs))

        # 2. Gateway Transactions CSV upload (3 INR including ORD-CSV-E2E-2 discrepancy + 1 USD)
        gateway_csv = "\n".join(
            [
                GATEWAY_CSV_HEADER,
                "GW-CSV-1,ORD-CSV-E2E-1,100.00,INR,SUCCESS,2026-12-01T10:05:00Z",
                "GW-CSV-2,ORD-CSV-E2E-2,200.00,INR,SUCCESS,2026-12-01T11:05:00Z",
                "GW-CSV-3,ORD-CSV-E2E-3,150.00,INR,SUCCESS,2026-12-01T12:05:00Z",
                "GW-CSV-4,ORD-CSV-E2E-4,75.50,USD,SUCCESS,2026-12-01T13:05:00Z",
            ]
        )
        gw_resp = self._upload_gateway_csv(
            finance_client,
            csv_text=gateway_csv,
            file_name="gateway_e2e.csv",
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(gw_resp.data["source_type"], ImportBatch.SourceType.GATEWAY)
        self.assertEqual(gw_resp.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(gw_resp.data["total_records"], 4)
        self.assertEqual(gw_resp.data["successful_records"], 4)
        self.assertEqual(gw_resp.data["failed_records"], 0)
        self.assertEqual(gw_resp.data["transactions_created"], 4)
        self.assertTrue(gw_resp.data["is_eligible_for_reconciliation"])
        self.assertEqual(gw_resp.data["errors"], [])

        gw_batch_id = gw_resp.data["batch_id"]
        gw_batch_detail = finance_client.get(reverse("import-batch-detail", args=[gw_batch_id]))
        self.assertEqual(gw_batch_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(gw_batch_detail.data["uploaded_by"]["id"], finance_user.id)

        gw_qs = GatewayTransaction.objects.filter(import_batch_id=gw_batch_id)
        self.assertEqual(gw_qs.count(), 4)
        self.assertTrue(all(t.created_by_id == finance_user.id for t in gw_qs))

        # 3. Bank Settlement CSV upload (2 settlements, 4 items linking imported Gateway rows)
        bank_csv = "\n".join(
            [
                BANK_CSV_HEADER,
                "STL-CSV-INR,2026-12-01,INR,460.00,10.00,0.00,0.00,450.00,GW-CSV-1,100.00",
                "STL-CSV-INR,2026-12-01,INR,460.00,10.00,0.00,0.00,450.00,GW-CSV-2,200.00",
                "STL-CSV-INR,2026-12-01,INR,460.00,10.00,0.00,0.00,450.00,GW-CSV-3,140.00",
                "STL-CSV-USD,2026-12-01,USD,75.50,2.50,0.00,0.00,73.00,GW-CSV-4,75.50",
            ]
        )
        bank_resp = self._upload_bank_csv(
            finance_client,
            csv_text=bank_csv,
            file_name="bank_e2e.csv",
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(bank_resp.data["source_type"], ImportBatch.SourceType.BANK)
        self.assertEqual(bank_resp.data["import_status"], ImportBatch.ImportStatus.COMPLETED)
        self.assertEqual(bank_resp.data["total_records"], 4)
        self.assertEqual(bank_resp.data["successful_records"], 4)
        self.assertEqual(bank_resp.data["failed_records"], 0)
        self.assertEqual(bank_resp.data["settlements_created"], 2)
        self.assertTrue(bank_resp.data["is_eligible_for_reconciliation"])
        self.assertEqual(bank_resp.data["errors"], [])

        bank_batch_id = bank_resp.data["batch_id"]
        bank_batch_detail = finance_client.get(reverse("import-batch-detail", args=[bank_batch_id]))
        self.assertEqual(bank_batch_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(bank_batch_detail.data["uploaded_by"]["id"], finance_user.id)

        stl_qs = BankSettlement.objects.filter(import_batch_id=bank_batch_id)
        self.assertEqual(stl_qs.count(), 2)
        self.assertTrue(all(s.created_by_id == finance_user.id for s in stl_qs))
        stl_inr = stl_qs.get(settlement_reference="STL-CSV-INR")
        stl_usd = stl_qs.get(settlement_reference="STL-CSV-USD")
        self.assertEqual(BankSettlementItem.objects.filter(settlement=stl_inr).count(), 3)
        self.assertEqual(BankSettlementItem.objects.filter(settlement=stl_usd).count(), 1)
        self.assertEqual(
            set(
                BankSettlementItem.objects.filter(settlement=stl_inr).values_list(
                    "gateway_transaction__gateway_transaction_id",
                    flat=True,
                )
            ),
            {"GW-CSV-1", "GW-CSV-2", "GW-CSV-3"},
        )

        # 4. Trigger reconciliation via API
        run_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run_resp.status_code, status.HTTP_201_CREATED, run_resp.data)
        run_id = run_resp.data["id"]
        self.assertEqual(run_resp.data["run_status"], ReconciliationRun.RunStatus.COMPLETED)
        self.assertFalse(run_resp.data["is_rerun"])
        self.assertFalse(run_resp.data["has_partial_bank_import"])
        self.assertEqual(run_resp.data["partial_import_warnings"], [])
        self.assertEqual(run_resp.data["business_batch_count"], 1)
        self.assertEqual(run_resp.data["gateway_batch_count"], 1)
        self.assertEqual(run_resp.data["bank_batch_count"], 1)
        self.assertEqual(run_resp.data["total_records"], 6)
        self.assertEqual(run_resp.data["matched_count"], 3)
        self.assertEqual(run_resp.data["mismatched_count"], 3)

        scope = run_resp.data["snapshot_scope"]
        self.assertEqual(scope["business_batch_ids"], [bus_batch_id])
        self.assertEqual(scope["gateway_batch_ids"], [gw_batch_id])
        self.assertEqual(scope["bank_batch_ids"], [bank_batch_id])
        self.assertEqual(sorted(scope["business_transaction_ids"]), sorted(bus_qs.values_list("id", flat=True)))
        self.assertEqual(sorted(scope["gateway_transaction_ids"]), sorted(gw_qs.values_list("id", flat=True)))
        self.assertEqual(sorted(scope["bank_settlement_ids"]), sorted([stl_inr.id, stl_usd.id]))
        self.assertEqual(len(scope["bank_settlement_item_ids"]), 4)

        # 5. Retrieve and verify all 6 reconciliation results (4 ORDER_TRANSACTION + 2 SETTLEMENT_GROSS)
        results_resp = finance_client.get(
            reverse("reconciliation-result-list"),
            {"reconciliation_run": str(run_id)},
        )
        self.assertEqual(results_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(results_resp.data["count"], 6)
        order_results = {
            row["order_id"]: row
            for row in results_resp.data["results"]
            if row["record_type"] == ReconciliationResult.RecordType.ORDER_TRANSACTION
        }
        gross_results = {
            row["bank_settlement"]: row
            for row in results_resp.data["results"]
            if row["record_type"] == ReconciliationResult.RecordType.SETTLEMENT_GROSS
        }
        self.assertEqual(len(order_results), 4)
        self.assertEqual(len(gross_results), 2)

        r1 = order_results["ORD-CSV-E2E-1"]
        self.assertEqual(r1["payment_match_status"], "MATCHED")
        self.assertEqual(r1["settlement_match_status"], "INCLUDED")
        self.assertEqual(r1["review_status"], "NOT_REQUIRED")
        self.assertEqual(r1["business_currency"], "INR")
        self.assertEqual(r1["gateway_currency"], "INR")
        self.assertEqual(r1["settlement_currency"], "INR")
        self.assertEqual(Decimal(r1["business_amount"]), Decimal("100.00"))
        self.assertEqual(Decimal(r1["gateway_amount"]), Decimal("100.00"))
        self.assertEqual(Decimal(r1["settlement_item_amount"]), Decimal("100.00"))
        self.assertEqual(Decimal(r1["stage1_amount_difference"]), Decimal("0.00"))
        self.assertEqual(Decimal(r1["stage2_amount_difference"]), Decimal("0.00"))

        r2 = order_results["ORD-CSV-E2E-2"]
        self.assertEqual(r2["payment_match_status"], "AMOUNT_MISMATCH")
        self.assertEqual(r2["settlement_match_status"], "INCLUDED")
        self.assertEqual(r2["review_status"], "OPEN")
        self.assertEqual(r2["comparison_stage"], "PAYMENT")
        self.assertEqual(Decimal(r2["business_amount"]), Decimal("250.00"))
        self.assertEqual(Decimal(r2["gateway_amount"]), Decimal("200.00"))
        self.assertEqual(Decimal(r2["settlement_item_amount"]), Decimal("200.00"))
        self.assertEqual(Decimal(r2["stage1_amount_difference"]), Decimal("50.00"))
        self.assertEqual(Decimal(r2["stage2_amount_difference"]), Decimal("0.00"))
        self.assertEqual(Decimal(r2["amount_difference"]), Decimal("50.00"))

        r3 = order_results["ORD-CSV-E2E-3"]
        self.assertEqual(r3["payment_match_status"], "MATCHED")
        self.assertEqual(r3["settlement_match_status"], "SETTLEMENT_AMOUNT_MISMATCH")
        self.assertEqual(r3["review_status"], "OPEN")
        self.assertEqual(r3["comparison_stage"], "SETTLEMENT")
        self.assertEqual(Decimal(r3["business_amount"]), Decimal("150.00"))
        self.assertEqual(Decimal(r3["gateway_amount"]), Decimal("150.00"))
        self.assertEqual(Decimal(r3["settlement_item_amount"]), Decimal("140.00"))
        self.assertEqual(Decimal(r3["stage1_amount_difference"]), Decimal("0.00"))
        self.assertEqual(Decimal(r3["stage2_amount_difference"]), Decimal("10.00"))
        self.assertEqual(Decimal(r3["amount_difference"]), Decimal("10.00"))

        r4 = order_results["ORD-CSV-E2E-4"]
        self.assertEqual(r4["payment_match_status"], "MATCHED")
        self.assertEqual(r4["settlement_match_status"], "INCLUDED")
        self.assertEqual(r4["review_status"], "NOT_REQUIRED")
        self.assertEqual(r4["business_currency"], "USD")
        self.assertEqual(r4["gateway_currency"], "USD")
        self.assertEqual(r4["settlement_currency"], "USD")
        self.assertEqual(Decimal(r4["business_amount"]), Decimal("75.50"))
        self.assertEqual(Decimal(r4["gateway_amount"]), Decimal("75.50"))
        self.assertEqual(Decimal(r4["settlement_item_amount"]), Decimal("75.50"))
        self.assertEqual(Decimal(r4["stage1_amount_difference"]), Decimal("0.00"))
        self.assertEqual(Decimal(r4["stage2_amount_difference"]), Decimal("0.00"))

        g_inr = gross_results[stl_inr.id]
        self.assertIsNone(g_inr["payment_match_status"])
        self.assertEqual(g_inr["settlement_match_status"], "SETTLEMENT_AMOUNT_MISMATCH")
        self.assertEqual(g_inr["review_status"], "OPEN")
        self.assertEqual(g_inr["settlement_currency"], "INR")
        self.assertEqual(Decimal(g_inr["settlement_item_amount"]), Decimal("440.00"))
        self.assertEqual(Decimal(g_inr["stage2_amount_difference"]), Decimal("20.00"))
        self.assertEqual(Decimal(g_inr["amount_difference"]), Decimal("20.00"))

        g_usd = gross_results[stl_usd.id]
        self.assertIsNone(g_usd["payment_match_status"])
        self.assertEqual(g_usd["settlement_match_status"], "INCLUDED")
        self.assertEqual(g_usd["review_status"], "NOT_REQUIRED")
        self.assertEqual(g_usd["settlement_currency"], "USD")
        self.assertEqual(Decimal(g_usd["settlement_item_amount"]), Decimal("75.50"))
        self.assertEqual(Decimal(g_usd["stage2_amount_difference"]), Decimal("0.00"))

        # 6. Verify generated exceptions and investigate + resolve Stage 1 mismatch
        exc_resp = finance_client.get(
            reverse("exception-list"),
            {"reconciliation_run": str(run_id)},
        )
        self.assertEqual(exc_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(exc_resp.data["count"], 3)
        self.assertTrue(all(row["review_status"] == "OPEN" for row in exc_resp.data["results"]))
        self.assertEqual(
            {row["order_id"] for row in exc_resp.data["results"] if row["order_id"] is not None},
            {"ORD-CSV-E2E-2", "ORD-CSV-E2E-3"},
        )
        self.assertEqual(
            {
                row["bank_settlement"]
                for row in exc_resp.data["results"]
                if row["record_type"] == ReconciliationResult.RecordType.SETTLEMENT_GROSS
            },
            {stl_inr.id},
        )

        pay_exc_id = next(
            row["id"] for row in exc_resp.data["results"] if row["order_id"] == "ORD-CSV-E2E-2"
        )
        inv_resp = finance_client.post(
            reverse("exception-investigate", args=[pay_exc_id]),
            {"investigation_notes": "Confirmed payment amount gap from CSV batches"},
            format="json",
        )
        self.assertEqual(inv_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(inv_resp.data["review_status"], "INVESTIGATING")

        resolve_resp = admin_client.post(
            reverse("exception-resolve", args=[pay_exc_id]),
            {"resolution_notes": "Approved payment variance adjustment"},
            format="json",
        )
        self.assertEqual(resolve_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resolve_resp.data["review_status"], "RESOLVED")
        self.assertEqual(len(resolve_resp.data["audit_history"]), 2)
        self.assertEqual(
            [ev["action"] for ev in resolve_resp.data["audit_history"]],
            ["EXCEPTION_INVESTIGATION_STARTED", "EXCEPTION_RESOLVED"],
        )

        # 7. Verify all four report endpoints against the CSV-imported and reconciled dataset
        # 7a. Financial Summary (both unfiltered and date-filtered)
        for fin_params in ({}, {"date_from": "2026-12-01", "date_to": "2026-12-01"}):
            fin_resp = finance_client.get(reverse("report-financial-summary"), fin_params)
            self.assertEqual(fin_resp.status_code, status.HTTP_200_OK, fin_resp.data)
            self.assertEqual(fin_resp.data["reconciliation_differences"]["scope_mode"], "latest_completed_run")
            self.assertEqual(fin_resp.data["reconciliation_differences"]["scope_run_id"], run_id)

            inr_src = fin_resp.data["source_totals"]["currencies"]["INR"]
            self.assertEqual(inr_src["business_transactions"]["count"], 3)
            self.assertEqual(Decimal(inr_src["business_transactions"]["total_amount"]), Decimal("500.00"))
            self.assertEqual(inr_src["gateway_transactions"]["count"], 3)
            self.assertEqual(Decimal(inr_src["gateway_transactions"]["total_amount"]), Decimal("450.00"))
            self.assertEqual(inr_src["bank_settlements"]["count"], 1)
            self.assertEqual(Decimal(inr_src["bank_settlements"]["gross_amount"]), Decimal("460.00"))
            self.assertEqual(Decimal(inr_src["bank_settlements"]["fee_amount"]), Decimal("10.00"))
            self.assertEqual(Decimal(inr_src["bank_settlements"]["refund_amount"]), Decimal("0.00"))
            self.assertEqual(Decimal(inr_src["bank_settlements"]["adjustment_amount"]), Decimal("0.00"))
            self.assertEqual(Decimal(inr_src["bank_settlements"]["net_amount"]), Decimal("450.00"))
            self.assertEqual(inr_src["same_currency_settlement_items"]["item_count"], 3)
            self.assertEqual(Decimal(inr_src["same_currency_settlement_items"]["total_item_amount"]), Decimal("440.00"))

            usd_src = fin_resp.data["source_totals"]["currencies"]["USD"]
            self.assertEqual(usd_src["business_transactions"]["count"], 1)
            self.assertEqual(Decimal(usd_src["business_transactions"]["total_amount"]), Decimal("75.50"))
            self.assertEqual(usd_src["gateway_transactions"]["count"], 1)
            self.assertEqual(Decimal(usd_src["gateway_transactions"]["total_amount"]), Decimal("75.50"))
            self.assertEqual(usd_src["bank_settlements"]["count"], 1)
            self.assertEqual(Decimal(usd_src["bank_settlements"]["gross_amount"]), Decimal("75.50"))
            self.assertEqual(Decimal(usd_src["bank_settlements"]["fee_amount"]), Decimal("2.50"))
            self.assertEqual(Decimal(usd_src["bank_settlements"]["net_amount"]), Decimal("73.00"))
            self.assertEqual(usd_src["same_currency_settlement_items"]["item_count"], 1)
            self.assertEqual(Decimal(usd_src["same_currency_settlement_items"]["total_item_amount"]), Decimal("75.50"))

            inr_diff = fin_resp.data["reconciliation_differences"]["currencies"]["INR"]
            self.assertEqual(inr_diff["stage1_payment"]["comparable_count"], 3)
            self.assertEqual(inr_diff["stage1_payment"]["discrepancy_count"], 1)
            self.assertEqual(Decimal(inr_diff["stage1_payment"]["net_signed_difference"]), Decimal("50.00"))
            self.assertEqual(Decimal(inr_diff["stage1_payment"]["sum_absolute_differences"]), Decimal("50.00"))
            self.assertEqual(inr_diff["stage2_order_settlement"]["comparable_count"], 3)
            self.assertEqual(inr_diff["stage2_order_settlement"]["discrepancy_count"], 1)
            self.assertEqual(Decimal(inr_diff["stage2_order_settlement"]["net_signed_difference"]), Decimal("10.00"))
            self.assertEqual(Decimal(inr_diff["stage2_order_settlement"]["sum_absolute_differences"]), Decimal("10.00"))
            self.assertEqual(inr_diff["stage2_settlement_gross"]["comparable_count"], 1)
            self.assertEqual(inr_diff["stage2_settlement_gross"]["discrepancy_count"], 1)
            self.assertEqual(Decimal(inr_diff["stage2_settlement_gross"]["net_signed_difference"]), Decimal("20.00"))
            self.assertEqual(Decimal(inr_diff["stage2_settlement_gross"]["sum_absolute_differences"]), Decimal("20.00"))

            usd_diff = fin_resp.data["reconciliation_differences"]["currencies"]["USD"]
            for stage_name in ("stage1_payment", "stage2_order_settlement", "stage2_settlement_gross"):
                self.assertEqual(usd_diff[stage_name]["comparable_count"], 1)
                self.assertEqual(usd_diff[stage_name]["discrepancy_count"], 0)
                self.assertEqual(Decimal(usd_diff[stage_name]["net_signed_difference"]), Decimal("0.00"))
                self.assertEqual(Decimal(usd_diff[stage_name]["sum_absolute_differences"]), Decimal("0.00"))

        # 7b. Import Summary
        imp_resp = finance_client.get(reverse("report-import-summary"))
        self.assertEqual(imp_resp.status_code, status.HTTP_200_OK, imp_resp.data)
        self.assertEqual(imp_resp.data["batches"]["total_batches"], 3)
        self.assertEqual(imp_resp.data["batches"]["completed_batches"], 3)
        self.assertEqual(imp_resp.data["batches"]["failed_batches"], 0)
        self.assertEqual(imp_resp.data["batches"]["partial_batches"], 0)
        self.assertEqual(imp_resp.data["batches"]["total_records"], 12)
        self.assertEqual(imp_resp.data["batches"]["imported_records"], 12)
        self.assertEqual(imp_resp.data["batches"]["rejected_records"], 0)
        for src_type in ("BUSINESS", "GATEWAY", "BANK"):
            src_blk = imp_resp.data["by_source_type"][src_type]
            self.assertEqual(src_blk["total_batches"], 1)
            self.assertEqual(src_blk["completed_batches"], 1)
            self.assertEqual(src_blk["imported_records"], 4)
            self.assertEqual(src_blk["rejected_records"], 0)

        # 7c. Reconciliation Summary
        recon_resp = finance_client.get(reverse("report-reconciliation-summary"))
        self.assertEqual(recon_resp.status_code, status.HTTP_200_OK, recon_resp.data)
        self.assertEqual(recon_resp.data["runs"]["total_runs"], 1)
        self.assertEqual(recon_resp.data["runs"]["completed_runs"], 1)
        self.assertEqual(recon_resp.data["runs"]["failed_runs"], 0)
        self.assertEqual(recon_resp.data["results"]["scope_run_id"], run_id)
        self.assertEqual(recon_resp.data["results"]["total_results"], 6)
        self.assertEqual(recon_resp.data["results"]["fully_matched_orders"], 2)
        self.assertEqual(recon_resp.data["results"]["matched_payment_transactions"], 3)
        self.assertEqual(recon_resp.data["results"]["payment_mismatches"], 1)
        self.assertEqual(recon_resp.data["results"]["order_settlement_mismatches"], 1)
        self.assertEqual(recon_resp.data["results"]["clean_settlement_gross_records"], 1)
        self.assertEqual(recon_resp.data["results"]["settlement_gross_mismatches"], 1)

        # 7d. Exception Summary
        exc_rep = finance_client.get(reverse("report-exception-summary"))
        self.assertEqual(exc_rep.status_code, status.HTTP_200_OK, exc_rep.data)
        self.assertEqual(exc_rep.data["scope_run_id"], run_id)
        self.assertEqual(exc_rep.data["scope_run_status"], "COMPLETED")
        self.assertEqual(exc_rep.data["totals"]["total_exceptions"], 3)
        self.assertEqual(exc_rep.data["totals"]["resolved_count"], 1)
        self.assertEqual(exc_rep.data["totals"]["open_count"], 2)
        self.assertEqual(exc_rep.data["totals"]["investigating_count"], 0)
        self.assertEqual(Decimal(exc_rep.data["resolution_statistics"]["resolution_rate_percent"]), Decimal("33.33"))
        self.assertTrue(len(exc_rep.data["by_mismatch_reason"]) >= 1)

    def test_partial_business_gateway_and_bank_csv_imports_in_reconciliation_workflow(self) -> None:
        """Partial Business, Gateway, and Bank CSVs emit ordered warnings and scoped Stage 1/2 notes."""
        admin_client, _ = self._login_client(
            username=self.admin_user.username,
            password=self.admin_password,
        )
        finance_client, _ = self._create_finance_user_via_api(
            admin_client,
            username="e2e_partial_all_fin",
            email="e2e_partial_all_fin@example.com",
        )

        # 1. Partial Business CSV: 2 valid rows + 1 invalid row (EUR currency)
        bus_csv = "\n".join(
            [
                "business_transaction_id,order_id,amount,currency,payment_status,transaction_date",
                "BUS-PA-1,ORD-PA-MATCH,100.00,INR,SUCCESS,2026-12-02T10:00:00Z",
                "BUS-PA-2,ORD-PA-MISS-GW,200.00,INR,SUCCESS,2026-12-02T10:05:00Z",
                "BUS-PA-BAD,ORD-PA-MISS-BUS,150.00,EUR,SUCCESS,2026-12-02T10:10:00Z",
            ]
        )
        bus_resp = self._upload_business_csv(
            finance_client,
            csv_text=bus_csv,
            file_name="partial_e2e_bus.csv",
        )
        bus_batch_id = bus_resp.data["batch_id"]
        self.assertEqual(bus_resp.data["successful_records"], 2)
        self.assertEqual(bus_resp.data["failed_records"], 1)

        # 2. Partial Gateway CSV: 2 valid rows + 1 invalid row (negative amount)
        gw_csv = "\n".join(
            [
                "gateway_transaction_id,order_id,amount,currency,payment_status,transaction_date",
                "GW-PA-1,ORD-PA-MATCH,100.00,INR,SUCCESS,2026-12-02T10:01:00Z",
                "GW-PA-BAD,ORD-PA-MISS-GW,-5.00,INR,SUCCESS,2026-12-02T10:06:00Z",
                "GW-PA-3,ORD-PA-MISS-BUS,150.00,INR,SUCCESS,2026-12-02T10:11:00Z",
            ]
        )
        gw_resp = self._upload_gateway_csv(
            finance_client,
            csv_text=gw_csv,
            file_name="partial_e2e_gw.csv",
        )
        gw_batch_id = gw_resp.data["batch_id"]
        self.assertEqual(gw_resp.data["successful_records"], 2)
        self.assertEqual(gw_resp.data["failed_records"], 1)

        # 3. Partial Bank CSV: 1 valid settled item + 1 invalid unknown gateway reference
        bank_csv = "\n".join(
            [
                "settlement_reference,settlement_date,currency,gross_amount,fee_amount,refund_amount,adjustment_amount,net_amount,gateway_transaction_id,item_amount",
                "STL-PA-1,2026-12-02,INR,100.00,2.00,0.00,0.00,98.00,GW-PA-1,100.00",
                "STL-PA-BAD,2026-12-02,INR,150.00,0.00,0.00,0.00,150.00,GW-DOES-NOT-EXIST,150.00",
            ]
        )
        bank_resp = self._upload_bank_csv(
            finance_client,
            csv_text=bank_csv,
            file_name="partial_e2e_bank.csv",
        )
        bank_batch_id = bank_resp.data["batch_id"]
        self.assertEqual(bank_resp.data["successful_records"], 1)
        self.assertEqual(bank_resp.data["failed_records"], 1)

        # 4. Trigger reconciliation and verify warnings preserve exact Bank string + detailed non-Bank strings
        run_resp = finance_client.post(
            reverse("reconciliation-run-list-create"),
            {"confirm_rerun": False},
            format="json",
        )
        self.assertEqual(run_resp.status_code, status.HTTP_201_CREATED, run_resp.data)
        self.assertTrue(run_resp.data["has_partial_bank_import"])
        self.assertEqual(
            run_resp.data["partial_import_warnings"],
            [
                (
                    f"Business import batch #{bus_batch_id} "
                    f"(BUSINESS, file 'partial_e2e_bus.csv', status=COMPLETED) "
                    f"completed with 2 succeeded, 1 failed, 3 total row(s)."
                ),
                (
                    f"Gateway import batch #{gw_batch_id} "
                    f"(GATEWAY, file 'partial_e2e_gw.csv', status=COMPLETED) "
                    f"completed with 2 succeeded, 1 failed, 3 total row(s)."
                ),
                f"Bank import batch #{bank_batch_id} ('partial_e2e_bank.csv') completed with 1 failed row(s).",
            ],
        )

        # 5. Inspect results & confirm status preservation + targeted Stage 1/2 warnings
        run_id = run_resp.data["id"]
        results_resp = finance_client.get(
            reverse("reconciliation-result-list"),
            {"reconciliation_run": run_id},
        )
        self.assertEqual(results_resp.status_code, status.HTTP_200_OK)
        order_results = {
            row["order_id"]: row
            for row in results_resp.data["results"]
            if row["record_type"] == "ORDER_TRANSACTION"
        }

        matched_row = order_results["ORD-PA-MATCH"]
        self.assertEqual(matched_row["payment_match_status"], "MATCHED")
        self.assertEqual(matched_row["settlement_match_status"], "INCLUDED")
        self.assertEqual(matched_row["review_status"], "NOT_REQUIRED")
        self.assertFalse(matched_row["has_partial_bank_import_warning"])
        self.assertEqual(matched_row["mismatch_reasons"], [])

        miss_gw = order_results["ORD-PA-MISS-GW"]
        self.assertEqual(miss_gw["payment_match_status"], "MISSING_IN_GATEWAY")
        self.assertEqual(miss_gw["review_status"], "OPEN")
        self.assertFalse(miss_gw["has_partial_bank_import_warning"])
        self.assertIn("incomplete gateway import", " ".join(miss_gw["mismatch_reasons"]))

        miss_bus = order_results["ORD-PA-MISS-BUS"]
        self.assertEqual(miss_bus["payment_match_status"], "MISSING_IN_BUSINESS")
        self.assertEqual(miss_bus["settlement_match_status"], "MISSING_FROM_SETTLEMENT")
        self.assertEqual(miss_bus["review_status"], "OPEN")
        self.assertTrue(miss_bus["has_partial_bank_import_warning"])
        joined_mb = " ".join(miss_bus["mismatch_reasons"])
        self.assertIn("incomplete business import", joined_mb)
        self.assertIn("incomplete bank import", joined_mb)

        # Bank exception filter continues returning only Bank-flagged exceptions
        bank_exc_resp = finance_client.get(
            reverse("exception-list"),
            {"reconciliation_run": run_id, "has_partial_bank_import_warning": "true"},
        )
        self.assertEqual(bank_exc_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {row["order_id"] for row in bank_exc_resp.data["results"]},
            {"ORD-PA-MISS-BUS"},
        )
