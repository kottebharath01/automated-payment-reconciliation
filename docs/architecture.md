# System Architecture

## 1. Architectural Style: Modular Monolith

The **Automated Payment Reconciliation System** is organized as a **Django 5.2 + DRF modular monolith** backed by **PostgreSQL 18**. Each business domain lives in a dedicated Django application under `apps/` with thin HTTP views, service-layer transaction orchestration, and strict module boundaries, while `config/` provides centralized settings, root routing, health checks, and cross-module integration tests.

```mermaid
flowchart TD
    Client["API Clients (ADMIN / FINANCE)"] --> Proxy["Reverse Proxy (TLS Termination)"]
    Proxy --> WSGI["Django 5.2 + DRF (config/urls.py)"]

    WSGI --> Users["apps/users (Auth, RBAC, Users, AuditLog)"]
    WSGI --> Imports["apps/imports (Async Queue, Enqueue, Worker Health)"]
    WSGI --> Payments["apps/payments (Business, Gateway, Bank Settlements)"]
    WSGI --> Recon["apps/reconciliation (Locking, Snapshot, Matching, Results)"]
    WSGI --> Exc["apps/exceptions (Locked Triage Workflow)"]
    WSGI --> Reports["apps/reports (Read-Only Aggregations)"]

    Worker["run_import_worker Daemon (SKIP LOCKED)"] --> Imports
    Worker --> Payments

    Imports --> Payments
    Recon --> Payments
    Recon --> Imports
    Exc --> Recon
    Exc --> Users
    Reports --> Payments
    Reports --> Imports
    Reports --> Recon
    Reports --> Users

    Users --> PG[("PostgreSQL 18 (11 Domain Tables + Locks)")]
    Imports --> PG
    Payments --> PG
    Recon --> PG
```

---

## 2. Django Application & Module Responsibilities

| Module | Primary Responsibility | Migrations | Key Components |
|---|---|---|---|
| `config/` | Runtime configuration, root URL routing (`/api/health/`, `/api/health/ready/` + `/api/<app>/`), WSGI/ASGI entrypoints, security & E2E integration tests | N/A | `settings.py`, `database.py`, `urls.py`, `tests.py`, `test_integration.py` |
| `apps/users/` | Custom `User` model (`ADMIN` / `FINANCE`), `CustomUserManager`, token & session authentication, role permissions, append-only `AuditLog` writer & bulk audit writer, user validators | Yes (`0001`) | `models.py`, `services.py`, `audit_services.py`, `permissions.py`, `validators.py` |
| `apps/imports/` | `ImportBatch`, `ImportJob`, `ImportStagedFile` tracking (`QUEUED`, `PROCESSING`, `COMPLETED`, `FAILED`), async CSV enqueue quotas, PostgreSQL `SKIP LOCKED` worker (`run_import_worker`), heartbeat/lease fencing, retry & recovery, queue health monitoring | Yes (`0001`–`0002`) | `models.py`, `services.py`, `enqueue_services.py`, `worker_services.py`, `lease_services.py`, `retry_services.py`, `cleanup_services.py`, `recovery_services.py`, `error_classification.py`, `validators.py` |
| `apps/payments/` | JSON & streaming CSV Business/Gateway/Bank settlement ingestion (`DecimalSafeJSONParser`, chunked bulk inserts/audits), immutable source models, custom `MonetaryDecimalField` | Yes (`0001`–`0002`) | `models.py`, `fields.py`, `parsers.py`, `services.py`, `transaction_import_services.py`, `business_import_services.py`, `gateway_import_services.py`, `settlement_services.py`, `validators.py` |
| `apps/reconciliation/` | Two-stage reconciliation engine, PostgreSQL advisory locking, frozen 7-list `snapshot_scope`, deterministic `scope_hash` computation, stale `RUNNING` recovery | Yes (`0001`–`0003`) | `models.py`, `locking.py`, `snapshot.py`, `matching.py`, `services.py`, `recovery_services.py` |
| `apps/exceptions/` | Exception review queue filtering (`review_status != NOT_REQUIRED`), locked workflow state transitions, and per-exception audit history inspection | None | `services.py`, `serializers.py`, `views.py`, `exceptions.py` |
| `apps/reports/` | Currency-isolated operational and financial summaries across runs, imports, differences, exceptions, and duplicate rejection audit logs | None | `services.py`, `serializers.py`, `views.py` |

Related docs: [README](../README.md) | [API Documentation](api_documentation.md) | [Deployment Checklist](deployment_checklist.md)

---

