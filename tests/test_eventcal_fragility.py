"""
tests/test_eventcal_fragility.py — Surprise Vulnerability (SV), Stage 4.

Binding: EVENT_RISK_SCORING_METHODOLOGY.md §6 (components, > 2 core UNKNOWN ⇒
SV UNKNOWN) and §9 (252 prior observations strictly before the ranked
session, minimum 120); CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stage 4
acceptance (d): deleting the SV inputs for a date makes SV UNKNOWN, not LOW.
Product display bands 0–19 LOW … 80–100 EXTREME.

Every percentile component reads vol_feature_history (the backfilled
bhavcopy_eod series, history/vol_features.py) ALONE — never live
feature_snapshot values (the pre-set validation failed the live derived
features); feature_snapshot feeds only the regime component.

All offline on a synthetic temp DB with the real schema (ORM models + the
forecast registry + vol_feature_history with its append-only triggers), the
real rules-toml HAR forecaster and the real authorise_point_forecast.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import random
from typing import Optional

import numpy as np

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.db.models import Base, ChainSnapshot, DailyOHLC, FeatureSnapshot, IndiaVixDaily
from backend.eventcal import fragility as F
from backend.feed.calendar import is_trading_day, previous_trading_day
from backend.forecast import registry as FR
from backend.forecast.rv import forecasters_from_rules_toml
from backend.history import vol_features as VF
from backend.rules.registry import load_model_config

D = dt.date(2026, 11, 13)                       # a Friday session
PREV = previous_trading_day(D)                   # 2026-11-12
N_FEATURE_SESSIONS = 300
N_VIX_SESSIONS = 400
N_HIST_SESSIONS = 300


def _sessions(start: dt.date, end_excl: dt.date) -> list[dt.date]:
    out, d = [], start
    while d < end_excl:
        if is_trading_day(d):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _build(path, *, seed: int = 7, with_registry: bool = True, n_feat: int = N_FEATURE_SESSIONS,
           n_vix: int = N_VIX_SESSIONS, n_hist: Optional[int] = N_HIST_SESSIONS):
    """n_hist = None: no vol_feature_history table at all (a fresh DB)."""
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng, tables=[ChainSnapshot.__table__, FeatureSnapshot.__table__,
                                          IndiaVixDaily.__table__, DailyOHLC.__table__])
    FR.ensure_tables(eng)
    rng = random.Random(seed)
    bars_days = _sessions(dt.date(2023, 1, 2), D)
    with eng.begin() as c:
        px = 18000.0
        rows = []
        for d in bars_days:
            r = rng.gauss(0, 0.01)
            o = px
            px = px * math.exp(r)
            rows.append({"s": "NIFTY", "d": d.isoformat(), "o": o, "h": max(o, px) * 1.003,
                         "l": min(o, px) * 0.997, "c": px})
        c.execute(text("INSERT INTO daily_ohlc (symbol, date, open, high, low, close) "
                       "VALUES (:s, :d, :o, :h, :l, :c)"), rows)
        before = bars_days
        vix_days = before[-n_vix:]
        c.execute(text("INSERT INTO india_vix_daily (date, close, source, ingested_at) VALUES (:d, :c, 'test', 'x')"),
                  [{"d": d.isoformat(), "c": 12.0 + 6.0 * rng.random()} for d in vix_days])
        feat_days = before[-n_feat:]
        for i, d in enumerate(feat_days):
            _insert_feature(c, d, rng, sid=i + 1)
    if n_hist is not None:
        VF.ensure_tables(eng)
        with eng.begin() as c:
            for d in (before[-n_hist:] if n_hist else []):
                _insert_hist(c, d, rng)
    if with_registry:
        _register(eng, before[-300:])
    return eng


def _insert_feature(c, d: dt.date, rng, *, sid: int, hhmm: str = "15:30", dte: float = 5.0, **over):
    ts = f"{d.isoformat()}T{hhmm}:00+05:30"
    expiry = (d + dt.timedelta(days=int(dte))).isoformat()
    c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, dte_cal, dte_eff, source, status) "
                   "VALUES (:id, :tu, :ti, 'NIFTY', :e, :dc, :de, 'test', 'ok')"),
              {"id": sid, "tu": ts, "ti": ts, "e": expiry, "dc": dte, "de": dte / 252.0 * 0.8})
    vals = {"iv_atm": 0.10 + 0.08 * rng.random(), "iv_percentile": 100 * rng.random(), "rv_20": 0.12,
            "vrp": rng.gauss(0, 0.02), "vrp_z": rng.gauss(0, 1), "ts_slope": rng.gauss(-0.01, 0.01),
            "rr_25_z": rng.gauss(0, 1), "regime": "R1", "regime_confidence": 0.6, "event_flag": 0.0}
    vals.update(over)
    cols = ", ".join(["snapshot_id", *vals])
    c.execute(text(f"INSERT INTO feature_snapshot ({cols}) VALUES (:sid, {', '.join(':' + k for k in vals)})"),
              {"sid": sid, **vals})


def _insert_hist(c, d: dt.date, rng, **over):
    """One vol_feature_history row (the backfill's shape), raw + stored derived columns."""
    vals = {"symbol": "NIFTY", "date": d.isoformat(), "source": VF.SOURCE, "data_tier": VF.DATA_TIER,
            "tenor_series": VF.TENOR_SERIES, "known_after_ts_ist": VF.known_after(d),
            "expiry": (d + dt.timedelta(days=6)).isoformat(), "dte_cal": 6, "t_years": 4.0 / 252.0,
            "iv_atm": 0.10 + 0.08 * rng.random(), "rv_20": 0.12, "vrp": rng.gauss(0, 0.02),
            "ts_slope": rng.gauss(-0.01, 0.01), "rr_25": rng.gauss(-0.03, 0.01),
            "iv_percentile": 100 * rng.random(), "vrp_z": rng.gauss(0, 1), "rr_25_z": rng.gauss(0, 1),
            "null_reasons": "{}", "inputs": "{}", "inputs_sha256": "0" * 64, "code_sha256": "0" * 64,
            "method_version": VF.METHOD_VERSION, "computed_at": "2026-11-14T00:00:00+00:00"}
    vals.update(over)
    c.execute(text(f"INSERT INTO {VF.TABLE} ({', '.join(vals)}) VALUES ({', '.join(':' + k for k in vals)})"), vals)


def _hist_exec(eng, sql: str, **kw):
    """Mutate the synthetic vol_feature_history (test only: its append-only
    triggers are dropped first; production code never updates it)."""
    with eng.begin() as c:
        c.execute(text("DROP TRIGGER IF EXISTS trg_vfh_no_update"))
        c.execute(text("DROP TRIGGER IF EXISTS trg_vfh_no_delete"))
        c.execute(text(sql), kw)


def _register(eng, end_dates, *, status: str = "OOS_EVALUATED"):
    prim = forecasters_from_rules_toml()[load_model_config()["forecasters"]["IV_PREMIUM"]["primary_model"]]
    with Session(eng) as db:
        FR.register_model(db, model_id=prim.model_id, version=prim.version, config_hash=prim.hash,
                          kind="point_forecast", target="rv", config=prim.cfg, status=status,
                          metrics={"authorisation": {"target_end_dates": [d.isoformat() for d in end_dates]}},
                          trained_until=end_dates[-1])
        db.commit()


def _sv(eng, d: dt.date = D) -> dict:
    with Session(eng) as db:
        return F.surprise_vulnerability(db, d)


def _comp(res: dict, name: str) -> dict:
    return next(c for c in res["components"] if c["name"] == name)


def _exec(eng, sql: str, **kw):
    with eng.begin() as c:
        c.execute(text(sql), kw)


@pytest.fixture
def eng(tmp_path):
    return _build(tmp_path / "sv.db")


# ── pure helpers ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("score,band", [(0.0, "LOW"), (19.9, "LOW"), (20.0, "MODERATE"), (39.9, "MODERATE"),
                                        (40.0, "ELEVATED"), (59.9, "ELEVATED"), (60.0, "HIGH"), (79.9, "HIGH"),
                                        (80.0, "EXTREME"), (100.0, "EXTREME"), (None, "UNKNOWN"),
                                        (float("nan"), "UNKNOWN")])
