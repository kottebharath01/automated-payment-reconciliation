# Automated Payment Reconciliation System (V1)

A modular monolithic Python/Django REST Framework backend for importing Business, Payment Gateway, and Bank Settlement CSV records, reconciling transactions in two stages, managing exceptions, maintaining immutable audit logs, and exposing per-currency (`INR` and `USD`) reports.

## Technology Stack

- **Language:** Python 3.11
- **Backend Framework:** Django 5.2 & Django REST Framework 3.18
- **Database:** PostgreSQL 18 (`psycopg` 3)
- **Version Control:** Git (`main` branch)

## Project Structure

```text
payment_reconciliation/
├── manage.py
├── config/
│   ├── settings.py
│   ├── urls.py
│   ├── asgi.py
│   ├── wsgi.py
│   └── tests.py
├── apps/
│   ├── users/
│   ├── imports/
│   ├── payments/
│   ├── reconciliation/
│   ├── exceptions/
│   └── reports/
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

## Prerequisites

- Python 3.11+
- PostgreSQL 18+
- Git

## Local Installation & Setup

1. Create and activate the virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

2. Create the PostgreSQL user and database (run locally as the `postgres` superuser):

```sql
CREATE USER payment_reconciliation_user WITH PASSWORD 'your_strong_local_password';
ALTER USER payment_reconciliation_user CREATEDB;
CREATE DATABASE payment_reconciliation_db OWNER payment_reconciliation_user;
\c payment_reconciliation_db
GRANT ALL ON SCHEMA public TO payment_reconciliation_user;
```

3. Configure environment variables by copying `.env.example` to `.env` and filling in your local `DJANGO_SECRET_KEY` and `DB_PASSWORD`:

```powershell
Copy-Item .env.example .env
```

4. Run Django system checks (after configuring `.env`):

```powershell
.\.venv\Scripts\python.exe manage.py check --database default
```

5. Apply database migrations and create an initial `ADMIN` superuser:

```powershell
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser
```

## Implemented API Endpoints

### Health & Authentication
- `GET /api/health/` — Service health check.
- `POST /api/auth/login/` — Obtain DRF authentication token (`username`, `password`).
- `POST /api/auth/logout/` — Revoke active authentication token.
- `GET /api/auth/me/` — Current authenticated user profile and role.

### User Management (`ADMIN` Only)
- `GET /api/users/` — Paginated user list (supports `?role=` and `?is_active=` filters).
- `POST /api/users/` — Create a `FINANCE` user.
- `GET /api/users/<id>/` — Retrieve user details.
- `PATCH /api/users/<id>/` — Update `email`, `first_name`, or `last_name`.
- `POST /api/users/<id>/activate/` — Activate a user account.
- `POST /api/users/<id>/deactivate/` — Deactivate a user account and revoke its token.

### Import Batch Management (`ADMIN` & `FINANCE`)
- `GET /api/imports/batches/` — Paginated shared import batch list (supports `?source_type=` and `?import_status=` filters).
- `GET /api/imports/batches/<id>/` — View import batch metadata and uploader details.
- `GET /api/imports/batches/<id>/results/` — View import counts, warnings, and reconciliation eligibility (`COMPLETED` and `successful_records >= 1`).
- `POST /api/imports/bank-settlements/` — Upload and ingest a Bank Settlement CSV (`multipart/form-data` with `file`). Uses a two-tier atomic strategy (outer `select_for_update()` batch transaction + inner row validation savepoints) so invalid items do not create orphan headers and unexpected DB/`AuditLog` errors roll back cleanly.
- `POST /api/imports/batches/<id>/mark-failed/` — **`ADMIN` Only:** Concurrency-safe recovery endpoint for stale `PROCESSING` batches (uses `SET LOCAL lock_timeout` + `select_for_update()`, rejects active locked batches with `HTTP 409`, enforces `>= 5` minute age safeguard, verifies zero linked transactions/settlements, and marks the batch `FAILED` with an `AuditLog` entry so the CSV can be retried).

> **V1 Import & Financial Rules:** Supported currencies are `INR` and `USD` only; CSV files (UTF-8 / UTF-8-BOM) up to a maximum upload size of 10 MB are read and SHA-256 hashed incrementally in 64 KB chunks, with those chunks retained in memory for subsequent CSV processing (bounded in-memory processing, not fully streaming CSV parsing). Monetary amounts are validated with Python `Decimal` (up to 2 decimal places, rejecting `NaN`/`Infinity`). Duplicate `PROCESSING` or `COMPLETED` uploads for the same `(source_type, file_hash)` return `HTTP 409 Conflict`, while `FAILED` imports remain retryable.

### Payment Transaction & Bank Settlement Management (`ADMIN` & `FINANCE`)
- `GET /api/payments/business-transactions/` — Paginated Business Transactions list (supports `?order_id=`, `?business_transaction_id=`, `?currency=`, `?payment_status=`, `?import_batch=`, `?date_from=`, `?date_to=`).
- `POST /api/payments/business-transactions/` — Create an immutable Business Transaction (`HTTP 409 Conflict` on duplicate `order_id` or `business_transaction_id`).
- `GET /api/payments/business-transactions/<id>/` — Retrieve a single Business Transaction.
- `GET /api/payments/gateway-transactions/` — Paginated Gateway Transactions list (supports `?order_id=`, `?gateway_transaction_id=`, `?currency=`, `?payment_status=`, `?import_batch=`, `?date_from=`, `?date_to=`).
- `POST /api/payments/gateway-transactions/` — Create an immutable Gateway Transaction (`HTTP 409 Conflict` on duplicate `order_id` or `gateway_transaction_id`).
- `GET /api/payments/gateway-transactions/<id>/` — Retrieve a single Gateway Transaction.
- `GET /api/payments/orders/?order_id=<id>` — Case-sensitive side-by-side lookup of Business and Gateway transactions for an order.
- `GET /api/payments/settlements/` — Paginated Bank Settlement headers list (supports `?settlement_reference=`, `?currency=`, `?settlement_date=`, `?date_from=`, `?date_to=`, `?import_batch=`).
- `GET /api/payments/settlements/<id>/` — Retrieve a single Bank Settlement with ordered settlement items and computed item sum.
- `GET /api/payments/settlement-items/` — Paginated Bank Settlement items list (supports `?settlement_reference=`, `?gateway_transaction_id=`, `?currency=`, `?settlement_date=`, `?date_from=`, `?date_to=`, `?import_batch=`).

> **V1 Payment & Settlement Rules:** One Business Transaction and one Gateway Transaction per case-sensitive `order_id`; strictly immutable (`POST`/`GET` only); monetary values validate exact `Decimal` precision (`> 0.00` for transactions, `gross_amount`, and `item_amount`; `>= 0.00` for `fee_amount` and `refund_amount`; signed for `adjustment_amount` and formula-derived `net_amount = gross_amount - fee_amount - refund_amount + adjustment_amount`). Cross-currency `BankSettlementItem` links, `item_amount != gateway_amount`, and `SUM(item_amount) != gross_amount` are preserved at import for Phase 6 reconciliation. Note: raw SQL bypassing the Django ORM/services is not protected against PostgreSQL `NUMERIC(12,2)` rounding.

### Stale Batch Recovery Procedure (Admin Runbook)
If a database outage interrupts an upload after `ImportBatch` starts in `PROCESSING` and prevents automatic `FAILED` cleanup:
1. Inspect stuck batches via `GET /api/imports/batches/?import_status=PROCESSING`.
2. Wait at least `STALE_IMPORT_AGE_MINUTES` (default `5` minutes) after `uploaded_at` so no live upload is in progress.
3. Call `POST /api/imports/batches/<id>/mark-failed/` as an `ADMIN` user (optionally passing `{"reason": "..."}`). PostgreSQL acquires `FOR UPDATE` with a bounded lock timeout (`HTTP 409` if still locked/active), verifies zero linked financial records, marks the batch `FAILED`, and allows retrying the same CSV cleanly.

## Running Tests & Coverage

```powershell
.\.venv\Scripts\coverage.exe run manage.py test
.\.venv\Scripts\coverage.exe report
```
