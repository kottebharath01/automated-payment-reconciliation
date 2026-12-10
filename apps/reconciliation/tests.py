"""Database model and constraint tests for Phase 6 ReconciliationRun and ReconciliationResult."""

import hashlib
import threading
import traceback
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, OperationalError, connection, connections, models as dj_models, transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError as DRFValidationError
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from apps.imports.models import ImportBatch
from apps.imports.validators import (
    MAX_MONETARY_AMOUNT,
    CsvValidationError,
    validate_decimal_amount,
)
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
    ImmutableSourceRecordError,
)
from apps.payments.validators import validate_monetary_amount
from apps.reconciliation.admin import ReconciliationResultAdmin, ReconciliationRunAdmin
from apps.reconciliation.exceptions import (
    ActiveReconciliationRunError,
    AggregatePrecisionExceededError,
    DuplicateReconciliationScopeError,
    EmptyReconciliationScopeError,
    ReconciliationError,
    ReconciliationIsolationError,
    ReconciliationLockTimeoutError,
    ReconciliationTransactionStateError,
    StaleRunAbortedError,
)
from apps.reconciliation.locking import (
    RECONCILIATION_TRIGGER_LOCK_ID,
    reconciliation_advisory_lock,
    validate_reconciliation_preconditions,
)
from apps.reconciliation.matching import (
    NON_SUCCESS_SETTLEMENT_REASON,
    _resolve_item_settlement,
    build_order_transaction_result,
    build_settlement_gross_result,
    evaluate_stage1,
    evaluate_stage2,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.reconciliation.recovery_services import (
    ReconciliationRecoveryConflictError,
    recover_stale_reconciliation_run,
)
from apps.reconciliation.serializers import (
    ReconciliationResultDetailSerializer,
    ReconciliationResultSerializer,
    ReconciliationRunDetailSerializer,
    TriggerReconciliationSerializer,
)
from apps.reconciliation.services import (
    get_reconciliation_results_queryset,
    get_reconciliation_runs_queryset,
    trigger_reconciliation,
)
from apps.reconciliation.snapshot import (
    capture_reconciliation_snapshot,
    compute_scope_hash,
    set_repeatable_read_isolation,
)
from apps.users.models import AuditLog, User


class ReconciliationRunModelTests(TestCase):
    """Verify ReconciliationRun fields, status/counter checks, rerun/FAILED rules, and PROTECT FK."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="recon_model_user",
            email="recon_model@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.scope_hash_a = hashlib.sha256(b"scope-a").hexdigest()
        self.scope_hash_b = hashlib.sha256(b"scope-b").hexdigest()
        self.sample_snapshot = {
            "business_batch_ids": [1],
            "gateway_batch_ids": [2],
            "bank_batch_ids": [3],
            "business_txn_ids": [10, 11],
            "gateway_txn_ids": [20, 21],
            "settlement_ids": [30],
            "settlement_item_ids": [40, 41],
        }

    def test_valid_run_statuses_scope_hash_json_snapshot_and_user_protect(self) -> None:
        """All approved statuses, scope_hash, JSON snapshot/warnings, and FK PROTECT behave cleanly."""
        running = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=self.scope_hash_a,
            snapshot_scope=self.sample_snapshot,
            has_partial_bank_import=True,
            partial_import_warnings=["Batch #3 had 1 failed row."],
            business_batch_count=1,
            gateway_batch_count=1,
            bank_batch_count=1,
            triggered_by=self.user,
        )
        running.full_clean()
        self.assertEqual(running.run_status, "RUNNING")
        self.assertEqual(running.snapshot_scope, self.sample_snapshot)
        self.assertEqual(running.partial_import_warnings, ["Batch #3 had 1 failed row."])
        self.assertIsNotNone(running.started_at)
        self.assertIsNone(running.completed_at)
        self.assertIn(f"#{running.id}", str(running))

        # Mark first run COMPLETED so active RUNNING slot is freed
        running.run_status = ReconciliationRun.RunStatus.COMPLETED
        running.total_records = 5
        running.matched_count = 3
        running.mismatched_count = 2
        running.completed_at = dj_timezone.now()
        running.full_clean()
        running.save()

        failed = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=self.scope_hash_b,
            snapshot_scope=self.sample_snapshot,
            error_message="Simulated runtime error",
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )
        failed.full_clean()
        self.assertEqual(failed.run_status, "FAILED")

        # User with ReconciliationRun history cannot be deleted (on_delete=PROTECT)
        with self.assertRaises(ProtectedError):
            self.user.delete()

    def test_invalid_status_and_counter_sum_rejected_by_model_and_db(self) -> None:
        """Invalid run_status and total_records != matched + mismatched fail cleanly at DB level."""
        bad_status = ReconciliationRun(
            run_status="CANCELLED",
            scope_hash=self.scope_hash_a,
            triggered_by=self.user,
        )
        with self.assertRaises(DjangoValidationError):
            bad_status.full_clean()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationRun.objects.create(
                    run_status="CANCELLED",
                    scope_hash=self.scope_hash_a,
                    triggered_by=self.user,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationRun.objects.create(
                    run_status=ReconciliationRun.RunStatus.COMPLETED,
                    scope_hash=self.scope_hash_a,
                    total_records=10,
                    matched_count=4,
                    mismatched_count=5,
                    triggered_by=self.user,
                )

    def test_single_active_running_constraint_and_multiple_completed_and_failed_same_scope(self) -> None:
        """DB enforces <=1 RUNNING run while allowing multiple COMPLETED reruns and FAILED retries."""
        active = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=self.scope_hash_a,
            snapshot_scope=self.sample_snapshot,
            triggered_by=self.user,
        )

        # Second concurrent RUNNING run (even different scope_hash) violates uniq_single_active_reconciliation_run
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationRun.objects.create(
                    run_status=ReconciliationRun.RunStatus.RUNNING,
                    scope_hash=self.scope_hash_b,
                    snapshot_scope=self.sample_snapshot,
                    triggered_by=self.user,
                )

        # Free RUNNING slot -> mark COMPLETED
        active.run_status = ReconciliationRun.RunStatus.COMPLETED
        active.completed_at = dj_timezone.now()
        active.save()

        # Multiple COMPLETED runs for same scope_hash allowed cleanly (reruns)
        rerun_ok = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=self.scope_hash_a,
            snapshot_scope=self.sample_snapshot,
            is_rerun=True,
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )
        self.assertTrue(rerun_ok.is_rerun)

        # Multiple FAILED runs for same scope_hash allowed cleanly (retry history preserved)
        fail_1 = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=self.scope_hash_b,
            error_message="First failure",
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )
        fail_2 = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=self.scope_hash_b,
            error_message="Second failure",
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )
        retry_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=self.scope_hash_b,
            is_rerun=False,
            triggered_by=self.user,
        )
        self.assertNotEqual(fail_1.id, fail_2.id)
        self.assertEqual(retry_run.run_status, "RUNNING")


class ReconciliationResultModelAndConstraintTests(TestCase):
    """Verify ReconciliationResult fields, Decimal precision, FKs, and bidirectional ReviewStatus constraint."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="recon_res_user",
            email="recon_res@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.dt = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="res_bank.csv",
            file_hash=hashlib.sha256(b"res-bank").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.bus_txn = BusinessTransaction.objects.create(
            business_transaction_id="BUS-RES-1",
            order_id="ORD-RES-1",
            amount=Decimal("250.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        self.gw_txn = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-RES-1",
            order_id="ORD-RES-1",
            amount=Decimal("250.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        self.settlement = BankSettlement.objects.create(
            settlement_reference="STL-RES-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("250.00"),
            fee_amount=Decimal("5.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("245.00"),
            import_batch=self.bank_batch,
            created_by=self.user,
        )
        self.run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"res-run").hexdigest(),
            total_records=2,
            matched_count=2,
            mismatched_count=0,
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )

    def test_valid_order_and_settlement_gross_results_and_decimal_precision(self) -> None:
        """Valid ORDER_TRANSACTION & SETTLEMENT_GROSS rows preserve Decimal precision & null differences."""
        order_res = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-RES-1",
            business_transaction=self.bus_txn,
            gateway_transaction=self.gw_txn,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("250.000"),
            business_currency="INR",
            gateway_amount=Decimal("250.000"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("250.000"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("0.00"),
            stage2_amount_difference=Decimal("0.00"),
            amount_difference=Decimal("0.00"),
        )
        order_res.full_clean()
        order_res.refresh_from_db()
        self.assertEqual(order_res.business_amount, Decimal("250.00"))
        self.assertEqual(order_res.amount_difference, Decimal("0.00"))
        self.assertIn("ORD-RES-1", str(order_res))

        # Valid NOT_CHECKED when no bank batches exist + MATCHED -> NOT_REQUIRED
        order_unchecked = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-RES-NOTCHK",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("100.00"),
            business_currency="USD",
            gateway_amount=Decimal("100.00"),
            gateway_currency="USD",
            settlement_item_amount=None,
            settlement_currency=None,
            stage1_amount_difference=Decimal("0.00"),
            stage2_amount_difference=None,
            amount_difference=Decimal("0.00"),
        )
        order_unchecked.full_clean()
        self.assertIsNone(order_unchecked.stage2_amount_difference)

        # Valid negative difference & nullable monetary fields (full_clean must pass on None)
        order_mismatch = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-RES-DIFF",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.MISSING_FROM_SETTLEMENT,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("100.00"),
            business_currency="INR",
            gateway_amount=Decimal("125.50"),
            gateway_currency="INR",
            settlement_item_amount=None,
            settlement_currency=None,
            stage1_amount_difference=Decimal("-25.500"),
            stage2_amount_difference=None,
            amount_difference=Decimal("-25.50"),
            has_partial_bank_import_warning=True,
            mismatch_reasons=["Business amount 100.00 != Gateway amount 125.50"],
        )
        order_mismatch.full_clean()
        order_mismatch.refresh_from_db()
        self.assertEqual(order_mismatch.stage1_amount_difference, Decimal("-25.50"))
        self.assertIsNone(order_mismatch.settlement_item_amount)

        # Valid SETTLEMENT_GROSS (clean INCLUDED -> NOT_REQUIRED)
        gross_res = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=self.settlement,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_item_amount=Decimal("250.00"),
            settlement_currency="INR",
            stage1_amount_difference=None,
            stage2_amount_difference=Decimal("0.00"),
            amount_difference=Decimal("0.00"),
        )
        gross_res.full_clean()
        self.assertIn("SETTLEMENT_GROSS", str(gross_res))

        # 10.555 / float rejected by MonetaryDecimalField at ORM creation
        for bad in (Decimal("10.555"), 10.5):
            with self.assertRaises(DjangoValidationError):
                with transaction.atomic():
                    ReconciliationResult.objects.create(
                        reconciliation_run=self.run,
                        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                        order_id="ORD-BAD-PREC",
                        payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                        settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                        review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                        business_amount=bad,
                    )

    def test_bidirectional_review_status_database_constraint(self) -> None:
        """PostgreSQL enforces bidirectional ReviewStatus iff equivalence directly (bypassing full_clean)."""
        # Invalid Direction 1: Clean ORDER_TRANSACTION with OPEN must be rejected (INCLUDED and NOT_CHECKED)
        for clean_stl_status in (
            ReconciliationResult.SettlementMatchStatus.INCLUDED,
            ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
        ):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    ReconciliationResult.objects.create(
                        reconciliation_run=self.run,
                        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                        order_id=f"ORD-BAD-OPEN-{clean_stl_status}",
                        payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                        settlement_match_status=clean_stl_status,
                        review_status=ReconciliationResult.ReviewStatus.OPEN,
                    )

        # Invalid Direction 2: Mismatched ORDER_TRANSACTION with NOT_REQUIRED must be rejected
        for bad_pay, bad_stl in (
            (
                ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                ReconciliationResult.SettlementMatchStatus.INCLUDED,
            ),
            (
                ReconciliationResult.PaymentMatchStatus.MATCHED,
                ReconciliationResult.SettlementMatchStatus.MISSING_FROM_SETTLEMENT,
            ),
            (
                ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS,
                ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            ),
        ):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    ReconciliationResult.objects.create(
                        reconciliation_run=self.run,
                        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                        order_id=f"ORD-BAD-NR-{bad_pay}-{bad_stl}",
                        payment_match_status=bad_pay,
                        settlement_match_status=bad_stl,
                        review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                    )

        # Invalid Direction 3: Clean SETTLEMENT_GROSS (INCLUDED) with OPEN must be rejected
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
                    bank_settlement=self.settlement,
                    payment_match_status=None,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.OPEN,
                )

        # Invalid Direction 4: Mismatched SETTLEMENT_GROSS with NOT_REQUIRED must be rejected
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
                    bank_settlement=self.settlement,
                    payment_match_status=None,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )

        # Unknown review_status value rejected via bulk_create (bypassing full_clean)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.bulk_create(
                    [
                        ReconciliationResult(
                            reconciliation_run=self.run,
                            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                            order_id="ORD-BAD-REVIEW-VAL",
                            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                            review_status="BOGUS_REVIEW",
                        )
                    ]
                )

    def test_invalid_record_type_structure_currencies_uniqueness_and_fk_protect(self) -> None:
        """DB constraints reject bad record_type, invalid structures/currencies, duplicates, and FK deletes."""
        bad_rt = ReconciliationResult(
            reconciliation_run=self.run,
            record_type="INVALID_TYPE",
            order_id="ORD-BAD-RT",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
        )
        with self.assertRaises(DjangoValidationError):
            bad_rt.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_rt.save()

        # Structural rejections: ORDER_TRANSACTION without order_id, or with bank_settlement
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id=None,
                    payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id="ORD-WITH-STL",
                    bank_settlement=self.settlement,
                    payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )

        # Structural rejections: SETTLEMENT_GROSS with order_id or payment_match_status or without bank_settlement
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
                    bank_settlement=None,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
                    bank_settlement=self.settlement,
                    order_id="ORD-NOPE",
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )

        # Invalid currency rejected at DB level
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id="ORD-BAD-CUR",
                    payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                    business_currency="EUR",
                )

        # Unique constraints per run + PROTECT foreign-key enforcement
        ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-UNIQ-1",
            business_transaction=self.bus_txn,
            gateway_transaction=self.gw_txn,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id="ORD-UNIQ-1",
                    payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )

        ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=self.settlement,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReconciliationResult.objects.create(
                    reconciliation_run=self.run,
                    record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
                    bank_settlement=self.settlement,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                    review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                )

        # Same order_id & bank_settlement allowed in a SECOND ReconciliationRun
        second_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=self.run.scope_hash,
            is_rerun=True,
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )
        ReconciliationResult.objects.create(
            reconciliation_run=second_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-UNIQ-1",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
        )

        # FK PROTECT enforcement
        with self.assertRaises(ProtectedError):
            self.run.delete()
        with self.assertRaises(ImmutableSourceRecordError):
            self.bus_txn.delete()
        with self.assertRaises(ProtectedError):
            dj_models.Model.delete(self.bus_txn)
        with self.assertRaises(ProtectedError):
            dj_models.Model.delete(self.gw_txn)
        with self.assertRaises(ProtectedError):
            dj_models.Model.delete(self.settlement)


