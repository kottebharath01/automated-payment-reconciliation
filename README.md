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

### Phase 6: Payment Reconciliation Engine (`ADMIN` & `FINANCE`, except Recovery `ADMIN` Only)

#### Architecture & Workflow
Reconciliation executes using a two-tier PostgreSQL transaction architecture:
1. **Trigger Serialization:** Outside any transaction, `trigger_reconciliation()` acquires a fail-fast session-level PostgreSQL advisory lock (`RECONCILIATION_TRIGGER_LOCK_ID`, `RECONCILIATION_LOCK_TIMEOUT_MS = 5000` default) and validates clean autocommit connection preconditions.
2. **Tier 1 (`REPEATABLE READ` Snapshot):** Captures a canonical snapshot of all eligible `ImportBatch` rows (`COMPLETED` with `successful_records >= 1`) and their exact 7 sorted ID lists (`business_batch_ids`, `gateway_batch_ids`, `bank_batch_ids`, `business_transaction_ids`, `gateway_transaction_ids`, `bank_settlement_ids`, `bank_settlement_item_ids`), hashes them with SHA-256 (`scope_hash`), records partial-import warnings (`failed_records > 0` on eligible bank batches), enforces at most one `RUNNING` run and duplicate-scope protection (`confirm_rerun=true` to re-run), and creates a `RUNNING` `ReconciliationRun` plus `RECONCILIATION_RUN_STARTED` `AuditLog`.
3. **Tier 2 (`FOR UPDATE` Matching & Persistence):** Locks the `RUNNING` row, deterministically evaluates Stage 1 (`ORDER_TRANSACTION`), Stage 2 (`ORDER_TRANSACTION`), and `SETTLEMENT_GROSS` records in Python `Decimal` (supporting `NUMERIC(18,2)` aggregates up to `9,999,999,999,999,999.99`), bulk-inserts `ReconciliationResult` rows, computes `total_records`, `matched_count`, and `mismatched_count` directly from persisted rows, transitions the run to `COMPLETED`, and records `RECONCILIATION_RUN_COMPLETED` (or safely marks `FAILED` with `RECONCILIATION_RUN_FAILED` on error so the scope can be retried).

#### Reconciliation API Endpoints
All reconciliation endpoints require authentication (`TokenAuthentication` or `SessionAuthentication`; unauthenticated requests return `HTTP 401`). All paginated list endpoints use `PageNumberPagination` with `PAGE_SIZE = 50`.

- `POST /api/reconciliation/runs/` (**`ADMIN` & `FINANCE`**) — Trigger reconciliation (`{"confirm_rerun": false}` by default; rejects unknown keys, malformed JSON, and non-boolean `confirm_rerun` with `HTTP 400`).
- `GET /api/reconciliation/runs/` (**`ADMIN` & `FINANCE`**) — Paginated list of runs (supports `?run_status=` and `?is_rerun=`; rejects currency filters with `HTTP 400`).
- `GET /api/reconciliation/runs/<id>/` (**`ADMIN` & `FINANCE`**) — Retrieve run metadata including `snapshot_scope`.
- `POST /api/reconciliation/runs/<id>/mark-failed/` (**`ADMIN` Only; `FINANCE` -> `HTTP 403`**) — Concurrency-safe stale `RUNNING` recovery endpoint (optional `{"reason": "..."}`).
- `GET /api/reconciliation/results/` (**`ADMIN` & `FINANCE`**) — Paginated result list (supports logical `AND` filters: `?reconciliation_run=`, `?record_type=`, `?payment_match_status=`, `?settlement_match_status=`, `?review_status=`, `?order_id=`, `?business_currency=`, `?gateway_currency=`, `?settlement_currency=`, `?has_partial_bank_import_warning=`). Explicit currency filters accept `INR`, `USD`, or literal `NULL`; invalid values and ambiguous `?currency=` return `HTTP 400`.
- `GET /api/reconciliation/results/<id>/` (**`ADMIN` & `FINANCE`**) — Read-only result detail including linked transaction/settlement summaries and snapshot-scoped `settlement_items` (resolved from `gateway_transaction.settlement_items` for `ORDER_TRANSACTION` or `bank_settlement.items` for `SETTLEMENT_GROSS`).

