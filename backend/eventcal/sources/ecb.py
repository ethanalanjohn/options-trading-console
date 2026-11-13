"""
eventcal/sources/ecb.py — ECB Governing Council monetary policy meetings
(EVENT_SOURCE_REGISTER.md source #6, ECB column).

Page shape (verified 2026-11-13): a `<dl>` definition list of
`<dt>dd/mm/yyyy</dt><dd>description</dd>` rows; monetary-policy meetings appear
as two consecutive day-rows, "… monetary policy meeting in Frankfurt (Day 1)"
then "… (Day 2), followed by press conference".  Non-monetary-policy and
General Council rows are interleaved and are NOT ingested (only monetary-policy
meetings are in scope).

Normal form: one event per meeting — taxonomy type ECB_GC (scoring doc §2,
B = 0.20, next-session impact for NIFTY).  `meeting_start`/`meeting_end` are
the two meeting days; `decision_ts_utc` is Day-2 14:15 CET/CEST (register:
"ECB 14:15 CET = 18:45 IST"), converted through origin_tz Europe/Berlin
(Frankfurt time, DST-correct).  Where the page shows the press conference, the
14:45 CET presser is noted on the title.  Schedule-page dates are firm tier-1
documents ⇒ CONFIRMED.

Parse failure (layout drift, unpaired day rows, zero meetings) ⇒ ParseError —
never a silent empty success (register general rules / Stage-2 acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
import urllib.request

from ..normalize import NormalizedEvent, normalize_event
from .base import BaseFetcher, FetchResult, ParseError, tls_context

SOURCE_ID = "ECB_GC_CALENDAR"
URL = "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html"
ORIGIN_TZ = "Europe/Berlin"            # Frankfurt: CET/CEST, IANA zoneinfo name
EVENT_TYPE = "ECB_GC"                  # taxonomy, scoring doc §2
DECISION_LOCAL = dt.time(14, 15)       # rate decision 14:15 CET/CEST
PRESSER_NOTE = "press conference 14:45 CET"

_PAGE_MARKER = "meetings of the Governing Council"
_ROW_RE = re.compile(r"<dt>\s*(\d{2}/\d{2}/\d{4})\s*</dt>\s*<dd>\s*(.*?)\s*</dd>", re.S)


def _parse_date(ddmmyyyy: str) -> dt.date:
    d, m, y = ddmmyyyy.split("/")
    try:
        return dt.date(int(y), int(m), int(d))
    except ValueError as exc:
        raise ParseError(f"{SOURCE_ID}: bad date {ddmmyyyy!r}") from exc


def _is_mp_row(desc: str) -> bool:
    return ("Governing Council" in desc and "monetary policy meeting" in desc
            and "non-monetary" not in desc)


class EcbGcFetcher(BaseFetcher):
    """Governing Council calendar page → ECB_GC meetings."""
    source_id = SOURCE_ID
    url = URL
    cadence = "weekly"                 # register: "Weekly at most"
    identified_ua = False              # robots permissive; generic UA policy

    # ── pure, offline parse ───────────────────────────────────────────────────
    def parse(self, raw: bytes) -> tuple[NormalizedEvent, ...]:
        html = raw.decode("utf-8", errors="replace")
        if _PAGE_MARKER not in html:
            raise ParseError(f"{SOURCE_ID}: page marker {_PAGE_MARKER!r} not found — layout changed")
        rows = [( _parse_date(d), " ".join(desc.split()) ) for d, desc in _ROW_RE.findall(html)]
        if not rows:
            raise ParseError(f"{SOURCE_ID}: no <dt>/<dd> calendar rows found — layout changed")
        mp_rows = [(d, desc) for d, desc in rows if _is_mp_row(desc)]
        # pair Day-1/Day-2 rows into meetings; the Day-2 row carries the decision
        meetings: list[tuple[dt.date, dt.date, bool]] = []
        pending: tuple[dt.date, str] | None = None
        for date, desc in mp_rows:
            is_day2 = "Day 2" in desc or "press conference" in desc
            if is_day2:
                if pending is None:
                    raise ParseError(f"{SOURCE_ID}: Day-2 row on {date} with no preceding Day-1 row")
                day1 = pending[0]
                if not (0 < (date - day1).days <= 3):
                    raise ParseError(f"{SOURCE_ID}: implausible meeting span {day1} .. {date}")
                meetings.append((day1, date, "press conference" in desc))
                pending = None
            else:
                if pending is not None:
                    raise ParseError(f"{SOURCE_ID}: two consecutive Day-1 rows "
                                     f"({pending[0]}, {date}) — pairing failed")
                pending = (date, desc)
        if pending is not None:
            raise ParseError(f"{SOURCE_ID}: unpaired Day-1 row on {pending[0]}")
        if not meetings:
            raise ParseError(f"{SOURCE_ID}: zero monetary-policy meetings parsed — layout changed")
        events = []
        for day1, day2, has_presser in meetings:
            title = "ECB Governing Council monetary policy meeting (rate decision 14:15 CET"
            title += f", {PRESSER_NOTE})" if has_presser else ")"
            events.append(normalize_event(
                event_type=EVENT_TYPE,
                event_date=day2,                       # decision's local date
                status="CONFIRMED",                    # firm schedule-page date, tier-1
                title=title,
                source_id=SOURCE_ID,
                source_url=URL,                        # citation retained per event
                origin_tz=ORIGIN_TZ,
                meeting_start=day1,
                meeting_end=day2,
                decision_ts=dt.datetime.combine(day2, DECISION_LOCAL),  # naive → Europe/Berlin
                # the document sha travels as FetchResult.content_sha256 → the
                # fetch-log row each revision cites via fetch_log_id (data-quality
                # §3 chain); stamping it per event would churn a revision on every
                # unrelated page edit
                uid_hint=f"{EVENT_TYPE}:{day2:%Y-%m}",  # stable natural key: one GC MP meeting per month
            ))
        return tuple(events)

    # ── network step (never exercised by tests) ───────────────────────────────
    def fetch(self) -> FetchResult:
        req = urllib.request.Request(self.url, headers={"User-Agent": self.user_agent()})
        t0 = time.monotonic()
        with urllib.request.urlopen(req, context=tls_context(), timeout=30) as resp:
            raw = resp.read()
            http_status = resp.status
        latency_ms = int((time.monotonic() - t0) * 1000)
        events = self.parse(raw)
        self._no_silent_empty(events)
        return FetchResult(events=tuple(events), url=self.url, http_status=http_status,
                           content_sha256=hashlib.sha256(raw).hexdigest(), latency_ms=latency_ms)


__all__ = ["EcbGcFetcher", "SOURCE_ID", "URL", "EVENT_TYPE", "ORIGIN_TZ"]