def test_display_bands(score, band):
    assert F.display_band(score) == band


def test_percentile_known_answer_synthetic_series():
    w = list(range(1, 201))                                   # 1..200
    assert F.percentile_of(150.5, w) == pytest.approx(0.75)
    assert F.percentile_of(0.0, w) == 0.0
    assert F.percentile_of(201.0, w) == 1.0
    assert F.percentile_of(100.0, w) == pytest.approx(99 / 200)    # strict-less (compute_features convention)
    series = [float(i) for i in range(400)]
    win = F.trailing_window(series, 300)
    assert len(win) == F.WINDOW_OBS == 252
    assert win[-1] == 299.0 and win[0] == 48.0                # strictly before position 300
    assert 300.0 not in win
    assert F.trailing_window([1.0, None, float("nan"), 2.0, 3.0], 4) == [1.0, 2.0]


# ── the full computation ─────────────────────────────────────────────────────

def test_full_history_gives_ok_score_with_provisional_label_and_disclaimer(eng):
    r = _sv(eng)
    assert r["state"] == "OK" and r["provisional"] is True and r["label"] == "PROVISIONAL"
    assert r["disclaimer"] == "Measures fragility if a shock occurs; not the probability of an unforeseen event"
    assert "NOT a probability" in r["semantics"]
    assert r["data_through"] == PREV.isoformat() and r["as_of"].startswith("2026-11-13T15:00:00")
    names = [c["name"] for c in r["components"]]
    assert names == list(F.CORE)
    unk = [u["name"] for u in r["unknown_components"]]
    assert unk == ["liquidity_stress"]                         # never evaluable in Stage 4, says why
    assert "check_strategy_liquidity" in r["unknown_components"][0]["reason"]
    ok = [c for c in r["components"] if c["state"] == "OK"]
    assert len(ok) == 8
    for c in ok:
        assert 0.0 <= c["score"] <= 1.0
        if c["direction"] != "direct":
            assert c["window_n"] == 252 and 0.0 <= c["percentile"] <= 1.0
            exp = c["percentile"] if c["direction"] == "pct" else 1 - c["percentile"]
            assert c["score"] == pytest.approx(exp)
    assert r["score"] == round(100 * sum(c["score"] for c in ok) / len(ok), 1)
    assert sum(c["contribution"] for c in ok) == pytest.approx(r["score"], abs=0.05)
    assert r["band"] == F.display_band(r["score"])
    assert {n["name"] for n in r["not_computed"]} == {"market_breadth", "multi_expiry_term_curve",
                                                      "consensus_dispersion", "spot_forward_basis"}
    assert all(n["state"] == "NOT_COMPUTED" and n["reason"] for n in r["not_computed"])
    # drivers: top three by contribution, plain-English
    assert len(r["drivers"]) == 3
    contribs = [d["contribution"] for d in r["drivers"]]
    assert contribs == sorted(contribs, reverse=True)
    assert contribs[0] == max(c["contribution"] for c in ok)
    assert all(isinstance(d["text"], str) and d["text"] for d in r["drivers"])
    json.dumps(r)                                              # API-serialisable


