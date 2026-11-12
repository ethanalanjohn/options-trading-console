"""
rules/gate_inputs.py — build the entry-gate inputs of evaluate.EvaluationInputs (step S4).

Every input says honestly whether it is available, and why not:

  iv_premium   ATM IV of the selected expiry − FORECAST RV over the holding
               horizon (decision → planned time exit), in vol points.
               * IV, live (TIER_B_SNAPSHOT): the stored snapshot IVs of the
                 selected expiry's chain, linear in strike between the nearest
                 OTM put below and OTM call above the forward.
               * IV, daily (TIER_B_DAILY, DERIVED-EOD): pricing.implied_vol on
                 the TRADED closes of the PREVIOUS session (the last closes
                 known before the decision: 10:00 v1, 15:00 v2 — D closes at 15:30), same bracketing rule; the decision day's
                 own closes would be look-ahead.  Labelled.
               * Both bracketing strikes must lie within ATM_MAX_DIST_FRAC of the
                 forward ("near ATM"), else unavailable.
               * RV forecast: forecast/rv.py (primary model from the rules toml),
                 bars strictly before the decision date.  `calibrated` on the
                 ForecastInput means AUTHORISED: the model's registered OOS
                 evaluation holds ≥ min_oos_obs forecasts whose target ended
                 before the decision (forecast/registry.authorise_point_forecast).
               * model_id = <model_id>@v<version>#<config hash>, recorded on the
                 gate metric of every evaluation.
  adx15        forecast/bars.adx_at_decision on 15-min bars of live spot
               samples; otherwise REJECTED_FEATURE_UNAVAILABLE with the gap
               reason.  Bhavcopy era: always unavailable (no intraday bars;
               daily ADX is never substituted).
  event_risk   rules/events.EventCalendar.window_input (point in time).
  stress / touch / EV   forecast/registry unbuilt models → unavailable with the
               model's own reason (REJECTED_FORECAST_UNAVAILABLE).
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

import pytz

from .evaluate import FeatureInput, ForecastInput

IST = pytz.timezone("Asia/Kolkata")
ATM_MAX_DIST_FRAC = 0.01          # bracketing strikes within 1 % of the forward
IV_SOURCE_LIVE = "snapshot iv_own of the selected expiry (TIER_B_SNAPSHOT)"
IV_SOURCE_DAILY = ("pricing.implied_vol on the previous session's traded EOD closes "
                   "(TIER_B_DAILY, DERIVED-EOD; one overnight stale)")


@dataclass
class IVObservation:
    iv: Optional[float]
    as_of: Optional[dt.datetime]
    source: str
    reason: str
    detail: dict = field(default_factory=dict)


def atm_iv_from_rows(rows, forward: Optional[float], spot: Optional[float], *, as_of, source: str,
                     max_dist_frac: float = ATM_MAX_DIST_FRAC) -> IVObservation:
    """IV at the forward, linear in strike between the nearest OTM put strike
    below and OTM call strike above it (rows: select.ChainQuote with .iv)."""
    F = forward if (forward is not None and forward > 0) else spot
    if F is None or not (F > 0):
        return IVObservation(None, as_of, source, "no forward or spot: ATM undefined")
    ok = lambda r: r.iv is not None and math.isfinite(r.iv) and r.iv > 0   # noqa: E731
    puts = sorted((r for r in rows if r.opt_type == "PE" and r.strike < F and ok(r)), key=lambda r: r.strike)
    calls = sorted((r for r in rows if r.opt_type == "CE" and r.strike > F and ok(r)), key=lambda r: r.strike)
    if not puts or not calls:
        return IVObservation(None, as_of, source, f"no OTM {'put' if not puts else 'call'} IV bracketing the "
                                                   f"forward {F:.2f}")
    p, c = puts[-1], calls[0]
    dist = max(F - p.strike, c.strike - F) / F
    det = {"forward": F, "put_strike": p.strike, "put_iv": p.iv, "call_strike": c.strike, "call_iv": c.iv,
           "max_dist_frac": dist}
    if dist > max_dist_frac:
        return IVObservation(None, as_of, source, f"bracketing strikes {p.strike:g}/{c.strike:g} are {dist:.2%} "
                                                   f"from the forward (> {max_dist_frac:.0%}): not near ATM", det)
    w = (F - p.strike) / (c.strike - p.strike)
    iv = (1 - w) * p.iv + w * c.iv
    return IVObservation(iv, as_of, source, "ok", det)


def live_atm_iv(chain, expiry: dt.date) -> IVObservation:
    ec = chain.chains.get(expiry) if chain is not None else None
    if ec is None:
        return IVObservation(None, None, IV_SOURCE_LIVE, f"no stored snapshot for {expiry} in the decision window")
    return atm_iv_from_rows(ec.rows, ec.forward, chain.spot, as_of=ec.captured_ts_ist,
                            source=f"{IV_SOURCE_LIVE}, snapshot {ec.snapshot_id}")


def daily_atm_iv(bhav_adapter, session_date: dt.date, expiry: dt.date, sessions: Sequence[dt.date]) -> IVObservation:
    """IV from the PREVIOUS session's traded closes for `expiry` (no look-ahead)."""
    prior = [s for s in sessions if s < session_date]
    if not prior:
        return IVObservation(None, None, IV_SOURCE_DAILY, "no previous session in the bhavcopy")
    prev = max(prior)
    if expiry not in bhav_adapter.listed_expiries(prev):
        return IVObservation(None, None, IV_SOURCE_DAILY, f"expiry {expiry} not listed on the previous session {prev}")
    spot, ssrc, _ = bhav_adapter._underlying(prev)
    ec = bhav_adapter.expiry_chain(prev, expiry, spot)
    obs = atm_iv_from_rows([r for r in ec.rows if r.traded], ec.forward, spot, as_of=ec.captured_ts_ist,
                           source=f"{IV_SOURCE_DAILY}, session {prev}")
    obs.detail.update({"iv_session": prev.isoformat(), "spot_source": ssrc, "forward_source": ec.forward_source})
    return obs


