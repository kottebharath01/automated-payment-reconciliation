"""Transaction preconditions and fail-fast PostgreSQL session advisory locking."""

import logging
import time
from contextlib import contextmanager

from django.conf import settings
from django.db import connection

from apps.reconciliation.exceptions import (
    ReconciliationLockTimeoutError,
    ReconciliationTransactionStateError,
)

logger = logging.getLogger(__name__)

# Fixed signed 64-bit PostgreSQL advisory lock key dedicated to reconciliation run triggers.
RECONCILIATION_TRIGGER_LOCK_ID = 6_042_026_001
DEFAULT_RECONCILIATION_LOCK_TIMEOUT_MS = 5000
LOCK_POLL_INTERVAL_SECONDS = 0.025


def validate_reconciliation_preconditions() -> None:
    """
    Validate transaction and DB connection preconditions before acquiring any advisory lock.

    Requires non-atomic autocommit entry, clean rollback state, and a genuinely usable
    PostgreSQL connection (verified with `is_usable()`, not `ensure_connection()` alone).
    """
    if connection.vendor != "postgresql":
        raise ReconciliationTransactionStateError(
            f"Reconciliation requires PostgreSQL, found backend '{connection.vendor}'."
        )
    if connection.in_atomic_block:
        raise ReconciliationTransactionStateError(
            "Reconciliation trigger must execute outside any existing transaction.atomic() block."
        )
    try:
        autocommit = connection.get_autocommit()
    except Exception as exc:
        raise ReconciliationTransactionStateError(
            "Unable to verify database autocommit state before reconciliation."
        ) from exc
    if not autocommit:
        raise ReconciliationTransactionStateError(
            "Reconciliation trigger requires autocommit=True prior to advisory lock acquisition."
        )
    if connection.needs_rollback:
        raise ReconciliationTransactionStateError(
            "Database connection requires rollback and cannot start reconciliation."
        )

    try:
        connection.ensure_connection()
        usable = connection.is_usable()
    except Exception as exc:
        raise ReconciliationTransactionStateError(
            "Database connection is unusable before reconciliation."
        ) from exc

    if not usable:
        raise ReconciliationTransactionStateError(
            "Database connection failed usability check before reconciliation."
        )


def _release_advisory_lock_or_close(lock_id: int) -> None:
    """
    Unlock the session advisory lock cleanly, or close the connection under any unsafe state.

    Under CONN_MAX_AGE=60, closing the cursor never releases a session-level advisory lock,
    so any unlock failure, False return, rollback flag, open atomic block, or unusable socket
    must close the underlying connection so PostgreSQL drops the session lock immediately.
    """
    should_close = False
    try:
        if (
            connection.connection is None
            or connection.in_atomic_block
            or connection.needs_rollback
            or not connection.is_usable()
        ):
            should_close = True
        else:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
                row = cursor.fetchone()
                unlocked = bool(row and row[0])
                if not unlocked:
                    logger.warning(
                        "pg_advisory_unlock(%s) returned False; closing connection to release lock.",
                        lock_id,
                    )
                    should_close = True
    except Exception:
        logger.warning(
            "Failed to release pg_advisory_unlock(%s); closing connection cleanly.",
            lock_id,
            exc_info=True,
        )
        should_close = True

    if should_close:
        try:
            connection.close()
        except Exception:
            logger.exception(
                "Error while closing DB connection after advisory lock cleanup (%s).",
                lock_id,
            )


@contextmanager
def reconciliation_advisory_lock(
    *,
    lock_id: int = RECONCILIATION_TRIGGER_LOCK_ID,
    timeout_ms: int | None = None,
):
    """
    Acquire PostgreSQL session-level `pg_try_advisory_lock` outside any transaction snapshot.

    Uses a bounded fail-fast timeout (default 5000ms) and guarantees session lock release
    across normal returns, Tier 1/Tier 2 errors, and persistent CONN_MAX_AGE=60 pools.
    """
    validate_reconciliation_preconditions()

    resolved_timeout_ms = (
        int(timeout_ms)
        if timeout_ms is not None
        else int(getattr(settings, "RECONCILIATION_LOCK_TIMEOUT_MS", DEFAULT_RECONCILIATION_LOCK_TIMEOUT_MS))
    )
    resolved_timeout_ms = max(1, resolved_timeout_ms)
    deadline = time.monotonic() + (resolved_timeout_ms / 1000.0)

    acquired = False
    while True:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
            row = cursor.fetchone()
            acquired = bool(row and row[0])

        if acquired:
            break

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReconciliationLockTimeoutError()
        time.sleep(min(LOCK_POLL_INTERVAL_SECONDS, remaining))

    try:
        yield
    finally:
        if acquired:
            _release_advisory_lock_or_close(lock_id)
