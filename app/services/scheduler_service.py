from datetime import datetime, timedelta, timezone
import logging
import os
import threading
import time
import uuid

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.celery_app import celery_app
from app.config import get_settings
from app.database import SessionLocal
from app.models.campaign import Campaign
from app.models.contact import Contact, ContactGroup, UnsubscribeEntry
from app.models.scheduled_email import ScheduledEmail
from app.services.random_delay import generate_random_schedule
from app.workers.tasks import send_scheduled_email

logger = logging.getLogger(__name__)
_active_local_campaigns: set[int] = set()
_active_lock = threading.Lock()


def _revoke_task_if_present(task_id: str | None) -> None:
    if not task_id:
        return
    try:
        celery_app.control.revoke(task_id, terminate=False)
    except Exception as exc:
        logger.warning("Unable to revoke celery task %s: %s", task_id, exc)


def _run_local_background_queue(campaign_id: int, row_ids: list[int]) -> None:
    """Execute scheduled emails asynchronously in local mode without blocking HTTP requests."""
    from app.workers.tasks import process_scheduled_email

    try:
        for row_id in row_ids:
            db = SessionLocal()
            try:
                row = db.get(ScheduledEmail, row_id)
                if row is None or row.status != "pending":
                    continue
                campaign = db.get(Campaign, row.campaign_id)
                if campaign is None or campaign.status != "running":
                    break
                now = datetime.now(timezone.utc)
                sched = row.scheduled_at
                if sched.tzinfo is None:
                    sched = sched.replace(tzinfo=timezone.utc)
                wait_seconds = (sched - now).total_seconds()
                db.close()
                db = None

                if wait_seconds > 0:
                    remaining = wait_seconds
                    while remaining > 0:
                        chunk = min(remaining, 2.0)
                        time.sleep(chunk)
                        remaining -= chunk
                        check_db = SessionLocal()
                        try:
                            c_check = check_db.get(Campaign, campaign_id)
                            if c_check is None or c_check.status != "running":
                                return
                        finally:
                            check_db.close()

                send_db = SessionLocal()
                try:
                    process_scheduled_email(send_db, row_id)
                finally:
                    send_db.close()
            except Exception as exc:
                logger.exception(
                    "Local background send failed for scheduled_email_id=%s: %s", row_id, exc
                )
                err_db = SessionLocal()
                try:
                    from app.models.scheduled_email import EmailLog
                    from app.workers.tasks import _finalize_campaign_if_done

                    failed_item = err_db.get(ScheduledEmail, row_id)
                    if failed_item is not None and failed_item.status in {"pending", "queued"}:
                        failed_item.status = "failed"
                        failed_item.retry_count += 1
                        err_db.add(
                            EmailLog(
                                scheduled_email_id=failed_item.id,
                                campaign_id=failed_item.campaign_id,
                                provider=get_settings().EMAIL_PROVIDER,
                                status="failed",
                                error=str(exc),
                            )
                        )
                        camp = err_db.get(Campaign, failed_item.campaign_id)
                        if camp is not None:
                            _finalize_campaign_if_done(err_db, camp)
                        err_db.commit()
                finally:
                    err_db.close()
            finally:
                if db is not None:
                    db.close()
    finally:
        with _active_lock:
            _active_local_campaigns.discard(campaign_id)


def _enqueue_scheduled_emails(db: Session, rows: list[ScheduledEmail]) -> None:
    settings = get_settings()
    row_ids = [row.id for row in rows]
    if settings.CELERY_TASK_ALWAYS_EAGER:
        if os.getenv("PYTEST_CURRENT_TEST"):
            for row in rows:
                async_result = send_scheduled_email.apply_async(args=[row.id])
                db.refresh(row)
                row.celery_task_id = getattr(async_result, "id", None)
            if row_ids:
                db.expire_all()
            return

        # Group by campaign_id so each running campaign uses one background thread
        by_campaign: dict[int, list[int]] = {}
        for row in rows:
            by_campaign.setdefault(row.campaign_id, []).append(row.id)
        for cid, c_row_ids in by_campaign.items():
            with _active_lock:
                if cid in _active_local_campaigns:
                    continue
                _active_local_campaigns.add(cid)
            worker_thread = threading.Thread(
                target=_run_local_background_queue,
                args=(cid, c_row_ids),
                daemon=True,
            )
            worker_thread.start()
        return

    for row in rows:
        try:
            eta = row.scheduled_at
            if eta.tzinfo is None:
                eta = eta.replace(tzinfo=timezone.utc)
            async_result = send_scheduled_email.apply_async(args=[row.id], eta=eta)
            row.status = "queued"
            row.celery_task_id = getattr(async_result, "id", None)
        except Exception as exc:
            # Keep DB row as pending so recovery/worker can pick it up when Redis is online.
            logger.warning(
                "Could not enqueue scheduled_email_id=%s to broker (%s). Keeping status=pending.",
                row.id,
                exc,
            )