## 3. Domain Database Schema (PostgreSQL 18)

The domain layer persists to **11 custom tables** alongside Django's built-in auth/content-type/session/authtoken infrastructure (`rest_framework.authtoken`):

| Domain Table (`db_table`) | App | Role in System |
|---|---|---|
| `users` | `users` | `User` accounts (`username`, `email`, `role` in `ADMIN`/`FINANCE`, `is_active`, password hash) |
| `audit_logs` | `users` | Append-only operational and compliance audit trail (`user`, `action`, `entity_type`, `entity_id`, `description`, `metadata`, `created_at`) |
| `import_batches` | `imports` | Ingestion batch tracking (`source_type` in `BUSINESS`/`GATEWAY`/`BANK`, `import_status` in `QUEUED`/`PROCESSING`/`COMPLETED`/`FAILED`, `file_name`, `file_hash`, counters, `error_summary`) |
| `import_jobs` | `imports` | Asynchronous job queue, `attempt_count`/`retry_count`/`max_attempts` retry state, `execution_token` fencing, heartbeat/lease timestamps, and progress metrics (`OneToOneField` to `import_batches`) |
| `import_staged_files` | `imports` | Validated UTF-8 CSV `BYTEA` payload (`1` B to `10 MB`) with SHA-256 hex digest, `octet_length` integrity constraint, and expiration timestamp (`OneToOneField` to `import_batches`) |
| `business_transactions` | `payments` | Merchant order payment records (`business_transaction_id` unique, `order_id` unique, `amount`, `currency`, `payment_status`, `transaction_date`, `import_batch`) |
| `gateway_transactions` | `payments` | Payment gateway transaction records (`gateway_transaction_id` unique, `order_id` unique, `amount`, `currency`, `payment_status`, `transaction_date`, `import_batch`) |
| `bank_settlements` | `payments` | Bank payout batch headers (`settlement_reference` unique, `settlement_date`, `currency`, `gross_amount`, `fee_amount`, `refund_amount`, `adjustment_amount`, `net_amount`, `import_batch`) |
| `bank_settlement_items` | `payments` | Per-order payout allocations linking `settlement` and `gateway_transaction` (`item_amount`, CSV `row_number >= 2`) |
| `reconciliation_runs` | `reconciliation` | Historical execution headers (`run_status`, `scope_hash`, `snapshot_scope` JSON, `is_rerun`, `has_partial_bank_import`, aggregate counts) |
| `reconciliation_results` | `reconciliation` | Historical per-order and per-settlement outcomes, decimal variance metrics, `mismatch_reasons` JSON list, and exception workflow state |

### Key Database-Level Constraints & Indexes

- **`business_transactions` & `gateway_transactions`:**
  - Unique constraints on `order_id` and source transaction ID (`business_transaction_id` / `gateway_transaction_id`).
  - PostgreSQL `CheckConstraint`s enforcing `amount > 0.00`, `currency IN ('INR', 'USD')`, `payment_status IN ('SUCCESS', 'FAILED', 'PENDING')`, and non-empty `order_id` / transaction ID strings (`payments_bus_txn_*` and `payments_gw_txn_*`).
  - Composite indexes on `(currency, payment_status)` and `(import_batch, payment_status)`.
- **`bank_settlements`:**
  - Unique constraint on `settlement_reference`.
  - Check constraints enforcing `currency IN ('INR', 'USD')`, non-empty `settlement_reference`, `gross_amount > 0.00`, `fee_amount >= 0.00`, `refund_amount >= 0.00`, and exact net formula invariance:
    `net_amount = gross_amount - fee_amount - refund_amount + adjustment_amount` (`payments_bank_settle_*`).
  - Composite indexes on `(currency, settlement_date)` and `(import_batch, currency)`.
- **`bank_settlement_items`:**
  - Unique constraint `payments_bank_item_unique_settle_gw` on `(settlement, gateway_transaction)`.
  - Check constraints `payments_bank_item_pos_amount` (`item_amount > 0.00`) and `payments_bank_item_valid_row_num` (`row_number >= 2`).
- **`on_delete=models.PROTECT` Foreign Keys:** Used across source records, settlements, batches, actors, and reconciliation results to prevent cascading deletion of financial audit trails.

---

## 4. Data Ingestion Architecture

### 4.1 Business & Gateway Ingestion (JSON API)

