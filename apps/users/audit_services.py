"""Reusable audit logging service decoupled from authentication and views."""

from typing import Any

from apps.users.models import AuditLog

SENSITIVE_METADATA_KEYS = {
    "password",
    "new_password",
    "old_password",
    "token",
    "auth_token",
    "secret",
    "secret_key",
    "authorization",
    "api_key",
}


def _sanitize_value(value: Any) -> Any:
    """Recursively redact sensitive keys from metadata dictionaries and lists."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).strip().lower() in SENSITIVE_METADATA_KEYS:
                cleaned[key] = "[REDACTED]"
            else:
                cleaned[key] = _sanitize_value(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def record_audit_log(
    *,
    user,
    action: str,
    entity_type: str,
    entity_id: str | int | None = "",
    description: str = "",
    metadata: dict[str, Any] | None = None,
) -> AuditLog:
    """
    Create and save an immutable AuditLog entry.

    Sensitive keys inside `metadata` are automatically redacted.
    """
    normalized_entity_id = "" if entity_id is None else str(entity_id)
    safe_metadata = _sanitize_value(metadata) if metadata else {}
    return AuditLog.objects.create(
        user=user,
        action=action,
        entity_type=entity_type,
        entity_id=normalized_entity_id,
        description=description,
        metadata=safe_metadata,
    )
