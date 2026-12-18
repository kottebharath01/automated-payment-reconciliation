# Automated Payment Reconciliation System

A modular-monolith backend built with **Django 5.2**, **Django REST Framework**, and **PostgreSQL 18** for ingesting payment source records, executing deterministic two-stage financial reconciliation, managing exception workflows, and producing currency-isolated operational and financial reports.

---

## Key Capabilities

- **Role-Based Access & Token Auth:** Custom user model (`users.User`) with `ADMIN` and `FINANCE` roles, DRF `TokenAuthentication` and `SessionAuthentication`, login throttling, token revocation on logout/deactivation, and strict admin-only user lifecycle management.
- **Controlled Multi-Source Ingestion:**
  - **Business & Gateway Transactions:** Strict JSON API ingestion (`DecimalSafeJSONParser`) **and** asynchronous streaming CSV uploads (`max 10 MB`, UTF-8/BOM) creating immutable order-level payment records (`INR` and `USD`).
  - **Bank Settlements:** Asynchronous streaming UTF-8/BOM CSV uploads (`max 10 MB`) creating atomic `BankSettlement` headers and `BankSettlementItem` allocations via `run_import_worker`, with partial-failure tracking, duplicate-batch protection, lease fencing, and queue observability (`GET /api/imports/worker-health/`).
- **Deterministic Two-Stage Reconciliation Engine:**
  - **Stage 1 (Payment):** `BusinessTransaction` vs. `GatewayTransaction` (`order_id` uniqueness, currency equality, exact decimal amount equality, `payment_status` equality).
  - **Stage 2 (Settlement):** Gateway transactions vs. `BankSettlementItem` / `BankSettlement` (`ORDER_TRANSACTION` per order + `SETTLEMENT_GROSS` header total check).
  - Advisory locking, frozen 7-list `snapshot_scope`, deterministic `scope_hash` deduplication, explicit rerun support, and historical result preservation.
- **Exception Resolution Lifecycle:** Row-locked (`SELECT ... FOR UPDATE`) investigation, note updates, resolution, and reopening (`OPEN` -> `INVESTIGATING` -> `RESOLVED` -> `OPEN`), with complete append-only `AuditLog` history.
- **Currency-Isolated Reporting:** Read-only reconciliation, financial, exception, and import summary endpoints strictly separating `INR` and `USD` without FX conversion or cross-rerun double-counting.
- **Production Hardening & Admin Stale Recovery:** Fail-closed production security flags, strict query parameter allowlists across all list/report endpoints, and admin stale-recovery endpoints for stuck `PROCESSING` batches or `RUNNING` reconciliation runs.

---

## Documentation Index

- **[System Architecture](docs/architecture.md):** Modular monolith design, database schema (11 domain tables), constraints, immutability, async CSV worker queue & lease architecture, two-stage reconciliation mechanics, locking, and concurrency boundaries.
- **[API Documentation](docs/api_documentation.md):** Complete reference for all 43 active non-admin URL routes (48 HTTP route/method operations) across 8 API groups, authentication, async upload & worker health APIs, strict query allowlists, and error contracts.
- **[Production Deployment Checklist](docs/deployment_checklist.md):** Environment configuration, `Procfile` (`web` + `worker`) architecture, PostgreSQL 18 readiness, single-worker `LocMemCache` constraint, worker monitoring & supervision, two-stage HSTS rollout, reverse proxy headers, and operational recovery runbooks.

---

## Technology Stack

Verified in `requirements.txt` and `config/settings.py`:

| Component | Package / Setting |
|---|---|
| Python Runtime | `3.11.9` (pinned in `.python-version`) |
| Web Framework | `Django==5.2.19` |
| WSGI Server | `gunicorn==27.0.1` (`config.wsgi:application`) |
| Static Files | `whitenoise==6.12.0` (`CompressedManifestStaticFilesStorage`) |
| REST API | `djangorestframework==3.18.3` |
| Database Driver | `psycopg[binary]==3.3.9` (PostgreSQL 18 target) |
| Configuration | `python-dotenv==1.2.4` |
| Coverage Tooling | `coverage==7.17.5` |
| Timezone | `TIME_ZONE=Asia/Kolkata` (`USE_TZ=True`) |
| Throttle Cache Backend | Django `LocMemCache` (`MAX_ENTRIES=10000`) |