class ReconciliationPrecisionAndValidatorTests(TestCase):
    """Verify NUMERIC(18,2) aggregate/difference bounds vs NUMERIC(12,2) source bounds."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="recon_prec_user",
            email="recon_prec@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.dt = datetime(2026, 11, 28, 13, 0, tzinfo=timezone.utc)
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="prec_bank.csv",
            file_hash=hashlib.sha256(b"prec-bank").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"prec-run").hexdigest(),
            total_records=1,
            matched_count=0,
            mismatched_count=1,
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )

    def test_aggregated_settlement_amount_and_difference_numeric_18_2_precision(self) -> None:
        """Widened NUMERIC(18,2) columns store 16B+ aggregates & differences cleanly without rounding."""
        # Two settlements each with 8,000,000,000.00 -> sum = 16,000,000,000.00
        # Gateway amount = 100.00 -> stage2_amount_difference = -15,999,999,900.00
        res = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-PREC-18-2",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            business_amount=Decimal("100.00"),
            business_currency="INR",
            gateway_amount=Decimal("100.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("16000000000.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("0.00"),
            stage2_amount_difference=Decimal("-15999999900.00"),
            amount_difference=Decimal("-15999999900.00"),
        )
        res.full_clean()
        res.refresh_from_db()
        self.assertEqual(res.settlement_item_amount, Decimal("16000000000.00"))
        self.assertEqual(res.stage2_amount_difference, Decimal("-15999999900.00"))
        self.assertEqual(res.amount_difference, Decimal("-15999999900.00"))

        # Trailing-zero normalization: Decimal("16000000000.500") -> Decimal("16000000000.50")
        norm_res = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-PREC-NORM",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_item_amount=Decimal("16000000000.500"),
            settlement_currency="INR",
            stage2_amount_difference=Decimal("-15999999900.500"),
            amount_difference=Decimal("-15999999900.500"),
        )
        norm_res.full_clean()
        norm_res.refresh_from_db()
        self.assertEqual(norm_res.settlement_item_amount, Decimal("16000000000.50"))
        self.assertEqual(norm_res.stage2_amount_difference, Decimal("-15999999900.50"))
        self.assertEqual(norm_res.amount_difference, Decimal("-15999999900.50"))

        # Maximum exact NUMERIC(18,2) boundary 9,999,999,999,999,999.99 is accepted
        max_res = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-PREC-MAX18",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_item_amount=Decimal("9999999999999999.99"),
            settlement_currency="USD",
            stage2_amount_difference=Decimal("-9999999999999999.99"),
            amount_difference=Decimal("-9999999999999999.99"),
        )
        max_res.full_clean()
        self.assertEqual(max_res.settlement_item_amount, Decimal("9999999999999999.99"))

    def test_numeric_18_2_precision_and_overflow_rejections_leave_no_partial_rows(self) -> None:
        """More than 2 decimals and >NUMERIC(18,2) values are rejected cleanly with zero writes."""
        # Reject Decimal("16000000000.555") on all widened fields without silent rounding
        for field_name, bad_val in (
            ("settlement_item_amount", Decimal("16000000000.555")),
            ("stage2_amount_difference", Decimal("-16000000000.555")),
            ("amount_difference", Decimal("16000000000.555")),
            ("settlement_item_amount", Decimal("10000000000000000.00")),
            ("stage2_amount_difference", Decimal("-10000000000000000.00")),
            ("amount_difference", Decimal("10000000000000000.00")),
        ):
            bad_order = f"ORD-REJ-{field_name}"
            with self.assertRaises(DjangoValidationError):
                with transaction.atomic():
                    ReconciliationResult.objects.create(
                        reconciliation_run=self.run,
                        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                        order_id=bad_order,
                        payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                        settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
                        review_status=ReconciliationResult.ReviewStatus.OPEN,
                        **{field_name: bad_val},
                    )
            self.assertFalse(ReconciliationResult.objects.filter(order_id=bad_order).exists())

    def test_source_fields_and_stage1_remain_capped_at_numeric_12_2(self) -> None:
        """Individual source models, Stage 1 diff, and Phase 3-5 validators remain capped at 9,999,999,999.99."""
        over_12_2 = Decimal("10000000000.00")
        self.assertEqual(MAX_MONETARY_AMOUNT, Decimal("9999999999.99"))

        with self.assertRaises(CsvValidationError):
            validate_decimal_amount("10000000000.00", field_name="amount")
        with self.assertRaises(DjangoValidationError):
            validate_monetary_amount(over_12_2, field_name="amount")
        with self.assertRaises(DjangoValidationError):
            validate_monetary_amount(10.5, field_name="amount")
        with self.assertRaises(DjangoValidationError):
            validate_monetary_amount(True, field_name="amount")

        # Individual source models still reject > 9,999,999,999.99
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                BusinessTransaction.objects.create(
                    business_transaction_id="BUS-OVER-12",
                    order_id="ORD-OVER-12",
                    amount=over_12_2,
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    created_by=self.user,
                )
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                GatewayTransaction.objects.create(
                    gateway_transaction_id="GW-OVER-12",
                    order_id="ORD-OVER-12",
                    amount=over_12_2,
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    created_by=self.user,
                )
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                BankSettlement.objects.create(
                    settlement_reference="STL-OVER-12",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=over_12_2,
                    fee_amount=Decimal("0.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=over_12_2,
                    import_batch=self.bank_batch,
                    created_by=self.user,
                )

        valid_gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-UNDER-12",
            order_id="ORD-UNDER-12",
            amount=Decimal("8000000000.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        valid_stl = BankSettlement.objects.create(
            settlement_reference="STL-UNDER-12",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("8000000000.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("8000000000.00"),
            import_batch=self.bank_batch,
            created_by=self.user,
        )
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                BankSettlementItem.objects.create(
                    settlement=valid_stl,
                    gateway_transaction=valid_gw,
                    item_amount=over_12_2,
                    row_number=2,
                )

        # ReconciliationResult NUMERIC(12,2) fields remain capped at 9,999,999,999.99
        for narrow_field in ("business_amount", "gateway_amount", "stage1_amount_difference"):
            with self.assertRaises(DjangoValidationError):
                with transaction.atomic():
                    ReconciliationResult.objects.create(
                        reconciliation_run=self.run,
                        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                        order_id=f"ORD-NARROW-{narrow_field}",
                        payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
                        settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                        review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
                        **{narrow_field: over_12_2},
                    )

    def test_nullable_vs_non_nullable_monetary_decimal_field_behavior(self) -> None:
        """Nullable result fields allow None in full_clean(); non-nullable source fields still reject None."""
        nullable_res = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-NULL-MONETARY",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            business_amount=None,
            gateway_amount=Decimal("100.00"),
            settlement_item_amount=None,
            stage1_amount_difference=None,
            stage2_amount_difference=None,
            amount_difference=None,
        )
        nullable_res.full_clean()

        with self.assertRaises(DjangoValidationError):
            BusinessTransaction(
                business_transaction_id="BUS-NULL-AMT",
                order_id="ORD-NULL-AMT",
                amount=None,
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=self.dt,
                created_by=self.user,
            ).full_clean()

        with self.assertRaises(DjangoValidationError):
            BankSettlement(
                settlement_reference="STL-NULL-AMT",
                settlement_date=date(2026, 11, 28),
                currency="INR",
                gross_amount=None,
                fee_amount=Decimal("0.00"),
                refund_amount=Decimal("0.00"),
                adjustment_amount=Decimal("0.00"),
                net_amount=Decimal("0.00"),
                import_batch=self.bank_batch,
                created_by=self.user,
            ).full_clean()


def _get_backend_pid(conn) -> int:
    """Return the PostgreSQL backend PID for an active Django database connection."""
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return int(cursor.fetchone()[0])


def _count_held_reconciliation_advisory_locks(
    conn,
    lock_id: int = RECONCILIATION_TRIGGER_LOCK_ID,
    *,
    backend_pid: int | None = None,
    backend_pids: list[int] | tuple[int, ...] | set[int] | None = None,
    current_backend_only: bool = True,
) -> int:
    """
    Inspect PostgreSQL pg_locks in the current test database for held advisory locks.

    By default (`current_backend_only=True`), counts only locks held by `conn`'s active
    PostgreSQL backend PID (`pg_backend_pid()`). Pass `backend_pid` or `backend_pids` to check
    specific closed/worker backend PIDs, or `current_backend_only=False` for database-wide checks.
    """
    sql = """
        SELECT COUNT(*)
        FROM pg_locks
        WHERE locktype = 'advisory'
          AND granted = true
          AND objsubid = 1
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND ((classid::bigint << 32) | (objid::bigint & x'ffffffff'::bigint)) = %s
    """
    params: list[object] = [lock_id]

    if backend_pids is not None:
        pid_list = [int(pid) for pid in backend_pids]
        if not pid_list:
            return 0
        sql += " AND pid = ANY(%s)"
        params.append(pid_list)
    elif backend_pid is not None:
        sql += " AND pid = %s"
        params.append(int(backend_pid))
    elif current_backend_only:
        sql += " AND pid = pg_backend_pid()"

    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        return int(cursor.fetchone()[0])


class ReconciliationPreconditionAndAdvisoryLockTests(TransactionTestCase):
    """Verify strict transaction preconditions and fail-fast PostgreSQL session advisory locking."""

    def test_invalid_transaction_and_connection_states_fail_before_acquiring_lock(self) -> None:
        """Each invalid transaction state fails fast and never acquires the session advisory lock."""
        # 1. Inside transaction.atomic()
        with transaction.atomic():
            with self.assertRaises(ReconciliationTransactionStateError):
                with reconciliation_advisory_lock(timeout_ms=200):
                    pass

        # 2. Autocommit disabled
        connection.set_autocommit(False)
        try:
            with self.assertRaises(ReconciliationTransactionStateError):
                validate_reconciliation_preconditions()
        finally:
            connection.rollback()
            connection.set_autocommit(True)

        # 3. Unusable persistent connection
        with patch.object(connection, "is_usable", return_value=False):
            with self.assertRaises(ReconciliationTransactionStateError):
                validate_reconciliation_preconditions()

        # 4. Connection requiring rollback
        with patch.object(connection, "needs_rollback", True):
            with self.assertRaises(ReconciliationTransactionStateError):
                validate_reconciliation_preconditions()

        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

    def test_advisory_lock_acquire_timeout_and_clean_release_paths(self) -> None:
        """Session advisory lock serializes across connections, times out fail-fast, and releases safely."""
        # Successful acquire + release
        with reconciliation_advisory_lock(timeout_ms=500):
            self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 1)
            self.assertFalse(connection.in_atomic_block)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        # Contention from separate PostgreSQL connection triggers fail-fast timeout
        second_conn = connections.create_connection("default")
        second_pid = None
        try:
            second_conn.ensure_connection()
            second_pid = _get_backend_pid(second_conn)
            with second_conn.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [RECONCILIATION_TRIGGER_LOCK_ID])
                self.assertTrue(bool(cursor.fetchone()[0]))
            self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pid=second_pid), 1)
            self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

            with self.assertRaises(ReconciliationLockTimeoutError):
                with reconciliation_advisory_lock(timeout_ms=150):
                    pass
        finally:
            second_conn.close()

        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pid=second_pid), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        # Simulated unlock exception closes connection so PostgreSQL destroys the session lock
        original_cursor = connection.cursor

        class _FailingUnlockCursor:
            def __init__(self, inner_ctx):
                self._inner_ctx = inner_ctx

            def __enter__(self):
                self._inner = self._inner_ctx.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner_ctx.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=None):
                if "pg_advisory_unlock" in sql:
                    raise OperationalError("Simulated connection hiccup during unlock")
                return self._inner.execute(sql, params)

            def fetchone(self):
                return self._inner.fetchone()

        with patch.object(
            connection,
            "cursor",
            side_effect=lambda *a, **kw: _FailingUnlockCursor(original_cursor(*a, **kw)),
        ):
            with reconciliation_advisory_lock(timeout_ms=500):
                closed_pid = _get_backend_pid(connection)
        self.assertIsNone(connection.connection)
        connection.ensure_connection()
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pid=closed_pid), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)


class ReconciliationSnapshotAndHashTests(TransactionTestCase):
    """Verify eligible snapshot capture, 7-list structure, partial warnings, and REPEATABLE READ isolation."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="snap_user",
            email="snap@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.dt = datetime(2026, 11, 28, 14, 0, tzinfo=timezone.utc)

    def test_empty_scope_rejected_and_eligible_vs_ineligible_batches_and_hash(self) -> None:
        """Empty scope fails with 400; incomplete/failed batches excluded; 7 sorted lists hash deterministically."""
        # Empty scope rejected
        with transaction.atomic():
            set_repeatable_read_isolation()
            with self.assertRaises(EmptyReconciliationScopeError):
                capture_reconciliation_snapshot()

        bus_ok = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_ok.csv",
            file_hash=hashlib.sha256(b"s-bus-ok").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bus_proc = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_proc.csv",
            file_hash=hashlib.sha256(b"s-bus-proc").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        bus_zero = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_zero.csv",
            file_hash=hashlib.sha256(b"s-bus-zero").hexdigest(),
            total_records=1,
            successful_records=0,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.FAILED,
        )
        gw_ok = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_ok.csv",
            file_hash=hashlib.sha256(b"s-gw-ok").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bank_partial = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="bank_partial.csv",
            file_hash=hashlib.sha256(b"s-bank-part").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        # Eligible batched + unbatched API transactions, plus excluded PROCESSING transaction
        b1 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-S1",
            order_id="ORD-S1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_ok,
            created_by=self.user,
        )
        b_api = BusinessTransaction.objects.create(
            business_transaction_id="BUS-S-API",
            order_id="ORD-S-API",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-S-EXCL",
            order_id="ORD-S-EXCL",
            amount=Decimal("25.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_proc,
            created_by=self.user,
        )
        g1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-S1",
            order_id="ORD-S1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_ok,
            created_by=self.user,
        )
        g_api = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-S-API",
            order_id="ORD-S-API",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )
        stl = BankSettlement.objects.create(
            settlement_reference="STL-S1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_partial,
            created_by=self.user,
        )
        item = BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=g1,
            item_amount=Decimal("100.00"),
            row_number=2,
        )

        # Ensure failed zero-success batch is not referenced either
        self.assertEqual(bus_zero.import_status, ImportBatch.ImportStatus.FAILED)

        with transaction.atomic():
            set_repeatable_read_isolation()
            with connection.cursor() as cursor:
                cursor.execute("SHOW transaction_isolation")
                self.assertEqual(cursor.fetchone()[0], "repeatable read")
            snap1 = capture_reconciliation_snapshot()

        with transaction.atomic():
            set_repeatable_read_isolation()
            snap2 = capture_reconciliation_snapshot()

        expected_keys = {
            "business_batch_ids",
            "gateway_batch_ids",
            "bank_batch_ids",
            "business_transaction_ids",
            "gateway_transaction_ids",
            "bank_settlement_ids",
            "bank_settlement_item_ids",
        }
        self.assertEqual(set(snap1.snapshot_scope.keys()), expected_keys)
        self.assertEqual(snap1.snapshot_scope["business_batch_ids"], [bus_ok.id])
        self.assertEqual(snap1.snapshot_scope["gateway_batch_ids"], [gw_ok.id])
        self.assertEqual(snap1.snapshot_scope["bank_batch_ids"], [bank_partial.id])
        self.assertEqual(snap1.snapshot_scope["business_transaction_ids"], sorted([b1.id, b_api.id]))
        self.assertEqual(snap1.snapshot_scope["gateway_transaction_ids"], sorted([g1.id, g_api.id]))
        self.assertEqual(snap1.snapshot_scope["bank_settlement_ids"], [stl.id])
        self.assertEqual(snap1.snapshot_scope["bank_settlement_item_ids"], [item.id])
        self.assertTrue(snap1.has_partial_bank_import)
        self.assertEqual(len(snap1.partial_import_warnings), 1)
        self.assertEqual(snap1.scope_hash, snap2.scope_hash)
        self.assertEqual(len(snap1.scope_hash), 64)

        # Adding a new unbatched transaction changes the canonical 7-list scope_hash
        b_new = BusinessTransaction.objects.create(
            business_transaction_id="BUS-S-NEW",
            order_id="ORD-S-NEW",
            amount=Decimal("10.00"),
            currency="USD",
            payment_status="PENDING",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )
        with transaction.atomic():
            set_repeatable_read_isolation()
            snap3 = capture_reconciliation_snapshot()
        self.assertNotEqual(snap3.scope_hash, snap1.scope_hash)
        self.assertIn(b_new.id, snap3.snapshot_scope["business_transaction_ids"])
        self.assertNotEqual(compute_scope_hash(snap3.snapshot_scope), compute_scope_hash(snap1.snapshot_scope))

    def test_repeatable_read_isolation_sees_fixed_snapshot_and_fails_safely(self) -> None:
        """REPEATABLE READ freezes snapshot across concurrent commits and wraps isolation setup errors."""
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-RR-1",
            order_id="ORD-RR-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )

        other_conn = connections.create_connection("default")
        try:
            with transaction.atomic():
                set_repeatable_read_isolation()
                snap_before = capture_reconciliation_snapshot()

                # Commit a brand-new record on a second connection BEFORE the REPEATABLE READ block ends
                with other_conn.cursor() as cursor:
                    cursor.execute(
                        """
                        INSERT INTO business_transactions
                            (business_transaction_id, order_id, amount, currency, payment_status,
                             transaction_date, created_by_id, created_at, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                        """,
                        ["BUS-RR-2", "ORD-RR-2", Decimal("200.00"), "INR", "SUCCESS", self.dt, self.user.id],
                    )
                other_conn.commit() if not other_conn.get_autocommit() else None

                # Re-capturing inside the same REPEATABLE READ tx must NOT see BUS-RR-2
                snap_same_tx = capture_reconciliation_snapshot()
                self.assertEqual(snap_same_tx.scope_hash, snap_before.scope_hash)
                self.assertEqual(len(snap_same_tx.snapshot_scope["business_transaction_ids"]), 1)
        finally:
            other_conn.close()

        # Simulate isolation setup failure -> raises ReconciliationIsolationError cleanly
        with patch("apps.reconciliation.snapshot.connection.cursor", side_effect=OperationalError("isolation failed")):
            with transaction.atomic():
                with self.assertRaises(ReconciliationIsolationError):
                    set_repeatable_read_isolation()

    def test_partial_import_warnings_across_business_gateway_and_bank_batches(self) -> None:
        """Snapshot detects partial BUSINESS/GATEWAY/BANK batches deterministically while keeping Bank format."""
        dt = self.dt
        clean_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="clean_bus.csv",
            file_hash=hashlib.sha256(b"clean-bus-part").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-CLN-1",
            order_id="ORD-CLN-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=dt,
            import_batch=clean_bus,
            created_by=self.user,
        )
        ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="zero_gw.csv",
            file_hash=hashlib.sha256(b"zero-gw-part").hexdigest(),
            total_records=2,
            successful_records=0,
            failed_records=2,
            import_status=ImportBatch.ImportStatus.FAILED,
        )
        ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="proc_bank.csv",
            file_hash=hashlib.sha256(b"proc-bank-part").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )

        # Clean/FAILED/PROCESSING batches produce zero warnings
        with transaction.atomic():
            set_repeatable_read_isolation()
            clean_snap = capture_reconciliation_snapshot()
        self.assertFalse(clean_snap.has_partial_business_import)
        self.assertFalse(clean_snap.has_partial_gateway_import)
        self.assertFalse(clean_snap.has_partial_bank_import)
        self.assertEqual(clean_snap.partial_import_warnings, [])

        # Partial BUSINESS alone does not set has_partial_bank_import
        bus_partial = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_part.csv",
            file_hash=hashlib.sha256(b"bus-part-1").hexdigest(),
            total_records=5,
            successful_records=4,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        with transaction.atomic():
            set_repeatable_read_isolation()
            bus_snap = capture_reconciliation_snapshot()
        self.assertTrue(bus_snap.has_partial_business_import)
        self.assertFalse(bus_snap.has_partial_gateway_import)
        self.assertFalse(bus_snap.has_partial_bank_import)
        self.assertEqual(bus_snap.partial_business_batch_ids, frozenset({bus_partial.id}))
        expected_bus_warn = (
            f"Business import batch #{bus_partial.id} "
            f"(BUSINESS, file 'bus_part.csv', status=COMPLETED) "
            f"completed with 4 succeeded, 1 failed, 5 total row(s)."
        )
        self.assertEqual(bus_snap.partial_import_warnings, [expected_bus_warn])

        # Add partial GATEWAY + BANK + second partial BUSINESS -> deterministic id order & exact Bank format
        gw_partial = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_part.csv",
            file_hash=hashlib.sha256(b"gw-part-1").hexdigest(),
            total_records=10,
            successful_records=7,
            failed_records=3,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bank_partial = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="bank_part.csv",
            file_hash=hashlib.sha256(b"bank-part-1").hexdigest(),
            total_records=6,
            successful_records=4,
            failed_records=2,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bus_partial_2 = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_part_2.csv",
            file_hash=hashlib.sha256(b"bus-part-2").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        with transaction.atomic():
            set_repeatable_read_isolation()
            multi_snap = capture_reconciliation_snapshot()

        expected_gw_warn = (
            f"Gateway import batch #{gw_partial.id} "
            f"(GATEWAY, file 'gw_part.csv', status=COMPLETED) "
            f"completed with 7 succeeded, 3 failed, 10 total row(s)."
        )
        expected_bank_warn = (
            f"Bank import batch #{bank_partial.id} ('bank_part.csv') completed with 2 failed row(s)."
        )
        expected_bus_warn_2 = (
            f"Business import batch #{bus_partial_2.id} "
            f"(BUSINESS, file 'bus_part_2.csv', status=COMPLETED) "
            f"completed with 2 succeeded, 1 failed, 3 total row(s)."
        )
        self.assertTrue(multi_snap.has_partial_business_import)
        self.assertTrue(multi_snap.has_partial_gateway_import)
        self.assertTrue(multi_snap.has_partial_bank_import)
        self.assertEqual(
            multi_snap.partial_business_batch_ids,
            frozenset({bus_partial.id, bus_partial_2.id}),
        )
        self.assertEqual(multi_snap.partial_gateway_batch_ids, frozenset({gw_partial.id}))
        self.assertEqual(multi_snap.partial_bank_batch_ids, frozenset({bank_partial.id}))
        self.assertEqual(
            multi_snap.partial_import_warnings,
            [expected_bus_warn, expected_gw_warn, expected_bank_warn, expected_bus_warn_2],
        )

    def test_snapshot_chunk_boundaries_4999_5000_5001_hash_and_id_equality(self) -> None:
        """Snapshot captures identical sorted 7-list IDs and scope_hash across 4,999 / 5,000 / 5,001 chunks."""
        from apps.reconciliation import snapshot as recon_snapshot

        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="snap_bus_chk.csv",
            file_hash=hashlib.sha256(b"snap-bus-chk").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="snap_gw_chk.csv",
            file_hash=hashlib.sha256(b"snap-gw-chk").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="snap_bank_chk.csv",
            file_hash=hashlib.sha256(b"snap-bank-chk").hexdigest(),
            total_records=5001,
            successful_records=5001,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        b_batch_txn = BusinessTransaction.objects.create(
            business_transaction_id="BUS-CHK-B1",
            order_id="ORD-CHK-B1",
            amount=Decimal("10.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.user,
        )
        b_unbatched = BusinessTransaction.objects.create(
            business_transaction_id="BUS-CHK-API",
            order_id="ORD-CHK-API",
            amount=Decimal("20.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )
        g_txn = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-CHK-1",
            order_id="ORD-CHK-B1",
            amount=Decimal("10.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.user,
        )
        g_unbatched = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-CHK-API",
            order_id="ORD-CHK-API",
            amount=Decimal("20.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )

        def _seed_settlements(start_idx: int, end_idx: int) -> None:
            objs = [
                BankSettlement(
                    settlement_reference=f"STL-BND-{idx}",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("10.00"),
                    fee_amount=Decimal("0.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("10.00"),
                    import_batch=bank_batch,
                    created_by=self.user,
                )
                for idx in range(start_idx, end_idx)
            ]
            created = BankSettlement.objects.bulk_create(objs, batch_size=5000)
            if start_idx == 0:
                BankSettlementItem.objects.create(
                    settlement=created[0],
                    gateway_transaction=g_txn,
                    item_amount=Decimal("10.00"),
                    row_number=2,
                )

        def _capture_with_count():
            with CaptureQueriesContext(connection) as ctx:
                with transaction.atomic():
                    set_repeatable_read_isolation()
                    snap = capture_reconciliation_snapshot()
            item_in_queries = [
                q["sql"]
                for q in ctx
                if q["sql"].lstrip().startswith("SELECT") and 'FROM "bank_settlement_items"' in q["sql"]
            ]
            return snap, len(item_in_queries)

        # 4,999 settlements -> 1 settlement_id__in query
        _seed_settlements(0, 4999)
        snap_4999, item_q_4999 = _capture_with_count()
        self.assertEqual(item_q_4999, 1)
        self.assertEqual(len(snap_4999.snapshot_scope["bank_settlement_ids"]), 4999)
        self.assertEqual(
            snap_4999.snapshot_scope["business_transaction_ids"],
            sorted([b_batch_txn.id, b_unbatched.id]),
        )
        self.assertEqual(
            snap_4999.snapshot_scope["gateway_transaction_ids"],
            sorted([g_txn.id, g_unbatched.id]),
        )

        # 5,000 settlements -> 1 settlement_id__in query
        _seed_settlements(4999, 5000)
        snap_5000, item_q_5000 = _capture_with_count()
        self.assertEqual(item_q_5000, 1)
        self.assertEqual(len(snap_5000.snapshot_scope["bank_settlement_ids"]), 5000)

        # 5,001 settlements -> 2 settlement_id__in queries; bit-identical 7 lists & hash vs unchunked (10000)
        _seed_settlements(5000, 5001)
        snap_5001, item_q_5001 = _capture_with_count()
        self.assertEqual(item_q_5001, 2)
        self.assertEqual(len(snap_5001.snapshot_scope["bank_settlement_ids"]), 5001)

        with patch.object(recon_snapshot, "RECONCILIATION_ID_CHUNK_SIZE", 10000):
            snap_10k, item_q_10k = _capture_with_count()
        self.assertEqual(item_q_10k, 1)
        self.assertEqual(snap_5001.snapshot_scope, snap_10k.snapshot_scope)
        self.assertEqual(snap_5001.scope_hash, snap_10k.scope_hash)
        expected_db_stl_ids = list(BankSettlement.objects.order_by("id").values_list("id", flat=True))
        self.assertEqual(snap_5001.snapshot_scope["bank_settlement_ids"], expected_db_stl_ids)

    def test_snapshot_handles_more_than_65535_ids(self) -> None:
        """Snapshot handles >65,535 settlement IDs in bounded chunks without bind-parameter overflow."""
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="snap_65540_bank.csv",
            file_hash=hashlib.sha256(b"snap-65540-bank").hexdigest(),
            total_records=65540,
            successful_records=65540,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="snap_65540_gw.csv",
            file_hash=hashlib.sha256(b"snap-65540-gw").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-65540-1",
            order_id="ORD-65540-1",
            amount=Decimal("10.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.user,
        )
        created_stls = BankSettlement.objects.bulk_create(
            [
                BankSettlement(
                    settlement_reference=f"STL-65K-{idx}",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("10.00"),
                    fee_amount=Decimal("0.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("10.00"),
                    import_batch=bank_batch,
                    created_by=self.user,
                )
                for idx in range(65540)
            ],
            batch_size=5000,
        )
        item_last = BankSettlementItem.objects.create(
            settlement=created_stls[-1],
            gateway_transaction=gw,
            item_amount=Decimal("10.00"),
            row_number=2,
        )

        with CaptureQueriesContext(connection) as ctx:
            with transaction.atomic():
                set_repeatable_read_isolation()
                snap = capture_reconciliation_snapshot()

        item_queries = [
            q["sql"]
            for q in ctx
            if q["sql"].lstrip().startswith("SELECT") and 'FROM "bank_settlement_items"' in q["sql"]
        ]
        self.assertEqual(len(item_queries), 14)  # ceil(65540 / 5000)
        expected_ids = sorted(stl.id for stl in created_stls)
        self.assertEqual(len(snap.snapshot_scope["bank_settlement_ids"]), 65540)
        self.assertEqual(snap.snapshot_scope["bank_settlement_ids"], expected_ids)
        self.assertEqual(snap.snapshot_scope["bank_settlement_item_ids"], [item_last.id])
        self.assertEqual(snap.scope_hash, compute_scope_hash(snap.snapshot_scope))


class ReconciliationMatchingEngineTests(TestCase):
    """Verify Stage 1, Stage 2, Settlement Gross, difference precedence, warnings, and overflow checks."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="match_user",
            email="match@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.dt = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="m_bank.csv",
            file_hash=hashlib.sha256(b"m-bank").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(b"m-run").hexdigest(),
            triggered_by=self.user,
        )

    def _bus(self, suffix: str, *, amount="100.00", currency="INR", status="SUCCESS"):
        return BusinessTransaction.objects.create(
            business_transaction_id=f"BUS-M-{suffix}",
            order_id=f"ORD-M-{suffix}",
            amount=Decimal(amount),
            currency=currency,
            payment_status=status,
            transaction_date=self.dt,
            created_by=self.user,
        )

    def _gw(self, suffix: str, *, amount="100.00", currency="INR", status="SUCCESS"):
        return GatewayTransaction.objects.create(
            gateway_transaction_id=f"GW-M-{suffix}",
            order_id=f"ORD-M-{suffix}",
            amount=Decimal(amount),
            currency=currency,
            payment_status=status,
            transaction_date=self.dt,
            created_by=self.user,
        )

    def _stl(self, suffix: str, *, currency="INR", gross="100.00"):
        return BankSettlement.objects.create(
            settlement_reference=f"STL-M-{suffix}",
            settlement_date=date(2026, 11, 28),
            currency=currency,
            gross_amount=Decimal(gross),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal(gross),
            import_batch=self.bank_batch,
            created_by=self.user,
        )

    def test_stage1_precedence_multi_reason_and_missing_records(self) -> None:
        """Stage 1 enforces CURRENCY > AMOUNT > STATUS > MATCHED and preserves all reasons."""
        # Matched
        b1, g1 = self._bus("1"), self._gw("1")
        st, diff, reasons = evaluate_stage1(b1, g1)
        self.assertEqual(st, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(diff, Decimal("0.00"))
        self.assertEqual(reasons, [])

        # Currency + status simultaneous mismatch -> CURRENCY_MISMATCH wins, both reasons preserved, diff NULL
        b2 = self._bus("2", amount="100.00", currency="INR", status="SUCCESS")
        g2 = self._gw("2", amount="100.00", currency="USD", status="FAILED")
        st, diff, reasons = evaluate_stage1(b2, g2)
        self.assertEqual(st, ReconciliationResult.PaymentMatchStatus.CURRENCY_MISMATCH)
        self.assertIsNone(diff)
        self.assertEqual(len(reasons), 2)

        # Amount + status mismatch -> AMOUNT_MISMATCH wins, both reasons preserved, Decimal diff
        b3 = self._bus("3", amount="120.50", currency="INR", status="SUCCESS")
        g3 = self._gw("3", amount="100.25", currency="INR", status="PENDING")
        st, diff, reasons = evaluate_stage1(b3, g3)
        self.assertEqual(st, ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH)
        self.assertEqual(diff, Decimal("20.25"))
        self.assertEqual(len(reasons), 2)

        # Status mismatch only -> diff 0.00
        b4 = self._bus("4", amount="500.00", status="SUCCESS")
        g4 = self._gw("4", amount="500.00", status="FAILED")
        st, diff, reasons = evaluate_stage1(b4, g4)
        self.assertEqual(st, ReconciliationResult.PaymentMatchStatus.STATUS_MISMATCH)
        self.assertEqual(diff, Decimal("0.00"))
        self.assertEqual(len(reasons), 1)

        # Missing business / missing gateway
        st_mb, diff_mb, _ = evaluate_stage1(None, g1)
        self.assertEqual(st_mb, ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS)
        self.assertIsNone(diff_mb)
        st_mg, diff_mg, _ = evaluate_stage1(b1, None)
        self.assertEqual(st_mg, ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY)
        self.assertIsNone(diff_mg)

    def test_stage2_multi_settlement_currencies_non_success_and_overflow_protection(self) -> None:
        """Stage 2 handles multi-settlement sums, mixed currencies, non-SUCCESS items, and 18,2 limits."""
        g1 = self._gw("S2A", amount="100.00", currency="INR", status="SUCCESS")
        s1 = self._stl("S2A1", currency="INR", gross="60.00")
        s2 = self._stl("S2A2", currency="INR", gross="40.00")
        i1 = BankSettlementItem.objects.create(settlement=s1, gateway_transaction=g1, item_amount=Decimal("60.00"), row_number=2)
        i2 = BankSettlementItem.objects.create(settlement=s2, gateway_transaction=g1, item_amount=Decimal("40.00"), row_number=2)

        # Equal sum across 2 settlements -> INCLUDED
        st, amt, cur, diff, reasons, warn = evaluate_stage2(
            g1, [i1, i2], has_eligible_bank_batches=True, has_partial_bank_import=False
        )
        self.assertEqual(st, ReconciliationResult.SettlementMatchStatus.INCLUDED)
        self.assertEqual(amt, Decimal("100.00"))
        self.assertEqual(cur, "INR")
        self.assertEqual(diff, Decimal("0.00"))
        self.assertEqual(reasons, [])
        self.assertFalse(warn)

        # No bank batches -> NOT_CHECKED
        st0, amt0, cur0, diff0, _, _ = evaluate_stage2(
            g1, [], has_eligible_bank_batches=False, has_partial_bank_import=True
        )
        self.assertEqual(st0, ReconciliationResult.SettlementMatchStatus.NOT_CHECKED)
        self.assertIsNone(diff0)

        # Missing item when bank batches exist + partial bank import -> MISSING_FROM_SETTLEMENT + advisory warning
        st_miss, _, _, _, r_miss, w_miss = evaluate_stage2(
            g1, [], has_eligible_bank_batches=True, has_partial_bank_import=True
        )
        self.assertEqual(st_miss, ReconciliationResult.SettlementMatchStatus.MISSING_FROM_SETTLEMENT)
        self.assertTrue(w_miss)
        self.assertEqual(len(r_miss), 2)

        # Mixed currencies -> SETTLEMENT_CURRENCY_MISMATCH, amount=None, diff=None
        s_usd = self._stl("S2USD", currency="USD", gross="40.00")
        i_usd = BankSettlementItem.objects.create(settlement=s_usd, gateway_transaction=g1, item_amount=Decimal("40.00"), row_number=2)
        st_mix, amt_mix, cur_mix, diff_mix, _, _ = evaluate_stage2(
            g1, [i1, i_usd], has_eligible_bank_batches=True, has_partial_bank_import=False
        )
        self.assertEqual(st_mix, ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH)
        self.assertIsNone(amt_mix)
        self.assertIsNone(cur_mix)
        self.assertIsNone(diff_mix)

        # Single currency != gateway currency -> SETTLEMENT_CURRENCY_MISMATCH, amount preserved, diff=None
        st_cur, amt_cur, cur_cur, diff_cur, _, _ = evaluate_stage2(
            g1, [i_usd], has_eligible_bank_batches=True, has_partial_bank_import=False
        )
        self.assertEqual(st_cur, ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH)
        self.assertEqual(amt_cur, Decimal("40.00"))
        self.assertEqual(cur_cur, "USD")
        self.assertIsNone(diff_cur)

        # FAILED & PENDING gateway with unexpected item -> SETTLEMENT_AMOUNT_MISMATCH, diff=None, exact reason
        for bad_status in ("FAILED", "PENDING"):
            g_bad = self._gw(f"BAD-{bad_status}", amount="100.00", currency="INR", status=bad_status)
            st_bad, amt_bad, cur_bad, diff_bad, r_bad, _ = evaluate_stage2(
                g_bad, [i1], has_eligible_bank_batches=True, has_partial_bank_import=False
            )
            self.assertEqual(st_bad, ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH)
            self.assertEqual(amt_bad, Decimal("60.00"))
            self.assertEqual(cur_bad, "INR")
            self.assertIsNone(diff_bad)
            self.assertEqual(r_bad, [NON_SUCCESS_SETTLEMENT_REASON])

        # Aggregate exceeding NUMERIC(18, 2) max -> raises AggregatePrecisionExceededError before DB insert
        g_huge = self._gw("HUGE", amount="100.00", currency="INR", status="SUCCESS")
        fake_huge = BankSettlementItem(settlement=s1, gateway_transaction=g_huge, item_amount=Decimal("9999999999999999.99"), row_number=2)
        fake_two = BankSettlementItem(settlement=s2, gateway_transaction=g_huge, item_amount=Decimal("1.00"), row_number=2)
        with self.assertRaises(AggregatePrecisionExceededError):
            evaluate_stage2(
                g_huge, [fake_huge, fake_two], has_eligible_bank_batches=True, has_partial_bank_import=False
            )

    def test_primary_amount_difference_precedence_and_settlement_gross(self) -> None:
        """Primary diff follows exact 5-step priority; SETTLEMENT_GROSS validates currency-safe sums."""
        # 1. Stage 1 numerical mismatch beats Stage 2 numerical mismatch
        b_p1 = self._bus("P1", amount="500.00")
        g_p1 = self._gw("P1", amount="450.00")
        s_p1 = self._stl("P1", currency="INR", gross="400.00")
        i_p1 = BankSettlementItem.objects.create(settlement=s_p1, gateway_transaction=g_p1, item_amount=Decimal("400.00"), row_number=2)
        r_p1 = build_order_transaction_result(
            run=self.run, order_id="ORD-M-P1", bus_txn=b_p1, gw_txn=g_p1, items=[i_p1],
            has_eligible_bank_batches=True, has_partial_bank_import=False,
        )
        self.assertEqual(r_p1.stage1_amount_difference, Decimal("50.00"))
        self.assertEqual(r_p1.stage2_amount_difference, Decimal("50.00"))
        self.assertEqual(r_p1.amount_difference, Decimal("50.00"))
        self.assertEqual(r_p1.comparison_stage, ReconciliationResult.ComparisonStage.PAYMENT)
        self.assertEqual(r_p1.review_status, ReconciliationResult.ReviewStatus.OPEN)

        # 2. Stage 2 numerical mismatch beats Stage 1 zero difference (STATUS_MISMATCH + Stage 2 diff)
        b_p2 = self._bus("P2", amount="500.00", status="PENDING")
        g_p2 = self._gw("P2", amount="500.00", status="SUCCESS")
        r_p2 = build_order_transaction_result(
            run=self.run, order_id="ORD-M-P2", bus_txn=b_p2, gw_txn=g_p2, items=[i_p1],
            has_eligible_bank_batches=True, has_partial_bank_import=False,
        )
        self.assertEqual(r_p2.stage1_amount_difference, Decimal("0.00"))
        self.assertEqual(r_p2.stage2_amount_difference, Decimal("100.00"))
        self.assertEqual(r_p2.amount_difference, Decimal("100.00"))
        self.assertEqual(r_p2.comparison_stage, ReconciliationResult.ComparisonStage.SETTLEMENT)

        # 3. Stage 1 zero difference wins over Stage 2 zero difference
        b_p3 = self._bus("P3", amount="400.00")
        g_p3 = self._gw("P3", amount="400.00")
        r_p3 = build_order_transaction_result(
            run=self.run, order_id="ORD-M-P3", bus_txn=b_p3, gw_txn=g_p3, items=[i_p1],
            has_eligible_bank_batches=True, has_partial_bank_import=False,
        )
        self.assertEqual(r_p3.amount_difference, Decimal("0.00"))
        self.assertEqual(r_p3.comparison_stage, ReconciliationResult.ComparisonStage.PAYMENT)
        self.assertEqual(r_p3.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)

        # 4. Stage 2 zero difference fallback when Stage 1 missing (MISSING_IN_BUSINESS)
        r_p4 = build_order_transaction_result(
            run=self.run, order_id="ORD-M-P4", bus_txn=None, gw_txn=g_p3, items=[i_p1],
            has_eligible_bank_batches=True, has_partial_bank_import=False,
        )
        self.assertIsNone(r_p4.stage1_amount_difference)
        self.assertEqual(r_p4.stage2_amount_difference, Decimal("0.00"))
        self.assertEqual(r_p4.amount_difference, Decimal("0.00"))
        self.assertEqual(r_p4.comparison_stage, ReconciliationResult.ComparisonStage.SETTLEMENT)
        self.assertEqual(r_p4.review_status, ReconciliationResult.ReviewStatus.OPEN)

        # SETTLEMENT_GROSS matched vs mismatch vs empty + inconsistent settlement error
        gross_ok = build_settlement_gross_result(
            run=self.run, settlement=s_p1, items=[i_p1], partial_bank_batch_ids=frozenset(),
        )
        self.assertEqual(gross_ok.settlement_match_status, ReconciliationResult.SettlementMatchStatus.INCLUDED)
        self.assertEqual(gross_ok.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)

        s_empty = self._stl("EMPTY", currency="INR", gross="200.00")
        gross_empty = build_settlement_gross_result(
            run=self.run, settlement=s_empty, items=[], partial_bank_batch_ids=frozenset([self.bank_batch.id]),
        )
        self.assertEqual(gross_empty.settlement_match_status, ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH)
        self.assertEqual(gross_empty.amount_difference, Decimal("200.00"))
        self.assertTrue(gross_empty.has_partial_bank_import_warning)
        self.assertEqual(gross_empty.review_status, ReconciliationResult.ReviewStatus.OPEN)

        s_usd = self._stl("USD-G", currency="USD", gross="100.00")
        with self.assertRaises(ReconciliationError):
            build_settlement_gross_result(
                run=self.run, settlement=s_usd, items=[i_p1], partial_bank_batch_ids=frozenset(),
            )

    def test_settlement_gross_mixed_gateway_currencies_rejected(self) -> None:
        """Test A: Cross-currency gateway item within an INR settlement must never sum 4000 INR + 6000 USD."""
        stl = self._stl("MIX-GW", currency="INR", gross="10000.00")
        gw_inr = self._gw("MIX-INR", amount="4000.00", currency="INR", status="SUCCESS")
        gw_usd = self._gw("MIX-USD", amount="6000.00", currency="USD", status="SUCCESS")
        item_inr = BankSettlementItem.objects.create(
            settlement=stl, gateway_transaction=gw_inr, item_amount=Decimal("4000.00"), row_number=2
        )
        item_usd = BankSettlementItem.objects.create(
            settlement=stl, gateway_transaction=gw_usd, item_amount=Decimal("6000.00"), row_number=3
        )

        result = build_settlement_gross_result(
            run=self.run,
            settlement=stl,
            items=[item_inr, item_usd],
            partial_bank_batch_ids=frozenset([self.bank_batch.id]),
        )
        result.full_clean()
        result.save()

        self.assertEqual(
            result.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertEqual(result.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertIsNone(result.settlement_item_amount)
        self.assertIsNone(result.stage2_amount_difference)
        self.assertIsNone(result.amount_difference)
        self.assertIsNone(result.comparison_stage)
        self.assertEqual(result.settlement_currency, "INR")
        self.assertEqual(result.bank_settlement_id, stl.id)
        self.assertTrue(result.has_partial_bank_import_warning)
        joined_reasons = " ".join(result.mismatch_reasons)
        self.assertIn("GW-M-MIX-USD (USD)", joined_reasons)
        self.assertIn("failed rows", joined_reasons)

    def test_settlement_gross_all_matching_gateway_currencies_aggregated(self) -> None:
        """Test B: Multiple same-currency INR gateway items aggregate and compare against gross_amount."""
        stl_match = self._stl("ALL-INR-OK", currency="INR", gross="10000.00")
        gw1 = self._gw("ALL-1", amount="4000.00", currency="INR", status="SUCCESS")
        gw2 = self._gw("ALL-2", amount="6000.00", currency="INR", status="SUCCESS")
        i1 = BankSettlementItem.objects.create(
            settlement=stl_match, gateway_transaction=gw1, item_amount=Decimal("4000.00"), row_number=2
        )
        i2 = BankSettlementItem.objects.create(
            settlement=stl_match, gateway_transaction=gw2, item_amount=Decimal("6000.00"), row_number=3
        )

        res_ok = build_settlement_gross_result(
            run=self.run,
            settlement=stl_match,
            items=[i1, i2],
            partial_bank_batch_ids=frozenset(),
        )
        res_ok.full_clean()
        self.assertEqual(res_ok.settlement_match_status, ReconciliationResult.SettlementMatchStatus.INCLUDED)
        self.assertEqual(res_ok.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)
        self.assertEqual(res_ok.settlement_item_amount, Decimal("10000.00"))
        self.assertEqual(res_ok.stage2_amount_difference, Decimal("0.00"))
        self.assertEqual(res_ok.amount_difference, Decimal("0.00"))
        self.assertEqual(res_ok.comparison_stage, ReconciliationResult.ComparisonStage.SETTLEMENT)

        # Mismatched gross when same-currency items total 9500.00 vs 10000.00
        stl_diff = self._stl("ALL-INR-DIFF", currency="INR", gross="10000.00")
        i3 = BankSettlementItem.objects.create(
            settlement=stl_diff, gateway_transaction=gw1, item_amount=Decimal("4000.00"), row_number=2
        )
        i4 = BankSettlementItem.objects.create(
            settlement=stl_diff, gateway_transaction=gw2, item_amount=Decimal("5500.00"), row_number=3
        )
        res_diff = build_settlement_gross_result(
            run=self.run,
            settlement=stl_diff,
            items=[i3, i4],
            partial_bank_batch_ids=frozenset(),
        )
        res_diff.full_clean()
        self.assertEqual(
            res_diff.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
        )
        self.assertEqual(res_diff.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(res_diff.settlement_item_amount, Decimal("9500.00"))
        self.assertEqual(res_diff.stage2_amount_difference, Decimal("500.00"))
        self.assertEqual(res_diff.amount_difference, Decimal("500.00"))

    def test_stage1_partial_business_and_gateway_advisory_warnings(self) -> None:
        """Stage 1 annotates MISSING_IN_BUSINESS/MISSING_IN_GATEWAY only when relevant side is partial."""
        b_ok = self._bus("SP1", amount="100.00", currency="INR", status="SUCCESS")
        g_ok = self._gw("SP1", amount="100.00", currency="INR", status="SUCCESS")

        # Without partial context -> base 1-sentence reason only
        st_mb0, _, reasons_mb0 = evaluate_stage1(None, g_ok)
        self.assertEqual(st_mb0, ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS)
        self.assertEqual(len(reasons_mb0), 1)
        st_mg0, _, reasons_mg0 = evaluate_stage1(b_ok, None)
        self.assertEqual(st_mg0, ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY)
        self.assertEqual(len(reasons_mg0), 1)

        # Partial BUSINESS annotates MISSING_IN_BUSINESS without mutating status or review_status
        res_mb = build_order_transaction_result(
            run=self.run,
            order_id=g_ok.order_id,
            bus_txn=None,
            gw_txn=g_ok,
            items=[],
            has_eligible_bank_batches=False,
            has_partial_bank_import=False,
            has_partial_business_import=True,
            has_partial_gateway_import=False,
        )
        res_mb.full_clean()
        self.assertEqual(res_mb.payment_match_status, ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS)
        self.assertEqual(res_mb.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertFalse(res_mb.has_partial_bank_import_warning)
        self.assertEqual(len(res_mb.mismatch_reasons), 2)
        self.assertIn("incomplete business import", res_mb.mismatch_reasons[1])

        # Partial GATEWAY annotates MISSING_IN_GATEWAY without mutating status or review_status
        res_mg = build_order_transaction_result(
            run=self.run,
            order_id=b_ok.order_id,
            bus_txn=b_ok,
            gw_txn=None,
            items=[],
            has_eligible_bank_batches=False,
            has_partial_bank_import=False,
            has_partial_business_import=False,
            has_partial_gateway_import=True,
        )
        res_mg.full_clean()
        self.assertEqual(res_mg.payment_match_status, ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY)
        self.assertEqual(res_mg.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertFalse(res_mg.has_partial_bank_import_warning)
        self.assertEqual(len(res_mg.mismatch_reasons), 2)
        self.assertIn("incomplete gateway import", res_mg.mismatch_reasons[1])

        # Unrelated MATCHED, AMOUNT_MISMATCH, CURRENCY_MISMATCH, and STATUS_MISMATCH get NO new warning
        res_match = build_order_transaction_result(
            run=self.run,
            order_id=b_ok.order_id,
            bus_txn=b_ok,
            gw_txn=g_ok,
            items=[],
            has_eligible_bank_batches=False,
            has_partial_bank_import=False,
            has_partial_business_import=True,
            has_partial_gateway_import=True,
        )
        self.assertEqual(res_match.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(res_match.mismatch_reasons, [])

        for label, b_kw, g_kw in (
            ("AMT", {"amount": "120.00"}, {"amount": "100.00"}),
            ("CUR", {"currency": "INR"}, {"currency": "USD"}),
            ("STS", {"status": "SUCCESS"}, {"status": "FAILED"}),
        ):
            bx = self._bus(f"SP-{label}", **b_kw)
            gx = self._gw(f"SP-{label}", **g_kw)
            _, _, reasons_x = evaluate_stage1(
                bx,
                gx,
                has_partial_business_import=True,
                has_partial_gateway_import=True,
            )
            self.assertEqual(len(reasons_x), 1)
            self.assertNotIn("incomplete", reasons_x[0])

    def test_perf06_dictionary_lookup_and_standalone_fallback_compatibility(self) -> None:
        """PERF-06 dict lookups avoid lazy queries while preserving standalone ORM fallback & accuracy."""
        stl_inr = self._stl("P6-INR", currency="INR", gross="100.00")
        stl_usd = self._stl("P6-USD", currency="USD", gross="50.00")
        gw_inr = self._gw("P6-1", amount="150.00", currency="INR", status="SUCCESS")
        gw_usd = self._gw("P6-2", amount="50.00", currency="USD", status="SUCCESS")

        i1_raw = BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_inr,
            item_amount=Decimal("100.00"),
            row_number=2,
        )
        i2_raw = BankSettlementItem.objects.create(
            settlement=stl_usd,
            gateway_transaction=gw_inr,
            item_amount=Decimal("50.00"),
            row_number=2,
        )
        i3_raw = BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_usd,
            item_amount=Decimal("40.00"),
            row_number=3,
        )

        # Fetch fresh BankSettlementItem instances WITHOUT preloaded FKs to prove 0 lazy SELECTs with maps
        i1 = BankSettlementItem.objects.get(pk=i1_raw.pk)
        i2 = BankSettlementItem.objects.get(pk=i2_raw.pk)
        i3 = BankSettlementItem.objects.get(pk=i3_raw.pk)

        settlements_by_id = {stl_inr.id: stl_inr, stl_usd.id: stl_usd}
        gateway_txns_by_id = {gw_inr.id: gw_inr, gw_usd.id: gw_usd}

        # Dictionary path: 0 DB queries for mixed INR/USD settlements & cross-currency settlement gross
        with self.assertNumQueries(0):
            ord_mix = build_order_transaction_result(
                run=self.run,
                order_id=gw_inr.order_id,
                bus_txn=None,
                gw_txn=gw_inr,
                items=[i1, i2],
                has_eligible_bank_batches=True,
                has_partial_bank_import=False,
                settlements_by_id=settlements_by_id,
            )
            ord_cross = build_order_transaction_result(
                run=self.run,
                order_id=gw_usd.order_id,
                bus_txn=None,
                gw_txn=gw_usd,
                items=[i3],
                has_eligible_bank_batches=True,
                has_partial_bank_import=False,
                settlements_by_id=settlements_by_id,
            )
            gross_mix = build_settlement_gross_result(
                run=self.run,
                settlement=stl_inr,
                items=[i1, i3],
                partial_bank_batch_ids=frozenset(),
                settlements_by_id=settlements_by_id,
                gateway_transactions_by_id=gateway_txns_by_id,
            )
            gross_usd = build_settlement_gross_result(
                run=self.run,
                settlement=stl_usd,
                items=[i2],
                partial_bank_batch_ids=frozenset(),
                settlements_by_id=settlements_by_id,
                gateway_transactions_by_id=gateway_txns_by_id,
            )

        self.assertEqual(
            ord_mix.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertEqual(
            ord_cross.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertEqual(
            gross_mix.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertIn(f"{gw_usd.gateway_transaction_id} (USD)", " ".join(gross_mix.mismatch_reasons))
        self.assertIn(f"{gw_inr.gateway_transaction_id} (INR)", " ".join(gross_usd.mismatch_reasons))

        # Standalone fallback path (no dicts passed) matches dictionary results identically
        i1_fb = BankSettlementItem.objects.get(pk=i1_raw.pk)
        i2_fb = BankSettlementItem.objects.get(pk=i2_raw.pk)
        i3_fb = BankSettlementItem.objects.get(pk=i3_raw.pk)

        ord_mix_fb = build_order_transaction_result(
            run=self.run,
            order_id=gw_inr.order_id,
            bus_txn=None,
            gw_txn=gw_inr,
            items=[i1_fb, i2_fb],
            has_eligible_bank_batches=True,
            has_partial_bank_import=False,
        )
        gross_mix_fb = build_settlement_gross_result(
            run=self.run,
            settlement=stl_inr,
            items=[i1_fb, i3_fb],
            partial_bank_batch_ids=frozenset(),
        )
        self.assertEqual(ord_mix_fb.settlement_match_status, ord_mix.settlement_match_status)
        self.assertEqual(ord_mix_fb.mismatch_reasons, ord_mix.mismatch_reasons)
        self.assertEqual(gross_mix_fb.settlement_match_status, gross_mix.settlement_match_status)
        self.assertEqual(gross_mix_fb.mismatch_reasons, gross_mix.mismatch_reasons)

    def test_perf06_resolve_item_settlement_dict_fallback_and_missing_guard(self) -> None:
        """_resolve_item_settlement supports None fallback, hits complete dicts in 0 queries, and fails fast on missing keys."""
        stl_inr = self._stl("P6-STL-ONLY", currency="INR", gross="100.00")
        gw_inr = self._gw("P6-STL-ONLY", amount="100.00", currency="INR", status="SUCCESS")
        item_raw = BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_inr,
            item_amount=Decimal("100.00"),
            row_number=2,
        )

        # 1. None dictionary preserves standalone ORM relationship fallback
        item_fb = BankSettlementItem.objects.get(pk=item_raw.pk)
        self.assertEqual(item_fb._state.fields_cache, {})
        with self.assertNumQueries(1):
            resolved_fb = _resolve_item_settlement(item_fb, None)
        self.assertEqual(resolved_fb, stl_inr)

        # 2. Complete dictionary returns the mapped object with zero DB queries
        item_dict = BankSettlementItem.objects.get(pk=item_raw.pk)
        self.assertEqual(item_dict._state.fields_cache, {})
        settlement_map = {stl_inr.id: stl_inr}
        with self.assertNumQueries(0):
            resolved_dict = _resolve_item_settlement(item_dict, settlement_map)
            stage2_status, _, _, _, _, _ = evaluate_stage2(
                gw_inr,
                [item_dict],
                has_eligible_bank_batches=True,
                has_partial_bank_import=False,
                settlements_by_id=settlement_map,
            )
        self.assertIs(resolved_dict, stl_inr)
        self.assertEqual(
            stage2_status,
            ReconciliationResult.SettlementMatchStatus.INCLUDED,
        )

        # 3. Incomplete dictionary raises ReconciliationError with settlement & item IDs and 0 DB queries
        item_missing = BankSettlementItem.objects.get(pk=item_raw.pk)
        self.assertEqual(item_missing._state.fields_cache, {})
        with self.assertNumQueries(0):
            with self.assertRaises(ReconciliationError) as direct_err:
                _resolve_item_settlement(item_missing, {})
        self.assertIn(str(stl_inr.id), str(direct_err.exception))
        self.assertIn(str(item_missing.id), str(direct_err.exception))

        with self.assertNumQueries(0):
            with self.assertRaises(ReconciliationError) as stage2_err:
                evaluate_stage2(
                    gw_inr,
                    [item_missing],
                    has_eligible_bank_batches=True,
                    has_partial_bank_import=False,
                    settlements_by_id={},
                )
        self.assertIn(str(stl_inr.id), str(stage2_err.exception))
        self.assertIn(str(item_missing.id), str(stage2_err.exception))


class ReconciliationServiceIntegrationAndConcurrencyTests(TransactionTestCase):
    """End-to-end service, atomicity, counter, audit, duplicate, and PostgreSQL concurrency tests."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="recon_svc_user",
            email="recon_svc@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.dt = datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc)

    def _seed_sample_dataset(self):
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="svc_bus.csv",
            file_hash=hashlib.sha256(b"svc-bus").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="svc_gw.csv",
            file_hash=hashlib.sha256(b"svc-gw").hexdigest(),
            total_records=3,
            successful_records=3,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="svc_bank.csv",
            file_hash=hashlib.sha256(b"svc-bank").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        # Order 1: Clean MATCHED + INCLUDED
        b1 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-E2E-1",
            order_id="ORD-E2E-1",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.user,
        )
        g1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-E2E-1",
            order_id="ORD-E2E-1",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.user,
        )

        # Order 2: Multi-settlement 16B+ aggregate (8B + 8B) vs GW 100.00 (unbatched API txns)
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-E2E-2",
            order_id="ORD-E2E-2",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )
        g2 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-E2E-2",
            order_id="ORD-E2E-2",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )

        # Order 3: MISSING_IN_BUSINESS + FAILED GW with unexpected item
        g3 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-E2E-3",
            order_id="ORD-E2E-3",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="FAILED",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.user,
        )

        # 2 BankSettlements:
        # STL-1 has 200.00 + 8,000,000,000.00 + 50.00 = 8,000,000,250.00 (gross matches sum!)
        # STL-2 has 8,000,000,000.00 item but gross 7,000,000,000.00 (SETTLEMENT_AMOUNT_MISMATCH)
        stl1 = BankSettlement.objects.create(
            settlement_reference="STL-E2E-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("8000000250.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("8000000250.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        stl2 = BankSettlement.objects.create(
            settlement_reference="STL-E2E-2",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("7000000000.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("7000000000.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        BankSettlementItem.objects.create(settlement=stl1, gateway_transaction=g1, item_amount=Decimal("200.00"), row_number=2)
        BankSettlementItem.objects.create(settlement=stl1, gateway_transaction=g2, item_amount=Decimal("8000000000.00"), row_number=3)
        BankSettlementItem.objects.create(settlement=stl1, gateway_transaction=g3, item_amount=Decimal("50.00"), row_number=4)
        BankSettlementItem.objects.create(settlement=stl2, gateway_transaction=g2, item_amount=Decimal("8000000000.00"), row_number=2)
        return b1, g1, g2, g3, stl1, stl2

    def test_end_to_end_trigger_counters_rerun_retry_and_audit_logs(self) -> None:
        """Full reconciliation persists accurate DB counters, audits, duplicates, reruns, and retries."""
        self._seed_sample_dataset()

        # Nested atomic trigger rejected before advisory lock or run creation
        with transaction.atomic():
            with self.assertRaises(ReconciliationTransactionStateError):
                trigger_reconciliation(user=self.user)
        self.assertEqual(ReconciliationRun.objects.count(), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        run1 = trigger_reconciliation(user=self.user, confirm_rerun=False)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)
        self.assertEqual(run1.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertFalse(run1.is_rerun)
        self.assertTrue(run1.has_partial_bank_import)
        self.assertEqual(len(run1.snapshot_scope), 7)

        # 3 ORDER_TRANSACTION + 2 SETTLEMENT_GROSS = 5 total (2 matched: ORD-1 & STL-1; 3 open: ORD-2, ORD-3, STL-2)
        db_matched = run1.results.filter(review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED).count()
        db_open = run1.results.filter(review_status=ReconciliationResult.ReviewStatus.OPEN).count()
        self.assertEqual(db_matched, 2)
        self.assertEqual(db_open, 3)
        self.assertEqual(run1.matched_count, db_matched)
        self.assertEqual(run1.mismatched_count, db_open)
        self.assertEqual(run1.total_records, db_matched + db_open)

        ord2 = run1.results.get(order_id="ORD-E2E-2")
        self.assertEqual(ord2.settlement_item_amount, Decimal("16000000000.00"))
        self.assertEqual(ord2.amount_difference, Decimal("-15999999900.00"))

        self.assertTrue(
            AuditLog.objects.filter(
                action="RECONCILIATION_RUN_STARTED",
                entity_id=str(run1.id),
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="RECONCILIATION_RUN_COMPLETED",
                entity_id=str(run1.id),
            ).exists()
        )

        # Duplicate scope with confirm_rerun=False -> HTTP 409; confirm_rerun=True -> is_rerun=True
        with self.assertRaises(DuplicateReconciliationScopeError):
            trigger_reconciliation(user=self.user, confirm_rerun=False)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        run2 = trigger_reconciliation(user=self.user, confirm_rerun=True)
        self.assertTrue(run2.is_rerun)
        self.assertEqual(run2.scope_hash, run1.scope_hash)
        self.assertEqual(ReconciliationRun.objects.filter(run_status="COMPLETED").count(), 2)

        # Adding a new transaction produces a fresh scope -> confirm_rerun=False succeeds (is_rerun=False)
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-E2E-NEW",
            order_id="ORD-E2E-NEW",
            amount=Decimal("10.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        run3 = trigger_reconciliation(user=self.user, confirm_rerun=False)
        self.assertFalse(run3.is_rerun)
        self.assertNotEqual(run3.scope_hash, run1.scope_hash)

    def test_tier2_failure_rollbacks_and_failed_run_retry(self) -> None:
        """Tier 2 failures across insert/overflow/counter/audit roll back results and mark FAILED safely."""
        self._seed_sample_dataset()

        # Case 1: Simulated result bulk_create failure
        with patch(
            "apps.reconciliation.services.ReconciliationResult.objects.bulk_create",
            side_effect=OperationalError("simulated bulk insert crash"),
        ):
            with self.assertRaises(OperationalError):
                trigger_reconciliation(user=self.user)

        failed_run = ReconciliationRun.objects.order_by("-id").first()
        self.assertEqual(failed_run.run_status, ReconciliationRun.RunStatus.FAILED)
        self.assertEqual(failed_run.results.count(), 0)
        self.assertIn("OperationalError", failed_run.error_message)
        self.assertTrue(
            AuditLog.objects.filter(
                action="RECONCILIATION_RUN_FAILED",
                entity_id=str(failed_run.id),
            ).exists()
        )
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        # Case 2: Aggregate precision overflow (> NUMERIC(18,2)) inside Tier 2 rolls back everything
        with patch(
            "apps.reconciliation.services.build_order_transaction_result",
            side_effect=AggregatePrecisionExceededError("aggregate exceeded"),
        ):
            with self.assertRaises(AggregatePrecisionExceededError):
                trigger_reconciliation(user=self.user)
        failed_overflow = ReconciliationRun.objects.order_by("-id").first()
        self.assertEqual(failed_overflow.run_status, ReconciliationRun.RunStatus.FAILED)
        self.assertEqual(failed_overflow.results.count(), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        # Case 3: Failure during counter update / run.save in Tier 2 rolls back persisted bulk_create rows
        orig_run_save = ReconciliationRun.save

        def fail_on_completed_save(instance, *args, **kwargs):
            if instance.run_status == ReconciliationRun.RunStatus.COMPLETED:
                raise OperationalError("simulated counter update crash")
            return orig_run_save(instance, *args, **kwargs)

        with patch.object(ReconciliationRun, "save", autospec=True, side_effect=fail_on_completed_save):
            with self.assertRaises(OperationalError):
                trigger_reconciliation(user=self.user)
        failed_save = ReconciliationRun.objects.order_by("-id").first()
        self.assertEqual(failed_save.run_status, ReconciliationRun.RunStatus.FAILED)
        self.assertEqual(failed_save.results.count(), 0)

        # Case 4: Failure during completion AuditLog rolls back results and COMPLETED status
        orig_audit = __import__("apps.reconciliation.services", fromlist=["record_audit_log"]).record_audit_log

        def fail_on_completed_audit(*args, **kwargs):
            if kwargs.get("action") == "RECONCILIATION_RUN_COMPLETED":
                raise RuntimeError("simulated audit failure")
            return orig_audit(*args, **kwargs)

        with patch("apps.reconciliation.services.record_audit_log", side_effect=fail_on_completed_audit):
            with self.assertRaises(RuntimeError):
                trigger_reconciliation(user=self.user)
        failed_audit = ReconciliationRun.objects.order_by("-id").first()
        self.assertEqual(failed_audit.run_status, ReconciliationRun.RunStatus.FAILED)
        self.assertEqual(failed_audit.results.count(), 0)

        # Case 5: Retry after FAILED runs succeeds with confirm_rerun=False and is_rerun=False
        retried = trigger_reconciliation(user=self.user, confirm_rerun=False)
        self.assertEqual(retried.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertFalse(retried.is_rerun)
        self.assertEqual(retried.total_records, 5)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        # Active RUNNING run check (and Tier 1 failure leaves 0 RUNNING runs)
        ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=retried.scope_hash,
            triggered_by=self.user,
        )
        with self.assertRaises(ActiveReconciliationRunError):
            trigger_reconciliation(user=self.user, confirm_rerun=True)
        self.assertEqual(ReconciliationRun.objects.filter(run_status="RUNNING").count(), 1)
        ReconciliationRun.objects.filter(run_status="RUNNING").delete()

        # StaleRunAbortedError when run transitioned before Tier 2 lock
        orig_select = ReconciliationRun.objects.select_for_update

        def fail_run_before_tier2_lock(*args, **kwargs):
            ReconciliationRun.objects.filter(run_status="RUNNING").update(run_status="FAILED")
            return orig_select(*args, **kwargs)

        with patch.object(ReconciliationRun.objects, "select_for_update", side_effect=fail_run_before_tier2_lock):
            with self.assertRaises(StaleRunAbortedError):
                trigger_reconciliation(user=self.user, confirm_rerun=True)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

    @override_settings(RECONCILIATION_LOCK_TIMEOUT_MS=15000)
    def test_concurrent_duplicate_scope_race_with_confirm_rerun_false_and_true(self) -> None:
        """
        Reproduce exact concurrent COMPLETED-scope race across two PostgreSQL connections:
        - Request A starts and pauses mid-Tier 2 before completing.
        - Request B arrives while A holds the advisory lock and observes live lock contention.
        - After A commits COMPLETED and unlocks, B takes a fresh REPEATABLE READ snapshot:
          - confirm_rerun=False -> B raises DuplicateReconciliationScopeError (HTTP 409).
          - confirm_rerun=True  -> B creates a new COMPLETED run with is_rerun=True.
        """
        from apps.reconciliation import services as recon_services

        remote_event_timeout = 20.0
        worker_join_timeout = 25.0
        orig_bulk_create = ReconciliationResult.objects.bulk_create
        db_wrapper_cls = type(connections["default"])
        orig_db_cursor = db_wrapper_cls.cursor

        def _format_outcome(label: str, outcome: dict[str, object]) -> str:
            if "error" in outcome:
                return f"{label} raised {outcome['error']!r}:\n{outcome.get('traceback', '')}"
            run_obj = outcome.get("run")
            return f"{label} outcome run={getattr(run_obj, 'id', run_obj)!r}"

        def _run_concurrent_race(confirm_rerun_b: bool) -> tuple[dict[str, object], dict[str, object], list[int]]:
            a_paused_in_tier2 = threading.Event()
            b_saw_lock_contention = threading.Event()
            release_a = threading.Event()
            worker_idents: dict[str, int] = {}
            worker_pids: dict[str, int] = {}
            a_outcome: dict[str, object] = {}
            b_outcome: dict[str, object] = {}

            def pausing_bulk_create(objs, **kwargs):
                if threading.get_ident() == worker_idents.get("a") and not a_paused_in_tier2.is_set():
                    a_paused_in_tier2.set()
                    if not release_a.wait(timeout=remote_event_timeout):
                        raise TimeoutError("Worker A timed out waiting for test release signal in Tier 2.")
                return orig_bulk_create(objs, **kwargs)

            class _TryLockObserveCursor:
                """Observe Worker B's pg_try_advisory_lock poll to confirm live lock contention."""

                def __init__(self, inner_cursor):
                    self._inner = inner_cursor
                    self._watching_try_lock = False

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return self._inner.__exit__(exc_type, exc, tb)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def execute(self, sql, params=None):
                    self._watching_try_lock = isinstance(sql, str) and "pg_try_advisory_lock" in sql
                    return self._inner.execute(sql, params)

                def fetchone(self):
                    row = self._inner.fetchone()
                    if self._watching_try_lock:
                        self._watching_try_lock = False
                        if not (row and row[0]):
                            b_saw_lock_contention.set()
                    return row

            def wrapped_cursor(db_conn):
                cursor = orig_db_cursor(db_conn)
                if threading.get_ident() == worker_idents.get("b"):
                    return _TryLockObserveCursor(cursor)
                return cursor

            def run_a() -> None:
                worker_idents["a"] = threading.get_ident()
                try:
                    a_outcome["run"] = trigger_reconciliation(user=self.user, confirm_rerun=False)
                except Exception as exc:
                    a_outcome["error"] = exc
                    a_outcome["traceback"] = traceback.format_exc()
                finally:
                    if connection.connection is not None:
                        worker_pids["a"] = _get_backend_pid(connection)
                    connections.close_all()

            def run_b() -> None:
                worker_idents["b"] = threading.get_ident()
                try:
                    b_outcome["run"] = trigger_reconciliation(user=self.user, confirm_rerun=confirm_rerun_b)
                except Exception as exc:
                    b_outcome["error"] = exc
                    b_outcome["traceback"] = traceback.format_exc()
                finally:
                    if connection.connection is not None:
                        worker_pids["b"] = _get_backend_pid(connection)
                    connections.close_all()

            t_a = threading.Thread(target=run_a, name="recon-race-worker-a")
            t_b = threading.Thread(target=run_b, name="recon-race-worker-b")

            with (
                patch.object(
                    recon_services.ReconciliationResult.objects,
                    "bulk_create",
                    side_effect=pausing_bulk_create,
                ),
                patch.object(db_wrapper_cls, "cursor", new=wrapped_cursor),
            ):
                try:
                    t_a.start()
                    self.assertTrue(
                        a_paused_in_tier2.wait(timeout=remote_event_timeout),
                        f"Worker A did not pause in Tier 2 within {remote_event_timeout}s. "
                        f"{_format_outcome('Worker A', a_outcome)}",
                    )

                    t_b.start()
                    self.assertTrue(
                        b_saw_lock_contention.wait(timeout=remote_event_timeout),
                        f"Worker B did not observe advisory-lock contention within {remote_event_timeout}s. "
                        f"{_format_outcome('Worker B', b_outcome)}",
                    )

                    release_a.set()
                    t_a.join(timeout=worker_join_timeout)
                    t_b.join(timeout=worker_join_timeout)
                    self.assertFalse(t_a.is_alive(), "Worker A remained alive after join timeout.")
                    self.assertFalse(t_b.is_alive(), "Worker B remained alive after join timeout.")
                finally:
                    release_a.set()
                    if t_a.ident is not None:
                        t_a.join(timeout=worker_join_timeout)
                    if t_b.ident is not None:
                        t_b.join(timeout=worker_join_timeout)
                    self.assertFalse(t_a.is_alive(), "Worker A remained alive during teardown cleanup.")
                    self.assertFalse(t_b.is_alive(), "Worker B remained alive during teardown cleanup.")

            return a_outcome, b_outcome, list(worker_pids.values())

        BusinessTransaction.objects.create(
            business_transaction_id="BUS-RACE-1",
            order_id="ORD-RACE-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )

        # Scenario 1: confirm_rerun=False on concurrent Request B
        a_outcome, b_outcome, worker_pids1 = _run_concurrent_race(confirm_rerun_b=False)
        self.assertIn("run", a_outcome, _format_outcome("Worker A", a_outcome))
        self.assertIsInstance(
            b_outcome.get("error"),
            DuplicateReconciliationScopeError,
            _format_outcome("Worker B", b_outcome),
        )
        self.assertEqual(ReconciliationRun.objects.filter(run_status="COMPLETED").count(), 1)
        self.assertEqual(len(worker_pids1), 2)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pids=worker_pids1), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, current_backend_only=False), 0)

        # Scenario 2: confirm_rerun=True on concurrent Request B while a fresh Run A completes
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-RACE-2",
            order_id="ORD-RACE-2",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        a_outcome2, b_outcome2, worker_pids2 = _run_concurrent_race(confirm_rerun_b=True)
        self.assertIn("run", a_outcome2, _format_outcome("Worker A (rerun scenario)", a_outcome2))
        self.assertIn("run", b_outcome2, _format_outcome("Worker B (rerun scenario)", b_outcome2))
        self.assertFalse(a_outcome2["run"].is_rerun)
        self.assertTrue(b_outcome2["run"].is_rerun)
        self.assertEqual(b_outcome2["run"].scope_hash, a_outcome2["run"].scope_hash)
        self.assertEqual(len(worker_pids2), 2)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pids=worker_pids2), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, current_backend_only=False), 0)


    def test_end_to_end_settlement_gross_cross_currency_and_stage_regression(self) -> None:
        """
        Tests C & D: End-to-end run flags cross-currency SETTLEMENT_GROSS cleanly while preserving
        Stage 1/2 behavior, partial bank import warnings, and exact DB-aggregated counters.
        """
        bank_partial = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="e2e_cross_bank.csv",
            file_hash=hashlib.sha256(b"e2e-cross-bank").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-CC-1",
            order_id="ORD-CC-1",
            amount=Decimal("4000.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        gw1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-CC-1",
            order_id="ORD-CC-1",
            amount=Decimal("4000.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-CC-2",
            order_id="ORD-CC-2",
            amount=Decimal("6000.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        gw2 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-CC-2",
            order_id="ORD-CC-2",
            amount=Decimal("6000.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )

        stl = BankSettlement.objects.create(
            settlement_reference="STL-CC-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("10000.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("10000.00"),
            import_batch=bank_partial,
            created_by=self.user,
        )
        BankSettlementItem.objects.create(
            settlement=stl, gateway_transaction=gw1, item_amount=Decimal("4000.00"), row_number=2
        )
        BankSettlementItem.objects.create(
            settlement=stl, gateway_transaction=gw2, item_amount=Decimal("6000.00"), row_number=3
        )

        run = trigger_reconciliation(user=self.user)
        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertTrue(run.has_partial_bank_import)

        # SETTLEMENT_GROSS result must flag SETTLEMENT_CURRENCY_MISMATCH / OPEN with NULL numeric sum & diff
        gross_res = run.results.get(record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS)
        self.assertEqual(
            gross_res.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertEqual(gross_res.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertIsNone(gross_res.settlement_item_amount)
        self.assertIsNone(gross_res.stage2_amount_difference)
        self.assertIsNone(gross_res.amount_difference)
        self.assertIsNone(gross_res.comparison_stage)
        self.assertEqual(gross_res.settlement_currency, "INR")
        self.assertTrue(gross_res.has_partial_bank_import_warning)
        self.assertIn("GW-CC-2 (USD)", " ".join(gross_res.mismatch_reasons))

        # Regression: ORD-CC-1 (INR/INR/INR) is MATCHED + INCLUDED -> NOT_REQUIRED
        ord1_res = run.results.get(order_id="ORD-CC-1")
        self.assertEqual(ord1_res.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(ord1_res.settlement_match_status, ReconciliationResult.SettlementMatchStatus.INCLUDED)
        self.assertEqual(ord1_res.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)
        self.assertEqual(ord1_res.amount_difference, Decimal("0.00"))
        self.assertEqual(ord1_res.comparison_stage, ReconciliationResult.ComparisonStage.PAYMENT)

        # Regression: ORD-CC-2 (Stage 1 USD/USD MATCHED, Stage 2 USD gw vs INR settlement -> SETTLEMENT_CURRENCY_MISMATCH)
        ord2_res = run.results.get(order_id="ORD-CC-2")
        self.assertEqual(ord2_res.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(
            ord2_res.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertEqual(ord2_res.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertIsNone(ord2_res.stage2_amount_difference)
        self.assertEqual(ord2_res.stage1_amount_difference, Decimal("0.00"))
        self.assertEqual(ord2_res.amount_difference, Decimal("0.00"))
        self.assertEqual(ord2_res.comparison_stage, ReconciliationResult.ComparisonStage.PAYMENT)

        # Counters across all 3 results: 1 matched (ORD-CC-1), 2 open (ORD-CC-2 + SETTLEMENT_GROSS)
        self.assertEqual(run.total_records, 3)
        self.assertEqual(run.matched_count, 1)
        self.assertEqual(run.mismatched_count, 2)
        self.assertEqual(
            run.matched_count,
            run.results.filter(review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED).count(),
        )
        self.assertEqual(
            run.mismatched_count,
            run.results.filter(review_status=ReconciliationResult.ReviewStatus.OPEN).count(),
        )

    def test_trigger_reconciliation_actor_validation_and_fresh_db_attribution(self) -> None:
        """
        Reject invalid, inactive, stale, deleted, unsaved, spoofed, and unauthorized actors
        before acquiring advisory lock or writing runs/results/audit logs; accept active
        ADMIN and FINANCE using fresh database attribution.
        """
        self._seed_sample_dataset()
        baseline_audit_count = AuditLog.objects.count()

        admin_actor = User.objects.create_user(
            username="recon_svc_admin",
            email="recon_svc_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        inactive_actor = User.objects.create_user(
            username="recon_svc_inactive",
            email="recon_svc_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        to_deactivate = User.objects.create_user(
            username="recon_svc_stale_inactive",
            email="recon_svc_stale_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        stale_inactive = User.objects.get(pk=to_deactivate.pk)
        User.objects.filter(pk=to_deactivate.pk).update(is_active=False)

        to_delete = User.objects.create_user(
            username="recon_svc_deleted",
            email="recon_svc_deleted@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_deleted = User.objects.get(pk=to_delete.pk)
        to_delete.delete()

        unsaved_user = User(
            username="recon_svc_unsaved",
            email="recon_svc_unsaved@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_actor = SimpleNamespace(
            pk=admin_actor.pk,
            id=admin_actor.id,
            username="spoofed_recon_admin",
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
        )

        with patch(
            "apps.reconciliation.services.reconciliation_advisory_lock",
            wraps=reconciliation_advisory_lock,
        ) as adv_lock_spy:
            for bad_actor in (
                None,
                AnonymousUser(),
                inactive_actor,
                stale_inactive,
                stale_deleted,
                unsaved_user,
                spoofed_actor,
            ):
                with self.subTest(bad_actor=bad_actor):
                    with self.assertRaises(PermissionDenied):
                        trigger_reconciliation(user=bad_actor)

            # Persisted non-ADMIN/non-FINANCE (e.g., VIEWER) role is also rejected before lock acquisition.
            viewer_db_record = User(
                pk=self.user.pk,
                username="recon_db_viewer",
                email="recon_db_viewer@example.com",
                role="VIEWER",
                is_active=True,
            )
            with patch("apps.users.permissions.User.objects.filter") as mock_filter:
                mock_filter.return_value.first.return_value = viewer_db_record
                with self.assertRaises(PermissionDenied):
                    trigger_reconciliation(user=self.user)

            adv_lock_spy.assert_not_called()

        self.assertEqual(ReconciliationRun.objects.count(), 0)
        self.assertEqual(ReconciliationResult.objects.count(), 0)
        self.assertEqual(AuditLog.objects.count(), baseline_audit_count)

        # Active ADMIN succeeds and refreshes actor attributes from current DB state
        stale_admin_ref = User.objects.get(pk=admin_actor.pk)
        User.objects.filter(pk=admin_actor.pk).update(username="recon_svc_admin_renamed")
        admin_run = trigger_reconciliation(user=stale_admin_ref, confirm_rerun=False)
        self.assertEqual(admin_run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(admin_run.triggered_by_id, admin_actor.id)
        self.assertEqual(admin_run.triggered_by.username, "recon_svc_admin_renamed")
        self.assertEqual(
            AuditLog.objects.filter(
                action__in=["RECONCILIATION_RUN_STARTED", "RECONCILIATION_RUN_COMPLETED"],
                entity_id=str(admin_run.id),
                user_id=admin_actor.id,
            ).count(),
            2,
        )

        # Active FINANCE succeeds on explicit rerun
        finance_run = trigger_reconciliation(user=self.user, confirm_rerun=True)
        self.assertEqual(finance_run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertTrue(finance_run.is_rerun)
        self.assertEqual(finance_run.triggered_by_id, self.user.id)
        self.assertEqual(
            AuditLog.objects.filter(
                action__in=["RECONCILIATION_RUN_STARTED", "RECONCILIATION_RUN_COMPLETED"],
                entity_id=str(finance_run.id),
                user_id=self.user.id,
            ).count(),
            2,
        )

    def test_partial_business_and_gateway_runs_and_historical_run_immutability(self) -> None:
        """Partial Business+Gateway runs emit run warnings and Stage 1 notes while leaving history unchanged."""
        clean_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="clean_hist_bus.csv",
            file_hash=hashlib.sha256(b"clean-hist-bus").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        clean_gw = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="clean_hist_gw.csv",
            file_hash=hashlib.sha256(b"clean-hist-gw").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-HIST-1",
            order_id="ORD-HIST-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=clean_gw,
            created_by=self.user,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-HIST-OK",
            order_id="ORD-HIST-OK",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=clean_bus,
            created_by=self.user,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-HIST-OK",
            order_id="ORD-HIST-OK",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=clean_gw,
            created_by=self.user,
        )

        # Historical Run 1 with zero partial batches
        run1 = trigger_reconciliation(user=self.user)
        self.assertFalse(run1.has_partial_bank_import)
        self.assertEqual(run1.partial_import_warnings, [])
        run1_hist_mb = run1.results.get(order_id="ORD-HIST-1")
        self.assertEqual(len(run1_hist_mb.mismatch_reasons), 1)

        # Now add partial BUSINESS and partial GATEWAY batches with matched, mismatch, and missing orders
        part_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="part_svc_bus.csv",
            file_hash=hashlib.sha256(b"part-svc-bus").hexdigest(),
            total_records=4,
            successful_records=2,
            failed_records=2,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        part_gw = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="part_svc_gw.csv",
            file_hash=hashlib.sha256(b"part-svc-gw").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        # Missing in Gateway
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-PART-MG",
            order_id="ORD-PART-MG",
            amount=Decimal("75.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=part_bus,
            created_by=self.user,
        )
        # Paired Amount Mismatch (no partial Stage 1 warning)
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-PART-AMT",
            order_id="ORD-PART-AMT",
            amount=Decimal("200.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=part_bus,
            created_by=self.user,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-PART-AMT",
            order_id="ORD-PART-AMT",
            amount=Decimal("180.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=part_gw,
            created_by=self.user,
        )
        # Missing in Business (from partial GW)
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-PART-MB",
            order_id="ORD-PART-MB",
            amount=Decimal("90.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=part_gw,
            created_by=self.user,
        )

        run2 = trigger_reconciliation(user=self.user)
        self.assertFalse(run2.has_partial_bank_import)
        self.assertEqual(
            run2.partial_import_warnings,
            [
                (
                    f"Business import batch #{part_bus.id} "
                    f"(BUSINESS, file 'part_svc_bus.csv', status=COMPLETED) "
                    f"completed with 2 succeeded, 2 failed, 4 total row(s)."
                ),
                (
                    f"Gateway import batch #{part_gw.id} "
                    f"(GATEWAY, file 'part_svc_gw.csv', status=COMPLETED) "
                    f"completed with 2 succeeded, 1 failed, 3 total row(s)."
                ),
            ],
        )

        r2_mb = run2.results.get(order_id="ORD-PART-MB")
        self.assertEqual(r2_mb.payment_match_status, ReconciliationResult.PaymentMatchStatus.MISSING_IN_BUSINESS)
        self.assertEqual(r2_mb.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertFalse(r2_mb.has_partial_bank_import_warning)
        self.assertEqual(len(r2_mb.mismatch_reasons), 2)
        self.assertIn("incomplete business import", r2_mb.mismatch_reasons[1])

        r2_mg = run2.results.get(order_id="ORD-PART-MG")
        self.assertEqual(r2_mg.payment_match_status, ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY)
        self.assertEqual(r2_mg.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertFalse(r2_mg.has_partial_bank_import_warning)
        self.assertEqual(len(r2_mg.mismatch_reasons), 2)
        self.assertIn("incomplete gateway import", r2_mg.mismatch_reasons[1])

        r2_amt = run2.results.get(order_id="ORD-PART-AMT")
        self.assertEqual(r2_amt.payment_match_status, ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH)
        self.assertEqual(len(r2_amt.mismatch_reasons), 1)
        self.assertNotIn("incomplete", r2_amt.mismatch_reasons[0])

        r2_ok = run2.results.get(order_id="ORD-HIST-OK")
        self.assertEqual(r2_ok.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)
        self.assertEqual(r2_ok.mismatch_reasons, [])

        # Historical Run 1 remains completely untouched
        run1.refresh_from_db()
        run1_hist_mb.refresh_from_db()
        self.assertEqual(run1.partial_import_warnings, [])
        self.assertEqual(len(run1_hist_mb.mismatch_reasons), 1)

    def test_order_missing_from_both_partial_business_and_gateway_batches(self) -> None:
        """Order dropped by both partial CSVs produces no result row while run persists both warnings."""
        part_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="both_miss_bus.csv",
            file_hash=hashlib.sha256(b"both-miss-bus").hexdigest(),
            total_records=2,
            successful_records=1,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        part_gw = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="both_miss_gw.csv",
            file_hash=hashlib.sha256(b"both-miss-gw").hexdigest(),
            total_records=2,
            successful_records=1,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        # ORD-BOTH-MISS failed validation in both CSVs so neither side persisted a row;
        # ORD-BOTH-OK succeeded on both sides cleanly.
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-BOTH-OK",
            order_id="ORD-BOTH-OK",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=part_bus,
            created_by=self.user,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-BOTH-OK",
            order_id="ORD-BOTH-OK",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=part_gw,
            created_by=self.user,
        )

        run = trigger_reconciliation(user=self.user)
        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(run.total_records, 1)
        self.assertEqual(run.matched_count, 1)
        self.assertEqual(run.mismatched_count, 0)
        self.assertFalse(run.has_partial_bank_import)
        self.assertEqual(
            run.partial_import_warnings,
            [
                (
                    f"Business import batch #{part_bus.id} "
                    f"(BUSINESS, file 'both_miss_bus.csv', status=COMPLETED) "
                    f"completed with 1 succeeded, 1 failed, 2 total row(s)."
                ),
                (
                    f"Gateway import batch #{part_gw.id} "
                    f"(GATEWAY, file 'both_miss_gw.csv', status=COMPLETED) "
                    f"completed with 1 succeeded, 1 failed, 2 total row(s)."
                ),
            ],
        )

        self.assertFalse(
            run.results.filter(
                record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                order_id="ORD-BOTH-MISS",
            ).exists()
        )
        ok_res = run.results.get(order_id="ORD-BOTH-OK")
        self.assertEqual(ok_res.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(ok_res.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)
        self.assertFalse(ok_res.has_partial_bank_import_warning)
        self.assertEqual(ok_res.mismatch_reasons, [])

    def test_perf04_large_result_batch_chunking_and_second_chunk_rollback(self) -> None:
        """PERF-04 flushes <=1,000 results per chunk, handles INR/USD gross/mismatch, and rolls back on later-chunk error."""
        from apps.reconciliation import services as recon_services

        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="p4_bus.csv",
            file_hash=hashlib.sha256(b"p4-bus").hexdigest(),
            total_records=1505,
            successful_records=1505,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="p4_gw.csv",
            file_hash=hashlib.sha256(b"p4-gw").hexdigest(),
            total_records=1505,
            successful_records=1505,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="p4_bank.csv",
            file_hash=hashlib.sha256(b"p4-bank").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        # Seed 1,505 matched/mismatched INR + USD orders plus 2 BankSettlements -> 1,507 results (>1,000)
        bus_objs = []
        gw_objs = []
        for idx in range(1505):
            currency = "USD" if idx % 5 == 0 else "INR"
            order_id = f"ORD-P4-{idx:04d}"
            bus_objs.append(
                BusinessTransaction(
                    business_transaction_id=f"BUS-P4-{idx:04d}",
                    order_id=order_id,
                    amount=Decimal("100.00"),
                    currency=currency,
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    import_batch=bus_batch,
                    created_by=self.user,
                )
            )
            gw_objs.append(
                GatewayTransaction(
                    gateway_transaction_id=f"GW-P4-{idx:04d}",
                    order_id=order_id,
                    amount=Decimal("100.00") if idx > 0 else Decimal("90.00"),
                    currency=currency,
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    import_batch=gw_batch,
                    created_by=self.user,
                )
            )
        BusinessTransaction.objects.bulk_create(bus_objs, batch_size=5000)
        created_gws = GatewayTransaction.objects.bulk_create(gw_objs, batch_size=5000)

        stl_inr = BankSettlement.objects.create(
            settlement_reference="STL-P4-INR",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        stl_usd = BankSettlement.objects.create(
            settlement_reference="STL-P4-USD",
            settlement_date=date(2026, 11, 28),
            currency="USD",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=created_gws[1],  # INR
            item_amount=Decimal("100.00"),
            row_number=2,
        )
        BankSettlementItem.objects.create(
            settlement=stl_usd,
            gateway_transaction=created_gws[0],  # USD
            item_amount=Decimal("90.00"),
            row_number=2,
        )

        # Compare genuine chunked flushes & verify chunk sizes <= 1,000 + deterministic ordering
        flush_sizes: list[int] = []
        orig_bulk_create = ReconciliationResult.objects.bulk_create

        def recording_bulk_create(objs, **kwargs):
            flush_sizes.append(len(objs))
            return orig_bulk_create(objs, **kwargs)

        with CaptureQueriesContext(connection) as tier2_ctx:
            with patch("apps.reconciliation.services.ReconciliationResult.objects.bulk_create", side_effect=recording_bulk_create):
                run1 = trigger_reconciliation(user=self.user)

        self.assertEqual(run1.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(flush_sizes, [1000, 507])
        self.assertLessEqual(max(flush_sizes), recon_services.RECONCILIATION_RESULT_BULK_SIZE)
        self.assertEqual(run1.total_records, 1507)
        # PERF-06: NO JOINs on bank_settlement_items inside Tier 2 (Tier 2 selects item_amount once)
        stl_item_queries = [
            q["sql"]
            for q in tier2_ctx
            if q["sql"].lstrip().startswith("SELECT")
            and 'FROM "bank_settlement_items"' in q["sql"]
            and '"bank_settlement_items"."item_amount"' in q["sql"]
        ]
        self.assertEqual(len(stl_item_queries), 1)
        self.assertNotIn("JOIN", stl_item_queries[0])

        # Add one more order so scope changes, then succeed chunk 1 genuinely and fail chunk 2!
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-P4-EXTRA",
            order_id="ORD-P4-EXTRA",
            amount=Decimal("50.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=None,
            created_by=self.user,
        )

        chunk_calls = {"count": 0, "first_chunk_persisted_in_tx": 0}

        def fail_on_second_chunk(objs, **kwargs):
            chunk_calls["count"] += 1
            if chunk_calls["count"] == 1:
                created = orig_bulk_create(objs, **kwargs)
                chunk_calls["first_chunk_persisted_in_tx"] = ReconciliationResult.objects.filter(
                    reconciliation_run_id=objs[0].reconciliation_run_id
                ).count()
                return created
            raise OperationalError("simulated second result chunk failure")

        with patch("apps.reconciliation.services.ReconciliationResult.objects.bulk_create", side_effect=fail_on_second_chunk):
            with self.assertRaises(OperationalError):
                trigger_reconciliation(user=self.user)

        self.assertEqual(chunk_calls["count"], 2)
        self.assertEqual(chunk_calls["first_chunk_persisted_in_tx"], 1000)

        failed_run = ReconciliationRun.objects.order_by("-id").first()
        self.assertEqual(failed_run.run_status, ReconciliationRun.RunStatus.FAILED)
        self.assertIn("OperationalError", failed_run.error_message)
        self.assertEqual(failed_run.results.count(), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

        # Historical Run 1 remains intact
        run1.refresh_from_db()
        self.assertEqual(run1.results.count(), 1507)

        # Retry after chunk failure succeeds cleanly with confirm_rerun=False
        retry_run = trigger_reconciliation(user=self.user, confirm_rerun=False)
        self.assertEqual(retry_run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertFalse(retry_run.is_rerun)
        self.assertEqual(retry_run.total_records, 1508)
        self.assertEqual(retry_run.results.count(), 1508)

    def test_perf06_tier2_loads_out_of_snapshot_item_gateway_transactions(self) -> None:
        """
        PERF-06 regression test: Tier 2 preloads settlement-item GatewayTransactions
        outside snapshot_scope['gateway_transaction_ids'] in bounded ascending chunks
        and rejects incomplete lookup dicts without silent ORM fallback.
        """
        from apps.reconciliation import snapshot as recon_snapshot

        gw_elig_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="p6_elig_gw.csv",
            file_hash=hashlib.sha256(b"p6-elig-gw").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_ineligible_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="p6_inelig_gw.csv",
            file_hash=hashlib.sha256(b"p6-inelig-gw").hexdigest(),
            total_records=3,
            successful_records=0,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="p6_bank.csv",
            file_hash=hashlib.sha256(b"p6-bank").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        gw_elig_inr = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-P6OOS-ELIG",
            order_id="ORD-P6OOS-ELIG",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_elig_batch,
            created_by=self.user,
        )
        gw_oos_inr_1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-P6OOS-INR-1",
            order_id="ORD-P6OOS-INR-1",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_ineligible_batch,
            created_by=self.user,
        )
        gw_oos_inr_2 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-P6OOS-INR-2",
            order_id="ORD-P6OOS-INR-2",
            amount=Decimal("50.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_ineligible_batch,
            created_by=self.user,
        )
        gw_oos_usd = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-P6OOS-USD",
            order_id="ORD-P6OOS-USD",
            amount=Decimal("50.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_ineligible_batch,
            created_by=self.user,
        )

        stl_inr = BankSettlement.objects.create(
            settlement_reference="STL-P6OOS-INR",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("250.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("250.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_elig_inr,
            item_amount=Decimal("100.00"),
            row_number=2,
        )
        BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_oos_inr_1,
            item_amount=Decimal("50.00"),
            row_number=3,
        )
        BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_oos_inr_2,
            item_amount=Decimal("50.00"),
            row_number=4,
        )
        item_oos_usd_raw = BankSettlementItem.objects.create(
            settlement=stl_inr,
            gateway_transaction=gw_oos_usd,
            item_amount=Decimal("50.00"),
            row_number=5,
        )

        captured_state: dict[str, object] = {"gross_query_counts": []}

        def inspect_gross_builder(**kwargs):
            captured_state["settlements_by_id"] = dict(kwargs["settlements_by_id"])
            captured_state["gateway_transactions_by_id"] = dict(
                kwargs["gateway_transactions_by_id"]
            )
            captured_state["item_caches"] = [
                dict(item._state.fields_cache) for item in kwargs["items"]
            ]
            with CaptureQueriesContext(connection) as gross_ctx:
                result = build_settlement_gross_result(**kwargs)
            captured_state["gross_query_counts"].append(len(gross_ctx))
            return result

        # Use chunk size 2 so the 3 out-of-snapshot gateway IDs also exercise chunking.
        with patch.object(recon_snapshot, "RECONCILIATION_ID_CHUNK_SIZE", 2):
            with patch(
                "apps.reconciliation.services.build_settlement_gross_result",
                side_effect=inspect_gross_builder,
            ):
                with CaptureQueriesContext(connection) as run_ctx:
                    run = trigger_reconciliation(user=self.user)

        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(run.snapshot_scope["gateway_transaction_ids"], [gw_elig_inr.id])
        self.assertIn(item_oos_usd_raw.id, run.snapshot_scope["bank_settlement_item_ids"])
        for oos_gw in (gw_oos_inr_1, gw_oos_inr_2, gw_oos_usd):
            self.assertNotIn(oos_gw.id, run.snapshot_scope["gateway_transaction_ids"])
            self.assertFalse(
                run.results.filter(
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id=oos_gw.order_id,
                ).exists()
            )

        # Every settlement item was loaded without preloaded FK caches and matched with 0 SQL queries.
        self.assertEqual(captured_state["gross_query_counts"], [0])
        self.assertEqual(len(captured_state["item_caches"]), 4)
        for fields_cache in captured_state["item_caches"]:
            self.assertEqual(fields_cache, {})

        captured_stl_by_id = captured_state["settlements_by_id"]
        captured_gw_by_id = captured_state["gateway_transactions_by_id"]
        self.assertEqual(
            set(captured_gw_by_id.keys()),
            {gw_elig_inr.id, gw_oos_inr_1.id, gw_oos_inr_2.id, gw_oos_usd.id},
        )

        # Tier 2 loaded settlement items without JOINs and missing gateway rows in bounded chunks.
        stl_item_selects = [
            q["sql"]
            for q in run_ctx
            if q["sql"].lstrip().startswith("SELECT")
            and 'FROM "bank_settlement_items"' in q["sql"]
            and '"bank_settlement_items"."item_amount"' in q["sql"]
        ]
        self.assertEqual(len(stl_item_selects), 2)  # 4 settlement items across chunk_size=2
        for sql in stl_item_selects:
            self.assertNotIn("JOIN", sql)

        gw_tier2_selects = [
            q["sql"]
            for q in run_ctx
            if q["sql"].lstrip().startswith("SELECT")
            and 'FROM "gateway_transactions"' in q["sql"]
            and '"gateway_transactions"."gateway_transaction_id"' in q["sql"]
        ]
        self.assertEqual(len(gw_tier2_selects), 3)  # 1 eligible chunk + 2 missing chunks (sizes 2, 1)
        for sql in gw_tier2_selects:
            self.assertIn('ORDER BY "gateway_transactions"."id" ASC', sql)

        gross_res = run.results.get(
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl_inr,
        )
        self.assertEqual(
            gross_res.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertIn(
            f"{gw_oos_usd.gateway_transaction_id} (USD)",
            " ".join(gross_res.mismatch_reasons),
        )

        # Fresh unloaded items + populated lookup dicts execute matching with 0 DB queries.
        fresh_items = list(
            BankSettlementItem.objects.filter(settlement=stl_inr).order_by("id")
        )
        for fresh_item in fresh_items:
            self.assertEqual(fresh_item._state.fields_cache, {})

        with self.assertNumQueries(0):
            direct_gross = build_settlement_gross_result(
                run=run,
                settlement=stl_inr,
                items=fresh_items,
                partial_bank_batch_ids=frozenset(),
                settlements_by_id=captured_stl_by_id,
                gateway_transactions_by_id=captured_gw_by_id,
            )
        self.assertEqual(
            direct_gross.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH,
        )
        self.assertIn(
            f"{gw_oos_usd.gateway_transaction_id} (USD)",
            " ".join(direct_gross.mismatch_reasons),
        )

        # Incomplete dictionary raises ReconciliationError immediately with 0 ORM fallback queries.
        incomplete_gw_by_id = {
            gw_id: gw_obj
            for gw_id, gw_obj in captured_gw_by_id.items()
            if gw_id != gw_oos_usd.id
        }
        with self.assertNumQueries(0):
            with self.assertRaises(ReconciliationError) as missing_err:
                build_settlement_gross_result(
                    run=run,
                    settlement=stl_inr,
                    items=fresh_items,
                    partial_bank_batch_ids=frozenset(),
                    settlements_by_id=captured_stl_by_id,
                    gateway_transactions_by_id=incomplete_gw_by_id,
                )
        self.assertIn(str(gw_oos_usd.id), str(missing_err.exception))
        self.assertIn(str(item_oos_usd_raw.id), str(missing_err.exception))
        self.assertIn(str(stl_inr.id), str(missing_err.exception))

    def test_tier2_handles_more_than_65535_snapshot_ids(self) -> None:
        """Tier 2 processes >65,535 BusinessTransaction IDs in bounded chunks without bind limits."""
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="t2_65k_bus.csv",
            file_hash=hashlib.sha256(b"t2-65k-bus").hexdigest(),
            total_records=65540,
            successful_records=65540,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        BusinessTransaction.objects.bulk_create(
            [
                BusinessTransaction(
                    business_transaction_id=f"BUS-T2K-{idx}",
                    order_id=f"ORD-T2K-{idx}",
                    amount=Decimal("10.00"),
                    currency="USD" if idx % 2 == 0 else "INR",
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    import_batch=bus_batch,
                    created_by=self.user,
                )
                for idx in range(65540)
            ],
            batch_size=5000,
        )

        with CaptureQueriesContext(connection) as ctx:
            run = trigger_reconciliation(user=self.user)

        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(run.total_records, 65540)
        self.assertEqual(run.mismatched_count, 65540)
        bus_selects = [
            q["sql"]
            for q in ctx
            if q["sql"].lstrip().startswith("SELECT")
            and 'FROM "business_transactions"' in q["sql"]
            and "ORDER BY" in q["sql"]
            and '"business_transactions"."order_id"' in q["sql"]
        ]
        # ceil(65540 / 5000) == 14 bounded Tier 2 chunked queries
        self.assertEqual(len(bus_selects), 14)

    def test_tier2_chunk_boundary_equivalence_and_historical_immutability(self) -> None:
        """Chunked Tier 2 ID fetches produce identical results to unchunked while preserving history."""
        from apps.reconciliation import snapshot as recon_snapshot

        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="equiv_bus.csv",
            file_hash=hashlib.sha256(b"equiv-bus").hexdigest(),
            total_records=6,
            successful_records=6,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="equiv_gw.csv",
            file_hash=hashlib.sha256(b"equiv-gw").hexdigest(),
            total_records=6,
            successful_records=6,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="equiv_bank.csv",
            file_hash=hashlib.sha256(b"equiv-bank").hexdigest(),
            total_records=6,
            successful_records=6,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        bus_objs = []
        gw_objs = []
        for idx in range(6):
            currency = "USD" if idx % 2 else "INR"
            bus_objs.append(
                BusinessTransaction(
                    business_transaction_id=f"BUS-EQ-{idx}",
                    order_id=f"ORD-EQ-{idx}",
                    amount=Decimal("100.00"),
                    currency=currency,
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    import_batch=bus_batch,
                    created_by=self.user,
                )
            )
            gw_objs.append(
                GatewayTransaction(
                    gateway_transaction_id=f"GW-EQ-{idx}",
                    order_id=f"ORD-EQ-{idx}",
                    amount=Decimal("100.00") if idx != 3 else Decimal("85.00"),
                    currency=currency,
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    import_batch=gw_batch,
                    created_by=self.user,
                )
            )
        BusinessTransaction.objects.bulk_create(bus_objs)
        created_gws = GatewayTransaction.objects.bulk_create(gw_objs)

        stl = BankSettlement.objects.create(
            settlement_reference="STL-EQ-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("300.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("300.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        for row_idx, gw_obj in enumerate(created_gws, start=2):
            BankSettlementItem.objects.create(
                settlement=stl,
                gateway_transaction=gw_obj,
                item_amount=Decimal("50.00"),
                row_number=row_idx,
            )

        with patch.object(recon_snapshot, "RECONCILIATION_ID_CHUNK_SIZE", 5):
            run_chunk5 = trigger_reconciliation(user=self.user, confirm_rerun=False)

        with patch.object(recon_snapshot, "RECONCILIATION_ID_CHUNK_SIZE", 5000):
            run_unchunked = trigger_reconciliation(user=self.user, confirm_rerun=True)

        self.assertEqual(run_chunk5.scope_hash, run_unchunked.scope_hash)
        self.assertEqual(run_chunk5.snapshot_scope, run_unchunked.snapshot_scope)
        self.assertEqual(run_chunk5.total_records, run_unchunked.total_records)
        self.assertEqual(run_chunk5.matched_count, run_unchunked.matched_count)
        self.assertEqual(run_chunk5.mismatched_count, run_unchunked.mismatched_count)

        def _normalized_rows(run_obj: ReconciliationRun):
            return list(
                run_obj.results.order_by("id").values_list(
                    "record_type",
                    "order_id",
                    "payment_match_status",
                    "settlement_match_status",
                    "review_status",
                    "amount_difference",
                    "mismatch_reasons",
                )
            )

        self.assertEqual(_normalized_rows(run_chunk5), _normalized_rows(run_unchunked))


def _create_phase6_users():
    """Create standard ADMIN and FINANCE test users alongside tokens."""
    admin_user = User.objects.create_user(
        username="phase6_admin",
        email="phase6_admin@example.com",
        password="StrongPassword#2026",
        role=User.Role.ADMIN,
    )
    finance_user = User.objects.create_user(
        username="phase6_finance",
        email="phase6_finance@example.com",
        password="StrongPassword#2026",
        role=User.Role.FINANCE,
    )
    admin_token = Token.objects.create(user=admin_user)
    finance_token = Token.objects.create(user=finance_user)
    return admin_user, finance_user, admin_token, finance_token


class Step3CarriedForwardTests(TransactionTestCase):
    """Cover the four Step 3 carried-forward verification items."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="step3_carry_user",
            email="step3_carry@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.dt = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)

    def test_advisory_unlock_returning_false_closes_connection_and_releases_lock(self) -> None:
        """When pg_advisory_unlock returns False, connection closes so PostgreSQL drops the lock."""
        original_cursor = connection.cursor

        class _FalseUnlockCursor:
            def __init__(self, inner_ctx):
                self._inner_ctx = inner_ctx
                self._intercepted_unlock = False

            def __enter__(self):
                self._inner = self._inner_ctx.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner_ctx.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=None):
                if "pg_advisory_unlock" in sql:
                    self._intercepted_unlock = True
                    return None
                self._intercepted_unlock = False
                return self._inner.execute(sql, params)

            def fetchone(self):
                if self._intercepted_unlock:
                    return (False,)
                return self._inner.fetchone()

        with patch.object(
            connection,
            "cursor",
            side_effect=lambda *a, **kw: _FalseUnlockCursor(original_cursor(*a, **kw)),
        ):
            with reconciliation_advisory_lock(timeout_ms=500):
                closed_pid = _get_backend_pid(connection)
                self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 1)

        self.assertIsNone(connection.connection)
        connection.ensure_connection()
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pid=closed_pid), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

    def test_direct_settlement_gross_aggregate_overflow_raises_and_persists_nothing(self) -> None:
        """Direct Settlement Gross aggregate overflow raises AggregatePrecisionExceededError safely."""
        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(b"direct-gross-overflow").hexdigest(),
            snapshot_scope={},
            triggered_by=self.user,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="overflow_bank.csv",
            file_hash=hashlib.sha256(b"overflow-bank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        stl = BankSettlement.objects.create(
            settlement_reference="STL-OVERFLOW-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-OVF-1",
            order_id="ORD-OVF-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.user,
        )
        overflow_items = [
            BankSettlementItem(
                settlement=stl,
                gateway_transaction=gw,
                item_amount=Decimal("9999999999999999.00"),
                row_number=1,
            ),
            BankSettlementItem(
                settlement=stl,
                gateway_transaction=gw,
                item_amount=Decimal("1.00"),
                row_number=2,
            ),
        ]

        with self.assertRaises(AggregatePrecisionExceededError):
            build_settlement_gross_result(
                run=run,
                settlement=stl,
                items=overflow_items,
                partial_bank_batch_ids=frozenset(),
            )
        self.assertEqual(ReconciliationResult.objects.count(), 0)

    def test_no_eligible_bank_batches_stage1_matched_and_stage2_not_checked(self) -> None:
        """Zero eligible bank batches keeps matched Stage 1 results NOT_CHECKED / NOT_REQUIRED."""
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_nobank.csv",
            file_hash=hashlib.sha256(b"bus-nobank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_nobank.csv",
            file_hash=hashlib.sha256(b"gw-nobank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        # Ineligible FAILED bank batch must be ignored by snapshot
        ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="bank_failed.csv",
            file_hash=hashlib.sha256(b"bank-failed").hexdigest(),
            import_status=ImportBatch.ImportStatus.FAILED,
            total_records=1,
            successful_records=0,
            failed_records=1,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-NB-1",
            order_id="ORD-NB-1",
            amount=Decimal("500.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.user,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-NB-1",
            order_id="ORD-NB-1",
            amount=Decimal("500.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.user,
        )

        run = trigger_reconciliation(user=self.user)
        self.assertEqual(run.run_status, ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(run.bank_batch_count, 0)
        self.assertEqual(run.total_records, 1)
        self.assertEqual(run.matched_count, 1)
        self.assertEqual(run.mismatched_count, 0)

        res = run.results.get(order_id="ORD-NB-1")
        self.assertEqual(res.payment_match_status, ReconciliationResult.PaymentMatchStatus.MATCHED)
        self.assertEqual(
            res.settlement_match_status,
            ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
        )
        self.assertEqual(res.review_status, ReconciliationResult.ReviewStatus.NOT_REQUIRED)
        self.assertEqual(res.stage1_amount_difference, Decimal("0.00"))
        self.assertEqual(res.amount_difference, Decimal("0.00"))

    def test_query_counts_do_not_grow_with_settlement_item_count(self) -> None:
        """Results list and detail API queries remain constant regardless of settlement item count."""
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_qc.csv",
            file_hash=hashlib.sha256(b"bus-qc").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_qc.csv",
            file_hash=hashlib.sha256(b"gw-qc").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="bank_qc.csv",
            file_hash=hashlib.sha256(b"bank-qc").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=10,
            successful_records=10,
            failed_records=0,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-QC-1",
            order_id="ORD-QC-1",
            amount=Decimal("1000.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.user,
        )
        gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-QC-1",
            order_id="ORD-QC-1",
            amount=Decimal("1000.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.user,
        )
        stl = BankSettlement.objects.create(
            settlement_reference="STL-QC-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("1000.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("1000.00"),
            import_batch=bank_batch,
            created_by=self.user,
        )
        BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=gw,
            item_amount=Decimal("1000.00"),
            row_number=2,
        )
        with CaptureQueriesContext(connection) as tier2_1_queries:
            run1 = trigger_reconciliation(user=self.user)
        ord_res_1 = run1.results.get(record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION)
        gross_res_1 = run1.results.get(record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS)

        token = Token.objects.create(user=self.user)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        with CaptureQueriesContext(connection) as list_1_queries:
            res_list = client.get(reverse("reconciliation-result-list"), {"reconciliation_run": run1.id})
        self.assertEqual(res_list.status_code, status.HTTP_200_OK)

        with CaptureQueriesContext(connection) as ord_detail_1_queries:
            res_ord_detail_1 = client.get(reverse("reconciliation-result-detail", args=[ord_res_1.id]))
        self.assertEqual(res_ord_detail_1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res_ord_detail_1.data["settlement_items"]), 1)

        with CaptureQueriesContext(connection) as gross_detail_1_queries:
            res_gross_detail_1 = client.get(reverse("reconciliation-result-detail", args=[gross_res_1.id]))
        self.assertEqual(res_gross_detail_1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res_gross_detail_1.data["settlement_items"]), 1)

        # Add 7 more BankSettlements linking gw (unique per settlement+gateway) plus 3 extra
        # gateway transactions on stl2 so ORDER_TRANSACTION has 8 items and SETTLEMENT_GROSS has 4.
        extra_settlements = []
        for idx in range(2, 9):
            extra_stl = BankSettlement.objects.create(
                settlement_reference=f"STL-QC-{idx}",
                settlement_date=date(2026, 11, 28),
                currency="INR",
                gross_amount=Decimal("400.00") if idx == 2 else Decimal("100.00"),
                fee_amount=Decimal("0.00"),
                refund_amount=Decimal("0.00"),
                adjustment_amount=Decimal("0.00"),
                net_amount=Decimal("400.00") if idx == 2 else Decimal("100.00"),
                import_batch=bank_batch,
                created_by=self.user,
            )
            BankSettlementItem.objects.create(
                settlement=extra_stl,
                gateway_transaction=gw,
                item_amount=Decimal("100.00"),
                row_number=2,
            )
            extra_settlements.append(extra_stl)

        stl2 = extra_settlements[0]
        for extra_idx in range(1, 4):
            extra_gw = GatewayTransaction.objects.create(
                gateway_transaction_id=f"GW-QC-EXTRA-{extra_idx}",
                order_id=f"ORD-QC-EXTRA-{extra_idx}",
                amount=Decimal("100.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=self.dt,
                import_batch=gw_batch,
                created_by=self.user,
            )
            BankSettlementItem.objects.create(
                settlement=stl2,
                gateway_transaction=extra_gw,
                item_amount=Decimal("100.00"),
                row_number=extra_idx + 2,
            )

        with CaptureQueriesContext(connection) as tier2_2_queries:
            run2 = trigger_reconciliation(user=self.user)
        ord_res_2 = run2.results.get(
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-QC-1",
        )
        gross_res_2 = run2.results.get(
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=stl2,
        )

        with self.assertNumQueries(len(list_1_queries)):
            res_list_2 = client.get(reverse("reconciliation-result-list"), {"reconciliation_run": run2.id})
        self.assertEqual(res_list_2.status_code, status.HTTP_200_OK)

        with self.assertNumQueries(len(ord_detail_1_queries)):
            res_ord_detail_2 = client.get(reverse("reconciliation-result-detail", args=[ord_res_2.id]))
        self.assertEqual(res_ord_detail_2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res_ord_detail_2.data["settlement_items"]), 8)

        with self.assertNumQueries(len(gross_detail_1_queries)):
            res_gross_detail_2 = client.get(reverse("reconciliation-result-detail", args=[gross_res_2.id]))
        self.assertEqual(res_gross_detail_2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res_gross_detail_2.data["settlement_items"]), 4)

        self.assertEqual(len(tier2_1_queries), len(tier2_2_queries))
        for tier2_ctx in (tier2_1_queries, tier2_2_queries):
            stl_item_sqls = [
                q["sql"]
                for q in tier2_ctx
                if q["sql"].lstrip().startswith("SELECT")
                and 'FROM "bank_settlement_items"' in q["sql"]
                and '"bank_settlement_items"."item_amount"' in q["sql"]
            ]
            self.assertEqual(len(stl_item_sqls), 1)
            self.assertNotIn("JOIN", stl_item_sqls[0])
        self.assertLessEqual(len(list_1_queries), 3)
        self.assertLessEqual(len(ord_detail_1_queries), 3)
        self.assertLessEqual(len(gross_detail_1_queries), 3)


class ReconciliationAPITests(APITransactionTestCase):
    """Comprehensive API tests for permissions, validation, execution, detail views, and pagination."""

    def setUp(self) -> None:
        self.admin, self.finance, self.admin_token, self.finance_token = _create_phase6_users()
        self.dt = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        self.runs_url = reverse("reconciliation-run-list-create")
        self.results_url = reverse("reconciliation-result-list")

    def _seed_standard_scope(self):
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="api_bus.csv",
            file_hash=hashlib.sha256(b"api-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=2,
            failed_records=0,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="api_gw.csv",
            file_hash=hashlib.sha256(b"api-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=2,
            failed_records=0,
        )
        bank_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="api_bank.csv",
            file_hash=hashlib.sha256(b"api-bank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=2,
            failed_records=0,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-API-1",
            order_id="ORD-API-1",
            amount=Decimal("250.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        gw1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-API-1",
            order_id="ORD-API-1",
            amount=Decimal("250.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        # Missing in gateway order to test nullable gateway_transaction
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-API-2",
            order_id="ORD-API-2",
            amount=Decimal("99.50"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        # Missing in business order to test nullable business_transaction
        gw3 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-API-3",
            order_id="ORD-API-3",
            amount=Decimal("400.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        stl = BankSettlement.objects.create(
            settlement_reference="STL-API-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("650.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("650.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=gw1,
            item_amount=Decimal("250.00"),
            row_number=2,
        )
        BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=gw3,
            item_amount=Decimal("400.00"),
            row_number=3,
        )
        return bank_batch, gw1, stl

    def test_authentication_and_role_permissions_across_all_endpoints(self) -> None:
        """Unauthenticated gets 401; unauthorized/inactive role gets 403; FINANCE & ADMIN allowed as designed."""
        anon_client = APIClient()
        for method, url in (
            ("get", self.runs_url),
            ("post", self.runs_url),
            ("get", reverse("reconciliation-run-detail", args=[1])),
            ("post", reverse("reconciliation-run-mark-failed", args=[1])),
            ("get", self.results_url),
            ("get", reverse("reconciliation-result-detail", args=[1])),
        ):
            res = getattr(anon_client, method)(url, format="json")
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        # Inactive user or non-ADMIN/non-FINANCE role receives 403
        bad_role_user = User.objects.create_user(
            username="phase6_auditor",
            email="phase6_auditor@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        bad_client = APIClient()
        bad_client.force_authenticate(user=bad_role_user)
        self.assertEqual(bad_client.get(self.runs_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(bad_client.post(self.runs_url, {}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(bad_client.get(self.results_url).status_code, status.HTTP_403_FORBIDDEN)

        # Empty scope returns 400 for FINANCE
        fin_client = APIClient()
        fin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")
        empty_res = fin_client.post(self.runs_url, {}, format="json")
        self.assertEqual(empty_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(empty_res.data.get("detail").code, "empty_reconciliation_scope")

        # Seed data -> FINANCE can trigger, view runs, view results, but NOT mark-failed
        self._seed_standard_scope()
        create_res = fin_client.post(self.runs_url, {}, format="json")
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        run_id = create_res.data["id"]

        self.assertEqual(fin_client.get(self.runs_url).status_code, status.HTTP_200_OK)
        self.assertEqual(fin_client.get(reverse("reconciliation-run-detail", args=[run_id])).status_code, status.HTTP_200_OK)
        self.assertEqual(fin_client.get(self.results_url).status_code, status.HTTP_200_OK)
        self.assertEqual(
            fin_client.post(reverse("reconciliation-run-mark-failed", args=[run_id]), {}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # ADMIN can trigger rerun & inspect all endpoints
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        dup_res = admin_client.post(self.runs_url, {"confirm_rerun": False}, format="json")
        self.assertEqual(dup_res.status_code, status.HTTP_409_CONFLICT)

        rerun_res = admin_client.post(self.runs_url, {"confirm_rerun": True}, format="json")
        self.assertEqual(rerun_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(rerun_res.data["is_rerun"])

        self.assertEqual(admin_client.get(self.runs_url).status_code, status.HTTP_200_OK)
        self.assertEqual(admin_client.get(reverse("reconciliation-run-detail", args=[rerun_res.data["id"]])).status_code, status.HTTP_200_OK)
        self.assertEqual(admin_client.get(self.results_url).status_code, status.HTTP_200_OK)
        first_result_id = admin_client.get(self.results_url).data["results"][0]["id"]
        self.assertEqual(
            admin_client.get(reverse("reconciliation-result-detail", args=[first_result_id])).status_code,
            status.HTTP_200_OK,
        )

    def test_invalid_json_invalid_booleans_and_unknown_request_keys_rejected(self) -> None:
        """Malformed JSON, non-boolean confirm_rerun, and unexpected request keys return 400."""
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")

        # Malformed JSON and NaN JSON constant
        bad_json = admin_client.post(
            self.runs_url,
            data="{bad json",
            content_type="application/json",
        )
        self.assertEqual(bad_json.status_code, status.HTTP_400_BAD_REQUEST)

        nan_json = admin_client.post(
            self.runs_url,
            data='{"confirm_rerun": NaN}',
            content_type="application/json",
        )
        self.assertEqual(nan_json.status_code, status.HTTP_400_BAD_REQUEST)

        # Invalid boolean values
        for bad_bool in ("invalid", "yes", 1, 0, None):
            res = admin_client.post(self.runs_url, {"confirm_rerun": bad_bool}, format="json")
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Unknown request fields on trigger and mark-failed
        extra_trigger = admin_client.post(
            self.runs_url,
            {"confirm_rerun": False, "unexpected_key": "x"},
            format="json",
        )
        self.assertEqual(extra_trigger.status_code, status.HTTP_400_BAD_REQUEST)

        extra_recover = admin_client.post(
            reverse("reconciliation-run-mark-failed", args=[999]),
            {"reason": "cleanup", "run_status": "FAILED"},
            format="json",
        )
        self.assertEqual(extra_recover.status_code, status.HTTP_400_BAD_REQUEST)

        non_str_reason = admin_client.post(
            reverse("reconciliation-run-mark-failed", args=[999]),
            {"reason": 123},
            format="json",
        )
        self.assertEqual(non_str_reason.status_code, status.HTTP_400_BAD_REQUEST)

        # Non-dict JSON list payload
        list_payload = admin_client.post(self.runs_url, data="[]", content_type="application/json")
        self.assertEqual(list_payload.status_code, status.HTTP_400_BAD_REQUEST)

    def test_detail_endpoints_nullable_fields_snapshot_scoping_and_decimal_strings(self) -> None:
        """Detail endpoints return exact decimal strings, safe nulls, and snapshot-only items."""
        bank_batch, gw1, stl = self._seed_standard_scope()
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")

        trigger_res = admin_client.post(self.runs_url, {}, format="json")
        self.assertEqual(trigger_res.status_code, status.HTTP_201_CREATED)
        run_id = trigger_res.data["id"]

        # Create post-snapshot items AFTER run completed (one on new settlement for gw1,
        # and one on stl for a new gateway txn) to verify both result types exclude post-snapshot items.
        stl_post = BankSettlement.objects.create(
            settlement_reference="STL-API-POST",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("77.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("77.00"),
            import_batch=bank_batch,
            created_by=self.finance,
        )
        post_snapshot_item_for_gw1 = BankSettlementItem.objects.create(
            settlement=stl_post,
            gateway_transaction=gw1,
            item_amount=Decimal("77.00"),
            row_number=2,
        )
        gw_post = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-API-POST",
            order_id="ORD-API-POST",
            amount=Decimal("55.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            created_by=self.finance,
        )
        post_snapshot_item_for_stl = BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=gw_post,
            item_amount=Decimal("55.00"),
            row_number=99,
        )

        # Run detail includes 7-list snapshot_scope
        run_detail = admin_client.get(reverse("reconciliation-run-detail", args=[run_id]))
        self.assertEqual(run_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(
            set(run_detail.data["snapshot_scope"].keys()),
            {
                "business_batch_ids",
                "gateway_batch_ids",
                "bank_batch_ids",
                "business_transaction_ids",
                "gateway_transaction_ids",
                "bank_settlement_ids",
                "bank_settlement_item_ids",
            },
        )
        self.assertNotIn(
            post_snapshot_item_for_gw1.id,
            run_detail.data["snapshot_scope"]["bank_settlement_item_ids"],
        )
        self.assertNotIn(
            post_snapshot_item_for_stl.id,
            run_detail.data["snapshot_scope"]["bank_settlement_item_ids"],
        )

        # 1. Matched ORDER_TRANSACTION (ORD-API-1)
        res_ord1 = ReconciliationResult.objects.get(reconciliation_run_id=run_id, order_id="ORD-API-1")
        d1 = admin_client.get(reverse("reconciliation-result-detail", args=[res_ord1.id]))
        self.assertEqual(d1.status_code, status.HTTP_200_OK)
        self.assertIsNone(d1.data["bank_settlement"])
        self.assertIsNotNone(d1.data["business_transaction"])
        self.assertIsNotNone(d1.data["gateway_transaction"])
        self.assertEqual(d1.data["business_amount"], "250.00")
        self.assertEqual(d1.data["amount_difference"], "0.00")
        self.assertIsInstance(d1.data["business_amount"], str)
        self.assertIsInstance(d1.data["amount_difference"], str)
        # Only snapshot item returned; post-snapshot item excluded!
        self.assertEqual(len(d1.data["settlement_items"]), 1)
        item_payload = d1.data["settlement_items"][0]
        self.assertEqual(
            set(item_payload.keys()),
            {
                "id",
                "settlement_id",
                "settlement_reference",
                "settlement_currency",
                "gateway_transaction_id",
                "gateway_currency",
                "item_amount",
                "row_number",
            },
        )
        self.assertEqual(item_payload["settlement_reference"], "STL-API-1")
        self.assertEqual(item_payload["settlement_currency"], "INR")
        self.assertEqual(item_payload["gateway_currency"], "INR")
        self.assertEqual(item_payload["item_amount"], "250.00")
        self.assertIsInstance(item_payload["item_amount"], str)

        # 2. MISSING_IN_GATEWAY ORDER_TRANSACTION (ORD-API-2) -> null gateway_transaction & [] settlement_items
        res_ord2 = ReconciliationResult.objects.get(reconciliation_run_id=run_id, order_id="ORD-API-2")
        d2 = admin_client.get(reverse("reconciliation-result-detail", args=[res_ord2.id]))
        self.assertEqual(d2.status_code, status.HTTP_200_OK)
        self.assertIsNone(d2.data["gateway_transaction"])
        self.assertIsNone(d2.data["gateway_amount"])
        self.assertIsNone(d2.data["gateway_currency"])
        self.assertIsNone(d2.data["settlement_item_amount"])
        self.assertIsNone(d2.data["settlement_currency"])
        self.assertEqual(d2.data["business_amount"], "99.50")
        self.assertEqual(d2.data["settlement_items"], [])

        # 3. SETTLEMENT_GROSS (STL-API-1) -> null business/gateway, 2 snapshot items (excluding post_snapshot_item)
        res_gross = ReconciliationResult.objects.get(
            reconciliation_run_id=run_id,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
        )
        d3 = admin_client.get(reverse("reconciliation-result-detail", args=[res_gross.id]))
        self.assertEqual(d3.status_code, status.HTTP_200_OK)
        self.assertIsNone(d3.data["order_id"])
        self.assertIsNone(d3.data["business_transaction"])
        self.assertIsNone(d3.data["gateway_transaction"])
        self.assertIsNotNone(d3.data["bank_settlement"])
        self.assertEqual(d3.data["bank_settlement"]["gross_amount"], "650.00")
        self.assertEqual(len(d3.data["settlement_items"]), 2)
        returned_item_ids = {item["id"] for item in d3.data["settlement_items"]}
        self.assertNotIn(post_snapshot_item_for_stl.id, returned_item_ids)
        self.assertNotIn(post_snapshot_item_for_gw1.id, returned_item_ids)
        currencies = {item["gateway_currency"] for item in d3.data["settlement_items"]}
        self.assertEqual(currencies, {"INR", "USD"})

        # Missing PK returns 404
        self.assertEqual(
            admin_client.get(reverse("reconciliation-run-detail", args=[999999])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            admin_client.get(reverse("reconciliation-result-detail", args=[999999])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_results_endpoint_pagination_page_size_50(self) -> None:
        """Results endpoint uses PageNumberPagination with PAGE_SIZE=50."""
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="pg_bus.csv",
            file_hash=hashlib.sha256(b"pg-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=55,
            successful_records=55,
            failed_records=0,
        )
        BusinessTransaction.objects.bulk_create(
            [
                BusinessTransaction(
                    business_transaction_id=f"BUS-PG-{idx}",
                    order_id=f"ORD-PG-{idx}",
                    amount=Decimal("10.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.dt,
                    import_batch=bus_batch,
                    created_by=self.finance,
                )
                for idx in range(55)
            ]
        )

        fin_client = APIClient()
        fin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")
        self.assertEqual(fin_client.post(self.runs_url, {}, format="json").status_code, status.HTTP_201_CREATED)

        page1 = fin_client.get(self.results_url)
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(page1.data["count"], 55)
        self.assertEqual(len(page1.data["results"]), 50)
        self.assertIsNotNone(page1.data["next"])
        self.assertIsNone(page1.data["previous"])

        page2 = fin_client.get(self.results_url, {"page": 2})
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data["results"]), 5)
        self.assertIsNone(page2.data["next"])
        self.assertIsNotNone(page2.data["previous"])

    def test_partial_business_and_gateway_warnings_preserve_api_and_bank_filters(self) -> None:
        """API returns non-bank partial warnings in partial_import_warnings without flipping Bank flags/filters."""
        fin_client = APIClient()
        fin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")

        bus_partial = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="api_part_bus.csv",
            file_hash=hashlib.sha256(b"api-part-bus").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        gw_partial = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="api_part_gw.csv",
            file_hash=hashlib.sha256(b"api-part-gw").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-APIP-OK",
            order_id="ORD-APIP-OK",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_partial,
            created_by=self.finance,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-APIP-OK",
            order_id="ORD-APIP-OK",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_partial,
            created_by=self.finance,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-APIP-MG",
            order_id="ORD-APIP-MG",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_partial,
            created_by=self.finance,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-APIP-MB",
            order_id="ORD-APIP-MB",
            amount=Decimal("300.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_partial,
            created_by=self.finance,
        )

        create_res = fin_client.post(self.runs_url, {}, format="json")
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        run_id = create_res.data["id"]
        self.assertFalse(create_res.data["has_partial_bank_import"])
        self.assertEqual(len(create_res.data["partial_import_warnings"]), 2)
        self.assertIn("Business import batch", create_res.data["partial_import_warnings"][0])
        self.assertIn("Gateway import batch", create_res.data["partial_import_warnings"][1])

        list_res = fin_client.get(self.runs_url)
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        listed_run = next(item for item in list_res.data["results"] if item["id"] == run_id)
        self.assertFalse(listed_run["has_partial_bank_import"])
        self.assertEqual(listed_run["partial_import_warnings"], create_res.data["partial_import_warnings"])

        detail_res = fin_client.get(reverse("reconciliation-run-detail", args=[run_id]))
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data["partial_import_warnings"], create_res.data["partial_import_warnings"])
        self.assertFalse(detail_res.data["has_partial_bank_import"])

        # Bank-only query filter remains unaffected when only Business and Gateway are partial
        bank_warn_res = fin_client.get(
            self.results_url,
            {"reconciliation_run": run_id, "has_partial_bank_import_warning": "true"},
        )
        self.assertEqual(bank_warn_res.status_code, status.HTTP_200_OK)
        self.assertEqual(bank_warn_res.data["count"], 0)


class ReconciliationFilterTests(APITransactionTestCase):
    """Verify every run and result filter individually, combined with AND, and invalid rejections."""

    def setUp(self) -> None:
        self.admin, self.finance, self.admin_token, self.finance_token = _create_phase6_users()
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")
        self.dt = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        self.runs_url = reverse("reconciliation-run-list-create")
        self.results_url = reverse("reconciliation-result-list")

        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="flt_bus.csv",
            file_hash=hashlib.sha256(b"flt-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=3,
            successful_records=3,
            failed_records=0,
        )
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="flt_gw.csv",
            file_hash=hashlib.sha256(b"flt-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=3,
            successful_records=3,
            failed_records=0,
        )
        # Partial bank batch so partial warning flag filters can be tested cleanly
        bank_partial = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="flt_bank.csv",
            file_hash=hashlib.sha256(b"flt-bank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=3,
            successful_records=2,
            failed_records=1,
        )

        # Order 1: INR/INR/INR matched
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-F-1",
            order_id="ORD-FLT-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        gw1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F-1",
            order_id="ORD-FLT-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        # Order 2: USD/USD/NULL (missing from settlement)
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-F-2",
            order_id="ORD-FLT-2",
            amount=Decimal("200.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )
        GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F-2",
            order_id="ORD-FLT-2",
            amount=Decimal("200.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        # Order 3: NULL business / INR gateway / INR settlement
        gw3 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-F-3",
            order_id="ORD-FLT-3",
            amount=Decimal("300.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=gw_batch,
            created_by=self.finance,
        )
        # Order 4: USD business / NULL gateway / NULL settlement
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-F-4",
            order_id="ORD-FLT-4",
            amount=Decimal("400.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )

        stl = BankSettlement.objects.create(
            settlement_reference="STL-FLT-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("400.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("400.00"),
            import_batch=bank_partial,
            created_by=self.finance,
        )
        BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=gw1,
            item_amount=Decimal("100.00"),
            row_number=2,
        )
        BankSettlementItem.objects.create(
            settlement=stl,
            gateway_transaction=gw3,
            item_amount=Decimal("300.00"),
            row_number=3,
        )

        self.run1 = trigger_reconciliation(user=self.finance, confirm_rerun=False)
        self.run2 = trigger_reconciliation(user=self.finance, confirm_rerun=True)
        self.failed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"failed-filter-run").hexdigest(),
            snapshot_scope={},
            error_message="Historical failure",
            triggered_by=self.finance,
            completed_at=dj_timezone.now(),
        )

    def test_runs_filters_and_invalid_rejections(self) -> None:
        """Runs endpoint supports run_status & is_rerun only, rejecting currency and invalid filters."""
        completed = self.client.get(self.runs_url, {"run_status": "COMPLETED"})
        self.assertEqual(completed.status_code, status.HTTP_200_OK)
        self.assertEqual(completed.data["count"], 2)

        failed = self.client.get(self.runs_url, {"run_status": "FAILED"})
        self.assertEqual(failed.status_code, status.HTTP_200_OK)
        self.assertEqual(failed.data["count"], 1)
        self.assertEqual(failed.data["results"][0]["id"], self.failed_run.id)

        rerun_true = self.client.get(self.runs_url, {"run_status": "COMPLETED", "is_rerun": "true"})
        self.assertEqual(rerun_true.status_code, status.HTTP_200_OK)
        self.assertEqual(rerun_true.data["count"], 1)
        self.assertEqual(rerun_true.data["results"][0]["id"], self.run2.id)

        # Reject invalid run_status, invalid boolean, and currency filters on /runs/
        self.assertEqual(self.client.get(self.runs_url, {"run_status": "INVALID"}).status_code, 400)
        self.assertEqual(self.client.get(self.runs_url, {"is_rerun": "maybe"}).status_code, 400)
        self.assertEqual(self.client.get(self.runs_url, {"currency": "INR"}).status_code, 400)
        self.assertEqual(self.client.get(self.runs_url, {"business_currency": "INR"}).status_code, 400)

    def test_results_currency_and_domain_filters_and_combinations(self) -> None:
        """Results endpoint handles INR/USD/NULL currencies, all domain filters, AND combos, and 400 errors."""
        # Currency filters (INR, USD, NULL) scoped to run1
        inr_bus = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "business_currency": "INR"},
        )
        self.assertEqual(inr_bus.status_code, 200)
        self.assertEqual([r["order_id"] for r in inr_bus.data["results"]], ["ORD-FLT-1"])

        usd_bus = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "business_currency": "USD"},
        )
        self.assertEqual(usd_bus.status_code, 200)
        self.assertEqual({r["order_id"] for r in usd_bus.data["results"]}, {"ORD-FLT-2", "ORD-FLT-4"})

        null_bus = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "business_currency": "NULL"},
        )
        self.assertEqual(null_bus.status_code, 200)
        # ORD-FLT-3 (MISSING_IN_BUSINESS) + SETTLEMENT_GROSS
        self.assertEqual(null_bus.data["count"], 2)

        null_gw = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "gateway_currency": "null"},
        )
        self.assertEqual(null_gw.status_code, 200)
        # ORD-FLT-4 (MISSING_IN_GATEWAY) + SETTLEMENT_GROSS
        self.assertEqual(null_gw.data["count"], 2)

        null_stl = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "settlement_currency": "NULL"},
        )
        self.assertEqual(null_stl.status_code, 200)
        self.assertEqual({r["order_id"] for r in null_stl.data["results"]}, {"ORD-FLT-2", "ORD-FLT-4"})

        inr_stl = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "settlement_currency": "INR"},
        )
        self.assertEqual(inr_stl.status_code, 200)
        self.assertEqual(inr_stl.data["count"], 3)  # ORD-FLT-1, ORD-FLT-3, SETTLEMENT_GROSS

        # Other approved domain filters individually
        gross_only = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "record_type": "SETTLEMENT_GROSS"},
        )
        self.assertEqual(gross_only.status_code, 200)
        self.assertEqual(gross_only.data["count"], 1)

        missing_bus = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "payment_match_status": "MISSING_IN_BUSINESS"},
        )
        self.assertEqual(missing_bus.status_code, 200)
        self.assertEqual([r["order_id"] for r in missing_bus.data["results"]], ["ORD-FLT-3"])

        missing_stl = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "settlement_match_status": "MISSING_FROM_SETTLEMENT"},
        )
        self.assertEqual(missing_stl.status_code, 200)
        self.assertEqual([r["order_id"] for r in missing_stl.data["results"]], ["ORD-FLT-2"])

        open_only = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "review_status": "OPEN"},
        )
        self.assertEqual(open_only.status_code, 200)
        self.assertEqual(open_only.data["count"], 3)

        by_order = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "order_id": "ORD-FLT-1"},
        )
        self.assertEqual(by_order.status_code, 200)
        self.assertEqual(by_order.data["count"], 1)

        partial_true = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "has_partial_bank_import_warning": "true"},
        )
        self.assertEqual(partial_true.status_code, 200)
        # ORD-FLT-2 (MISSING_FROM_SETTLEMENT with partial bank batch) + SETTLEMENT_GROSS (on partial batch)
        self.assertEqual(partial_true.data["count"], 2)

        partial_false = self.client.get(
            self.results_url,
            {"reconciliation_run": self.run1.id, "has_partial_bank_import_warning": "false"},
        )
        self.assertEqual(partial_false.status_code, 200)
        self.assertEqual(partial_false.data["count"], 3)

        # Multi-filter AND combination narrowing to exact 1 record
        combo = self.client.get(
            self.results_url,
            {
                "reconciliation_run": self.run1.id,
                "record_type": "ORDER_TRANSACTION",
                "payment_match_status": "MATCHED",
                "settlement_match_status": "MISSING_FROM_SETTLEMENT",
                "review_status": "OPEN",
                "business_currency": "USD",
                "gateway_currency": "USD",
                "settlement_currency": "NULL",
                "has_partial_bank_import_warning": "true",
            },
        )
        self.assertEqual(combo.status_code, 200)
        self.assertEqual([r["order_id"] for r in combo.data["results"]], ["ORD-FLT-2"])

        # Reject invalid EUR, legacy ?currency=, invalid status values, invalid booleans, invalid ID
        invalid_queries = (
            {"business_currency": "EUR"},
            {"gateway_currency": "EUR"},
            {"settlement_currency": "EUR"},
            {"currency": "INR"},
            {"record_type": "BOGUS"},
            {"payment_match_status": "BOGUS"},
            {"settlement_match_status": "BOGUS"},
            {"review_status": "BOGUS"},
            {"has_partial_bank_import_warning": "not_bool"},
            {"reconciliation_run": "abc"},
            {"reconciliation_run": "0"},
            {"order_id": "   "},
        )
        for params in invalid_queries:
            bad = self.client.get(self.results_url, params)
            self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST, msg=f"Expected 400 for {params}")


class ReconciliationStaleRecoveryTests(APITransactionTestCase):
    """Concurrency-safe Admin stale-run recovery tests covering 55P03, audit logs, and retries."""

    def setUp(self) -> None:
        self.admin, self.finance, self.admin_token, self.finance_token = _create_phase6_users()
        self.admin_client = APIClient()
        self.admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        self.finance_client = APIClient()
        self.finance_client.credentials(HTTP_AUTHORIZATION=f"Token {self.finance_token.key}")
        self.dt = datetime(2026, 11, 28, 14, 0, tzinfo=timezone.utc)

    def _create_run(self, *, run_status: str, age_minutes: int = 10) -> ReconciliationRun:
        run = ReconciliationRun.objects.create(
            run_status=run_status,
            scope_hash=hashlib.sha256(f"rec-{run_status}-{age_minutes}".encode()).hexdigest(),
            snapshot_scope={},
            triggered_by=self.finance,
            completed_at=dj_timezone.now() if run_status != ReconciliationRun.RunStatus.RUNNING else None,
        )
        ReconciliationRun.objects.filter(pk=run.id).update(
            started_at=dj_timezone.now() - timedelta(minutes=age_minutes)
        )
        run.refresh_from_db()
        return run

    def test_fresh_running_failed_completed_and_existing_results_guards(self) -> None:
        """Reject fresh RUNNING (<5 min), non-RUNNING, and runs with existing ReconciliationResult rows."""
        fresh_run = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=1)
        fresh_res = self.admin_client.post(
            reverse("reconciliation-run-mark-failed", args=[fresh_run.id]),
            {"reason": "Too early"},
            format="json",
        )
        self.assertEqual(fresh_res.status_code, status.HTTP_400_BAD_REQUEST)
        fresh_run.refresh_from_db()
        self.assertEqual(fresh_run.run_status, ReconciliationRun.RunStatus.RUNNING)

        # Add a result row to stale RUNNING run -> must reject with 409
        ReconciliationRun.objects.filter(pk=fresh_run.id).update(
            started_at=dj_timezone.now() - timedelta(minutes=10)
        )
        ReconciliationResult.objects.create(
            reconciliation_run=fresh_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-RES-EXIST",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        has_results_res = self.admin_client.post(
            reverse("reconciliation-run-mark-failed", args=[fresh_run.id]),
            {"reason": "Should fail because results exist"},
            format="json",
        )
        self.assertEqual(has_results_res.status_code, status.HTTP_409_CONFLICT)

        # Already FAILED and already COMPLETED runs -> 409
        failed_run = self._create_run(run_status=ReconciliationRun.RunStatus.FAILED, age_minutes=10)
        self.assertEqual(
            self.admin_client.post(reverse("reconciliation-run-mark-failed", args=[failed_run.id]), {}, format="json").status_code,
            status.HTTP_409_CONFLICT,
        )
        completed_run = self._create_run(run_status=ReconciliationRun.RunStatus.COMPLETED, age_minutes=10)
        self.assertEqual(
            self.admin_client.post(reverse("reconciliation-run-mark-failed", args=[completed_run.id]), {}, format="json").status_code,
            status.HTTP_409_CONFLICT,
        )

    def test_finance_forbidden_and_direct_service_rejects_non_admin(self) -> None:
        """FINANCE receives 403 on recovery endpoint and PermissionDenied from recovery service."""
        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)
        res = self.finance_client.post(
            reverse("reconciliation-run-mark-failed", args=[stale.id]),
            {"reason": "Not admin"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        with self.assertRaises(PermissionDenied):
            recover_stale_reconciliation_run(
                run_id=stale.id,
                acting_admin=self.finance,
                reason="Direct non-admin call",
            )
        stale.refresh_from_db()
        self.assertEqual(stale.run_status, ReconciliationRun.RunStatus.RUNNING)

    @override_settings(RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS=150, STALE_RECONCILIATION_AGE_MINUTES=5)
    def test_concurrent_row_lock_raises_55p03_http_409_without_touching_advisory_lock(self) -> None:
        """Active FOR UPDATE lock on ReconciliationRun triggers PostgreSQL 55P03 -> HTTP 409."""
        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)

        second_conn = connections.create_connection("default")
        second_pid = None
        try:
            second_conn.ensure_connection()
            second_pid = _get_backend_pid(second_conn)
            second_conn.set_autocommit(False)
            with second_conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM reconciliation_runs WHERE id = %s FOR UPDATE",
                    [stale.id],
                )
                row = cursor.fetchone()
                self.assertEqual(row[0], stale.id)

            res = self.admin_client.post(
                reverse("reconciliation-run-mark-failed", args=[stale.id]),
                {"reason": "Concurrent Tier 2 active"},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        finally:
            second_conn.rollback()
            second_conn.close()

        stale.refresh_from_db()
        self.assertEqual(stale.run_status, ReconciliationRun.RunStatus.RUNNING)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection, backend_pid=second_pid), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(connection), 0)

    def test_unrelated_operational_error_propagates_unchanged(self) -> None:
        """Non-55P03 database OperationalErrors must propagate rather than masking as HTTP 409."""
        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)

        with patch(
            "apps.reconciliation.recovery_services.ReconciliationRun.objects.select_for_update",
            side_effect=OperationalError("Simulated network storage drop"),
        ):
            with self.assertRaises(OperationalError):
                recover_stale_reconciliation_run(
                    run_id=stale.id,
                    acting_admin=self.admin,
                    reason="Should propagate",
                )

    def test_admin_recovery_audit_log_and_successful_trigger_retry(self) -> None:
        """Admin recovery marks stale run FAILED, writes one AuditLog, and unblocks trigger retry."""
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="rec_bus.csv",
            file_hash=hashlib.sha256(b"rec-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-REC-1",
            order_id="ORD-REC-1",
            amount=Decimal("125.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )

        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)

        # Blocked before recovery due to active RUNNING run
        blocked_res = self.finance_client.post(
            reverse("reconciliation-run-list-create"),
            {},
            format="json",
        )
        self.assertEqual(blocked_res.status_code, status.HTTP_409_CONFLICT)

        # Admin marks stale run FAILED without touching Step 3's trigger advisory lock
        with patch("apps.reconciliation.locking.reconciliation_advisory_lock") as adv_mock:
            rec_res = self.admin_client.post(
                reverse("reconciliation-run-mark-failed", args=[stale.id]),
                {"reason": "Worker crashed during DB outage"},
                format="json",
            )
            adv_mock.assert_not_called()

        self.assertEqual(rec_res.status_code, status.HTTP_200_OK)
        self.assertEqual(rec_res.data["run_status"], ReconciliationRun.RunStatus.FAILED)
        self.assertIsNotNone(rec_res.data["completed_at"])
        self.assertIn("Worker crashed during DB outage", rec_res.data["error_message"])
        self.assertIn(self.admin.username, rec_res.data["error_message"])

        # Exactly one RECONCILIATION_RUN_FAILED AuditLog with ADMIN_STALE_RECOVERY mode
        logs = AuditLog.objects.filter(
            action="RECONCILIATION_RUN_FAILED",
            entity_type="RECONCILIATION_RUN",
            entity_id=str(stale.id),
        )
        self.assertEqual(logs.count(), 1)
        audit = logs.first()
        self.assertEqual(audit.user_id, self.admin.id)
        self.assertEqual(audit.metadata["recovery_mode"], "ADMIN_STALE_RECOVERY")

        # Subsequent trigger retry succeeds cleanly
        retry_res = self.finance_client.post(
            reverse("reconciliation-run-list-create"),
            {},
            format="json",
        )
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(retry_res.data["run_status"], ReconciliationRun.RunStatus.COMPLETED)
        self.assertEqual(retry_res.data["total_records"], 1)

    @override_settings(RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS=500, STALE_RECONCILIATION_AGE_MINUTES=5)
    def test_recover_stale_run_rejects_invalid_and_stale_db_actors_without_side_effects(self) -> None:
        """Reject None, AnonymousUser, unsaved, spoofed, deleted, inactive, and demoted ADMIN actors."""
        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)

        unsaved_admin = User(
            username="unsaved_recon_admin",
            email="unsaved_recon_admin@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_actor = SimpleNamespace(
            pk=self.admin.pk,
            id=self.admin.id,
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
            username="spoofed_recon_admin",
        )

        inactive_admin = User.objects.create_user(
            username="recon_inactive_admin",
            email="recon_inactive_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_inactive = User.objects.get(pk=inactive_admin.pk)
        User.objects.filter(pk=inactive_admin.pk).update(is_active=False)

        demoted_admin = User.objects.create_user(
            username="recon_demoted_admin",
            email="recon_demoted_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_demoted = User.objects.get(pk=demoted_admin.pk)
        User.objects.filter(pk=demoted_admin.pk).update(role=User.Role.FINANCE)

        deleted_admin = User.objects.create_user(
            username="recon_deleted_admin",
            email="recon_deleted_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_deleted = User.objects.get(pk=deleted_admin.pk)
        deleted_admin.delete()

        for bad_actor in (
            None,
            AnonymousUser(),
            unsaved_admin,
            spoofed_actor,
            stale_inactive,
            stale_demoted,
            stale_deleted,
        ):
            with self.assertRaises(PermissionDenied):
                recover_stale_reconciliation_run(
                    run_id=stale.id,
                    acting_admin=bad_actor,
                    reason="Should be rejected",
                )

        stale.refresh_from_db()
        self.assertEqual(stale.run_status, ReconciliationRun.RunStatus.RUNNING)
        self.assertEqual(stale.error_message, "")
        self.assertEqual(
            AuditLog.objects.filter(
                action="RECONCILIATION_RUN_FAILED",
                entity_type="RECONCILIATION_RUN",
                entity_id=str(stale.id),
            ).count(),
            0,
        )

    @override_settings(RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS=500, STALE_RECONCILIATION_AGE_MINUTES=5)
    def test_recover_stale_run_uses_fresh_db_username_for_reason_and_audit(self) -> None:
        """Stale in-memory username is ignored; fresh DB username is stored in error_message and AuditLog."""
        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)
        stale_admin = User.objects.get(pk=self.admin.pk)
        User.objects.filter(pk=self.admin.pk).update(username="p6_admin_renamed")

        recovered = recover_stale_reconciliation_run(
            run_id=stale.id,
            acting_admin=stale_admin,
            reason="DB username check",
        )
        self.assertEqual(recovered.run_status, ReconciliationRun.RunStatus.FAILED)
        self.assertIn("p6_admin_renamed", recovered.error_message)
        self.assertNotIn(f"'{stale_admin.username}'", recovered.error_message)

        audit = AuditLog.objects.get(
            action="RECONCILIATION_RUN_FAILED",
            entity_type="RECONCILIATION_RUN",
            entity_id=str(stale.id),
        )
        self.assertEqual(audit.user_id, self.admin.id)
        self.assertIn("p6_admin_renamed", audit.description)
        self.assertIn("p6_admin_renamed", audit.metadata["reason"])

    @override_settings(RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS=150, STALE_RECONCILIATION_AGE_MINUTES=5)
    def test_recover_stale_run_actor_lock_timeout_returns_409_without_side_effects(self) -> None:
        """Concurrent FOR UPDATE lock on acting_admin row raises ReconciliationRecoveryConflictError (409)."""
        stale = self._create_run(run_status=ReconciliationRun.RunStatus.RUNNING, age_minutes=10)

        second_conn = connections.create_connection("default")
        try:
            second_conn.ensure_connection()
            second_conn.set_autocommit(False)
            with second_conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM users WHERE id = %s FOR UPDATE",
                    [self.admin.id],
                )
                row = cursor.fetchone()
                self.assertEqual(row[0], self.admin.id)

            with self.assertRaises(ReconciliationRecoveryConflictError) as ctx:
                recover_stale_reconciliation_run(
                    run_id=stale.id,
                    acting_admin=self.admin,
                    reason="Actor lock timeout test",
                )
            self.assertEqual(ctx.exception.status_code, status.HTTP_409_CONFLICT)
        finally:
            second_conn.rollback()
            second_conn.close()

        stale.refresh_from_db()
        self.assertEqual(stale.run_status, ReconciliationRun.RunStatus.RUNNING)
        self.assertEqual(
            AuditLog.objects.filter(
                action="RECONCILIATION_RUN_FAILED",
                entity_type="RECONCILIATION_RUN",
                entity_id=str(stale.id),
            ).count(),
            0,
        )


class ReconciliationAdminTests(TestCase):
    """Verify ReconciliationRun and ReconciliationResult are read-only in Django Admin."""

    def test_admin_registration_is_strictly_read_only(self) -> None:
        self.assertIn(ReconciliationRun, admin.site._registry)
        self.assertIn(ReconciliationResult, admin.site._registry)

        request = RequestFactory().get("/admin/")
        run_admin = admin.site._registry[ReconciliationRun]
        res_admin = admin.site._registry[ReconciliationResult]

        self.assertIsInstance(run_admin, ReconciliationRunAdmin)
        self.assertIsInstance(res_admin, ReconciliationResultAdmin)

        for model_admin in (run_admin, res_admin):
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))

        expected_workflow_fields = {
            "investigation_notes",
            "investigated_by",
            "investigated_at",
            "resolution_notes",
            "resolved_by",
            "resolved_at",
            "reopen_reason",
            "reopened_by",
            "reopened_at",
        }
        self.assertTrue(expected_workflow_fields.issubset(set(res_admin.readonly_fields)))
        self.assertEqual(
            set(res_admin.get_readonly_fields(request)),
            set(res_admin.readonly_fields),
        )


class ReconciliationSerializerTests(TestCase):
    """Targeted serializer validation, Decimal string output, and null-FK safety tests."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="recon_ser_user",
            email="recon_ser@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )

    def test_trigger_and_mark_failed_serializers_strict_validation(self) -> None:
        """Request serializers reject unknown keys, non-bool confirm_rerun, and non-str reason."""
        ok_default = TriggerReconciliationSerializer(data={})
        self.assertTrue(ok_default.is_valid(), ok_default.errors)
        self.assertFalse(ok_default.validated_data["confirm_rerun"])

        ok_true = TriggerReconciliationSerializer(data={"confirm_rerun": True})
        self.assertTrue(ok_true.is_valid(), ok_true.errors)
        self.assertTrue(ok_true.validated_data["confirm_rerun"])

        for bad in (
            {"confirm_rerun": "true"},
            {"confirm_rerun": 1},
            {"confirm_rerun": None},
            {"extra": "bad"},
        ):
            ser = TriggerReconciliationSerializer(data=bad)
            self.assertFalse(ser.is_valid(), msg=f"Should reject {bad}")

        from apps.reconciliation.serializers import MarkReconciliationRunFailedSerializer

        ok_reason = MarkReconciliationRunFailedSerializer(data={"reason": "  timeout cleanup  "})
        self.assertTrue(ok_reason.is_valid(), ok_reason.errors)
        self.assertEqual(ok_reason.validated_data["reason"], "timeout cleanup")

        bad_extra = MarkReconciliationRunFailedSerializer(data={"reason": "ok", "force": True})
        self.assertFalse(bad_extra.is_valid())

    def test_decimal_field_rejects_float_and_result_detail_handles_null_links(self) -> None:
        """Decimal field never coerces Python float; detail serializer handles null FKs safely."""
        from apps.reconciliation.serializers import ReconciliationDecimalField

        field = ReconciliationDecimalField(read_only=True)
        self.assertIsNone(field.to_representation(None))
        self.assertEqual(field.to_representation(Decimal("12.30")), "12.30")
        with self.assertRaises(TypeError):
            field.to_representation(12.30)

        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"ser-null-scope").hexdigest(),
            snapshot_scope={"bank_settlement_item_ids": []},
            total_records=1,
            matched_count=0,
            mismatched_count=1,
            triggered_by=self.user,
            completed_at=dj_timezone.now(),
        )
        res = ReconciliationResult.objects.create(
            reconciliation_run=run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-SER-NULL",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            business_amount=Decimal("42.50"),
            business_currency="USD",
        )
        data = ReconciliationResultDetailSerializer(res).data
        self.assertEqual(data["business_amount"], "42.50")
        self.assertIsInstance(data["business_amount"], str)
        self.assertIsNone(data["gateway_transaction"])
        self.assertIsNone(data["bank_settlement"])
        self.assertIsNone(data["settlement_item_amount"])
        self.assertEqual(data["settlement_items"], [])
        self.assertIn("snapshot_scope", ReconciliationRunDetailSerializer(run).data)
        self.assertEqual(ReconciliationResultSerializer(res).data["order_id"], "ORD-SER-NULL")


class ReconciliationMinorIssuesVerificationTests(APITransactionTestCase):
    """Verify the four Phase 6 Step 4 minor-issue corrections cleanly."""

    def setUp(self) -> None:
        self.admin, self.finance, self.admin_token, self.finance_token = _create_phase6_users()
        self.admin_client = APIClient()
        self.admin_client.credentials(HTTP_AUTHORIZATION=f"Token {self.admin_token.key}")
        self.dt = datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc)

    def _create_stale_running_run(self, *, suffix: str) -> ReconciliationRun:
        run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(f"minor-{suffix}".encode()).hexdigest(),
            snapshot_scope={},
            triggered_by=self.finance,
        )
        ReconciliationRun.objects.filter(pk=run.id).update(
            started_at=dj_timezone.now() - timedelta(minutes=10)
        )
        run.refresh_from_db()
        return run

    def test_valid_recovery_payload_for_nonexistent_run_returns_404(self) -> None:
        """Issue 1: Valid recovery payload targeting nonexistent run ID returns HTTP 404 and zero audits."""
        initial_audit_count = AuditLog.objects.count()
        missing_url = reverse("reconciliation-run-mark-failed", args=[999999])

        res_empty = self.admin_client.post(missing_url, {}, format="json")
        self.assertEqual(res_empty.status_code, status.HTTP_404_NOT_FOUND)

        res_reason = self.admin_client.post(
            missing_url,
            {"reason": "Investigating missing run"},
            format="json",
        )
        self.assertEqual(res_reason.status_code, status.HTTP_404_NOT_FOUND)

        with self.assertRaises(NotFound):
            recover_stale_reconciliation_run(
                run_id=999999,
                acting_admin=self.admin,
                reason="Direct missing check",
            )
        self.assertEqual(AuditLog.objects.count(), initial_audit_count)

    def test_recovery_reason_over_500_characters_sanitization_and_truncation(self) -> None:
        """Issue 2: API rejects >500-char input (400); 497-char API & 600-char service inputs sanitize/truncate."""
        stale_api = self._create_stale_running_run(suffix="api-len")
        mark_failed_url = reverse("reconciliation-run-mark-failed", args=[stale_api.id])

        # Raw API payload > 500 characters rejected cleanly by serializer (HTTP 400)
        too_long_res = self.admin_client.post(
            mark_failed_url,
            {"reason": "x" * 501},
            format="json",
        )
        self.assertEqual(too_long_res.status_code, status.HTTP_400_BAD_REQUEST)
        stale_api.refresh_from_db()
        self.assertEqual(stale_api.run_status, ReconciliationRun.RunStatus.RUNNING)

        # Valid 497-char API reason ("line1\n\t" + 490 'a's) expands past 500 with admin suffix -> truncated
        long_valid_reason = "line1\n\t" + ("a" * 490)
        self.assertEqual(len(long_valid_reason), 497)
        api_ok = self.admin_client.post(
            mark_failed_url,
            {"reason": long_valid_reason},
            format="json",
        )
        self.assertEqual(api_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(len(api_ok.data["error_message"]), 500)
        self.assertTrue(api_ok.data["error_message"].startswith("line1 aaaaa"))
        self.assertTrue(api_ok.data["error_message"].endswith("..."))
        self.assertNotIn("\n", api_ok.data["error_message"])
        self.assertNotIn("\t", api_ok.data["error_message"])
        audit_api = AuditLog.objects.get(
            action="RECONCILIATION_RUN_FAILED",
            entity_type="RECONCILIATION_RUN",
            entity_id=str(stale_api.id),
        )
        self.assertEqual(audit_api.metadata["reason"], api_ok.data["error_message"])

        # Direct Python service call with >500-char reason sanitizes & truncates to 500 chars
        stale_svc = self._create_stale_running_run(suffix="svc-len")
        recovered = recover_stale_reconciliation_run(
            run_id=stale_svc.id,
            acting_admin=self.admin,
            reason="line1\r\n\tline2   " + ("b" * 600),
        )
        self.assertEqual(len(recovered.error_message), 500)
        self.assertTrue(recovered.error_message.startswith("line1 line2 bbbbb"))
        self.assertTrue(recovered.error_message.endswith("..."))
        audit_svc = AuditLog.objects.get(
            action="RECONCILIATION_RUN_FAILED",
            entity_type="RECONCILIATION_RUN",
            entity_id=str(stale_svc.id),
        )
        self.assertEqual(audit_svc.metadata["reason"], recovered.error_message)

    def test_direct_python_query_helper_non_string_and_type_validation(self) -> None:
        """Issue 3: Query helpers safely validate native bool/int and reject invalid Python types."""
        r_first = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"qhelper-first").hexdigest(),
            snapshot_scope={},
            is_rerun=False,
            triggered_by=self.finance,
            completed_at=dj_timezone.now(),
        )
        r_rerun = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"qhelper-rerun").hexdigest(),
            snapshot_scope={},
            is_rerun=True,
            triggered_by=self.finance,
            completed_at=dj_timezone.now(),
        )
        res_row = ReconciliationResult.objects.create(
            reconciliation_run=r_rerun,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-QH-1",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MISSING_IN_GATEWAY,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            business_currency="INR",
        )

        self.assertEqual(
            list(get_reconciliation_runs_queryset(is_rerun=True).values_list("id", flat=True)),
            [r_rerun.id],
        )
        self.assertEqual(
            list(get_reconciliation_runs_queryset(is_rerun=False).values_list("id", flat=True)),
            [r_first.id],
        )
        for bad_run_kwargs in (
            {"run_status": 123},
            {"run_status": ["COMPLETED"]},
            {"is_rerun": 1},
            {"is_rerun": ["true"]},
        ):
            with self.assertRaises(DRFValidationError):
                get_reconciliation_runs_queryset(**bad_run_kwargs)

        self.assertEqual(
            list(
                get_reconciliation_results_queryset(reconciliation_run_id=r_rerun.id).values_list(
                    "id", flat=True
                )
            ),
            [res_row.id],
        )
        for bad_res_kwargs in (
            {"reconciliation_run_id": True},
            {"reconciliation_run_id": 0},
            {"reconciliation_run_id": -5},
            {"reconciliation_run_id": 1.5},
            {"record_type": 99},
            {"payment_match_status": ["MATCHED"]},
            {"settlement_match_status": {"bad": 1}},
            {"review_status": False},
            {"business_currency": 123},
            {"gateway_currency": ["USD"]},
            {"settlement_currency": 1.0},
            {"has_partial_bank_import_warning": 1},
            {"order_id": 999},
        ):
            with self.assertRaises(DRFValidationError):
                get_reconciliation_results_queryset(**bad_res_kwargs)

    @override_settings(RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS=500, STALE_RECONCILIATION_AGE_MINUTES=5)
    def test_select_for_update_of_self_eliminates_triggered_by_lazy_select_and_does_not_lock_users(self) -> None:
        """Issue 4: Trigger and stale recovery preload triggered_by in 0 extra serialization queries without locking users."""
        bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="no_lazy_bus.csv",
            file_hash=hashlib.sha256(b"no-lazy-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        BusinessTransaction.objects.create(
            business_transaction_id="BUS-NL-1",
            order_id="ORD-NL-1",
            amount=Decimal("200.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=bus_batch,
            created_by=self.finance,
        )

        # Hold FOR NO KEY UPDATE on the finance user's row (same lock as UPDATE users SET last_login/first_name).
        # Tier 1 FK insert needs FOR KEY SHARE (compatible with FOR NO KEY UPDATE), whereas bare FOR UPDATE
        # without of=("self",) would conflict on users; FOR UPDATE OF "reconciliation_runs" must proceed freely.
        user_lock_conn = connections.create_connection("default")
        try:
            user_lock_conn.ensure_connection()
            user_lock_conn.set_autocommit(False)
            with user_lock_conn.cursor() as cursor:
                cursor.execute("SELECT id FROM users WHERE id = %s FOR NO KEY UPDATE", [self.finance.id])
                self.assertEqual(cursor.fetchone()[0], self.finance.id)

            with CaptureQueriesContext(connection) as trigger_queries:
                triggered_run = trigger_reconciliation(user=self.finance)
            self.assertTrue(
                any(
                    'FOR UPDATE OF "reconciliation_runs"' in q["sql"]
                    for q in trigger_queries
                )
            )
            with CaptureQueriesContext(connection) as ser_trigger_queries:
                trigger_payload = ReconciliationRunDetailSerializer(triggered_run).data
            self.assertEqual(len(ser_trigger_queries), 0)
            self.assertEqual(trigger_payload["triggered_by"]["id"], self.finance.id)
            self.assertEqual(trigger_payload["triggered_by"]["username"], self.finance.username)
            self.assertEqual(trigger_payload["triggered_by"]["role"], User.Role.FINANCE)

            stale_run = self._create_stale_running_run(suffix="no-lazy-rec")
            with CaptureQueriesContext(connection) as recovery_queries:
                recovered_run = recover_stale_reconciliation_run(
                    run_id=stale_run.id,
                    acting_admin=self.admin,
                    reason="Check triggered_by preload",
                )
            self.assertTrue(
                any(
                    'FOR UPDATE OF "reconciliation_runs"' in q["sql"]
                    for q in recovery_queries
                )
            )
            with CaptureQueriesContext(connection) as ser_recovery_queries:
                recovery_payload = ReconciliationRunDetailSerializer(recovered_run).data
            self.assertEqual(len(ser_recovery_queries), 0)
            self.assertEqual(recovery_payload["triggered_by"]["id"], self.finance.id)
            self.assertEqual(recovery_payload["triggered_by"]["username"], self.finance.username)
            self.assertEqual(recovery_payload["triggered_by"]["role"], User.Role.FINANCE)
        finally:
            user_lock_conn.rollback()
            user_lock_conn.close()


class ReconciliationWorkflowConstraintTests(TransactionTestCase):
    """Phase 7 Step 1 PostgreSQL CHECK constraint and multi-cycle schema matrix tests."""

    def setUp(self) -> None:
        self.user_a = User.objects.create_user(
            username="p7s1_user_a",
            email="p7s1_a@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.user_b = User.objects.create_user(
            username="p7s1_user_b",
            email="p7s1_b@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.user_c = User.objects.create_user(
            username="p7s1_user_c",
            email="p7s1_c@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user_a,
            source_type=ImportBatch.SourceType.BANK,
            file_name="p7s1_bank.csv",
            file_hash=hashlib.sha256(b"p7s1-bank").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.settlement = BankSettlement.objects.create(
            settlement_reference="STL-P7S1-1",
            settlement_date=date(2026, 11, 29),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("100.00"),
            import_batch=self.bank_batch,
            created_by=self.user_a,
        )
        self.run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"p7s1-run").hexdigest(),
            total_records=2,
            matched_count=1,
            mismatched_count=1,
            triggered_by=self.user_a,
            completed_at=dj_timezone.now(),
        )

    def _create_exception_row(self, *, order_suffix: str, **overrides) -> ReconciliationResult:
        defaults = {
            "reconciliation_run": self.run,
            "record_type": ReconciliationResult.RecordType.ORDER_TRANSACTION,
            "order_id": f"ORD-P7S1-{order_suffix}",
            "payment_match_status": ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            "settlement_match_status": ReconciliationResult.SettlementMatchStatus.INCLUDED,
            "review_status": ReconciliationResult.ReviewStatus.OPEN,
        }
        defaults.update(overrides)
        return ReconciliationResult.objects.create(**defaults)

    def _create_clean_row(self, *, order_suffix: str, **overrides) -> ReconciliationResult:
        defaults = {
            "reconciliation_run": self.run,
            "record_type": ReconciliationResult.RecordType.ORDER_TRANSACTION,
            "order_id": f"ORD-P7S1-CLEAN-{order_suffix}",
            "payment_match_status": ReconciliationResult.PaymentMatchStatus.MATCHED,
            "settlement_match_status": ReconciliationResult.SettlementMatchStatus.INCLUDED,
            "review_status": ReconciliationResult.ReviewStatus.NOT_REQUIRED,
        }
        defaults.update(overrides)
        return ReconciliationResult.objects.create(**defaults)

    def test_valid_workflow_matrix_rows_1_to_6_and_multi_cycle_transitions(self) -> None:
        """Verify valid matrix rows 1-6, optional investigation notes, multi-cycle transitions, and PROTECT FKs."""
        t1 = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 11, 29, 11, 0, tzinfo=timezone.utc)
        t4 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        t5 = datetime(2026, 11, 29, 13, 0, tzinfo=timezone.utc)
        t6 = datetime(2026, 11, 29, 14, 0, tzinfo=timezone.utc)

        # Matrix #1: Initial OPEN with no workflow metadata
        exc_initial = self._create_exception_row(order_suffix="M1")
        exc_initial.full_clean()
        self.assertEqual(exc_initial.investigation_notes, "")
        self.assertIsNone(exc_initial.investigated_by)

        # Matrix #2: INVESTIGATING first cycle (with empty notes and non-empty notes)
        exc_inv_empty = self._create_exception_row(
            order_suffix="M2-EMPTY",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
            investigated_by=self.user_a,
            investigated_at=t1,
            investigation_notes="",
        )
        exc_inv_empty.full_clean()
        exc_inv_notes = self._create_exception_row(
            order_suffix="M2-NOTES",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
            investigated_by=self.user_a,
            investigated_at=t1,
            investigation_notes="Checking gateway settlement delay.",
        )
        exc_inv_notes.full_clean()

        # Matrix #3: RESOLVED first cycle
        exc_res_1 = self._create_exception_row(
            order_suffix="M3",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.user_a,
            investigated_at=t1,
            investigation_notes="Confirmed fee adjustment.",
            resolved_by=self.user_a,
            resolved_at=t2,
            resolution_notes="Posted fee adjustment entry.",
        )
        exc_res_1.full_clean()

        # Matrix #4: OPEN after resolution with valid reopening metadata
        exc_reopen = self._create_exception_row(
            order_suffix="M4",
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            investigated_by=self.user_a,
            investigated_at=t1,
            investigation_notes="Confirmed fee adjustment.",
            resolved_by=self.user_a,
            resolved_at=t2,
            resolution_notes="Posted fee adjustment entry.",
            reopened_by=self.user_b,
            reopened_at=t3,
            reopen_reason="Fee adjustment amount did not match bank statement.",
        )
        exc_reopen.full_clean()

        # Matrix #5: INVESTIGATING after reopening (preserving prior resolution & reopen metadata)
        exc_reinv = self._create_exception_row(
            order_suffix="M5",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
            investigated_by=self.user_c,
            investigated_at=t4,
            investigation_notes="Re-evaluating bank advice #2.",
            resolved_by=self.user_a,
            resolved_at=t2,
            resolution_notes="Posted fee adjustment entry.",
            reopened_by=self.user_b,
            reopened_at=t3,
            reopen_reason="Fee adjustment amount did not match bank statement.",
        )
        exc_reinv.full_clean()

        # Matrix #6: RESOLVED after second cycle (retaining reopen metadata)
        exc_res_2 = self._create_exception_row(
            order_suffix="M6",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.user_c,
            investigated_at=t4,
            investigation_notes="Re-evaluating bank advice #2.",
            resolved_by=self.user_c,
            resolved_at=t5,
            resolution_notes="Corrected bank advice posted.",
            reopened_by=self.user_b,
            reopened_at=t3,
            reopen_reason="Fee adjustment amount did not match bank statement.",
        )
        exc_res_2.full_clean()

        # Also valid for mismatched SETTLEMENT_GROSS row across full multi-cycle sequence
        gross = ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            bank_settlement=self.settlement,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        # OPEN -> INVESTIGATING -> RESOLVED -> OPEN -> INVESTIGATING -> RESOLVED -> OPEN
        gross.review_status = ReconciliationResult.ReviewStatus.INVESTIGATING
        gross.investigated_by = self.user_a
        gross.investigated_at = t1
        gross.investigation_notes = "Cycle 1 investigation"
        gross.save(update_fields=["review_status", "investigated_by", "investigated_at", "investigation_notes"])

        gross.review_status = ReconciliationResult.ReviewStatus.RESOLVED
        gross.resolved_by = self.user_a
        gross.resolved_at = t2
        gross.resolution_notes = "Cycle 1 resolved"
        gross.save(update_fields=["review_status", "resolved_by", "resolved_at", "resolution_notes"])

        gross.review_status = ReconciliationResult.ReviewStatus.OPEN
        gross.reopened_by = self.user_b
        gross.reopened_at = t3
        gross.reopen_reason = "Reopened for audit"
        gross.save(update_fields=["review_status", "reopened_by", "reopened_at", "reopen_reason"])

        gross.review_status = ReconciliationResult.ReviewStatus.INVESTIGATING
        gross.investigated_by = self.user_c
        gross.investigated_at = t4
        gross.investigation_notes = "Cycle 2 investigation"
        gross.save(update_fields=["review_status", "investigated_by", "investigated_at", "investigation_notes"])

        gross.review_status = ReconciliationResult.ReviewStatus.RESOLVED
        gross.resolved_by = self.user_c
        gross.resolved_at = t5
        gross.resolution_notes = "Cycle 2 resolved"
        gross.save(update_fields=["review_status", "resolved_by", "resolved_at", "resolution_notes"])

        gross.review_status = ReconciliationResult.ReviewStatus.OPEN
        gross.reopened_by = self.user_b
        gross.reopened_at = t6
        gross.reopen_reason = "Second reopen check"
        gross.save(update_fields=["review_status", "reopened_by", "reopened_at", "reopen_reason"])
        gross.refresh_from_db()
        self.assertEqual(gross.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(gross.resolved_by_id, self.user_c.id)
        self.assertEqual(gross.reopened_by_id, self.user_b.id)

        # All three workflow user FKs enforce PROTECT
        for actor in (self.user_a, self.user_b, self.user_c):
            with self.assertRaises(ProtectedError):
                with transaction.atomic():
                    actor.delete()

    def test_invalid_workflow_matrix_rows_7_to_11_and_pair_constraints(self) -> None:
        """PostgreSQL rejects all invalid workflow, metadata-pair, and NOT_REQUIRED combinations directly."""
        now = dj_timezone.now()

        invalid_cases = [
            # Matrix #7: OPEN with previous resolution metadata but no reopening metadata
            {
                "label": "open-resolved-no-reopen",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.OPEN,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Prior resolution",
                },
            },
            # Matrix #8: INVESTIGATING with previous resolution metadata but no reopening metadata
            {
                "label": "investigating-resolved-no-reopen",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.INVESTIGATING,
                    "investigated_by": self.user_c,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Prior resolution",
                },
            },
            # Also invalid: OPEN with prior investigated_by set and no reopen
            {
                "label": "open-investigated-no-reopen",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.OPEN,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                },
            },
            # Matrix #9: NOT_REQUIRED with any workflow metadata
            {
                "label": "not-req-inv-notes",
                "clean": True,
                "kwargs": {"investigation_notes": "Should fail"},
            },
            {
                "label": "not-req-inv-actor",
                "clean": True,
                "kwargs": {"investigated_by": self.user_a, "investigated_at": now},
            },
            {
                "label": "not-req-res",
                "clean": True,
                "kwargs": {
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Should fail",
                },
            },
            {
                "label": "not-req-reopen",
                "clean": True,
                "kwargs": {
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Prior",
                    "reopened_by": self.user_b,
                    "reopened_at": now,
                    "reopen_reason": "Should fail",
                },
            },
            # Matrix #10: RESOLVED with empty resolution notes
            {
                "label": "resolved-empty-notes",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.RESOLVED,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "",
                },
            },
            # Matrix #11: INVESTIGATING without investigator metadata
            {
                "label": "investigating-no-actor-no-time",
                "clean": False,
                "kwargs": {"review_status": ReconciliationResult.ReviewStatus.INVESTIGATING},
            },
            # Missing investigation timestamp
            {
                "label": "investigating-missing-ts",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.INVESTIGATING,
                    "investigated_by": self.user_a,
                    "investigated_at": None,
                },
            },
            # Missing investigation actor
            {
                "label": "investigating-missing-actor",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.INVESTIGATING,
                    "investigated_by": None,
                    "investigated_at": now,
                },
            },
            # Missing resolution timestamp
            {
                "label": "resolved-missing-ts",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.RESOLVED,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": None,
                    "resolution_notes": "Fixed",
                },
            },
            # Missing resolution actor
            {
                "label": "resolved-missing-actor",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.RESOLVED,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": None,
                    "resolved_at": now,
                    "resolution_notes": "Fixed",
                },
            },
            # Resolved without investigation actor
            {
                "label": "resolved-missing-investigator",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.RESOLVED,
                    "investigated_by": None,
                    "investigated_at": None,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Fixed",
                },
            },
            # Missing reopening timestamp
            {
                "label": "reopen-missing-ts",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.OPEN,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Prior",
                    "reopened_by": self.user_b,
                    "reopened_at": None,
                    "reopen_reason": "Need recheck",
                },
            },
            # Missing reopening actor
            {
                "label": "reopen-missing-actor",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.OPEN,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Prior",
                    "reopened_by": None,
                    "reopened_at": now,
                    "reopen_reason": "Need recheck",
                },
            },
            # Missing reopening reason
            {
                "label": "reopen-missing-reason",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.OPEN,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Prior",
                    "reopened_by": self.user_b,
                    "reopened_at": now,
                    "reopen_reason": "",
                },
            },
            # Reopen without prior resolution
            {
                "label": "reopen-no-prior-resolution",
                "clean": False,
                "kwargs": {
                    "review_status": ReconciliationResult.ReviewStatus.OPEN,
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "reopened_by": self.user_b,
                    "reopened_at": now,
                    "reopen_reason": "Cannot reopen unresolved item",
                },
            },
        ]

        for case in invalid_cases:
            with self.subTest(case=case["label"]):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        if case["clean"]:
                            self._create_clean_row(order_suffix=case["label"], **case["kwargs"])
                        else:
                            self._create_exception_row(order_suffix=case["label"], **case["kwargs"])

        # Non-exception clean matches cannot enter OPEN, INVESTIGATING, or RESOLVED
        for workflow_status, extra in (
            (ReconciliationResult.ReviewStatus.OPEN, {}),
            (
                ReconciliationResult.ReviewStatus.INVESTIGATING,
                {"investigated_by": self.user_a, "investigated_at": now},
            ),
            (
                ReconciliationResult.ReviewStatus.RESOLVED,
                {
                    "investigated_by": self.user_a,
                    "investigated_at": now,
                    "resolved_by": self.user_a,
                    "resolved_at": now,
                    "resolution_notes": "Nope",
                },
            ),
        ):
            with self.subTest(clean_status=workflow_status):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        self._create_clean_row(
                            order_suffix=f"wf-{workflow_status}",
                            review_status=workflow_status,
                            **extra,
                        )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        ReconciliationResult.objects.create(
                            reconciliation_run=self.run,
                            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
                            bank_settlement=self.settlement,
                            payment_match_status=None,
                            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
                            review_status=workflow_status,
                            **extra,
                        )



