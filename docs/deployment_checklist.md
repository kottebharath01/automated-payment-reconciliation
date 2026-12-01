# Production Deployment Checklist

Operational and security checklist for deploying the **Automated Payment Reconciliation System** (`Django 5.2.19`, `DRF 3.18.3`, `PostgreSQL 18`).

Related docs: [README](../README.md) | [System Architecture](architecture.md) | [API Documentation](api_documentation.md)

---

## 1. Known Infrastructure & Packaging Constraints

Address these before provisioning production runtime processes:

1. **No WSGI/ASGI Server in `requirements.txt`:**
   - `requirements.txt` pins only `Django==5.2.19`, `djangorestframework==3.18.3`, `psycopg[binary]==3.3.9`, `python-dotenv==1.2.4`, and `coverage==7.17.5`.
   - Install a production WSGI or ASGI server (such as `gunicorn` or `uvicorn`) separately in your runtime environment and point it to `config.wsgi:application` or `config.asgi:application`.
2. **Single-Worker Process Requirement (`LocMemCache`):**
   - `config/settings.py` configures DRF rate limiting against `django.core.cache.backends.locmem.LocMemCache` (`LOCATION="payment-reconciliation-throttle-cache"`, `MAX_ENTRIES=10000`).
   - Because `LocMemCache` is process-local memory, multi-worker deployments isolate throttle counters per worker process. Run **1 multi-threaded worker process** (e.g., 1 process with worker threads) until `CACHES["default"]` is upgraded to a shared backend such as Redis.
3. **External Infrastructure Boundary:**
   - Cloud compute provisioning, managed PostgreSQL 18 hosting, TLS certificate issuance, DNS routing, and reverse proxy configuration are external operational responsibilities outside this repository.

---

## 2. Environment Variables Checklist (`.env.example` Template)

Configure production environment variables securely in your host/secret manager (never commit `.env` or log real secret values):

| Variable | Production Requirement | Notes |
|---|---|---|
| `DJANGO_SECRET_KEY` | Unique high-entropy random secret | Required when `DJANGO_DEBUG=False` (no insecure fallback) |
| `DJANGO_DEBUG` | `False` | Forces fail-closed security settings and `JSONRenderer` only |
| `DJANGO_ALLOWED_HOSTS` | Explicit domain(s), comma-separated | Must be non-empty when `DJANGO_DEBUG=False` (e.g. `api.example.com`) |
| `DJANGO_SECURE_SSL_REDIRECT` | `True` | Redirects plain HTTP to HTTPS (exclude or handle health probes as needed at proxy) |
| `DJANGO_SESSION_COOKIE_SECURE` | `True` | Restricts session cookie transmission to HTTPS |
| `DJANGO_CSRF_COOKIE_SECURE` | `True` | Restricts CSRF cookie transmission to HTTPS |
| `DJANGO_SECURE_PROXY_SSL_HEADER` | `HTTP_X_FORWARDED_PROTO,https` | Required when reverse proxy terminates TLS |
| `DJANGO_DRF_NUM_PROXIES` | `1` (or exact trusted proxy hop count) | Controls client IP parsing for DRF throttling |
| `DRF_THROTTLE_RATE_ANON` | `60/minute` (default in `.env.example`) | Anonymous request rate limit |
| `DRF_THROTTLE_RATE_USER` | `600/minute` (default in `.env.example`) | Authenticated user request rate limit |
| `DRF_THROTTLE_RATE_LOGIN` | `10/minute` (default in `.env.example`) | `POST /api/auth/login/` brute-force throttle |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | Production PostgreSQL 18 credentials | Dedicated least-privilege application role |
| `TIME_ZONE` | `Asia/Kolkata` | Used alongside `USE_TZ=True` for report day boundaries |
| `DJANGO_SECURE_HSTS_SECONDS` | Stage 1: `0` -> Stage 2: e.g. `31536000` | Defaults to `0`; see Section 4 staged HSTS rollout |
| `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS` | `False` (default) | Enable (`True`) only when HSTS > 0 and **every** affected subdomain supports HTTPS |
| `DJANGO_SECURE_HSTS_PRELOAD` | `False` (default) | Enable (`True`) only when HSTS > 0 and the organization intentionally meets preload requirements |

---

## 3. Database, Migrations & Backup Readiness (PostgreSQL 18)

- [ ] Provision **PostgreSQL 18** with UTF-8 encoding and network encryption (TLS) between app host and DB server.
- [ ] Verify least-privilege DB role can query/insert/update tables created by migrations (`CONN_MAX_AGE=60`, `ATOMIC_REQUESTS=False`).
- [ ] Apply migrations before starting traffic:
  ```bash
  python manage.py migrate --check || python manage.py migrate
  ```