def test_vix_driver_text_and_known_answer_on_db(tmp_path):
    eng = _build(tmp_path / "k.db")
    # window: 252 prior closes 1..252 (shuffled order), previous session 126.5 ⇒ pct = 126/252
    with eng.connect() as c:
        days = [r[0] for r in c.execute(text("SELECT date FROM india_vix_daily WHERE date < :p ORDER BY date"),
                                        {"p": PREV.isoformat()})][-252:]
    vals = list(range(1, 253))
    random.Random(1).shuffle(vals)
    for d, v in zip(days, vals):
        _exec(eng, "UPDATE india_vix_daily SET close = :c WHERE date = :d", c=float(v), d=d)
    _exec(eng, "UPDATE india_vix_daily SET close = 126.5 WHERE date = :d", d=PREV.isoformat())
    c = _comp(_sv(eng), "vix_level")
    assert c["state"] == "OK" and c["window_n"] == 252 and c["value"] == 126.5
    assert c["percentile"] == pytest.approx(0.5) and c["score"] == pytest.approx(0.5)
    assert c["driver_text"] == "India VIX (126.50) in its 50th percentile of the prior 252 sessions"


# ── Stage-4 acceptance (d) ───────────────────────────────────────────────────

PREV_ROW = "(SELECT id FROM chain_snapshot WHERE substr(ts_ist, 1, 10) = :d)"


