"""
tests/test_risk_profile.py — numeric undefined-risk detection (spec §3.D).

Covers
  • quant/risk_profile.classify_structure on every builder in strategies.py,
    short/long straddles and strangles, ratio spreads, naked legs, calendars
    and a custom 3-leg structure
  • the registry builders: max_loss / max_profit / breakevens identical to the
    pre-classifier ±50 % payoff scan for every defined-risk structure
  • recommender hard gate reads max_loss_kind, never the name
  • strategy_scorer eligibility comes from the payoff (short_strangle never)
  • backtest sizing uses the numeric max loss
  • /api/strategy/score and /api/recommend carry risk_profile on every ticket
"""
from __future__ import annotations
import datetime as dt
import math
import types
from itertools import count

import numpy as np
import pytest

from backend.quant.risk_profile import (
    classify_structure, terminal_payoff, sizing_max_loss, RiskProfile,
    MAX_LOSS_KINDS, CATEGORIES,
)
from backend.quant.strategies import (
    ALL_BUILDERS, Leg, StrategyCandidate, risk_profile_of, _terminal_pnl,
    build_iron_fly, build_iron_condor, build_jade_lizard,
    build_long_straddle, build_long_strangle, build_bull_put_spread,
)
from backend.quant.enumerator import enumerate_candidates, candidate_to_dict, EvaluatedCandidate
from backend.quant.recommender import build_recommendation, _gate
from backend.quant.strategy_scorer import score_strategies, structure_risk_profile, STRUCTURE_TEMPLATES

from tests.test_m4 import _snap, _standard_chain, _mock_cfg, _row


# ── helpers ────────────────────────────────────────────────────────────────────

def L(strike, opt_type, action, qty=1, expiry=None):
    d = {"strike": strike, "opt_type": opt_type, "action": action, "qty": qty}
    if expiry:
        d["expiry"] = expiry
    return d


SPOT = 24000.0

STRUCTURES = {
    # name: (legs, net_credit, expected kind, expected category)
    "iron_fly":        ([L(24000, "CE", "sell"), L(24000, "PE", "sell"),
                         L(25450, "CE", "buy"),  L(22550, "PE", "buy")], 400.0,
                        "defined", "short_gamma"),
    "iron_fly_uneven": ([L(24050, "CE", "sell"), L(24050, "PE", "sell"),
                         L(25450, "CE", "buy"),  L(22600, "PE", "buy")], 400.0,
                        "defined", "short_gamma"),
    "iron_condor":     ([L(24500, "CE", "sell"), L(25200, "CE", "buy"),
                         L(23500, "PE", "sell"), L(22800, "PE", "buy")], 150.0,
                        "defined", "short_gamma"),
    "bull_put_spread": ([L(23750, "PE", "sell"), L(23300, "PE", "buy")], 60.0,
                        "defined", "directional_credit"),
    "bear_call_spread":([L(24250, "CE", "sell"), L(24700, "CE", "buy")], 60.0,
                        "defined", "directional_credit"),
    "bull_call_spread":([L(24250, "CE", "buy"),  L(24700, "CE", "sell")], -200.0,
                        "defined", "directional_debit"),
    "bear_put_spread": ([L(23750, "PE", "buy"),  L(23300, "PE", "sell")], -200.0,
                        "defined", "directional_debit"),
    "jade_lizard":     ([L(23300, "PE", "sell"), L(24700, "CE", "sell"), L(25450, "CE", "buy")], 180.0,
                        "unlimited_downside", "directional_credit"),
    "short_straddle":  ([L(24000, "CE", "sell"), L(24000, "PE", "sell")], 600.0,
                        "unlimited_both", "short_gamma"),
    "short_strangle":  ([L(24700, "CE", "sell"), L(23300, "PE", "sell")], 200.0,
                        "unlimited_both", "short_gamma"),
    "long_straddle":   ([L(24000, "CE", "buy"),  L(24000, "PE", "buy")], -600.0,
                        "defined", "long_gamma"),
    "long_strangle":   ([L(24700, "CE", "buy"),  L(23300, "PE", "buy")], -200.0,
                        "defined", "long_gamma"),
    "naked_call":      ([L(24700, "CE", "sell")], 100.0, "unlimited_upside", "directional_credit"),
    "naked_put":       ([L(23300, "PE", "sell")], 100.0, "unlimited_downside", "directional_credit"),
    "call_ratio_1x2":  ([L(24250, "CE", "buy"), L(24700, "CE", "sell", 2)], 20.0,
                        "unlimited_upside", "directional_credit"),
    "put_ratio_1x2":   ([L(23750, "PE", "buy"), L(23300, "PE", "sell", 2)], 20.0,
                        "unlimited_downside", "directional_credit"),
    "long_butterfly":  ([L(23500, "CE", "buy"), L(24000, "CE", "sell", 2), L(24500, "CE", "buy")], -120.0,
                        "defined", "short_gamma"),
    "reverse_condor":  ([L(24500, "CE", "buy"), L(25200, "CE", "sell"),
                         L(23500, "PE", "buy"), L(22800, "PE", "sell")], -150.0,
                        "defined", "long_gamma"),
}


