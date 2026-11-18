"""
rules/reports.py — read-only reports over a stored experiment (step S5).

Everything here is computed from rows the runner stored (experiment_run,
experiment_session, rule_evaluation, shadow_ledger, shadow_position); nothing
is written.  Every report carries the experiment's data tier and result label
(DERIVED-EOD for the daily tier, which is never presented as a test of the
intraday decision-time rule: 10:00 for version 1, 15:00 for version 2 —
the time is read from the experiment's stored config, never assumed).

  funnel(bind, eid)        sessions → with data → each gate in evaluator order
                           (survivors = every gate so far passed or disabled)
                           → APPROVED → entered; plus first-failed-gate and
                           per-gate state counts
  frequency(bind, eid)     sessions, evaluations, entries, trades, % sessions
                           with entries, trades per month (avg / median over
                           every month of the range, zero months included),
                           active months, longest gap, holding time,
                           REJECTED_ALREADY_OPEN count
  monthly(bind, eid)       per variant per calendar month
  performance(bind, eid)   see PERFORMANCE DEFINITIONS below
  selection(bind, eid)     the Part-10 style summary; NEVER promotes anything
  trades / evaluations     raw rows (evaluations paginated)
  export_csv / export_xlsx

PERFORMANCE DEFINITIONS (completed trade = shadow_position closed with a
known net P&L; 'unresolved' positions and positions without net P&L are
counted separately and excluded):
  total return          (E_end − E_0) / E_0, E_end = E_0 + Σ net P&L
  net expectancy        mean net P&L per trade (₹)
  profit factor         Σ net of winners / |Σ net of losers| (None: no losers)
  win rate              share of trades with net > 0
  equity curve          REALISED equity on the experiment's session grid:
                        E_s = E_0 + Σ net of trades exited on or before s
                        (open-trade MTM not included); r_s = E_s/E_{s−1} − 1
  Sharpe                mean(r)/stdev(r, ddof=1) × √252 (None if stdev = 0)
  Sortino               mean(r)/√mean(min(r,0)²) × √252
  CAGR                  (E_end/E_0)^(252/N_sessions) − 1
  max drawdown          max_s (peak_s − E_s)/peak_s; duration = longest run of
                        sessions spent below a previous peak
  Calmar                CAGR / max drawdown
  VaR / ES (95 %, hist) on per-trade net P&L: k = ceil(0.05 n) worst trades;
                        VaR = −(k-th worst), ES = −mean(k worst)
  return on allocated risk   Σ net / Σ contractual max loss at entry
  bootstrap CI          circular block bootstrap of the per-trade net P&L
                        sequence (in exit order); block length
                        L = ceil(n^(1/3)); B = 10 000 resamples; seed 12345;
                        95 % percentile interval of the mean
  Deflated Sharpe       Bailey & López de Prado (2014) on per-trade Sharpe:
                        DSR = Φ((SR − SR0)·√(n−1) / √(1 − γ3·SR + (γ4−1)/4·SR²)),
                        SR0 = √V[SR_k]·((1−γ)Φ⁻¹(1−1/N) + γ·Φ⁻¹(1−1/(N·e))),
                        N = variants of the experiment with ≥ 2 trades (trials),
                        γ = Euler–Mascheroni, γ3 skewness, γ4 kurtosis (non-excess).
                        Not computed when N < 2 or n < 3.
  PBO                   CSCV (Bailey, Borwein, López de Prado, Zhu 2017) on the
                        months × variants matrix of net P&L; S = 16 contiguous
                        blocks, all C(16, 8) splits; performance = mean monthly
                        net P&L; ω = OOS rank of the IS-best / (N + 1);
                        λ = ln(ω/(1−ω)); PBO = share of splits with λ ≤ 0.
                        Not computed with < 16 months or < 2 variants with trades.
  min sample            < 30 completed trades → 'insufficient evidence'
  validation (S8)       additive sub-dict from backend/quant/validation.py:
                        purged walk-forward, stationary-bootstrap CIs,
                        trailing-VIX regime buckets, DSR/PBO verdicts; every
                        leaf is {value, ci_lo, ci_hi, n, verdict}
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import itertools
import json
import math
import statistics
from collections import Counter, defaultdict
from typing import Any, Optional

from sqlalchemy import text

from .evaluate import GATE_ORDER

MIN_TRADES = 30
BOOTSTRAP_B = 10_000
BOOTSTRAP_SEED = 12345
PBO_BLOCKS = 16
ANNUALIZE = 252
EULER_GAMMA = 0.5772156649015329
_SURVIVE = ("passed", "disabled")
STAGE_LABEL = {
    "already_open": "no position already open", "dte": "valid DTE", "data_quality": "data quality",
    "strikes": "valid strikes", "leg_quotes": "leg quotes", "liquidity": "liquidity",
    "net_credit": "net credit after costs", "risk_budget": "risk budget", "iv_premium": "IV premium",
    "adx15": "ADX(14) 15-min", "stress_probability": "stress probability", "touch_probability": "touch probability",
    "event_risk": "event risk", "expected_value": "expected value",
}


class ReportError(LookupError):
    pass


def _rows(bind, sql: str, params: Optional[dict] = None) -> list:
    with bind.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), params or {})]


def experiment(bind, eid: str) -> dict:
    rows = _rows(bind, "SELECT * FROM experiment_run WHERE experiment_id = :e", {"e": eid})
    if not rows:
        raise ReportError(f"experiment {eid} not found")
    r = rows[0]
    out = dict(r)
    for k in ("rule_versions_json", "data_sources_json", "forecaster_versions_json", "config_json", "summary_json"):
        out[k.replace("_json", "")] = json.loads(r[k]) if r.get(k) else None
        out.pop(k, None)
    return out


def list_experiments(bind, limit: int = 100) -> list[dict]:
    rows = _rows(bind, "SELECT experiment_id, created_at, finished_at, tier, data_tier, result_label, date_from, "
                       "date_to, status, starting_equity_inr, equity_source, code_git_sha, rule_versions_json, config_json "
                       "FROM experiment_run ORDER BY id DESC LIMIT :n", {"n": int(limit)})
    for r in rows:
        try:
            rvs = json.loads(r.pop("rule_versions_json") or "[]") or []
        except (TypeError, ValueError):
            rvs = []
        try:
            cfg = json.loads(r.pop("config_json") or "{}") or {}
        except (TypeError, ValueError):
            cfg = {}
        r["n_rule_versions"] = len(rvs)
        # which rule version(s) and decision time the run used, so v1 (10:00)
        # and v2 (15:00) runs can be told apart in the runs list
        r["versions"] = sorted({int(v["version"]) for v in rvs
                                if isinstance(v, dict) and isinstance(v.get("version"), int)})
        dtm = cfg.get("decision_time") if isinstance(cfg, dict) else None
        r["decision_time"] = str(dtm)[:5] if dtm else None
    return rows


def _decision_hhmm(exp: dict) -> str:
    """The intraday decision time the experiment's rule versions use ("HH:MM"),
    from its stored config; "decision-time" for a run that did not store it."""
    t = ((exp.get("config") or {}).get("decision_time") or "") if isinstance(exp, dict) else ""
    return str(t)[:5] if t else "decision-time"


def _labels(exp: dict) -> dict:
    lab = {"experiment_id": exp["experiment_id"], "data_tier": exp["data_tier"], "result_label": exp["result_label"],
           "date_from": exp["date_from"], "date_to": exp["date_to"], "status": exp["status"]}
    if exp["result_label"] == "DERIVED-EOD":
        lab["tier_note"] = ("TIER_B_DAILY bhavcopy closes, DERIVED-EOD: decision on the session's close data, "
                            f"execution on the next session's close. Not a test of the intraday {_decision_hhmm(exp)} rule.")
    else:
        lab["tier_note"] = "TIER_B_SNAPSHOT: level-1 top of book sampled ~15–30 min apart."
    return lab


def _variants(exp: dict) -> list[dict]:
    return exp["rule_versions"]


def _vkey(v: dict) -> str:
    return f"{v['rule_id']}@v{v['version']}"


def _sessions(bind, eid: str) -> list[dict]:
    return _rows(bind, "SELECT session_date, data_present, missing_reason FROM experiment_session "
                       "WHERE experiment_id = :e ORDER BY session_date", {"e": eid})


def _evals(bind, eid: str, rule_id: Optional[str] = None, version: Optional[int] = None) -> list[dict]:
    q = ("SELECT id, rule_id, version, content_hash, session_date, status, first_failed_gate, metrics_json "
         "FROM rule_evaluation WHERE experiment_id = :e")
    p: dict = {"e": eid}
    if rule_id:
        q += " AND rule_id = :r AND version = :v"
        p.update(r=rule_id, v=version)
    return _rows(bind, q + " ORDER BY session_date, rule_id", p)


def _positions(bind, eid: str) -> list[dict]:
    return _rows(bind, "SELECT * FROM shadow_position WHERE experiment_id = :e ORDER BY entry_ts_ist, id", {"e": eid})


def _gate_states(metrics_json: str) -> dict[str, str]:
    m = json.loads(metrics_json or "{}")
    return {g: (m.get(g) or {}).get("state", "absent") for g in GATE_ORDER}


# ── funnel ────────────────────────────────────────────────────────────────────

def funnel(bind, eid: str) -> dict:
    exp = experiment(bind, eid)
    sess = _sessions(bind, eid)
    with_data = {s["session_date"] for s in sess if s["data_present"]}
    pos = _positions(bind, eid)
    out = []
    for v in _variants(exp):
        ev = _evals(bind, eid, v["rule_id"], v["version"])
        stages = [{"stage": "sessions", "count": len(sess)},
                  {"stage": "evaluations", "count": len(ev)},
                  {"stage": "with data for the tier", "count": sum(1 for e in ev if e["session_date"] in with_data)}]
        alive = [e for e in ev if e["session_date"] in with_data]
        states = {e["id"]: _gate_states(e["metrics_json"]) for e in ev}
        per_gate = {g: Counter() for g in GATE_ORDER}
        for e in ev:
            for g, s in states[e["id"]].items():
                per_gate[g][s] += 1
        # version 5 (A17): gates the rule version does not HAVE are absent from
        # every row — they pass everything through, with a note
        from . import registry as _reg
        _rv = _reg.get_rule(v["rule_id"], v["version"])
        absent = set(_rv.absent_gates) if _rv is not None else set()
        for i, g in enumerate(GATE_ORDER, 1):
            if g in absent:
                stages.append({"stage": f"{i:02d} {STAGE_LABEL[g]}", "gate": g, "count": len(alive),
                               "note": "not part of this rule version (A17)"})
                continue
            alive = [e for e in alive if states[e["id"]][g] in _SURVIVE]
            disabled = sum(1 for e in ev if states[e["id"]][g] == "disabled")
            stages.append({"stage": f"{i:02d} {STAGE_LABEL[g]}", "gate": g, "count": len(alive),
                           **({"note": f"gate disabled for this variant ({disabled} evaluations)"}
                              if disabled == len(ev) and ev else {})})
        n_appr = sum(1 for e in ev if e["status"] == "APPROVED")
        stages.append({"stage": "APPROVED", "count": n_appr})
        n_entered = sum(1 for p in pos if p["rule_id"] == v["rule_id"] and p["version"] == v["version"])
        stages.append({"stage": "entered (filled)", "count": n_entered})
        out.append({"variant": _vkey(v), "kind": v["kind"], "stages": stages,
                    "status_counts": dict(Counter(e["status"] for e in ev).most_common()),
                    "first_failed_gate_counts": dict(Counter(e["first_failed_gate"] or "none (APPROVED)"
                                                             for e in ev).most_common()),
                    "gate_state_counts": {g: dict(c) for g, c in per_gate.items()}})
    return {**_labels(exp), "stage_order": "evaluator GATE_ORDER (the real decision order; risk_budget is gate 8)",
            "variants": out}


# ── trades / helpers ──────────────────────────────────────────────────────────

def _months(a: dt.date, b: dt.date) -> list[str]:
    out, y, m = [], a.year, a.month
    while (y, m) <= (b.year, b.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _d(ts: Optional[str]) -> Optional[dt.date]:
    return dt.datetime.fromisoformat(ts).date() if ts else None


def trades(bind, eid: str) -> dict:
    exp = experiment(bind, eid)
    out = []
    for p in _positions(bind, eid):
        lg = json.loads(p["legs_json"])
        out.append({"position_id": p["id"], "variant": f"{p['rule_id']}@v{p['version']}", "status": p["status"],
                    "expiry": p["expiry"], "entry_ts_ist": p["entry_ts_ist"], "exit_ts_ist": p["exit_ts_ist"],
                    "exit_reason": p["exit_reason"], "lots": p["lots"], "lot_size": p["lot_size"],
                    "entry_credit_gross_pts": p["entry_credit_gross_pts"], "exit_debit_pts": p["exit_debit_pts"],
                    "gross_pnl_inr": p["gross_pnl_inr"], "entry_costs_inr": p["entry_costs_inr"],
                    "exit_costs_inr": p["exit_costs_inr"], "net_pnl_inr": p["net_pnl_inr"],
                    "max_contractual_loss_inr": p["max_contractual_loss_inr"], "data_tier": p["data_tier"],
                    "result_label": p["result_label"],
                    "strikes": {l["role"]: l["strike"] for l in lg.get("legs", [])},
                    "decision_date": (lg.get("provenance") or {}).get("decision_date")})
    return {**_labels(exp), "trades": out}


def _completed(positions: list[dict]) -> list[dict]:
    c = [p for p in positions if p["status"] == "closed" and p["net_pnl_inr"] is not None]
    return sorted(c, key=lambda p: (p["exit_ts_ist"], p["id"]))


# ── frequency / monthly ───────────────────────────────────────────────────────

def frequency(bind, eid: str) -> dict:
    exp = experiment(bind, eid)
    sess = [s["session_date"] for s in _sessions(bind, eid)]
    months = _months(dt.date.fromisoformat(exp["date_from"]), dt.date.fromisoformat(exp["date_to"]))
    allpos = _positions(bind, eid)
    out = []
    for v in _variants(exp):
        ev = _evals(bind, eid, v["rule_id"], v["version"])
        pos = [p for p in allpos if p["rule_id"] == v["rule_id"] and p["version"] == v["version"]]
        done = _completed(pos)
        per_month = Counter(_d(p["entry_ts_ist"]).strftime("%Y-%m") for p in pos)
        tpm = [per_month.get(m, 0) for m in months]
        entry_days = sorted({_d(p["entry_ts_ist"]).isoformat() for p in pos})
        gap, run = 0, 0
        for s in sess:
            run = 0 if s in entry_days else run + 1
            gap = max(gap, run)
        hold_s, hold_d = [], []
        for p in done:
            a, b = _d(p["entry_ts_ist"]), _d(p["exit_ts_ist"])
            hold_d.append((b - a).days)
            hold_s.append(sum(1 for s in sess if a.isoformat() < s <= b.isoformat()))
        out.append({
            "variant": _vkey(v), "kind": v["kind"], "sessions": len(sess), "evaluations": len(ev),
            "approved": sum(1 for e in ev if e["status"] == "APPROVED"), "entries": len(pos),
            "completed_trades": len(done), "unresolved": sum(1 for p in pos if p["status"] == "unresolved"),
            "open_at_end": sum(1 for p in pos if p["status"] == "open"),
            "pct_sessions_with_entries": (100.0 * len(entry_days) / len(sess)) if sess else None,
            "months_in_range": len(months),
            "avg_trades_per_month": (sum(tpm) / len(tpm)) if tpm else None,
            "median_trades_per_month": statistics.median(tpm) if tpm else None,
            "active_months": sum(1 for x in tpm if x > 0),
            "longest_gap_sessions_without_entry": gap,
            "avg_holding_sessions": (sum(hold_s) / len(hold_s)) if hold_s else None,
            "avg_holding_calendar_days": (sum(hold_d) / len(hold_d)) if hold_d else None,
            "rejections_already_open": sum(1 for e in ev if e["status"] == "REJECTED_ALREADY_OPEN"),
            "evidence": _evidence(len(done)),
        })
    return {**_labels(exp), "definitions": {
        "entries": "shadow positions opened (filled)", "completed_trades": "closed with a known net P&L",
        "trades_per_month": "entries per calendar month over every month of the range (zeros included)",
        "longest_gap": "longest run of consecutive experiment sessions with no entry",
        "holding_sessions": "experiment sessions after the entry day up to and including the exit day"},
        "variants": out}


def monthly(bind, eid: str) -> dict:
    exp = experiment(bind, eid)
    sess = _sessions(bind, eid)
    months = _months(dt.date.fromisoformat(exp["date_from"]), dt.date.fromisoformat(exp["date_to"]))
    allpos = _positions(bind, eid)
    out = []
    for v in _variants(exp):
        ev = _evals(bind, eid, v["rule_id"], v["version"])
        pos = [p for p in allpos if p["rule_id"] == v["rule_id"] and p["version"] == v["version"]]
        rows = []
        for m in months:
            em = [e for e in ev if e["session_date"].startswith(m)]
            exits = [p for p in pos if p["exit_ts_ist"] and p["exit_ts_ist"][:7] == m]
            nets = [p["net_pnl_inr"] for p in exits if p["net_pnl_inr"] is not None]
            rows.append({"month": m, "sessions": sum(1 for s in sess if s["session_date"].startswith(m)),
                         "sessions_missing_data": sum(1 for s in sess if s["session_date"].startswith(m)
                                                      and not s["data_present"]),
                         "evaluations": len(em), "approved": sum(1 for e in em if e["status"] == "APPROVED"),
                         "entries": sum(1 for p in pos if p["entry_ts_ist"][:7] == m),
                         "exits": len(exits), "net_pnl_inr": sum(nets) if nets else 0.0,
                         "exits_with_unknown_net": len(exits) - len(nets),
                         "status_counts": dict(Counter(e["status"] for e in em).most_common())})
        out.append({"variant": _vkey(v), "kind": v["kind"], "months": rows})
    return {**_labels(exp), "variants": out}


# ── performance ───────────────────────────────────────────────────────────────

def _evidence(n: int) -> str:
    return "ok" if n >= MIN_TRADES else f"insufficient evidence (n = {n} < {MIN_TRADES} completed trades)"


def circular_block_bootstrap_mean(x: list[float], *, B: int = BOOTSTRAP_B, seed: int = BOOTSTRAP_SEED,
                                  block: Optional[int] = None) -> Optional[dict]:
    """95 % percentile CI of the mean by circular block bootstrap."""
    import numpy as np
    n = len(x)
    if n < 2:
        return None
    L = block or max(1, math.ceil(n ** (1 / 3)))
    rng = np.random.default_rng(seed)
    a = np.asarray(x, dtype=float)
    nb = math.ceil(n / L)
    starts = rng.integers(0, n, size=(B, nb))
    idx = (starts[:, :, None] + np.arange(L)[None, None, :]) % n
    idx = idx.reshape(B, nb * L)[:, :n]
    means = a[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {"mean": float(a.mean()), "ci95_low": float(lo), "ci95_high": float(hi), "block_length": L, "B": B,
            "seed": seed, "method": "circular block bootstrap, percentile interval"}


def var_es(x: list[float], alpha: float = 0.05) -> tuple[Optional[float], Optional[float]]:
    if not x:
        return None, None
    s = sorted(x)
    k = max(1, math.ceil(alpha * len(s)))
    return -s[k - 1], -sum(s[:k]) / k


def equity_curve(initial: float, sessions: list[str], completed: list[dict]) -> list[float]:
    by_day = defaultdict(float)
    for p in completed:
        by_day[p["exit_ts_ist"][:10]] += p["net_pnl_inr"]
    eq, out, last = initial, [], None
    pend = sorted(by_day.items())
    j = 0
    for s in sessions:
        while j < len(pend) and pend[j][0] <= s:
            eq += pend[j][1]
            j += 1
        out.append(eq)
    while j < len(pend):            # exits after the last session in the grid
        eq += pend[j][1]
        j += 1
    if out:
        out[-1] = eq
    return out


def drawdown(curve: list[float]) -> tuple[float, int]:
    peak, mdd, dur, run = -math.inf, 0.0, 0, 0
    for e in curve:
        if e >= peak:
            peak, run = e, 0
        else:
            run += 1
            mdd = max(mdd, (peak - e) / peak if peak > 0 else 0.0)
            dur = max(dur, run)
    return mdd, dur


def _ratios(initial: float, curve: list[float]) -> dict:
    if len(curve) < 2:
        return {"sharpe": None, "sortino": None, "cagr": None, "calmar": None}
    prev = [initial] + curve[:-1]
    r = [c / p - 1.0 for c, p in zip(curve, prev)]
    mu = sum(r) / len(r)
    sd = statistics.stdev(r) if len(r) > 1 else 0.0
    dd = math.sqrt(sum(min(x, 0.0) ** 2 for x in r) / len(r))
    end = curve[-1]
    cagr = (end / initial) ** (ANNUALIZE / len(curve)) - 1.0 if end > 0 else None
    mdd, _ = drawdown([initial] + curve)
    return {"sharpe": (mu / sd * math.sqrt(ANNUALIZE)) if sd > 0 else None,
            "sortino": (mu / dd * math.sqrt(ANNUALIZE)) if dd > 0 else None,
            "cagr": cagr, "calmar": (cagr / mdd) if (cagr is not None and mdd > 0) else None}


def _moments(x: list[float]) -> tuple[float, float, float, float]:
    n = len(x)
    mu = sum(x) / n
    m2 = sum((v - mu) ** 2 for v in x) / n
    if m2 == 0:
        return mu, 0.0, 0.0, 3.0
    m3 = sum((v - mu) ** 3 for v in x) / n
    m4 = sum((v - mu) ** 4 for v in x) / n
    return mu, math.sqrt(m2), m3 / m2 ** 1.5, m4 / m2 ** 2


def deflated_sharpe(trade_sets: dict[str, list[float]]) -> dict:
    """Per-variant DSR; trials = variants with ≥ 2 trades.  See module doc."""
    from scipy.stats import norm
    srs = {}
    for k, x in trade_sets.items():
        if len(x) >= 2:
            sd = statistics.stdev(x)
            if sd > 0:
                srs[k] = sum(x) / len(x) / sd
    N = len(srs)
    if N < 2:
        return {k: {"computed": False, "reason": f"not computed: {N} variant(s) with ≥ 2 trades and non-zero "
                                                 f"dispersion (needs ≥ 2 trials)"} for k in trade_sets}
    V = statistics.variance(list(srs.values()))
    sr0 = math.sqrt(V) * ((1 - EULER_GAMMA) * norm.ppf(1 - 1 / N) + EULER_GAMMA * norm.ppf(1 - 1 / (N * math.e)))
    out = {}
    for k, x in trade_sets.items():
        if k not in srs or len(x) < 3:
            out[k] = {"computed": False, "reason": "not computed: fewer than 3 trades or zero dispersion"}
            continue
        _, _, g3, g4 = _moments(x)
        sr = srs[k]
        den = 1 - g3 * sr + (g4 - 1) / 4 * sr * sr
        if den <= 0:
            out[k] = {"computed": False, "reason": "not computed: non-positive variance term"}
            continue
        z = (sr - sr0) * math.sqrt(len(x) - 1) / math.sqrt(den)
        out[k] = {"computed": True, "dsr": float(norm.cdf(z)), "sr_per_trade": sr, "sr0": sr0, "trials": N,
                  "skew": g3, "kurtosis": g4}
    return out


def pbo_cscv(matrix: list[list[float]], blocks: int = PBO_BLOCKS) -> dict:
    """matrix: T periods × N variants of net P&L."""
    T = len(matrix)
    N = len(matrix[0]) if matrix else 0
    if N < 2 or T < blocks:
        return {"computed": False, "reason": f"not computed: {T} months × {N} variants with trades "
                                             f"(needs ≥ {blocks} months and ≥ 2 variants)"}
    size = T // blocks
    parts = [list(range(i * size, (i + 1) * size if i < blocks - 1 else T)) for i in range(blocks)]
    lam = []
    for combo in itertools.combinations(range(blocks), blocks // 2):
        is_rows = [r for b in combo for r in parts[b]]
        oos_rows = [r for b in range(blocks) if b not in combo for r in parts[b]]
        perf_is = [sum(matrix[r][j] for r in is_rows) / len(is_rows) for j in range(N)]
        perf_oos = [sum(matrix[r][j] for r in oos_rows) / len(oos_rows) for j in range(N)]
        best = max(range(N), key=lambda j: perf_is[j])
        rank = 1 + sum(1 for j in range(N) if perf_oos[j] < perf_oos[best]) \
            + 0.5 * sum(1 for j in range(N) if j != best and perf_oos[j] == perf_oos[best])
        w = rank / (N + 1)
        lam.append(math.log(w / (1 - w)))
    return {"computed": True, "pbo": sum(1 for l in lam if l <= 0) / len(lam), "splits": len(lam),
            "blocks": blocks, "periods": T, "variants": N, "performance": "mean monthly net P&L"}


def _regime_for(bind, ts: str) -> Optional[str]:
    try:
        r = _rows(bind, "SELECT f.regime FROM feature_snapshot f JOIN chain_snapshot s ON s.id = f.snapshot_id "
                        "WHERE s.status = 'ok' AND substr(s.ts_ist, 1, 10) = :d AND s.ts_ist <= :t AND "
                        "f.regime IS NOT NULL ORDER BY s.ts_ist DESC LIMIT 1", {"d": ts[:10], "t": ts})
    except Exception:
        return None
    return r[0]["regime"] if r else None


def performance(bind, eid: str, *, bootstrap_B: int = BOOTSTRAP_B) -> dict:
    exp = experiment(bind, eid)
    E0 = float(exp["starting_equity_inr"])
    sess = [s["session_date"] for s in _sessions(bind, eid)]
    allpos = _positions(bind, eid)
    months = _months(dt.date.fromisoformat(exp["date_from"]), dt.date.fromisoformat(exp["date_to"]))
    per, trade_sets, monthly_mat = [], {}, {}
    for v in _variants(exp):
        k = _vkey(v)
        pos = [p for p in allpos if p["rule_id"] == v["rule_id"] and p["version"] == v["version"]]
        done = _completed(pos)
        x = [p["net_pnl_inr"] for p in done]
        trade_sets[k] = x
        mm = Counter()
        for p in done:
            mm[p["exit_ts_ist"][:7]] += p["net_pnl_inr"]
        monthly_mat[k] = [mm.get(m, 0.0) for m in months]
        wins = [y for y in x if y > 0]
        losses = [y for y in x if y < 0]
        curve = equity_curve(E0, sess, done)
        mdd, mdd_dur = drawdown([E0] + curve)
        var95, es95 = var_es(x)
        streak = best = 0
        for y in x:
            streak = streak + 1 if y < 0 else 0
            best = max(best, streak)
        risk = sum(p["max_contractual_loss_inr"] for p in done)
        reg = defaultdict(list)
        for p in done:
            reg[_regime_for(bind, p["entry_ts_ist"]) or "regime unavailable"].append(p["net_pnl_inr"])
        end = E0 + sum(x)
        per.append({
            "variant": k, "kind": v["kind"], "completed_trades": len(x),
            "excluded": {"unresolved": sum(1 for p in pos if p["status"] == "unresolved"),
                         "closed_unknown_net": sum(1 for p in pos if p["status"] == "closed" and p["net_pnl_inr"] is None),
                         "open_at_end": sum(1 for p in pos if p["status"] == "open")},
            "evidence": _evidence(len(x)),
            "starting_equity_inr": E0, "ending_equity_inr": end,
            "total_return": (end - E0) / E0,
            "net_expectancy_inr": (sum(x) / len(x)) if x else None,
            "profit_factor": (sum(wins) / -sum(losses)) if losses else None,
            "win_rate": (len(wins) / len(x)) if x else None,
            "avg_win_inr": (sum(wins) / len(wins)) if wins else None,
            "avg_loss_inr": (sum(losses) / len(losses)) if losses else None,
            **_ratios(E0, curve),
            "max_drawdown": mdd, "max_drawdown_duration_sessions": mdd_dur,
            "var95_trade_inr": var95, "es95_trade_inr": es95,
            "worst_trade_inr": min(x) if x else None, "max_consecutive_losses": best,
            "gross_pnl_inr": sum(p["gross_pnl_inr"] or 0.0 for p in done),
            "costs_inr": {"entry": sum(p["entry_costs_inr"] or 0.0 for p in done),
                          "exit": sum(p["exit_costs_inr"] or 0.0 for p in done)},
            "return_on_allocated_risk": (sum(x) / risk) if risk > 0 else None,
            "expectancy_ci95": circular_block_bootstrap_mean(x, B=bootstrap_B),
            "regimes": ({r: {"n": len(v2), "net_inr": sum(v2), "mean_inr": sum(v2) / len(v2),
                             "win_rate": sum(1 for y in v2 if y > 0) / len(v2), "evidence": _evidence(len(v2))}
                         for r, v2 in reg.items()} if reg else "regime unavailable (no completed trades)"),
        })
    dsr = deflated_sharpe(trade_sets)
    active = [k for k, x in trade_sets.items() if x]
    pbo = pbo_cscv([[monthly_mat[k][i] for k in active] for i in range(len(months))] if active else [])
    for p in per:
        p["deflated_sharpe"] = dsr.get(p["variant"])
    return {**_labels(exp), "min_trades": MIN_TRADES, "pbo": pbo, "variants": per,
            "validation": _validation(bind, eid, bootstrap_B),
            "definitions": "see backend/rules/reports.py module docstring (PERFORMANCE DEFINITIONS)"}


def _validation(bind, eid: str, bootstrap_B: int) -> dict:
    """S8 (additive): the quant/validation.py report — purged walk-forward,
    stationary-bootstrap CIs, trailing-VIX regime buckets, DSR/PBO verdicts.
    Every numeric leaf carries {value, ci_lo, ci_hi, n, verdict}.  Never
    allowed to break the existing report: failures are reported as data."""
    try:
        from backend.quant.validation import to_jsonable, validate_experiment
        return to_jsonable(validate_experiment(bind, eid, B=bootstrap_B))
    except Exception as exc:                    # pragma: no cover - defensive
        return {"error": f"validation unavailable: {exc!r}"}


# ── selection (never promotes) ────────────────────────────────────────────────

def selection(bind, eid: str, perf: Optional[dict] = None) -> dict:
    exp = experiment(bind, eid)
    perf = perf or performance(bind, eid)
    vs = perf["variants"]
    eligible = [v for v in vs if v["completed_trades"] >= MIN_TRADES]
    insufficient = [v["variant"] for v in vs if v["completed_trades"] < MIN_TRADES]

    def pick(cands, key, reverse=True):
        c = [v for v in cands if key(v) is not None]
        return max(c, key=key)["variant"] if (c and reverse) else (min(c, key=key)["variant"] if c else None)

    best_ra = pick(eligible, lambda v: v["sharpe"])
    cap = pick([v for v in eligible if (v["net_expectancy_inr"] or 0) > 0], lambda v: v["max_drawdown"], False)
    active = pick(eligible, lambda v: v["completed_trades"])
    reasons = []
    overall = "NO VALIDATED STRATEGY YET"
    if exp["result_label"] == "DERIVED-EOD":
        reasons.append(f"daily tier (DERIVED-EOD): EOD closes cannot validate the intraday "
                       f"{_decision_hhmm(exp)} rule")
    if not eligible:
        reasons.append(f"no variant has ≥ {MIN_TRADES} completed trades")
    passing = [v for v in eligible
               if v["expectancy_ci95"] and v["expectancy_ci95"]["ci95_low"] > 0
               and (v.get("deflated_sharpe") or {}).get("computed") and v["deflated_sharpe"]["dsr"] >= 0.95
               and (not perf["pbo"].get("computed") or perf["pbo"]["pbo"] < 0.5)]
    if eligible and not passing:
        reasons.append("no eligible variant has bootstrap CI lower bound > 0, DSR ≥ 0.95 and PBO < 0.5")
    if passing and exp["result_label"] != "DERIVED-EOD":
        overall = f"CANDIDATE FOR REVIEW: {max(passing, key=lambda v: v['sharpe'] or -math.inf)['variant']}"
    return {**_labels(exp), "promoted": False,
            "note": "advisory only: nothing is promoted, enabled or traded from this output",
            "criteria": {"eligible": f"≥ {MIN_TRADES} completed trades",
                         "overall": "eligible, bootstrap 95 % CI of expectancy above 0, DSR ≥ 0.95, PBO < 0.5 (if "
                                    "computed), and not a DERIVED-EOD result (proposed implementation choice)"},
            "best_risk_adjusted": best_ra or "none eligible", "capital_preservation": cap or "none eligible",
            "most_active": active or "none eligible", "insufficient_evidence": insufficient,
            "overall": overall, "reasons": reasons,
            # S8 (additive): the validation harness's overall evidence verdict, when present
            "validation_evidence": (perf.get("validation") or {}).get("overall_evidence")}


# ── evaluations (paginated) / export ──────────────────────────────────────────

def evaluations(bind, eid: str, *, page: int = 1, page_size: int = 100, rule_id: Optional[str] = None,
                status: Optional[str] = None) -> dict:
    exp = experiment(bind, eid)
    page, page_size = max(1, int(page)), max(1, min(1000, int(page_size)))
    where, p = "experiment_id = :e", {"e": eid}
    if rule_id:
        where += " AND rule_id = :r"; p["r"] = rule_id
    if status:
        where += " AND status = :s"; p["s"] = status
    total = _rows(bind, f"SELECT COUNT(*) AS n FROM rule_evaluation WHERE {where}", p)[0]["n"]
    rows = _rows(bind, f"SELECT id, rule_id, version, session_date, decision_ts_ist, data_tier, status, "
                       f"first_failed_gate, reasons_json, metrics_json, selected_expiry, selected_dte, "
                       f"short_put_strike, short_call_strike, long_put_strike, long_call_strike, lots "
                       f"FROM rule_evaluation "
                       f"WHERE {where} ORDER BY session_date, rule_id LIMIT :lim OFFSET :off",
                 {**p, "lim": page_size, "off": (page - 1) * page_size})
    for r in rows:
        r["reasons"] = json.loads(r.pop("reasons_json") or "[]")
        r["reason"] = _first_reason(r["reasons"], r["first_failed_gate"])
        r.update(_decision_view(r.pop("metrics_json")))
    return {**_labels(exp), "page": page, "page_size": page_size, "total": total,
            "gate_order": list(GATE_ORDER), "signal_definitions": SIGNAL_DEFINITIONS, "evaluations": rows}


# ── decision-log views (S6 UI): stored values only, nothing recomputed ───────

# signal → (gate, metric name stored by evaluate.py on that gate)
SIGNAL_METRICS = {
    "iv_premium_volpts": ("iv_premium", "iv_minus_forecast_rv"),      # the GATING value (ATM v1-v3, short strikes v4)
    # version 4 (A16) only: which IV the gate measured, and the ATM premium it
    # records as an informational (non-gating) metric; None on v1-v3 rows
    "iv_premium_measure": ("iv_premium", "iv_premium_measure"),
    "iv_premium_atm_volpts": ("iv_premium", "atm_iv_minus_forecast_rv"),
    # version 5 (A17) only: the clock the gating value is on, the raw
    # trading-clock premium (v4 definition) and the clock factor; None on v1-v4
    "iv_premium_clock": ("iv_premium", "iv_premium_clock"),
    "iv_premium_raw_volpts": ("iv_premium", "iv_premium_raw_volpts"),
    "iv_clock_factor": ("iv_premium", "iv_clock_factor"),
    # version 5: the ATM premium on the SAME matched clock / D..X RV as the gate
    # (informational); iv_premium_atm_volpts stays the raw trading-clock ATM value
    "iv_premium_atm_matched_volpts": ("iv_premium", "atm_iv_minus_forecast_rv_matched"),
    "adx15": ("adx15", "adx14_15min"),
    "stress_prob": ("stress_probability", "stress_transition_prob_*"),   # suffix = template horizon
    "touch_prob": ("touch_probability", "short_strike_touch_prob"),
    "event_hits": ("event_risk", "high_impact_events_in_window"),
    "event_covered_through_offset": ("event_risk", "event_calendar_covered_through_offset"),
}
SIGNAL_DEFINITIONS = {
    "gates": "state of every gate in evaluator order (passed / failed / unavailable / disabled / not_evaluated), "
             "read from rule_evaluation.metrics_json",
    "signals": "the stored value, threshold and comparator of the signal gate's metric (None when the gate "
               "recorded no value); the gate state says whether it was available. iv_premium_volpts is the value "
               "the iv_premium gate decided on: ATM IV - RV forecast for versions 1-3, mean short-strike IV - RV "
               "forecast for version 4 (A16; iv_premium_measure = short_strikes_mean, with the ATM premium as the "
               "informational iv_premium_atm_volpts), and for version 5 (A17) the mean short-strike IV rescaled "
               "to the RV forecast's per-return clock (× iv_clock_factor = sqrt(T_used·252/N)) - the RV forecast "
               "over decision..expiry (iv_premium_clock = session_matched; iv_premium_raw_volpts is the raw "
               "trading-clock value, informational; iv_premium_atm_matched_volpts is the ATM premium on the matched clock, iv_premium_atm_volpts the raw-clock ATM value). Version 5 has no stress / touch / EV gate: their state "
               "is 'absent'",
    "event_status": "the event_risk gate state and its first stored reason",
    "reason": "'<gate>: <first reason>' of first_failed_gate, read from rule_evaluation.reasons_json",
}


def _first_reason(reasons: list, first_failed_gate: Optional[str]) -> Optional[str]:
    """'<gate>: <first reason>' of the deciding gate, as stored in reasons_json
    (a list of {gate, status, reasons}); None when no gate decided (APPROVED)."""
    if first_failed_gate is None:
        return None
    for item in reasons or []:
        if isinstance(item, dict) and item.get("gate") == first_failed_gate:
            txt = (item.get("reasons") or [None])[0]
            return f"{item.get('gate')}: {txt}" if txt else item.get("gate")
    return None


def _decision_view(metrics_json: Optional[str]) -> dict:
    """Gate states + the stored signal values of one evaluation (no recomputation)."""
    m = json.loads(metrics_json or "{}")
    gates = {g: (m.get(g) or {}).get("state", "absent") for g in GATE_ORDER}
    signals = {}
    for key, (gate, metric) in SIGNAL_METRICS.items():
        g = m.get(gate) or {}
        mets = g.get("metrics") or []
        hit = next((x for x in mets if x.get("name") == metric
                    or (metric.endswith("*") and str(x.get("name", "")).startswith(metric[:-1]))), None)
        signals[key] = {"gate": gate, "state": g.get("state", "absent"),
                        "metric": hit.get("name") if hit else None,
                        "value": hit.get("value") if hit else None,
                        "threshold": hit.get("threshold") if hit else None,
                        "comparator": hit.get("comparator") if hit else None,
                        "reason": (g.get("reasons") or [None])[0]}
    ev = m.get("event_risk") or {}
    return {"gates": gates, "signals": signals,
            "event_status": {"state": ev.get("state", "absent"), "reason": (ev.get("reasons") or [None])[0]}}


def exit_log(bind, eid: Optional[str], *, mode: Optional[str] = None, page: int = 1, page_size: int = 100,
             rule_id: Optional[str] = None, version: Optional[int] = None) -> dict:
    """Every stored shadow_mark (each one is an exit decision on one mark) of the
    experiment's positions — or, with eid None, of the `mode` ledgers (paper) —
    newest last, with the position's final exit.  Read-only."""
    page, page_size = max(1, int(page)), max(1, min(1000, int(page_size)))
    if eid is not None:
        exp = experiment(bind, eid)
        where, p, lab = "sp.experiment_id = :e", {"e": eid}, _labels(exp)
    else:
        where, p = "sp.experiment_id IS NULL AND sp.mode = :m", {"m": mode or "paper"}
        lab = {"experiment_id": None, "mode": mode or "paper",
               "tier_note": (f"paper ledgers (mode paper): decision-time live snapshot rule (each position's "
                             f"own rule version; paper version {_paper_version_desc()}), shadow positions only")}
    if rule_id:
        where += " AND sp.rule_id = :r"; p["r"] = rule_id
    if version is not None:
        where += " AND sp.version = :v"; p["v"] = int(version)
    base = f"FROM shadow_mark sm JOIN shadow_position sp ON sp.id = sm.position_id WHERE {where}"
    try:
        total = _rows(bind, f"SELECT COUNT(*) AS n {base}", p)[0]["n"]
        rows = _rows(bind, "SELECT sm.id AS mark_id, sm.position_id, sm.ts_ist, sm.data_tier, sm.liquidation_debit_pts, "
                           "sm.mark_pnl_inr, sm.stress_prob, sm.touch_prob, sm.emergency_consecutive, sm.detail_json, "
                           "sp.rule_id, sp.version, sp.expiry, sp.entry_ts_ist, sp.entry_credit_gross_pts, "
                           "sp.status AS position_status, sp.exit_ts_ist, sp.exit_reason, sp.net_pnl_inr "
                           f"{base} ORDER BY sm.ts_ist, sm.id LIMIT :lim OFFSET :off",
                     {**p, "lim": page_size, "off": (page - 1) * page_size})
    except Exception as exc:                        # shadow tables absent on an old DB
        return {**lab, "page": page, "page_size": page_size, "total": 0, "marks": [], "error": str(exc)}
    for r in rows:
        d = json.loads(r.pop("detail_json") or "{}")
        r["triggers"] = d.get("triggers")
        r["complete"] = d.get("complete")
        r["missing_legs"] = d.get("missing_legs")
        r["mark_exit_reason"] = d.get("exit_reason")
        r["exit_debit_pts"] = d.get("exit_debit_pts")
        r["notes"] = d.get("notes")
        r["source"] = d.get("source")
        r["result_label"] = d.get("result_label")
    return {**lab, "page": page, "page_size": page_size, "total": total, "marks": rows}


