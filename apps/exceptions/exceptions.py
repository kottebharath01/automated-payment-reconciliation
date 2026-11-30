"""Custom API exceptions for exception management query and workflow services."""

from rest_framework import status
from rest_framework.exceptions import APIException


class ExceptionWorkflowConflictError(APIException):
    """Raised when an exception workflow action conflicts with current state or locks (HTTP 409)."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "Exception workflow action conflicts with the current record state."
    default_code = "exception_workflow_conflict"
