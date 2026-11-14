"""
scripts/eventcal_seed_verify.py — the v1 seed-pipeline verification pass by
hand (backend/eventcal/seed_verify.py; the weekly eventcal_verify job runs the
same code).  Re-derives research/event_sources build output from the
SOURCES.sha256-listed files, compares the committed seed with the gate's
event_calendar_v1 / event_schedule_doc_v1 rows, and REPORTS drift.  Never
fixes anything.

    python -m scripts.eventcal_seed_verify                     # app DB, read-only
    python -m scripts.eventcal_seed_verify --db /tmp/copy.db --json
    python -m scripts.eventcal_seed_verify --stamp --record    # stamp + job-run row
    python -m scripts.eventcal_seed_verify --src-tree <full saved-page tree>
    python -m scripts.eventcal_seed_verify --fingerprint 24bd944a3162020e

Default is READ-ONLY (the DB is opened with mode=ro).  --stamp writes the
whitelisted last_verified / seed_batch_id stamps on rows identical to the seed
(the only UPDATE the v1 triggers allow); --record also writes an
eventcal_job_run_v2 row (job eventcal_seed_verify, trigger manual) so
/api/calendar/health shows the result.  --fingerprint resolves an experiment's
recorded "calendar sha256 …" to the seed batch(es) verified with that calendar.

Exit status: 0 no drift, 1 drift / not deployed / pipeline drift, 2 error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:                        # python scripts/... invocation
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import create_engine                       # noqa: E402
from sqlalchemy.orm import Session                         # noqa: E402

from backend.eventcal import seed_verify as SV             # noqa: E402

DEFAULT_DB = REPO_ROOT / "data" / "irondesk.db"


def _engine(path: Path, read_only: bool):
    if read_only:
        return create_engine(f"sqlite:///file:{path}?mode=ro&uri=true")
    return create_engine(f"sqlite:///{path}")


def _print(c: dict) -> None:
    print(f"seed batch {c['seed_batch_id']}  outcome {c['outcome'].upper()}  at {c['at']}")
    s = c["sources"]
    print(f"  sources   SOURCES.sha256 {s['manifest_sha256']}: {s['listed']} listed, {s['on_disk']} on disk, "
          f"{s['matched']} match, {s['not_on_disk']} not on disk (large tree, not in the repo)"
          + ("" if s["ok"] else f"  MISMATCHED {s['mismatched']} MISSING {s['missing_in_repo']} "
                                f"UNLISTED {s['unlisted']}"))
    r = c["rederive"]
    print("  rederive  " + ", ".join(f"{k} {'ok' if v['ok'] else 'DRIFT ' + v.get('error', '')}"
                                     for k, v in r["stages"].items())
          + f"; re-derived from sources {r['rederived_from_sources']}, carried from the seed "
            f"{r['carried_from_seed']}")
    d = c["db"]
    if not d["tables_present"]:
        print(f"  db        v1 tables absent — {d['gate_reads']}")
    else:
        for side in ("docs", "events"):
            x = d[side]
            print(f"  db {side:6s} db {x['db']} seed {x['seed']} identical {x['matched']}  db_only {x['n_db_only']}  "
                  f"seed_only {x['n_seed_only']}  differ {x['n_differ']} (gate-material {x['n_gate_material']})  "
                  f"duplicate keys {x['n_duplicate_keys']}")
            for k in x["db_only"][:5]:
                print(f"      db only: {k}")
            for k in x["seed_only"][:5]:
                print(f"      seed only: {k}")
            for k in x["differ"][:5]:
                print(f"      differs: {k['key']} {sorted(k['fields'])}")
        print(f"  calendar  db {d['db_fingerprint']['sha256']}  seed {d['seed_fingerprint']['sha256']}  "
              f"({'equal' if d['fingerprints_equal'] else 'DIFFERENT'}); gate reads {d['gate_reads']}; "
              f"Stage-5 hardened {d['pit_hardened']}")
    print(f"  stamps    {c['stamps']}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--src", type=Path, default=SV.SRC_DIR, help="research/event_sources (default: the repo's)")
    ap.add_argument("--src-tree", type=Path, default=None,
                    help="the full saved-page tree: also re-run the whole build_seed.py and compare")
    ap.add_argument("--stamp", action="store_true", help="write last_verified / seed_batch_id stamps")
    ap.add_argument("--record", action="store_true", help="with --stamp: write an eventcal_job_run_v2 row")
    ap.add_argument("--fingerprint", default=None, help="resolve a calendar fingerprint to seed batch(es)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.record and not a.stamp:
        ap.error("--record needs --stamp")
    if not a.db.is_file():
        print(f"no database at {a.db}", file=sys.stderr)
        return 2
    eng = _engine(a.db, read_only=not a.stamp)
    try:
        with Session(bind=eng) as db:
            if a.fingerprint:
                hits = SV.batches_for_fingerprint(db, a.fingerprint)
                print(json.dumps(hits, indent=2) if a.json else
                      ("\n".join(f"{h['seed_batch_id']}  {h['matched']}  verified {h['verified_at']} "
                                 f"({h['outcome']})" for h in hits) or "no verified seed batch has that fingerprint"))
                return 0 if hits else 1
            started = dt.datetime.now(dt.timezone.utc)
            res = SV.verify(db, now=started, do_stamp=a.stamp, src_dir=a.src, src_tree=a.src_tree)
            c = SV.compact(res)
            if a.record:
                from backend.eventcal.models import EventcalJobRunV2
                db.add(EventcalJobRunV2(job=SV.JOB_SEED_VERIFY, trigger="manual", started_at=c["at"],
                                        finished_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                        outcome=c["outcome"], summary=json.dumps(c, sort_keys=True, default=str)))
            if a.stamp:
                db.commit()
    except Exception as exc:
        print(f"seed verification failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        eng.dispose()
    if a.json:
        print(json.dumps(c, indent=2, default=str))
    else:
        _print(c)
    return 0 if c["outcome"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