#### Matching Statuses & Currency Comparison Rules
- **Record Types:** `ORDER_TRANSACTION`, `SETTLEMENT_GROSS` (`settlement_items` returns `[]` cleanly when `gateway_transaction` or `bank_settlement` is null).
- **Stage 1 (`payment_match_status`):** `CURRENCY_MISMATCH` > `AMOUNT_MISMATCH` > `STATUS_MISMATCH` > `MATCHED`, plus `MISSING_IN_BUSINESS` and `MISSING_IN_GATEWAY`. Currencies (`INR`/`USD`) must match before payment amounts are compared.
- **Stage 2 (`settlement_match_status`):** `NOT_CHECKED` when 0 eligible bank batches exist in the snapshot or when Stage 1/gateway status is non-`SUCCESS`; otherwise aggregates snapshot settlement items for each `GatewayTransaction` (`INCLUDED`, `MISSING_FROM_SETTLEMENT`, `SETTLEMENT_AMOUNT_MISMATCH`, `SETTLEMENT_CURRENCY_MISMATCH`).
- **Settlement Gross (`SETTLEMENT_GROSS`):** Inspects the currency of every linked `GatewayTransaction` inside each `BankSettlement`. Cross-currency items never sum across currencies (`SETTLEMENT_CURRENCY_MISMATCH` with null aggregate sum/diff); same-currency items compare `SUM(item_amount)` against `BankSettlement.gross_amount` (`INCLUDED` or `SETTLEMENT_AMOUNT_MISMATCH`).
- **Review & Stage Precedence:** `review_status` is `NOT_REQUIRED` when no discrepancies exist or `OPEN` when any mismatch is detected (`comparison_stage` records `PAYMENT` or `SETTLEMENT` when numeric differences apply).

#### Stale Reconciliation Run Recovery (`ADMIN` Runbook)
If an unexpected worker crash leaves a `ReconciliationRun` stuck in `RUNNING`:
1. Inspect runs via `GET /api/reconciliation/runs/?run_status=RUNNING`.
2. Wait at least `STALE_RECONCILIATION_AGE_MINUTES` (default `5` minutes) after `started_at`.
3. Call `POST /api/reconciliation/runs/<id>/mark-failed/` as `ADMIN` (never acquires Step 3's advisory lock; sets `SET LOCAL lock_timeout = '3000ms'` and `select_for_update()`). If a live Tier 2 transaction holds the row lock, PostgreSQL SQLSTATE `55P03` returns `HTTP 409 Conflict`. Recovery verifies zero `ReconciliationResult` rows exist, transitions the run to `FAILED`, writes one `RECONCILIATION_RUN_FAILED` `AuditLog` (`recovery_mode = ADMIN_STALE_RECOVERY`), and unblocks subsequent triggers.

#### Common Reconciliation HTTP Errors
- `400 Bad Request` — Empty reconciliation scope (`empty_reconciliation_scope`), malformed JSON/`NaN`, unexpected keys, invalid booleans/statuses, ambiguous `?currency=`, invalid currency filter, or premature recovery (`< 5` minutes).
- `401 Unauthorized` — Missing/invalid authentication credentials.
- `403 Forbidden` — Inactive user or non-`ADMIN` attempting `/mark-failed/`.
- `404 Not Found` — Non-existent run or result ID.
- `409 Conflict` — Active `RUNNING` run exists, duplicate `COMPLETED` scope without `confirm_rerun=true`, advisory lock timeout, non-`RUNNING` or results-populated run during recovery, or concurrent `55P03` row lock during recovery.

## Running Tests & Coverage

```powershell
.\.venv\Scripts\coverage.exe run manage.py test
.\.venv\Scripts\coverage.exe report
```
