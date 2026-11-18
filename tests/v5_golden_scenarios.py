"""
tests/v5_golden_scenarios.py — fixed evaluator scenarios whose version-1..4
results were STORED (tests/fixtures/rules_v1_v4_eval_golden.json) with the
code as it was BEFORE version 5 (session-matched IV clock, stress / touch / EV
gates removed — A17) was added.

tests/test_rules_v5.py re-evaluates every scenario for every version-1..4 rule
(primaries, ablations, DAILYRESEARCH) with the current code and requires the
result — status, first failed gate, every gate state, reason and metric — to
be identical to the stored one.  The scenarios are those of
tests/v4_golden_scenarios.py, each also run with a version-4 short-strike IV
input (StrikeIVInput, a pre-version-5 API), so version 4's gate 9 is exercised.

Regenerate ONLY if a change to v1-v4 behaviour is intended (it never is: a
registered version is immutable):
    python -m tests.v5_golden_scenarios --write
"""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

from backend.rules.evaluate import StrikeIVInput, evaluate_session
from tests import v4_golden_scenarios as G

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "rules_v1_v4_eval_golden.json"
VERSIONS = (1, 2, 3, 4)


def _strike_ivs(dts, inp):
    ch = inp.chain
    ec = ch.chains.get(G.EXPIRY) if ch is not None else None
    rows = ec.rows if ec is not None else ()
    return StrikeIVInput(G._fc(12.0, dts), G.EXPIRY, tuple((float(r.strike), r.opt_type, r.iv) for r in rows
                                                          if r.iv is not None),
                         G._at(dts, 20), "golden_strike_iv", snapshot_id=7)


def scenarios(dts):
    out = {}
    for name, inp in G.scenarios(dts).items():
        out[name] = inp
        if inp.chain is not None:
            out[name + "+strike_iv"] = dataclasses.replace(inp, iv_premium_short_strikes=_strike_ivs(dts, inp))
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
