"""DRF serializers for exception list/detail responses and workflow transition inputs."""

from rest_framework import serializers

from apps.reconciliation.serializers import (
    ReconciliationActorSerializer,
    ReconciliationResultDetailSerializer,
    ReconciliationResultSerializer,
    _RejectUnexpectedKeysMixin,
)
from apps.users.models import AuditLog


class StrictWorkflowTextField(serializers.CharField):
    """String field rejecting non-string JSON types (int, bool, list, dict) cleanly."""

    def to_internal_value(self, data):
        if not isinstance(data, str):
            raise serializers.ValidationError("Must be a string.")
        return data


class _StrictWorkflowInputSerializer(_RejectUnexpectedKeysMixin, serializers.Serializer):
    """Shared strict base ensuring request payloads are JSON objects without unexpected keys."""

    def validate(self, attrs: dict) -> dict:
        if not isinstance(self.initial_data, dict):
            raise serializers.ValidationError("Request body must be a JSON object.")
        return super().validate(attrs)


class StartInvestigationSerializer(_StrictWorkflowInputSerializer):
    """Validate optional investigation_notes on POST /api/exceptions/<id>/investigate/."""

    ALLOWED_FIELDS = frozenset({"investigation_notes"})

    investigation_notes = StrictWorkflowTextField(
        required=False,
        allow_null=True,
        allow_blank=True,
        trim_whitespace=False,
        default="",
    )


class UpdateExceptionNotesSerializer(_StrictWorkflowInputSerializer):
    """Validate mandatory investigation_notes on PATCH /api/exceptions/<id>/notes/."""

    ALLOWED_FIELDS = frozenset({"investigation_notes"})

    investigation_notes = StrictWorkflowTextField(
        required=True,
        allow_blank=False,
        trim_whitespace=False,
    )


class ResolveExceptionSerializer(_StrictWorkflowInputSerializer):
    """Validate mandatory resolution_notes on POST /api/exceptions/<id>/resolve/."""

    ALLOWED_FIELDS = frozenset({"resolution_notes"})

    resolution_notes = StrictWorkflowTextField(
        required=True,
        allow_blank=False,
        trim_whitespace=False,
    )


class ReopenExceptionSerializer(_StrictWorkflowInputSerializer):
    """Validate mandatory reopen_reason on POST /api/exceptions/<id>/reopen/."""

    ALLOWED_FIELDS = frozenset({"reopen_reason"})

    reopen_reason = StrictWorkflowTextField(
        required=True,
        allow_blank=False,
        trim_whitespace=False,
    )


class ExceptionAuditLogSerializer(serializers.ModelSerializer):
    """Read-only serializer for chronological exception workflow AuditLog entries."""

    actor = ReconciliationActorSerializer(source="user", read_only=True, allow_null=True)

    class Meta:
        model = AuditLog
        fields = [
            "id",
            "action",
            "actor",
            "description",
            "metadata",
            "created_at",
        ]
        read_only_fields = fields


class ExceptionListSerializer(ReconciliationResultSerializer):
    """Read-only exception list serializer extending ReconciliationResult with workflow fields."""

    investigated_by = ReconciliationActorSerializer(read_only=True, allow_null=True)
    resolved_by = ReconciliationActorSerializer(read_only=True, allow_null=True)
    reopened_by = ReconciliationActorSerializer(read_only=True, allow_null=True)

    class Meta(ReconciliationResultSerializer.Meta):
        fields = ReconciliationResultSerializer.Meta.fields + [
            "investigation_notes",
            "investigated_by",
            "investigated_at",
            "resolution_notes",
            "resolved_by",
            "resolved_at",
            "reopen_reason",
            "reopened_by",
            "reopened_at",
        ]
        read_only_fields = fields


class ExceptionDetailSerializer(ReconciliationResultDetailSerializer):
    """Read-only exception detail serializer with linked context, workflow state, and audit history."""

    investigated_by = ReconciliationActorSerializer(read_only=True, allow_null=True)
    resolved_by = ReconciliationActorSerializer(read_only=True, allow_null=True)
    reopened_by = ReconciliationActorSerializer(read_only=True, allow_null=True)
    audit_history = serializers.SerializerMethodField()

    class Meta(ReconciliationResultDetailSerializer.Meta):
        fields = ReconciliationResultDetailSerializer.Meta.fields + [
            "investigation_notes",
            "investigated_by",
            "investigated_at",
            "resolution_notes",
            "resolved_by",
            "resolved_at",
            "reopen_reason",
            "reopened_by",
            "reopened_at",
            "audit_history",
        ]
        read_only_fields = fields

    def get_audit_history(self, obj) -> list[dict]:
        """Serialize preloaded chronological AuditLog events passed in serializer context."""
        events = self.context.get("audit_history", ())
        return ExceptionAuditLogSerializer(events, many=True).data
