"""
eventcal/sources/rbi.py — RBI MPC schedule page + press-releases RSS
(EVENT_SOURCE_REGISTER.md source #5).

Two channels, deliberately different in kind:

1. **Schedule page** (`Annualpolicy.aspx`) — the forward calendar.  Shape
   (verified 2026-11-13): a heading "Meeting Schedule of the Monetary Policy
   Committee for 2026-2027" followed by a table of free-form cells
   "Month D, D and D, YYYY".  The layout changes yearly ⇒ defensive regex;
   any unrecognised cell inside the schedule table raises ParseError — parse
   failure alerts rather than silently dropping (register failure handling).
   One event per meeting, taxonomy type RBI_MPC (gate-required, B = 0.85):
   `meeting_start`/`meeting_end` are the meeting's own days (context, score 0),
   `decision_ts_utc` is ~10:00 IST on the FINAL day — the only instant that
   scores/gates; 10:00 IST = 04:30 UTC, intraday for NIFTY (same session).
   Firm FY-schedule dates from the tier-1 page ⇒ CONFIRMED.  The page carries
   one financial year at a time (FY 2027-28 publishes ~Mar-Apr 2027) — the
   structural Jan-Mar coverage gap surfaces through Stage-5 horizon watch,
   never through this parser inventing dates.

2. **Press-releases RSS** — a same-day detection/confirmation firehose, NOT a
   forward calendar (no future dates by design).  Its items are
   **discovery-tier**: parse_rss() returns RssItem records, not calendar
   events, and nothing here ever flips an event's status — promotion to
   CONFIRMED/COMPLETED happens only through the store's revision path when a
   caller (Stage-5 verify / Stage-6 outcomes) cites the matched release.
   `mpc_related()` applies the register's title keywords ("Monetary Policy",
   "MPC", "Repo Rate"); `match_decision_release()` pairs an item with a known
   decision date for confirmation.  Feed quirks handled per register/manifest:
   UTF-8 BOM, single-line XML, CDATA titles with entity-encoded glyphs
   (&#8377;), pubDate with no timezone suffix (IST implied).

Malformed content in either channel raises ParseError — never an empty
success (register general rules / Stage-2 acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as html_mod
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Optional, Sequence

from ..normalize import NormalizedEvent, normalize_event, to_utc_iso
from .base import BaseFetcher, FetchResult, ParseError, tls_context

SOURCE_ID = "RBI_MPC_SCHEDULE"
URL = "https://www.rbi.org.in/Scripts/Annualpolicy.aspx"       # canonical (new portal 301s back)
RSS_SOURCE_ID = "RBI_PRESS_RSS"
RSS_URL = "https://www.rbi.org.in/pressreleases_rss.xml"
ORIGIN_TZ = "Asia/Kolkata"
EVENT_TYPE = "RBI_MPC"                 # gate-required taxonomy name, kept exactly
DECISION_LOCAL = dt.time(10, 0)        # policy decision ~10:00 IST on the final meeting day

# register: RSS filter keywords — it is a high-volume firehose
MPC_KEYWORDS = ("monetary policy", "mpc", "repo rate")

_HEADING_RE = re.compile(
    r"Meeting Schedule of the Monetary Policy Committee for\s*(\d{4})\s*-\s*(\d{4})")
_TABLE_RE = re.compile(r"(?s)<table.*?</table>")
_CELL_RE = re.compile(r"(?s)<td[^>]*>(.*?)</td>")
_TAG_RE = re.compile(r"<[^>]+>")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june",
     "july", "august", "september", "october", "november", "december"))}


def _clean(cell: str) -> str:
    return " ".join(html_mod.unescape(_TAG_RE.sub(" ", cell)).split())


def _parse_meeting_cell(cell: str) -> tuple[dt.date, dt.date]:
    """'June 3, 4 and 5, 2026' (free-form month-day list, possibly spanning a
    month boundary) → (first_day, last_day).  Anything unrecognisable raises."""
    m = re.match(r"^\s*(.+?),?\s+(\d{4})\s*$", cell)
    if not m:
        raise ParseError(f"{SOURCE_ID}: unrecognised schedule cell {cell!r}")
    body, year = m.group(1), int(m.group(2))
    month: Optional[int] = None
    days: list[dt.date] = []
    for word, day in re.findall(r"([A-Za-z]+)|(?<!\d)(\d{1,2})(?!\d)", body):
        if word:
            if word.lower() in _MONTHS:
                month = _MONTHS[word.lower()]
            elif word.lower() != "and":
                raise ParseError(f"{SOURCE_ID}: unexpected token {word!r} in cell {cell!r}")
        else:
            if month is None:
                raise ParseError(f"{SOURCE_ID}: day before month in cell {cell!r}")
            try:
                days.append(dt.date(year, month, int(day)))
            except ValueError as exc:
                raise ParseError(f"{SOURCE_ID}: impossible date in cell {cell!r}") from exc
    if len(days) < 2 or days != sorted(days) or (days[-1] - days[0]).days > 7:
        raise ParseError(f"{SOURCE_ID}: implausible meeting window in cell {cell!r}")
    return days[0], days[-1]


class RbiMpcScheduleFetcher(BaseFetcher):
    """Annualpolicy.aspx FY schedule → RBI_MPC meetings."""
    source_id = SOURCE_ID
    url = URL
    cadence = "weekly"                 # + daily during Feb-Apr via Stage-5 scheduler policy
    identified_ua = False              # served normally to a generic fetch; RSS published for syndication

    # ── pure, offline parse ───────────────────────────────────────────────────
    def parse(self, raw: bytes) -> tuple[NormalizedEvent, ...]:
        page = raw.decode("utf-8", errors="replace")
        head = _HEADING_RE.search(page)
        if not head:
            raise ParseError(f"{SOURCE_ID}: MPC schedule heading not found — layout changed "
                             "or FY schedule not published")
        table = _TABLE_RE.search(page, head.end())
        if not table:
            raise ParseError(f"{SOURCE_ID}: no schedule table after the FY heading — layout changed")
        cells = [_clean(c) for c in _CELL_RE.findall(table.group(0))]
        cells = [c for c in cells if c]
        if not cells:
            raise ParseError(f"{SOURCE_ID}: schedule table has no date cells — layout changed")
        events = []
        for cell in cells:
            first, last = _parse_meeting_cell(cell)                # any bad cell ⇒ ParseError
            events.append(normalize_event(
                event_type=EVENT_TYPE,
                event_date=last,                                   # decision day (intraday IST)
                status="CONFIRMED",                                # firm tier-1 FY-schedule date
                title=f"RBI Monetary Policy Committee meeting, {cell} "
                      f"(policy decision ~10:00 IST on {last.isoformat()})",
                source_id=SOURCE_ID,
                source_url=URL,                                    # citation retained per event
                origin_tz=ORIGIN_TZ,
                meeting_start=first,                               # meeting days are context,
                meeting_end=last,                                  #   only the decision scores
                decision_ts=dt.datetime.combine(last, DECISION_LOCAL),  # naive → Asia/Kolkata
                known_at_basis=f"RBI Annualpolicy.aspx — 'Meeting Schedule of the Monetary "
                               f"Policy Committee for {head.group(1)}-{head.group(2)}'",
                uid_hint=f"{EVENT_TYPE}:{last:%Y-%m}",             # final-day month: the MPC meets
            ))                                                     #   at most once per calendar month;
                                                                   #   a positional (Nth-cell) uid would
                                                                   #   shift on an inserted off-cycle row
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


# ── RSS detection/confirmation channel (NOT a calendar fetcher) ───────────────

@dataclass(frozen=True)
class RssItem:
    """One press release — discovery-tier data, never a calendar event."""
    title: str
    link: str
    pub_ts_utc: str                    # UTC ISO (pubDate has no TZ suffix; IST implied)
    pub_raw: str

    @property
    def pub_date_ist(self) -> dt.date:
        """The release's own (IST) calendar date."""
        return dt.datetime.strptime(self.pub_raw.strip(), "%a, %d %b %Y %H:%M:%S").date()


