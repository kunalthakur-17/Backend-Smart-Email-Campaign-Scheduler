from pathlib import Path
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.security import get_current_user
from app.database import get_db
from app.models.attachment import CampaignAttachment
from app.models.campaign import Campaign
from app.models.contact import ContactGroup
from app.models.scheduled_email import EmailLog, ScheduledEmail
from app.models.sender_profile import SenderProfile
from app.models.user import User
from app.schemas.campaign import (
    AttachmentRead,
    CampaignCreate,
    CampaignRead,
    CampaignStats,
    CampaignUpdate,
    EmailLogRead,
    PreviewEmailRequest,
    PreviewEmailResponse,
    TestEmailRequest,
)
from app.services import scheduler_service
from app.services.email_service import (
    get_email_provider,
    load_attachment_data,
    render_personalized_html,
    render_personalized_text,
)

UPLOAD_ROOT = Path(__file__).resolve().parents[2] / "uploads"
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024

router = APIRouter(prefix="/campaigns", tags=["Campaigns"])


def _build_stats_map(db: Session, campaign_ids: list[int]) -> dict[int, CampaignStats]:
    stats_map: dict[int, CampaignStats] = {cid: CampaignStats() for cid in campaign_ids}
    if not campaign_ids:
        return stats_map
    rows = db.execute(
        select(ScheduledEmail.campaign_id, ScheduledEmail.status, func.count(ScheduledEmail.id))
        .where(ScheduledEmail.campaign_id.in_(campaign_ids))
        .group_by(ScheduledEmail.campaign_id, ScheduledEmail.status)
    ).all()
    for cid, item_status, count in rows:
        stats = stats_map[cid]
        stats.total_recipients += count
        if item_status == "sent":
            stats.sent += count
        elif item_status == "pending":
            stats.pending += count
        elif item_status == "queued":
            stats.queued += count
        elif item_status == "failed":
            stats.failed += count
        elif item_status == "bounced":
            stats.bounced += count
        elif item_status == "cancelled":
            stats.cancelled += count
        elif item_status == "skipped_unsubscribed":
            stats.skipped_unsubscribed += count
    return stats_map


def _to_campaign_read(
    db: Session,
    campaign: Campaign,
    precomputed_stats: CampaignStats | None = None,
) -> CampaignRead:
    stats = precomputed_stats or _build_stats_map(db, [campaign.id])[campaign.id]
    return CampaignRead(
        id=campaign.id,
        group_id=campaign.group_id,
        group_name=campaign.group.name if campaign.group else None,
        sender_profile_id=campaign.sender_profile_id,
        name=campaign.name,
        sender_email=campaign.sender_email,
        sender_name=campaign.sender_name,
        subject=campaign.subject,
        body_html=campaign.body_html,
        min_delay_seconds=campaign.min_delay_seconds,
        max_delay_seconds=campaign.max_delay_seconds,
        status=campaign.status,
        scheduled_start_at=campaign.scheduled_start_at,
        started_at=campaign.started_at,
        completed_at=campaign.completed_at,
        created_at=campaign.created_at,
        updated_at=campaign.updated_at,
        stats=stats,
        attachments=[AttachmentRead.model_validate(a) for a in (campaign.attachments or [])],
    )


def _get_user_campaign(db: Session, campaign_id: int, user_id: int) -> Campaign:
    campaign = db.execute(
        select(Campaign)
        .options(selectinload(Campaign.group), selectinload(Campaign.attachments))
        .where(Campaign.id == campaign_id, Campaign.user_id == user_id)
    ).scalar_one_or_none()
    if campaign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
    return campaign


