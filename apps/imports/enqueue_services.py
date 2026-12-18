"""Atomic asynchronous CSV enqueue services with quota and header validation."""

from __future__ import annotations

import hashlib
import io
import logging
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.imports.error_classification import iter_exception_chain
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile
from apps.imports.services import DuplicateImportError
from apps.imports.validators import iter_csv_structure, validate_csv_upload_stream
from apps.users.audit_services import record_audit_log
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor


def _is_unique_batch_violation(exc: BaseException) -> bool:
    for item in iter_exception_chain(exc):
        diag = getattr(item, "diag", None)
        if getattr(diag, "constraint_name", None) == "imports_unique_active_or_completed_file":
            return True
    return "imports_unique_active_or_completed_file" in str(exc)

logger = logging.getLogger(__name__)

# Dedicated signed 64-bit PostgreSQL transaction advisory lock key for enqueue admission quotas.
# Distinct from reconciliation's session advisory lock key.
IMPORT_ADMISSION_ADVISORY_LOCK_KEY = 91827364501928374

SOURCE_REQUIRED_CSV_HEADERS: dict[str, tuple[str, ...]] = {
    ImportBatch.SourceType.BUSINESS: (
        "business_transaction_id",
        "order_id",
        "amount",
        "currency",
        "payment_status",
        "transaction_date",
    ),
    ImportBatch.SourceType.GATEWAY: (
        "gateway_transaction_id",
        "order_id",
        "amount",
        "currency",
        "payment_status",
        "transaction_date",
    ),
    ImportBatch.SourceType.BANK: (
        "settlement_reference",
        "settlement_date",
        "currency",
        "gross_amount",
        "fee_amount",
        "refund_amount",
        "adjustment_amount",
        "net_amount",
        "gateway_transaction_id",
        "item_amount",
    ),
}