def _get_campaign_recipients(db: Session, campaign: Campaign) -> list[Contact]:
    if campaign.group_id is not None:
        group = db.get(ContactGroup, campaign.group_id)
        if group is None or group.user_id != campaign.user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Selected contact group not found",
            )
        contacts = list(group.contacts)
    else:
        contacts = (
            db.execute(
                select(Contact)
                .where(Contact.user_id == campaign.user_id)
                .order_by(Contact.id.asc())
            )
            .scalars()
            .all()
        )

    unsubscribed_emails = set(
        db.execute(
            select(UnsubscribeEntry.email).where(
                UnsubscribeEntry.user_id == campaign.user_id
            )
        )
        .scalars()
        .all()
    )

    eligible = [
        contact
        for contact in contacts
        if contact.consent_status and contact.email.lower() not in unsubscribed_emails
    ]
    return eligible


def start_campaign(db: Session, campaign: Campaign) -> Campaign:
    if campaign.status != "draft":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only draft campaigns can be started (current status: {campaign.status})",
        )

    recipients = _get_campaign_recipients(db, campaign)
    if not recipients:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No eligible consenting/subscribed recipients found for this campaign",
        )

    now = datetime.now(timezone.utc)
    start_time = now
    if campaign.scheduled_start_at is not None:
        target = campaign.scheduled_start_at
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        if target > now:
            start_time = target

    schedule = generate_random_schedule(
        count=len(recipients),
        min_delay_seconds=campaign.min_delay_seconds,
        max_delay_seconds=campaign.max_delay_seconds,
        start_time=start_time,
    )

    scheduled_rows: list[ScheduledEmail] = []
    for contact, (delay_seconds, scheduled_at) in zip(recipients, schedule, strict=True):
        row = ScheduledEmail(
            campaign_id=campaign.id,
            contact_id=contact.id,
            recipient_email=contact.email,
            recipient_name=contact.name,
            delay_seconds=delay_seconds,
            scheduled_at=scheduled_at,
            status="pending",
            idempotency_key=f"camp-{campaign.id}-contact-{contact.id}-{uuid.uuid4().hex[:12]}",
        )
        db.add(row)
        scheduled_rows.append(row)

    campaign.status = "running"
    campaign.started_at = start_time
    db.commit()

    _enqueue_scheduled_emails(db, scheduled_rows)
    db.commit()
    db.refresh(campaign)
    return campaign


def pause_campaign(db: Session, campaign: Campaign) -> Campaign:
    if campaign.status != "running":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only running campaigns can be paused (current status: {campaign.status})",
        )

    campaign.status = "paused"
    pending_rows = (
        db.execute(
            select(ScheduledEmail).where(
                ScheduledEmail.campaign_id == campaign.id,
                ScheduledEmail.status.in_(["pending", "queued"]),
            )
        )
        .scalars()
        .all()
    )
    for row in pending_rows:
        _revoke_task_if_present(row.celery_task_id)
        row.celery_task_id = None
        row.status = "pending"

    db.commit()
    db.refresh(campaign)
    return campaign


def resume_campaign(db: Session, campaign: Campaign) -> Campaign:
    if campaign.status != "paused":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only paused campaigns can be resumed (current status: {campaign.status})",
        )

    pending_rows = (
        db.execute(
            select(ScheduledEmail)
            .where(
                ScheduledEmail.campaign_id == campaign.id,
                ScheduledEmail.status == "pending",
            )
            .order_by(ScheduledEmail.scheduled_at.asc(), ScheduledEmail.id.asc())
        )
        .scalars()
        .all()
    )

    if not pending_rows:
        campaign.status = "completed"
        campaign.completed_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(campaign)
        return campaign

    # Preserve each email's saved random delay interval while shifting from resume time
    # (or keeping the future scheduled_start_at if the campaign hasn't reached its start date).
    now = datetime.now(timezone.utc)
    anchor = now
    if campaign.scheduled_start_at is not None:
        target = campaign.scheduled_start_at
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        if target > now:
            anchor = target
    cumulative = 0
    for row in pending_rows:
        cumulative += max(0, row.delay_seconds)
        row.scheduled_at = anchor + timedelta(seconds=cumulative)

    campaign.status = "running"
    db.commit()
    _enqueue_scheduled_emails(db, pending_rows)
    db.commit()
    db.refresh(campaign)
    return campaign


