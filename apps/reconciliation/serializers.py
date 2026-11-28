"""Serializers for reconciliation triggers, stale-run recovery, runs, and results."""

from decimal import Decimal

from rest_framework import serializers

from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun


class StrictBooleanField(serializers.Field):
    """Strict JSON boolean field rejecting coerced strings, integers, floats, and nulls."""

    def to_internal_value(self, data):
        if not isinstance(data, bool):
            raise serializers.ValidationError("Must be a boolean (true or false).")
        return data

    def to_representation(self, value) -> bool:
        return bool(value)


class ReconciliationDecimalField(serializers.Field):
    """Read-only Decimal serializer field outputting fixed 2-decimal strings or None."""

    def to_representation(self, value) -> str | None:
        if value is None:
            return None
        if isinstance(value, float):
            raise TypeError("Reconciliation monetary fields must use Decimal, never float.")
        return f"{Decimal(value):.2f}"


class _RejectUnexpectedKeysMixin:
    """Reject any request keys outside ALLOWED_FIELDS on write input serializers."""

    ALLOWED_FIELDS: frozenset[str] = frozenset()

    def validate(self, attrs: dict) -> dict:
        if isinstance(self.initial_data, dict):
            unexpected = sorted(set(self.initial_data.keys()) - self.ALLOWED_FIELDS)
            if unexpected:
                raise serializers.ValidationError(
                    f"Unexpected field(s): {', '.join(unexpected)}."
                )
        return attrs


class TriggerReconciliationSerializer(_RejectUnexpectedKeysMixin, serializers.Serializer):
    """Validate POST /api/reconciliation/runs/ trigger requests."""

    ALLOWED_FIELDS = frozenset({"confirm_rerun"})

    confirm_rerun = StrictBooleanField(required=False, default=False)


class MarkReconciliationRunFailedSerializer(_RejectUnexpectedKeysMixin, serializers.Serializer):
    """Validate optional reason when an ADMIN marks a stale RUNNING run as FAILED."""

    ALLOWED_FIELDS = frozenset({"reason"})

    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default="",
    )

    def validate_reason(self, value: str) -> str:
        raw = self.initial_data.get("reason") if isinstance(self.initial_data, dict) else value
        if raw is not None and not isinstance(raw, str):
            raise serializers.ValidationError("reason must be a string.")
        return value.strip()


class ReconciliationActorSerializer(serializers.Serializer):
    """Read-only summary of the user who triggered a reconciliation run."""

    id = serializers.IntegerField(read_only=True)
    username = serializers.CharField(read_only=True)
    role = serializers.CharField(read_only=True)


class ReconciliationRunSerializer(serializers.ModelSerializer):
    """Read-only list serializer for ReconciliationRun records."""

    triggered_by = ReconciliationActorSerializer(read_only=True)

    class Meta:
        model = ReconciliationRun
        fields = [
            "id",
            "run_status",
            "scope_hash",
            "is_rerun",
            "has_partial_bank_import",
            "partial_import_warnings",
            "total_records",
            "matched_count",
            "mismatched_count",
            "business_batch_count",
            "gateway_batch_count",
            "bank_batch_count",
            "error_message",
            "triggered_by",
            "started_at",
            "completed_at",
        ]
        read_only_fields = fields


class ReconciliationRunDetailSerializer(ReconciliationRunSerializer):
    """Read-only detail serializer including the frozen 7-list snapshot scope."""

    class Meta(ReconciliationRunSerializer.Meta):
        fields = ReconciliationRunSerializer.Meta.fields + ["snapshot_scope"]
        read_only_fields = fields


class ReconciliationBusinessTransactionSummarySerializer(serializers.ModelSerializer):
    """Read-only BusinessTransaction summary embedded on result details."""

    amount = ReconciliationDecimalField(read_only=True)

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
        ]
        read_only_fields = fields


class ReconciliationGatewayTransactionSummarySerializer(serializers.ModelSerializer):
    """Read-only GatewayTransaction summary embedded on result details."""

    amount = ReconciliationDecimalField(read_only=True)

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
        ]
        read_only_fields = fields


class ReconciliationBankSettlementSummarySerializer(serializers.ModelSerializer):
    """Read-only BankSettlement summary embedded on result details."""

    gross_amount = ReconciliationDecimalField(read_only=True)
    fee_amount = ReconciliationDecimalField(read_only=True)
    refund_amount = ReconciliationDecimalField(read_only=True)
    adjustment_amount = ReconciliationDecimalField(read_only=True)
    net_amount = ReconciliationDecimalField(read_only=True)

    class Meta:
        model = BankSettlement
        fields = [
            "id",
            "settlement_reference",
            "settlement_date",
            "currency",
            "gross_amount",
            "fee_amount",
            "refund_amount",
            "adjustment_amount",
            "net_amount",
        ]
        read_only_fields = fields


