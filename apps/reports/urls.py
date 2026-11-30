"""URL routes for reporting and analytics API endpoints."""

from django.urls import path

from apps.reports.views import (
    ExceptionSummaryReportView,
    FinancialSummaryReportView,
    ImportSummaryReportView,
    ReconciliationSummaryReportView,
)

urlpatterns = [
    path(
        "reconciliation-summary/",
        ReconciliationSummaryReportView.as_view(),
        name="report-reconciliation-summary",
    ),
    path(
        "financial-summary/",
        FinancialSummaryReportView.as_view(),
        name="report-financial-summary",
    ),
    path(
        "exception-summary/",
        ExceptionSummaryReportView.as_view(),
        name="report-exception-summary",
    ),
    path(
        "import-summary/",
        ImportSummaryReportView.as_view(),
        name="report-import-summary",
    ),
]
