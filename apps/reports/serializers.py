"""Read-only DRF serializers for Phase 8 analytical and per-currency report responses."""

from rest_framework import serializers

from apps.reconciliation.serializers import ReconciliationDecimalField


class ReconciliationRunCountsSerializer(serializers.Serializer):
    """Read-only reconciliation run count breakdown."""

    total_runs = serializers.IntegerField(read_only=True)
    completed_runs = serializers.IntegerField(read_only=True)
    running_runs = serializers.IntegerField(read_only=True)
    failed_runs = serializers.IntegerField(read_only=True)
    rerun_count = serializers.IntegerField(read_only=True)
    partial_import_runs = serializers.IntegerField(read_only=True)


class ReconciliationResultCountsSerializer(serializers.Serializer):
    """Read-only run-scoped reconciliation outcome category breakdown."""

    scope_run_id = serializers.IntegerField(read_only=True, allow_null=True)
    scope_run_status = serializers.CharField(read_only=True, allow_null=True)
    total_results = serializers.IntegerField(read_only=True)
    fully_matched_orders = serializers.IntegerField(read_only=True)
    payment_matched_settlement_not_checked = serializers.IntegerField(read_only=True)
    matched_payment_transactions = serializers.IntegerField(read_only=True)
    payment_mismatches = serializers.IntegerField(read_only=True)
    missing_business_transactions = serializers.IntegerField(read_only=True)
    missing_gateway_transactions = serializers.IntegerField(read_only=True)
    missing_from_settlement = serializers.IntegerField(read_only=True)
    order_settlement_mismatches = serializers.IntegerField(read_only=True)
    clean_settlement_gross_records = serializers.IntegerField(read_only=True)
    settlement_gross_mismatches = serializers.IntegerField(read_only=True)


class ReconciliationSummaryReportSerializer(serializers.Serializer):
    """Read-only serializer for GET /api/reports/reconciliation-summary/."""

    filters = serializers.DictField(read_only=True)
    runs = ReconciliationRunCountsSerializer(read_only=True)
    results = ReconciliationResultCountsSerializer(read_only=True)


class TransactionSourceTotalSerializer(serializers.Serializer):
    """Read-only count and Decimal sum for business or gateway transactions."""

    count = serializers.IntegerField(read_only=True)
    total_amount = ReconciliationDecimalField(read_only=True)


class BankSettlementSourceTotalSerializer(serializers.Serializer):
    """Read-only BankSettlement aggregate totals for one currency."""

    count = serializers.IntegerField(read_only=True)
    gross_amount = ReconciliationDecimalField(read_only=True)
    fee_amount = ReconciliationDecimalField(read_only=True)
    refund_amount = ReconciliationDecimalField(read_only=True)
    adjustment_amount = ReconciliationDecimalField(read_only=True)
    net_amount = ReconciliationDecimalField(read_only=True)


class SameCurrencySettlementItemsTotalSerializer(serializers.Serializer):
    """Read-only same-currency BankSettlementItem totals."""

    item_count = serializers.IntegerField(read_only=True)
    total_item_amount = ReconciliationDecimalField(read_only=True)


class CurrencySourceTotalsSerializer(serializers.Serializer):
    """Read-only source financial totals for one currency (INR or USD)."""

    business_transactions = TransactionSourceTotalSerializer(read_only=True)
    gateway_transactions = TransactionSourceTotalSerializer(read_only=True)
    bank_settlements = BankSettlementSourceTotalSerializer(read_only=True)
    same_currency_settlement_items = SameCurrencySettlementItemsTotalSerializer(read_only=True)


class FinancialSourceTotalsBlockSerializer(serializers.Serializer):
    """Read-only source totals wrapper distinguishing explicit snapshot vs full source mode."""

    scope_mode = serializers.CharField(read_only=True)
    scope_run_id = serializers.IntegerField(read_only=True, allow_null=True)
    currencies = serializers.DictField(child=CurrencySourceTotalsSerializer(), read_only=True)


class StageDifferenceSerializer(serializers.Serializer):
    """Read-only signed and absolute monetary differences for one stage and currency."""

    comparable_count = serializers.IntegerField(read_only=True)
    discrepancy_count = serializers.IntegerField(read_only=True)
    excluded_currency_mismatch_count = serializers.IntegerField(read_only=True)
    net_signed_difference = ReconciliationDecimalField(read_only=True)
    sum_absolute_differences = ReconciliationDecimalField(read_only=True)


