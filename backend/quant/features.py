"""
quant/features.py — compute the full §1 feature vector from a chain snapshot.

All features map 1-to-1 to FeatureSnapshot columns.  Returns None for any
feature that cannot be computed from available data — callers must be
tolerant of partial vectors.

Units:
  vol surfaces (iv_atm, rv_20, vrp, ts_slope, rr_25, bf_25) — decimal (0.12 = 12%)
  iv_rank, iv_percentile                                      — 0–100
  em, em_straddle, em_model, oi_call_wall, oi_put_wall        — Nifty index points
  everything else                                             — unitless
"""
from __future__ import annotations
import datetime as dt
import logging
from typing import Optional

import numpy as np
import pandas as pd

from .realized import yang_zhang
from .definitions import iv_rv_spread, expected_move_vix, expected_move_model
from .contracts import nearest_listed_strike

log = logging.getLogger(__name__)


# ── low-level helpers ─────────────────────────────────────────────────────────

def _ema_wilder(arr: np.ndarray, period: int) -> np.ndarray:
    """Wilder-smoothed EMA (alpha = 1/period)."""
    alpha = 1.0 / period
    out = np.empty_like(arr, dtype=float)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def _ema_standard(closes: np.ndarray, period: int) -> Optional[float]:
    """Standard EMA (span=period, alpha=2/(period+1))."""
    if len(closes) < period:
        return None
    return float(pd.Series(closes).ewm(span=period, adjust=False).mean().iloc[-1])


def compute_adx(ohlc: pd.DataFrame, period: int = 14) -> Optional[float]:
    """Wilder's Average Directional Index."""
    df = ohlc[["high", "low", "close"]].dropna()
    if len(df) < period * 2 + 2:
        return None
    df = df.tail(period * 3 + 1).copy()

    h = df["high"].values.astype(float)
    lo = df["low"].values.astype(float)
    c = df["close"].values.astype(float)

    # TR and DM need previous bar → start from index 1
    prev_c = c[:-1]
    h1, lo1, c1 = h[1:], lo[1:], c[1:]
    prev_h, prev_lo = h[:-1], lo[:-1]

    tr = np.maximum(h1 - lo1, np.maximum(np.abs(h1 - prev_c), np.abs(lo1 - prev_c)))
    up = h1 - prev_h
    dn = prev_lo - lo1
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    ndm = np.where((dn > up) & (dn > 0), dn, 0.0)

    atr_s = _ema_wilder(tr, period)
    pdm_s = _ema_wilder(pdm, period)
    ndm_s = _ema_wilder(ndm, period)

    with np.errstate(invalid="ignore", divide="ignore"):
        pdi = 100.0 * pdm_s / np.where(atr_s > 0, atr_s, np.nan)
        ndi = 100.0 * ndm_s / np.where(atr_s > 0, atr_s, np.nan)
        denom = pdi + ndi
        dx = np.where(denom > 0, 100.0 * np.abs(pdi - ndi) / denom, 0.0)

    adx_arr = _ema_wilder(np.nan_to_num(dx, nan=0.0), period)
    v = adx_arr[-1]
    return float(v) if np.isfinite(v) else None


def compute_efficiency_ratio(closes: np.ndarray, window: int = 20) -> Optional[float]:
    """Kaufman efficiency ratio: |net move| / sum(|daily moves|)."""
    if len(closes) < window + 1:
        return None
    c = closes[-(window + 1):]
    net = abs(float(c[-1]) - float(c[0]))
    noise = float(np.sum(np.abs(np.diff(c.astype(float)))))
    if noise < 1e-10:
        return None
    return float(min(net / noise, 1.0))


def _atm_strike(strikes: list[float], forward: float) -> float:
    """ATM = the listed strike nearest the forward (contracts.nearest_listed_strike)."""
    return nearest_listed_strike(strikes, forward)


def _atm_iv(rows, forward: float) -> Optional[float]:
    """Mean of CE+PE own IV at the strike nearest forward."""
    strikes = sorted({r.strike for r in rows})
    if not strikes:
        return None
    atm = _atm_strike(strikes, forward)
    ivs = [r.iv_own for r in rows if r.strike == atm and r.iv_own is not None]
    return float(np.mean(ivs)) if ivs else None


def _find_25d_ivs(rows, forward: float) -> tuple[Optional[float], Optional[float]]:
    """25-delta CE and PE IVs using the populated delta column."""
    ce_rows = [r for r in rows if r.opt_type == "CE" and r.delta is not None and r.iv_own is not None]
    pe_rows = [r for r in rows if r.opt_type == "PE" and r.delta is not None and r.iv_own is not None]

    ce_25 = None
    if ce_rows:
        best = min(ce_rows, key=lambda r: abs(r.delta - 0.25))
        if abs(best.delta - 0.25) < 0.10:
            ce_25 = best.iv_own

    pe_25 = None
    if pe_rows:
        best = min(pe_rows, key=lambda r: abs(r.delta + 0.25))
        if abs(best.delta + 0.25) < 0.10:
            pe_25 = best.iv_own

    return ce_25, pe_25


