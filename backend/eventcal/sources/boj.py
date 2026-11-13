"""
eventcal/sources/boj.py — Bank of Japan Monetary Policy Meeting schedule
(EVENT_SOURCE_REGISTER.md source #6, BoJ column; URL is the live
mpmsche_minu path — the brief's `mpmsche_minutes` is stale and 404s).

Page shape (verified 2026-11-13): per-year tables captioned "Table : YYYY"
whose first column ("Date of MPM") holds two-day meetings as
"Mon. D (Day.), D (Day.)" — the year appears ONLY in the caption;
'June'/'July' are unabbreviated and September is 'Sept.'.  Past rows wrap the
cell in a PDF link; whitespace may fall inside the cell (both handled).

Normal form: taxonomy type BOJ_MPM (scoring doc §2, B = 0.30 — the one G3
decision that hits INTRADAY during the NIFTY morning).  Multi-day meeting:
`meeting_start`/`meeting_end` are the two days and `event_date` is the FINAL
day (the statement day).  The decision time is UNFIXED (~midday JST, no time
on the page, per the register) so the event is stored **date-only**:
`event_ts_utc`/`decision_ts_utc` stay NULL — the untimed session-mapping rule
applies and nothing invents a timestamp.  origin_tz Asia/Tokyo (no DST) is
retained for display.  Schedule-table dates are firm tier-1 ⇒ CONFIRMED.

Parse failure (no year tables, unparsable date cell, weekday mismatch)
⇒ ParseError — never a silent empty success (Stage-2 acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as html_mod
import re
import time
import urllib.request

from ..normalize import NormalizedEvent, normalize_event
from .base import BaseFetcher, FetchResult, ParseError, tls_context

SOURCE_ID = "BOJ_MPM_SCHEDULE"
URL = "https://www.boj.or.jp/en/mopo/mpmsche_minu/index.htm"
ORIGIN_TZ = "Asia/Tokyo"               # JST, no DST
EVENT_TYPE = "BOJ_MPM"                 # taxonomy, scoring doc §2

_TABLE_RE = re.compile(r"Table\s*:\s*(\d{4})\s*</caption>(.*?)</table>", re.S)
_FIRST_CELL_RE = re.compile(r"<tr>\s*<td[^>]*>(.*?)</td>", re.S)
# "Dec. 17 (Thurs.), 18 (Fri.)" — month only once, day-2 number without month
_MPM_RE = re.compile(
    r"^(Jan\.|Feb\.|Mar\.|Apr\.|May|June|July|Aug\.|Sept\.|Oct\.|Nov\.|Dec\.)\s+"
    r"(\d{1,2})\s*\((\w+)\.?\)\s*,\s*(\d{1,2})\s*\((\w+)\.?\)")
_MONTHS = {"Jan.": 1, "Feb.": 2, "Mar.": 3, "Apr.": 4, "May": 5, "June": 6,
           "July": 7, "Aug.": 8, "Sept.": 9, "Oct.": 10, "Nov.": 11, "Dec.": 12}
_WEEKDAYS = {"Mon": 0, "Tues": 1, "Wed": 2, "Thurs": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def _cell_text(cell: str) -> str:
    return " ".join(html_mod.unescape(re.sub(r"<[^>]+>", " ", cell)).split())


def _check_weekday(date: dt.date, name: str, cell: str) -> None:
    expected = _WEEKDAYS.get(name)
    if expected is None:
        raise ParseError(f"{SOURCE_ID}: unknown weekday {name!r} in {cell!r}")
    if date.weekday() != expected:
        raise ParseError(f"{SOURCE_ID}: {date} contradicts weekday {name!r} in {cell!r} "
                         "— year/table pairing broke")


class BojMpmFetcher(BaseFetcher):
    """MPM schedule page → BOJ_MPM meetings (date-only, time unfixed)."""
    source_id = SOURCE_ID
    url = URL
    cadence = "weekly"                 # register: "Weekly at most"
    identified_ua = False              # no robots served, no bot wall; generic UA

    # ── pure, offline parse ───────────────────────────────────────────────────
    def parse(self, raw: bytes) -> tuple[NormalizedEvent, ...]:
        if b"</html>" not in raw.lower():
            # structural completeness: a truncated download silently drops
            # whole year tables (the table regex needs the closing tag), so a
            # cut-off page must raise — never partially ingest
            raise ParseError(f"{SOURCE_ID}: page is truncated — closing </html> marker missing")
        html = raw.decode("utf-8", errors="replace")
        tables = _TABLE_RE.findall(html)
        if not tables:
            raise ParseError(f"{SOURCE_ID}: no 'Table : <year>' captions found — layout changed")
        events = []
        for year_s, body in tables:
            year = int(year_s)
            cells = [_cell_text(c) for c in _FIRST_CELL_RE.findall(body)]
            if not cells:
                raise ParseError(f"{SOURCE_ID}: {year} table has no MPM rows — layout changed")
            for cell in cells:
                m = _MPM_RE.match(cell)
                if m is None:
                    raise ParseError(f"{SOURCE_ID}: unparsable 'Date of MPM' cell {cell!r} "
                                     f"in the {year} table")
                month = _MONTHS[m.group(1)]
                d1, d2 = int(m.group(2)), int(m.group(4))
                try:
                    start = dt.date(year, month, d1)
                    end = dt.date(year, month, d2)
                except ValueError as exc:
                    raise ParseError(f"{SOURCE_ID}: impossible date in {cell!r} ({year})") from exc
                if not (0 < (end - start).days <= 3):
                    raise ParseError(f"{SOURCE_ID}: implausible meeting span in {cell!r} ({year})")
                _check_weekday(start, m.group(3), cell)
                _check_weekday(end, m.group(5), cell)
                events.append(normalize_event(
                    event_type=EVENT_TYPE,
                    event_date=end,                    # statement on the final day
                    status="CONFIRMED",                # firm schedule-table date, tier-1
                    title="BoJ Monetary Policy Meeting — statement on final day, "
                          "time unfixed (~midday JST, intraday for NIFTY)",
                    source_id=SOURCE_ID,
                    source_url=URL,                    # citation retained per event
                    origin_tz=ORIGIN_TZ,
                    meeting_start=start,
                    meeting_end=end,
                    # decision_ts/event_ts deliberately omitted: the page fixes no
                    # time and inventing one would be a PIT bug — date-only event.
                    # Document sha lives on the fetch-log row (content_sha256),
                    # reached from every revision via fetch_log_id.
                    uid_hint=f"{EVENT_TYPE}:{end:%Y-%m}",  # one MPM per listed month
                ))
        if not events:
            raise ParseError(f"{SOURCE_ID}: zero MPM meetings parsed — layout changed")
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


__all__ = ["BojMpmFetcher", "SOURCE_ID", "URL", "EVENT_TYPE", "ORIGIN_TZ"]
