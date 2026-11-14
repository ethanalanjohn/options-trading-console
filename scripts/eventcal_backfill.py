"""
scripts/eventcal_backfill.py — Stage 6 phase A: the outcome-blind point-in-time
reconstruction of SER / SV / CC_hist / the three composites for every
pre-registered decision session (docs/EVENTCAL_PREREGISTRATION.md §5 step 3),
with the §2.6 leakage audit.  The work is backend/eventcal/reconstruction.py;
this is the CLI.

Usage (from the irondesk/ directory), ALWAYS on a `sqlite3 .backup` copy:
    python -m scripts.eventcal_backfill --db <copy.sqlite> [--from YYYY-MM-DD] [--to YYYY-MM-DD]
                                        [--dry-run] [--json out.json] [--source-db <path>]
                                        [--copy-started <iso>] [--copy-finished <iso>]
                                        [--source-mtime-at-copy <iso>] [--quiet]
    python -m scripts.eventcal_backfill --db <copy.sqlite> --audit-only [--run-key <key>]

* Calls calibration_contracts.check_prereg_frozen() and
  check_constants_under_test() first; refuses otherwise.
* Refuses a file named irondesk.db (the live app DB's name): research runs
  write the append-only eventcal_reconstruction_* tables, and only ever into
  a copy.
* Idempotent: a re-run with the same code on the same copy inserts nothing
  (status ALREADY_RECONSTRUCTED).
* Prints ONLY non-outcome facts (rows, runtime, state counts, score and band
  distributions, audit counts).  No target is read or printed.
* Exit 0 = written / already present / dry run; 2 = aborted (nothing written).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

LIVE_DB_NAME = "irondesk.db"


def _source_provenance(a) -> dict:
    src: dict = {}
    if a.source_db:
        p = Path(a.source_db)
        src["source_db"] = str(p)
        try:
            st = p.stat()
            src["source_mtime_utc_at_run"] = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).isoformat(
                timespec="seconds")
            src["source_size_at_run"] = st.st_size
        except OSError as exc:
            src["source_stat_error"] = str(exc)
    if a.copy_started:
        src["copy_started_utc"] = a.copy_started
    if a.copy_finished:
        src["copy_finished_utc"] = a.copy_finished
    if a.source_mtime_at_copy:
        src["source_mtime_utc_at_copy"] = a.source_mtime_at_copy
    src["copy_path"] = str(Path(a.db).resolve())
    src["copy_method"] = "sqlite3 .backup (read-only source)"
    return src


def main(argv=None, out=print) -> int:
    from sqlalchemy import create_engine, text

    from backend.eventcal import calibration_contracts as CCN
    from backend.eventcal import reconstruction as R
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="a sqlite3 .backup COPY of the app DB (never the live file)")
    ap.add_argument("--from", dest="start", default=None, help=f"first session (default {CCN.SAMPLE_START})")
    ap.add_argument("--to", dest="end", default=None, help=f"last session (default {CCN.SAMPLE_END})")
    ap.add_argument("--dry-run", action="store_true", help="compute and audit, write nothing")
    ap.add_argument("--audit-only", action="store_true", help="re-run the SQL leakage audit of a stored run")
    ap.add_argument("--run-key", default=None, help="with --audit-only: the run (default: the latest)")
    ap.add_argument("--json", default=None, help="write the report JSON here")
    ap.add_argument("--source-db", default=None, help="provenance: the DB the copy was taken from (stat only)")
    ap.add_argument("--copy-started", default=None)
    ap.add_argument("--copy-finished", default=None)
    ap.add_argument("--source-mtime-at-copy", default=None, help="provenance: the source's mtime when copied")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    db = Path(a.db)
    if db.name == LIVE_DB_NAME:
        out(f"refusing {db}: the file is named {LIVE_DB_NAME} (the live app DB's name). Run on a "
            "`sqlite3 .backup` copy with another name.")
        return 2
    if not db.exists():
        out(f"no such DB: {db}")
        return 2

    if a.audit_only:
        eng = create_engine(f"sqlite:///{db}")
        try:
            with eng.connect() as c:
                key = a.run_key or c.execute(text(f"SELECT run_key FROM {R.RUN_TABLE} ORDER BY id DESC LIMIT 1")
                                             ).scalar()
                if key is None:
                    out("no reconstruction run stored")
                    return 2
                rep = R.leakage_audit(c, key)
        finally:
            eng.dispose()
        out(json.dumps(rep, indent=2, sort_keys=True))
        if a.json:
            Path(a.json).write_text(json.dumps(rep, indent=2, sort_keys=True))
        return 0 if rep["ok"] else 2

    start = dt.date.fromisoformat(a.start) if a.start else CCN.SAMPLE_START
    end = dt.date.fromisoformat(a.end) if a.end else CCN.SAMPLE_END
    t0 = time.time()
    last = [0.0]

    def progress(i, n, D):
        if a.quiet:
            return
        if time.time() - last[0] > 30 or i == n:
            last[0] = time.time()
            out(f"  {i}/{n} sessions (through {D}, {time.time() - t0:.0f}s)")

    try:
        res = R.run(db, start=start, end=end, write=not a.dry_run, source=_source_provenance(a), progress=progress)
    except R.ReconstructionAbort as exc:
        out(f"ABORTED ({type(exc).__name__}), nothing written: {exc}")
        return 2
    except RuntimeError as exc:                            # prereg / constants refusal
        out(f"REFUSED, nothing written: {exc}")
        return 2
    report = {k: res.get(k) for k in ("status", "run_key", "rows_written", "profile_rows_written", "runtime_s",
                                      "sample", "summary", "audit_totals", "leakage_audit", "config_hash",
                                      "existing")}
    report["db"] = str(db)
    report["prereg_sha256"] = CCN.PREREG_SHA256
    if res.get("code"):
        report["code_sha256"] = res["code"]["code_sha256"]
    if res.get("data"):
        report["data_fingerprint"] = res["data"]["data_fingerprint"]
    report = {k: v for k, v in report.items() if v is not None}
    txt = json.dumps(report, indent=2, sort_keys=True, default=str)
    if a.json:
        Path(a.json).write_text(txt)
    if not a.quiet:
        out(txt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
