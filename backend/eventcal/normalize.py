"""
eventcal/normalize.py — source-agnostic normal form (spec §2, data-quality §1/§2).

Every fetcher's output funnels through NormalizedEvent before store.py sees it:
  * all instants converted to UTC ISO strings (origin timezone retained);
  * lifecycle status mapped onto the seven canonical states
    (TBA|ESTIMATED|PROVISIONAL|CONFIRMED|REVISED|CANCELLED|COMPLETED);
  * multi-day meetings carry meeting_start/meeting_end (context dates) and
    decision_ts_utc (the only instant that scores/gates) as DISTINCT fields —
    conflating them is the root PIT bug this module fixes.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Optional

import pytz

from .models import STATUSES

UTC = pytz.utc


class NormalizationError(ValueError):
    pass


# ── timestamps ────────────────────────────────────────────────────────────────

def to_utc_iso(instant: dt.datetime | str, origin_tz: Optional[str] = None) -> str:
    """UTC ISO-8601 string ('+00:00', seconds precision) for a datetime or
    ISO string.  A naive input REQUIRES origin_tz — guessing a timezone is a
    PIT bug, so it raises instead."""
    if isinstance(instant, str):
        instant = dt.datetime.fromisoformat(instant)
    if instant.tzinfo is None:
        if not origin_tz:
            raise NormalizationError("naive datetime without origin_tz — refusing to guess the timezone")
        instant = pytz.timezone(origin_tz).localize(instant)
    return instant.astimezone(UTC).isoformat(timespec="seconds")


def _iso_date(d: dt.date | str, what: str) -> str:
    if isinstance(d, str):
        try:
            d = dt.date.fromisoformat(d)
        except ValueError as exc:
            raise NormalizationError(f"{what}: not an ISO date: {d!r}") from exc
    return d.isoformat()


# ── status mapping ────────────────────────────────────────────────────────────

_STATUS_MAP = {
    # CONFIRMED — firm date from a tier-1 document
    "confirmed": "CONFIRMED", "firm": "CONFIRMED", "scheduled": "CONFIRMED", "final": "CONFIRMED",
    # PROVISIONAL — published but tentative / subject to change
    "provisional": "PROVISIONAL", "tentative": "PROVISIONAL", "subject to change": "PROVISIONAL",
    "tentative until confirmed": "PROVISIONAL", "unconfirmed": "PROVISIONAL", "intimation": "PROVISIONAL",
    # ESTIMATED — date from a convention/rule, not an official document
    "estimated": "ESTIMATED", "convention": "ESTIMATED", "rule": "ESTIMATED", "expected": "ESTIMATED",
    # TBA — known to exist, date unknown or only a window
    "tba": "TBA", "to be announced": "TBA", "to be confirmed": "TBA", "tbc": "TBA",
    "unknown": "TBA", "window": "TBA",
    # CANCELLED
    "cancelled": "CANCELLED", "canceled": "CANCELLED", "withdrawn": "CANCELLED", "postponed": "CANCELLED",
    # COMPLETED
    "completed": "COMPLETED", "released": "COMPLETED", "occurred": "COMPLETED", "held": "COMPLETED",
    # REVISED (normally set by store.py when a confirmed date changes)
    "revised": "REVISED", "rescheduled": "REVISED",
}


def map_status(raw: Optional[str]) -> str:
    """Canonical lifecycle status for a source's own wording.  Unknown wording
    raises — a fetcher must never invent a status (fail-closed, data-quality
    prime directive)."""
    if raw is None or not str(raw).strip():
        return "TBA"
    key = str(raw).strip()
    if key in STATUSES:                      # already canonical
        return key
    mapped = _STATUS_MAP.get(key.lower())
    if mapped is None:
        raise NormalizationError(f"unmappable source status {raw!r}")
    return mapped


# ── the normal form ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class NormalizedEvent:
    """Source-agnostic normal form of one asserted event (the field set of an
    event_revision_v2 snapshot).  `uid_hint` is the fetcher's stable natural
    key for the real-world event (e.g. the release's reference period) so a
    date change on re-ingest matches the existing event_uid instead of
    spawning a duplicate; without it, matching falls back to
    (event_type, event_date)."""
    event_type: str
    event_date: str                          # String(10) local date of impact
    status: str
    title: str
    source_id: str
    source_url: str
    event_ts_utc: Optional[str] = None       # scheduled instant, UTC ISO; None = untimed
    origin_tz: Optional[str] = None
    meeting_start: Optional[str] = None      # multi-day meetings: the meeting's own dates
    meeting_end: Optional[str] = None
    decision_ts_utc: Optional[str] = None    # publication of the decision (the scoring instant)
    source_doc_sha256: Optional[str] = None
    known_at: Optional[str] = None           # citable PIT basis (doc published_at), UTC ISO
    known_at_basis: Optional[str] = None
    uid_hint: Optional[str] = None
    backfilled: bool = False

    SNAPSHOT_FIELDS = ("event_type", "event_date", "event_ts_utc", "origin_tz", "meeting_start",
                       "meeting_end", "decision_ts_utc", "status", "title", "source_id",
                       "source_url", "source_doc_sha256", "known_at", "known_at_basis")

    def snapshot(self) -> dict:
        return {f: getattr(self, f) for f in self.SNAPSHOT_FIELDS}


def normalize_event(*, event_type: str, event_date: dt.date | str, status: str, title: str,
                    source_id: str, source_url: str,
                    event_ts: Optional[dt.datetime | str] = None,
                    origin_tz: Optional[str] = None,
                    meeting_start: Optional[dt.date | str] = None,
                    meeting_end: Optional[dt.date | str] = None,
                    decision_ts: Optional[dt.datetime | str] = None,
                    source_doc_sha256: Optional[str] = None,
                    known_at: Optional[dt.datetime | str] = None,
                    known_at_basis: Optional[str] = None,
                    uid_hint: Optional[str] = None,
                    backfilled: bool = False) -> NormalizedEvent:
    """Build the normal form.  Naive datetimes are interpreted in origin_tz
    (required then); all stored instants are UTC ISO strings.

    Multi-day meetings (FOMC, RBI MPC, BoJ MPM): pass meeting_start/meeting_end
    = the meeting's own dates and decision_ts = the decision publication
    instant; event_date defaults to the decision's LOCAL date and only
    decision_ts_utc maps to an impact session (scoring doc §3) — meeting days
    are context."""
    if not event_type or not str(event_type).strip():
        raise NormalizationError("event_type is required")
    if not title or not str(title).strip():
        raise NormalizationError("title is required")
    if not source_url or not str(source_url).strip():
        raise NormalizationError("source_url is required (uncited rows are refused, as in rules.events)")
    st = map_status(status)
    if (meeting_start is None) != (meeting_end is None):
        raise NormalizationError("meeting_start and meeting_end must be given together")
    ms = _iso_date(meeting_start, "meeting_start") if meeting_start is not None else None
    me = _iso_date(meeting_end, "meeting_end") if meeting_end is not None else None
    if ms is not None and me is not None and me < ms:
        raise NormalizationError(f"meeting_end {me} before meeting_start {ms}")
    dts = to_utc_iso(decision_ts, origin_tz) if decision_ts is not None else None
    ets = to_utc_iso(event_ts, origin_tz) if event_ts is not None else None
    if ets is None and dts is not None:
        ets = dts                             # the decision instant IS the scheduled instant
    return NormalizedEvent(
        event_type=str(event_type).strip(), event_date=_iso_date(event_date, "event_date"),
        status=st, title=str(title).strip(), source_id=source_id, source_url=source_url,
        event_ts_utc=ets, origin_tz=origin_tz, meeting_start=ms, meeting_end=me,
        decision_ts_utc=dts, source_doc_sha256=source_doc_sha256,
        known_at=to_utc_iso(known_at, origin_tz) if known_at is not None else None,
        known_at_basis=known_at_basis, uid_hint=uid_hint, backfilled=backfilled)


def make_event_uid(event_type: str, event_date: str, seq: int = 1) -> str:
    """Spec §6 uid convention '<type>:<date>:<seq>'.  The uid is assigned at
    first discovery and NEVER changes afterwards (a date change keeps the uid
    and writes a revision)."""
    return f"{event_type}:{event_date}:{seq}"


__all__ = ["NormalizedEvent", "NormalizationError", "normalize_event", "map_status",
           "to_utc_iso", "make_event_uid"]
