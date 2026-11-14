"""
eventcal/fragility.py — Surprise Vulnerability (SV, 0–100), Stage 4 PROVISIONAL.

Binding design: docs/EVENT_RISK_SCORING_METHODOLOGY.md §6 (components) and §9
(normalisation windows); display bands per the product spec (0–19 LOW,
20–39 MODERATE, 40–59 ELEVATED, 60–79 HIGH, 80–100 EXTREME, plus UNKNOWN).

WHAT SV MEASURES: how fragile the current vol/market state is IF a shock
lands.  It is NOT a probability that an unforeseen event happens, it is
computed from market state only (independent of the event calendar), and it
is a display classification — never a trading permission (Gate 13 remains the
sole trade arbiter).  Every score carries the PROVISIONAL label until the
Stage 6 calibration (§10).

    SV = 100 × mean(available core-component scores),  each score ∈ [0, 1]

  * more than MAX_UNKNOWN_CORE (2) core components UNKNOWN ⇒ SV is UNKNOWN,
    score None — never 0, never LOW;
  * a missing input yields that component UNKNOWN with reason text, never 0.

POINT IN TIME (§9).  For decision session D (15:00 IST instant) only data
dated STRICTLY BEFORE D is read.  The observation being ranked is the
previous trading session's (P = feed.calendar.previous_trading_day(D)) — the
backtest VIX convention of quant/validation.py ("close of the last session
STRICTLY BEFORE the entry") applied to every input.  Its normalisation window
is the WINDOW_OBS (252) observations dated strictly before P, so no
observation sits in its own window and nothing dated ≥ D is ever read.  A
window with fewer than MIN_OBS (120) observations ⇒ that component UNKNOWN.
If P itself has no row (a feed gap), the component is UNKNOWN — an older
row is never silently substituted.

Percentile convention: compute_features' iv_percentile convention,
pct = mean(window < x) ∈ [0, 1].

Data sources (the real tables/functions; deviations from the doc's wording
are listed in DEVIATIONS below and in each component's `source`):

  vol_feature_history (history/vol_features.py; source bhavcopy_eod, method
      vol_history_v1)  one EOD row per bhavcopy session, read ONLY through
      its readers rows_before(db, D) (rows dated strictly < D, plain date).
      EVERY percentile component (IV percentile, VRP z, term structure, skew,
      and the IV side of the realised-vol gap) is computed from this series
      ALONE — both the 252-obs window and the ranked previous-session
      observation.  Derived quantities are recomputed here from its raw
      columns (iv_atm, vrp, ts_slope, rr_25, t_years); its stored derived
      columns and live feature_snapshot values are never read for them.
      WHY: the pre-set validation (scripts/validate_vol_history.py) passed the
      raw features against live but FAILED the derived ones (iv_rank,
      iv_percentile, vrp_z, bf_25, rr_25_z) because live derived values are
      ranked over only ~56 sessions of live history; mixing the two series
      would rank one definition inside a window of another.  Absent or empty
      table ⇒ those components UNKNOWN (NOT_BACKFILLED_REASON), never a
      fallback to the short live window.
  india_vix_daily.close               level and 5-session log change.
  forecast/rv.py HAR (primary model of the rules toml) via
      rules/gate_inputs.RVContext + forecast/registry.authorise_point_forecast
      — the gate's own forecaster, bars and authorisation row; IV side =
      vol_feature_history.iv_atm.
  feature_snapshot.regime             quant/regime.classify_regime output as
      stored by the pipeline (R6 re-classified with event_flag neutralised) —
      a classification, not a percentile; the one live input SV still reads
      (load_feature_series: the latest in-session near-tenor row per day).
"""
from __future__ import annotations

import bisect
import datetime as dt
import math
from typing import Any, Optional, Sequence

import numpy as np
import pytz
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.history import vol_features as VF

IST = pytz.timezone("Asia/Kolkata")
DECISION_TIME_IST = dt.time(15, 0)        # live locked rule config version 4

WINDOW_OBS = 252                          # §9: trailing prior observations
MIN_OBS = 120                             # §9: else the component is UNKNOWN
MAX_UNKNOWN_CORE = 2                      # §6: > 2 core UNKNOWN ⇒ SV UNKNOWN
VIX_CHANGE_SESSIONS = 5
FEATURE_LOOKBACK_DAYS = 600               # quant/pipeline._load_past_features_df default
SYMBOL = "NIFTY"

