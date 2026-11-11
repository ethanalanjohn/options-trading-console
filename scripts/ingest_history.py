"""
scripts/ingest_history.py — resumable NSE F&O bhavcopy (NIFTY OPTIDX) and
India VIX history ingest into the H1 tables only.

Usage (from the irondesk/ directory):
    python -m scripts.ingest_history --db data/irondesk.db --from 2021-01-01 --to 2026-11-10 \
        [--vix] [--vix-only] [--dry-run] [--force] [--spacing 1.0] [--limit-days N] \
        [--archive-dir data/bhavcopy_raw]

Creates fo_bhavcopy_row, bhavcopy_file_log and india_vix_daily if missing;
no other table is created or modified.  Take a backup of a live DB first:
    sqlite3 data/irondesk.db ".backup data/backup_before_history.db"

A rerun skips dates already ingested (see backend/history/fetch.py); --force
refetches them.  --dry-run makes no request and writes nothing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from sqlalchemy.orm import Session

from backend.history import store
from backend.history.fetch import HttpFetcher, ingest_range
from backend.history.report import TIER_LABEL


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def main(argv=None, *, fetcher=None, yf_module=None, today=None, out=print) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--from", dest="start", required=True, type=_date)
    ap.add_argument("--to", dest="end", type=_date, default=None, help="default: today (IST)")
    ap.add_argument("--vix", action="store_true", help="also ingest India VIX (yfinance ^INDIAVIX)")
    ap.add_argument("--vix-only", action="store_true", help="India VIX only, no bhavcopy")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="refetch dates already ingested")
    ap.add_argument("--spacing", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--limit-days", type=int, default=None)
    ap.add_argument("--archive-dir", type=Path, default=None,
                    help="read raw zips from / save raw zips to this directory")
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    today = today or dt.datetime.now(store.IST).date()
    end = a.end or today
    if end < a.start:
        out(f"error: --to {end} is before --from {a.start}")
        return 2
    if a.dry_run:  # never write, not even the WAL pragma
        engine = store.make_engine(a.db, read_only=True) if Path(a.db).exists() else None
    else:
        engine = store.make_engine(a.db)
    rc = 0

    out(f"IronDesk history ingest  db={a.db}  {a.start} → {end}  "
        f"{'DRY RUN' if a.dry_run else ''}{' FORCE' if a.force else ''}".rstrip())
    out(f"Tier: {TIER_LABEL}")

    if not a.vix_only:
        if engine is None:  # dry run against a DB that does not exist yet
            from sqlalchemy import create_engine
            engine = create_engine("sqlite://")
        f = fetcher or (None if a.dry_run else HttpFetcher(spacing_s=a.spacing, retries=a.retries))
        s = ingest_range(engine, a.start, end, fetcher=f, symbol=a.symbol, force=a.force,
                         dry_run=a.dry_run, limit_days=a.limit_days, archive_dir=a.archive_dir,
                         today=today, progress=None if a.quiet else (lambda m: out("  " + m)))
        out("")
        out("Bhavcopy summary")
        out(f"  weekdays in range       {s.weekdays}")
        out(f"  skipped (already done)  {s.skipped_done}")
        if a.dry_run:
            out(f"  would fetch             {len(s.planned)} dates")
            for iso, urls in s.planned[:10]:
                out(f"    {iso}  {' | '.join(urls)}")
            if len(s.planned) > 10:
                out(f"    … {len(s.planned) - 10} more")
            out(f"  known holidays          {s.known_holidays}")
        else:
            out(f"  days ok                 {s.ok}   formats {s.formats_used or {}}")
            out(f"  days holiday/missing    {s.missing}   (known holidays, not requested: {s.known_holidays})")
            out(f"  days error              {s.error}")
            out(f"  rows kept               {s.rows_kept}")
            out(f"  ok date range           {s.first_ok or '-'} → {s.last_ok or '-'}")
            out(f"  HTTP requests           {s.requests}")
            for iso, det in s.errors[:20]:
                out(f"    error {iso}: {det}")
        if s.stopped_by_limit:
            out(f"  stopped at --limit-days {a.limit_days}; rerun to continue")
        if s.error:
            rc = 1

    if a.vix or a.vix_only:
        out("")
        out("India VIX (yfinance ^INDIAVIX)")
        if a.dry_run:
            out(f"  would download {a.start} → {end}; nothing written")
        else:
            from backend.history.vix import SOURCE_YF, fetch_vix_yfinance
            try:
                rows, dropped = fetch_vix_yfinance(a.start, end, yf_module=yf_module)
            except Exception as e:  # source failure is reported, not hidden
                out(f"  error: {type(e).__name__}: {e}")
                return 1
            store.ensure_history_tables(engine)
            with Session(engine) as db, db.begin():
                n = store.upsert_vix(db, rows, SOURCE_YF)
            out(f"  days stored {n}, dropped by cleaner {dropped}"
                + (f", range {rows[0]['date']} → {rows[-1]['date']}" if rows else ""))
    return rc


if __name__ == "__main__":
    sys.exit(main())
