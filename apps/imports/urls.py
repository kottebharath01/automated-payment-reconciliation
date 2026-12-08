"""URL routes for CSV import batch management APIs."""

from django.urls import path

from apps.imports.views import (
    BankSettlementUploadView,
    BusinessTransactionUploadView,
    GatewayTransactionUploadView,
    ImportBatchDetailView,
    ImportBatchListView,
    ImportBatchMarkFailedView,
    ImportBatchResultsView,
)

urlpatterns = [
    path("batches/", ImportBatchListView.as_view(), name="import-batch-list"),
    path("batches/<int:pk>/", ImportBatchDetailView.as_view(), name="import-batch-detail"),
    path(
        "batches/<int:pk>/results/",
        ImportBatchResultsView.as_view(),
        name="import-batch-results",
    ),
    path(
        "batches/<int:pk>/mark-failed/",
        ImportBatchMarkFailedView.as_view(),
        name="import-batch-mark-failed",
    ),
    path(
        "bank-settlements/",
        BankSettlementUploadView.as_view(),
        name="import-bank-settlements",
    ),
    path(
        "business-transactions/",
        BusinessTransactionUploadView.as_view(),
        name="import-business-transactions",
    ),
    path(
        "gateway-transactions/",
        GatewayTransactionUploadView.as_view(),
        name="import-gateway-transactions",
    ),
]