class CurrencyDifferencesSerializer(serializers.Serializer):
    """Read-only Stage 1 and Stage 2 difference breakdown for one currency."""

    stage1_payment = StageDifferenceSerializer(read_only=True)
    stage2_order_settlement = StageDifferenceSerializer(read_only=True)
    stage2_settlement_gross = StageDifferenceSerializer(read_only=True)


class FinancialDifferencesBlockSerializer(serializers.Serializer):
    """Read-only run-scoped reconciliation difference totals wrapper."""

    scope_mode = serializers.CharField(read_only=True)
    scope_run_id = serializers.IntegerField(read_only=True, allow_null=True)
    scope_run_status = serializers.CharField(read_only=True, allow_null=True)
    currencies = serializers.DictField(child=CurrencyDifferencesSerializer(), read_only=True)


class FinancialSummaryReportSerializer(serializers.Serializer):
    """Read-only serializer for GET /api/reports/financial-summary/."""

    filters = serializers.DictField(read_only=True)
    source_totals = FinancialSourceTotalsBlockSerializer(read_only=True)
    reconciliation_differences = FinancialDifferencesBlockSerializer(read_only=True)


class ExceptionSummaryTotalsSerializer(serializers.Serializer):
    """Read-only workflow status and reopen counts for exceptions."""

    total_exceptions = serializers.IntegerField(read_only=True)
    open_count = serializers.IntegerField(read_only=True)
    investigating_count = serializers.IntegerField(read_only=True)
    resolved_count = serializers.IntegerField(read_only=True)
    has_reopen_history_count = serializers.IntegerField(read_only=True)
    currently_reopened_count = serializers.IntegerField(read_only=True)
    audit_reopen_events_count = serializers.IntegerField(read_only=True)


class ExceptionResolutionStatsSerializer(serializers.Serializer):
    """Read-only resolution rate and Decimal timing statistics."""

    resolution_rate_percent = ReconciliationDecimalField(read_only=True)
    resolved_sample_count = serializers.IntegerField(read_only=True)
    avg_resolution_seconds = ReconciliationDecimalField(read_only=True, allow_null=True)
    min_resolution_seconds = ReconciliationDecimalField(read_only=True, allow_null=True)
    max_resolution_seconds = ReconciliationDecimalField(read_only=True, allow_null=True)


class MismatchReasonCountSerializer(serializers.Serializer):
    """Read-only mismatch reason frequency entry."""

    reason = serializers.CharField(read_only=True)
    count = serializers.IntegerField(read_only=True)


class ExceptionSummaryReportSerializer(serializers.Serializer):
    """Read-only serializer for GET /api/reports/exception-summary/."""

    filters = serializers.DictField(read_only=True)
    scope_run_id = serializers.IntegerField(read_only=True, allow_null=True)
    scope_run_status = serializers.CharField(read_only=True, allow_null=True)
    totals = ExceptionSummaryTotalsSerializer(read_only=True)
    resolution_statistics = ExceptionResolutionStatsSerializer(read_only=True)
    by_mismatch_reason = MismatchReasonCountSerializer(many=True, read_only=True)


class ImportBatchMetricsSerializer(serializers.Serializer):
    """Read-only ImportBatch aggregate metrics block."""

    total_batches = serializers.IntegerField(read_only=True)
    queued_batches = serializers.IntegerField(read_only=True)
    completed_batches = serializers.IntegerField(read_only=True)
    processing_batches = serializers.IntegerField(read_only=True)
    failed_batches = serializers.IntegerField(read_only=True)
    partial_batches = serializers.IntegerField(read_only=True)
    total_records = serializers.IntegerField(read_only=True)
    imported_records = serializers.IntegerField(read_only=True)
    rejected_records = serializers.IntegerField(read_only=True)


class DuplicateRejectionEventsSerializer(serializers.Serializer):
    """Read-only duplicate rejection audit event counts (nullable when unassociable by filter)."""

    filter_applied_note = serializers.CharField(read_only=True, allow_null=True)
    duplicate_upload_rejections = serializers.IntegerField(read_only=True, allow_null=True)
    duplicate_business_transaction_rejections = serializers.IntegerField(
        read_only=True,
        allow_null=True,
    )
    duplicate_gateway_transaction_rejections = serializers.IntegerField(
        read_only=True,
        allow_null=True,
    )


class ImportSummaryReportSerializer(serializers.Serializer):
    """Read-only serializer for GET /api/reports/import-summary/."""

    filters = serializers.DictField(read_only=True)
    batches = ImportBatchMetricsSerializer(read_only=True)
    by_source_type = serializers.DictField(child=ImportBatchMetricsSerializer(), read_only=True)
    duplicate_rejection_events = DuplicateRejectionEventsSerializer(read_only=True)
