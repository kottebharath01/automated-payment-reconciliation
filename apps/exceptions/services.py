"""Service layer for exception querying, workflow state transitions, and audit history."""

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.exceptions.exceptions import ExceptionWorkflowConflictError
from apps.payments.validators import validate_transaction_identifier
from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.reconciliation.recovery_services import _is_lock_not_available
from apps.reconciliation.services import (
    _parse_choice_filter,
    _parse_positive_int_filter,
    get_reconciliation_results_queryset,
)
from apps.users.audit_services import record_audit_log
from apps.users.models import AuditLog, User
from apps.users.permissions import extract_valid_actor_pk, require_active_user_actor

logger = logging.getLogger(__name__)

DEFAULT_EXCEPTION_LOCK_TIMEOUT_MS = 3000
MAX_WORKFLOW_NOTE_LENGTH = 2000
MAX_MISMATCH_REASON_FILTER_LENGTH = 1000
EXCEPTION_AUDIT_ENTITY_TYPE = "RECONCILIATION_RESULT"
EXCEPTION_ACTOR_AUTH_MESSAGE = (
    "Only active ADMIN or FINANCE users are authorized to access or manage exceptions."
)

AUDIT_ACTION_INVESTIGATION_STARTED = "EXCEPTION_INVESTIGATION_STARTED"
AUDIT_ACTION_NOTES_UPDATED = "EXCEPTION_NOTES_UPDATED"
AUDIT_ACTION_RESOLVED = "EXCEPTION_RESOLVED"
AUDIT_ACTION_REOPENED = "EXCEPTION_REOPENED"

EXCEPTION_ALLOWED_REVIEW_STATUSES: tuple[str, ...] = (
    ReconciliationResult.ReviewStatus.OPEN,
    ReconciliationResult.ReviewStatus.INVESTIGATING,
    ReconciliationResult.ReviewStatus.RESOLVED,
)


@dataclass(frozen=True)
class _WorkflowMutationOutput:
    """Internal payload returned by a workflow transition mutator before persistence."""

    update_fields: list[str]
    description: str
    action_metadata: dict[str, Any]


def _require_exception_actor(user: Any, *, lock: bool = False) -> User:
    """Fetch and validate that the caller is an active authenticated ADMIN or FINANCE user."""
    return require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=EXCEPTION_ACTOR_AUTH_MESSAGE,
        lock=lock,
    )


def _validate_positive_result_id(result_id: Any) -> int:
    """Validate that result_id is a positive integer, explicitly rejecting booleans."""
    if isinstance(result_id, bool) or not isinstance(result_id, int) or result_id <= 0:
        raise ValidationError({"result_id": "result_id must be a positive integer."})
    return result_id


def _validate_workflow_text(
    raw_text: Any,
    *,
    field_name: str,
    required: bool,
) -> str:
    """
    Normalize newlines, reject control characters, enforce 2000-char limit without truncation.

    Allows optional blank/None input only when `required=False`.
    """
    if raw_text is None:
        if required:
            raise ValidationError({field_name: f"{field_name} is required and must be a string."})
        return ""

    if not isinstance(raw_text, str):
        raise ValidationError({field_name: f"{field_name} must be a string."})

    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    if any(
        (ord(ch) < 32 and ch not in ("\n", "\t")) or ord(ch) == 127
        for ch in normalized
    ):
        raise ValidationError(
            {field_name: f"{field_name} contains disallowed control characters."}
        )

    cleaned = normalized.strip()
    if not cleaned:
        if required:
            raise ValidationError(
                {field_name: f"{field_name} is required and cannot be empty or whitespace."}
            )
        return ""

    if len(cleaned) > MAX_WORKFLOW_NOTE_LENGTH:
        raise ValidationError(
            {
                field_name: (
                    f"{field_name} must not exceed {MAX_WORKFLOW_NOTE_LENGTH} characters."
                )
            }
        )
    return cleaned


