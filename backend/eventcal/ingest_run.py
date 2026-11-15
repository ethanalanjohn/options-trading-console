"""
eventcal/ingest_run.py — the ONE ingest code path shared by the manual CLI
(scripts/eventcal_ingest.py) and the Stage-5 scheduler jobs
(backend/eventcal/jobs.py).

Factored out of scripts/eventcal_ingest.py unchanged in behaviour: the source
register rows, the feed table (one row per fetch URL; BLS has two), the
offline-fixture replay path, the live path through sources.base.run_fetch
(base-UA policy + parse-failure contract), per-feed failure isolation that
COMMITS the failure row (never rolled back into NEVER_FETCHED), and the
honest per-feed summary.

Stage 5 adds to the summary the split the Fed page's dynamic bytes made
necessary: a fetch whose content bytes changed while every material field
stayed the same appends change_kind='verify' revisions, which used to be
printed as "revised".  Each summary row now carries
    revised   material / lifecycle revisions (date_change, time_change,
              status_change, cancel, complete, manual_correction)
    verified  verify revisions (content changed, material fields unchanged;
              or a weekly eventcal_verify stamp of an identical assertion)
derived from event_revision_v2 by fetch_log_id (store.revision_kind_counts) —
the numbers are the DB's numbers, never re-derived.

Detection channels (DETECTIONS; today only RBI_PRESS_RSS) are polled by the
same callers but are NOT feeds: they assert no forward calendar, so they never
go through run_fetch / store.ingest (whose contract is 'events or raise').
run_detection() fetches (or replays) the channel, applies its keyword filter
and writes exactly ONE event_fetch_log_v2 row (store.record_detection: 'ok',
or 'unchanged' when the content sha equals the last success of the same kind
— live vs replay), events_seen = filter matches, new/revised = 0, and never an
event_v2 head or revision.  Failures are logged exactly as run_fetch logs them
(parse_failed / blocked / timeout) and committed, so feed health reads the
channel like any other source.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import time
import tomllib
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from sqlalchemy import func, select

from . import store
from .models import EventFetchLogV2
from .sources import bea, bls, fomc
from .sources import rbi as rbi_mod
from .sources.base import BLOCKED_HTTP_STATUSES, ParseError, run_fetch
from .sources.boe import BoeMpcFetcher
from .sources.boj import BojMpmFetcher
from .sources.ecb import EcbGcFetcher
from .sources.mospi import MospiArcFetcher
from .sources.rbi import RbiMpcScheduleFetcher

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "eventcal"

# Offline replays are logged under this url prefix so nothing (feed health
# above all) can mistake a replay for a live network fetch.  Single source of
# truth: service.REPLAY_URL_PREFIX (imported lazily to avoid a cycle).
from .service import REPLAY_URL_PREFIX  # noqa: E402

# ── source register rows (EVENT_SOURCE_REGISTER.md, verified 2026-11-13) ──────
# Upserted (insert-if-absent) so feed health can name every source honestly,
# including ones never fetched (RBI_PRESS_RSS is a detection channel with no
# forward calendar: polled by run_detection below, never ingested as events).

REGISTER = [
    dict(source_id="BEA_JSON", name="US BEA release-dates JSON", tier=1, country="USA",
         url=bea.BEA_URL, feed_type="json",
         access_policy="permissive robots; unauthenticated endpoint; US-gov public domain",
         refresh_cadence="weekly", verified_at="2026-11-13",
         notes="GDP / Personal Income and Outlays (PCE); the register's normal form"),
    dict(source_id="BLS_SCHEDULE", name="US BLS CPI + Employment Situation schedules", tier=1,
         country="USA", url=bls.CPI_URL, feed_type="html",
         access_policy="identified polite client per BLS usage policy (generic string, no personal details)",
         refresh_cadence="weekly", verified_at="2026-11-13",
         notes="two pages, one register entry: cpi.htm + empsit.htm"),
    dict(source_id="FED_FOMC", name="US Federal Reserve FOMC meeting calendar", tier=1,
         country="USA", url=fomc.FOMC_URL, feed_type="html",
         access_policy="no robots restrictions; US-gov public domain",
         refresh_cadence="weekly", verified_at="2026-11-13",
         notes="tentative until confirmed at the preceding meeting -> PROVISIONAL/CONFIRMED"),
    dict(source_id="MOSPI_ARC", name="MoSPI Advance Release Calendar (PDF)", tier=1,
         country="India", url=MospiArcFetcher.url, feed_type="pdf",
         access_policy="GoI open-data norms; direct PDF download unblocked",
         refresh_cadence="quarterly", verified_at="2026-11-13",
         notes="filename prefix churns; re-discover via listing; PROVISIONAL always"),
    dict(source_id="RBI_MPC_SCHEDULE", name="RBI MPC meeting schedule page", tier=1,
         country="India", url=rbi_mod.URL, feed_type="html",
         access_policy="public page, generic UA", refresh_cadence="weekly",
         verified_at="2026-11-13", notes="FY schedule; Jan-Mar coverage gap each year"),
    dict(source_id="RBI_PRESS_RSS", name="RBI press-releases RSS (detection channel)", tier=1,
         country="India", url=rbi_mod.RSS_URL, feed_type="rss",
         access_policy="public feed, generic UA", refresh_cadence="daily",
         verified_at="2026-11-13",
         notes="confirmation/detection only — no forward calendar; polled (run_detection), "
               "fetch-logged, never ingested as events"),
    dict(source_id="ECB_GC_CALENDAR", name="ECB Governing Council meeting calendar", tier=1,
         country="Eurozone", url=EcbGcFetcher.url, feed_type="html",
         access_policy="public page, generic UA", refresh_cadence="weekly",
         verified_at="2026-11-13", notes="monetary-policy Day-2 rows only"),
    dict(source_id="BOE_MPC_DATES", name="Bank of England MPC dates", tier=1,
         country="UK", url=BoeMpcFetcher.url, feed_type="html",
         access_policy="public page, generic UA", refresh_cadence="weekly",
         verified_at="2026-11-13", notes="year comes from the section heading"),
    dict(source_id="BOJ_MPM_SCHEDULE", name="Bank of Japan MPM schedule", tier=1,
         country="Japan", url=BojMpmFetcher.url, feed_type="html",
         access_policy="public page, generic UA", refresh_cadence="weekly",
         verified_at="2026-11-13", notes="decision time unfixed on the page"),
]


# ── the ingestable feeds (one row per fetch URL; BLS has two) ─────────────────

@dataclass(frozen=True)
class Feed:
    source_id: str
    label: str                       # printed name (distinguishes the two BLS pages)
    fixture: str                     # file under tests/fixtures/eventcal/
    manifest_key: str                # MANIFEST.toml section
    url: str
    offline_parse: Callable          # (raw: bytes, today: dt.date) -> events
    make_fetcher: Callable           # () -> Fetcher for the network path


FEEDS = [
    Feed("BEA_JSON", "BEA_JSON", "bea_release_dates.json", "bea_release_dates",
         bea.BEA_URL, lambda raw, today: bea.parse(raw),
         lambda: bea.BEAReleaseDatesFetcher()),
    Feed("BLS_SCHEDULE", "BLS_SCHEDULE/cpi", "bls_cpi_schedule.html", "bls_cpi_schedule",
         bls.CPI_URL, lambda raw, today: bls.parse(raw, "cpi"),
         lambda: bls.BLSCPIFetcher()),
    Feed("BLS_SCHEDULE", "BLS_SCHEDULE/empsit", "bls_empsit_schedule.html", "bls_empsit_schedule",
         bls.EMPSIT_URL, lambda raw, today: bls.parse(raw, "empsit"),
         lambda: bls.BLSEmploymentSituationFetcher()),
    Feed("FED_FOMC", "FED_FOMC", "fomc_calendar.html", "fomc_calendar",
         fomc.FOMC_URL, lambda raw, today: fomc.parse(raw, today=today),
         lambda: fomc.FOMCCalendarFetcher()),
    Feed("MOSPI_ARC", "MOSPI_ARC", "mospi_arc.pdf", "mospi_arc",
         MospiArcFetcher.url, lambda raw, today: MospiArcFetcher().parse(raw),
         lambda: MospiArcFetcher()),
    Feed("RBI_MPC_SCHEDULE", "RBI_MPC_SCHEDULE", "rbi_mpc_schedule.html", "rbi_mpc_schedule",
         rbi_mod.URL, lambda raw, today: RbiMpcScheduleFetcher().parse(raw),
         lambda: RbiMpcScheduleFetcher()),
    Feed("ECB_GC_CALENDAR", "ECB_GC_CALENDAR", "ecb_gc_calendar.html", "ecb_gc_calendar",
         EcbGcFetcher.url, lambda raw, today: EcbGcFetcher().parse(raw),
         lambda: EcbGcFetcher()),
    Feed("BOE_MPC_DATES", "BOE_MPC_DATES", "boe_calendar.html", "boe_calendar",
         BoeMpcFetcher.url, lambda raw, today: BoeMpcFetcher().parse(raw),
         lambda: BoeMpcFetcher()),
    Feed("BOJ_MPM_SCHEDULE", "BOJ_MPM_SCHEDULE", "boj_calendar.html", "boj_calendar",
         BojMpmFetcher.url, lambda raw, today: BojMpmFetcher().parse(raw),
         lambda: BojMpmFetcher()),
]


# ── detection channels (polled + fetch-logged; never ingested as events) ─────

@dataclass(frozen=True)
class Detection:
    source_id: str
    label: str
    fixture: str                     # file under tests/fixtures/eventcal/
    manifest_key: str                # MANIFEST.toml section
    url: str


DETECTIONS = (
    Detection(rbi_mod.RSS_SOURCE_ID, rbi_mod.RSS_SOURCE_ID, "rbi_press_rss.xml", "rbi_press_rss",
              rbi_mod.RSS_URL),
)
DETECTION_SOURCE_IDS = tuple(d.source_id for d in DETECTIONS)

KNOWN_SOURCE_IDS = sorted({f.source_id for f in FEEDS} | set(DETECTION_SOURCE_IDS))


def manifest(fixtures_dir: Path = FIXTURES) -> dict:
    with open(fixtures_dir / "MANIFEST.toml", "rb") as fh:
        return tomllib.load(fh)


def register_sources(db) -> None:
    for row in REGISTER:
        store.register_source(db, **row)
    db.commit()


def summary_row(db, feed: Feed, log) -> dict:
    """One feed's honest summary from its fetch-log row and the revisions
    that row carries (store.revision_kind_counts)."""
    seen, new = log.events_seen, log.events_new
    kinds = store.revision_kind_counts(db, log.id)
    verified = kinds.get("verify", 0)
    revised_by_kind = {k: n for k, n in sorted(kinds.items()) if k not in ("discovered", "verify")}
    revised = sum(revised_by_kind.values())
    unchanged = (seen - new - revised - verified) if None not in (seen, new) else None
    return {"label": feed.label, "source_id": feed.source_id, "outcome": log.outcome,
            "seen": seen, "new": new, "revised": revised, "verified": verified,
            "unchanged": unchanged, "revised_by_kind": revised_by_kind,
            "fetch_log_id": log.id, "error": log.error}


def replay_url(feed: Feed) -> str:
    return f"{REPLAY_URL_PREFIX}{feed.fixture} (offline-fixture replay of {feed.url})"


def run_offline(db, feed: Feed, manifest_: dict, fixtures_dir: Path, *, verify: bool = False) -> dict:
    entry = manifest_[feed.manifest_key]
    raw = (fixtures_dir / feed.fixture).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    fetched_at = dt.datetime.fromisoformat(entry["fetched_at_utc"].replace("Z", "+00:00"))
    url = replay_url(feed)
    if entry.get("sha256") and sha != entry["sha256"]:
        msg = (f"fixture sha256 mismatch: {feed.fixture} is {sha}, MANIFEST.toml "
               f"[{feed.manifest_key}] says {entry['sha256']} — fixture changed without its "
               "manifest row; not parsed")
        store.record_fetch_failure(db, source_id=feed.source_id, url=url, outcome="parse_failed",
                                   error=msg, fetched_at=fetched_at)
        raise RuntimeError(msg)
    try:
        events = list(feed.offline_parse(raw, fetched_at.date()))
        if not events:
            raise ParseError(f"{feed.source_id}: parsed zero events from {feed.fixture} — "
                             "an empty success is never written")
    except Exception as exc:                               # same contract as run_fetch: log, then raise
        store.record_fetch_failure(db, source_id=feed.source_id, url=url, outcome="parse_failed",
                                   error=f"{type(exc).__name__}: {exc}", fetched_at=fetched_at,
                                   http_status=entry.get("http_status"))
        raise
    log = store.ingest(db, source_id=feed.source_id, url=url, events=list(events),
                       fetched_at=fetched_at, http_status=entry.get("http_status"),
                       content_sha256=sha, verify=verify)
    db.commit()
    return summary_row(db, feed, log)


def run_online(db, feed: Feed, *, verify: bool = False,
               fetched_at: Optional[dt.datetime] = None) -> dict:
    log = run_fetch(db, feed.make_fetcher(), verify=verify,
                    fetched_at=fetched_at)                 # base-UA policy lives on the fetcher
    db.commit()
    return summary_row(db, feed, log)


def max_log_id(db, source_id: str) -> int:
    return db.execute(select(func.max(EventFetchLogV2.id))
                      .where(EventFetchLogV2.source_id == source_id)).scalar_one() or 0


def _blocked_text(msg: str) -> bool:
    return any(f"HTTP Error {c}" in msg for c in BLOCKED_HTTP_STATUSES)


def persist_failure(db, feed: Feed, before_id: int, exc: Exception, url: str,
                    fetched_at: Optional[dt.datetime] = None) -> Optional[str]:
    """Keep the failure honest in event_fetch_log_v2.  run_fetch / ingest /
    the offline path have usually flushed a failure row already (parse_failed,
    blocked, timeout, ingest_failed; the ingest batch itself was rolled back by
    its SAVEPOINT) — COMMIT it rather than roll it back, or /health would claim
    NEVER_FETCHED for a source that was tried and failed.  When nothing was
    logged (an unexpected exception before any log write), file one."""
    try:
        if max_log_id(db, feed.source_id) <= before_id:
            msg = f"{type(exc).__name__}: {exc}"
            outcome = "blocked" if _blocked_text(msg) else "parse_failed"
            store.record_fetch_failure(db, source_id=feed.source_id, url=url,
                                       outcome=outcome, error=msg, fetched_at=fetched_at)
        db.commit()
        return None
    except Exception as exc2:                              # never mask the original failure
        db.rollback()
        return f"(failure row could not be written: {type(exc2).__name__}: {exc2})"


def failed_row(feed: Feed, exc: Exception, extra: Optional[str] = None) -> dict:
    return {"label": feed.label, "source_id": feed.source_id, "outcome": "FAILED",
            "seen": None, "new": None, "revised": None, "verified": None, "unchanged": None,
            "revised_by_kind": {}, "fetch_log_id": None,
            "error": f"{type(exc).__name__}: {exc}" + (f" {extra}" if extra else "")}


def run_feed(db, feed: Feed, *, offline: bool = False, manifest_: Optional[dict] = None,
             fixtures_dir: Path = FIXTURES, verify: bool = False,
             fetched_at: Optional[dt.datetime] = None) -> dict:
    """One feed through store.ingest with failure isolation: NEVER raises —
    a failure is a committed fetch-log row plus a FAILED summary row, and the
    session is left usable for the next feed."""
    before = max_log_id(db, feed.source_id)
    try:
        if offline:
            return run_offline(db, feed, manifest_ if manifest_ is not None else manifest(fixtures_dir),
                               fixtures_dir, verify=verify)
        return run_online(db, feed, verify=verify, fetched_at=fetched_at)
    except Exception as exc:
        extra = persist_failure(db, feed, before, exc,
                                url=replay_url(feed) if offline else feed.url, fetched_at=fetched_at)
        return failed_row(feed, exc, extra)


def run_feeds(db, feeds: Sequence[Feed], **kw) -> list[dict]:
    """Every feed in order, each isolated (run_feed): one feed's failure never
    stops or rolls back another's ingest."""
    return [run_feed(db, f, **kw) for f in feeds]


