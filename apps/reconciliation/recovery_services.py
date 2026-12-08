"""Concurrency-safe Admin recovery service for stale RUNNING reconciliation runs."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from psycopg import errors as psycopg_errors
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.reconciliation.models import ReconciliationResult, ReconciliationRun
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import extract_valid_actor_pk, require_active_user_actor

logger = logging.getLogger(__name__)

DEFAULT_STALE_RECONCILIATION_AGE_MINUTES = 5
DEFAULT_RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS = 3000
MAX_RECOVERY_ERROR_MESSAGE_LENGTH = 500
DEFAULT_RECOVERY_REASON = "Stale RUNNING reconciliation run marked FAILED via admin recovery."
RECONCILIATION_RECOVERY_ADMIN_MESSAGE = (
    "Only active ADMIN users are authorized to recover reconciliation runs."
)


class ReconciliationRecoveryConflictError(APIException):
    """Raised when a ReconciliationRun cannot safely be marked FAILED (HTTP 409)."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "Reconciliation run cannot be recovered in its current state."
    default_code = "reconciliation_recovery_conflict"


def _is_lock_not_available(exc: OperationalError) -> bool:
    """
    Return True only for PostgreSQL LockNotAvailable (SQLSTATE 55P03).

    All unrelated database OperationalErrors must propagate unchanged.
    """
    cause = getattr(exc, "__cause__", None)
    if cause is None:
        return False
    sqlstate = getattr(cause, "sqlstate", None)
    return (
        isinstance(cause, psycopg_errors.LockNotAvailable)
        and sqlstate == "55P03"
    )


def _build_safe_recovery_reason(*, reason: str | None, acting_admin: User) -> str:
    """Format a bounded diagnostic recovery reason without leaking sensitive data."""
    base_reason = (reason or "").strip() or DEFAULT_RECOVERY_REASON
    # Replace control characters so audit logs and DB messages stay clean single-line text.
    sanitized = " ".join(base_reason.split())
    combined = f"{sanitized} (recovered by admin '{acting_admin.username}')"
    if len(combined) > MAX_RECOVERY_ERROR_MESSAGE_LENGTH:
        return combined[: MAX_RECOVERY_ERROR_MESSAGE_LENGTH - 3] + "..."
    return combined


def recover_stale_reconciliation_run(
    *,
    run_id: int,
    acting_admin: User,
    reason: str | None = None,
) -> ReconciliationRun:
    """
    Safely transition a stale RUNNING ReconciliationRun to FAILED under a FOR UPDATE lock.

    Uses a bounded PostgreSQL transaction-local lock_timeout so a live Tier 2 transaction
    holding the row lock triggers SQLSTATE 55P03 -> HTTP 409 rather than blocking or colliding
    with Step 3's trigger advisory lock, and requires zero persisted ReconciliationResult rows.
    """
    extract_valid_actor_pk(
        acting_admin,
        message=RECONCILIATION_RECOVERY_ADMIN_MESSAGE,
    )
    timeout_ms = max(
        1,
        int(
            getattr(
                settings,
                "RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS",
                DEFAULT_RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS,
            )
        ),
    )
    stale_minutes = max(
        0,
        int(
            getattr(
                settings,
                "STALE_RECONCILIATION_AGE_MINUTES",
                DEFAULT_STALE_RECONCILIATION_AGE_MINUTES,
            )
        ),
    )

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL lock_timeout = '{timeout_ms}ms'")

            validated_admin = require_active_user_actor(
                acting_admin,
                allowed_roles=(User.Role.ADMIN,),
                message=RECONCILIATION_RECOVERY_ADMIN_MESSAGE,
                lock=True,
            )
            safe_reason = _build_safe_recovery_reason(
                reason=reason,
                acting_admin=validated_admin,
            )

            run = (
                ReconciliationRun.objects.select_for_update(of=("self",))
                .select_related("triggered_by")
                .filter(pk=run_id)
                .first()
            )
            if run is None:
                raise NotFound(f"ReconciliationRun #{run_id} does not exist.")

            # Re-check run status after acquiring the row lock.
            if run.run_status != ReconciliationRun.RunStatus.RUNNING:
                raise ReconciliationRecoveryConflictError(
                    detail=(
                        f"ReconciliationRun #{run.id} has status '{run.run_status}' "
                        "and cannot be marked FAILED."
                    )
                )

            # Secondary safeguard: prevent prematurely aborting a recently started run.
            min_age = timedelta(minutes=stale_minutes)
            if timezone.now() - run.started_at < min_age:
                raise ValidationError(
                    {
                        "detail": (
                            f"ReconciliationRun #{run.id} is not stale yet; minimum age is "
                            f"{stale_minutes} minute(s)."
                        )
                    }
                )

            # Refuse recovery if result rows already exist (partial/inconsistent state guard).
            if ReconciliationResult.objects.filter(reconciliation_run=run).exists():
                raise ReconciliationRecoveryConflictError(
                    detail=(
                        f"Cannot mark ReconciliationRun #{run.id} FAILED because "
                        "reconciliation result records already exist."
                    )
                )

            run.run_status = ReconciliationRun.RunStatus.FAILED
            run.completed_at = timezone.now()
            run.error_message = safe_reason
            run.save(update_fields=["run_status", "completed_at", "error_message"])

            record_audit_log(
                user=validated_admin,
                action="RECONCILIATION_RUN_FAILED",
                entity_type="RECONCILIATION_RUN",
                entity_id=run.id,
                description=(
                    f"Reconciliation run #{run.id} marked FAILED via admin stale recovery: "
                    f"{safe_reason}"
                ),
                metadata={
                    "run_id": run.id,
                    "scope_hash": run.scope_hash,
                    "reason": safe_reason,
                    "recovery_mode": "ADMIN_STALE_RECOVERY",
                },
            )
    except OperationalError as exc:
        if _is_lock_not_available(exc):
            logger.warning(
                "Stale reconciliation recovery timed out waiting for lock on run_id=%s (admin='%s').",
                run_id,
                getattr(acting_admin, "username", "admin"),
            )
            raise ReconciliationRecoveryConflictError(
                detail=(
                    f"ReconciliationRun #{run_id} is currently locked by an active execution "
                    "or concurrent recovery operation. Retry shortly."
                )
            ) from exc
        raise

    logger.info(
        "Admin '%s' recovered stale RUNNING reconciliation run id=%s as FAILED.",
        validated_admin.username,
        run.id,
    )
    return run
