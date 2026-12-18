"""Concurrency-safe Admin recovery service for stale PROCESSING ImportBatches."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from psycopg import errors as psycopg_errors
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.imports.cleanup_services import is_db_backend_active
from apps.imports.error_classification import MAX_FAILURE_REASON_LENGTH, is_lock_not_available_error
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile
from apps.imports.services import fail_import_batch
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.users.models import User
from apps.users.permissions import (
    IsAdminRole,
    extract_valid_actor_pk,
    require_active_user_actor,
)

logger = logging.getLogger(__name__)

DEFAULT_STALE_IMPORT_AGE_MINUTES = 5
DEFAULT_IMPORT_LOCK_TIMEOUT_MS = 3000


class ImportBatchRecoveryConflictError(APIException):
    """Raised when an ImportBatch cannot safely be marked FAILED (HTTP 409)."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "Import batch cannot be recovered in its current state."
    default_code = "import_batch_recovery_conflict"


def _is_lock_not_available(exc: OperationalError) -> bool:
    """
    Return True only for PostgreSQL LockNotAvailable (SQLSTATE 55P03).

    All unrelated database OperationalErrors must propagate unchanged.
    """
    cause = getattr(exc, "__cause__", None)
    if cause is None:
        return False
    sqlstate = getattr(cause, "sqlstate", None)
    if isinstance(cause, psycopg_errors.LockNotAvailable) and sqlstate == "55P03":
        return True
    return is_lock_not_available_error(exc)


def recover_stale_processing_batch(
    *,
    batch_id: int,
    acting_admin,
    reason: str | None = None,
) -> ImportBatch:
    """
    Safely transition a stale PROCESSING (or stale QUEUED async) ImportBatch to FAILED.

    Follows canonical lock ordering when an ImportJob exists (ImportJob NOWAIT ->
    ImportBatch NOWAIT -> ImportStagedFile NOWAIT), refuses recovery while an active
    worker lease holds the job, fences any stale worker by clearing execution_token,
    and verifies zero linked financial records exist before failing.
    """
    extract_valid_actor_pk(acting_admin, message=IsAdminRole.message)
    cleaned_reason = (reason or "").strip() or (
        "Stale PROCESSING batch marked FAILED via admin recovery."
    )
    timeout_ms = max(
        1,
        int(getattr(settings, "IMPORT_LOCK_TIMEOUT_MS", DEFAULT_IMPORT_LOCK_TIMEOUT_MS)),
    )
    stale_minutes = max(
        0,
        int(getattr(settings, "STALE_IMPORT_AGE_MINUTES", DEFAULT_STALE_IMPORT_AGE_MINUTES)),
    )

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL lock_timeout = '{timeout_ms}ms'")

            validated_admin = require_active_user_actor(
                acting_admin,
                allowed_roles=(User.Role.ADMIN,),
                message=IsAdminRole.message,
                lock=True,
            )

            # Canonical lock ordering: lock ImportJob first when present before ImportBatch NOWAIT.
            job = (
                ImportJob.objects.select_for_update(of=("self",), nowait=True)
                .filter(import_batch_id=batch_id)
                .first()
            )
            batch_qs = (
                ImportBatch.objects.select_for_update(nowait=True)
                if job is not None
                else ImportBatch.objects.select_for_update()
            )
            batch = batch_qs.filter(pk=batch_id).first()
            if batch is None:
                raise NotFound(f"ImportBatch #{batch_id} does not exist.")

            now = timezone.now()
            allowed_statuses = (
                (ImportBatch.ImportStatus.PROCESSING, ImportBatch.ImportStatus.QUEUED)
                if job is not None
                else (ImportBatch.ImportStatus.PROCESSING,)
            )
            if batch.import_status not in allowed_statuses:
                raise ImportBatchRecoveryConflictError(
                    detail=(
                        f"ImportBatch #{batch.id} has status '{batch.import_status}' "
                        "and cannot be marked FAILED."
                    )
                )

            if job is not None and job.status == ImportJob.JobStatus.PROCESSING:
                if job.lease_expires_at is not None and job.lease_expires_at > now:
                    pid_active = is_db_backend_active(
                        connection,
                        job.worker_db_pid,
                        job.worker_db_session_start,
                    )
                    raise ImportBatchRecoveryConflictError(
                        detail=(
                            f"ImportBatch #{batch.id} has an active worker lease until "
                            f"{job.lease_expires_at.isoformat()} (pid_active={pid_active}) "
                            "and cannot be marked FAILED."
                        )
                    )

            # Secondary safeguard: enforce minimum batch age
            min_age = timedelta(minutes=stale_minutes)
            if now - batch.uploaded_at < min_age:
                raise ValidationError(
                    {
                        "detail": (
                            f"ImportBatch #{batch.id} is not stale yet; minimum age is "
                            f"{stale_minutes} minute(s)."
                        )
                    }
                )

            # Verify zero linked financial records exist for this batch
            has_linked_records = (
                BankSettlement.objects.filter(import_batch=batch).exists()
                or BankSettlementItem.objects.filter(settlement__import_batch=batch).exists()
                or BusinessTransaction.objects.filter(import_batch=batch).exists()
                or GatewayTransaction.objects.filter(import_batch=batch).exists()
            )
            if has_linked_records:
                raise ImportBatchRecoveryConflictError(
                    detail=(
                        f"Cannot mark ImportBatch #{batch.id} FAILED because linked "
                        "transaction or settlement records exist."
                    )
                )

            full_reason = f"{cleaned_reason} (recovered by admin '{validated_admin.username}')"
            bounded_reason = (
                full_reason
                if len(full_reason) <= MAX_FAILURE_REASON_LENGTH
                else f"{full_reason[: MAX_FAILURE_REASON_LENGTH - 3]}..."
            )
            batch.failure_reason = bounded_reason
            batch.save(update_fields=["failure_reason"])

            recovered = fail_import_batch(
                batch=batch,
                reason=full_reason,
                user=validated_admin,
                total_records=0,
                failed_records=0,
            )

            if job is not None:
                job.status = ImportJob.JobStatus.FAILED
                job.current_phase = ImportJob.Phase.FAILED
                job.completed_at = now
                job.execution_token = None
                job.worker_id = ""
                job.worker_db_pid = None
                job.worker_db_session_start = None
                job.heartbeat_at = None
                job.lease_expires_at = None
                job.last_error_code = "ADMIN_MARKED_FAILED"
                job.failure_reason = bounded_reason
                job.save(
                    update_fields=[
                        "status",
                        "current_phase",
                        "completed_at",
                        "execution_token",
                        "worker_id",
                        "worker_db_pid",
                        "worker_db_session_start",
                        "heartbeat_at",
                        "lease_expires_at",
                        "last_error_code",
                        "failure_reason",
                        "updated_at",
                    ]
                )
                staged = (
                    ImportStagedFile.objects.select_for_update(nowait=True)
                    .filter(import_batch_id=batch.id)
                    .first()
                )
                if staged is not None:
                    staged.delete()
    except OperationalError as exc:
        if _is_lock_not_available(exc):
            logger.warning(
                "Stale-batch recovery timed out waiting for lock on batch_id=%s (admin='%s').",
                batch_id,
                getattr(acting_admin, "username", "admin"),
            )
            raise ImportBatchRecoveryConflictError(
                detail=(
                    f"ImportBatch #{batch_id} is currently locked by an active import or "
                    "concurrent recovery operation. Retry shortly."
                )
            ) from exc
        raise

    logger.info(
        "Admin '%s' recovered stale batch id=%s as FAILED.",
        validated_admin.username,
        recovered.id,
    )
    return recovered
