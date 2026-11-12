"""
history/report.py — read-only coverage report over the H1 history tables.

Used by scripts/history_report.py and GET /api/history/coverage.  Only
SELECTs; a database without the H1 tables yields an empty report that says so.

Per calendar year:
  sessions                 distinct trade dates with stored NIFTY option rows
  expiries_listed          distinct NIFTY expiries appearing in that year's rows
  avg_strikes_per_expiry   mean over (trade_date, expiry) of distinct strikes listed
  rows / pct_rows_traded   rows, and the share with volume > 0
  v1_sessions              sessions listing at least one expiry with
                           IRON_CONDOR_V1's 11–17 calendar DTE (expiry − trade_date)
  formats                  sessions stored from each source format
  file_log                 dates per fetch status (ok / holiday_or_missing / error)
  vix_days                 india_vix_daily rows
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import text

from backend.history.store import history_tables_present

TIER_LABEL = "TIER_B_DAILY (NSE bhavcopy, EOD only — not execution-grade)"
VIX_TIER_LABEL = "TIER_D (India VIX daily, 30-day index — not a contract IV)"

# IRON_CONDOR_V1 expiry window (calendar DTE), per docs/IRON_CONDOR_V1_AUDIT.md.
# Parameters, not config: the V1 rule store is built in step S1.
V1_DTE_MIN = 11
V1_DTE_MAX = 17


def coverage_report(bind, symbol: str = "NIFTY", dte_min: int = V1_DTE_MIN,
                    dte_max: int = V1_DTE_MAX) -> dict:
    present = history_tables_present(bind)
    out: dict = {
        "data_tier": TIER_LABEL,
        "vix_tier": VIX_TIER_LABEL,
        "symbol": symbol,
        "v1_dte_window": [dte_min, dte_max],
        "tables_present": present,
        "years": [],
        "totals": {},
        "vix": {"rows": 0, "first": None, "last": None, "sources": {}},
        "notes": [
            "Daily end-of-day bars only: no intraday (10:00 v1 / 15:00 v2) entry, no 15-minute checks, no bid/ask.",
            "Rows with traded=false carry NSE's carried-forward close / theoretical settle; "
            "these are not trade prices.",
        ],
    }
    if not all(present.values()):
        out["notes"].append("History tables not created yet: run python -m scripts.ingest_history.")
        return out

    with bind.connect() as c:
        p = {"sym": symbol, "lo": dte_min, "hi": dte_max}
        years: dict[str, dict] = {}

        def yr(y: str) -> dict:
            return years.setdefault(y, {
                "year": int(y), "sessions": 0, "expiries_listed": 0,
                "avg_strikes_per_expiry": None, "rows": 0, "rows_traded": 0,
                "pct_rows_traded": None, "v1_sessions": 0, "formats": {},
                "file_log": {}, "vix_days": 0,
            })

        for y, sess, exps, rows, traded in c.execute(text("""
                SELECT substr(trade_date,1,4), COUNT(DISTINCT trade_date), COUNT(DISTINCT expiry),
                       COUNT(*), SUM(CASE WHEN traded THEN 1 ELSE 0 END)
                FROM fo_bhavcopy_row WHERE symbol = :sym GROUP BY 1"""), p):
            e = yr(y)
            e.update(sessions=sess, expiries_listed=exps, rows=rows, rows_traded=int(traded or 0))
            e["pct_rows_traded"] = round(100.0 * (traded or 0) / rows, 2) if rows else None

        for y, avg_k in c.execute(text("""
                SELECT substr(trade_date,1,4), AVG(n) FROM (
                    SELECT trade_date, expiry, COUNT(DISTINCT strike) AS n
                    FROM fo_bhavcopy_row WHERE symbol = :sym GROUP BY trade_date, expiry)
                GROUP BY 1"""), p):
            yr(y)["avg_strikes_per_expiry"] = round(float(avg_k), 1)

        for y, n in c.execute(text("""
                SELECT substr(trade_date,1,4), COUNT(DISTINCT trade_date) FROM fo_bhavcopy_row
                WHERE symbol = :sym
                  AND julianday(expiry) - julianday(trade_date) BETWEEN :lo AND :hi
                GROUP BY 1"""), p):
            yr(y)["v1_sessions"] = n

        for y, fmt, n in c.execute(text("""
                SELECT substr(trade_date,1,4), source_format, COUNT(DISTINCT trade_date)
                FROM fo_bhavcopy_row WHERE symbol = :sym GROUP BY 1, 2"""), p):
            yr(y)["formats"][fmt] = n

        # A date's status is its best one: ok beats holiday_or_missing beats error.
        for y, st, n in c.execute(text("""
                SELECT substr(trade_date,1,4), st, COUNT(*) FROM (
                    SELECT trade_date,
                           CASE WHEN SUM(status='ok') > 0 THEN 'ok'
                                WHEN SUM(status='holiday_or_missing') > 0 THEN 'holiday_or_missing'
                                ELSE 'error' END AS st
                    FROM bhavcopy_file_log GROUP BY trade_date)
                GROUP BY 1, 2""")):
            yr(y)["file_log"][st] = n

        for y, n in c.execute(text(
                "SELECT substr(date,1,4), COUNT(*) FROM india_vix_daily GROUP BY 1")):
            yr(y)["vix_days"] = n

        out["years"] = [years[k] for k in sorted(years)]

        rng = c.execute(text("""SELECT MIN(trade_date), MAX(trade_date), COUNT(*),
                                       COUNT(DISTINCT trade_date)
                                FROM fo_bhavcopy_row WHERE symbol = :sym"""), p).one()
        out["totals"] = {
            "first_session": rng[0], "last_session": rng[1], "rows": rng[2], "sessions": rng[3],
            "v1_sessions": sum(e["v1_sessions"] for e in out["years"]),
            "rows_traded": sum(e["rows_traded"] for e in out["years"]),
            "file_log": {},
        }
        for e in out["years"]:
            for k, v in e["file_log"].items():
                out["totals"]["file_log"][k] = out["totals"]["file_log"].get(k, 0) + v

        vr = c.execute(text("SELECT COUNT(*), MIN(date), MAX(date) FROM india_vix_daily")).one()
        out["vix"] = {"rows": vr[0], "first": vr[1], "last": vr[2], "sources": dict(
            c.execute(text("SELECT source, COUNT(*) FROM india_vix_daily GROUP BY source")).all())}
    return out


def format_report(rep: dict) -> str:
    lines = [f"Data tier: {rep['data_tier']}", f"Symbol: {rep['symbol']}  "
             f"V1 DTE window: {rep['v1_dte_window'][0]}-{rep['v1_dte_window'][1]} calendar days"]
    if not all(rep["tables_present"].values()):
        lines.append("History tables not present: " + ", ".join(
            k for k, v in rep["tables_present"].items() if not v))
        return "\n".join(lines)
    hdr = (f"{'year':>4} {'sessions':>8} {'expiries':>8} {'strikes/exp':>11} {'rows':>9} "
           f"{'%traded':>7} {'v1_sess':>7} {'missing':>7} {'errors':>6} {'vix':>4}  formats")
    lines += ["", hdr, "-" * len(hdr)]
    for e in rep["years"]:
        fl = e["file_log"]
        fm = ", ".join(f"{k}:{v}" for k, v in sorted(e["formats"].items())) or "-"
        lines.append(
            f"{e['year']:>4} {e['sessions']:>8} {e['expiries_listed']:>8} "
            f"{_n(e['avg_strikes_per_expiry']):>11} {e['rows']:>9} {_n(e['pct_rows_traded']):>7} "
            f"{e['v1_sessions']:>7} {fl.get('holiday_or_missing', 0):>7} {fl.get('error', 0):>6} "
            f"{e['vix_days']:>4}  {fm}")
    t = rep["totals"]
    lines += ["", f"Sessions {t['sessions']} ({t['first_session']} → {t['last_session']}), "
                  f"rows {t['rows']}, traded {t['rows_traded']}, V1 sessions {t['v1_sessions']}",
              f"File log: {t['file_log']}",
              f"India VIX: {rep['vix']['rows']} days ({rep['vix']['first']} → {rep['vix']['last']}) "
              f"sources {rep['vix']['sources']}"]
    lines += [f"Note: {n}" for n in rep["notes"]]
    return "\n".join(lines)


def _n(x: Optional[float]) -> str:
    return "-" if x is None else f"{x:g}"
