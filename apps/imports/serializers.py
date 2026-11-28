"""Serializers for import batch listing, details, and result summaries."""

from rest_framework import serializers

from apps.imports.models import ImportBatch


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


class ImportBatchResultSummarySerializer(serializers.Serializer):
    """Read-only serializer for import batch summary and eligibility status."""

    batch_id = serializers.IntegerField(read_only=True)
    source_type = serializers.CharField(read_only=True)
    file_name = serializers.CharField(read_only=True)
    import_status = serializers.CharField(read_only=True)
    total_records = serializers.IntegerField(read_only=True)
    successful_records = serializers.IntegerField(read_only=True)
    failed_records = serializers.IntegerField(read_only=True)
    is_eligible_for_reconciliation = serializers.BooleanField(read_only=True)
    warning = serializers.CharField(allow_null=True, read_only=True)
    message = serializers.CharField(read_only=True)
