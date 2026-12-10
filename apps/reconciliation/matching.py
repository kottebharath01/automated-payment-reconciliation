"""Pure Decimal reconciliation matching rules for Stage 1, Stage 2, and Settlement Gross."""

from decimal import Decimal

from apps.payments.models import BankSettlement, BankSettlementItem, BusinessTransaction, GatewayTransaction
from apps.reconciliation.exceptions import (
    AggregatePrecisionExceededError,
    ReconciliationError,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun

MAX_AGGREGATE_MONETARY_AMOUNT = Decimal("9999999999999999.99")
NON_SUCCESS_SETTLEMENT_REASON = "Settlement item found for non-SUCCESS gateway transaction"


def ensure_numeric_18_2(value: Decimal, *, label: str) -> Decimal:
    """
    Validate a Decimal aggregate or difference against NUMERIC(18, 2) bounds without rounding.

    Raises `AggregatePrecisionExceededError` before any DB insert/update if precision
    exceeds 2 decimal places or absolute value exceeds 9,999,999,999,999,999.99.
    """
    if not isinstance(value, Decimal) or not value.is_finite():
        raise AggregatePrecisionExceededError(f"{label} must be a finite Decimal value.")
    normalized = value.normalize()
    exponent = normalized.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise AggregatePrecisionExceededError(
            f"{label} '{value}' must not exceed 2 decimal places."
        )
    if abs(value) > MAX_AGGREGATE_MONETARY_AMOUNT:
        raise AggregatePrecisionExceededError(
            f"{label} '{value}' exceeds supported NUMERIC(18, 2) maximum "
            f"({MAX_AGGREGATE_MONETARY_AMOUNT})."
        )
    return value.quantize(Decimal("0.01"))


def compute_review_status(
    *,
    record_type: str,
    payment_match_status: str | None,
    settlement_match_status: str,
) -> str:
    """Compute ReviewStatus matching PostgreSQL chk_recon_result_review_status_equiv 1:1."""
    if record_type == ReconciliationResult.RecordType.ORDER_TRANSACTION:
        is_clean = (
            payment_match_status == ReconciliationResult.PaymentMatchStatus.MATCHED
            and settlement_match_status
            in {
                ReconciliationResult.SettlementMatchStatus.INCLUDED,
                ReconciliationResult.SettlementMatchStatus.NOT_CHECKED,
            }
        )
    elif record_type == ReconciliationResult.RecordType.SETTLEMENT_GROSS:
        is_clean = (
            settlement_match_status
            == ReconciliationResult.SettlementMatchStatus.INCLUDED
        )
    else:
        raise ReconciliationError(f"Unsupported record_type '{record_type}'.")

    return (
        ReconciliationResult.ReviewStatus.NOT_REQUIRED
        if is_clean
        else ReconciliationResult.ReviewStatus.OPEN
    )


def evaluate_stage1(
    bus_txn: BusinessTransaction | None,
    gw_txn: GatewayTransaction | None,
    *,
    has_partial_business_import: bool = False,
    has_partial_gateway_import: bool = False,
) -> tuple[str, Decimal | None, list[str]]:
    """
    Evaluate Stage 1 (BusinessTransaction vs GatewayTransaction) for one order_id.

    Precedence: CURRENCY_MISMATCH > AMOUNT_MISMATCH > STATUS_MISMATCH > MATCHED.
    Preserves every applicable mismatch reason alongside missing-record statuses
    and appends conditional advisory context when the missing side had partial CSV imports.
    """
    Status = ReconciliationResult.PaymentMatchStatus

    if bus_txn is None and gw_txn is None:
        raise ReconciliationError("Stage 1 requires at least one transaction for an order_id.")

    if bus_txn is None:
        reasons = ["Order exists in gateway records but is missing in business records."]
        if has_partial_business_import:
            reasons.append(
                "One or more participating business import batches had failed rows; "
                "missing business record may reflect an incomplete business import."
            )
        return (
            Status.MISSING_IN_BUSINESS,
            None,
            reasons,
        )

    if gw_txn is None:
        reasons = ["Order exists in business records but is missing in gateway records."]
        if has_partial_gateway_import:
            reasons.append(
                "One or more participating gateway import batches had failed rows; "
                "missing gateway record may reflect an incomplete gateway import."
            )
        return (
            Status.MISSING_IN_GATEWAY,
            None,
            reasons,
        )

    reasons: list[str] = []
    currency_mismatch = bus_txn.currency != gw_txn.currency
    amount_mismatch = (not currency_mismatch) and (bus_txn.amount != gw_txn.amount)
    status_mismatch = bus_txn.payment_status != gw_txn.payment_status

    if currency_mismatch:
        reasons.append(
            f"Currency mismatch between business ({bus_txn.currency}) and gateway ({gw_txn.currency})."
        )
    if amount_mismatch:
        reasons.append(
            f"Amount mismatch between business ({bus_txn.amount:.2f}) and gateway ({gw_txn.amount:.2f})."
        )
    if status_mismatch:
        reasons.append(
            f"Payment status mismatch between business ({bus_txn.payment_status}) "
            f"and gateway ({gw_txn.payment_status})."
        )

    if currency_mismatch:
        return Status.CURRENCY_MISMATCH, None, reasons

    diff = (bus_txn.amount - gw_txn.amount).quantize(Decimal("0.01"))
    if amount_mismatch:
        return Status.AMOUNT_MISMATCH, diff, reasons
    if status_mismatch:
        return Status.STATUS_MISMATCH, diff, reasons
    return Status.MATCHED, diff, reasons


def _resolve_item_settlement(
    item: BankSettlementItem,
    settlements_by_id: dict[int, BankSettlement] | None,
) -> BankSettlement:
    """Resolve an item's BankSettlement from preloaded Tier 2 dict or ORM fallback."""
    if settlements_by_id is None:
        return item.settlement
    resolved = settlements_by_id.get(item.settlement_id)
    if resolved is None:
        raise ReconciliationError(
            f"Missing preloaded BankSettlement #{item.settlement_id} "
            f"for settlement item #{item.id}."
        )
    return resolved


def _resolve_item_gateway_transaction(
    item: BankSettlementItem,
    gateway_transactions_by_id: dict[int, GatewayTransaction] | None,
) -> GatewayTransaction:
    """Resolve an item's GatewayTransaction from preloaded Tier 2 dict or ORM fallback."""
    if gateway_transactions_by_id is None:
        return item.gateway_transaction
    resolved = gateway_transactions_by_id.get(item.gateway_transaction_id)
    if resolved is None:
        raise ReconciliationError(
            f"Missing preloaded GatewayTransaction #{item.gateway_transaction_id} "
            f"for settlement item #{item.id} (settlement #{item.settlement_id})."
        )
    return resolved


def evaluate_stage2(
    gw_txn: GatewayTransaction | None,
    items: list[BankSettlementItem],
    *,
    has_eligible_bank_batches: bool,
    has_partial_bank_import: bool,
    settlements_by_id: dict[int, BankSettlement] | None = None,
) -> tuple[str, Decimal | None, str | None, Decimal | None, list[str], bool]:
    """
    Evaluate Stage 2 (GatewayTransaction vs aggregated eligible BankSettlementItems).

    Returns:
        `(settlement_match_status, settlement_item_amount, settlement_currency,
          stage2_amount_difference, reasons, has_partial_bank_import_warning)`.
    """
    Status = ReconciliationResult.SettlementMatchStatus

    if gw_txn is None or not has_eligible_bank_batches:
        return Status.NOT_CHECKED, None, None, None, [], False

    if gw_txn.payment_status == GatewayTransaction.PaymentStatus.SUCCESS:
        if not items:
            reasons = ["Successful gateway transaction is missing from all eligible bank settlements."]
            warning = False
            if has_partial_bank_import:
                warning = True
                reasons.append(
                    "One or more participating bank settlement import batches had failed rows; "
                    "missing item may reflect an incomplete bank import."
                )
            return Status.MISSING_FROM_SETTLEMENT, None, None, None, reasons, warning

        item_currencies = sorted(
            {_resolve_item_settlement(item, settlements_by_id).currency for item in items}
        )
        if len(item_currencies) > 1:
            return (
                Status.SETTLEMENT_CURRENCY_MISMATCH,
                None,
                None,
                None,
                [
                    "Settlement items for gateway transaction span mixed currencies "
                    f"({', '.join(item_currencies)}) and cannot be aggregated."
                ],
                False,
            )

        stl_currency = item_currencies[0]
        total_items = ensure_numeric_18_2(
            sum((item.item_amount for item in items), Decimal("0.00")),
            label="settlement_item_amount",
        )
        if stl_currency != gw_txn.currency:
            return (
                Status.SETTLEMENT_CURRENCY_MISMATCH,
                total_items,
                stl_currency,
                None,
                [
                    f"Settlement currency ({stl_currency}) does not match "
                    f"gateway currency ({gw_txn.currency})."
                ],
                False,
            )

        diff = ensure_numeric_18_2(
            gw_txn.amount - total_items,
            label="stage2_amount_difference",
        )
        if diff == Decimal("0.00"):
            return Status.INCLUDED, total_items, stl_currency, diff, [], False

        return (
            Status.SETTLEMENT_AMOUNT_MISMATCH,
            total_items,
            stl_currency,
            diff,
            [
                f"Gateway amount ({gw_txn.amount:.2f}) does not match "
                f"aggregated settlement item total ({total_items:.2f})."
            ],
            False,
        )

    # FAILED or PENDING gateway transaction
    if not items:
        return Status.NOT_CHECKED, None, None, None, [], False

    reasons = [NON_SUCCESS_SETTLEMENT_REASON]
    item_currencies = sorted(
        {_resolve_item_settlement(item, settlements_by_id).currency for item in items}
    )
    if len(item_currencies) > 1:
        reasons.append(
            "Unexpected settlement items span mixed currencies "
            f"({', '.join(item_currencies)}) and cannot be aggregated."
        )
        return Status.SETTLEMENT_AMOUNT_MISMATCH, None, None, None, reasons, False

    stl_currency = item_currencies[0]
    total_items = ensure_numeric_18_2(
        sum((item.item_amount for item in items), Decimal("0.00")),
        label="settlement_item_amount",
    )
    if stl_currency != gw_txn.currency:
        reasons.append(
            f"Settlement currency ({stl_currency}) does not match "
            f"gateway currency ({gw_txn.currency})."
        )
    return Status.SETTLEMENT_AMOUNT_MISMATCH, total_items, stl_currency, None, reasons, False


def resolve_primary_amount_difference(
    *,
    payment_match_status: str,
    settlement_match_status: str,
    stage1_diff: Decimal | None,
    stage2_diff: Decimal | None,
) -> tuple[Decimal | None, str | None]:
    """
    Resolve primary `amount_difference` and `comparison_stage` using exact 5-step precedence:
    1. Stage 1 numerical mismatch
    2. Stage 2 numerical mismatch
    3. Stage 1 valid zero difference
    4. Stage 2 valid zero difference
    5. Otherwise None
    """
    Stage = ReconciliationResult.ComparisonStage

    if (
        stage1_diff is not None
        and payment_match_status == ReconciliationResult.PaymentMatchStatus.AMOUNT_MISMATCH
    ):
        return ensure_numeric_18_2(stage1_diff, label="amount_difference"), Stage.PAYMENT

    if (
        stage2_diff is not None
        and settlement_match_status
        == ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH
    ):
        return ensure_numeric_18_2(stage2_diff, label="amount_difference"), Stage.SETTLEMENT

    if stage1_diff == Decimal("0.00"):
        return Decimal("0.00"), Stage.PAYMENT

    if stage2_diff == Decimal("0.00"):
        return Decimal("0.00"), Stage.SETTLEMENT

    return None, None


def build_order_transaction_result(
    *,
    run: ReconciliationRun,
    order_id: str,
    bus_txn: BusinessTransaction | None,
    gw_txn: GatewayTransaction | None,
    items: list[BankSettlementItem],
    has_eligible_bank_batches: bool,
    has_partial_bank_import: bool,
    has_partial_business_import: bool = False,
    has_partial_gateway_import: bool = False,
    settlements_by_id: dict[int, BankSettlement] | None = None,
) -> ReconciliationResult:
    """Build one unsaved `ORDER_TRANSACTION` ReconciliationResult for a distinct order_id."""
    payment_status, stage1_diff, stage1_reasons = evaluate_stage1(
        bus_txn,
        gw_txn,
        has_partial_business_import=has_partial_business_import,
        has_partial_gateway_import=has_partial_gateway_import,
    )
    (
        settlement_status,
        settlement_item_amount,
        settlement_currency,
        stage2_diff,
        stage2_reasons,
        has_partial_warning,
    ) = evaluate_stage2(
        gw_txn,
        items,
        has_eligible_bank_batches=has_eligible_bank_batches,
        has_partial_bank_import=has_partial_bank_import,
        settlements_by_id=settlements_by_id,
    )
    amount_difference, comparison_stage = resolve_primary_amount_difference(
        payment_match_status=payment_status,
        settlement_match_status=settlement_status,
        stage1_diff=stage1_diff,
        stage2_diff=stage2_diff,
    )
    review_status = compute_review_status(
        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
        payment_match_status=payment_status,
        settlement_match_status=settlement_status,
    )

    return ReconciliationResult(
        reconciliation_run=run,
        record_type=ReconciliationResult.RecordType.ORDER_TRANSACTION,
        order_id=order_id,
        business_transaction=bus_txn,
        gateway_transaction=gw_txn,
        bank_settlement=None,
        payment_match_status=payment_status,
        settlement_match_status=settlement_status,
        review_status=review_status,
        comparison_stage=comparison_stage,
        business_amount=bus_txn.amount if bus_txn is not None else None,
        business_currency=bus_txn.currency if bus_txn is not None else None,
        gateway_amount=gw_txn.amount if gw_txn is not None else None,
        gateway_currency=gw_txn.currency if gw_txn is not None else None,
        settlement_item_amount=settlement_item_amount,
        settlement_currency=settlement_currency,
        stage1_amount_difference=stage1_diff,
        stage2_amount_difference=stage2_diff,
        amount_difference=amount_difference,
        has_partial_bank_import_warning=has_partial_warning,
        mismatch_reasons=stage1_reasons + stage2_reasons,
    )


def build_settlement_gross_result(
    *,
    run: ReconciliationRun,
    settlement: BankSettlement,
    items: list[BankSettlementItem],
    partial_bank_batch_ids: frozenset[int],
    settlements_by_id: dict[int, BankSettlement] | None = None,
    gateway_transactions_by_id: dict[int, GatewayTransaction] | None = None,
) -> ReconciliationResult:
    """
    Build one unsaved `SETTLEMENT_GROSS` ReconciliationResult per eligible BankSettlement.

    Inspects both the settlement header currency and every linked GatewayTransaction
    currency so cross-currency items (e.g. a USD gateway transaction settled under an
    INR BankSettlement) are never summed across currencies.
    """
    mismatched_currency_items: list[tuple[BankSettlementItem, GatewayTransaction]] = []
    for item in items:
        item_settlement = _resolve_item_settlement(item, settlements_by_id)
        if item.settlement_id != settlement.id or item_settlement.currency != settlement.currency:
            raise ReconciliationError(
                f"Inconsistent settlement item #{item.id} for settlement '{settlement.settlement_reference}' "
                f"(expected settlement #{settlement.id} in '{settlement.currency}')."
            )
        item_gw = _resolve_item_gateway_transaction(item, gateway_transactions_by_id)
        if item_gw.currency != settlement.currency:
            mismatched_currency_items.append((item, item_gw))

    reasons: list[str] = []
    has_partial_warning = False

    if mismatched_currency_items:
        settlement_status = (
            ReconciliationResult.SettlementMatchStatus.SETTLEMENT_CURRENCY_MISMATCH
        )
        items_total = None
        diff = None
        comparison_stage = None
        conflict_details = ", ".join(
            f"{item_gw.gateway_transaction_id} ({item_gw.currency})"
            for _, item_gw in mismatched_currency_items
        )
        reasons.append(
            f"Settlement '{settlement.settlement_reference}' ({settlement.currency}) contains "
            f"cross-currency gateway transaction item(s): {conflict_details}; items cannot be "
            "aggregated across currencies."
        )
    else:
        items_total = ensure_numeric_18_2(
            sum((item.item_amount for item in items), Decimal("0.00")),
            label="settlement_item_amount",
        )
        diff = ensure_numeric_18_2(
            settlement.gross_amount - items_total,
            label="stage2_amount_difference",
        )
        comparison_stage = ReconciliationResult.ComparisonStage.SETTLEMENT
        if diff == Decimal("0.00"):
            settlement_status = ReconciliationResult.SettlementMatchStatus.INCLUDED
        else:
            settlement_status = (
                ReconciliationResult.SettlementMatchStatus.SETTLEMENT_AMOUNT_MISMATCH
            )
            reasons.append(
                f"Settlement '{settlement.settlement_reference}' gross_amount "
                f"({settlement.gross_amount:.2f} {settlement.currency}) does not match "
                f"sum of settlement items ({items_total:.2f} {settlement.currency})."
            )

    if settlement.import_batch_id in partial_bank_batch_ids:
        has_partial_warning = True
        reasons.append(
            f"Bank import batch #{settlement.import_batch_id} had failed rows; "
            "settlement item total may reflect an incomplete bank import."
        )

    review_status = compute_review_status(
        record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
        payment_match_status=None,
        settlement_match_status=settlement_status,
    )

    return ReconciliationResult(
        reconciliation_run=run,
        record_type=ReconciliationResult.RecordType.SETTLEMENT_GROSS,
        order_id=None,
        business_transaction=None,
        gateway_transaction=None,
        bank_settlement=settlement,
        payment_match_status=None,
        settlement_match_status=settlement_status,
        review_status=review_status,
        comparison_stage=comparison_stage,
        business_amount=None,
        business_currency=None,
        gateway_amount=None,
        gateway_currency=None,
        settlement_item_amount=items_total,
        settlement_currency=settlement.currency,
        stage1_amount_difference=None,
        stage2_amount_difference=diff,
        amount_difference=diff,
        has_partial_bank_import_warning=has_partial_warning,
        mismatch_reasons=reasons,
    )
