"""Retry orchestration and terminal failure handling for asynchronous CSV import jobs."""

from __future__ import annotations

import logging
import random
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.imports.error_classification import (
    MAX_ERROR_CODE_LENGTH,
    MAX_FAILURE_REASON_LENGTH,
    ErrorClassification,
    ZeroSuccessfulRowsImportError,
    classify_import_exception,
    is_lock_not_available_error,
)
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.users.audit_services import record_audit_log
from apps.users.models import User

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """Result returned after orchestrating a retry or terminal failure transition."""

    outcome: str  # "COMPLETED", "RETRY_SCHEDULED", "DEFERRED", "FAILED", "FENCED", "LOCK_CONTENTION"
    job_id: int
    batch_id: int | None
    attempt_count: int
    retry_count: int
    max_attempts: int
    error_code: str
    available_at: Any = None
    recovered_from_ambiguous_commit: bool = False
    reconciled_db_pid: int | None = None


def compute_retry_delay_seconds(
    attempt_count: int,
    *,
    base_delay_seconds: int | None = None,
    max_delay_seconds: int | None = None,
) -> float:
    """Compute bounded exponential backoff with equal jitter for retry attempts."""
    base = max(
        1,
        int(
            base_delay_seconds
            if base_delay_seconds is not None
            else getattr(settings, "IMPORT_RETRY_BASE_DELAY_SECONDS", 5)
        ),
    )
    cap = max(
        base,
        int(
            max_delay_seconds
            if max_delay_seconds is not None
            else getattr(settings, "IMPORT_RETRY_MAX_DELAY_SECONDS", 300)
        ),
    )
    exponent = max(0, int(attempt_count) - 1)
    upper = min(float(cap), float(base * (2**exponent)))
    lower = max(0.5, 0.5 * upper)
    return round(random.uniform(lower, upper), 3)


def _safe_audit_actor(user: User | None) -> User | None:
    """Return user only when persisted and active; inactive actors become None on AuditLog."""
    if user is None or user.pk is None:
        return None
    fresh_user = User.objects.filter(pk=user.pk).first()
    if fresh_user is None or not fresh_user.is_active:
        return None
    return fresh_user


def _bound_error_code(code: str) -> str:
    return (code or "UNEXPECTED_IMPORT_ERROR")[:MAX_ERROR_CODE_LENGTH]


def _bound_failure_reason(reason: str) -> str:
    cleaned = " ".join(str(reason or "").strip().split())
    if len(cleaned) <= MAX_FAILURE_REASON_LENGTH:
        return cleaned
    return f"{cleaned[: MAX_FAILURE_REASON_LENGTH - 3]}..."


def _delete_staged_file_nowait(batch_id: int) -> None:
    """Attempt immediate staged-file cleanup inside terminal transaction; defer silently on 55P03."""
    try:
        staged = (
            ImportStagedFile.objects.select_for_update(nowait=True)
            .filter(import_batch_id=batch_id)
            .first()
        )
        if staged is not None:
            staged.delete()
    except Exception as exc:
        if is_lock_not_available_error(exc):
            logger.info(
                "Deferred staged-file deletion for failed batch_id=%s due to 55P03 contention; cleanup will sweep.",
                batch_id,
            )
            return
        raise


def _batch_has_linked_financial_records(batch_id: int) -> bool:
    """Return True if any persisted payment or settlement record references this ImportBatch."""
    return (
        BusinessTransaction.objects.filter(import_batch_id=batch_id).exists()
        or GatewayTransaction.objects.filter(import_batch_id=batch_id).exists()
        or BankSettlement.objects.filter(import_batch_id=batch_id).exists()
        or BankSettlementItem.objects.filter(settlement__import_batch_id=batch_id).exists()
    )