def paper_latest(bind, mode: str = "paper") -> dict:
    """Latest stored paper evaluation of every rule version (the 'Today' card)
    and its open shadow position, if any.  Read-only; empty when the paper job
    has not run."""
    try:
        rows = _rows(bind, "SELECT e.id, e.rule_id, e.version, e.session_date, e.decision_ts_ist, e.data_tier, "
                           "e.status, e.first_failed_gate, e.reasons_json, e.metrics_json, e.selected_expiry, "
                           "e.selected_dte, e.lots FROM rule_evaluation e JOIN (SELECT rule_id, version, "
                           "MAX(session_date) AS d FROM rule_evaluation WHERE mode = :m AND experiment_id IS NULL "
                           "GROUP BY rule_id, version) x ON x.rule_id = e.rule_id AND x.version = e.version AND "
                           "x.d = e.session_date WHERE e.mode = :m AND e.experiment_id IS NULL "
                           "ORDER BY e.rule_id, e.version", {"m": mode})
        opens = _rows(bind, "SELECT id, rule_id, version, expiry, entry_ts_ist, lots, entry_credit_gross_pts "
                            "FROM shadow_position WHERE mode = :m AND experiment_id IS NULL AND status = 'open'",
                      {"m": mode})
    except Exception as exc:                        # tables absent on an old DB
        return {"mode": mode, "latest_session": None, "variants": [], "error": str(exc)}
    op = {(o["rule_id"], o["version"]): o for o in opens}
    pv = _paper_version()
    for r in rows:
        r["paper_active"] = (r["version"] == pv[0]) if pv else None
        r["reasons"] = json.loads(r.pop("reasons_json") or "[]")
        r["reason"] = _first_reason(r["reasons"], r["first_failed_gate"])
        r.update(_decision_view(r.pop("metrics_json")))
        r["open_position"] = op.get((r["rule_id"], r["version"]))
    return {"mode": mode, "latest_session": max((r["session_date"] for r in rows), default=None),
            "paper_rule_version": pv[0] if pv else None,
            "decision_time": pv[1] if pv else None,
            "decision_rule": (f"{pv[1][:5] if pv else 'decision-time'} IST live snapshot (paper job v1paper_eval, "
                              f"rule version {pv[0] if pv else '?'}); earlier versions' rows are kept as stored; "
                              f"shadow positions only, no orders"),
            "variants": rows}