def _attach_files_to_campaign(
    db: Session, user_id: int, campaign_id: int, attachment_ids: list[int]
) -> None:
    if not attachment_ids:
        return
    rows = (
        db.execute(
            select(CampaignAttachment).where(
                CampaignAttachment.user_id == user_id,
                CampaignAttachment.id.in_(attachment_ids),
            )
        )
        .scalars()
        .all()
    )
    if len(rows) != len(set(attachment_ids)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more uploaded attachments were not found",
        )

    existing_for_campaign = (
        db.execute(
            select(CampaignAttachment).where(
                CampaignAttachment.campaign_id == campaign_id
            )
        )
        .scalars()
        .all()
    )
    existing_paths = {a.storage_path for a in existing_for_campaign}

    for att in rows:
        if att.campaign_id == campaign_id or att.storage_path in existing_paths:
            continue
        # Clone source attachment so reusable template attachments & other campaigns
        # stay intact even if one campaign is later edited or deleted.
        cloned = CampaignAttachment(
            user_id=user_id,
            campaign_id=campaign_id,
            filename=att.filename,
            content_type=att.content_type,
            file_size=att.file_size,
            storage_path=att.storage_path,
        )
        db.add(cloned)
        existing_paths.add(att.storage_path)


@router.post("/attachments", response_model=list[AttachmentRead], status_code=status.HTTP_201_CREATED)
async def upload_attachments(
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[AttachmentRead]:
    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select at least one file to attach",
        )

    user_dir = UPLOAD_ROOT / str(current_user.id)
    user_dir.mkdir(parents=True, exist_ok=True)
    created: list[CampaignAttachment] = []

    for upload in files:
        content = await upload.read()
        if not content:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"File '{upload.filename}' is empty",
            )
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File '{upload.filename}' exceeds the 15 MB per-file limit",
            )

        original_name = Path(upload.filename or "attachment.bin").name
        stored_name = f"{uuid.uuid4().hex}_{original_name}"
        stored_path = user_dir / stored_name
        stored_path.write_bytes(content)

        record = CampaignAttachment(
            user_id=current_user.id,
            filename=original_name,
            content_type=upload.content_type or "application/octet-stream",
            file_size=len(content),
            storage_path=str(stored_path),
        )
        db.add(record)
        created.append(record)

    db.commit()
    for rec in created:
        db.refresh(rec)
    return [AttachmentRead.model_validate(rec) for rec in created]


@router.delete("/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_attachment(
    attachment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    record = db.get(CampaignAttachment, attachment_id)
    if record is None or record.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attachment not found",
        )
    other_refs = db.execute(
        select(func.count(CampaignAttachment.id)).where(
            CampaignAttachment.storage_path == record.storage_path,
            CampaignAttachment.id != record.id,
        )
    ).scalar_one()
    file_path = Path(record.storage_path)
    if other_refs == 0 and file_path.is_file():
        file_path.unlink(missing_ok=True)
    db.delete(record)
    db.commit()


@router.get("", response_model=list[CampaignRead])
def list_campaigns(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[CampaignRead]:
    campaigns = (
        db.execute(
            select(Campaign)
            .options(selectinload(Campaign.group), selectinload(Campaign.attachments))
            .where(Campaign.user_id == current_user.id)
            .order_by(Campaign.created_at.desc(), Campaign.id.desc())
        )
        .scalars()
        .all()
    )
    stats_map = _build_stats_map(db, [c.id for c in campaigns])
    return [_to_campaign_read(db, c, stats_map[c.id]) for c in campaigns]


@router.post("", response_model=CampaignRead, status_code=status.HTTP_201_CREATED)
def create_campaign(
    payload: CampaignCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    if payload.group_id is not None:
        group = db.get(ContactGroup, payload.group_id)
        if group is None or group.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Selected contact group not found",
            )

    sender_profile: SenderProfile | None = None
    if payload.sender_profile_id is not None:
        sender_profile = db.get(SenderProfile, payload.sender_profile_id)
        if sender_profile is None or sender_profile.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Selected sender profile not found",
            )
    else:
        sender_profile = db.execute(
            select(SenderProfile).where(
                SenderProfile.user_id == current_user.id,
                SenderProfile.is_default.is_(True),
            )
        ).scalar_one_or_none()

    resolved_sender_email = (
        payload.sender_email.lower().strip()
        if payload.sender_email
        else (sender_profile.sender_email if sender_profile else current_user.email)
    )
    resolved_sender_name = (
        payload.sender_name.strip()
        if payload.sender_name is not None
        else (sender_profile.sender_name if sender_profile else current_user.name)
    )

    campaign = Campaign(
        user_id=current_user.id,
        group_id=payload.group_id,
        sender_profile_id=sender_profile.id if sender_profile else payload.sender_profile_id,
        name=payload.name.strip(),
        sender_email=resolved_sender_email,
        sender_name=resolved_sender_name,
        subject=payload.subject.strip(),
        body_html=payload.body_html,
        min_delay_seconds=payload.min_delay_seconds,
        max_delay_seconds=payload.max_delay_seconds,
        scheduled_start_at=payload.scheduled_start_at,
        status="draft",
    )
    db.add(campaign)
    db.flush()
    _attach_files_to_campaign(db, current_user.id, campaign.id, payload.attachment_ids)
    db.commit()
    db.expire_all()
    campaign = _get_user_campaign(db, campaign.id, current_user.id)
    return _to_campaign_read(db, campaign)


