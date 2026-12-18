# API Documentation

Complete HTTP API reference for the **Automated Payment Reconciliation System**, covering all **43 active non-admin URL routes (48 HTTP route/method operations)** across 8 API groups.

Related docs: [README](../README.md) | [System Architecture](architecture.md) | [Deployment Checklist](deployment_checklist.md)

---

## Global API Conventions

### Authentication & Authorization

- **Token Auth (primary):** Obtain a token via `POST /api/auth/login/` and send it on subsequent requests:
  ```http
  Authorization: Token <token_key>
  ```
- **Session Auth:** `SessionAuthentication` is enabled alongside `TokenAuthentication`.
- **Role Permissions:**
  - `AllowAny`: `GET /api/health/`, `GET /api/health/ready/`, `POST /api/auth/login/`.
  - `IsAuthenticated` (any active authenticated user): `POST /api/auth/logout/`, `GET /api/auth/me/`.
  - `IsAdminRole` (active user with `role == "ADMIN"`): `/api/users/*`, `POST /api/imports/batches/<id>/mark-failed/`, `POST /api/reconciliation/runs/<id>/mark-failed/`.
  - `IsAdminOrFinanceRole` (active user with `role IN ("ADMIN", "FINANCE")`): `/api/imports/*` (except `mark-failed`), `/api/payments/*`, `/api/reconciliation/*` (except `mark-failed`), `/api/exceptions/*`, `/api/reports/*`.

### Throttling, Pagination & Renderers

- **Throttling:** Configured via DRF `AnonRateThrottle`, `UserRateThrottle`, and `ScopedRateThrottle` (`login` scope on `/api/auth/login/`). `GET /api/health/` is unthrottled. Default env rates: `anon=60/minute`, `user=600/minute`, `login=10/minute`.
- **Pagination:** List endpoints use `PageNumberPagination` with `PAGE_SIZE = 50` returning `{"count", "next", "previous", "results": [...]}`.
- **Report Endpoints:** `/api/reports/*` return unpaginated JSON summary objects.
- **Renderer:** When `DJANGO_DEBUG=False`, only `JSONRenderer` is active (Browsable API disabled).
- **Decimal Safety:** Payment ingestion, reconciliation trigger, and exception mutation views use `DecimalSafeJSONParser`, which rejects JSON float literals so monetary strings/numbers preserve exact 2-decimal fixed-point arithmetic.

### Strict Query Parameter Validation

All parameterized `GET` endpoints enforce an explicit allowlist of query parameter keys:
- **Unknown query parameters** are rejected with `400 Bad Request` (`{"detail": "Unsupported query parameter(s): ..."}` or validation errors).
- **Ambiguous `?currency=`** is explicitly rejected with `400 Bad Request` on `/api/reconciliation/results/` and `/api/exceptions/` — callers must specify `?business_currency=`, `?gateway_currency=`, or `?settlement_currency=`.

### Common HTTP Error Codes

| Status | Meaning |
|---|---|
| `400 Bad Request` | Validation failure, invalid date/decimal/choice filter, unexpected query parameter, JSON float rejection, or empty reconciliation scope |
| `401 Unauthorized` | Missing/invalid credentials or inactive account |
| `403 Forbidden` | Authenticated user lacks required `ADMIN` or `FINANCE` role |
| `404 Not Found` | Resource ID, `order_id`, or `ReconciliationRun` does not exist (or `NOT_REQUIRED` row accessed under `/api/exceptions/`) |
| `405 Method Not Allowed` | Disallowed HTTP verb (e.g., `POST /api/health/`, `PATCH`/`DELETE` on immutable transactions) |
| `409 Conflict` | Duplicate transaction/settlement/upload, duplicate reconciliation `scope_hash` without `confirm_rerun=true`, invalid state transition, or PostgreSQL lock timeout (`SQLSTATE 55P03`) |
| `429 Too Many Requests` | DRF throttle rate exceeded |

---

## 1. Health & Readiness Endpoints (`2` routes)

### `GET /api/health/`
- **Auth / Throttle:** `AllowAny`, unthrottled (does not query the database).
- **Response (`200 OK`):**
  ```json
  {
    "status": "ok",
    "service": "payment_reconciliation",
    "version": "v1"
  }
  ```