def _paper_version() -> Optional[tuple[int, str]]:
    """(paper rule version, its decision_time) or None if it cannot be read."""
    try:
        from .paper import paper_rules
        rv = paper_rules()[0]
        return rv.version, rv.template.entry.decision_time
    except Exception:                               # pragma: no cover - defensive
        return None


def _paper_version_desc() -> str:
    pv = _paper_version()
    return f"{pv[0]} at {pv[1]} IST" if pv else "unknown"


def _flat_tables(bind, eid: str) -> dict[str, tuple[list[str], list[list]]]:
    perf = performance(bind, eid)
    fr = frequency(bind, eid)
    fu = funnel(bind, eid)
    lab = _labels(experiment(bind, eid))
    pcols = ["variant", "kind", "completed_trades", "evidence", "total_return", "net_expectancy_inr",
             "profit_factor", "win_rate", "avg_win_inr", "avg_loss_inr", "sharpe", "sortino", "calmar", "cagr",
             "max_drawdown", "max_drawdown_duration_sessions", "var95_trade_inr", "es95_trade_inr",
             "worst_trade_inr", "max_consecutive_losses", "return_on_allocated_risk"]
    prow = [[v.get(c) for c in pcols] + [lab["data_tier"], lab["result_label"]] for v in perf["variants"]]
    fcols = [k for k in fr["variants"][0]] if fr["variants"] else []
    frow = [[v.get(c) for c in fcols] for v in fr["variants"]]
    funnel_rows = [[v["variant"], s["stage"], s["count"]] for v in fu["variants"] for s in v["stages"]]
    tr = trades(bind, eid)["trades"]
    tcols = [k for k in tr[0] if k != "strikes"] if tr else ["position_id"]
    trow = [[t.get(c) for c in tcols] for t in tr]
    return {"performance": (pcols + ["data_tier", "result_label"], prow), "frequency": (fcols, frow),
            "funnel": (["variant", "stage", "count"], funnel_rows), "trades": (tcols, trow)}


def export_csv(bind, eid: str, kind: str = "performance") -> str:
    tabs = _flat_tables(bind, eid)
    if kind not in tabs:
        raise ReportError(f"kind must be one of {sorted(tabs)}")
    cols, rows = tabs[kind]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"# experiment {eid}", f"kind {kind}"])
    w.writerow(cols)
    w.writerows(rows)
    return buf.getvalue()


def export_xlsx(bind, eid: str) -> Optional[bytes]:
    try:
        import openpyxl
    except ImportError:
        return None
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, (cols, rows) in _flat_tables(bind, eid).items():
        ws = wb.create_sheet(name)
        ws.append(cols)
        for r in rows:
            ws.append([json.dumps(x) if isinstance(x, (dict, list)) else x for x in r])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = ["experiment", "list_experiments", "funnel", "frequency", "monthly", "performance", "selection",
           "trades", "evaluations", "exit_log", "paper_latest", "export_csv", "export_xlsx", "circular_block_bootstrap_mean", "var_es",
           "equity_curve", "drawdown", "deflated_sharpe", "pbo_cscv", "MIN_TRADES", "ReportError"]
