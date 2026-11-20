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
  iv_premium, version 4 (A16, template iv_premium_measure "short_strikes_mean")
               mean IV of the two SELECTED short strikes − the same RV
               forecast (rv_forecast_input: same model, horizon, authorisation).
               Per-strike IVs (live_strike_ivs / daily_strike_ivs) come from the
               same source as the ATM IV above — live: the selected expiry's
               decision snapshot (the one the legs are selected from), looked
               up at the selected shorts after the strikes gate; daily: the
               PREVIOUS session's traded closes at THAT session's own
               target-|delta| wings (template short rule applied to the D−1
               chain, as the daily ATM IV uses D−1's own forward), because
               D-selected strikes can sit at a very different delta on D−1.  The ATM premium is
               still built and recorded as an informational metric.
  iv_premium, version 5 (A17, template iv_premium_clock "session_matched")
               the version-4 short-strike IVs rescaled to the RV forecast's
               per-return clock: iv × sqrt(T_used·252 / N).  T_used = the T
               the IVs were solved with (live chain_snapshot.dte_eff, daily
               ExpiryChain.T_years of the IV session); N =
               session_units_to_settlement (below); the gate's RV term over
               h = expiry_horizon_sessions (D..X).  R = return_date_index:
               the gate's session list ∪ MUHURAT_SESSIONS.
  adx15        forecast/bars.adx_at_decision on 15-min bars of live spot
               samples; otherwise REJECTED_FEATURE_UNAVAILABLE with the gap
               reason.  Bhavcopy era: always unavailable (no intraday bars;
               daily ADX is never substituted).
  event_risk   rules/events.EventCalendar.window_input (point in time).
  stress / touch / EV   S7 (`S7Inputs` below): the forecast/registry adapters
               front the built models (forecast/stress.py, touch.py, ev_path.py).
               * no registry row matching the built model's identity → the
                 legacy input (`unbuilt_forecast_input`), byte-identical to the
                 pre-S7 evaluation (REJECTED_FORECAST_UNAVAILABLE with the
                 model's own reason);
               * a matching row that is not CALIBRATED → unavailable with the
                 pre-registered reason ("registry status REJECTED: not
                 authorised …"); no value is computed, never a default;
               * CALIBRATED → the model's value, `calibrated` = authorised
                 (≥ 250 OOS label windows ended before the decision).
               Prerequisites: the touch input needs the selected short strikes
               and the authorised RV forecast (σ_fc); the EV input needs the
               selected candidate's legs and credit (net_credit gate), lots = 1
               (gate unit INR_per_lot), the dated cost schedule, the AVAILABLE
               stress probability and the CALIBRATED touch model's deployed fit.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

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


# ── version 5 (A17): the session-matched clock ─────────────────────────────────

def return_date_index(sessions: Sequence[dt.date]) -> list[dt.date]:
    """R = the gate's session list ∪ forecast.stress_labels.MUHURAT_SESSIONS:
    the close-to-close return dates the RV forecaster counts (a Muhurat close
    stays in the price series even where it has no bhavcopy rows)."""
    from backend.forecast.stress_labels import MUHURAT_SESSIONS
    return sorted(set(sessions) | set(MUHURAT_SESSIONS))


def _settle_fraction(settle: dt.time) -> float:
    """g_X: the share of the 09:15-15:30 session up to settlement (1.0 at 15:30)."""
    from backend.quant import pricing
    return 1.0 - pricing._session_fraction_remaining(settle)


def session_units_to_settlement(as_of: Optional[dt.datetime], expiry: Optional[dt.date], R: Sequence[dt.date], *,
                                settle: Optional[dt.time] = None, is_trading_day=None
                                ) -> tuple[Optional[float], str]:
    """(N, description) or (None, why unavailable): the number of close-to-close
    return units from `as_of` (the instant the IV was solved for) to the
    expiry's settlement, on the return-date index R (A17).

      case A  as_of.date < X: X ∈ R, as_of.date ∈ R and is_trading_day(as_of.date)
              are required; N = f(as_of) + #{r ∈ R: as_of.date < r < X} + g_X
      case B  as_of.date = X: N = (settle − as_of) / 375 min; ≤ 0 → unavailable
      case C  as_of at or after the settlement → unavailable
    f = pricing._session_fraction_remaining (the IV clock's own term), g_X =
    the session share up to settlement.  Never a fallback."""
    from backend.quant import pricing
    if as_of is None:
        return None, "the IVs have no as_of instant"
    if expiry is None:
        return None, "no selected expiry"
    if is_trading_day is None:
        from backend.feed.calendar import is_trading_day
    settle = settle or pricing._settlement_time(None)
    now = pricing._as_ist_datetime(as_of)
    d0 = now.date()
    settle_dt = dt.datetime.combine(expiry, settle)
    if now >= settle_dt:
        return None, f"as_of {now.isoformat()} is at or after the expiry settlement {settle_dt.isoformat()} (case C)"
    open_dt = dt.datetime.combine(expiry, pricing.SESSION_OPEN_IST)
    session_s = pricing._SESSION_SECONDS
    if d0 == expiry:
        n = (settle_dt - max(now, open_dt)).total_seconds() / session_s
        if not (n > 0):
            return None, f"as_of {now.isoformat()} leaves no session time before settlement (case B, N = {n:g})"
        return n, f"N = {n:.7f}: the expiry session's remaining share at {now.time()} (case B)"
    rs = sorted(set(R))
    if not rs or rs[-1] < expiry:
        return None, (f"return-date index ends at {rs[-1] if rs else None}, before expiry {expiry}: N is not known "
                      f"from it")
    if expiry not in set(rs):
        return None, f"expiry {expiry} is not a session of the return-date index"
    if d0 not in set(rs):
        return None, f"the IV as_of date {d0} is not a session of the return-date index"
    if not is_trading_day(d0):
        return None, (f"the IV as_of date {d0} is in the return-date index but not a trading day per "
                      f"feed.calendar (the IV clock's f term): predicates disagree")
    f = pricing._session_fraction_remaining(now.time())
    between = sum(1 for r in rs if d0 < r < expiry)
    g = _settle_fraction(settle)
    n = f + between + g
    return n, (f"N = {n:.7f} = f {f:.7f} (as_of {now.isoformat()}) + {between} return dates in ({d0}, {expiry}) "
               f"+ g_X {g:g} (settlement {settle.strftime('%H:%M')}) (case A)")


def expiry_horizon_sessions(decision_date: dt.date, expiry: Optional[dt.date],
                            R: Sequence[dt.date]) -> tuple[Optional[int], str]:
    """h_v5 = #{r ∈ R: D ≤ r ≤ X} (the option's own span; A17).  R must reach X
    and X must be in R."""
    if expiry is None:
        return None, "no selected expiry"
    rs = sorted(set(R))
    if not rs or rs[-1] < expiry:
        return None, f"return-date index ends at {rs[-1] if rs else None}, before expiry {expiry}"
    if expiry not in set(rs):
        return None, f"expiry {expiry} is not a session of the return-date index"
    if expiry < decision_date:
        return None, f"expiry {expiry} precedes the decision date"
    h = sum(1 for r in rs if decision_date <= r <= expiry)
    return h, f"{h} return dates {decision_date}..{expiry} (decision to expiry, A17)"


def return_index_consistency(R: Sequence[dt.date], bar_dates: Sequence[dt.date], after: dt.date,
                             through: dt.date) -> Optional[str]:
    """None, or why the return-date index disagrees with the daily_ohlc dates
    the forecaster indexes on (after, min(through, last bar)] (A17: then the
    gate is unavailable)."""
    bd = sorted(set(bar_dates))
    if not bd:
        return None
    hi = min(through, bd[-1])
    lo = max(after + dt.timedelta(days=1), bd[0])          # only where bars are stored
    if hi < lo:
        return None
    a = {r for r in R if lo <= r <= hi}
    b = {x for x in bd if lo <= x <= hi}
    if a == b:
        return None
    only_r, only_b = sorted(a - b), sorted(b - a)
    return (f"return-date index and daily_ohlc dates disagree on ({after}, {hi}]: "
            f"in R only {[x.isoformat() for x in only_r[:5]]}, in daily_ohlc only "
            f"{[x.isoformat() for x in only_b[:5]]}")


def iv_premium_input(decision_ts: dt.datetime, iv: IVObservation, rv_fc, auth, *, horizon_desc: str,
                     max_quote_age_s: int = 60) -> ForecastInput:
    """ForecastInput(value = (IV − RV_forecast) × 100 vol points).

    `max_quote_age_s` is the I6 DECISION-LAG bound for a live ATM IV (seconds
    after the decision): callers pass the template's
    data_quality.decision_lag_bound_s (60 for v1-v5, 240 for v6, A18).  The
    parameter keeps its historical name."""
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


def rv_forecast_input(decision_ts: dt.datetime, rv_fc, auth, *, horizon_desc: str) -> ForecastInput:
    """Version 4 (A16): the RV forecast alone, in vol points (annualised × 100),
    with exactly the availability / look-ahead / authorisation checks of
    iv_premium_input (the ATM premium), so both measures use one forecast."""
    model_ref = rv_fc.model_ref if rv_fc is not None else "none"
    src = f"rv[{model_ref}; {horizon_desc}]"

    def un(reason):
        return ForecastInput(None, False, decision_ts, model_id=model_ref, source=src, unavailable_reason=reason)

    if rv_fc is None or not rv_fc.available:
        return un(f"RV forecast unavailable: {rv_fc.reason if rv_fc else 'no forecaster'}")
    if rv_fc.trained_until is not None and rv_fc.trained_until >= decision_ts.astimezone(IST).date():
        return un(f"RV forecast used data through {rv_fc.trained_until} (look-ahead)")
    if not auth.authorised:
        return un(auth.reason)
    return ForecastInput(rv_fc.vol_ann * 100.0, True, decision_ts, model_id=model_ref, source=src)


IV_SOURCE_LIVE_STRIKES = "snapshot iv_own of the selected expiry at the short strikes (TIER_B_SNAPSHOT)"
IV_SOURCE_DAILY_STRIKES = ("pricing.implied_vol on the previous session's traded EOD closes at that session's "
                           "target-|delta| short wings (TIER_B_DAILY, DERIVED-EOD; one overnight stale)")


def _iv_tuple(rows) -> tuple:
    return tuple((float(r.strike), r.opt_type, r.iv) for r in rows if r.iv is not None)


def live_strike_ivs(chain, expiry: Optional[dt.date], decision_ts: dt.datetime, rv_forecast: ForecastInput, *,
                    max_quote_age_s: int = 60):
    """Version 4: per-strike IVs of the selected expiry's DECISION snapshot —
    the same ExpiryChain the evaluator selects the legs from (and the same
    snapshot live_atm_iv reads).  No look-ahead: a snapshot captured more than
    max_quote_age_s after the decision is unavailable (`max_quote_age_s` is
    the I6 DECISION-LAG bound: callers pass the template's
    data_quality.decision_lag_bound_s — 60 for v1-v5, 240 for v6, A18)."""
    from .evaluate import StrikeIVInput
    ec = chain.chains.get(expiry) if (chain is not None and expiry is not None) else None
    if ec is None:
        return StrikeIVInput(rv_forecast, expiry, (), None, IV_SOURCE_LIVE_STRIKES,
                             unavailable_reason=f"no stored snapshot for {expiry} in the decision window")
    src = f"{IV_SOURCE_LIVE_STRIKES}, snapshot {ec.snapshot_id}"
    why = None
    if ec.captured_ts_ist is None:
        why = f"snapshot {ec.snapshot_id} has no capture timestamp: look-ahead cannot be excluded"
    elif (ec.captured_ts_ist - decision_ts).total_seconds() > max_quote_age_s:
        why = (f"snapshot {ec.snapshot_id} captured {(ec.captured_ts_ist - decision_ts).total_seconds():.0f}s after "
               f"the decision (> {max_quote_age_s}s): look-ahead")
    return StrikeIVInput(rv_forecast, expiry, _iv_tuple(ec.rows), ec.captured_ts_ist, src,
                         snapshot_id=ec.snapshot_id, unavailable_reason=why,
                         # v5 (A17): the T the snapshot IVs were solved with
                         # (chain_snapshot.dte_eff) at the instant they were
                         # solved for (data_ts_ist, as quant/pipeline uses)
                         t_used_years=ec.T_years, clock_as_of=ec.data_ts_ist)


def daily_strike_ivs(bhav_adapter, session_date: dt.date, expiry: Optional[dt.date], sessions: Sequence[dt.date],
                     rv_forecast: ForecastInput, *, target_abs_delta: float, max_abs_delta_deviation: float):
    """Version 4: the short-strike IVs from the PREVIOUS session's traded
    closes for `expiry` (the daily tier's existing point-in-time convention
    for IV, as daily_atm_iv: the decision day's own closes would be
    look-ahead).

    Measured at that session's OWN target-|delta| wings, exactly as the daily
    ATM IV is measured at that session's own forward: the template's short
    rule (select.nearest_otm_short — OTM, traded, |delta| nearest
    `target_abs_delta`, within `max_abs_delta_deviation`) is applied to the
    previous session's chain.  The strikes selected on D's closes are NOT
    looked up there: after a large overnight move their moneyness on D−1 is
    different (a D-16-delta put can be a 2-delta put on D−1), and the measure
    would no longer be the IV of 16-delta wings.  No such wing on D−1 (or one
    outside the tolerance) → unavailable, never ATM."""
    from .evaluate import STRIKE_BASIS_IV_SESSION_WINGS, StrikeIVInput
    from .select import nearest_otm_short

    def un(exp, why, **kw):
        return StrikeIVInput(rv_forecast, exp, (), None, IV_SOURCE_DAILY_STRIKES, unavailable_reason=why,
                             strike_basis=STRIKE_BASIS_IV_SESSION_WINGS, **kw)

    if expiry is None:
        return un(None, "no selected expiry")
    prior = [s for s in sessions if s < session_date]
    if not prior:
        return un(expiry, "no previous session in the bhavcopy")
    prev = max(prior)
    if expiry not in bhav_adapter.listed_expiries(prev):
        return un(expiry, f"expiry {expiry} not listed on the previous session {prev}")
    spot, _, _ = bhav_adapter._underlying(prev)
    ec = bhav_adapter.expiry_chain(prev, expiry, spot)
    measured, why = [], []
    detail = [("iv_session", prev.isoformat()), ("forward", ec.forward)]
    for role, ot in (("short_put", "PE"), ("short_call", "CE")):
        row, dev, _ = nearest_otm_short(ec.rows, ot, spot, ec.forward, target_abs_delta, require_daily_price=True)
        if row is None:
            why.append(f"{role}: no traded OTM {ot} with a computable delta on the IV session {prev}")
            continue
        detail.append((f"{role}_iv_session_delta", row.delta))
        if dev > max_abs_delta_deviation + 1e-9:
            why.append(f"{role}: nearest OTM {ot} {row.strike:g} on the IV session {prev} has |delta| "
                       f"{abs(row.delta):.4f}, {dev:.4f} from {target_abs_delta} (max {max_abs_delta_deviation})")
            continue
        measured.append((role, float(row.strike), ot))
    return StrikeIVInput(rv_forecast, expiry, _iv_tuple(r for r in ec.rows if r.traded), ec.captured_ts_ist,
                         f"{IV_SOURCE_DAILY_STRIKES}, session {prev}",
                         unavailable_reason="; ".join(why) or None, detail=tuple(detail),
                         strike_basis=STRIKE_BASIS_IV_SESSION_WINGS, measured_strikes=tuple(measured),
                         # v5 (A17): the IV session's own T (15:30 close, f = 0)
                         t_used_years=ec.T_years, clock_as_of=ec.captured_ts_ist)


def adx15_input(reading) -> FeatureInput:
    if reading.available:
        return FeatureInput(reading.value, reading.as_of, source=reading.source)
    return FeatureInput(None, reading.as_of, source=reading.source or "forecast.bars", unavailable_reason=
                        f"ADX(14) on 15-min bars unavailable: {reading.reason}")


ADX_BHAVCOPY_REASON = ("ADX(14) on 15-min bars unavailable: no intraday bars exist for the bhavcopy era "
                       "(TIER_B_DAILY)")


def unbuilt_forecast_input(model, decision_ts: dt.datetime) -> ForecastInput:
    """The legacy S4 input of a model without a matching CALIBRATED/REJECTED
    registry row: unavailable with the model's own reason (unchanged since S4)."""
    r = model.predict()
    return ForecastInput(r.value, r.calibrated, r.as_of, model_id=r.model_ref, source="forecast.registry",
                         unavailable_reason=r.reason if (r.value is None or not r.calibrated) else None)


# ── S7: stress / touch / EV gate inputs and 15-min readings ──────────────────

S7_SOURCE = "forecast.registry"


def s7_forecast_input(res) -> ForecastInput:
    """ForecastInput of an S7 result: the value ONLY when available (CALIBRATED
    and authorised), else None with the reason — the RV convention, so a gate
    metric never records a number the gate may not use."""
    ok = bool(getattr(res, "available", False))
    return ForecastInput(res.value if ok else None, bool(res.calibrated) and ok, res.as_of, model_id=res.model_ref,
                         source=S7_SOURCE, unavailable_reason=None if ok else res.reason)


def sigma_from_rv_input(rvf: Optional[ForecastInput]) -> tuple[Optional[float], Optional[str]]:
    """(σ_fc decimal annualised, None) from the AUTHORISED RV-forecast gate input
    (vol points), else (None, why).  The same forecast / authorisation / look-
    ahead checks as the iv_premium gate, so every S7 model sees one σ_fc."""
    if rvf is None:
        return None, "RV forecast unavailable: no forecaster"
    if rvf.unavailable_reason:
        return None, rvf.unavailable_reason
    if rvf.value is None or not math.isfinite(float(rvf.value)) or float(rvf.value) <= 0:
        return None, f"RV forecast value {rvf.value!r} is not a positive vol"
    if not rvf.calibrated:
        return None, "RV forecast not authorised"
    return float(rvf.value) / 100.0, None


class RVContext:
    """The RV forecaster, daily bars and registry authorisation row of one
    engine — exactly what _GateInputsMixin loads — for callers without a
    provider (the paper mark job's readings)."""

    def __init__(self, engine, db, *, symbol: str = "NIFTY", parts=None):
        if parts is not None:
            self.prim, self.bars, self.auth_row, self.min_oos = parts
            return
        from sqlalchemy import inspect
        from backend.forecast import registry as FR
        from backend.forecast.rv import forecasters_from_rules_toml, load_daily_bars
        from .registry import load_model_config
        cfg = load_model_config()["forecasters"]
        fcs = forecasters_from_rules_toml()
        self.prim = fcs[cfg["IV_PREMIUM"]["primary_model"]]
        self.min_oos = int(cfg["IV_PREMIUM"]["min_oos_obs_before_decision"])
        self.bars = load_daily_bars(engine, symbol)
        self.auth_row = (FR.latest(db, self.prim.model_id, self.prim.version, self.prim.hash)
                         if (db is not None and inspect(engine).has_table("forecast_model_registry")) else None)

    def forecast_input(self, session_date: dt.date, as_of: dt.datetime, expiry: dt.date,
                       sessions: Sequence[dt.date]) -> ForecastInput:
        """The authorised RV forecast (vol points) from bars < session_date over
        h = sessions in [session_date, E]; unavailable with the reason otherwise."""
        from backend.forecast import registry as FR
        h, hdesc = holding_horizon_sessions(session_date, expiry, sessions)
        if not h:
            return ForecastInput(None, False, as_of, model_id=self.prim.model_id, source="rv",
                                 unavailable_reason=f"holding horizon unavailable: {hdesc}")
        fc = self.prim.forecast(self.bars, session_date, h)
        auth = FR.authorise_point_forecast(self.auth_row, session_date, self.min_oos)
        return rv_forecast_input(as_of, fc, auth, horizon_desc=hdesc)


class S7Inputs:
    """Builds the gate-11/12/14 inputs and the 15-min emergency readings of ONE
    engine / rule template from the forecast/registry adapters.

    `models` = (StressTransitionModel, TouchProbabilityModel, ExpectedValueModel)
    adapters (the provider's `unbuilt` triple).  The registry lookup is done
    once per adapter and instance (rows are append-only; a provider lives for
    one run / one job tick).  Every failure inside a model is caught and
    reported as an unavailable input: nothing here raises into a gate or job."""

    def __init__(self, engine, db, template, models, *, symbol: str = "NIFTY", rv: Optional[RVContext] = None,
                 cost_schedule=None):
        from backend.forecast.s7_contracts import ResearchData
        self.engine, self.db, self.T, self.symbol = engine, db, template, symbol
        self.stress, self.touch, self.ev = models
        self.rv = rv
        self.sched = cost_schedule
        self.data = ResearchData(engine, symbol)
        self._rows: dict[str, Any] = {}

    # registry -------------------------------------------------------------------
    def row(self, model):
        """The adapter's identity-matching registry row (None → legacy input)."""
        key = model.model_id
        if key not in self._rows:
            try:
                self._rows[key] = model.matching_row(self.data, self.db)
            except Exception as exc:                          # never into a gate
                log_warning(f"{key}: registry lookup failed: {exc}")
                self._rows[key] = None
        return self._rows[key]

    def _blocked(self, model, session_date: dt.date, dts: dt.datetime, *, ev: bool = False):
        """The registry-decided unavailable result when the matching row is not
        CALIBRATED (checked BEFORE any prerequisite: the model is not usable
        whatever the inputs), else None."""
        from backend.forecast.s7_contracts import authorise_calibrated
        row = self.row(model)
        if row is None or row.status == "CALIBRATED":
            return None
        return model._not_calibrated(row, authorise_calibrated(row, session_date), dts)

    def statuses(self) -> dict:
        out = {}
        for m in (self.stress, self.touch, self.ev):
            r = self.row(m)
            out[m.model_id] = {"registry_id": r.id if r else None, "status": r.status if r else "not registered",
                               "config_hash": r.config_hash if r else None,
                               "built_model_error": getattr(m, "_built_error", None)}
        return out

    # gate 11 --------------------------------------------------------------------
    def stress_input(self, session_date: dt.date, dts: dt.datetime, *, decision_reading: Optional[dict] = None,
                     as_of: Optional[dt.datetime] = None):
        """(ForecastInput for gate 11, PointInTimeProbability or None)."""
        if self.row(self.stress) is None:
            return unbuilt_forecast_input(self.stress, dts), None
        res = self.stress.forecast(self.data, session_date, as_of or dts, template=self.T,
                                   decision_reading=decision_reading, db=self.db)
        return s7_forecast_input(res), res

    # gate 12 --------------------------------------------------------------------
    def touch_input(self, session_date: dt.date, dts: dt.datetime, candidate, rvf: Optional[ForecastInput],
                    sessions: Sequence[dt.date]):
        """(ForecastInput for gate 12, PointInTimeProbability or None).  Needs the
        selected candidate's short strikes (prerequisite: strikes gate) and σ_fc."""
        from backend.forecast.s7_contracts import unavailable
        if self.row(self.touch) is None:
            return unbuilt_forecast_input(self.touch, dts), None
        row = self.row(self.touch)
        blocked = self._blocked(self.touch, session_date, dts)
        if blocked is not None:
            return s7_forecast_input(blocked), blocked

        def un(why):
            r = unavailable(self.touch.contract, row.config_hash, f"{self.touch.model_id}: {why}", dts)
            return s7_forecast_input(r), r

        if candidate is None or not getattr(candidate, "selected", False):
            return un("no selected structure (strikes gate)")
        sp, sc = candidate.legs.get("short_put"), candidate.legs.get("short_call")
        if sp is None or sc is None or candidate.spot is None:
            return un("no short strikes / spot on the candidate")
        sigma, why = sigma_from_rv_input(rvf)
        if sigma is None:
            return un(f"σ_fc unavailable: {why}")
        res = self.touch.forecast(self.data, session_date, dts, spot=float(candidate.spot), short_put=float(sp.strike),
                                  short_call=float(sc.strike), sigma_fc=sigma, expiry=candidate.expiry,
                                  sessions=sessions, db=self.db)
        return s7_forecast_input(res), res

    # gate 14 --------------------------------------------------------------------
    def ev_input(self, session_date: dt.date, dts: dt.datetime, candidate, rvf: Optional[ForecastInput],
                 sessions: Sequence[dt.date], stress_res, *, lot_size: Optional[int], multiplier: float = 1.0,
                 daily: bool = False):
        """(ForecastInput for gate 14 in INR per lot, EVResult or None).  Needs the
        selected candidate's legs and gross credit (prerequisite: net_credit),
        lots = 1, the dated cost schedule, the AVAILABLE stress probability and
        the CALIBRATED touch model's deployed fit at the decision session."""
        from backend.forecast.s7_contracts import unavailable
        if self.row(self.ev) is None:
            return unbuilt_forecast_input(self.ev, dts), None
        row = self.row(self.ev)
        blocked = self._blocked(self.ev, session_date, dts, ev=True)
        if blocked is not None:
            return s7_forecast_input(blocked), blocked

        def un(why):
            r = unavailable(self.ev.contract, row.config_hash, f"{self.ev.model_id}: {why}", dts, ev=True)
            return s7_forecast_input(r), r

        if candidate is None or not getattr(candidate, "selected", False):
            return un("no selected structure (net_credit gate)")
        if stress_res is None or not getattr(stress_res, "available", False):
            why = getattr(stress_res, "reason", None) or "no stress input"
            return un(f"stress probability unavailable: {why}")
        trow = self.row(self.touch)
        if trow is None or trow.status != "CALIBRATED":
            return un(f"touch model not CALIBRATED ({trow.status if trow else 'not registered'}): no recalibration "
                      f"layer for the on-path touch reading")
        sigma, why = sigma_from_rv_input(rvf)
        if sigma is None:
            return un(f"σ_fc unavailable: {why}")
        if not lot_size:
            return un("lot size unknown")
        try:
            inputs = self.ev_inputs(session_date, dts, candidate, sigma, sessions, stress_res, lot_size=int(lot_size),
                                    multiplier=float(multiplier or 1.0), daily=daily)
            art = self.touch.artefact(self.data, session_date)
        except Exception as exc:
            return un(f"{type(exc).__name__}: {exc}")
        res = self.ev.forecast(self.data, inputs, touch_artefact=art, db=self.db)
        return s7_forecast_input(res), res

    def ev_inputs(self, session_date: dt.date, dts: dt.datetime, candidate, sigma_fc: float,
                  sessions: Sequence[dt.date], stress_res, *, lot_size: int, multiplier: float, daily: bool):
        """s7_contracts.EVInputs from the selected candidate (lots = 1 basis).
        Live: the legs' executable prices (sell bid / buy ask) and snapshot IVs;
        daily: traded closes less the R1 haircut (pre-registration §3.2)."""
        from backend.forecast import ev_path as EP
        from backend.forecast.s7_contracts import EVInputs
        from backend.quant import pricing
        from . import costs_dated as C
        from .exits import last_session_before_expiry
        if self.sched is None:
            self.sched = C.load_schedule()
        ss = sorted(set(sessions))
        if not ss or ss[-1] < candidate.expiry:
            raise ValueError(f"session list ends at {ss[-1] if ss else None}, before the expiry {candidate.expiry}: "
                             "the time-exit session is not known")
        E, _src = last_session_before_expiry(candidate.expiry, ss)
        closes, ivs, strikes, ots = {}, {}, {}, {}
        for role in EP.ROLES:
            leg = candidate.legs.get(role)
            if leg is None:
                raise ValueError(f"leg {role} missing from the candidate")
            if leg.price is None or not (float(leg.price) >= 0):
                raise ValueError(f"leg {role}: no executable price")
            if leg.iv is None or not (float(leg.iv) > 0):
                raise ValueError(f"leg {role}: no entry IV")
            closes[role], ivs[role], strikes[role], ots[role] = float(leg.price), float(leg.iv), float(leg.strike), leg.opt_type
        entry = EP.entry_prices_daily(closes) if daily else dict(closes)
        credit, max_loss = EP.condor_credit_and_max_loss(entry, strikes)
        if credit <= 0:
            raise ValueError(f"non-positive gross credit {credit:.3f} pts")
        legs = {r: {"strike": strikes[r], "opt_type": ots[r], "entry_price": entry[r], "iv": ivs[r]} for r in EP.ROLES}
        through = tuple(s for s in ss if s <= candidate.expiry)
        return EVInputs(session_date, dts, candidate.expiry, E, through, float(candidate.spot), legs, float(credit),
                        float(max_loss), int(lot_size), float(multiplier), float(sigma_fc), stress_res, None, self.sched,
                        self.T.exits, float(pricing.resolve_rate(None)), float(pricing.default_dividend_yield()),
                        float(pricing.default_weekend_weight()))

    # 15-min readings (rules/exits.ForecastReading) -------------------------------
    def readings(self, mark_ts: dt.datetime, *, spot: Optional[float], short_put: float, short_call: float,
                 expiry: dt.date, sessions: Sequence[dt.date]):
        """(stress reading, touch reading) at `mark_ts` for an open position, or
        None for a model without a matching registry row (legacy: no reading).
        The stress reading is the daily-resolution model at pit_cut(mark_ts);
        the touch reading uses the mark's spot, τ from the mark instant and the
        reading session's own authorised RV forecast (pre-registration §2.6).
        Unavailable → a reading with value None (exits.py: "emergency check
        unavailable", never an exit)."""
        d = mark_ts.astimezone(IST).date()
        stress = touch = None
        if self.row(self.stress) is not None:
            try:
                stress = self.stress.forecast(self.data, d, mark_ts, template=self.T, db=self.db).to_reading()
            except Exception as exc:                          # pragma: no cover - adapter already guards
                log_warning(f"stress reading failed at {mark_ts}: {exc}")
        if self.row(self.touch) is not None:
            try:
                rvf = self.rv.forecast_input(d, mark_ts, expiry, sessions) if self.rv is not None else None
                sigma, why = sigma_from_rv_input(rvf)
                if sigma is None or spot is None:
                    from backend.forecast.s7_contracts import unavailable
                    row = self.row(self.touch)
                    touch = unavailable(self.touch.contract, row.config_hash,
                                        f"{self.touch.model_id}: " + (f"σ_fc unavailable: {why}" if sigma is None
                                                                      else "no spot on the mark"), mark_ts).to_reading()
                else:
                    touch = self.touch.forecast(self.data, d, mark_ts, spot=float(spot), short_put=float(short_put),
                                                short_call=float(short_call), sigma_fc=sigma, expiry=expiry,
                                                sessions=sessions, db=self.db).to_reading()
            except Exception as exc:                          # pragma: no cover - adapter already guards
                log_warning(f"touch reading failed at {mark_ts}: {exc}")
        return stress, touch


def log_warning(msg: str) -> None:
    import logging
    logging.getLogger(__name__).warning("%s", msg)


__all__ = ["IVObservation", "atm_iv_from_rows", "live_atm_iv", "daily_atm_iv", "holding_horizon_sessions",
           "iv_premium_input", "rv_forecast_input", "return_date_index", "session_units_to_settlement",
           "expiry_horizon_sessions", "return_index_consistency", "live_strike_ivs", "daily_strike_ivs", "adx15_input",
           "unbuilt_forecast_input", "s7_forecast_input", "sigma_from_rv_input", "RVContext", "S7Inputs", "S7_SOURCE",
           "ADX_BHAVCOPY_REASON", "ATM_MAX_DIST_FRAC"]