- **Transport & Parsing:** Handled via `POST /api/payments/business-transactions/` and `POST /api/payments/gateway-transactions/` using `DecimalSafeJSONParser`, which intercepts raw JSON numeric tokens (`parse_float` / float rejection) so monetary amounts are parsed as exact decimal strings/integers without IEEE-754 binary floating-point drift.
- **Validation & Persistence:**
  - Strict field validation for identifiers, positive monetary `Decimal(max_digits=12, decimal_places=2)`, case-sensitive currency (`INR` or `USD`), `payment_status` (`SUCCESS`, `FAILED`, `PENDING`), and timezone-aware `transaction_date`.
  - Duplicate `order_id` or `business_transaction_id` / `gateway_transaction_id` returns HTTP `409 Conflict` and records duplicate rejection audit logs (`BUSINESS_TRANSACTION_DUPLICATE_REJECTED` / `GATEWAY_TRANSACTION_DUPLICATE_REJECTED`) tracked by import summary reporting.

### 4.2 Asynchronous CSV Ingestion (`BUSINESS`, `GATEWAY`, `BANK`)

- **Enqueue Endpoints (`202 Accepted`):** `POST /api/imports/business-transactions/`, `POST /api/imports/gateway-transactions/`, and `POST /api/imports/bank-settlements/` accept multipart CSV uploads (`max 10 MB`), validate file metadata, UTF-8/BOM encoding incrementally (`64 KB` chunks), required CSV headers, and at least one data row via `validate_csv_upload_stream()` and `iter_csv_structure()`.
- **Admission Control & Staging:** Under a PostgreSQL transaction advisory lock (`pg_advisory_xact_lock`), `enqueue_csv_import()` enforces per-user (`IMPORT_USER_ACTIVE_LIMIT=5` -> `429`), global active (`IMPORT_GLOBAL_ACTIVE_LIMIT=25` -> `503`), and total staged `BYTEA` caps (`IMPORT_MAX_STAGED_STORAGE_BYTES=250 MiB` -> `503`), rejects active/completed duplicates (`409 Conflict`), and atomically stages `ImportBatch(QUEUED)`, `ImportStagedFile`, and `ImportJob(QUEUED)`.
- **Background Worker Execution (`python manage.py run_import_worker`):**
  - Requires English PostgreSQL `lc_messages` (`C`/`POSIX`/`en_*`/`English*`) at startup for fail-closed `SQLSTATE 57014` timeout classification.
  - Claims eligible jobs via `SELECT ... FOR UPDATE SKIP LOCKED` (`ImportJob -> ImportBatch(NOWAIT)`), verifies staged payload SHA-256 & byte length, maintains a secondary autocommit heartbeat/lease-renewal & fencing thread (`JobExecutionLeaseGuard`) plus primary keepalive pings, and executes streaming bounded parse chunks (`5,000` rows) and bulk DB/audit inserts (`1,000` rows) inside atomic transaction C.
  - Transient connection (`08*`/`57P01-03`), `statement_timeout` (`57014`), deadlock (`40P01`), and `55P03` errors are inspected conservatively—including checking ambiguous commits prior to retry scheduling—while expired leases and terminal staged payloads are swept periodically by `recover_expired_import_leases()` and `cleanup_staged_import_files()`.
  - Operational visibility is exposed read-only via `GET /api/imports/worker-health/` (`IsAdminOrFinanceRole`) and uploader-scoped `GET /api/imports/jobs/` and `GET /api/imports/batches/<id>/status/`.

---

## 5. Immutability, Monetary Precision & Currency Isolation

### Source Immutability (`ImmutableSourceModelMixin`)

`BusinessTransaction`, `GatewayTransaction`, `BankSettlement`, and `BankSettlementItem` inherit `ImmutableSourceModelMixin` and use `ImmutableSourceManager` / `ImmutableSourceQuerySet`:

- **ORM Creation-Only Protection:** Initial inserts (`_state.adding=True`) succeed; any subsequent `.save()`, `.save(update_fields=...)`, `.save(force_update=True)`, `.delete()`, queryset `.update()`, or `bulk_create(update_conflicts=True)` raises `ImmutableSourceRecordError`.
- **Scope Boundary:** As documented on `ImmutableSourceModelMixin`, this immutability is enforced at the Django ORM model/queryset layer; raw SQL or direct database access outside the ORM bypasses it.

### Exact Monetary Arithmetic & Currency Separation

