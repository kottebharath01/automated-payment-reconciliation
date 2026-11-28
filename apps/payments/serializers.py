"""Serializers for Business Transactions, Gateway Transactions, and Order Lookup."""

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.imports.models import ImportBatch
from apps.payments.models import BusinessTransaction, GatewayTransaction
from apps.payments.validators import (
    validate_import_batch_eligibility,
    validate_monetary_amount,
    validate_payment_currency,
    validate_payment_datetime,
    validate_transaction_identifier,
    validate_transaction_status,
)


class MonetaryAmountField(serializers.Field):
    """
    DRF field for V1 Decimal monetary values without silent rounding or float coercion.

    Rejects booleans and raw Python floats; formats outputs as 2-decimal strings.
    """

    def to_internal_value(self, data):
        try:
            return validate_monetary_amount(
                data,
                field_name=self.field_name or "amount",
                allow_zero=False,
                allow_negative=False,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def to_representation(self, value) -> str:
        return f"{value:.2f}"


class AwareDateTimeInputField(serializers.Field):
    """DRF input field enforcing timezone-aware ISO-8601 datetimes (no date-only values)."""

    def to_internal_value(self, data):
        try:
            return validate_payment_datetime(
                data,
                field_name=self.field_name or "transaction_date",
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def to_representation(self, value):
        return value


class TransactionActorSerializer(serializers.Serializer):
    """Lightweight read-only actor identity embedded on transaction responses."""

    id = serializers.IntegerField(read_only=True)
    username = serializers.CharField(read_only=True)
    role = serializers.CharField(read_only=True)


class ImportBatchRefSerializer(serializers.Serializer):
    """Lightweight read-only ImportBatch summary embedded when a transaction is batch-linked."""

    id = serializers.IntegerField(read_only=True)
    source_type = serializers.CharField(read_only=True)
    file_name = serializers.CharField(read_only=True)
    import_status = serializers.CharField(read_only=True)


class BusinessTransactionSerializer(serializers.ModelSerializer):
    """Read-only serializer for BusinessTransaction records."""

    amount = MonetaryAmountField(read_only=True)
    import_batch = ImportBatchRefSerializer(read_only=True, allow_null=True)
    created_by = TransactionActorSerializer(read_only=True, allow_null=True)

    class Meta:
        model = BusinessTransaction
        fields = [
            "id",
            "business_transaction_id",
            "order_id",
            "amount",
            "currency",
            "payment_status",
            "transaction_date",
            "import_batch",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class GatewayTransactionSerializer(serializers.ModelSerializer):
    """Read-only serializer for GatewayTransaction records."""

    amount = MonetaryAmountField(read_only=True)
    import_batch = ImportBatchRefSerializer(read_only=True, allow_null=True)
    created_by = TransactionActorSerializer(read_only=True, allow_null=True)

    class Meta:
        model = GatewayTransaction
        fields = [
            "id",
            "gateway_transaction_id",
            "order_id",
            "amount",
            "currency",
            "payment_status",
            "transaction_date",
            "import_batch",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class _BaseCreateTransactionSerializer(serializers.Serializer):
    """Shared validation logic for creating Business and Gateway transactions."""

    EXPECTED_SOURCE_TYPE: str = ""
    DISALLOWED_INPUT_FIELDS = {"id", "created_by", "created_at", "updated_at"}

    order_id = serializers.CharField(max_length=100, trim_whitespace=False)
    amount = MonetaryAmountField()
    currency = serializers.CharField(trim_whitespace=False)
    payment_status = serializers.CharField(trim_whitespace=False)
    transaction_date = AwareDateTimeInputField()
    import_batch_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        default=None,
    )

    def validate(self, attrs: dict) -> dict:
        """Prevent mass assignment of server-managed audit and identity fields."""
        if isinstance(self.initial_data, dict):
            attempted = self.DISALLOWED_INPUT_FIELDS.intersection(self.initial_data.keys())
            if attempted:
                raise serializers.ValidationError(
                    f"Server-managed fields cannot be supplied: {', '.join(sorted(attempted))}."
                )
        return attrs

    def validate_order_id(self, value: str) -> str:
        try:
            return validate_transaction_identifier(value, field_name="order_id")
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def validate_currency(self, value: str) -> str:
        try:
            return validate_payment_currency(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def validate_payment_status(self, value: str) -> str:
        try:
            return validate_transaction_status(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def validate_import_batch_id(self, value: int | None) -> ImportBatch | None:
        """Resolve optional import_batch_id and verify Phase 3 source & eligibility."""
        if value is None:
            return None
        batch = ImportBatch.objects.filter(pk=value).first()
        if batch is None:
            raise serializers.ValidationError(f"ImportBatch #{value} does not exist.")
        try:
            return validate_import_batch_eligibility(
                batch,
                expected_source_type=self.EXPECTED_SOURCE_TYPE,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class CreateBusinessTransactionSerializer(_BaseCreateTransactionSerializer):
    """Input serializer for creating a BusinessTransaction."""

    EXPECTED_SOURCE_TYPE = ImportBatch.SourceType.BUSINESS

    business_transaction_id = serializers.CharField(max_length=100, trim_whitespace=False)

    def validate_business_transaction_id(self, value: str) -> str:
        try:
            return validate_transaction_identifier(
                value,
                field_name="business_transaction_id",
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class CreateGatewayTransactionSerializer(_BaseCreateTransactionSerializer):
    """Input serializer for creating a GatewayTransaction."""

    EXPECTED_SOURCE_TYPE = ImportBatch.SourceType.GATEWAY

    gateway_transaction_id = serializers.CharField(max_length=100, trim_whitespace=False)

    def validate_gateway_transaction_id(self, value: str) -> str:
        try:
            return validate_transaction_identifier(
                value,
                field_name="gateway_transaction_id",
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class OrderTransactionPairSerializer(serializers.Serializer):
    """Read-only serializer representing Business & Gateway transactions matched by order_id."""

    order_id = serializers.CharField(read_only=True)
    has_business_transaction = serializers.BooleanField(read_only=True)
    has_gateway_transaction = serializers.BooleanField(read_only=True)
    business_transaction = BusinessTransactionSerializer(read_only=True, allow_null=True)
    gateway_transaction = GatewayTransactionSerializer(read_only=True, allow_null=True)