- [ ] Verify all **9 domain tables** exist (`users`, `audit_logs`, `import_batches`, `business_transactions`, `gateway_transactions`, `bank_settlements`, `bank_settlement_items`, `reconciliation_runs`, `reconciliation_results`) alongside Django/authtoken tables.
- [ ] Create initial superuser/admin account (`python manage.py createsuperuser` or verified admin provisioning) and ensure non-admin operators receive `FINANCE` accounts via `POST /api/users/`.
- [ ] Configure automated PostgreSQL backups (`pg_dump` / WAL archiving) and test a full restore in a staging environment before go-live.

---

## 4. Two-Stage HSTS & Security Rollout

Follow Django's staged HSTS activation to avoid locking out domains prematurely if TLS termination or reverse-proxy forwarding is misconfigured. In `config/settings.py`, when `DJANGO_DEBUG=False`, `SECURE_HSTS_SECONDS` defaults to `0`, and `SECURE_HSTS_INCLUDE_SUBDOMAINS` / `SECURE_HSTS_PRELOAD` remain `False` whenever `SECURE_HSTS_SECONDS == 0`.

### Stage 1: Initial HTTPS Cutover — HSTS Disabled (`security.W004` expected)
```ini
DJANGO_DEBUG=False
DJANGO_SECURE_SSL_REDIRECT=True
DJANGO_SESSION_COOKIE_SECURE=True
DJANGO_CSRF_COOKIE_SECURE=True
DJANGO_SECURE_PROXY_SSL_HEADER=HTTP_X_FORWARDED_PROTO,https
DJANGO_SECURE_HSTS_SECONDS=0
DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS=False
DJANGO_SECURE_HSTS_PRELOAD=False
```
- Run `python manage.py check --deploy`.
- **Expected output:** `security.W004` because `SECURE_HSTS_SECONDS` is `0` (HSTS is disabled), as verified in `config/tests.py`.
- Verify live HTTPS certificate chain, HTTPS redirects, secure session/CSRF cookies, TLS termination, trusted proxy header forwarding (`DJANGO_SECURE_PROXY_SSL_HEADER` and `DJANGO_DRF_NUM_PROXIES`), login throttling, and `GET /api/health/`.

### Stage 2: Production Hardening — HSTS Enabled (`0` warnings target)
Enable HSTS **only after** HTTPS redirects, secure cookies, TLS termination, and trusted proxy headers are verified end-to-end:
```ini
DJANGO_SECURE_HSTS_SECONDS=31536000
# Keep False unless every affected subdomain supports HTTPS cleanly:
DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS=False
# Keep False unless intentionally committing to browser HSTS preload requirements:
DJANGO_SECURE_HSTS_PRELOAD=False
```
- `config/settings.py` accepts any non-negative integer for `DJANGO_SECURE_HSTS_SECONDS` (`_get_int_env("DJANGO_SECURE_HSTS_SECONDS", default=0, min_value=0)`). Setting a positive duration (e.g., `31536000` for 1 year, or an intermediate positive duration before increasing to `31536000`) enables HSTS and removes `security.W004`.
- **Subdomain & Preload Caution:** Do **not** set `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS=True` unless every affected subdomain supports HTTPS, and do **not** set `DJANGO_SECURE_HSTS_PRELOAD=True` unless the organization intentionally meets all browser HSTS preload requirements.
- Restart the application process and run:
  ```bash
  python manage.py check --deploy
  ```
- Target zero deployment warnings (`System check identified no issues (0 silenced).` when all HSTS security checks are satisfied, as verified in `config/tests.py`).

---

## 5. Reverse Proxy, Request Limits, `/admin/` Protection, Static Files & Logging