- **`MonetaryDecimalField`:** Stores exact fixed-point `NUMERIC(12, 2)` columns (`max_digits=12, decimal_places=2`).
- **Strict `INR` / `USD` Isolation:**
  - Cross-currency comparisons are treated as explicit reconciliation exceptions (`CURRENCY_MISMATCH` in Stage 1, `SETTLEMENT_CURRENCY_MISMATCH` in Stage 2) with `stage*_amount_difference = None` rather than converting FX rates.
  - Endpoints never mix currencies into a single total: list filters (`reconciliation/results/`, `exceptions/`) explicitly reject ambiguous `?currency=` with `400 Bad Request` and require `?business_currency=`, `?gateway_currency=`, or `?settlement_currency=`; `/api/reports/financial-summary/` outputs separate `INR` and `USD` blocks under `source_totals.currencies` and `reconciliation_differences.currencies`.

---

## 6. Two-Stage Reconciliation Engine

Every `POST /api/reconciliation/runs/` executes deterministically across all eligible source records inside a locked critical section:

1. **Advisory Serialization (`apps/reconciliation/locking.py`):**
   - Validates PostgreSQL vendor, non-atomic `autocommit=True` entry, clean rollback state (`needs_rollback=False`), and socket usability (`is_usable()`), then acquires a **PostgreSQL session-level advisory lock** (`SELECT pg_try_advisory_lock(6042026001)`) outside any transaction snapshot using bounded polling (`DEFAULT_RECONCILIATION_LOCK_TIMEOUT_MS = 5000` ms, `LOCK_POLL_INTERVAL_SECONDS = 0.025` s). Concurrent conflicting triggers fail fast (`409 Conflict` on lock timeout or when another `RUNNING` run already exists).
   - Releases the session lock in a `finally` cleanup (`_release_advisory_lock_or_close`) via `pg_advisory_unlock`, closing the underlying DB connection whenever an unsafe transaction state or unlock error occurs so PostgreSQL drops the session lock immediately (including under `CONN_MAX_AGE=60`).
   - **Direct / Session-Affine Connection Requirement:** Because session-level advisory locks are pinned to a single backend PostgreSQL session across statements and polling/cleanup cycles, **PostgreSQL transaction-pooling connections are incompatible** with this lock implementation. `config/database.py` explicitly rejects Neon hostnames containing `-pooler.`, but does **not** automatically detect transaction-pooling endpoints from every PostgreSQL provider; pooled endpoints from other providers must be excluded through deployment configuration and manually verified before use.
2. **Frozen Snapshot Scope & Deduplication (`apps/reconciliation/snapshot.py`):**
   - Collects eligible `BusinessTransaction`, `GatewayTransaction`, `BankSettlement`, `BankSettlementItem`, and linked `ImportBatch` IDs into a frozen 7-list `snapshot_scope` JSON payload and computes a deterministic `scope_hash`.
   - Rejects an empty scope (`400 Bad Request`).
   - If the exact `scope_hash` has already been executed and `confirm_rerun` is `false` (default), rejects with `409 Conflict`. Setting `{"confirm_rerun": true}` marks `is_rerun=True` and executes a new historical run.
   - Detects any eligible `BUSINESS`, `GATEWAY`, or `BANK` batch in scope that completed with `failed_records > 0`, emitting deterministic per-batch warnings into `partial_import_warnings` (preserving the exact historical Bank string format and using a detailed counter/status format for Business and Gateway). Tracks in-memory `has_partial_business_import` and `has_partial_gateway_import` flags on `ReconciliationSnapshot` while keeping persisted `has_partial_bank_import` and `has_partial_bank_import_warning` strictly `BANK`-specific.
3. **Stage 1 & Stage 2 Matching (`apps/reconciliation/matching.py`):**
   - **Order-level records (`ORDER_TRANSACTION`):**
     - **Stage 1 (Payment):** Matches `BusinessTransaction` to `GatewayTransaction` by `order_id`. Evaluates `MATCHED`, `MISSING_IN_BUSINESS`, `MISSING_IN_GATEWAY`, `CURRENCY_MISMATCH`, `AMOUNT_MISMATCH` (recording exact `stage1_amount_difference`), and `STATUS_MISMATCH`. When a participating `BUSINESS` or `GATEWAY` batch is partial, `MISSING_IN_BUSINESS` / `MISSING_IN_GATEWAY` records receive a conditional advisory explanation in `mismatch_reasons` without altering `payment_match_status` or `review_status` (`OPEN`).
     - **Stage 2 Order Settlement:** Compares matched `GatewayTransaction` against `BankSettlementItem` / `BankSettlement` (`INCLUDED` vs. `MISSING_FROM_SETTLEMENT`, `SETTLEMENT_AMOUNT_MISMATCH`, `SETTLEMENT_CURRENCY_MISMATCH`, or `NOT_CHECKED` when Stage 1 cannot feed Stage 2 cleanly).
   - **Settlement Header Records (`SETTLEMENT_GROSS`):**
     - Compares each `BankSettlement.gross_amount` against the sum of same-currency `BankSettlementItem.item_amount` rows for that settlement (`INCLUDED` vs. `SETTLEMENT_AMOUNT_MISMATCH` / `SETTLEMENT_CURRENCY_MISMATCH`), recording `stage2_amount_difference`.
