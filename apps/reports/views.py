"""Read-only DRF API views for Phase 8 analytical and per-currency reports."""

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.reconciliation.views import _validate_allowed_query_params
from apps.reports.serializers import (
    ExceptionSummaryReportSerializer,
    FinancialSummaryReportSerializer,
    ImportSummaryReportSerializer,
    ReconciliationSummaryReportSerializer,
)
from apps.reports.services import (
    get_exception_summary_report,
    get_financial_summary_report,
    get_import_summary_report,
    get_reconciliation_summary_report,
)
from apps.users.permissions import IsAdminOrFinanceRole

RECONCILIATION_SUMMARY_ALLOWED_PARAMS = frozenset(
    {"reconciliation_run", "record_type", "date_from", "date_to"}
)
FINANCIAL_SUMMARY_ALLOWED_PARAMS = frozenset(
    {"currency", "reconciliation_run", "import_batch", "date_from", "date_to"}
)
EXCEPTION_SUMMARY_ALLOWED_PARAMS = frozenset(
    {
        "reconciliation_run",
        "record_type",
        "review_status",
        "mismatch_reason",
        "date_from",
        "date_to",
    }
)
IMPORT_SUMMARY_ALLOWED_PARAMS = frozenset(
    {"source_type", "import_status", "import_batch", "date_from", "date_to"}
)


class ReconciliationSummaryReportView(APIView):
    """Return Reconciliation Summary report across runs and scoped outcomes (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(
            request,
            allowed=RECONCILIATION_SUMMARY_ALLOWED_PARAMS,
            reject_legacy_currency=False,
        )
        report = get_reconciliation_summary_report(
            user=request.user,
            reconciliation_run=request.query_params.get("reconciliation_run"),
            record_type=request.query_params.get("record_type"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
        )
        return Response(
            ReconciliationSummaryReportSerializer(report).data,
            status=status.HTTP_200_OK,
        )


class FinancialSummaryReportView(APIView):
    """Return per-currency (INR / USD) Financial Summary report (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(
            request,
            allowed=FINANCIAL_SUMMARY_ALLOWED_PARAMS,
            reject_legacy_currency=False,
        )
        report = get_financial_summary_report(
            user=request.user,
            currency=request.query_params.get("currency"),
            reconciliation_run=request.query_params.get("reconciliation_run"),
            import_batch=request.query_params.get("import_batch"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
        )
        return Response(
            FinancialSummaryReportSerializer(report).data,
            status=status.HTTP_200_OK,
        )


class ExceptionSummaryReportView(APIView):
    """Return run-scoped Exception Summary and resolution metrics report (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(
            request,
            allowed=EXCEPTION_SUMMARY_ALLOWED_PARAMS,
            reject_legacy_currency=False,
        )
        report = get_exception_summary_report(
            user=request.user,
            reconciliation_run=request.query_params.get("reconciliation_run"),
            record_type=request.query_params.get("record_type"),
            review_status=request.query_params.get("review_status"),
            mismatch_reason=request.query_params.get("mismatch_reason"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
        )
        return Response(
            ExceptionSummaryReportSerializer(report).data,
            status=status.HTTP_200_OK,
        )


class ImportSummaryReportView(APIView):
    """Return Import Summary report with batch counts and duplicate rejection events (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(
            request,
            allowed=IMPORT_SUMMARY_ALLOWED_PARAMS,
            reject_legacy_currency=False,
        )
        report = get_import_summary_report(
            user=request.user,
            source_type=request.query_params.get("source_type"),
            import_status=request.query_params.get("import_status"),
            import_batch=request.query_params.get("import_batch"),
            date_from=request.query_params.get("date_from"),
            date_to=request.query_params.get("date_to"),
        )
        return Response(
            ImportSummaryReportSerializer(report).data,
            status=status.HTTP_200_OK,
        )
