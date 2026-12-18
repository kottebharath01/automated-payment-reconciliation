"""Service layer for import batch lifecycle, duplicate protection, and queries."""

import logging

from django.db import IntegrityError, transaction
from psycopg import errors as psycopg_errors
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from apps.imports.models import ImportBatch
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
