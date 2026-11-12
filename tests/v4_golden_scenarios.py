"""
tests/v4_golden_scenarios.py — fixed evaluator scenarios whose version-1/2/3
results were STORED (tests/fixtures/rules_v1_v3_eval_golden.json) with the
code as it was BEFORE version 4 (the short-strike IV measure, A16) was added.

tests/test_rules_v4.py re-evaluates every scenario for every version-1/2/3
rule (primaries, ablations, DAILYRESEARCH) with the current code and requires
the result — status, first failed gate, every gate state, reason and metric —
to be identical to the stored one.  Only pre-version-4 APIs are used here, so
the file could produce the golden before the change.

Regenerate ONLY if a change to v1-v3 behaviour is intended (it never is: a
registered version is immutable):
    python -m tests.v4_golden_scenarios --write
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

import pytz

from backend.rules import registry
from backend.rules.evaluate import (
    Candidate, EvaluationInputs, EventWindowInput, FeatureInput, ForecastInput, LegQuote, evaluate_session,
)
from backend.rules.select import ChainQuote, ExpiryChain, SessionChain, SOURCE_LIVE, TIER_LIVE

IST = pytz.timezone("Asia/Kolkata")
SESSION = dt.date(2026, 11, 6)
EXPIRY = dt.date(2026, 11, 20)
LISTED = (dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24))
SPOT = 25_000.0
GOLDEN = Path(__file__).resolve().parent / "fixtures" / "rules_v1_v3_eval_golden.json"
VERSIONS = (1, 2, 3)


def _at(dts: dt.datetime, s: float) -> dt.datetime:
    return dts + dt.timedelta(seconds=s)


def _fc(v, dts, reason=None):
    return ForecastInput(v, True, _at(dts, -60), model_id="golden", source="golden", unavailable_reason=reason)


def _rows(iv_wings: bool):
    """Live rows on a 50-pt grid with stored deltas and IVs (skewed put wing)."""
    rows = []
    for k in range(23_500, 26_551, 50):
        k = float(k)
        for ot in ("PE", "CE"):
            if ot == "PE":
                d = {24_300.0: -0.140, 24_350.0: -0.158, 24_400.0: -0.185}.get(k, -0.02 if k < SPOT else -0.6)
                iv = 0.13 + (SPOT - k) / SPOT * 0.8 if iv_wings else None
            else:
                d = {25_600.0: 0.180, 25_650.0: 0.162, 25_700.0: 0.137}.get(k, 0.02 if k > SPOT else 0.6)
                iv = 0.125 + (k - SPOT) / SPOT * 0.2 if iv_wings else None
            sh = k in (24_350.0, 25_650.0)
            rows.append(ChainQuote(k, ot, delta=d, gamma=0.0001, vega=5.0, theta=-3.0, iv=iv,
                                   bid=40.0 if sh else 15.0, ask=40.5 if sh else 15.4, bid_qty=650, ask_qty=650))
    return tuple(rows)


def _chain(dts, *, iv_wings=True, rows=None):
    rows = rows if rows is not None else _rows(iv_wings)
    return SessionChain(SOURCE_LIVE, TIER_LIVE, SESSION, LISTED, "golden",
                        {EXPIRY: ExpiryChain(EXPIRY, rows, forward=25_010.0, snapshot_id=7,
                                             captured_ts_ist=_at(dts, 20), data_ts_ist=_at(dts, 20),
                                             fetched_ts_ist=_at(dts, 40))},
                        spot=SPOT, spot_source="golden", as_of=dts)


def _candidate():
    return Candidate(EXPIRY, (
        LegQuote("sell", "PE", 24_350.0, bid=40.0, ask=41.0, delta=-0.158, bid_qty=650, ask_qty=650),
        LegQuote("buy", "PE", 24_100.0, bid=15.0, ask=15.6, delta=-0.07, bid_qty=650, ask_qty=650),
        LegQuote("sell", "CE", 25_650.0, bid=38.0, ask=39.0, delta=0.162, bid_qty=650, ask_qty=650),
        LegQuote("buy", "CE", 25_900.0, bid=12.0, ask=12.5, delta=0.06, bid_qty=650, ask_qty=650)), 400.0)


def _base(dts, **over) -> EvaluationInputs:
    b = dict(session_date=SESSION, decision_ts_ist=dts, open_positions_this_variant=0, data_tier=TIER_LIVE,
             data_ts_ist=_at(dts, 20), fetched_ts_ist=_at(dts, 40), listed_expiries=LISTED,
             listed_strikes=tuple(float(k) for k in range(23_500, 26_551, 50)), contract_strike_step=50.0,
             lot_size=65, spot_at_decision=SPOT, equity_inr=200_000.0, open_risk_inr=0.0,
             chain=_chain(dts), est_round_trip_costs_inr_per_lot=400.0,
             iv_minus_forecast_rv_volpts=_fc(1.5, dts),
             adx15=FeatureInput(18.0, _at(dts, -900), "golden"),
             stress_prob=_fc(0.1, dts), touch_prob=_fc(0.2, dts), ev_net_inr=_fc(100.0, dts),
             events=EventWindowInput(True, (), "golden"))
    b.update(over)
    return EvaluationInputs(**b)


def scenarios(dts):
    """name -> EvaluationInputs at the decision instant `dts`."""
    far = {24_300.0: -0.10, 24_350.0: -0.25, 24_400.0: -0.30}      # no put within 0.16 ± 0.03
    bad_put = tuple(dataclasses.replace(r, delta=far[r.strike]) if (r.opt_type == "PE" and r.strike in far) else r
                    for r in _rows(True))
    return {
        "chain_selected_all_pass": _base(dts),
        "supplied_candidate": _base(dts, candidate=_candidate()),
        "iv_premium_low_0_25": _base(dts, iv_minus_forecast_rv_volpts=_fc(0.25, dts)),
        "iv_premium_negative": _base(dts, iv_minus_forecast_rv_volpts=_fc(-1.56276, dts)),
        "iv_premium_unavailable": _base(dts, iv_minus_forecast_rv_volpts=_fc(None, dts, "ATM IV unavailable: x")),
        "iv_premium_missing": _base(dts, iv_minus_forecast_rv_volpts=None),
        "strikes_fail": _base(dts, chain=_chain(dts, rows=bad_put)),
        "strikes_fail_iv_low": _base(dts, chain=_chain(dts, rows=bad_put),
                                     iv_minus_forecast_rv_volpts=_fc(-2.0, dts)),
        "no_iv_in_chain": _base(dts, chain=_chain(dts, iv_wings=False)),
        "dte_fail": _base(dts, listed_expiries=(dt.date(2026, 11, 10),)),
        "missing_data": EvaluationInputs(session_date=SESSION, decision_ts_ist=dts, open_positions_this_variant=0,
                                         data_tier=TIER_LIVE, listed_expiries=None,
                                         missing_data_reason="golden: no snapshot"),
        "already_open": _base(dts, open_positions_this_variant=1),
    }


def _decision(rv) -> dt.datetime:
    h, m, s = (int(x) for x in rv.template.entry.decision_time.split(":"))
    return IST.localize(dt.datetime.combine(SESSION, dt.time(h, m, s)))


def rules(versions=VERSIONS):
    return [r for r in registry.ALL_RULE_VERSIONS if r.version in versions]


def digest(res) -> dict:
    """Readable summary + sha256 of the complete result (every gate, reason, metric)."""
    full = json.dumps(res.to_dict(), default=str, sort_keys=True, separators=(",", ":"))
    return {"status": res.status.value, "first_failed_gate": res.first_failed_gate,
            "gates": {g.gate: g.state for g in res.gates}, "content_hash": res.content_hash,
            "sha256": hashlib.sha256(full.encode()).hexdigest()}


def evaluate_all(versions=VERSIONS) -> dict:
    out = {}
    for rv in rules(versions):
        for name, inp in scenarios(_decision(rv)).items():
            out[f"{rv.rule_id}@{rv.version}/{name}"] = digest(evaluate_session(rv, inp))
    return out


if __name__ == "__main__":
    if "--write" in sys.argv:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(evaluate_all(), sort_keys=True, indent=1) + "\n")
        print(f"wrote {GOLDEN}")
