"""Serializers for import batch listing, details, and result summaries."""

from rest_framework import serializers

from apps.imports.models import ImportBatch, ImportJob


class UploaderSummarySerializer(serializers.Serializer):
    """Lightweight read-only uploader identity embedded on ImportBatch responses."""

    id = serializers.IntegerField(read_only=True)
    username = serializers.CharField(read_only=True)
    role = serializers.CharField(read_only=True)


class ImportBatchSerializer(serializers.ModelSerializer):
    """Read-only serializer for ImportBatch records."""

    uploaded_by = UploaderSummarySerializer(read_only=True)
    is_eligible_for_reconciliation = serializers.BooleanField(read_only=True)

    class Meta:
        model = ImportBatch
        fields = [
            "id",
            "source_type",
            "file_name",
            "file_hash",
            "total_records",
            "successful_records",
            "failed_records",
            "import_status",
            "is_eligible_for_reconciliation",
            "uploaded_at",
            "uploaded_by",
        ]
        read_only_fields = fields


class RowImportErrorSerializer(serializers.Serializer):
    """Read-only row-level validation error reported in bank settlement upload responses."""

    row = serializers.IntegerField(read_only=True)
    error = serializers.CharField(read_only=True)


class ImportBatchResultSummarySerializer(serializers.Serializer):
    """Read-only serializer for import batch summary and eligibility status."""

    batch_id = serializers.IntegerField(read_only=True)
    source_type = serializers.CharField(read_only=True)
    file_name = serializers.CharField(read_only=True)
    import_status = serializers.CharField(read_only=True)
    total_records = serializers.IntegerField(read_only=True)
    successful_records = serializers.IntegerField(read_only=True)
    failed_records = serializers.IntegerField(read_only=True)
    settlements_created = serializers.IntegerField(read_only=True)
    is_eligible_for_reconciliation = serializers.BooleanField(read_only=True)
    warning = serializers.CharField(allow_null=True, read_only=True)
    message = serializers.CharField(read_only=True)
    failure_reason = serializers.CharField(read_only=True)
    errors = RowImportErrorSerializer(many=True, read_only=True)


class AsyncImportAcceptedSerializer(serializers.Serializer):
    """Read-only response serializer returned on HTTP 202 Accepted CSV submission."""

    batch_id = serializers.IntegerField(read_only=True)
    job_id = serializers.IntegerField(read_only=True)
    source_type = serializers.CharField(read_only=True)
    file_name = serializers.CharField(read_only=True)
    import_status = serializers.CharField(read_only=True)
    job_status = serializers.CharField(read_only=True)
    current_phase = serializers.CharField(read_only=True)
    status_url = serializers.CharField(read_only=True)
    batch_status_url = serializers.CharField(read_only=True)
    message = serializers.CharField(read_only=True)