### `GET /api/health/ready/`
- **Auth / Throttle:** `AllowAny`, unthrottled. Executes a read-only `SELECT 1` database check without exposing internal credentials or hostnames.
- **Responses:**
  - `200 OK`: `{"status": "ok", "database": "ok"}`
  - `503 Service Unavailable`: `{"status": "error", "database": "unavailable"}`

---

## 2. Authentication Endpoints (`3` routes)

### `POST /api/auth/login/`
- **Auth / Throttle:** `AllowAny`, `throttle_scope = "login"`.
- **Request JSON:** `{"username": "...", "password": "..."}`
- **Responses:**
  - `200 OK`: `{"token": "<key>", "user": {"id", "username", "email", "first_name", "last_name", "role", "is_active", "created_at", "updated_at"}}`
  - `400 Bad Request` / `401 Unauthorized` on invalid/inactive credentials.

### `POST /api/auth/logout/`
- **Auth:** `IsAuthenticated`
- **Action:** Deletes the caller's DRF auth token and writes an audit event.
- **Response (`200 OK`):**
  ```json
  {"detail": "Successfully logged out."}
  ```

### `GET /api/auth/me/`
- **Auth:** `IsAuthenticated`
- **Response (`200 OK`):** Current user profile object (`id`, `username`, `email`, `first_name`, `last_name`, `role`, `is_active`, `created_at`, `updated_at`).

---

## 3. User Management Endpoints (`4` routes / `6` operations)

All routes under `/api/users/` require **`IsAdminRole`**.

| Method & Path | Query Params (Allowlist) / Request Body | Response & Notes |
|---|---|---|
| `GET /api/users/` | `page`, `role` (`ADMIN`\|`FINANCE`), `is_active` (`true`\|`false`\|`1`\|`0`) | Paginated user list (`200 OK`) |
| `POST /api/users/` | `username`, `email`, `password`, optional `first_name`, `last_name` | Creates active `FINANCE` user (`201 Created`). Rejects `role`, `is_staff`, `is_superuser`, `is_active`; duplicate username/email -> `400`/`409` |
| `GET /api/users/<id>/` | — | Single user profile (`200 OK`, `404` if missing) |
| `PATCH /api/users/<id>/` | Partial update allowing `email`, `first_name`, `last_name` | Updates fields under row lock (`200 OK`); no-op updates avoid duplicate audit logs |
| `POST /api/users/<id>/activate/` | Empty / no body required | Sets `is_active=true` with audit log (`200 OK`) |
| `POST /api/users/<id>/deactivate/` | Empty / no body required | Sets `is_active=false`, deletes auth tokens (`200 OK`); blocks self-deactivation (`400 Bad Request`) |

---

## 4. Asynchronous CSV Import, Job, Queue & Recovery Endpoints (`11` routes)