class ReconciliationSettlementItemSummarySerializer(serializers.ModelSerializer):
    """Read-only snapshot-scoped BankSettlementItem summary for result details."""

    settlement_id = serializers.IntegerField(source="settlement.id", read_only=True)
    settlement_reference = serializers.CharField(
        source="settlement.settlement_reference",
        read_only=True,
    )
    settlement_currency = serializers.CharField(
        source="settlement.currency",
        read_only=True,
    )
    gateway_transaction_id = serializers.CharField(
        source="gateway_transaction.gateway_transaction_id",
        read_only=True,
    )
    gateway_currency = serializers.CharField(
        source="gateway_transaction.currency",
        read_only=True,
    )
    item_amount = ReconciliationDecimalField(read_only=True)

    class Meta:
        model = BankSettlementItem
        fields = [
            "id",
            "settlement_id",
            "settlement_reference",
            "settlement_currency",
            "gateway_transaction_id",
            "gateway_currency",
            "item_amount",
            "row_number",
        ]
        read_only_fields = fields


class ReconciliationResultSerializer(serializers.ModelSerializer):
    """Read-only lightweight list serializer for ReconciliationResult records."""

    business_amount = ReconciliationDecimalField(read_only=True)
    gateway_amount = ReconciliationDecimalField(read_only=True)
    settlement_item_amount = ReconciliationDecimalField(read_only=True)
    stage1_amount_difference = ReconciliationDecimalField(read_only=True)
    stage2_amount_difference = ReconciliationDecimalField(read_only=True)
    amount_difference = ReconciliationDecimalField(read_only=True)

    class Meta:
        model = ReconciliationResult
        fields = [
            "id",
            "reconciliation_run",
            "record_type",
            "order_id",
            "business_transaction",
            "gateway_transaction",
            "bank_settlement",
            "payment_match_status",
            "settlement_match_status",
            "review_status",
            "comparison_stage",
            "business_amount",
            "business_currency",
            "gateway_amount",
            "gateway_currency",
            "settlement_item_amount",
            "settlement_currency",
            "stage1_amount_difference",
            "stage2_amount_difference",
            "amount_difference",
            "has_partial_bank_import_warning",
            "mismatch_reasons",
            "created_at",
        ]
        read_only_fields = fields


class ReconciliationResultDetailSerializer(ReconciliationResultSerializer):
    """Read-only detail serializer resolving linked entities and snapshot settlement items."""

    business_transaction = ReconciliationBusinessTransactionSummarySerializer(
        read_only=True,
        allow_null=True,
    )
    gateway_transaction = ReconciliationGatewayTransactionSummarySerializer(
        read_only=True,
        allow_null=True,
    )
    bank_settlement = ReconciliationBankSettlementSummarySerializer(
        read_only=True,
        allow_null=True,
    )
    settlement_items = serializers.SerializerMethodField()

    class Meta(ReconciliationResultSerializer.Meta):
        fields = ReconciliationResultSerializer.Meta.fields + ["settlement_items"]
        read_only_fields = fields

    def get_settlement_items(self, obj: ReconciliationResult) -> list[dict]:
        """
        Resolve snapshot-scoped settlement items cleanly without N+1 queries.

        - ORDER_TRANSACTION uses prefetched `gateway_transaction.settlement_items` (or `[]` when null).
        - SETTLEMENT_GROSS uses prefetched `bank_settlement.items` (or `[]` when null).
        Only items present in `reconciliation_run.snapshot_scope["bank_settlement_item_ids"]`
        are returned so later imports never leak into historical results.
        """
        snapshot_scope = getattr(obj.reconciliation_run, "snapshot_scope", None) or {}
        allowed_item_ids = set(snapshot_scope.get("bank_settlement_item_ids") or ())

        if obj.record_type == ReconciliationResult.RecordType.ORDER_TRANSACTION:
            if obj.gateway_transaction is None:
                return []
            items = [
                item
                for item in obj.gateway_transaction.settlement_items.all()
                if item.id in allowed_item_ids
            ]
        elif obj.record_type == ReconciliationResult.RecordType.SETTLEMENT_GROSS:
            if obj.bank_settlement is None:
                return []
            items = [
                item
                for item in obj.bank_settlement.items.all()
                if item.id in allowed_item_ids
            ]
        else:
            return []

        return ReconciliationSettlementItemSummarySerializer(items, many=True).data