# ── classifier: structure by structure ────────────────────────────────────────

class TestClassifier:

    @pytest.mark.parametrize("name", list(STRUCTURES))
    def test_kind_and_category(self, name):
        legs, credit, kind, cat = STRUCTURES[name]
        rp = classify_structure(legs, credit, spot=SPOT)
        assert rp.max_loss_kind == kind, f"{name}: {rp.max_loss_kind}"
        assert rp.category == cat, f"{name}: {rp.category}"
        assert rp.is_defined_risk == (kind == "defined")
        assert rp.max_loss_kind in MAX_LOSS_KINDS
        assert rp.category in CATEGORIES

    @pytest.mark.parametrize("name", list(STRUCTURES))
    def test_contractual_and_theoretical_consistency(self, name):
        legs, credit, kind, _ = STRUCTURES[name]
        rp = classify_structure(legs, credit, spot=SPOT)
        if kind == "defined":
            assert rp.contractual_max_loss is not None
            assert rp.theoretical_max_loss == pytest.approx(rp.contractual_max_loss)
        else:
            assert rp.contractual_max_loss is None
        if kind in ("unlimited_upside", "unlimited_both"):
            assert rp.theoretical_max_loss is None
        if kind == "unlimited_downside":
            # bounded by settlement at 0: the payoff there is the worst case
            assert rp.theoretical_max_loss == pytest.approx(-terminal_payoff(0.0, legs, credit))

    @pytest.mark.parametrize("name", list(STRUCTURES))
    def test_extrema_match_brute_force(self, name):
        """Max loss / profit from the kink nodes equal a dense scan over [0, 3×K_max]."""
        legs, credit, kind, _ = STRUCTURES[name]
        rp = classify_structure(legs, credit, spot=SPOT)
        kmax = max(l["strike"] for l in legs)
        # dense grid plus the exact strikes (a kink may fall between samples)
        grid = np.unique(np.concatenate([
            np.linspace(0.0, 3.0 * kmax, 20001),
            np.array([l["strike"] for l in legs], dtype=float),
        ]))
        pays = np.array([terminal_payoff(s, legs, credit) for s in grid])
        if rp.theoretical_max_loss is not None:
            assert rp.theoretical_max_loss == pytest.approx(max(-pays.min(), 0.0), abs=1e-6)
        if rp.max_profit is not None:
            assert rp.max_profit == pytest.approx(pays.max(), abs=1e-6)
        else:
            assert rp.max_profit_unbounded
            assert pays[-1] > pays[len(pays) // 2]       # still climbing at the far end

    @pytest.mark.parametrize("name", list(STRUCTURES))
    def test_breakevens_are_zeros(self, name):
        legs, credit, _, _ = STRUCTURES[name]
        rp = classify_structure(legs, credit, spot=SPOT)
        for be in rp.breakevens:
            assert abs(terminal_payoff(be, legs, credit)) < 1e-6
        # and the sign changes around each one (not a tangent touch)
        for be in rp.breakevens:
            lo = terminal_payoff(be - 1.0, legs, credit)
            hi = terminal_payoff(be + 1.0, legs, credit)
            assert lo * hi <= 0

    def test_iron_fly_numbers(self):
        rp = classify_structure(STRUCTURES["iron_fly"][0], 400.0, spot=SPOT)
        assert rp.contractual_max_loss == pytest.approx(1450 - 400)
        assert rp.max_profit == pytest.approx(400)
        assert rp.breakevens == pytest.approx([23600, 24400])
        assert rp.slope_below == pytest.approx(0.0)
        assert rp.slope_above == pytest.approx(0.0)

    def test_uneven_iron_fly_sized_on_wider_wing(self):
        rp = classify_structure(STRUCTURES["iron_fly_uneven"][0], 400.0, spot=SPOT)
        assert rp.contractual_max_loss == pytest.approx(1450 - 400)   # 25450-24050 > 24050-22600

    def test_slopes_detect_tails(self):
        rp = classify_structure(STRUCTURES["short_strangle"][0], 200.0)
        assert rp.slope_above == pytest.approx(-1.0)
        assert rp.slope_below == pytest.approx(+1.0)
        rp = classify_structure(STRUCTURES["call_ratio_1x2"][0], 20.0)
        assert rp.slope_above == pytest.approx(-1.0)     # +1 long, −2 short
        rp = classify_structure(STRUCTURES["long_straddle"][0], -600.0)
        assert rp.slope_above == pytest.approx(+1.0)
        assert rp.slope_below == pytest.approx(-1.0)

    def test_custom_three_leg_structure(self):
        """Buy 1 put 23500, sell 2 puts 23000, buy 1 call 24500 for a small debit:
        upside profit unbounded, downside loses 1-for-1 below 22500 → uncapped."""
        legs = [L(23500, "PE", "buy"), L(23000, "PE", "sell", 2), L(24500, "CE", "buy")]
        rp = classify_structure(legs, -30.0, spot=SPOT)
        assert rp.max_loss_kind == "unlimited_downside"
        assert not rp.is_defined_risk
        assert rp.contractual_max_loss is None
        # worst case at settlement 0: 23500 − 2×23000 − 30
        assert rp.theoretical_max_loss == pytest.approx(2 * 23000 - 23500 + 30)
        assert rp.max_profit is None and rp.max_profit_unbounded
        assert rp.slope_above == pytest.approx(1.0)
        assert rp.slope_below == pytest.approx(1.0)
        assert rp.n_legs == 3
        assert sizing_max_loss(rp) == pytest.approx(rp.theoretical_max_loss)
        # three zero crossings: below the short puts, between put spread and
        # the call, and above the call
        assert len(rp.breakevens) == 3

    def test_custom_three_leg_covered_version_is_defined(self):
        """Add one more long put below the ratio and the same structure caps."""
        legs = [L(23500, "PE", "buy"), L(23000, "PE", "sell", 2),
                L(22500, "PE", "buy"), L(24500, "CE", "buy")]
        rp = classify_structure(legs, -60.0, spot=SPOT)
        assert rp.max_loss_kind == "defined"
        assert rp.contractual_max_loss == pytest.approx(60.0)

    def test_sizing_max_loss_values(self):
        assert sizing_max_loss(classify_structure(STRUCTURES["iron_fly"][0], 400.0)) == pytest.approx(1050)
        assert sizing_max_loss(classify_structure(STRUCTURES["naked_put"][0], 100.0)) == pytest.approx(23200)
        assert sizing_max_loss(classify_structure(STRUCTURES["naked_call"][0], 100.0)) == math.inf
        assert sizing_max_loss(classify_structure(STRUCTURES["short_strangle"][0], 200.0)) == math.inf

    def test_accepts_leg_objects_and_aliases(self):
        legs = [Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
                Leg(25450, "CE", "buy"), Leg(22550, "PE", "buy")]
        rp = classify_structure(legs, 400.0)
        assert rp.contractual_max_loss == pytest.approx(1050)
        alias = [{"strike": 24700, "type": "call", "side": "short", "ratio": 1}]
        assert classify_structure(alias, 100.0).max_loss_kind == "unlimited_upside"

    def test_rejects_garbage(self):
        with pytest.raises(ValueError):
            classify_structure([{"strike": 1, "opt_type": "XX", "action": "buy"}], 0)
        with pytest.raises(ValueError):
            classify_structure([{"strike": 1, "opt_type": "CE", "action": "hold"}], 0)
        with pytest.raises(ValueError):
            classify_structure([{"strike": 1, "opt_type": "CE", "action": "buy", "qty": 0}], 0)

    def test_empty_structure(self):
        rp = classify_structure([], 0.0)
        assert rp.max_loss_kind == "defined" and rp.category == "other" and rp.n_legs == 0

    def test_to_dict_is_json_friendly(self):
        d = classify_structure(STRUCTURES["jade_lizard"][0], 180.0, spot=SPOT).to_dict()
        assert d["contractual_max_loss"] is None
        assert isinstance(d["theoretical_max_loss"], float)
        assert isinstance(d["breakevens"], list)
        for k in ("max_loss_kind", "is_defined_risk", "category", "gamma_sign",
                  "vega_sign", "greeks_source", "max_profit", "max_profit_unbounded"):
            assert k in d


class TestGreekSigns:

    def test_from_leg_greeks_when_complete(self):
        legs = STRUCTURES["iron_fly"][0]
        rp = classify_structure(legs, 400.0, spot=SPOT,
                                leg_gammas=[2e-4, 2e-4, 5e-5, 5e-5],
                                leg_vegas=[45, 45, 12, 12])
        assert rp.greeks_source == "legs"
        assert rp.gamma_sign == -1 and rp.vega_sign == -1

    def test_leg_greeks_can_override_structure(self):
        # Nonsense greeks on purpose: the sign must follow the numbers given
        legs = STRUCTURES["iron_fly"][0]
        rp = classify_structure(legs, 400.0, spot=SPOT,
                                leg_gammas=[1e-5, 1e-5, 9e-4, 9e-4],
                                leg_vegas=[1, 1, 90, 90])
        assert rp.gamma_sign == +1 and rp.vega_sign == +1

    def test_structure_fallback_when_greeks_missing(self):
        legs = STRUCTURES["iron_fly"][0]
        rp = classify_structure(legs, 400.0, spot=SPOT, leg_gammas=[2e-4, None, 5e-5, 5e-5])
        assert rp.greeks_source == "structure"
        assert rp.gamma_sign == -1

    @pytest.mark.parametrize("name, sign", [
        ("iron_fly", -1), ("iron_condor", -1), ("short_straddle", -1), ("short_strangle", -1),
        ("bull_put_spread", -1), ("bear_call_spread", -1),
        ("long_straddle", +1), ("long_strangle", +1), ("bull_call_spread", +1),
        ("bear_put_spread", +1), ("reverse_condor", +1),
    ])
    def test_structural_sign(self, name, sign):
        legs, credit, _, _ = STRUCTURES[name]
        rp = classify_structure(legs, credit, spot=SPOT)
        assert rp.gamma_sign == sign and rp.vega_sign == sign

    def test_structural_sign_without_spot_uses_premium(self):
        legs = STRUCTURES["bull_put_spread"][0]
        assert classify_structure(legs, 60.0).gamma_sign == -1
        legs = STRUCTURES["bull_call_spread"][0]
        assert classify_structure(legs, -200.0).gamma_sign == +1


class TestCalendars:

    def test_long_calendar_is_defined_debit(self):
        legs = [L(24000, "CE", "sell", expiry="2026-11-18"), L(24000, "CE", "buy", expiry="2026-11-25")]
        rp = classify_structure(legs, -40.0, spot=SPOT)
        assert rp.category == "calendar"
        assert rp.max_loss_kind == "defined"
        assert rp.contractual_max_loss == pytest.approx(40.0)
        assert rp.max_profit is None            # not derivable from expiry payoff

    def test_short_calendar_is_not_defined(self):
        legs = [L(24000, "CE", "buy", expiry="2026-11-18"), L(24000, "CE", "sell", expiry="2026-11-25")]
        rp = classify_structure(legs, 40.0, spot=SPOT)
        assert rp.category == "calendar"
        assert not rp.is_defined_risk
        assert rp.contractual_max_loss is None


# ── registry builders: identical numbers, classified by payoff ─────────────────

def _old_scan(cand: StrategyCandidate, spot: float):
    """The pre-classifier ±50 % payoff scan, reproduced verbatim."""
    scan_base = np.linspace(spot * 0.50, spot * 1.50, 500)
    key_spots = np.array(sorted({l.strike for l in cand.legs}), dtype=float)
    scan = np.unique(np.concatenate([scan_base, key_spots]))
    payoffs = np.array([_terminal_pnl(s, cand.legs, cand.net_credit) for s in scan])
    be_lower = be_upper = None
    for i in range(len(scan) - 1):
        if payoffs[i] * payoffs[i + 1] <= 0 and payoffs[i] != payoffs[i + 1]:
            be = float(scan[i] - payoffs[i] * (scan[i + 1] - scan[i]) / (payoffs[i + 1] - payoffs[i]))
            if be <= spot:
                be_lower = be
            else:
                be_upper = be
    return float(np.max(payoffs)), float(-np.min(payoffs)), be_lower, be_upper


EXPECTED_REGISTRY = {
    "iron_fly_6pct":         ("defined", "short_gamma"),
    "iron_fly_3pct":         ("defined", "short_gamma"),
    "iron_fly_9pct":         ("defined", "short_gamma"),
    "iron_condor":           ("defined", "short_gamma"),
    "iron_condor_tight":     ("defined", "short_gamma"),
    "bull_put_spread":       ("defined", "directional_credit"),
    "bull_put_spread_wide":  ("defined", "directional_credit"),
    "bear_call_spread":      ("defined", "directional_credit"),
    "bear_call_spread_wide": ("defined", "directional_credit"),
    "long_straddle":         ("defined", "long_gamma"),
    "long_strangle":         ("defined", "long_gamma"),
    "bull_call_spread":      ("defined", "directional_debit"),
    "bear_put_spread":       ("defined", "directional_debit"),
    "jade_lizard":           ("unlimited_downside", "directional_credit"),
}


class TestRegistryBuilders:

    @pytest.fixture(autouse=True)
    def _setup(self):
        self.cands = {}
        for spot in (24000.0, 24030.0, 23980.0):
            for fn in ALL_BUILDERS:
                c = fn(_snap(spot=spot, forward=spot + 100), _standard_chain(spot), _mock_cfg())
                assert c is not None, fn.__name__
                self.cands[(c.name, spot)] = c
        assert {n for n, _ in self.cands} == set(EXPECTED_REGISTRY), "registry changed — update test"

    def test_every_candidate_carries_a_profile(self):
        for c in self.cands.values():
            assert isinstance(c.risk_profile, RiskProfile)
            assert risk_profile_of(c) is c.risk_profile

    def test_expected_kind_and_category(self):
        for (name, spot), c in self.cands.items():
            kind, cat = EXPECTED_REGISTRY[name]
            assert c.risk_profile.max_loss_kind == kind, (name, spot)
            assert c.risk_profile.category == cat, (name, spot)

    def test_defined_structures_identical_to_old_scan(self):
        """iron fly ×3, iron condor ×2, 4 credit verticals, 2 debit verticals,
        long straddle/strangle: max_loss, max_profit and both breakevens
        unchanged from the ±50 % scan."""
        for (name, spot), c in self.cands.items():
            if not c.risk_profile.is_defined_risk:
                continue
            mp, ml, bl, bu = _old_scan(c, spot)
            assert c.max_loss == pytest.approx(ml, abs=1e-9), name
            assert c.max_profit == pytest.approx(mp, abs=1e-9), name
            assert (c.be_lower is None) == (bl is None) and (bl is None or c.be_lower == pytest.approx(bl, abs=1e-9)), name
            assert (c.be_upper is None) == (bu is None) and (bu is None or c.be_upper == pytest.approx(bu, abs=1e-9)), name
            assert c.risk_profile.contractual_max_loss == pytest.approx(c.max_loss)

    def test_jade_lizard_sized_on_put_to_zero_not_scan_edge(self):
        c = self.cands[("jade_lizard", 24000.0)]
        sp = next(l for l in c.legs if l.opt_type == "PE").strike
        assert c.max_loss == pytest.approx(sp - c.net_credit)
        assert math.isfinite(c.max_loss)
        assert c.risk_profile.contractual_max_loss is None
        assert c.risk_profile.theoretical_max_loss == pytest.approx(c.max_loss)
        # the old scan edge understated it
        assert _old_scan(c, 24000.0)[1] < c.max_loss

    def test_gamma_and_vega_signs(self):
        for (name, spot), c in self.cands.items():
            rp = c.risk_profile
            expect = +1 if rp.category == "long_gamma" or rp.category == "directional_debit" else -1
            assert rp.gamma_sign == expect, (name, rp.gamma_sign)
            assert rp.vega_sign == expect, (name, rp.vega_sign)

    def test_long_straddle_uses_leg_greeks(self):
        # the test chain has gamma/vega on the ATM rows only
        c = self.cands[("long_straddle", 24000.0)]
        assert c.risk_profile.greeks_source == "legs"
        assert c.risk_profile.gamma_sign == +1


# ── enumerator / recommender ───────────────────────────────────────────────────

class TestEnumeratorAndGate:

    def _evaluated(self, capital=5_000_000):
        cfg = _mock_cfg()
        cfg.risk.capital = capital
        return enumerate_candidates(_snap(), _standard_chain(), cfg), cfg

    def test_candidate_dicts_carry_risk_profile(self):
        ev, _ = self._evaluated()
        for ec in ev:
            d = candidate_to_dict(ec)
            rp = d["risk_profile"]
            assert rp["max_loss_kind"] in MAX_LOSS_KINDS
            assert rp["category"] in CATEGORIES
            assert isinstance(rp["is_defined_risk"], bool)
            kind, cat = EXPECTED_REGISTRY[d["name"]]
            assert rp["max_loss_kind"] == kind and rp["category"] == cat

    def test_gate_refuses_undefined_structures_by_payoff(self):
        ev, cfg = self._evaluated()
        for ec in ev:
            reason = _gate(ec, cfg.risk.lot_size)
            if ec.candidate.risk_profile.max_loss_kind != "defined":
                assert reason.startswith("undefined risk"), ec.candidate.name
            else:
                assert not reason.startswith("undefined risk"), ec.candidate.name

    def test_gate_ignores_the_name(self):
        """A candidate *called* iron_fly whose legs are a naked strangle is refused;
        a candidate called short_strangle whose legs are an iron fly passes."""
        def ec_for(name, legs, credit):
            cand = StrategyCandidate(
                name=name, legs=legs, net_credit=credit, max_profit=credit,
                max_loss=1000.0, be_lower=None, be_upper=None,
                leg_prices=[1.0] * len(legs),
            )
            return EvaluatedCandidate(candidate=cand, liquid=True, liquidity_failures=[],
                                      cost=None, n_lots=1, capital_at_risk=65_000.0)
        strangle = [Leg(24700, "CE", "sell"), Leg(23300, "PE", "sell")]
        fly = [Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
               Leg(25450, "CE", "buy"), Leg(22550, "PE", "buy")]
        assert "undefined risk" in _gate(ec_for("iron_fly_6pct", strangle, 200.0), 65)
        assert _gate(ec_for("short_strangle", fly, 400.0), 65) == ""

    def test_recommendation_never_tops_an_undefined_structure(self):
        cfg = _mock_cfg()
        cfg.risk.capital = 50_000_000    # budget large enough for any registry structure
        feats = types.SimpleNamespace(vrp=0.03, regime="R3", regime_confidence=0.8)
        rec = build_recommendation(_snap(), _standard_chain(), feats, cfg,
                                   killswitch_active=False, data_age_minutes=0)
        assert rec.status == "ok"
        assert rec.top["risk_profile"]["max_loss_kind"] == "defined"
        for d in rec.ranked:
            assert "risk_profile" in d
            if d["risk_profile"]["max_loss_kind"] != "defined":
                assert d["gated"] is False
                assert "undefined risk" in d["gate_reason"]
        names_gated = {d["name"] for d in rec.ranked if d["gated"]}
        assert "jade_lizard" not in names_gated

    def test_unlimited_structure_gets_zero_lots(self):
        """A naked call (inf max loss) sizes to 0 lots and a null max_loss in the dict."""
        rows = _standard_chain()
        cand = StrategyCandidate(
            name="custom", legs=[Leg(24750, "CE", "sell")], net_credit=100.0,
            max_profit=100.0, max_loss=float("inf"), be_lower=None, be_upper=None,
            leg_prices=[100.0],
        )
        ec = EvaluatedCandidate(candidate=cand, liquid=True, liquidity_failures=[],
                                cost=None, n_lots=0, capital_at_risk=0.0)
        d = candidate_to_dict(ec)
        assert d["max_loss"] is None
        assert d["risk_profile"]["max_loss_kind"] == "unlimited_upside"
        assert "undefined risk" in _gate(ec, 65)


# ── strategy_scorer: eligibility by payoff ─────────────────────────────────────

class TestStrategyScorerEligibility:

    def test_templates_classify_as_expected(self):
        assert structure_risk_profile("iron_fly").max_loss_kind == "defined"
        assert structure_risk_profile("iron_condor").max_loss_kind == "defined"
        assert structure_risk_profile("short_strangle").max_loss_kind == "unlimited_both"
        assert set(STRUCTURE_TEMPLATES) == {"iron_fly", "iron_condor", "short_strangle"}

    def test_short_strangle_never_recommended_even_when_it_scores_highest(self):
        # Extreme VRP / calm market: strangle weights favour it most
        feats = {"vrp": 0.08, "adx_14": 8.0, "eff_ratio": 0.1, "pin_score": 0.2}
        out = score_strategies(feats, dte=7)
        assert out["scores"]["short_strangle"] >= max(out["scores"]["iron_fly"], out["scores"]["iron_condor"])
        assert out["recommendation"] in ("iron_fly", "iron_condor")
        assert "short_strangle" not in out["eligible"]
        assert out["risk"]["short_strangle"] == "unlimited_both"
        assert out["confidence"] == out["scores"][out["recommendation"]]

    def test_live_ticket_profiles_drive_eligibility(self):
        feats = {"vrp": 0.03, "adx_14": 15.0, "eff_ratio": 0.3, "pin_score": 0.6}
        fly = build_iron_fly(_snap(), _standard_chain())
        condor = build_iron_condor(_snap(), _standard_chain())
        out = score_strategies(feats, dte=7, risk_profiles={"iron_fly": fly, "iron_condor": condor})
        assert set(out["eligible"]) == {"iron_fly", "iron_condor"}
        # A ticket whose legs are actually uncapped loses eligibility regardless of its name
        naked = classify_structure([L(24700, "CE", "sell"), L(23300, "PE", "sell")], 200.0)
        out2 = score_strategies(feats, dte=7, risk_profiles={"iron_fly": naked, "iron_condor": condor})
        assert out2["eligible"] == ["iron_condor"]
        assert out2["recommendation"] == "iron_condor"
        # serialised dicts are accepted too
        out3 = score_strategies(feats, dte=7, risk_profiles={"iron_fly": naked.to_dict(),
                                                              "iron_condor": naked.to_dict()})
        assert out3["eligible"] == [] and out3["recommendation"] is None and out3["confidence"] == 0


# ── backtest sizing uses the numeric max loss ──────────────────────────────────

class TestBacktestMaxLoss:

    def test_symmetric_wings_unchanged(self):
        from backend.quant.backtest import _structure_max_loss
        assert _structure_max_loss(24000, 24000, 25450, 22550, 445.0) == pytest.approx(1450 - 445)
        assert _structure_max_loss(24500, 23500, 25200, 22800, 150.0) == pytest.approx(700 - 150)

    def test_uneven_wings_use_wider_side(self):
        from backend.quant.backtest import _structure_max_loss
        # old shortcut gave (Ku − K) − credit = 1400 − 445; the lower wing is 1450 wide
        assert _structure_max_loss(24050, 24050, 25450, 22600, 445.0) == pytest.approx(1450 - 445)


# ── API routes carry risk_profile ──────────────────────────────────────────────

_SEQ = count()


@pytest.fixture
def api(tmp_path, monkeypatch):
    """Isolated SQLite + FastAPI app with the features and recommend routers."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.db.models import (
        Base, ChainSnapshot, ChainRow, FeatureSnapshot, DailyOHLC,
    )
    from backend.db.session import get_db
    from backend.api.routes import features as features_routes
    from backend.api.routes import recommend as recommend_routes
    import backend.api.common as common

    engine = create_engine(f"sqlite:///{tmp_path / 'rp.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    # Market clock pinned to the snapshot's own time (a trading afternoon).
    import pytz
    now = pytz.timezone("Asia/Kolkata").localize(dt.datetime(2026, 11, 9, 14, 0, 0))
    monkeypatch.setattr(common, "now_ist", lambda: now)

    with Session() as s:
        snap = ChainSnapshot(
            ts_utc="2026-11-09T08:25:00", ts_ist="2026-11-09T13:55:00+05:30",
            symbol="NIFTY", expiry="2026-11-17", spot=24000.0, forward=24100.0,
            india_vix=17.4, r=0.065, dte_cal=8.0, dte_eff=0.02, source="test", status="ok",
        )
        s.add(snap); s.flush()
        for r in _standard_chain(24000.0):
            s.add(ChainRow(
                snapshot_id=snap.id, strike=r.strike, opt_type=r.opt_type,
                bid=r.bid, ask=r.ask, mid=r.mid, ltp=r.ltp, bid_qty=r.bid_qty, ask_qty=r.ask_qty,
                oi=r.oi, volume=r.volume, iv_own=r.iv_own,
                delta=r.delta, gamma=r.gamma, vega=r.vega, theta=r.theta,
            ))
        s.add(FeatureSnapshot(snapshot_id=snap.id, iv_atm=0.17, vrp=0.02, adx_14=15.0,
                              eff_ratio=0.3, pin_score=0.6, regime="R1", regime_confidence=0.7))
        d = dt.date(2026, 10, 1)
        while d <= dt.date(2026, 11, 6):
            if d.weekday() < 5:
                s.add(DailyOHLC(symbol="NIFTY", date=d.isoformat(), open=24000, high=24100,
                                low=23900, close=24000))
            d += dt.timedelta(days=1)
        s.commit()

    app = FastAPI()
    app.include_router(features_routes.router, prefix="/api")
    app.include_router(recommend_routes.router, prefix="/api")

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c


class TestRoutes:

    def test_strategy_score_tickets_carry_risk_profile(self, api):
        r = api.get("/api/strategy/score", params={"symbol": "NIFTY"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "error" not in body, body
        for key in ("fly_ticket", "condor_ticket"):
            t = body[key]
            assert t is not None, key
            assert t["risk_profile"]["max_loss_kind"] == "defined"
            assert t["risk_profile"]["is_defined_risk"] is True
            assert t["risk_profile"]["contractual_max_loss"] == pytest.approx(t["max_loss"], abs=0.01)
            assert all("qty" in leg for leg in t["legs"])
        # ranking leader (the old `recommendation`); `recommendation` itself is
        # now decision-gated (null unless GREEN/AMBER)
        assert body["ranking_leader"] in ("iron_fly", "iron_condor")
        if body["decision"]["final"] not in ("GREEN", "AMBER"):
            assert body["recommendation"] is None
        assert body["risk"]["short_strangle"] == "unlimited_both"
        assert "short_strangle" not in body["eligible"]

    def test_recommend_ranked_entries_carry_risk_profile(self, api):
        r = api.get("/api/recommend", params={"symbol": "NIFTY"})
        assert r.status_code == 200, r.text
        body = r.json()
        # "no_trade" is the normal answer under the shipped config (₹5L × 2 %
        # does not fund one lot of any wing); the ranking is still returned.
        assert body["status"] in ("ok", "no_trade", "no_candidates"), body.get("message")
        assert body["ranked"], body
        for d in body["ranked"]:
            assert d["risk_profile"]["max_loss_kind"] in MAX_LOSS_KINDS
            if d["gated"]:
                assert d["risk_profile"]["max_loss_kind"] == "defined"
        jade = next(d for d in body["ranked"] if d["name"] == "jade_lizard")
        assert jade["gated"] is False
        assert jade["risk_profile"]["max_loss_kind"] == "unlimited_downside"
        if body["top"]:
            assert body["top"]["risk_profile"]["is_defined_risk"] is True