# vol_feature_history (the SV percentile series).  One read per decision: the
# last VOL_HISTORY_ROWS rows dated < D (~4 years: the 253 ranked rows plus the
# 600-calendar-day z-score lookback of the oldest, with room for NULL rows).
VOL_HISTORY_ROWS = 1000
VOL_METHOD_VERSION = VF.METHOD_VERSION   # "vol_history_v1"; rows of any other method are not used
VOL_SOURCE = f"{VF.TABLE} ({VF.SOURCE}, method {VOL_METHOD_VERSION})"
NOT_BACKFILLED_REASON = "volatility history not backfilled - run python -m scripts.backfill_vol_history"
Z_MIN_PRIOR = {"vrp": 10, "rr_25": 5}     # compute_features' own minimums for vrp_z / rr_25_z
HISTORY_NOTE = (
    "SV percentiles use vol_feature_history (bhavcopy_eod EOD rows, method vol_history_v1) alone, for both the "
    "252-observation window and the ranked previous-session observation; derived values (IV percentile, VRP z, "
    "risk-reversal z) are recomputed here from its raw columns.  Live intraday feature_snapshot values are NOT "
    "used for SV percentiles: the pre-set validation passed the raw features (iv_atm, rv_20, vrp, ts_slope, "
    "rr_25) against live but failed the derived ones (iv_rank, iv_percentile, vrp_z, bf_25, rr_25_z), because "
    "live derived values are ranked over only ~56 sessions of live history.  The regime component still reads "
    "feature_snapshot.regime (a classification, not a percentile).")

DISCLAIMER = "Measures fragility if a shock occurs; not the probability of an unforeseen event"
SEMANTICS = ("Surprise Vulnerability: how fragile the current volatility/market state is IF a shock lands. "
             "It is NOT a probability that an unexpected event happens, it does not read the event calendar, "
             "and it is a display classification only — Gate 13 remains the sole trade arbiter. "
             "PROVISIONAL until Stage 6 calibration.")

# Product display bands (override the 4-band table of methodology §8).
DISPLAY_BANDS = ((80.0, "EXTREME"), (60.0, "HIGH"), (40.0, "ELEVATED"), (20.0, "MODERATE"), (0.0, "LOW"))

# §6 regime mapping.  The doc anchors only "low-vol … 0.3" and "vol-spike R5:
# 1.0" and elides the rest; the full map is PROVISIONAL (constants are the
# tunable part, §0).  R6 (event override) is calendar-driven and SV is
# calendar-independent, so R6 is re-classified with event_flag = 0.
REGIME_MAP = {
    "R1": (0.3, "Sweet Spot (rich vol, stable, range)"),
    "R2": (0.5, "Cheap Vol (cheap, stable, range)"),
    "R3": (0.8, "Expanding (cheap vol, building)"),
    "R4": (0.7, "Strong Trend (breakout)"),
    "R5": (1.0, "Vol Spike"),
    "R7": (0.5, "Ambiguous"),
    "R8": (0.6, "Recovery (elevated vol contracting)"),
}

# Components computed from vol_feature_history (the backfilled daily series).
HISTORY_COMPONENTS = ("iv_percentile", "vrp_z", "term_structure_slope", "skew_richness", "realised_vol_gap")

CORE = ("iv_percentile", "vrp_z", "vix_level", "vix_change_5d", "term_structure_slope",
        "skew_richness", "realised_vol_gap", "liquidity_stress", "regime")

LABELS = {
    "iv_percentile": "IV percentile",
    "vrp_z": "VRP z-score",
    "vix_level": "India VIX level",
    "vix_change_5d": "India VIX 5-session change",
    "term_structure_slope": "Term-structure slope",
    "skew_richness": "Skew richness",
    "realised_vol_gap": "Realised-vol gap",
    "liquidity_stress": "Liquidity stress",
    "regime": "Regime",
}

DEFERRED = (
    ("market_breadth", "no breadth data exists anywhere in the app (methodology §6 deferred list)"),
    ("multi_expiry_term_curve", "only the near-IV-vs-VIX proxy exists (feature_snapshot.ts_slope); a true "
                                "multi-expiry IV term curve is not built (methodology §6 deferred list)"),
    ("consensus_dispersion", "needs event_outcome_v2 consensus capture, Stage 6+ (methodology §6 deferred list)"),
    ("spot_forward_basis", "not built in Stage 4 (methodology §6: derivable from ChainSnapshot.spot/forward, "
                           "deferred)"),
)

LIQUIDITY_UNKNOWN_REASON = (
    "check_strategy_liquidity (quant/liquidity.py) is a per-candidate pass/fail check over a strategy's legs "
    "against the [liquidity] caps; SV is a market-state measure with no strategy candidate at this level, and "
    "the check returns no spread% to normalise — not evaluable from stored data without inventing a candidate")