@router.get("/{campaign_id}", response_model=CampaignRead)
def get_campaign(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    return _to_campaign_read(db, campaign)


@router.patch("/{campaign_id}", response_model=CampaignRead)
def update_campaign(
    campaign_id: int,
    payload: CampaignUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    if campaign.status == "running":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pause a running campaign before editing its email or attachments",
        )

    if "group_id" in payload.model_fields_set:
        if payload.group_id is None:
            campaign.group_id = None
        else:
            group = db.get(ContactGroup, payload.group_id)
            if group is None or group.user_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Selected contact group not found",
                )
            campaign.group_id = payload.group_id
    if "sender_profile_id" in payload.model_fields_set:
        if payload.sender_profile_id is None:
            campaign.sender_profile_id = None
        else:
            sender_profile = db.get(SenderProfile, payload.sender_profile_id)
            if sender_profile is None or sender_profile.user_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Selected sender profile not found",
                )
            campaign.sender_profile_id = sender_profile.id
    if payload.name is not None:
        campaign.name = payload.name.strip()
    if payload.sender_email is not None:
        campaign.sender_email = payload.sender_email.lower().strip()
    if payload.sender_name is not None:
        campaign.sender_name = payload.sender_name.strip()
    if payload.subject is not None:
        campaign.subject = payload.subject.strip()
    if payload.body_html is not None:
        campaign.body_html = payload.body_html
    if payload.min_delay_seconds is not None:
        campaign.min_delay_seconds = payload.min_delay_seconds
    if payload.max_delay_seconds is not None:
        campaign.max_delay_seconds = payload.max_delay_seconds
    if "scheduled_start_at" in payload.model_fields_set:
        campaign.scheduled_start_at = payload.scheduled_start_at
    if payload.attachment_ids is not None:
        requested_paths: set[str] = set()
        if payload.attachment_ids:
            requested_rows = (
                db.execute(
                    select(CampaignAttachment).where(
                        CampaignAttachment.user_id == current_user.id,
                        CampaignAttachment.id.in_(payload.attachment_ids),
                    )
                )
                .scalars()
                .all()
            )
            if len(requested_rows) != len(set(payload.attachment_ids)):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="One or more uploaded attachments were not found",
                )
            requested_paths = {r.storage_path for r in requested_rows}

        for existing_att in list(campaign.attachments):
            if (
                existing_att.id not in payload.attachment_ids
                and existing_att.storage_path not in requested_paths
            ):
                db.delete(existing_att)
        db.flush()
        _attach_files_to_campaign(db, current_user.id, campaign.id, payload.attachment_ids)

    if campaign.max_delay_seconds < campaign.min_delay_seconds:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="max_delay_seconds must be >= min_delay_seconds",
        )

    db.commit()
    db.expire_all()
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    return _to_campaign_read(db, campaign)


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_campaign(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    if campaign.status == "running":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pause or cancel a running campaign before deleting it",
        )
    db.delete(campaign)
    db.commit()


