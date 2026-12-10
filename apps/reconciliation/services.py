"""Two-tier atomic orchestration, duplicate guards, counters, and audit logging for reconciliation."""

import logging
from collections import defaultdict

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q
from django.utils import timezone
from psycopg import errors as psycopg_errors
from rest_framework.exceptions import ValidationError

from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BasePaymentTransaction,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.payments.validators import validate_transaction_identifier
from apps.reconciliation.exceptions import (
    ActiveReconciliationRunError,
    DuplicateReconciliationScopeError,
    StaleRunAbortedError,
)
from apps.reconciliation.locking import reconciliation_advisory_lock
from apps.reconciliation.matching import (
    build_order_transaction_result,
    build_settlement_gross_result,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.reconciliation import snapshot as _snapshot_module
from apps.reconciliation.snapshot import (
    ReconciliationSnapshot,
    capture_reconciliation_snapshot,
    set_repeatable_read_isolation,
)
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)

SINGLE_RUNNING_RUN_CONSTRAINT = "uniq_single_active_reconciliation_run"
MAX_ERROR_MESSAGE_LENGTH = 500
RECONCILIATION_RESULT_BULK_SIZE = 1000


def _iter_chunked_by_ids(queryset, *, ids: list[int], chunk_size: int):
    """Yield ordered ORM records across bounded `id__in` slices without hitting bind limits."""
    if not ids:
        return
    resolved_chunk_size = max(1, int(chunk_size))
    for start in range(0, len(ids), resolved_chunk_size):
        chunk = ids[start : start + resolved_chunk_size]
        yield from queryset.filter(id__in=chunk).order_by("id")


class _RunNotRunningError(Exception):
    """Internal control signal when a ReconciliationRun is no longer RUNNING upon row lock."""