# Recorded deviations of the real data/code from the doc's wording.
DEVIATIONS = (
    "source: §6 names feature_snapshot columns; every percentile component reads vol_feature_history "
    "(bhavcopy_eod, method vol_history_v1) instead — see HISTORY_NOTE for why.",
    "term_structure_slope: vol_feature_history.ts_slope = iv_atm − VIX (compute_features), POSITIVE = "
    "backwardation (near IV above the 30-day VIX = inverted curve; quant/regime.py documents the same sign).  "
    "§6 says 'inversion (negative) ⇒ fragile: 1 − pct', which with the stored sign would score normal contango "
    "as fragile.  The §6 SEMANTIC (inversion ⇒ fragile) is implemented: score = pct(ts_slope).",
    "iv_percentile: recomputed as the rank of the previous session's vol_feature_history.iv_atm within its 252 "
    "prior non-NULL iv_atm values (compute_features' convention); the stored iv_percentile column is not read.",
    "vrp_z / skew_richness: vrp_z and rr_25_z are recomputed for every row from vol_feature_history.vrp / rr_25 "
    "with compute_features' formula ((x − mean) / std over the prior rows within 600 calendar days that have an "
    "iv_atm; minimum 10 / 5 obs; std ≤ 1e-10 ⇒ 0); a row whose 600-day lookback is not fully inside the read "
    "gets no z.  The stored z columns are not read.",
    "realised_vol_gap: gap = HAR forecast vol (bars ≤ the IV observation's session) − vol_feature_history.iv_atm, "
    "horizon h = round(t_years × 252) of that row's expiry; ranked over its own 252 prior gaps; the component "
    "exists only when authorise_point_forecast passes at D.",
    "liquidity_stress: " + LIQUIDITY_UNKNOWN_REASON + " — always UNKNOWN in Stage 4.",
    "regime: the §6 mapping is elided in the doc ('…'); the full R1–R8 map in REGIME_MAP is PROVISIONAL.",
    "vix_change_5d: Δ5 = ln(C_t / C_{t−5}) (relative, scale-free across VIX regimes); PROVISIONAL.",
)


# ── small pure helpers ───────────────────────────────────────────────────────

def display_band(score: Optional[float]) -> str:
    """Product display band of a 0–100 score; None ⇒ UNKNOWN (never LOW)."""
    if score is None or not math.isfinite(score):
        return "UNKNOWN"
    for lo, name in DISPLAY_BANDS:
        if score >= lo:
            return name
    return "LOW"


def percentile_of(x: float, window: Sequence[float]) -> float:
    """compute_features' iv_percentile convention: fraction of the window
    strictly below x, in [0, 1].  The window must not contain x's own
    observation (callers build it strictly before)."""
    w = np.asarray(window, dtype=float)
    if w.size == 0:
        raise ValueError("empty window")
    return float(np.mean(w < x))


def trailing_window(values: Sequence[Optional[float]], idx: int, n: int = WINDOW_OBS) -> list[float]:
    """The last `n` non-missing values strictly before position `idx`."""
    out = [v for v in values[:idx] if v is not None and math.isfinite(v)]
    return out[-n:]


def _ordinal(k: int) -> str:
    suf = "th" if 10 <= k % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(k % 10, "th")
    return f"{k}{suf}"


def _pct_words(p: float) -> str:
    return f"{_ordinal(int(round(100 * p)))} percentile"


def _finite(v) -> bool:
    return v is not None and isinstance(v, (int, float)) and math.isfinite(v)


# ── data access (strictly before D) ──────────────────────────────────────────

_FEATURE_COLS = ("iv_atm", "iv_rank", "iv_percentile", "rv_20", "vrp", "vrp_z", "ts_slope", "rr_25", "bf_25",
                 "rr_25_z", "ema_align", "adx_14", "eff_ratio", "range_score", "ret_z_20", "trend", "em",
                 "em_straddle", "em_model", "oi_call_wall", "oi_put_wall", "pcr_oi", "pin_score", "event_flag",
                 "regime", "regime_confidence")


def load_feature_series(db: Session, before: dt.date, *, symbol: str = SYMBOL,
                        lookback_days: int = FEATURE_LOOKBACK_DAYS) -> list[dict]:
    """One feature row per session dated < `before`, oldest first: the latest
    in-session near-tenor row of that day (pipeline._load_past_features_df's
    collapse rule), expiry-day rows excluded, ties → nearest expiry."""
    from backend.quant.pipeline import TENOR_SPLIT_DAYS, _LAST_INTRADAY_HHMM
    cutoff = (before - dt.timedelta(days=lookback_days)).isoformat()
    cols = ", ".join(f"f.{c}" for c in _FEATURE_COLS)
    sql = text(f"SELECT cs.ts_ist, cs.expiry, cs.dte_cal, cs.dte_eff, {cols} "
               "FROM feature_snapshot f JOIN chain_snapshot cs ON cs.id = f.snapshot_id "
               "WHERE cs.symbol = :sym AND cs.status = 'ok' AND cs.ts_ist >= :cut AND cs.ts_ist < :before "
               "AND cs.dte_cal >= 1 AND cs.dte_cal <= :split AND f.iv_atm IS NOT NULL "
               "ORDER BY cs.ts_ist ASC, cs.dte_cal DESC")
    by_day: dict[str, tuple[bool, dict]] = {}
    with db.get_bind().connect() as c:
        for r in c.execute(sql, {"sym": symbol, "cut": cutoff, "before": before.isoformat(),
                                 "split": TENOR_SPLIT_DAYS}).mappings():
            ts = r["ts_ist"]
            d, hhmm = ts[:10], ts[11:16]
            in_session = hhmm <= _LAST_INTRADAY_HHMM
            prev = by_day.get(d)
            if prev is None or in_session or not prev[0]:
                row = dict(r)
                row["date"] = d
                by_day[d] = (in_session, row)
    return [by_day[d][1] for d in sorted(by_day)]


