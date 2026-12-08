"""Concurrency-safe Admin recovery service for stale PROCESSING ImportBatches."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from psycopg import errors as psycopg_errors
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.imports.models import ImportBatch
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
    return (
        isinstance(cause, psycopg_errors.LockNotAvailable)
        and sqlstate == "55P03"
    )


def recover_stale_processing_batch(
    *,
    batch_id: int,
    acting_admin,
    reason: str | None = None,
) -> ImportBatch:
    """
    Safely transition a stale PROCESSING ImportBatch to FAILED under a FOR UPDATE lock.

    Uses a bounded PostgreSQL transaction-local lock_timeout so an active import holding
    the row lock triggers SQLSTATE 55P03 -> HTTP 409 rather than hanging or aborting a live
    import, and verifies zero linked transaction/settlement records exist before failing.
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

            batch = (
                ImportBatch.objects.select_for_update()
                .filter(pk=batch_id)
                .first()
            )
            if batch is None:
                raise NotFound(f"ImportBatch #{batch_id} does not exist.")

            # Re-check current status after acquiring the lock
            if batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                raise ImportBatchRecoveryConflictError(
                    detail=(
                        f"ImportBatch #{batch.id} has status '{batch.import_status}' "
                        "and cannot be marked FAILED."
                    )
                )

            # Secondary safeguard: enforce minimum batch age
            min_age = timedelta(minutes=stale_minutes)
            if timezone.now() - batch.uploaded_at < min_age:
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

            recovered = fail_import_batch(
                batch=batch,
                reason=f"{cleaned_reason} (recovered by admin '{validated_admin.username}')",
                user=validated_admin,
                total_records=0,
                failed_records=0,
            )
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
        "Admin '%s' recovered stale PROCESSING batch id=%s as FAILED.",
        validated_admin.username,
        recovered.id,
    )
    return recovered