def _is_active_run_unique_violation(exc: IntegrityError) -> bool:
    """Return True only for PostgreSQL UniqueViolation (23505) on uniq_single_active_reconciliation_run."""
    cause = getattr(exc, "__cause__", None)
    if cause is None:
        return False
    sqlstate = getattr(cause, "sqlstate", None)
    if not isinstance(cause, psycopg_errors.UniqueViolation) or sqlstate != "23505":
        return False
    diag = getattr(cause, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
    return constraint_name == SINGLE_RUNNING_RUN_CONSTRAINT


def _format_safe_error_message(exc: Exception) -> str:
    """Build a bounded, diagnostic-safe failure summary without secrets or raw CSV dumps."""
    detail = str(getattr(exc, "detail", "") or str(exc)).strip()
    summary = f"{exc.__class__.__name__}: {detail}" if detail else exc.__class__.__name__
    if len(summary) > MAX_ERROR_MESSAGE_LENGTH:
        return summary[: MAX_ERROR_MESSAGE_LENGTH - 3] + "..."
    return summary


def _create_running_run_tier1(
    *,
    user,
    confirm_rerun: bool,
) -> tuple[ReconciliationRun, ReconciliationSnapshot]:
    """
    Execute Tier 1 inside a top-level REPEATABLE READ transaction:
    isolation setup -> 7-list snapshot -> scope_hash -> duplicate check -> RUNNING run + AuditLog.
    """
    try:
        with transaction.atomic():
            set_repeatable_read_isolation()
            snapshot = capture_reconciliation_snapshot()

            if ReconciliationRun.objects.filter(
                run_status=ReconciliationRun.RunStatus.RUNNING
            ).exists():
                raise ActiveReconciliationRunError()

            completed_exists = ReconciliationRun.objects.filter(
                scope_hash=snapshot.scope_hash,
                run_status=ReconciliationRun.RunStatus.COMPLETED,
            ).exists()
            if completed_exists and not confirm_rerun:
                raise DuplicateReconciliationScopeError()

            is_rerun = bool(completed_exists and confirm_rerun)
            run = ReconciliationRun.objects.create(
                run_status=ReconciliationRun.RunStatus.RUNNING,
                scope_hash=snapshot.scope_hash,
                snapshot_scope=snapshot.snapshot_scope,
                is_rerun=is_rerun,
                has_partial_bank_import=snapshot.has_partial_bank_import,
                partial_import_warnings=snapshot.partial_import_warnings,
                business_batch_count=len(snapshot.snapshot_scope["business_batch_ids"]),
                gateway_batch_count=len(snapshot.snapshot_scope["gateway_batch_ids"]),
                bank_batch_count=len(snapshot.snapshot_scope["bank_batch_ids"]),
                triggered_by=user,
            )

            record_audit_log(
                user=user,
                action="RECONCILIATION_RUN_STARTED",
                entity_type="RECONCILIATION_RUN",
                entity_id=run.id,
                description=(
                    f"Started reconciliation run #{run.id} "
                    f"(is_rerun={run.is_rerun}, scope_hash={run.scope_hash[:12]}...)."
                ),
                metadata={
                    "run_id": run.id,
                    "scope_hash": run.scope_hash,
                    "is_rerun": run.is_rerun,
                    "business_batch_count": run.business_batch_count,
                    "gateway_batch_count": run.gateway_batch_count,
                    "bank_batch_count": run.bank_batch_count,
                    "has_partial_bank_import": run.has_partial_bank_import,
                },
            )
            return run, snapshot
    except IntegrityError as exc:
        if _is_active_run_unique_violation(exc):
            raise ActiveReconciliationRunError() from exc
        raise


def _mark_run_failed_fallback(
    *,
    run_id: int,
    user,
    exc: Exception,
) -> None:
    """Persist FAILED status and RECONCILIATION_RUN_FAILED AuditLog after Tier 2 rollback."""
    safe_reason = _format_safe_error_message(exc)
    try:
        with transaction.atomic():
            locked_run = ReconciliationRun.objects.select_for_update().get(pk=run_id)
            if locked_run.run_status != ReconciliationRun.RunStatus.RUNNING:
                return
            locked_run.run_status = ReconciliationRun.RunStatus.FAILED
            locked_run.error_message = safe_reason
            locked_run.completed_at = timezone.now()
            locked_run.save(update_fields=["run_status", "error_message", "completed_at"])
            record_audit_log(
                user=user,
                action="RECONCILIATION_RUN_FAILED",
                entity_type="RECONCILIATION_RUN",
                entity_id=locked_run.id,
                description=f"Reconciliation run #{locked_run.id} failed: {safe_reason}",
                metadata={
                    "run_id": locked_run.id,
                    "scope_hash": locked_run.scope_hash,
                    "reason": safe_reason,
                    "failure_mode": "RUNTIME_FAILURE",
                },
            )
    except Exception:
        logger.exception(
            "Unable to record FAILED fallback state for ReconciliationRun #%s.",
            run_id,
        )


def _execute_reconciliation_tier2(
    *,
    run_id: int,
    snapshot: ReconciliationSnapshot,
    user,
) -> ReconciliationRun:
    """
    Execute Tier 2 inside a separate atomic transaction:
    row lock -> RUNNING guard -> snapshot load -> matching -> persist results ->
    DB-aggregated counters -> COMPLETED status + AuditLog.
    """
    try:
        with transaction.atomic():
            run = (
                ReconciliationRun.objects.select_for_update(of=("self",))
                .select_related("triggered_by")
                .get(pk=run_id)
            )
            if run.run_status != ReconciliationRun.RunStatus.RUNNING:
                raise _RunNotRunningError(run.run_status)

            scope = snapshot.snapshot_scope
            id_chunk_size = max(1, int(_snapshot_module.RECONCILIATION_ID_CHUNK_SIZE))
            bus_by_order: dict[str, BusinessTransaction] = {
                txn.order_id: txn
                for txn in _iter_chunked_by_ids(
                    BusinessTransaction.objects,
                    ids=scope["business_transaction_ids"],
                    chunk_size=id_chunk_size,
                )
            }
            gw_by_order: dict[str, GatewayTransaction] = {}
            gateway_transactions_by_id: dict[int, GatewayTransaction] = {}
            for gw_txn in _iter_chunked_by_ids(
                GatewayTransaction.objects,
                ids=scope["gateway_transaction_ids"],
                chunk_size=id_chunk_size,
            ):
                gw_by_order[gw_txn.order_id] = gw_txn
                gateway_transactions_by_id[gw_txn.id] = gw_txn

            settlements_by_id: dict[int, BankSettlement] = {
                stl.id: stl
                for stl in _iter_chunked_by_ids(
                    BankSettlement.objects,
                    ids=scope["bank_settlement_ids"],
                    chunk_size=id_chunk_size,
                )
            }

            items_by_gateway: dict[int, list[BankSettlementItem]] = defaultdict(list)
            items_by_settlement: dict[int, list[BankSettlementItem]] = defaultdict(list)
            for item in _iter_chunked_by_ids(
                BankSettlementItem.objects,
                ids=scope["bank_settlement_item_ids"],
                chunk_size=id_chunk_size,
            ):
                items_by_gateway[item.gateway_transaction_id].append(item)
                items_by_settlement[item.settlement_id].append(item)

            # Settlement items from eligible bank batches can reference GatewayTransactions
            # outside `scope["gateway_transaction_ids"]` (for example, from an ineligible batch).
            # Preload those missing gateway rows in bounded chunks for `SETTLEMENT_GROSS`
            # currency checks without adding them to `gw_by_order` or `snapshot_scope`.
            missing_gateway_ids = sorted(
                gw_id
                for gw_id in items_by_gateway
                if gw_id not in gateway_transactions_by_id
            )
            if missing_gateway_ids:
                for gw_txn in _iter_chunked_by_ids(
                    GatewayTransaction.objects,
                    ids=missing_gateway_ids,
                    chunk_size=id_chunk_size,
                ):
                    gateway_transactions_by_id[gw_txn.id] = gw_txn

            has_eligible_bank_batches = bool(scope["bank_batch_ids"])
            bulk_size = max(1, int(RECONCILIATION_RESULT_BULK_SIZE))
            results_buffer: list[ReconciliationResult] = []

            def _flush_results_buffer() -> None:
                if results_buffer:
                    ReconciliationResult.objects.bulk_create(
                        results_buffer,
                        batch_size=bulk_size,
                    )
                    results_buffer.clear()

            for order_id in sorted(bus_by_order.keys() | gw_by_order.keys()):
                gw_txn = gw_by_order.get(order_id)
                gw_items = items_by_gateway.get(gw_txn.id, []) if gw_txn is not None else []
                results_buffer.append(
                    build_order_transaction_result(
                        run=run,
                        order_id=order_id,
                        bus_txn=bus_by_order.get(order_id),
                        gw_txn=gw_txn,
                        items=gw_items,
                        has_eligible_bank_batches=has_eligible_bank_batches,
                        has_partial_bank_import=snapshot.has_partial_bank_import,
                        has_partial_business_import=snapshot.has_partial_business_import,
                        has_partial_gateway_import=snapshot.has_partial_gateway_import,
                        settlements_by_id=settlements_by_id,
                    )
                )
                if len(results_buffer) >= bulk_size:
                    _flush_results_buffer()

            for settlement in settlements_by_id.values():
                stl_items = items_by_settlement.get(settlement.id, [])
                results_buffer.append(
                    build_settlement_gross_result(
                        run=run,
                        settlement=settlement,
                        items=stl_items,
                        partial_bank_batch_ids=snapshot.partial_bank_batch_ids,
                        settlements_by_id=settlements_by_id,
                        gateway_transactions_by_id=gateway_transactions_by_id,
                    )
                )
                if len(results_buffer) >= bulk_size:
                    _flush_results_buffer()

            _flush_results_buffer()

            # Calculate counters directly from persisted ReconciliationResult rows inside Tier 2.
            persisted_counts = ReconciliationResult.objects.filter(
                reconciliation_run=run
            ).aggregate(
                total=Count("id"),
                matched=Count(
                    "id",
                    filter=Q(review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED),
                ),
                mismatched=Count(
                    "id",
                    filter=Q(review_status=ReconciliationResult.ReviewStatus.OPEN),
                ),
            )
            matched_count = int(persisted_counts["matched"] or 0)
            mismatched_count = int(persisted_counts["mismatched"] or 0)
            total_records = int(persisted_counts["total"] or 0)

            run.total_records = total_records
            run.matched_count = matched_count
            run.mismatched_count = mismatched_count
            run.run_status = ReconciliationRun.RunStatus.COMPLETED
            run.completed_at = timezone.now()
            run.save(
                update_fields=[
                    "total_records",
                    "matched_count",
                    "mismatched_count",
                    "run_status",
                    "completed_at",
                ]
            )

            record_audit_log(
                user=user,
                action="RECONCILIATION_RUN_COMPLETED",
                entity_type="RECONCILIATION_RUN",
                entity_id=run.id,
                description=(
                    f"Completed reconciliation run #{run.id}: "
                    f"total={total_records}, matched={matched_count}, mismatched={mismatched_count}."
                ),
                metadata={
                    "run_id": run.id,
                    "scope_hash": run.scope_hash,
                    "is_rerun": run.is_rerun,
                    "total_records": total_records,
                    "matched_count": matched_count,
                    "mismatched_count": mismatched_count,
                    "has_partial_bank_import": run.has_partial_bank_import,
                },
            )
            return run
    except _RunNotRunningError as exc:
        current_status = exc.args[0] if exc.args else "UNKNOWN"
        raise StaleRunAbortedError(
            detail=(
                f"ReconciliationRun #{run_id} has status '{current_status}' "
                "and cannot complete."
            )
        ) from exc
    except Exception as exc:
        logger.exception(
            "Tier 2 execution failed for ReconciliationRun #%s; transitioning run to FAILED.",
            run_id,
        )
        _mark_run_failed_fallback(run_id=run_id, user=user, exc=exc)
        raise


def trigger_reconciliation(
    *,
    user,
    confirm_rerun: bool = False,
) -> ReconciliationRun:
    """
    Execute a full snapshot-consistent reconciliation run under PostgreSQL serialization.

    Sequence:
    1. Validate the acting ADMIN or FINANCE user against fresh database state.
    2. Validate preconditions & acquire session-level advisory lock outside any transaction.
    3. Execute Tier 1 (REPEATABLE READ snapshot, scope_hash, duplicate guard, RUNNING run + AuditLog).
    4. Execute Tier 2 (matching, result persistence, DB counters, COMPLETED + AuditLog) or FAILED fallback.
    5. Release session-level advisory lock reliably on exit or failure.
    """
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )
    with reconciliation_advisory_lock():
        run, snapshot = _create_running_run_tier1(
            user=validated_user,
            confirm_rerun=bool(confirm_rerun),
        )
        return _execute_reconciliation_tier2(
            run_id=run.id,
            snapshot=snapshot,
            user=validated_user,
        )


