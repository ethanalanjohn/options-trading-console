"""
scripts/s7_build_research_db.py — build the compact S7 research SQLite from the
IronDesk DB (step S7, Design).  Standard library only (sqlite3, csv, hashlib),
so it runs from anywhere and never imports the backend.

Usage:
    python scripts/s7_build_research_db.py --source <irondesk.db> --out <research.db>
                                           --labels-dir <data/research> [--force]
                                           [--dte-min 0] [--dte-max 17] [--symbol NIFTY]

The SOURCE is opened STRICTLY read-only (sqlite3 URI `mode=ro`, plus
`PRAGMA query_only = ON`); it is never copied.  The OUT file is refused when it
exists unless --force.  The output is VACUUMed; its size is printed.

What is extracted (every table carries only the columns S7 needs):

  daily_ohlc            every row (symbol, date, open, high, low, close)
  india_vix_daily       every row (date, open, high, low, close, prev_close, source)
  stress_labels_a6      the A6 label CSV (stress_labels_A6_<through>.csv) as a table
  stress_episodes_a6    the A6 episode CSV as a table
  fo_option_row         fo_bhavcopy_row rows of `symbol` whose calendar DTE
                        (expiry − trade_date) lies in [dte_min, dte_max]
                        (default 0..17): the 11–17 DTE decision chains the V1
                        DTE rule selects from, PLUS the later rows of those same
                        expiries down to expiry, so the four legs' EOD closes can
                        be marked session by session (EV realised P&L, exits).
                        Columns: trade_date, expiry, dte_cal, strike, opt_type,
                        close, volume, oi, traded, lot_size, underlying_price.
  spot_sample           chain_snapshot ok rows with a spot: id, ts_ist,
                        data_ts_ist, expiry, spot, forward, india_vix, r, dte_cal
                        (15-min intraday realism checks; the ADX bar source)
  dailyresearch_position / dailyresearch_mark / dailyresearch_evaluation
                        the DAILYRESEARCH backtest trades (shadow_position,
                        shadow_mark, APPROVED rule_evaluation rows) for the
                        EV predicted-vs-realised check (few rows; underpowered
                        by construction, docs/S7_PREREGISTRATION.md)
  forecast_model_registry_src   a copy of the source registry rows (reference
                        for the RV authorisation dates; never written back)
  s7_meta               provenance: source path, size, mtime, row counts,
                        CSV sha256s, build time, the parameters above
  fo_bhavcopy_row       a VIEW over fo_option_row with the live table's name and
                        columns, so rules/select.BhavcopyAdapter, rules/marks and
                        forecast/stress_labels.load_history run unchanged here

The output is RESEARCH data: nothing here is a rule, a label definition or a
model.  Labels in stress_labels_a6 use future data by construction and must
never be joined into a feature (docs/STRESS_EPISODES.md, "Point in time").
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

CHUNK = 20_000

DDL = {
    "daily_ohlc": "CREATE TABLE daily_ohlc (symbol TEXT NOT NULL, date TEXT NOT NULL, open REAL, high REAL, "
                  "low REAL, close REAL, PRIMARY KEY (symbol, date))",
    "india_vix_daily": "CREATE TABLE india_vix_daily (date TEXT PRIMARY KEY, open REAL, high REAL, low REAL, "
                       "close REAL, prev_close REAL, source TEXT)",
    "stress_labels_a6": "CREATE TABLE stress_labels_a6 (session TEXT PRIMARY KEY, nifty_close REAL, vix_close REAL, "
                        "ret_log REAL, sigma_prev20 REAL, move_z REAL, vix_max_rise_next3 REAL, "
                        "max_move_z_next3 REAL, vix_leg INTEGER, move_leg INTEGER, label INTEGER, window_end TEXT)",
    "stress_episodes_a6": "CREATE TABLE stress_episodes_a6 (episode INTEGER PRIMARY KEY, start TEXT, end TEXT, "
                          "trigger_sessions TEXT, trigger TEXT, max_vix_rise REAL, max_move_z REAL, "
                          "max_abs_log_move REAL)",
    "fo_option_row": "CREATE TABLE fo_option_row (trade_date TEXT NOT NULL, expiry TEXT NOT NULL, "
                     "dte_cal INTEGER NOT NULL, strike REAL NOT NULL, opt_type TEXT NOT NULL, close REAL, "
                     "volume INTEGER, oi INTEGER, traded INTEGER NOT NULL, lot_size INTEGER, underlying_price REAL, "
                     "PRIMARY KEY (trade_date, expiry, strike, opt_type)) WITHOUT ROWID",
    "spot_sample": "CREATE TABLE spot_sample (id INTEGER PRIMARY KEY, ts_ist TEXT NOT NULL, data_ts_ist TEXT, "
                   "expiry TEXT NOT NULL, spot REAL NOT NULL, forward REAL, india_vix REAL, r REAL, dte_cal REAL)",
    "dailyresearch_position": "CREATE TABLE dailyresearch_position (id INTEGER PRIMARY KEY, rule_id TEXT, version INTEGER, "
                              "content_hash TEXT, experiment_id TEXT, entry_evaluation_id INTEGER, expiry TEXT, "
                              "legs_json TEXT, lots INTEGER, lot_size INTEGER, entry_ts_ist TEXT, "
                              "entry_credit_gross_pts REAL, entry_credit_net_inr REAL, entry_costs_inr REAL, "
                              "max_contractual_loss_inr REAL, status TEXT, exit_ts_ist TEXT, exit_reason TEXT, "
                              "exit_debit_pts REAL, exit_costs_inr REAL, net_pnl_inr REAL, gross_pnl_inr REAL, "
                              "data_tier TEXT, result_label TEXT)",
    "dailyresearch_mark": "CREATE TABLE dailyresearch_mark (id INTEGER PRIMARY KEY, position_id INTEGER, ts_ist TEXT, "
                          "data_tier TEXT, liquidation_debit_pts REAL, mark_pnl_inr REAL, stress_prob REAL, "
                          "touch_prob REAL, emergency_consecutive INTEGER, detail_json TEXT)",
    "dailyresearch_evaluation": "CREATE TABLE dailyresearch_evaluation (id INTEGER PRIMARY KEY, rule_id TEXT, "
                                "version INTEGER, content_hash TEXT, experiment_id TEXT, session_date TEXT, "
                                "decision_ts_ist TEXT, data_tier TEXT, status TEXT, selected_expiry TEXT, "
                                "selected_dte INTEGER, short_put_strike REAL, short_call_strike REAL, "
                                "long_put_strike REAL, long_call_strike REAL, lots INTEGER, candidate_legs_json TEXT)",
    "forecast_model_registry_src": "CREATE TABLE forecast_model_registry_src (id INTEGER PRIMARY KEY, model_id TEXT, "
                                   "version INTEGER, config_hash TEXT, kind TEXT, target TEXT, config_json TEXT, "
                                   "trained_until TEXT, metrics_json TEXT, status TEXT, notes TEXT, registered_at TEXT)",
    "s7_meta": "CREATE TABLE s7_meta (key TEXT PRIMARY KEY, value TEXT)",
}

INDEXES = (
    "CREATE INDEX ix_fo_option_expiry ON fo_option_row (expiry, trade_date)",
    "CREATE INDEX ix_spot_sample_ts ON spot_sample (ts_ist)",
    # The live table's name and the columns the codebase's readers use
    # (rules/select.BhavcopyAdapter, rules/marks.daily_mark_on,
    # forecast/stress_labels.load_history), so those readers run unchanged on
    # the research DB.  `symbol` is the build's --symbol (s7_meta).
    "CREATE VIEW fo_bhavcopy_row AS SELECT (SELECT value FROM s7_meta WHERE key = 'symbol') AS symbol, "
    "trade_date, expiry, strike, opt_type, close, volume, oi, traded, lot_size, underlying_price, "
    "'OPTIDX' AS instrument FROM fo_option_row",
)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def open_source_ro(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise FileNotFoundError(path)
    uri = f"file:{path.resolve()}?mode=ro"
    c = sqlite3.connect(uri, uri=True)
    c.execute("PRAGMA query_only = ON")
    return c


def _copy(src: sqlite3.Connection, dst: sqlite3.Connection, select_sql: str, insert_sql: str, params=()) -> int:
    cur = src.execute(select_sql, params)
    n = 0
    while True:
        rows = cur.fetchmany(CHUNK)
        if not rows:
            break
        dst.executemany(insert_sql, rows)
        n += len(rows)
    return n


def _none(s: str):
    return None if s == "" else s


def _f(s: str):
    return None if s == "" else float(s)


def _i(s: str):
    return None if s == "" else int(float(s))


def load_label_csvs(dst: sqlite3.Connection, labels_dir: Path) -> dict:
    labels = sorted(labels_dir.glob("stress_labels_A6_*.csv"))
    episodes = sorted(labels_dir.glob("stress_episodes_A6_*.csv"))
    if not labels or not episodes:
        raise FileNotFoundError(f"no stress_labels_A6_*.csv / stress_episodes_A6_*.csv in {labels_dir}")
    lab, epi = labels[-1], episodes[-1]            # the latest dated files
    meta = {"labels_csv": str(lab), "labels_csv_sha256": sha256_file(lab),
            "episodes_csv": str(epi), "episodes_csv_sha256": sha256_file(epi)}
    with open(lab, newline="") as fh:
        rd = csv.DictReader(fh)
        exp = ["session", "nifty_close", "vix_close", "ret_log", "sigma_prev20", "move_z", "vix_max_rise_next3",
               "max_move_z_next3", "vix_leg", "move_leg", "label", "window_end"]
        if rd.fieldnames != exp:
            raise ValueError(f"unexpected label CSV columns {rd.fieldnames} (expected {exp})")
        rows = [(r["session"], _f(r["nifty_close"]), _f(r["vix_close"]), _f(r["ret_log"]), _f(r["sigma_prev20"]),
                 _f(r["move_z"]), _f(r["vix_max_rise_next3"]), _f(r["max_move_z_next3"]), _i(r["vix_leg"]),
                 _i(r["move_leg"]), _i(r["label"]), _none(r["window_end"])) for r in rd]
    dst.executemany("INSERT INTO stress_labels_a6 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    meta["stress_labels_a6_rows"] = len(rows)
    with open(epi, newline="") as fh:
        rd = csv.DictReader(fh)
        exp = ["episode", "start", "end", "trigger_sessions", "trigger", "max_vix_rise", "max_move_z",
               "max_abs_log_move"]
        if rd.fieldnames != exp:
            raise ValueError(f"unexpected episode CSV columns {rd.fieldnames} (expected {exp})")
        rows = [(int(r["episode"]), r["start"], r["end"], r["trigger_sessions"], r["trigger"], _f(r["max_vix_rise"]),
                 _f(r["max_move_z"]), _f(r["max_abs_log_move"])) for r in rd]
    dst.executemany("INSERT INTO stress_episodes_a6 VALUES (?,?,?,?,?,?,?,?)", rows)
    meta["stress_episodes_a6_rows"] = len(rows)
    return meta


def build(source: Path, out: Path, labels_dir: Path, *, symbol: str = "NIFTY", dte_min: int = 0, dte_max: int = 17,
          force: bool = False, log=print) -> dict:
    if out.exists():
        if not force:
            raise FileExistsError(f"{out} exists (pass --force to rebuild)")
        out.unlink()
        for suffix in ("-wal", "-shm", "-journal"):
            p = Path(str(out) + suffix)
            if p.exists():
                p.unlink()
    out.parent.mkdir(parents=True, exist_ok=True)
    src = open_source_ro(source)
    dst = sqlite3.connect(str(out))
    dst.execute("PRAGMA page_size = 4096")
    dst.execute("PRAGMA journal_mode = OFF")
    dst.execute("PRAGMA synchronous = OFF")
    for ddl in DDL.values():
        dst.execute(ddl)
    counts: dict[str, int] = {}
    st = source.stat()
    meta = {"source_path": str(source.resolve()), "source_size_bytes": st.st_size,
            "source_mtime": dt.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "built_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "symbol": symbol, "dte_min": dte_min, "dte_max": dte_max, "builder": "scripts/s7_build_research_db.py"}

    counts["daily_ohlc"] = _copy(src, dst, "SELECT symbol, date, open, high, low, close FROM daily_ohlc ORDER BY symbol, date",
                                 "INSERT INTO daily_ohlc VALUES (?,?,?,?,?,?)")
    counts["india_vix_daily"] = _copy(src, dst, "SELECT date, open, high, low, close, prev_close, source FROM india_vix_daily "
                                                "ORDER BY date", "INSERT INTO india_vix_daily VALUES (?,?,?,?,?,?,?)")
    meta.update(load_label_csvs(dst, labels_dir))
    counts["stress_labels_a6"] = meta.pop("stress_labels_a6_rows")
    counts["stress_episodes_a6"] = meta.pop("stress_episodes_a6_rows")
    log(f"daily_ohlc {counts['daily_ohlc']}, india_vix_daily {counts['india_vix_daily']}, labels "
        f"{counts['stress_labels_a6']}, episodes {counts['stress_episodes_a6']}")

    counts["fo_option_row"] = _copy(
        src, dst,
        "SELECT trade_date, expiry, CAST(julianday(expiry) - julianday(trade_date) AS INTEGER), strike, opt_type, "
        "close, volume, oi, traded, lot_size, underlying_price FROM fo_bhavcopy_row "
        "WHERE symbol = ? AND julianday(expiry) - julianday(trade_date) BETWEEN ? AND ? "
        "ORDER BY trade_date, expiry, strike, opt_type",
        "INSERT INTO fo_option_row VALUES (?,?,?,?,?,?,?,?,?,?,?)", (symbol, dte_min, dte_max))
    log(f"fo_option_row {counts['fo_option_row']} (DTE {dte_min}..{dte_max} calendar days)")

    counts["spot_sample"] = _copy(
        src, dst,
        "SELECT id, ts_ist, data_ts_ist, expiry, spot, forward, india_vix, r, dte_cal FROM chain_snapshot "
        "WHERE symbol = ? AND status = 'ok' AND spot IS NOT NULL ORDER BY id",
        "INSERT INTO spot_sample VALUES (?,?,?,?,?,?,?,?,?)", (symbol,))

    have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "shadow_position" in have:
        counts["dailyresearch_position"] = _copy(
            src, dst,
            "SELECT id, rule_id, version, content_hash, experiment_id, entry_evaluation_id, expiry, legs_json, lots, "
            "lot_size, entry_ts_ist, entry_credit_gross_pts, entry_credit_net_inr, entry_costs_inr, "
            "max_contractual_loss_inr, status, exit_ts_ist, exit_reason, exit_debit_pts, exit_costs_inr, net_pnl_inr, "
            "gross_pnl_inr, data_tier, result_label FROM shadow_position WHERE rule_id LIKE '%DAILYRESEARCH%' ORDER BY id",
            "INSERT INTO dailyresearch_position VALUES (" + ",".join("?" * 24) + ")")
        counts["dailyresearch_mark"] = _copy(
            src, dst,
            "SELECT m.id, m.position_id, m.ts_ist, m.data_tier, m.liquidation_debit_pts, m.mark_pnl_inr, m.stress_prob, "
            "m.touch_prob, m.emergency_consecutive, m.detail_json FROM shadow_mark m JOIN shadow_position p "
            "ON p.id = m.position_id WHERE p.rule_id LIKE '%DAILYRESEARCH%' ORDER BY m.id",
            "INSERT INTO dailyresearch_mark VALUES (?,?,?,?,?,?,?,?,?,?)")
        counts["dailyresearch_evaluation"] = _copy(
            src, dst,
            "SELECT id, rule_id, version, content_hash, experiment_id, session_date, decision_ts_ist, data_tier, status, "
            "selected_expiry, selected_dte, short_put_strike, short_call_strike, long_put_strike, long_call_strike, "
            "lots, candidate_legs_json FROM rule_evaluation WHERE rule_id LIKE '%DAILYRESEARCH%' AND status = 'APPROVED' "
            "ORDER BY id",
            "INSERT INTO dailyresearch_evaluation VALUES (" + ",".join("?" * 17) + ")")
    if "forecast_model_registry" in have:
        counts["forecast_model_registry_src"] = _copy(
            src, dst,
            "SELECT id, model_id, version, config_hash, kind, target, config_json, trained_until, metrics_json, status, "
            "notes, registered_at FROM forecast_model_registry ORDER BY id",
            "INSERT INTO forecast_model_registry_src VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
    src.close()

    for ddl in INDEXES:
        dst.execute(ddl)
    meta["row_counts"] = counts
    dst.executemany("INSERT INTO s7_meta VALUES (?, ?)",
                    [(k, json.dumps(v, sort_keys=True) if not isinstance(v, str) else v) for k, v in meta.items()])
    dst.commit()
    dst.execute("VACUUM")
    dst.close()
    size = out.stat().st_size
    log(f"wrote {out} ({size / 1e6:.1f} MB)")
    return {"out": str(out), "size_bytes": size, "row_counts": counts, **meta}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", required=True, help="IronDesk SQLite (opened read-only, never copied)")
    ap.add_argument("--out", required=True, help="research SQLite to create")
    ap.add_argument("--labels-dir", required=True, help="directory with stress_labels_A6_*.csv / stress_episodes_A6_*.csv")
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--dte-min", type=int, default=0)
    ap.add_argument("--dte-max", type=int, default=17)
    ap.add_argument("--force", action="store_true", help="replace an existing --out file")
    ap.add_argument("--json", help="write the build summary here")
    a = ap.parse_args(argv)
    res = build(Path(a.source), Path(a.out), Path(a.labels_dir), symbol=a.symbol, dte_min=a.dte_min,
                dte_max=a.dte_max, force=a.force)
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
