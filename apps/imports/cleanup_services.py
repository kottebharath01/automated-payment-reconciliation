"""Expired-lease recovery sweep and concurrency-safe staged payload cleanup."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.imports.error_classification import is_lock_not_available_error
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile
from apps.imports.retry_services import _safe_audit_actor, compute_retry_delay_seconds
from apps.users.audit_services import record_audit_log

logger = logging.getLogger(__name__)


def is_db_backend_active(db_conn, pid: int | None, session_start) -> bool | None:
    """
    Diagnostic check querying PostgreSQL pg_stat_activity for a previous worker backend PID.

    Returns True/False on PostgreSQL when pid is supplied, or None if indeterminate.
    """
    if db_conn.vendor != "postgresql" or not pid:
        return None
    try:
        with db_conn.cursor() as cursor:
            if session_start is not None:
                cursor.execute(
                    """
                    SELECT 1
                    FROM pg_stat_activity
                    WHERE pid = %s
                      AND backend_start = %s
                    LIMIT 1
                    """,
                    [int(pid), session_start],
                )
            else:
                cursor.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE pid = %s LIMIT 1",
                    [int(pid)],
                )
            return cursor.fetchone() is not None
    except Exception:
        return None


def recover_expired_import_leases(*, limit: int = 50) -> dict[str, int]:
    """
    Recover expired PROCESSING import jobs using canonical ImportJob -> ImportBatch NOWAIT locking.

    Never enforces upload admission quotas so interrupted jobs always converge cleanly:
    - If attempt_count < max_attempts: re-queue cleanly preserving ImportStagedFile.
    - If attempt_count >= max_attempts: mark terminal FAILED, delete staged file, write IMPORT_FAILED audit.
    - If SQLSTATE 55P03 occurs: skip safely (deferred) without touching or failing the job.
    """
    now = timezone.now()
    stats = {
        "scanned": 0,
        "requeued": 0,
        "failed": 0,
        "deferred_lock_contention": 0,
        "skipped": 0,
    }

    candidate_ids = list(
        ImportJob.objects.filter(
            status=ImportJob.JobStatus.PROCESSING,
            lease_expires_at__lte=now,
        )
        .order_by("lease_expires_at", "id")
        .values_list("id", flat=True)[: max(1, int(limit))]
    )
    stats["scanned"] = len(candidate_ids)

    for job_id in candidate_ids:
        try:
            with transaction.atomic():
                job = (
                    ImportJob.objects.select_for_update(skip_locked=True, of=("self",))
                    .filter(
                        pk=job_id,
                        status=ImportJob.JobStatus.PROCESSING,
                        lease_expires_at__lte=now,
                    )
                    .first()
                )
                if job is None:
                    stats["skipped"] += 1
                    continue

                batch = (
                    ImportBatch.objects.select_for_update(nowait=True)
                    .select_related("uploaded_by")
                    .filter(pk=job.import_batch_id)
                    .first()
                )
                if batch is None or batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                    stats["skipped"] += 1
                    continue

                pid_alive = is_db_backend_active(
                    connection,
                    job.worker_db_pid,
                    job.worker_db_session_start,
                )
                audit_actor = _safe_audit_actor(batch.uploaded_by)

                if job.attempt_count < job.max_attempts:
                    delay_seconds = compute_retry_delay_seconds(job.attempt_count)
                    reason = (
                        f"Worker lease expired at attempt {job.attempt_count}/{job.max_attempts}; "
                        "re-queued by lease recovery."
                    )
                    job.status = ImportJob.JobStatus.QUEUED
                    job.current_phase = ImportJob.Phase.QUEUED
                    job.retry_count = job.attempt_count
                    job.execution_token = None
                    job.worker_id = ""
                    job.worker_db_pid = None
                    job.worker_db_session_start = None
                    job.heartbeat_at = None
                    job.lease_expires_at = None
                    job.available_at = now + timedelta(seconds=delay_seconds)
                    job.last_error_code = "LEASE_EXPIRED"
                    job.failure_reason = reason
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
                    batch.failure_reason = reason
                    batch.save(update_fields=["import_status", "failure_reason"])

                    record_audit_log(
                        user=audit_actor,
                        action="IMPORT_RETRY_SCHEDULED",
                        entity_type="IMPORT_BATCH",
                        entity_id=str(batch.id),
                        description=(
                            f"Lease expired for {batch.source_type} import '{batch.file_name}'; "
                            f"re-queued attempt {job.retry_count}/{job.max_attempts}."
                        ),
                        metadata={
                            "import_job_id": job.id,
                            "error_code": "LEASE_EXPIRED",
                            "attempt_count": job.attempt_count,
                            "retry_count": job.retry_count,
                            "max_attempts": job.max_attempts,
                            "previous_worker_pid_active": pid_alive,
                        },
                    )
                    stats["requeued"] += 1
                else:
                    reason = (
                        f"Worker lease expired on final attempt {job.attempt_count}/{job.max_attempts}; "
                        "marked permanently FAILED."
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
                    job.last_error_code = "LEASE_EXPIRED"
                    job.failure_reason = reason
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
                    batch.failure_reason = reason
                    batch.save(update_fields=["import_status", "failure_reason"])

                    try:
                        staged = (
                            ImportStagedFile.objects.select_for_update(nowait=True)
                            .filter(import_batch_id=batch.id)
                            .first()
                        )
                        if staged is not None:
                            staged.delete()
                    except Exception as staged_exc:
                        if not is_lock_not_available_error(staged_exc):
                            raise

                    record_audit_log(
                        user=audit_actor,
                        action="IMPORT_FAILED",
                        entity_type="IMPORT_BATCH",
                        entity_id=str(batch.id),
                        description=(
                            f"{batch.source_type} import '{batch.file_name}' permanently failed after "
                            "final lease expiration."
                        ),
                        metadata={
                            "import_job_id": job.id,
                            "uploaded_by_id": batch.uploaded_by_id,
                            "error_code": "LEASE_EXPIRED",
                            "attempt_count": job.attempt_count,
                            "max_attempts": job.max_attempts,
                            "previous_worker_pid_active": pid_alive,
                        },
                    )
                    stats["failed"] += 1
        except Exception as exc:
            if is_lock_not_available_error(exc):
                stats["deferred_lock_contention"] += 1
                logger.info(
                    "Deferred expired lease recovery for job_id=%s due to 55P03 lock contention.",
                    job_id,
                )
                continue
            raise

    return stats


def cleanup_staged_import_files(*, limit: int = 100) -> dict[str, int]:
    """
    Safely delete ImportStagedFile rows only for terminal (COMPLETED/FAILED) or orphaned batches.

    Follows strict ImportJob (SKIP LOCKED) -> ImportBatch (NOWAIT) -> ImportStagedFile (NOWAIT)
    ordering so queued/retryable or actively running imports are never deleted.
    """
    now = timezone.now()
    stats = {
        "scanned": 0,
        "deleted": 0,
        "skipped_active": 0,
        "deferred_lock_contention": 0,
    }

    terminal_statuses = [
        ImportBatch.ImportStatus.COMPLETED,
        ImportBatch.ImportStatus.FAILED,
    ]
    candidate_ids = list(
        ImportStagedFile.objects.filter(
            import_batch__import_status__in=terminal_statuses,
        )
        .values_list("id", flat=True)[: max(1, int(limit))]
    )
    # Also include expired rows ONLY where no job exists or job is already terminal
    if len(candidate_ids) < limit:
        extra_ids = list(
            ImportStagedFile.objects.filter(expires_at__lte=now)
            .exclude(id__in=candidate_ids)
            .exclude(
                import_batch__job__status__in=[
                    ImportJob.JobStatus.QUEUED,
                    ImportJob.JobStatus.PROCESSING,
                ]
            )
            .values_list("id", flat=True)[: max(1, int(limit) - len(candidate_ids))]
        )
        candidate_ids.extend(extra_ids)

    stats["scanned"] = len(candidate_ids)

    for staged_id in candidate_ids:
        try:
            with transaction.atomic():
                batch_id = (
                    ImportStagedFile.objects.filter(pk=staged_id)
                    .values_list("import_batch_id", flat=True)
                    .first()
                )
                if batch_id is None:
                    continue

                job = (
                    ImportJob.objects.select_for_update(skip_locked=True, of=("self",))
                    .filter(import_batch_id=batch_id)
                    .first()
                )
                job_exists = ImportJob.objects.filter(import_batch_id=batch_id).exists()
                if job_exists and job is None:
                    # Locked by active worker/recovery — skip safely
                    stats["deferred_lock_contention"] += 1
                    continue
                if job is not None and job.status in (
                    ImportJob.JobStatus.QUEUED,
                    ImportJob.JobStatus.PROCESSING,
                ):
                    stats["skipped_active"] += 1
                    continue

                batch = (
                    ImportBatch.objects.select_for_update(nowait=True)
                    .filter(pk=batch_id)
                    .first()
                )
                if batch is not None and batch.import_status in (
                    ImportBatch.ImportStatus.QUEUED,
                    ImportBatch.ImportStatus.PROCESSING,
                ):
                    stats["skipped_active"] += 1
                    continue

                staged = (
                    ImportStagedFile.objects.select_for_update(nowait=True)
                    .filter(pk=staged_id)
                    .first()
                )
                if staged is not None:
                    staged.delete()
                    stats["deleted"] += 1
        except Exception as exc:
            if is_lock_not_available_error(exc):
                stats["deferred_lock_contention"] += 1
                continue
            raise

    return stats