SUCCESS_OUTCOMES = ("ok", "unchanged")


# ── detection poll ────────────────────────────────────────────────────────────

MATCHES_KEPT = 10                     # matched items echoed into the summary (titles only)


def _is_replay_url(url: Optional[str]) -> bool:
    return (url or "").lower().startswith(REPLAY_URL_PREFIX.lower())


def _last_success_sha(db, source_id: str, *, replay: bool) -> Optional[str]:
    """content_sha256 of the source's latest 'ok'/'unchanged' row of the same
    kind (live rows for a live poll, replay rows for a replay)."""
    rows = db.execute(select(EventFetchLogV2)
                      .where(EventFetchLogV2.source_id == source_id,
                             EventFetchLogV2.outcome.in_(SUCCESS_OUTCOMES))
                      .order_by(EventFetchLogV2.id.desc())).scalars()
    for r in rows:
        if _is_replay_url(r.url) == replay:
            return r.content_sha256
    return None


def _manifest_entry(path: Path, det: Detection) -> Optional[dict]:
    """The MANIFEST.toml row of a replayed detection fixture (next to it), if any."""
    try:
        man = manifest(path.parent)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    entry = man.get(det.manifest_key)
    if entry and entry.get("file", path.name) == path.name:
        return entry
    return next((e for e in man.values() if isinstance(e, dict) and e.get("file") == path.name), None)


