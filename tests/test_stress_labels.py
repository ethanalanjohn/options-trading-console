"""
tests/test_stress_labels.py — the A6 stress LABEL logic (forecast/stress_labels.py).

Every series here is a SYNTHETIC TEST FIXTURE built in this file (constant-vol
toy paths with one planted shock); nothing is written to, or read from, market
history.  The one DB test uses a temp SQLite file with fixture rows.
"""
from __future__ import annotations

import datetime as dt
import math

import pytest

from backend.forecast import stress_labels as SL
from backend.rules import registry

A6 = SL.StressParams(3, 0.25, 2.5, 20, "or")


def _sessions(n, start=dt.date(2030, 1, 1)):           # fixture calendar (weekdays of a future year)
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _fixture(n=60, shock_at=None, shock=0.0, vix_jump_at=None, vix_jump=0.0):
    """Alternating +/-0.5 % returns (sigma ≈ 0.51 %), VIX flat at 15; optional shocks."""
    ss = _sessions(n)
    px, close = 100.0, {}
    for i, d in enumerate(ss):
        if i:
            r = 0.005 if i % 2 else -0.005
            if shock_at is not None and i == shock_at:
                r = shock
            px *= math.exp(r)
        close[d] = px
    vix = {d: 15.0 for d in ss}
    if vix_jump_at is not None:
        for d in ss[vix_jump_at:]:
            vix[d] = 15.0 * (1 + vix_jump)
    return ss, close, vix


def test_params_come_from_the_template_block():
    se = registry.primary_rules(3)[0].template.stress_event
    p = SL.StressParams.from_definition(se)
    assert (p.horizon_sessions, p.vix_rise_frac, p.sigma_multiple, p.sigma_lookback, p.combine) == (3, 0.25, 2.5, 20, "or")


def test_quiet_fixture_is_all_zero_once_history_suffices():
    ss, c, v = _fixture()
    rows = SL.label_series(ss, c, v, A6)
    assert all(r.label is None for r in rows[:20])           # sigma needs 20 prior returns
    known = [r for r in rows if r.label is not None]
    assert known and all(r.label is False for r in known)
    assert all(r.label is None for r in rows[-3:])            # window runs past the data
    assert SL.trigger_sessions(ss, c, v, A6) == []


def test_move_leg_fires_for_the_three_sessions_before_a_shock():
    ss, c, v = _fixture(shock_at=40, shock=-0.03)            # ~6 sigma
    rows = SL.label_series(ss, c, v, A6)
    on = [i for i, r in enumerate(rows) if r.label]
    assert on == [37, 38, 39]
    assert all(rows[i].move_leg and rows[i].vix_leg is False for i in on)
    assert rows[40].label is False                           # the shock day itself is not in its own window
    tr = SL.trigger_sessions(ss, c, v, A6)
    assert [t["session"] for t in tr] == [ss[40]] and tr[0]["triggers"] == {"MOVE"}


def test_move_threshold_is_inclusive_and_sigma_excludes_the_tested_return():
    ss, c, v = _fixture()
    r = SL.returns(ss, c)
    sg = SL.trailing_sigma(r, 40, 20)
    assert sg == pytest.approx(SL.trailing_sigma(r, 41, 20), rel=0.2)
    ss2, c2, v2 = _fixture(shock_at=40, shock=2.5 * sg * 1.0000001)
    assert SL.label_series(ss2, c2, v2, A6)[39].move_leg is True
    ss3, c3, v3 = _fixture(shock_at=40, shock=2.5 * sg * 0.999)
    assert SL.label_series(ss3, c3, v3, A6)[39].move_leg is False


def test_vix_leg_uses_the_decision_close_and_25_percent_inclusive():
    ss, c, v = _fixture(vix_jump_at=45, vix_jump=0.25)
    rows = SL.label_series(ss, c, v, A6)
    assert [i for i, r in enumerate(rows) if r.vix_leg] == [42, 43, 44]
    assert rows[44].vix_max_rise_next == pytest.approx(0.25)
    ss, c, v = _fixture(vix_jump_at=45, vix_jump=0.249)
    assert not any(r.vix_leg for r in SL.label_series(ss, c, v, A6))


