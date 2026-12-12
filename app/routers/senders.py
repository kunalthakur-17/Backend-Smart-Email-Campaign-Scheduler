from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.security import get_current_user
from app.database import get_db
from app.models.sender_profile import SenderProfile
from app.models.user import User
from app.schemas.sender_profile import (
    SenderProfileCreate,
    SenderProfileRead,
    SenderProfileUpdate,
)

router = APIRouter(prefix="/senders", tags=["Sender Profiles"])


def _to_read(profile: SenderProfile) -> SenderProfileRead:
    return SenderProfileRead(
        id=profile.id,
        label=profile.label,
        sender_name=profile.sender_name,
        sender_email=profile.sender_email,
        provider=profile.provider,
        smtp_host=profile.smtp_host,
        smtp_port=profile.smtp_port,
        smtp_user=profile.smtp_user,
        has_smtp_password=bool(profile.smtp_password),
        has_api_key=bool(profile.api_key),
        is_default=profile.is_default,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


def _clear_default_flag(db: Session, user_id: int) -> None:
    db.execute(
        update(SenderProfile)
        .where(SenderProfile.user_id == user_id)
        .values(is_default=False)
    )


@router.get("", response_model=list[SenderProfileRead])
def list_sender_profiles(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[SenderProfileRead]:
    profiles = (
        db.execute(
            select(SenderProfile)
            .where(SenderProfile.user_id == current_user.id)
            .order_by(SenderProfile.is_default.desc(), SenderProfile.id.asc())
        )
        .scalars()
        .all()
    )
    return [_to_read(p) for p in profiles]


@router.post("", response_model=SenderProfileRead, status_code=status.HTTP_201_CREATED)
def create_sender_profile(
    payload: SenderProfileCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SenderProfileRead:
    existing_any = db.execute(
        select(SenderProfile.id).where(SenderProfile.user_id == current_user.id)
    ).first()
    should_be_default = payload.is_default or existing_any is None
    if should_be_default:
        _clear_default_flag(db, current_user.id)

    profile = SenderProfile(
        user_id=current_user.id,
        label=payload.label.strip(),
        sender_name=payload.sender_name.strip(),
        sender_email=payload.sender_email.lower().strip(),
        provider=payload.provider,
        smtp_host=payload.smtp_host.strip() or "smtp.gmail.com",
        smtp_port=payload.smtp_port,
        smtp_user=(payload.smtp_user or payload.sender_email).strip(),
        smtp_password=payload.smtp_password.strip(),
        api_key=payload.api_key.strip(),
        is_default=should_be_default,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return _to_read(profile)


@router.patch("/{profile_id}", response_model=SenderProfileRead)
def update_sender_profile(
    profile_id: int,
    payload: SenderProfileUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SenderProfileRead:
    profile = db.get(SenderProfile, profile_id)
    if profile is None or profile.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sender profile not found",
        )

    if payload.is_default is True:
        _clear_default_flag(db, current_user.id)
        profile.is_default = True
    elif payload.is_default is False:
        profile.is_default = False

    if payload.label is not None:
        profile.label = payload.label.strip()
    if payload.sender_name is not None:
        profile.sender_name = payload.sender_name.strip()
    if payload.sender_email is not None:
        profile.sender_email = payload.sender_email.lower().strip()
        if not payload.smtp_user:
            profile.smtp_user = profile.sender_email
    if payload.provider is not None:
        profile.provider = payload.provider
    if payload.smtp_host is not None:
        profile.smtp_host = payload.smtp_host.strip() or "smtp.gmail.com"
    if payload.smtp_port is not None:
        profile.smtp_port = payload.smtp_port
    if payload.smtp_user is not None:
        profile.smtp_user = payload.smtp_user.strip()
    if payload.smtp_password is not None and payload.smtp_password.strip() != "":
        profile.smtp_password = payload.smtp_password.strip()
    if payload.api_key is not None and payload.api_key.strip() != "":
        profile.api_key = payload.api_key.strip()

    db.commit()
    db.refresh(profile)
    return _to_read(profile)


@router.post("/{profile_id}/set-default", response_model=SenderProfileRead)
def set_default_sender_profile(
    profile_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SenderProfileRead:
    profile = db.get(SenderProfile, profile_id)
    if profile is None or profile.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sender profile not found",
        )
    _clear_default_flag(db, current_user.id)
    profile.is_default = True
    db.commit()
    db.refresh(profile)
    return _to_read(profile)


@router.delete("/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_sender_profile(
    profile_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    profile = db.get(SenderProfile, profile_id)
    if profile is None or profile.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sender profile not found",
        )
    was_default = profile.is_default
    db.delete(profile)
    db.flush()

    if was_default:
        replacement = (
            db.execute(
                select(SenderProfile)
                .where(SenderProfile.user_id == current_user.id)
                .order_by(SenderProfile.id.asc())
            )
            .scalars()
            .first()
        )
        if replacement is not None:
            replacement.is_default = True
    db.commit()
