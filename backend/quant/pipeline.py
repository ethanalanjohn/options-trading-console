"""
quant/pipeline.py — per-snapshot quant computation.

Called by the snapshot writer after the raw chain_snapshot + chain_rows are
persisted.  Reads those rows back, runs the full quant layer, and updates
the DB in-place.  Pure functions from the quant/ modules do the maths.
"""
from __future__ import annotations
import logging
from typing import Optional

import numpy as np

import datetime as dt

import pandas as pd

from backend.db.models import (
    ChainSnapshot as SnapModel, ChainRow,
    FeatureSnapshot as FeatSnap, DailyOHLC, EventCalendar,
)
from backend.quant import pricing
from backend.quant.smile import fit_smile, evaluate_smile
from backend.quant.features import compute_features
from backend.quant.regime import classify_regime

log = logging.getLogger(__name__)


def compute_quant_for_snapshot(
    snapshot_id: int,
    session,
    *,
    r: Optional[float] = None,
    q: Optional[float] = None,
    min_price: Optional[float] = None,
    max_spread_pct_atm: Optional[float] = None,
    max_spread_pct_wing: Optional[float] = None,
    regimes_cfg=None,
    features_cfg=None,
    solver_iv_lo: Optional[float] = None,
    solver_iv_hi: Optional[float] = None,
) -> None:
    """Read raw rows for `snapshot_id`, compute forward / IV / greeks, persist.

    All pricing goes through `backend.quant.pricing` (Black-76 on the
    forward, T = snap.dte_eff on the weighted-trading clock, vega per vol
    point, theta per trading day).  Rate / dividend / solver bounds default
    to [quant] in config.toml when not passed.
    """
    snap: Optional[SnapModel] = session.get(SnapModel, snapshot_id)
    if snap is None or snap.status != "ok":
        return

    T = snap.dte_eff
    spot = snap.spot
    if T is None or T <= 0 or spot is None:
        return
    r = pricing.resolve_rate(r)
    if q is None:
        q = pricing.default_dividend_yield()

    rows: list[ChainRow] = (
        session.query(ChainRow)
        .filter(ChainRow.snapshot_id == snapshot_id)
        .all()
    )
    if not rows:
        return

    strikes = sorted({r.strike for r in rows})

    # Build mid and bid/ask maps
    mids:  dict[tuple[float, str], Optional[float]] = {}
    bids:  dict[tuple[float, str], Optional[float]] = {}
    asks:  dict[tuple[float, str], Optional[float]] = {}

    for row in rows:
        key = (row.strike, row.opt_type)
        mids[key] = row.mid
        bids[key] = row.bid
        asks[key] = row.ask

    # ------------------------------------------------------------------
    # 1. Forward from put-call parity
    # ------------------------------------------------------------------
    ce_mids = {k: mids.get((k, "CE")) for k in strikes}
    pe_mids = {k: mids.get((k, "PE")) for k in strikes}

    fwd = pricing.forward(strikes, ce_mids, pe_mids, T=T, r=r, q=q, spot=spot)
    F = fwd.forward
    if F is None or F <= 0:
        F = spot  # no quotes and no spot-carry possible
    snap.forward = F
    if fwd.source != "parity":
        log.info("Snapshot %d: forward from %s (%d parity pairs)", snapshot_id, fwd.source, fwd.n_pairs)

    # ------------------------------------------------------------------
    # 2. Solve own IV for every strike × type
    # ------------------------------------------------------------------
    iv_map = pricing.implied_vols(
        F, strikes, T, r, mids,
        bids=bids, asks=asks,
        min_price=min_price,
        max_spread_pct_atm=max_spread_pct_atm,
        max_spread_pct_wing=max_spread_pct_wing,
        lo=solver_iv_lo, hi=solver_iv_hi,
    )

    # ------------------------------------------------------------------
    # 3. Fit smile from OTM IVs
    # ------------------------------------------------------------------
    smile_fn = fit_smile(strikes, iv_map, F)

    smile_iv_at: dict[float, Optional[float]] = {}
    if smile_fn is not None:
        smile_iv_at = evaluate_smile(smile_fn, strikes)

    # ------------------------------------------------------------------
    # 4. Compute greeks using own IV; update rows
    # ------------------------------------------------------------------
    for row in rows:
        key = (row.strike, row.opt_type)
        own_iv = iv_map.get(key)
        row.iv_own = own_iv

        s_iv = smile_iv_at.get(row.strike)
        row.iv_smile = s_iv

        # Clear first so a re-run can never leave greeks from an older IV behind.
        row.delta = row.gamma = row.vega = row.theta = None
        iv_for_greeks = own_iv or s_iv
        if iv_for_greeks is not None and iv_for_greeks > 0:
            try:
                g = pricing.price_option(F, row.strike, T, r, iv_for_greeks, row.opt_type,
                                         t_convention=pricing.T_TRADING_WEIGHTED)
                row.delta = g.delta
                row.gamma = g.gamma
                row.vega  = g.vega_per_volpt      # per vol point
                row.theta = g.theta_per_day       # per weighted trading day
            except Exception as exc:
                log.debug("Greeks failed for (%s, %s): %s", row.strike, row.opt_type, exc)

    # Compare broker IV vs own IV — log divergence > 1 vol point
    _log_iv_divergence(rows)

    # ------------------------------------------------------------------
    # 5. Feature vector + regime classifier (M3)
    # ------------------------------------------------------------------
    _compute_and_persist_features(
        snapshot_id, snap, rows, session,
        regimes_cfg=regimes_cfg,
        features_cfg=features_cfg,
    )

    log.info(
        "Quant computed: snap=%d  F=%.2f  "
        "iv_own=%d/%d solved  smile=%s",
        snapshot_id, F,
        sum(1 for v in iv_map.values() if v is not None), len(rows),
        "ok" if smile_fn is not None else "skipped",
    )


