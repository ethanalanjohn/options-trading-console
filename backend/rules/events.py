"""
rules/events.py — point-in-time event calendar for the IRON_CONDOR_V1 event gate (step S4).

Sources (both version-controlled, under definitions/):
  events.toml               the taxonomy (event types) and the gate's required types
  event_calendar_seed.toml  GENERATED from saved official pages (generator and the
                            NO-EVENT-DUE sources: research/event_sources/);
                            every row cites the URL it was read from:
      [[schedule_docs]]  a published schedule: event_type, source_url,
                         published_at (= known_at of what it lists), and the
                         calendar span it COVERS (no other event of that type in
                         the span, as published)
      [[events]]         event_type, event_date, optional event_time + tz, the
                         doc that made it known, optional withdrawn_at (a
                         reschedule / cancellation notice) and its URL

NEW tables (additive, created by create_all): event_calendar_v1 (one row per
event) and event_schedule_doc_v1 (one row per schedule document).  The old
`event_calendar` table (0 rows, no known_at) is untouched and unused.

Point in time.  At decision instant T an event is KNOWN iff its known_at ≤ T
and it was not withdrawn at or before T.  A type is COMPLETE for a calendar
day iff some schedule document of that type with published_at ≤ T covers that
day.  The gate is AVAILABLE for window N iff every required type is complete
for every calendar day from the previous session's date through the date of
session D+N; otherwise REJECTED_EVENT_RISK, "event calendar incomplete: …".

Coverage table (static, ignores T): per (event_type, year) "complete" when
the documents cover every day of the year, "partial" when some, "missing"
when none.  "Do not invent dates": a type or year without a cited document is
missing, never filled from memory.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

import pytz
from sqlalchemy import Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, Session, mapped_column

from backend.db.models import Base

DEFINITIONS = Path(__file__).resolve().parent / "definitions"
TAXONOMY_FILE = DEFINITIONS / "events.toml"
SEED_FILE = DEFINITIONS / "event_calendar_seed.toml"
IST = pytz.timezone("Asia/Kolkata")
UTC = pytz.utc
SOURCE = "rules.events:event_calendar_v1"


class EventDefinitionError(ValueError):
    pass


# ── tables ────────────────────────────────────────────────────────────────────

class EventScheduleDocRow(Base):
    __tablename__ = "event_schedule_doc_v1"
    __table_args__ = (UniqueConstraint("doc_id", name="uq_event_schedule_doc_v1_doc"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String(80), nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[str] = mapped_column(String(40), nullable=False)    # = known_at, ISO UTC
    known_at_basis: Mapped[str] = mapped_column(Text, nullable=False)
    covers_from: Mapped[Optional[str]] = mapped_column(String(10))
    covers_to: Mapped[Optional[str]] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(Text, nullable=False)


class EventCalendarV1Row(Base):
    __tablename__ = "event_calendar_v1"
    __table_args__ = (UniqueConstraint("event_type", "event_date", "doc_id", name="uq_event_calendar_v1_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_date: Mapped[str] = mapped_column(String(10), nullable=False)       # local date of the event
    event_ts: Mapped[Optional[str]] = mapped_column(String(40))               # ISO UTC; NULL = time not stated
    time_source: Mapped[Optional[str]] = mapped_column(Text)
    known_at: Mapped[Optional[str]] = mapped_column(String(40))               # ISO UTC; NULL = not citable
    doc_id: Mapped[Optional[str]] = mapped_column(String(80))
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    confirm_url: Mapped[Optional[str]] = mapped_column(Text)
    withdrawn_at: Mapped[Optional[str]] = mapped_column(String(40))
    withdrawn_url: Mapped[Optional[str]] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, nullable=False)


# ── in-memory model ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ScheduleDoc:
    doc_id: str
    event_type: str
    source_url: str
    published_at: dt.datetime                     # tz-aware
    known_at_basis: str
    covers_from: Optional[dt.date]
    covers_to: Optional[dt.date]
    title: str


@dataclass(frozen=True)
class Event:
    event_type: str
    event_date: dt.date
    event_ts: Optional[dt.datetime]               # tz-aware; None = time not stated
    known_at: Optional[dt.datetime]               # tz-aware; None = not point-in-time citable
    doc_id: Optional[str]
    source_url: str
    title: str
    time_source: Optional[str] = None
    confirm_url: Optional[str] = None
    withdrawn_at: Optional[dt.datetime] = None
    withdrawn_url: Optional[str] = None

    def known_by(self, t: dt.datetime) -> bool:
        if self.known_at is None or self.known_at > t:
            return False
        return self.withdrawn_at is None or self.withdrawn_at > t


def _aware(s: str, tz: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = pytz.timezone(tz).localize(t)
    return t.astimezone(UTC)


def load_taxonomy(path: Path = TAXONOMY_FILE) -> dict:
    with open(path, "rb") as fh:
        d = tomllib.load(fh)
    unknown = sorted(set(d) - {"version", "gate", "types"})
    if unknown:
        raise EventDefinitionError(f"events.toml: unknown key(s) {unknown}")
    types = d.get("types") or {}
    for k, v in types.items():
        extra = sorted(set(v) - {"name", "impact", "issuer", "official_schedule"})
        if extra or not v.get("name") or v.get("impact") not in ("high", "medium", "low"):
            raise EventDefinitionError(f"events.toml: bad type {k}: {extra or v}")
    req = list((d.get("gate") or {}).get("required_types") or [])
    bad = [t for t in req if t not in types]
    if bad or not req:
        raise EventDefinitionError(f"events.toml: gate.required_types not in the taxonomy: {bad or 'empty'}")
    return d


def load_seed(path: Path = SEED_FILE, taxonomy: Optional[dict] = None) -> tuple[list[ScheduleDoc], list[Event]]:
    tax = taxonomy or load_taxonomy()
    with open(path, "rb") as fh:
        d = tomllib.load(fh)
    docs: list[ScheduleDoc] = []
    for i, r in enumerate(d.get("schedule_docs") or []):
        extra = sorted(set(r) - {"doc_id", "event_type", "source_url", "published_at", "published_tz",
                                 "known_at_basis", "covers_from", "covers_to", "title"})
        if extra:
            raise EventDefinitionError(f"schedule_docs[{i}]: unknown key(s) {extra}")
        if r["event_type"] not in tax["types"]:
            raise EventDefinitionError(f"schedule_docs[{i}]: unknown event_type {r['event_type']}")
        if not str(r.get("source_url", "")).startswith("https://"):
            raise EventDefinitionError(f"schedule_docs[{i}] ({r.get('doc_id')}): a source_url is required")
        cf = dt.date.fromisoformat(r["covers_from"]) if r.get("covers_from") else None
        ct = dt.date.fromisoformat(r["covers_to"]) if r.get("covers_to") else None
        if (cf is None) != (ct is None) or (cf and ct and cf > ct):
            raise EventDefinitionError(f"schedule_docs[{i}]: bad coverage span {cf}..{ct}")
        docs.append(ScheduleDoc(r["doc_id"], r["event_type"], r["source_url"], _aware(r["published_at"], r["published_tz"]),
                                r["known_at_basis"], cf, ct, r["title"]))
    by_id = {x.doc_id: x for x in docs}
    if len(by_id) != len(docs):
        raise EventDefinitionError("duplicate schedule doc_id")
    events: list[Event] = []
    for i, r in enumerate(d.get("events") or []):
        extra = sorted(set(r) - {"event_type", "event_date", "event_time", "event_tz", "time_source", "doc_id",
                                 "source_url", "confirm_url", "title", "withdrawn_at", "withdrawn_tz", "withdrawn_url"})
        if extra:
            raise EventDefinitionError(f"events[{i}]: unknown key(s) {extra}")
        if r["event_type"] not in tax["types"]:
            raise EventDefinitionError(f"events[{i}]: unknown event_type {r['event_type']}")
        if not str(r.get("source_url", "")).startswith("https://"):
            raise EventDefinitionError(f"events[{i}]: a source_url is required")
        day = dt.date.fromisoformat(r["event_date"])
        ts = None
        if r.get("event_time"):
            ts = _aware(f"{r['event_date']}T{r['event_time']}", r["event_tz"])
        doc = by_id.get(r.get("doc_id")) if r.get("doc_id") else None
        if r.get("doc_id") and doc is None:
            raise EventDefinitionError(f"events[{i}]: unknown doc_id {r['doc_id']}")
        if doc is not None and doc.event_type != r["event_type"]:
            raise EventDefinitionError(f"events[{i}]: doc {doc.doc_id} is a {doc.event_type} schedule")
        wd = _aware(r["withdrawn_at"], r["withdrawn_tz"]) if r.get("withdrawn_at") else None
        if wd is not None and not str(r.get("withdrawn_url", "")).startswith("https://"):
            raise EventDefinitionError(f"events[{i}]: a withdrawal needs its withdrawn_url")
        events.append(Event(r["event_type"], day, ts, doc.published_at if doc else None, r.get("doc_id"),
                            r["source_url"], r["title"], r.get("time_source"), r.get("confirm_url"), wd,
                            r.get("withdrawn_url")))
    return docs, events


# ── session mapping ───────────────────────────────────────────────────────────

def _close_dt(day: dt.date, close: dt.time) -> dt.datetime:
    return IST.localize(dt.datetime.combine(day, close))


def _session_close() -> dt.time:
    from backend.feed.calendar import SESSION_CLOSE      # the one definition of the NSE close
    return SESSION_CLOSE


def event_session(ev: Event, sessions: Sequence[dt.date], close: Optional[dt.time] = None) -> Optional[dt.date]:
    """The NSE session an event hits (see events.toml).  None if beyond the list."""
    close = close or _session_close()
    if ev.event_ts is not None:
        for s in sessions:
            if _close_dt(s, close) >= ev.event_ts:
                return s
        return None
    for s in sessions:
        if s >= ev.event_date:
            return s
    return None


# ── calendar ──────────────────────────────────────────────────────────────────

@dataclass
class WindowCheck:
    calendar_available: bool
    covered_through_offset: int                   # −1 = not even offset 0
    high_impact_session_offsets: tuple[int, ...]
    events_in_window: list = field(default_factory=list)
    reason: str = ""
    uncovered: dict = field(default_factory=dict)  # event_type -> [first, last] uncovered day for the failing offset


class EventCalendar:
    def __init__(self, docs: Iterable[ScheduleDoc], events: Iterable[Event], taxonomy: dict):
        self.docs = sorted(docs, key=lambda d: d.published_at)
        self.events = sorted(events, key=lambda e: (e.event_date, e.event_type))
        self.tax = taxonomy
        self.required = tuple(taxonomy["gate"]["required_types"])
        self.close = _session_close()
        stated = taxonomy["gate"].get("session_close")
        if stated is not None and stated != self.close.strftime("%H:%M:%S"):
            raise EventDefinitionError(f"events.toml gate.session_close {stated} != feed.calendar.SESSION_CLOSE "
                                       f"{self.close}")

    @classmethod
    def from_definitions(cls) -> "EventCalendar":
        tax = load_taxonomy()
        docs, events = load_seed(taxonomy=tax)
        return cls(docs, events, tax)

    def fingerprint(self) -> dict:
        """Provenance of what the gate actually reads: counts and a sha256 over
        every field that changes coverage or event outcomes (schedule docs:
        doc_id, type, published_at, covers_from/to; events: type, date, ts,
        known_at, doc_id, withdrawn_at).  Order-independent; citation text
        (titles, URLs, bases) is deliberately excluded."""
        iso = lambda t: t.astimezone(UTC).isoformat() if t is not None else None   # noqa: E731
        day = lambda d: d.isoformat() if d is not None else None                   # noqa: E731
        enc = lambda row: json.dumps(row, separators=(",", ":"))                    # noqa: E731
        docs = sorted(enc([d.doc_id, d.event_type, iso(d.published_at), day(d.covers_from), day(d.covers_to)])
                      for d in self.docs)
        evs = sorted(enc([e.event_type, day(e.event_date), iso(e.event_ts), iso(e.known_at), e.doc_id,
                          iso(e.withdrawn_at)]) for e in self.events)
        blob = "\n".join(["docs"] + docs + ["events"] + evs)
        return {"schedule_docs": len(docs), "events": len(evs),
                "sha256": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]}

    # coverage
    def covered(self, event_type: str, day: dt.date, as_of: Optional[dt.datetime] = None,
                year_complete_types: Sequence[str] = ()) -> bool:
        for d in self.docs:
            if d.event_type != event_type or d.covers_from is None:
                continue
            if as_of is not None and d.published_at > as_of:
                continue
            if d.covers_from <= day <= d.covers_to:
                return True
        if event_type in year_complete_types:
            return self.year_complete(event_type, day.year, as_of)
        return False

    def year_complete_since(self, event_type: str, year: int) -> Optional[dt.datetime]:
        """DAILYRESEARCH R3: the instant from which `year` counts as complete for
        `event_type` — the earliest known_at of a non-withdrawn event of that
        type dated in that year with a cited (https) source — or None when no
        such event is seeded.  Used ONLY for the research family's types."""
        memo = self.__dict__.setdefault("_year_complete_memo", {})
        if (event_type, year) not in memo:
            ks = [e.known_at for e in self.events
                  if e.event_type == event_type and e.event_date.year == year and e.withdrawn_at is None
                  and e.known_at is not None and str(e.source_url).startswith("https://")]
            memo[(event_type, year)] = min(ks) if ks else None
        return memo[(event_type, year)]

    def year_complete(self, event_type: str, year: int, as_of: Optional[dt.datetime] = None) -> bool:
        since = self.year_complete_since(event_type, year)
        return since is not None and (as_of is None or since <= as_of)

    def coverage_table(self, years: Iterable[int]) -> list[dict]:
        out = []
        for t in self.tax["types"]:
            for y in years:
                days = [dt.date(y, 1, 1) + dt.timedelta(i) for i in range((dt.date(y + 1, 1, 1) - dt.date(y, 1, 1)).days)]
                cov = sum(1 for d in days if self.covered(t, d))
                n_ev = sum(1 for e in self.events if e.event_type == t and e.event_date.year == y and e.withdrawn_at is None)
                n_unknown = sum(1 for e in self.events if e.event_type == t and e.event_date.year == y and e.known_at is None)
                state = "complete" if cov == len(days) else ("partial" if cov else "missing")
                out.append({"event_type": t, "year": y, "coverage": state, "days_covered": cov, "days": len(days),
                            "events": n_ev, "events_without_known_at": n_unknown,
                            "required_by_gate": t in self.required})
        return out

    def known_events(self, as_of: dt.datetime) -> list[Event]:
        return [e for e in self.events if e.known_by(as_of)]

    def window(self, decision_ts: dt.datetime, sessions: Sequence[dt.date], max_offset: int,
               year_complete_types: Sequence[str] = ()) -> WindowCheck:
        """Coverage and known events for offsets 0..max_offset of the decision
        session.  `year_complete_types` (DAILYRESEARCH R3 only; empty for every
        primary / ablation) adds the year-complete coverage rule for those types."""
        if decision_ts.tzinfo is None:
            raise ValueError("decision_ts must be tz-aware")
        D = decision_ts.astimezone(IST).date()
        ss = sorted(set(sessions))
        if D not in ss:
            return WindowCheck(False, -1, (), reason=f"decision date {D} is not in the session list")
        i = ss.index(D)
        if i == 0:
            return WindowCheck(False, -1, (), reason="no previous session in the session list: the span an "
                                                     "overnight event would hit cannot be bounded")
        prev = ss[i - 1]
        covered_through = -1
        first_gap: dict = {}
        for k in range(0, max_offset + 1):
            if i + k >= len(ss):
                first_gap = {"_sessions": f"the session list ends before offset {k}"}
                break
            lo = prev if k == 0 else ss[i + k - 1] + dt.timedelta(days=1)
            hi = ss[i + k]
            gaps = {}
            day = lo
            while day <= hi:
                for t in self.required:
                    if not self.covered(t, day, decision_ts, year_complete_types):
                        gaps.setdefault(t, [day, day])[1] = day
                day += dt.timedelta(days=1)
            if gaps:
                first_gap = {t: [a.isoformat(), b.isoformat()] for t, (a, b) in gaps.items()}
                break
            covered_through = k
        hits, listed = [], []
        window_sessions = ss[i:i + max_offset + 1]
        for e in self.known_events(decision_ts):
            s = event_session(e, ss[i - 1:], self.close) if e.event_date >= prev else None
            if s is not None and s in window_sessions:
                off = window_sessions.index(s)
                hits.append(off)
                listed.append({"event_type": e.event_type, "event_date": e.event_date.isoformat(),
                               "session": s.isoformat(), "offset": off, "title": e.title, "source_url": e.source_url})
        if covered_through == max_offset:
            reason = f"calendar complete for offsets 0..{max_offset} as of {decision_ts.isoformat()}"
        else:
            parts = [v if t == "_sessions" else f"{t} uncovered {v[0]}..{v[1]}" for t, v in first_gap.items()]
            reason = (f"event calendar incomplete: complete through offset {covered_through} only; "
                      f"at offset {covered_through + 1}: " + "; ".join(parts))
        return WindowCheck(True, covered_through, tuple(sorted(set(hits))), listed, reason, first_gap)

    def window_input(self, decision_ts: dt.datetime, sessions: Sequence[dt.date], max_offset: int,
                     year_complete_types: Sequence[str] = ()):
        """evaluate.EventWindowInput for the evaluator's event_risk gate."""
        from .evaluate import EventWindowInput
        w = self.window(decision_ts, sessions, max_offset, year_complete_types)
        src = SOURCE if not year_complete_types else \
            f"{SOURCE} + DAILYRESEARCH R3 year-complete rule for {', '.join(year_complete_types)}"
        return EventWindowInput(calendar_available=w.calendar_available,
                                high_impact_session_offsets=w.high_impact_session_offsets,
                                source=src, as_of=decision_ts,
                                covered_through_offset=w.covered_through_offset,
                                unavailable_reason=None if w.covered_through_offset == max_offset else w.reason)


