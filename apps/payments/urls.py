"""URL routes for payment transaction management APIs."""

from django.urls import path

from apps.payments.views import (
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
]
