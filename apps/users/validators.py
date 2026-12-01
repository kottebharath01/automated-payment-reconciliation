"""Shared request-level API validation helpers for lower-layer domain apps."""

from rest_framework.exceptions import ValidationError
from rest_framework.request import Request


def validate_allowed_query_params(
    request: Request,
    *,
    allowed: frozenset[str],
) -> None:
    """Reject unexpected query parameters cleanly with HTTP 400 Bad Request."""
    unexpected = sorted(set(request.query_params.keys()) - allowed)
    if unexpected:
        raise ValidationError(
            {"detail": f"Unsupported query parameter(s): {', '.join(unexpected)}."}
        )