# Snapshots with at most this many calendar days to expiry are the "near"
# (weekly) series; the rest are the "far" (monthly) series.  ATM IV is only
# ever ranked against history from the same series.
TENOR_SPLIT_DAYS = 12
from backend.feed.calendar import SESSION_CLOSE as _SESSION_CLOSE, CLOSING_PRINT_GRACE as _GRACE
_SESSION_CLOSE_HHMM = _SESSION_CLOSE.strftime("%H:%M")      # 15:30 — one definition (feed/calendar.py)
_LAST_INTRADAY_HHMM = _GRACE.strftime("%H:%M")              # 15:45 closing-print grace


def _load_ohlc_df(session, symbol: str, as_of_ts: Optional[str] = None) -> pd.DataFrame:
    """Daily OHLC known at `as_of_ts` (ISO IST), sorted ascending.

    A day's bar only exists once that session has closed, so a snapshot taken
    at 10:05 sees bars up to the previous session, and one taken at/after
    15:30 also sees its own day.  Weekend rows (Muhurat sessions) are ignored.
    """
    q = session.query(DailyOHLC).filter(DailyOHLC.symbol == symbol)
    if as_of_ts:
        day, hhmm = str(as_of_ts)[:10], str(as_of_ts)[11:16]
        if hhmm >= _SESSION_CLOSE_HHMM:
            q = q.filter(DailyOHLC.date <= day)
        else:
            q = q.filter(DailyOHLC.date < day)
    ohlc_rows = q.order_by(DailyOHLC.date.asc()).all()
    recs = []
    for r in ohlc_rows:
        try:
            if dt.date.fromisoformat(r.date).weekday() >= 5:
                continue
        except (TypeError, ValueError):
            continue
        recs.append({"date": r.date, "open": r.open, "high": r.high, "low": r.low, "close": r.close})
    if not recs:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close"])
    return pd.DataFrame(recs)


def _load_past_features_df(session, snap: SnapModel, lookback_days: int = 600) -> pd.DataFrame:
    """One row per *prior trading day* for IV rank / VRP z / skew z.

    For each earlier date the last in-session feature row of the same tenor
    series (near vs far) is used, most recent date last.  Intraday repeats
    are deliberately collapsed: a 252-observation rank must span 252 days,
    not the last few hours.
    """
    day = str(snap.ts_ist)[:10]
    try:
        cutoff = (dt.date.fromisoformat(day) - dt.timedelta(days=lookback_days)).isoformat()
    except ValueError:
        return pd.DataFrame()
    near = float(snap.dte_cal or 0) <= TENOR_SPLIT_DAYS

    q = (
        session.query(SnapModel.ts_ist, FeatSnap.iv_atm, FeatSnap.vrp, FeatSnap.rr_25)
        .join(SnapModel, FeatSnap.snapshot_id == SnapModel.id)
        .filter(
            SnapModel.symbol == snap.symbol,
            SnapModel.status == "ok",
            SnapModel.ts_ist >= cutoff,
            SnapModel.ts_ist < day,
            FeatSnap.iv_atm.isnot(None),
        )
    )
    q = q.filter(SnapModel.dte_cal <= TENOR_SPLIT_DAYS) if near else q.filter(SnapModel.dte_cal > TENOR_SPLIT_DAYS)

    by_day: dict[str, tuple] = {}
    for ts, iv_atm, vrp, rr_25 in q.order_by(SnapModel.ts_ist.asc()).all():
        d, hhmm = ts[:10], ts[11:16]
        prev = by_day.get(d)
        in_session = hhmm <= _LAST_INTRADAY_HHMM
        # keep the latest in-session row; fall back to a later one only if the
        # day has no in-session row at all
        if prev is None or in_session or not prev[0]:
            by_day[d] = (in_session, iv_atm, vrp, rr_25)
    if not by_day:
        return pd.DataFrame()
    return pd.DataFrame([
        {"date": d, "iv_atm": v[1], "vrp": v[2], "rr_25": v[3]}
        for d, v in sorted(by_day.items())
    ])