def _straddle_price(rows, forward: float) -> Optional[float]:
    """ATM straddle price (CE mid + PE mid at ATM strike)."""
    strikes = sorted({r.strike for r in rows})
    if not strikes:
        return None
    atm = _atm_strike(strikes, forward)
    call_mid = put_mid = None
    for r in rows:
        if r.strike != atm:
            continue
        mid = r.mid if r.mid is not None else r.ltp
        if mid is not None:
            if r.opt_type == "CE":
                call_mid = mid
            elif r.opt_type == "PE":
                put_mid = mid
    if call_mid is not None and put_mid is not None:
        return call_mid + put_mid
    return None


def _oi_metrics(rows, forward: float):
    """Returns (call_wall, put_wall, pcr_oi, pin_score)."""
    call_oi: dict[float, int] = {}
    put_oi: dict[float, int] = {}
    for r in rows:
        if r.oi is None:
            continue
        if r.opt_type == "CE":
            call_oi[r.strike] = r.oi
        elif r.opt_type == "PE":
            put_oi[r.strike] = r.oi

    call_wall = max(call_oi, key=call_oi.get) if call_oi else None
    put_wall = max(put_oi, key=put_oi.get) if put_oi else None

    total_call = sum(call_oi.values())
    total_put = sum(put_oi.values())
    pcr = total_put / total_call if total_call > 0 else None

    # Pin score: fraction of total OI at ATM ± 1 strike
    strikes = sorted({r.strike for r in rows})
    if strikes and (call_oi or put_oi):
        atm = _atm_strike(strikes, forward)
        idx = strikes.index(atm)
        nearby = set(strikes[max(0, idx - 1): idx + 2])
        atm_oi = sum(call_oi.get(k, 0) + put_oi.get(k, 0) for k in nearby)
        total_oi = total_call + total_put
        pin = atm_oi / total_oi if total_oi > 0 else None
    else:
        pin = None

    return call_wall, put_wall, pcr, pin


def _event_flag(events: list, expiry_date: dt.date, today_date: dt.date) -> float:
    """Max impact-weight for events between today and expiry (inclusive)."""
    # LEGACY PATH, DECISION OPEN (comment only; behaviour unchanged): `events`
    # comes from the legacy event_calendar table (0 rows, no writer), so this
    # returns 0.0 and regime R6 never fires.  Whether to retire this path or
    # repoint it at event_calendar_v1 with PIT known_by() is the user's
    # decision -- see docs/CALENDAR_TRADING_RULES_INTEGRATION.md §12.  Do not
    # repopulate the legacy table (non-PIT data into feature_snapshot.event_flag).
    if not events:
        return 0.0
    max_w = 0.0
    for ev in events:
        try:
            ev_d = dt.date.fromisoformat(str(ev.date)[:10])
            if today_date <= ev_d <= expiry_date:
                max_w = max(max_w, float(ev.weight))
        except Exception:
            pass
    return max_w


# ── main feature computation ──────────────────────────────────────────────────