| Method & Path | Auth | Query Allowlist / Payload | Behavior & Status Codes |
|---|---|---|---|
| `GET /api/imports/batches/` | `IsAdminOrFinanceRole` | `page`, `source_type` (`BUSINESS`\|`GATEWAY`\|`BANK`), `import_status` (`QUEUED`\|`PROCESSING`\|`COMPLETED`\|`FAILED`) | Paginated `ImportBatch` list (`200 OK`) |
| `GET /api/imports/batches/<id>/` | `IsAdminOrFinanceRole` | — | `ImportBatch` detail (`200 OK`, `404` if missing) |
| `GET /api/imports/batches/<id>/results/` | `IsAdminOrFinanceRole` | — | Structured batch summary + bounded `error_summary` (up to `20` details) (`200 OK`) |
| `GET /api/imports/batches/<id>/status/` | `IsAdminOrFinanceRole` | — | Caller-scoped (`uploaded_by=request.user`) asynchronous `ImportJob` status & progress for batch `<id>` (`200 OK`, `404` if missing/not owned) |
| `POST /api/imports/batches/<id>/mark-failed/` | `IsAdminRole` | JSON optional `{"reason": "..."}` (max `500` chars) | Admin stale recovery: transitions stale `PROCESSING` (or stale async `QUEUED`) batch (`age >= STALE_IMPORT_AGE_MINUTES`, no active worker lease, `0` linked financial records) to `FAILED` and fences any associated `ImportJob` (`200 OK`, `400` if not stale, `409` if active lease/linked records/locked) |
| `GET /api/imports/jobs/` | `IsAdminOrFinanceRole` | `page`, `status` (`QUEUED`\|`PROCESSING`\|`COMPLETED`\|`FAILED`), `source_type` (`BUSINESS`\|`GATEWAY`\|`BANK`) | Paginated caller-scoped `ImportJob` list (`200 OK`) |
| `GET /api/imports/jobs/<id>/` | `IsAdminOrFinanceRole` | — | Caller-scoped `ImportJob` detail (`200 OK`, `404` if missing/not owned) |
| `GET /api/imports/worker-health/` | `IsAdminOrFinanceRole` | — (strict empty allowlist) | Operational queue & worker-liveness telemetry (`status`, `worker_liveness` in `active`\|`idle`\|`stalled`, `queued_jobs`, `claimable_queued_jobs`, `processing_jobs`, `active_leased_jobs`, `recent_heartbeat_jobs`, `active_db_backends`, `failed_jobs`, `completed_jobs`, `expired_leases`, `oldest_queued_job_age_seconds`, `oldest_claimable_job_age_seconds`, `staged_files_count`, `staged_storage_bytes`, `expired_staged_files`, `lease_seconds`) without exposing tokens, worker IDs, filenames, or payloads (`200 OK`) |
| `POST /api/imports/business-transactions/` | `IsAdminOrFinanceRole` | Multipart form field `file` (`.csv`, max `10 MB`, UTF-8/UTF-8-BOM) | Validates CSV headers and non-empty data row, stages payload, and enqueues async `ImportBatch` + `ImportJob` (`202 Accepted` with `Location` header, `batch_id`, `job_id`, `status_url`, `batch_status_url`). Duplicate active/completed file hash -> `409 Conflict` (`IMPORT_DUPLICATE_REJECTED`). Per-user active quota exceeded -> `429` (`Retry-After`). Global active jobs or staged storage quota exceeded -> `503` (`Retry-After`). |
| `POST /api/imports/gateway-transactions/` | `IsAdminOrFinanceRole` | Multipart form field `file` (`.csv`, max `10 MB`, UTF-8/UTF-8-BOM) | Asynchronous Gateway transaction CSV ingestion (`202 Accepted`, same admission quota & duplicate rules) |
| `POST /api/imports/bank-settlements/` | `IsAdminOrFinanceRole` | Multipart form field `file` (`.csv`, max `10 MB`, UTF-8/UTF-8-BOM) | Asynchronous Bank settlement CSV ingestion (`202 Accepted`, same admission quota & duplicate rules); background worker persists `BankSettlement` & `BankSettlementItem` records atomically per settlement group and marks batch `COMPLETED` (with partial row error summary up to `20`) or `FAILED` if `0` rows succeed. |

### Worker-Health Monitoring Limitations (`GET /api/imports/worker-health/`)

- `worker_liveness == "idle"` indicates that the queue is inactive (no jobs are currently `PROCESSING` or stalled). It does **not** prove that a `run_import_worker` daemon process is running.
- `worker_liveness == "active"` indicates that non-expired worker leases exist (`lease_expires_at > now`). It does **not** guarantee that the worker process is currently alive; a crashed worker may remain indistinguishable from an active worker until its lease expires (`lease_seconds`), even when `active_db_backends` is checked as supplemental telemetry.
- Confirming that an idle worker daemon is actually running requires external process-supervisor monitoring (`systemd`, container orchestrator health/restart checks, or managed worker status).

### Required CSV Headers

