"""Service layer for import batch lifecycle, duplicate protection, and queries."""

import logging

from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.exceptions import APIException

from apps.imports.models import ImportBatch
from apps.users.audit_services import record_audit_log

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


def start_import_batch(
    *,
    user,
    source_type: str,
    file_name: str,
    file_hash: str,
) -> ImportBatch:
    """
    Create a PROCESSING ImportBatch while blocking duplicate active/completed files.

    `IntegrityError` is caught OUTSIDE `transaction.atomic()` so that if a concurrent
    request triggers PostgreSQL's conditional UniqueConstraint, the rolled-back atomic
    block does not poison the connection for subsequent audit logging.
    """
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
            user=user,
            source_type=source_type,
            file_name=file_name,
            file_hash=file_hash,
        )
        raise DuplicateImportError()

    try:
        with transaction.atomic():
            batch = ImportBatch.objects.create(
                uploaded_by=user,
                source_type=source_type,
                file_name=file_name,
                file_hash=file_hash,
                import_status=ImportBatch.ImportStatus.PROCESSING,
            )
    except IntegrityError as exc:
        _log_duplicate_rejection(
            user=user,
            source_type=source_type,
            file_name=file_name,
            file_hash=file_hash,
        )
        raise DuplicateImportError() from exc

    record_audit_log(
        user=user,
        action="IMPORT_STARTED",
        entity_type="IMPORT_BATCH",
        entity_id=batch.id,
        description=(
            f"Started {source_type} CSV import batch #{batch.id} ('{file_name}') "
            f"by '{user.username}'."
        ),
        metadata={
            "source_type": source_type,
            "file_name": file_name,
            "file_hash": file_hash,
        },
    )
    logger.info(
        "Started import batch id=%s source_type=%s file='%s' user='%s'.",
        batch.id,
        source_type,
        file_name,
        user.username,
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


def get_import_batches_queryset(
    *,
    source_type: str | None = None,
    import_status: str | None = None,
):
    """Return ImportBatch queryset with uploader preloaded to avoid N+1 queries."""
    queryset = ImportBatch.objects.select_related("uploaded_by").order_by(
        "-uploaded_at", "-id"
    )
    if source_type:
        queryset = queryset.filter(source_type=source_type.strip().upper())
    if import_status:
        queryset = queryset.filter(import_status=import_status.strip().upper())
    return queryset


def build_batch_result_summary(batch: ImportBatch) -> dict:
    """Build a structured result summary including reconciliation eligibility."""
    eligible = batch.is_eligible_for_reconciliation
    warning = None
    if batch.import_status == ImportBatch.ImportStatus.PROCESSING:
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
        "is_eligible_for_reconciliation": eligible,
        "warning": warning,
        "message": message,
    }
