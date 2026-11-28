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

5. Migrations and superuser creation will be added starting in **Phase 2** (once the custom `users.User` model is created and `AUTH_USER_MODEL = "users.User"` is enabled).

## Health Check Endpoint

- `GET /api/health/` — Returns `{"status": "ok", "service": "payment_reconciliation", "version": "v1"}`.

## Running Tests & Coverage

```powershell
.\.venv\Scripts\coverage.exe run manage.py test
.\.venv\Scripts\coverage.exe report
```
