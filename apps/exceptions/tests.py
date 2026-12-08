"""PostgreSQL integration, concurrency, authorization, query, and workflow tests for exceptions."""

from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import threading
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.db import OperationalError, close_old_connections, connection, connections
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIClient, APITransactionTestCase

from apps.exceptions.exceptions import ExceptionWorkflowConflictError
from apps.exceptions.services import (
    AUDIT_ACTION_INVESTIGATION_STARTED,
    AUDIT_ACTION_NOTES_UPDATED,
    AUDIT_ACTION_REOPENED,
    AUDIT_ACTION_RESOLVED,
    MAX_WORKFLOW_NOTE_LENGTH,
    get_exception_audit_history,
    get_exception_detail,
    get_exceptions_queryset,
    reopen_exception,
    resolve_exception,
    start_exception_investigation,
    update_exception_notes,
)
from apps.imports.models import ImportBatch
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.users.models import AuditLog, User


def _count_held_reconciliation_advisory_locks() -> int:
    """Count active PostgreSQL session advisory locks matching reconciliation's lock key."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM pg_locks
            WHERE locktype = 'advisory'
              AND pid = pg_backend_pid()
              AND granted = true
            """
        )
        return int(cursor.fetchone()[0])


class ExceptionServiceWorkflowTests(TransactionTestCase):
    """Comprehensive tests for Step 2 workflow transitions, validation, auth, rollback, and history."""

    def setUp(self) -> None:
        self.dt = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        self.user_a = User.objects.create_user(
            username="exc_finance_a",
            email="exc_finance_a@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.user_b = User.objects.create_user(
            username="exc_admin_b",
            email="exc_admin_b@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.user_c = User.objects.create_user(
            username="exc_finance_c",
            email="exc_finance_c@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_admin = User.objects.create_user(
            username="exc_inactive_admin",
            email="exc_inactive_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
            is_active=False,
        )
        self.inactive_finance = User.objects.create_user(
            username="exc_inactive_finance",
            email="exc_inactive_finance@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        self.viewer_user = SimpleNamespace(
            id=999999,
            username="exc_viewer",
            is_authenticated=True,
            is_active=True,
            role="VIEWER",
        )

        self.bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user_a,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="exc_bus.csv",
            file_hash=hashlib.sha256(b"exc-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        self.gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user_a,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="exc_gw.csv",
            file_hash=hashlib.sha256(b"exc-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user_a,
            source_type=ImportBatch.SourceType.BANK,
            file_name="exc_bank.csv",
            file_hash=hashlib.sha256(b"exc-bank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )

        self.completed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"exc-completed-run").hexdigest(),
            total_records=2,
            matched_count=1,
            mismatched_count=1,
            triggered_by=self.user_b,
            completed_at=dj_timezone.now(),
        )
        self.running_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(b"exc-running-run").hexdigest(),
            total_records=0,
            matched_count=0,
            mismatched_count=0,
            triggered_by=self.user_b,
        )
        self.failed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"exc-failed-run").hexdigest(),
            total_records=0,
            matched_count=0,
            mismatched_count=0,
            error_message="Simulated failed run",
            triggered_by=self.user_b,
            completed_at=dj_timezone.now(),
        )

    def _create_exception_row(
        self,
        *,
        run: ReconciliationRun | None = None,
        order_suffix: str = "1",
        review_status: str = ReconciliationResult.ReviewStatus.OPEN,
        with_investigator: bool = False,
        with_resolution: bool = False,
        **overrides,
    ) -> ReconciliationResult:
        target_run = run or self.completed_run
        defaults: dict = {
            "reconciliation_run": target_run,
            "record_type": ReconciliationResult.RecordType.ORDER_TRANSACTION,
            "order_id": f"ORD-EXC-{order_suffix}",
            "payment_match_status": ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            "settlement_match_status": ReconciliationResult.SettlementMatchStatus.INCLUDED,
            "comparison_stage": ReconciliationResult.ComparisonStage.PAYMENT,
            "business_amount": Decimal("100.00"),
            "business_currency": "INR",
            "gateway_amount": Decimal("90.00"),
            "gateway_currency": "INR",
            "settlement_item_amount": Decimal("90.00"),
            "settlement_currency": "INR",
            "stage1_amount_difference": Decimal("10.00"),
            "amount_difference": Decimal("10.00"),
            "review_status": review_status,
            "mismatch_reasons": ["Amount mismatch between business (100.00) and gateway (90.00)."],
        }
        now = dj_timezone.now()
        if with_investigator or review_status in (
            ReconciliationResult.ReviewStatus.INVESTIGATING,
            ReconciliationResult.ReviewStatus.RESOLVED,
        ):
            defaults["investigated_by"] = self.user_a
            defaults["investigated_at"] = now
            defaults["investigation_notes"] = "Initial review"
        if with_resolution or review_status == ReconciliationResult.ReviewStatus.RESOLVED:
            defaults["resolved_by"] = self.user_a
            defaults["resolved_at"] = now
            defaults["resolution_notes"] = "Initial resolution"
        defaults.update(overrides)
        return ReconciliationResult.objects.create(**defaults)

    def _create_clean_row(self, *, order_suffix: str = "CLEAN-1") -> ReconciliationResult:
        return ReconciliationResult.objects.create(
            reconciliation_run=self.completed_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id=f"ORD-EXC-{order_suffix}",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("100.00"),
            business_currency="INR",
            gateway_amount=Decimal("100.00"),
            gateway_currency="INR",
            settlement_item_amount=Decimal("100.00"),
            settlement_currency="INR",
            stage1_amount_difference=Decimal("0.00"),
            amount_difference=Decimal("0.00"),
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
            mismatch_reasons=[],
        )

    def test_valid_transitions_and_second_cycle(self) -> None:
        """All valid transitions and multi-cycle updates succeed and align with DB constraints."""
        exc_blank = self._create_exception_row(order_suffix="BLANK")
        started_blank = start_exception_investigation(
            result_id=exc_blank.id,
            user=self.user_a,
        )
        self.assertEqual(started_blank.review_status, ReconciliationResult.ReviewStatus.INVESTIGATING)
        self.assertEqual(started_blank.investigation_notes, "")
        self.assertEqual(started_blank.investigated_by_id, self.user_a.id)
        self.assertIsNotNone(started_blank.investigated_at)

        exc_whitespace_blank = self._create_exception_row(order_suffix="WS-BLANK")
        started_ws_blank = start_exception_investigation(
            result_id=exc_whitespace_blank.id,
            user=self.user_a,
            investigation_notes="  \t\r\n  ",
        )
        self.assertEqual(started_ws_blank.investigation_notes, "")

        exc = self._create_exception_row(order_suffix="VALID-1")
        started = start_exception_investigation(
            result_id=exc.id,
            user=self.user_a,
            investigation_notes="  line1\r\n\tline2  ",
        )
        self.assertEqual(started.review_status, ReconciliationResult.ReviewStatus.INVESTIGATING)
        self.assertEqual(started.investigation_notes, "line1\n\tline2")
        original_investigator_id = started.investigated_by_id
        original_investigated_at = started.investigated_at

        updated = update_exception_notes(
            result_id=exc.id,
            user=self.user_b,
            investigation_notes="Updated notes with\tindent\nand line break",
        )
        self.assertEqual(updated.review_status, ReconciliationResult.ReviewStatus.INVESTIGATING)
        self.assertEqual(
            updated.investigation_notes,
            "Updated notes with\tindent\nand line break",
        )
        self.assertEqual(updated.investigated_by_id, original_investigator_id)
        self.assertEqual(updated.investigated_at, original_investigated_at)

        resolved = resolve_exception(
            result_id=exc.id,
            user=self.user_b,
            resolution_notes="Confirmed gateway fee discrepancy approved.",
        )
        self.assertEqual(resolved.review_status, ReconciliationResult.ReviewStatus.RESOLVED)
        self.assertEqual(resolved.resolution_notes, "Confirmed gateway fee discrepancy approved.")
        self.assertEqual(resolved.resolved_by_id, self.user_b.id)
        self.assertIsNotNone(resolved.resolved_at)
        self.assertEqual(resolved.investigation_notes, "Updated notes with\tindent\nand line break")

        reopened = reopen_exception(
            result_id=exc.id,
            user=self.user_a,
            reopen_reason="Need additional settlement proof.",
        )
        self.assertEqual(reopened.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(reopened.reopen_reason, "Need additional settlement proof.")
        self.assertEqual(reopened.reopened_by_id, self.user_a.id)
        self.assertIsNotNone(reopened.reopened_at)
        self.assertEqual(reopened.resolved_by_id, self.user_b.id)
        self.assertEqual(reopened.resolution_notes, "Confirmed gateway fee discrepancy approved.")

        reinvestigated = start_exception_investigation(
            result_id=exc.id,
            user=self.user_c,
            investigation_notes="Cycle 2 check initiated.",
        )
        self.assertEqual(reinvestigated.review_status, ReconciliationResult.ReviewStatus.INVESTIGATING)
        self.assertEqual(reinvestigated.investigated_by_id, self.user_c.id)
        self.assertEqual(reinvestigated.investigation_notes, "Cycle 2 check initiated.")
        self.assertEqual(reinvestigated.resolved_by_id, self.user_b.id)
        self.assertEqual(reinvestigated.reopened_by_id, self.user_a.id)

        resolved_cycle_2 = resolve_exception(
            result_id=exc.id,
            user=self.user_c,
            resolution_notes="Cycle 2 settled.",
        )
        self.assertEqual(resolved_cycle_2.review_status, ReconciliationResult.ReviewStatus.RESOLVED)
        self.assertEqual(resolved_cycle_2.resolved_by_id, self.user_c.id)
        self.assertEqual(resolved_cycle_2.reopened_by_id, self.user_a.id)

    def test_invalid_transitions_raise_409_conflict(self) -> None:
        """Every disallowed workflow state transition raises ExceptionWorkflowConflictError (409)."""
        open_exc = self._create_exception_row(order_suffix="INV-OPEN")
        inv_exc = self._create_exception_row(
            order_suffix="INV-INV",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        )
        res_exc = self._create_exception_row(
            order_suffix="INV-RES",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
        )
        clean_row = self._create_clean_row(order_suffix="INV-CLEAN")

        invalid_calls = [
            lambda: start_exception_investigation(result_id=inv_exc.id, user=self.user_a),
            lambda: start_exception_investigation(result_id=res_exc.id, user=self.user_a),
            lambda: start_exception_investigation(result_id=clean_row.id, user=self.user_a),
            lambda: update_exception_notes(
                result_id=open_exc.id,
                user=self.user_a,
                investigation_notes="Not allowed",
            ),
            lambda: update_exception_notes(
                result_id=res_exc.id,
                user=self.user_a,
                investigation_notes="Not allowed",
            ),
            lambda: update_exception_notes(
                result_id=clean_row.id,
                user=self.user_a,
                investigation_notes="Not allowed",
            ),
            lambda: resolve_exception(
                result_id=open_exc.id,
                user=self.user_a,
                resolution_notes="Not allowed",
            ),
            lambda: resolve_exception(
                result_id=res_exc.id,
                user=self.user_a,
                resolution_notes="Not allowed",
            ),
            lambda: resolve_exception(
                result_id=clean_row.id,
                user=self.user_a,
                resolution_notes="Not allowed",
            ),
            lambda: reopen_exception(
                result_id=open_exc.id,
                user=self.user_a,
                reopen_reason="Not allowed",
            ),
            lambda: reopen_exception(
                result_id=inv_exc.id,
                user=self.user_a,
                reopen_reason="Not allowed",
            ),
            lambda: reopen_exception(
                result_id=clean_row.id,
                user=self.user_a,
                reopen_reason="Not allowed",
            ),
        ]

        for fn in invalid_calls:
            with self.assertRaises(ExceptionWorkflowConflictError) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 409)

    def test_non_completed_runs_missing_ids_and_not_required_lookups(self) -> None:
        """Non-COMPLETED runs return 409; missing or NOT_REQUIRED records return 404 on detail/history."""
        running_exc = self._create_exception_row(run=self.running_run, order_suffix="RUN")
        failed_exc = self._create_exception_row(run=self.failed_run, order_suffix="FAIL")
        clean_row = self._create_clean_row(order_suffix="NR-LOOKUP")

        for exc_obj in (running_exc, failed_exc):
            with self.assertRaises(ExceptionWorkflowConflictError):
                start_exception_investigation(result_id=exc_obj.id, user=self.user_a)

        # Simulated PENDING run_status guard verification without violating PostgreSQL run constraint.
        pending_stub = SimpleNamespace(
            id=running_exc.id,
            reconciliation_run_id=self.running_run.id,
            reconciliation_run=SimpleNamespace(run_status="PENDING"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
        )
        with patch(
            "apps.exceptions.services.ReconciliationResult.objects.select_for_update"
        ) as select_mock:
            select_mock.return_value.select_related.return_value.filter.return_value.first.return_value = (
                pending_stub
            )
            with self.assertRaises(ExceptionWorkflowConflictError):
                start_exception_investigation(result_id=running_exc.id, user=self.user_a)

        nonexistent_id = 99999999
        for fn in (
            lambda: start_exception_investigation(result_id=nonexistent_id, user=self.user_a),
            lambda: update_exception_notes(
                result_id=nonexistent_id,
                user=self.user_a,
                investigation_notes="Missing",
            ),
            lambda: resolve_exception(
                result_id=nonexistent_id,
                user=self.user_a,
                resolution_notes="Missing",
            ),
            lambda: reopen_exception(
                result_id=nonexistent_id,
                user=self.user_a,
                reopen_reason="Missing",
            ),
            lambda: get_exception_detail(result_id=nonexistent_id, user=self.user_a),
            lambda: get_exception_audit_history(result_id=nonexistent_id, user=self.user_a),
            lambda: get_exception_detail(result_id=clean_row.id, user=self.user_a),
            lambda: get_exception_audit_history(result_id=clean_row.id, user=self.user_a),
        ):
            with self.assertRaises(NotFound):
                fn()

    def test_input_validation_boundaries_and_result_id_checks(self) -> None:
        """Enforce exact 2000-char limit without truncation, control-char rejection, and strict IDs."""
        open_exc = self._create_exception_row(order_suffix="VAL-OPEN")
        inv_exc = self._create_exception_row(
            order_suffix="VAL-INV",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        )
        res_exc = self._create_exception_row(
            order_suffix="VAL-RES",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
        )

        # Invalid text values on required transitions
        for bad_text in ("", "   \t\r\n  ", None, 12345, ["list"], "bad\x00null", "bad\x07bell", "bad\x7fdel"):
            with self.assertRaises(ValidationError):
                update_exception_notes(
                    result_id=inv_exc.id,
                    user=self.user_a,
                    investigation_notes=bad_text,
                )
            with self.assertRaises(ValidationError):
                resolve_exception(
                    result_id=inv_exc.id,
                    user=self.user_a,
                    resolution_notes=bad_text,
                )
            with self.assertRaises(ValidationError):
                reopen_exception(
                    result_id=res_exc.id,
                    user=self.user_a,
                    reopen_reason=bad_text,
                )

        # Invalid text on optional start_exception_investigation
        for bad_optional in (123, "bad\x00char"):
            with self.assertRaises(ValidationError):
                start_exception_investigation(
                    result_id=open_exc.id,
                    user=self.user_a,
                    investigation_notes=bad_optional,
                )

        # 2001 characters rejected cleanly
        overlong = "a" * (MAX_WORKFLOW_NOTE_LENGTH + 1)
        for fn in (
            lambda: start_exception_investigation(
                result_id=open_exc.id,
                user=self.user_a,
                investigation_notes=overlong,
            ),
            lambda: update_exception_notes(
                result_id=inv_exc.id,
                user=self.user_a,
                investigation_notes=overlong,
            ),
            lambda: resolve_exception(
                result_id=inv_exc.id,
                user=self.user_a,
                resolution_notes=overlong,
            ),
            lambda: reopen_exception(
                result_id=res_exc.id,
                user=self.user_a,
                reopen_reason=overlong,
            ),
        ):
            with self.assertRaises(ValidationError):
                fn()

        # Exactly 2000 characters accepted intact without truncation
        exact_notes = "N" * MAX_WORKFLOW_NOTE_LENGTH
        exact_res_notes = "R" * MAX_WORKFLOW_NOTE_LENGTH
        exact_reopen = "O" * MAX_WORKFLOW_NOTE_LENGTH

        started = start_exception_investigation(
            result_id=open_exc.id,
            user=self.user_a,
            investigation_notes=exact_notes,
        )
        self.assertEqual(len(started.investigation_notes), MAX_WORKFLOW_NOTE_LENGTH)
        self.assertEqual(started.investigation_notes, exact_notes)

        updated = update_exception_notes(
            result_id=open_exc.id,
            user=self.user_a,
            investigation_notes="U" * MAX_WORKFLOW_NOTE_LENGTH,
        )
        self.assertEqual(len(updated.investigation_notes), MAX_WORKFLOW_NOTE_LENGTH)

        resolved = resolve_exception(
            result_id=open_exc.id,
            user=self.user_b,
            resolution_notes=exact_res_notes,
        )
        self.assertEqual(resolved.resolution_notes, exact_res_notes)

        reopened = reopen_exception(
            result_id=open_exc.id,
            user=self.user_a,
            reopen_reason=exact_reopen,
        )
        self.assertEqual(reopened.reopen_reason, exact_reopen)

        latest_reopen_log = AuditLog.objects.filter(
            entity_type="RECONCILIATION_RESULT",
            entity_id=str(open_exc.id),
            action=AUDIT_ACTION_REOPENED,
        ).first()
        self.assertIsNotNone(latest_reopen_log)
        self.assertEqual(latest_reopen_log.metadata["reopen_reason"], exact_reopen)
        self.assertEqual(
            latest_reopen_log.metadata["previous_workflow_state"]["resolution_notes"],
            exact_res_notes,
        )

        # Invalid result_id values including bools
        for bad_id in (True, False, 0, -5, "1", None, 1.5):
            with self.assertRaises(ValidationError):
                get_exception_detail(result_id=bad_id, user=self.user_a)
            with self.assertRaises(ValidationError):
                get_exception_audit_history(result_id=bad_id, user=self.user_a)
            with self.assertRaises(ValidationError):
                start_exception_investigation(result_id=bad_id, user=self.user_a)

    def test_authorization_across_all_public_services(self) -> None:
        """Active ADMIN and FINANCE are allowed; VIEWER, inactive, anonymous, and None get 403."""
        open_exc = self._create_exception_row(order_suffix="AUTH-OPEN")
        inv_exc = self._create_exception_row(
            order_suffix="AUTH-INV",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        )
        res_exc = self._create_exception_row(
            order_suffix="AUTH-RES",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
        )

        # Allowed actors succeed
        self.assertGreaterEqual(get_exceptions_queryset(user=self.user_b).count(), 3)
        self.assertGreaterEqual(get_exceptions_queryset(user=self.user_a).count(), 3)
        detail_res, _ = get_exception_detail(result_id=open_exc.id, user=self.user_a)
        self.assertEqual(detail_res.id, open_exc.id)
        self.assertEqual(list(get_exception_audit_history(result_id=open_exc.id, user=self.user_b)), [])

        # Disallowed actors get PermissionDenied across all 7 public functions
        disallowed_actors = (
            self.viewer_user,
            self.inactive_admin,
            self.inactive_finance,
            AnonymousUser(),
            None,
        )
        for bad_user in disallowed_actors:
            for call in (
                lambda u=bad_user: get_exceptions_queryset(user=u),
                lambda u=bad_user: get_exception_detail(result_id=open_exc.id, user=u),
                lambda u=bad_user: get_exception_audit_history(result_id=open_exc.id, user=u),
                lambda u=bad_user: start_exception_investigation(
                    result_id=open_exc.id,
                    user=u,
                    investigation_notes="Blocked",
                ),
                lambda u=bad_user: update_exception_notes(
                    result_id=inv_exc.id,
                    user=u,
                    investigation_notes="Blocked",
                ),
                lambda u=bad_user: resolve_exception(
                    result_id=inv_exc.id,
                    user=u,
                    resolution_notes="Blocked",
                ),
                lambda u=bad_user: reopen_exception(
                    result_id=res_exc.id,
                    user=u,
                    reopen_reason="Blocked",
                ),
            ):
                with self.assertRaises(PermissionDenied):
                    call()

    def test_db_backed_actor_validation_and_role_change_across_all_services(self) -> None:
        """
        Reject unsaved, spoofed, inactive, and deleted actors across all 7 public services;
        confirm ADMIN -> FINANCE in DB remains authorized using the fresh DB role.
        """
        open_exc = self._create_exception_row(order_suffix="DBAUTH-OPEN")
        inv_exc = self._create_exception_row(
            order_suffix="DBAUTH-INV",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
            investigated_by=self.user_a,
            investigated_at=dj_timezone.now(),
        )
        res_exc = self._create_exception_row(
            order_suffix="DBAUTH-RES",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.user_a,
            investigated_at=dj_timezone.now(),
            resolved_by=self.user_a,
            resolved_at=dj_timezone.now(),
            resolution_notes="Resolved",
        )

        unsaved_admin = User(
            username="unsaved_exc_admin",
            email="unsaved_exc_admin@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_admin = SimpleNamespace(
            pk=self.user_b.pk,
            id=self.user_b.id,
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
            username="spoofed_exc_admin",
        )

        # Inactive stale DB actor
        deactivated_user = User.objects.create_user(
            username="exc_stale_deactivated",
            email="exc_stale_deactivated@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        stale_deactivated = User.objects.get(pk=deactivated_user.pk)
        User.objects.filter(pk=deactivated_user.pk).update(is_active=False)

        # Deleted stale DB actor
        deleted_user = User.objects.create_user(
            username="exc_stale_deleted",
            email="exc_stale_deleted@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_deleted = User.objects.get(pk=deleted_user.pk)
        deleted_user.delete()

        for bad_actor in (
            unsaved_admin,
            spoofed_admin,
            stale_deactivated,
            stale_deleted,
        ):
            for call in (
                lambda u=bad_actor: get_exceptions_queryset(user=u),
                lambda u=bad_actor: get_exception_detail(result_id=open_exc.id, user=u),
                lambda u=bad_actor: get_exception_audit_history(result_id=open_exc.id, user=u),
                lambda u=bad_actor: start_exception_investigation(
                    result_id=open_exc.id,
                    user=u,
                    investigation_notes="Blocked",
                ),
                lambda u=bad_actor: update_exception_notes(
                    result_id=inv_exc.id,
                    user=u,
                    investigation_notes="Blocked",
                ),
                lambda u=bad_actor: resolve_exception(
                    result_id=inv_exc.id,
                    user=u,
                    resolution_notes="Blocked",
                ),
                lambda u=bad_actor: reopen_exception(
                    result_id=res_exc.id,
                    user=u,
                    reopen_reason="Blocked",
                ),
            ):
                with self.assertRaises(PermissionDenied):
                    call()

        open_exc.refresh_from_db()
        inv_exc.refresh_from_db()
        res_exc.refresh_from_db()
        self.assertEqual(open_exc.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(inv_exc.review_status, ReconciliationResult.ReviewStatus.INVESTIGATING)
        self.assertEqual(inv_exc.investigation_notes, "Initial review")
        self.assertEqual(res_exc.review_status, ReconciliationResult.ReviewStatus.RESOLVED)
        self.assertEqual(
            AuditLog.objects.filter(
                entity_type="RECONCILIATION_RESULT",
                entity_id__in=[str(open_exc.id), str(inv_exc.id), str(res_exc.id)],
            ).count(),
            0,
        )

        # Real DB constraint users_valid_role permits only ADMIN and FINANCE, both allowed here.
        # Verify an ADMIN changed in DB to FINANCE remains authorized across all 7 public services
        # and that fresh DB role information (FINANCE) is attached rather than stale ADMIN.
        changing_admin = User.objects.create_user(
            username="exc_role_changed_admin",
            email="exc_role_changed_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_admin_ref = User.objects.get(pk=changing_admin.pk)
        self.assertEqual(stale_admin_ref.role, User.Role.ADMIN)
        User.objects.filter(pk=changing_admin.pk).update(role=User.Role.FINANCE)

        self.assertGreaterEqual(get_exceptions_queryset(user=stale_admin_ref).count(), 3)
        detail_obj, _ = get_exception_detail(result_id=open_exc.id, user=stale_admin_ref)
        self.assertEqual(detail_obj.id, open_exc.id)
        self.assertEqual(list(get_exception_audit_history(result_id=open_exc.id, user=stale_admin_ref)), [])

        flow_exc = self._create_exception_row(order_suffix="ROLE-CHG-FLOW")
        started = start_exception_investigation(
            result_id=flow_exc.id,
            user=stale_admin_ref,
            investigation_notes="Authorized after ADMIN -> FINANCE",
        )
        self.assertEqual(started.investigated_by.role, User.Role.FINANCE)
        update_exception_notes(
            result_id=flow_exc.id,
            user=stale_admin_ref,
            investigation_notes="Notes updated after ADMIN -> FINANCE",
        )
        resolved = resolve_exception(
            result_id=flow_exc.id,
            user=stale_admin_ref,
            resolution_notes="Resolved after ADMIN -> FINANCE",
        )
        self.assertEqual(resolved.resolved_by.role, User.Role.FINANCE)
        reopened = reopen_exception(
            result_id=flow_exc.id,
            user=stale_admin_ref,
            reopen_reason="Reopened after ADMIN -> FINANCE",
        )
        self.assertEqual(reopened.reopened_by.role, User.Role.FINANCE)

    def test_workflow_mutations_use_fresh_db_actor_for_fks_descriptions_and_metadata(self) -> None:
        """All 4 exception mutations attribute FKs, fresh DB role/username, metadata, and AuditLog."""
        exc = self._create_exception_row(order_suffix="FRESH-ACTOR")
        stale_actor = User.objects.get(pk=self.user_b.pk)
        old_username = stale_actor.username
        self.assertEqual(stale_actor.role, User.Role.ADMIN)
        new_username = "exc_admin_b_renamed"
        User.objects.filter(pk=self.user_b.pk).update(
            username=new_username,
            role=User.Role.FINANCE,
        )

        # 1. start_exception_investigation
        started = start_exception_investigation(
            result_id=exc.id,
            user=stale_actor,
            investigation_notes="Step 1 start",
        )
        self.assertEqual(started.investigated_by_id, self.user_b.id)
        self.assertEqual(started.investigated_by.role, User.Role.FINANCE)
        start_log = AuditLog.objects.get(
            action=AUDIT_ACTION_INVESTIGATION_STARTED,
            entity_id=str(exc.id),
        )
        self.assertEqual(start_log.user_id, self.user_b.id)
        self.assertEqual(start_log.user.role, User.Role.FINANCE)
        self.assertIn(new_username, start_log.description)
        self.assertNotIn(f"'{old_username}'", start_log.description)
        self.assertEqual(start_log.metadata["investigated_by_id"], self.user_b.id)

        # 2. update_exception_notes
        update_exception_notes(
            result_id=exc.id,
            user=stale_actor,
            investigation_notes="Step 2 update",
        )
        notes_log = AuditLog.objects.get(
            action=AUDIT_ACTION_NOTES_UPDATED,
            entity_id=str(exc.id),
        )
        self.assertEqual(notes_log.user_id, self.user_b.id)
        self.assertEqual(notes_log.user.role, User.Role.FINANCE)
        self.assertIn(new_username, notes_log.description)
        self.assertNotIn(f"'{old_username}'", notes_log.description)
        self.assertEqual(notes_log.metadata["updated_by_id"], self.user_b.id)

        # 3. resolve_exception
        resolved = resolve_exception(
            result_id=exc.id,
            user=stale_actor,
            resolution_notes="Step 3 resolve",
        )
        self.assertEqual(resolved.resolved_by_id, self.user_b.id)
        self.assertEqual(resolved.resolved_by.role, User.Role.FINANCE)
        resolve_log = AuditLog.objects.get(
            action=AUDIT_ACTION_RESOLVED,
            entity_id=str(exc.id),
        )
        self.assertEqual(resolve_log.user_id, self.user_b.id)
        self.assertEqual(resolve_log.user.role, User.Role.FINANCE)
        self.assertIn(new_username, resolve_log.description)
        self.assertNotIn(f"'{old_username}'", resolve_log.description)
        self.assertEqual(resolve_log.metadata["resolved_by_id"], self.user_b.id)

        # 4. reopen_exception
        reopened = reopen_exception(
            result_id=exc.id,
            user=stale_actor,
            reopen_reason="Step 4 reopen",
        )
        self.assertEqual(reopened.reopened_by_id, self.user_b.id)
        self.assertEqual(reopened.reopened_by.role, User.Role.FINANCE)
        reopen_log = AuditLog.objects.get(
            action=AUDIT_ACTION_REOPENED,
            entity_id=str(exc.id),
        )
        self.assertEqual(reopen_log.user_id, self.user_b.id)
        self.assertEqual(reopen_log.user.role, User.Role.FINANCE)
        self.assertIn(new_username, reopen_log.description)
        self.assertNotIn(f"'{old_username}'", reopen_log.description)
        self.assertEqual(reopen_log.metadata["reopened_by_id"], self.user_b.id)

    def test_audit_log_failure_rolls_back_all_transitions(self) -> None:
        """Failure in record_audit_log rolls back ReconciliationResult mutations cleanly."""
        open_exc = self._create_exception_row(order_suffix="RB-OPEN")
        inv_exc = self._create_exception_row(
            order_suffix="RB-INV",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        )
        res_exc = self._create_exception_row(
            order_suffix="RB-RES",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
        )

        with patch(
            "apps.exceptions.services.record_audit_log",
            side_effect=RuntimeError("Simulated AuditLog failure"),
        ):
            with self.assertRaises(RuntimeError):
                start_exception_investigation(
                    result_id=open_exc.id,
                    user=self.user_a,
                    investigation_notes="Should roll back",
                )
            with self.assertRaises(RuntimeError):
                update_exception_notes(
                    result_id=inv_exc.id,
                    user=self.user_a,
                    investigation_notes="Should roll back update",
                )
            with self.assertRaises(RuntimeError):
                resolve_exception(
                    result_id=inv_exc.id,
                    user=self.user_b,
                    resolution_notes="Should roll back resolve",
                )
            with self.assertRaises(RuntimeError):
                reopen_exception(
                    result_id=res_exc.id,
                    user=self.user_b,
                    reopen_reason="Should roll back reopen",
                )

        open_exc.refresh_from_db()
        inv_exc.refresh_from_db()
        res_exc.refresh_from_db()

        self.assertEqual(open_exc.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(open_exc.investigation_notes, "")
        self.assertIsNone(open_exc.investigated_by_id)

        self.assertEqual(inv_exc.review_status, ReconciliationResult.ReviewStatus.INVESTIGATING)
        self.assertEqual(inv_exc.investigation_notes, "Initial review")
        self.assertIsNone(inv_exc.resolved_by_id)

        self.assertEqual(res_exc.review_status, ReconciliationResult.ReviewStatus.RESOLVED)
        self.assertIsNone(res_exc.reopened_by_id)
        self.assertEqual(
            AuditLog.objects.filter(entity_type="RECONCILIATION_RESULT").count(),
            0,
        )

    def test_multi_cycle_chronological_audit_history_reconstruction(self) -> None:
        """Full User A -> B -> C multi-cycle flow preserves all events and 9-field overwrite snapshots."""
        exc = self._create_exception_row(order_suffix="MULTI-CYCLE")

        # 1. User A starts investigation
        step1_res = start_exception_investigation(
            result_id=exc.id,
            user=self.user_a,
            investigation_notes="Cycle 1 initial assessment.",
        )
        cycle1_investigated_at = step1_res.investigated_at.isoformat()

        # 2. User A updates notes
        update_exception_notes(
            result_id=exc.id,
            user=self.user_a,
            investigation_notes="Cycle 1 interim note after gateway log check.",
        )

        # 3. User A updates notes again with exact 2000-character text (no silent truncation)
        long_cycle1_note = "C1-" + ("x" * (MAX_WORKFLOW_NOTE_LENGTH - 3))
        update_exception_notes(
            result_id=exc.id,
            user=self.user_a,
            investigation_notes=long_cycle1_note,
        )

        # 4. User A resolves
        step4_res = resolve_exception(
            result_id=exc.id,
            user=self.user_a,
            resolution_notes="Cycle 1 resolved as timing variance.",
        )
        cycle1_resolved_at = step4_res.resolved_at.isoformat()

        # 5. User B reopens
        step5_res = reopen_exception(
            result_id=exc.id,
            user=self.user_b,
            reopen_reason="Cycle 1 variance persisted on next bank statement.",
        )
        cycle1_reopened_at = step5_res.reopened_at.isoformat()

        # 6. User C starts Cycle 2 investigation (overwrites current investigation columns)
        start_exception_investigation(
            result_id=exc.id,
            user=self.user_c,
            investigation_notes="Cycle 2 fresh investigation started.",
        )

        # 7. User C updates notes
        update_exception_notes(
            result_id=exc.id,
            user=self.user_c,
            investigation_notes="Cycle 2 verified reversal entry.",
        )

        # 8. User C resolves
        resolve_exception(
            result_id=exc.id,
            user=self.user_c,
            resolution_notes="Cycle 2 permanently resolved via bank adjustment.",
        )

        events = list(get_exception_audit_history(result_id=exc.id, user=self.user_b))
        self.assertEqual(len(events), 8)

        expected_actions_and_actors = [
            (AUDIT_ACTION_INVESTIGATION_STARTED, self.user_a.id),
            (AUDIT_ACTION_NOTES_UPDATED, self.user_a.id),
            (AUDIT_ACTION_NOTES_UPDATED, self.user_a.id),
            (AUDIT_ACTION_RESOLVED, self.user_a.id),
            (AUDIT_ACTION_REOPENED, self.user_b.id),
            (AUDIT_ACTION_INVESTIGATION_STARTED, self.user_c.id),
            (AUDIT_ACTION_NOTES_UPDATED, self.user_c.id),
            (AUDIT_ACTION_RESOLVED, self.user_c.id),
        ]
        self.assertEqual(
            [(e.action, e.user_id) for e in events],
            expected_actions_and_actors,
        )
        for earlier, later in zip(events, events[1:]):
            self.assertLessEqual((earlier.created_at, earlier.id), (later.created_at, later.id))

        # Cycle 1 2000-char notes preserved in event 3 & event 4 & previous snapshot of event 6
        self.assertEqual(events[2].metadata["investigation_notes"], long_cycle1_note)
        self.assertEqual(
            events[2].metadata["previous_investigation_notes"],
            "Cycle 1 interim note after gateway log check.",
        )

        # Event 6 (Cycle 2 investigation start by User C) preserves complete 9-field prior snapshot
        prev_state = events[5].metadata["previous_workflow_state"]
        self.assertEqual(
            prev_state,
            {
                "investigation_notes": long_cycle1_note,
                "investigated_by_id": self.user_a.id,
                "investigated_at": cycle1_investigated_at,
                "resolution_notes": "Cycle 1 resolved as timing variance.",
                "resolved_by_id": self.user_a.id,
                "resolved_at": cycle1_resolved_at,
                "reopen_reason": "Cycle 1 variance persisted on next bank statement.",
                "reopened_by_id": self.user_b.id,
                "reopened_at": cycle1_reopened_at,
            },
        )
        self.assertEqual(
            events[7].metadata["resolution_notes"],
            "Cycle 2 permanently resolved via bank adjustment.",
        )


class ExceptionConcurrencyTests(TransactionTestCase):
    """Real two-connection PostgreSQL row-locking and contention tests for exception services."""

    def setUp(self) -> None:
        self.user_a = User.objects.create_user(
            username="conc_finance_a",
            email="conc_finance_a@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.user_b = User.objects.create_user(
            username="conc_admin_b",
            email="conc_admin_b@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"conc-run").hexdigest(),
            total_records=1,
            matched_count=0,
            mismatched_count=1,
            triggered_by=self.user_b,
            completed_at=dj_timezone.now(),
        )

    def _create_exception_row(
        self,
        *,
        order_suffix: str,
        review_status: str = ReconciliationResult.ReviewStatus.OPEN,
    ) -> ReconciliationResult:
        now = dj_timezone.now()
        extra = {}
        if review_status == ReconciliationResult.ReviewStatus.INVESTIGATING:
            extra = {
                "investigated_by": self.user_a,
                "investigated_at": now,
                "investigation_notes": "Concurrent baseline investigation",
            }
        return ReconciliationResult.objects.create(
            reconciliation_run=self.run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id=f"ORD-CONC-{order_suffix}",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            review_status=review_status,
            **extra,
        )

    @override_settings(EXCEPTION_LOCK_TIMEOUT_MS=150)
    def test_concurrent_row_lock_raises_55p03_409_without_advisory_lock(self) -> None:
        """PostgreSQL FOR UPDATE contention times out with SQLSTATE 55P03 -> 409 without advisory lock."""
        exc = self._create_exception_row(order_suffix="LOCK-55P03")

        second_conn = connections.create_connection("default")
        try:
            second_conn.ensure_connection()
            second_conn.set_autocommit(False)
            with second_conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM reconciliation_results WHERE id = %s FOR UPDATE",
                    [exc.id],
                )
                row = cursor.fetchone()
                self.assertEqual(row[0], exc.id)

            with patch("apps.reconciliation.locking.reconciliation_advisory_lock") as adv_mock:
                with self.assertRaises(ExceptionWorkflowConflictError) as ctx:
                    start_exception_investigation(
                        result_id=exc.id,
                        user=self.user_a,
                        investigation_notes="Blocked by second connection",
                    )
                adv_mock.assert_not_called()
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            second_conn.rollback()
            second_conn.close()

        exc.refresh_from_db()
        self.assertEqual(exc.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(AuditLog.objects.filter(entity_id=str(exc.id)).count(), 0)
        self.assertEqual(_count_held_reconciliation_advisory_locks(), 0)

    def test_unrelated_operational_error_propagates_unchanged(self) -> None:
        """Non-55P03 OperationalError propagates unchanged instead of becoming 409."""
        exc = self._create_exception_row(order_suffix="NON-55P03")

        with patch(
            "apps.exceptions.services.ReconciliationResult.objects.select_for_update",
            side_effect=OperationalError("Simulated DB socket drop"),
        ):
            with self.assertRaises(OperationalError):
                start_exception_investigation(result_id=exc.id, user=self.user_a)

    @override_settings(EXCEPTION_LOCK_TIMEOUT_MS=3000)
    def test_sequential_competing_transitions_no_silent_overwrite(self) -> None:
        """When first transaction resolves and commits, second sees RESOLVED post-lock and returns 409."""
        exc = self._create_exception_row(
            order_suffix="RACE",
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        )

        # Hold FOR UPDATE on second_conn, start competing resolve thread on default worker connection,
        # resolve and commit inside second_conn pattern? Better: thread 1 performs resolve inside atomic
        # holding lock until barrier releases, while thread 2 blocks briefly on FOR UPDATE, then wakes
        # and reads committed RESOLVED state -> raises 409!
        lock_acquired = threading.Event()
        release_thread_1 = threading.Event()
        thread1_outcome: list[BaseException | ReconciliationResult] = []
        thread2_outcome: list[BaseException | ReconciliationResult] = []

        def _worker_1() -> None:
            close_old_connections()
            try:
                from django.db import transaction

                with transaction.atomic():
                    locked = ReconciliationResult.objects.select_for_update(of=("self",)).get(
                        pk=exc.id
                    )
                    lock_acquired.set()
                    release_thread_1.wait(timeout=5)
                    now = dj_timezone.now()
                    locked.review_status = ReconciliationResult.ReviewStatus.RESOLVED
                    locked.resolution_notes = "First committer wins resolution."
                    locked.resolved_by = self.user_a
                    locked.resolved_at = now
                    locked.save(
                        update_fields=[
                            "review_status",
                            "resolution_notes",
                            "resolved_by",
                            "resolved_at",
                        ]
                    )
                thread1_outcome.append(locked)
            except BaseException as err:  # noqa: BLE001
                thread1_outcome.append(err)
            finally:
                connections.close_all()

        def _worker_2() -> None:
            close_old_connections()
            try:
                res = resolve_exception(
                    result_id=exc.id,
                    user=self.user_b,
                    resolution_notes="Second committer should fail 409.",
                )
                thread2_outcome.append(res)
            except BaseException as err:  # noqa: BLE001
                thread2_outcome.append(err)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=_worker_1)
        t1.start()
        self.assertTrue(lock_acquired.wait(timeout=5))

        t2 = threading.Thread(target=_worker_2)
        t2.start()
        # Give Thread 2 a brief moment to enter FOR UPDATE wait, then commit Thread 1 within 3000ms.
        threading.Event().wait(0.2)
        release_thread_1.set()

        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertIsInstance(thread1_outcome[0], ReconciliationResult)
        self.assertIsInstance(thread2_outcome[0], ExceptionWorkflowConflictError)
        self.assertEqual(thread2_outcome[0].status_code, 409)

        exc.refresh_from_db()
        self.assertEqual(exc.review_status, ReconciliationResult.ReviewStatus.RESOLVED)
        self.assertEqual(exc.resolution_notes, "First committer wins resolution.")
        self.assertEqual(exc.resolved_by_id, self.user_a.id)

    @override_settings(EXCEPTION_LOCK_TIMEOUT_MS=150)
    def test_actor_row_lock_timeout_raises_55p03_409_without_side_effects(self) -> None:
        """Concurrent FOR UPDATE lock on the acting user's row triggers SQLSTATE 55P03 -> 409."""
        exc = self._create_exception_row(order_suffix="ACTOR-LOCK-55P03")

        second_conn = connections.create_connection("default")
        try:
            second_conn.ensure_connection()
            second_conn.set_autocommit(False)
            with second_conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM users WHERE id = %s FOR UPDATE",
                    [self.user_a.id],
                )
                row = cursor.fetchone()
                self.assertEqual(row[0], self.user_a.id)

            with self.assertRaises(ExceptionWorkflowConflictError) as ctx:
                start_exception_investigation(
                    result_id=exc.id,
                    user=self.user_a,
                    investigation_notes="Actor lock timeout test",
                )
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            second_conn.rollback()
            second_conn.close()

        exc.refresh_from_db()
        self.assertEqual(exc.review_status, ReconciliationResult.ReviewStatus.OPEN)
        self.assertEqual(AuditLog.objects.filter(entity_id=str(exc.id)).count(), 0)


class ExceptionQueryAndFilterTests(TransactionTestCase):
    """Tests for strict filters, exact JSONB reasons, verified txn IDs, details, and query counts."""

    def setUp(self) -> None:
        self.dt = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        self.finance = User.objects.create_user(
            username="qry_finance",
            email="qry_finance@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.admin = User.objects.create_user(
            username="qry_admin",
            email="qry_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="qry_bus.csv",
            file_hash=hashlib.sha256(b"qry-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=3,
            successful_records=3,
            failed_records=0,
        )
        self.gw_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="qry_gw.csv",
            file_hash=hashlib.sha256(b"qry-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=3,
            successful_records=3,
            failed_records=0,
        )
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="qry_bank.csv",
            file_hash=hashlib.sha256(b"qry-bank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=1,
            failed_records=1,
        )

        self.bus_txn_1 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-QRY-101",
            order_id="ORD-QRY-101",
            amount=Decimal("250.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=self.bus_batch,
            created_by=self.finance,
        )
        self.gw_txn_1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-QRY-101",
            order_id="ORD-QRY-101",
            amount=Decimal("240.00"),
            currency="USD",
            payment_status="PENDING",
            transaction_date=self.dt,
            import_batch=self.gw_batch,
            created_by=self.finance,
        )
        self.bus_txn_2 = BusinessTransaction.objects.create(
            business_transaction_id="BUS-QRY-102",
            order_id="ORD-QRY-102",
            amount=Decimal("500.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=self.bus_batch,
            created_by=self.finance,
        )
        self.gw_txn_2 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-QRY-102",
            order_id="ORD-QRY-102",
            amount=Decimal("500.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=self.gw_batch,
            created_by=self.finance,
        )
        self.settlement_1 = BankSettlement.objects.create(
            settlement_reference="STL-QRY-900",
            settlement_date=date(2026, 11, 29),
            currency="INR",
            gross_amount=Decimal("1000.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("1000.00"),
            import_batch=self.bank_batch,
            created_by=self.finance,
        )
        self.stl_item_1 = BankSettlementItem.objects.create(
            settlement=self.settlement_1,
            gateway_transaction=self.gw_txn_2,
            item_amount=Decimal("500.00"),
            row_number=2,
        )

        snapshot_scope = {
            "business_batch_ids": [self.bus_batch.id],
            "gateway_batch_ids": [self.gw_batch.id],
            "bank_batch_ids": [self.bank_batch.id],
            "business_transaction_ids": [self.bus_txn_1.id, self.bus_txn_2.id],
            "gateway_transaction_ids": [self.gw_txn_1.id, self.gw_txn_2.id],
            "bank_settlement_ids": [self.settlement_1.id],
            "bank_settlement_item_ids": [self.stl_item_1.id],
        }
        self.run1 = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"qry-run-1").hexdigest(),
            snapshot_scope=snapshot_scope,
            total_records=4,
            matched_count=1,
            mismatched_count=3,
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )
        self.run2 = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"qry-run-2").hexdigest(),
            snapshot_scope=snapshot_scope,
            total_records=1,
            matched_count=0,
            mismatched_count=1,
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )

        now = dj_timezone.now()
        self.clean_row = ReconciliationResult.objects.create(
            reconciliation_run=self.run1,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-QRY-CLEAN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_currency="INR",
            gateway_currency="INR",
            settlement_currency="INR",
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
            has_partial_bank_import_warning=False,
            mismatch_reasons=[],
        )

        self.exc_open = ReconciliationResult.objects.create(
            reconciliation_run=self.run1,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-QRY-101",
            business_transaction=self.bus_txn_1,
            gateway_transaction=self.gw_txn_1,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.CURRENCY_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("250.00"),
            business_currency="INR",
            gateway_amount=Decimal("240.00"),
            gateway_currency="USD",
            settlement_currency=None,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            has_partial_bank_import_warning=False,
            mismatch_reasons=[
                "Currency mismatch between business (INR) and gateway (USD).",
                "Payment status mismatch between business (SUCCESS) and gateway (PENDING).",
            ],
        )

        self.exc_inv = ReconciliationResult.objects.create(
            reconciliation_run=self.run1,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-QRY-102",
            business_transaction=self.bus_txn_2,
            gateway_transaction=self.gw_txn_2,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.MISSING_FROM_SETTLEMENT,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            business_amount=Decimal("500.00"),
            business_currency="USD",
            gateway_amount=Decimal("500.00"),
            gateway_currency="USD",
            settlement_currency=None,
            review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
            has_partial_bank_import_warning=True,
            mismatch_reasons=[
                "Successful gateway transaction is missing from all eligible bank settlements.",
                "One or more participating bank settlement import batches had failed rows.",
            ],
            investigation_notes="Checking partial bank import",
            investigated_by=self.finance,
            investigated_at=now,
        )

        self.exc_stl_resolved = ReconciliationResult.objects.create(
            reconciliation_run=self.run2,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            order_id=None,
            bank_settlement=self.settlement_1,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_item_amount=Decimal("500.00"),
            settlement_currency="INR",
            stage2_amount_difference=Decimal("500.00"),
            amount_difference=Decimal("500.00"),
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            has_partial_bank_import_warning=True,
            mismatch_reasons=["Settlement item found for non-SUCCESS gateway transaction"],
            investigation_notes="Verified settlement batch",
            investigated_by=self.finance,
            investigated_at=now,
            resolution_notes="Confirmed bank payout variance.",
            resolved_by=self.admin,
            resolved_at=now,
        )

    def test_all_filters_exact_jsonb_reasons_verified_txn_ids_and_rejections(self) -> None:
        """All 15 filters work accurately; NOT_REQUIRED and invalid filters are rejected cleanly."""
        # Default list excludes NOT_REQUIRED
        all_exceptions = list(get_exceptions_queryset(user=self.admin))
        self.assertEqual(
            [r.id for r in all_exceptions],
            [self.exc_open.id, self.exc_inv.id, self.exc_stl_resolved.id],
        )

        # Single filters
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, reconciliation_run=self.run2.id)],
            [self.exc_stl_resolved.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, review_status="investigating")],
            [self.exc_inv.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, record_type="SETTLEMENT_GROSS")],
            [self.exc_stl_resolved.id],
        )
        self.assertEqual(
            [
                r.id
                for r in get_exceptions_queryset(
                    user=self.admin,
                    payment_match_status="CURRENCY_MISMATCH",
                )
            ],
            [self.exc_open.id],
        )
        self.assertEqual(
            [
                r.id
                for r in get_exceptions_queryset(
                    user=self.admin,
                    settlement_match_status="MISSING_FROM_SETTLEMENT",
                )
            ],
            [self.exc_inv.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, comparison_stage="PAYMENT")],
            [self.exc_open.id],
        )

        # Partial import warning boolean true & false
        self.assertEqual(
            [
                r.id
                for r in get_exceptions_queryset(
                    user=self.admin,
                    has_partial_bank_import_warning="true",
                )
            ],
            [self.exc_inv.id, self.exc_stl_resolved.id],
        )
        self.assertEqual(
            [
                r.id
                for r in get_exceptions_queryset(
                    user=self.admin,
                    has_partial_bank_import_warning="false",
                )
            ],
            [self.exc_open.id],
        )

        # Explicit currencies & NULL
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, business_currency="INR")],
            [self.exc_open.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, gateway_currency="USD")],
            [self.exc_open.id, self.exc_inv.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, settlement_currency="NULL")],
            [self.exc_open.id, self.exc_inv.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, settlement_currency="INR")],
            [self.exc_stl_resolved.id],
        )

        # Actor filters
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, investigated_by=self.finance.id)],
            [self.exc_inv.id, self.exc_stl_resolved.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, resolved_by=self.admin.id)],
            [self.exc_stl_resolved.id],
        )

        # Exact order_id filter
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, order_id=" ORD-QRY-101 ")],
            [self.exc_open.id],
        )

        # Verified transaction_id search across all three fields
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, transaction_id="BUS-QRY-101")],
            [self.exc_open.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, transaction_id="GW-QRY-102")],
            [self.exc_inv.id],
        )
        self.assertEqual(
            [r.id for r in get_exceptions_queryset(user=self.admin, transaction_id="STL-QRY-900")],
            [self.exc_stl_resolved.id],
        )

        # Exact JSONB mismatch_reason membership (no substring or case-insensitive match)
        self.assertEqual(
            [
                r.id
                for r in get_exceptions_queryset(
                    user=self.admin,
                    mismatch_reason="Payment status mismatch between business (SUCCESS) and gateway (PENDING).",
                )
            ],
            [self.exc_open.id],
        )
        self.assertEqual(
            [
                r.id
                for r in get_exceptions_queryset(
                    user=self.admin,
                    mismatch_reason="Settlement item found for non-SUCCESS gateway transaction",
                )
            ],
            [self.exc_stl_resolved.id],
        )
        # Partial substring must return empty
        self.assertEqual(
            list(
                get_exceptions_queryset(
                    user=self.admin,
                    mismatch_reason="non-SUCCESS gateway",
                )
            ),
            [],
        )
        # Wrong casing must return empty under exact JSONB element comparison
        self.assertEqual(
            list(
                get_exceptions_queryset(
                    user=self.admin,
                    mismatch_reason="settlement item found for non-success gateway transaction",
                )
            ),
            [],
        )

        # Reject invalid filters & disallowed parameters with ValidationError (400)
        invalid_filter_calls = [
            lambda: get_exceptions_queryset(user=self.admin, review_status="NOT_REQUIRED"),
            lambda: get_exceptions_queryset(user=self.admin, currency="INR"),
            lambda: get_exceptions_queryset(
                user=self.admin,
                has_partial_bank_import_warning="yes",
            ),
            lambda: get_exceptions_queryset(user=self.admin, reconciliation_run="-1"),
            lambda: get_exceptions_queryset(user=self.admin, investigated_by=True),
            lambda: get_exceptions_queryset(user=self.admin, resolved_by="0"),
            lambda: get_exceptions_queryset(user=self.admin, mismatch_reason="   "),
            lambda: get_exceptions_queryset(user=self.admin, mismatch_reason=123),
            lambda: get_exceptions_queryset(user=self.admin, mismatch_reason="bad\nreason"),
            lambda: get_exceptions_queryset(user=self.admin, mismatch_reason="m" * 1001),
            lambda: get_exceptions_queryset(user=self.admin, transaction_id="bad\x00id"),
            lambda: get_exceptions_queryset(user=self.admin, order_id="   "),
        ]
        for bad_call in invalid_filter_calls:
            with self.assertRaises(ValidationError):
                bad_call()

    def test_query_count_bounded_without_n_plus_one(self) -> None:
        """Exception list, detail prefetch, and audit history stay bounded without N+1 queries."""
        # Create several additional exceptions and audit events to verify O(1) query count scaling.
        extra_rows = [
            ReconciliationResult(
                reconciliation_run=self.run1,
                record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                order_id=f"ORD-NPLUS-{idx}",
                payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
                review_status=ReconciliationResult.ReviewStatus.OPEN,
                mismatch_reasons=["Scale test reason"],
            )
            for idx in range(6)
        ]
        ReconciliationResult.objects.bulk_create(extra_rows)

        # 1 DB actor-validation query + 1 full exception list query = 2 queries regardless of row count.
        with self.assertNumQueries(2):
            rows = list(get_exceptions_queryset(user=self.admin))
            _ = [
                (
                    row.reconciliation_run.run_status,
                    row.business_transaction.business_transaction_id
                    if row.business_transaction
                    else None,
                    row.gateway_transaction.gateway_transaction_id
                    if row.gateway_transaction
                    else None,
                    row.bank_settlement.settlement_reference if row.bank_settlement else None,
                    row.investigated_by.username if row.investigated_by else None,
                    row.resolved_by.username if row.resolved_by else None,
                    row.reopened_by.username if row.reopened_by else None,
                )
                for row in rows
            ]
        self.assertGreaterEqual(len(rows), 9)

        # Seed multiple AuditLog entries for self.exc_stl_resolved via workflow transitions on a fresh exception
        detail_exc = self.exc_open
        start_exception_investigation(
            result_id=detail_exc.id,
            user=self.finance,
            investigation_notes="Note 1",
        )
        update_exception_notes(
            result_id=detail_exc.id,
            user=self.admin,
            investigation_notes="Note 2",
        )
        resolve_exception(
            result_id=detail_exc.id,
            user=self.admin,
            resolution_notes="Resolved for query test",
        )

        # Detail query:
        # 1: DB actor validation,
        # 2: main result with select_related joins,
        # 3: prefetched settlement_items (only non-null FK prefetch executes),
        # 4: chronological audit history with select_related("user") = 4 queries total.
        with self.assertNumQueries(4):
            detail_obj, history = get_exception_detail(
                result_id=self.exc_inv.id,
                user=self.admin,
            )
            _ = [
                item.settlement.settlement_reference
                for item in detail_obj.gateway_transaction.settlement_items.all()
            ]
            _ = [(ev.action, ev.user.username if ev.user else None) for ev in history]

        with self.assertNumQueries(4):
            stl_detail_obj, stl_history = get_exception_detail(
                result_id=self.exc_stl_resolved.id,
                user=self.admin,
            )
            _ = [
                item.gateway_transaction.gateway_transaction_id
                for item in stl_detail_obj.bank_settlement.items.all()
            ]
            _ = [(ev.action, ev.user.username if ev.user else None) for ev in stl_history]

        # Standalone audit history query: 1 DB actor check + 1 exists check + 1 select_related("user") query = 3 queries
        with self.assertNumQueries(3):
            history_qs = get_exception_audit_history(result_id=detail_exc.id, user=self.admin)
            events = list(history_qs)
            _ = [(ev.action, ev.user.username if ev.user else None) for ev in events]
        self.assertEqual(len(events), 3)


