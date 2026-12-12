from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.security import decode_token, get_current_user
from app.database import get_db
from app.models.attachment import CampaignAttachment
from app.models.campaign import Campaign
from app.models.contact import Contact, UnsubscribeEntry
from app.models.scheduled_email import EmailLog, ScheduledEmail
from app.models.sender_profile import SenderProfile
from app.models.user import User
from app.schemas.campaign import TestEmailRequest
from app.services.email_service import (
    get_email_provider,
    load_attachment_data,
    render_personalized_html,
    render_personalized_text,
)

router = APIRouter(prefix="/emails", tags=["Emails & Webhooks"])


@router.get("/provider-status")
def get_provider_status(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    settings = get_settings()
    return {
        "active_provider": settings.EMAIL_PROVIDER,
        "smtp_configured": bool(settings.SMTP_USER and settings.SMTP_PASSWORD),
        "smtp_from_email": settings.SMTP_FROM_EMAIL,
        "resend_configured": bool(settings.RESEND_API_KEY),
        "resend_from_email": settings.RESEND_FROM_EMAIL,
        "brevo_configured": bool(settings.BREVO_API_KEY),
        "brevo_from_email": settings.BREVO_FROM_EMAIL,
    }


@router.post("/test")
def send_quick_test_email(
    payload: TestEmailRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    settings = get_settings()
    sender_profile = (
        db.get(SenderProfile, payload.sender_profile_id)
        if payload.sender_profile_id
        else db.execute(
            select(SenderProfile).where(
                SenderProfile.user_id == current_user.id,
                SenderProfile.is_default.is_(True),
            )
        ).scalar_one_or_none()
    )
    if sender_profile is not None and sender_profile.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sender profile not found")

    provider = get_email_provider(payload.provider, sender_profile=sender_profile)
    from_email = (
        payload.sender_email
        or (sender_profile.sender_email if sender_profile else None)
        or settings.SMTP_FROM_EMAIL
        or current_user.email
    )
    from_name = (
        payload.sender_name
        or (sender_profile.sender_name if sender_profile else None)
        or settings.SMTP_FROM_NAME
        or current_user.name
    )
    rendered_subject = render_personalized_text(
        payload.subject,
        name=payload.sample_name,
        email=payload.to_email,
    )
    rendered_html = render_personalized_html(
        payload.body_html,
        name=payload.sample_name,
        email=payload.to_email,
    )
    attachment_rows = (
        db.execute(
            select(CampaignAttachment).where(
                CampaignAttachment.user_id == current_user.id,
                CampaignAttachment.id.in_(payload.attachment_ids),
            )
        )
        .scalars()
        .all()
        if payload.attachment_ids
        else []
    )
    attachments = load_attachment_data(attachment_rows)

    try:
        result = provider.send_email(
            from_email=from_email,
            from_name=from_name,
            to_email=payload.to_email,
            to_name=payload.sample_name,
            subject=rendered_subject,
            html_body=rendered_html,
            attachments=attachments,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Email delivery failed: {exc}",
        ) from exc

    return {
        "status": "sent",
        "provider": result.provider,
        "provider_message_id": result.provider_message_id,
    }


@router.get("/unsubscribe", response_class=HTMLResponse)
def unsubscribe_recipient(
    token: str = Query(...),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    payload = decode_token(token)
    if payload.get("purpose") != "unsubscribe":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid unsubscribe token",
        )
    email = str(payload.get("sub", "")).lower().strip()
    user_id = int(payload["user_id"])

    existing = db.execute(
        select(UnsubscribeEntry).where(
            UnsubscribeEntry.user_id == user_id,
            UnsubscribeEntry.email == email,
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(
            UnsubscribeEntry(
                user_id=user_id,
                email=email,
                reason="Clicked unsubscribe link",
                unsubscribed_at=datetime.now(timezone.utc),
            )
        )

    contact = db.execute(
        select(Contact).where(Contact.user_id == user_id, Contact.email == email)
    ).scalar_one_or_none()
    if contact is not None:
        contact.consent_status = False

    db.commit()
    return HTMLResponse(
        content=(
            "<html><body style='font-family:sans-serif;max-width:480px;margin:64px auto;text-align:center;'>"
            "<h2>You have been unsubscribed</h2>"
            f"<p><strong>{email}</strong> will no longer receive campaign emails from this sender.</p>"
            "</body></html>"
        ),
        status_code=200,
    )


@router.get("/unsubscribes")
def list_unsubscribes(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            select(UnsubscribeEntry)
            .where(UnsubscribeEntry.user_id == current_user.id)
            .order_by(UnsubscribeEntry.unsubscribed_at.desc())
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": r.id,
            "email": r.email,
            "reason": r.reason,
            "unsubscribed_at": r.unsubscribed_at,
        }
        for r in rows
    ]


@router.post("/webhooks/resend")
async def resend_webhook(request: Request, db: Session = Depends(get_db)) -> dict[str, str]:
    payload = await request.json()
    event_type = str(payload.get("type", "")).lower()
    data = payload.get("data") or {}
    provider_id = data.get("email_id")
    if not provider_id:
        return {"status": "ignored"}

    log = db.execute(
        select(EmailLog).where(EmailLog.provider_message_id == str(provider_id))
    ).scalar_one_or_none()
    if log is None:
        return {"status": "not_found"}

    scheduled = db.get(ScheduledEmail, log.scheduled_email_id)
    if "bounced" in event_type or "complained" in event_type:
        if scheduled is not None:
            scheduled.status = "bounced"
        log.status = "bounced"
        log.error = f"Webhook event: {event_type}"
    elif "delivered" in event_type:
        log.status = "delivered"
    db.commit()
    return {"status": "processed"}


@router.post("/webhooks/brevo")
async def brevo_webhook(request: Request, db: Session = Depends(get_db)) -> dict[str, str]:
    payload = await request.json()
    event_type = str(payload.get("event", "")).lower()
    provider_id = payload.get("message-id")
    if not provider_id:
        return {"status": "ignored"}

    log = db.execute(
        select(EmailLog).where(EmailLog.provider_message_id == str(provider_id))
    ).scalar_one_or_none()
    if log is None:
        return {"status": "not_found"}

    scheduled = db.get(ScheduledEmail, log.scheduled_email_id)
    if event_type in {"hard_bounce", "soft_bounce", "spam", "blocked"}:
        if scheduled is not None:
            scheduled.status = "bounced"
        log.status = "bounced"
        log.error = f"Brevo webhook: {event_type}"
    elif event_type == "delivered":
        log.status = "delivered"
    db.commit()
    return {"status": "processed"}
