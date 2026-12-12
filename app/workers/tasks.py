from datetime import datetime, timezone
import logging

from sqlalchemy import select

from app.celery_app import celery_app
from app.config import get_settings
from app.core.security import create_unsubscribe_token
from app.database import SessionLocal
from app.models.attachment import CampaignAttachment
from app.models.campaign import Campaign
from app.models.contact import Contact, UnsubscribeEntry
from app.models.scheduled_email import EmailLog, ScheduledEmail
from app.models.sender_profile import SenderProfile
from app.services.email_service import (
    get_email_provider,
    load_attachment_data,
    render_personalized_html,
    render_personalized_text,
)

logger = logging.getLogger(__name__)


def _finalize_campaign_if_done(db, campaign: Campaign) -> None:
    db.flush()
    remaining = db.execute(
        select(ScheduledEmail.id).where(
            ScheduledEmail.campaign_id == campaign.id,
            ScheduledEmail.status.in_(["pending", "queued"]),
        )
    ).first()
    if remaining is None and campaign.status == "running":
        campaign.status = "completed"
        campaign.completed_at = datetime.now(timezone.utc)


def process_scheduled_email(
    db,
    scheduled_email_id: int,
    provider_override: str | None = None,
) -> str:
    """
    Execute delivery for one ScheduledEmail record.

    Returns the resulting status string so callers and tests can inspect outcomes.
    """
    settings = get_settings()
    item = db.get(ScheduledEmail, scheduled_email_id)
    if item is None:
        return "missing"

    if item.status in {"sent", "cancelled", "skipped_unsubscribed"}:
        return item.status

    campaign = db.get(Campaign, item.campaign_id)
    if campaign is None:
        return "missing_campaign"

    if campaign.status == "cancelled":
        item.status = "cancelled"
        db.commit()
        return "cancelled"

    if campaign.status != "running":
        # Campaign is paused or still draft; keep item pending so resume can send it later.
        item.status = "pending"
        db.commit()
        return "paused"

    # Check unsubscribe list and contact consent right before sending.
    unsub = db.execute(
        select(UnsubscribeEntry).where(
            UnsubscribeEntry.user_id == campaign.user_id,
            UnsubscribeEntry.email == item.recipient_email.lower(),
        )
    ).scalar_one_or_none()

    contact = db.get(Contact, item.contact_id) if item.contact_id else None
    consent_revoked = contact is not None and not contact.consent_status

    if unsub is not None or consent_revoked:
        item.status = "skipped_unsubscribed"
        db.add(
            EmailLog(
                scheduled_email_id=item.id,
                campaign_id=campaign.id,
                provider=settings.EMAIL_PROVIDER,
                status="skipped_unsubscribed",
                error="Recipient unsubscribed or consent withdrawn",
            )
        )
        _finalize_campaign_if_done(db, campaign)
        db.commit()
        return "skipped_unsubscribed"

    unsub_token = create_unsubscribe_token(campaign.user_id, item.recipient_email)
    unsubscribe_url = (
        f"{settings.BACKEND_PUBLIC_URL.rstrip('/')}/emails/unsubscribe?token={unsub_token}"
    )

    rendered_subject = render_personalized_text(
        campaign.subject,
        name=item.recipient_name,
        email=item.recipient_email,
        unsubscribe_url=unsubscribe_url,
    )
    rendered_html = render_personalized_html(
        campaign.body_html,
        name=item.recipient_name,
        email=item.recipient_email,
        unsubscribe_url=unsubscribe_url,
        append_unsubscribe_footer=True,
    )

    sender_profile = (
        db.get(SenderProfile, campaign.sender_profile_id)
        if campaign.sender_profile_id
        else db.execute(
            select(SenderProfile).where(
                SenderProfile.user_id == campaign.user_id,
                SenderProfile.is_default.is_(True),
            )
        ).scalar_one_or_none()
    )
    attachment_rows = (
        db.execute(
            select(CampaignAttachment)
            .where(CampaignAttachment.campaign_id == campaign.id)
            .order_by(CampaignAttachment.id.asc())
        )
        .scalars()
        .all()
    )
    attachments = load_attachment_data(attachment_rows)

    provider = get_email_provider(provider_override, sender_profile=sender_profile)
    result = provider.send_email(
        from_email=campaign.sender_email,
        from_name=campaign.sender_name,
        to_email=item.recipient_email,
        to_name=item.recipient_name,
        subject=rendered_subject,
        html_body=rendered_html,
        idempotency_key=item.idempotency_key,
        unsubscribe_url=unsubscribe_url,
        attachments=attachments,
    )

    now = datetime.now(timezone.utc)
    item.status = "sent"
    db.add(
        EmailLog(
            scheduled_email_id=item.id,
            campaign_id=campaign.id,
            provider=result.provider,
            provider_message_id=result.provider_message_id,
            status="sent",
            sent_at=now,
        )
    )
    _finalize_campaign_if_done(db, campaign)
    db.commit()
    return "sent"


@celery_app.task(bind=True, name="app.workers.tasks.send_scheduled_email", max_retries=3)
def send_scheduled_email(self, scheduled_email_id: int) -> str:
    """Celery task wrapper that opens a DB session and handles retries on failure."""
    db = SessionLocal()
    try:
        return process_scheduled_email(db, scheduled_email_id)
    except Exception as exc:
        logger.exception("Failed sending scheduled_email_id=%s", scheduled_email_id)
        item = db.get(ScheduledEmail, scheduled_email_id)
        if item is not None:
            item.retry_count += 1
            campaign = db.get(Campaign, item.campaign_id)
            settings = get_settings()
            if self.request.retries < self.max_retries and not settings.CELERY_TASK_ALWAYS_EAGER:
                db.add(
                    EmailLog(
                        scheduled_email_id=item.id,
                        campaign_id=item.campaign_id,
                        provider=settings.EMAIL_PROVIDER,
                        status="retrying",
                        error=str(exc),
                    )
                )
                db.commit()
                countdown = 30 * (2**self.request.retries)
                raise self.retry(exc=exc, countdown=countdown)

            item.status = "failed"
            db.add(
                EmailLog(
                    scheduled_email_id=item.id,
                    campaign_id=item.campaign_id,
                    provider=settings.EMAIL_PROVIDER,
                    status="failed",
                    error=str(exc),
                )
            )
            if campaign is not None:
                _finalize_campaign_if_done(db, campaign)
            db.commit()
        return "failed"
    finally:
        db.close()
