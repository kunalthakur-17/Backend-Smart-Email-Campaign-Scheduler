from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    contacts = relationship("Contact", back_populates="user", cascade="all, delete-orphan")
    contact_groups = relationship(
        "ContactGroup", back_populates="user", cascade="all, delete-orphan"
    )
    campaigns = relationship(
        "Campaign", back_populates="user", cascade="all, delete-orphan"
    )
    sender_profiles = relationship(
        "SenderProfile", back_populates="user", cascade="all, delete-orphan"
    )