def _parse_choice_filter(
    raw_value: str,
    *,
    field_name: str,
    valid_choices: list[str] | tuple[str, ...],
) -> str:
    """Validate and normalize an enum query filter against allowed choice values."""
    if not isinstance(raw_value, str):
        raise ValidationError({field_name: f"{field_name} must be a valid string choice."})
    cleaned = raw_value.strip().upper()
    if cleaned not in valid_choices:
        allowed_display = ", ".join(valid_choices)
        raise ValidationError({field_name: f"{field_name} must be one of: {allowed_display}."})
    return cleaned


def _parse_boolean_filter(raw_value: str | bool, *, field_name: str) -> bool:
    """Strictly parse 'true' or 'false' boolean query filters without ambiguous truthiness."""
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, str):
        cleaned = raw_value.strip().lower()
        if cleaned == "true":
            return True
        if cleaned == "false":
            return False
    raise ValidationError({field_name: f"{field_name} must be 'true' or 'false'."})


def _parse_currency_or_null_filter(raw_value: str, *, field_name: str) -> str | None:
    """Parse INR, USD, or literal NULL (case-insensitive) for explicit currency filters."""
    if not isinstance(raw_value, str):
        raise ValidationError({field_name: f"{field_name} must be INR, USD, or NULL."})
    cleaned = raw_value.strip().upper()
    if cleaned == "NULL":
        return None
    if cleaned in BasePaymentTransaction.Currency.values:
        return cleaned
    raise ValidationError({field_name: f"{field_name} must be INR, USD, or NULL."})