def test_acceptance_d_deleting_the_sv_inputs_makes_sv_unknown_not_low(eng):
    before = _sv(eng)
    assert before["state"] == "OK"
    _hist_exec(eng, f"DELETE FROM {VF.TABLE} WHERE date = :d", d=PREV.isoformat())
    r = _sv(eng)
    assert r["state"] == "UNKNOWN"
    assert r["score"] is None and r["band"] == "UNKNOWN" and r["band"] != "LOW"
    assert r["drivers"] == []
    unk = {u["name"] for u in r["unknown_components"]}
    assert set(F.HISTORY_COMPONENTS) | {"liquidity_stress"} == unk
    for c in r["components"]:
        if c["state"] == "UNKNOWN":
            assert c["score"] is None and c["contribution"] is None and c["reason"]   # never a 0 default
    assert ("no vol_feature_history row for the previous session 2026-11-12"
            in _comp(r, "vrp_z")["reason"])
    assert r["disclaimer"] and r["provisional"] is True and "never LOW" in r["reason"]


def test_deleting_live_feature_snapshot_row_only_affects_regime(eng):
    before = _sv(eng)
    _exec(eng, f"DELETE FROM feature_snapshot WHERE snapshot_id IN {PREV_ROW}", d=PREV.isoformat())
    r = _sv(eng)
    assert [u["name"] for u in r["unknown_components"]] == ["liquidity_stress", "regime"]
    assert "no feature_snapshot row for the previous session" in _comp(r, "regime")["reason"]
    for n in F.HISTORY_COMPONENTS:                              # percentiles never read feature_snapshot
        strip = lambda c: {k: v for k, v in c.items() if k != "contribution"}   # noqa: E731 (1/len(ok) share)
        assert strip(_comp(r, n)) == strip(_comp(before, n)), n
    assert r["state"] == "OK"                                   # exactly 2 UNKNOWN ⇒ still scored


def test_older_row_is_never_substituted_for_a_missing_previous_session(eng):
    _exec(eng, "DELETE FROM india_vix_daily WHERE date = :d", d=PREV.isoformat())
    r = _sv(eng)
    for n in ("vix_level", "vix_change_5d"):
        c = _comp(r, n)
        assert c["state"] == "UNKNOWN" and "no india_vix_daily close for the previous session" in c["reason"]


# ── the backfilled series, alone ─────────────────────────────────────────────

def test_percentile_components_use_the_backfill_only(eng):
    base = _sv(eng)
    assert base["source"] == F.VOL_SOURCE == "vol_feature_history (bhavcopy_eod, method vol_history_v1)"
    assert "NOT used for SV percentiles" in base["history_note"] and "~56 sessions" in base["history_note"]
    assert base["history_backfilled"] is True and base["method"]["history_source"] == F.VOL_SOURCE
    for n in F.HISTORY_COMPONENTS:
        assert F.VOL_SOURCE in _comp(base, n)["source"], n
    # live feature_snapshot values (raw AND derived) and the backfill's STORED
    # derived columns are never read: garbage in all of them changes nothing
    _exec(eng, "UPDATE feature_snapshot SET iv_atm = 9.0, iv_percentile = 0.0, vrp = -9.0, vrp_z = -99.0, "
               "ts_slope = 9.0, rr_25 = 9.0, rr_25_z = 99.0")
    _exec(eng, "UPDATE chain_snapshot SET dte_eff = 1.0")
    _hist_exec(eng, f"UPDATE {VF.TABLE} SET iv_percentile = 0.0, iv_rank = 0.0, vrp_z = -99.0, rr_25_z = 99.0, "
                    "bf_25 = 9.0")
    r = _sv(eng)
    for n in F.HISTORY_COMPONENTS:
        assert _comp(r, n) == _comp(base, n), n
    # ... while the backfill's raw columns do drive them
    _hist_exec(eng, f"UPDATE {VF.TABLE} SET iv_atm = 0.5, ts_slope = 0.5 WHERE date = :d", d=PREV.isoformat())
    r = _sv(eng)
    assert _comp(r, "iv_percentile")["percentile"] == 1.0 and _comp(r, "iv_percentile")["value"] == 0.5
    assert _comp(r, "term_structure_slope")["percentile"] == 1.0


