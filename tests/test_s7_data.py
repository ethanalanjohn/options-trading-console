"""
tests/test_s7_data.py — forecast/s7_data.py (S7 touch builder): the structure
sample, its touch label and its cache, on SYNTHETIC fixture rows only (a
small sqlite file with a flat option chain priced by Black-76 so the 16-delta
selector has something to select).  No market history is read.
"""
from __future__ import annotations

import datetime as dt
import math
import sqlite3

import pytest

from backend.forecast import s7_data as SD
from backend.forecast.s7_contracts import ResearchData, StructureSample

SESS = [dt.date(2030, 3, 2) + dt.timedelta(days=i) for i in range(0, 40) if (dt.date(2030, 3, 2) + dt.timedelta(days=i)).weekday() < 5]
EXPIRY = dt.date(2030, 3, 19)         # Tuesday; D = 2030-03-05 → 14 calendar DTE


def _chain_rows(D: dt.date, spot: float, sigma: float = 0.15):
    """A full traded Black-76 chain on the 50-point grid for EXPIRY."""
    from backend.quant import pricing
    T = pricing.time_to_expiry(dt.datetime.combine(D, dt.time(15, 30)), EXPIRY)
    r, q = pricing.default_rate(), pricing.default_dividend_yield()
    F = spot * math.exp((r - q) * T)
    rows = []
    for k in range(int(spot * 0.85 // 50) * 50, int(spot * 1.15 // 50) * 50 + 50, 50):
        for ot in ("CE", "PE"):
            px = pricing.price_option(F, float(k), T, r, sigma, ot).price
            rows.append(("NIFTY", D.isoformat(), EXPIRY.isoformat(), float(k), ot, round(px, 2), 1000, 5000, 1, 65, spot, "OPTIDX"))
    return rows


@pytest.fixture
def fixture_db(tmp_path):
    p = tmp_path / "fx.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL)")
    c.execute("CREATE TABLE india_vix_daily (date TEXT, close REAL)")
    c.execute("CREATE TABLE fo_bhavcopy_row (symbol TEXT, trade_date TEXT, expiry TEXT, strike REAL, opt_type TEXT, close REAL, "
              "volume INTEGER, oi INTEGER, traded INTEGER, lot_size INTEGER, underlying_price REAL, instrument TEXT)")
    spot = 20000.0
    for i, d in enumerate(SESS):
        # a quiet drift; one session (index 9 = 2030-03-14) spikes up to 21500 high
        c_ = spot + 10 * i
        hi = c_ + 40 if i != 9 else 21500.0
        lo = c_ - 40
        c.execute("INSERT INTO daily_ohlc VALUES ('NIFTY', ?, ?, ?, ?, ?)", (d.isoformat(), c_, hi, lo, c_))
        c.execute("INSERT INTO india_vix_daily VALUES (?, 14.0)", (d.isoformat(),))
    for d in SESS[:5]:
        c.executemany("INSERT INTO fo_bhavcopy_row VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", _chain_rows(d, spot))
    c.commit()
    c.close()
    return p


def _data(p):
    from backend.history.store import make_engine
    return ResearchData(make_engine(p, read_only=True))


def test_touch_label_pure_rules():
    ohlc = {SESS[i]: (100, 110 if i == 3 else 100, 90, 100) for i in range(6)}
    touched, first, notes = SD.touch_label(ohlc, SESS[:6], SESS[0], SESS[5], 85.0, 105.0)
    assert touched is True and first == SESS[3]
    touched, first, _ = SD.touch_label(ohlc, SESS[:6], SESS[0], SESS[2], 85.0, 105.0)     # window before the spike
    assert touched is False and first is None
    touched, _, _ = SD.touch_label(ohlc, SESS[:6], SESS[0], SESS[5], 95.0, 115.0)          # low 90 ≤ 95 on D+1
    assert touched is True
    # the decision session itself is NOT in the window
    ohlc2 = {SESS[0]: (100, 200, 0, 100), **{SESS[i]: (100, 100, 100, 100) for i in range(1, 4)}}
    assert SD.touch_label(ohlc2, SESS[:4], SESS[0], SESS[3], 90.0, 110.0)[0] is False
    # a missing bar inside the window → unknown, never 'no touch'
    ohlc3 = {SESS[i]: (100, 100, 100, 100) for i in range(4) if i != 2}
    t, _, notes = SD.touch_label(ohlc3, SESS[:4], SESS[0], SESS[3], 90.0, 110.0)
    assert t is None and "missing" in notes[0]
    ohlc4 = {SESS[i]: (100, None, 100, 100) for i in range(4)}
    assert SD.touch_label(ohlc4, SESS[:4], SESS[0], SESS[3], 90.0, 110.0)[0] is None


def test_time_exit_session_requires_the_series_to_reach_the_expiry():
    E, src = SD.time_exit_session(EXPIRY, SESS)
    assert E == dt.date(2030, 3, 18) and "session list" in src
    assert SD.time_exit_session(EXPIRY, [s for s in SESS if s < dt.date(2030, 3, 15)])[0] is None


def test_build_sample_reconstructs_strikes_label_and_terminal_close(fixture_db):
    data = _data(fixture_db)
    rv = SD.default_rule()
    D = dt.date(2030, 3, 5)
    s = SD.build_sample(data, D, rv=rv)
    assert isinstance(s, StructureSample)
    assert s.expiry == EXPIRY and s.time_exit_session == dt.date(2030, 3, 18)
    assert s.short_put < s.spot < s.short_call and s.long_put < s.short_put and s.long_call > s.short_call
    assert s.short_call - s.short_put > 0 and (s.short_put - s.long_put) >= 200 and (s.long_call - s.short_call) >= 200
    assert set(s.entry_prices) == {"short_put", "long_put", "short_call", "long_call"} and set(s.entry_ivs) == set(s.entry_prices)
    for iv in s.entry_ivs.values():
        assert abs(iv - 0.15) < 0.01                          # the fixture chain is priced at 15 % vol
    # the SESS[9] spike (high 21500) touches the short call inside [D+1, E]
    assert s.touched is True and s.first_touch_session == SESS[9] and D < SESS[9] <= s.time_exit_session
    assert s.terminal_close == pytest.approx(20000.0 + 10 * SESS.index(dt.date(2030, 3, 18)))
    assert s.holding_sessions == sum(1 for x in SESS if D <= x <= dt.date(2030, 3, 18))
    assert any("upward bias" in n for n in s.notes)
    # a session with no bhavcopy chain is not a sample (selector rejects on DTE)
    st = SD.BuildStats()
    assert SD.build_sample(data, dt.date(2030, 3, 12), rv=rv, stats=st) is None and st.rejected


def test_build_structure_sample_and_cache_round_trip(fixture_db):
    data = _data(fixture_db)
    rv = SD.default_rule()
    samples, stats = SD.build_structure_sample(data, rv=rv)
    assert stats.sessions == 5 and stats.samples == len(samples) >= 1 and stats.labelled == len(samples)
    assert SD.read_cache(data, rv) == []
    n = SD.write_cache(fixture_db, samples, rv)
    assert n == len(samples)
    back = SD.read_cache(data, rv)
    assert back == sorted(samples, key=lambda s: s.session_date)
    meta = SD.cache_meta(data)
    assert meta["present"] and meta["rows"] == n and meta["rules"][0]["ref"] == SD.rules_ref(rv)
    # rows built under other selection rules are invisible to this rule
    class _T:  # a template with a different wing rule
        dte, strikes, wings = rv.template.dte, rv.template.strikes, {"width_frac_of_spot": 0.02}
        entry = rv.template.entry
    class _RV:
        template, rule_id, version, content_hash = _T(), "X", 1, "f" * 64
    assert SD.rules_fingerprint(_T()) != SD.rules_fingerprint(rv.template)
    assert SD.read_cache(data, _RV()) == []
    assert len(SD.read_cache(data, _RV(), require_fingerprint=False)) == n
    # a cached row is a pure function of stored rows: recompute and compare
    again = SD.build_sample(data, back[0].session_date, rv=rv)
    assert again == back[0]
    got, info = SD.samples_or_build(data, rv)
    assert info["source"] == "cache" and got == back
    # the journal mode of the file is untouched by the cache write
    assert sqlite3.connect(fixture_db).execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"


def test_sample_row_round_trip_handles_unknown_label():
    s = StructureSample(dt.date(2030, 1, 2), dt.date(2030, 1, 16), dt.date(2030, 1, 15), 100.0, "x", None, 95.0, 93.0, 106.0, 108.0,
                        {"short_put": 1.0}, {"short_put": 0.2}, None, None, None, None, None, 10, ("n",))
    row = SD.sample_to_row(s, rules_ref_="r", fingerprint="f", built_at="t")
    assert SD.row_to_sample(row) == s


def test_decision_ts_uses_the_template_time():
    rv = SD.default_rule()
    ts = SD.decision_ts_on(rv.template, dt.date(2030, 3, 5))
    assert ts.tzinfo is not None and ts.strftime("%H:%M:%S") == rv.template.entry.decision_time
