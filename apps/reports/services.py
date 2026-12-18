"""Read-only analytical query and Decimal aggregation services for Phase 8 reports."""

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import (
    Avg,
    Count,
    DateTimeField,
    DecimalField,
    DurationField,
    ExpressionWrapper,
    F,
    Max,
    Min,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Abs, Coalesce
from rest_framework.exceptions import NotFound, ValidationError

from apps.exceptions.services import (
    AUDIT_ACTION_REOPENED,
    EXCEPTION_ALLOWED_REVIEW_STATUSES,
    EXCEPTION_AUDIT_ENTITY_TYPE,
    _parse_mismatch_reason_filter,
)
from apps.imports.models import ImportBatch
from apps.imports.validators import CsvValidationError, validate_settlement_date
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BasePaymentTransaction,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.reconciliation.services import _parse_choice_filter, _parse_positive_int_filter
from apps.users.models import AuditLog, User
from apps.users.permissions import require_active_user_actor

REPORT_ACTOR_AUTH_MESSAGE = (
    "Only active ADMIN or FINANCE users are authorized to view reports."
)

ZERO_AMOUNT = Decimal("0.00")
PERCENT_HUNDRED = Decimal("100")
TWO_DECIMAL_QUANTIZER = Decimal("0.01")
AGGREGATE_DECIMAL_FIELD = DecimalField(max_digits=18, decimal_places=2)
REPORT_ID_CHUNK_SIZE = 5000
REPORT_EXCEPTION_ITERATOR_CHUNK_SIZE = 2000

DUPLICATE_IMPORT_FILTER_NOTE = (
    "Duplicate rejection audit events are not linked to individual import_batch IDs "
    "or import_status values; metric values are null when filtered by import_batch "
    "or import_status."
)


def _require_report_actor(user) -> User:
    """Enforce active ADMIN or FINANCE role against fresh DB state at the service boundary."""
    return require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=REPORT_ACTOR_AUTH_MESSAGE,
    )


def _parse_single_iso_date(raw_value: Any, *, field_name: str) -> date:
    """Strictly parse a YYYY-MM-DD date filter string using existing validator rules."""
    if not isinstance(raw_value, str):
        raise ValidationError({field_name: f"{field_name} must use YYYY-MM-DD format."})
    try:
        return validate_settlement_date(raw_value, field_name=field_name)
    except CsvValidationError as exc:
        raise ValidationError({field_name: exc.message}) from exc


def _parse_date_range(
    *,
    date_from: Any,
    date_to: Any,
) -> tuple[date | None, date | None, datetime | None, datetime | None]:
    """
    Parse optional YYYY-MM-DD date bounds using project local timezone (Asia/Kolkata).

    Returns `(date_from, date_to, start_dt_inclusive, end_dt_exclusive)` where
    `start_dt_inclusive` is local midnight of `date_from` and `end_dt_exclusive` is
    local midnight of `date_to + 1 day`.
    """
    parsed_from: date | None = None
    parsed_to: date | None = None

    if date_from is not None:
        parsed_from = _parse_single_iso_date(date_from, field_name="date_from")
    if date_to is not None:
        parsed_to = _parse_single_iso_date(date_to, field_name="date_to")

    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise ValidationError(
            {"date_range": "date_from must be less than or equal to date_to."}
        )

    report_tz = ZoneInfo(settings.TIME_ZONE)
    start_dt: datetime | None = None
    end_dt_exclusive: datetime | None = None

    if parsed_from is not None:
        start_dt = datetime(
            parsed_from.year,
            parsed_from.month,
            parsed_from.day,
            0,
            0,
            0,
            tzinfo=report_tz,
        )
    if parsed_to is not None:
        next_day = parsed_to + timedelta(days=1)
        end_dt_exclusive = datetime(
            next_day.year,
            next_day.month,
            next_day.day,
            0,
            0,
            0,
            tzinfo=report_tz,
        )

    return parsed_from, parsed_to, start_dt, end_dt_exclusive


def _apply_datetime_range(queryset, *, field_name: str, start_dt: datetime | None, end_dt_exclusive: datetime | None):
    """Apply inclusive local-midnight start and exclusive next-day end to a DateTimeField."""
    if start_dt is not None:
        queryset = queryset.filter(**{f"{field_name}__gte": start_dt})
    if end_dt_exclusive is not None:
        queryset = queryset.filter(**{f"{field_name}__lt": end_dt_exclusive})
    return queryset


def _resolve_completed_run_for_summary(
    *,
    explicit_run_id: int | None,
    start_dt: datetime | None = None,
    end_dt_exclusive: datetime | None = None,
) -> ReconciliationRun | None:
    """
    Resolve an explicit COMPLETED run (404 missing, 400 non-COMPLETED) or the latest
    COMPLETED run (returning None if none exists).
    """
    if explicit_run_id is not None:
        run = ReconciliationRun.objects.filter(pk=explicit_run_id).only("id", "run_status").first()
        if run is None:
            raise NotFound(f"ReconciliationRun #{explicit_run_id} does not exist.")
        if run.run_status != ReconciliationRun.RunStatus.COMPLETED:
            raise ValidationError(
                {
                    "reconciliation_run": (
                        f"ReconciliationRun #{run.id} has status '{run.run_status}'. "
                        "Reports require a COMPLETED reconciliation run."
                    )
                }
            )
        return run

    completed_qs = ReconciliationRun.objects.filter(
        run_status=ReconciliationRun.RunStatus.COMPLETED
    )
    completed_qs = _apply_datetime_range(
        completed_qs,
        field_name="started_at",
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )
    return completed_qs.order_by("-completed_at", "-id").only("id", "run_status").first()


