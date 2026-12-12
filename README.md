# MailFlow Backend (FastAPI + Celery + PostgreSQL + Redis)

This folder is completely self-contained and runs PostgreSQL, Redis, FastAPI, and the Celery worker.

---

## 1. Environment Configuration (`backend/.env`)

Make sure `backend/.env` has your email credentials (or configure them later in the UI under **Settings**):

```env
EMAIL_PROVIDER=gmail_smtp
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USE_TLS=true
SMTP_USER=kunalthakur306@gmail.com
SMTP_PASSWORD=your_16_char_google_app_password
SMTP_FROM_EMAIL=kunalthakur306@gmail.com
SMTP_FROM_NAME=Kunal Thakur
```

- **Docker Mode**: uses `docker-compose.yml` inside `backend/` (PostgreSQL + Redis + FastAPI + Celery worker).
- **Local Mode**: uses `start-local.ps1` (SQLite + eager execution, reading your `SMTP_PASSWORD` from `.env` without needing Docker). See `.env.local.example` for reference.

---

## 2. How to Start the Backend

### Option A: Docker Mode (Recommended for background scheduling & real delays)
Start **Docker Desktop**, then run from `backend/`:
```powershell
.\start-docker.ps1
```
*(Or `docker compose up --build`)*

### Option B: Hybrid Mode (Postgres & Redis in Docker + Local FastAPI/Celery)
1. Start Postgres & Redis:
   ```powershell
   docker compose -f docker-compose.infra.yml up -d
   ```
2. Terminal 1 — FastAPI:
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
   ```
3. Terminal 2 — Celery Worker (`--pool=solo` on Windows):
   ```powershell
   .\.venv\Scripts\python.exe -m celery -A app.celery_app.celery_app worker --loglevel=info --pool=solo
   ```

### Option C: Local Quick Start (No Docker / SQLite)
```powershell
.\start-local.ps1
```

---

## 3. Sample Contacts & Tests

- Sample CSV for testing contact uploads: `backend/sample_contacts.csv`
- Run backend automated tests:
  ```powershell
  .\.venv\Scripts\python.exe -m pytest -v
  ```
- API Docs (Swagger): `http://localhost:8000/docs`
- Health Check: `http://localhost:8000/health`