class ExceptionAPITests(APITransactionTestCase):
    """Phase 7 Step 3 API tests for exception endpoints, pagination, filters, RBAC, and N+1 safety."""

    def setUp(self) -> None:
        self.dt = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        self.admin = User.objects.create_user(
            username="api_exc_admin",
            email="api_exc_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        self.finance = User.objects.create_user(
            username="api_exc_finance",
            email="api_exc_finance@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_finance = User.objects.create_user(
            username="api_exc_inactive",
            email="api_exc_inactive@example.com",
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

        self.list_url = reverse("exception-list")

        self.bus_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="api_exc_bus.csv",
            file_hash=hashlib.sha256(b"api-exc-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=2,
            failed_records=0,
        )
        self.gw_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="api_exc_gw.csv",
            file_hash=hashlib.sha256(b"api-exc-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=2,
            failed_records=0,
        )
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="api_exc_bank.csv",
            file_hash=hashlib.sha256(b"api-exc-bank").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=2,
            successful_records=1,
            failed_records=1,
        )

        self.bus_txn = BusinessTransaction.objects.create(
            business_transaction_id="BUS-API-EXC-1",
            order_id="ORD-API-EXC-1",
            amount=Decimal("300.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.dt,
            import_batch=self.bus_batch,
            created_by=self.finance,
        )
        self.gw_txn = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-API-EXC-1",
            order_id="ORD-API-EXC-1",
            amount=Decimal("280.00"),
            currency="USD",
            payment_status="PENDING",
            transaction_date=self.dt,
            import_batch=self.gw_batch,
            created_by=self.finance,
        )
        self.settlement = BankSettlement.objects.create(
            settlement_reference="STL-API-EXC-1",
            settlement_date=date(2026, 11, 30),
            currency="INR",
            gross_amount=Decimal("500.00"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("500.00"),
            import_batch=self.bank_batch,
            created_by=self.finance,
        )
        self.stl_item = BankSettlementItem.objects.create(
            settlement=self.settlement,
            gateway_transaction=self.gw_txn,
            item_amount=Decimal("280.00"),
            row_number=2,
        )

        snapshot_scope = {
            "business_batch_ids": [self.bus_batch.id],
            "gateway_batch_ids": [self.gw_batch.id],
            "bank_batch_ids": [self.bank_batch.id],
            "business_transaction_ids": [self.bus_txn.id],
            "gateway_transaction_ids": [self.gw_txn.id],
            "bank_settlement_ids": [self.settlement.id],
            "bank_settlement_item_ids": [self.stl_item.id],
        }
        self.completed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"api-exc-completed").hexdigest(),
            snapshot_scope=snapshot_scope,
            total_records=3,
            matched_count=1,
            mismatched_count=2,
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )
        self.running_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.RUNNING,
            scope_hash=hashlib.sha256(b"api-exc-running").hexdigest(),
            snapshot_scope=snapshot_scope,
            total_records=0,
            matched_count=0,
            mismatched_count=0,
            triggered_by=self.admin,
        )
        self.failed_run = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.FAILED,
            scope_hash=hashlib.sha256(b"api-exc-failed").hexdigest(),
            snapshot_scope=snapshot_scope,
            total_records=0,
            matched_count=0,
            mismatched_count=0,
            error_message="Run failed",
            triggered_by=self.admin,
            completed_at=dj_timezone.now(),
        )

        self.clean_row = ReconciliationResult.objects.create(
            reconciliation_run=self.completed_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-API-CLEAN",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.MATCHED,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.INCLUDED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_currency="INR",
            gateway_currency="INR",
            settlement_currency="INR",
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED,
            mismatch_reasons=[],
        )
        self.order_exc = ReconciliationResult.objects.create(
            reconciliation_run=self.completed_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-API-EXC-1",
            business_transaction=self.bus_txn,
            gateway_transaction=self.gw_txn,
            payment_match_status=ReconciliationResult.PaymentMatchStatus.CURRENCY_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_amount=Decimal("300.00"),
            business_currency="INR",
            gateway_amount=Decimal("280.00"),
            gateway_currency="USD",
            settlement_currency=None,
            amount_difference=None,
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            has_partial_bank_import_warning=False,
            mismatch_reasons=[
                "Currency mismatch between business (INR) and gateway (USD).",
                "Payment status mismatch between business (SUCCESS) and gateway (PENDING).",
            ],
        )
        self.stl_exc = ReconciliationResult.objects.create(
            reconciliation_run=self.completed_run,
            record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
            order_id=None,
            bank_settlement=self.settlement,
            payment_match_status=None,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH,
            comparison_stage=ReconciliationResult.ComparisonStage.SETTLEMENT,
            settlement_item_amount=Decimal("280.00"),
            settlement_currency="INR",
            stage2_amount_difference=Decimal("220.00"),
            amount_difference=Decimal("220.00"),
            review_status=ReconciliationResult.ReviewStatus.OPEN,
            has_partial_bank_import_warning=True,
            mismatch_reasons=["Settlement item found for non-SUCCESS gateway transaction"],
        )

    def test_api_authentication_and_role_permissions(self) -> None:
        """Unauthenticated -> 401; inactive or VIEWER -> 403; FINANCE & ADMIN -> 200 across endpoints."""
        anon = APIClient()
        endpoints = (
            ("get", self.list_url, None),
            ("get", reverse("exception-detail", args=[self.order_exc.id]), None),
            ("post", reverse("exception-investigate", args=[self.order_exc.id]), {}),
            (
                "patch",
                reverse("exception-notes", args=[self.order_exc.id]),
                {"investigation_notes": "Blocked"},
            ),
            (
                "post",
                reverse("exception-resolve", args=[self.order_exc.id]),
                {"resolution_notes": "Blocked"},
            ),
            (
                "post",
                reverse("exception-reopen", args=[self.order_exc.id]),
                {"reopen_reason": "Blocked"},
            ),
        )

        for method, url, payload in endpoints:
            res = getattr(anon, method)(url, payload, format="json")
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        inactive_client = APIClient()
        inactive_client.force_authenticate(user=self.inactive_finance)
        viewer_client = APIClient()
        viewer_client.force_authenticate(
            user=SimpleNamespace(
                id=888888,
                username="api_viewer",
                is_authenticated=True,
                is_active=True,
                role="VIEWER",
            )
        )
        for bad_client in (inactive_client, viewer_client):
            for method, url, payload in endpoints:
                res = getattr(bad_client, method)(url, payload, format="json")
                self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # FINANCE starts and updates notes; ADMIN resolves and reopens
        self.assertEqual(self.finance_client.get(self.list_url).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.finance_client.get(reverse("exception-detail", args=[self.order_exc.id])).status_code,
            status.HTTP_200_OK,
        )
        inv_res = self.finance_client.post(
            reverse("exception-investigate", args=[self.order_exc.id]),
            {"investigation_notes": "Finance investigating"},
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_200_OK)
        notes_res = self.finance_client.patch(
            reverse("exception-notes", args=[self.order_exc.id]),
            {"investigation_notes": "Finance note updated"},
            format="json",
        )
        self.assertEqual(notes_res.status_code, status.HTTP_200_OK)
        res_res = self.admin_client.post(
            reverse("exception-resolve", args=[self.order_exc.id]),
            {"resolution_notes": "Admin resolved"},
            format="json",
        )
        self.assertEqual(res_res.status_code, status.HTTP_200_OK)
        reopen_res = self.admin_client.post(
            reverse("exception-reopen", args=[self.order_exc.id]),
            {"reopen_reason": "Admin reopened"},
            format="json",
        )
        self.assertEqual(reopen_res.status_code, status.HTTP_200_OK)

    def test_api_exception_listing_pagination_and_filters(self) -> None:
        """Verify PAGE_SIZE=50 pagination, NOT_REQUIRED exclusion, approved filters, and 400 rejections."""
        now = dj_timezone.now()
        run2 = ReconciliationRun.objects.create(
            run_status=ReconciliationRun.RunStatus.COMPLETED,
            scope_hash=hashlib.sha256(b"api-exc-run2").hexdigest(),
            total_records=53,
            matched_count=0,
            mismatched_count=53,
            triggered_by=self.admin,
            completed_at=now,
        )
        bulk_rows = [
            ReconciliationResult(
                reconciliation_run=run2,
                record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                order_id=f"ORD-API-PAGE-{idx:03d}",
                payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
                comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
                business_currency="INR",
                gateway_currency="INR",
                review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
                investigated_by=self.finance,
                investigated_at=now,
                investigation_notes="Bulk check",
                mismatch_reasons=["Bulk page mismatch reason"],
            )
            for idx in range(52)
        ]
        ReconciliationResult.objects.bulk_create(bulk_rows)
        resolved_item = ReconciliationResult.objects.create(
            reconciliation_run=run2,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-API-RESOLVED-FLT",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            comparison_stage=ReconciliationResult.ComparisonStage.PAYMENT,
            business_currency="USD",
            gateway_currency="USD",
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.finance,
            investigated_at=now,
            investigation_notes="Checked",
            resolved_by=self.admin,
            resolved_at=now,
            resolution_notes="Closed",
            mismatch_reasons=["Resolved filter exact reason"],
        )

        # 2 initial exceptions + 53 bulk/resolved exceptions = 55 (clean_row excluded)
        page1 = self.finance_client.get(self.list_url)
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(set(page1.data.keys()), {"count", "next", "previous", "results"})
        self.assertEqual(page1.data["count"], 55)
        self.assertEqual(len(page1.data["results"]), 50)
        self.assertIsNotNone(page1.data["next"])
        self.assertIsNone(page1.data["previous"])
        self.assertNotIn(
            self.clean_row.id,
            {row["id"] for row in page1.data["results"]},
        )

        page2 = self.finance_client.get(self.list_url, {"page": 2})
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data["results"]), 5)
        self.assertIsNone(page2.data["next"])
        self.assertIsNotNone(page2.data["previous"])

        # Pagination combined with filters
        filtered_page = self.finance_client.get(
            self.list_url,
            {"review_status": "INVESTIGATING", "page": 2},
        )
        self.assertEqual(filtered_page.status_code, status.HTTP_200_OK)
        self.assertEqual(filtered_page.data["count"], 52)
        self.assertEqual(len(filtered_page.data["results"]), 2)

        # Filter coverage across all approved parameters
        filter_expectations = [
            ({"reconciliation_run": self.completed_run.id}, {self.order_exc.id, self.stl_exc.id}),
            ({"review_status": "RESOLVED"}, {resolved_item.id}),
            ({"record_type": "SETTLEMENT_GROSS"}, {self.stl_exc.id}),
            ({"payment_match_status": "CURRENCY_MISMATCH"}, {self.order_exc.id}),
            ({"settlement_match_status": "SETTLEMENT_AMOUNT_MISMATCH"}, {self.stl_exc.id}),
            ({"comparison_stage": "SETTLEMENT"}, {self.stl_exc.id}),
            ({"has_partial_bank_import_warning": "true"}, {self.stl_exc.id}),
            (
                {
                    "reconciliation_run": self.completed_run.id,
                    "has_partial_bank_import_warning": "false",
                },
                {self.order_exc.id},
            ),
            ({"reconciliation_run": self.completed_run.id, "business_currency": "INR"}, {self.order_exc.id}),
            ({"gateway_currency": "USD", "review_status": "OPEN"}, {self.order_exc.id}),
            ({"reconciliation_run": self.completed_run.id, "settlement_currency": "NULL"}, {self.order_exc.id}),
            ({"reconciliation_run": self.completed_run.id, "settlement_currency": "INR"}, {self.stl_exc.id}),
            (
                {"mismatch_reason": "Payment status mismatch between business (SUCCESS) and gateway (PENDING)."},
                {self.order_exc.id},
            ),
            ({"mismatch_reason": "Payment status mismatch"}, set()),
            ({"order_id": "ORD-API-EXC-1"}, {self.order_exc.id}),
            ({"transaction_id": "BUS-API-EXC-1"}, {self.order_exc.id}),
            ({"transaction_id": "GW-API-EXC-1"}, {self.order_exc.id}),
            ({"transaction_id": "STL-API-EXC-1"}, {self.stl_exc.id}),
            ({"investigated_by": self.finance.id, "review_status": "RESOLVED"}, {resolved_item.id}),
            ({"resolved_by": self.admin.id}, {resolved_item.id}),
        ]
        for params, expected_ids in filter_expectations:
            res = self.admin_client.get(self.list_url, params)
            self.assertEqual(res.status_code, status.HTTP_200_OK, msg=f"Failed params={params}")
            self.assertEqual(
                {row["id"] for row in res.data["results"]},
                expected_ids,
                msg=f"Mismatch params={params}",
            )

        # Reject disallowed/invalid query parameters with 400
        for bad_params in (
            {"review_status": "NOT_REQUIRED"},
            {"currency": "INR"},
            {"unknown_param": "abc"},
            {"has_partial_bank_import_warning": "yes"},
            {"reconciliation_run": "-1"},
            {"investigated_by": "0"},
        ):
            bad_res = self.admin_client.get(self.list_url, bad_params)
            self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST, msg=bad_params)

    def test_api_detail_workflow_transitions_audit_history_and_conflicts(self) -> None:
        """Verify detail shape, end-to-end API workflow, audit ordering, 404s, and 409 conflicts."""
        detail_url = reverse("exception-detail", args=[self.order_exc.id])
        initial_detail = self.finance_client.get(detail_url)
        self.assertEqual(initial_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(initial_detail.data["business_transaction"]["business_transaction_id"], "BUS-API-EXC-1")
        self.assertEqual(initial_detail.data["business_transaction"]["amount"], "300.00")
        self.assertEqual(initial_detail.data["gateway_transaction"]["gateway_transaction_id"], "GW-API-EXC-1")
        self.assertEqual(initial_detail.data["gateway_transaction"]["amount"], "280.00")
        self.assertEqual(len(initial_detail.data["settlement_items"]), 1)
        self.assertEqual(
            initial_detail.data["settlement_items"][0]["settlement_reference"],
            "STL-API-EXC-1",
        )
        self.assertEqual(initial_detail.data["audit_history"], [])

        # Settlement gross detail verification
        stl_detail = self.admin_client.get(reverse("exception-detail", args=[self.stl_exc.id]))
        self.assertEqual(stl_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(stl_detail.data["bank_settlement"]["settlement_reference"], "STL-API-EXC-1")
        self.assertEqual(stl_detail.data["settlement_item_amount"], "280.00")
        self.assertEqual(stl_detail.data["amount_difference"], "220.00")
        self.assertEqual(len(stl_detail.data["settlement_items"]), 1)

        # Full API transition workflow (optional blank {} -> PATCH notes -> POST resolve -> POST reopen -> POST investigate -> POST resolve)
        r1 = self.finance_client.post(
            reverse("exception-investigate", args=[self.order_exc.id]),
            {},
            format="json",
        )
        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.assertEqual(r1.data["review_status"], "INVESTIGATING")
        self.assertEqual(r1.data["investigation_notes"], "")
        self.assertEqual(r1.data["investigated_by"]["username"], self.finance.username)

        r2 = self.finance_client.patch(
            reverse("exception-notes", args=[self.order_exc.id]),
            {"investigation_notes": "Cycle 1 API note"},
            format="json",
        )
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertEqual(r2.data["investigation_notes"], "Cycle 1 API note")

        r3 = self.admin_client.post(
            reverse("exception-resolve", args=[self.order_exc.id]),
            {"resolution_notes": "Cycle 1 resolved via API"},
            format="json",
        )
        self.assertEqual(r3.status_code, status.HTTP_200_OK)
        self.assertEqual(r3.data["review_status"], "RESOLVED")
        self.assertEqual(r3.data["resolved_by"]["username"], self.admin.username)

        r4 = self.finance_client.post(
            reverse("exception-reopen", args=[self.order_exc.id]),
            {"reopen_reason": "Reopened via API"},
            format="json",
        )
        self.assertEqual(r4.status_code, status.HTTP_200_OK)
        self.assertEqual(r4.data["review_status"], "OPEN")
        self.assertEqual(r4.data["reopened_by"]["username"], self.finance.username)

        r5 = self.admin_client.post(
            reverse("exception-investigate", args=[self.order_exc.id]),
            {"investigation_notes": "Cycle 2 started via API"},
            format="json",
        )
        self.assertEqual(r5.status_code, status.HTTP_200_OK)
        r6 = self.admin_client.post(
            reverse("exception-resolve", args=[self.order_exc.id]),
            {"resolution_notes": "Cycle 2 resolved via API"},
            format="json",
        )
        self.assertEqual(r6.status_code, status.HTTP_200_OK)

        final_detail = self.finance_client.get(detail_url)
        self.assertEqual(final_detail.status_code, status.HTTP_200_OK)
        # Write response schema matches GET detail schema identically
        self.assertEqual(set(r6.data.keys()), set(final_detail.data.keys()))
        self.assertEqual(r6.data["audit_history"], final_detail.data["audit_history"])

        history = final_detail.data["audit_history"]
        self.assertEqual(
            [item["action"] for item in history],
            [
                AUDIT_ACTION_INVESTIGATION_STARTED,
                AUDIT_ACTION_NOTES_UPDATED,
                AUDIT_ACTION_RESOLVED,
                AUDIT_ACTION_REOPENED,
                AUDIT_ACTION_INVESTIGATION_STARTED,
                AUDIT_ACTION_RESOLVED,
            ],
        )
        self.assertEqual(
            history[4]["metadata"]["previous_workflow_state"]["investigation_notes"],
            "Cycle 1 API note",
        )

        # Invalid transition -> 409
        invalid_reinvestigate = self.admin_client.post(
            reverse("exception-investigate", args=[self.order_exc.id]),
            {"investigation_notes": "Already resolved"},
            format="json",
        )
        self.assertEqual(invalid_reinvestigate.status_code, status.HTTP_409_CONFLICT)

        # NOT_REQUIRED -> 404 on detail, 409 on write actions
        self.assertEqual(
            self.admin_client.get(reverse("exception-detail", args=[self.clean_row.id])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.admin_client.post(
                reverse("exception-investigate", args=[self.clean_row.id]),
                {},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # Nonexistent ID -> 404 across GET & workflow endpoints
        missing_id = 99999999
        for method, url, payload in (
            ("get", reverse("exception-detail", args=[missing_id]), None),
            ("post", reverse("exception-investigate", args=[missing_id]), {}),
            (
                "patch",
                reverse("exception-notes", args=[missing_id]),
                {"investigation_notes": "Missing"},
            ),
            (
                "post",
                reverse("exception-resolve", args=[missing_id]),
                {"resolution_notes": "Missing"},
            ),
            (
                "post",
                reverse("exception-reopen", args=[missing_id]),
                {"reopen_reason": "Missing"},
            ),
        ):
            self.assertEqual(
                getattr(self.admin_client, method)(url, payload, format="json").status_code,
                status.HTTP_404_NOT_FOUND,
            )

        # Non-COMPLETED reconciliation runs -> 409
        for non_completed_run in (self.running_run, self.failed_run):
            exc = ReconciliationResult.objects.create(
                reconciliation_run=non_completed_run,
                record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                order_id=f"ORD-NONCOMP-{non_completed_run.id}",
                payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
                review_status=ReconciliationResult.ReviewStatus.OPEN,
            )
            blocked = self.admin_client.post(
                reverse("exception-investigate", args=[exc.id]),
                {},
                format="json",
            )
            self.assertEqual(blocked.status_code, status.HTTP_409_CONFLICT)

    def test_api_invalid_payloads_and_strict_field_validation(self) -> None:
        """Unexpected fields, malformed/non-object JSON, non-strings, blanks, and >2000 chars return 400."""
        # Prepare one INVESTIGATING and one RESOLVED exception
        self.finance_client.post(
            reverse("exception-investigate", args=[self.order_exc.id]),
            {"investigation_notes": "Baseline"},
            format="json",
        )
        res_exc = ReconciliationResult.objects.create(
            reconciliation_run=self.completed_run,
            record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
            order_id="ORD-API-RES-VAL",
            payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
            settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            review_status=ReconciliationResult.ReviewStatus.RESOLVED,
            investigated_by=self.finance,
            investigated_at=dj_timezone.now(),
            investigation_notes="Done",
            resolved_by=self.admin,
            resolved_at=dj_timezone.now(),
            resolution_notes="Closed",
        )

        # Malformed JSON & non-object JSON payload
        bad_json = self.admin_client.post(
            reverse("exception-investigate", args=[self.stl_exc.id]),
            data="{broken",
            content_type="application/json",
        )
        self.assertEqual(bad_json.status_code, status.HTTP_400_BAD_REQUEST)

        non_obj = self.admin_client.post(
            reverse("exception-investigate", args=[self.stl_exc.id]),
            data='["array"]',
            content_type="application/json",
        )
        self.assertEqual(non_obj.status_code, status.HTTP_400_BAD_REQUEST)

        # Unexpected keys
        for method, url, payload in (
            (
                "post",
                reverse("exception-investigate", args=[self.stl_exc.id]),
                {"investigation_notes": "ok", "extra": 1},
            ),
            (
                "patch",
                reverse("exception-notes", args=[self.order_exc.id]),
                {"investigation_notes": "ok", "extra": 1},
            ),
            (
                "post",
                reverse("exception-resolve", args=[self.order_exc.id]),
                {"resolution_notes": "ok", "extra": 1},
            ),
            (
                "post",
                reverse("exception-reopen", args=[res_exc.id]),
                {"reopen_reason": "ok", "extra": 1},
            ),
        ):
            self.assertEqual(
                getattr(self.admin_client, method)(url, payload, format="json").status_code,
                status.HTTP_400_BAD_REQUEST,
            )

        # Non-string values (must reject instead of coercing to "123"/"True")
        for non_str in (123, True, ["x"], {"nested": "y"}):
            for method, url, field in (
                ("post", reverse("exception-investigate", args=[self.stl_exc.id]), "investigation_notes"),
                ("patch", reverse("exception-notes", args=[self.order_exc.id]), "investigation_notes"),
                ("post", reverse("exception-resolve", args=[self.order_exc.id]), "resolution_notes"),
                ("post", reverse("exception-reopen", args=[res_exc.id]), "reopen_reason"),
            ):
                self.assertEqual(
                    getattr(self.admin_client, method)(url, {field: non_str}, format="json").status_code,
                    status.HTTP_400_BAD_REQUEST,
                )

        # Missing & whitespace-only mandatory fields -> 400
        for bad_payload in ({}, {"investigation_notes": ""}, {"investigation_notes": "   \n\t  "}):
            self.assertEqual(
                self.admin_client.patch(
                    reverse("exception-notes", args=[self.order_exc.id]),
                    bad_payload,
                    format="json",
                ).status_code,
                status.HTTP_400_BAD_REQUEST,
            )
        for bad_payload in ({}, {"resolution_notes": ""}, {"resolution_notes": "   "}):
            self.assertEqual(
                self.admin_client.post(
                    reverse("exception-resolve", args=[self.order_exc.id]),
                    bad_payload,
                    format="json",
                ).status_code,
                status.HTTP_400_BAD_REQUEST,
            )
        for bad_payload in ({}, {"reopen_reason": ""}, {"reopen_reason": "\t  "}):
            self.assertEqual(
                self.admin_client.post(
                    reverse("exception-reopen", args=[res_exc.id]),
                    bad_payload,
                    format="json",
                ).status_code,
                status.HTTP_400_BAD_REQUEST,
            )

        # 2001 characters rejected; exact 2000 characters accepted cleanly
        too_long = "Z" * (MAX_WORKFLOW_NOTE_LENGTH + 1)
        self.assertEqual(
            self.admin_client.patch(
                reverse("exception-notes", args=[self.order_exc.id]),
                {"investigation_notes": too_long},
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        exact_2000 = "E" * MAX_WORKFLOW_NOTE_LENGTH
        ok_2000 = self.admin_client.patch(
            reverse("exception-notes", args=[self.order_exc.id]),
            {"investigation_notes": exact_2000},
            format="json",
        )
        self.assertEqual(ok_2000.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_2000.data["investigation_notes"], exact_2000)

    def test_api_query_efficiency_and_no_n_plus_one(self) -> None:
        """List and detail HTTP endpoints stay bounded in query count regardless of row/event count."""
        # Create multiple audit events on order_exc by multiple actors
        self.finance_client.post(
            reverse("exception-investigate", args=[self.order_exc.id]),
            {"investigation_notes": "Step 1"},
            format="json",
        )
        self.admin_client.patch(
            reverse("exception-notes", args=[self.order_exc.id]),
            {"investigation_notes": "Step 2"},
            format="json",
        )
        self.admin_client.post(
            reverse("exception-resolve", args=[self.order_exc.id]),
            {"resolution_notes": "Step 3"},
            format="json",
        )

        # List with 2 exceptions: TokenAuth (1) + DB actor check (1) + COUNT(*) (1) + paginated SELECT w/ joins (1) = 4 queries
        with self.assertNumQueries(4):
            res_small = self.admin_client.get(self.list_url)
        self.assertEqual(res_small.status_code, status.HTTP_200_OK)
        self.assertEqual(res_small.data["count"], 2)

        # Add 12 more exceptions; list query count must remain strictly 4 (no N+1)
        now = dj_timezone.now()
        ReconciliationResult.objects.bulk_create(
            [
                ReconciliationResult(
                    reconciliation_run=self.completed_run,
                    record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
                    order_id=f"ORD-API-SCALE-{i}",
                    payment_match_status=ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH,
                    settlement_match_status=ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
                    review_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
                    investigated_by=self.finance if i % 2 == 0 else self.admin,
                    investigated_at=now,
                    investigation_notes=f"Scale {i}",
                )
                for i in range(12)
            ]
        )
        with self.assertNumQueries(4):
            res_scaled = self.admin_client.get(self.list_url)
        self.assertEqual(res_scaled.status_code, status.HTTP_200_OK)
        self.assertEqual(res_scaled.data["count"], 14)

        # Detail endpoint w/ 3 AuditLog events by multiple users:
        # TokenAuth (1) + DB actor check (1) + detail w/ select_related (1) + settlement_items Prefetch (1) + AuditLog select_related("user") (1) = 5 queries
        with self.assertNumQueries(5):
            detail_res = self.admin_client.get(reverse("exception-detail", args=[self.order_exc.id]))
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(detail_res.data["audit_history"]), 3)

