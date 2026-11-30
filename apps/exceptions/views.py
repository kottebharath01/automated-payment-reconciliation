"""API views for exception listing, detail retrieval, and workflow transitions."""

from collections.abc import Callable

from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.exceptions.serializers import (
    ExceptionDetailSerializer,
    ExceptionListSerializer,
    ReopenExceptionSerializer,
    ResolveExceptionSerializer,
    StartInvestigationSerializer,
    UpdateExceptionNotesSerializer,
)
from apps.exceptions.services import (
    get_exception_detail,
    get_exceptions_queryset,
    reopen_exception,
    resolve_exception,
    start_exception_investigation,
    update_exception_notes,
)
from apps.payments.parsers import DecimalSafeJSONParser
from apps.reconciliation.views import _validate_allowed_query_params
from apps.users.permissions import IsAdminOrFinanceRole

EXCEPTIONS_ALLOWED_QUERY_PARAMS = frozenset(
    {
        "page",
        "reconciliation_run",
        "review_status",
        "record_type",
        "payment_match_status",
        "settlement_match_status",
        "comparison_stage",
        "has_partial_bank_import_warning",
        "business_currency",
        "gateway_currency",
        "settlement_currency",
        "mismatch_reason",
        "order_id",
        "transaction_id",
        "investigated_by",
        "resolved_by",
    }
)


def _build_exception_detail_response(*, result_id: int, user) -> Response:
    """Fetch full exception detail + chronological audit history and return HTTP 200."""
    result, audit_history = get_exception_detail(result_id=result_id, user=user)
    serializer = ExceptionDetailSerializer(
        result,
        context={"audit_history": audit_history},
    )
    return Response(serializer.data, status=status.HTTP_200_OK)


def _execute_workflow_endpoint(
    *,
    request: Request,
    pk: int,
    serializer_class,
    service_fn: Callable,
    payload_field: str,
) -> Response:
    """Validate JSON payload cleanly, invoke Step 2 workflow service, and return detail response."""
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    updated = service_fn(
        result_id=pk,
        user=request.user,
        **{payload_field: serializer.validated_data.get(payload_field)},
    )
    return _build_exception_detail_response(result_id=updated.id, user=request.user)


class ExceptionListView(APIView):
    """List paginated exception records with strict filter validation (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(
            request,
            allowed=EXCEPTIONS_ALLOWED_QUERY_PARAMS,
            reject_legacy_currency=True,
        )
        queryset = get_exceptions_queryset(
            user=request.user,
            reconciliation_run=request.query_params.get("reconciliation_run"),
            review_status=request.query_params.get("review_status"),
            record_type=request.query_params.get("record_type"),
            payment_match_status=request.query_params.get("payment_match_status"),
            settlement_match_status=request.query_params.get("settlement_match_status"),
            comparison_stage=request.query_params.get("comparison_stage"),
            has_partial_bank_import_warning=request.query_params.get(
                "has_partial_bank_import_warning"
            ),
            business_currency=request.query_params.get("business_currency"),
            gateway_currency=request.query_params.get("gateway_currency"),
            settlement_currency=request.query_params.get("settlement_currency"),
            mismatch_reason=request.query_params.get("mismatch_reason"),
            order_id=request.query_params.get("order_id"),
            transaction_id=request.query_params.get("transaction_id"),
            investigated_by=request.query_params.get("investigated_by"),
            resolved_by=request.query_params.get("resolved_by"),
            include_detail=False,
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ExceptionListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class ExceptionDetailView(APIView):
    """Retrieve a single exception with linked context and chronological audit history."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        return _build_exception_detail_response(result_id=pk, user=request.user)


class ExceptionInvestigateView(APIView):
    """Start investigation (OPEN -> INVESTIGATING) on an exception (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def post(self, request: Request, pk: int) -> Response:
        return _execute_workflow_endpoint(
            request=request,
            pk=pk,
            serializer_class=StartInvestigationSerializer,
            service_fn=start_exception_investigation,
            payload_field="investigation_notes",
        )


class ExceptionUpdateNotesView(APIView):
    """Update investigation_notes while INVESTIGATING (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def patch(self, request: Request, pk: int) -> Response:
        return _execute_workflow_endpoint(
            request=request,
            pk=pk,
            serializer_class=UpdateExceptionNotesSerializer,
            service_fn=update_exception_notes,
            payload_field="investigation_notes",
        )


class ExceptionResolveView(APIView):
    """Resolve an INVESTIGATING exception (INVESTIGATING -> RESOLVED) (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def post(self, request: Request, pk: int) -> Response:
        return _execute_workflow_endpoint(
            request=request,
            pk=pk,
            serializer_class=ResolveExceptionSerializer,
            service_fn=resolve_exception,
            payload_field="resolution_notes",
        )


class ExceptionReopenView(APIView):
    """Reopen a RESOLVED exception back to OPEN (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def post(self, request: Request, pk: int) -> Response:
        return _execute_workflow_endpoint(
            request=request,
            pk=pk,
            serializer_class=ReopenExceptionSerializer,
            service_fn=reopen_exception,
            payload_field="reopen_reason",
        )
