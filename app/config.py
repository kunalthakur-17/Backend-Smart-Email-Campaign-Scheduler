from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Smart Email Campaign Scheduler"
    ENVIRONMENT: str = "development"
    FRONTEND_URL: str = "http://localhost:5173"
    BACKEND_PUBLIC_URL: str = "http://localhost:8000"

    # Database & Broker
    DATABASE_URL: str = (
        "postgresql+psycopg://postgres:postgres@localhost:5432/email_scheduler"
    )
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_TASK_ALWAYS_EAGER: bool = False
    VERIFY_EMAIL_MX_ON_IMPORT: bool = True

    # Auth / JWT
    JWT_SECRET_KEY: str = "change-this-super-secret-jwt-key-in-production"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24

    # Email Provider Selection: gmail_smtp | resend | brevo | console
    EMAIL_PROVIDER: str = "gmail_smtp"

    # Gmail SMTP (App Password)
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USE_TLS: bool = True
    SMTP_USER: str = "kunalthakur306@gmail.com"
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = "kunalthakur306@gmail.com"
    SMTP_FROM_NAME: str = "Kunal Thakur"

    # Resend API
    RESEND_API_KEY: str = ""
    RESEND_FROM_EMAIL: str = "Test <onboarding@resend.dev>"

    # Brevo API
    BREVO_API_KEY: str = ""
    BREVO_FROM_EMAIL: str = "kunalthakur306@gmail.com"
    BREVO_FROM_NAME: str = "Kunal Thakur"

    # Optional Company Finder enrichment (Hunter.io free tier)
    HUNTER_API_KEY: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
