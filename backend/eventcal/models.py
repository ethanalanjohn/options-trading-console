"""
eventcal/models.py — SQLAlchemy models for the event_v2 family (spec §6 DDL).

Conventions (spec §2 / §6): SQLAlchemy 2.x Mapped/mapped_column, integer
autoincrement PKs, ISO-string UTC timestamps in String(40), String(10) local
dates, UniqueConstraint/Index in __table_args__.  Append-only enforcement on
event_revision_v2 and event_fetch_log_v2 via SQLite BEFORE UPDATE/DELETE
triggers raising ABORT — byte-for-byte the forecast_model_registry pattern
(backend/forecast/registry.py).

Tables register on the app's single Base (backend/db/models.py) and are
created through the normal metadata path: backend/db/session.create_all_tables
imports this module and calls ensure_eventcal_triggers so pre-existing DBs
gain the triggers additively.
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Index, Integer, String, Text, UniqueConstraint, event, text
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models import Base

# Lifecycle states — CALENDAR_DATA_QUALITY.md §1
STATUSES = ("TBA", "ESTIMATED", "PROVISIONAL", "CONFIRMED", "REVISED", "CANCELLED", "COMPLETED")

# Revision change kinds — spec §6
CHANGE_KINDS = ("discovered", "date_change", "time_change", "status_change", "cancel",
                "complete", "verify", "manual_correction")

# Fetch outcomes — spec §6, plus 'ingest_failed': the fetch and parse
# succeeded but writing the batch to the store failed mid-way; store.ingest's
# SAVEPOINT rolled the WHOLE batch back to zero rows and wrote this row
# instead (never a surviving 'ok' row over partial writes).
FETCH_OUTCOMES = ("ok", "parse_failed", "blocked", "timeout", "unchanged", "ingest_failed")


class EventSourceV2(Base):
    """Register row per source (see EVENT_SOURCE_REGISTER.md)."""
    __tablename__ = "event_source_v2"
    __table_args__ = (UniqueConstraint("source_id", name="uq_event_source_v2"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)   # e.g. "BEA_JSON"
    name: Mapped[str] = mapped_column(Text, nullable=False)
    tier: Mapped[int] = mapped_column(Integer, nullable=False)           # 1|2|3|4
    country: Mapped[str] = mapped_column(String(20), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    feed_type: Mapped[str] = mapped_column(String(20), nullable=False)   # json|ics|html|pdf|rss|manual
    access_policy: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_cadence: Mapped[str] = mapped_column(String(40), nullable=False)  # "daily"|"weekly"|"quarterly"|"manual"
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    verified_at: Mapped[Optional[str]] = mapped_column(String(40))       # register verification date
    notes: Mapped[Optional[str]] = mapped_column(Text)


class EventV2(Base):
    """HEAD row: current best view of one real-world event.  Maintained ONLY by
    store.py in the same transaction as its revision append; the revision table
    is the source of truth and the head is a projection of the latest revision."""
    __tablename__ = "event_v2"
    __table_args__ = (
        UniqueConstraint("event_uid", name="uq_event_v2_uid"),
        Index("ix_event_v2_type_date", "event_type", "event_date"),
        CheckConstraint("status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")", name="ck_event_v2_status"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(80), nullable=False)   # "<type>:<date>:<seq>"
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)  # taxonomy (scoring doc §2)
    cluster_key: Mapped[Optional[str]] = mapped_column(String(80))       # dedup/related-event group
    event_date: Mapped[str] = mapped_column(String(10), nullable=False)  # local date of impact
    event_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))      # scheduled instant; NULL = untimed
    origin_tz: Mapped[Optional[str]] = mapped_column(String(40))         # "America/New_York" etc.
    meeting_start: Mapped[Optional[str]] = mapped_column(String(10))     # multi-day meetings:
    meeting_end: Mapped[Optional[str]] = mapped_column(String(10))       #   dates of the meeting itself
    decision_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))   #   publication of the decision
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)   # FK-by-convention → event_source_v2.source_id
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_doc_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    first_discovered: Mapped[str] = mapped_column(String(40), nullable=False)  # when WE first stored it (UTC)
    known_at: Mapped[Optional[str]] = mapped_column(String(40))          # citable PIT basis; NULL = not citable
    known_at_basis: Mapped[Optional[str]] = mapped_column(Text)
    last_verified: Mapped[Optional[str]] = mapped_column(String(40))     # last re-check against the live source
    backfilled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # backfilled=1 → entered from ex-post records: EXCLUDED from historical
    # eligibility except where known_at proves PIT knowledge (spec constraint 5)
    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    gate_exported: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # gate_exported=1 → a seed batch carried this row into event_calendar_v1


class EventRevisionV2(Base):
    """APPEND-ONLY full history: one row per assertion ever made about an event,
    including the first.  PIT reconstruction = latest revision with
    recorded_at <= decision instant.  Protected by trg_erv2_no_update/no_delete."""
    __tablename__ = "event_revision_v2"
    __table_args__ = (
        UniqueConstraint("event_uid", "revision_seq", name="uq_event_revision_v2"),
        Index("ix_event_revision_v2_uid", "event_uid"),
        Index("ix_event_revision_v2_recorded", "recorded_at"),
        CheckConstraint("status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")", name="ck_erv2_status"),
        CheckConstraint("change_kind IN (" + ", ".join(f"'{k}'" for k in CHANGE_KINDS) + ")", name="ck_erv2_kind"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(80), nullable=False)
    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)  # UTC, when this revision entered the DB
    # full snapshot of the asserted fields (same columns as head):
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_date: Mapped[str] = mapped_column(String(10), nullable=False)
    event_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))
    origin_tz: Mapped[Optional[str]] = mapped_column(String(40))
    meeting_start: Mapped[Optional[str]] = mapped_column(String(10))
    meeting_end: Mapped[Optional[str]] = mapped_column(String(10))
    decision_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_doc_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    known_at: Mapped[Optional[str]] = mapped_column(String(40))
    known_at_basis: Mapped[Optional[str]] = mapped_column(Text)
    change_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    change_note: Mapped[Optional[str]] = mapped_column(Text)
    entered_by: Mapped[str] = mapped_column(String(40), nullable=False)   # "fetcher:<source_id>" | "manual:<user>"
    fetch_log_id: Mapped[Optional[int]] = mapped_column(Integer)          # provenance → event_fetch_log_v2.id


class EventFetchLogV2(Base):
    """One row per fetch attempt per source (append-only, trigger-enforced).

    outcome='ingest_failed' records a store-write failure AFTER a successful
    fetch+parse: store.ingest wraps the batch in a SAVEPOINT, so on any
    mid-batch error every head/revision of the batch (and its provisional 'ok'
    log row) is rolled back and this row is the only trace — counts are 0/0
    and `error` carries the exception."""
    __tablename__ = "event_fetch_log_v2"
    __table_args__ = (
        Index("ix_event_fetch_log_v2_src_ts", "source_id", "fetched_at"),
        CheckConstraint("outcome IN (" + ", ".join(f"'{o}'" for o in FETCH_OUTCOMES) + ")", name="ck_efl2_outcome"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)
    fetched_at: Mapped[str] = mapped_column(String(40), nullable=False)   # UTC
    url: Mapped[str] = mapped_column(Text, nullable=False)
    http_status: Mapped[Optional[int]] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)      # ok|parse_failed|blocked|timeout|unchanged|ingest_failed
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    events_seen: Mapped[Optional[int]] = mapped_column(Integer)
    events_new: Mapped[Optional[int]] = mapped_column(Integer)
    events_revised: Mapped[Optional[int]] = mapped_column(Integer)
    error: Mapped[Optional[str]] = mapped_column(Text)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)


class EventOutcomeV2(Base):   # Stage 6 — actuals for surprise measurement
    __tablename__ = "event_outcome_v2"
    __table_args__ = (UniqueConstraint("event_uid", name="uq_event_outcome_v2"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(80), nullable=False)
    announced_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))  # ACTUAL publication instant
    released_value: Mapped[Optional[str]] = mapped_column(Text)          # headline figure, free-form + units
    consensus_value: Mapped[Optional[str]] = mapped_column(Text)
    surprise_note: Mapped[Optional[str]] = mapped_column(Text)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)


# ── append-only triggers (mirroring trg_fmr_no_update / trg_fmr_no_delete) ────

_REVISION_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS trg_erv2_no_update BEFORE UPDATE ON event_revision_v2 "
    "BEGIN SELECT RAISE(ABORT, 'event_revision_v2 is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_erv2_no_delete BEFORE DELETE ON event_revision_v2 "
    "BEGIN SELECT RAISE(ABORT, 'event_revision_v2 is append-only'); END",
)

_FETCHLOG_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS trg_efl2_no_update BEFORE UPDATE ON event_fetch_log_v2 "
    "BEGIN SELECT RAISE(ABORT, 'event_fetch_log_v2 is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_efl2_no_delete BEFORE DELETE ON event_fetch_log_v2 "
    "BEGIN SELECT RAISE(ABORT, 'event_fetch_log_v2 is append-only'); END",
)

_ALL_TRIGGERS = _REVISION_TRIGGERS + _FETCHLOG_TRIGGERS


@event.listens_for(EventRevisionV2.__table__, "after_create")
def _erv2_after_create(target, connection, **kw):
    for ddl in _REVISION_TRIGGERS:
        connection.execute(text(ddl))


@event.listens_for(EventFetchLogV2.__table__, "after_create")
def _efl2_after_create(target, connection, **kw):
    for ddl in _FETCHLOG_TRIGGERS:
        connection.execute(text(ddl))


EVENTCAL_TABLES = (EventSourceV2.__table__, EventV2.__table__, EventRevisionV2.__table__,
                   EventFetchLogV2.__table__, EventOutcomeV2.__table__)


def ensure_eventcal_triggers(bind) -> None:
    """Additive: create the append-only triggers on an existing DB (idempotent),
    exactly as forecast.registry.ensure_tables / rules.models.ensure_rule_triggers
    do for their tables."""
    with bind.begin() as c:
        for ddl in _ALL_TRIGGERS:
            c.execute(text(ddl))


def ensure_tables(bind) -> None:
    """Create the event_v2 family tables + append-only triggers (idempotent).
    The app's normal path (db.session.create_all_tables) covers this via
    Base.metadata.create_all + ensure_eventcal_triggers; this helper exists for
    tests and scripts that bring up an isolated DB."""
    for table in EVENTCAL_TABLES:
        table.create(bind=bind, checkfirst=True)
    ensure_eventcal_triggers(bind)


__all__ = ["EventSourceV2", "EventV2", "EventRevisionV2", "EventFetchLogV2", "EventOutcomeV2",
           "STATUSES", "CHANGE_KINDS", "FETCH_OUTCOMES", "ensure_tables", "ensure_eventcal_triggers",
           "EVENTCAL_TABLES"]
