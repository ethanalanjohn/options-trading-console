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

Stage 6 phase B adds eventcal_calibration_v1 (pre-registration §6): new and
additive, created by create_all, append-only with the
calibration_contracts.CALIBRATION_TRIGGERS (BEFORE UPDATE / BEFORE DELETE
abort + the BEFORE INSERT no-replace guard).
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Index, Integer, String, Text, UniqueConstraint, event, inspect, text
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models import Base
from backend.eventcal.calibration_contracts import CALIBRATION_TRIGGERS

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


class EventConflictV2(Base):
    """Stage 5 — provider-conflict RECORDS (CALENDAR_DATA_QUALITY.md §4),
    APPEND-ONLY (trg_ecf2_no_update/no_delete).  One row per state change of
    one conflict: action='opened' when eventcal_verify first detects two
    sources asserting incompatible values for one real-world event,
    action='closed' when a later re-fetch (or a manual entry with basis) no
    longer shows the disagreement.  Never closed by time.  A conflict is OPEN
    iff its latest row (highest id per conflict_key) is 'opened'."""
    __tablename__ = "event_conflict_v2"
    __table_args__ = (Index("ix_event_conflict_v2_key", "conflict_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conflict_key: Mapped[str] = mapped_column(String(200), nullable=False)   # deterministic (kind|type|sides)
    action: Mapped[str] = mapped_column(String(10), nullable=False)          # opened|closed
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)     # UTC
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)            # see CONFLICT_KINDS
    detail: Mapped[str] = mapped_column(Text, nullable=False)                # JSON: both sides as asserted
    basis: Mapped[str] = mapped_column(Text, nullable=False)                 # why opened / why closed
    entered_by: Mapped[str] = mapped_column(String(40), nullable=False)      # "job:eventcal_verify" | "manual:<n>"


class EventcalJobRunV2(Base):
    """Stage 5 — one row per FINISHED eventcal scheduler job run
    (eventcal_refresh / eventcal_verify / eventcal_horizon_watch), APPEND-ONLY
    (trg_ejr2_no_update/no_delete).  Written once, complete, at the end of the
    run: the audit trail of what the scheduler did while the laptop was awake,
    and the stale-run guard's memory across restarts (a verify that ran this
    week is not re-run by a --reload restart)."""
    __tablename__ = "eventcal_job_run_v2"
    __table_args__ = (Index("ix_eventcal_job_run_v2_job_ts", "job", "started_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job: Mapped[str] = mapped_column(String(40), nullable=False)             # eventcal_refresh|verify|horizon_watch
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)         # cron|startup|manual|test
    started_at: Mapped[str] = mapped_column(String(40), nullable=False)      # UTC
    finished_at: Mapped[str] = mapped_column(String(40), nullable=False)     # UTC
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)         # ok|partial|failed|nothing_due|skipped
    summary: Mapped[str] = mapped_column(Text, nullable=False)               # JSON summary of the run


class EventcalAlertV2(Base):
    """Part 12 ALERTS — one row per distinct alert FACT, APPEND-ONLY except the
    one-time acknowledgement stamp (trg_eal2_ack_only / trg_eal2_no_delete).
    dedup_key is UNIQUE: re-evaluating the same underlying fact (a re-run of
    the generator, a wake-up firing several jobs) can never insert a second
    row.  Delivery is in-app only (/api/calendar/alerts, the calendar page's
    alerts panel and the tab badge) — no e-mail, push or external service."""
    __tablename__ = "eventcal_alert_v2"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uq_eventcal_alert_v2_key"),
        Index("ix_eventcal_alert_v2_seen", "first_seen"),
        CheckConstraint("level IN ('INFO', 'WARN', 'CRITICAL')", name="ck_eal2_level"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dedup_key: Mapped[str] = mapped_column(String(240), nullable=False)      # the underlying fact
    kind: Mapped[str] = mapped_column(String(40), nullable=False)            # alerts.ALERT_KINDS
    level: Mapped[str] = mapped_column(String(10), nullable=False)           # INFO|WARN|CRITICAL
    first_seen: Mapped[str] = mapped_column(String(40), nullable=False)      # UTC, when the generator saw it
    title: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)               # JSON incl. source links
    event_uid: Mapped[Optional[str]] = mapped_column(String(80))
    run_trigger: Mapped[str] = mapped_column(String(40), nullable=False)     # which job run raised it
    acknowledged_at: Mapped[Optional[str]] = mapped_column(String(40))       # the ONLY mutable column (once)