def _parse_mismatch_reason_filter(raw_reason: Any) -> str:
    """Validate an exact mismatch-reason filter string without enabling substring matching."""
    if not isinstance(raw_reason, str):
        raise ValidationError({"mismatch_reason": "mismatch_reason must be a string."})

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_reason):
        raise ValidationError(
            {"mismatch_reason": "mismatch_reason contains disallowed control characters."}
        )

    cleaned = raw_reason.strip()
    if not cleaned:
        raise ValidationError(
            {"mismatch_reason": "mismatch_reason cannot be empty or whitespace."}
        )

    if len(cleaned) > MAX_MISMATCH_REASON_FILTER_LENGTH:
        raise ValidationError(
            {
                "mismatch_reason": (
                    f"mismatch_reason must not exceed {MAX_MISMATCH_REASON_FILTER_LENGTH} characters."
                )
            }
        )
    return cleaned


def _get_exception_lock_timeout_ms() -> int:
    """Return configured PostgreSQL lock_timeout in milliseconds with safe fallback."""
    raw_timeout = getattr(
        settings,
        "EXCEPTION_LOCK_TIMEOUT_MS",
        DEFAULT_EXCEPTION_LOCK_TIMEOUT_MS,
    )
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or raw_timeout <= 0:
        return DEFAULT_EXCEPTION_LOCK_TIMEOUT_MS
    return raw_timeout


def _build_workflow_history_snapshot(result: ReconciliationResult) -> dict[str, Any]:
    """Capture all nine workflow fields in JSON-safe form prior to a state mutation."""
    return {
        "investigation_notes": result.investigation_notes,
        "investigated_by_id": result.investigated_by_id,
        "investigated_at": result.investigated_at.isoformat() if result.investigated_at else None,
        "resolution_notes": result.resolution_notes,
        "resolved_by_id": result.resolved_by_id,
        "resolved_at": result.resolved_at.isoformat() if result.resolved_at else None,
        "reopen_reason": result.reopen_reason,
        "reopened_by_id": result.reopened_by_id,
        "reopened_at": result.reopened_at.isoformat() if result.reopened_at else None,
    }


def _get_exception_audit_history_queryset(*, result_id: int) -> QuerySet[AuditLog]:
    """Private helper querying chronological AuditLog rows for a verified exception ID."""
    return (
        AuditLog.objects.filter(
            entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
            entity_id=str(result_id),
        )
        .select_related("user")
        .order_by("created_at", "id")
    )


def _execute_locked_workflow_transition(
    *,
    result_id: int,
    user: User,
    expected_current_status: str,
    action_label: str,
    audit_action: str,
    apply_mutation: Callable[[ReconciliationResult, User], _WorkflowMutationOutput],
) -> ReconciliationResult:
    """
    Lock actor and ReconciliationResult rows inside an atomic block, verify invariants,
    apply mutation, and record a complete AuditLog event before committing.
    """
    extract_valid_actor_pk(user, message=EXCEPTION_ACTOR_AUTH_MESSAGE)
    timeout_ms = _get_exception_lock_timeout_ms()

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL lock_timeout = '{timeout_ms}ms'")

            validated_user = _require_exception_actor(user, lock=True)

            result = (
                ReconciliationResult.objects.select_for_update(of=("self",))
                .select_related("reconciliation_run")
                .filter(pk=result_id)
                .first()
            )
            if result is None:
                raise NotFound(f"Exception #{result_id} does not exist.")

            if result.reconciliation_run.run_status != ReconciliationRun.RunStatus.COMPLETED:
                raise ExceptionWorkflowConflictError(
                    detail=(
                        f"Cannot {action_label} for ReconciliationResult #{result.id} because "
                        f"reconciliation_run #{result.reconciliation_run_id} has status "
                        f"'{result.reconciliation_run.run_status}' (expected 'COMPLETED')."
                    )
                )

            if result.review_status == ReconciliationResult.ReviewStatus.NOT_REQUIRED:
                raise ExceptionWorkflowConflictError(
                    detail=(
                        f"ReconciliationResult #{result.id} has review_status 'NOT_REQUIRED' "
                        "and is not an exception."
                    )
                )

            if result.review_status != expected_current_status:
                raise ExceptionWorkflowConflictError(
                    detail=(
                        f"Cannot {action_label} for ReconciliationResult #{result.id} while "
                        f"review_status is '{result.review_status}' "
                        f"(expected '{expected_current_status}')."
                    )
                )

            previous_review_status = result.review_status
            previous_snapshot = _build_workflow_history_snapshot(result)
            mutation_output = apply_mutation(result, validated_user)

            result.save(update_fields=mutation_output.update_fields)

            metadata: dict[str, Any] = {
                "reconciliation_run_id": result.reconciliation_run_id,
                "reconciliation_result_id": result.id,
                "order_id": result.order_id,
                "record_type": result.record_type,
                "previous_review_status": previous_review_status,
                "new_review_status": result.review_status,
                "previous_workflow_state": previous_snapshot,
                **mutation_output.action_metadata,
            }

            record_audit_log(
                user=validated_user,
                action=audit_action,
                entity_type=EXCEPTION_AUDIT_ENTITY_TYPE,
                entity_id=str(result.id),
                description=mutation_output.description,
                metadata=metadata,
            )
            return result
    except OperationalError as exc:
        if _is_lock_not_available(exc):
            logger.warning(
                "Exception workflow action '%s' timed out waiting for row lock on result_id=%s (user='%s').",
                audit_action,
                result_id,
                getattr(user, "username", "unknown"),
            )
            raise ExceptionWorkflowConflictError(
                detail=(
                    f"Exception #{result_id} is currently locked by another concurrent "
                    "workflow operation. Please retry shortly."
                )
            ) from exc
        raise


