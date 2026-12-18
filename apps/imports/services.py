"""Service layer for import batch lifecycle, duplicate protection, and queries."""

import logging
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Min, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from psycopg import errors as psycopg_errors
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from apps.imports.cleanup_services import is_db_backend_active
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)


class DuplicateImportError(APIException):
    """Raised when an active or completed import already exists for a file."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This file is already processing or has already been imported for this source type."
    )
    default_code = "duplicate_import"


def _log_duplicate_rejection(*, user, source_type: str, file_name: str, file_hash: str) -> None:
    """Record an audit log and warning for a rejected duplicate CSV upload."""
    logger.warning(
        "Duplicate CSV upload rejected: source_type=%s file_name='%s' hash=%s user='%s'.",
        source_type,
        file_name,
        file_hash,
        user.username,
    )
    record_audit_log(
        user=user,
        action="IMPORT_DUPLICATE_REJECTED",
        entity_type="IMPORT_BATCH",
        entity_id="",
        description=(
            f"Rejected duplicate {source_type} CSV upload '{file_name}' "
            f"by '{user.username}'."
        ),
        metadata={
            "source_type": source_type,
            "file_name": file_name,
            "file_hash": file_hash,
        },
    )


def _is_duplicate_batch_unique_violation(exc: IntegrityError) -> bool:
    """Return True only when IntegrityError originates from ImportBatch active/completed uniqueness."""
    cause = getattr(exc, "__cause__", None)
    if cause is None:
        return False
    sqlstate = getattr(cause, "sqlstate", None)
    if not isinstance(cause, psycopg_errors.UniqueViolation) or sqlstate != "23505":
        return False
    diag = getattr(cause, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
    return constraint_name == "imports_unique_active_or_completed_file"


def start_import_batch(
    *,
    user,
    source_type: str,
    file_name: str,
    file_hash: str,
) -> ImportBatch:
    """
    Create a PROCESSING ImportBatch and IMPORT_STARTED AuditLog atomically while
    blocking duplicate active/completed files.

    `IntegrityError` is caught OUTSIDE `transaction.atomic()` so that if a concurrent
    request triggers PostgreSQL's conditional UniqueConstraint, the rolled-back atomic
    block does not poison the connection for subsequent duplicate audit logging.
    """
    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    duplicate_exists = ImportBatch.objects.filter(
        source_type=source_type,
        file_hash=file_hash,
        import_status__in=[
            ImportBatch.ImportStatus.PROCESSING,
            ImportBatch.ImportStatus.COMPLETED,
        ],
    ).exists()
    if duplicate_exists:
        _log_duplicate_rejection(
            user=validated_user,
            source_type=source_type,
            file_name=file_name,
            file_hash=file_hash,
        )
        raise DuplicateImportError()

    try:
        with transaction.atomic():
            batch = ImportBatch.objects.create(
                uploaded_by=validated_user,
                source_type=source_type,
                file_name=file_name,
                file_hash=file_hash,
                import_status=ImportBatch.ImportStatus.PROCESSING,
            )
            record_audit_log(
                user=validated_user,
                action="IMPORT_STARTED",
                entity_type="IMPORT_BATCH",
                entity_id=batch.id,
                description=(
                    f"Started {source_type} CSV import batch #{batch.id} ('{file_name}') "
                    f"by '{validated_user.username}'."
                ),
                metadata={
                    "source_type": source_type,
                    "file_name": file_name,
                    "file_hash": file_hash,
                },
            )
    except IntegrityError as exc:
        if not _is_duplicate_batch_unique_violation(exc):
            raise
        _log_duplicate_rejection(
            user=validated_user,
            source_type=source_type,
            file_name=file_name,
            file_hash=file_hash,
        )
        raise DuplicateImportError() from exc

    logger.info(
        "Started import batch id=%s source_type=%s file='%s' user='%s'.",
        batch.id,
        source_type,
        file_name,
        validated_user.username,
    )
    return batch


def complete_import_batch(
    *,
    batch: ImportBatch,
    total_records: int,
    successful_records: int,
    failed_records: int,
    user,
) -> ImportBatch:
    """Mark an ImportBatch as COMPLETED with final record counts and audit log."""
    with transaction.atomic():
        batch.total_records = total_records
        batch.successful_records = successful_records
        batch.failed_records = failed_records
        batch.import_status = ImportBatch.ImportStatus.COMPLETED
        batch.save(
            update_fields=[
                "total_records",
                "successful_records",
                "failed_records",
                "import_status",
            ]
        )
        record_audit_log(
            user=user,
            action="IMPORT_COMPLETED",
            entity_type="IMPORT_BATCH",
            entity_id=batch.id,
            description=(
                f"Completed {batch.source_type} batch #{batch.id}: "
                f"{successful_records}/{total_records} succeeded, {failed_records} failed."
            ),
            metadata={
                "source_type": batch.source_type,
                "total_records": total_records,
                "successful_records": successful_records,
                "failed_records": failed_records,
            },
        )
    logger.info(
        "Completed import batch id=%s total=%s success=%s failed=%s.",
        batch.id,
        total_records,
        successful_records,
        failed_records,
    )
    return batch


def fail_import_batch(
    *,
    batch: ImportBatch,
    reason: str,
    user,
    total_records: int = 0,
    failed_records: int = 0,
) -> ImportBatch:
    """Mark an ImportBatch as FAILED (file-level failure) so retry remains allowed."""
    with transaction.atomic():
        batch.total_records = total_records
        batch.successful_records = 0
        batch.failed_records = failed_records
        batch.import_status = ImportBatch.ImportStatus.FAILED
        batch.save(
            update_fields=[
                "total_records",
                "successful_records",
                "failed_records",
                "import_status",
            ]
        )
        record_audit_log(
            user=user,
            action="IMPORT_FAILED",
            entity_type="IMPORT_BATCH",
            entity_id=batch.id,
            description=f"Failed {batch.source_type} batch #{batch.id}: {reason}",
            metadata={
                "source_type": batch.source_type,
                "reason": reason,
                "total_records": total_records,
                "failed_records": failed_records,
            },
        )
    logger.warning("Failed import batch id=%s reason='%s'.", batch.id, reason)
    return batch


def _validate_import_enum_filter(
    raw_value: str,
    *,
    field_name: str,
    allowed_values: list[str],
) -> str:
    """Strictly normalize and validate enum query filters on ImportBatch listings."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        allowed_display = ", ".join(allowed_values)
        raise ValidationError({field_name: f"{field_name} must be one of: {allowed_display}."})
    cleaned = raw_value.strip().upper()
    if cleaned not in allowed_values:
        allowed_display = ", ".join(allowed_values)
        raise ValidationError({field_name: f"{field_name} must be one of: {allowed_display}."})
    return cleaned


