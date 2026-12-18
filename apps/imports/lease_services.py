"""Secondary autocommit heartbeat/lease manager and primary connection keepalive guard."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import timedelta
from typing import Callable

from django.conf import settings
from django.db import connection, connections
from django.utils import timezone

from apps.imports.error_classification import (
    HeartbeatRenewalFailedError,
    StaleExecutionTokenError,
    WorkerShutdownRequestedError,
    is_lock_not_available_error,
)
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile

logger = logging.getLogger(__name__)


class JobExecutionLeaseGuard:
    """
    Manage worker fencing, lease renewal, progress updates, and primary connection keepalive.

    Maintains a secondary independent PostgreSQL connection (autocommit=True) to update
    ImportJob heartbeat, lease_expires_at, processed_records, bytes_processed, and current_phase
    without colliding with or waiting on the primary atomic financial transaction C.
    """

    def __init__(
        self,
        *,
        job_id: int,
        execution_token: uuid.UUID,
        lease_seconds: int | None = None,
        heartbeat_interval_seconds: int | None = None,
        keepalive_interval_seconds: int | None = None,
        shutdown_requested_fn: Callable[[], bool] | None = None,
        secondary_connection=None,
    ) -> None:
        self.job_id = int(job_id)
        self.execution_token = execution_token
        self.lease_seconds = max(
            10,
            int(
                lease_seconds
                if lease_seconds is not None
                else getattr(settings, "IMPORT_JOB_LEASE_SECONDS", 90)
            ),
        )
        self.heartbeat_interval_seconds = max(
            1,
            int(
                heartbeat_interval_seconds
                if heartbeat_interval_seconds is not None
                else getattr(settings, "IMPORT_JOB_HEARTBEAT_INTERVAL_SECONDS", 15)
            ),
        )
        self.keepalive_interval_seconds = max(
            1,
            int(
                keepalive_interval_seconds
                if keepalive_interval_seconds is not None
                else getattr(settings, "IMPORT_PRIMARY_KEEPALIVE_INTERVAL_SECONDS", 30)
            ),
        )
        self.shutdown_requested_fn = shutdown_requested_fn

        self._owns_secondary = secondary_connection is None
        self._secondary_conn = secondary_connection
        now_mono = time.monotonic()
        self._last_heartbeat_mono = now_mono
        self._last_successful_renewal_mono = now_mono
        self._last_keepalive_mono = now_mono
        self._last_phase: str | None = None
        self.heartbeat_updates_count = 0
        self.keepalive_queries_count = 0
        self._statement_started_mono: float | None = None
        self._last_statement_elapsed_ms: float | None = None
        self.commit_in_flight: bool = False

    def _ensure_secondary_connection(self):
        if self._secondary_conn is None:
            conn = connections.create_connection("default")
            conn.set_autocommit(True)
            self._secondary_conn = conn
        elif self._owns_secondary:
            try:
                if not self._secondary_conn.get_autocommit():
                    self._secondary_conn.set_autocommit(True)
            except Exception:
                pass
        return self._secondary_conn

    def close(self) -> None:
        """Close the dedicated secondary database connection if owned by this guard."""
        if self._owns_secondary and self._secondary_conn is not None:
            try:
                self._secondary_conn.close()
            except Exception:
                logger.exception("Error while closing secondary heartbeat DB connection for job_id=%s.", self.job_id)
            finally:
                self._secondary_conn = None

    def __enter__(self) -> "JobExecutionLeaseGuard":
        self._ensure_secondary_connection()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def check_shutdown(self) -> None:
        """Raise WorkerShutdownRequestedError immediately if worker stop has been signaled."""
        if self.shutdown_requested_fn is not None and self.shutdown_requested_fn():
            raise WorkerShutdownRequestedError(
                f"Graceful shutdown requested while processing import job_id={self.job_id}."
            )

    def send_primary_keepalive(self) -> None:
        """Execute lightweight SELECT 1 on the active primary connection to prevent false 25P03 idle timeout."""
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        self.keepalive_queries_count += 1
        self._last_keepalive_mono = time.monotonic()

    def renew_heartbeat(
        self,
        *,
        current_phase: str,
        processed_records: int,
        bytes_processed: int,
    ) -> None:
        """
        Update heartbeat, lease expiration, and progress via independent autocommit SQL.

        Raises StaleExecutionTokenError immediately when rowcount == 0 (ownership lost), or
        HeartbeatRenewalFailedError if repeated failures bring elapsed time too close to lease expiry.
        """
        now_dt = timezone.now()
        new_lease = now_dt + timedelta(seconds=self.lease_seconds)
        now_mono = time.monotonic()

        try:
            sec_conn = self._ensure_secondary_connection()
            with sec_conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE import_jobs
                    SET heartbeat_at = %s,
                        lease_expires_at = %s,
                        processed_records = %s,
                        bytes_processed = %s,
                        current_phase = %s,
                        updated_at = %s
                    WHERE id = %s
                      AND execution_token = %s
                      AND status = %s
                    """,
                    [
                        now_dt,
                        new_lease,
                        max(0, int(processed_records)),
                        max(0, int(bytes_processed)),
                        current_phase,
                        now_dt,
                        self.job_id,
                        self.execution_token,
                        ImportJob.JobStatus.PROCESSING,
                    ],
                )
                rowcount = cursor.rowcount
        except Exception as exc:
            # Close potentially broken secondary socket cleanly before deciding retry vs safety abort
            if self._owns_secondary and self._secondary_conn is not None:
                try:
                    self._secondary_conn.close()
                except Exception:
                    pass
                self._secondary_conn = None

            elapsed_since_good = now_mono - self._last_successful_renewal_mono
            safety_cutoff = max(2.0, float(self.lease_seconds) * 0.85)
            logger.warning(
                "Secondary heartbeat failed for job_id=%s (elapsed=%.1fs / cutoff=%.1fs): %s",
                self.job_id,
                elapsed_since_good,
                safety_cutoff,
                exc,
            )
            if elapsed_since_good >= safety_cutoff:
                raise HeartbeatRenewalFailedError(
                    f"Heartbeat renewal failed for {elapsed_since_good:.1f}s approaching {self.lease_seconds}s lease limit."
                ) from exc
            return

        if rowcount != 1:
            raise StaleExecutionTokenError(
                f"Execution token fencing check failed for job_id={self.job_id} (rowcount={rowcount})."
            )

        self._last_heartbeat_mono = now_mono
        self._last_successful_renewal_mono = now_mono
        self._last_phase = current_phase
        self.heartbeat_updates_count += 1

    def checkpoint(
        self,
        *,
        current_phase: str,
        processed_records: int,
        bytes_processed: int,
        force_heartbeat: bool = False,
        force_keepalive: bool = False,
    ) -> None:
        """
        Perform active progress checkpoint inside C:
        1. Abort immediately if worker shutdown signaled.
        2. Run primary SELECT 1 keepalive if keepalive interval elapsed.
        3. Renew secondary heartbeat/lease + progress if phase changed, forced, or interval elapsed.
        """
        self.check_shutdown()
        now_mono = time.monotonic()

        if force_keepalive or (now_mono - self._last_keepalive_mono >= float(self.keepalive_interval_seconds)):
            self.send_primary_keepalive()

        phase_changed = current_phase != self._last_phase
        heartbeat_due = (now_mono - self._last_heartbeat_mono) >= float(self.heartbeat_interval_seconds)
        if force_heartbeat or phase_changed or heartbeat_due:
            self.renew_heartbeat(
                current_phase=current_phase,
                processed_records=processed_records,
                bytes_processed=bytes_processed,
            )

    def begin_statement_timer(self) -> None:
        """Record start timestamp around a bulk SQL statement/batch for 57014 elapsed checks."""
        self._statement_started_mono = time.monotonic()

    def end_statement_timer(self) -> None:
        """Record completion elapsed ms for the most recent timed SQL operation."""
        if self._statement_started_mono is not None:
            self._last_statement_elapsed_ms = (time.monotonic() - self._statement_started_mono) * 1000.0
            self._statement_started_mono = None

    def last_statement_elapsed_ms(self) -> float | None:
        """Return elapsed ms of the current (if interrupted mid-statement) or last completed SQL operation."""
        if self._statement_started_mono is not None:
            return (time.monotonic() - self._statement_started_mono) * 1000.0
        return self._last_statement_elapsed_ms

    def mark_commit_in_flight(self) -> None:
        """Flag that finalized SQL updates ran inside C and PostgreSQL COMMIT is imminent/in-flight."""
        self.commit_in_flight = True

    def mark_commit_confirmed(self) -> None:
        """Clear commit_in_flight after PostgreSQL COMMIT succeeds without exception."""
        self.commit_in_flight = False


