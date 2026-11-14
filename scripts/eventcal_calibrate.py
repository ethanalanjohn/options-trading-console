"""
scripts/eventcal_calibrate.py — Stage 6 phase B: measure the ONE pre-registered
reconstruction run (docs/EVENTCAL_PREREGISTRATION.md §5 steps 5-6).  The work
is backend/eventcal/calibration.py; this is the CLI.

Usage (from the irondesk/ directory), ALWAYS on the `sqlite3 .backup` copy the
reconstruction ran on:
    python -m scripts.eventcal_calibrate --db <copy.sqlite> --run-key <key> --repo <git repo>
                                         [--register] [--json out.json] [--quiet]

* check_prereg_frozen() and check_constants_under_test() first; refuses otherwise.
* Refuses unless the copy holds exactly one reconstruction run, it is
  --run-key, its leakage audit is all zeros (stored and re-run), and it was
  produced after the pre-registration commit (recorded_at and the recorded
  copy time).  Refuses a file named irondesk.db (the live app DB's name).
* Amendment A1 §9: refuses unless the run's sample range is exactly the
  pre-registered one, it recorded a git head that is (or descends from) the
  pre-registration commit, and every file sha256 it recorded equals the git
  blob at that head.  --repo is the git repository those checks read
  (read-only: cat-file / show / merge-base); default: this tree.  No git, or
  no such repository -> refused.
* Without --register: computes and prints the report, writes nothing.
  With --register: also appends one eventcal_calibration_v1 row per indicator
  (SER, SV, COMPOSITE, CC).  Idempotent: a run_key already registered is
  refused before anything is computed (exit 3) — nothing is overwritten.
* Exit 0 = measured (and registered with --register); 2 = refused; 3 = already
  registered.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

LIVE_DB_NAME = "irondesk.db"


def main(argv=None, out=print) -> int:
    from backend.eventcal import calibration as CAL
    from backend.eventcal import calibration_contracts as CCN
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="the sqlite3 .backup COPY the reconstruction ran on")
    ap.add_argument("--run-key", required=True, help="the ONE reconstruction run_key to measure (§5)")
    ap.add_argument("--register", action="store_true", help="append the eventcal_calibration_v1 rows")
    ap.add_argument("--json", default=None, help="write the full report JSON here")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--repo", default=None,
                    help="git repository holding the pre-registration commit and the run's recorded head "
                         "(read-only; default: this tree)")
    a = ap.parse_args(argv)

    try:                                                   # before anything else (§5 step 1)
        CCN.check_prereg_frozen()
        CCN.check_constants_under_test()
    except RuntimeError as exc:
        out(f"REFUSED, nothing measured or written: {exc}")
        return 2
    db = Path(a.db)
    if db.name == LIVE_DB_NAME:
        out(f"refusing {db}: the file is named {LIVE_DB_NAME} (the live app DB's name). Measure the "
            "`sqlite3 .backup` copy the reconstruction ran on.")
        return 2
    if not db.exists():
        out(f"no such DB: {db}")
        return 2
    if a.register:
        n = CAL.already_registered(db, a.run_key)
        if n:
            out(f"ALREADY REGISTERED: reconstruction run {a.run_key} has {n} eventcal_calibration_v1 row(s); "
                "the table is append-only and phase B measures one run — nothing written")
            return 3
    t0 = time.time()
    last = [0.0]

    def progress(label):
        if not a.quiet and time.time() - last[0] > 30:
            last[0] = time.time()
            out(f"  bootstrap … {label} ({time.time() - t0:.0f}s)")

    try:
        res = CAL.measure(db, a.run_key, progress=progress, **({"repo": a.repo} if a.repo else {}))
    except CAL.CalibrationRefused as exc:
        out(f"REFUSED, nothing measured or written: {exc}")
        return 2
    except RuntimeError as exc:                            # prereg / constants refusal inside measure
        out(f"REFUSED, nothing measured or written: {exc}")
        return 2
    if a.json:
        Path(a.json).write_text(json.dumps({"report": res["report"], "report_sha256": res["report_sha256"],
                                            "run_id": res["run_id"], "provenance": res["provenance"]},
                                           indent=2, sort_keys=True))
    if not a.quiet:
        out(CAL.render_text(res))
    if a.register:
        try:
            ids = CAL.register(db, res)
        except CAL.CalibrationRefused as exc:
            out(f"NOT REGISTERED: {exc}")
            return 3
        out(f"registered eventcal_calibration_v1 rows {ids} (run_id {res['run_id']})")
    out(f"runtime {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
