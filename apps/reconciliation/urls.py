"""URL routes for reconciliation runs, recovery, and result inspection APIs."""

from django.urls import path

from apps.reconciliation.views import (
    ReconciliationResultDetailView,
    ReconciliationResultListView,
    ReconciliationRunDetailView,
    ReconciliationRunListCreateView,
    ReconciliationRunMarkFailedView,
)

urlpatterns = [
    path(
        "runs/",
        ReconciliationRunListCreateView.as_view(),
        name="reconciliation-run-list-create",
    ),
    path(
        "runs/<int:pk>/",
        ReconciliationRunDetailView.as_view(),
        name="reconciliation-run-detail",
    ),
    path(
        "runs/<int:pk>/mark-failed/",
        ReconciliationRunMarkFailedView.as_view(),
        name="reconciliation-run-mark-failed",
    ),
    path(
        "results/",
        ReconciliationResultListView.as_view(),
        name="reconciliation-result-list",
    ),
    path(
        "results/<int:pk>/",
        ReconciliationResultDetailView.as_view(),
        name="reconciliation-result-detail",
    ),
]
