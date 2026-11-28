"""URL routes for CSV import batch management APIs."""

from django.urls import path

from apps.imports.views import (
    ImportBatchDetailView,
    ImportBatchListView,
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
]
