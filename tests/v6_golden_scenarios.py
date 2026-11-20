"""
tests/v6_golden_scenarios.py — fixed evaluator scenarios whose VERSION-5
results were STORED (tests/fixtures/rules_v5_eval_golden.json) with the code
as it was BEFORE version 6 (the I6 decision-lag bound split from the
staleness bound, data_quality.max_decision_lag_s — A18) was added.

tests/test_rules_v6.py re-evaluates every scenario for every version-5 rule
(primaries, NOADX15 ablations, DAILYRESEARCH) with the current code and
requires the result — status, first failed gate, every gate state, reason and
metric — to be identical to the stored one.  The scenarios are those of
tests/v5_golden_scenarios.py plus quote-timing variants (first quotes stamped
-5 / +20 / +60 / +61 / +120 / +180 / +181 / +240 s after the decision, a
61 s stale fetch, a late short-strike IV as_of), so the decision-lag and
staleness checks are exercised.  Only pre-version-6 APIs are used here, so the
file produced the golden before the change.

Regenerate ONLY if a change to v5 behaviour is intended (it never is: a
registered version is immutable):
    python -m tests.v6_golden_scenarios --write
"""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

from backend.rules.evaluate import StrikeIVInput, evaluate_session
from backend.rules.select import ExpiryChain, SessionChain
from tests import v4_golden_scenarios as G
from tests import v5_golden_scenarios as G5

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "rules_v5_eval_golden.json"
VERSIONS = (5,)
LAGS_S = (-5, 20, 60, 61, 120, 180, 181, 240)


def timed_inputs(dts, lag_s: float, *, age_s: float = 20.0, strike_iv_lag_s=None):
    """The all-pass scenario with the decision snapshot (captured and data
    stamps) and the inputs' data_ts at decision + lag_s, fetched age_s later."""
    base = G._base(dts)
    ch = base.chain
    ec = ch.chains[G.EXPIRY]
    ec2 = dataclasses.replace(ec, captured_ts_ist=G._at(dts, lag_s), data_ts_ist=G._at(dts, lag_s),
                              fetched_ts_ist=G._at(dts, lag_s + age_s))
    ch2 = dataclasses.replace(ch, chains={G.EXPIRY: ec2})
    s_lag = lag_s if strike_iv_lag_s is None else strike_iv_lag_s
    siv = StrikeIVInput(G._fc(12.0, dts), G.EXPIRY,
                        tuple((float(r.strike), r.opt_type, r.iv) for r in ec2.rows if r.iv is not None),
                        G._at(dts, s_lag), "golden_strike_iv", snapshot_id=ec2.snapshot_id)
    return dataclasses.replace(base, chain=ch2, data_ts_ist=G._at(dts, lag_s),
                               fetched_ts_ist=G._at(dts, lag_s + age_s), iv_premium_short_strikes=siv)


def scenarios(dts):
    out = dict(G5.scenarios(dts))
    for lag in LAGS_S:
        out[f"lag_{lag:+d}s"] = timed_inputs(dts, lag)
    out["lag_+20s_stale_61s"] = timed_inputs(dts, 20, age_s=61)
    out["lag_+120s_stale_61s"] = timed_inputs(dts, 120, age_s=61)
    out["lag_+20s_strike_iv_+120s"] = timed_inputs(dts, 20, strike_iv_lag_s=120)
    return out


def evaluate_all(versions=VERSIONS) -> dict:
    out = {}
    for rv in G.rules(versions):
        for name, inp in scenarios(G._decision(rv)).items():
            out[f"{rv.rule_id}@{rv.version}/{name}"] = G.digest(evaluate_session(rv, inp))
    return out


if __name__ == "__main__":
    if "--write" in sys.argv:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(evaluate_all(), sort_keys=True, indent=1) + "\n")
        print(f"wrote {GOLDEN}")
