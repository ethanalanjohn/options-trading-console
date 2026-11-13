"""
eventcal/sources/fomc.py — US Federal Reserve FOMC meeting calendar
(register source #3).

EVENT_SOURCE_REGISTER.md §3: tier-1 / USA; per-year panels
("<year> FOMC Meetings") with the month in div.fomc-meeting__month <strong>
and the day range in div.fomc-meeting__date; '*' marks SEP meetings;
cross-month meetings appear as "Apr/May" + "30-1".

Multi-day meeting contract (spec §6 / normalize.py): meeting_start /
meeting_end are the meeting's own dates (context); decision_ts_utc is the
publication of the decision — 14:00 ET on the FINAL day — and is the only
instant that scores/gates.  14:00 ET is 19:00 UTC in winter (EST) and
18:00 UTC during US DST (EDT); DST is computed PER DATE with zoneinfo
America/New_York, never a fixed offset (Stage-2 acceptance a).

Status per the register's failure-handling row: dates are "tentative until
confirmed at the preceding meeting" ⇒ a meeting is PROVISIONAL until the
preceding meeting has passed (relative to the caller-supplied `today`, which
keeps parse() pure), then CONFIRMED.  Parse failure ⇒ ParseError, never an
empty success (acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as html_mod
import re
import time
import urllib.request
from dataclasses import dataclass
from typing import Optional
from zoneinfo import ZoneInfo

from ..normalize import NormalizedEvent, normalize_event
from .base import BaseFetcher, FetchResult, ParseError, tls_context

FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"

ORIGIN_TZ = "America/New_York"
_ET = ZoneInfo(ORIGIN_TZ)

DECISION_HOUR_ET = 14                        # statement released 14:00 ET on the final day
MIN_MEETINGS = 8                             # a calendar page with fewer rows is a layout change
MIN_MEETINGS_PER_PANEL = 8                   # the Fed schedules eight meetings per year panel
END_MARKER = b"</html>"                      # structural completeness: closing tag must be present

_PANEL_RE = re.compile(r"(\d{4})\s+FOMC\s+Meetings")
_PAIR_RE = re.compile(
    r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>(.*?)</div>',
    re.S)
_MONTH_ONLY_RE = re.compile(r'fomc-meeting__month[^>]*>\s*<strong>')
_DAYS_RE = re.compile(r"^(\d{1,2})(?:-(\d{1,2}))?$")

_MONTHS = {m[:3].lower(): i for i, m in enumerate(
    ("January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"), start=1)}


@dataclass(frozen=True)
class Meeting:
    start: dt.date
    end: dt.date
    sep: bool                                # '*' = meeting associated with a Summary of Economic Projections
    label: str                               # human-readable "December 8-9 2026" etc.
    note: Optional[str]                      # parenthetical annotation, e.g. "notation vote"


def _month_num(name: str) -> int:
    n = _MONTHS.get(name.strip()[:3].lower())
    if n is None:
        raise ParseError(f"FED_FOMC: unknown month name {name!r}")
    return n


def _clean_cell(cell: str) -> str:
    return html_mod.unescape(re.sub(r"<[^>]+>", " ", cell)).strip()


def _parse_meeting(year: int, month_cell: str, date_cell: str) -> Meeting:
    raw = _clean_cell(date_cell)
    sep = "*" in raw
    note_m = re.search(r"\(([^)]*)\)", raw)
    note = note_m.group(1).strip() if note_m else None
    core = re.sub(r"\([^)]*\)", "", raw).replace("*", "").strip()
    dm = _DAYS_RE.match(core)
    if not dm:
        raise ParseError(f"FED_FOMC: unparseable meeting days {raw!r} ({year} {month_cell!r})")
    d1 = int(dm.group(1))
    d2 = int(dm.group(2)) if dm.group(2) else d1
    months = [m for m in month_cell.strip().split("/") if m.strip()]
    if not 1 <= len(months) <= 2:
        raise ParseError(f"FED_FOMC: unparseable month cell {month_cell!r} ({year})")
    m1 = _month_num(months[0])
    m2 = _month_num(months[-1])
    y1, y2 = year, year
    if m2 < m1:                              # a Dec/Jan meeting would roll the year
        y2 = year + 1
    try:
        start = dt.date(y1, m1, d1)
        end = dt.date(y2, m2, d2)
    except ValueError as exc:
        raise ParseError(f"FED_FOMC: impossible meeting dates {month_cell!r} {raw!r} ({year})") from exc
    if end < start:
        raise ParseError(f"FED_FOMC: meeting end before start: {month_cell!r} {raw!r} ({year})")
    label = f"{month_cell.strip()} {core} {year}"
    return Meeting(start=start, end=end, sep=sep, label=label, note=note)


def _extract_meetings(html: str) -> list[Meeting]:
    parts = _PANEL_RE.split(html)
    if len(parts) < 3:                       # at least one (year, body) pair after the preamble
        raise ParseError("FED_FOMC: no '<year> FOMC Meetings' panels found — layout change")
    meetings: list[Meeting] = []
    for i in range(1, len(parts) - 1, 2):
        year, body = int(parts[i]), parts[i + 1]
        pairs = _PAIR_RE.findall(body)
        if len(pairs) != len(_MONTH_ONLY_RE.findall(body)):
            raise ParseError(f"FED_FOMC: month/date cells unpaired in the {year} panel — layout change")
        if len(pairs) < MIN_MEETINGS_PER_PANEL:
            raise ParseError(f"FED_FOMC: the {year} panel carries only {len(pairs)} meetings "
                             f"(< {MIN_MEETINGS_PER_PANEL}) — truncated page or layout change")
        for month_cell, date_cell in pairs:
            meetings.append(_parse_meeting(year, month_cell, date_cell))
    if len(meetings) < MIN_MEETINGS:
        raise ParseError(f"FED_FOMC: only {len(meetings)} meetings parsed (< {MIN_MEETINGS}) — "
                         "layout change, not an empty calendar")
    meetings.sort(key=lambda m: (m.start, m.end))
    return meetings


def parse(content: bytes, *, today: dt.date, url: str = FOMC_URL) -> tuple[NormalizedEvent, ...]:
    """Pure, offline parse of the calendar page's bytes to the normal form.

    `today` is supplied by the caller (fetch() passes the wall-clock date;
    tests pass a fixed date) so the tentative-until-confirmed status rule is
    deterministic: a meeting is CONFIRMED once the preceding meeting has
    passed, PROVISIONAL before that.  event_date is the decision's local (ET)
    date = the final meeting day; uid_hint is the decision month
    ("US_FOMC:2026-12"), stable across small date shifts."""
    if END_MARKER not in content.lower():
        raise ParseError("FED_FOMC: page is truncated — closing </html> marker missing "
                         "(refusing to partially ingest a cut-off calendar)")
    text = content.decode("utf-8", errors="replace")
    meetings = _extract_meetings(text)
    sha = hashlib.sha256(content).hexdigest()
    events: list[NormalizedEvent] = []
    seq_in_month: dict[str, int] = {}
    prev_end: Optional[dt.date] = None
    for mtg in meetings:
        if prev_end is not None:
            confirmed = prev_end < today
        else:
            confirmed = mtg.end < today      # earliest meeting on the page: its own passing is the evidence
        decision_local = dt.datetime(mtg.end.year, mtg.end.month, mtg.end.day,
                                     DECISION_HOUR_ET, 0, tzinfo=_ET)
        month_key = f"{mtg.end.year:04d}-{mtg.end.month:02d}"
        n = seq_in_month[month_key] = seq_in_month.get(month_key, 0) + 1
        uid = f"US_FOMC:{month_key}" + (f":{n}" if n > 1 else "")
        title = f"FOMC meeting {mtg.label}"
        if mtg.sep:
            title += " (SEP)"
        if mtg.note:
            title += f" [{mtg.note}]"
        events.append(normalize_event(
            event_type="US_FOMC",
            event_date=mtg.end,                              # decision's local (ET) date
            status="CONFIRMED" if confirmed else "PROVISIONAL",
            title=title,
            source_id=FOMCCalendarFetcher.source_id,
            source_url=url,
            meeting_start=mtg.start,                         # meeting days = context, never the
            meeting_end=mtg.end,                             #   scoring instant
            decision_ts=decision_local,                      # 14:00 ET final day, aware → UTC
            origin_tz=ORIGIN_TZ,
            source_doc_sha256=sha,
            known_at_basis=f"Federal Reserve FOMC calendar page {url}",
            uid_hint=uid,
        ))
        prev_end = mtg.end
    return tuple(events)


class FOMCCalendarFetcher(BaseFetcher):
    """Register source #3 — generic UA (no bot wall, US-gov public domain),
    weekly cadence."""
    source_id = "FED_FOMC"
    url = FOMC_URL
    cadence = "weekly"
    identified_ua = False
    timeout_s = 30.0

    def fetch(self) -> FetchResult:
        req = urllib.request.Request(self.url, headers={"User-Agent": self.user_agent()})
        t0 = time.monotonic()
        with urllib.request.urlopen(req, context=tls_context(), timeout=self.timeout_s) as resp:
            content = resp.read()
            status: Optional[int] = getattr(resp, "status", None)
        latency_ms = int((time.monotonic() - t0) * 1000)
        events = parse(content, today=dt.datetime.now(_ET).date(), url=self.url)
        self._no_silent_empty(events)
        return FetchResult(events=events, url=self.url, http_status=status,
                           content_sha256=hashlib.sha256(content).hexdigest(),
                           latency_ms=latency_ms)


__all__ = ["FOMC_URL", "ORIGIN_TZ", "DECISION_HOUR_ET", "MIN_MEETINGS",
           "MIN_MEETINGS_PER_PANEL", "END_MARKER", "Meeting", "parse", "FOMCCalendarFetcher"]
