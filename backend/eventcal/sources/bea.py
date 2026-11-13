"""
eventcal/sources/bea.py — US BEA release-dates JSON feed (register source #1).

EVENT_SOURCE_REGISTER.md §1: tier-1 / USA; JSON object keyed by release name,
each carrying `release_dates`: a list of ISO-8601 datetimes WITH timezone
(exact 13:30 / 12:30 UTC stamps — the feed itself encodes US DST, so the
stamps are taken verbatim, never recomputed from a fixed offset).  The file
carries stale satellite-account entries; per the register's failure-handling
row we FILTER to Gross Domestic Product and Personal Income and Outlays
(US_GDP / US_PCE in the scoring-doc §2 taxonomy) and ignore unknown names.

Schedule dates from this tier-1 feed enter as CONFIRMED
(CALENDAR_DATA_QUALITY.md §1: "Firm date (and time where stated) from a
tier-1 document — BEA JSON").  Parse failure ⇒ ParseError, never an empty
success (acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import time
import urllib.request
from typing import Optional
from zoneinfo import ZoneInfo

from ..normalize import NormalizedEvent, normalize_event
from .base import BaseFetcher, FetchResult, ParseError, tls_context

BEA_URL = "https://apps.bea.gov/API/signup/release_dates.json"

ORIGIN_TZ = "America/New_York"          # BEA releases at 08:30 ET; stamps arrive in UTC
_ET = ZoneInfo(ORIGIN_TZ)

# Register filter: release name in the feed → (event_type, title) — everything
# else in the file (satellite accounts etc.) is ignored by design.
RELEASES: dict[str, tuple[str, str]] = {
    "Gross Domestic Product": ("US_GDP", "US GDP release (BEA Gross Domestic Product)"),
    "Personal Income and Outlays": ("US_PCE", "US PCE release (BEA Personal Income and Outlays)"),
}


def _parse_stamp(raw: object, release: str) -> dt.datetime:
    if not isinstance(raw, str):
        raise ParseError(f"BEA_JSON: non-string release date {raw!r} under {release!r}")
    try:
        stamp = dt.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ParseError(f"BEA_JSON: unparseable release date {raw!r} under {release!r}") from exc
    if stamp.tzinfo is None:
        # the feed contract is tz-included stamps; a naive stamp is a layout change,
        # and guessing its zone would be the PIT bug normalize.py refuses.
        raise ParseError(f"BEA_JSON: naive (timezone-less) release date {raw!r} under {release!r}")
    return stamp


def parse(content: bytes, *, url: str = BEA_URL) -> tuple[NormalizedEvent, ...]:
    """Pure, offline parse of the release_dates.json bytes to the normal form.

    uid_hint is the release month ("US_GDP:2027-03"), the stable natural key,
    so a slipped date re-matches the same event; a second release in the same
    month (e.g. the 2026-04 pair in the live feed) gets ":2" etc. in
    chronological order."""
    sha = hashlib.sha256(content).hexdigest()
    try:
        doc = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParseError(f"BEA_JSON: content is not valid JSON ({exc})") from exc
    if not isinstance(doc, dict):
        raise ParseError(f"BEA_JSON: top level is {type(doc).__name__}, expected an object keyed by release name")
    missing = [name for name in RELEASES if name not in doc]
    if missing:
        raise ParseError(f"BEA_JSON: expected release(s) missing from the feed: {missing} — layout change?")
    events: list[NormalizedEvent] = []
    for name, (event_type, title) in RELEASES.items():
        entry = doc[name]
        if not isinstance(entry, dict) or not isinstance(entry.get("release_dates"), list):
            raise ParseError(f"BEA_JSON: {name!r} has no release_dates list — layout change?")
        stamps = sorted(_parse_stamp(raw, name) for raw in entry["release_dates"])
        if not stamps:
            raise ParseError(f"BEA_JSON: {name!r} release_dates is empty")
        seq_in_month: dict[str, int] = {}
        for stamp in stamps:
            local = stamp.astimezone(_ET)
            month_key = f"{local.year:04d}-{local.month:02d}"
            n = seq_in_month[month_key] = seq_in_month.get(month_key, 0) + 1
            uid = f"{event_type}:{month_key}" + (f":{n}" if n > 1 else "")
            events.append(normalize_event(
                event_type=event_type,
                event_date=local.date(),                    # local (ET) date of the release
                status="CONFIRMED",                          # firm tier-1 schedule date
                title=title,
                source_id=BEAReleaseDatesFetcher.source_id,
                source_url=url,
                event_ts=stamp,                              # aware UTC stamp, verbatim from the feed
                origin_tz=ORIGIN_TZ,
                source_doc_sha256=sha,
                known_at_basis=f"BEA release_dates.json (file_last_updated "
                               f"{doc.get('file_last_updated', 'unknown')})",
                uid_hint=uid,
            ))
    return tuple(events)


class BEAReleaseDatesFetcher(BaseFetcher):
    """Register source #1 — generic UA (permissive robots, unauthenticated
    endpoint), weekly cadence, sha256 short-circuit via content_sha256."""
    source_id = "BEA_JSON"
    url = BEA_URL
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
        events = parse(content, url=self.url)
        self._no_silent_empty(events)
        return FetchResult(events=events, url=self.url, http_status=status,
                           content_sha256=hashlib.sha256(content).hexdigest(),
                           latency_ms=latency_ms)


__all__ = ["BEA_URL", "ORIGIN_TZ", "RELEASES", "parse", "BEAReleaseDatesFetcher"]