def seed_file_sha256(path: Path = SEED_FILE) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


# ── DB seeding ────────────────────────────────────────────────────────────────

def seed_tables(db: Session, docs: Optional[list[ScheduleDoc]] = None, events: Optional[list[Event]] = None) -> dict:
    """Insert the cited seed (idempotent: existing doc_ids / event keys are skipped, never updated)."""
    if docs is None or events is None:
        docs, events = load_seed()
    have_docs = {r.doc_id for r in db.query(EventScheduleDocRow.doc_id)}
    have_ev = {(r.event_type, r.event_date, r.doc_id) for r in
               db.query(EventCalendarV1Row.event_type, EventCalendarV1Row.event_date, EventCalendarV1Row.doc_id)}
    n_d = n_e = 0
    iso = lambda t: t.astimezone(UTC).isoformat() if t is not None else None   # noqa: E731
    for d in docs:
        if d.doc_id in have_docs:
            continue
        db.add(EventScheduleDocRow(doc_id=d.doc_id, event_type=d.event_type, source_url=d.source_url,
                                   published_at=iso(d.published_at), known_at_basis=d.known_at_basis,
                                   covers_from=d.covers_from.isoformat() if d.covers_from else None,
                                   covers_to=d.covers_to.isoformat() if d.covers_to else None, title=d.title))
        n_d += 1
    for e in events:
        key = (e.event_type, e.event_date.isoformat(), e.doc_id)
        if key in have_ev:
            continue
        db.add(EventCalendarV1Row(event_type=e.event_type, event_date=e.event_date.isoformat(), event_ts=iso(e.event_ts),
                                  time_source=e.time_source, known_at=iso(e.known_at), doc_id=e.doc_id,
                                  source_url=e.source_url, confirm_url=e.confirm_url,
                                  withdrawn_at=iso(e.withdrawn_at), withdrawn_url=e.withdrawn_url, title=e.title))
        n_e += 1
    db.flush()
    return {"docs_inserted": n_d, "events_inserted": n_e}