class ImportJobStatusSerializer(serializers.ModelSerializer):
    """
    Read-only serializer for per-user asynchronous ImportJob status, progress, and bounded failures.

    Intentionally excludes execution_token, staged BYTEA bytes, internal worker PIDs,
    and raw exception tracebacks.
    """

    job_id = serializers.IntegerField(source="id", read_only=True)
    batch_id = serializers.IntegerField(source="import_batch_id", read_only=True)
    source_type = serializers.CharField(source="import_batch.source_type", read_only=True)
    file_name = serializers.CharField(source="import_batch.file_name", read_only=True)
    import_status = serializers.CharField(source="import_batch.import_status", read_only=True)
    job_status = serializers.CharField(source="status", read_only=True)
    total_records = serializers.IntegerField(source="import_batch.total_records", read_only=True)
    successful_records = serializers.IntegerField(source="import_batch.successful_records", read_only=True)
    failed_records = serializers.IntegerField(source="import_batch.failed_records", read_only=True)
    settlements_created = serializers.IntegerField(source="import_batch.settlements_created", read_only=True)
    is_eligible_for_reconciliation = serializers.BooleanField(
        source="import_batch.is_eligible_for_reconciliation",
        read_only=True,
    )
    error_summary = RowImportErrorSerializer(
        source="import_batch.error_summary",
        many=True,
        read_only=True,
    )

    class Meta:
        model = ImportJob
        fields = [
            "job_id",
            "batch_id",
            "source_type",
            "file_name",
            "import_status",
            "job_status",
            "current_phase",
            "attempt_count",
            "retry_count",
            "max_attempts",
            "processed_records",
            "bytes_processed",
            "total_records",
            "successful_records",
            "failed_records",
            "settlements_created",
            "is_eligible_for_reconciliation",
            "failure_reason",
            "last_error_code",
            "error_summary",
            "available_at",
            "heartbeat_at",
            "lease_expires_at",
            "started_at",
            "completed_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class BankSettlementUploadResultSerializer(ImportBatchResultSummarySerializer):
    """Read-only response serializer for bank settlement CSV uploads."""

    settlements_created = serializers.IntegerField(read_only=True)
    errors = RowImportErrorSerializer(many=True, read_only=True)


class PaymentTransactionCsvUploadSerializer(serializers.Serializer):
    """Validate multipart upload fields with an explicit required CSV FileField."""

    file = serializers.FileField(required=True, allow_null=False)

    def validate(self, attrs: dict) -> dict:
        if hasattr(self.initial_data, "keys"):
            unexpected = sorted(set(self.initial_data.keys()) - set(self.fields.keys()))
            if unexpected:
                raise serializers.ValidationError(
                    f"Unsupported field(s) provided: {', '.join(unexpected)}."
                )
        return attrs


class BankSettlementCsvUploadSerializer(PaymentTransactionCsvUploadSerializer):
    """Upload serializer for Bank Settlement CSV uploads."""


class PaymentTransactionUploadResultSerializer(ImportBatchResultSummarySerializer):
    """Read-only response serializer for payment transaction CSV uploads."""

    transactions_created = serializers.IntegerField(read_only=True)
    errors = RowImportErrorSerializer(many=True, read_only=True)


class BusinessTransactionCsvUploadSerializer(PaymentTransactionCsvUploadSerializer):
    """Upload serializer for Business Transaction CSV uploads."""


class BusinessTransactionUploadResultSerializer(PaymentTransactionUploadResultSerializer):
    """Read-only response serializer for business transaction CSV uploads."""


class GatewayTransactionCsvUploadSerializer(PaymentTransactionCsvUploadSerializer):
    """Upload serializer for Gateway Transaction CSV uploads."""


class GatewayTransactionUploadResultSerializer(PaymentTransactionUploadResultSerializer):
    """Read-only response serializer for gateway transaction CSV uploads."""


class MarkImportBatchFailedSerializer(serializers.Serializer):
    """Validate optional reason when an Admin marks a stale PROCESSING batch FAILED."""

    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default="",
    )


class ImportWorkerHealthSerializer(serializers.Serializer):
    """Read-only serializer for authenticated import queue and worker-liveness metrics."""

    status = serializers.CharField(read_only=True)
    worker_liveness = serializers.CharField(read_only=True)
    queued_jobs = serializers.IntegerField(read_only=True)
    claimable_queued_jobs = serializers.IntegerField(read_only=True)
    processing_jobs = serializers.IntegerField(read_only=True)
    active_leased_jobs = serializers.IntegerField(read_only=True)
    recent_heartbeat_jobs = serializers.IntegerField(read_only=True)
    active_db_backends = serializers.IntegerField(read_only=True)
    failed_jobs = serializers.IntegerField(read_only=True)
    completed_jobs = serializers.IntegerField(read_only=True)
    expired_leases = serializers.IntegerField(read_only=True)
    oldest_queued_job_age_seconds = serializers.FloatField(read_only=True, allow_null=True)
    oldest_claimable_job_age_seconds = serializers.FloatField(read_only=True, allow_null=True)
    staged_files_count = serializers.IntegerField(read_only=True)
    staged_storage_bytes = serializers.IntegerField(read_only=True)
    expired_staged_files = serializers.IntegerField(read_only=True)
    lease_seconds = serializers.IntegerField(read_only=True)
