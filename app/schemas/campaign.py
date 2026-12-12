from datetime import datetime
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator


class AttachmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    content_type: str
    file_size: int


class CampaignCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    group_id: int | None = None
    sender_profile_id: int | None = None
    sender_email: EmailStr | None = None
    sender_name: str | None = Field(default=None, max_length=120)
    subject: str = Field(min_length=1, max_length=255)
    body_html: str = Field(min_length=1)
    min_delay_seconds: int = Field(default=30, ge=0, le=86400)
    max_delay_seconds: int = Field(default=300, ge=0, le=86400)
    scheduled_start_at: datetime | None = None
    attachment_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_delay_bounds(self) -> "CampaignCreate":
        if self.max_delay_seconds < self.min_delay_seconds:
            raise ValueError("max_delay_seconds must be >= min_delay_seconds")
        return self


class CampaignUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    group_id: int | None = None
    sender_profile_id: int | None = None
    sender_email: EmailStr | None = None
    sender_name: str | None = Field(default=None, max_length=120)
    subject: str | None = Field(default=None, min_length=1, max_length=255)
    body_html: str | None = Field(default=None, min_length=1)
    min_delay_seconds: int | None = Field(default=None, ge=0, le=86400)
    max_delay_seconds: int | None = Field(default=None, ge=0, le=86400)
    scheduled_start_at: datetime | None = None
    attachment_ids: list[int] | None = None


class CampaignStats(BaseModel):
    total_recipients: int = 0
    sent: int = 0
    pending: int = 0
    queued: int = 0
    failed: int = 0
    bounced: int = 0
    cancelled: int = 0
    skipped_unsubscribed: int = 0


class CampaignRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    group_id: int | None
    group_name: str | None = None
    sender_profile_id: int | None = None
    name: str
    sender_email: EmailStr
    sender_name: str
    subject: str
    body_html: str
    min_delay_seconds: int
    max_delay_seconds: int
    status: str
    scheduled_start_at: datetime | None = None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    stats: CampaignStats = Field(default_factory=CampaignStats)
    attachments: list[AttachmentRead] = Field(default_factory=list)


class EmailLogRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    scheduled_email_id: int
    recipient_email: str
    recipient_name: str
    delay_seconds: int
    scheduled_at: datetime
    scheduled_status: str
    provider: str | None = None
    provider_message_id: str | None = None
    error: str | None = None
    sent_at: datetime | None = None


class PreviewEmailRequest(BaseModel):
    subject: str
    body_html: str
    sample_name: str = "Rahul"
    sample_email: EmailStr = "rahul@example.com"


class PreviewEmailResponse(BaseModel):
    rendered_subject: str
    rendered_html: str


class TestEmailRequest(BaseModel):
    to_email: EmailStr
    sender_profile_id: int | None = None
    sender_email: EmailStr | None = None
    sender_name: str | None = None
    subject: str = "Test Email from Smart Email Campaign Scheduler"
    body_html: str = "<p>Hello {{name}}, this is a test email.</p>"
    sample_name: str = "Rahul"
    provider: str | None = None
    attachment_ids: list[int] = Field(default_factory=list)
