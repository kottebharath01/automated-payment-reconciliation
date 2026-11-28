"""Strictly read-only Django Admin configuration for payment transactions."""

from django.contrib import admin

from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)


class _ReadOnlyTransactionAdmin(admin.ModelAdmin):
    """Base read-only ModelAdmin preserving financial transaction immutability."""

    list_filter = ("currency", "payment_status", "transaction_date", "created_at")
    ordering = ("-transaction_date", "-id")

    def has_add_permission(self, request) -> bool:
        """Disable manual transaction creation in Django Admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disable editing transactions in Django Admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disable deleting transactions in Django Admin."""
        return False


@admin.register(BusinessTransaction)
class BusinessTransactionAdmin(_ReadOnlyTransactionAdmin):
    """Read-only Django Admin interface for BusinessTransaction records."""

    list_display = (
        "id",
        "business_transaction_id",
        "order_id",
        "amount",
        "currency",
        "payment_status",
        "transaction_date",
        "import_batch",
        "created_by",
    )
    search_fields = ("business_transaction_id", "order_id", "created_by__username")
    readonly_fields = (
        "id",
        "business_transaction_id",
        "order_id",
        "amount",
        "currency",
        "payment_status",
        "transaction_date",
        "import_batch",
        "created_by",
        "created_at",
        "updated_at",
    )


@admin.register(GatewayTransaction)
class GatewayTransactionAdmin(_ReadOnlyTransactionAdmin):
    """Read-only Django Admin interface for GatewayTransaction records."""

    list_display = (
        "id",
        "gateway_transaction_id",
        "order_id",
        "amount",
        "currency",
        "payment_status",
        "transaction_date",
        "import_batch",
        "created_by",
    )
    search_fields = ("gateway_transaction_id", "order_id", "created_by__username")
    readonly_fields = (
        "id",
        "gateway_transaction_id",
        "order_id",
        "amount",
        "currency",
        "payment_status",
        "transaction_date",
        "import_batch",
        "created_by",
        "created_at",
        "updated_at",
    )


@admin.register(BankSettlement)
class BankSettlementAdmin(_ReadOnlyTransactionAdmin):
    """Read-only Django Admin interface for BankSettlement records."""

    list_display = (
        "id",
        "settlement_reference",
        "settlement_date",
        "currency",
        "gross_amount",
        "fee_amount",
        "refund_amount",
        "adjustment_amount",
        "net_amount",
        "import_batch",
        "created_by",
    )
    list_filter = ("currency", "settlement_date", "created_at")
    search_fields = ("settlement_reference", "created_by__username")
    ordering = ("-settlement_date", "-id")
    readonly_fields = (
        "id",
        "settlement_reference",
        "settlement_date",
        "currency",
        "gross_amount",
        "fee_amount",
        "refund_amount",
        "adjustment_amount",
        "net_amount",
        "import_batch",
        "created_by",
        "created_at",
        "updated_at",
    )


@admin.register(BankSettlementItem)
class BankSettlementItemAdmin(_ReadOnlyTransactionAdmin):
    """Read-only Django Admin interface for BankSettlementItem records."""

    list_display = (
        "id",
        "settlement",
        "row_number",
        "gateway_transaction",
        "item_amount",
        "created_at",
    )
    list_filter = ("settlement__currency", "settlement__settlement_date", "created_at")
    search_fields = (
        "settlement__settlement_reference",
        "gateway_transaction__gateway_transaction_id",
    )
    ordering = ("settlement_id", "row_number", "id")
    readonly_fields = (
        "id",
        "settlement",
        "gateway_transaction",
        "item_amount",
        "row_number",
        "created_at",
        "updated_at",
    )