def detection_row(det: Detection, log, items, matched) -> dict:
    """A detection poll's summary row, in the feed summary's shape: seen =
    keyword-filter matches; new / revised / verified / unchanged are 0 — a
    detection channel asserts no events."""
    return {"label": det.label, "source_id": det.source_id, "outcome": log.outcome, "kind": "detection",
            "seen": log.events_seen, "new": 0, "revised": 0, "verified": 0, "unchanged": 0,
            "revised_by_kind": {}, "fetch_log_id": log.id, "error": None,
            "items": len(items), "mpc_related": [{"title": it.title, "pub_ts_utc": it.pub_ts_utc,
                                                  "link": it.link} for it in matched[:MATCHES_KEPT]],
            "note": f"detection only: {len(items)} item(s), {len(matched)} MPC-related; no events written"}


def run_detection(db, *, fetched_at: Optional[dt.datetime] = None,
                  offline_path: Optional[Path | str] = None,
                  det: Optional["Detection"] = None) -> dict:
    """Poll the RBI press-release RSS detection channel (or replay
    `offline_path`, a saved copy of the feed) and write exactly ONE
    event_fetch_log_v2 row; NEVER an event_v2 head or revision.

    Success: outcome 'ok', or 'unchanged' when the content sha equals the
    latest success of the same kind (live / replay); events_seen = number of
    MPC-related items (rbi.mpc_related), events_new = events_revised = 0.
    A replay is logged under REPLAY_URL_PREFIX (feed health: REPLAY_ONLY, never
    OK) at its MANIFEST.toml fetched_at, after the manifest sha check.
    Failure: ParseError -> parse_failed; HTTP 402/403/429 -> blocked; other
    HTTPError / URLError / OSError / timeout -> timeout (run_fetch's rules),
    committed via persist_failure.  NEVER raises: a failure is a FAILED
    summary row, the session left usable.  `det` defaults to DETECTIONS[0]
    (RBI_PRESS_RSS, the only channel and the only live client today)."""
    det = det or DETECTIONS[0]
    before = 0
    replay = offline_path is not None
    url = det.url
    try:
        before = max_log_id(db, det.source_id)
        if replay:
            path = Path(offline_path)
            url = f"{REPLAY_URL_PREFIX}{path.name} (offline-fixture replay of {det.url})"
            entry = _manifest_entry(path, det) or {}
            if fetched_at is None and entry.get("fetched_at_utc"):
                fetched_at = dt.datetime.fromisoformat(entry["fetched_at_utc"].replace("Z", "+00:00"))
            http_status = entry.get("http_status")
            raw = path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            latency_ms = None
            if entry.get("sha256") and sha != entry["sha256"]:
                msg = (f"fixture sha256 mismatch: {path.name} is {sha}, MANIFEST.toml "
                       f"[{det.manifest_key}] says {entry['sha256']} — fixture changed without its "
                       "manifest row; not parsed")
                store.record_fetch_failure(db, source_id=det.source_id, url=url, outcome="parse_failed",
                                           error=msg, fetched_at=fetched_at)
                raise RuntimeError(msg)
            try:
                items = rbi_mod.parse_rss(raw)
            except Exception as exc:
                store.record_fetch_failure(db, source_id=det.source_id, url=url, outcome="parse_failed",
                                           error=f"{type(exc).__name__}: {exc}", fetched_at=fetched_at,
                                           http_status=http_status)
                raise
        else:
            client = rbi_mod.RbiPressRss()
            t0 = time.monotonic()
            try:
                items, sha, http_status = client.fetch_items()
            except ParseError as exc:                      # run_fetch's failure contract, verbatim
                store.record_fetch_failure(db, source_id=det.source_id, url=url, outcome="parse_failed",
                                           error=str(exc), fetched_at=fetched_at)
                raise
            except urllib.error.HTTPError as exc:
                store.record_fetch_failure(db, source_id=det.source_id, url=url,
                                           outcome="blocked" if exc.code in BLOCKED_HTTP_STATUSES else "timeout",
                                           error=f"{type(exc).__name__}: {exc}", fetched_at=fetched_at,
                                           http_status=exc.code)
                raise
            except (TimeoutError, OSError) as exc:
                store.record_fetch_failure(db, source_id=det.source_id, url=url, outcome="timeout",
                                           error=f"{type(exc).__name__}: {exc}", fetched_at=fetched_at)
                raise
            latency_ms = int((time.monotonic() - t0) * 1000)
        matched = rbi_mod.mpc_related(items)
        last = _last_success_sha(db, det.source_id, replay=replay)
        outcome = "unchanged" if last is not None and last == sha else "ok"
        log = store.record_detection(db, source_id=det.source_id, url=url, outcome=outcome,
                                     content_sha256=sha, events_seen=len(matched), fetched_at=fetched_at,
                                     http_status=http_status, latency_ms=latency_ms)
        db.commit()
        return detection_row(det, log, items, matched)
    except Exception as exc:
        extra = persist_failure(db, det, before, exc, url=url, fetched_at=fetched_at)
        return failed_row(det, exc, extra)