def test_vix_rise_built_over_two_sessions_counts_from_the_base():
    ss, c, v = _fixture()
    v = dict(v)
    v[ss[41]], v[ss[42]] = 17.0, 19.0                          # +13 %, then +11.8 %: +26.7 % vs the 15.0 base
    rows = SL.label_series(ss, c, v, A6)
    assert rows[40].vix_leg is True and rows[39].vix_leg is True and rows[41].vix_leg is False


def test_missing_vix_never_becomes_a_zero_label():
    ss, c, v = _fixture()
    v = dict(v)
    del v[ss[42]]
    rows = SL.label_series(ss, c, v, A6)
    assert rows[40].vix_leg is None and rows[40].move_leg is False and rows[40].label is None
    ss, c, v = _fixture(shock_at=42, shock=0.04)
    v = dict(v)
    del v[ss[41]]
    assert SL.label_series(ss, c, v, A6)[40].label is True     # a True leg decides regardless


def test_missing_close_breaks_returns_instead_of_spanning_the_gap():
    ss, c, v = _fixture()
    c = dict(c)
    del c[ss[30]]
    r = SL.returns(ss, c)
    assert r[30] is None and r[31] is None and r[32] is not None
    assert SL.trailing_sigma(r, 45, 20) is None and SL.trailing_sigma(r, 52, 20) is not None


def test_combine_and_requires_both_legs():
    ss, c, v = _fixture(shock_at=40, shock=-0.03)
    p_and = SL.StressParams(3, 0.25, 2.5, 20, "and")
    assert not any(r.label for r in SL.label_series(ss, c, v, p_and))
    ss, c, v = _fixture(shock_at=40, shock=-0.03, vix_jump_at=40, vix_jump=0.30)
    assert [i for i, r in enumerate(SL.label_series(ss, c, v, p_and)) if r.label] == [37, 38, 39]


def test_alternative_readings_are_selectable():
    ss, c, v = _fixture()
    v = dict(v)
    v[ss[41]], v[ss[42]] = 13.0, 16.5                          # dips then rises 26.9 % from the dip, +10 % vs base
    prim = SL.label_series(ss, c, v, A6)[40]
    alt = SL.label_series(ss, c, v, SL.StressParams(3, 0.25, 2.5, 20, "or",
                                                    vix_base=SL.VIX_BASE_ANY_IN_WINDOW))[40]
    assert prim.vix_leg is False and alt.vix_leg is True
    with pytest.raises(ValueError):
        SL.StressParams(3, 0.25, 2.5, 20, "or", vix_base="nonsense")


def test_episodes_cluster_triggers_within_the_horizon():
    ss, c, v = _fixture(n=90, shock_at=40, shock=-0.03)
    c = dict(c)
    # second shock 2 sessions later (same episode) and a third 20 sessions later (new episode)
    for k, extra in ((42, 0.03), (62, -0.035)):
        f = math.exp(extra - (0.005 if k % 2 else -0.005))
        for d in ss[k:]:
            c[d] *= f
    tr = SL.trigger_sessions(ss, c, v, A6)
    eps = SL.episodes(tr, 3)
    assert len(eps) == 2 and eps[0].start == ss[40] and ss[42] in eps[0].sessions and eps[1].start == ss[62]
    assert eps[0].trigger == "MOVE" and eps[0].max_abs_move == pytest.approx(0.03, rel=1e-6)