def test_iv_percentile_known_answer_from_backfill_iv_atm(tmp_path):
    eng = _build(tmp_path / "iv.db")
    with eng.connect() as c:
        days = [r[0] for r in c.execute(text(f"SELECT date FROM {VF.TABLE} WHERE date < :p ORDER BY date"),
                                        {"p": PREV.isoformat()})][-252:]
    vals = list(range(1, 253))
    random.Random(3).shuffle(vals)
    for d, v in zip(days, vals):
        _hist_exec(eng, f"UPDATE {VF.TABLE} SET iv_atm = :v WHERE date = :d", v=v / 1000.0, d=d)
    _hist_exec(eng, f"UPDATE {VF.TABLE} SET iv_atm = 0.0325, iv_percentile = 99 WHERE date = :d",
               d=PREV.isoformat())
    c = _comp(_sv(eng), "iv_percentile")
    assert c["window_n"] == 252 and c["value"] == 0.0325
    assert c["percentile"] == pytest.approx(32 / 252) and c["score"] == pytest.approx(1 - 32 / 252)
    assert "Near-expiry ATM IV (3.25%) in its 13th percentile of the prior 252 sessions" in c["driver_text"]


def test_z_scores_recomputed_with_compute_features_formula(eng):
    raw = VF.rows_before(eng, D, limit=F.VOL_HISTORY_ROWS)
    hist = F.vol_series_from_history(raw, complete=True)
    assert [h["date"] for h in hist] == [r["date"] for r in raw]
    for field, zname, k_min in (("vrp", "vrp_z", 10), ("rr_25", "rr_25_z", 5)):
        for i in (0, k_min - 1, k_min, 150, len(hist) - 1):
            d_i = dt.date.fromisoformat(hist[i]["date"])
            lo = (d_i - dt.timedelta(days=600)).isoformat()
            past = np.array([r[field] for r in raw[:i] if r["date"] >= lo and r["iv_atm"] is not None])
            exp = None if past.size < k_min else (raw[i][field] - past.mean()) / past.std()
            got = hist[i][zname]
            assert (got is None and exp is None) or got == pytest.approx(exp, rel=1e-12), (zname, i)
    # a read that does not reach a row's full 600-day lookback gives that row no z (never a truncated window)
    cut = F.vol_series_from_history(raw[-260:], complete=False)
    assert cut[0]["vrp_z"] is None and cut[-1]["vrp_z"] is None   # 260 sessions < 600 calendar days
    # the vrp_z component ranks the recomputed z of the previous session
    vz = _comp(_sv(eng), "vrp_z")
    assert vz["value"] == round(hist[-1]["vrp_z"], 6) and vz["window_n"] == 252


def test_z_values_vectorised_filter_is_bit_identical_to_the_per_window_filter():
    """Stage-4 integration (perf): _z_values filters eligibility once and
    slices per row; the result must equal — exactly, not approximately — the
    per-window Python filter it replaced, including None / NaN / inf inputs in
    the field and in iv_atm, the 600-day lookback and the complete_from cut."""
    rng = random.Random(11)
    day0 = dt.date(2022, 1, 3)
    junk = (None, float("nan"), float("inf"))
    hist = []
    for i in range(900):
        d = (day0 + dt.timedelta(days=i + i // 5 * 2)).isoformat()
        hist.append({"date": d,
                     "iv_atm": rng.choice(junk) if rng.random() < 0.05 else rng.uniform(0.08, 0.3),
                     "vrp": rng.choice(junk) if rng.random() < 0.05 else rng.gauss(0.0, 0.02),
                     "rr_25": rng.choice(junk) if rng.random() < 0.05 else rng.gauss(-0.01, 0.01)})

    def reference(field, complete_from):
        dates = [h["date"] for h in hist]
        out = []
        for i, h in enumerate(hist):
            x = h.get(field)
            lo = (dt.date.fromisoformat(h["date"]) - dt.timedelta(days=600)).isoformat()
            if not F._finite(x) or lo < complete_from:
                out.append(None)
                continue
            k = __import__("bisect").bisect_left(dates, lo)
            past = np.asarray([p[field] for p in hist[k:i] if F._finite(p.get("iv_atm")) and F._finite(p.get(field))],
                              dtype=float)
            if past.size < F.Z_MIN_PRIOR[field]:
                out.append(None)
                continue
            mu, sd = float(past.mean()), float(past.std())
            out.append(float((x - mu) / sd) if sd > 1e-10 else 0.0)
        return out

    for field in ("vrp", "rr_25"):
        for complete_from in ("", hist[0]["date"], hist[300]["date"]):
            got, exp = F._z_values(hist, field, complete_from), reference(field, complete_from)
            assert got == exp, (field, complete_from)          # exact equality (None == None)
            assert any(v is not None for v in got) and any(v is None for v in got)


@pytest.mark.parametrize("empty", [False, True])
def test_absent_or_empty_backfill_is_unknown_with_the_run_the_script_reason(tmp_path, empty):
    eng = _build(tmp_path / "nb.db", n_hist=0 if empty else None)
    with eng.connect() as c:
        tables = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))}
    assert (VF.TABLE in tables) is empty
    r = _sv(eng)                                               # never crashes
    reason = "volatility history not backfilled - run python -m scripts.backfill_vol_history"
    assert F.NOT_BACKFILLED_REASON == reason
    for n in F.HISTORY_COMPONENTS:
        c = _comp(r, n)
        assert c["state"] == "UNKNOWN" and c["reason"] == reason and c["score"] is None, n
    assert r["state"] == "UNKNOWN" and r["score"] is None and r["band"] == "UNKNOWN"
    assert r["reason"].startswith(reason) and r["history_backfilled"] is False
    # the 300-session live feature_snapshot window is present but never used as a fallback
    assert _comp(r, "regime")["state"] == "OK" and _comp(r, "vix_level")["state"] == "OK"


