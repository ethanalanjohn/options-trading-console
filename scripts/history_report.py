"""
scripts/history_report.py — read-only coverage report of the H1 history tables.

Usage (from the irondesk/ directory):
    python -m scripts.history_report --db data/irondesk.db [--json]

Opens the database read-only (SQLite mode=ro); nothing is written.
"""
from __future__ import annotations

import argparse
import json
import sys

from backend.history.report import coverage_report, format_report
from backend.history.store import make_engine


def main(argv=None, out=print) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        engine = make_engine(a.db, read_only=True)
    except FileNotFoundError as e:
        out(f"error: no database at {e}")
        return 2
    rep = coverage_report(engine, symbol=a.symbol)
    out(json.dumps(rep, indent=2) if a.json else format_report(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