def _open_fresh_db_connection_for_reconciliation(*, previous_db_pid: int | None = None) -> int | None:
    """
    Discard any dead/ambiguous primary connection socket and establish a fresh PostgreSQL session.

    When running inside an outer Django TestCase transaction (`connection.in_atomic_block`),
    preserves the outer test savepoint without destroying the harness transaction.
    """
    if not connection.in_atomic_block:
        try:
            connection.close()
        except Exception:
            pass
        connection.ensure_connection()

    if connection.vendor != "postgresql":
        return None
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        row = cursor.fetchone()
    new_pid = int(row[0]) if row and row[0] is not None else None
    if previous_db_pid is not None and new_pid == previous_db_pid and not connection.in_atomic_block:
        logger.warning(
            "Fresh reconciliation connection observed same pg_backend_pid=%s (reused OS slot after close).",
            new_pid,
        )
    return new_pid


def handle_worker_execution_failure(
    *,
    job_id: int,
    execution_token: uuid.UUID,
    exc: BaseException,
    statement_timeout_ms: int | None = None,
    statement_elapsed_ms: float | int | None = None,
    commit_in_flight: bool = False,
    previous_db_pid: int | None = None,
) -> RetryDecision:
    """
    Transition or reconcile an ImportJob after worker execution failure or ambiguous commit.

    For any ambiguous/connection error (08007, 08*, 57P01-03, broken socket, or error while
    commit_in_flight=True), discards the previous socket, establishes a fresh DB connection,
    and inspects persisted ImportJob, ImportBatch, and linked financial tables before deciding:
    - COMPLETED: C already committed atomically -> zero retry, zero duplicate writes
    - FENCED: ownership lost to another worker/recovery
    - FAILED (INCONSISTENT_COMMIT_STATE): anomalous partial financial rows on PROCESSING batch
    - RETRY_SCHEDULED / FAILED: confirmed rollback (zero linked rows) -> safe retry or fail
    """
    classification: ErrorClassification = classify_import_exception(
        exc,
        statement_timeout_ms=statement_timeout_ms,
        statement_elapsed_ms=statement_elapsed_ms,
        commit_in_flight=commit_in_flight,
    )

    if classification.is_fencing_abort:
        return RetryDecision(
            outcome="FENCED",
            job_id=job_id,
            batch_id=None,
            attempt_count=0,
            retry_count=0,
            max_attempts=0,
            error_code=_bound_error_code(classification.error_code),
        )

    reconcile_outcome = bool(classification.requires_outcome_reconciliation or commit_in_flight)
    reconciled_pid: int | None = None
    now = timezone.now()
    zero_rows_summary = exc.summary if isinstance(exc, ZeroSuccessfulRowsImportError) else None

    for lock_attempt in range(4):
        try:
            if reconcile_outcome:
                reconciled_pid = _open_fresh_db_connection_for_reconciliation(
                    previous_db_pid=previous_db_pid,
                )
            return _execute_failure_transition_tx(
                job_id=job_id,
                execution_token=execution_token,
                classification=classification,
                zero_rows_summary=zero_rows_summary,
                now=now,
                verify_commit_state=reconcile_outcome,
                reconciled_db_pid=reconciled_pid,
            )
        except Exception as lock_exc:
            if not is_lock_not_available_error(lock_exc):
                raise
            if lock_attempt < 3:
                time.sleep(0.05 * (lock_attempt + 1))
                continue
            logger.info(
                "Skipped worker failure update for job_id=%s due to 55P03 lock contention; job lease remains guarded.",
                job_id,
            )
            return RetryDecision(
                outcome="LOCK_CONTENTION",
                job_id=job_id,
                batch_id=None,
                attempt_count=0,
                retry_count=0,
                max_attempts=0,
                error_code="DEFERRED_LOCK_CONTENTION",
                reconciled_db_pid=reconciled_pid,
            )


