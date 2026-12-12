from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy import inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()


def _create_engine():
    connect_args = {}
    if settings.DATABASE_URL.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
    return create_engine(
        settings.DATABASE_URL,
        connect_args=connect_args,
        pool_pre_ping=True,
    )


engine = _create_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """Base declarative class for all ORM models."""


def ensure_schema_columns() -> None:
    """Safely add new optional columns to existing tables when upgrading local DBs."""
    inspector = inspect(engine)
    if "campaigns" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("campaigns")}
        if "scheduled_start_at" not in cols:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE campaigns ADD COLUMN scheduled_start_at TIMESTAMP")
                )


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and close it after request completion."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
