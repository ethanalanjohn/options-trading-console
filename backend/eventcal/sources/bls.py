"""
eventcal/sources/bls.py — US BLS CPI + Employment Situation schedule pages
(register source #2).

EVENT_SOURCE_REGISTER.md §2: tier-1 / USA; stable HTML tables
(<table class="release-list">, columns Reference Month | Release Date |
Release Time, all 08:30 AM Eastern).  BLS policy asks for an identified,
polite client ⇒ identified_ua=True (the generic identified client string from
base.py — never the trader's personal details).

UTC conversion: 08:30 ET is 13:30 UTC in winter (EST) and 12:30 UTC during US
DST (EDT).  DST is computed PER DATE with zoneinfo America/New_York — never a
fixed offset (Stage-2 acceptance a).

Schedule rows from this tier-1 page enter as CONFIRMED
(CALENDAR_DATA_QUALITY.md §1: "BLS schedule row").  Row-count sanity per the
register (≥ 10 rows expected on each annual schedule page); below that, or on
any unparseable cell, ⇒ ParseError — never an empty success (acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
import urllib.request
from dataclasses import dataclass
from typing import Optional
from zoneinfo import ZoneInfo

from ..normalize import NormalizedEvent, normalize_event
from .base import BaseFetcher, FetchResult, ParseError, tls_context

ORIGIN_TZ = "America/New_York"
_ET = ZoneInfo(ORIGIN_TZ)

MIN_ROWS = 10                               # register failure-handling row-count sanity

CPI_URL = "https://www.bls.gov/schedule/news_release/cpi.htm"
EMPSIT_URL = "https://www.bls.gov/schedule/news_release/empsit.htm"


@dataclass(frozen=True)
class ReleaseSpec:
    key: str                                 # "cpi" | "empsit"
    url: str
    event_type: str                          # scoring-doc §2 taxonomy (gate names kept exactly)
    page_marker: str                         # must appear in the page or it is the wrong/changed page
    title_fmt: str                           # .format(ref=<reference month label>)


RELEASES: dict[str, ReleaseSpec] = {
    "cpi": ReleaseSpec(
        key="cpi", url=CPI_URL, event_type="US_CPI",
        page_marker="Schedule of Releases for the Consumer Price Index",
        title_fmt="US CPI release (BLS Consumer Price Index, reference month {ref})"),
    "empsit": ReleaseSpec(
        key="empsit", url=EMPSIT_URL, event_type="US_NFP",
        page_marker="Schedule of Releases for the Employment Situation",
        title_fmt="US Non-farm Payrolls (BLS Employment Situation, reference month {ref})"),
}

_MONTHS = {m[:3].lower(): i for i, m in enumerate(
    ("January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"), start=1)}

_TABLE_RE = re.compile(r'<table\s+class="release-list">(.*?)</table>', re.S | re.I)
_ROW_RE = re.compile(r"<tr[^>]*>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*</tr>",
                     re.S | re.I)
# "Dec. 10, 2026" / "May 12, 2027" (May unabbreviated, others "Mon." + day + year)
_DATE_RE = re.compile(r"^([A-Za-z]+)\.?\s+(\d{1,2}),\s*(\d{4})$")
# "October 2026"
_REF_RE = re.compile(r"^([A-Za-z]+)\s+(\d{4})$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*(AM|PM)$", re.I)


def _month_num(name: str, what: str) -> int:
    n = _MONTHS.get(name[:3].lower())
    if n is None:
        raise ParseError(f"BLS_SCHEDULE: unknown month name {name!r} in {what}")
    return n


def _parse_row(ref_cell: str, date_cell: str, time_cell: str, spec: ReleaseSpec,
               ) -> tuple[str, dt.datetime]:
    """(reference-month key 'YYYY-MM', aware ET release instant) for one row."""
    mref = _REF_RE.match(ref_cell.strip())
    if not mref:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: unparseable reference month {ref_cell!r}")
    ref_key = f"{int(mref.group(2)):04d}-{_month_num(mref.group(1), 'reference month'):02d}"
    mdate = _DATE_RE.match(date_cell.strip())
    if not mdate:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: unparseable release date {date_cell!r}")
    month = _month_num(mdate.group(1), "release date")
    day, year = int(mdate.group(2)), int(mdate.group(3))
    mtime = _TIME_RE.match(time_cell.strip())
    if not mtime:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: unparseable release time {time_cell!r}")
    hour, minute = int(mtime.group(1)) % 12, int(mtime.group(2))
    if mtime.group(3).upper() == "PM":
        hour += 12
    try:
        # aware ET instant: zoneinfo applies the correct EST/EDT offset for THIS date
        instant = dt.datetime(year, month, day, hour, minute, tzinfo=_ET)
    except ValueError as exc:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: impossible date {date_cell!r}") from exc
    return ref_key, instant


def parse(content: bytes, release: str) -> tuple[NormalizedEvent, ...]:
    """Pure, offline parse of one schedule page's bytes to the normal form.
    `release` is "cpi" or "empsit"; the page marker is checked so the CPI
    parser fed another page fails loudly instead of mislabelling events.
    uid_hint is the reference month (e.g. "US_CPI:2026-11"), the stable
    natural key, so a slipped release date re-matches the same event."""
    spec = RELEASES.get(release)
    if spec is None:
        raise ValueError(f"unknown BLS release {release!r} — one of {sorted(RELEASES)}")
    html = content.decode("utf-8", errors="replace")
    if spec.page_marker not in html:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: page marker {spec.page_marker!r} absent — "
                         "wrong page or layout change")
    mtable = _TABLE_RE.search(html)
    if not mtable:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: no <table class=\"release-list\"> found — layout change")
    rows = _ROW_RE.findall(mtable.group(1))
    if len(rows) < MIN_ROWS:
        raise ParseError(f"BLS_SCHEDULE[{spec.key}]: only {len(rows)} schedule rows parsed "
                         f"(< {MIN_ROWS}) — layout change, not an empty calendar")
    sha = hashlib.sha256(content).hexdigest()
    events: list[NormalizedEvent] = []
    for ref_cell, date_cell, time_cell in rows:
        ref_key, instant = _parse_row(ref_cell, date_cell, time_cell, spec)
        events.append(normalize_event(
            event_type=spec.event_type,
            event_date=instant.date(),                      # local (ET) release date
            status="CONFIRMED",                              # firm tier-1 schedule row
            title=spec.title_fmt.format(ref=ref_cell.strip()),
            source_id=BLSScheduleFetcher.source_id,
            source_url=spec.url,
            event_ts=instant,                                # aware ET → stored UTC by normalize
            origin_tz=ORIGIN_TZ,
            source_doc_sha256=sha,
            known_at_basis=f"BLS news-release schedule page {spec.url}",
            uid_hint=f"{spec.event_type}:{ref_key}",
        ))
    return tuple(events)


class BLSScheduleFetcher(BaseFetcher):
    """Register source #2 — identified client per BLS usage policy (the
    generic identified string, no personal details), weekly cadence."""
    source_id = "BLS_SCHEDULE"
    cadence = "weekly"
    identified_ua = True
    timeout_s = 30.0

    def __init__(self, release: str = "cpi") -> None:
        if release not in RELEASES:
            raise ValueError(f"unknown BLS release {release!r} — one of {sorted(RELEASES)}")
        self.release = release
        self.url = RELEASES[release].url

    def fetch(self) -> FetchResult:
        req = urllib.request.Request(self.url, headers={"User-Agent": self.user_agent()})
        t0 = time.monotonic()
        with urllib.request.urlopen(req, context=tls_context(), timeout=self.timeout_s) as resp:
            content = resp.read()
            status: Optional[int] = getattr(resp, "status", None)
        latency_ms = int((time.monotonic() - t0) * 1000)
        events = parse(content, self.release)
        self._no_silent_empty(events)
        return FetchResult(events=events, url=self.url, http_status=status,
                           content_sha256=hashlib.sha256(content).hexdigest(),
                           latency_ms=latency_ms)


class BLSCPIFetcher(BLSScheduleFetcher):
    def __init__(self) -> None:
        super().__init__("cpi")


class BLSEmploymentSituationFetcher(BLSScheduleFetcher):
    def __init__(self) -> None:
        super().__init__("empsit")


__all__ = ["CPI_URL", "EMPSIT_URL", "ORIGIN_TZ", "RELEASES", "MIN_ROWS", "parse",
           "BLSScheduleFetcher", "BLSCPIFetcher", "BLSEmploymentSituationFetcher"]