4. **Historical Result Preservation:**
   - Each run writes new `ReconciliationResult` rows scoped to `reconciliation_run`. Historical runs, their warning metadata, and their exception review states are immutable snapshots and are never backfilled or overwritten by later reruns, so financial difference reports explicitly operate on a single run (`scope_mode`: `explicit_run_snapshot` / `latest_completed_run`) rather than summing across reruns.

---

## 7. Exception Review Workflow & Audit Logging

Any `ReconciliationResult` whose `review_status != 'NOT_REQUIRED'` appears in the `/api/exceptions/` workflow:

```mermaid
stateDiagram-v2
    [*] --> OPEN : Mismatch detected in COMPLETED run
    OPEN --> INVESTIGATING : "POST /api/exceptions/{id}/investigate/"
    INVESTIGATING --> INVESTIGATING : "PATCH /api/exceptions/{id}/notes/"
    INVESTIGATING --> RESOLVED : "POST /api/exceptions/{id}/resolve/"
    RESOLVED --> OPEN : "POST /api/exceptions/{id}/reopen/"
```

- **Row-Level Locking:** Every mutation (`investigate`, `notes`, `resolve`, `reopen`) enters `transaction.atomic()`, executes `SET LOCAL lock_timeout = '<EXCEPTION_LOCK_TIMEOUT_MS>ms'`, and locks the target row via `select_for_update(of=("self",))`. PostgreSQL lock contention (`SQLSTATE 55P03`) maps to HTTP `409 Conflict` via `ExceptionWorkflowConflictError`.
- **Invariants Enforced Inside Lock:** Parent `ReconciliationRun.run_status` must be `'COMPLETED'`, `review_status` cannot be `'NOT_REQUIRED'`, and `review_status` must match the expected state for the transition (`409 Conflict` otherwise).
- **Mandatory Append-Only Audit Trail:** Prior to saving, a 9-field pre-mutation workflow snapshot (`investigation_notes`, `investigated_by_id`, `investigated_at`, `resolution_notes`, `resolved_by_id`, `resolved_at`, `reopen_reason`, `reopened_by_id`, `reopened_at`) and transition metadata are written to `audit_logs` in the same transaction.

---

## 8. Concurrency, Throttling & Stale Recovery Architecture

- **User Update Concurrency:** User updates (`PATCH /api/users/<id>/`) and status toggles (`activate`/`deactivate`) use `select_for_update()` inside transactions with audit logging in the same transaction; unique violation handling (`SQLSTATE 23505`) checks exact constraint names outside `transaction.atomic()`. Deactivation revokes active DRF tokens immediately.
- **Stale Admin Recovery (`mark-failed`):**
  - `POST /api/imports/batches/<id>/mark-failed/` (`IsAdminRole`): acquires a `FOR UPDATE` lock with bounded `IMPORT_LOCK_TIMEOUT_MS` (`3000` ms default), verifies `PROCESSING` status, minimum batch age `STALE_IMPORT_AGE_MINUTES` (`5` min default), and **zero linked financial records**, then transitions the batch to `FAILED` with audit attribution. Active locks (`55P03`), non-`PROCESSING` batches, or linked records return `409 Conflict`.
  - `POST /api/reconciliation/runs/<id>/mark-failed/` (`IsAdminRole`): acquires `FOR UPDATE OF self` with bounded `RECONCILIATION_RECOVERY_LOCK_TIMEOUT_MS`, verifies `RUNNING` status, minimum run age `STALE_RECONCILIATION_AGE_MINUTES`, and **zero persisted `ReconciliationResult` rows**, then marks the run `FAILED` and logs `RECONCILIATION_RUN_FAILED`.
- **Rate Limiting & Cache Boundary:**
  - DRF throttling enforces `anon`, `user`, and `login` (`ScopedRateThrottle`) rates configured in `config/settings.py` using Django's `LocMemCache` (`MAX_ENTRIES=10000`).
  - Because `LocMemCache` stores counters in process memory rather than PostgreSQL or Redis, multi-worker deployments would split rate-limit buckets across processes; see [Deployment Checklist](deployment_checklist.md) for the required single-worker constraint.
