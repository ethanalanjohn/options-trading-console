"""
tests/test_s7_ev.py — forecast/ev_path.py (NET_EV_PATH_V1, S7 §3).

Everything here is SYNTHETIC (numpy RNG with fixed seeds, a temp SQLite file
with generated bars); nothing reads market history.  The two load-bearing
proofs the pre-registration asks for are here:
  * the vectorised exit logic equals rules/exits.decide_exit on sampled paths
    (every reason, the emergency consecutive count across the overnight gap,
    the time exit, the simultaneous priority);
  * the vectorised closing costs equal rules/costs_dated.order_costs.
Plus: the grid, Black-76 homogeneity vs the engine, the method-of-images base
vs Monte Carlo, the stress mixture, the path touch statistic, the unavailable
reasons, and an end-to-end oos_evaluate / registry round trip (REJECTED on a
synthetic sample — a legitimate outcome).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3

import numpy as np
import pytest
import pytz

from backend.forecast import ev_path as EP
from backend.forecast import s7_contracts as SC
from backend.quant import pricing
from backend.rules import costs_dated as C
from backend.rules import exits as X

IST = pytz.timezone("Asia/Kolkata")
MON = dt.date(2026, 6, 1)                       # Monday; 2026 holidays are in feed.calendar (none that week)
WEEK = [MON + dt.timedelta(days=i) for i in range(5)]
EXPIRY = dt.date(2026, 6, 8)
TPL = EP.paper_template()
RULE = TPL.exits


def _ts(d: dt.date, h: int, m: int = 0) -> dt.datetime:
    return IST.localize(dt.datetime.combine(d, dt.time(h, m)))


def _grid(omega=0.3):
    return EP.build_grid(_ts(MON, 15), WEEK, EXPIRY, WEEK[-1], omega=omega, weekend_weight=0.45)


# ── grid ──────────────────────────────────────────────────────────────────────

def test_grid_shape_variance_and_flags():
    g = _grid(0.3)
    # D: 15:15 + 15:30; three full sessions: open + 25; E: open + 23 (09:30..15:00)
    assert g.n_steps == 2 + 3 * 26 + 24
    assert g.instants[0] == _ts(MON, 15, 15) and g.instants[1] == _ts(MON, 15, 30)
    assert g.instants[2] == _ts(WEEK[1], 9, 15) and g.is_overnight[2] and not g.is_overnight[3]
    assert g.instants[-1] == _ts(WEEK[-1], 15, 0) and g.time_due[-1] and not g.time_due[:-1].any()
    for i in range(1, 5):
        assert np.isclose(g.var_frac[g.session_idx == i].sum(), 1.0 if i < 4 else 0.3 + 0.7 * 23 / 25)
    # trading clock: τ falls within a session and is unchanged across the overnight gap (close ≡ next open)
    assert np.all(np.diff(g.tau) <= 0) and np.all(np.diff(g.tau)[~g.is_overnight[1:]] < 0)
    assert np.allclose(np.diff(g.tau)[g.is_overnight[1:]], 0.0, atol=1e-12)
    assert not g.contiguous[0] and g.contiguous[1] and not g.contiguous[2] and g.contiguous[3]
    assert g.label_window.sum() == g.n_steps - 2
    with pytest.raises(ValueError):
        EP.build_grid(_ts(MON, 15), WEEK, EXPIRY, WEEK[-1], omega=1.2, weekend_weight=0.45)
    with pytest.raises(ValueError):
        EP.build_grid(dt.datetime(2026, 6, 1, 15), WEEK, EXPIRY, WEEK[-1], omega=0.3, weekend_weight=0.45)


def test_grid_drops_non_mark_sessions_and_notes_it():
    g = EP.build_grid(_ts(MON, 15), WEEK, EXPIRY, WEEK[-1], omega=0.3, weekend_weight=0.45, non_mark_sessions=[WEEK[2]])
    assert WEEK[2] not in g.sessions and g.n_steps == 2 + 2 * 26 + 24 and "dropped" in g.notes[0]


# ── exits: vectorised == decide_exit ──────────────────────────────────────────

def _loop_decide(debit_row, touch_row, p_s, g, credit, max_loss):
    pos = X.PositionView(credit, max_loss, EXPIRY, WEEK[-1])
    state = X.EmergencyState()
    for j, t in enumerate(g.instants):
        d = float(debit_row[j])
        legs = {"short_put": X.LegMark("short_put", ask=d + 10.0, bid=d + 9.0),
                "short_call": X.LegMark("short_call", ask=10.0, bid=9.5),
                "long_put": X.LegMark("long_put", bid=10.0, ask=10.5),
                "long_call": X.LegMark("long_call", bid=10.0, ask=10.5)}
        mark = X.Mark(ts_ist=t, data_tier="TIER_B_SNAPSHOT", legs=legs,
                      stress_prob=X.ForecastReading(p_s, True, t, "stress"),
                      touch_prob=X.ForecastReading(float(touch_row[j]), True, t, "touch"))
        dec = X.decide_exit(pos, mark, RULE, state)
        assert dec.complete and abs(dec.liquidation_debit_pts - d) < 1e-9
        state = X.EmergencyState(consecutive=dec.emergency_consecutive, last_reading_ts=t)
        if dec.exit_reason is not None:
            return j, dec.exit_reason, dec.exit_debit_pts
    return None


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_vectorised_exits_equal_decide_exit(seed):
    rng = np.random.default_rng(seed)
    g = _grid()
    n_paths, n = 60, g.n_steps
    credit, max_loss = 50.0, 200.0
    # debit paths: random walks from ~credit with occasional big moves, some flat
    steps = rng.normal(0.0, 4.0, (n_paths, n))
    steps[: n_paths // 4] *= 0.05                              # flat → time exit
    debit = np.clip(credit * 1.05 + np.cumsum(steps, axis=1), 1.0, None)
    # touch readings: mostly low, with runs ≥ 0.5 planted (some across the overnight gap)
    touch = rng.uniform(0.0, 0.45, (n_paths, n))
    for i in range(n_paths):
        for _ in range(rng.integers(0, 4)):
            a = rng.integers(0, n - 1)
            touch[i, a:a + rng.integers(1, 4)] = rng.uniform(0.5, 1.0)
    touch[5, 1:4] = 0.9                                        # 15:30 D + 09:15 next day: NOT consecutive
    touch[6, 27:29] = 0.9                                      # two intraday bars: consecutive
    step, reason, exit_debit = EP.vectorised_exits(debit, touch, 0.10, g, credit, max_loss, RULE)
    reasons = set()
    for i in range(n_paths):
        ref = _loop_decide(debit[i], touch[i], 0.10, g, credit, max_loss)
        assert ref is not None, "a grid ending at the time exit always exits"
        assert (int(step[i]), str(reason[i])) == (ref[0], ref[1]), f"path {i}"
        assert abs(float(exit_debit[i]) - ref[2]) < 1e-9
        reasons.add(ref[1])
    assert {"time", "emergency", "stop_a", "stop_b", "profit_target"} <= reasons | {"stop_b", "profit_target"}
    assert "emergency" in reasons and "time" in reasons


def test_stress_reading_above_threshold_fires_emergency_on_second_bar():
    g = _grid()
    debit = np.full((3, g.n_steps), 52.0)
    touch = np.zeros((3, g.n_steps))
    step, reason, _ = EP.vectorised_exits(debit, touch, 0.36, g, 50.0, 200.0, RULE)
    assert list(step) == [1, 1, 1] and set(reason) == {"emergency"}
    ref = _loop_decide(debit[0], touch[0], 0.36, g, 50.0, 200.0)
    assert ref[:2] == (1, "emergency")


# ── costs: vectorised == order_costs ──────────────────────────────────────────

def test_closing_costs_equal_order_costs():
    rng = np.random.default_rng(7)
    sched = C.load_schedule()
    dates = [dt.date(2024, 5, 7), dt.date(2025, 1, 15), dt.date(2026, 11, 12)]
    n = 40
    liq = {r: rng.uniform(0.0, 120.0, n) for r in EP.ROLES}
    exit_dates = [dates[i % 3] for i in range(n)]
    units = 65.0
    got = EP.closing_costs_vectorised(sched, exit_dates, liq, units)
    for i in range(n):
        fills = C.closing_fills({r: liq[r][i] for r in EP.ROLES}, lot_size=65, lots=1, multiplier=1.0)
        assert got[i] == pytest.approx(C.order_costs(sched, exit_dates[i], fills).total, rel=1e-9, abs=1e-9)
    with pytest.raises(C.CostsUnavailable):
        EP.closing_cost_rates(sched, dt.date(2022, 1, 3))


# ── pricing: homogeneity vs the engine ────────────────────────────────────────

def test_leg_prices_match_engine_per_path():
    rng = np.random.default_rng(3)
    S = rng.uniform(23000, 26000, 50)
    legs = {"short_put": {"strike": 24000.0, "opt_type": "PE", "iv": 0.16}, "long_put": {"strike": 23750.0, "opt_type": "PE", "iv": 0.17},
            "short_call": {"strike": 25500.0, "opt_type": "CE", "iv": 0.15}, "long_call": {"strike": 25750.0, "opt_type": "CE", "iv": 0.155}}
    mult = np.where(rng.random(50) < 0.3, 1.4, 1.0)
    tau, r, q = 0.04, 0.065, 0.013
    got = EP.leg_model_prices(S, tau, mult, legs, r, q)
    for role, leg in legs.items():
        for i in range(50):
            F = S[i] * math.exp((r - q) * tau)
            ref = pricing.price_option(F, leg["strike"], tau, r, leg["iv"] * mult[i], leg["opt_type"]).price
            assert got[role][i] == pytest.approx(ref, rel=1e-10, abs=1e-9)
    liq = EP.liquidation_prices(got)
    assert np.all(liq["short_put"] >= got["short_put"] + 0.05 - 1e-12) and np.all(liq["long_put"] <= got["long_put"])
    assert np.all(liq["long_call"] >= 0.0)
    assert EP.haircut(2.0) == 0.1 and EP.haircut(0.2) == 0.05


def test_haircut_constants_are_the_research_regime():
    from backend.rules import registry
    rv = registry.get_rule("IRON_CONDOR_V1_RELAXED_DAILYRESEARCH", 1)
    assert rv.research.spread_haircut_frac_of_close == EP.HAIRCUT_FRAC
    assert rv.research.spread_haircut_min_pts == EP.HAIRCUT_MIN_PTS


# ── touch base vs Monte Carlo ─────────────────────────────────────────────────

def test_double_barrier_base_matches_monte_carlo():
    rng = np.random.default_rng(11)
    S0, Kp, Kc, sigma, tau = 100.0, 95.0, 106.0, 0.20, 0.05
    p = float(EP.double_barrier_touch_base(np.array([S0]), Kp, Kc, sigma, tau)[0])
    n, m = 20000, 400
    inc = rng.normal(0.0, sigma * math.sqrt(tau / m), (n, m))
    path = S0 * np.exp(np.cumsum(inc, axis=1))
    mc = float(np.mean((path.min(axis=1) <= Kp) | (path.max(axis=1) >= Kc)))
    assert abs(p - mc) < 0.025          # MC with discrete steps under-counts slightly
    # single-barrier limit: a far call barrier → 2(1 − Φ(|a|/s))
    far = float(EP.double_barrier_touch_base(np.array([S0]), Kp, 1e6, sigma, tau)[0])
    from scipy.stats import norm
    assert far == pytest.approx(2 * (1 - norm.cdf(abs(math.log(Kp / S0)) / (sigma * math.sqrt(tau)))), abs=1e-6)
    assert EP.double_barrier_touch_base(np.array([94.0, 107.0]), Kp, Kc, sigma, tau).max() > 0.999
    assert EP.double_barrier_touch_base(np.array([100.0]), Kp, Kc, sigma, 0.0)[0] <= 1e-6 + 1e-12


def test_touch_layer_parsing():
    lay = EP.touch_layer_from_params({"alpha": 0.1, "beta": 1.2, "gamma": [0.5, -0.5], "z_mean": [1.0, 0.0], "z_std": [2.0, 1.0]}, 3.0, 2.0)
    assert lay.alpha == 0.1 and lay.beta == 1.2 and lay.offset == pytest.approx(0.5 * 1.0 + (-0.5) * 2.0)
    lay2 = EP.touch_layer_from_params({"coef": [0.0, 1.0, 0.0, 0.0], "scaler": {"mean": [0.0, 0.0], "std": [1.0, 1.0]}},
                                      9.0, 9.0)
    assert np.allclose(lay2.apply([0.2, 0.7]), [0.2, 0.7])
    # A1 §6: a layer WITHOUT its z scaler is refused, never treated as pre-standardised
    with pytest.raises(ValueError, match="z_mean/z_std"):
        EP.touch_layer_from_params({"coef": [0.0, 1.0, 0.0, 0.0]}, 9.0, 9.0)
    with pytest.raises(ValueError, match="z_mean/z_std"):
        EP.touch_layer_from_params({"alpha": 0.0, "beta": 1.0, "gamma": [0.1, 0.1]}, 1.0, 1.0)
    with pytest.raises(ValueError):
        EP.touch_layer_from_params({"alpha": 0.0}, 0.0, 0.0)
    with pytest.raises(ValueError):
        EP.touch_layer_from_params({"alpha": 0.0, "beta": 1.0, "gamma": [1, 1], "z_mean": [0, 0], "z_std": [0, 1]}, 0.0, 0.0)
    assert EP.BASE_ONLY_LAYER.apply(np.array([0.3]))[0] == pytest.approx(0.3)


# ── stress mixture and seeding ────────────────────────────────────────────────

def _pool(n=12, ret=-0.05, rho=0.5):
    return EP.StressPool(tuple(MON + dt.timedelta(days=i) for i in range(n)), np.full(n, ret), np.full(n, rho))


def test_stress_mixture_jump_and_scaling():
    g = _grid(0.3)
    rng = np.random.default_rng(0)
    S, mult, var, stress = EP.simulate_underlying(rng, g, 100.0, 0.15, 1.0, _pool(), 200)
    assert stress.all()
    logS = np.log(S)
    inc = np.diff(np.concatenate([np.full((200, 1), math.log(100.0)), logS], axis=1), axis=1)
    on = np.flatnonzero(g.is_overnight & (g.session_idx <= 3))
    for i in range(200):
        j = int(np.argmax(mult[i] > 1.0))
        assert j in on and np.all(mult[i, :j] == 1.0) and np.all(mult[i, j:] == 1.5)
        assert inc[i, j] < -0.05 + 4 * math.sqrt(0.3 * 0.15 ** 2 / 252) * 1.5      # jump present
        assert np.allclose(var[i, j:], g.var_frac[j:] * 0.15 ** 2 / 252 * 2.25)
    S0_, m0, _, st0 = EP.simulate_underlying(np.random.default_rng(0), g, 100.0, 0.15, 0.0, None, 50)
    assert not st0.any() and np.all(m0 == 1.0)
    a = EP.simulate_underlying(np.random.default_rng(5), g, 100.0, 0.15, 0.3, _pool(), 100)[0]
    b = EP.simulate_underlying(np.random.default_rng(5), g, 100.0, 0.15, 0.3, _pool(), 100)[0]
    assert np.array_equal(a, b)
    with pytest.raises(ValueError):
        EP.simulate_underlying(np.random.default_rng(1), g, 100.0, 0.15, 1.0, _pool(n=5), 10)


def test_terminal_variance_matches_sigma():
    g = _grid(0.3)
    S, *_ = EP.simulate_underlying(np.random.default_rng(2), g, 100.0, 0.20, 0.0, None, 20000)
    v_total = g.var_frac.sum() * 0.20 ** 2 / 252
    assert np.var(np.log(S[:, -1] / 100.0)) == pytest.approx(v_total, rel=0.05)


# ── path touch statistic ──────────────────────────────────────────────────────

def test_path_touch_probability_cases():
    g = _grid(0.3)
    n = g.n_steps
    var = np.full((3, n), 1e-6)
    S = np.full((3, n), 100.0)
    S[0, 40] = 94.0                       # bar-end crossing inside the label window → 1
    S[1, 0] = 94.0                        # crossing on D's own remaining bar → excluded → ~0
    S[2, 50] = 95.2                       # near miss on an intraday bar → bridge in (0, 1)
    var[2, 50] = 0.01
    p = EP.path_touch_probability(S, var, g, 95.0, 106.0, 100.0)
    assert p[0] == 1.0 and p[1] < 1e-6 and 0.0 < p[2] < 1.0


# ── synthetic research data ───────────────────────────────────────────────────

def _synthetic_db(path, n_sessions=560, seed=9):
    rng = np.random.default_rng(seed)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, PRIMARY KEY (symbol, date))")
    con.execute("CREATE TABLE india_vix_daily (date TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, prev_close REAL, source TEXT)")
    d, dates = dt.date(2023, 6, 1), []
    while len(dates) < n_sessions:
        if d.weekday() < 5:
            dates.append(d)
        d += dt.timedelta(days=1)
    c, vix = 20000.0, 14.0
    shock_days = set(rng.choice(np.arange(40, n_sessions - 30), 14, replace=False).tolist())
    for i, s in enumerate(dates):
        r = rng.normal(0.0, 0.009)
        v = vix * math.exp(rng.normal(0.0, 0.03))
        if i in shock_days:
            r, v = -0.035, vix * 1.35
        o = c * math.exp(rng.normal(0.0, 0.004))
        nc = c * math.exp(r)
        hi, lo = max(o, nc) * (1 + abs(rng.normal(0, 0.003))), min(o, nc) * (1 - abs(rng.normal(0, 0.003)))
        con.execute("INSERT INTO daily_ohlc VALUES ('NIFTY', ?, ?, ?, ?, ?)", (s.isoformat(), o, hi, lo, nc))
        con.execute("INSERT INTO india_vix_daily VALUES (?, ?, ?, ?, ?, ?, 'synthetic')", (s.isoformat(), v, v, v, v, vix))
        c, vix = nc, max(10.0, min(v, 40.0)) if i not in shock_days else vix
    con.commit(); con.close()
    return dates


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    from backend.history.store import make_engine
    p = tmp_path_factory.mktemp("ev") / "synth.db"
    dates = _synthetic_db(p)
    data = SC.ResearchData(make_engine(p, read_only=True))
    return data, dates, p


def _inputs(data, dates, k=480, *, stress=None, artefact=None, sigma=0.14, decision_time=dt.time(15, 0)):
    D = dates[k]
    expiry = D + dt.timedelta(days=14)
    through = [s for s in dates if s <= expiry]
    E = max(s for s in through if s < expiry)
    spot = data.closes()[D]
    step = 50.0
    Kp = math.floor(spot * 0.975 / step) * step
    Kc = math.ceil(spot * 1.025 / step) * step
    strikes = {"short_put": Kp, "long_put": Kp - 250, "short_call": Kc, "long_call": Kc + 250}
    ots = {"short_put": "PE", "long_put": "PE", "short_call": "CE", "long_call": "CE"}
    tau = pricing.time_to_expiry(_ts(D, 15), expiry, weekend_weight=0.45)
    F = spot * math.exp((0.065 - 0.013) * tau)
    closes = {r_: pricing.price_option(F, strikes[r_], tau, 0.065, 0.15, ots[r_]).price for r_ in EP.ROLES}
    entry = EP.entry_prices_daily(closes)
    credit, max_loss = EP.condor_credit_and_max_loss(entry, strikes)
    legs = {r_: {"strike": strikes[r_], "opt_type": ots[r_], "entry_price": entry[r_], "iv": 0.15} for r_ in EP.ROLES}
    ts = _ts(D, decision_time.hour, decision_time.minute)
    if stress is None:
        stress = SC.PointInTimeProbability("STRESS_TRANSITION_3S_V1", 1, "x", 0.12, True, ts, dates[k - 1], "ok")
    return SC.EVInputs(D, ts, expiry, E, tuple(through), spot, legs, credit, max_loss, 65, 1.0, sigma, stress, artefact,
                       C.load_schedule(), RULE, 0.065, 0.013, 0.45), strikes


def _artefact(data, D, params):
    return SC.Artefact("SHORT_STRIKE_TOUCH_V1", 1, "c" * 64, SC.PREREG_SHA256, D, D, 300, params)


def test_predict_unavailable_reasons(synth):
    data, dates, _ = synth
    m = EP.EVPathModel(n_paths=100)
    good_params = {"alpha": 0.0, "beta": 1.0, "gamma": [0.0, 0.0], "z_mean": [0.0, 0.0], "z_std": [1.0, 1.0]}
    inp, _ = _inputs(data, dates, stress=SC.unavailable(SC.MODEL_STRESS, "h" * 64, "registry status REJECTED: not authorised"))
    r = m.predict(inp, data, touch_layer=EP.BASE_ONLY_LAYER)
    assert r.value is None and not r.available and "stress probability unavailable" in r.reason and "REJECTED" in r.reason
    inp, _ = _inputs(data, dates)
    r = m.predict(inp, data)
    assert r.value is None and "no SHORT_STRIKE_TOUCH_V1 artefact" in r.reason
    inp, _ = _inputs(data, dates, artefact=_artefact(data, dates[479], {"alpha": 1.0}))
    r = m.predict(inp, data)
    assert r.value is None and "touch recalibration layer unavailable" in r.reason
    inp, _ = _inputs(data, dates, sigma=float("nan"))
    r = m.predict(inp, data, touch_layer=EP.BASE_ONLY_LAYER)
    assert r.value is None and "sigma_fc" in r.reason
    inp, _ = _inputs(data, dates, k=30)                       # too early: < 10 triggers in the pool
    r = m.predict(inp, data, touch_layer=EP.BASE_ONLY_LAYER)
    assert r.value is None and ("trigger sessions" in r.reason or "open/close pairs" in r.reason)
    # costs: a decision before the dated schedule's first record → unavailable
    sched_gap = C.load_schedule()
    inp, _ = _inputs(data, dates)
    early = SC.EVInputs(**{**inp.__dict__, "session_date": dt.date(2022, 6, 1)})
    r = m.predict(early, data, touch_layer=EP.BASE_ONLY_LAYER)
    assert r.value is None and ("costs unavailable" in r.reason or "session" in r.reason)
    assert sched_gap.first_covered_date() == dt.date(2023, 4, 1)


def test_predict_available_and_detail(synth):
    data, dates, _ = synth
    m = EP.EVPathModel(n_paths=300)
    params = {"alpha": 0.0, "beta": 1.0, "gamma": [0.0, 0.0], "z_mean": [0.0, 0.0], "z_std": [1.0, 1.0]}
    inp, strikes = _inputs(data, dates, artefact=_artefact(data, dates[479], params))
    r = m.predict(inp, data)
    assert r.value is not None and math.isfinite(r.value) and not r.calibrated and not r.available
    assert r.features_through == dates[479] and r.as_of == inp.decision_ts
    d = r.detail
    assert d["n_paths"] == 300 and set(d["exit_mix"]) <= {"emergency", "stop_a", "stop_b", "time", "profit_target"}
    assert abs(sum(d["exit_mix"].values()) - 1.0) < 1e-9 and 0.0 <= d["p_loss"] <= 1.0 and 0.0 <= d["touch_freq"] <= 1.0
    assert d["cvar5_inr_per_lot"] <= d["median_inr_per_lot"] and d["p_s"] == 0.12 and 0.05 <= d["omega"] <= 0.60
    assert d["touch_layer"]["source"].startswith("touch artefact")
    fi = r.to_forecast_input("ev")
    assert fi.value == r.value and not fi.calibrated and fi.unavailable_reason.startswith("not authorised")
    r2 = m.predict(inp, data, calibrated=True, authorisation_reason="300 OOS before D (test)")
    assert r2.available and r2.reason == "ok" and r2.value == pytest.approx(r.value)       # same seed → same EV
    assert r.config_hash == m.config_hash and m.config()["prereg_sha256"] == SC.PREREG_SHA256
    # per-lot P&L at 3 lots: costs are per order, so EV(3) ≠ 3 × EV(1) exactly but close
    sim = m.simulate(inp, data, touch_layer=EP.BASE_ONLY_LAYER, p_s=0.12)
    three = EP.pnl_for_lots(sim, inp, 3)
    assert three["lots"] == 3 and abs(three["ev_inr"] - 3 * sim.net_pnl_inr.mean()) < 3 * (three["cost_open_inr"] + 200)
    assert three["max_loss_inr"] == pytest.approx(inp.max_loss_pts * 65 * 3)


def test_exits_in_simulation_are_consistent_with_prices(synth):
    """On the simulated paths the recorded exit debit is the bar's liquidation
    debit and every stop/target exit satisfies its own inequality."""
    data, dates, _ = synth
    m = EP.EVPathModel(n_paths=400)
    inp, _ = _inputs(data, dates)
    sim = m.simulate(inp, data, touch_layer=EP.BASE_ONLY_LAYER, p_s=0.2)
    C0, L0 = inp.gross_credit_pts, inp.max_loss_pts
    rows = np.arange(400)
    assert np.allclose(sim.exit_debit, sim.debit[rows, sim.exit_step])
    for i in range(400):
        r_ = sim.exit_reason[i]
        if r_ == "stop_a":
            assert sim.exit_debit[i] >= 2.0 * C0 - 1e-9
        elif r_ == "stop_b":
            assert sim.exit_debit[i] - C0 >= 0.5 * L0 - 1e-9
        elif r_ == "profit_target":
            assert sim.exit_debit[i] <= 0.5 * C0 + 1e-9
        elif r_ == "time":
            assert sim.exit_step[i] == sim.grid.n_steps - 1
        else:
            assert r_ == "emergency" and sim.touch_reading[i, sim.exit_step[i]] >= 0.5 - 1e-9
    assert sim.net_pnl_inr.shape == (400,) and np.all(np.isfinite(sim.net_pnl_inr))


def test_oos_evaluate_and_registry_round_trip(synth, tmp_path):
    data, dates, _ = synth
    m = EP.EVPathModel(n_paths=150)
    samples, stress_rows, touch_rows = [], [], []
    ohlc = data.ohlc()
    closes = data.closes()
    fold_params = {0: {"alpha": 0.0, "beta": 1.0, "gamma": [0.0, 0.0], "z_mean": [0.0, 0.0], "z_std": [1.0, 1.0]}}
    for k in (430, 445, 460, 475, 490):
        inp, strikes = _inputs(data, dates, k)
        D, E = inp.session_date, inp.time_exit_session
        touched = any(ohlc[s][2] <= strikes["short_put"] or ohlc[s][1] >= strikes["short_call"] for s in dates if D < s <= E)
        samples.append(SC.StructureSample(D, inp.expiry, E, inp.spot, "synthetic", None, strikes["short_put"], strikes["long_put"],
                                          strikes["short_call"], strikes["long_call"],
                                          {r_: inp.legs[r_]["close"] if "close" in inp.legs[r_] else inp.legs[r_]["entry_price"] for r_ in EP.ROLES},
                                          {r_: 0.15 for r_ in EP.ROLES}, 65, 50.0, touched, None, closes[E],
                                          sum(1 for s in dates if D <= s <= E)))
        stress_rows.append(SC.OOSRow(D, dates[k + 3], 0.1, 0.0, 0.1, 0))
        touch_rows.append(SC.OOSRow(D, E, 0.45, 1.0 if touched else 0.0, 0.5, 0,
                                    {"z_vix_vs_fc": 0.1, "z_rv5_rv22": -0.2, "sigma_fc": 0.14}))
    rep = m.oos_evaluate(data, stress_rows, touch_rows, samples, dependency_status={"stress": "CALIBRATED", "touch": "REJECTED"},
                         touch_fold_params=fold_params)
    assert len(rep.rows) == 5 and rep.status == SC.STATUS_REJECTED
    names = {c.name: c for c in rep.criteria}
    assert names["n_oos"].passed is False and names["dependency"].passed is False
    assert all(0.0 <= r_.extra["pit"] <= 1.0 for r_ in rep.rows) and names["pit_ks_p"].observed is not None
    assert rep.config["prereg_sha256"] == SC.PREREG_SHA256 and rep.target_end_dates == sorted(s.time_exit_session.isoformat() for s in samples)
    assert rep.trained_until() == max(s.time_exit_session for s in samples)
    met = rep.registry_metrics()
    json.dumps(met, default=str)
    # register into a temp DB; the row is REJECTED and append-only
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.forecast.registry import ensure_tables, latest
    eng = create_engine(f"sqlite:///{tmp_path / 'reg.db'}")
    ensure_tables(eng)
    with sessionmaker(bind=eng)() as db:
        # A1 §5: a 150-path research run is refused by --register; the frozen
        # n_paths registers (status still decided only by the criteria)
        with pytest.raises(ValueError, match="non-pre-registered"):
            SC.register_report(db, rep, kind="point_forecast", target=m.target)
        rep_frozen = EP.EVPathModel().oos_evaluate(data, stress_rows, touch_rows, samples,
                                                   dependency_status={"stress": "CALIBRATED", "touch": "REJECTED"},
                                                   touch_fold_params=fold_params)
        row = SC.register_report(db, rep_frozen, kind="point_forecast", target=m.target)
        db.commit()
        got = latest(db, m.model_id, m.version)
        assert got.id == row.id and got.status == "REJECTED" and got.kind == "point_forecast"
        auth = SC.authorise_calibrated(got, dt.date(2030, 1, 1))
        assert not auth.authorised and "REJECTED" in auth.reason
    # a session without a touch fold param is skipped with the reason, never defaulted
    rep2 = m.oos_evaluate(data, stress_rows, touch_rows[:2], samples, dependency_status={}, touch_fold_params={})
    assert len(rep2.rows) == 0 and any(k.startswith("touch layer") for k in rep2.overall["skipped"])


def test_overnight_share_and_pool_helpers(synth):
    data, dates, _ = synth
    om, note = EP.overnight_share(data.ohlc(), dates, dates[400])
    assert om is not None and 0.05 <= om <= 0.60 and "pairs" in note
    assert EP.overnight_share(data.ohlc(), dates, dates[50])[0] is None
    m = EP.EVPathModel()
    pool = EP.stress_pool(m.triggers(data), dates[500])
    assert pool.n >= 10 and np.all(pool.rho >= 0) and all(s <= dates[500] for s in pool.sessions)
    assert EP.stress_pool(m.triggers(data), dates[20]).n < 10
    # A1 §6: a trigger with an undefined VIX rise is EXCLUDED and counted, never kept with ρ = 0
    trig = [{"session": dates[100], "ret": -0.04, "vix_rise": 0.3},
            {"session": dates[101], "ret": -0.05, "vix_rise": None},
            {"session": dates[102], "ret": -0.06, "vix_rise": float("nan")}]
    p2 = EP.stress_pool(trig, dates[200])
    assert p2.n == 1 and p2.n_excluded_no_vix == 2 and p2.sessions == (dates[100],)
    assert EP.rv_ratio_5_22(data.closes(), dates, dates[100]) > 0 and EP.rv_ratio_5_22(data.closes(), dates, dates[5]) is None
    z1, z2 = EP.touch_z_terms(15.0, 0.12, 1.1)
    assert z1 == pytest.approx(math.log(0.15) - math.log(0.12)) and z2 == pytest.approx(math.log(1.1))


def test_entry_prices_credit_and_trade_check_shape():
    entry = EP.entry_prices_daily({"short_put": 60.0, "long_put": 30.0, "short_call": 50.0, "long_call": 20.0})
    assert entry == {"short_put": 57.0, "long_put": 31.5, "short_call": 47.5, "long_call": 21.0}
    credit, ml = EP.condor_credit_and_max_loss(entry, {"short_put": 24000, "long_put": 23750, "short_call": 25000, "long_call": 25300})
    assert credit == pytest.approx(52.0) and ml == pytest.approx(300 - 52.0)