@router.post("/{campaign_id}/start", response_model=CampaignRead)
def start_campaign(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    updated = scheduler_service.start_campaign(db, campaign)
    return _to_campaign_read(db, updated)


@router.post("/{campaign_id}/pause", response_model=CampaignRead)
def pause_campaign(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    updated = scheduler_service.pause_campaign(db, campaign)
    return _to_campaign_read(db, updated)


@router.post("/{campaign_id}/resume", response_model=CampaignRead)
def resume_campaign(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    updated = scheduler_service.resume_campaign(db, campaign)
    return _to_campaign_read(db, updated)


@router.post("/{campaign_id}/cancel", response_model=CampaignRead)
def cancel_campaign(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    updated = scheduler_service.cancel_campaign(db, campaign)
    return _to_campaign_read(db, updated)


@router.post("/{campaign_id}/restart", response_model=CampaignRead)
def restart_campaign(
    campaign_id: int,
    mode: str = Query(default="all", pattern="^(all|retry_unsuccessful)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CampaignRead:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    updated = scheduler_service.restart_campaign(db, campaign, mode=mode)
    return _to_campaign_read(db, updated)


@router.get("/{campaign_id}/logs", response_model=list[EmailLogRead])
def get_campaign_logs(
    campaign_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[EmailLogRead]:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    scheduled_items = (
        db.execute(
            select(ScheduledEmail)
            .options(selectinload(ScheduledEmail.logs))
            .where(ScheduledEmail.campaign_id == campaign.id)
            .order_by(ScheduledEmail.scheduled_at.asc(), ScheduledEmail.id.asc())
        )
        .scalars()
        .all()
    )

    results: list[EmailLogRead] = []
    for item in scheduled_items:
        latest_log: EmailLog | None = item.logs[-1] if item.logs else None
        results.append(
            EmailLogRead(
                id=latest_log.id if latest_log else item.id,
                scheduled_email_id=item.id,
                recipient_email=item.recipient_email,
                recipient_name=item.recipient_name,
                delay_seconds=item.delay_seconds,
                scheduled_at=item.scheduled_at,
                scheduled_status=item.status,
                provider=latest_log.provider if latest_log else None,
                provider_message_id=latest_log.provider_message_id if latest_log else None,
                error=latest_log.error if latest_log else None,
                sent_at=latest_log.sent_at if latest_log else None,
            )
        )
    return results


@router.post("/preview", response_model=PreviewEmailResponse)
def preview_email(
    payload: PreviewEmailRequest,
    current_user: User = Depends(get_current_user),
) -> PreviewEmailResponse:
    return PreviewEmailResponse(
        rendered_subject=render_personalized_text(
            payload.subject,
            name=payload.sample_name,
            email=payload.sample_email,
            unsubscribe_url="http://localhost:8000/emails/unsubscribe?token=preview",
        ),
        rendered_html=render_personalized_html(
            payload.body_html,
            name=payload.sample_name,
            email=payload.sample_email,
            unsubscribe_url="http://localhost:8000/emails/unsubscribe?token=preview",
            append_unsubscribe_footer=True,
        ),
    )


@router.post("/{campaign_id}/test-email")
def send_campaign_test_email(
    campaign_id: int,
    payload: TestEmailRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    campaign = _get_user_campaign(db, campaign_id, current_user.id)
    sender_profile_id = payload.sender_profile_id or campaign.sender_profile_id
    sender_profile = (
        db.get(SenderProfile, sender_profile_id)
        if sender_profile_id
        else db.execute(
            select(SenderProfile).where(
                SenderProfile.user_id == current_user.id,
                SenderProfile.is_default.is_(True),
            )
        ).scalar_one_or_none()
    )
    provider = get_email_provider(payload.provider, sender_profile=sender_profile)
    rendered_subject = render_personalized_text(
        campaign.subject,
        name=payload.sample_name,
        email=payload.to_email,
    )
    rendered_html = render_personalized_html(
        campaign.body_html,
        name=payload.sample_name,
        email=payload.to_email,
    )
    attachments = load_attachment_data(campaign.attachments or [])
    try:
        result = provider.send_email(
            from_email=payload.sender_email or campaign.sender_email,
            from_name=payload.sender_name or campaign.sender_name,
            to_email=payload.to_email,
            to_name=payload.sample_name,
            subject=f"[TEST] {rendered_subject}",
            html_body=rendered_html,
            attachments=attachments,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to send test email: {exc}",
        ) from exc

    return {
        "status": "sent",
        "provider": result.provider,
        "provider_message_id": result.provider_message_id,
    }
