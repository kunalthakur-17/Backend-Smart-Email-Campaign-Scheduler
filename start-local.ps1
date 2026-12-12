$ErrorActionPreference = "Stop"
$BackendDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $BackendDir

Write-Host "Starting MailFlow Backend in Local Mode (SQLite + Eager Worker, using SMTP credentials from .env)..." -ForegroundColor Cyan
$env:DATABASE_URL = "sqlite:///./email_scheduler_local.db"
$env:CELERY_TASK_ALWAYS_EAGER = "true"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