- **Business CSV (`BUSINESS`):** `business_transaction_id`, `order_id`, `amount`, `currency`, `payment_status`, `transaction_date`.
- **Gateway CSV (`GATEWAY`):** `gateway_transaction_id`, `order_id`, `amount`, `currency`, `payment_status`, `transaction_date`.
- **Bank Settlement CSV (`BANK`):** `settlement_reference`, `settlement_date`, `currency`, `gross_amount`, `fee_amount`, `refund_amount`, `adjustment_amount`, `net_amount`, `gateway_transaction_id`, `item_amount`.
  - `settlement_date`: `YYYY-MM-DD` date.
  - `currency`: case-sensitive `"INR"` or `"USD"`.
  - Formula invariant: `net_amount = gross_amount - fee_amount - refund_amount + adjustment_amount`.
  - Each `gateway_transaction_id` must resolve to an existing `GatewayTransaction` without violating `(settlement, gateway_transaction)` uniqueness.

---

## 5. Payment & Settlement Inspection Endpoints (`8` routes / `10` operations)

All `/api/payments/*` routes require **`IsAdminOrFinanceRole`**. Transaction and settlement records are **immutable** (`PATCH`, `PUT`, `DELETE` return `405 Method Not Allowed`).

| Method & Path | Query Allowlist / Request Payload | Key Rules & Status Codes |
|---|---|---|
| `GET /api/payments/business-transactions/` | `page`, `order_id`, `business_transaction_id`, `currency` (`INR`\|`USD`), `payment_status` (`SUCCESS`\|`FAILED`\|`PENDING`), `import_batch`, `date_from` (aware ISO-8601), `date_to` (aware ISO-8601) | Paginated `BusinessTransaction` list (`200 OK`) |
| `POST /api/payments/business-transactions/` | JSON (`DecimalSafeJSONParser`): `business_transaction_id`, `order_id`, `amount`, `currency`, `payment_status`, `transaction_date`, optional/nullable `import_batch_id` | Creates immutable `BusinessTransaction` (`201 Created`). Duplicate `order_id` or `business_transaction_id` -> `409 Conflict` + duplicate audit event |
| `GET /api/payments/business-transactions/<id>/` | — | Single `BusinessTransaction` (`200 OK`, `404` if missing) |
| `GET /api/payments/gateway-transactions/` | `page`, `order_id`, `gateway_transaction_id`, `currency`, `payment_status`, `import_batch`, `date_from` (aware ISO-8601), `date_to` (aware ISO-8601) | Paginated `GatewayTransaction` list (`200 OK`) |
| `POST /api/payments/gateway-transactions/` | JSON (`DecimalSafeJSONParser`): `gateway_transaction_id`, `order_id`, `amount`, `currency`, `payment_status`, `transaction_date`, optional/nullable `import_batch_id` | Creates immutable `GatewayTransaction` (`201 Created`). Duplicate `order_id` or `gateway_transaction_id` -> `409 Conflict` + duplicate audit event |
| `GET /api/payments/gateway-transactions/<id>/` | — | Single `GatewayTransaction` (`200 OK`, `404` if missing) |
| `GET /api/payments/orders/` | `order_id` (required) | Paired lookup returning `order_id`, `business_transaction`, `gateway_transaction` (`200 OK`, `400` if `order_id` missing/blank, `404` if neither record exists) |
| `GET /api/payments/settlements/` | `page`, `settlement_reference`, `currency`, `settlement_date` (`YYYY-MM-DD`), `date_from` (`YYYY-MM-DD`), `date_to` (`YYYY-MM-DD`), `import_batch` | Paginated `BankSettlement` headers (`200 OK`) |
| `GET /api/payments/settlements/<id>/` | — | Single `BankSettlement` with nested `items` (`200 OK`, `404` if missing) |
| `GET /api/payments/settlement-items/` | `page`, `settlement_reference`, `gateway_transaction_id`, `currency`, `settlement_date` (`YYYY-MM-DD`), `date_from` (`YYYY-MM-DD`), `date_to` (`YYYY-MM-DD`), `import_batch` | Paginated `BankSettlementItem` records (`200 OK`) |

---

## 6. Reconciliation Endpoints (`5` routes / `6` operations)