_ITEM_RE = re.compile(r"(?s)<item>(.*?)</item>")
_FIELD_RES = {f: re.compile(rf"(?s)<{f}>(.*?)</{f}>") for f in ("title", "link", "pubDate")}
_CDATA_RE = re.compile(r"(?s)^\s*<!\[CDATA\[(.*?)\]\]>\s*$")


def _pub_to_utc(pub: str) -> str:
    """'Fri, 13 Nov 2026 14:55:00' (no TZ suffix — IST implied, per register)
    → UTC ISO.  An explicit offset, if the feed ever grows one, is honoured."""
    s = pub.strip()
    try:
        naive = dt.datetime.strptime(s, "%a, %d %b %Y %H:%M:%S")
        return to_utc_iso(naive, ORIGIN_TZ)
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime
    try:
        parsed = parsedate_to_datetime(s)
    except (TypeError, ValueError) as exc:
        raise ParseError(f"{RSS_SOURCE_ID}: unparseable pubDate {pub!r}") from exc
    return to_utc_iso(parsed, ORIGIN_TZ)


def _unwrap(text: str) -> str:
    m = _CDATA_RE.match(text)
    body = m.group(1) if m else text
    return " ".join(html_mod.unescape(body).split())      # &#8377;-style glyphs inside CDATA