def load_vix_series(db: Session, before: dt.date) -> tuple[list[str], list[float]]:
    with db.get_bind().connect() as c:
        rows = c.execute(text("SELECT date, close FROM india_vix_daily WHERE close IS NOT NULL AND close > 0 "
                              "AND date < :b ORDER BY date"), {"b": before.isoformat()}).fetchall()
    return [r[0] for r in rows], [float(r[1]) for r in rows]


def _plain_date(d: dt.date) -> dt.date:
    """The readers refuse a datetime (TypeError); never hand them one."""
    return dt.date(d.year, d.month, d.day)


def load_vol_history(db: Session, before: dt.date, *, symbol: str = SYMBOL,
                     limit: int = VOL_HISTORY_ROWS) -> list[dict]:
    """The last `limit` vol_feature_history rows dated STRICTLY BEFORE
    `before`, oldest first, via vol_features.rows_before (a plain date only:
    row D is known only after D's 15:30 close).  [] when the table is absent."""
    return VF.rows_before(db, _plain_date(before), limit=limit, symbol=symbol)


def vol_history_present(db: Session, *, symbol: str = SYMBOL) -> bool:
    """True when vol_feature_history exists and holds any row for `symbol`."""
    return bool(VF.rows_before(db, dt.date.max, limit=1, symbol=symbol))


def _z_values(hist: list[dict], field: str, complete_from: str) -> list[Optional[float]]:
    """compute_features' vrp_z / rr_25_z for every row, from the raw `field`
    of the PRIOR rows only: rows within PAST_LOOKBACK_DAYS calendar days that
    have an iv_atm (pipeline._load_past_features_df's rules, as the backfill
    feeds compute_features), z = (x − mean) / std (ddof 0), std ≤ 1e-10 ⇒ 0,
    fewer than Z_MIN_PRIOR obs ⇒ None.  A row whose lookback starts before
    `complete_from` (the read did not reach that far) ⇒ None, never a z over
    a truncated window."""
    dates = [r["date"] for r in hist]
    # the eligibility filter evaluated once per row (NaN = not eligible), then
    # sliced per row: the same values in the same order as filtering each
    # window in Python, so mean/std are bit-identical (and /risk/range no
    # longer spends ~0.15 s per day re-filtering ~1000 x ~400 values)
    elig = np.asarray([h[field] if _finite(h.get("iv_atm")) and _finite(h.get(field)) else np.nan
                       for h in hist], dtype=float)
    out: list[Optional[float]] = []
    for i, r in enumerate(hist):
        x = r.get(field)
        lo = (dt.date.fromisoformat(r["date"]) - dt.timedelta(days=VF.PAST_LOOKBACK_DAYS)).isoformat()
        if not _finite(x) or lo < complete_from:
            out.append(None)
            continue
        k = bisect.bisect_left(dates, lo)
        past = elig[k:i]
        past = past[~np.isnan(past)]
        if past.size < Z_MIN_PRIOR[field]:
            out.append(None)
            continue
        mu, sd = float(past.mean()), float(past.std())
        out.append(float((x - mu) / sd) if sd > 1e-10 else 0.0)
    return out


def vol_series_from_history(rows: list[dict], *, complete: bool) -> list[dict]:
    """The SV percentile series from vol_feature_history rows (oldest first,
    all dated < D): method vol_history_v1 rows only, raw columns as read plus
    vrp_z / rr_25_z recomputed by _z_values and dte_eff = t_years.  `complete`
    = the read reached the first stored row (fewer rows than its limit)."""
    rows = [r for r in rows if r.get("method_version") == VOL_METHOD_VERSION and r.get("source") == VF.SOURCE]
    if not rows:
        return []
    complete_from = "" if complete else rows[0]["date"]
    hist = [{"date": r["date"], "iv_atm": r["iv_atm"], "vrp": r["vrp"], "ts_slope": r["ts_slope"],
             "rr_25": r["rr_25"], "dte_eff": r["t_years"], "expiry": r["expiry"]} for r in rows]
    for field, name in (("vrp", "vrp_z"), ("rr_25", "rr_25_z")):
        for h, z in zip(hist, _z_values(hist, field, complete_from)):
            h[name] = z
    return hist


