# Production Deployment Checklist

Operational and security checklist for deploying the **Automated Payment Reconciliation System** (`Django 5.2.19`, `DRF 3.18.3`, `PostgreSQL 18`).

Related docs: [README](../README.md) | [System Architecture](architecture.md) | [API Documentation](api_documentation.md)

---

## 1. Known Infrastructure & Packaging Constraints

Address these before provisioning production runtime processes:

1. **Python Runtime & Dependencies (`requirements.txt` & `.python-version`):**
   - Root `.python-version` pins `3.11.9` (`PYTHON_VERSION=3.11.9`).
   - `requirements.txt` pins `Django==5.2.19`, `djangorestframework==3.18.3`, `gunicorn==27.0.1`, `psycopg[binary]==3.3.9`, `python-dotenv==1.2.4`, `whitenoise==6.12.0`, and `coverage==7.17.5`.
   - Production runs via Gunicorn (`config.wsgi:application`) with `WhiteNoiseMiddleware` and `whitenoise.storage.CompressedManifestStaticFilesStorage` serving `STATIC_ROOT` (`staticfiles/`) when `DEBUG=False` (never use Django `runserver` in production).
2. **Single-Worker / Single-Instance Process Requirement (`LocMemCache`):**
   - `config/settings.py` configures DRF rate limiting against `django.core.cache.backends.locmem.LocMemCache` (`LOCATION="payment-reconciliation-throttle-cache"`, `MAX_ENTRIES=10000`).
   - Because `LocMemCache` is process-local memory, multi-worker or multi-instance deployments isolate throttle counters per process. Run **1 Render instance** with **1 Gunicorn worker process and 4 threads** (`--workers 1 --threads 4`) until `CACHES["default"]` is upgraded to a shared backend such as Redis. Horizontal scaling requires a shared cache backend.
3. **Timeout & Background Architecture Note:**
   - The Render start command sets `--timeout 120` as a deployment safeguard so valid 10 MB CSV imports and synchronous reconciliation triggers do not hit Gunicorn's default `30s` kill timeout. Longer-term high-volume imports or reconciliation runs should eventually move to an asynchronous background-job architecture.
4. **External Infrastructure Boundary:**
   - Render service provisioning, managed PostgreSQL 18 hosting, TLS certificate issuance, DNS routing, and edge proxy configuration are external operational responsibilities outside this repository. Implementing production settings does not by itself verify live production readiness without end-to-end staging validation.

---

## 2. Render Build, Pre-Deploy, Start & Environment Variables

### Render Commands

- **Build Command** *(do NOT run `migrate` inside build)*:
  ```bash
  pip install -r requirements.txt && python manage.py collectstatic --noinput
  ```
- **Paid Render Plans — Pre-Deploy Command (Migrations — separate deployment step):**
  ```bash
  python manage.py migrate --noinput
  ```
  *(Available only on paid Render plans that support Pre-Deploy Commands; never place `migrate` inside the Build Command or Start Command.)*
- **Render Free Plan (Temporary Staging Only) — Manual Migration Procedure:**
  - Free web services do **not** support `Pre-Deploy Command`. Do **not** configure a Pre-Deploy Command on Free plans or add `migrate` to Build or Start commands; execute the **Safe Manual Migration Procedure (Render Free Staging Only)** below before routing staging traffic.
- **Start Command:**
  ```bash
  gunicorn config.wsgi:application --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120
  ```
- **Health Check Path:** `/api/health/` (unauthenticated `GET` returning HTTP `200` JSON `{"status": "ok", "service": "payment_reconciliation", "version": "v1"}` with zero database queries; exempted from HTTPS redirects via `SECURE_REDIRECT_EXEMPT = [r"^api/health/$"]` when `SECURE_SSL_REDIRECT=True`).

### Environment Variables Checklist (`.env.example` Template)

Configure production environment variables securely in Render / your host secret manager (never commit `.env` or log real secret values):

