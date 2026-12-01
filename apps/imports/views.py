"""API views for shared import batch listing, details, and result summaries."""

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.imports.models import ImportBatch
from apps.imports.recovery_services import recover_stale_processing_batch
from apps.imports.serializers import (
    BankSettlementUploadResultSerializer,
    ImportBatchResultSummarySerializer,
    ImportBatchSerializer,
    MarkImportBatchFailedSerializer,
)
from apps.imports.services import (
    build_batch_result_summary,
    get_import_batches_queryset,
)
from apps.payments.parsers import BoundedJSONParser
from apps.payments.settlement_services import import_bank_settlements_csv
from apps.users.permissions import IsAdminOrFinanceRole, IsAdminRole
from apps.users.validators import validate_allowed_query_params

IMPORT_BATCHES_ALLOWED_QUERY_PARAMS = frozenset({"page", "source_type", "import_status"})


class ImportBatchListView(APIView):
    """List shared organizational import batches (ADMIN and FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=IMPORT_BATCHES_ALLOWED_QUERY_PARAMS)
        queryset = get_import_batches_queryset(
            source_type=request.query_params.get("source_type"),
            import_status=request.query_params.get("import_status"),
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ImportBatchSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class ImportBatchDetailView(APIView):
    """Retrieve metadata for a single import batch (ADMIN and FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        batch = get_object_or_404(
            ImportBatch.objects.select_related("uploaded_by"),
            pk=pk,
        )
        return Response(ImportBatchSerializer(batch).data, status=status.HTTP_200_OK)


class ImportBatchResultsView(APIView):
    """Retrieve summary counts and reconciliation eligibility for an import batch."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        batch = get_object_or_404(ImportBatch, pk=pk)
        summary = build_batch_result_summary(batch)
        return Response(
            ImportBatchResultSummarySerializer(summary).data,
            status=status.HTTP_200_OK,
        )


class BankSettlementUploadView(APIView):
    """Upload and ingest a Bank Settlement CSV file (ADMIN and FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Request) -> Response:
        summary = import_bank_settlements_csv(
            user=request.user,
            uploaded_file=request.FILES.get("file"),
        )
        http_status = (
            status.HTTP_400_BAD_REQUEST
            if summary["import_status"] == ImportBatch.ImportStatus.FAILED
            else status.HTTP_201_CREATED
        )
        return Response(
            BankSettlementUploadResultSerializer(summary).data,
            status=http_status,
        )


class ImportBatchMarkFailedView(APIView):
    """Concurrency-safe ADMIN-only recovery endpoint for stale PROCESSING batches."""

    permission_classes = [IsAdminRole]
    parser_classes = [BoundedJSONParser]

    def post(self, request: Request, pk: int) -> Response:
        serializer = MarkImportBatchFailedSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        recovered = recover_stale_processing_batch(
            batch_id=pk,
            acting_admin=request.user,
            reason=serializer.validated_data.get("reason"),
        )
        return Response(
            ImportBatchSerializer(recovered).data,
            status=status.HTTP_200_OK,
        )