def _parse_positive_int_filter(raw_value: str | int, *, field_name: str) -> int:
    """Parse strictly positive integer ID query filters."""
    if isinstance(raw_value, bool):
        raise ValidationError({field_name: f"{field_name} must be a positive integer ID."})
    if isinstance(raw_value, int):
        if raw_value <= 0:
            raise ValidationError({field_name: f"{field_name} must be a positive integer ID."})
        return raw_value
    if isinstance(raw_value, str):
        cleaned = raw_value.strip()
        if cleaned.isdigit() and int(cleaned) > 0:
            return int(cleaned)
    raise ValidationError({field_name: f"{field_name} must be a positive integer ID."})


def get_reconciliation_runs_queryset(
    *,
    run_status: str | None = None,
    is_rerun: str | bool | None = None,
    include_detail: bool = False,
):
    """
    Return a filtered ReconciliationRun queryset ordered newest-first.

    List calls defer `snapshot_scope` so large JSON ID lists are not fetched unless
    explicitly requested via `include_detail=True`.
    """
    queryset = ReconciliationRun.objects.select_related("triggered_by").order_by(
        "-started_at",
        "-id",
    )
    if not include_detail:
        queryset = queryset.defer("snapshot_scope")

    if run_status is not None:
        queryset = queryset.filter(
            run_status=_parse_choice_filter(
                run_status,
                field_name="run_status",
                valid_choices=ReconciliationRun.RunStatus.values,
            )
        )

    if is_rerun is not None:
        queryset = queryset.filter(
            is_rerun=_parse_boolean_filter(is_rerun, field_name="is_rerun")
        )

    return queryset


