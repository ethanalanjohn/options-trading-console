"""
eventcal/sources/boe.py — Bank of England MPC decision dates
(EVENT_SOURCE_REGISTER.md source #6, BoE column).

Page shape (verified 2026-11-13): per-year sections headed
`<h2>YYYY confirmed dates</h2>` followed by a two-column table whose first cell
is "Thursday D Month" — **without a year** (the register's noted parser
gotcha): the year comes only from the section heading.  The second cell names
what is published that day (MPC Summary and minutes, Monetary Policy Report).

Normal form: taxonomy type BOE_MPC (scoring doc §2, B = 0.10, next-session
impact: 12:00 London = 17:30 IST).  Single-day announcements: event_ts is
12:00 Europe/London (GMT/BST DST-correct → 12:00 UTC winter, 11:00 UTC
summer).  The printed weekday is verified against the computed date —
a mismatch means the year/row pairing broke, which raises instead of
ingesting a wrong date.  "Confirmed dates" headings = firm tier-1 schedule
⇒ CONFIRMED.

Parse failure (no confirmed-dates section, unparsable row, weekday mismatch)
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

SOURCE_ID = "BOE_MPC_DATES"
URL = "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates"
ORIGIN_TZ = "Europe/London"            # GMT/BST, IANA zoneinfo name
EVENT_TYPE = "BOE_MPC"                 # taxonomy, scoring doc §2
DECISION_LOCAL = dt.time(12, 0)        # MPC announcements 12:00 London time

_SECTION_RE = re.compile(r"<h2>\s*(\d{4})\s*confirmed dates\s*</h2>(.*?)</table>", re.S)
_ROW_RE = re.compile(r"<tr>\s*<td>(.*?)</td>\s*<td>(.*?)</td>", re.S)
_DATE_RE = re.compile(r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+(\d{1,2})\s+([A-Za-z]+)$")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ("January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"))}


def _cell_text(cell: str) -> str:
    """Tag-stripped, entity-decoded, whitespace-normalised cell text
    (handles the page's &nbsp; inside dates)."""
    return " ".join(html_mod.unescape(re.sub(r"<[^>]+>", " ", cell)).split())


def _parse_row_date(year: int, cell: str) -> dt.date:
    text = _cell_text(cell)
    m = _DATE_RE.match(text)
    if m is None:
        raise ParseError(f"{SOURCE_ID}: unparsable date cell {text!r} in the {year} table")
    weekday, day, month_name = m.group(1), int(m.group(2)), m.group(3)
    month = _MONTHS.get(month_name)
    if month is None:
        raise ParseError(f"{SOURCE_ID}: unknown month {month_name!r} in {text!r}")
    try:
        date = dt.date(year, month, day)
    except ValueError as exc:
        raise ParseError(f"{SOURCE_ID}: impossible date {text!r} for year {year}") from exc
    if date.strftime("%A") != weekday:
        raise ParseError(f"{SOURCE_ID}: {date} is a {date.strftime('%A')} but the page says "
                         f"{weekday!r} — year/row pairing broke")
    return date


class BoeMpcFetcher(BaseFetcher):
    """Upcoming-MPC-dates page → BOE_MPC decision dates."""
    source_id = SOURCE_ID
    url = URL
    cadence = "weekly"                 # register: "Weekly at most"
    identified_ua = False              # robots permissive for MPC pages; generic UA

    # ── pure, offline parse ───────────────────────────────────────────────────
    def parse(self, raw: bytes) -> tuple[NormalizedEvent, ...]:
        html = raw.decode("utf-8", errors="replace")
        sections = _SECTION_RE.findall(html)
        if not sections:
            raise ParseError(f"{SOURCE_ID}: no '<year> confirmed dates' section found — layout changed")
        events = []
        for year_s, table in sections:
            year = int(year_s)
            rows = _ROW_RE.findall(table)
            if not rows:
                raise ParseError(f"{SOURCE_ID}: {year} confirmed-dates table has no rows — layout changed")
            for date_cell, desc_cell in rows:
                date = _parse_row_date(year, date_cell)
                desc = _cell_text(desc_cell)
                title = "Bank of England MPC rate decision (12:00 London)"
                if desc:
                    title += f" — {desc}"
                events.append(normalize_event(
                    event_type=EVENT_TYPE,
                    event_date=date,
                    status="CONFIRMED",                # 'confirmed dates' heading, tier-1 schedule
                    title=title,
                    source_id=SOURCE_ID,
                    source_url=URL,                    # citation retained per event
                    event_ts=dt.datetime.combine(date, DECISION_LOCAL),  # naive → Europe/London
                    origin_tz=ORIGIN_TZ,
                    # document sha lives on the fetch-log row (content_sha256),
                    # reached from every revision via fetch_log_id
                    uid_hint=f"{EVENT_TYPE}:{date:%Y-%m}",  # one MPC announcement per listed month
                ))
        if not events:
            raise ParseError(f"{SOURCE_ID}: zero MPC dates parsed — layout changed")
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


__all__ = ["BoeMpcFetcher", "SOURCE_ID", "URL", "EVENT_TYPE", "ORIGIN_TZ"]
