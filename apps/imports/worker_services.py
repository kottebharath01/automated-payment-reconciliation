"""PostgreSQL-backed asynchronous CSV import worker execution and polling loop."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import signal
import socket
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from django.conf import settings
from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

from apps.imports.cleanup_services import cleanup_staged_import_files, recover_expired_import_leases
from apps.imports.error_classification import (
    StagedFileChecksumMismatchError,
    StagedFileMissingError,
    is_lock_not_available_error,
    is_transient_db_connection_error,
    verify_postgresql_lc_messages,
)
from apps.imports.lease_services import JobExecutionLeaseGuard
from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile
from apps.imports.retry_services import handle_worker_execution_failure
from apps.payments.business_import_services import import_business_transactions_csv
from apps.payments.gateway_import_services import import_gateway_transactions_csv
from apps.payments.settlement_services import import_bank_settlements_csv
from apps.users.models import User
from apps.users.permissions import IsAdminOrFinanceRole, require_active_user_actor

logger = logging.getLogger(__name__)


class _NamedStagedBytesIO(io.BytesIO):
    """Seekable in-memory stream carrying `.name` and `.size` for staged BYTEA payloads."""

    def __init__(self, initial_bytes: bytes, *, name: str) -> None:
        super().__init__(initial_bytes)
        self.name = name
        self.size = len(initial_bytes)


@dataclass(frozen=True, slots=True)
class ClaimedImportJob:
    """Immutable metadata returned by transaction B after atomic SKIP LOCKED job claim."""

    job_id: int
    batch_id: int
    source_type: str
    file_name: str
    file_hash: str
    uploaded_by_id: int
    execution_token: uuid.UUID
    attempt_count: int
    retry_count: int
    max_attempts: int
    db_pid: int | None = None


def default_worker_id(*, slot: int = 0) -> str:
    """Generate a bounded identifiable worker instance label."""
    host = socket.gethostname()[:48]
    pid = os.getpid()
    raw = f"{host}:{pid}:t{slot}"
    return raw[:100]


def _current_postgres_backend_identity() -> tuple[int | None, Any]:
    if connection.vendor != "postgresql":
        return None, None
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    pg_backend_pid(),
                    (SELECT backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid() LIMIT 1)
                """
            )
            row = cursor.fetchone()
        if row:
            return int(row[0]), row[1]
    except Exception:
        return None, None
    return None, None


def claim_next_import_job(
    *,
    worker_id: str,
    lease_seconds: int | None = None,
) -> ClaimedImportJob | None:
    """
    Claim the oldest eligible QUEUED ImportJob using PostgreSQL SKIP LOCKED.

    Transaction B lock order: ImportJob (SKIP LOCKED) -> ImportBatch (NOWAIT).
    On SQLSTATE 55P03 contention on ImportBatch, yields silently (returns None).
    """
    effective_lease = max(
        10,
        int(
            lease_seconds
            if lease_seconds is not None
            else getattr(settings, "IMPORT_JOB_LEASE_SECONDS", 90)
        ),
    )
    now = timezone.now()
    lease_until = now + timedelta(seconds=effective_lease)
    token = uuid.uuid4()

    try:
        with transaction.atomic():
            job = (
                ImportJob.objects.select_for_update(skip_locked=True, of=("self",))
                .filter(
                    status=ImportJob.JobStatus.QUEUED,
                    available_at__lte=now,
                )
                .order_by("available_at", "id")
                .first()
            )
            if job is None:
                return None

            batch = (
                ImportBatch.objects.select_for_update(nowait=True)
                .filter(pk=job.import_batch_id)
                .first()
            )
            if batch is None or batch.import_status != ImportBatch.ImportStatus.QUEUED:
                return None

            db_pid, db_session_start = _current_postgres_backend_identity()
            new_attempt = int(job.attempt_count) + 1

            job.status = ImportJob.JobStatus.PROCESSING
            job.current_phase = ImportJob.Phase.VALIDATING_PAYLOAD
            job.attempt_count = new_attempt
            job.execution_token = token
            job.worker_id = str(worker_id)[:100]
            job.worker_db_pid = db_pid
            job.worker_db_session_start = db_session_start
            job.started_at = job.started_at or now
            job.heartbeat_at = now
            job.lease_expires_at = lease_until
            job.failure_reason = ""
            job.save(
                update_fields=[
                    "status",
                    "current_phase",
                    "attempt_count",
                    "execution_token",
                    "worker_id",
                    "worker_db_pid",
                    "worker_db_session_start",
                    "started_at",
                    "heartbeat_at",
                    "lease_expires_at",
                    "failure_reason",
                    "updated_at",
                ]
            )

            batch.import_status = ImportBatch.ImportStatus.PROCESSING
            batch.failure_reason = ""
            batch.save(update_fields=["import_status", "failure_reason"])

            return ClaimedImportJob(
                job_id=job.id,
                batch_id=batch.id,
                source_type=batch.source_type,
                file_name=batch.file_name,
                file_hash=batch.file_hash,
                uploaded_by_id=batch.uploaded_by_id,
                execution_token=token,
                attempt_count=new_attempt,
                retry_count=int(job.retry_count),
                max_attempts=int(job.max_attempts),
                db_pid=db_pid,
            )
    except Exception as exc:
        if is_lock_not_available_error(exc):
            return None
        raise


