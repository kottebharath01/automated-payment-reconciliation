# Automated Payment Reconciliation System

A modular-monolith backend built with **Django 5.2**, **Django REST Framework**, and **PostgreSQL 18** for ingesting payment source records, executing deterministic two-stage financial reconciliation, managing exception workflows, and producing currency-isolated operational and financial reports.

---

## Key Capabilities

- **Role-Based Access & Token Auth:** Custom user model (`users.User`) with `ADMIN` and `FINANCE` roles, DRF `TokenAuthentication` and `SessionAuthentication`, login throttling, token revocation on logout/deactivation, and strict admin-only user lifecycle management.
- **Controlled Multi-Source Ingestion:**
  - **Business & Gateway Transactions:** Strict JSON API ingestion (`DecimalSafeJSONParser`) creating immutable order-level payment records (`INR` and `USD`).
  - **Bank Settlements:** Streaming UTF-8/BOM CSV upload (`max 10 MB`) creating atomic `BankSettlement` headers and `BankSettlementItem` allocations, with partial-failure tracking and duplicate-batch protection.
- **Deterministic Two-Stage Reconciliation Engine:**
  - **Stage 1 (Payment):** `BusinessTransaction` vs. `GatewayTransaction` (`order_id` uniqueness, currency equality, exact decimal amount equality, `payment_status` equality).
  - **Stage 2 (Settlement):** Gateway transactions vs. `BankSettlementItem` / `BankSettlement` (`ORDER_TRANSACTION` per order + `SETTLEMENT_GROSS` header total check).
  - Advisory locking, frozen 7-list `snapshot_scope`, deterministic `scope_hash` deduplication, explicit rerun support, and historical result preservation.
- **Exception Resolution Lifecycle:** Row-locked (`SELECT ... FOR UPDATE`) investigation, note updates, resolution, and reopening (`OPEN` -> `INVESTIGATING` -> `RESOLVED` -> `OPEN`), with complete append-only `AuditLog` history.
- **Currency-Isolated Reporting:** Read-only reconciliation, financial, exception, and import summary endpoints strictly separating `INR` and `USD` without FX conversion or cross-rerun double-counting.
- **Production Hardening & Admin Stale Recovery:** Fail-closed production security flags, strict query parameter allowlists across all list/report endpoints, and admin stale-recovery endpoints for stuck `PROCESSING` batches or `RUNNING` reconciliation runs.

---

## Documentation Index

- **[System Architecture](docs/architecture.md):** Modular monolith design, database schema (9 domain tables), constraints, immutability, two-stage reconciliation mechanics, locking, and concurrency boundaries.
- **[API Documentation](docs/api_documentation.md):** Complete reference for all 36 URL routes (41 HTTP route/method operations) across 8 API groups, authentication, strict query allowlists, and error contracts.
- **[Production Deployment Checklist](docs/deployment_checklist.md):** Environment configuration, PostgreSQL 18 readiness, single-worker `LocMemCache` constraint, WSGI/ASGI requirements, two-stage HSTS rollout, reverse proxy headers, and operational recovery runbooks.

---

## Technology Stack

Verified in `requirements.txt` and `config/settings.py`:

| Component | Package / Setting |
|---|---|
| Web Framework | `Django==5.2.19` |
| REST API | `djangorestframework==3.18.3` |
| Database Driver | `psycopg[binary]==3.3.9` (PostgreSQL 18 target) |
| Configuration | `python-dotenv==1.2.4` |
| Coverage Tooling | `coverage==7.17.5` |
| Timezone | `TIME_ZONE=Asia/Kolkata` (`USE_TZ=True`) |
| Throttle Cache Backend | Django `LocMemCache` (`MAX_ENTRIES=10000`) |

> **Deployment Note:** `requirements.txt` does not bundle a production WSGI/ASGI server (such as `gunicorn` or `uvicorn`). Additionally, the configured `LocMemCache` throttle cache is per-process and requires running a **single multi-threaded worker process** unless replaced with a shared cache backend (see [docs/deployment_checklist.md](docs/deployment_checklist.md)).

---

## Project Layout

```text
payment_reconciliation/
├── manage.py
├── requirements.txt
├── .env.example
├── README.md
├── docs/
│   ├── architecture.md
│   ├── api_documentation.md
│   └── deployment_checklist.md
├── config/
│   ├── asgi.py
│   ├── settings.py
│   ├── test_integration.py    # Cross-module end-to-end API integration tests
│   ├── tests.py               # Health check & production security hardening tests
│   ├── urls.py                # Root URLconf + /api/health/
│   └── wsgi.py
└── apps/
    ├── users/                 # Custom User, Token Auth, AuditLog, RBAC permissions, validators
    ├── imports/               # ImportBatch tracking, BANK CSV upload, stale batch recovery
    ├── payments/              # Immutable Business/Gateway transactions, BankSettlement/Items
    ├── reconciliation/        # Two-stage matching, snapshot scope, locking, stale run recovery
    ├── exceptions/            # Exception triage & locked workflow transitions
    └── reports/               # Currency-isolated aggregation reports
```

