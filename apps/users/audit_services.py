"""Reusable audit logging service decoupled from authentication and views."""

from collections.abc import Iterable, Mapping
from typing import Any

from apps.users.models import AuditLog, User

DEFAULT_AUDIT_LOG_BULK_SIZE = 1000
MAX_AUDIT_ACTION_LENGTH = 100
MAX_AUDIT_ENTITY_TYPE_LENGTH = 50
MAX_AUDIT_ENTITY_ID_LENGTH = 64

_REQUIRED_BULK_ENTRY_KEYS = frozenset({"user", "action", "entity_type"})
_ALLOWED_BULK_ENTRY_KEYS = frozenset(
    {"user", "action", "entity_type", "entity_id", "description", "metadata"}
)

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


def _prepare_audit_fields(
    *,
    entity_id: str | int | None = "",
    metadata: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Normalize entity_id and redact sensitive keys in metadata."""
    normalized_entity_id = "" if entity_id is None else str(entity_id)
    safe_metadata = _sanitize_value(metadata) if metadata else {}
    return normalized_entity_id, safe_metadata


def _validate_and_build_bulk_entry(entry: Any, *, index: int) -> AuditLog:
    """Validate one bulk audit entry mapping and return an unsaved sanitized AuditLog."""
    if not isinstance(entry, Mapping):
        raise ValueError(f"Audit log entry at index {index} must be a mapping.")

    non_string_keys = [key for key in entry.keys() if not isinstance(key, str)]
    if non_string_keys:
        invalid_display = ", ".join(sorted(repr(key) for key in non_string_keys))
        raise ValueError(
            f"Audit log entry at index {index} has invalid non-string field key(s): "
            f"{invalid_display}."
        )

    unexpected_keys = sorted(set(entry.keys()) - _ALLOWED_BULK_ENTRY_KEYS)
    if unexpected_keys:
        raise ValueError(
            f"Audit log entry at index {index} has unexpected field(s): "
            f"{', '.join(unexpected_keys)}."
        )

    missing_keys = sorted(_REQUIRED_BULK_ENTRY_KEYS - set(entry.keys()))
    if missing_keys:
        raise ValueError(
            f"Audit log entry at index {index} is missing required field(s): "
            f"{', '.join(missing_keys)}."
        )

    user = entry["user"]
    if user is not None and (
        not isinstance(user, User) or user.pk is None or user._state.adding
    ):
        raise ValueError(
            f"Audit log entry at index {index} user must be None or a persisted User."
        )

    action = entry["action"]
    if not isinstance(action, str) or not action.strip():
        raise ValueError(
            f"Audit log entry at index {index} action must be a non-empty string."
        )
    if len(action) > MAX_AUDIT_ACTION_LENGTH:
        raise ValueError(
            f"Audit log entry at index {index} action exceeds {MAX_AUDIT_ACTION_LENGTH} characters."
        )

    entity_type = entry["entity_type"]
    if not isinstance(entity_type, str) or not entity_type.strip():
        raise ValueError(
            f"Audit log entry at index {index} entity_type must be a non-empty string."
        )
    if len(entity_type) > MAX_AUDIT_ENTITY_TYPE_LENGTH:
        raise ValueError(
            f"Audit log entry at index {index} entity_type exceeds "
            f"{MAX_AUDIT_ENTITY_TYPE_LENGTH} characters."
        )

    entity_id = entry.get("entity_id", "")
    if isinstance(entity_id, bool) or (
        entity_id is not None and not isinstance(entity_id, (str, int))
    ):
        raise ValueError(
            f"Audit log entry at index {index} entity_id must be a string, integer, or None."
        )

    description = entry.get("description", "")
    if not isinstance(description, str):
        raise ValueError(
            f"Audit log entry at index {index} description must be a string."
        )

    metadata = entry.get("metadata", None)
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError(
            f"Audit log entry at index {index} metadata must be a dictionary or None."
        )

    normalized_entity_id, safe_metadata = _prepare_audit_fields(
        entity_id=entity_id,
        metadata=metadata,
    )
    if len(normalized_entity_id) > MAX_AUDIT_ENTITY_ID_LENGTH:
        raise ValueError(
            f"Audit log entry at index {index} entity_id exceeds "
            f"{MAX_AUDIT_ENTITY_ID_LENGTH} characters."
        )

    return AuditLog(
        user=user,
        action=action,
        entity_type=entity_type,
        entity_id=normalized_entity_id,
        description=description,
        metadata=safe_metadata,
    )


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
    normalized_entity_id, safe_metadata = _prepare_audit_fields(
        entity_id=entity_id,
        metadata=metadata,
    )
    return AuditLog.objects.create(
        user=user,
        action=action,
        entity_type=entity_type,
        entity_id=normalized_entity_id,
        description=description,
        metadata=safe_metadata,
    )


def record_audit_logs_bulk(
    entries: Iterable[Mapping[str, Any]],
    batch_size: int = DEFAULT_AUDIT_LOG_BULK_SIZE,
) -> list[AuditLog]:
    """
    Bulk-insert validated and metadata-sanitized AuditLog entries.

    Callers own transaction boundaries; this helper does not commit independently
    and propagates any database failures cleanly.
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise ValueError("batch_size must be a positive integer.")

    if entries is None or isinstance(entries, (str, bytes, Mapping)):
        raise ValueError("entries must be an iterable of audit log entry mappings.")

    audit_logs = [
        _validate_and_build_bulk_entry(entry, index=index)
        for index, entry in enumerate(entries)
    ]
    if not audit_logs:
        return []

    return AuditLog.objects.bulk_create(audit_logs, batch_size=batch_size)