# ── component builders ───────────────────────────────────────────────────────

def _component(name: str, *, direction: str, source: str) -> dict:
    return {"name": name, "label": LABELS[name], "value": None, "percentile": None, "score": None,
            "direction": direction, "contribution": None, "state": "UNKNOWN", "source": source,
            "reason": None, "window_n": None, "observation_date": None, "driver_text": None}


def _unknown(c: dict, reason: str) -> dict:
    c.update(state="UNKNOWN", reason=reason, value=c.get("value"), percentile=None, score=None, contribution=None)
    return c


def _ok(c: dict, *, value, percentile: Optional[float], score: float, window_n: Optional[int],
        obs_date: str, reason: str, driver_text: str) -> dict:
    c.update(state="OK", value=value, percentile=percentile, score=float(min(1.0, max(0.0, score))),
             window_n=window_n, observation_date=obs_date, reason=reason, driver_text=driver_text)
    return c


def _no_history_row(prev: str) -> str:
    return (f"no {VF.TABLE} row for the previous session {prev} (its bhavcopy_eod row is missing or not "
            f"backfilled yet; an older row is never substituted)")


def _ranked_feature(name: str, series: list[dict], prev: str, field: str, *, direction: str, source: str,
                    transform=lambda v: v, value_fmt=None, phrase: str, suffix: str = "",
                    what: Optional[str] = None) -> dict:
    """Percentile of `field` (after `transform`) at session `prev` among its
    WINDOW_OBS prior sessions of the vol_feature_history series; score per
    `direction` ("pct" | "1-pct")."""
    what = what or f"{VF.TABLE}.{field}"
    c = _component(name, direction=direction, source=source)
    if not series or series[-1]["date"] != prev:
        return _unknown(c, _no_history_row(prev))
    cur = series[-1]
    if not _finite(cur[field]):
        return _unknown(c, f"{what} is NULL in the previous session's ({prev}) row")
    x = transform(float(cur[field]))
    vals = [transform(float(r[field])) if _finite(r[field]) else None for r in series]
    w = trailing_window(vals, len(series) - 1)
    c["value"] = round(float(cur[field]), 6)
    if len(w) < MIN_OBS:
        return _unknown(c, f"only {len(w)} prior sessions of {what} before {prev} "
                           f"(need {MIN_OBS}, methodology §9)")
    p = percentile_of(x, w)
    score = p if direction == "pct" else 1.0 - p
    vtxt = value_fmt(float(cur[field])) if value_fmt else ""
    return _ok(c, value=c["value"], percentile=p, score=score, window_n=len(w), obs_date=prev,
               reason=f"{field}={cur[field]:.4g} on {prev} ranked over {len(w)} prior sessions of {VOL_SOURCE}",
               driver_text=f"{phrase}{vtxt} in its {_pct_words(p)} of the prior {len(w)} sessions{suffix}")


def _vix_components(vd: list[str], vc: list[float], prev: str) -> tuple[dict, dict]:
    lvl = _component("vix_level", direction="pct", source="india_vix_daily.close (close strictly before D)")
    chg = _component("vix_change_5d", direction="pct",
                     source=f"india_vix_daily.close, ln(C_t / C_t−{VIX_CHANGE_SESSIONS})")
    if not vd or vd[-1] != prev:
        why = f"no india_vix_daily close for the previous session {prev} (inputs missing at the decision instant)"
        return _unknown(lvl, why), _unknown(chg, why)
    i = len(vd) - 1
    x = vc[i]
    w = vc[max(0, i - WINDOW_OBS):i]
    lvl["value"] = x
    if len(w) < MIN_OBS:
        _unknown(lvl, f"only {len(w)} prior India VIX closes before {prev} (need {MIN_OBS}, methodology §9)")
    else:
        p = percentile_of(x, w)
        _ok(lvl, value=x, percentile=p, score=p, window_n=len(w), obs_date=prev,
            reason=f"India VIX close {x:.2f} on {prev} ranked over {len(w)} prior closes",
            driver_text=f"India VIX ({x:.2f}) in its {_pct_words(p)} of the prior {len(w)} sessions")
    k = VIX_CHANGE_SESSIONS
    d5 = [math.log(vc[j] / vc[j - k]) if j >= k else None for j in range(len(vc))]
    if d5[i] is None:
        return lvl, _unknown(chg, f"fewer than {k + 1} India VIX closes through {prev}")
    w5 = trailing_window(d5, i)
    chg["value"] = round(d5[i], 6)
    if len(w5) < MIN_OBS:
        return lvl, _unknown(chg, f"only {len(w5)} prior 5-session VIX changes before {prev} "
                                  f"(need {MIN_OBS}, methodology §9)")
    p = percentile_of(d5[i], w5)
    _ok(chg, value=chg["value"], percentile=p, score=p, window_n=len(w5), obs_date=prev,
        reason=f"5-session VIX log change {d5[i]:+.4f} on {prev} ranked over {len(w5)} prior changes",
        driver_text=f"India VIX 5-session change ({math.expm1(d5[i]):+.1%}) in its {_pct_words(p)} of the "
                    f"prior {len(w5)} sessions")
    return lvl, chg