def get_exceptions_queryset(
    *,
    user,
    reconciliation_run: str | int | None = None,
    review_status: str | None = None,
    record_type: str | None = None,
    payment_match_status: str | None = None,
    settlement_match_status: str | None = None,
    comparison_stage: str | None = None,
    has_partial_bank_import_warning: str | bool | None = None,
    business_currency: str | None = None,
    gateway_currency: str | None = None,
    settlement_currency: str | None = None,
    mismatch_reason: str | None = None,
    order_id: str | None = None,
    transaction_id: str | None = None,
    investigated_by: str | int | None = None,
    resolved_by: str | int | None = None,
    currency: str | None = None,
    include_detail: bool = False,
) -> QuerySet[ReconciliationResult]:
    """
    Return a strictly validated queryset of exception rows (excluding NOT_REQUIRED).

    Enforces active ADMIN/FINANCE authorization, reuses reconciliation queryset helpers,
    uses exact JSONB membership for `mismatch_reason`, searches verified transaction IDs,
    and avoids N+1 queries via select_related / detail prefetching.
    """
    _require_exception_actor(user)

    if currency is not None:
        raise ValidationError(
            {
                "currency": (
                    "Ambiguous 'currency' filter is not supported. Use 'business_currency', "
                    "'gateway_currency', or 'settlement_currency'."
                )
            }
        )

    validated_review_status: str | None = None
    if review_status is not None:
        validated_review_status = _parse_choice_filter(
            review_status,
            field_name="review_status",
            valid_choices=EXCEPTION_ALLOWED_REVIEW_STATUSES,
        )

    queryset = get_reconciliation_results_queryset(
        reconciliation_run_id=reconciliation_run,
        record_type=record_type,
        payment_match_status=payment_match_status,
        settlement_match_status=settlement_match_status,
        review_status=validated_review_status,
        order_id=order_id,
        business_currency=business_currency,
        gateway_currency=gateway_currency,
        settlement_currency=settlement_currency,
        has_partial_bank_import_warning=has_partial_bank_import_warning,
        include_detail=include_detail,
    ).exclude(review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED)

    if include_detail:
        queryset = queryset.select_related(
            "investigated_by",
            "resolved_by",
            "reopened_by",
        )
    else:
        queryset = queryset.select_related(
            "reconciliation_run",
            "business_transaction",
            "gateway_transaction",
            "bank_settlement",
            "investigated_by",
            "resolved_by",
            "reopened_by",
        )

    if comparison_stage is not None:
        queryset = queryset.filter(
            comparison_stage=_parse_choice_filter(
                comparison_stage,
                field_name="comparison_stage",
                valid_choices=ReconciliationResult.ComparisonStage.values,
            )
        )

    if mismatch_reason is not None:
        cleaned_reason = _parse_mismatch_reason_filter(mismatch_reason)
        queryset = queryset.filter(mismatch_reasons__contains=[cleaned_reason])

    if transaction_id is not None:
        try:
            cleaned_txn_id = validate_transaction_identifier(
                transaction_id,
                field_name="transaction_id",
            )
        except DjangoValidationError as exc:
            raise ValidationError({"transaction_id": exc.messages}) from exc
        queryset = queryset.filter(
            Q(business_transaction__business_transaction_id=cleaned_txn_id)
            | Q(gateway_transaction__gateway_transaction_id=cleaned_txn_id)
            | Q(bank_settlement__settlement_reference=cleaned_txn_id)
        )

    if investigated_by is not None:
        queryset = queryset.filter(
            investigated_by_id=_parse_positive_int_filter(
                investigated_by,
                field_name="investigated_by",
            )
        )

    if resolved_by is not None:
        queryset = queryset.filter(
            resolved_by_id=_parse_positive_int_filter(
                resolved_by,
                field_name="resolved_by",
            )
        )

    return queryset.order_by("reconciliation_run_id", "id")