def test_datetime_is_never_passed_to_the_readers(eng, monkeypatch):
    from backend.eventcal import scoring as S
    seen = []
    real = VF.rows_before

    def spy(bind, before, **kw):
        seen.append(before)
        return real(bind, before, **kw)
    monkeypatch.setattr(VF, "rows_before", spy)
    base = _sv(eng)
    with Session(eng) as db:
        fn = S.Inputs(db).sv_fn(D)
        ranged = fn(db, D)
    assert ranged == base
    assert seen and all(type(b) is dt.date for b in seen), seen
    with Session(eng) as db, pytest.raises(TypeError):
        F.surprise_vulnerability(db, dt.datetime(2026, 11, 13, 15, 0))
    with pytest.raises(TypeError):                              # the reader's own guard stays in force
        real(eng, dt.datetime(2026, 11, 13, 15, 0))


def test_range_shared_read_equals_per_date_reads(tmp_path):
    from backend.eventcal import scoring as S
    eng = _build(tmp_path / "rg.db")
    days = _sessions(dt.date(2026, 10, 26), D + dt.timedelta(days=1))
    with Session(eng) as db:
        fn = S.Inputs(db).sv_fn(days[-1])
        for d in days:
            assert fn(db, d) == F.surprise_vulnerability(db, d), d


# ── point in time ────────────────────────────────────────────────────────────

def test_same_day_and_future_rows_never_read(eng):
    base = _sv(eng)
    assert base["state"] == "OK"
    # add extreme rows dated D (incl. an intraday D row BEFORE the 15:00
    # decision, and a backfill row dated D) and after D to every input table:
    # output must be bit-identical
    future = _sessions(D, D + dt.timedelta(days=10))
    assert future[0] == D
    with eng.begin() as c:
        for i, d in enumerate(future):
            c.execute(text("INSERT INTO india_vix_daily (date, close, source, ingested_at) "
                           "VALUES (:d, 999, 'test', 'x')"), {"d": d.isoformat()})
            c.execute(text("INSERT INTO daily_ohlc (symbol, date, open, high, low, close) "
                           "VALUES ('NIFTY', :d, 1, 1, 1, 1)"), {"d": d.isoformat()})
            _insert_feature(c, d, random.Random(i), sid=80000 + i, iv_atm=5.0, iv_percentile=0.0, vrp_z=-50.0,
                            ts_slope=9.0, rr_25_z=40.0, regime="R5")
            _insert_hist(c, d, random.Random(i), iv_atm=5.0, vrp=-9.0, ts_slope=9.0, rr_25=9.0)
        _insert_feature(c, D, random.Random(0), sid=99999, hhmm="10:00", vrp_z=-80.0, regime="R5")
    assert _sv(eng) == base


