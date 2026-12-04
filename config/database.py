"""Database configuration builder supporting explicit local PostgreSQL and direct/session-affine URLs."""

import os
from urllib.parse import parse_qsl, unquote, urlsplit


def get_database_config(database_url: str) -> dict:
    """
    Convert a direct/session-affine PostgreSQL URL into Django database settings.

    Rejects Neon `-pooler.` hostnames because reconciliation requires session-level
    PostgreSQL advisory locks across transactions.
    """
    if not database_url or not isinstance(database_url, str):
        raise ValueError("PostgreSQL connection URL must be a non-empty string.")

    parsed_url = urlsplit(database_url.strip())

    if parsed_url.scheme not in ("postgres", "postgresql"):
        raise ValueError("Only PostgreSQL connection URLs are supported.")

    if not all([
        parsed_url.hostname,
        parsed_url.username,
        parsed_url.password,
        parsed_url.path.strip("/"),
    ]):
        raise ValueError("Incomplete PostgreSQL connection URL.")

    hostname = parsed_url.hostname.strip()
    if "-pooler." in hostname.lower():
        raise ValueError(
            "Neon pooled endpoints ('-pooler.') are incompatible with session-level "
            "PostgreSQL advisory locks; a direct/session-affine PostgreSQL connection is required."
        )

    query_options = dict(parse_qsl(parsed_url.query))
    sslmode = query_options.get("sslmode", "require")

    if sslmode not in ("require", "verify-ca", "verify-full"):
        raise ValueError("Insecure SSL configuration is not allowed.")

    query_options["sslmode"] = sslmode

    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parsed_url.path.lstrip("/")),
        "USER": unquote(parsed_url.username),
        "PASSWORD": unquote(parsed_url.password),
        "HOST": hostname,
        "PORT": parsed_url.port or 5432,
        "OPTIONS": query_options,
        "ATOMIC_REQUESTS": False,
        "CONN_MAX_AGE": 0,
        "DISABLE_SERVER_SIDE_CURSORS": True,
    }


def _parse_strict_bool_env(var_name: str, default: bool = False) -> bool:
    """
    Parse a boolean environment variable strictly ('true' or 'false', case-insensitive).

    Unset, empty, or whitespace-only values return `default`. Any other non-empty
    value raises `ValueError` instead of silently evaluating as False.
    """
    raw_value = os.getenv(var_name)
    if raw_value is None:
        return default

    normalized = raw_value.strip().lower()
    if not normalized:
        return default
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise ValueError(f"{var_name} must be 'True' or 'False', got '{raw_value}'.")


def _get_local_database_config() -> dict:
    """Build local PostgreSQL database settings from DB_* environment variables."""
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME", "payment_reconciliation_db"),
        "USER": os.getenv("DB_USER", "payment_reconciliation_user"),
        "PASSWORD": os.getenv("DB_PASSWORD", ""),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "CONN_MAX_AGE": 60,
    }


def build_database_config() -> dict:
    """
    Select explicit local PostgreSQL or validated direct/session-affine PostgreSQL URL config.

    Precedence:
    1. `USE_LOCAL_DATABASE=True` -> always uses local `DB_*` settings (ignores URL variables).
    2. `USE_DIRECT_DATABASE_URL=True` -> requires non-empty direct `DIRECT_DATABASE_URL`.
    3. Otherwise -> requires non-empty direct/session-affine `DATABASE_URL` (no silent fallback).
    """
    use_local_db = _parse_strict_bool_env("USE_LOCAL_DATABASE", default=False)
    if use_local_db:
        return _get_local_database_config()

    use_direct_url = _parse_strict_bool_env("USE_DIRECT_DATABASE_URL", default=False)
    if use_direct_url:
        database_url = (os.getenv("DIRECT_DATABASE_URL") or "").strip()
        if not database_url:
            raise ValueError(
                "DIRECT_DATABASE_URL is required when USE_LOCAL_DATABASE is False "
                "and USE_DIRECT_DATABASE_URL is True."
            )
        return get_database_config(database_url)

    database_url = (os.getenv("DATABASE_URL") or "").strip()
    if not database_url:
        raise ValueError(
            "DATABASE_URL is required when USE_LOCAL_DATABASE is False "
            "and USE_DIRECT_DATABASE_URL is False. Set USE_LOCAL_DATABASE=True to use local PostgreSQL."
        )
    return get_database_config(database_url)