def _rv_gap(series: list[dict], prev: str, decision_date: dt.date, rv_ctx) -> dict:
    c = _component("realised_vol_gap", direction="pct", source="")
    try:
        if rv_ctx is None:
            raise RuntimeError("no RV context")
        prim, bars, auth_row, min_oos = rv_ctx.prim, rv_ctx.bars, rv_ctx.auth_row, rv_ctx.min_oos
    except Exception as exc:                                   # pragma: no cover - defensive
        return _unknown(c, f"RV forecaster unavailable: {exc}")
    from backend.forecast import registry as FR
    from backend.forecast.rv import HARForecaster, clean_bars, daily_series
    c["source"] = (f"forecast/rv.py {prim.model_id}@v{prim.version}#{prim.hash[:12]} (rules-toml primary) − "
                   f"{VOL_SOURCE} iv_atm; authorise_point_forecast at D")
    auth = FR.authorise_point_forecast(auth_row, decision_date, min_oos)
    if not auth.authorised:
        return _unknown(c, f"RV forecast not authorised at {decision_date}: {auth.reason}")
    if not series or series[-1]["date"] != prev:
        return _unknown(c, _no_history_row(prev))
    n_prior = sum(1 for r in series[:-1] if _finite(r["iv_atm"]))
    if n_prior < MIN_OBS:
        return _unknown(c, f"only {n_prior} prior sessions of {VF.TABLE}.iv_atm before {prev} to normalise the gap "
                           f"(need {MIN_OBS}, methodology §9)")
    # One series build, then the model's own forecast on each prefix (bars ≤ s),
    # exactly as forecast/rv.evaluate_oos slices it.
    dates, v, r2 = daily_series(clean_bars(bars), prim.measure)
    sub = series[-(WINDOW_OBS + 1):]

    def gap(row) -> Optional[float]:
        if not (_finite(row["iv_atm"]) and _finite(row["dte_eff"])):
            return None
        s = dt.date.fromisoformat(row["date"])
        h = max(1, int(round(float(row["dte_eff"]) * 252)))
        cut = bisect.bisect_right(dates, s)                    # bars dated ≤ s (all < D)
        dd = s + dt.timedelta(days=1)
        fc = (prim.forecast_from_series(dates[:cut], v[:cut], r2[:cut], dd, h) if isinstance(prim, HARForecaster)
              else prim.forecast_from_series(dates[:cut], v[:cut], dd, h))
        return (fc.vol_ann - float(row["iv_atm"])) if fc.available else None

    gaps = [gap(r) for r in sub]
    g = gaps[-1]
    if g is None:
        return _unknown(c, f"RV forecast or {VF.TABLE} iv_atm/t_years unavailable for the previous session {prev}")
    w = trailing_window(gaps, len(gaps) - 1)
    c["value"] = round(g, 6)
    if len(w) < MIN_OBS:
        return _unknown(c, f"only {len(w)} prior forecast-vs-IV gaps before {prev} (need {MIN_OBS})")
    p = percentile_of(g, w)
    return _ok(c, value=c["value"], percentile=p, score=p, window_n=len(w), obs_date=prev,
               reason=f"forecast RV − ATM IV = {100 * g:+.2f} vol pts on {prev}; {auth.reason}",
               driver_text=f"Forecast RV − ATM IV ({100 * g:+.1f} vol pts) in its {_pct_words(p)} of the prior "
                           f"{len(w)} sessions")