| Variable | Production / Render Requirement | Notes |
|---|---|---|
| `PYTHON_VERSION` | `3.11.9` | Matches root `.python-version` |
| `DJANGO_SECRET_KEY` | Unique high-entropy random secret | Required when `DJANGO_DEBUG=False` (no insecure fallback) |
| `DJANGO_DEBUG` | `False` | Forces fail-closed security settings and `JSONRenderer` only |
| `DJANGO_ALLOWED_HOSTS` | Explicit domain(s), comma-separated | Must not contain `*`; `RENDER_EXTERNAL_HOSTNAME` is also appended automatically when present |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Comma-separated `https://` origins | Required for HTTPS `POST`s on `/admin/` and `SessionAuthentication` (e.g., `https://example.onrender.com,https://example.com`; no wildcards) |
| `DJANGO_SECURE_SSL_REDIRECT` | `True` | Redirects plain HTTP to HTTPS (`SECURE_REDIRECT_EXEMPT` exempts only `/api/health/`) |
| `DJANGO_SESSION_COOKIE_SECURE` | `True` | Restricts session cookie transmission to HTTPS |
| `DJANGO_CSRF_COOKIE_SECURE` | `True` | Restricts CSRF cookie transmission to HTTPS |
| `DJANGO_SECURE_PROXY_SSL_HEADER` | `HTTP_X_FORWARDED_PROTO,https` | Required behind Render's TLS reverse proxy |
| `DJANGO_DRF_NUM_PROXIES` | `1` (or exact trusted proxy hop count) | Controls `X-Forwarded-For` parsing for DRF throttling; only enable for verified trusted proxy topology |
| `DRF_THROTTLE_RATE_ANON` | `60/minute` (default in `.env.example`) | Anonymous request rate limit |
| `DRF_THROTTLE_RATE_USER` | `600/minute` (default in `.env.example`) | Authenticated user request rate limit |
| `DRF_THROTTLE_RATE_LOGIN` | `10/minute` (default in `.env.example`) | `POST /api/auth/login/` brute-force throttle |
| `USE_LOCAL_DATABASE` | `False` | Must be `False` on Render (`True` forces local `DB_*` settings) |
| `USE_DIRECT_DATABASE_URL` | `False` (or `True` if provider uses `DIRECT_DATABASE_URL`) | Selects `DATABASE_URL` when `False`, `DIRECT_DATABASE_URL` when `True` |
| `DATABASE_URL` / `DIRECT_DATABASE_URL` | Direct, session-affine PostgreSQL 18 URL (`sslmode=require`) | Required for session-level advisory locks (`pg_try_advisory_lock`); `-pooler.` transaction-pooling endpoints are rejected |
| `TIME_ZONE` | `Asia/Kolkata` | Used alongside `USE_TZ=True` for report day boundaries |
| `DJANGO_SECURE_HSTS_SECONDS` | Stage 1: `0` -> Stage 2: e.g. `31536000` | Defaults to `0`; see Section 4 staged HSTS rollout |
| `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS` | `False` (default) | Enable (`True`) only when HSTS > 0 and **every** affected subdomain supports HTTPS |
| `DJANGO_SECURE_HSTS_PRELOAD` | `False` (default) | Enable (`True`) only when HSTS > 0 and the organization intentionally meets preload requirements |

### Render Free Plan Staging Limitations (Temporary Staging Only)

> **Temporary Staging vs. Production Distinction:** Render's **Free** tier is acceptable **only** for temporary staging, smoke testing, and evaluation. **Do not deploy real production financial workloads on Render Free tiers.** Production requires paid always-on compute, managed PostgreSQL without expiry or Free-tier size caps, automated PostgreSQL backups/PITR, and automated pre-deploy migration gating.

Render Free staging imposes the following infrastructure constraints:

- **15-Minute Idle Spin-Down:** Free web services spin down after ~15 minutes without inbound traffic, adding cold-start latency to the next request and resetting process-local `LocMemCache` rate-limit counters on restart.
- **Ephemeral Web Filesystem:** Container filesystem writes do not survive restarts or redeploys; rebuild static assets via the Build Command (`collectstatic`) on every deploy and do not rely on local disk persistence.
- **30-Day Free PostgreSQL Expiration:** Render Free PostgreSQL databases expire and are deleted after **30 days**.
- **1 GB Database Storage Limit:** Free PostgreSQL storage is capped at **1 GB**.
- **No Automated Free Database Backups:** Automated snapshots and point-in-time recovery are **not** included on Free PostgreSQL databases; capture manual `pg_dump` exports if staging data must be preserved temporarily.
- **Pre-Deploy Command Unavailable on Free Plan:** Render's `Pre-Deploy Command` feature is unavailable on Free web services. Never place `migrate` inside the Build Command (`pip install -r requirements.txt && python manage.py collectstatic --noinput`) or the Gunicorn startup command. Instead, follow the manual migration procedure below before opening staging traffic.

#### Safe Manual Migration Procedure (Render Free Staging Only)

Execute migrations from a **controlled operator environment configured specifically for the Render staging database**—never from an unverified local shell where `.env` or local defaults could accidentally migrate or validate the wrong database, and never inside the Render Build Command or Gunicorn startup command:

1. **Step 1 — Explicitly select remote database configuration:**
   - Set `USE_LOCAL_DATABASE=False` in the operator environment so `config/database.py` ignores local `DB_*` settings.