def get_reconciliation_results_queryset(
    *,
    reconciliation_run_id: str | int | None = None,
    record_type: str | None = None,
    payment_match_status: str | None = None,
    settlement_match_status: str | None = None,
    review_status: str | None = None,
    order_id: str | None = None,
    business_currency: str | None = None,
    gateway_currency: str | None = None,
    settlement_currency: str | None = None,
    has_partial_bank_import_warning: str | bool | None = None,
    include_detail: bool = False,
):
    """
    Return a filtered ReconciliationResult queryset with strict filter validation.

    Separates lightweight list preloads from detail `Prefetch` loading for linked
    `gateway_transaction.settlement_items` and `bank_settlement.items` to avoid N+1 queries.
    """
    if include_detail:
        queryset = (
            ReconciliationResult.objects.select_related(
                "reconciliation_run",
                "business_transaction",
                "gateway_transaction",
                "bank_settlement",
            )
            .prefetch_related(
                Prefetch(
                    "gateway_transaction__settlement_items",
                    queryset=BankSettlementItem.objects.select_related(
                        "settlement",
                        "gateway_transaction",
                    ).order_by("settlement_id", "row_number", "id"),
                ),
                Prefetch(
                    "bank_settlement__items",
                    queryset=BankSettlementItem.objects.select_related(
                        "settlement",
                        "gateway_transaction",
                    ).order_by("row_number", "id"),
                ),
            )
            .order_by("reconciliation_run_id", "id")
        )
    else:
        queryset = ReconciliationResult.objects.order_by("reconciliation_run_id", "id")

    if reconciliation_run_id is not None:
        queryset = queryset.filter(
            reconciliation_run_id=_parse_positive_int_filter(
                reconciliation_run_id,
                field_name="reconciliation_run",
            )
        )

    if record_type is not None:
        queryset = queryset.filter(
            record_type=_parse_choice_filter(
                record_type,
                field_name="record_type",
                valid_choices=ReconciliationResult.RecordType.values,
            )
        )

    if payment_match_status is not None:
        queryset = queryset.filter(
            payment_match_status=_parse_choice_filter(
                payment_match_status,
                field_name="payment_match_status",
                valid_choices=ReconciliationResult.PaymentMatchStatus.values,
            )
        )

    if settlement_match_status is not None:
        queryset = queryset.filter(
            settlement_match_status=_parse_choice_filter(
                settlement_match_status,
                field_name="settlement_match_status",
                valid_choices=ReconciliationResult.SettlementMatchStatus.values,
            )
        )

    if review_status is not None:
        queryset = queryset.filter(
            review_status=_parse_choice_filter(
                review_status,
                field_name="review_status",
                valid_choices=ReconciliationResult.ReviewStatus.values,
            )
        )

    if order_id is not None:
        try:
            cleaned_order_id = validate_transaction_identifier(
                order_id,
                field_name="order_id",
            )
        except DjangoValidationError as exc:
            raise ValidationError({"order_id": exc.messages}) from exc
        queryset = queryset.filter(order_id=cleaned_order_id)

    currency_filters = (
        ("business_currency", business_currency),
        ("gateway_currency", gateway_currency),
        ("settlement_currency", settlement_currency),
    )
    for field_name, raw_currency in currency_filters:
        if raw_currency is not None:
            parsed_currency = _parse_currency_or_null_filter(
                raw_currency,
                field_name=field_name,
            )
            if parsed_currency is None:
                queryset = queryset.filter(**{f"{field_name}__isnull": True})
            else:
                queryset = queryset.filter(**{field_name: parsed_currency})

    if has_partial_bank_import_warning is not None:
        queryset = queryset.filter(
            has_partial_bank_import_warning=_parse_boolean_filter(
                has_partial_bank_import_warning,
                field_name="has_partial_bank_import_warning",
            )
        )

    return queryset