def _regime(series: list[dict], prev: str) -> dict:
    c = _component("regime", direction="direct",
                   source="feature_snapshot.regime (quant/regime.classify_regime), PROVISIONAL map")
    if not series or series[-1]["date"] != prev:
        return _unknown(c, f"no feature_snapshot row for the previous session {prev}")
    cur = series[-1]
    label, conf = cur["regime"], cur["regime_confidence"]
    note = ""
    if label == "R6":
        # R6 is the calendar (event_flag) override; SV is calendar-independent.
        import pandas as pd
        from backend.quant.pipeline import iv_change_1d_pct
        from backend.quant.regime import classify_regime
        feats = {k: cur[k] for k in _FEATURE_COLS if k not in ("regime", "regime_confidence")}
        feats["event_flag"] = 0.0
        past = pd.DataFrame([{"date": r["date"], "iv_atm": r["iv_atm"]} for r in series[:-1]])
        chg = iv_change_1d_pct(cur["iv_atm"], past, prev)
        label, conf, _ = classify_regime(feats, None, iv_chg_1d=chg)
        note = " (stored R6 event override re-classified with event_flag = 0: SV is calendar-independent)"
    if label is None:
        return _unknown(c, f"no regime stored for {prev}")
    if label == "R7" and not (conf or 0.0) > 0.0:
        return _unknown(c, f"regime R7 with confidence 0 on {prev}: pricing state unknown (no VRP)")
    if label not in REGIME_MAP:
        return _unknown(c, f"regime {label!r} on {prev} has no SV mapping")
    val, desc = REGIME_MAP[label]
    c["value"] = label
    return _ok(c, value=label, percentile=None, score=val, window_n=None, obs_date=prev,
               reason=f"{label} {desc}, confidence {float(conf or 0):.2f}{note}",
               driver_text=f"Regime {label} {desc} maps to {val:.2f} fragility (PROVISIONAL map)")


# ── public API ───────────────────────────────────────────────────────────────

def _default_rv_ctx(db: Session):
    from backend.rules.gate_inputs import RVContext
    return RVContext(db.get_bind(), db)