def _load_verified_staged_stream(claimed: ClaimedImportJob) -> tuple[_NamedStagedBytesIO, int]:
    staged = ImportStagedFile.objects.filter(import_batch_id=claimed.batch_id).first()
    if staged is None:
        raise StagedFileMissingError(
            f"ImportStagedFile missing for batch_id={claimed.batch_id}."
        )
    payload_bytes = bytes(staged.file)
    staged_size = int(staged.file_size)
    staged_hash = str(staged.file_hash)
    del staged

    if len(payload_bytes) != staged_size:
        raise StagedFileChecksumMismatchError(
            f"Staged payload length {len(payload_bytes)} does not match file_size={staged_size}."
        )
    computed_hash = hashlib.sha256(payload_bytes).hexdigest()
    if computed_hash != staged_hash or computed_hash != claimed.file_hash:
        raise StagedFileChecksumMismatchError(
            f"Staged payload SHA-256 verification failed for batch_id={claimed.batch_id}."
        )
    return _NamedStagedBytesIO(payload_bytes, name=claimed.file_name), staged_size


def execute_claimed_import_job(
    claimed: ClaimedImportJob,
    *,
    lease_seconds: int | None = None,
    heartbeat_interval_seconds: int | None = None,
    keepalive_interval_seconds: int | None = None,
    statement_timeout_ms: int | None = None,
    shutdown_requested_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """
    Execute one claimed ImportJob inside atomic financial transaction C.

    Maintains secondary autocommit heartbeat/lease renewal & fencing, runs primary
    connection keepalive on active progress, and routes any failure through clean
    transaction E/F retry/failure orchestration after C completely rolls back.
    """
    effective_lease = max(
        10,
        int(
            lease_seconds
            if lease_seconds is not None
            else getattr(settings, "IMPORT_JOB_LEASE_SECONDS", 90)
        ),
    )
    effective_stmt_timeout = (
        int(statement_timeout_ms)
        if statement_timeout_ms is not None
        else int(getattr(settings, "IMPORT_STATEMENT_TIMEOUT_MS", 60000))
    )

    # In production / TransactionTestCase, connection.in_atomic_block is False, so guard
    # opens an independent secondary autocommit connection. Inside Django TestCase/APITestCase
    # wrappers (already in an outer savepoint), reuse connection so uncommitted rows remain visible.
    in_outer_test_atomic = bool(connection.in_atomic_block)
    guard = JobExecutionLeaseGuard(
        job_id=claimed.job_id,
        execution_token=claimed.execution_token,
        lease_seconds=effective_lease,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        keepalive_interval_seconds=keepalive_interval_seconds,
        shutdown_requested_fn=shutdown_requested_fn,
        secondary_connection=connection if in_outer_test_atomic else None,
    )
    stream: _NamedStagedBytesIO | None = None

    try:
        with guard:
            guard.check_shutdown()
            stream, staged_size = _load_verified_staged_stream(claimed)

            batch = ImportBatch.objects.select_related("uploaded_by").get(pk=claimed.batch_id)
            actor = require_active_user_actor(
                batch.uploaded_by,
                allowed_roles=(User.Role.ADMIN, User.Role.FINANCE),
                message=IsAdminOrFinanceRole.message,
            )

            common_kwargs = {
                "user": actor,
                "uploaded_file": stream,
                "existing_batch": batch,
                "worker_mode": True,
                "execution_token": claimed.execution_token,
                "progress_guard": guard,
                "statement_timeout_ms": effective_stmt_timeout,
                "idle_in_transaction_timeout_ms": effective_lease * 1000,
                "staged_file_size": staged_size,
            }

            if claimed.source_type == ImportBatch.SourceType.BUSINESS:
                summary = import_business_transactions_csv(**common_kwargs)
            elif claimed.source_type == ImportBatch.SourceType.GATEWAY:
                summary = import_gateway_transactions_csv(**common_kwargs)
            elif claimed.source_type == ImportBatch.SourceType.BANK:
                summary = import_bank_settlements_csv(**common_kwargs)
            else:
                raise ValueError(f"Unsupported ImportBatch source_type: '{claimed.source_type}'.")

            return {
                "outcome": "COMPLETED",
                "job_id": claimed.job_id,
                "batch_id": claimed.batch_id,
                "summary": summary,
            }
    except Exception as exc:
        elapsed_ms = guard.last_statement_elapsed_ms()
        commit_was_in_flight = bool(guard.commit_in_flight)
        guard.close()
        if stream is not None:
            stream.close()
            stream = None

        # Discard any broken/ambiguous socket unconditionally when not inside TestCase harness;
        # otherwise clear needs_rollback cleanly before fresh-connection reconciliation / E / F.
        try:
            if not in_outer_test_atomic and not connection.in_atomic_block:
                if commit_was_in_flight or is_transient_db_connection_error(exc):
                    connection.close()
                else:
                    if connection.needs_rollback:
                        connection.rollback()
                    connection.close_if_unusable_or_obsolete()
        except Exception:
            if not in_outer_test_atomic:
                try:
                    connection.close()
                except Exception:
                    pass

        decision = handle_worker_execution_failure(
            job_id=claimed.job_id,
            execution_token=claimed.execution_token,
            exc=exc,
            statement_timeout_ms=effective_stmt_timeout,
            statement_elapsed_ms=elapsed_ms,
            commit_in_flight=commit_was_in_flight,
            previous_db_pid=claimed.db_pid,
        )
        return {
            "outcome": decision.outcome,
            "job_id": claimed.job_id,
            "batch_id": claimed.batch_id,
            "error_code": decision.error_code,
            "retry_count": decision.retry_count,
            "attempt_count": decision.attempt_count,
            "recovered_from_ambiguous_commit": decision.recovered_from_ambiguous_commit,
            "reconciled_db_pid": decision.reconciled_db_pid,
        }
    finally:
        guard.close()
        if stream is not None:
            stream.close()


def process_one_import_job(
    *,
    worker_id: str | None = None,
    lease_seconds: int | None = None,
    heartbeat_interval_seconds: int | None = None,
    keepalive_interval_seconds: int | None = None,
    statement_timeout_ms: int | None = None,
    shutdown_requested_fn: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Claim and process a single queued ImportJob if available."""
    claimed = claim_next_import_job(
        worker_id=worker_id or default_worker_id(),
        lease_seconds=lease_seconds,
    )
    if claimed is None:
        return None
    logger.info(
        "Worker claimed job_id=%s batch_id=%s source_type=%s attempt=%s/%s.",
        claimed.job_id,
        claimed.batch_id,
        claimed.source_type,
        claimed.attempt_count,
        claimed.max_attempts,
    )
    return execute_claimed_import_job(
        claimed,
        lease_seconds=lease_seconds,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        keepalive_interval_seconds=keepalive_interval_seconds,
        statement_timeout_ms=statement_timeout_ms,
        shutdown_requested_fn=shutdown_requested_fn,
    )


def drain_queued_import_jobs(
    *,
    worker_id: str | None = None,
    max_jobs: int = 100,
    lease_seconds: int | None = None,
    heartbeat_interval_seconds: int | None = None,
    keepalive_interval_seconds: int | None = None,
    statement_timeout_ms: int | None = None,
    shutdown_requested_fn: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    """Synchronously drain currently eligible QUEUED ImportJobs up to `max_jobs` (non-polling)."""
    verify_postgresql_lc_messages(connection)
    results: list[dict[str, Any]] = []
    effective_worker_id = worker_id or default_worker_id()
    for _ in range(max(0, int(max_jobs))):
        if shutdown_requested_fn is not None and shutdown_requested_fn():
            break
        outcome = process_one_import_job(
            worker_id=effective_worker_id,
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            keepalive_interval_seconds=keepalive_interval_seconds,
            statement_timeout_ms=statement_timeout_ms,
            shutdown_requested_fn=shutdown_requested_fn,
        )
        if outcome is None:
            break
        results.append(outcome)
    return results


def _install_signal_handlers(stop_event: threading.Event):
    if threading.current_thread() is not threading.main_thread():
        return {}
    previous: dict[int, Any] = {}

    def _handler(signum, _frame):
        logger.info("Import worker received signal %s; requesting graceful shutdown.", signum)
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handler)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except Exception:
            pass


def run_import_worker_loop(
    *,
    concurrency: int = 1,
    poll_interval_seconds: float = 1.0,
    lease_seconds: int | None = None,
    heartbeat_interval_seconds: int | None = None,
    keepalive_interval_seconds: int | None = None,
    statement_timeout_ms: int | None = None,
    once: bool = False,
    max_jobs: int | None = None,
    maintenance_interval_seconds: float = 30.0,
    stop_event: threading.Event | None = None,
    close_worker_connections_on_exit: bool = True,
) -> dict[str, int]:
    """
    Run the PostgreSQL CSV import background worker loop with graceful shutdown and recovery sweeps.

    Verifies PostgreSQL `lc_messages` at startup (fail-closed) and executes up to `concurrency`
    concurrent worker threads safely claiming jobs with `SKIP LOCKED`.
    """
    verify_postgresql_lc_messages(connection)

    worker_slots = max(1, int(concurrency))
    poll_seconds = max(0.05, float(poll_interval_seconds))
    sweep_seconds = max(1.0, float(maintenance_interval_seconds))
    shutdown_event = stop_event if stop_event is not None else threading.Event()
    previous_signals = _install_signal_handlers(shutdown_event)

    summary = {
        "processed": 0,
        "completed": 0,
        "retried": 0,
        "deferred": 0,
        "failed": 0,
        "fenced": 0,
    }
    stats_lock = threading.Lock()
    job_budget_remaining = int(max_jobs) if max_jobs is not None else None
    last_sweep_mono = 0.0

    def _run_maintenance_sweep(force: bool = False) -> None:
        nonlocal last_sweep_mono
        now_mono = time.monotonic()
        if not force and (now_mono - last_sweep_mono) < sweep_seconds:
            return
        last_sweep_mono = now_mono
        try:
            lease_stats = recover_expired_import_leases(limit=50)
            cleanup_stats = cleanup_staged_import_files(limit=100)
            if (
                lease_stats.get("requeued", 0)
                or lease_stats.get("failed", 0)
                or cleanup_stats.get("deleted", 0)
            ):
                logger.info(
                    "Worker maintenance sweep: leases_requeued=%s leases_failed=%s staged_deleted=%s.",
                    lease_stats.get("requeued", 0),
                    lease_stats.get("failed", 0),
                    cleanup_stats.get("deleted", 0),
                )
        except Exception:
            logger.exception("Error during worker lease-recovery / staged-file cleanup sweep.")

    def _record_outcome(outcome: dict[str, Any]) -> None:
        code = outcome.get("outcome")
        with stats_lock:
            summary["processed"] += 1
            if code == "COMPLETED":
                summary["completed"] += 1
            elif code == "RETRY_SCHEDULED":
                summary["retried"] += 1
            elif code in ("DEFERRED", "LOCK_CONTENTION"):
                summary["deferred"] += 1
            elif code == "FAILED":
                summary["failed"] += 1
            elif code == "FENCED":
                summary["fenced"] += 1
        if code == "COMPLETED":
            logger.info(
                "Worker completed job_id=%s batch_id=%s.",
                outcome.get("job_id"),
                outcome.get("batch_id"),
            )
        else:
            logger.warning(
                "Worker job_id=%s batch_id=%s finished with outcome=%s error_code=%s attempt=%s.",
                outcome.get("job_id"),
                outcome.get("batch_id"),
                code,
                outcome.get("error_code", ""),
                outcome.get("attempt_count"),
            )

    def _thread_claim_and_execute(slot: int) -> bool:
        close_old_connections()
        try:
            outcome = process_one_import_job(
                worker_id=default_worker_id(slot=slot),
                lease_seconds=lease_seconds,
                heartbeat_interval_seconds=heartbeat_interval_seconds,
                keepalive_interval_seconds=keepalive_interval_seconds,
                statement_timeout_ms=statement_timeout_ms,
                shutdown_requested_fn=shutdown_event.is_set,
            )
            if outcome is None:
                return False
            _record_outcome(outcome)
            return True
        except Exception as exc:
            if is_transient_db_connection_error(exc):
                logger.warning("Worker slot=%s transient DB connection error during poll/claim: %s", slot, exc)
                try:
                    connection.close()
                except Exception:
                    pass
                return False
            raise
        finally:
            if close_worker_connections_on_exit:
                connections.close_all()

    logger.info(
        "Import worker loop started (concurrency=%s, poll_interval=%.2fs, maintenance_interval=%.1fs, once=%s).",
        worker_slots,
        poll_seconds,
        sweep_seconds,
        once,
    )
    try:
        _run_maintenance_sweep(force=True)

        if worker_slots == 1:
            while not shutdown_event.is_set():
                if job_budget_remaining is not None and summary["processed"] >= job_budget_remaining:
                    break
                close_old_connections()
                try:
                    outcome = process_one_import_job(
                        worker_id=default_worker_id(slot=1),
                        lease_seconds=lease_seconds,
                        heartbeat_interval_seconds=heartbeat_interval_seconds,
                        keepalive_interval_seconds=keepalive_interval_seconds,
                        statement_timeout_ms=statement_timeout_ms,
                        shutdown_requested_fn=shutdown_event.is_set,
                    )
                except Exception as exc:
                    if is_transient_db_connection_error(exc):
                        logger.warning("Worker transient DB connection error during poll/claim: %s", exc)
                        try:
                            connection.close()
                        except Exception:
                            pass
                        if once:
                            break
                        shutdown_event.wait(timeout=poll_seconds)
                        continue
                    raise
                if outcome is not None:
                    _record_outcome(outcome)
                    _run_maintenance_sweep(force=False)
                    continue
                _run_maintenance_sweep(force=False)
                if once:
                    break
                shutdown_event.wait(timeout=poll_seconds)
        else:
            with ThreadPoolExecutor(max_workers=worker_slots, thread_name_prefix="import-worker") as pool:
                inflight: dict[Future[bool], int] = {}
                next_slot = 1
                drain_exhausted = False
                while not shutdown_event.is_set():
                    while len(inflight) < worker_slots and not shutdown_event.is_set() and not drain_exhausted:
                        with stats_lock:
                            started_plus_done = summary["processed"] + len(inflight)
                        if job_budget_remaining is not None and started_plus_done >= job_budget_remaining:
                            break
                        fut = pool.submit(_thread_claim_and_execute, next_slot)
                        inflight[fut] = next_slot
                        next_slot += 1

                    if not inflight:
                        with stats_lock:
                            processed_now = summary["processed"]
                        if once and drain_exhausted:
                            break
                        if job_budget_remaining is not None and processed_now >= job_budget_remaining:
                            break
                        _run_maintenance_sweep(force=False)
                        shutdown_event.wait(timeout=poll_seconds)
                        continue

                    done, _ = wait(inflight.keys(), timeout=poll_seconds, return_when=FIRST_COMPLETED)
                    did_work = False
                    saw_empty = False
                    for fut in done:
                        inflight.pop(fut, None)
                        if fut.result():
                            did_work = True
                        else:
                            saw_empty = True

                    _run_maintenance_sweep(force=False)
                    if once:
                        if did_work:
                            # At least one worker processed a job; keep draining until all finish cleanly.
                            drain_exhausted = False
                        elif saw_empty:
                            drain_exhausted = True

                    with stats_lock:
                        processed_now = summary["processed"]
                    if once and drain_exhausted and not inflight:
                        break
                    if job_budget_remaining is not None and processed_now >= job_budget_remaining and not inflight:
                        break

                for remaining_fut in list(inflight.keys()):
                    remaining_fut.result()
    finally:
        _restore_signal_handlers(previous_signals)

    logger.info(
        "Import worker loop exited cleanly: processed=%s completed=%s retried=%s deferred=%s failed=%s fenced=%s.",
        summary["processed"],
        summary["completed"],
        summary["retried"],
        summary["deferred"],
        summary["failed"],
        summary["fenced"],
    )
    return summary