def iv_change_1d_pct(iv_atm: Optional[float], past_df: pd.DataFrame,
                     data_date: str) -> Optional[float]:
    """% change of ATM IV vs the previous session's close in the same tenor
    series (the last row of `past_df`).  None when there is no prior close,
    or when it is more than 5 calendar days back.

    The only definition of this input: the pipeline uses it when it stores
    the regime and /api/features/regime uses it when it re-classifies.
    """
    if iv_atm is None or past_df is None or past_df.empty:
        return None
    last = past_df.iloc[-1]
    try:
        gap = (dt.date.fromisoformat(str(data_date)[:10])
               - dt.date.fromisoformat(str(last["date"]))).days
    except (TypeError, ValueError):
        return None
    prev = last.get("iv_atm")
    if gap <= 5 and prev is not None and not pd.isna(prev) and float(prev) > 1e-10:
        return (float(iv_atm) / float(prev) - 1.0) * 100.0
    return None


def _compute_and_persist_features(
    snapshot_id: int,
    snap: SnapModel,
    rows: list[ChainRow],
    session,
    *,
    regimes_cfg=None,
    features_cfg=None,
) -> None:
    """Compute features + regime for this snapshot and write a FeatureSnapshot row."""
    # Skip if already computed
    existing = session.query(FeatSnap).filter(FeatSnap.snapshot_id == snapshot_id).first()
    if existing is not None:
        return

    ohlc_df = _load_ohlc_df(session, snap.symbol, snap.ts_ist)
    past_df = _load_past_features_df(session, snap)
    events = session.query(EventCalendar).all()

    feat_kwargs = {}
    if features_cfg is not None:
        feat_kwargs = {
            "iv_rank_window": features_cfg.iv_rank_window,
            "rv_window":      features_cfg.rv_window,
            "ema_short":      features_cfg.ema_short,
            "ema_long":       features_cfg.ema_long,
            "adx_period":     features_cfg.adx_period,
        }

    try:
        feats = compute_features(snap, rows, ohlc_df, past_df, events, **feat_kwargs)
    except Exception as exc:
        log.error("Feature computation failed for snap=%d: %s", snapshot_id, exc)
        return

    iv_chg_1d = iv_change_1d_pct(feats.get("iv_atm"), past_df, str(snap.ts_ist)[:10])

    if regimes_cfg is not None:
        regime, confidence, _dist = classify_regime(feats, regimes_cfg, iv_chg_1d=iv_chg_1d)
    else:
        regime, confidence = "R7", 0.0

    fs = FeatSnap(
        snapshot_id=snapshot_id,
        iv_atm=feats.get("iv_atm"),
        iv_rank=feats.get("iv_rank"),
        iv_percentile=feats.get("iv_percentile"),
        rv_20=feats.get("rv_20"),
        vrp=feats.get("vrp"),
        vrp_z=feats.get("vrp_z"),
        ts_slope=feats.get("ts_slope"),
        rr_25=feats.get("rr_25"),
        bf_25=feats.get("bf_25"),
        rr_25_z=feats.get("rr_25_z"),
        ema_align=feats.get("ema_align"),
        adx_14=feats.get("adx_14"),
        eff_ratio=feats.get("eff_ratio"),
        range_score=feats.get("range_score"),
        ret_z_20=feats.get("ret_z_20"),
        trend=feats.get("trend"),
        em=feats.get("em"),
        em_straddle=feats.get("em_straddle"),
        em_model=feats.get("em_model"),
        oi_call_wall=feats.get("oi_call_wall"),
        oi_put_wall=feats.get("oi_put_wall"),
        pcr_oi=feats.get("pcr_oi"),
        pin_score=feats.get("pin_score"),
        event_flag=feats.get("event_flag"),
        regime=regime,
        regime_confidence=confidence,
    )
    session.add(fs)
    log.info("Features persisted: snap=%d  regime=%s  conf=%.2f", snapshot_id, regime, confidence)


def _log_iv_divergence(rows: list[ChainRow]) -> None:
    """Log a warning if own IV persistently diverges from broker IV by > 1 vol-point."""
    diffs = []
    for row in rows:
        if row.iv_broker is not None and row.iv_own is not None:
            diff = abs(row.iv_own - row.iv_broker / 100.0)  # broker usually in %
            diffs.append(diff)
    if diffs:
        mean_diff = np.mean(diffs)
        if mean_diff > 0.01:  # > 1 vol-point
            log.warning(
                "IV divergence: mean |own − broker| = %.2f vol-points "
                "(check forward or day-count convention)",
                mean_diff * 100,
            )