def calendar_from_db(db: Session, taxonomy: Optional[dict] = None) -> EventCalendar:
    tax = taxonomy or load_taxonomy()
    p = lambda s: dt.datetime.fromisoformat(s) if s else None   # noqa: E731
    docs = [ScheduleDoc(r.doc_id, r.event_type, r.source_url, p(r.published_at), r.known_at_basis,
                        dt.date.fromisoformat(r.covers_from) if r.covers_from else None,
                        dt.date.fromisoformat(r.covers_to) if r.covers_to else None, r.title)
            for r in db.query(EventScheduleDocRow)]
    evs = [Event(r.event_type, dt.date.fromisoformat(r.event_date), p(r.event_ts), p(r.known_at), r.doc_id,
                 r.source_url, r.title, r.time_source, r.confirm_url, p(r.withdrawn_at), r.withdrawn_url)
           for r in db.query(EventCalendarV1Row)]
    return EventCalendar(docs, evs, tax)


# ── Stage 5 PIT hardening (additive; CALENDAR_EVENT_RISK_SPECIFICATION.md §6/§7,
#    CALENDAR_DATA_QUALITY.md §3) ──────────────────────────────────────────────
# Two nullable STAMP columns on both v1 tables, added by ALTER TABLE ADD COLUMN
# (guarded by PRAGMA table_info) and deliberately NOT mapped on the ORM classes
# above: every SELECT / INSERT the gate and seed_tables issue stays byte-for-byte
# what it was, and an older DB file without the columns still reads.
#   last_verified  ISO UTC: the last seed-pipeline verification pass that found
#                  the row identical to the seed build output
#                  (backend/eventcal/seed_verify.py); monotone, never cleared.
#   seed_batch_id  "seed:<event_calendar_seed.toml sha256[:16]>" of the first
#                  seed batch the verification pass found the row in; write-once.
# Append-only triggers: DELETE always aborts; UPDATE aborts unless every mapped
# column (id included) is unchanged and only the stamps move as above —
# "correction = withdrawal + new row" is now enforced mechanically.  DROP TABLE
# is neither, so a deliberate rebuild is not blocked.

