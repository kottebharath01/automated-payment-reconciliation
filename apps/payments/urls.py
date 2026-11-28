"""URL routes for payment transaction management APIs."""

from django.urls import path

from apps.payments.views import (
    BankSettlementDetailView,
    BankSettlementItemListView,
    BankSettlementListView,
    BusinessTransactionDetailView,
    BusinessTransactionListCreateView,
    GatewayTransactionDetailView,
    GatewayTransactionListCreateView,
    OrderTransactionLookupView,
)

urlpatterns = [
    path(
        "business-transactions/",
        BusinessTransactionListCreateView.as_view(),
        name="business-transaction-list-create",
    ),
    path(
        "business-transactions/<int:pk>/",
        BusinessTransactionDetailView.as_view(),
        name="business-transaction-detail",
    ),
    path(
        "gateway-transactions/",
        GatewayTransactionListCreateView.as_view(),
        name="gateway-transaction-list-create",
    ),
    path(
        "gateway-transactions/<int:pk>/",
        GatewayTransactionDetailView.as_view(),
        name="gateway-transaction-detail",
    ),
    path(
        "orders/",
        OrderTransactionLookupView.as_view(),
        name="payment-order-lookup",
    ),
    path(
        "settlements/",
        BankSettlementListView.as_view(),
        name="bank-settlement-list",
    ),
    path(
        "settlements/<int:pk>/",
        BankSettlementDetailView.as_view(),
        name="bank-settlement-detail",
    ),
    path(
        "settlement-items/",
        BankSettlementItemListView.as_view(),
        name="bank-settlement-item-list",
    ),
]