def get_import_batches_queryset(
    *,
    source_type: str | None = None,
    import_status: str | None = None,
):
    """Return ImportBatch queryset with uploader preloaded and strict enum validation."""
    queryset = ImportBatch.objects.select_related("uploaded_by").order_by(
        "-uploaded_at", "-id"
    )
    if source_type is not None:
        queryset = queryset.filter(
            source_type=_validate_import_enum_filter(
                source_type,
                field_name="source_type",
                allowed_values=ImportBatch.SourceType.values,
            )
        )
    if import_status is not None:
        queryset = queryset.filter(
            import_status=_validate_import_enum_filter(
                import_status,
                field_name="import_status",
                allowed_values=ImportBatch.ImportStatus.values,
            )
        )
    return queryset


def build_batch_result_summary(batch: ImportBatch) -> dict:
    """Build a structured result summary including reconciliation eligibility."""
    eligible = batch.is_eligible_for_reconciliation
    warning = None
    if batch.import_status == ImportBatch.ImportStatus.QUEUED:
        message = "Batch is queued for asynchronous processing and is not eligible for reconciliation."
    elif batch.import_status == ImportBatch.ImportStatus.PROCESSING:
        message = "Batch is still processing and is not eligible for reconciliation."
    elif batch.import_status == ImportBatch.ImportStatus.FAILED:
        message = "Batch failed file-level validation or processing and is not eligible for reconciliation."
    elif batch.successful_records == 0:
        message = "Zero data records were imported. Batch is not eligible for reconciliation."
    elif batch.failed_records > 0:
        message = "Batch completed with partial row failures."
        warning = (
            f"{batch.failed_records} record(s) failed validation and were excluded from this batch."
        )
    else:
        message = "Batch completed with all records imported successfully."

    return {
        "batch_id": batch.id,
        "source_type": batch.source_type,
        "file_name": batch.file_name,
        "import_status": batch.import_status,
        "total_records": batch.total_records,
        "successful_records": batch.successful_records,
        "failed_records": batch.failed_records,
        "settlements_created": batch.settlements_created,
        "is_eligible_for_reconciliation": eligible,
        "warning": warning,
        "message": message,
        "failure_reason": batch.failure_reason,
        "errors": list(batch.error_summary or []),
    }


def _elapsed_age_seconds(now, earlier) -> float | None:
    """Return non-negative elapsed seconds from `earlier` to `now`, rounded to 2 decimals."""
    if earlier is None:
        return None
    seconds = max(0.0, (now - earlier).total_seconds())
    return round(seconds, 2)