V1_STAMP_COLUMNS = (("last_verified", "VARCHAR(40)"), ("seed_batch_id", "VARCHAR(40)"))
_V1_PIT_TABLES = (("event_schedule_doc_v1", "esdv1", EventScheduleDocRow.__table__),
                  ("event_calendar_v1", "ecv1", EventCalendarV1Row.__table__))


def _v1_pit_trigger_ddl(table: str, abbrev: str, columns) -> tuple[str, str]:
    same = " AND ".join(f'NEW."{c}" IS OLD."{c}"' for c in columns)
    stamp_ok = ("(NEW.last_verified IS OLD.last_verified OR (NEW.last_verified IS NOT NULL AND "
                "(OLD.last_verified IS NULL OR NEW.last_verified >= OLD.last_verified))) AND "
                "(NEW.seed_batch_id IS OLD.seed_batch_id OR "
                "(OLD.seed_batch_id IS NULL AND NEW.seed_batch_id IS NOT NULL))")
    return (f"CREATE TRIGGER IF NOT EXISTS trg_{abbrev}_no_update BEFORE UPDATE ON {table} "
            f"WHEN NOT ({same} AND {stamp_ok}) BEGIN SELECT RAISE(ABORT, '{table} is append-only: only the "
            f"last_verified / seed_batch_id stamp may be updated'); END",
            f"CREATE TRIGGER IF NOT EXISTS trg_{abbrev}_no_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END")