def surprise_vulnerability(db: Session, decision_date: dt.date, *, rv_context: Any = None,
                           symbol: str = SYMBOL, feature_series: Optional[list] = None,
                           vix_series: Optional[tuple] = None, vol_history: Optional[list] = None) -> dict:
    """Surprise Vulnerability for decision session `decision_date` (15:00 IST).

    Returns {score, band, state ("OK" | "UNKNOWN"), provisional, label,
    components, unknown_components, not_computed, drivers, disclaimer,
    semantics, reason, as_of, data_through, method}.  See the module doc.

    `feature_series` / `vix_series` / `vol_history` let a caller that
    evaluates many dates (one /risk/range request) pass exactly what
    load_feature_series(db, D) / load_vix_series(db, D) /
    load_vol_history(db, D) would return, cut from one longer read.

    `decision_date` must be a plain date (a datetime raises TypeError, as the
    vol_feature_history readers do: rows dated D are known only after D's
    close, so the decision session itself is passed, never an instant)."""
    from backend.feed.calendar import previous_trading_day
    if isinstance(decision_date, dt.datetime) or not isinstance(decision_date, dt.date):
        raise TypeError(f"decision_date must be a datetime.date (the decision session), not "
                        f"{type(decision_date).__name__} {decision_date!r}")
    D = decision_date
    prev = previous_trading_day(D).isoformat()
    raw = vol_history if vol_history is not None else load_vol_history(db, D, symbol=symbol)
    raw = [r for r in raw if r["date"] < D.isoformat()][-VOL_HISTORY_ROWS:]   # strictly < D, as the reader
    backfilled = bool(raw) or vol_history_present(db, symbol=symbol)
    hist = vol_series_from_history(raw, complete=len(raw) < VOL_HISTORY_ROWS)
    if hist and hist[-1]["date"] > prev:                      # D not a trading day: never read past prev
        hist = [r for r in hist if r["date"] <= prev]
    series = feature_series if feature_series is not None else load_feature_series(db, D, symbol=symbol)
    if series and series[-1]["date"] > prev:                  # D not a trading day: never read past prev
        series = [r for r in series if r["date"] <= prev]
    vd, vc = vix_series if vix_series is not None else load_vix_series(db, D)
    if vd and vd[-1] > prev:
        k = bisect.bisect_right(vd, prev)
        vd, vc = vd[:k], vc[:k]

    try:
        rv_ctx = rv_context if rv_context is not None else _default_rv_ctx(db)
    except Exception as exc:
        rv_ctx = None
        rv_err = f"{type(exc).__name__}: {exc}"
    else:
        rv_err = None

    vix_lvl, vix_chg = _vix_components(vd, vc, prev)
    fsrc = VOL_SOURCE + ": {} of the previous session's row, ranked over its 252 prior sessions"
    comps = {
        "iv_percentile": _ranked_feature(
            "iv_percentile", hist, prev, "iv_atm", direction="1-pct",
            source=fsrc.format("iv_atm") + " (IV percentile recomputed; stored iv_percentile not read)",
            value_fmt=lambda v: f" ({100 * v:.2f}%)", phrase="Near-expiry ATM IV",
            suffix=" (low IV = cheap gamma for a short-vol seller)"),
        "vrp_z": _ranked_feature("vrp_z", hist, prev, "vrp_z", direction="1-pct",
                                 source=fsrc.format("vrp_z recomputed from vrp"),
                                 what=f"vrp_z (recomputed from {VF.TABLE}.vrp)", value_fmt=lambda z: f" ({z:+.2f})",
                                 phrase="VRP z-score", suffix=" (low VRP = thin premium cushion if a shock lands)"),
        "vix_level": vix_lvl,
        "vix_change_5d": vix_chg,
        "term_structure_slope": _ranked_feature(
            "term_structure_slope", hist, prev, "ts_slope", direction="pct",
            source=fsrc.format("ts_slope") + "; positive = backwardation (see DEVIATIONS)",
            value_fmt=lambda s: f" (near ATM IV − VIX = {100 * s:+.2f} vol pts)", phrase="Term-structure slope"),
        "skew_richness": _ranked_feature(
            "skew_richness", hist, prev, "rr_25_z", direction="pct",
            source=fsrc.format("rr_25_z recomputed from rr_25") + ", |z|", what=f"rr_25_z (recomputed from "
            f"{VF.TABLE}.rr_25)", transform=abs, value_fmt=lambda z: f" (z = {z:+.2f})",
            phrase="25-delta risk-reversal skew |z|"),
        "realised_vol_gap": (_rv_gap(hist, prev, D, rv_ctx) if rv_ctx is not None else
                             _unknown(_component("realised_vol_gap", direction="pct", source="forecast/rv.py"),
                                      f"RV forecaster could not be loaded: {rv_err}")),
        "liquidity_stress": _unknown(_component("liquidity_stress", direction="pct",
                                                source="quant/liquidity.check_strategy_liquidity"),
                                     LIQUIDITY_UNKNOWN_REASON),
        "regime": _regime(series, prev),
    }
    if not backfilled:                                        # absent / empty table: never the live window
        for n in HISTORY_COMPONENTS:
            _unknown(comps[n], NOT_BACKFILLED_REASON)
    components = [comps[n] for n in CORE]
    ok = [c for c in components if c["state"] == "OK"]
    unknown = [{"name": c["name"], "label": c["label"], "reason": c["reason"]} for c in components
               if c["state"] != "OK"]

    if len(unknown) > MAX_UNKNOWN_CORE or not ok:
        score, state = None, "UNKNOWN"
        reason = (f"{len(unknown)} of {len(CORE)} core components UNKNOWN (more than {MAX_UNKNOWN_CORE} allowed, "
                  f"methodology §6): " + ", ".join(u["name"] for u in unknown) + ". SV is UNKNOWN, never LOW.")
        if not backfilled:
            reason = NOT_BACKFILLED_REASON + ". " + reason
    else:
        mean = float(np.mean([c["score"] for c in ok]))
        score, state = round(100.0 * mean, 1), "OK"
        for c in ok:
            c["contribution"] = round(100.0 * c["score"] / len(ok), 2)
        reason = (f"100 × mean of {len(ok)} available core components"
                  + (f"; excluded (UNKNOWN): {', '.join(u['name'] for u in unknown)}" if unknown else ""))

    drivers = []
    if state == "OK":
        for c in sorted(ok, key=lambda c: (-c["contribution"], CORE.index(c["name"])))[:3]:
            drivers.append({"name": c["name"], "contribution": c["contribution"], "text": c["driver_text"]})

    return {
        "indicator": "SURPRISE_VULNERABILITY",
        "score": score,
        "band": display_band(score) if state == "OK" else "UNKNOWN",
        "state": state,
        "provisional": True,
        "label": "PROVISIONAL",
        "components": components,
        "unknown_components": unknown,
        "not_computed": [{"name": n, "state": "NOT_COMPUTED", "reason": r} for n, r in DEFERRED],
        "drivers": drivers,
        "disclaimer": DISCLAIMER,
        "semantics": SEMANTICS,
        "reason": reason,
        "as_of": IST.localize(dt.datetime.combine(D, DECISION_TIME_IST)).isoformat(),
        "decision_date": D.isoformat(),
        "data_through": prev,
        "source": VOL_SOURCE,
        "history_note": HISTORY_NOTE,
        "history_backfilled": backfilled,
        "method": {"window_obs": WINDOW_OBS, "min_obs": MIN_OBS, "max_unknown_core": MAX_UNKNOWN_CORE,
                   "percentile": "mean(window < x), window strictly before the ranked observation",
                   "point_in_time": "only rows dated < decision date; ranked observation = previous session",
                   "history_source": VOL_SOURCE, "history_rows_read": VOL_HISTORY_ROWS,
                   "deviations": list(DEVIATIONS)},
    }