> **Deployment Note:** `requirements.txt` pins `gunicorn==27.0.1` and `whitenoise==6.12.0` for production WSGI and static-file serving (`config.wsgi:application`). The configured `LocMemCache` throttle cache is process-local memory and requires running **1 Render instance with 1 Gunicorn worker and 4 threads** (`--workers 1 --threads 4`) unless replaced with a shared cache backend (see [docs/deployment_checklist.md](docs/deployment_checklist.md)). Reconciliation uses PostgreSQL session-level advisory locks (`pg_try_advisory_lock` / `pg_advisory_unlock`) and therefore requires a **direct, session-affine PostgreSQL connection**: `config/database.py` explicitly rejects Neon `-pooler.` hostnames, while transaction-pooling endpoints from other PostgreSQL providers are not automatically detected and must be excluded via deployment configuration and manual verification.

---

## Project Layout

```text
payment_reconciliation/
├── manage.py
├── Procfile                   # Deployment-neutral web (1 worker/4 threads) + worker processes
├── requirements.txt
├── .env.example
├── README.md
├── docs/
│   ├── architecture.md
│   ├── api_documentation.md
│   └── deployment_checklist.md
├── config/
│   ├── asgi.py
│   ├── database.py            # Explicit DB mode precedence & Neon -pooler. safeguard
│   ├── settings.py
│   ├── test_database.py       # Database mode & pooler guard tests
│   ├── test_integration.py    # Cross-module end-to-end API integration tests
│   ├── tests.py               # Health check & production security hardening tests
│   ├── urls.py                # Root URLconf + /api/health/ + /api/health/ready/
│   └── wsgi.py
└── apps/
    ├── users/                 # Custom User, Token Auth, AuditLog, RBAC permissions, validators
    ├── imports/               # Async CSV queue, ImportBatch/ImportJob/ImportStagedFile, run_import_worker, worker health & recovery
    ├── payments/              # Immutable Business/Gateway transactions, BankSettlement/Items, streaming CSV engines
    ├── reconciliation/        # Two-stage matching, snapshot scope, locking, stale run recovery
    ├── exceptions/            # Exception triage & locked workflow transitions
    └── reports/               # Currency-isolated aggregation reports
```

---

## Local Development Setup

### Prerequisites

- Python `3.11.9` (pinned in [.python-version](.python-version))
- PostgreSQL 18 (running instance with database and user privileges)

### 1. Create Virtual Environment & Install Dependencies

```bash
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your local PostgreSQL credentials and development `DJANGO_SECRET_KEY`:

```bash
cp .env.example .env
```

Never commit `.env` or expose real secrets in version control or logs.

### 3. Verify Configuration, Migrate, and Create Admin User

```bash
python manage.py check
python manage.py migrate
python manage.py createsuperuser
```

### 4. Start Development Server & Asynchronous Import Worker

```bash
python manage.py runserver
# In a separate terminal, start the asynchronous CSV import worker:
python manage.py run_import_worker --concurrency 1 --poll-interval 1.0
```

Verify health and database readiness endpoints:

```bash
curl http://127.0.0.1:8000/api/health/
curl http://127.0.0.1:8000/api/health/ready/
```

Expected responses:

```json
{"status": "ok", "service": "payment_reconciliation", "version": "v1"}
{"status": "ok", "database": "ok"}
```

---

## Environment Variables Overview

All supported environment variables are templated in `.env.example` (alongside the runtime pin in `.python-version`):

- **Runtime & Hosts / CSRF:** `PYTHON_VERSION` (`3.11.9` in `.env.example`, matching `.python-version` for Render runtime selection), `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `RENDER_EXTERNAL_HOSTNAME`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `TIME_ZONE`
- **Database Selection & Connections:**
  - Mode flags: `USE_LOCAL_DATABASE` (strict `"True"` / `"False"`, defaults to `False`), `USE_DIRECT_DATABASE_URL` (strict `"True"` / `"False"`, defaults to `False`)
  - Local PostgreSQL (`USE_LOCAL_DATABASE=True`): `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`
  - Remote direct/session-affine PostgreSQL URLs (`USE_LOCAL_DATABASE=False`): `DATABASE_URL` (used when `USE_DIRECT_DATABASE_URL=False`), `DIRECT_DATABASE_URL` (used when `USE_DIRECT_DATABASE_URL=True`)
