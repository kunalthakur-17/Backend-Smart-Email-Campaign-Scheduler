from datetime import datetime
from pydantic import BaseModel, ConfigDict, EmailStr, Field


class SenderProfileCreate(BaseModel):
    label: str = Field(default="Primary Sender", min_length=1, max_length=120)
    sender_name: str = Field(default="", max_length=120)
    sender_email: EmailStr
    provider: str = Field(default="env_default", pattern="^(env_default|gmail_smtp|resend|brevo|console)$")
    smtp_host: str = Field(default="smtp.gmail.com", max_length=255)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str = Field(default="", max_length=255)
    smtp_password: str = Field(default="", max_length=255)
    api_key: str = Field(default="", max_length=255)
    is_default: bool = True


class SenderProfileUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    sender_name: str | None = Field(default=None, max_length=120)
    sender_email: EmailStr | None = None
    provider: str | None = Field(
        default=None, pattern="^(env_default|gmail_smtp|resend|brevo|console)$"
    )
    smtp_host: str | None = Field(default=None, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = Field(default=None, max_length=255)
    smtp_password: str | None = Field(default=None, max_length=255)
    api_key: str | None = Field(default=None, max_length=255)
    is_default: bool | None = None


class SenderProfileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    sender_name: str
    sender_email: EmailStr
    provider: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    has_smtp_password: bool = False
    has_api_key: bool = False
    is_default: bool
    created_at: datetime
    updated_at: datetime
