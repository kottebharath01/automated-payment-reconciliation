"""API views for shared import batch listing, details, and result summaries."""

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.imports.models import ImportBatch
from apps.imports.serializers import (
    ImportBatchResultSummarySerializer,
    ImportBatchSerializer,
)
from apps.imports.services import (
    build_batch_result_summary,
    get_import_batches_queryset,
)
from apps.users.permissions import IsAdminOrFinanceRole


class ImportBatchListView(APIView):
    """List shared organizational import batches (ADMIN and FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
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