def parse_rss(raw: bytes) -> tuple[RssItem, ...]:
    """Pure, offline RSS 2.0 parse.  Returns press-release items — by design
    there are no forward dates here and no NormalizedEvents: the feed is a
    detection channel (register #5), and its items are never silently promoted
    to CONFIRMED calendar entries."""
    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]                                     # UTF-8 BOM (register quirk)
    text: Optional[str] = None
    try:
        root = ET.fromstring(raw)
        if root.tag != "rss":
            raise ParseError(f"{RSS_SOURCE_ID}: root element {root.tag!r} is not <rss>")
    except ET.ParseError:
        # register: "minor entity-encoding glitches" — fall back to a tolerant
        # textual item scan rather than dropping the feed
        text = raw.decode("utf-8", errors="replace")
        if "<rss" not in text:
            raise ParseError(f"{RSS_SOURCE_ID}: content is not an RSS document")
    items: list[RssItem] = []
    if text is None:
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = (it.findtext("pubDate") or "").strip()
            if not title or not link or not pub:
                raise ParseError(f"{RSS_SOURCE_ID}: item missing title/link/pubDate")
            items.append(RssItem(title=_unwrap(title), link=link,
                                 pub_ts_utc=_pub_to_utc(pub), pub_raw=pub))
    else:
        for block in _ITEM_RE.findall(text):
            fields = {}
            for f, rx in _FIELD_RES.items():
                m = rx.search(block)
                if not m:
                    raise ParseError(f"{RSS_SOURCE_ID}: item missing <{f}>")
                fields[f] = m.group(1)
            items.append(RssItem(title=_unwrap(fields["title"]), link=fields["link"].strip(),
                                 pub_ts_utc=_pub_to_utc(fields["pubDate"]),
                                 pub_raw=fields["pubDate"].strip()))
    if not items:
        raise ParseError(f"{RSS_SOURCE_ID}: zero <item> entries — feed layout changed")
    return tuple(items)


def mpc_related(items: Sequence[RssItem]) -> tuple[RssItem, ...]:
    """The register's keyword filter over the firehose."""
    return tuple(it for it in items
                 if any(k in it.title.lower() for k in MPC_KEYWORDS))


def match_decision_release(items: Sequence[RssItem], decision_date: dt.date) -> Optional[RssItem]:
    """The MPC-outcome press release for a known decision date, if the feed
    carries it — the Stage-5/6 confirmation hook (last_verified stamp /
    event_outcome_v2.announced_ts_utc).  Returns the item only; status
    promotion stays with the store's cited revision path, NEVER here."""
    for it in mpc_related(items):
        if it.pub_date_ist == decision_date:
            return it
    return None


class RbiPressRss:
    """Detection-channel client.  Intentionally NOT a base.Fetcher: the feed
    asserts no forward calendar events, so running it through run_fetch()
    (whose contract is 'events or raise') would be a category error.  It is
    polled each refresh run (register cadence) and its matches feed the
    confirmation paths above."""
    source_id = RSS_SOURCE_ID
    url = RSS_URL
    cadence = "daily"                  # every eventcal_refresh run

    def user_agent(self) -> str:
        from .base import GENERIC_UA
        return GENERIC_UA

    def fetch_items(self) -> tuple[tuple[RssItem, ...], str, int]:
        """Network step (never exercised by tests): returns (items, sha256,
        http_status); malformed feed content raises ParseError."""
        req = urllib.request.Request(self.url, headers={"User-Agent": self.user_agent()})
        with urllib.request.urlopen(req, context=tls_context(), timeout=30) as resp:
            raw = resp.read()
            http_status = resp.status
        return parse_rss(raw), hashlib.sha256(raw).hexdigest(), http_status


__all__ = ["RbiMpcScheduleFetcher", "RbiPressRss", "RssItem", "parse_rss", "mpc_related",
           "match_decision_release", "SOURCE_ID", "RSS_SOURCE_ID", "URL", "RSS_URL",
           "EVENT_TYPE", "ORIGIN_TZ", "DECISION_LOCAL", "MPC_KEYWORDS"]