def get_exception_detail(
    *,
    result_id: int,
    user,
) -> tuple[ReconciliationResult, list[AuditLog]]:
    """
    Retrieve a single exception row with linked entity summaries, prefetched settlement
    items, and chronological AuditLog history. Raises NotFound (404) for missing or
    NOT_REQUIRED rows.
    """
    _require_exception_actor(user)
    validated_id = _validate_positive_result_id(result_id)

    result = (
        get_reconciliation_results_queryset(include_detail=True)
        .exclude(review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED)
        .select_related("investigated_by", "resolved_by", "reopened_by")
        .filter(pk=validated_id)
        .first()
    )
    if result is None:
        raise NotFound(f"Exception #{validated_id} does not exist.")

    audit_history = list(_get_exception_audit_history_queryset(result_id=result.id))
    return result, audit_history


def get_exception_audit_history(*, result_id: int, user) -> QuerySet[AuditLog]:
    """
    Return the ordered AuditLog queryset for an existing exception result.

    Enforces active ADMIN/FINANCE authorization and rejects missing or NOT_REQUIRED records
    with NotFound (404).
    """
    _require_exception_actor(user)
    validated_id = _validate_positive_result_id(result_id)

    is_exception = (
        ReconciliationResult.objects.exclude(
            review_status=ReconciliationResult.ReviewStatus.NOT_REQUIRED
        )
        .filter(pk=validated_id)
        .exists()
    )
    if not is_exception:
        raise NotFound(f"Exception #{validated_id} does not exist.")

    return _get_exception_audit_history_queryset(result_id=validated_id)


def start_exception_investigation(
    *,
    result_id: int,
    user,
    investigation_notes: str | None = None,
) -> ReconciliationResult:
    """Transition an exception from OPEN to INVESTIGATING under a PostgreSQL row lock."""
    _require_exception_actor(user)
    validated_id = _validate_positive_result_id(result_id)
    cleaned_notes = _validate_workflow_text(
        investigation_notes,
        field_name="investigation_notes",
        required=False,
    )

    def _apply(result: ReconciliationResult, actor: User) -> _WorkflowMutationOutput:
        now = timezone.now()
        result.review_status = ReconciliationResult.ReviewStatus.INVESTIGATING
        result.investigation_notes = cleaned_notes
        result.investigated_by = actor
        result.investigated_at = now
        return _WorkflowMutationOutput(
            update_fields=[
                "review_status",
                "investigation_notes",
                "investigated_by",
                "investigated_at",
            ],
            description=(
                f"Started investigation on exception #{result.id} by user '{actor.username}'."
            ),
            action_metadata={
                "investigation_notes": result.investigation_notes,
                "investigated_by_id": actor.id,
                "investigated_at": now.isoformat(),
            },
        )

    return _execute_locked_workflow_transition(
        result_id=validated_id,
        user=user,
        expected_current_status=ReconciliationResult.ReviewStatus.OPEN,
        action_label="start investigation",
        audit_action=AUDIT_ACTION_INVESTIGATION_STARTED,
        apply_mutation=_apply,
    )


