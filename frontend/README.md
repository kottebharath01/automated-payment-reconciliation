# Payment Reconciliation Frontend

Modular React + Vite + JavaScript frontend for the **Automated Payment Reconciliation System**.

## Features

- Operator sign-in (`/login`) integrated with Django REST Framework `TokenAuthentication` (`POST /api/auth/login/` and `POST /api/auth/logout/`).
- Protected session routing via React Router (`/dashboard`) with automatic `/api/auth/me/` session validation and `401` sign-out recovery.
- Centralized Axios API client configured via `VITE_API_BASE_URL` (`src/api/client.js`).
- Operational reconciliation dashboard displaying live backend metrics from:
  - `GET /api/health/ready/`
  - `GET /api/imports/worker-health/`
  - `GET /api/reports/reconciliation-summary/`
  - `GET /api/reports/financial-summary/`
  - `GET /api/reports/exception-summary/`
  - `GET /api/reports/import-summary/`
  - `GET /api/reconciliation/runs/`

## Prerequisites

- Node.js 20+ (verified with Node `v26.13.1` and npm `11.20.0`)
- Running Django backend (see the root repository `README.md` and `docs/deployment_checklist.md`)

## Local Setup

1. Navigate to the `frontend/` directory:

   ```powershell
   cd frontend
   ```

2. Install dependencies:

   ```powershell
   npm install
   ```

3. Create your local environment file from the template:

   ```powershell
   Copy-Item .env.example .env
   ```

4. Configure `VITE_API_BASE_URL` in `frontend/.env`:
   - **Recommended (Local Vite dev proxy & Vercel same-origin rewrites):**
     ```env
     VITE_API_BASE_URL=/api
     ```
     - Locally (`npm run dev`), `vite.config.js` proxies `/api/*` requests from `http://localhost:5173` to `http://127.0.0.1:8000` without modifying Django CORS settings.
     - On Vercel, `frontend/vercel.json` rewrites `/api/:path*` to `https://automated-payment-reconciliation.onrender.com/api/:path*` and falls back SPA routes to `/index.html`.
   - **Direct origin (only if backend enables CORS):**
     ```env
     VITE_API_BASE_URL=http://127.0.0.1:8000
     ```

## Vercel Deployment Settings

- **Root Directory:** `frontend`
- **Build Command:** `npm run build`
- **Output Directory:** `dist`
- **Environment Variable:**
  - `VITE_API_BASE_URL=/api`

## Running Locally

Start the development server:

```powershell
npm run dev
```

Open `http://localhost:5173` in your browser and sign in with an active `ADMIN` or `FINANCE` Django account.

## Production Build & Preview

Build static assets into `frontend/dist/`:

```powershell
npm run build
```

Preview the production bundle locally:

```powershell
npm run preview
```

## Project Structure

```text
frontend/
├── index.html
├── package.json
├── vite.config.js
├── .env.example
├── .gitignore
├── README.md
└── src/
    ├── App.jsx
    ├── main.jsx
    ├── api/
    │   ├── client.js
    │   ├── auth.js
    │   └── dashboard.js
    ├── components/
    │   ├── AppLayout.jsx
    │   ├── ProtectedRoute.jsx
    │   ├── StatCard.jsx
    │   └── StatusBadge.jsx
    ├── context/
    │   └── AuthContext.jsx
    ├── pages/
    │   ├── DashboardPage.jsx
    │   ├── ForgotPasswordPage.jsx
    │   ├── LoginPage.jsx
    │   └── NotFoundPage.jsx
    └── styles/
        └── index.css
```