def _execute_failure_transition_tx(
    *,
    job_id: int,
    execution_token: uuid.UUID,
    classification: ErrorClassification,
    zero_rows_summary: dict[str, Any] | None,
    now,
    verify_commit_state: bool = False,
    reconciled_db_pid: int | None = None,
) -> RetryDecision:
    with transaction.atomic():
        job = (
            ImportJob.objects.select_for_update(of=("self",))
            .filter(pk=job_id)
            .first()
        )
        if job is None:
            return RetryDecision(
                outcome="FENCED",
                job_id=job_id,
                batch_id=None,
                attempt_count=0,
                retry_count=0,
                max_attempts=0,
                error_code="JOB_NOT_FOUND",
                reconciled_db_pid=reconciled_db_pid,
            )

        if (
            job.status != ImportJob.JobStatus.PROCESSING
            or job.execution_token != execution_token
        ):
            batch_for_check = (
                ImportBatch.objects.select_for_update(nowait=True)
                .filter(pk=job.import_batch_id)
                .first()
            )
            if (
                job.status == ImportJob.JobStatus.COMPLETED
                and job.execution_token is None
                and batch_for_check is not None
                and batch_for_check.import_status == ImportBatch.ImportStatus.COMPLETED
                and (
                    batch_for_check.successful_records == 0
                    or _batch_has_linked_financial_records(batch_for_check.id)
                )
            ):
                _delete_staged_file_nowait(batch_for_check.id)
                logger.info(
                    "Ambiguous outcome reconciliation confirmed previous transaction COMMITTED for "
                    "job_id=%s batch_id=%s (fresh_pid=%s, error=%s); skipping retry.",
                    job.id,
                    batch_for_check.id,
                    reconciled_db_pid,
                    classification.error_code,
                )
                return RetryDecision(
                    outcome="COMPLETED",
                    job_id=job.id,
                    batch_id=batch_for_check.id,
                    attempt_count=job.attempt_count,
                    retry_count=job.retry_count,
                    max_attempts=job.max_attempts,
                    error_code="AMBIGUOUS_COMMIT_CONFIRMED_COMMITTED",
                    recovered_from_ambiguous_commit=True,
                    reconciled_db_pid=reconciled_db_pid,
                )

            logger.warning(
                "Fenced worker error handler for job_id=%s: expected token=%s in PROCESSING, found status=%s token=%s.",
                job.id,
                execution_token,
                job.status,
                job.execution_token,
            )
            return RetryDecision(
                outcome="FENCED",
                job_id=job.id,
                batch_id=job.import_batch_id,
                attempt_count=job.attempt_count,
                retry_count=job.retry_count,
                max_attempts=job.max_attempts,
                error_code="EXECUTION_FENCED",
                reconciled_db_pid=reconciled_db_pid,
            )

        batch = (
            ImportBatch.objects.select_for_update(nowait=True)
            .select_related("uploaded_by")
            .filter(pk=job.import_batch_id)
            .first()
        )
        if batch is None or batch.import_status != ImportBatch.ImportStatus.PROCESSING:
            logger.warning(
                "Fenced worker error handler for job_id=%s batch_id=%s: batch_status=%s.",
                job.id,
                job.import_batch_id,
                batch.import_status if batch else None,
            )
            return RetryDecision(
                outcome="FENCED",
                job_id=job.id,
                batch_id=job.import_batch_id,
                attempt_count=job.attempt_count,
                retry_count=job.retry_count,
                max_attempts=job.max_attempts,
                error_code="BATCH_NOT_PROCESSING",
                reconciled_db_pid=reconciled_db_pid,
            )

        error_code = _bound_error_code(classification.error_code)
        sanitized_reason = _bound_failure_reason(classification.sanitized_reason)
        audit_actor = _safe_audit_actor(batch.uploaded_by)

        if verify_commit_state and _batch_has_linked_financial_records(batch.id):
            # Defense in depth: fail closed if financial records exist despite PROCESSING batch status.
            inconsistent_code = "INCONSISTENT_COMMIT_STATE"
            inconsistent_reason = _bound_failure_reason(
                f"Detected linked financial records on PROCESSING batch #{batch.id} during "
                f"ambiguous-outcome reconciliation ({error_code}); failing closed to prevent duplicates."
            )
            job.status = ImportJob.JobStatus.FAILED
            job.current_phase = ImportJob.Phase.FAILED
            job.completed_at = now
            job.execution_token = None
            job.worker_id = ""
            job.worker_db_pid = None
            job.worker_db_session_start = None
            job.heartbeat_at = None
            job.lease_expires_at = None
            job.last_error_code = inconsistent_code
            job.failure_reason = inconsistent_reason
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
            batch.import_status = ImportBatch.ImportStatus.FAILED
            batch.failure_reason = inconsistent_reason
            batch.save(update_fields=["import_status", "failure_reason"])
            _delete_staged_file_nowait(batch.id)
            record_audit_log(
                user=audit_actor,
                action="IMPORT_FAILED",
                entity_type="IMPORT_BATCH",
                entity_id=str(batch.id),
                description=inconsistent_reason,
                metadata={
                    "import_job_id": job.id,
                    "error_code": inconsistent_code,
                    "source_type": batch.source_type,
                    "reconciled_db_pid": reconciled_db_pid,
                },
            )
            return RetryDecision(
                outcome="FAILED",
                job_id=job.id,
                batch_id=batch.id,
                attempt_count=job.attempt_count,
                retry_count=job.retry_count,
                max_attempts=job.max_attempts,
                error_code=inconsistent_code,
                reconciled_db_pid=reconciled_db_pid,
            )

        if classification.is_deferral:
            defer_seconds = (
                0
                if error_code == "WORKER_SHUTDOWN"
                else int(getattr(settings, "IMPORT_RETRY_DEFER_SECONDS", 5))
            )
            next_available = now + timedelta(seconds=defer_seconds)
            # Deferrals (55P03 lock contention / worker shutdown) yield without burning retry attempts.
            job.status = ImportJob.JobStatus.QUEUED
            job.current_phase = ImportJob.Phase.QUEUED
            job.attempt_count = job.retry_count
            job.execution_token = None
            job.worker_id = ""
            job.worker_db_pid = None
            job.worker_db_session_start = None
            job.heartbeat_at = None
            job.lease_expires_at = None
            job.available_at = next_available
            job.last_error_code = error_code
            job.failure_reason = sanitized_reason
            job.save(
                update_fields=[
                    "status",
                    "current_phase",
                    "attempt_count",
                    "execution_token",
                    "worker_id",
                    "worker_db_pid",
                    "worker_db_session_start",
                    "heartbeat_at",
                    "lease_expires_at",
                    "available_at",
                    "last_error_code",
                    "failure_reason",
                    "updated_at",
                ]
            )
            batch.import_status = ImportBatch.ImportStatus.QUEUED
            batch.failure_reason = sanitized_reason
            batch.save(update_fields=["import_status", "failure_reason"])

            return RetryDecision(
                outcome="DEFERRED",
                job_id=job.id,
                batch_id=batch.id,
                attempt_count=job.attempt_count,
                retry_count=job.retry_count,
                max_attempts=job.max_attempts,
                error_code=error_code,
                available_at=next_available,
                reconciled_db_pid=reconciled_db_pid,
            )

        if classification.is_retryable and job.attempt_count < job.max_attempts:
            delay_seconds = compute_retry_delay_seconds(job.attempt_count)
            next_available = now + timedelta(seconds=delay_seconds)
            job.status = ImportJob.JobStatus.QUEUED
            job.current_phase = ImportJob.Phase.QUEUED
            job.retry_count = job.attempt_count
            job.execution_token = None
            job.worker_id = ""
            job.worker_db_pid = None
            job.worker_db_session_start = None
            job.heartbeat_at = None
            job.lease_expires_at = None
            job.available_at = next_available
            job.last_error_code = error_code
            job.failure_reason = sanitized_reason
            job.save(
                update_fields=[
                    "status",
                    "current_phase",
                    "retry_count",
                    "execution_token",
                    "worker_id",
                    "worker_db_pid",
                    "worker_db_session_start",
                    "heartbeat_at",
                    "lease_expires_at",
                    "available_at",
                    "last_error_code",
                    "failure_reason",
                    "updated_at",
                ]
            )
            batch.import_status = ImportBatch.ImportStatus.QUEUED
            batch.failure_reason = sanitized_reason
            batch.save(update_fields=["import_status", "failure_reason"])

            record_audit_log(
                user=audit_actor,
                action="IMPORT_RETRY_SCHEDULED",
                entity_type="IMPORT_BATCH",
                entity_id=str(batch.id),
                description=(
                    f"Scheduled retry {job.retry_count}/{job.max_attempts} for {batch.source_type} "
                    f"CSV import '{batch.file_name}' after {error_code}."
                ),
                metadata={
                    "import_job_id": job.id,
                    "source_type": batch.source_type,
                    "attempt_count": job.attempt_count,
                    "retry_count": job.retry_count,
                    "max_attempts": job.max_attempts,
                    "error_code": error_code,
                    "delay_seconds": delay_seconds,
                },
            )

            return RetryDecision(
                outcome="RETRY_SCHEDULED",
                job_id=job.id,
                batch_id=batch.id,
                attempt_count=job.attempt_count,
                retry_count=job.retry_count,
                max_attempts=job.max_attempts,
                error_code=error_code,
                available_at=next_available,
                reconciled_db_pid=reconciled_db_pid,
            )

        # Permanent failure or retry budget exhausted: finalize terminal FAILED state
        job.status = ImportJob.JobStatus.FAILED
        job.current_phase = ImportJob.Phase.FAILED
        job.completed_at = now
        job.execution_token = None
        job.worker_id = ""
        job.worker_db_pid = None
        job.worker_db_session_start = None
        job.heartbeat_at = None
        job.lease_expires_at = None
        job.last_error_code = error_code
        job.failure_reason = sanitized_reason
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

        batch.import_status = ImportBatch.ImportStatus.FAILED
        batch.failure_reason = sanitized_reason
        batch_update_fields = ["import_status", "failure_reason"]
        if zero_rows_summary is not None:
            batch.total_records = int(zero_rows_summary.get("total_records", 0))
            batch.successful_records = 0
            batch.failed_records = int(zero_rows_summary.get("failed_records", 0))
            batch.settlements_created = 0
            batch.error_summary = list(zero_rows_summary.get("error_details", []))
            batch_update_fields.extend(
                [
                    "total_records",
                    "successful_records",
                    "failed_records",
                    "settlements_created",
                    "error_summary",
                ]
            )
        batch.save(update_fields=batch_update_fields)

        _delete_staged_file_nowait(batch.id)

        record_audit_log(
            user=audit_actor,
            action="IMPORT_FAILED",
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            description=(
                f"{batch.source_type} CSV import '{batch.file_name}' permanently failed ({error_code}): "
                f"{sanitized_reason}"
            ),
            metadata={
                "import_job_id": job.id,
                "source_type": batch.source_type,
                "uploaded_by_id": batch.uploaded_by_id,
                "attempt_count": job.attempt_count,
                "retry_count": job.retry_count,
                "max_attempts": job.max_attempts,
                "error_code": error_code,
                "async": True,
            },
        )

        return RetryDecision(
            outcome="FAILED",
            job_id=job.id,
            batch_id=batch.id,
            attempt_count=job.attempt_count,
            retry_count=job.retry_count,
            max_attempts=job.max_attempts,
            error_code=error_code,
            reconciled_db_pid=reconciled_db_pid,
        )