def holding_horizon_sessions(decision_date: dt.date, expiry: dt.date,
                             sessions: Sequence[dt.date]) -> tuple[Optional[int], str]:
    """h = sessions in [D, E], E = the time-exit session (last session before expiry)."""
    from .exits import last_session_before_expiry
    ss = sorted(set(sessions))
    # E is known only if the list reaches the expiry (otherwise a later session
    # before the expiry could be missing from it)
    if not ss or ss[-1] < expiry:
        return None, (f"session list ends at {ss[-1] if ss else None}, before expiry {expiry}: "
                      f"the time-exit session is not known from it")
    try:
        E, src = last_session_before_expiry(expiry, ss)
    except ValueError as exc:
        return None, str(exc)
    if E < decision_date:
        return None, f"time-exit session {E} precedes the decision date"
    h = sum(1 for s in ss if decision_date <= s <= E)
    return h, f"{h} sessions {decision_date}..{E} (time exit 15:00 on {E}; {src})"


def iv_premium_input(decision_ts: dt.datetime, iv: IVObservation, rv_fc, auth, *, horizon_desc: str,
                     max_quote_age_s: int = 60) -> ForecastInput:
    """ForecastInput(value = (IV − RV_forecast) × 100 vol points)."""
    model_ref = rv_fc.model_ref if rv_fc is not None else "none"
    src = f"iv_premium[{iv.source}] − rv[{model_ref}; {horizon_desc}]"

    def un(reason):
        return ForecastInput(None, False, decision_ts, model_id=model_ref, source=src, unavailable_reason=reason)

    if iv.iv is None:
        return un(f"ATM IV unavailable: {iv.reason}")
    if rv_fc is None or not rv_fc.available:
        return un(f"RV forecast unavailable: {rv_fc.reason if rv_fc else 'no forecaster'}")
    if rv_fc.trained_until is not None and rv_fc.trained_until >= decision_ts.astimezone(IST).date():
        return un(f"RV forecast used data through {rv_fc.trained_until} (look-ahead)")
    if not auth.authorised:
        return un(auth.reason)
    as_of = decision_ts
    if iv.as_of is not None and iv.source.startswith(IV_SOURCE_LIVE):
        lag = (iv.as_of - decision_ts).total_seconds()
        if lag > max_quote_age_s:
            return un(f"ATM IV observed {lag:.0f}s after the decision (> {max_quote_age_s}s): look-ahead")
        if lag < 0:
            as_of = iv.as_of
    value = (iv.iv - rv_fc.vol_ann) * 100.0
    return ForecastInput(value, True, as_of, model_id=model_ref, source=src)


def adx15_input(reading) -> FeatureInput:
    if reading.available:
        return FeatureInput(reading.value, reading.as_of, source=reading.source)
    return FeatureInput(None, reading.as_of, source=reading.source or "forecast.bars", unavailable_reason=
                        f"ADX(14) on 15-min bars unavailable: {reading.reason}")


ADX_BHAVCOPY_REASON = ("ADX(14) on 15-min bars unavailable: no intraday bars exist for the bhavcopy era "
                       "(TIER_B_DAILY)")


def unbuilt_forecast_input(model, decision_ts: dt.datetime) -> ForecastInput:
    r = model.predict()
    return ForecastInput(r.value, r.calibrated, r.as_of, model_id=r.model_ref, source="forecast.registry",
                         unavailable_reason=r.reason if (r.value is None or not r.calibrated) else None)


__all__ = ["IVObservation", "atm_iv_from_rows", "live_atm_iv", "daily_atm_iv", "holding_horizon_sessions",
           "iv_premium_input", "adx15_input", "unbuilt_forecast_input", "ADX_BHAVCOPY_REASON", "ATM_MAX_DIST_FRAC"]