2. **Step 2 — Select the correct connection variable (following `config/database.py` precedence with no fallback):**
   - If `USE_DIRECT_DATABASE_URL=False`, configure `DATABASE_URL`.
   - If `USE_DIRECT_DATABASE_URL=True`, configure `DIRECT_DATABASE_URL`.
   - Never rely on an implicit fallback between `DIRECT_DATABASE_URL`, `DATABASE_URL`, and local `DB_*`; when `USE_LOCAL_DATABASE=False`, an empty selected URL raises a configuration error intentionally.
3. **Step 3 — Verify connection safety:**
   - Confirm the selected URL uses a **direct, session-affine PostgreSQL endpoint** (`sslmode=require` or stricter) and is **not** a transaction-pooling endpoint.
   - `config/database.py` explicitly rejects Neon hostnames containing `-pooler.`, but other PostgreSQL providers' transaction-pooling endpoints are not automatically detected and require manual verification.
   - Confirm the configured host/database target matches the intended Render staging PostgreSQL instance before executing schema changes.
   - Never print, expose, commit, or log full database URLs or credentials.
4. **Step 4 — Execute migrations intentionally:**
   ```bash
   python manage.py migrate --noinput
   ```
5. **Step 5 — Verify migration status:**
   ```bash
   python manage.py migrate --check
   ```
   Confirm `migrate --check` exits `0` with no unapplied migrations remaining before routing traffic to the staging web service.

---

## 3. Database, Migrations & Backup Readiness (PostgreSQL 18)

- [ ] Provision **PostgreSQL 18** with UTF-8 encoding and network encryption (TLS) between app host and DB server.
- [ ] Verify least-privilege DB role can query/insert/update tables created by migrations (`CONN_MAX_AGE=0` in URL mode and `CONN_MAX_AGE=60` in local mode, `ATOMIC_REQUESTS=False`).
- [ ] Apply database migrations before starting traffic (never inside the Build Command or Gunicorn startup command):
  - **Paid Render plans (supporting Pre-Deploy Commands):** Configure the Render `Pre-Deploy Command` to run:
    ```bash
    python manage.py migrate --noinput
    ```
    Then confirm zero unapplied migrations remain using `python manage.py migrate --check`.
  - **Render Free plan (Temporary Staging Only — Pre-Deploy Command unavailable):** Do **not** attempt to configure a `Pre-Deploy Command`. Follow the **Safe Manual Migration Procedure (Render Free Staging Only)** in Section 2 (`USE_LOCAL_DATABASE=False`, verified staging target and direct/session-affine endpoint, `python manage.py migrate --noinput`, then `python manage.py migrate --check`).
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
- [ ] **Static Files (WhiteNoise):**
  - `STATIC_URL="/static/"`, `STATIC_ROOT=BASE_DIR / "staticfiles"`, `WhiteNoiseMiddleware` placed immediately after `SecurityMiddleware`, and `STORAGES["staticfiles"]["BACKEND"] = "whitenoise.storage.CompressedManifestStaticFilesStorage"`.
  - Render Build Command runs `python manage.py collectstatic --noinput` during image/slug build so admin and DRF browsable/static assets are pre-compressed and manifest-hashed.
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
- [ ] `python manage.py check --deploy` matches target HSTS stage (Stage 1 initial HTTPS rollout with `DJANGO_SECURE_HSTS_SECONDS=0` expects only `security.W004`; Stage 2 HSTS enabled targets `0` warnings).
- [ ] `python manage.py migrate --check` confirms no unapplied migrations.
- [ ] `python manage.py collectstatic --noinput` succeeds cleanly with `DJANGO_DEBUG=False` and produces `staticfiles/staticfiles.json` and `staticfiles/admin/css/base.css`.
- [ ] `python manage.py test` passes against PostgreSQL 18 test database.
- [ ] `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS` (`https://<service>.onrender.com` and any custom domain) are configured without wildcard `*`.
- [ ] Single-worker multi-threaded Gunicorn (`gunicorn config.wsgi:application --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT`) responds HTTP `200` on `GET /api/health/` (`{"status": "ok", "service": "payment_reconciliation", "version": "v1"}`), redirects non-health HTTP requests to HTTPS, and serves `/admin/` static assets cleanly.
- [ ] Unauthenticated request to `/api/reports/financial-summary/` returns `401 Unauthorized` JSON without Browsable API HTML.
- [ ] Stage 1 (`DJANGO_SECURE_HSTS_SECONDS=0`) -> Stage 2 (HSTS enabled) transition verified after live HTTPS and proxy verification.
