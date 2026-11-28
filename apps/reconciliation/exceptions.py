"""Domain exceptions for reconciliation preconditions, locking, matching, and execution."""

from rest_framework import status
from rest_framework.exceptions import APIException


class ReconciliationError(Exception):
    """Base exception for all reconciliation engine failures."""


class ReconciliationTransactionStateError(ReconciliationError):
    """Raised when DB connection/transaction state violates reconciliation entry preconditions."""


class ReconciliationIsolationError(ReconciliationError):
    """Raised when PostgreSQL REPEATABLE READ isolation cannot be established."""


class AggregatePrecisionExceededError(ReconciliationError):
    """Raised when an aggregated amount or difference exceeds NUMERIC(18, 2) bounds."""


class ReconciliationLockTimeoutError(APIException, ReconciliationError):
    """HTTP 409 raised when the fail-fast reconciliation advisory-lock wait expires."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "Another reconciliation run is currently executing; could not acquire trigger lock within timeout."
    )
    default_code = "reconciliation_lock_timeout"


class EmptyReconciliationScopeError(APIException, ReconciliationError):
    """HTTP 400 raised when zero eligible transactions or bank settlements exist."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "No eligible transactions or bank settlements are available for reconciliation."
    default_code = "empty_reconciliation_scope"


class DuplicateReconciliationScopeError(APIException, ReconciliationError):
    """HTTP 409 raised when the exact scope already has a COMPLETED run and confirm_rerun is False."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "An identical reconciliation scope has already completed. Pass confirm_rerun=true to re-run."
    )
    default_code = "duplicate_reconciliation_scope"


class ActiveReconciliationRunError(APIException, ReconciliationError):
    """HTTP 409 raised when a RUNNING reconciliation run already exists."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "Another reconciliation run is currently RUNNING."
    default_code = "active_reconciliation_run"


class StaleRunAbortedError(APIException, ReconciliationError):
    """HTTP 409 raised when a RUNNING run changed status before Tier 2 acquired its row lock."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "Reconciliation run is no longer RUNNING and was aborted."
    default_code = "stale_run_aborted"
