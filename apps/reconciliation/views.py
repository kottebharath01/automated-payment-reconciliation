"""API views for triggering, inspecting, and recovering reconciliation runs and results."""

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.payments.parsers import DecimalSafeJSONParser
from apps.reconciliation.recovery_services import recover_stale_reconciliation_run
from apps.reconciliation.serializers import (
    MarkReconciliationRunFailedSerializer,
    ReconciliationResultDetailSerializer,
    ReconciliationResultSerializer,
    ReconciliationRunDetailSerializer,
    ReconciliationRunSerializer,
    TriggerReconciliationSerializer,
)
from apps.reconciliation.services import (
    get_reconciliation_results_queryset,
    get_reconciliation_runs_queryset,
    trigger_reconciliation,
)
from apps.users.permissions import IsAdminOrFinanceRole, IsAdminRole

RUNS_ALLOWED_QUERY_PARAMS = frozenset({"run_status", "is_rerun", "page"})
RESULTS_ALLOWED_QUERY_PARAMS = frozenset(
    {
        "page",
        "reconciliation_run",
        "record_type",
        "payment_match_status",
        "settlement_match_status",
        "review_status",
        "order_id",
        "business_currency",
        "gateway_currency",
        "settlement_currency",
        "has_partial_bank_import_warning",
    }
)


def _validate_allowed_query_params(
    request: Request,
    *,
    allowed: frozenset[str],
    reject_legacy_currency: bool = False,
) -> None:
    """Reject unknown or ambiguous query parameters cleanly with HTTP 400."""
    provided = set(request.query_params.keys())
    if reject_legacy_currency and "currency" in provided:
        raise ValidationError(
            {
                "currency": (
                    "Ambiguous 'currency' filter is not supported. Use 'business_currency', "
                    "'gateway_currency', or 'settlement_currency'."
                )
            }
        )
    unexpected = sorted(provided - allowed)
    if unexpected:
        raise ValidationError(
            {"detail": f"Unsupported query parameter(s): {', '.join(unexpected)}."}
        )


class ReconciliationRunListCreateView(APIView):
    """Trigger reconciliation runs or list paginated runs (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [DecimalSafeJSONParser]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(request, allowed=RUNS_ALLOWED_QUERY_PARAMS)
        queryset = get_reconciliation_runs_queryset(
            run_status=request.query_params.get("run_status"),
            is_rerun=request.query_params.get("is_rerun"),
            include_detail=False,
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ReconciliationRunSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request: Request) -> Response:
        serializer = TriggerReconciliationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run = trigger_reconciliation(
            user=request.user,
            confirm_rerun=serializer.validated_data["confirm_rerun"],
        )
        return Response(
            ReconciliationRunDetailSerializer(run).data,
            status=status.HTTP_201_CREATED,
        )


class ReconciliationRunDetailView(APIView):
    """Retrieve full details and snapshot scope for a single reconciliation run (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        run = get_object_or_404(
            get_reconciliation_runs_queryset(include_detail=True),
            pk=pk,
        )
        return Response(
            ReconciliationRunDetailSerializer(run).data,
            status=status.HTTP_200_OK,
        )


class ReconciliationRunMarkFailedView(APIView):
    """Concurrency-safe ADMIN-only recovery endpoint for stale RUNNING reconciliation runs."""

    permission_classes = [IsAdminRole]
    parser_classes = [DecimalSafeJSONParser]

    def post(self, request: Request, pk: int) -> Response:
        serializer = MarkReconciliationRunFailedSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recovered = recover_stale_reconciliation_run(
            run_id=pk,
            acting_admin=request.user,
            reason=serializer.validated_data.get("reason"),
        )
        return Response(
            ReconciliationRunDetailSerializer(recovered).data,
            status=status.HTTP_200_OK,
        )


class ReconciliationResultListView(APIView):
    """List paginated ReconciliationResult rows with strict filters (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        _validate_allowed_query_params(
            request,
            allowed=RESULTS_ALLOWED_QUERY_PARAMS,
            reject_legacy_currency=True,
        )
        queryset = get_reconciliation_results_queryset(
            reconciliation_run_id=request.query_params.get("reconciliation_run"),
            record_type=request.query_params.get("record_type"),
            payment_match_status=request.query_params.get("payment_match_status"),
            settlement_match_status=request.query_params.get("settlement_match_status"),
            review_status=request.query_params.get("review_status"),
            order_id=request.query_params.get("order_id"),
            business_currency=request.query_params.get("business_currency"),
            gateway_currency=request.query_params.get("gateway_currency"),
            settlement_currency=request.query_params.get("settlement_currency"),
            has_partial_bank_import_warning=request.query_params.get(
                "has_partial_bank_import_warning"
            ),
            include_detail=False,
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ReconciliationResultSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class ReconciliationResultDetailView(APIView):
    """Retrieve a single ReconciliationResult with linked entity summaries and snapshot items."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        result = get_object_or_404(
            get_reconciliation_results_queryset(include_detail=True),
            pk=pk,
        )
        return Response(
            ReconciliationResultDetailSerializer(result).data,
            status=status.HTTP_200_OK,
        )