def _timedelta_to_decimal_seconds(value: timedelta | None) -> Decimal | None:
    """Convert timedelta to quantized Decimal seconds without floating-point arithmetic."""
    if value is None:
        return None
    total_microseconds = (
        (Decimal(value.days) * Decimal("86400") + Decimal(value.seconds))
        * Decimal("1000000")
        + Decimal(value.microseconds)
    )
    return (total_microseconds / Decimal("1000000")).quantize(TWO_DECIMAL_QUANTIZER)


def _zero_stage_diff_block() -> dict[str, Any]:
    """Return zero-initialized financial difference metrics for a single stage and currency."""
    return {
        "comparable_count": 0,
        "discrepancy_count": 0,
        "excluded_currency_mismatch_count": 0,
        "net_signed_difference": ZERO_AMOUNT,
        "sum_absolute_differences": ZERO_AMOUNT,
    }


def _zero_currency_differences_block() -> dict[str, dict[str, Any]]:
    """Return zero-initialized stage difference sections for one currency."""
    return {
        "stage1_payment": _zero_stage_diff_block(),
        "stage2_order_settlement": _zero_stage_diff_block(),
        "stage2_settlement_gross": _zero_stage_diff_block(),
    }


def _aggregate_by_currency_chunked(
    queryset,
    *,
    scope_ids: list[int] | None,
    currency_field: str,
    annotations: dict[str, Any],
    int_fields: tuple[str, ...],
    decimal_fields: tuple[str, ...],
    chunk_size: int = REPORT_ID_CHUNK_SIZE,
) -> dict[str, dict[str, Any]]:
    """
    Aggregate grouped per-currency metrics without exceeding PostgreSQL's bind-parameter limit.

    When `scope_ids` is None (unscoped mode), runs a single grouped SQL query. When
    `scope_ids` is provided (explicit run snapshot), returns immediately for empty scopes
    or accumulates exact grouped totals across chunks of at most `chunk_size` primary keys.
    """
    if scope_ids is None:
        return {
            row[currency_field]: row
            for row in queryset.values(currency_field).annotate(**annotations)
        }

    if not scope_ids:
        return {}

    if len(scope_ids) <= chunk_size:
        id_chunks = [scope_ids]
    else:
        deduped_ids = list(dict.fromkeys(scope_ids))
        id_chunks = [
            deduped_ids[start : start + chunk_size]
            for start in range(0, len(deduped_ids), chunk_size)
        ]

    merged: dict[str, dict[str, Any]] = {}
    for id_chunk in id_chunks:
        chunk_rows = queryset.filter(id__in=id_chunk).values(currency_field).annotate(**annotations)
        for row in chunk_rows:
            curr = row[currency_field]
            bucket = merged.get(curr)
            if bucket is None:
                bucket = {currency_field: curr}
                for key in int_fields:
                    bucket[key] = 0
                for key in decimal_fields:
                    bucket[key] = ZERO_AMOUNT
                merged[curr] = bucket
            for key in int_fields:
                bucket[key] += int(row[key] or 0)
            for key in decimal_fields:
                bucket[key] += row[key] if row[key] is not None else ZERO_AMOUNT
    return merged