### `GET /api/reconciliation/runs/`
- **Auth:** `IsAdminOrFinanceRole`
- **Query Allowlist:** `run_status`, `is_rerun`, `page`.
- **Response (`200 OK`):** Paginated list of `ReconciliationRun` summaries (`id`, `run_status`, `scope_hash`, `is_rerun`, `has_partial_bank_import`, `partial_import_warnings`, `total_records`, `matched_count`, `mismatched_count`, `business_batch_count`, `gateway_batch_count`, `bank_batch_count`, `error_message`, `triggered_by`, `started_at`, `completed_at`).
- **Partial-Import Warning Semantics:**
  - `partial_import_warnings` (`list[str]`) emits one deterministic entry per eligible `COMPLETED` partial batch (`failed_records > 0`) across `BUSINESS`, `GATEWAY`, and `BANK` imports in ascending batch ID order:
    - **Business / Gateway:** `"{Business|Gateway} import batch #<id> (<SOURCE_TYPE>, file '<file_name>', status=COMPLETED) completed with <successful_records> succeeded, <failed_records> failed, <total_records> total row(s)."`
    - **Bank (preserved format):** `"Bank import batch #<id> ('<file_name>') completed with <failed_records> failed row(s)."`
  - `has_partial_bank_import` remains strictly `BANK`-specific (`true` only when at least one participating `BANK` batch had `failed_records > 0`; likewise `runs.partial_import_runs` in `/api/reports/reconciliation-summary/` reflects `has_partial_bank_import`).
  - Historical `ReconciliationRun` and `ReconciliationResult` rows are immutable snapshots and are not backfilled retroactively.

### `POST /api/reconciliation/runs/`
- **Auth / Parser:** `IsAdminOrFinanceRole`, `DecimalSafeJSONParser`.
- **Request JSON:** `{"confirm_rerun": false}` (strict boolean; `confirm_rerun` optional defaulting to `false`; unexpected keys rejected with `400`).
- **Responses:**
  - `201 Created`: Run completed (`ReconciliationRunDetailSerializer`, including 7-list `snapshot_scope`).
  - `400 Bad Request`: Empty eligible scope or invalid body.
  - `409 Conflict`: Concurrent `RUNNING` run / advisory lock active, OR duplicate `scope_hash` when `confirm_rerun=false`.

### `GET /api/reconciliation/runs/<id>/`
- **Auth:** `IsAdminOrFinanceRole`
- **Response (`200 OK`):** `ReconciliationRunDetailSerializer` (`404` if missing).

### `POST /api/reconciliation/runs/<id>/mark-failed/`
- **Auth:** `IsAdminRole`
- **Request JSON:** Optional `{"reason": "..."}` (max `500` chars).
- **Responses:** Transitions stale `RUNNING` run (age >= `STALE_RECONCILIATION_AGE_MINUTES`, `0` persisted `ReconciliationResult` rows) to `FAILED` and logs `RECONCILIATION_RUN_FAILED` (`200 OK`); `400` if not stale; `404` if missing; `409` if non-`RUNNING`, results exist, or PostgreSQL lock timeout (`55P03`).

### `GET /api/reconciliation/results/`
- **Auth:** `IsAdminOrFinanceRole`
- **Query Allowlist (`11` params):**
  `page`, `reconciliation_run`, `record_type`, `payment_match_status`, `settlement_match_status`, `review_status`, `order_id`, `business_currency`, `gateway_currency`, `settlement_currency`, `has_partial_bank_import_warning`.
- **Notes:** Rejects ambiguous `?currency=` with `400 Bad Request`. Currency filters accept `"INR"`, `"USD"`, or `"NULL"` (for `IS NULL`). For `ORDER_TRANSACTION` records, partial `BUSINESS` / `GATEWAY` batches append a conditional advisory note to `mismatch_reasons` on `MISSING_IN_BUSINESS` / `MISSING_IN_GATEWAY` without changing `payment_match_status` or `review_status` (`OPEN`). The `has_partial_bank_import_warning` boolean field and query parameter (on both `/api/reconciliation/results/` and `/api/exceptions/`) retain their strictly `BANK`-specific Stage 2 (`MISSING_FROM_SETTLEMENT`) and `SETTLEMENT_GROSS` semantics.

### `GET /api/reconciliation/results/<id>/`
- **Auth:** `IsAdminOrFinanceRole`
- **Response (`200 OK`):** Full result detail including snapshot-scoped `settlement_items` (`404` if missing).

