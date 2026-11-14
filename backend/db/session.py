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
    # REPLACE's implicit DELETE must fire the append-only BEFORE DELETE
    # triggers (event_revision_v2 / event_fetch_log_v2 / rules tables): SQLite
    # ships with recursive_triggers OFF, which lets INSERT OR REPLACE bypass
    # them silently.
    cursor.execute("PRAGMA recursive_triggers=ON")
    cursor.close()


SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=False)


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

def db_path() -> Path:
    """The app's SQLite file (data/irondesk.db)."""
    return _DB_PATH


def create_all_tables() -> list[str]:
    """Create all tables if they don't already exist, then add any nullable
    column a model gained since the DB was created (idempotent; see
    db/migrate.py).  Returns the columns added."""
    from .migrate import ensure_additive_columns
    # V1 rule store / decision log: NEW tables on the same Base (additive;
    # create_all never alters an existing table).
    import backend.rules.models  # noqa: F401
    # S4: event_calendar_v1 / event_schedule_doc_v1 and forecast_model_registry
    # (NEW tables only; create_all never alters an existing table)
    import backend.rules.events  # noqa: F401
    import backend.forecast.registry  # noqa: F401
    # Stage 2 CALENDAR & EVENT RISK: event_v2 family (NEW tables only, same Base)
    import backend.eventcal.models  # noqa: F401
    # Stage 4 SV history: vol_feature_history (NEW table only, same Base;
    # filled by scripts/backfill_vol_history.py, read by eventcal/fragility.py)
    import backend.history.vol_features  # noqa: F401
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=_engine)
    from backend.rules.models import ensure_rule_triggers
    ensure_rule_triggers(_engine)          # additive: triggers added after S1 reach existing DBs
    from backend.eventcal.models import ensure_eventcal_triggers
    ensure_eventcal_triggers(_engine)      # additive: append-only triggers reach existing DBs
    #                                        (incl. Stage 6 eventcal_calibration_v1: NEW table via
    #                                        create_all, its update/delete/no-replace triggers here)
    from backend.history.vol_features import ensure_vol_history_triggers
    ensure_vol_history_triggers(_engine)   # additive: vol_feature_history append-only triggers
    from backend.rules.events import ensure_v1_pit_hardening
    # Stage 5: last_verified / seed_batch_id stamp columns + append-only
    # triggers on event_calendar_v1 / event_schedule_doc_v1 (existing DBs)
    added = ensure_v1_pit_hardening(_engine)
    return added + ensure_additive_columns(_engine)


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
