"""API views for shared import batch listing, details, and result summaries."""

from django.shortcuts import get_object_or_404
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.imports.enqueue_services import QueueCapacityExceededError, enqueue_csv_import
from apps.imports.models import ImportBatch, ImportJob
from apps.imports.recovery_services import recover_stale_processing_batch
from apps.imports.serializers import (
    AsyncImportAcceptedSerializer,
    BankSettlementCsvUploadSerializer,
    BusinessTransactionCsvUploadSerializer,
    GatewayTransactionCsvUploadSerializer,
    ImportBatchResultSummarySerializer,
    ImportBatchSerializer,
    ImportJobStatusSerializer,
    ImportWorkerHealthSerializer,
    MarkImportBatchFailedSerializer,
)
from apps.imports.services import (
    build_batch_result_summary,
    get_import_batches_queryset,
    get_import_worker_health,
)
from apps.imports.validators import CsvValidationError
from apps.payments.parsers import BoundedJSONParser
from apps.users.permissions import IsAdminOrFinanceRole, IsAdminRole
from apps.users.validators import validate_allowed_query_params

IMPORT_BATCHES_ALLOWED_QUERY_PARAMS = frozenset({"page", "source_type", "import_status"})
IMPORT_JOBS_ALLOWED_QUERY_PARAMS = frozenset({"page", "status", "source_type"})
IMPORT_WORKER_HEALTH_ALLOWED_QUERY_PARAMS = frozenset()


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


class ImportBatchStatusView(APIView):
    """Retrieve uploader-scoped async job status and progress for an import batch."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        job = get_object_or_404(
            ImportJob.objects.select_related("import_batch").filter(
                import_batch__uploaded_by=request.user
            ),
            import_batch_id=pk,
        )
        return Response(ImportJobStatusSerializer(job).data, status=status.HTTP_200_OK)


class ImportJobListView(APIView):
    """List asynchronous import jobs owned by the authenticated ADMIN or FINANCE user."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=IMPORT_JOBS_ALLOWED_QUERY_PARAMS)
        queryset = ImportJob.objects.select_related("import_batch").filter(
            import_batch__uploaded_by=request.user
        )

        raw_status = request.query_params.get("status")
        if raw_status is not None:
            normalized_status = raw_status.strip().upper()
            if normalized_status not in ImportJob.JobStatus.values:
                raise ValidationError({"status": f"Invalid job status '{raw_status}'."})
            queryset = queryset.filter(status=normalized_status)

        raw_source = request.query_params.get("source_type")
        if raw_source is not None:
            normalized_source = raw_source.strip().upper()
            if normalized_source not in ImportBatch.SourceType.values:
                raise ValidationError({"source_type": f"Invalid source_type '{raw_source}'."})
            queryset = queryset.filter(import_batch__source_type=normalized_source)

        queryset = queryset.order_by("-created_at", "-id")
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ImportJobStatusSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class ImportJobDetailView(APIView):
    """Retrieve status, progress, and bounded failure info for the caller's ImportJob."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request, pk: int) -> Response:
        job = get_object_or_404(
            ImportJob.objects.select_related("import_batch").filter(
                import_batch__uploaded_by=request.user
            ),
            pk=pk,
        )
        return Response(ImportJobStatusSerializer(job).data, status=status.HTTP_200_OK)


class BankSettlementUploadView(APIView):
    """Validate and queue a Bank Settlement CSV file for asynchronous processing."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Request) -> Response:
        return _handle_csv_upload(
            request=request,
            upload_serializer_class=BankSettlementCsvUploadSerializer,
            source_type=ImportBatch.SourceType.BANK,
        )


def _handle_csv_upload(
    *,
    request: Request,
    upload_serializer_class,
    source_type: str,
) -> Response:
    """Validate multipart CSV upload, stage atomically, and return HTTP 202 Accepted."""
    upload_serializer = upload_serializer_class(data=request.data)
    upload_serializer.is_valid(raise_exception=True)

    try:
        enqueued = enqueue_csv_import(
            user=request.user,
            source_type=source_type,
            uploaded_file=upload_serializer.validated_data["file"],
        )
    except CsvValidationError as exc:
        raise ValidationError({"file": exc.message}) from exc
    except QueueCapacityExceededError as cap_exc:
        return Response(
            {"detail": cap_exc.message, "code": cap_exc.code},
            status=cap_exc.status_code,
            headers={"Retry-After": str(cap_exc.retry_after_seconds)},
        )

    batch = enqueued["import_batch"]
    job = enqueued["import_job"]
    status_url = reverse("import-job-detail", args=[job.id])
    batch_status_url = reverse("import-batch-status", args=[batch.id])
    payload = {
        "batch_id": batch.id,
        "job_id": job.id,
        "source_type": batch.source_type,
        "file_name": batch.file_name,
        "import_status": batch.import_status,
        "job_status": job.status,
        "current_phase": job.current_phase,
        "status_url": status_url,
        "batch_status_url": batch_status_url,
        "message": "CSV import accepted and queued for asynchronous processing.",
    }
    return Response(
        AsyncImportAcceptedSerializer(payload).data,
        status=status.HTTP_202_ACCEPTED,
        headers={"Location": status_url},
    )


class BusinessTransactionUploadView(APIView):
    """Validate and queue a Business Transactions CSV file for asynchronous processing."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Request) -> Response:
        return _handle_csv_upload(
            request=request,
            upload_serializer_class=BusinessTransactionCsvUploadSerializer,
            source_type=ImportBatch.SourceType.BUSINESS,
        )


class GatewayTransactionUploadView(APIView):
    """Validate and queue a Gateway Transactions CSV file for asynchronous processing."""

    permission_classes = [IsAdminOrFinanceRole]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Request) -> Response:
        return _handle_csv_upload(
            request=request,
            upload_serializer_class=GatewayTransactionCsvUploadSerializer,
            source_type=ImportBatch.SourceType.GATEWAY,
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


class ImportWorkerHealthView(APIView):
    """Authenticated operational health & queue telemetry endpoint (ADMIN & FINANCE)."""

    permission_classes = [IsAdminOrFinanceRole]

    def get(self, request: Request) -> Response:
        validate_allowed_query_params(request, allowed=IMPORT_WORKER_HEALTH_ALLOWED_QUERY_PARAMS)
        payload = get_import_worker_health(user=request.user)
        return Response(
            ImportWorkerHealthSerializer(payload).data,
            status=status.HTTP_200_OK,
        )
