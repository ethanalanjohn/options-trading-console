"""
db/session.py — SQLAlchemy engine + session factory.
Provides get_db() as a FastAPI dependency and create_all_tables() for init.
"""
from __future__ import annotations
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

# ---------------------------------------------------------------------------
# Engine setup
# ---------------------------------------------------------------------------
_DB_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "irondesk.db"
_DB_URL = f"sqlite:///{_DB_PATH}"

_engine = create_engine(
    _DB_URL,
    connect_args={"check_same_thread": False},
    echo=False,
)

# Enable WAL for concurrent reads during scheduler writes
@event.listens_for(_engine, "connect")
def _set_sqlite_pragma(dbapi_conn, _):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=False)


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

def create_all_tables() -> None:
    """Create all tables if they don't already exist (idempotent)."""
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=_engine)


@contextmanager
def get_session() -> Generator[Session, None, None]:
    """Context-manager session: commits on success, rolls back on error."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: yields a session, closes after request."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
