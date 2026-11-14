"""
scripts/backfill_vol_history.py — fill vol_feature_history from the bhavcopy
history already in the DB (see backend/history/vol_features.py).

    python -m scripts.backfill_vol_history --db data/irondesk.db
    python -m scripts.backfill_vol_history --db data/irondesk.db --from 2024-01-01 --to 2024-12-31
    python -m scripts.backfill_vol_history --db data/irondesk.db --dry-run
    python -m scripts.backfill_vol_history --db data/irondesk.db --verify

* STRICTLY ADDITIVE: creates only vol_feature_history (if missing) and inserts
  rows into it; no other table is created, altered, updated or deleted.
* IDEMPOTENT: a re-run inserts only (symbol, date) rows that are missing and
  never updates an existing row (INSERT OR IGNORE on the primary key).  The
  table also carries BEFORE UPDATE / BEFORE DELETE triggers that RAISE(ABORT).
* STALENESS: because rows are never updated, a late or corrected input
  (a re-ingested bhavcopy, a revised India VIX close, a daily_ohlc correction)
  never reaches a stored row.
    --verify  opens the DB READ-ONLY, recomputes every stored row from the
              inputs as they are now and compares inputs_sha256; it lists every
              mismatch (date, cause, features and provenance keys that differ)
              and changes nothing.  Exit code 1 when any row is stale.
  A normal run prints a WARNING when it inserts a date earlier than the latest
  stored date: the rows after it were computed without it (stale history).
* REBUILD (after --verify reports mismatches, a WARNING, or a METHOD_VERSION /
  code change you want applied to old rows):
      sqlite3 data/irondesk.db "DROP TABLE vol_feature_history"
      python -m scripts.backfill_vol_history --db data/irondesk.db
  This is safe: vol_feature_history is DERIVED-ONLY (every value is recomputed
  from fo_bhavcopy_row, india_vix_daily and daily_ohlc, which the backfill
  never touches), and nothing else references it.  The append-only triggers
  block UPDATE and DELETE only; DROP TABLE is neither, so it is not blocked,
  and it drops the triggers with the table.  The re-run (or the app's
  create_all_tables) recreates the table and its triggers.
* --dry-run opens the DB READ-ONLY (sqlite mode=ro): computes and reports what
  would be inserted, writes nothing (does not even create the table).
* The range end is capped at the input frontier (latest date present in all of
  fo_bhavcopy_row, india_vix_daily, daily_ohlc) so a late-arriving input never
  freezes a NULL into a row that would then never be updated.
  --no-frontier-cap overrides it.
* The summary is honest: rows inserted, skipped (already present), date range,
  per-feature NULL counts with their reason codes, runtime.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:                        # python scripts/... invocation
    sys.path.insert(0, str(REPO_ROOT))

from backend.history.store import make_engine              # noqa: E402
from backend.history import vol_features as VF              # noqa: E402


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="SQLite DB path")
    ap.add_argument("--from", dest="start", type=_date, default=None, help="first session (YYYY-MM-DD)")
    ap.add_argument("--to", dest="end", type=_date, default=None, help="last session (YYYY-MM-DD)")
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--dry-run", action="store_true", help="compute and report; open the DB read-only")
    ap.add_argument("--no-frontier-cap", action="store_true",
                    help="do not cap the range at the latest date present in every input table")
    ap.add_argument("--verify", action="store_true",
                    help="read-only: recompute stored rows, compare inputs_sha256, report mismatches")
    ap.add_argument("--quiet", action="store_true", help="no progress lines")
    a = ap.parse_args(argv)
    if a.verify and a.dry_run:
        ap.error("--verify and --dry-run are separate modes")

    if not Path(a.db).exists():
        print(f"ERROR: {a.db} does not exist", file=sys.stderr)
        return 2
    eng = make_engine(a.db, read_only=a.dry_run or a.verify)
    t0 = time.monotonic()

    def progress(i, n, d):
        if not a.quiet and (i % 100 == 0 or i == n):
            print(f"  … {i}/{n} sessions processed (at {d}, {time.monotonic() - t0:.0f}s)", flush=True)

    if a.verify:
        return _verify(a, eng, progress, t0)

    rep = VF.backfill(eng, symbol=a.symbol, start=a.start, end=a.end, dry_run=a.dry_run,
                      cap_at_frontier=not a.no_frontier_cap, progress=progress)
    secs = time.monotonic() - t0

    written = rep.would_insert if a.dry_run else rep.inserted
    print()
    print(f"vol_feature_history backfill — {'DRY RUN (nothing written)' if a.dry_run else 'WRITE'}")
    print(f"  db: {Path(a.db).resolve()}")
    print(f"  input frontier: " + ", ".join(f"{k}={v}" for k, v in rep.frontier.items()))
    for n in rep.notes:
        print(f"  note: {n}")
    for w in rep.warnings:
        print(f"  WARNING: {w}")
    print(f"  range: {rep.range_from} .. {rep.range_to}  ({len(rep.considered)} bhavcopy sessions)")
    print(f"  already present (skipped, never updated): {rep.skipped_existing}")
    print(f"  {'would insert' if a.dry_run else 'inserted'}: {len(written)}"
          + (f"  ({written[0]} .. {written[-1]})" if written else ""))
    print(f"  warm-up sessions computed for history only (before --from, not stored): {rep.warmup_computed}")
    print(f"  per-feature NULLs among the {len(written)} {'computed' if a.dry_run else 'inserted'} rows:")
    for k in VF.FEATURES:
        codes = rep.null_reason_codes.get(k, {})
        detail = ", ".join(f"{c} {n}" for c, n in sorted(codes.items(), key=lambda x: -x[1]))
        print(f"    {k:<14} {rep.null_counts.get(k, 0):>5}" + (f"   [{detail}]" if detail else ""))
    print(f"  runtime: {secs:.1f}s")
    return 0


def _verify(a, eng, progress, t0) -> int:
    vr = VF.verify(eng, symbol=a.symbol, start=a.start, end=a.end, progress=progress)
    print()
    print("vol_feature_history verify — READ-ONLY (nothing written)")
    print(f"  db: {Path(a.db).resolve()}")
    for n in vr.notes:
        print(f"  note: {n}")
    print(f"  range: {vr.range_from} .. {vr.range_to}")
    print(f"  rows checked: {vr.checked}   inputs_sha256 match: {vr.matched}   MISMATCH: {len(vr.mismatches)}")
    print(f"  rows stored by different code (code_sha256 differs; info only): {vr.code_sha_changed}")
    for m in vr.mismatches:
        print(f"  MISMATCH {m['date']}: {m['cause']}; features changed: {', '.join(m['features_changed']) or '-'}"
              f"; inputs keys changed: {', '.join(m['inputs_keys_changed']) or '-'}")
    if vr.mismatches:
        print("  -> stale rows: rebuild (drop vol_feature_history and re-run; see the script docstring)")
    print(f"  runtime: {time.monotonic() - t0:.1f}s")
    return 1 if vr.mismatches else 0


if __name__ == "__main__":
    raise SystemExit(main())