---

## Local Development Setup

### Prerequisites

- Python 3.12+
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

### 4. Start Development Server

```bash
python manage.py runserver
```

Verify health endpoint availability:

```bash
curl http://127.0.0.1:8000/api/health/
```

Expected response:

```json
{"status": "ok", "service": "payment_reconciliation", "version": "v1"}
```

---

## Environment Variables Overview

All supported environment variables are templated in `.env.example`:

- **Core Django:** `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `TIME_ZONE`
- **Database:** `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`
- **Production HTTPS / Cookies / Proxy:** `DJANGO_SECURE_SSL_REDIRECT`, `DJANGO_SESSION_COOKIE_SECURE`, `DJANGO_CSRF_COOKIE_SECURE`, `DJANGO_SECURE_PROXY_SSL_HEADER`, `DJANGO_DRF_NUM_PROXIES`
- **HSTS Rollout:** `DJANGO_SECURE_HSTS_SECONDS`, `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS`, `DJANGO_SECURE_HSTS_PRELOAD`
- **DRF Throttling:** `DRF_THROTTLE_RATE_ANON`, `DRF_THROTTLE_RATE_USER`, `DRF_THROTTLE_RATE_LOGIN`

When `DJANGO_DEBUG=False`, `config/settings.py` enforces non-empty explicit `DJANGO_ALLOWED_HOSTS`, enforces HTTPS/cookie/HSTS parsing rules, disables the DRF Browsable API renderer (forcing `JSONRenderer` only), and requires `DJANGO_SECRET_KEY` without an insecure fallback. See [docs/deployment_checklist.md](docs/deployment_checklist.md) for production requirements.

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
| Health | `/api/health/` | Service availability check (`GET`) |
| Authentication | `/api/auth/` | Login, logout (token deletion), current user profile |
| Users | `/api/users/` | Admin user CRUD (`FINANCE` creation) & activate/deactivate |
| Imports | `/api/imports/` | `ImportBatch` inspection, `BANK` CSV upload, stale recovery |
| Payments | `/api/payments/` | JSON Business/Gateway ingestion, order lookup, settlement inspection |
| Reconciliation | `/api/reconciliation/` | Two-stage runs, historical results, stale recovery |
| Exceptions | `/api/exceptions/` | Exception triage, investigation notes, resolve, reopen + audit history |
| Reports | `/api/reports/` | Reconciliation, financial (`INR`/`USD`), exception, and import summaries |

---

## Core Workflows & Architectural Guarantees

1. **Ingestion:**
   - Business and Gateway records arrive as validated JSON payloads via `/api/payments/business-transactions/` and `/api/payments/gateway-transactions/`.
   - Bank settlement payouts arrive via multipart CSV upload to `/api/imports/bank-settlements/` (max `10 MB`, UTF-8/BOM, validated headers, `BANK` source type).
   - Source financial tables (`business_transactions`, `gateway_transactions`, `bank_settlements`, `bank_settlement_items`) enforce ORM creation-only immutability via `ImmutableSourceModelMixin`.
2. **Two-Stage Reconciliation:**
   - `POST /api/reconciliation/runs/` acquires a PostgreSQL transaction advisory lock, captures eligible source IDs into a frozen `snapshot_scope`, checks duplicate `scope_hash` (requiring `confirm_rerun=true` for reruns), executes Stage 1 & Stage 2 matching, and persists immutable historical `ReconciliationResult` rows.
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

1. Add and run a dedicated WSGI or ASGI application server (not included in `requirements.txt`).
2. Keep the application at **1 multi-threaded worker process** while `LocMemCache` is the configured cache backend, or replace `CACHES["default"]` with a shared backend (e.g., Redis) before scaling horizontally.
3. Follow the two-stage HSTS rollout and reverse-proxy TLS header guidance in [docs/deployment_checklist.md](docs/deployment_checklist.md): start at Stage 1 with `DJANGO_SECURE_HSTS_SECONDS=0` (expecting `security.W004` while verifying HTTPS and proxy setup), then enable HSTS in Stage 2 targeting zero `python manage.py check --deploy` warnings—keeping `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS=False` unless all affected subdomains support HTTPS and `DJANGO_SECURE_HSTS_PRELOAD=False` unless intentionally meeting preload requirements.
