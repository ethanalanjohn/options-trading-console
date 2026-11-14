"""
scripts/validate_vol_history.py — does the bhavcopy backfill (vol_feature_history)
rank days the way the live feature_snapshot does, on the dates both exist?

    python -m scripts.validate_vol_history --db <copy of irondesk.db> [--json out.json]

READ-ONLY: the DB is opened with sqlite mode=ro; nothing is written.  Run it on
a copy (`sqlite3 live.db ".backup copy.db"`), never needed on the live file.

WHAT IS COMPARED.  The Surprise Vulnerability score consumes each feature as a
trailing PERCENTILE against the backfilled history, so agreement is measured
on that scale, not on raw levels (the two tiers define ATM IV differently; see
backend/history/vol_features.py):

  P(x, D) = fraction of the last HISTORY_WINDOW (252) non-NULL backfill values
            of the feature dated STRICTLY BEFORE D that are < x; undefined
            (pair dropped) when fewer than MIN_HISTORY (120) such values exist.
  For every date D with a backfill row and a collapsed live row, both non-NULL:
            P_live = P(live value on D, D),  P_bf = P(backfill value on D, D),
            dP = P_live - P_bf.

LIVE DAILY COLLAPSE (fixed rule): per IST date, the live row is the LAST
near-tenor feature_snapshot row with ts_ist in [15:00:00, 15:30:00] IST
inclusive — near tenor = chain_snapshot.status 'ok', symbol NIFTY,
dte_cal <= quant.pipeline.TENOR_SPLIT_DAYS (12), the live near series.  Ties at
the same ts_ist (two near expiries scraped together) go to the smallest dte_cal
(the backfill's own nearest-expiry rule), then the highest snapshot id.  Dates
with no live row in the window are not compared (no post-close or earlier
substitute).  Rows whose expiry differs from the backfill's are counted and
reported, never dropped.

FIXED, PRE-SET THRESHOLDS (never tuned to change a verdict), per feature:
  * Spearman rank correlation of P_live vs P_bf  >= 0.80
  * median |dP|                                  <= 0.10
  * |mean dP|                                    <= 0.05
  * n (pairs with both percentiles) >= MIN_N (20), else INSUFFICIENT_N
Verdict PASS iff all hold; FAIL otherwise (an undefined correlation, e.g. a
constant series, is a FAIL).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

FEATURES = ("iv_atm", "iv_rank", "iv_percentile", "rv_20", "vrp", "vrp_z",
            "ts_slope", "rr_25", "bf_25", "rr_25_z")

# ── fixed, pre-set (do not edit to change a verdict) ──────────────────────────
THRESHOLDS = {"pct_rank_corr_min": 0.80, "median_abs_dp_max": 0.10, "abs_mean_dp_max": 0.05}
MIN_N = 20
HISTORY_WINDOW = 252
MIN_HISTORY = 120
COLLAPSE_FROM, COLLAPSE_TO = "15:00:00", "15:30:00"
NEAR_MAX_DTE = 12                     # = quant.pipeline.TENOR_SPLIT_DAYS (asserted in main)


def open_ro(db: str) -> sqlite3.Connection:
    p = Path(db).resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True)


def load_backfill(con, symbol: str = "NIFTY") -> pd.DataFrame:
    return pd.read_sql(f"SELECT date, expiry, {', '.join(FEATURES)} FROM vol_feature_history "
                       f"WHERE symbol = ? ORDER BY date", con, params=(symbol,))


def collapse_live(con, symbol: str = "NIFTY") -> pd.DataFrame:
    """The LIVE DAILY COLLAPSE rule (module docstring): one row per IST date."""
    q = (f"SELECT c.id AS sid, c.ts_ist, substr(c.ts_ist, 1, 10) AS date, c.expiry, c.dte_cal, "
         f"{', '.join('f.' + k for k in FEATURES)} "
         f"FROM feature_snapshot f JOIN chain_snapshot c ON c.id = f.snapshot_id "
         f"WHERE c.symbol = ? AND c.status = 'ok' AND c.dte_cal <= ? "
         f"AND substr(c.ts_ist, 12, 8) BETWEEN ? AND ?")
    lv = pd.read_sql(q, con, params=(symbol, NEAR_MAX_DTE, COLLAPSE_FROM, COLLAPSE_TO))
    if lv.empty:
        return lv
    lv = lv.sort_values(["date", "ts_ist", "dte_cal", "sid"], ascending=[True, False, True, False])
    return lv.groupby("date", as_index=False).head(1).sort_values("date").reset_index(drop=True)


def trailing_pct(x: float, d: str, hist: pd.Series):
    """P(x, D) against the backfill history `hist` (index = date)."""
    h = hist[hist.index < d].dropna().iloc[-HISTORY_WINDOW:]
    if len(h) < MIN_HISTORY or x is None or not np.isfinite(x):
        return None
    return float(np.mean(h.values < x))


def verdict(n: int, rank_corr, median_abs_dp, mean_dp) -> str:
    if n < MIN_N:
        return "INSUFFICIENT_N"
    if rank_corr is None or not np.isfinite(rank_corr):
        return "FAIL"
    ok = (rank_corr >= THRESHOLDS["pct_rank_corr_min"]
          and median_abs_dp <= THRESHOLDS["median_abs_dp_max"]
          and abs(mean_dp) <= THRESHOLDS["abs_mean_dp_max"])
    return "PASS" if ok else "FAIL"


def feature_stats(m: pd.DataFrame, bf: pd.DataFrame, k: str) -> dict:
    hist = bf.set_index("date")[k].astype(float)
    pl, pb = [], []
    for d, la, ba in zip(m["date"], m[f"L_{k}"], m[k]):
        if la is None or ba is None or pd.isna(la) or pd.isna(ba):
            continue
        x1, x2 = trailing_pct(float(la), d, hist), trailing_pct(float(ba), d, hist)
        if x1 is not None and x2 is not None:
            pl.append(x1)
            pb.append(x2)
    n = len(pl)
    out = {"n": n, "pct_rank_corr": None, "median_abs_dp": None, "mean_dp": None}
    if n >= 2:
        pl_s, pb_s = pd.Series(pl), pd.Series(pb)
        rc = pl_s.corr(pb_s, method="spearman") if pl_s.nunique() > 1 and pb_s.nunique() > 1 else None
        dp = pl_s - pb_s
        out.update(pct_rank_corr=(float(rc) if rc is not None and np.isfinite(rc) else None),
                   median_abs_dp=float(dp.abs().median()), mean_dp=float(dp.mean()))
    out["verdict"] = verdict(n, out["pct_rank_corr"],
                             out["median_abs_dp"] if out["median_abs_dp"] is not None else np.inf,
                             out["mean_dp"] if out["mean_dp"] is not None else np.inf)
    return out


def validate(con, symbol: str = "NIFTY") -> dict:
    bf = load_backfill(con, symbol)
    lv = collapse_live(con, symbol)
    lv = lv.rename(columns={k: f"L_{k}" for k in FEATURES}).rename(columns={"expiry": "live_expiry"})
    m = lv.merge(bf, on="date", how="inner")
    res = {"thresholds": THRESHOLDS, "min_n": MIN_N, "history_window": HISTORY_WINDOW,
           "min_history": MIN_HISTORY, "collapse_window_ist": [COLLAPSE_FROM, COLLAPSE_TO],
           "near_max_dte": NEAR_MAX_DTE, "n_backfill_rows": int(len(bf)), "n_live_dates": int(len(lv)),
           "n_matched_dates": int(len(m)),
           "n_expiry_mismatch": int((m["live_expiry"] != m["expiry"]).sum()) if not m.empty else 0,
           "date_range": [m["date"].min(), m["date"].max()] if not m.empty else None,
           "features": {k: feature_stats(m, bf, k) for k in FEATURES}}
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="vol_feature_history vs live feature_snapshot (read-only)")
    ap.add_argument("--db", required=True)
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--json", default=None, help="also write the full result here")
    a = ap.parse_args(argv)
    from backend.quant.pipeline import TENOR_SPLIT_DAYS
    assert TENOR_SPLIT_DAYS == NEAR_MAX_DTE, "live near/far split changed: re-state the collapse rule"
    con = open_ro(a.db)
    try:
        res = validate(con, a.symbol)
    finally:
        con.close()
    print("vol_feature_history vs live feature_snapshot — READ-ONLY")
    print(f"  db: {Path(a.db).resolve()}")
    print(f"  thresholds (fixed): rank corr >= {THRESHOLDS['pct_rank_corr_min']}, median |dP| <= "
          f"{THRESHOLDS['median_abs_dp_max']}, |mean dP| <= {THRESHOLDS['abs_mean_dp_max']}, n >= {MIN_N}")
    print(f"  live collapse: last near (dte_cal <= {NEAR_MAX_DTE}) row in [{COLLAPSE_FROM}, {COLLAPSE_TO}] IST")
    print(f"  matched dates: {res['n_matched_dates']} {res['date_range']}  "
          f"(expiry mismatches: {res['n_expiry_mismatch']})")
    print(f"  {'feature':<14} {'n':>4} {'rank_corr':>10} {'med|dP|':>8} {'mean dP':>8}  verdict")
    fmt = lambda v: f"{v:.3f}" if v is not None else "-"
    for k, s in res["features"].items():
        print(f"  {k:<14} {s['n']:>4} {fmt(s['pct_rank_corr']):>10} {fmt(s['median_abs_dp']):>8} "
              f"{fmt(s['mean_dp']):>8}  {s['verdict']}")
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
