"""
scripts/eventcal_ingest.py — one-shot event-calendar ingest (Stage 3).

The manual deploy step for the event_v2 family — the same precedent as the v1
calendar's seed_tables: run it by hand after a deploy (scheduler jobs are
Stage 5).  Each Stage-2 fetcher runs through store.ingest under the base-UA
policy and the parse-failure contract (a layout change raises and logs
parse_failed — never a silent empty success), and the script prints an honest
per-source summary: new / revised / unchanged / FAILED, nothing massaged.

    python -m scripts.eventcal_ingest --db data/irondesk.db
    python -m scripts.eventcal_ingest --db data/irondesk.db --source BEA_JSON
    python -m scripts.eventcal_ingest --db /tmp/t.db --offline-fixtures

--offline-fixtures replays the saved Stage-2 fixtures
(tests/fixtures/eventcal/, dated by their MANIFEST.toml) through the same
store.ingest path with zero network — the mode the API tests seed from.

Every register entry (EVENT_SOURCE_REGISTER.md) is upserted into
event_source_v2 first, so /api/calendar/health reports a source that was
registered but never fetched as NEVER_FETCHED instead of omitting it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:                        # python scripts/... invocation
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import create_engine, func, select         # noqa: E402
from sqlalchemy.orm import sessionmaker                    # noqa: E402

from backend.eventcal import store                         # noqa: E402
from backend.eventcal.models import EventFetchLogV2, ensure_tables  # noqa: E402
from backend.eventcal.sources import bea, bls, fomc        # noqa: E402
from backend.eventcal.sources.base import ParseError, run_fetch  # noqa: E402
from backend.eventcal.sources.boe import BoeMpcFetcher     # noqa: E402
from backend.eventcal.sources.boj import BojMpmFetcher     # noqa: E402
from backend.eventcal.sources.ecb import EcbGcFetcher      # noqa: E402
from backend.eventcal.sources.mospi import MospiArcFetcher  # noqa: E402
from backend.eventcal.sources.rbi import RbiMpcScheduleFetcher  # noqa: E402
from backend.eventcal.sources import rbi as rbi_mod        # noqa: E402

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "eventcal"

# ── source register rows (EVENT_SOURCE_REGISTER.md, verified 2026-11-13) ──────
# Upserted (insert-if-absent) so feed health can name every source honestly,
# including ones never fetched (RBI_PRESS_RSS is a detection channel with no
# forward calendar: registered, not ingested here).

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
         notes="confirmation/detection only — no forward calendar; not ingested by this CLI"),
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

KNOWN_SOURCE_IDS = sorted({f.source_id for f in FEEDS})


def _manifest(fixtures_dir: Path = FIXTURES) -> dict:
    with open(fixtures_dir / "MANIFEST.toml", "rb") as fh:
        return tomllib.load(fh)


def _register_sources(db) -> None:
    for row in REGISTER:
        store.register_source(db, **row)
    db.commit()


def _row(feed: Feed, log) -> dict:
    seen, new, rev = log.events_seen, log.events_new, log.events_revised
    unchanged = (seen - new - rev) if None not in (seen, new, rev) else None
    return {"label": feed.label, "source_id": feed.source_id, "outcome": log.outcome,
            "seen": seen, "new": new, "revised": rev, "unchanged": unchanged, "error": log.error}


# Offline replays are logged under service.REPLAY_URL_PREFIX ('fixture:') so
# nothing (feed health above all) can mistake a replay for a live network fetch.
from backend.eventcal.service import REPLAY_URL_PREFIX     # noqa: E402


def replay_url(feed: Feed) -> str:
    return f"{REPLAY_URL_PREFIX}{feed.fixture} (offline-fixture replay of {feed.url})"


def _run_offline(db, feed: Feed, manifest: dict, fixtures_dir: Path) -> dict:
    entry = manifest[feed.manifest_key]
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
                       content_sha256=sha)
    db.commit()
    return _row(feed, log)


def _run_online(db, feed: Feed) -> dict:
    log = run_fetch(db, feed.make_fetcher())               # base-UA policy lives on the fetcher
    db.commit()
    return _row(feed, log)


def _max_log_id(db, source_id: str) -> int:
    return db.execute(select(func.max(EventFetchLogV2.id))
                      .where(EventFetchLogV2.source_id == source_id)).scalar_one() or 0


def _persist_failure(db, feed: Feed, before_id: int, exc: Exception, url: str) -> Optional[str]:
    """Keep the failure honest in event_fetch_log_v2.  run_fetch / ingest /
    the offline path have usually flushed a failure row already (parse_failed,
    timeout, ingest_failed; the ingest batch itself was rolled back by its
    SAVEPOINT) — COMMIT it rather than roll it back, or /health would claim
    NEVER_FETCHED for a source that was tried and failed.  When nothing was
    logged (an unexpected exception before any log write), file one."""
    try:
        if _max_log_id(db, feed.source_id) <= before_id:
            msg = f"{type(exc).__name__}: {exc}"
            outcome = "blocked" if any(f"HTTP Error {c}" in msg for c in ("402", "403", "429")) \
                else "parse_failed"
            store.record_fetch_failure(db, source_id=feed.source_id, url=url,
                                       outcome=outcome, error=msg)
        db.commit()
        return None
    except Exception as exc2:                              # never mask the original failure
        db.rollback()
        return f"(failure row could not be written: {type(exc2).__name__}: {exc2})"


def _print_summary(rows: list[dict]) -> None:
    dash = lambda v: "-" if v is None else v               # noqa: E731  (a failed feed has no counts)
    print(f"{'source':<24} {'outcome':<14} {'seen':>5} {'new':>5} {'revised':>7} {'unchanged':>9}  note")
    for r in rows:
        note = (r.get("error") or "")[:100]
        print(f"{r['label']:<24} {r['outcome']:<14} {dash(r['seen']):>5} {dash(r['new']):>5} "
              f"{dash(r['revised']):>7} {dash(r.get('unchanged')):>9}  {note}")
    ok = [r for r in rows if r["outcome"] in ("ok", "unchanged")]
    tot = lambda k: sum(r[k] or 0 for r in ok)             # noqa: E731
    print(f"-- {len(rows)} feed(s): {len(ok)} succeeded, {len(rows) - len(ok)} FAILED; "
          f"events new {tot('new')}, revised {tot('revised')}, unchanged {tot('unchanged')}")


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m scripts.eventcal_ingest",
        description="One-shot event-calendar ingest (the v1 seed_tables-style manual deploy step).")
    p.add_argument("--db", required=True, help="SQLite file, e.g. data/irondesk.db")
    p.add_argument("--source", action="append", default=None, metavar="NAME",
                   help=f"only this source_id (repeatable); one of {KNOWN_SOURCE_IDS}")
    p.add_argument("--offline-fixtures", action="store_true",
                   help="replay tests/fixtures/eventcal/ through store.ingest — zero network")
    p.add_argument("--fixtures-dir", default=str(FIXTURES), help=argparse.SUPPRESS)  # tests only
    args = p.parse_args(argv)

    feeds = FEEDS
    if args.source:
        wanted = {s.upper() for s in args.source}
        unknown = wanted - set(KNOWN_SOURCE_IDS)
        if unknown:
            p.error(f"unknown --source {sorted(unknown)}; known: {KNOWN_SOURCE_IDS}")
        feeds = [f for f in FEEDS if f.source_id in wanted]

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path}")
    ensure_tables(engine)                                  # idempotent; additive on a live DB
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    fixtures_dir = Path(args.fixtures_dir)
    manifest = _manifest(fixtures_dir) if args.offline_fixtures else None
    rows: list[dict] = []
    with SessionLocal() as db:
        _register_sources(db)
        for feed in feeds:
            before = _max_log_id(db, feed.source_id)
            try:
                rows.append(_run_offline(db, feed, manifest, fixtures_dir) if args.offline_fixtures
                            else _run_online(db, feed))
            except Exception as exc:
                extra = _persist_failure(db, feed, before, exc,
                                         url=replay_url(feed) if args.offline_fixtures else feed.url)
                rows.append({"label": feed.label, "source_id": feed.source_id,
                             "outcome": "FAILED", "seen": None, "new": None, "revised": None,
                             "unchanged": None,
                             "error": f"{type(exc).__name__}: {exc}" + (f" {extra}" if extra else "")})
    _print_summary(rows)
    return 0 if all(r["outcome"] in ("ok", "unchanged") for r in rows) else 1


if __name__ == "__main__":                                 # pragma: no cover
    sys.exit(main())