- [ ] **Reverse Proxy (Nginx / Caddy / ALB):**
  - Terminate TLS at the proxy and strip untrusted incoming `X-Forwarded-Proto` / `X-Forwarded-For` headers before setting trusted proxy values.
  - **Application Request Size Enforcement vs. Proxy Body Caps:**
    - At the application layer, DRF `BoundedJSONParser` and `DecimalSafeJSONParser` enforce `MAX_JSON_BODY_SIZE_BYTES = 1 MB` (`1,048,576` bytes) via bounded chunked stream reads across JSON API endpoints (returning HTTP `400` even on chunked/Token-authenticated requests), while `POST /api/imports/bank-settlements/` (`MultiPartParser`/`FormParser`) enforces the exact `MAX_CSV_UPLOAD_SIZE_BYTES = 10 MB` (`10,485,760` bytes) CSV file limit inside `validate_csv_upload`.
    - **Multipart Overhead Consideration:** `multipart/form-data` request bodies include boundary delimiters, `Content-Disposition` headers, and form-data framing overhead in addition to the raw CSV file bytes (so a 10 MB CSV upload produces an HTTP request body slightly larger than 10 MB).
    - **External Reverse-Proxy Configuration (Not Auto-Enforced by Django):** Configure the reverse proxy with a **`1 MB`** body limit on JSON `/api/*` routes, and configure sufficient body-size overhead **above `10 MB`** (for example, `11 MB`–`12 MB`) scoped specifically to `/api/imports/bank-settlements/` so valid 10 MB CSV uploads reach Django without truncation while much larger requests are dropped at the edge. Edge proxy caps complement—and do **not** replace—application-level JSON and CSV validation.
  - **Django Admin (`/admin/`) Network Hardening (External to Django):**
    - Within Django, `CustomUserAdmin` restricts `/admin/` user management strictly to active superusers (`is_superuser=True, is_staff=True`) and logs changes to `AuditLog`, while financial and audit `ModelAdmin` classes remain read-only.
    - **External Network Controls Required:** Because Django does not enforce network ACLs or login throttling on `/admin/login/` (`DRF_THROTTLE_RATE_LOGIN` applies only to `/api/auth/login/`), restrict `/admin/` behind VPN / explicit IP allowlisting and apply reverse-proxy rate limiting on `/admin/login/` (or disable `/admin/` at proxy level if operational admin UI is unused).
- [ ] **Static Files:**
  - `STATIC_URL="static/"` and `STATIC_ROOT=BASE_DIR / "staticfiles"`.
  - Run `python manage.py collectstatic --noinput` during artifact build if Django static files will be served.
- [ ] **Logging Aggregation:**
  - `config/settings.py` routes `root`, `django`, and `apps` loggers at `INFO` to `logging.StreamHandler` (console). Configure systemd/container log drivers to retain stdout/stderr streams for audit correlation, lock contention (`SQLSTATE 55P03`), and admin recovery actions.

---

## 6. Operational Recovery Runbooks

### 6.1 Recovering a Stuck `PROCESSING` Import Batch
Use `POST /api/imports/batches/<id>/mark-failed/` (`ADMIN` only) **only** if an upload worker crashed leaving a batch orphaned:
1. Verify no active upload request is still running for `<id>`.
2. Confirm batch age is at least `STALE_IMPORT_AGE_MINUTES` (default `5` minutes; otherwise returns `400`).
3. Confirm zero `BankSettlement`, `BankSettlementItem`, `BusinessTransaction`, or `GatewayTransaction` rows reference `<id>` (otherwise returns `409 Conflict`).
4. Send:
   ```http
   POST /api/imports/batches/<id>/mark-failed/
   Authorization: Token <admin_token>
   Content-Type: application/json

   {"reason": "Worker restarted during CSV upload"}
   ```
5. Verify response is `200 OK` and `import_status == "FAILED"`, then safely re-upload the CSV if needed.

### 6.2 Recovering a Stuck `RUNNING` Reconciliation Run
Use `POST /api/reconciliation/runs/<id>/mark-failed/` (`ADMIN` only) **only** if a reconciliation trigger aborted mid-execution:
1. Confirm no database session still holds the run's advisory or row lock (`55P03` returns `409 Conflict`).
2. Confirm run age exceeds `STALE_RECONCILIATION_AGE_MINUTES`.
3. Confirm `0` `ReconciliationResult` rows exist for `<id>` (partial results trigger `409 Conflict`).
4. Send:
   ```http
   POST /api/reconciliation/runs/<id>/mark-failed/
   Authorization: Token <admin_token>
   Content-Type: application/json

   {"reason": "Application process terminated mid-reconciliation"}
   ```
5. Verify response is `200 OK`, `RECONCILIATION_RUN_FAILED` appears in `audit_logs`, and re-trigger `POST /api/reconciliation/runs/`.

---

## 7. Go-Live Verification Sequence

Execute in order during release verification:

- [ ] `python manage.py check` passes cleanly.
- [ ] `python manage.py check --deploy` matches target HSTS stage (Stage 1 HSTS disabled with `DJANGO_SECURE_HSTS_SECONDS=0` expecting `security.W004`, or Stage 2 HSTS enabled targeting `0` warnings).
- [ ] `python manage.py migrate --check` confirms no unapplied migrations.
- [ ] `python manage.py test` (including `config.test_integration` and `config.tests`) passes against PostgreSQL 18 test database.
- [ ] Single-worker multi-threaded WSGI/ASGI process responds HTTP `200` on `GET /api/health/` (`{"status": "ok", "service": "payment_reconciliation", "version": "v1"}`).
- [ ] Unauthenticated request to `/api/reports/financial-summary/` returns `401 Unauthorized` JSON without Browsable API HTML.
- [ ] Stage 1 (`DJANGO_SECURE_HSTS_SECONDS=0`) -> Stage 2 (HSTS enabled) transition verified after live HTTPS and proxy verification.