class QueueCapacityExceededError(Exception):
    """Raised when global, per-user, or staged-storage upload admission quotas are full."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str,
        retry_after_seconds: int,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retry_after_seconds = retry_after_seconds


class _DuplicateQueuedOrCompletedBatch(Exception):
    """Internal rollback signal when an active or completed duplicate batch already exists."""

    def __init__(self, existing_batch: ImportBatch) -> None:
        super().__init__("Duplicate batch detected during enqueue.")
        self.existing_batch = existing_batch


def _validate_headers_and_read_staged_bytes(
    *,
    uploaded_file: Any,
    source_type: str,
) -> tuple[str, str, bytes]:
    """
    Validate CSV stream, headers, and non-header-only data cleanly, then return staged bytes.

    Reuses validate_csv_upload_stream() and iter_csv_structure(), reading only the header
    and first valid data row before staging exact verified bytes without leaking temporary
    spooled files.
    """
    required_headers = SOURCE_REQUIRED_CSV_HEADERS[source_type]
    safe_file_name, file_hash, raw_stream = validate_csv_upload_stream(uploaded_file)
    cleanup_required = raw_stream is not uploaded_file

    text_stream: io.TextIOWrapper | None = None
    try:
        raw_stream.seek(0)
        text_stream = io.TextIOWrapper(
            raw_stream,
            encoding="utf-8-sig",
            newline="",
            errors="strict",
        )
        rows_iter = iter_csv_structure(text_stream, required_headers)
        # Advance once to confirm required headers match AND at least one valid data row exists.
        next(rows_iter)

        if text_stream is not None:
            text_stream.detach()
            text_stream = None

        raw_stream.seek(0)
        payload_bytes = raw_stream.read()
        if isinstance(payload_bytes, str):
            payload_bytes = payload_bytes.encode("utf-8")

        computed_hash = hashlib.sha256(payload_bytes).hexdigest()
        if computed_hash != file_hash:
            raise ValueError("Staged payload SHA-256 checksum mismatch prior to enqueue.")

        return safe_file_name, file_hash, payload_bytes
    finally:
        if text_stream is not None:
            try:
                text_stream.detach()
            except Exception:
                pass
        if cleanup_required:
            try:
                raw_stream.close()
            except Exception:
                pass
        else:
            try:
                if hasattr(raw_stream, "seek"):
                    raw_stream.seek(0)
            except Exception:
                pass


def enqueue_csv_import(
    *,
    user: User,
    source_type: str,
    uploaded_file: Any,
) -> dict[str, Any]:
    """
    Validate an uploaded CSV stream and atomically stage ImportBatch + ImportStagedFile + ImportJob.

    Enforces:
    - Active ADMIN/FINANCE DB-backed actor check via require_active_user_actor().
    - Streaming upload validation, header match, non-empty data row check, and SHA-256 verification.
    - Serialized admission quotas via PostgreSQL pg_advisory_xact_lock:
      * Per-user active jobs <= IMPORT_USER_ACTIVE_LIMIT (429 Too Many Requests).
      * Global active jobs <= IMPORT_GLOBAL_ACTIVE_LIMIT (503 Service Unavailable).
      * Total staged BYTEA storage <= IMPORT_MAX_STAGED_STORAGE_BYTES (503 Service Unavailable).
    - Active/completed duplicate rejection (409 Conflict + IMPORT_DUPLICATE_REJECTED AuditLog).
    """
    if source_type not in SOURCE_REQUIRED_CSV_HEADERS:
        raise ValueError(f"Unsupported CSV import source_type: '{source_type}'.")

    validated_user = require_active_user_actor(
        user,
        allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
        message=IsAdminOrFinanceRole.message,
    )

    safe_file_name, file_hash, payload_bytes = _validate_headers_and_read_staged_bytes(
        uploaded_file=uploaded_file,
        source_type=source_type,
    )
    payload_size = len(payload_bytes)

    user_active_limit = int(getattr(settings, "IMPORT_USER_ACTIVE_LIMIT", 5))
    global_active_limit = int(getattr(settings, "IMPORT_GLOBAL_ACTIVE_LIMIT", 25))
    max_staged_storage_bytes = int(getattr(settings, "IMPORT_MAX_STAGED_STORAGE_BYTES", 250 * 1024 * 1024))
    max_attempts = int(getattr(settings, "IMPORT_JOB_MAX_ATTEMPTS", 3))
    retention_hours = int(getattr(settings, "IMPORT_STAGED_FILE_RETENTION_HOURS", 24))
    retry_after_seconds = int(getattr(settings, "IMPORT_QUEUE_ADMISSION_RETRY_AFTER_SECONDS", 30))

    now = timezone.now()
    expires_at = now + timedelta(hours=retention_hours)

    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        [IMPORT_ADMISSION_ADVISORY_LOCK_KEY],
                    )

            existing_batch = (
                ImportBatch.objects.filter(
                    source_type=source_type,
                    file_hash=file_hash,
                    import_status__in=[
                        ImportBatch.ImportStatus.QUEUED,
                        ImportBatch.ImportStatus.PROCESSING,
                        ImportBatch.ImportStatus.COMPLETED,
                    ],
                )
                .order_by("-uploaded_at", "-id")
                .first()
            )
            if existing_batch is not None:
                raise _DuplicateQueuedOrCompletedBatch(existing_batch)

            active_statuses = [
                ImportJob.JobStatus.QUEUED,
                ImportJob.JobStatus.PROCESSING,
            ]
            user_active_count = ImportJob.objects.filter(
                status__in=active_statuses,
                import_batch__uploaded_by_id=validated_user.id,
            ).count()
            if user_active_count >= user_active_limit:
                raise QueueCapacityExceededError(
                    f"Per-user active import limit ({user_active_limit}) reached; retry after existing imports finish.",
                    status_code=429,
                    code="USER_IMPORT_QUEUE_LIMIT",
                    retry_after_seconds=retry_after_seconds,
                )

            global_active_count = ImportJob.objects.filter(status__in=active_statuses).count()
            if global_active_count >= global_active_limit:
                raise QueueCapacityExceededError(
                    f"Global active import limit ({global_active_limit}) reached; service busy, please retry later.",
                    status_code=503,
                    code="GLOBAL_IMPORT_QUEUE_LIMIT",
                    retry_after_seconds=retry_after_seconds,
                )

            staged_storage_used = (
                ImportStagedFile.objects.aggregate(total=Coalesce(Sum("file_size"), 0))["total"] or 0
            )
            if staged_storage_used + payload_size > max_staged_storage_bytes:
                raise QueueCapacityExceededError(
                    "Staged CSV payload storage quota exceeded; retry after active imports drain.",
                    status_code=503,
                    code="STAGED_STORAGE_CAPACITY_EXCEEDED",
                    retry_after_seconds=retry_after_seconds,
                )

            batch = ImportBatch.objects.create(
                uploaded_by=validated_user,
                source_type=source_type,
                file_name=safe_file_name,
                file_hash=file_hash,
                import_status=ImportBatch.ImportStatus.QUEUED,
            )
            ImportStagedFile.objects.create(
                import_batch=batch,
                file=payload_bytes,
                file_hash=file_hash,
                file_size=payload_size,
                expires_at=expires_at,
            )
            job = ImportJob.objects.create(
                import_batch=batch,
                status=ImportJob.JobStatus.QUEUED,
                current_phase=ImportJob.Phase.QUEUED,
                attempt_count=0,
                retry_count=0,
                max_attempts=max_attempts,
                available_at=now,
            )
            record_audit_log(
                user=validated_user,
                action="IMPORT_STARTED",
                entity_type="IMPORT_BATCH",
                entity_id=str(batch.id),
                description=(
                    f"Queued {source_type} CSV import '{safe_file_name}' for asynchronous processing."
                ),
                metadata={
                    "source_type": source_type,
                    "file_name": safe_file_name,
                    "file_hash": file_hash,
                    "import_job_id": job.id,
                    "file_size": payload_size,
                    "async": True,
                },
            )
    except _DuplicateQueuedOrCompletedBatch as dup_sig:
        record_audit_log(
            user=validated_user,
            action="IMPORT_DUPLICATE_REJECTED",
            entity_type="IMPORT_BATCH",
            entity_id=str(dup_sig.existing_batch.id),
            description=(
                f"Rejected duplicate {source_type} CSV upload '{safe_file_name}' "
                f"(matches batch #{dup_sig.existing_batch.id})."
            ),
            metadata={
                "source_type": source_type,
                "file_name": safe_file_name,
                "file_hash": file_hash,
                "existing_batch_id": dup_sig.existing_batch.id,
                "existing_status": dup_sig.existing_batch.import_status,
            },
        )
        raise DuplicateImportError(
            detail=(
                f"This CSV file already has an active or completed {source_type} import "
                f"(batch #{dup_sig.existing_batch.id}, status: {dup_sig.existing_batch.import_status})."
            )
        )
    except IntegrityError as exc:
        if not _is_unique_batch_violation(exc):
            raise
        existing_batch = (
            ImportBatch.objects.filter(
                source_type=source_type,
                file_hash=file_hash,
                import_status__in=[
                    ImportBatch.ImportStatus.QUEUED,
                    ImportBatch.ImportStatus.PROCESSING,
                    ImportBatch.ImportStatus.COMPLETED,
                ],
            )
            .order_by("-uploaded_at", "-id")
            .first()
        )
        record_audit_log(
            user=validated_user,
            action="IMPORT_DUPLICATE_REJECTED",
            entity_type="IMPORT_BATCH",
            entity_id=str(existing_batch.id) if existing_batch else "",
            description=f"Rejected duplicate {source_type} CSV upload '{safe_file_name}' after race condition.",
            metadata={
                "source_type": source_type,
                "file_name": safe_file_name,
                "file_hash": file_hash,
                "existing_batch_id": existing_batch.id if existing_batch else None,
            },
        )
        if existing_batch is not None:
            raise DuplicateImportError(
                detail=(
                    f"This CSV file already has an active or completed {source_type} import "
                    f"(batch #{existing_batch.id}, status: {existing_batch.import_status})."
                )
            ) from exc
        raise

    return {
        "import_batch": batch,
        "import_job": job,
        "file_size": payload_size,
    }
