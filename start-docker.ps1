$ErrorActionPreference = "Stop"
$BackendDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $BackendDir

Write-Host "Checking Docker daemon..." -ForegroundColor Cyan
docker info --format "{{.ServerVersion}}" | Out-Null

Write-Host "Starting MailFlow Backend (PostgreSQL + Redis + FastAPI + Celery) via Docker..." -ForegroundColor Green
docker compose up --build