def get_reconciliation_summary_report(
    *,
    user,
    reconciliation_run: str | int | None = None,
    record_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Build Reconciliation Summary covering run status counts and run-scoped result categories."""
    _require_report_actor(user)

    parsed_run_id: int | None = None
    if reconciliation_run is not None:
        parsed_run_id = _parse_positive_int_filter(
            reconciliation_run,
            field_name="reconciliation_run",
        )

    parsed_record_type: str | None = None
    if record_type is not None:
        parsed_record_type = _parse_choice_filter(
            record_type,
            field_name="record_type",
            valid_choices=ReconciliationResult.RecordType.values,
        )

    parsed_from, parsed_to, start_dt, end_dt_exclusive = _parse_date_range(
        date_from=date_from,
        date_to=date_to,
    )

    # Resolve explicit run early so invalid run IDs or non-COMPLETED runs fail deterministically.
    target_run = _resolve_completed_run_for_summary(
        explicit_run_id=parsed_run_id,
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )

    runs_qs = _apply_datetime_range(
        ReconciliationRun.objects.all(),
        field_name="started_at",
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )
    run_agg = runs_qs.aggregate(
        total_runs=Count("id"),
        completed_runs=Count("id", filter=Q(run_status=ReconciliationRun.RunStatus.COMPLETED)),
        running_runs=Count("id", filter=Q(run_status=ReconciliationRun.RunStatus.RUNNING)),
        failed_runs=Count("id", filter=Q(run_status=ReconciliationRun.RunStatus.FAILED)),
        rerun_count=Count("id", filter=Q(is_rerun=True)),
        partial_import_runs=Count("id", filter=Q(has_partial_bank_import=True)),
    )

    OrderType = ReconciliationResult.RecordType.ORDER_TRANSACTION
    GrossType = ReconciliationResult.RecordType.SETTLEMENT_GROSS
    PayStatus = ReconciliationResult.PaymentMatchStatus
    StlStatus = ReconciliationResult.SettlementMatchStatus

    if target_run is None:
        results_payload = {
            "scope_run_id": None,
            "scope_run_status": None,
            "total_results": 0,
            "fully_matched_orders": 0,
            "payment_matched_settlement_not_checked": 0,
            "matched_payment_transactions": 0,
            "payment_mismatches": 0,
            "missing_business_transactions": 0,
            "missing_gateway_transactions": 0,
            "missing_from_settlement": 0,
            "order_settlement_mismatches": 0,
            "clean_settlement_gross_records": 0,
            "settlement_gross_mismatches": 0,
        }
    else:
        res_qs = ReconciliationResult.objects.filter(reconciliation_run_id=target_run.id)
        if parsed_record_type is not None:
            res_qs = res_qs.filter(record_type=parsed_record_type)

        res_agg = res_qs.aggregate(
            total_results=Count("id"),
            fully_matched_orders=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    payment_match_status=PayStatus.MATCHED,
                    settlement_match_status=StlStatus.INCLUDED,
                ),
            ),
            payment_matched_settlement_not_checked=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    payment_match_status=PayStatus.MATCHED,
                    settlement_match_status=StlStatus.NOT_CHECKED,
                ),
            ),
            matched_payment_transactions=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    payment_match_status=PayStatus.MATCHED,
                ),
            ),
            payment_mismatches=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    payment_match_status__in=[
                        PayStatus.AMOUNT_MISMATCH,
                        PayStatus.STATUS_MISMATCH,
                        PayStatus.CURRENCY_MISMATCH,
                    ],
                ),
            ),
            missing_business_transactions=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    payment_match_status=PayStatus.MISSING_IN_BUSINESS,
                ),
            ),
            missing_gateway_transactions=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    payment_match_status=PayStatus.MISSING_IN_GATEWAY,
                ),
            ),
            missing_from_settlement=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    settlement_match_status=StlStatus.MISSING_FROM_SETTLEMENT,
                ),
            ),
            order_settlement_mismatches=Count(
                "id",
                filter=Q(
                    record_type=OrderType,
                    settlement_match_status__in=[
                        StlStatus.SETTLEMENT_AMOUNT_MISMATCH,
                        StlStatus.SETTLEMENT_CURRENCY_MISMATCH,
                    ],
                ),
            ),
            clean_settlement_gross_records=Count(
                "id",
                filter=Q(
                    record_type=GrossType,
                    settlement_match_status=StlStatus.INCLUDED,
                ),
            ),
            settlement_gross_mismatches=Count(
                "id",
                filter=Q(
                    record_type=GrossType,
                    settlement_match_status__in=[
                        StlStatus.SETTLEMENT_AMOUNT_MISMATCH,
                        StlStatus.SETTLEMENT_CURRENCY_MISMATCH,
                    ],
                ),
            ),
        )
        results_payload = {
            "scope_run_id": target_run.id,
            "scope_run_status": target_run.run_status,
            **{k: int(v or 0) for k, v in res_agg.items()},
        }

    return {
        "filters": {
            "reconciliation_run": parsed_run_id,
            "record_type": parsed_record_type,
            "date_from": parsed_from.isoformat() if parsed_from else None,
            "date_to": parsed_to.isoformat() if parsed_to else None,
        },
        "runs": {k: int(v or 0) for k, v in run_agg.items()},
        "results": results_payload,
    }


def get_financial_summary_report(
    *,
    user,
    currency: str | None = None,
    reconciliation_run: str | int | None = None,
    import_batch: str | int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """
    Build per-currency (INR / USD) Financial Summary separating direct source totals
    from run-scoped signed and absolute reconciliation differences without cross-currency mixing.
    """
    _require_report_actor(user)

    parsed_currency: str | None = None
    if currency is not None:
        parsed_currency = _parse_choice_filter(
            currency,
            field_name="currency",
            valid_choices=BasePaymentTransaction.Currency.values,
        )

    parsed_run_id: int | None = None
    explicit_run: ReconciliationRun | None = None
    if reconciliation_run is not None:
        parsed_run_id = _parse_positive_int_filter(
            reconciliation_run,
            field_name="reconciliation_run",
        )
        explicit_run = (
            ReconciliationRun.objects.filter(pk=parsed_run_id)
            .only("id", "run_status", "snapshot_scope")
            .first()
        )
        if explicit_run is None:
            raise NotFound(f"ReconciliationRun #{parsed_run_id} does not exist.")
        if not isinstance(explicit_run.snapshot_scope, dict):
            raise ValidationError(
                {
                    "reconciliation_run": (
                        f"ReconciliationRun #{explicit_run.id} does not have a valid snapshot_scope."
                    )
                }
            )

    parsed_batch_id: int | None = None
    if import_batch is not None:
        parsed_batch_id = _parse_positive_int_filter(
            import_batch,
            field_name="import_batch",
        )

    parsed_from, parsed_to, start_dt, end_dt_exclusive = _parse_date_range(
        date_from=date_from,
        date_to=date_to,
    )

    target_currencies = (
        (parsed_currency,)
        if parsed_currency is not None
        else tuple(BasePaymentTransaction.Currency.values)
    )

    bus_qs = BusinessTransaction.objects.all()
    gw_qs = GatewayTransaction.objects.all()
    stl_qs = BankSettlement.objects.all()
    item_qs = BankSettlementItem.objects.filter(
        gateway_transaction__currency=F("settlement__currency")
    )

    if explicit_run is not None:
        scope = explicit_run.snapshot_scope
        bus_scope_ids: list[int] | None = list(scope.get("business_transaction_ids") or [])
        gw_scope_ids: list[int] | None = list(scope.get("gateway_transaction_ids") or [])
        stl_scope_ids: list[int] | None = list(scope.get("bank_settlement_ids") or [])
        item_scope_ids: list[int] | None = list(scope.get("bank_settlement_item_ids") or [])
        source_scope_mode = "explicit_run_snapshot"
        source_scope_run_id: int | None = explicit_run.id
    else:
        bus_scope_ids = None
        gw_scope_ids = None
        stl_scope_ids = None
        item_scope_ids = None
        source_scope_mode = "all_source_records"
        source_scope_run_id = None

    if parsed_currency is not None:
        bus_qs = bus_qs.filter(currency=parsed_currency)
        gw_qs = gw_qs.filter(currency=parsed_currency)
        stl_qs = stl_qs.filter(currency=parsed_currency)
        item_qs = item_qs.filter(settlement__currency=parsed_currency)

    if parsed_batch_id is not None:
        bus_qs = bus_qs.filter(import_batch_id=parsed_batch_id)
        gw_qs = gw_qs.filter(import_batch_id=parsed_batch_id)
        stl_qs = stl_qs.filter(import_batch_id=parsed_batch_id)
        item_qs = item_qs.filter(settlement__import_batch_id=parsed_batch_id)

    bus_qs = _apply_datetime_range(
        bus_qs,
        field_name="transaction_date",
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )
    gw_qs = _apply_datetime_range(
        gw_qs,
        field_name="transaction_date",
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )
    if parsed_from is not None:
        stl_qs = stl_qs.filter(settlement_date__gte=parsed_from)
        item_qs = item_qs.filter(settlement__settlement_date__gte=parsed_from)
    if parsed_to is not None:
        stl_qs = stl_qs.filter(settlement_date__lte=parsed_to)
        item_qs = item_qs.filter(settlement__settlement_date__lte=parsed_to)

    txn_annotations = {
        "count": Count("id"),
        "total_amount": Coalesce(
            Sum("amount"),
            Value(ZERO_AMOUNT),
            output_field=AGGREGATE_DECIMAL_FIELD,
        ),
    }
    bus_by_curr = _aggregate_by_currency_chunked(
        bus_qs,
        scope_ids=bus_scope_ids,
        currency_field="currency",
        annotations=txn_annotations,
        int_fields=("count",),
        decimal_fields=("total_amount",),
    )
    gw_by_curr = _aggregate_by_currency_chunked(
        gw_qs,
        scope_ids=gw_scope_ids,
        currency_field="currency",
        annotations=txn_annotations,
        int_fields=("count",),
        decimal_fields=("total_amount",),
    )
    stl_by_curr = _aggregate_by_currency_chunked(
        stl_qs,
        scope_ids=stl_scope_ids,
        currency_field="currency",
        annotations={
            "count": Count("id"),
            "gross_amount": Coalesce(
                Sum("gross_amount"),
                Value(ZERO_AMOUNT),
                output_field=AGGREGATE_DECIMAL_FIELD,
            ),
            "fee_amount": Coalesce(
                Sum("fee_amount"),
                Value(ZERO_AMOUNT),
                output_field=AGGREGATE_DECIMAL_FIELD,
            ),
            "refund_amount": Coalesce(
                Sum("refund_amount"),
                Value(ZERO_AMOUNT),
                output_field=AGGREGATE_DECIMAL_FIELD,
            ),
            "adjustment_amount": Coalesce(
                Sum("adjustment_amount"),
                Value(ZERO_AMOUNT),
                output_field=AGGREGATE_DECIMAL_FIELD,
            ),
            "net_amount": Coalesce(
                Sum("net_amount"),
                Value(ZERO_AMOUNT),
                output_field=AGGREGATE_DECIMAL_FIELD,
            ),
        },
        int_fields=("count",),
        decimal_fields=(
            "gross_amount",
            "fee_amount",
            "refund_amount",
            "adjustment_amount",
            "net_amount",
        ),
    )
    items_by_curr = _aggregate_by_currency_chunked(
        item_qs,
        scope_ids=item_scope_ids,
        currency_field="settlement__currency",
        annotations={
            "item_count": Count("id"),
            "total_item_amount": Coalesce(
                Sum("item_amount"),
                Value(ZERO_AMOUNT),
                output_field=AGGREGATE_DECIMAL_FIELD,
            ),
        },
        int_fields=("item_count",),
        decimal_fields=("total_item_amount",),
    )

    source_currencies: dict[str, Any] = {}
    for curr in target_currencies:
        bus_row = bus_by_curr.get(curr, {})
        gw_row = gw_by_curr.get(curr, {})
        stl_row = stl_by_curr.get(curr, {})
        item_row = items_by_curr.get(curr, {})
        source_currencies[curr] = {
            "business_transactions": {
                "count": int(bus_row.get("count", 0)),
                "total_amount": bus_row.get("total_amount", ZERO_AMOUNT),
            },
            "gateway_transactions": {
                "count": int(gw_row.get("count", 0)),
                "total_amount": gw_row.get("total_amount", ZERO_AMOUNT),
            },
            "bank_settlements": {
                "count": int(stl_row.get("count", 0)),
                "gross_amount": stl_row.get("gross_amount", ZERO_AMOUNT),
                "fee_amount": stl_row.get("fee_amount", ZERO_AMOUNT),
                "refund_amount": stl_row.get("refund_amount", ZERO_AMOUNT),
                "adjustment_amount": stl_row.get("adjustment_amount", ZERO_AMOUNT),
                "net_amount": stl_row.get("net_amount", ZERO_AMOUNT),
            },
            "same_currency_settlement_items": {
                "item_count": int(item_row.get("item_count", 0)),
                "total_item_amount": item_row.get("total_item_amount", ZERO_AMOUNT),
            },
        }

    # Run-scoped reconciliation differences (never summed across historical reruns).
    if explicit_run is not None:
        diff_run = explicit_run
        diff_scope_mode = "explicit_run"
    else:
        diff_run = (
            ReconciliationRun.objects.filter(
                run_status=ReconciliationRun.RunStatus.COMPLETED
            )
            .order_by("-completed_at", "-id")
            .only("id", "run_status")
            .first()
        )
        diff_scope_mode = "latest_completed_run"

    diff_currencies: dict[str, dict[str, dict[str, Any]]] = {
        curr: _zero_currency_differences_block() for curr in target_currencies
    }

    if diff_run is not None and diff_run.run_status == ReconciliationRun.RunStatus.COMPLETED:
        OrderType = ReconciliationResult.RecordType.ORDER_TRANSACTION
        GrossType = ReconciliationResult.RecordType.SETTLEMENT_GROSS
        PayStatus = ReconciliationResult.PaymentMatchStatus
        StlStatus = ReconciliationResult.SettlementMatchStatus

        diff_qs = ReconciliationResult.objects.filter(reconciliation_run_id=diff_run.id)
        if parsed_batch_id is not None:
            diff_qs = diff_qs.filter(
                Q(business_transaction__import_batch_id=parsed_batch_id)
                | Q(gateway_transaction__import_batch_id=parsed_batch_id)
                | Q(bank_settlement__import_batch_id=parsed_batch_id)
            )
        if start_dt is not None or end_dt_exclusive is not None:
            diff_qs = diff_qs.annotate(
                _canonical_txn_date=Coalesce(
                    "business_transaction__transaction_date",
                    "gateway_transaction__transaction_date",
                    output_field=DateTimeField(),
                )
            )
            order_date_q = Q(record_type=OrderType)
            gross_date_q = Q(record_type=GrossType)
            if start_dt is not None:
                order_date_q &= Q(_canonical_txn_date__gte=start_dt)
                gross_date_q &= Q(bank_settlement__settlement_date__gte=parsed_from)
            if end_dt_exclusive is not None:
                order_date_q &= Q(_canonical_txn_date__lt=end_dt_exclusive)
                gross_date_q &= Q(bank_settlement__settlement_date__lte=parsed_to)
            diff_qs = diff_qs.filter(order_date_q | gross_date_q)

        agg_kwargs: dict[str, Any] = {}
        for curr in target_currencies:
            s1_filter = Q(
                record_type=OrderType,
                business_currency=curr,
                gateway_currency=curr,
                stage1_amount_difference__isnull=False,
            )
            s2_order_filter = Q(
                record_type=OrderType,
                gateway_currency=curr,
                settlement_currency=curr,
                stage2_amount_difference__isnull=False,
            )
            s2_gross_filter = Q(
                record_type=GrossType,
                settlement_currency=curr,
                stage2_amount_difference__isnull=False,
            )

            agg_kwargs.update(
                {
                    f"{curr}_s1_comp": Count("id", filter=s1_filter),
                    f"{curr}_s1_disc": Count(
                        "id",
                        filter=s1_filter & ~Q(stage1_amount_difference=ZERO_AMOUNT),
                    ),
                    f"{curr}_s1_excl": Count(
                        "id",
                        filter=Q(
                            record_type=OrderType,
                            payment_match_status=PayStatus.CURRENCY_MISMATCH,
                        )
                        & (Q(business_currency=curr) | Q(gateway_currency=curr)),
                    ),
                    f"{curr}_s1_net": Coalesce(
                        Sum("stage1_amount_difference", filter=s1_filter),
                        Value(ZERO_AMOUNT),
                        output_field=AGGREGATE_DECIMAL_FIELD,
                    ),
                    f"{curr}_s1_abs": Coalesce(
                        Sum(
                            Abs("stage1_amount_difference", output_field=AGGREGATE_DECIMAL_FIELD),
                            filter=s1_filter,
                        ),
                        Value(ZERO_AMOUNT),
                        output_field=AGGREGATE_DECIMAL_FIELD,
                    ),
                    f"{curr}_s2o_comp": Count("id", filter=s2_order_filter),
                    f"{curr}_s2o_disc": Count(
                        "id",
                        filter=s2_order_filter & ~Q(stage2_amount_difference=ZERO_AMOUNT),
                    ),
                    f"{curr}_s2o_excl": Count(
                        "id",
                        filter=Q(
                            record_type=OrderType,
                            settlement_match_status=StlStatus.SETTLEMENT_CURRENCY_MISMATCH,
                        )
                        & (Q(gateway_currency=curr) | Q(settlement_currency=curr)),
                    ),
                    f"{curr}_s2o_net": Coalesce(
                        Sum("stage2_amount_difference", filter=s2_order_filter),
                        Value(ZERO_AMOUNT),
                        output_field=AGGREGATE_DECIMAL_FIELD,
                    ),
                    f"{curr}_s2o_abs": Coalesce(
                        Sum(
                            Abs("stage2_amount_difference", output_field=AGGREGATE_DECIMAL_FIELD),
                            filter=s2_order_filter,
                        ),
                        Value(ZERO_AMOUNT),
                        output_field=AGGREGATE_DECIMAL_FIELD,
                    ),
                    f"{curr}_s2g_comp": Count("id", filter=s2_gross_filter),
                    f"{curr}_s2g_disc": Count(
                        "id",
                        filter=s2_gross_filter & ~Q(stage2_amount_difference=ZERO_AMOUNT),
                    ),
                    f"{curr}_s2g_excl": Count(
                        "id",
                        filter=Q(
                            record_type=GrossType,
                            settlement_match_status=StlStatus.SETTLEMENT_CURRENCY_MISMATCH,
                            settlement_currency=curr,
                        ),
                    ),
                    f"{curr}_s2g_net": Coalesce(
                        Sum("stage2_amount_difference", filter=s2_gross_filter),
                        Value(ZERO_AMOUNT),
                        output_field=AGGREGATE_DECIMAL_FIELD,
                    ),
                    f"{curr}_s2g_abs": Coalesce(
                        Sum(
                            Abs("stage2_amount_difference", output_field=AGGREGATE_DECIMAL_FIELD),
                            filter=s2_gross_filter,
                        ),
                        Value(ZERO_AMOUNT),
                        output_field=AGGREGATE_DECIMAL_FIELD,
                    ),
                }
            )

        diff_agg = diff_qs.aggregate(**agg_kwargs)
        for curr in target_currencies:
            diff_currencies[curr] = {
                "stage1_payment": {
                    "comparable_count": int(diff_agg[f"{curr}_s1_comp"] or 0),
                    "discrepancy_count": int(diff_agg[f"{curr}_s1_disc"] or 0),
                    "excluded_currency_mismatch_count": int(diff_agg[f"{curr}_s1_excl"] or 0),
                    "net_signed_difference": diff_agg[f"{curr}_s1_net"],
                    "sum_absolute_differences": diff_agg[f"{curr}_s1_abs"],
                },
                "stage2_order_settlement": {
                    "comparable_count": int(diff_agg[f"{curr}_s2o_comp"] or 0),
                    "discrepancy_count": int(diff_agg[f"{curr}_s2o_disc"] or 0),
                    "excluded_currency_mismatch_count": int(diff_agg[f"{curr}_s2o_excl"] or 0),
                    "net_signed_difference": diff_agg[f"{curr}_s2o_net"],
                    "sum_absolute_differences": diff_agg[f"{curr}_s2o_abs"],
                },
                "stage2_settlement_gross": {
                    "comparable_count": int(diff_agg[f"{curr}_s2g_comp"] or 0),
                    "discrepancy_count": int(diff_agg[f"{curr}_s2g_disc"] or 0),
                    "excluded_currency_mismatch_count": int(diff_agg[f"{curr}_s2g_excl"] or 0),
                    "net_signed_difference": diff_agg[f"{curr}_s2g_net"],
                    "sum_absolute_differences": diff_agg[f"{curr}_s2g_abs"],
                },
            }

    return {
        "filters": {
            "currency": parsed_currency,
            "reconciliation_run": parsed_run_id,
            "import_batch": parsed_batch_id,
            "date_from": parsed_from.isoformat() if parsed_from else None,
            "date_to": parsed_to.isoformat() if parsed_to else None,
        },
        "source_totals": {
            "scope_mode": source_scope_mode,
            "scope_run_id": source_scope_run_id,
            "currencies": source_currencies,
        },
        "reconciliation_differences": {
            "scope_mode": diff_scope_mode,
            "scope_run_id": diff_run.id if diff_run is not None else None,
            "scope_run_status": diff_run.run_status if diff_run is not None else None,
            "currencies": diff_currencies,
        },
    }


def get_exception_summary_report(
    *,
    user,
    reconciliation_run: str | int | None = None,
    record_type: str | None = None,
    review_status: str | None = None,
    mismatch_reason: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Build run-scoped Exception Summary with workflow counts, resolution stats, and exact reasons."""
    _require_report_actor(user)

    parsed_run_id: int | None = None
    if reconciliation_run is not None:
        parsed_run_id = _parse_positive_int_filter(
            reconciliation_run,
            field_name="reconciliation_run",
        )

    parsed_record_type: str | None = None
    if record_type is not None:
        parsed_record_type = _parse_choice_filter(
            record_type,
            field_name="record_type",
            valid_choices=ReconciliationResult.RecordType.values,
        )

    parsed_review_status: str | None = None
    if review_status is not None:
        parsed_review_status = _parse_choice_filter(
            review_status,
            field_name="review_status",
            valid_choices=EXCEPTION_ALLOWED_REVIEW_STATUSES,
        )

    cleaned_reason: str | None = None
    if mismatch_reason is not None:
        cleaned_reason = _parse_mismatch_reason_filter(mismatch_reason)

    parsed_from, parsed_to, start_dt, end_dt_exclusive = _parse_date_range(
        date_from=date_from,
        date_to=date_to,
    )

    target_run = _resolve_completed_run_for_summary(explicit_run_id=parsed_run_id)

    if target_run is None:
        return {
            "filters": {
                "reconciliation_run": parsed_run_id,
                "record_type": parsed_record_type,
                "review_status": parsed_review_status,
                "mismatch_reason": cleaned_reason,
                "date_from": parsed_from.isoformat() if parsed_from else None,
                "date_to": parsed_to.isoformat() if parsed_to else None,
            },
            "scope_run_id": None,
            "scope_run_status": None,
            "totals": {
                "total_exceptions": 0,
                "open_count": 0,
                "investigating_count": 0,
                "resolved_count": 0,
                "has_reopen_history_count": 0,
                "currently_reopened_count": 0,
                "audit_reopen_events_count": 0,
            },
            "resolution_statistics": {
                "resolution_rate_percent": ZERO_AMOUNT,
                "resolved_sample_count": 0,
                "avg_resolution_seconds": None,
                "min_resolution_seconds": None,
                "max_resolution_seconds": None,
            },
            "by_mismatch_reason": [],
        }

    exc_qs = ReconciliationResult.objects.filter(
        reconciliation_run_id=target_run.id
    ).exclude(review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED)

    if parsed_record_type is not None:
        exc_qs = exc_qs.filter(record_type=parsed_record_type)
    if parsed_review_status is not None:
        exc_qs = exc_qs.filter(review_status=parsed_review_status)
    if cleaned_reason is not None:
        exc_qs = exc_qs.filter(mismatch_reasons__contains=[cleaned_reason])
    exc_qs = _apply_datetime_range(
        exc_qs,
        field_name="created_at",
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )

    Review = ReconciliationResult.ReviewStatus
    resolved_duration_expr = ExpressionWrapper(
        F("resolved_at") - F("created_at"),
        output_field=DurationField(),
    )
    resolved_duration_filter = Q(review_status=Review.RESOLVED, resolved_at__isnull=False)

    exc_agg = exc_qs.aggregate(
        total_exceptions=Count("id"),
        open_count=Count("id", filter=Q(review_status=Review.OPEN)),
        investigating_count=Count("id", filter=Q(review_status=Review.INVESTIGATING)),
        resolved_count=Count("id", filter=Q(review_status=Review.RESOLVED)),
        has_reopen_history_count=Count("id", filter=Q(reopened_by_id__isnull=False)),
        currently_reopened_count=Count(
            "id",
            filter=Q(reopened_by_id__isnull=False) & ~Q(review_status=Review.RESOLVED),
        ),
        resolved_sample_count=Count("id", filter=resolved_duration_filter),
        avg_duration=Avg(resolved_duration_expr, filter=resolved_duration_filter),
        min_duration=Min(resolved_duration_expr, filter=resolved_duration_filter),
        max_duration=Max(resolved_duration_expr, filter=resolved_duration_filter),
    )

    total_exceptions = int(exc_agg["total_exceptions"] or 0)
    resolved_count = int(exc_agg["resolved_count"] or 0)
    resolution_rate = (
        ((Decimal(resolved_count) * PERCENT_HUNDRED) / Decimal(total_exceptions)).quantize(
            TWO_DECIMAL_QUANTIZER
        )
        if total_exceptions > 0
        else ZERO_AMOUNT
    )

    reason_counter: Counter[str] = Counter()
    audit_reopen_events_count = 0
    if total_exceptions > 0:
        reopen_audit_qs = _apply_datetime_range(
            AuditLog.objects.filter(
                entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
                action=AUDIT_ACTION_REOPENED,
            ),
            field_name="created_at",
            start_dt=start_dt,
            end_dt_exclusive=end_dt_exclusive,
        )
        chunk_ids: list[str] = []
        for row_id, reasons in exc_qs.values_list("id", "mismatch_reasons").iterator(
            chunk_size=REPORT_EXCEPTION_ITERATOR_CHUNK_SIZE
        ):
            chunk_ids.append(str(row_id))
            if isinstance(reasons, list):
                for item in reasons:
                    if isinstance(item, str) and item:
                        reason_counter[item] += 1
            if len(chunk_ids) >= REPORT_ID_CHUNK_SIZE:
                audit_reopen_events_count += reopen_audit_qs.filter(
                    entity_id__in=chunk_ids
                ).count()
                chunk_ids.clear()

        if chunk_ids:
            audit_reopen_events_count += reopen_audit_qs.filter(
                entity_id__in=chunk_ids
            ).count()
            chunk_ids.clear()

    by_mismatch_reason = [
        {"reason": reason, "count": count}
        for reason, count in sorted(reason_counter.items(), key=lambda pair: (-pair[1], pair[0]))
    ]

    return {
        "filters": {
            "reconciliation_run": parsed_run_id,
            "record_type": parsed_record_type,
            "review_status": parsed_review_status,
            "mismatch_reason": cleaned_reason,
            "date_from": parsed_from.isoformat() if parsed_from else None,
            "date_to": parsed_to.isoformat() if parsed_to else None,
        },
        "scope_run_id": target_run.id,
        "scope_run_status": target_run.run_status,
        "totals": {
            "total_exceptions": total_exceptions,
            "open_count": int(exc_agg["open_count"] or 0),
            "investigating_count": int(exc_agg["investigating_count"] or 0),
            "resolved_count": resolved_count,
            "has_reopen_history_count": int(exc_agg["has_reopen_history_count"] or 0),
            "currently_reopened_count": int(exc_agg["currently_reopened_count"] or 0),
            "audit_reopen_events_count": audit_reopen_events_count,
        },
        "resolution_statistics": {
            "resolution_rate_percent": resolution_rate,
            "resolved_sample_count": int(exc_agg["resolved_sample_count"] or 0),
            "avg_resolution_seconds": _timedelta_to_decimal_seconds(exc_agg["avg_duration"]),
            "min_resolution_seconds": _timedelta_to_decimal_seconds(exc_agg["min_duration"]),
            "max_resolution_seconds": _timedelta_to_decimal_seconds(exc_agg["max_duration"]),
        },
        "by_mismatch_reason": by_mismatch_reason,
    }


def _zero_import_group_block() -> dict[str, int]:
    """Return zero-initialized batch and row metrics for one ImportBatch group."""
    return {
        "total_batches": 0,
        "queued_batches": 0,
        "completed_batches": 0,
        "processing_batches": 0,
        "failed_batches": 0,
        "partial_batches": 0,
        "total_records": 0,
        "imported_records": 0,
        "rejected_records": 0,
    }


def get_import_summary_report(
    *,
    user,
    source_type: str | None = None,
    import_status: str | None = None,
    import_batch: str | int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Build Import Summary across ImportBatch totals and duplicate rejection AuditLog events."""
    _require_report_actor(user)

    parsed_source_type: str | None = None
    if source_type is not None:
        parsed_source_type = _parse_choice_filter(
            source_type,
            field_name="source_type",
            valid_choices=ImportBatch.SourceType.values,
        )

    parsed_import_status: str | None = None
    if import_status is not None:
        parsed_import_status = _parse_choice_filter(
            import_status,
            field_name="import_status",
            valid_choices=ImportBatch.ImportStatus.values,
        )

    parsed_batch_id: int | None = None
    if import_batch is not None:
        parsed_batch_id = _parse_positive_int_filter(
            import_batch,
            field_name="import_batch",
        )

    parsed_from, parsed_to, start_dt, end_dt_exclusive = _parse_date_range(
        date_from=date_from,
        date_to=date_to,
    )

    batches_qs = ImportBatch.objects.all()
    if parsed_source_type is not None:
        batches_qs = batches_qs.filter(source_type=parsed_source_type)
    if parsed_import_status is not None:
        batches_qs = batches_qs.filter(import_status=parsed_import_status)
    if parsed_batch_id is not None:
        batches_qs = batches_qs.filter(id=parsed_batch_id)
    batches_qs = _apply_datetime_range(
        batches_qs,
        field_name="uploaded_at",
        start_dt=start_dt,
        end_dt_exclusive=end_dt_exclusive,
    )

    Status = ImportBatch.ImportStatus
    grouped_rows = batches_qs.values("source_type").annotate(
        total_batches=Count("id"),
        queued_batches=Count("id", filter=Q(import_status=Status.QUEUED)),
        completed_batches=Count("id", filter=Q(import_status=Status.COMPLETED)),
        processing_batches=Count("id", filter=Q(import_status=Status.PROCESSING)),
        failed_batches=Count("id", filter=Q(import_status=Status.FAILED)),
        partial_batches=Count(
            "id",
            filter=Q(
                import_status=Status.COMPLETED,
                successful_records__gte=1,
                failed_records__gt=0,
            ),
        ),
        total_records=Coalesce(Sum("total_records"), 0),
        imported_records=Coalesce(Sum("successful_records"), 0),
        rejected_records=Coalesce(Sum("failed_records"), 0),
    )

    by_source_type: dict[str, dict[str, int]] = {
        src: _zero_import_group_block() for src in ImportBatch.SourceType.values
    }
    batches_totals = _zero_import_group_block()

    for row in grouped_rows:
        src = row["source_type"]
        metrics = {
            key: int(row[key] or 0)
            for key in _zero_import_group_block()
        }
        if src in by_source_type:
            by_source_type[src] = metrics
        for key in batches_totals:
            batches_totals[key] += metrics[key]

    if parsed_batch_id is not None or parsed_import_status is not None:
        duplicate_events_payload = {
            "filter_applied_note": DUPLICATE_IMPORT_FILTER_NOTE,
            "duplicate_upload_rejections": None,
            "duplicate_business_transaction_rejections": None,
            "duplicate_gateway_transaction_rejections": None,
        }
    else:
        audit_qs = AuditLog.objects.filter(
            action__in=[
                "IMPORT_DUPLICATE_REJECTED",
                "BUSINESS_TRANSACTION_DUPLICATE_REJECTED",
                "GATEWAY_TRANSACTION_DUPLICATE_REJECTED",
            ]
        )
        audit_qs = _apply_datetime_range(
            audit_qs,
            field_name="created_at",
            start_dt=start_dt,
            end_dt_exclusive=end_dt_exclusive,
        )

        upload_dup_filter = Q(action="IMPORT_DUPLICATE_REJECTED")
        if parsed_source_type is not None:
            upload_dup_filter &= Q(metadata__source_type=parsed_source_type)

        bus_dup_filter = (
            Q(action="BUSINESS_TRANSACTION_DUPLICATE_REJECTED")
            if parsed_source_type in (None, ImportBatch.SourceType.BUSINESS)
            else Q(pk__in=[])
        )
        gw_dup_filter = (
            Q(action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED")
            if parsed_source_type in (None, ImportBatch.SourceType.GATEWAY)
            else Q(pk__in=[])
        )

        dup_agg = audit_qs.aggregate(
            duplicate_upload_rejections=Count("id", filter=upload_dup_filter),
            duplicate_business_transaction_rejections=Count("id", filter=bus_dup_filter),
            duplicate_gateway_transaction_rejections=Count("id", filter=gw_dup_filter),
        )
        duplicate_events_payload = {
            "filter_applied_note": None,
            "duplicate_upload_rejections": int(dup_agg["duplicate_upload_rejections"] or 0),
            "duplicate_business_transaction_rejections": int(
                dup_agg["duplicate_business_transaction_rejections"] or 0
            ),
            "duplicate_gateway_transaction_rejections": int(
                dup_agg["duplicate_gateway_transaction_rejections"] or 0
            ),
        }

    return {
        "filters": {
            "source_type": parsed_source_type,
            "import_status": parsed_import_status,
            "import_batch": parsed_batch_id,
            "date_from": parsed_from.isoformat() if parsed_from else None,
            "date_to": parsed_to.isoformat() if parsed_to else None,
        },
        "batches": batches_totals,
        "by_source_type": by_source_type,
        "duplicate_rejection_events": duplicate_events_payload,
    }
