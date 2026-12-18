"""
Django settings for the Automated Payment Reconciliation System (V1).

All sensitive values (secret key, database credentials, debug flag) are read
from environment variables via `.env`.
"""

import os
from pathlib import Path
from urllib.parse import urlsplit

from django.core.management.utils import get_random_secret_key
from dotenv import load_dotenv

from config.database import build_database_config

# Build paths inside the project like this: BASE_DIR / "subdir".
BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from .env if present (never commit .env to Git).
load_dotenv(BASE_DIR / ".env", interpolate=False)


def _get_bool_env(var_name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable safely."""
    raw_value = os.getenv(var_name)
    if raw_value is None:
        return default
    return raw_value.strip().lower() in ("true", "1", "yes", "on")


def _get_int_env(var_name: str, default: int, *, min_value: int = 0) -> int:
    """Parse and validate a bounded integer environment variable."""
    raw_value = os.getenv(var_name)
    if raw_value is None or not raw_value.strip():
        return default
    try:
        parsed = int(raw_value.strip())
    except ValueError as exc:
        raise ValueError(f"{var_name} must be an integer, got '{raw_value}'.") from exc
    if parsed < min_value:
        raise ValueError(f"{var_name} must be >= {min_value}, got {parsed}.")
    return parsed


def _get_throttle_rate_env(var_name: str, default: str) -> str:
    """Read a DRF throttle rate string from env, falling back when unset or blank."""
    raw_value = os.getenv(var_name)
    if raw_value is None or not raw_value.strip():
        return default
    return raw_value.strip()


def _get_proxy_ssl_header(
    var_name: str = "DJANGO_SECURE_PROXY_SSL_HEADER",
) -> tuple[str, str] | None:
    """
    Parse optional SECURE_PROXY_SSL_HEADER ('HTTP_X_FORWARDED_PROTO,https').

    Enable ONLY behind a trusted reverse proxy that strips and overwrites client headers.
    """
    raw_value = os.getenv(var_name)
    if raw_value is None or not raw_value.strip():
        return None
    parts = [part.strip() for part in raw_value.split(",")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(
            f"{var_name} must use 'HEADER_NAME,https' format (e.g. 'HTTP_X_FORWARDED_PROTO,https')."
        )
    header_name, header_value = parts
    if not header_name.startswith("HTTP_") or header_value.lower() != "https":
        raise ValueError(
            f"{var_name} must specify an 'HTTP_*' WSGI header and 'https' protocol value."
        )
    return (header_name, header_value.lower())


DEBUG = _get_bool_env("DJANGO_DEBUG", default=False)

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "").strip()
if not SECRET_KEY:
    if DEBUG or os.getenv("DJANGO_ALLOW_EPHEMERAL_SECRET", "").lower() == "true":
        # Ephemeral dev-only key when .env is not yet populated; never used in prod.
        SECRET_KEY = get_random_secret_key()
    else:
        raise ValueError(
            "DJANGO_SECRET_KEY environment variable is required when DJANGO_DEBUG is False."
        )

def _get_allowed_hosts() -> list[str]:
    """Parse comma-separated DJANGO_ALLOWED_HOSTS and optional RENDER_EXTERNAL_HOSTNAME safely."""
    raw_hosts = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
    hosts: list[str] = []
    for raw_host in raw_hosts.split(","):
        host = raw_host.strip()
        if not host:
            continue
        if host == "*":
            raise ValueError("Wildcard '*' is not allowed in DJANGO_ALLOWED_HOSTS.")
        if host not in hosts:
            hosts.append(host)

    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host:
        if render_host == "*":
            raise ValueError("Wildcard '*' is not allowed in RENDER_EXTERNAL_HOSTNAME.")
        if render_host not in hosts:
            hosts.append(render_host)

    return hosts


def _get_csrf_trusted_origins(
    var_name: str = "DJANGO_CSRF_TRUSTED_ORIGINS",
) -> list[str]:
    """Parse and validate comma-separated HTTPS origins for CSRF_TRUSTED_ORIGINS."""
    raw_value = os.getenv(var_name, "")
    origins: list[str] = []
    for raw_origin in raw_value.split(","):
        origin = raw_origin.strip()
        if not origin:
            continue
        if "*" in origin:
            raise ValueError(f"{var_name} must not contain wildcard origins: '{origin}'.")
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                f"{var_name} entries must use explicit 'https://<host>' origins without paths or queries, "
                f"got '{origin}'."
            )
        normalized = f"https://{parsed.netloc}"
        if normalized not in origins:
            origins.append(normalized)
    return origins


ALLOWED_HOSTS = _get_allowed_hosts()
CSRF_TRUSTED_ORIGINS = _get_csrf_trusted_origins()

# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party apps
    "rest_framework",
    "rest_framework.authtoken",
    # Project apps (Modular Monolith)
    "apps.users.apps.UsersConfig",
    "apps.imports.apps.ImportsConfig",
    "apps.payments.apps.PaymentsConfig",
    "apps.reconciliation.apps.ReconciliationConfig",
    "apps.exceptions.apps.ExceptionsConfig",
    "apps.reports.apps.ReportsConfig",
]

# Custom User Model: Activated in Phase 2 BEFORE the first database migration.
AUTH_USER_MODEL = "users.User"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# PostgreSQL 18 database configuration from environment variables
DATABASES = {
    "default": build_database_config()
}

# Cache backend for V1 DRF throttling.
# LocMemCache is shared across threads within a single worker process and provides
# best-effort rate limiting under concurrent requests (DRF uses non-atomic cache reads/writes).
# Production V1 must run as a single multi-threaded worker process when using LocMemCache;
# multi-worker or multi-node deployments require switching to a shared cache backend.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "payment-reconciliation-throttle-cache",
        "OPTIONS": {
            "MAX_ENTRIES": 10000,
        },
    }
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Internationalization & Timezone
LANGUAGE_CODE = "en-us"
TIME_ZONE = os.getenv("TIME_ZONE", "Asia/Kolkata")
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Default primary key field type (PostgreSQL BIGINT)
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework configuration
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PARSER_CLASSES": [
        "apps.payments.parsers.BoundedJSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.ScopedRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": _get_throttle_rate_env("DRF_THROTTLE_RATE_ANON", "60/minute"),
        "user": _get_throttle_rate_env("DRF_THROTTLE_RATE_USER", "600/minute"),
        "login": _get_throttle_rate_env("DRF_THROTTLE_RATE_LOGIN", "10/minute"),
    },
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
}

drf_num_proxies = os.getenv("DJANGO_DRF_NUM_PROXIES", "").strip()
if drf_num_proxies:
    REST_FRAMEWORK["NUM_PROXIES"] = _get_int_env(
        "DJANGO_DRF_NUM_PROXIES",
        default=0,
        min_value=0,
    )

if not DEBUG:
    REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"] = [
        "rest_framework.renderers.JSONRenderer",
    ]

# Domain constants for V1
ALLOWED_CURRENCIES = ("INR", "USD")
MAX_JSON_BODY_SIZE_BYTES = 1 * 1024 * 1024  # 1 MB
MAX_CSV_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_IMPORT_ERROR_DETAILS = 20

# Asynchronous CSV import queue & worker configuration (PERF-05B)
IMPORT_GLOBAL_ACTIVE_LIMIT = _get_int_env("IMPORT_GLOBAL_ACTIVE_LIMIT", default=25, min_value=1)
IMPORT_USER_ACTIVE_LIMIT = _get_int_env("IMPORT_USER_ACTIVE_LIMIT", default=5, min_value=1)
IMPORT_MAX_STAGED_STORAGE_BYTES = _get_int_env(
    "IMPORT_MAX_STAGED_STORAGE_BYTES",
    default=250 * 1024 * 1024,  # 250 MiB
    min_value=1024,
)
IMPORT_JOB_MAX_ATTEMPTS = _get_int_env("IMPORT_JOB_MAX_ATTEMPTS", default=3, min_value=1)
IMPORT_JOB_LEASE_SECONDS = _get_int_env("IMPORT_JOB_LEASE_SECONDS", default=90, min_value=10)
IMPORT_JOB_HEARTBEAT_INTERVAL_SECONDS = _get_int_env(
    "IMPORT_JOB_HEARTBEAT_INTERVAL_SECONDS",
    default=15,
    min_value=1,
)
IMPORT_PRIMARY_KEEPALIVE_INTERVAL_SECONDS = _get_int_env(
    "IMPORT_PRIMARY_KEEPALIVE_INTERVAL_SECONDS",
    default=30,
    min_value=1,
)
IMPORT_STATEMENT_TIMEOUT_MS = _get_int_env(
    "IMPORT_STATEMENT_TIMEOUT_MS",
    default=60000,
    min_value=0,
)
IMPORT_RETRY_BASE_DELAY_SECONDS = _get_int_env(
    "IMPORT_RETRY_BASE_DELAY_SECONDS",
    default=5,
    min_value=1,
)
IMPORT_RETRY_MAX_DELAY_SECONDS = _get_int_env(
    "IMPORT_RETRY_MAX_DELAY_SECONDS",
    default=300,
    min_value=1,
)
IMPORT_RETRY_DEFER_SECONDS = _get_int_env(
    "IMPORT_RETRY_DEFER_SECONDS",
    default=5,
    min_value=1,
)
IMPORT_STAGED_FILE_RETENTION_HOURS = _get_int_env(
    "IMPORT_STAGED_FILE_RETENTION_HOURS",
    default=24,
    min_value=1,
)
IMPORT_QUEUE_ADMISSION_RETRY_AFTER_SECONDS = _get_int_env(
    "IMPORT_QUEUE_ADMISSION_RETRY_AFTER_SECONDS",
    default=30,
    min_value=1,
)

# Security defaults & HTTPS/HSTS hardening
SECURE_SSL_REDIRECT = False
SECURE_REDIRECT_EXEMPT = []
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_HSTS_SECONDS = 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
SECURE_PROXY_SSL_HEADER = None

if not DEBUG:
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SESSION_COOKIE_HTTPONLY = True
    CSRF_COOKIE_HTTPONLY = True
    X_FRAME_OPTIONS = "DENY"

    # Fail-closed HTTPS and secure cookie defaults when DEBUG=False.
    SECURE_SSL_REDIRECT = _get_bool_env("DJANGO_SECURE_SSL_REDIRECT", default=True)
    if SECURE_SSL_REDIRECT:
        # Allow internal HTTP health probes on /api/health/ while redirecting all other HTTP traffic.
        SECURE_REDIRECT_EXEMPT = [r"^api/health/$"]
    SESSION_COOKIE_SECURE = _get_bool_env("DJANGO_SESSION_COOKIE_SECURE", default=True)
    CSRF_COOKIE_SECURE = _get_bool_env("DJANGO_CSRF_COOKIE_SECURE", default=True)

    # Keep HSTS disabled (0) until HTTPS is verified live (check --deploy reports W004 while 0).
    SECURE_HSTS_SECONDS = _get_int_env("DJANGO_SECURE_HSTS_SECONDS", default=0, min_value=0)
    if SECURE_HSTS_SECONDS > 0:
        SECURE_HSTS_INCLUDE_SUBDOMAINS = _get_bool_env(
            "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS",
            default=False,
        )
        SECURE_HSTS_PRELOAD = _get_bool_env(
            "DJANGO_SECURE_HSTS_PRELOAD",
            default=False,
        )

    # Enable ONLY behind a trusted reverse proxy that strips and overwrites client headers.
    SECURE_PROXY_SSL_HEADER = _get_proxy_ssl_header("DJANGO_SECURE_PROXY_SSL_HEADER")

# Application logging (never log passwords, tokens, or secret keys)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "[{asctime}] {levelname} {name}: {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "apps": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