- **Production HTTPS / Cookies / Proxy:** `DJANGO_SECURE_SSL_REDIRECT`, `DJANGO_SESSION_COOKIE_SECURE`, `DJANGO_CSRF_COOKIE_SECURE`, `DJANGO_SECURE_PROXY_SSL_HEADER`, `DJANGO_DRF_NUM_PROXIES`
- **HSTS Rollout:** `DJANGO_SECURE_HSTS_SECONDS`, `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS`, `DJANGO_SECURE_HSTS_PRELOAD`
- **DRF Throttling:** `DRF_THROTTLE_RATE_ANON`, `DRF_THROTTLE_RATE_USER`, `DRF_THROTTLE_RATE_LOGIN`
- **Async Import Queue & Worker (`config/settings.py`):** `IMPORT_GLOBAL_ACTIVE_LIMIT`, `IMPORT_USER_ACTIVE_LIMIT`, `IMPORT_MAX_STAGED_STORAGE_BYTES`, `IMPORT_QUEUE_ADMISSION_RETRY_AFTER_SECONDS`, `IMPORT_STAGED_FILE_RETENTION_HOURS`, `IMPORT_JOB_MAX_ATTEMPTS`, `IMPORT_JOB_LEASE_SECONDS`, `IMPORT_JOB_HEARTBEAT_INTERVAL_SECONDS`, `IMPORT_PRIMARY_KEEPALIVE_INTERVAL_SECONDS`, `IMPORT_STATEMENT_TIMEOUT_MS`, `IMPORT_RETRY_BASE_DELAY_SECONDS`, `IMPORT_RETRY_MAX_DELAY_SECONDS`, `IMPORT_RETRY_DEFER_SECONDS`

Key configuration and validation rules implemented in `config/settings.py` and `config/database.py`:

