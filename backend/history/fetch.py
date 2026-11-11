"""
history/fetch.py — polite, resumable NSE bhavcopy downloader + day-by-day ingest.

Politeness
  * one request at a time, at least `spacing_s` (default 1.0 s) apart;
  * 5xx / 429 / timeout / connection error → retry with exponential backoff
    (`backoff_s` × 2^attempt), at most `retries` retries;
  * 404 → `holiday_or_missing` (NSE publishes no file for a non-session);
  * any other status, or a payload that does not parse → `error`.

Resumability (bhavcopy_file_log, one row per (trade_date, format))
  * a date with an `ok` row is never fetched again unless force=True;
  * a `holiday_or_missing` date is skipped once it is more than
    MISSING_RECHECK_DAYS old (a file not published *yet* gets rechecked);
  * `error` dates are retried on the next run.
  Each date is written in its own transaction.

Dates: weekdays in [start, end].  Holidays known to backend/feed/calendar.py
are logged as holiday_or_missing without a request.  Weekend special
sessions (e.g. Budget Saturdays, Muhurat) are NOT iterated.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from backend.feed.calendar import is_holiday
from backend.history import bhavcopy_nse as bc
from backend.history import store

log = logging.getLogger(__name__)

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
HEADERS = {"User-Agent": USER_AGENT, "Referer": "https://www.nseindia.com/",
           "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}

MISSING_RECHECK_DAYS = 7


# ── HTTP ──────────────────────────────────────────────────────────────────────

@dataclass
class FetchResult:
    url: str
    status: Optional[int]          # HTTP status of the final attempt (None: no response)
    content: Optional[bytes]
    error: Optional[str] = None
    attempts: int = 0


class HttpFetcher:
    """GET with spacing and retries.  `session` is anything with
    .get(url, headers=, timeout=) returning an object with .status_code and
    .content (a requests.Session by default; tests pass a fake)."""

    def __init__(self, session=None, *, spacing_s: float = 1.0, retries: int = 3,
                 backoff_s: float = 2.0, timeout_s: float = 30.0,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self.spacing_s = max(0.0, float(spacing_s))
        self.retries = max(0, int(retries))
        self.backoff_s = max(0.0, float(backoff_s))
        self.timeout_s = timeout_s
        self._sleep = sleep
        self._clock = clock
        self._last: Optional[float] = None
        self.requests_made = 0

    def _space(self) -> None:
        if self._last is not None:
            wait = self.spacing_s - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def get(self, url: str) -> FetchResult:
        import requests  # only for exception classes
        last_err: Optional[str] = None
        status: Optional[int] = None
        for attempt in range(self.retries + 1):
            if attempt:
                self._sleep(self.backoff_s * (2 ** (attempt - 1)))
            self._space()
            self.requests_made += 1
            try:
                resp = self.session.get(url, headers=HEADERS, timeout=self.timeout_s)
            except (requests.Timeout, requests.ConnectionError, TimeoutError, ConnectionError) as e:
                status, last_err = None, f"{type(e).__name__}: {e}"
                continue
            status = int(resp.status_code)
            if status == 200:
                return FetchResult(url, 200, resp.content, None, attempt + 1)
            if status == 404:
                return FetchResult(url, 404, None, None, attempt + 1)
            if status >= 500 or status == 429:
                last_err = f"HTTP {status}"
                continue
            return FetchResult(url, status, None, f"HTTP {status}", attempt + 1)
        return FetchResult(url, status, None, last_err or "retries exhausted", self.retries + 1)


# ── ingest ────────────────────────────────────────────────────────────────────

@dataclass
class IngestSummary:
    start: str
    end: str
    dry_run: bool
    weekdays: int = 0
    skipped_done: int = 0
    ok: int = 0
    missing: int = 0
    known_holidays: int = 0
    error: int = 0
    rows_kept: int = 0
    requests: int = 0
    first_ok: Optional[str] = None
    last_ok: Optional[str] = None
    formats_used: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)       # (date, detail)
    planned: list = field(default_factory=list)      # dry-run: (date, [urls])
    stopped_by_limit: bool = False

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def weekdays(start: dt.date, end: dt.date):
    d = start
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += dt.timedelta(days=1)


def _is_done(rows: list, d: dt.date, today: dt.date) -> bool:
    if any(r.status == store.STATUS_OK for r in rows):
        return True
    if any(r.status == store.STATUS_MISSING for r in rows):
        return d <= today - dt.timedelta(days=MISSING_RECHECK_DAYS)
    return False


def _read_existing_log(engine: Engine, start: dt.date, end: dt.date) -> dict:
    if not all(store.history_tables_present(engine).values()):
        return {}
    with Session(engine) as db:
        return store.log_by_date(db, start.isoformat(), end.isoformat())


def ingest_range(engine: Engine, start: dt.date, end: dt.date, *,
                 fetcher: Optional[HttpFetcher] = None, symbol: str = "NIFTY",
                 force: bool = False, dry_run: bool = False,
                 limit_days: Optional[int] = None, archive_dir: Optional[Path] = None,
                 today: Optional[dt.date] = None,
                 progress: Optional[Callable[[str], None]] = None) -> IngestSummary:
    """Fetch, parse and store one bhavcopy per weekday in [start, end].

    dry_run: no request and no write; `planned` lists what would be fetched.
    limit_days: stop after this many dates needing a fetch (local archive
    reads count; known holidays and already-done dates do not).
    archive_dir: raw zips are read from here when present (no request) and
    every downloaded zip is saved here.
    """
    if end < start:
        raise ValueError(f"--to {end} is before --from {start}")
    today = today or dt.datetime.now(store.IST).date()
    say = progress or (lambda _m: None)
    s = IngestSummary(start.isoformat(), end.isoformat(), dry_run)
    if not dry_run:
        store.ensure_history_tables(engine)
    existing = _read_existing_log(engine, start, end)
    if fetcher is None and not dry_run:
        fetcher = HttpFetcher()
    archive_dir = Path(archive_dir) if archive_dir else None
    if archive_dir and not dry_run:
        archive_dir.mkdir(parents=True, exist_ok=True)
    attempted = 0

    for d in weekdays(start, end):
        s.weekdays += 1
        iso = d.isoformat()
        if not force and _is_done(existing.get(iso, []), d, today):
            s.skipped_done += 1
            continue
        fmts = bc.formats_for(d)

        if is_holiday(d):
            s.known_holidays += 1
            s.missing += 1
            if not dry_run:
                with Session(engine) as db, db.begin():
                    store.log_file(db, trade_date=iso, fmt=fmts[0], url=bc.url_for(d, fmts[0]),
                                   status=store.STATUS_MISSING, http_status=None,
                                   detail="known NSE holiday (backend/feed/calendar.py); not requested")
            continue

        if limit_days is not None and attempted >= limit_days:
            s.stopped_by_limit = True
            break
        attempted += 1

        if dry_run:
            s.planned.append((iso, [bc.url_for(d, f) for f in fmts]))
            continue

        outcome = _ingest_one_day(engine, d, fmts, fetcher, symbol, archive_dir)
        s.requests = fetcher.requests_made
        status, fmt, n, detail = outcome
        if status == store.STATUS_OK:
            s.ok += 1
            s.rows_kept += n
            s.formats_used[fmt] = s.formats_used.get(fmt, 0) + 1
            s.first_ok = s.first_ok or iso
            s.last_ok = iso
        elif status == store.STATUS_MISSING:
            s.missing += 1
        else:
            s.error += 1
            s.errors.append((iso, detail))
        say(f"{iso} {status:<18} {fmt or '-':<6} rows={n} {detail or ''}".rstrip())

    if fetcher is not None:
        s.requests = fetcher.requests_made
    return s


def _ingest_one_day(engine: Engine, d: dt.date, fmts: list[str], fetcher: HttpFetcher,
                    symbol: str, archive_dir: Optional[Path]):
    """Try each format in order; store the first that parses.  Returns
    (status, format_used, rows_kept, detail)."""
    iso = d.isoformat()
    last_status = store.STATUS_MISSING
    last_detail = None
    for fmt in fmts:
        url = bc.url_for(d, fmt)
        fname = bc.file_name(url)
        local = archive_dir / fname if archive_dir else None
        http_status: Optional[int]
        if local is not None and local.is_file():
            payload, http_status, src = local.read_bytes(), None, "local archive"
        else:
            res = fetcher.get(url)
            http_status = res.status
            if res.status == 404:
                with Session(engine) as db, db.begin():
                    store.log_file(db, trade_date=iso, fmt=fmt, url=url, status=store.STATUS_MISSING,
                                   http_status=404, rows_kept=0)
                last_status, last_detail = store.STATUS_MISSING, "404"
                continue
            if res.status != 200 or res.content is None:
                with Session(engine) as db, db.begin():
                    store.log_file(db, trade_date=iso, fmt=fmt, url=url, status=store.STATUS_ERROR,
                                   http_status=res.status, detail=res.error)
                return store.STATUS_ERROR, fmt, 0, res.error
            payload, src = res.content, "download"
            if local is not None:
                local.write_bytes(payload)

        sha = bc.sha256_hex(payload)
        try:
            rows = bc.parse_payload(payload, fmt, symbol=symbol, expected_date=d)
            if not rows:
                raise bc.BhavcopyFormatError(f"no {symbol} OPTIDX rows in file")
        except (bc.BhavcopyFormatError, ValueError, UnicodeDecodeError) as e:
            with Session(engine) as db, db.begin():
                store.log_file(db, trade_date=iso, fmt=fmt, url=url, status=store.STATUS_ERROR,
                               http_status=http_status, sha256=sha, detail=f"parse: {e}")
            return store.STATUS_ERROR, fmt, 0, f"parse: {e}"

        with Session(engine) as db, db.begin():
            n = store.replace_day(db, iso, symbol, rows, source_file=fname)
            store.log_file(db, trade_date=iso, fmt=fmt, url=url, status=store.STATUS_OK,
                           http_status=http_status, rows_kept=n, sha256=sha,
                           detail=None if src == "download" else src)
        return store.STATUS_OK, fmt, n, None
    return last_status, None, 0, last_detail
