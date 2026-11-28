"""Strictly read-only Django Admin configuration for payment transactions."""

from django.contrib import admin

from apps.payments.models import BusinessTransaction, GatewayTransaction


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