- **Hosts & CSRF Origins (`config/settings.py`):** `_get_allowed_hosts()` reads comma-separated `DJANGO_ALLOWED_HOSTS` (defaulting to `["localhost", "127.0.0.1"]` when unset, or `[]` if explicitly set blank) and appends `RENDER_EXTERNAL_HOSTNAME` when non-empty; any exact `"*"` wildcard entry in `DJANGO_ALLOWED_HOSTS` or `RENDER_EXTERNAL_HOSTNAME` raises `ValueError`. `_get_csrf_trusted_origins()` parses comma-separated `DJANGO_CSRF_TRUSTED_ORIGINS` (defaulting to `[]`), requires explicit `https://<host>` origins without paths, queries, or fragments, and rejects wildcards (`*`).
- **Database Selection Precedence & No Silent Fallback (`config/database.py`):**
  1. `USE_LOCAL_DATABASE=True` selects `DB_*` settings (`CONN_MAX_AGE=60`) and ignores URL variables.
  2. When `USE_LOCAL_DATABASE=False` (default): `USE_DIRECT_DATABASE_URL=True` requires a non-empty `DIRECT_DATABASE_URL`, whereas `USE_DIRECT_DATABASE_URL=False` requires a non-empty `DATABASE_URL`—neither silently falls back to the other URL or to local `DB_*` settings (raising `ValueError` instead). URL connections enforce `postgres://` / `postgresql://`, `sslmode` in `("require", "verify-ca", "verify-full")`, `CONN_MAX_AGE=0`, `DISABLE_SERVER_SIDE_CURSORS=True`, and explicitly reject Neon `-pooler.` hostnames (other providers' transaction-pooling endpoints must be excluded manually). Any non-empty value other than `"true"` or `"false"` (case-insensitive) for either boolean flag raises `ValueError`.
- **Production Security Defaults (`DJANGO_DEBUG=False`):** `config/settings.py` defaults `DEBUG` to `False`, requires a non-empty `DJANGO_SECRET_KEY`, disables the DRF Browsable API renderer (forcing `JSONRenderer` only), enables fail-closed HTTPS redirects (`SECURE_SSL_REDIRECT=True`, exempting `/api/health/` via `SECURE_REDIRECT_EXEMPT=[r"^api/health/$"]`), secure/HttpOnly cookies, `X_FRAME_OPTIONS="DENY"`, `SECURE_CONTENT_TYPE_NOSNIFF=True`, and keeps HSTS disabled (`SECURE_HSTS_SECONDS=0`) until explicitly configured. See [docs/deployment_checklist.md](docs/deployment_checklist.md) for deployment requirements.

---

## Authentication & Roles

- **Health Check:** `GET /api/health/` (`AllowAny`, unthrottled).
- **Token Login:** `POST /api/auth/login/` returns `{"token": "...", "user": {...}}`.
- **Authenticated Requests:** Pass `Authorization: Token <key>`.
- **Roles:**
  - `ADMIN`: Full operational access plus user lifecycle management (`/api/users/*`) and stale-recovery endpoints (`mark-failed`).
  - `FINANCE`: Operational access across imports, payments, reconciliation, exceptions, and reports; cannot manage users or run admin recovery actions.
- Only active users (`is_active=True`) with role `ADMIN` or `FINANCE` pass `IsAdminRole` / `IsAdminOrFinanceRole` checks.

---

## API Groups Summary

Full request/response schemas, query allowlists, and HTTP error contracts are documented in [docs/api_documentation.md](docs/api_documentation.md):

| API Group | Base Prefix | Scope |
|---|---|---|
| Health | `/api/health/`, `/api/health/ready/` | Process liveness and PostgreSQL `SELECT 1` readiness probes (`GET`) |
| Authentication | `/api/auth/` | Login, logout (token deletion), current user profile |
| Users | `/api/users/` | Admin user CRUD (`FINANCE` creation) & activate/deactivate |
| Imports | `/api/imports/` | `ImportBatch`/`ImportJob` inspection, async `BUSINESS`/`GATEWAY`/`BANK` CSV uploads (`202`), worker health telemetry, stale recovery |
| Payments | `/api/payments/` | JSON Business/Gateway ingestion, order lookup, settlement inspection |
| Reconciliation | `/api/reconciliation/` | Two-stage runs, historical results, stale recovery |
| Exceptions | `/api/exceptions/` | Exception triage, investigation notes, resolve, reopen + audit history |
| Reports | `/api/reports/` | Reconciliation, financial (`INR`/`USD`), exception, and import summaries |

---

## Core Workflows & Architectural Guarantees

1. **Ingestion:**
   - Business and Gateway records arrive via validated JSON APIs (`/api/payments/business-transactions/`, `/api/payments/gateway-transactions/`) or asynchronous CSV upload (`/api/imports/business-transactions/`, `/api/imports/gateway-transactions/` -> `202 Accepted`).
   - Bank settlement payouts arrive via asynchronous multipart CSV upload to `/api/imports/bank-settlements/` (`202 Accepted`, max `10 MB`, UTF-8/BOM). `python manage.py run_import_worker` claims staged payloads via `SKIP LOCKED`, validates rows, and persists source records atomically.
   - Source financial tables (`business_transactions`, `gateway_transactions`, `bank_settlements`, `bank_settlement_items`) enforce ORM creation-only immutability via `ImmutableSourceModelMixin`.
2. **Two-Stage Reconciliation:**
   - `POST /api/reconciliation/runs/` validates clean non-atomic PostgreSQL preconditions and acquires a PostgreSQL **session-level advisory lock** (`pg_try_advisory_lock`) before any transaction snapshot, captures eligible source IDs into a frozen `snapshot_scope`, checks duplicate `scope_hash` (requiring `confirm_rerun=true` for reruns), executes Stage 1 & Stage 2 matching, and persists immutable historical `ReconciliationResult` rows. On exit (or error), `finally` cleanup explicitly releases the lock via `pg_advisory_unlock`, or closes the database connection under any unsafe state or unlock failure so PostgreSQL drops the session lock immediately. Because session-level advisory locks require a **direct, session-affine PostgreSQL connection**, PostgreSQL transaction pooling is incompatible: `config/database.py` explicitly rejects Neon hostnames containing `-pooler.`, does not automatically detect transaction-pooling endpoints from every PostgreSQL provider, and requires excluding other providers' pooled endpoints through deployment configuration and manual verification.
3. **Exception Workflow & Reporting:**
   - Any non-`NOT_REQUIRED` `ReconciliationResult` enters exception triage (`OPEN` -> `INVESTIGATING` -> `RESOLVED` -> `OPEN`) using row-level `SELECT ... FOR UPDATE` with PostgreSQL `lock_timeout` protection and mandatory `AuditLog` entries.
   - Reports aggregate across explicit or latest `COMPLETED` runs and keep `INR` and `USD` strictly isolated.

---

## Running Tests

Ensure PostgreSQL 18 is running and test database creation is permitted for `DB_USER`, then run the full Django test suite:

```bash
python manage.py test
```

Targeted modules:

- Cross-module end-to-end integration tests: `python manage.py test config.test_integration`
- Security & health configuration tests: `python manage.py test config.tests`
- App-level unit & API tests: `python manage.py test apps.users apps.imports apps.payments apps.reconciliation apps.exceptions apps.reports`

Optional coverage run (after tests pass):

```bash
coverage run manage.py test
coverage report
```

---

## Production Readiness Notes

Before deploying beyond local development:

1. Run both processes defined in [Procfile](Procfile): the pinned Gunicorn WSGI server (`--workers 1 --threads 4 --timeout 120` via `config.wsgi:application`) with `WhiteNoiseMiddleware` (`whitenoise==6.12.0`) behind trusted TLS reverse-proxy termination, plus `python manage.py run_import_worker` under supervisor restart management.
2. Provide a **direct, session-affine PostgreSQL 18 connection** (`USE_LOCAL_DATABASE=False` with a non-pooled `DATABASE_URL` or `DIRECT_DATABASE_URL`) with English `lc_messages` (`C`/`POSIX`/`en_*`/`English*`) so PostgreSQL session-level advisory locks and `SQLSTATE 57014` worker diagnostics operate reliably.
3. Keep the web process at **1 instance / 1 multi-threaded Gunicorn worker** (`--workers 1 --threads 4`) while `LocMemCache` is the configured cache backend, or replace `CACHES["default"]` with a shared backend (e.g., Redis) before scaling horizontally.
4. Follow the two-stage HSTS rollout and reverse-proxy TLS header guidance in [docs/deployment_checklist.md](docs/deployment_checklist.md): start at Stage 1 with `DJANGO_SECURE_HSTS_SECONDS=0` (expecting `security.W004` while verifying HTTPS and proxy setup), then enable HSTS in Stage 2 targeting zero `python manage.py check --deploy` warnings—keeping `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS=False` unless all affected subdomains support HTTPS and `DJANGO_SECURE_HSTS_PRELOAD=False` unless intentionally meeting preload requirements.