def test_backfill_row_dated_d_is_invisible_for_decision_d(eng):
    base = _sv(eng)
    with eng.begin() as c:
        _insert_hist(c, D, random.Random(5), iv_atm=0.9, vrp=-0.9, ts_slope=0.9, rr_25=0.9)
    assert _sv(eng) == base
    nxt = _sv(eng, D + dt.timedelta(days=3))                  # Monday: row D is the ranked observation
    assert _comp(nxt, "iv_percentile")["observation_date"] == D.isoformat()
    assert _comp(nxt, "iv_percentile")["value"] == 0.9


def test_ranked_observation_is_not_in_its_own_window(eng):
    # previous session at a new all-time high: pct = 1.0 exactly only if its
    # own value is excluded (included, strict-less would give 251/252)
    _exec(eng, "UPDATE india_vix_daily SET close = 500 WHERE date = :d", d=PREV.isoformat())
    _hist_exec(eng, f"UPDATE {VF.TABLE} SET vrp = 9.0 WHERE date = :d", d=PREV.isoformat())
    r = _sv(eng)
    assert _comp(r, "vix_level")["percentile"] == 1.0
    vz = _comp(r, "vrp_z")
    assert vz["percentile"] == 1.0 and vz["score"] == 0.0     # direction 1 − pct
    assert vz["window_n"] == 252


def test_window_reads_history_before_previous_session(eng):
    r0 = _comp(_sv(eng), "vix_level")
    # raise every window value above the ranked close ⇒ percentile 0
    _exec(eng, "UPDATE india_vix_daily SET close = 1000 WHERE date < :d", d=PREV.isoformat())
    r1 = _comp(_sv(eng), "vix_level")
    assert r0["percentile"] > 0.0 and r1["percentile"] == 0.0 and r1["value"] == r0["value"]


# ── §9 minimum observations ──────────────────────────────────────────────────

@pytest.mark.parametrize("prior,state", [(119, "UNKNOWN"), (120, "OK")])
def test_min_obs_rule(tmp_path, prior, state):
    eng = _build(tmp_path / "m.db", n_vix=prior + 1)           # + the ranked previous session itself
    c = _comp(_sv(eng), "vix_level")
    assert c["state"] == state
    if state == "UNKNOWN":
        assert c["reason"] == f"only 119 prior India VIX closes before {PREV} (need 120, methodology §9)"
        assert c["score"] is None
    else:
        assert c["window_n"] == 120


@pytest.mark.parametrize("prior,state", [(119, "UNKNOWN"), (120, "OK")])
def test_min_obs_rule_on_the_backfill_series(tmp_path, prior, state):
    eng = _build(tmp_path / "mh.db", n_hist=prior + 1)
    c = _comp(_sv(eng), "iv_percentile")
    assert c["state"] == state
    if state == "UNKNOWN":
        assert c["reason"] == (f"only 119 prior sessions of vol_feature_history.iv_atm before {PREV} "
                               f"(need 120, methodology §9)")
    else:
        assert c["window_n"] == 120


def test_min_obs_feature_components(tmp_path):
    eng = _build(tmp_path / "f.db", n_hist=100)
    r = _sv(eng)
    for n in F.HISTORY_COMPONENTS:
        c = _comp(r, n)
        assert c["state"] == "UNKNOWN" and "need 120" in c["reason"], (n, c["reason"])
    assert r["state"] == "UNKNOWN" and r["score"] is None and r["band"] == "UNKNOWN"


# ── §6 > 2 core UNKNOWN rule ─────────────────────────────────────────────────

def test_more_than_two_unknown_core_components_makes_sv_unknown(tmp_path):
    eng = _build(tmp_path / "u.db", with_registry=False)       # RV gap not authorised (+ liquidity) = 2
    r = _sv(eng)
    assert [u["name"] for u in r["unknown_components"]] == ["realised_vol_gap", "liquidity_stress"]
    assert "not authorised" in _comp(r, "realised_vol_gap")["reason"]
    assert r["state"] == "OK" and r["score"] is not None       # exactly 2 ⇒ still scored
    _hist_exec(eng, f"UPDATE {VF.TABLE} SET rr_25 = NULL WHERE date = :d", d=PREV.isoformat())
    r = _sv(eng)
    assert len(r["unknown_components"]) == 3
    assert "rr_25_z (recomputed from vol_feature_history.rr_25) is NULL" in _comp(r, "skew_richness")["reason"]
    assert r["state"] == "UNKNOWN" and r["score"] is None and r["band"] == "UNKNOWN"
    assert "3 of 9 core components UNKNOWN" in r["reason"]
    assert r["disclaimer"] == F.DISCLAIMER


