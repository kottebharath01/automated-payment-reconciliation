"""PostgreSQL error inspection, fail-closed 57014 classification, and worker abort exceptions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import DataError, IntegrityError, InterfaceError, OperationalError, ProgrammingError, connection
from django.db.utils import DatabaseError
from psycopg import InterfaceError as PsycopgInterfaceError
from psycopg import OperationalError as PsycopgOperationalError
from rest_framework.exceptions import PermissionDenied as DrfPermissionDenied

from apps.imports.validators import CsvValidationError

STATEMENT_TIMEOUT_PRIMARY_MESSAGE = "canceling statement due to statement timeout"
USER_CANCEL_PRIMARY_MESSAGE = "canceling statement due to user request"

MAX_FAILURE_REASON_LENGTH = 500
MAX_ERROR_CODE_LENGTH = 64

TRANSIENT_CONNECTION_SQLSTATES = frozenset(
    {
        "57P01",  # admin_shutdown
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now
    }
)

_BROKEN_CONNECTION_SUBSTRINGS = (
    "connection already closed",
    "connection is closed",
    "consuming input failed",
    "could not receive data from server",
    "server closed the connection unexpectedly",
    "terminating connection due to",
    "ssl syscall error",
)


class UnsupportedPostgresLocaleError(RuntimeError):
    """Raised on worker startup when PostgreSQL lc_messages is localized/non-English."""


class WorkerExecutionAborted(Exception):
    """Base internal worker exception triggering outer transaction C rollback."""


class StaleExecutionTokenError(WorkerExecutionAborted):
    """Raised when worker execution_token fencing detects ownership loss."""


class HeartbeatRenewalFailedError(WorkerExecutionAborted):
    """Raised when heartbeat/lease renewal cannot guarantee lease safety."""


class WorkerShutdownRequestedError(WorkerExecutionAborted):
    """Raised when SIGINT/SIGTERM asks the worker to abort and yield C cleanly."""


class ImportBatchCancelledError(WorkerExecutionAborted):
    """Raised when an active import job/batch is cancelled or marked failed externally."""


class StagedFileMissingError(WorkerExecutionAborted):
    """Raised when an expected ImportStagedFile row is absent before execution."""


class StagedFileChecksumMismatchError(WorkerExecutionAborted):
    """Raised when staged BYTEA payload SHA-256 fails verification against file_hash."""


class ZeroSuccessfulRowsImportError(WorkerExecutionAborted):
    """Raised when CSV row processing finishes with zero valid records."""

    def __init__(self, message: str, *, summary: dict[str, Any]) -> None:
        super().__init__(message)
        self.summary = dict(summary)


@dataclass(frozen=True, slots=True)
class ErrorClassification:
    """Structured failure classification used by retry and permanent-failure orchestrators."""

    is_retryable: bool
    is_deferral: bool
    is_fencing_abort: bool
    error_code: str
    sanitized_reason: str
    sqlstate: str | None = None
    requires_outcome_reconciliation: bool = False


def _truncate_text(text: str, *, max_length: int) -> str:
    cleaned = " ".join(str(text).strip().split())
    if len(cleaned) <= max_length:
        return cleaned
    return f"{cleaned[: max_length - 3]}..."


def is_english_postgresql_locale(lc_messages: str) -> bool:
    """Return True only for POSIX/C or English lc_messages locales."""
    normalized = (lc_messages or "").strip().lower()
    if not normalized:
        return False
    if normalized in {"c", "c.utf-8", "c.utf8", "posix"}:
        return True
    if normalized.startswith(("en_", "en-", "english")):
        return True
    return False


def verify_postgresql_lc_messages(db_conn=None) -> str:
    """
    Confirm PostgreSQL lc_messages emits standard English diagnostic primary messages.

    Raises UnsupportedPostgresLocaleError (fail-closed) for localized locales so
    SQLSTATE 57014 statement_timeout verification is never bypassed or misclassified.
    """
    target_conn = db_conn if db_conn is not None else connection
    if target_conn.vendor != "postgresql":
        return "non-postgresql"

    with target_conn.cursor() as cursor:
        cursor.execute("SHOW lc_messages")
        row = cursor.fetchone()

    lc_value = str(row[0]).strip() if row and row[0] is not None else ""
    if not is_english_postgresql_locale(lc_value):
        raise UnsupportedPostgresLocaleError(
            f"Unsupported PostgreSQL lc_messages='{lc_value}' for import worker; "
            "expected 'C', 'POSIX', 'en_US.*', or 'English*' so SQLSTATE 57014 diagnostics remain unambiguous."
        )
    return lc_value


def iter_exception_chain(exc: BaseException, *, max_depth: int = 8):
    """Yield exc and its __cause__/__context__ chain safely without cycles."""
    seen: set[int] = set()
    queue: list[BaseException] = [exc]
    depth = 0
    while queue and depth < max_depth:
        current = queue.pop(0)
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        yield current
        depth += 1
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if cause is not None and id(cause) not in seen:
            queue.append(cause)
        if context is not None and id(context) not in seen:
            queue.append(context)


def extract_pg_diagnostics(exc: BaseException) -> tuple[str | None, str | None, BaseException | None]:
    """Extract (sqlstate, diag.message_primary, pg_exc) from an exception chain."""
    for item in iter_exception_chain(exc):
        sqlstate = getattr(item, "sqlstate", None) or getattr(item, "pgcode", None)
        diag = getattr(item, "diag", None)
        primary = getattr(diag, "message_primary", None) if diag is not None else None
        if sqlstate or primary:
            normalized_state = str(sqlstate).strip() if sqlstate else None
            normalized_primary = str(primary).strip() if primary else None
            return normalized_state, normalized_primary, item
    return None, None, None


def is_lock_not_available_error(exc: BaseException) -> bool:
    """Return True only when the exception chain specifically reflects SQLSTATE 55P03."""
    sqlstate, _primary, _pg_exc = extract_pg_diagnostics(exc)
    return sqlstate == "55P03"


def _has_broken_connection_symptom(exc: BaseException) -> bool:
    for item in iter_exception_chain(exc):
        if isinstance(item, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, EOFError, TimeoutError)):
            return True
        if isinstance(
            item,
            (InterfaceError, OperationalError, PsycopgInterfaceError, PsycopgOperationalError),
        ):
            msg = str(item).lower()
            if any(token in msg for token in _BROKEN_CONNECTION_SUBSTRINGS):
                return True
    return False


def is_transient_db_connection_error(exc: BaseException) -> bool:
    """Return True when exc represents a PostgreSQL 08*/57P01-03 or broken-socket connection failure."""
    sqlstate, _primary, _pg = extract_pg_diagnostics(exc)
    if sqlstate and (sqlstate.startswith("08") or sqlstate in TRANSIENT_CONNECTION_SQLSTATES):
        return True
    return _has_broken_connection_symptom(exc)


def classify_import_exception(
    exc: BaseException,
    *,
    statement_timeout_ms: int | None = None,
    statement_elapsed_ms: float | int | None = None,
    commit_in_flight: bool = False,
) -> ErrorClassification:
    """
    Classify an exception raised during asynchronous CSV import processing.

    Rules follow fail-closed semantics:
    - 40P01 DeadlockDetected -> retryable
    - 40001 SerializationFailure -> retryable
    - 55P03 LockNotAvailable -> retryable deferral (never marks valid job FAILED)
    - 57014 QueryCanceled -> retryable ONLY when diag.message_primary equals exact
      'canceling statement due to statement timeout', statement_timeout_ms > 0, and
      statement_elapsed_ms >= 0.90 * statement_timeout_ms
    - 08007 transaction_resolution_unknown, 08*, 57P01-57P03, broken sockets, or any
      error while commit_in_flight=True -> MUST run fresh-connection state reconciliation
      before deciding COMPLETED vs FENCED vs RETRY_SCHEDULED (never blindly retry)
    - Validation / integrity / permission / user-cancel / unclassified errors -> fail-closed FAILED
    """
    if isinstance(exc, (StaleExecutionTokenError, ImportBatchCancelledError)):
        code = "CANCELLED" if isinstance(exc, ImportBatchCancelledError) else "EXECUTION_FENCED"
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=True,
            error_code=code,
            sanitized_reason=_truncate_text(
                str(exc) or "Worker execution was fenced by an external state change.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    if isinstance(exc, WorkerShutdownRequestedError):
        return ErrorClassification(
            is_retryable=True,
            is_deferral=True,
            is_fencing_abort=False,
            error_code="WORKER_SHUTDOWN",
            sanitized_reason="Worker shutdown requested; import job re-queued without consuming retry budget.",
        )

    if isinstance(exc, HeartbeatRenewalFailedError):
        return ErrorClassification(
            is_retryable=True,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="HEARTBEAT_LOST",
            sanitized_reason=_truncate_text(
                str(exc) or "Worker heartbeat renewal failed before lease completion.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    if isinstance(exc, StagedFileMissingError):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="MISSING_STAGED_FILE",
            sanitized_reason=_truncate_text(
                str(exc) or "Staged CSV payload could not be located for execution.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    if isinstance(exc, StagedFileChecksumMismatchError):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="STAGED_FILE_CHECKSUM_MISMATCH",
            sanitized_reason=_truncate_text(
                str(exc) or "Staged CSV payload SHA-256 verification failed.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    if isinstance(exc, ZeroSuccessfulRowsImportError):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="ZERO_SUCCESSFUL_ROWS",
            sanitized_reason=_truncate_text(
                str(exc) or "Zero CSV data rows succeeded validation.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    if isinstance(exc, CsvValidationError):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="CSV_VALIDATION_ERROR",
            sanitized_reason=_truncate_text(
                str(exc) or "CSV payload failed structural validation.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    if isinstance(exc, (DjangoPermissionDenied, DrfPermissionDenied)):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="ACTOR_PERMISSION_DENIED",
            sanitized_reason=_truncate_text(
                str(exc) or "Uploading user is no longer permitted to execute this import.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
        )

    sqlstate, primary_msg, _pg_exc = extract_pg_diagnostics(exc)
    if sqlstate == "40P01":
        return ErrorClassification(
            is_retryable=True,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="PG_DEADLOCK",
            sanitized_reason="PostgreSQL deadlock detected during import transaction; eligible for retry.",
            sqlstate=sqlstate,
        )

    if sqlstate == "40001":
        return ErrorClassification(
            is_retryable=True,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="PG_SERIALIZATION_FAILURE",
            sanitized_reason="PostgreSQL serialization failure during import transaction; eligible for retry.",
            sqlstate=sqlstate,
        )

    if sqlstate == "55P03":
        return ErrorClassification(
            is_retryable=True,
            is_deferral=True,
            is_fencing_abort=False,
            error_code="DEFERRED_LOCK_CONTENTION",
            sanitized_reason="Concurrent lock contention encountered (55P03); import job deferred without consuming retries.",
            sqlstate=sqlstate,
        )

    if sqlstate == "08007":
        return ErrorClassification(
            is_retryable=True,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="PG_TRANSACTION_RESOLUTION_UNKNOWN",
            sanitized_reason=(
                "PostgreSQL SQLSTATE 08007 (transaction_resolution_unknown); "
                "outcome reconciliation required on fresh DB connection before any retry."
            ),
            sqlstate=sqlstate,
            requires_outcome_reconciliation=True,
        )

    if sqlstate and (sqlstate.startswith("08") or sqlstate in TRANSIENT_CONNECTION_SQLSTATES):
        code = "AMBIGUOUS_COMMIT_CONNECTION_LOST" if commit_in_flight else "PG_TRANSIENT_CONNECTION"
        return ErrorClassification(
            is_retryable=True,
            is_deferral=False,
            is_fencing_abort=False,
            error_code=code,
            sanitized_reason=(
                f"PostgreSQL connection/availability error ({sqlstate}); "
                "inspecting persisted state on fresh DB connection before retry decision."
            ),
            sqlstate=sqlstate,
            requires_outcome_reconciliation=True,
        )

    if sqlstate == "57014":
        normalized_primary = (primary_msg or "").strip().lower()
        if normalized_primary == USER_CANCEL_PRIMARY_MESSAGE:
            return ErrorClassification(
                is_retryable=False,
                is_deferral=False,
                is_fencing_abort=False,
                error_code="PG_USER_CANCELLED",
                sanitized_reason="PostgreSQL query canceled by administrative/user request (57014); marked permanently failed.",
                sqlstate=sqlstate,
            )

        timeout_valid = (
            normalized_primary == STATEMENT_TIMEOUT_PRIMARY_MESSAGE
            and statement_timeout_ms is not None
            and statement_timeout_ms > 0
            and statement_elapsed_ms is not None
            and float(statement_elapsed_ms) >= 0.90 * float(statement_timeout_ms)
        )
        if timeout_valid:
            return ErrorClassification(
                is_retryable=True,
                is_deferral=False,
                is_fencing_abort=False,
                error_code="PG_STATEMENT_TIMEOUT",
                sanitized_reason=(
                    f"Confirmed PostgreSQL statement_timeout after {int(round(float(statement_elapsed_ms)))}ms "
                    f"(limit {statement_timeout_ms}ms); eligible for retry."
                ),
                sqlstate=sqlstate,
            )

        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="PG_QUERY_CANCELLED_UNCLASSIFIED",
            sanitized_reason=(
                "PostgreSQL query canceled (57014) without confirmed statement_timeout signature; "
                "failing closed without retry."
            ),
            sqlstate=sqlstate,
        )

    if _has_broken_connection_symptom(exc):
        code = "AMBIGUOUS_COMMIT_CONNECTION_LOST" if commit_in_flight else "DB_CONNECTION_LOST"
        return ErrorClassification(
            is_retryable=True,
            is_deferral=False,
            is_fencing_abort=False,
            error_code=code,
            sanitized_reason=(
                "Database connection interrupted during import execution; "
                "inspecting persisted state on fresh DB connection before retry decision."
            ),
            sqlstate=sqlstate,
            requires_outcome_reconciliation=True,
        )

    if commit_in_flight:
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="AMBIGUOUS_COMMIT_ERROR",
            sanitized_reason=_truncate_text(
                f"Commit-phase error ({type(exc).__name__}); persisted state reconciliation required.",
                max_length=MAX_FAILURE_REASON_LENGTH,
            ),
            sqlstate=sqlstate,
            requires_outcome_reconciliation=True,
        )

    if isinstance(exc, IntegrityError):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="DB_INTEGRITY_ERROR",
            sanitized_reason="Database integrity constraint violation during import.",
            sqlstate=sqlstate,
        )

    if isinstance(exc, (DataError, ProgrammingError, DatabaseError)):
        return ErrorClassification(
            is_retryable=False,
            is_deferral=False,
            is_fencing_abort=False,
            error_code="DB_SCHEMA_OR_DATA_ERROR",
            sanitized_reason=f"Non-retryable database error ({sqlstate or type(exc).__name__}).",
            sqlstate=sqlstate,
        )

    return ErrorClassification(
        is_retryable=False,
        is_deferral=False,
        is_fencing_abort=False,
        error_code="UNEXPECTED_IMPORT_ERROR",
        sanitized_reason=_truncate_text(
            f"Import failed with {type(exc).__name__}: {exc}",
            max_length=MAX_FAILURE_REASON_LENGTH,
        ),
        sqlstate=sqlstate,
    )
