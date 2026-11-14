"""
vol_feature_history backfill (backend/history/vol_features.py,
scripts/backfill_vol_history.py).

  * point in time: row D is bit-identical (all columns but computed_at) when
    every input dated after D is deleted — and when it is perturbed;
  * idempotent: a re-run inserts nothing and changes nothing; a deleted row is
    re-inserted identically; a ranged run equals the full run on its range;
  * additive only: every pre-existing table (feature_snapshot included) has the
    same row count and content checksum after a run, and the schema gains only
    vol_feature_history;
  * honest gaps: NULL plus a reason code on missing VIX / chain / OHLC / near
    expiry / history; never a filled value; every NULL has a reason;
  * reuse: the stored iv_atm IS gate_inputs.daily_atm_iv's value for the next
    session; ts_slope / vrp are compute_features' definitions;
  * readers return rows strictly before the decision date.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import random
import shutil
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from backend.db.models import Base, ChainSnapshot, FeatureSnapshot
from backend.feed.calendar import is_trading_day
from backend.history import vol_features as VF
from backend.quant import pricing
from backend.rules.gate_inputs import daily_atm_iv
from backend.rules.select import BhavcopyAdapter

import backend.rules.models  # noqa: F401  (register every app table on Base)
import backend.rules.events  # noqa: F401
import backend.forecast.registry  # noqa: F401
import backend.eventcal.models  # noqa: F401

FIRST, LAST = dt.date(2025, 6, 2), dt.date(2025, 7, 31)
SESSIONS = [FIRST + dt.timedelta(days=i) for i in range((LAST - FIRST).days + 1)]
SESSIONS = [d for d in SESSIONS if is_trading_day(d)]
BASE_VOL = 0.12


def _thursdays(d: dt.date, n: int = 3) -> list[dt.date]:
    out, e = [], d
    while len(out) < n:
        if e.weekday() == 3 and e >= d:
            out.append(e)
        e += dt.timedelta(days=1)
    return out


def _spot_path():
    rng = random.Random(7)
    days = [dt.date(2025, 3, 3) + dt.timedelta(days=i) for i in range(160)]
    days = [d for d in days if d.weekday() < 5 and d <= LAST]
    s, bars = 24_000.0, {}
    for d in days:
        o = s
        c = o * math.exp(rng.gauss(0, 0.008))
        h, lo = max(o, c) * (1 + abs(rng.gauss(0, 0.003))), min(o, c) * (1 - abs(rng.gauss(0, 0.003)))
        bars[d] = (o, h, lo, c)
        s = c
    return bars


def _seed(path: Path) -> Path:
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng, tables=[t for t in Base.metadata.sorted_tables if t.name != VF.TABLE])
    r, q = pricing.default_rate(), pricing.default_dividend_yield()
    bars = _spot_path()
    with eng.begin() as c:
        for d, (o, h, lo, cl) in bars.items():
            c.execute(text("INSERT INTO daily_ohlc (symbol, date, open, high, low, close) "
                           "VALUES ('NIFTY', :d, :o, :h, :l, :c)"),
                      {"d": d.isoformat(), "o": o, "h": h, "l": lo, "c": cl})
        for i, d in enumerate(SESSIONS):
            vol = BASE_VOL + 0.01 * math.sin(i / 4.0)
            spot = bars[d][3]
            c.execute(text("INSERT INTO india_vix_daily (date, close, source, ingested_at) "
                           "VALUES (:d, :v, 'fixture', 'x')"), {"d": d.isoformat(), "v": (vol + 0.02) * 100})
            for e in _thursdays(d):
                Tm = pricing.time_to_expiry(dt.datetime.combine(d, dt.time(15, 30)), e)
                if Tm <= 0:
                    continue
                F = pricing.carry_forward(spot, Tm, r, q)
                atm = round(spot / 50) * 50
                for k in range(atm - 1500, atm + 1501, 50):
                    sig = vol - 0.25 * math.log(k / F)               # put skew → negative rr_25
                    for ot in ("CE", "PE"):
                        px = round(pricing.value(F, float(k), Tm, r, sig, ot), 2)
                        tr = px >= 0.5
                        c.execute(text(
                            "INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                            "close, settle, volume, underlying_price, traded, source_format, source_file, "
                            "ingested_at) VALUES (:d, 'NIFTY', 'OPTIDX', :e, :k, :ot, :c, :c, :v, :u, :tr, "
                            "'udiff', 'fixture', 'x')"),
                            {"d": d.isoformat(), "e": e.isoformat(), "k": float(k), "ot": ot, "c": px,
                             "v": 100 if tr else 0, "u": spot, "tr": tr})
        # live-era rows other consumers read: must stay bit-identical
        for j in range(3):
            c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status, dte_cal) "
                           "VALUES (:i, :u, :t, 'NIFTY', '2025-07-31', 24000, 'ok', 5)"),
                      {"i": j + 1, "u": f"2025-07-2{j}T09:00:00Z", "t": f"2025-07-2{j}T14:30:00+05:30"})
            c.execute(text("INSERT INTO feature_snapshot (snapshot_id, iv_atm, rr_25, regime) "
                           "VALUES (:i, 0.11, -0.01, 'R2')"), {"i": j + 1})
    eng.dispose()
    return path


@pytest.fixture(scope="module")
def seed_db(tmp_path_factory) -> Path:
    return _seed(tmp_path_factory.mktemp("vh") / "seed.db")


@pytest.fixture()
def db(seed_db, tmp_path) -> Path:
    p = tmp_path / "t.db"
    shutil.copy(seed_db, p)
    return p


@pytest.fixture(scope="module")
def full_rows(seed_db, tmp_path_factory) -> dict[str, dict]:
    p = tmp_path_factory.mktemp("vhfull") / "full.db"
    shutil.copy(seed_db, p)
    eng = _eng(p)
    VF.backfill(eng)
    rows = _rows(eng)
    eng.dispose()
    return rows


def _eng(p: Path):
    return create_engine(f"sqlite:///{p}")


def _rows(eng) -> dict[str, dict]:
    return {d: r for d, r in VF.existing_rows(eng).items()}


def _strip(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "computed_at"}


def _table_fingerprints(p: Path, *, exclude=(VF.TABLE,)) -> dict[str, tuple[int, str]]:
    con = sqlite3.connect(p)
    out = {}
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        if name in exclude:
            continue
        h, n = hashlib.sha256(), 0
        for row in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
            h.update(repr(row).encode())
            n += 1
        out[name] = (n, h.hexdigest())
    con.close()
    return out


def _schema(p: Path) -> set[tuple]:
    con = sqlite3.connect(p)
    s = set(con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))
    con.close()
    return s


# ── values and reuse ──────────────────────────────────────────────────────────

class TestValues:
    def test_every_session_gets_a_row_with_provenance(self, full_rows):
        assert sorted(full_rows) == [d.isoformat() for d in SESSIONS]
        r = full_rows[SESSIONS[-1].isoformat()]
        assert r["source"] == "bhavcopy_eod" and r["data_tier"] == "TIER_B_DAILY" and r["tenor_series"] == "near"
        assert r["known_after_ts_ist"] == f"{SESSIONS[-1].isoformat()}T15:30:00+05:30"
        assert len(r["code_sha256"]) == 64 and len(r["inputs_sha256"]) == 64
        assert r["method_version"] == VF.METHOD_VERSION
        inputs = json.loads(r["inputs"])
        assert inputs["bhavcopy"]["trade_date"] == SESSIONS[-1].isoformat()
        assert inputs["vix"]["date"] == SESSIONS[-1].isoformat()
        assert inputs["ohlc"]["last_bar"] == SESSIONS[-1].isoformat()
        assert inputs["history"]["last"] < SESSIONS[-1].isoformat()

    def test_near_expiry_rule(self, full_rows):
        for d, r in full_rows.items():
            assert VF.MIN_DTE_CAL <= r["dte_cal"] <= 12, (d, r["dte_cal"])
            day = dt.date.fromisoformat(d)
            nearer = [e for e in _thursdays(day) if VF.MIN_DTE_CAL <= (e - day).days < r["dte_cal"]]
            assert not nearer, d

    def test_values_recover_the_fixture_surface(self, full_rows):
        late = [r for d, r in full_rows.items() if d >= SESSIONS[25].isoformat()]
        for r in late:
            # ATM IV ≈ the fixture's ATM vol (skew term ~0 at the forward)
            assert r["iv_atm"] == pytest.approx(r["india_vix"] / 100 - 0.02, abs=0.004)
            assert r["rr_25"] < 0 and r["iv_put_25"] > r["iv_call_25"]
            assert r["ts_slope"] == pytest.approx(r["iv_atm"] - r["india_vix"] / 100, abs=1e-15)
            assert r["vrp"] == pytest.approx(r["iv_atm"] - r["rv_20"], abs=1e-15)
            assert r["bf_25"] == pytest.approx((r["iv_call_25"] + r["iv_put_25"]) / 2 - r["iv_atm"], abs=1e-15)
            assert 0 <= r["iv_rank"] <= 100 and 0 <= r["iv_percentile"] <= 100
            assert r["null_reasons"] == "{}"

    def test_iv_atm_is_the_daily_tier_value(self, db, full_rows):
        """Row D's iv_atm is exactly what gate_inputs.daily_atm_iv gives a
        decision on the NEXT session (it reads the previous session's chain)."""
        eng = _eng(db)
        ad = BhavcopyAdapter(eng)
        sess = ad.sessions()
        for i in (12, 20, 30):
            d, nxt = sess[i], sess[i + 1]
            row = full_rows[d.isoformat()]
            obs = daily_atm_iv(ad, nxt, dt.date.fromisoformat(row["expiry"]), sess)
            assert obs.iv == row["iv_atm"] and obs.detail["iv_session"] == d.isoformat()

    def test_rank_and_z_use_prior_rows_only(self, full_rows):
        ds = sorted(full_rows)
        for i, d in enumerate(ds):
            r = full_rows[d]
            prior = [full_rows[x] for x in ds[:i] if full_rows[x]["iv_atm"] is not None]
            assert (r["n_prior_iv_obs"] or 0) == min(len(prior), 252)
            if len(prior) >= 10:
                ivs = [p["iv_atm"] for p in prior]
                assert r["iv_percentile"] == pytest.approx(100 * sum(v < r["iv_atm"] for v in ivs) / len(ivs))
            else:
                assert r["iv_rank"] is None and r["null_reasons"].count("INSUFFICIENT_HISTORY")


# ── point in time ─────────────────────────────────────────────────────────────

class TestPointInTime:
    @pytest.mark.parametrize("idx", [15, 33])
    def test_truncating_inputs_after_d_leaves_row_d_unchanged(self, db, full_rows, idx):
        D = SESSIONS[idx].isoformat()
        con = sqlite3.connect(db)
        con.execute("DELETE FROM fo_bhavcopy_row WHERE trade_date > ?", (D,))
        con.execute("DELETE FROM india_vix_daily WHERE date > ?", (D,))
        con.execute("DELETE FROM daily_ohlc WHERE date > ?", (D,))
        con.commit()
        con.close()
        eng = _eng(db)
        rep = VF.backfill(eng)
        assert rep.range_to == D
        trunc = _rows(eng)
        assert sorted(trunc) == sorted(k for k in full_rows if k <= D)
        for k in trunc:
            assert _strip(trunc[k]) == _strip(full_rows[k]), k

    def test_perturbing_inputs_after_d_leaves_rows_up_to_d_unchanged(self, db, full_rows):
        D = SESSIONS[20].isoformat()
        con = sqlite3.connect(db)
        con.execute("UPDATE fo_bhavcopy_row SET close = close * 3 WHERE trade_date > ?", (D,))
        con.execute("UPDATE india_vix_daily SET close = close * 2 WHERE date > ?", (D,))
        con.execute("UPDATE daily_ohlc SET high = high * 1.05, close = close * 1.03 WHERE date > ?", (D,))
        con.commit()
        con.close()
        eng = _eng(db)
        VF.backfill(eng)
        got = _rows(eng)
        for k in full_rows:
            if k <= D:
                assert _strip(got[k]) == _strip(full_rows[k]), k
        assert any(got[k]["iv_atm"] != full_rows[k]["iv_atm"] for k in full_rows if k > D)

    def test_readers_are_strictly_before_the_decision_date(self, db):
        eng = _eng(db)
        VF.backfill(eng)
        D = SESSIONS[30]
        rows = VF.rows_before(eng, D, limit=500)
        assert rows and rows[-1]["date"] == SESSIONS[29].isoformat()
        assert all(r["date"] < D.isoformat() for r in rows)
        assert [r["date"] for r in rows] == sorted(r["date"] for r in rows)
        assert len(VF.rows_before(eng, D, limit=5)) == 5
        vals = VF.prior_values(eng, "iv_rank", D, window=252)
        assert all(d < D.isoformat() for d, _ in vals)
        assert len(vals) == sum(1 for r in rows if r["iv_rank"] is not None)   # NULLs excluded
        assert [d for d, _ in VF.prior_values(eng, "iv_atm", D, window=3)] == [s.isoformat() for s in SESSIONS[27:30]]
        with pytest.raises(ValueError):
            VF.prior_values(eng, "regime", D)

    def test_readers_accept_an_orm_session(self, db):
        from sqlalchemy.orm import Session
        eng = _eng(db)
        VF.backfill(eng)
        D = SESSIONS[30]
        with Session(eng) as s:
            assert VF.rows_before(s, D, limit=500) == VF.rows_before(eng, D, limit=500)
            assert VF.prior_values(s, "vrp", D) == VF.prior_values(eng, "vrp", D)

    def test_readers_on_a_db_without_the_table(self, seed_db):
        eng = create_engine(f"sqlite:///file:{seed_db}?mode=ro&uri=true")
        assert VF.rows_before(eng, SESSIONS[5]) == [] and VF.prior_values(eng, "iv_atm", SESSIONS[5]) == []


# ── idempotence ───────────────────────────────────────────────────────────────

class TestIdempotence:
    def test_rerun_inserts_nothing_and_changes_nothing(self, db):
        eng = _eng(db)
        first = VF.backfill(eng)
        assert len(first.inserted) == len(SESSIONS) and first.skipped_existing == 0
        before = _table_fingerprints(db, exclude=())
        second = VF.backfill(eng)
        assert second.inserted == [] and second.skipped_existing == len(SESSIONS)
        assert _table_fingerprints(db, exclude=()) == before        # computed_at included: no update

    def test_a_missing_row_is_reinserted_identically(self, db, full_rows):
        eng = _eng(db)
        VF.backfill(eng)
        gone = [SESSIONS[18].isoformat(), SESSIONS[40].isoformat()]
        with eng.begin() as c:                                       # simulate lost rows: bypass the
            c.execute(text("DROP TRIGGER trg_vfh_no_delete"))        # append-only trigger on purpose
            for d in gone:
                c.execute(text(f"DELETE FROM {VF.TABLE} WHERE date = :d"), {"d": d})
        others = {k: v for k, v in _rows(eng).items()}
        rep = VF.backfill(eng)
        assert rep.inserted == gone
        assert rep.inserted_before_latest == gone and rep.warnings     # both precede the latest stored row
        now = _rows(eng)
        for d in gone:
            assert _strip(now[d]) == _strip(full_rows[d])
        for d, r in others.items():
            assert now[d] == r                                       # untouched, computed_at too

    def test_ranged_run_equals_the_full_run(self, db, full_rows):
        eng = _eng(db)
        lo, hi = SESSIONS[22], SESSIONS[35]
        rep = VF.backfill(eng, start=lo, end=hi)
        assert rep.warmup_computed == 22
        got = _rows(eng)
        assert sorted(got) == [s.isoformat() for s in SESSIONS[22:36]]
        for k in got:
            assert _strip(got[k]) == _strip(full_rows[k]), k

    def test_existing_rows_feed_the_history_of_new_rows(self, db, full_rows):
        """Rows already stored are the history of later rows (not recomputed):
        fill the first half, then the rest — identical to one full run."""
        eng = _eng(db)
        VF.backfill(eng, end=SESSIONS[20])
        rep = VF.backfill(eng)
        assert rep.skipped_existing == 21 and rep.warmup_computed == 0
        got = _rows(eng)
        for k in full_rows:
            assert _strip(got[k]) == _strip(full_rows[k]), k

    def test_dry_run_writes_nothing(self, db):
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        from scripts.backfill_vol_history import main
        assert main(["--db", str(db), "--dry-run", "--quiet"]) == 0
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before
        assert not VF.table_present(_eng(db))


# ── additive only ─────────────────────────────────────────────────────────────

class TestAdditiveOnly:
    def test_every_preexisting_table_is_bit_identical(self, db):
        fp_before, schema_before = _table_fingerprints(db), _schema(db)
        assert fp_before["feature_snapshot"][0] == 3
        from scripts.backfill_vol_history import main
        assert main(["--db", str(db), "--quiet"]) == 0
        assert _table_fingerprints(db) == fp_before
        added = _schema(db) - schema_before
        assert schema_before <= _schema(db)                          # nothing dropped or altered
        assert {(t, n) for t, n, _, _ in added} == {("table", VF.TABLE),
                                                    ("index", f"sqlite_autoindex_{VF.TABLE}_1"),
                                                    ("trigger", "trg_vfh_no_update"),
                                                    ("trigger", "trg_vfh_no_delete")}

    def test_ensure_tables_creates_only_this_table(self, tmp_path):
        eng = _eng(tmp_path / "empty.db")
        VF.ensure_tables(eng)
        VF.ensure_tables(eng)
        con = sqlite3.connect(tmp_path / "empty.db")
        assert [n for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")] == [VF.TABLE]

    def test_normal_metadata_path_creates_the_table(self, tmp_path, monkeypatch):
        from backend.db import session as S
        eng = _eng(tmp_path / "app.db")
        monkeypatch.setattr(S, "_engine", eng)
        monkeypatch.setattr(S, "_DB_PATH", tmp_path / "app.db")
        S.create_all_tables()
        assert VF.table_present(eng)


# ── honest gaps ───────────────────────────────────────────────────────────────

def _run(db) -> dict[str, dict]:
    eng = _eng(db)
    VF.backfill(eng)
    return _rows(eng)


def _reasons(row) -> dict:
    return json.loads(row["null_reasons"])


class TestHonestGaps:
    def test_every_null_has_a_reason_and_every_reason_a_null(self, full_rows):
        for d, r in full_rows.items():
            nulls = {k for k in VF.FEATURES if r[k] is None}
            assert set(_reasons(r)) == nulls, d
            assert all(":" in v and v.split(":")[0].isupper() for v in _reasons(r).values())

    def test_early_rows_report_insufficient_history(self, full_rows):
        r0 = full_rows[SESSIONS[0].isoformat()]
        assert r0["iv_atm"] is not None and r0["rv_20"] is not None
        for k in ("iv_rank", "iv_percentile", "vrp_z", "rr_25_z"):
            assert r0[k] is None and _reasons(r0)[k].startswith("INSUFFICIENT_HISTORY: 0 prior")

    def test_missing_vix_nulls_ts_slope_only(self, db, full_rows):
        D = SESSIONS[30].isoformat()
        con = sqlite3.connect(db)
        con.execute("DELETE FROM india_vix_daily WHERE date = ?", (D,))
        con.commit()
        con.close()
        r = _run(db)[D]
        assert r["ts_slope"] is None and r["india_vix"] is None
        assert _reasons(r) == {"ts_slope": f"NO_VIX: no india_vix_daily close dated {D}"}
        for k in ("iv_atm", "rv_20", "vrp", "rr_25", "iv_rank", "vrp_z", "rr_25_z"):
            assert r[k] == full_rows[D][k]

    def test_untraded_chain_nulls_chain_features_and_skips_history(self, db, full_rows):
        D = SESSIONS[30].isoformat()
        exp = full_rows[D]["expiry"]
        con = sqlite3.connect(db)
        con.execute("UPDATE fo_bhavcopy_row SET traded = 0, volume = 0 WHERE trade_date = ? AND expiry = ?", (D, exp))
        con.commit()
        con.close()
        rows = _run(db)
        r = rows[D]
        for k in VF.FEATURES:
            if k != "rv_20":
                assert r[k] is None, k
        assert r["rv_20"] == full_rows[D]["rv_20"]
        rs = _reasons(r)
        assert rs["iv_atm"].startswith("ATM_NOT_BRACKETED:") and rs["rr_25"].startswith("NO_25D_WING:")
        assert rs["vrp"] == "UPSTREAM_NULL: iv_atm" and rs["ts_slope"] == "UPSTREAM_NULL: iv_atm"
        nxt = SESSIONS[31].isoformat()
        assert rows[nxt]["n_prior_iv_obs"] == full_rows[nxt]["n_prior_iv_obs"] - 1   # the gap is not filled

    def test_no_near_expiry(self, db):
        D = SESSIONS[30]
        near = [e for e in _thursdays(D) if (e - D).days <= 12]
        con = sqlite3.connect(db)
        for e in near:
            con.execute("DELETE FROM fo_bhavcopy_row WHERE trade_date = ? AND expiry = ?", (D.isoformat(), e.isoformat()))
        con.commit()
        con.close()
        r = _run(db)[D.isoformat()]
        assert r["expiry"] is None and r["iv_atm"] is None and r["rr_25"] is None
        assert _reasons(r)["iv_atm"].startswith("NO_NEAR_EXPIRY:") and _reasons(r)["rr_25"].startswith("NO_NEAR_EXPIRY:")
        assert r["rv_20"] is not None

    def test_missing_ohlc_bar_nulls_rv_not_a_stale_value(self, db, full_rows):
        D = SESSIONS[30].isoformat()
        con = sqlite3.connect(db)
        con.execute("DELETE FROM daily_ohlc WHERE date = ?", (D,))
        con.commit()
        con.close()
        r = _run(db)[D]
        assert r["rv_20"] is None and _reasons(r)["rv_20"].startswith("NO_OHLC_BAR:")
        assert r["vrp"] is None and _reasons(r)["vrp"] == "UPSTREAM_NULL: rv_20"
        assert r["iv_atm"] == full_rows[D]["iv_atm"]                  # spot is the UDiFF UndrlygPric

    def test_no_underlying_price(self, db):
        D = SESSIONS[30].isoformat()
        con = sqlite3.connect(db)
        con.execute("UPDATE fo_bhavcopy_row SET underlying_price = NULL WHERE trade_date = ?", (D,))
        con.execute("DELETE FROM daily_ohlc WHERE date = ?", (D,))
        con.commit()
        con.close()
        r = _run(db)[D]
        assert r["spot"] is None and r["iv_atm"] is None
        assert _reasons(r)["iv_atm"].startswith("NO_UNDERLYING:")

    def test_frontier_cap_never_freezes_a_lagging_input(self, db, full_rows):
        cut = SESSIONS[-6].isoformat()
        con = sqlite3.connect(db)
        saved = con.execute("SELECT date, close FROM india_vix_daily WHERE date > ?", (cut,)).fetchall()
        con.execute("DELETE FROM india_vix_daily WHERE date > ?", (cut,))
        con.commit()
        eng = _eng(db)
        rep = VF.backfill(eng)
        assert rep.range_to == cut and any("capped" in n for n in rep.notes)
        assert max(_rows(eng)) == cut
        con.executemany("INSERT INTO india_vix_daily (date, close, source, ingested_at) VALUES (?, ?, 'fixture', 'x')",
                        saved)
        con.commit()
        con.close()
        rep2 = VF.backfill(eng)
        assert len(rep2.inserted) == 5
        assert rep2.inserted_before_latest == [] and rep2.warnings == []   # in-order extension: no warning
        got = _rows(eng)
        for k in full_rows:
            assert _strip(got[k]) == _strip(full_rows[k]), k

    def test_script_summary_reports_null_counts(self, db, capsys):
        from scripts.backfill_vol_history import main
        assert main(["--db", str(db), "--quiet"]) == 0
        out = capsys.readouterr().out
        assert f"inserted: {len(SESSIONS)}" in out and "runtime:" in out
        assert "iv_rank" in out and "INSUFFICIENT_HISTORY 10" in out


class TestDriftGuard:
    def test_a_changed_compute_features_atm_definition_raises_instead_of_storing(self, db, monkeypatch):
        """The values come from compute_features fed the daily-tier ATM IV; if
        compute_features ever stops returning that IV, the backfill must stop,
        not store a different definition under the same column name."""
        from backend.quant import features as QF
        monkeypatch.setattr(QF, "_atm_iv", lambda rows, F: 0.5)
        with pytest.raises(RuntimeError, match="daily-tier ATM IV"):
            VF.backfill(_eng(db), end=SESSIONS[2])
        assert VF.existing_rows(_eng(db)) == {}



# ── review fixes ──────────────────────────────────────────────────────────────

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _trigger_names(p: Path) -> set[str]:
    con = sqlite3.connect(p)
    out = {n for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name = ?",
                                     (VF.TABLE,))}
    con.close()
    return out


class TestReviewFixes:
    # 1 — look-ahead through a datetime argument
    def test_readers_reject_a_decision_datetime_and_exclude_row_d(self, db):
        eng = _eng(db)
        VF.backfill(eng)
        D = SESSIONS[30]
        assert D.isoformat() in _rows(eng)                           # row D exists ...
        decision = dt.datetime.combine(D, dt.time(15, 0), tzinfo=IST)
        for bad in (decision, decision.replace(tzinfo=None), D.isoformat()):
            with pytest.raises(TypeError):
                VF.rows_before(eng, bad)
            with pytest.raises(TypeError):
                VF.prior_values(eng, "iv_atm", bad)
        rows = VF.rows_before(eng, D, limit=500)                     # ... but a plain date D excludes it
        assert rows[-1]["date"] == SESSIONS[29].isoformat()
        assert VF.prior_values(eng, "iv_atm", D, window=1)[0][0] == SESSIONS[29].isoformat()

    # 2a — --verify reports corrected inputs and changes nothing
    def test_verify_reports_stale_rows_and_writes_nothing(self, db, capsys):
        from scripts.backfill_vol_history import main
        eng = _eng(db)
        VF.backfill(eng)
        eng.dispose()
        h0 = hashlib.sha256(db.read_bytes()).hexdigest()
        assert main(["--db", str(db), "--verify", "--quiet"]) == 0
        out = capsys.readouterr().out
        assert f"rows checked: {len(SESSIONS)}   inputs_sha256 match: {len(SESSIONS)}   MISMATCH: 0" in out
        # a corrected VIX close on D (affects ts_slope only, not the rank/z history)
        D, D2 = SESSIONS[30].isoformat(), SESSIONS[35].isoformat()
        con = sqlite3.connect(db)
        con.execute("UPDATE india_vix_daily SET close = close + 1.5 WHERE date = ?", (D,))
        # a re-ingested bhavcopy on D2 (changes iv_atm → also the history of every later row)
        con.execute("UPDATE fo_bhavcopy_row SET close = round(close * 1.2, 2) WHERE trade_date = ?", (D2,))
        con.commit()
        con.close()
        h1 = hashlib.sha256(db.read_bytes()).hexdigest()
        vr = VF.verify(_eng(db))
        by = {m["date"]: m for m in vr.mismatches}
        assert by[D]["cause"].startswith("OWN_INPUTS") and by[D]["features_changed"] == ["ts_slope"]
        assert "vix" in by[D]["inputs_keys_changed"]
        assert by[D2]["cause"].startswith("OWN_INPUTS") and "iv_atm" in by[D2]["features_changed"]
        later = [s.isoformat() for s in SESSIONS if s.isoformat() > D2]
        assert all(by[k]["cause"].startswith("HISTORY_OR_OWN_INPUTS") for k in later)
        assert sorted(by) == [D, D2] + later
        assert vr.checked == len(SESSIONS) and vr.matched == len(SESSIONS) - len(by)
        assert main(["--db", str(db), "--verify", "--quiet"]) == 1
        out = capsys.readouterr().out
        assert f"MISMATCH {D}: OWN_INPUTS" in out and "rebuild" in out
        assert hashlib.sha256(db.read_bytes()).hexdigest() == h1 != h0      # verify itself wrote nothing
        stored = _rows(_eng(db))
        assert stored[D]["ts_slope"] is not None and len(stored) == len(SESSIONS)

    def test_rebuild_procedure_drop_and_rerun_clears_the_mismatch(self, db):
        eng = _eng(db)
        VF.backfill(eng)
        con = sqlite3.connect(db)
        con.execute("UPDATE india_vix_daily SET close = close + 1.5 WHERE date = ?", (SESSIONS[30].isoformat(),))
        con.commit()
        con.close()
        assert len(VF.verify(eng).mismatches) == 1
        with eng.begin() as c:
            c.execute(text(f"DROP TABLE {VF.TABLE}"))               # not blocked by the triggers
        VF.backfill(eng)
        vr = VF.verify(eng)
        assert vr.mismatches == [] and vr.checked == len(SESSIONS)
        assert _trigger_names(db) == {"trg_vfh_no_update", "trg_vfh_no_delete"}

    # 2b — a normal run warns on an out-of-order insert
    def test_out_of_order_insert_prints_a_warning(self, db, capsys):
        from scripts.backfill_vol_history import main
        eng = _eng(db)
        first = VF.backfill(eng, start=SESSIONS[10])
        assert first.warnings == [] and first.inserted_before_latest == []
        assert main(["--db", str(db), "--quiet"]) == 0
        out = capsys.readouterr().out
        assert "WARNING:" in out and f"EARLIER than the latest stored date {SESSIONS[-1].isoformat()}" in out
        assert f"inserted 10 date(s)" in out and "--verify" in out
        assert main(["--db", str(db), "--quiet"]) == 0                # nothing inserted: no warning
        assert "WARNING" not in capsys.readouterr().out

    # 3 — the near-expiry roll rule is recorded
    def test_near_expiry_rule_is_recorded_in_provenance(self, full_rows):
        assert VF.METHOD["near_expiry_rule"].startswith("nearest listed expiry with 4 <= calendar DTE <= 12")
        assert (VF.METHOD["min_dte_cal"], VF.METHOD["max_dte_cal"]) == (4, 12)
        assert VF.METHOD["method_version"] == VF.METHOD_VERSION
        for d, r in full_rows.items():
            assert json.loads(r["inputs"])["method"] == VF.METHOD, d
            assert r["method_version"] == VF.METHOD_VERSION

    # 4 — an ORM Session is read inside the caller's transaction
    def test_session_reader_sees_its_own_uncommitted_insert(self, db, full_rows):
        from sqlalchemy.orm import Session
        eng = _eng(db)
        VF.backfill(eng, end=SESSIONS[20])
        new = dict(full_rows[SESSIONS[21].isoformat()])
        D = SESSIONS[25]
        with Session(eng) as s:
            s.execute(VF.VolFeatureHistory.__table__.insert(), [new])     # NOT committed
            rows = VF.rows_before(s, D, limit=500)
            assert rows[-1]["date"] == SESSIONS[21].isoformat()
            assert VF.prior_values(s, "iv_atm", D, window=1) == [(new["date"], new["iv_atm"])]
            # a separate connection does not see it: the reader really used the session
            assert VF.rows_before(eng, D, limit=500)[-1]["date"] == SESSIONS[20].isoformat()
            s.rollback()
        assert VF.rows_before(eng, D, limit=500)[-1]["date"] == SESSIONS[20].isoformat()

    # 5 — incomplete holiday list noted in provenance, math unchanged
    def test_holiday_list_note(self):
        n = VF.holiday_list_note(dt.date(2024, 6, 3), dt.date(2024, 6, 13))
        assert n.startswith("HOLIDAY_LIST_INCOMPLETE:") and "2024" in n
        assert VF.holiday_list_note(dt.date(2021, 1, 4), dt.date(2021, 1, 14)) is not None
        assert VF.holiday_list_note(dt.date(2025, 6, 2), dt.date(2025, 6, 12)) is None
        assert VF.holiday_list_note(dt.date(2026, 6, 1), dt.date(2026, 6, 11)) is None

    def test_rows_outside_the_holiday_years_carry_the_note_and_identical_math(self, db, full_rows, monkeypatch):
        for r in full_rows.values():                                  # 2025 fixture: complete list, no note
            assert "time_to_expiry_note" not in json.loads(r["inputs"])
        # treat 2025 as an uncovered year (as every pre-2025 year is)
        monkeypatch.setattr(VF, "HOLIDAY_LIST_COMPLETE_YEARS", frozenset({2026}))
        eng = _eng(db)
        VF.backfill(eng)
        got = _rows(eng)
        for k, r in got.items():
            inp = json.loads(r["inputs"])
            assert inp["time_to_expiry_note"].startswith("HOLIDAY_LIST_INCOMPLETE:"), k
            ref = json.loads(full_rows[k]["inputs"])
            assert {x: y for x, y in inp.items() if x != "time_to_expiry_note"} == ref
            a, b = _strip(r), _strip(full_rows[k])
            a.pop("inputs"), b.pop("inputs")
            assert a == b, k                                          # t_years, every value, inputs_sha256

    # 6 — the validation script: collapse rule, fixed thresholds, verdicts
    def test_validation_thresholds_are_the_preset_ones(self):
        from scripts import validate_vol_history as V
        assert V.THRESHOLDS == {"pct_rank_corr_min": 0.80, "median_abs_dp_max": 0.10, "abs_mean_dp_max": 0.05}
        assert (V.MIN_HISTORY, V.HISTORY_WINDOW, V.COLLAPSE_FROM, V.COLLAPSE_TO) == (120, 252, "15:00:00", "15:30:00")
        assert V.verdict(50, 0.85, 0.05, 0.01) == "PASS"
        assert V.verdict(50, 0.79, 0.05, 0.01) == "FAIL"
        assert V.verdict(50, 0.90, 0.11, 0.01) == "FAIL"
        assert V.verdict(50, 0.90, 0.05, -0.06) == "FAIL"
        assert V.verdict(50, None, 0.05, 0.0) == "FAIL"
        assert V.verdict(V.MIN_N - 1, 0.99, 0.0, 0.0) == "INSUFFICIENT_N"

    def test_validation_live_daily_collapse_rule(self, db, capsys):
        from scripts import validate_vol_history as V
        con = sqlite3.connect(db)
        con.execute("DELETE FROM feature_snapshot")
        con.execute("DELETE FROM chain_snapshot")
        rows = [  # id, ts_ist, dte, iv_atm
            (10, "2025-07-01T14:59:00+05:30", 5, 0.10),
            (11, "2025-07-01T15:00:00+05:30", 5, 0.11),
            (12, "2025-07-01T15:30:00+05:30", 9, 0.12),   # same ts as 13: smaller dte wins
            (13, "2025-07-01T15:30:00+05:30", 5, 0.13),   # <- picked
            (14, "2025-07-01T15:31:00+05:30", 5, 0.14),   # after the window
            (15, "2025-07-01T15:20:00+05:30", 18, 0.15),  # far tenor
            (20, "2025-07-02T15:40:00+05:30", 5, 0.20),   # only post-close: no row for the date
            (30, "2025-07-03T15:05:00+05:30", 5, 0.30),   # <- picked
        ]
        for i, ts, dte, iv in rows:
            con.execute("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status, dte_cal) "
                        "VALUES (?, ?, ?, 'NIFTY', ?, 24000, 'ok', ?)",
                        (i, ts, ts, (dt.date.fromisoformat(ts[:10]) + dt.timedelta(days=dte)).isoformat(), dte))
            con.execute("INSERT INTO feature_snapshot (snapshot_id, iv_atm) VALUES (?, ?)", (i, iv))
        con.commit()
        con.close()
        c = V.open_ro(str(db))
        lv = V.collapse_live(c)
        assert lv[["date", "sid", "iv_atm"]].values.tolist() == [["2025-07-01", 13, 0.13], ["2025-07-03", 30, 0.30]]
        c.close()
        VF.backfill(_eng(db))
        assert V.main(["--db", str(db)]) == 0
        out = capsys.readouterr().out
        # 2 matched dates, < 120 prior obs in the fixture: every feature reported with n and INSUFFICIENT_N
        assert "matched dates: 2" in out
        for k in VF.FEATURES:
            assert any(l.split()[:3] == [k, "0", "-"] and l.endswith("INSUFFICIENT_N") for l in out.splitlines()), k

    # 7 — append-only triggers
    def test_triggers_block_update_and_delete_not_drop(self, db):
        eng = _eng(db)
        VF.backfill(eng, end=SESSIONS[5])
        assert _trigger_names(db) == {"trg_vfh_no_update", "trg_vfh_no_delete"}
        con = sqlite3.connect(db)
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(f"UPDATE {VF.TABLE} SET iv_atm = 0.5")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(f"DELETE FROM {VF.TABLE}")
        con.rollback()
        assert con.execute(f"SELECT COUNT(*) FROM {VF.TABLE}").fetchone()[0] == 6
        con.execute(f"DROP TABLE {VF.TABLE}")                       # the rebuild path is not blocked
        con.commit()
        con.close()
        assert _trigger_names(db) == set() and not VF.table_present(_eng(db))

    def test_triggers_reach_an_existing_table_and_the_app_path(self, tmp_path, monkeypatch):
        eng = _eng(tmp_path / "old.db")
        VF.ensure_tables(eng)
        with eng.begin() as c:                                      # a table created before the triggers
            c.execute(text("DROP TRIGGER trg_vfh_no_update"))
            c.execute(text("DROP TRIGGER trg_vfh_no_delete"))
        VF.ensure_vol_history_triggers(eng)
        VF.ensure_vol_history_triggers(eng)                          # idempotent
        assert _trigger_names(tmp_path / "old.db") == {"trg_vfh_no_update", "trg_vfh_no_delete"}
        VF.ensure_vol_history_triggers(_eng(tmp_path / "none.db"))   # no table: no-op, no error
        from backend.db import session as S
        for name in ("app.db", "old2.db"):
            e = _eng(tmp_path / name)
            if name == "old2.db":
                VF.ensure_tables(e)
                with e.begin() as c:
                    c.execute(text("DROP TRIGGER trg_vfh_no_update"))
                    c.execute(text("DROP TRIGGER trg_vfh_no_delete"))
            monkeypatch.setattr(S, "_engine", e)
            monkeypatch.setattr(S, "_DB_PATH", tmp_path / name)
            S.create_all_tables()
            assert _trigger_names(tmp_path / name) == {"trg_vfh_no_update", "trg_vfh_no_delete"}, name