def test_load_history_reads_fixture_db_and_stops_at_last_bhavcopy_date(tmp_path):
    from sqlalchemy import create_engine, text
    eng = create_engine(f"sqlite:///{tmp_path / 'fixture.db'}")
    ss = _sessions(5)
    with eng.begin() as cx:
        cx.execute(text("CREATE TABLE fo_bhavcopy_row (trade_date TEXT, symbol TEXT)"))
        cx.execute(text("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, close REAL)"))
        cx.execute(text("CREATE TABLE india_vix_daily (date TEXT, close REAL)"))
        for i, d in enumerate(ss[:4]):
            cx.execute(text("INSERT INTO fo_bhavcopy_row VALUES (:d, 'NIFTY')"), {"d": d.isoformat()})
        for i, d in enumerate(ss):
            cx.execute(text("INSERT INTO daily_ohlc VALUES ('NIFTY', :d, :c)"), {"d": d.isoformat(), "c": 100 + i})
            if i != 2:
                cx.execute(text("INSERT INTO india_vix_daily VALUES (:d, 15)"), {"d": d.isoformat()})
    sessions, nifty, vix, notes = SL.load_history(eng)
    assert sessions == ss[:4] and ss[4] not in nifty                     # a possibly open session is excluded
    assert notes["sessions_without_vix_close"] == [ss[2].isoformat()]
    assert notes["excluded_after_through"] == [ss[4].isoformat()]


def test_script_refuses_to_overwrite(tmp_path):
    from scripts import label_stress_episodes as S
    res = {"notes": {"through": "2030-01-08"}, "params": A6, "rows": [], "episodes": [],
           "approval": {"approval_status": "APPROVED"}}
    S.write_csvs(res, tmp_path)
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        S.write_csvs(res, tmp_path)


def test_non_decision_session_stays_in_the_series_but_gets_no_label_row():
    ss, c, v = _fixture(shock_at=40, shock=-0.03)
    special = ss[38]                                           # fixture date treated as a special session
    full = {r.session: r for r in SL.label_series(ss, c, v, A6)}
    skip = {r.session: r for r in SL.label_series(ss, c, v, A6, non_decision={special})}
    assert special not in skip and set(full) - set(skip) == {special}
    for d, r in skip.items():                                  # nothing else changes: same series, same windows
        assert r == full[d], d
    assert skip[ss[37]].label is True and skip[ss[37]].window_end == ss[40]   # the window still counts ss[38]


def test_muhurat_sessions_are_cited_and_reported_by_load_history(tmp_path):
    from sqlalchemy import create_engine, text
    assert set(SL.MUHURAT_SESSIONS) == {dt.date(2021, 11, 4), dt.date(2022, 10, 24), dt.date(2024, 11, 1),
                                        dt.date(2025, 10, 21)}
    for d, info in SL.MUHURAT_SESSIONS.items():
        assert info["url"].startswith("https://") and "nseindia.com/content/circulars/" in info["url"]
        assert info["circular"] and info["hours_ist"]
    eng = create_engine(f"sqlite:///{tmp_path / 'fixture.db'}")
    days = [dt.date(2025, 10, 20), dt.date(2025, 10, 21), dt.date(2025, 10, 23)]   # fixture rows only
    with eng.begin() as cx:
        cx.execute(text("CREATE TABLE fo_bhavcopy_row (trade_date TEXT, symbol TEXT)"))
        cx.execute(text("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, close REAL)"))
        cx.execute(text("CREATE TABLE india_vix_daily (date TEXT, close REAL)"))
        for i, d in enumerate(days):
            if i != 1:
                cx.execute(text("INSERT INTO fo_bhavcopy_row VALUES (:d, 'NIFTY')"), {"d": d.isoformat()})
            cx.execute(text("INSERT INTO daily_ohlc VALUES ('NIFTY', :d, :c)"), {"d": d.isoformat(), "c": 100 + i})
            cx.execute(text("INSERT INTO india_vix_daily VALUES (:d, 15)"), {"d": d.isoformat()})
    sessions, nifty, vix, notes = SL.load_history(eng)
    assert dt.date(2025, 10, 21) in sessions                   # kept in the series ...
    assert list(notes["non_decision_sessions"]) == ["2025-10-21"]
    assert "NSE/FAOP/70320" in notes["non_decision_sessions"]["2025-10-21"]
    from scripts import label_stress_episodes as S
    res = S.run(eng)
    assert dt.date(2025, 10, 21) not in {r.session for r in res["rows"]}   # ... but no decision label row
    assert {r.session for r in res["rows"]} == {dt.date(2025, 10, 20), dt.date(2025, 10, 23)}