---

## 7. Exception Workflow Endpoints (`6` routes)

All `/api/exceptions/*` routes require **`IsAdminOrFinanceRole`**. Records with `review_status == "NOT_REQUIRED"` are excluded from queries and return `404 Not Found` on detail/action routes.

### `GET /api/exceptions/`
- **Query Allowlist (`16` params):**
  `page`, `reconciliation_run`, `review_status` (exception statuses: `OPEN`, `INVESTIGATING`, `RESOLVED`), `record_type`, `payment_match_status`, `settlement_match_status`, `comparison_stage` (`PAYMENT`\|`SETTLEMENT`), `has_partial_bank_import_warning`, `business_currency`, `gateway_currency`, `settlement_currency`, `mismatch_reason` (exact JSONB array membership, non-blank), `order_id`, `transaction_id` (exact match across business/gateway/settlement reference), `investigated_by`, `resolved_by`.
- **Rejects:** `?currency=` (`400 Bad Request`) and unknown query parameters (`400 Bad Request`).

### `GET /api/exceptions/<id>/`
- **Response (`200 OK`):** Full exception detail plus chronological `audit_history` array from `audit_logs`.

### Workflow Transitions (`POST` / `PATCH`, `DecimalSafeJSONParser`)

| Endpoint | Required Transition | Request Body & Validation |
|---|---|---|
| `POST /api/exceptions/<id>/investigate/` | `OPEN` -> `INVESTIGATING` | Optional `{"investigation_notes": "..."}` (string, max `2000` chars, control chars rejected) |
| `PATCH /api/exceptions/<id>/notes/` | `INVESTIGATING` -> `INVESTIGATING` | Required non-blank `{"investigation_notes": "..."}` (max `2000` chars) |
| `POST /api/exceptions/<id>/resolve/` | `INVESTIGATING` -> `RESOLVED` | Required non-blank `{"resolution_notes": "..."}` (max `2000` chars) |
| `POST /api/exceptions/<id>/reopen/` | `RESOLVED` -> `OPEN` | Required non-blank `{"reopen_reason": "..."}` (max `2000` chars) |

All four transition endpoints return the updated exception detail payload + refreshed `audit_history` (`200 OK`). Parent run not `COMPLETED`, wrong `review_status`, `NOT_REQUIRED`, or row-lock contention (`55P03`) all return `409 Conflict`.

---

## 8. Reporting Endpoints (`4` routes)

All `/api/reports/*` routes require **`IsAdminOrFinanceRole`**, enforce strict query parameter allowlists, parse `date_from`/`date_to` as `YYYY-MM-DD` dates in `Asia/Kolkata` local midnight bounds (`date_from <= date_to`), and return `404` if an explicit `reconciliation_run` does not exist (`400` if non-`COMPLETED` where required).

### `GET /api/reports/reconciliation-summary/`
- **Query Allowlist:** `reconciliation_run`, `record_type`, `date_from`, `date_to`.
- **Response Keys:**
  - `filters`: `{reconciliation_run, record_type, date_from, date_to}`
  - `runs`: aggregate run status counts (`total_runs`, `completed_runs`, `running_runs`, `failed_runs`, etc.)
  - `results`: run-scoped (`scope_run_id`, `scope_run_status`, matched/mismatched breakdown counts: `missing_business_transactions`, `missing_gateway_transactions`, `missing_from_settlement`, `order_settlement_mismatches`, `clean_settlement_gross_records`, `settlement_gross_mismatches`, etc.) for explicit or latest `COMPLETED` run (or `null` if none).