def update_exception_notes(
    *,
    result_id: int,
    user,
    investigation_notes: str,
) -> ReconciliationResult:
    """Update investigation_notes on an INVESTIGATING exception while keeping original investigator."""
    _require_exception_actor(user)
    validated_id = _validate_positive_result_id(result_id)
    cleaned_notes = _validate_workflow_text(
        investigation_notes,
        field_name="investigation_notes",
        required=True,
    )

    def _apply(result: ReconciliationResult, actor: User) -> _WorkflowMutationOutput:
        previous_notes = result.investigation_notes
        result.investigation_notes = cleaned_notes
        return _WorkflowMutationOutput(
            update_fields=["investigation_notes"],
            description=(
                f"Updated investigation notes on exception #{result.id} by user '{actor.username}'."
            ),
            action_metadata={
                "previous_investigation_notes": previous_notes,
                "investigation_notes": result.investigation_notes,
                "investigated_by_id": result.investigated_by_id,
                "investigated_at": (
                    result.investigated_at.isoformat() if result.investigated_at else None
                ),
                "updated_by_id": actor.id,
            },
        )

    return _execute_locked_workflow_transition(
        result_id=validated_id,
        user=user,
        expected_current_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        action_label="update investigation notes",
        audit_action=AUDIT_ACTION_NOTES_UPDATED,
        apply_mutation=_apply,
    )


def resolve_exception(
    *,
    result_id: int,
    user,
    resolution_notes: str,
) -> ReconciliationResult:
    """Transition an exception from INVESTIGATING to RESOLVED with mandatory resolution notes."""
    _require_exception_actor(user)
    validated_id = _validate_positive_result_id(result_id)
    cleaned_notes = _validate_workflow_text(
        resolution_notes,
        field_name="resolution_notes",
        required=True,
    )

    def _apply(result: ReconciliationResult, actor: User) -> _WorkflowMutationOutput:
        now = timezone.now()
        result.review_status = ReconciliationResult.ReviewStatus.RESOLVED
        result.resolution_notes = cleaned_notes
        result.resolved_by = actor
        result.resolved_at = now
        return _WorkflowMutationOutput(
            update_fields=[
                "review_status",
                "resolution_notes",
                "resolved_by",
                "resolved_at",
            ],
            description=f"Resolved exception #{result.id} by user '{actor.username}'.",
            action_metadata={
                "investigation_notes": result.investigation_notes,
                "resolution_notes": result.resolution_notes,
                "resolved_by_id": actor.id,
                "resolved_at": now.isoformat(),
            },
        )

    return _execute_locked_workflow_transition(
        result_id=validated_id,
        user=user,
        expected_current_status=ReconciliationResult.ReviewStatus.INVESTIGATING,
        action_label="resolve exception",
        audit_action=AUDIT_ACTION_RESOLVED,
        apply_mutation=_apply,
    )


def reopen_exception(
    *,
    result_id: int,
    user,
    reopen_reason: str,
) -> ReconciliationResult:
    """Transition an exception from RESOLVED back to OPEN with mandatory reopen reason."""
    _require_exception_actor(user)
    validated_id = _validate_positive_result_id(result_id)
    cleaned_reason = _validate_workflow_text(
        reopen_reason,
        field_name="reopen_reason",
        required=True,
    )

    def _apply(result: ReconciliationResult, actor: User) -> _WorkflowMutationOutput:
        now = timezone.now()
        result.review_status = ReconciliationResult.ReviewStatus.OPEN
        result.reopen_reason = cleaned_reason
        result.reopened_by = actor
        result.reopened_at = now
        return _WorkflowMutationOutput(
            update_fields=[
                "review_status",
                "reopen_reason",
                "reopened_by",
                "reopened_at",
            ],
            description=f"Reopened exception #{result.id} by user '{actor.username}'.",
            action_metadata={
                "reopen_reason": result.reopen_reason,
                "reopened_by_id": actor.id,
                "reopened_at": now.isoformat(),
            },
        )

    return _execute_locked_workflow_transition(
        result_id=validated_id,
        user=user,
        expected_current_status=ReconciliationResult.ReviewStatus.RESOLVED,
        action_label="reopen exception",
        audit_action=AUDIT_ACTION_REOPENED,
        apply_mutation=_apply,
    )
