"""Strictly read-only Django Admin configuration for reconciliation runs and results."""

from django.contrib import admin

from apps.reconciliation.models import ReconciliationResult, ReconciliationRun


class _ReadOnlyReconciliationAdmin(admin.ModelAdmin):
    """Base read-only ModelAdmin preserving reconciliation history."""

    def has_add_permission(self, request) -> bool:
        """Disable manual creation of reconciliation records in Django Admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disable editing reconciliation records in Django Admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disable deleting reconciliation records in Django Admin."""
        return False


@admin.register(ReconciliationRun)
class ReconciliationRunAdmin(_ReadOnlyReconciliationAdmin):
    """Read-only Django Admin interface for ReconciliationRun records."""

    list_display = (
        "id",
        "run_status",
        "is_rerun",
        "has_partial_bank_import",
        "total_records",
        "matched_count",
        "mismatched_count",
        "triggered_by",
        "started_at",
        "completed_at",
    )
    list_filter = (
        "run_status",
        "is_rerun",
        "has_partial_bank_import",
        "started_at",
        "completed_at",
    )
    search_fields = ("scope_hash", "triggered_by__username", "error_message")
    ordering = ("-started_at", "-id")
    list_select_related = ("triggered_by",)
    readonly_fields = (
        "id",
        "run_status",
        "scope_hash",
        "snapshot_scope",
        "is_rerun",
        "has_partial_bank_import",
        "partial_import_warnings",
        "total_records",
        "matched_count",
        "mismatched_count",
        "business_batch_count",
        "gateway_batch_count",
        "bank_batch_count",
        "error_message",
        "triggered_by",
        "started_at",
        "completed_at",
    )


@admin.register(ReconciliationResult)
class ReconciliationResultAdmin(_ReadOnlyReconciliationAdmin):
    """Read-only Django Admin interface for ReconciliationResult records."""

    list_display = (
        "id",
        "reconciliation_run",
        "record_type",
        "order_id",
        "payment_match_status",
        "settlement_match_status",
        "review_status",
        "business_currency",
        "gateway_currency",
        "settlement_currency",
        "amount_difference",
        "has_partial_bank_import_warning",
        "investigated_by",
        "resolved_by",
        "reopened_by",
        "created_at",
    )
    list_filter = (
        "record_type",
        "payment_match_status",
        "settlement_match_status",
        "review_status",
        "comparison_stage",
        "business_currency",
        "gateway_currency",
        "settlement_currency",
        "has_partial_bank_import_warning",
        "investigated_at",
        "resolved_at",
        "reopened_at",
        "created_at",
    )
    search_fields = (
        "order_id",
        "reconciliation_run__scope_hash",
        "business_transaction__business_transaction_id",
        "gateway_transaction__gateway_transaction_id",
        "bank_settlement__settlement_reference",
        "investigated_by__username",
        "resolved_by__username",
        "reopened_by__username",
    )
    ordering = ("reconciliation_run_id", "id")
    list_select_related = (
        "reconciliation_run",
        "business_transaction",
        "gateway_transaction",
        "bank_settlement",
        "investigated_by",
        "resolved_by",
        "reopened_by",
    )
    readonly_fields = (
        "id",
        "reconciliation_run",
        "record_type",
        "order_id",
        "business_transaction",
        "gateway_transaction",
        "bank_settlement",
        "payment_match_status",
        "settlement_match_status",
        "review_status",
        "comparison_stage",
        "business_amount",
        "business_currency",
        "gateway_amount",
        "gateway_currency",
        "settlement_item_amount",
        "settlement_currency",
        "stage1_amount_difference",
        "stage2_amount_difference",
        "amount_difference",
        "has_partial_bank_import_warning",
        "mismatch_reasons",
        "investigation_notes",
        "investigated_by",
        "investigated_at",
        "resolution_notes",
        "resolved_by",
        "resolved_at",
        "reopen_reason",
        "reopened_by",
        "reopened_at",
        "created_at",
    )