def configure_worker_financial_timeouts(
    *,
    statement_timeout_ms: int | None,
    idle_in_transaction_timeout_ms: int | None,
) -> None:
    """Apply PostgreSQL transaction-local timeouts inside financial transaction C."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        if statement_timeout_ms is not None and int(statement_timeout_ms) >= 0:
            cursor.execute(f"SET LOCAL statement_timeout = '{int(statement_timeout_ms)}ms'")
        if idle_in_transaction_timeout_ms is not None and int(idle_in_transaction_timeout_ms) > 0:
            cursor.execute(
                f"SET LOCAL idle_in_transaction_session_timeout = '{int(idle_in_transaction_timeout_ms)}ms'"
            )


def finalize_worker_import_batch_and_job(
    *,
    batch: ImportBatch,
    execution_token: uuid.UUID,
    total_records: int,
    settlements_created: int = 0,
    error_summary: list | None = None,
    bytes_processed: int = 0,
) -> ImportJob:
    """
    Finalize ImportBatch metadata, token-fenced ImportJob COMPLETED state, and staged cleanup
    within the SAME atomic transaction C as the financial writes.
    """
    now = timezone.now()
    bounded_errors = list(error_summary or [])[: int(getattr(settings, "MAX_IMPORT_ERROR_DETAILS", 20))]

    batch.settlements_created = max(0, int(settlements_created))
    batch.error_summary = bounded_errors
    batch.failure_reason = ""
    batch.save(update_fields=["settlements_created", "error_summary", "failure_reason"])

    locked_job = (
        ImportJob.objects.select_for_update(of=("self",))
        .filter(import_batch_id=batch.id)
        .first()
    )
    if (
        locked_job is None
        or locked_job.status != ImportJob.JobStatus.PROCESSING
        or locked_job.execution_token != execution_token
    ):
        raise StaleExecutionTokenError(
            f"Finalization fencing rejected for batch_id={batch.id}; execution_token={execution_token} is no longer active."
        )

    locked_job.status = ImportJob.JobStatus.COMPLETED
    locked_job.current_phase = ImportJob.Phase.COMPLETED
    locked_job.processed_records = max(0, int(total_records))
    locked_job.bytes_processed = max(0, int(bytes_processed))
    locked_job.completed_at = now
    locked_job.heartbeat_at = now
    locked_job.execution_token = None
    locked_job.worker_id = ""
    locked_job.worker_db_pid = None
    locked_job.worker_db_session_start = None
    locked_job.lease_expires_at = None
    locked_job.failure_reason = ""
    locked_job.last_error_code = ""
    locked_job.save(
        update_fields=[
            "status",
            "current_phase",
            "processed_records",
            "bytes_processed",
            "completed_at",
            "heartbeat_at",
            "execution_token",
            "worker_id",
            "worker_db_pid",
            "worker_db_session_start",
            "lease_expires_at",
            "failure_reason",
            "last_error_code",
            "updated_at",
        ]
    )

    try:
        staged = (
            ImportStagedFile.objects.select_for_update(nowait=True)
            .filter(import_batch_id=batch.id)
            .first()
        )
        if staged is not None:
            staged.delete()
    except Exception as exc:
        if not is_lock_not_available_error(exc):
            raise

    return locked_job
