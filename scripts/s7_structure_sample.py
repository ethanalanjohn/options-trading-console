"""
scripts/s7_structure_sample.py — build / refresh the S7 structure sample cache
(pre-registration §2.2; forecast/s7_data.py).

Usage (from the irondesk/ directory):
    python -m scripts.s7_structure_sample --db <sqlite> [--out-db <sqlite>] [--start YYYY-MM-DD] [--end YYYY-MM-DD]
                                          [--json out.json] [--dry-run] [--rule-version N]

For every bhavcopy session in the range the frozen IRON_CONDOR_V1 selector
(rules/select.select_for_session on the BhavcopyAdapter) reconstructs the
condor; the realised touch label and terminal close come from daily_ohlc.
Rows are written (INSERT OR REPLACE, keyed by session_date) to the additive
table `s7_structure_sample` of --out-db (default: --db).  Reading is through a
read-only engine; the write is a plain sqlite3 connection that does not change
the file's journal mode.  --dry-run builds and reports without writing.
Never point --out-db at the live app DB from this script's research use.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time


def main(argv=None, out=print) -> int:
    from backend.forecast import s7_data as SD
    from backend.forecast.s7_contracts import ResearchData
    from backend.history.store import make_engine
    from backend.rules import registry
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out-db", default=None, help="where the cache table is written (default: --db)")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--json", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rule-version", type=int, default=None,
                    help="IRON_CONDOR_V1_BALANCED version (default: S7_RULE_VERSION, the version the S7 models are frozen on)")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    data = ResearchData(make_engine(a.db, read_only=True))
    from backend.forecast.s7_contracts import S7_RULE_VERSION
    if a.rule_version is None:
        a.rule_version = S7_RULE_VERSION
    rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", a.rule_version)
    if rv is None:
        out(f"no IRON_CONDOR_V1_BALANCED version {a.rule_version}")
        return 2
    start = dt.date.fromisoformat(a.start) if a.start else None
    end = dt.date.fromisoformat(a.end) if a.end else None
    t0 = time.time()
    last = [0.0]

    def progress(i, n):
        if a.quiet:
            return
        if time.time() - last[0] > 15 or i == n:
            last[0] = time.time()
            out(f"  {i}/{n} sessions ({time.time() - t0:.0f}s)")

    samples, stats = SD.build_structure_sample(data, rv=rv, start=start, end=end, progress=progress)
    report = {"db": a.db, "rules_ref": SD.rules_ref(rv), "rules_fingerprint": SD.rules_fingerprint(rv.template),
              "decision_time": rv.template.entry.decision_time, "range": [a.start, a.end], "stats": stats.to_dict(),
              "seconds": round(time.time() - t0, 1), "label_note": SD.LABEL_NOTE}
    if not a.dry_run:
        target = a.out_db or a.db
        n = SD.write_cache(target, samples, rv)
        report["written"] = {"db": target, "rows": n, "table": SD.TABLE}
        report["cache"] = SD.cache_meta(ResearchData(make_engine(target, read_only=True)))
    out(json.dumps(report, indent=1, default=str))
    if a.json:
        json.dump(report, open(a.json, "w"), indent=1, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