### `GET /api/reports/financial-summary/`
- **Query Allowlist:** `currency` (`INR`\|`USD`), `reconciliation_run`, `import_batch`, `date_from`, `date_to`.
- **Date Filtering Semantics (`date_from`, `date_to`):**
  - Both optional parameters accept strict `YYYY-MM-DD` strings (`date_from <= date_to`) evaluated in `Asia/Kolkata` and filter **both** `source_totals` and `reconciliation_differences` (`date_from`-only, `date_to`-only, and both-bounds requests are all supported).
  - **`source_totals`:** `BusinessTransaction` and `GatewayTransaction` use `transaction_date` (`>=` `00:00:00` local `date_from`, `<` `00:00:00` local `date_to + 1 day`); `BankSettlement` and same-currency `BankSettlementItem` use inclusive `settlement_date` (`date_from <= settlement_date <= date_to`).
  - **`reconciliation_differences`:** Preserves run selection (`reconciliation_run` when supplied, otherwise the globally latest `COMPLETED` run, without filtering runs by `started_at`/`completed_at`). Filters `ORDER_TRANSACTION` differences (Stage 1 payment and Stage 2 order-settlement) using canonical transaction date `Coalesce(business_transaction.transaction_date, gateway_transaction.transaction_date)` under the local-midnight bounds (`BusinessTransaction.transaction_date` when available, otherwise `GatewayTransaction.transaction_date` for `MISSING_IN_BUSINESS`), and filters `SETTLEMENT_GROSS` differences using inclusive `bank_settlement.settlement_date`. If no results match in the requested date range, `scope_mode`, `scope_run_id`, and `scope_run_status` are preserved while all difference metrics return zero (`0` / `"0.00"`).
  - *Cross-date note:* Because an `ORDER_TRANSACTION` row with different Business and Gateway `transaction_date` days is attributed exclusively to its `BusinessTransaction.transaction_date`, a day-filtered `source_totals.gateway_transactions` may include a Gateway record whose Stage 1/Stage 2 difference appears on the earlier Business transaction day.
- **Response Keys:**
  - `filters`: `{currency, reconciliation_run, import_batch, date_from, date_to}`
  - `source_totals`: `{scope_mode ("all_source_records"|"explicit_run_snapshot"), scope_run_id, currencies: {"INR" / "USD": {business_transactions, gateway_transactions, bank_settlements (count, gross_amount, fee_amount, refund_amount, adjustment_amount, net_amount), same_currency_settlement_items}}}`
  - `reconciliation_differences`: `{scope_mode, scope_run_id, scope_run_status, currencies: {"INR" / "USD": {stage1_payment, stage2_order_settlement, stage2_settlement_gross}}}` — each stage block contains `comparable_count`, `discrepancy_count`, `excluded_currency_mismatch_count`, `net_signed_difference`, `sum_absolute_differences`.

### `GET /api/reports/exception-summary/`
- **Query Allowlist:** `reconciliation_run`, `record_type`, `review_status`, `mismatch_reason`, `date_from`, `date_to`.
- **Response Keys:**
  - `filters`: `{reconciliation_run, record_type, review_status, mismatch_reason, date_from, date_to}`
  - `scope_run_id`, `scope_run_status`
  - `totals`: `{total_exceptions, open_count, investigating_count, resolved_count, has_reopen_history_count, currently_reopened_count, audit_reopen_events_count}`
  - `resolution_statistics`: `{resolution_rate_percent, resolved_sample_count, avg_resolution_seconds, min_resolution_seconds, max_resolution_seconds}`
  - `by_mismatch_reason`: list of `{"reason": "...", "count": <int>}` sorted descending by count.

### `GET /api/reports/import-summary/`
- **Query Allowlist:** `source_type`, `import_status` (`QUEUED`\|`PROCESSING`\|`COMPLETED`\|`FAILED`), `import_batch`, `date_from`, `date_to`.
- **Response Keys:**
  - `filters`: `{source_type, import_status, import_batch, date_from, date_to}`
  - `batches`: `{total_batches, queued_batches, completed_batches, processing_batches, failed_batches, partial_batches, total_records, imported_records, rejected_records}`
  - `by_source_type`: keyed by `BUSINESS`, `GATEWAY`, `BANK` with identical batch/row count structure (`total_batches == queued_batches + processing_batches + completed_batches + failed_batches`)
  - `duplicate_rejection_events`: `{filter_applied_note, duplicate_upload_rejections, duplicate_business_transaction_rejections, duplicate_gateway_transaction_rejections}` — duplicate event counts are set to `null` with `filter_applied_note` whenever `import_batch` or `import_status` filters are supplied (because rejected duplicates do not belong to a batch ID/status).