def cancel_campaign(db: Session, campaign: Campaign) -> Campaign:
    if campaign.status in {"completed", "cancelled"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Campaign is already {campaign.status}",
        )

    campaign.status = "cancelled"
    campaign.completed_at = datetime.now(timezone.utc)

    active_rows = (
        db.execute(
            select(ScheduledEmail).where(
                ScheduledEmail.campaign_id == campaign.id,
                ScheduledEmail.status.in_(["pending", "queued"]),
            )
        )
        .scalars()
        .all()
    )
    for row in active_rows:
        _revoke_task_if_present(row.celery_task_id)
        row.celery_task_id = None
        row.status = "cancelled"

    db.commit()
    db.refresh(campaign)
    return campaign


def restart_campaign(
    db: Session,
    campaign: Campaign,
    mode: str = "all",
) -> Campaign:
    """Restart a completed/cancelled/paused campaign or retry only unsent/failed items."""
    if campaign.status == "running":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pause or cancel a running campaign before restarting it",
        )

    now = datetime.now(timezone.utc)
    start_time = now
    if campaign.scheduled_start_at is not None:
        target = campaign.scheduled_start_at
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        if target > now:
            start_time = target

    if mode == "retry_unsuccessful":
        retry_rows = (
            db.execute(
                select(ScheduledEmail)
                .where(
                    ScheduledEmail.campaign_id == campaign.id,
                    ScheduledEmail.status.in_(["failed", "bounced", "cancelled", "pending"]),
                )
                .order_by(ScheduledEmail.id.asc())
            )
            .scalars()
            .all()
        )
        if not retry_rows:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No failed, cancelled, or pending emails left to retry in this campaign",
            )

        schedule = generate_random_schedule(
            count=len(retry_rows),
            min_delay_seconds=campaign.min_delay_seconds,
            max_delay_seconds=campaign.max_delay_seconds,
            start_time=start_time,
        )
        for row, (delay_seconds, scheduled_at) in zip(retry_rows, schedule, strict=True):
            row.delay_seconds = delay_seconds
            row.scheduled_at = scheduled_at
            row.status = "pending"
            row.celery_task_id = None
            row.idempotency_key = (
                f"camp-{campaign.id}-retry-{row.id}-{uuid.uuid4().hex[:8]}"
            )

        campaign.status = "running"
        campaign.completed_at = None
        db.commit()
        _enqueue_scheduled_emails(db, retry_rows)
        db.commit()
        db.refresh(campaign)
        return campaign

    # mode == "all": fresh schedule for all eligible consenting recipients
    recipients = _get_campaign_recipients(db, campaign)
    if not recipients:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No eligible consenting/subscribed recipients found for this campaign",
        )

    old_rows = (
        db.execute(
            select(ScheduledEmail).where(ScheduledEmail.campaign_id == campaign.id)
        )
        .scalars()
        .all()
    )
    for old in old_rows:
        _revoke_task_if_present(old.celery_task_id)
        db.delete(old)
    db.flush()

    schedule = generate_random_schedule(
        count=len(recipients),
        min_delay_seconds=campaign.min_delay_seconds,
        max_delay_seconds=campaign.max_delay_seconds,
        start_time=start_time,
    )
    new_rows: list[ScheduledEmail] = []
    for contact, (delay_seconds, scheduled_at) in zip(recipients, schedule, strict=True):
        row = ScheduledEmail(
            campaign_id=campaign.id,
            contact_id=contact.id,
            recipient_email=contact.email,
            recipient_name=contact.name,
            delay_seconds=delay_seconds,
            scheduled_at=scheduled_at,
            status="pending",
            idempotency_key=f"camp-{campaign.id}-contact-{contact.id}-{uuid.uuid4().hex[:12]}",
        )
        db.add(row)
        new_rows.append(row)

    campaign.status = "running"
    campaign.started_at = start_time
    campaign.completed_at = None
    db.commit()

    _enqueue_scheduled_emails(db, new_rows)
    db.commit()
    db.refresh(campaign)
    return campaign


def recover_pending_jobs(db: Session) -> int:
    """Re-enqueue pending rows for running campaigns (useful after worker/backend restart)."""
    rows = (
        db.execute(
            select(ScheduledEmail)
            .join(Campaign, Campaign.id == ScheduledEmail.campaign_id)
            .where(
                Campaign.status == "running",
                ScheduledEmail.status == "pending",
            )
            .order_by(ScheduledEmail.scheduled_at.asc())
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0
    _enqueue_scheduled_emails(db, rows)
    db.commit()
    return len(rows)
