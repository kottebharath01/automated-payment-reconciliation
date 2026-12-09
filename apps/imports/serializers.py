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


class RowImportErrorSerializer(serializers.Serializer):
    """Read-only row-level validation error reported in bank settlement upload responses."""

    row = serializers.IntegerField(read_only=True)
    error = serializers.CharField(read_only=True)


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
