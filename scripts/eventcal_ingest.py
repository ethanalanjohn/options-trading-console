"""
scripts/eventcal_ingest.py — one-shot event-calendar ingest (manual CLI).

Since Stage 5 the same ingest runs on a schedule (backend/eventcal/jobs.py:
eventcal_refresh daily 07:30 IST with per-source cadence gating,
eventcal_verify weekly); this CLI stays the manual path — including the
"manual re-enable after review" of a source feed health marked BLOCKED (the
scheduler never retries a BLOCKED source by itself).  Both run the ONE shared
code path, backend/eventcal/ingest_run.py: each Stage-2 fetcher through
store.ingest under the base-UA policy and the parse-failure contract (a layout
change raises and logs parse_failed — never a silent empty success), and an
honest per-source summary: new / revised / unchanged / verified / FAILED,
nothing massaged.  `revised` counts material/lifecycle revisions only;
`verified` counts verify revisions (content bytes changed — e.g. the Fed
page's dynamic markup — while every material field stayed the same).

    python -m scripts.eventcal_ingest --db data/irondesk.db
    python -m scripts.eventcal_ingest --db data/irondesk.db --source BEA_JSON
    python -m scripts.eventcal_ingest --db data/irondesk.db --verify
    python -m scripts.eventcal_ingest --db /tmp/t.db --offline-fixtures

--offline-fixtures replays the saved Stage-2 fixtures
(tests/fixtures/eventcal/, dated by their MANIFEST.toml) through the same
store.ingest path with zero network — the mode the API tests seed from.
--verify runs the weekly verify pass by hand (re-fetch, last_verified stamps,
provider-conflict detection) — the eventcal_verify job's code.

Detection channels (RBI_PRESS_RSS: press-release RSS, no forward calendar) are
polled after the feeds — ingest_run.run_detection: one fetch-log row, zero
events — on a plain run (or --source RBI_PRESS_RSS), replayed from
tests/fixtures/eventcal/rbi_press_rss.xml under --offline-fixtures, and
skipped under --verify (nothing to verify).

Every register entry (EVENT_SOURCE_REGISTER.md) is upserted into
event_source_v2 first, so /api/calendar/health reports a source that was
registered but never fetched as NEVER_FETCHED instead of omitting it.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:                        # python scripts/... invocation
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import create_engine                       # noqa: E402
from sqlalchemy.orm import sessionmaker                    # noqa: E402

from backend.eventcal import ingest_run as IR              # noqa: E402
from backend.eventcal.models import ensure_tables          # noqa: E402

# re-exported names (the CLI's historical surface; tests use FIXTURES/_manifest)
FIXTURES = IR.FIXTURES
REGISTER = IR.REGISTER
Feed = IR.Feed
FEEDS = IR.FEEDS
KNOWN_SOURCE_IDS = IR.KNOWN_SOURCE_IDS
replay_url = IR.replay_url
_manifest = IR.manifest
_register_sources = IR.register_sources


def _print_summary(rows: list[dict]) -> None:
    print(IR.format_summary(rows))


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m scripts.eventcal_ingest",
        description="One-shot event-calendar ingest (the scheduler's eventcal_refresh, by hand).")
    p.add_argument("--db", required=True, help="SQLite file, e.g. data/irondesk.db")
    p.add_argument("--source", action="append", default=None, metavar="NAME",
                   help=f"only this source_id (repeatable); one of {KNOWN_SOURCE_IDS}")
    p.add_argument("--offline-fixtures", action="store_true",
                   help="replay tests/fixtures/eventcal/ through store.ingest — zero network")
    p.add_argument("--verify", action="store_true",
                   help="weekly verify pass: stamp last_verified on every still-asserted event "
                        "and run provider-conflict detection")
    p.add_argument("--fixtures-dir", default=str(FIXTURES), help=argparse.SUPPRESS)  # tests only
    args = p.parse_args(argv)

    feeds = FEEDS
    detections = list(IR.DETECTION_SOURCE_IDS)
    if args.source:
        wanted = {s.upper() for s in args.source}
        unknown = wanted - set(KNOWN_SOURCE_IDS)
        if unknown:
            p.error(f"unknown --source {sorted(unknown)}; known: {KNOWN_SOURCE_IDS}")
        feeds = [f for f in FEEDS if f.source_id in wanted]
        detections = [d for d in detections if d in wanted]
    skipped_detections = detections if args.verify else []
    if args.verify:                                        # a detection channel has nothing to verify
        detections = []

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path}")
    ensure_tables(engine)                                  # idempotent; additive on a live DB
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    fixtures_dir = Path(args.fixtures_dir)
    manifest = _manifest(fixtures_dir) if args.offline_fixtures else None
    with SessionLocal() as db:
        _register_sources(db)
        rows = IR.run_feeds(db, feeds, offline=args.offline_fixtures, manifest_=manifest,
                            fixtures_dir=fixtures_dir, verify=args.verify)
        if detections:
            rows += IR.run_detections(db, detections, offline=args.offline_fixtures,
                                      fixtures_dir=fixtures_dir)
        conflicts = None
        if args.verify:
            from backend.eventcal import conflicts as CF
            conflicts = CF.record_conflicts(db, entered_by="manual:eventcal_ingest --verify")
            db.commit()
    _print_summary(rows)
    for sid in skipped_detections:
        print(f"-- {sid}: skipped under --verify (detection channel: no calendar events to verify)")
    if conflicts is not None:
        print(f"-- conflicts: {conflicts['detected']} detected, {len(conflicts['opened'])} opened, "
              f"{len(conflicts['closed'])} closed, {conflicts['open']} open")
    engine.dispose()
    return 0 if all(r["outcome"] in IR.SUCCESS_OUTCOMES for r in rows) else 1


if __name__ == "__main__":                                 # pragma: no cover
    sys.exit(main())