def run_detections(db, ids: Optional[Sequence[str]] = None, *, offline: bool = False,
                   fixtures_dir: Path = FIXTURES, fetched_at: Optional[dt.datetime] = None,
                   detections: Optional[Sequence["Detection"]] = None) -> list[dict]:
    """Every detection channel in `ids` (default all) of `detections`
    (default DETECTIONS), each isolated."""
    rows = []
    for det in (DETECTIONS if detections is None else detections):
        if ids is not None and det.source_id not in ids:
            continue
        rows.append(run_detection(db, fetched_at=fetched_at, det=det,
                                  offline_path=(fixtures_dir / det.fixture) if offline else None))
    return rows


def summary_totals(rows: Sequence[dict]) -> dict:
    ok = [r for r in rows if r["outcome"] in SUCCESS_OUTCOMES]
    tot = lambda k: sum(r.get(k) or 0 for r in ok)         # noqa: E731
    return {"feeds": len(rows), "succeeded": len(ok), "failed": len(rows) - len(ok),
            "new": tot("new"), "revised": tot("revised"), "verified": tot("verified"),
            "unchanged": tot("unchanged")}


def format_summary(rows: Sequence[dict]) -> str:
    dash = lambda v: "-" if v is None else v               # noqa: E731  (a failed feed has no counts)
    lines = [f"{'source':<24} {'outcome':<14} {'seen':>5} {'new':>5} {'revised':>7} {'unchanged':>9} "
             f"{'verified':>8}  note"]
    for r in rows:
        note = (r.get("error") or r.get("note") or "")[:100]
        kinds = r.get("revised_by_kind") or {}
        if kinds:
            note = (" ".join(f"{k}={n}" for k, n in kinds.items()) + ("; " + note if note else ""))[:100]
        lines.append(f"{r['label']:<24} {r['outcome']:<14} {dash(r['seen']):>5} {dash(r['new']):>5} "
                     f"{dash(r['revised']):>7} {dash(r.get('unchanged')):>9} {dash(r.get('verified')):>8}  {note}")
    t = summary_totals(rows)
    lines.append(f"-- {t['feeds']} feed(s): {t['succeeded']} succeeded, {t['failed']} FAILED; "
                 f"events new {t['new']}, revised {t['revised']}, unchanged {t['unchanged']}, "
                 f"verified {t['verified']} (revised = material/lifecycle change; verified = content "
                 f"re-checked, material fields unchanged)")
    return "\n".join(lines)


__all__ = ["REGISTER", "Feed", "FEEDS", "Detection", "DETECTIONS", "DETECTION_SOURCE_IDS",
           "run_detection", "run_detections", "detection_row", "KNOWN_SOURCE_IDS", "FIXTURES", "REPLAY_URL_PREFIX",
           "manifest", "register_sources", "summary_row", "replay_url", "run_offline", "run_online",
           "max_log_id", "persist_failure", "failed_row", "run_feed", "run_feeds", "summary_totals",
           "format_summary", "SUCCESS_OUTCOMES"]