def compute_features(
    snap,
    rows: list,
    ohlc_df: pd.DataFrame,
    past_feat_df: pd.DataFrame,
    events: list,
    *,
    iv_rank_window: int = 252,
    rv_window: int = 20,
    ema_short: int = 20,
    ema_long: int = 50,
    adx_period: int = 14,
) -> dict:
    """
    Compute the full feature vector for one chain snapshot.

    snap         — ORM ChainSnapshot: spot, forward, india_vix (%), dte_cal, dte_eff, r, expiry, ts_ist
    rows         — list of ORM ChainRow (iv_own, delta, oi etc. already populated by M2)
    ohlc_df      — daily OHLC DataFrame (cols: open, high, low, close); may be empty
    past_feat_df — prior FeatureSnapshot records as DataFrame (cols: iv_atm, vrp, rr_25, …)
    events       — list of ORM EventCalendar rows
    """
    f: dict = {}

    spot = float(snap.spot or 0.0)
    F = float(snap.forward or spot)
    india_vix_pct = snap.india_vix          # stored as %, e.g. 12.4
    iv_vix = (india_vix_pct / 100.0) if india_vix_pct is not None else None
    dte_cal = float(snap.dte_cal or 0.0)
    dte_eff = float(snap.dte_eff or 0.0)   # in years (for Black-76)
    from .pricing import resolve_rate
    r = resolve_rate(snap.r)          # snapshot's stamped rate, else [quant].r

    # ── vol surface ────────────────────────────────────────────────────────────

    iv_atm = _atm_iv(rows, F)
    f["iv_atm"] = iv_atm

    if iv_atm is not None and not past_feat_df.empty:
        past_iv = past_feat_df["iv_atm"].dropna().values
        if len(past_iv) >= 10:
            window_iv = past_iv[-iv_rank_window:]
            # The range includes today's value, so rank is always within 0–100
            # (a new high is 100, not 120).
            lo, hi = min(window_iv.min(), iv_atm), max(window_iv.max(), iv_atm)
            f["iv_rank"] = float((iv_atm - lo) / (hi - lo) * 100) if hi > lo else 50.0
            f["iv_percentile"] = float(np.mean(window_iv < iv_atm) * 100)
        else:
            f["iv_rank"] = f["iv_percentile"] = None
    else:
        f["iv_rank"] = f["iv_percentile"] = None

    # Yang-Zhang realized vol from daily OHLC
    if not ohlc_df.empty and len(ohlc_df) >= rv_window + 1:
        rv = yang_zhang(ohlc_df, window=rv_window)
        f["rv_20"] = float(rv) if np.isfinite(rv) else None
    else:
        f["rv_20"] = None

    # IV−RV spread (column `vrp`) and its z-score — see definitions.py
    vrp = iv_rv_spread(iv_atm, f["rv_20"])
    if vrp is not None:
        f["vrp"] = vrp
        if not past_feat_df.empty and "vrp" in past_feat_df.columns:
            past_vrp = past_feat_df["vrp"].dropna().values
            if len(past_vrp) >= 10:
                mu, sigma = float(past_vrp.mean()), float(past_vrp.std())
                f["vrp_z"] = float((vrp - mu) / sigma) if sigma > 1e-10 else 0.0
            else:
                f["vrp_z"] = None
        else:
            f["vrp_z"] = None
    else:
        f["vrp"] = f["vrp_z"] = None

    # Term structure slope: near (iv_atm) minus far proxy (VIX)
    # Positive = backwardation (near IV > far), negative = contango
    if iv_atm is not None and iv_vix is not None:
        f["ts_slope"] = float(iv_atm - iv_vix)
    else:
        f["ts_slope"] = None

    # 25-delta skew
    ce_25, pe_25 = _find_25d_ivs(rows, F)
    if ce_25 is not None and pe_25 is not None:
        rr = ce_25 - pe_25
        f["rr_25"] = float(rr)
        f["bf_25"] = float((ce_25 + pe_25) / 2.0 - iv_atm) if iv_atm is not None else None
        if not past_feat_df.empty and "rr_25" in past_feat_df.columns:
            past_rr = past_feat_df["rr_25"].dropna().values
            if len(past_rr) >= 5:
                mu, sigma = float(past_rr.mean()), float(past_rr.std())
                f["rr_25_z"] = float((rr - mu) / sigma) if sigma > 1e-10 else 0.0
            else:
                f["rr_25_z"] = None
        else:
            f["rr_25_z"] = None
    else:
        f["rr_25"] = f["bf_25"] = f["rr_25_z"] = None

    # ── direction / trend from OHLC ────────────────────────────────────────────

    closes: np.ndarray = (
        ohlc_df["close"].dropna().values.astype(float)
        if not ohlc_df.empty else np.array([])
    )

    if len(closes) >= ema_long:
        ema_s = _ema_standard(closes, ema_short)
        ema_l = _ema_standard(closes, ema_long)
        if ema_s is not None and ema_l is not None and ema_l > 0:
            f["ema_align"] = int(np.sign(ema_s - ema_l))
            f["trend"] = float(ema_s / ema_l - 1.0)
        else:
            f["ema_align"] = f["trend"] = None
    else:
        f["ema_align"] = f["trend"] = None

    f["adx_14"] = compute_adx(ohlc_df, period=adx_period) if not ohlc_df.empty else None

    er = compute_efficiency_ratio(closes, window=20)
    f["eff_ratio"] = er
    f["range_score"] = float(1.0 - er) if er is not None else None

    if len(closes) >= 22:
        log_rets = np.log(closes[1:] / closes[:-1])
        ret_20 = float(np.sum(log_rets[-20:]))          # 20-day log return
        sigma_20 = float(np.std(log_rets[-20:], ddof=1) * np.sqrt(20))
        f["ret_z_20"] = float(ret_20 / sigma_20) if sigma_20 > 1e-10 else 0.0
    else:
        f["ret_z_20"] = None

    # ── expected move ──────────────────────────────────────────────────────────

    # Both formulas live in definitions.py so the route, the docs and the
    # tooltip describe exactly what is stored here.
    f["em"]          = expected_move_vix(spot, india_vix_pct, dte_cal)
    f["em_straddle"] = _straddle_price(rows, F)
    f["em_model"]    = expected_move_model(F, dte_eff, r, iv_atm)

    # ── OI / sentiment ─────────────────────────────────────────────────────────

    call_wall, put_wall, pcr_oi, pin_score = _oi_metrics(rows, F)
    f["oi_call_wall"] = float(call_wall) if call_wall is not None else None
    f["oi_put_wall"]  = float(put_wall)  if put_wall  is not None else None
    f["pcr_oi"]       = float(pcr_oi)    if pcr_oi    is not None else None
    f["pin_score"]    = float(pin_score)  if pin_score is not None else None

    # ── event flag ─────────────────────────────────────────────────────────────

    try:
        expiry_date = dt.date.fromisoformat(str(snap.expiry)[:10])
        today_date  = dt.date.fromisoformat(str(snap.ts_ist)[:10])
        f["event_flag"] = _event_flag(events, expiry_date, today_date)
    except Exception:
        f["event_flag"] = 0.0

    return f