def _v1_pit_sync_trigger(conn, ddl: str) -> bool:
    """IF NOT EXISTS would keep a STALE trigger (an older mapped-column list):
    compare the stored sql with the current DDL and, when they differ, DROP
    and re-CREATE it in one savepoint (a failing CREATE restores the old one).
    True when replaced."""
    from sqlalchemy import text as _text
    name = ddl.split()[5]                                  # CREATE TRIGGER IF NOT EXISTS <name> ...
    want = ddl.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
    have = conn.execute(_text("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = :n"),
                        {"n": name}).scalar()
    if have is None:
        conn.execute(_text(ddl))
        return False
    if " ".join(have.split()) == " ".join(want.split()):
        return False
    conn.execute(_text("SAVEPOINT v1_pit_trg_sync"))
    try:
        conn.execute(_text(f'DROP TRIGGER "{name}"'))
        conn.execute(_text(want))
    except Exception:
        conn.execute(_text("ROLLBACK TO v1_pit_trg_sync"))
        conn.execute(_text("RELEASE v1_pit_trg_sync"))
        raise
    conn.execute(_text("RELEASE v1_pit_trg_sync"))
    return True


def _v1_pit_harden(conn, table: str, abbrev: str, tbl) -> list[str]:
    from sqlalchemy import text as _text
    present = {r[1] for r in conn.execute(_text(f'PRAGMA table_info("{table}")'))}
    if not present:
        return []                                          # table absent: create_all makes it (hook below)
    added = []
    for col, sqltype in V1_STAMP_COLUMNS:
        if col not in present:
            conn.execute(_text(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {sqltype}'))
            added.append(f"{table}.{col}")
    for ddl in _v1_pit_trigger_ddl(table, abbrev, [c.name for c in tbl.columns]):
        _v1_pit_sync_trigger(conn, ddl)
    return added


def ensure_v1_pit_hardening(bind) -> list[str]:
    """Additive, idempotent: add the stamp columns to an EXISTING v1 table and
    create its append-only triggers (as eventcal.models.ensure_eventcal_triggers
    / history.vol_features.ensure_vol_history_triggers do).  A missing table is
    left alone.  Returns "table.column" for each column added (SQLite only)."""
    if bind.dialect.name != "sqlite":
        return []
    added: list[str] = []
    with bind.begin() as c:
        for table, abbrev, tbl in _V1_PIT_TABLES:
            added += _v1_pit_harden(c, table, abbrev, tbl)
    return added


def _register_v1_pit_hooks() -> None:
    from sqlalchemy import event as _sa_event
    for table, abbrev, tbl in _V1_PIT_TABLES:
        def _after_create(target, connection, _t=table, _a=abbrev, **kw):
            if connection.dialect.name == "sqlite":
                _v1_pit_harden(connection, _t, _a, target)
        _sa_event.listen(tbl, "after_create", _after_create)


_register_v1_pit_hooks()


__all__ = ["EventCalendar", "Event", "ScheduleDoc", "WindowCheck", "load_taxonomy", "load_seed", "seed_tables",
           "calendar_from_db", "seed_file_sha256", "event_session", "EventCalendarV1Row", "EventScheduleDocRow", "EventDefinitionError"]