def test_rv_gap_requires_authorise_point_forecast(tmp_path):
    eng = _build(tmp_path / "r.db", with_registry=False)
    _register(eng, _sessions(dt.date(2026, 10, 1), D)[:10])   # only 10 OOS target windows before D
    c = _comp(_sv(eng), "realised_vol_gap")
    assert c["state"] == "UNKNOWN"
    assert "only 10 OOS-scored forecasts with targets ending before 2026-11-13 (need 250)" in c["reason"]
    eng2 = _build(tmp_path / "r2.db")
    c2 = _comp(_sv(eng2), "realised_vol_gap")
    assert c2["state"] == "OK" and c2["window_n"] == 252 and "RV_HAR_V1" in c2["source"]
    assert F.VOL_SOURCE in c2["source"]
    # the IV side is the backfill's iv_atm: raising it lowers the gap by exactly that much
    _hist_exec(eng2, f"UPDATE {VF.TABLE} SET iv_atm = iv_atm + 0.05 WHERE date = :d", d=PREV.isoformat())
    c3 = _comp(_sv(eng2), "realised_vol_gap")
    assert c3["value"] == pytest.approx(c2["value"] - 0.05, abs=1e-6)


# ── directions and the regime map ────────────────────────────────────────────

def test_term_structure_backwardation_is_fragile(eng):
    # stored ts_slope = iv_atm − VIX, positive = backwardation (inverted curve) ⇒ fragile
    _hist_exec(eng, f"UPDATE {VF.TABLE} SET ts_slope = 0.2 WHERE date = :d", d=PREV.isoformat())
    c = _comp(_sv(eng), "term_structure_slope")
    assert c["direction"] == "pct" and c["percentile"] == 1.0 and c["score"] == 1.0


def test_regime_map_r6_reclassified_and_r7_without_confidence_unknown(eng):
    q = PREV_ROW
    _exec(eng, f"UPDATE feature_snapshot SET regime = 'R5' WHERE snapshot_id IN {q}", d=PREV.isoformat())
    c = _comp(_sv(eng), "regime")
    assert c["value"] == "R5" and c["score"] == 1.0 and c["direction"] == "direct"
    _exec(eng, f"UPDATE feature_snapshot SET regime = 'R6', event_flag = 1.0 WHERE snapshot_id IN {q}",
          d=PREV.isoformat())
    c = _comp(_sv(eng), "regime")
    assert c["state"] == "OK" and c["value"] != "R6" and "re-classified with event_flag = 0" in c["reason"]
    _exec(eng, f"UPDATE feature_snapshot SET regime = 'R7', regime_confidence = 0 WHERE snapshot_id IN {q}",
          d=PREV.isoformat())
    c = _comp(_sv(eng), "regime")
    assert c["state"] == "UNKNOWN" and "pricing state unknown" in c["reason"]


def test_intraday_collapse_takes_latest_in_session_near_tenor_row(eng):
    # regime (the one live input): a far-tenor row and an after-hours row on
    # PREV must not replace the 15:30 near-tenor row
    with eng.begin() as c:
        _insert_feature(c, PREV, random.Random(0), sid=90001, hhmm="15:35", dte=30.0, regime="R5")
        _insert_feature(c, PREV, random.Random(0), sid=90002, hhmm="21:00", dte=5.0, regime="R5")
    assert _comp(_sv(eng), "regime")["value"] == "R1"
    with eng.begin() as c:                                     # a later in-session near row wins
        _insert_feature(c, PREV, random.Random(0), sid=90003, hhmm="15:40", dte=5.0, regime="R5")
    assert _comp(_sv(eng), "regime")["value"] == "R5"


def test_non_trading_decision_date_reads_only_through_previous_session(eng):
    sat = dt.date(2026, 11, 14)
    r = _sv(eng, sat)
    assert r["data_through"] == previous_trading_day(sat).isoformat() == D.isoformat()
    # nothing dated D exists in this DB, so the previous-session rows are missing ⇒ UNKNOWN, never stale
    assert r["state"] == "UNKNOWN" and r["band"] == "UNKNOWN"