def get_import_worker_health(*, user) -> dict[str, Any]:
    """
    Return aggregate asynchronous import queue and worker-liveness metrics.

    Never exposes execution tokens, worker PIDs/hostnames, file names, error strings,
    or staged CSV bytes.
    """
    require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    now = timezone.now()
    lease_seconds = max(10, int(getattr(settings, "IMPORT_JOB_LEASE_SECONDS", 90)))
    heartbeat_cutoff = now - timedelta(seconds=lease_seconds)

    job_agg = ImportJob.objects.aggregate(
        queued_jobs=Count("id", filter=Q(status=ImportJob.JobStatus.QUEUED)),
        claimable_queued_jobs=Count(
            "id",
            filter=Q(status=ImportJob.JobStatus.QUEUED, available_at__lte=now),
        ),
        processing_jobs=Count("id", filter=Q(status=ImportJob.JobStatus.PROCESSING)),
        active_leased_jobs=Count(
            "id",
            filter=Q(status=ImportJob.JobStatus.PROCESSING, lease_expires_at__gt=now),
        ),
        recent_heartbeat_jobs=Count(
            "id",
            filter=Q(
                status=ImportJob.JobStatus.PROCESSING,
                lease_expires_at__gt=now,
                heartbeat_at__gte=heartbeat_cutoff,
            ),
        ),
        failed_jobs=Count("id", filter=Q(status=ImportJob.JobStatus.FAILED)),
        completed_jobs=Count("id", filter=Q(status=ImportJob.JobStatus.COMPLETED)),
        expired_leases=Count(
            "id",
            filter=Q(status=ImportJob.JobStatus.PROCESSING, lease_expires_at__lte=now),
        ),
        oldest_queued_created_at=Min(
            "created_at",
            filter=Q(status=ImportJob.JobStatus.QUEUED),
        ),
        oldest_claimable_available_at=Min(
            "available_at",
            filter=Q(status=ImportJob.JobStatus.QUEUED, available_at__lte=now),
        ),
    )

    staged_agg = ImportStagedFile.objects.aggregate(
        staged_files_count=Count("id"),
        staged_storage_bytes=Coalesce(Sum("file_size"), 0),
        expired_staged_files=Count("id", filter=Q(expires_at__lte=now)),
    )

    active_db_backends = 0
    active_leased_jobs = int(job_agg["active_leased_jobs"] or 0)
    if active_leased_jobs > 0 and connection.vendor == "postgresql":
        backend_rows = ImportJob.objects.filter(
            status=ImportJob.JobStatus.PROCESSING,
            lease_expires_at__gt=now,
            worker_db_pid__isnull=False,
        ).values_list("worker_db_pid", "worker_db_session_start")
        for db_pid, session_start in backend_rows:
            if is_db_backend_active(connection, db_pid, session_start):
                active_db_backends += 1

    expired_leases = int(job_agg["expired_leases"] or 0)
    oldest_queued_age = _elapsed_age_seconds(now, job_agg["oldest_queued_created_at"])
    oldest_claimable_age = _elapsed_age_seconds(now, job_agg["oldest_claimable_available_at"])
    queue_stalled = oldest_claimable_age is not None and oldest_claimable_age > lease_seconds

    if expired_leases > 0 or queue_stalled:
        worker_liveness = "stalled"
        overall_status = "degraded"
    elif active_leased_jobs > 0:
        worker_liveness = "active"
        overall_status = "ok"
    else:
        worker_liveness = "idle"
        overall_status = "ok"

    return {
        "status": overall_status,
        "worker_liveness": worker_liveness,
        "queued_jobs": int(job_agg["queued_jobs"] or 0),
        "claimable_queued_jobs": int(job_agg["claimable_queued_jobs"] or 0),
        "processing_jobs": int(job_agg["processing_jobs"] or 0),
        "active_leased_jobs": active_leased_jobs,
        "recent_heartbeat_jobs": int(job_agg["recent_heartbeat_jobs"] or 0),
        "active_db_backends": active_db_backends,
        "failed_jobs": int(job_agg["failed_jobs"] or 0),
        "completed_jobs": int(job_agg["completed_jobs"] or 0),
        "expired_leases": expired_leases,
        "oldest_queued_job_age_seconds": oldest_queued_age,
        "oldest_claimable_job_age_seconds": oldest_claimable_age,
        "staged_files_count": int(staged_agg["staged_files_count"] or 0),
        "staged_storage_bytes": int(staged_agg["staged_storage_bytes"] or 0),
        "expired_staged_files": int(staged_agg["expired_staged_files"] or 0),
        "lease_seconds": lease_seconds,
    }