class EventcalAlertStateV2(Base):
    """The alert generator's memory, APPEND-ONLY (trg_eas2_no_update /
    no_delete): one row each time an observed state CHANGES (Surprise
    Vulnerability band, Calendar Confidence below/above 70 per profile, the
    Tail Risk state, the gate-13 verdict per (profile, future session)) plus
    the 'baseline' row of the first run (discoveries / revisions recorded
    before it are history, not news).  A crossing / flip is detected against
    the latest row of its key, so a re-run that sees no change writes nothing."""
    __tablename__ = "eventcal_alert_state_v2"
    __table_args__ = (Index("ix_eventcal_alert_state_v2_key", "state_key", "id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    state_key: Mapped[str] = mapped_column(String(160), nullable=False)
    value: Mapped[str] = mapped_column(String(40), nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)     # UTC
    detail: Mapped[Optional[str]] = mapped_column(Text)                      # JSON


class EventcalAdminAuditV2(Base):
    """Part 13 ADMINISTRATION audit trail for actions that are not event
    revisions (a manual event entry is itself a revision in event_revision_v2):
    source enable/disable (config-backed: config.toml [eventcal]
    disabled_sources — never deletes data) and the per-source verification
    trigger.  APPEND-ONLY (trg_eaa2_no_update / no_delete).  Every row: user
    action, timestamp, previous value, new value, reason."""
    __tablename__ = "eventcal_admin_audit_v2"
    __table_args__ = (Index("ix_eventcal_admin_audit_v2_target", "target", "id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)     # UTC
    action: Mapped[str] = mapped_column(String(40), nullable=False)          # source_enable|source_disable|source_verify
    target: Mapped[str] = mapped_column(String(80), nullable=False)          # e.g. the source_id
    entered_by: Mapped[str] = mapped_column(String(60), nullable=False)      # "manual:<name>"
    previous_value: Mapped[Optional[str]] = mapped_column(Text)
    new_value: Mapped[Optional[str]] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


ALERT_LEVELS = ("INFO", "WARN", "CRITICAL")


CONFLICT_ACTIONS = ("opened", "closed")
CONFLICT_KINDS = ("date_disagreement", "time_disagreement", "cancel_vs_scheduled")
JOB_RUN_OUTCOMES = ("ok", "partial", "failed", "nothing_due", "skipped")


class EventcalCalibrationV1(Base):   # Stage 6 phase B — docs/EVENTCAL_PREREGISTRATION.md §6
    """One row per (calibration run, indicator): every number of the frozen
    pre-registration's measurement, the verdict (VALIDATED | PROVISIONAL) and
    the hashes it was measured under.  APPEND-ONLY: BEFORE UPDATE / BEFORE
    DELETE triggers RAISE(ABORT) and a BEFORE INSERT guard
    (calibration_contracts.CALIBRATION_TRIGGERS) refuses a second row with the
    same (calibration_id, run_id, indicator) or id, so INSERT OR REPLACE cannot
    overwrite a row even on a raw connection.  A label is read through
    calibration_contracts.label_for (latest row per indicator)."""
    __tablename__ = "eventcal_calibration_v1"
    __table_args__ = (
        UniqueConstraint("calibration_id", "run_id", "indicator", name="uq_eventcal_calibration_v1"),
        Index("ix_eventcal_calibration_v1_indicator", "indicator", "id"),
        CheckConstraint("verdict IN ('VALIDATED', 'PROVISIONAL')", name="ck_eventcal_calibration_v1_verdict"),
        CheckConstraint("indicator IN ('SER', 'SV', 'COMPOSITE', 'CC')", name="ck_eventcal_calibration_v1_indicator"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    calibration_id: Mapped[str] = mapped_column(String(40), nullable=False)     # "EVENTCAL_CALIBRATION_V1"
    run_id: Mapped[str] = mapped_column(String(80), nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)        # UTC
    indicator: Mapped[str] = mapped_column(String(20), nullable=False)          # SER | SV | COMPOSITE | CC
    verdict: Mapped[str] = mapped_column(String(12), nullable=False)            # VALIDATED | PROVISIONAL
    prereg_path: Mapped[str] = mapped_column(Text, nullable=False)
    prereg_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    amendments_json: Mapped[str] = mapped_column(Text, nullable=False)
    reconstruction_run_key: Mapped[str] = mapped_column(String(64), nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    code_json: Mapped[str] = mapped_column(Text, nullable=False)
    data_json: Mapped[str] = mapped_column(Text, nullable=False)
    sample_json: Mapped[str] = mapped_column(Text, nullable=False)
    criteria_json: Mapped[str] = mapped_column(Text, nullable=False)
    halves_json: Mapped[str] = mapped_column(Text, nullable=False)
    secondary_json: Mapped[str] = mapped_column(Text, nullable=False)
    inference_json: Mapped[str] = mapped_column(Text, nullable=False)
    leakage_audit_json: Mapped[str] = mapped_column(Text, nullable=False)
    report_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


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

def _append_only(table: str, abbrev: str) -> tuple[str, str]:
    return (f"CREATE TRIGGER IF NOT EXISTS trg_{abbrev}_no_update BEFORE UPDATE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END",
            f"CREATE TRIGGER IF NOT EXISTS trg_{abbrev}_no_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END")


_CONFLICT_TRIGGERS = _append_only("event_conflict_v2", "ecf2")
_JOBRUN_TRIGGERS = _append_only("eventcal_job_run_v2", "ejr2")

_ALERT_STATE_TRIGGERS = _append_only("eventcal_alert_state_v2", "eas2")
_ADMIN_AUDIT_TRIGGERS = _append_only("eventcal_admin_audit_v2", "eaa2")


def _alert_triggers() -> tuple[str, str]:
    """eventcal_alert_v2: DELETE always aborts; UPDATE aborts unless every
    other column is unchanged and acknowledged_at goes NULL -> a value (the
    one-time acknowledgement stamp; never cleared, never re-stamped)."""
    cols = [c.name for c in EventcalAlertV2.__table__.columns if c.name != "acknowledged_at"]
    same = " AND ".join(f'NEW."{c}" IS OLD."{c}"' for c in cols)
    return ("CREATE TRIGGER IF NOT EXISTS trg_eal2_ack_only BEFORE UPDATE ON eventcal_alert_v2 "
            f"WHEN NOT ({same} AND OLD.acknowledged_at IS NULL AND NEW.acknowledged_at IS NOT NULL) "
            "BEGIN SELECT RAISE(ABORT, 'eventcal_alert_v2 is append-only: only the one-time acknowledged_at "
            "stamp may be set'); END",
            "CREATE TRIGGER IF NOT EXISTS trg_eal2_no_delete BEFORE DELETE ON eventcal_alert_v2 "
            "BEGIN SELECT RAISE(ABORT, 'eventcal_alert_v2 is append-only'); END")


_ALERT_TRIGGERS = _alert_triggers()

_PART12_TABLE_TRIGGERS = (("eventcal_alert_v2", _ALERT_TRIGGERS),
                          ("eventcal_alert_state_v2", _ALERT_STATE_TRIGGERS),
                          ("eventcal_admin_audit_v2", _ADMIN_AUDIT_TRIGGERS))
_PART12_TRIGGERS = _ALERT_TRIGGERS + _ALERT_STATE_TRIGGERS + _ADMIN_AUDIT_TRIGGERS

_ALL_TRIGGERS = (_REVISION_TRIGGERS + _FETCHLOG_TRIGGERS + _CONFLICT_TRIGGERS + _JOBRUN_TRIGGERS
                 + _ALERT_TRIGGERS + _ALERT_STATE_TRIGGERS + _ADMIN_AUDIT_TRIGGERS)


@event.listens_for(EventRevisionV2.__table__, "after_create")
def _erv2_after_create(target, connection, **kw):
    for ddl in _REVISION_TRIGGERS:
        connection.execute(text(ddl))


@event.listens_for(EventFetchLogV2.__table__, "after_create")
def _efl2_after_create(target, connection, **kw):
    for ddl in _FETCHLOG_TRIGGERS:
        connection.execute(text(ddl))


@event.listens_for(EventConflictV2.__table__, "after_create")
def _ecf2_after_create(target, connection, **kw):
    for ddl in _CONFLICT_TRIGGERS:
        connection.execute(text(ddl))


@event.listens_for(EventcalJobRunV2.__table__, "after_create")
def _ejr2_after_create(target, connection, **kw):
    for ddl in _JOBRUN_TRIGGERS:
        connection.execute(text(ddl))


def _ddl_listener(ddls):
    def _after_create(target, connection, **kw):
        for ddl in ddls:
            connection.execute(text(ddl))
    return _after_create


event.listen(EventcalAlertV2.__table__, "after_create", _ddl_listener(_ALERT_TRIGGERS))
event.listen(EventcalAlertStateV2.__table__, "after_create", _ddl_listener(_ALERT_STATE_TRIGGERS))
event.listen(EventcalAdminAuditV2.__table__, "after_create", _ddl_listener(_ADMIN_AUDIT_TRIGGERS))


@event.listens_for(EventcalCalibrationV1.__table__, "after_create")
def _ecal_after_create(target, connection, **kw):
    for ddl in CALIBRATION_TRIGGERS:
        connection.execute(text(ddl))


EVENTCAL_TABLES = (EventSourceV2.__table__, EventV2.__table__, EventRevisionV2.__table__,
                   EventFetchLogV2.__table__, EventOutcomeV2.__table__,
                   EventConflictV2.__table__, EventcalJobRunV2.__table__,
                   EventcalAlertV2.__table__, EventcalAlertStateV2.__table__, EventcalAdminAuditV2.__table__)


def _sync_trigger(conn, ddl: str) -> bool:
    """CREATE TRIGGER IF NOT EXISTS keeps a STALE trigger (e.g. trg_eal2_ack_only
    with an older column list).  On SQLite: compare the stored sql with the
    current DDL and, when they differ, DROP and re-CREATE it in one savepoint
    (a failing CREATE restores the old trigger).  True when replaced."""
    if conn.dialect.name != "sqlite":
        conn.execute(text(ddl))
        return False
    name = ddl.split()[5]                                  # CREATE TRIGGER IF NOT EXISTS <name> ...
    want = ddl.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
    have = conn.execute(text("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = :n"),
                        {"n": name}).scalar()
    if have is None:
        conn.execute(text(ddl))
        return False
    if " ".join(have.split()) == " ".join(want.split()):
        return False
    conn.execute(text("SAVEPOINT eventcal_trg_sync"))
    try:
        conn.execute(text(f'DROP TRIGGER "{name}"'))
        conn.execute(text(want))
    except Exception:
        conn.execute(text("ROLLBACK TO eventcal_trg_sync"))
        conn.execute(text("RELEASE eventcal_trg_sync"))
        raise
    conn.execute(text("RELEASE eventcal_trg_sync"))
    return True


def ensure_eventcal_triggers(bind) -> None:
    """Additive: create the append-only triggers on an existing DB (idempotent),
    exactly as forecast.registry.ensure_tables / rules.models.ensure_rule_triggers
    do for their tables; a trigger whose stored sql differs from the current
    DDL is replaced (_sync_trigger)."""
    with bind.begin() as c:
        for ddl in _ALL_TRIGGERS[:len(_ALL_TRIGGERS) - len(_PART12_TRIGGERS)]:
            _sync_trigger(c, ddl)
        # Part 12/13 tables (alerts, alert state, admin audit): a DB that does
        # not have them yet (an isolated test DB built table by table) is left
        # alone — create_all makes them, and their after_create hooks add these.
        present = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))} \
            if bind.dialect.name == "sqlite" else None
        for table, ddls in _PART12_TABLE_TRIGGERS:
            if present is None or table in present:
                for ddl in ddls:
                    _sync_trigger(c, ddl)
        if inspect(c).has_table(EventcalCalibrationV1.__tablename__):
            for ddl in CALIBRATION_TRIGGERS:          # Stage 6: additive on DBs that have the table
                c.execute(text(ddl))


def ensure_calibration_table(bind) -> None:
    """Create eventcal_calibration_v1 + its append-only / no-replace triggers
    (idempotent; additive on an existing DB such as a research copy)."""
    EventcalCalibrationV1.__table__.create(bind=bind, checkfirst=True)
    with bind.begin() as c:
        for ddl in CALIBRATION_TRIGGERS:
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
           "EventConflictV2", "EventcalJobRunV2", "EventcalAlertV2", "EventcalAlertStateV2",
           "EventcalAdminAuditV2", "ALERT_LEVELS", "CONFLICT_ACTIONS", "CONFLICT_KINDS", "JOB_RUN_OUTCOMES",
           "STATUSES", "CHANGE_KINDS", "FETCH_OUTCOMES", "ensure_tables", "ensure_eventcal_triggers",
           "EventcalCalibrationV1", "ensure_calibration_table", "EVENTCAL_TABLES"]
