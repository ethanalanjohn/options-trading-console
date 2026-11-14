"""
tests/test_eventcal_backfill.py — Stage 6 phase A: the outcome-blind PIT
reconstruction (backend/eventcal/reconstruction.py, scripts/eventcal_backfill.py)
against docs/EVENTCAL_PREREGISTRATION.md §0–§2.6 and spec Stage 6 acceptance
(a)/(b).

  * the shipped scoring code is what runs (equivalence with the live /risk
    path on the same DB: SER, SV, C_cov);
  * append-only tables with ABORT triggers; a re-run inserts nothing;
  * the leakage audit is all zeros on a clean DB, and the SQL audit catches a
    planted violation;
  * injecting a FUTURE-dated v1 event / withdrawal / schedule document /
    vol_feature_history / VIX / feature / HAR bar leaves every earlier
    session's reconstructed scores unchanged (and changes a later session —
    the positive control);
  * event_v2 visible at a historical instant ⇒ the run aborts with nothing
    written; a backfilled event_v2 row without a PIT known_at is hindsight-only
    and excluded (acceptance (b));
  * CC_hist = 55·C_cov + 45 and C_cov is the gate's own window answer;
  * the prereg / constants guards refuse; the CLI refuses a file named
    irondesk.db; the module never names an outcome column.

All synthetic, offline, temp DBs only.  No outcome is computed anywhere.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import random
import shutil
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import backend.forecast.registry as FR
from backend.db.models import Base
from backend.eventcal import calibration_contracts as CCN
from backend.eventcal import fragility as FG
from backend.eventcal import reconstruction as R
from backend.eventcal import scoring as SC
from backend.eventcal import service, store
from backend.eventcal.models import ensure_eventcal_triggers
from backend.eventcal.normalize import normalize_event
from backend.feed.calendar import is_trading_day
from backend.forecast import s7_data as SD
from backend.forecast.rv import forecasters_from_rules_toml
from backend.history import vol_features as VF
from backend.rules import events as EV
from backend.rules.registry import load_model_config

UTC = dt.timezone.utc
D = dt.date
REQUIRED = ("RBI_MPC", "IN_CPI", "UNION_BUDGET", "US_FOMC", "US_CPI", "US_NFP", "IN_ELECTION_RESULT")
PUB = dt.datetime(2024, 12, 1, 0, 0, tzinfo=UTC)
START, END = D(2026, 10, 5), D(2026, 10, 16)
CUT = D(2026, 10, 12)                       # the "future" date used by the injection tests
DATA_END = D(2026, 11, 13)                  # synthetic data runs past the sample (future rows exist)


def _days(a: dt.date, b: dt.date) -> list[dt.date]:
    out, d = [], a
    while d <= b:
        if is_trading_day(d):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _doc(t, *, doc_id=None, pub=PUB, cf=D(2025, 1, 1), ct=D(2026, 12, 31)):
    return EV.ScheduleDoc(doc_id or f"DOC_{t}", t, f"https://example.org/{t}", pub, "test schedule", cf, ct,
                          f"{t} schedule")


def _ev(t, day, ts=None, *, doc_id=None, known=PUB, withdrawn=None):
    return EV.Event(t, day, ts, known, doc_id or f"DOC_{t}", f"https://example.org/{t}/{day}", f"{t} {day}",
                    None, None, withdrawn, "https://example.org/w" if withdrawn else None)


def _utc(y, m, d, hh, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=UTC)


V1_EVENTS = [
    _ev("US_NFP", D(2026, 10, 2), _utc(2026, 10, 2, 12, 30)),
    _ev("RBI_MPC", D(2026, 10, 7), _utc(2026, 10, 7, 4, 30)),
    _ev("IN_CPI", D(2026, 10, 12)),                                     # untimed
    _ev("US_CPI", D(2026, 10, 14), _utc(2026, 10, 14, 12, 30)),
    _ev("US_FOMC", D(2026, 10, 28), _utc(2026, 10, 28, 18, 0)),
    _ev("US_NFP", D(2026, 11, 6), _utc(2026, 11, 6, 13, 30)),
]


def _insert_hist(c, d, rng):
    vals = {"symbol": "NIFTY", "date": d.isoformat(), "source": VF.SOURCE, "data_tier": VF.DATA_TIER,
            "tenor_series": VF.TENOR_SERIES, "known_after_ts_ist": VF.known_after(d),
            "expiry": (d + dt.timedelta(days=6)).isoformat(), "dte_cal": 6, "t_years": 4.0 / 252.0,
            "iv_atm": 0.10 + 0.08 * rng.random(), "rv_20": 0.12, "vrp": rng.gauss(0, 0.02),
            "ts_slope": rng.gauss(-0.01, 0.01), "rr_25": rng.gauss(-0.03, 0.01),
            "iv_percentile": 100 * rng.random(), "vrp_z": rng.gauss(0, 1), "rr_25_z": rng.gauss(0, 1),
            "null_reasons": "{}", "inputs": "{}", "inputs_sha256": "0" * 64, "code_sha256": "0" * 64,
            "method_version": VF.METHOD_VERSION, "computed_at": "2026-11-14T00:00:00+00:00"}
    c.execute(text(f"INSERT INTO {VF.TABLE} ({', '.join(vals)}) VALUES ({', '.join(':' + k for k in vals)})"), vals)


def _insert_feature(c, d, rng, sid):
    ts = f"{d.isoformat()}T15:30:00+05:30"
    c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, dte_cal, dte_eff, source, status) "
                   "VALUES (:id, :tu, :ti, 'NIFTY', :e, 5, 0.016, 'test', 'ok')"),
              {"id": sid, "tu": ts, "ti": ts, "e": (d + dt.timedelta(days=5)).isoformat()})
    vals = {"iv_atm": 0.10 + 0.08 * rng.random(), "rv_20": 0.12, "vrp": rng.gauss(0, 0.02), "ts_slope": -0.01,
            "regime": "R1", "regime_confidence": 0.6, "event_flag": 0.0}
    c.execute(text(f"INSERT INTO feature_snapshot (snapshot_id, {', '.join(vals)}) "
                   f"VALUES (:sid, {', '.join(':' + k for k in vals)})"), {"sid": sid, **vals})


def _build(path: Path, *, docs=None, events=None) -> Path:
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    ensure_eventcal_triggers(eng)
    FR.ensure_tables(eng)
    VF.ensure_tables(eng)
    rng = random.Random(11)
    days = _days(D(2025, 1, 2), DATA_END)
    with eng.begin() as c:
        c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                       "traded, source_format, source_file, ingested_at) VALUES ('2025-01-02', 'NIFTY', "
                       "'OPTIDX', '2025-01-02', 0.0, 'CE', 0, 'udiff', 't', 'x')"))
        px, bars = 24000.0, []
        for d in days:
            o = px
            px = px * math.exp(rng.gauss(0, 0.009))
            bars.append({"d": d.isoformat(), "o": o, "h": max(o, px) * 1.003, "l": min(o, px) * 0.997, "c": px})
        c.execute(text("INSERT INTO daily_ohlc (symbol, date, open, high, low, close) VALUES ('NIFTY', :d, :o, :h, "
                       ":l, :c)"), bars)
        c.execute(text("INSERT INTO india_vix_daily (date, close, source, ingested_at) VALUES (:d, :c, 't', 'x')"),
                  [{"d": d.isoformat(), "c": 11.0 + 7.0 * rng.random()} for d in days])
    with eng.begin() as c:
        for d in days:
            _insert_hist(c, d, rng)
        for i, d in enumerate(x for x in days if x >= D(2026, 7, 1)):
            _insert_feature(c, d, rng, i + 1)
    prim = forecasters_from_rules_toml()[load_model_config()["forecasters"]["IV_PREMIUM"]["primary_model"]]
    with Session(eng) as s:
        FR.register_model(s, model_id=prim.model_id, version=prim.version, config_hash=prim.hash,
                          kind="point_forecast", target="rv", config=prim.cfg, status="OOS_EVALUATED",
                          metrics={"authorisation": {"target_end_dates": [d.isoformat() for d in days[:300]]}},
                          trained_until=days[299])
        EV.seed_tables(s, docs if docs is not None else [_doc(t) for t in REQUIRED],
                       events if events is not None else list(V1_EVENTS))
        # live-ingest event_v2 + fetch log, all recorded AFTER every historical instant (hindsight)
        store.insert_event(s, normalize_event(event_type="US_FOMC", event_date="2026-10-28", status="CONFIRMED",
                                              title="FOMC", source_id="FED_FOMC", source_url="https://fed",
                                              origin_tz="UTC", uid_hint="US_FOMC:2026-10-28",
                                              event_ts="2026-10-28T18:00:00+00:00"),
                           entered_by="fetcher:FED_FOMC", recorded_at="2026-11-13T16:22:32+00:00")
        s.commit()
    with eng.begin() as c:
        c.execute(text("INSERT INTO event_fetch_log_v2 (source_id, fetched_at, url, http_status, outcome) "
                       "VALUES ('FED_FOMC', '2026-11-13T16:14:07+00:00', 'https://fed', 200, 'ok')"))
    eng.dispose()
    # s7_structure_sample: structural columns real, everything else a dummy
    fp, ref = SD.rules_fingerprint(SD.default_rule().template), SD.rules_ref(SD.default_rule())
    con = sqlite3.connect(path)
    con.execute(SD._DDL)
    ss = days
    for d in _days(START, END):
        if d == D(2026, 10, 9):
            continue                                       # one session without a structure row
        exp = next(x for x in (d + dt.timedelta(days=k) for k in range(11, 18)) if x.weekday() == 1)
        te = max(x for x in ss if x < exp)
        con.execute(f"INSERT INTO {SD.TABLE} (session_date, expiry, time_exit_session, spot, short_put, long_put, "
                    "short_call, long_call, entry_prices_json, entry_ivs_json, holding_sessions, notes_json, "
                    "rules_ref, rules_fingerprint, built_at, builder) VALUES (?, ?, ?, 1, 1, 1, 1, 1, '{}', '{}', "
                    "5, '[]', ?, ?, 'x', 'test')", (d.isoformat(), exp.isoformat(), te.isoformat(), ref, fp))
    con.commit()
    con.close()
    return path


@pytest.fixture(scope="module")
def base_db(tmp_path_factory) -> Path:
    return _build(tmp_path_factory.mktemp("recon") / "base.db")


@pytest.fixture(scope="module")
def base_run(base_db, tmp_path_factory) -> dict:
    p = tmp_path_factory.mktemp("recon_dry") / "dry.db"
    shutil.copy(base_db, p)
    return R.run(p, start=START, end=END, write=False)


def _copy(base_db: Path, tmp_path: Path, name: str = "copy.db") -> Path:
    p = tmp_path / name
    shutil.copy(base_db, p)
    return p


def _views(res: dict) -> dict:
    return {r["session"]["session_date"]: R.score_view(r) for r in res["records"]}


def _exec(p: Path, *sql, drop_triggers=()):
    con = sqlite3.connect(p)
    for t in drop_triggers:
        con.execute(f"DROP TRIGGER IF EXISTS {t}")
    for q in sql:
        if isinstance(q, tuple):
            con.execute(*q)
        else:
            con.execute(q)
    con.commit()
    con.close()


# ── the run, storage, idempotency, append-only ────────────────────────────────

def test_run_writes_audits_and_is_idempotent(base_db, tmp_path):
    p = _copy(base_db, tmp_path)
    res = R.run(p, start=START, end=END)
    n = len(_days(START, END))
    assert res["status"] == "WRITTEN" and res["rows_written"] == n and res["profile_rows_written"] == 3 * n
    assert res["leakage_audit"]["ok"] is True
    assert all(v == 0 for v in res["leakage_audit"]["counts"].values())
    assert all(v == 0 for v in res["audit_totals"].values())
    assert res["sample"]["n_without_s7_row"] == 1 and res["sample"]["sessions_without_s7_row"] == ["2026-10-09"]
    eng = create_engine(f"sqlite:///{p}")
    with eng.connect() as c:
        run = c.execute(text(f"SELECT * FROM {R.RUN_TABLE}")).mappings().one()
        assert run["prereg_sha256"] == CCN.PREREG_SHA256
        assert run["config_hash"] == CCN.CONSTANTS_HASH_AT_FREEZE
        assert run["n_session_rows"] == n and json.loads(run["leakage_audit_json"])["ok"] is True
        rows = c.execute(text(f"SELECT * FROM {R.TABLE} ORDER BY session_date")).mappings().all()
        assert [r["session_date"] for r in rows] == [d.isoformat() for d in _days(START, END)]
        for r in rows:
            assert r["prereg_sha256"] == CCN.PREREG_SHA256 and r["code_sha256"] == run["code_sha256"]
            assert r["instant_ist"].endswith("T15:00:00+05:30")
            assert len(r["inputs_fingerprint"]) == 64
            assert r["inputs_fingerprint"] == R.sha256_text(r["inputs_json"])
        assert c.execute(text(f"SELECT count(*) FROM {R.PROFILE_TABLE}")).scalar() == 3 * n
    eng.dispose()
    again = R.run(p, start=START, end=END)                 # re-run: inserts nothing
    assert again["status"] == "ALREADY_RECONSTRUCTED" and again["rows_written"] == 0
    assert again["run_key"] == res["run_key"]
    con = sqlite3.connect(p)
    assert con.execute(f"SELECT count(*) FROM {R.TABLE}").fetchone()[0] == n
    assert con.execute(f"SELECT count(*) FROM {R.RUN_TABLE}").fetchone()[0] == 1
    for t in R.TABLES:                                     # append-only, ABORT triggers
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(f"UPDATE {t} SET run_key = 'x'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(f"DELETE FROM {t}")
    _assert_no_replace(con)
    con.close()


def _assert_no_replace(con: sqlite3.Connection) -> None:
    """INSERT OR REPLACE (and a plain duplicate INSERT) on an existing unique
    key, or on an existing id, aborts on a RAW connection: recursive_triggers
    is OFF here (sqlite3's default), so only the BEFORE INSERT guard stops it."""
    assert con.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
    for t in R.TABLES:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        before = con.execute(f"SELECT * FROM {t} ORDER BY id").fetchall()
        row = before[0]
        no_id = [c for c in cols if c != "id"]
        vals = [row[cols.index(c)] for c in no_id]
        for verb in ("INSERT OR REPLACE", "INSERT"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                con.execute(f"{verb} INTO {t} ({', '.join(no_id)}) VALUES ({', '.join('?' for _ in no_id)})", vals)
        fresh = list(row)                                   # same id, a fresh unique key
        fresh[cols.index("run_key")] = "f" * 64
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(f"INSERT OR REPLACE INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                        fresh)
        assert con.execute(f"SELECT * FROM {t} ORDER BY id").fetchall() == before
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"trg_ecrr_no_replace", "trg_ecr_no_replace", "trg_ecrp_no_replace"} <= names


def test_dry_run_writes_nothing(base_db, tmp_path):
    p = _copy(base_db, tmp_path)
    res = R.run(p, start=START, end=END, write=False)
    assert res["status"] == "DRY_RUN" and res["rows_written"] == 0
    con = sqlite3.connect(p)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert not names & set(R.TABLES)


def test_run_is_deterministic(base_db, base_run, tmp_path):
    again = R.run(_copy(base_db, tmp_path), start=START, end=END, write=False)
    assert again["run_key"] == base_run["run_key"]
    assert [r["session"] for r in again["records"]] == [r["session"] for r in base_run["records"]]


# ── the shipped code is what runs ─────────────────────────────────────────────

def test_equivalent_to_the_live_scoring_path(base_db, base_run):
    """SER, SV and C_cov per session equal what the shipped /risk path computes
    on the same DB with its own default reads (the reconstruction only
    restricts inputs — it re-implements nothing)."""
    eng = create_engine(f"sqlite:///{base_db}")
    with Session(eng) as db:
        for rec in base_run["records"]:
            s = rec["session"]
            Dd = D.fromisoformat(s["session_date"])
            T = service.decision_ts(Dd)
            ctx = SC.build_context(db, Dd, now=T)
            ser = SC.daily_ser(ctx, Dd)
            assert (ser["state"], ser["score"], ser.get("score_lower_bound")) == \
                   (s["ser_state"], s["ser_score"], s["ser_score_lower_bound"])
            assert json.dumps(ser["reasons"], sort_keys=True, separators=(",", ":")) == s["ser_reasons_json"]
            sv = FG.surprise_vulnerability(db, Dd)            # the default, unrestricted reads
            assert (sv["state"], sv["score"]) == (s["sv_state"], s["sv_score"])
            assert [(c["name"], c["state"], R._r(c["score"])) for c in sv["components"]] == \
                   [(c["name"], c["state"], c["score"]) for c in json.loads(s["sv_components_json"])]
            cc = SC.calendar_confidence(db, ctx, health={})
            for p in rec["profiles"]:
                assert cc[p["profile_id"]]["components"]["C_cov"]["value"] == p["c_cov"]
    eng.dispose()


def test_sv_is_measured_and_ser_sees_v1_events(base_run):
    S = [r["session"] for r in base_run["records"]]
    assert all(s["ser_state"] == "OK" for s in S)
    assert all(s["sv_state"] == "OK" and s["sv_n_ok"] == 8 for s in S)   # liquidity_stress always UNKNOWN
    rbi = next(s for s in S if s["session_date"] == "2026-10-06")
    cl = json.loads(rbi["ser_clusters_json"])
    assert any(c["types"] == ["RBI_MPC"] and c["offset"] == 1 and c["w"] == 0.85 for c in cl)
    assert all(json.loads(s["inputs_json"])["event_v2_visible"] == 0 for s in S)


def test_cc_hist_is_coverage_only_and_c_cov_is_the_gate_answer(base_run):
    for rec in base_run["records"]:
        for p in rec["profiles"]:
            assert p["cc_hist"] == pytest.approx(55.0 * p["c_cov"] + 45.0)
            assert (p["cc_hist"] < CCN.CC_THRESHOLD) == (p["c_cov"] == 0.0)
            assert (p["c_cov"] == 1.0) == bool(p["gate_window_complete"])
            if p["c_cov"] == 1.0:
                assert p["comp_state"] != "RISK_ASSESSMENT_INCOMPLETE"


def test_holding_period_substitution(base_run):
    by = {r["session"]["session_date"]: r for r in base_run["records"]}
    miss = by["2026-10-09"]["session"]
    assert miss["hold_state"] == "UNAVAILABLE" and miss["hold_exit_session"] is None
    ok = by["2026-10-06"]["session"]
    assert ok["hold_state"] == "OK" and ok["hold_expiry"] == "2026-10-20" and ok["hold_exit_session"] == "2026-10-19"
    assert ok["hold_n_sessions"] == len(_days(D(2026, 10, 6), D(2026, 10, 19)))


# ── leakage: future-dated inputs never move an earlier session ────────────────

def _assert_split(base: dict, other: dict, cut_instant: dt.datetime, *, by="instant"):
    """Sessions before the cut are identical; at least one at/after it differs."""
    a, b = _views(base), _views(other)
    assert a.keys() == b.keys()
    before = [d for d in a if service.decision_ts(D.fromisoformat(d)) < cut_instant] if by == "instant" else \
        [d for d in a if D.fromisoformat(d) <= cut_instant]
    after = [d for d in a if d not in before]
    assert before and after
    for d in before:
        assert a[d] == b[d], d
    assert any(a[d] != b[d] for d in after), "positive control: the injected row must matter once visible"


def test_future_v1_event_does_not_change_earlier_sessions(base_db, base_run, tmp_path):
    late = _utc(2026, 10, 12, 0, 0)                        # a doc published mid-sample
    docs = [_doc(t) for t in REQUIRED] + [_doc("US_FOMC", doc_id="DOC_FOMC_LATE", pub=late,
                                              cf=D(2026, 10, 1), ct=D(2026, 10, 31))]
    events = list(V1_EVENTS) + [_ev("US_FOMC", D(2026, 10, 14), _utc(2026, 10, 14, 18, 0),
                                    doc_id="DOC_FOMC_LATE", known=late)]
    p = _build(tmp_path / "late_event.db", docs=docs, events=events)
    other = R.run(p, start=START, end=END, write=False)
    assert all(v == 0 for v in other["audit_totals"].values())
    _assert_split(base_run, other, late)


def test_future_withdrawal_does_not_change_earlier_sessions(base_db, base_run, tmp_path):
    wd = _utc(2026, 10, 12, 0, 0)
    events = [e if not (e.event_type == "US_CPI" and e.event_date == D(2026, 10, 14)) else
              _ev("US_CPI", D(2026, 10, 14), _utc(2026, 10, 14, 12, 30), withdrawn=wd) for e in V1_EVENTS]
    p = _build(tmp_path / "withdrawn.db", events=events)
    other = R.run(p, start=START, end=END, write=False)
    _assert_split(base_run, other, wd)


def test_future_schedule_doc_does_not_change_earlier_sessions(tmp_path):
    """US_CPI coverage ends 2026-10-09; a later document (published 10-14)
    extends it.  Sessions before its publication see the gap identically."""
    cut_docs = [_doc(t) if t != "US_CPI" else _doc(t, ct=D(2026, 10, 9)) for t in REQUIRED]
    a = R.run(_build(tmp_path / "gap.db", docs=cut_docs), start=START, end=END, write=False)
    pub = _utc(2026, 10, 14, 0, 0)
    b = R.run(_build(tmp_path / "gap_fixed.db", docs=cut_docs + [_doc("US_CPI", doc_id="DOC_US_CPI_2", pub=pub,
                                                                      cf=D(2026, 10, 10), ct=D(2026, 12, 31))]),
              start=START, end=END, write=False)
    va = _views(a)
    early = va["2026-10-05"]
    assert early["session"]["ser_state"] == "UNKNOWN" and early["session"]["ser_n_coverage_gaps"] >= 1
    assert all(v == 0 for v in b["audit_totals"].values())
    _assert_split(a, b, pub)
    # the gap reaches the gate windows late in the sample: C_cov 0 => INCOMPLETE, CC_hist 45
    inc = [p for r in a["records"] for p in r["profiles"] if p["c_cov"] == 0.0]
    assert inc and all(p["cc_hist"] == 45.0 and p["comp_state"] == "RISK_ASSESSMENT_INCOMPLETE"
                       and not p["gate_window_complete"] for p in inc)


def test_future_market_rows_do_not_change_earlier_sessions(base_db, base_run, tmp_path):
    """vol_feature_history / india_vix_daily / feature_snapshot / daily_ohlc
    rows dated CUT are rewritten: every session D <= CUT is unchanged (rows
    dated >= D are never read); the session after CUT ranks CUT's row."""
    p = _copy(base_db, tmp_path)
    c = CUT.isoformat()
    _exec(p,
          (f"UPDATE {VF.TABLE} SET iv_atm = 0.95, vrp = 0.5, ts_slope = 0.3, rr_25 = 0.4 WHERE date = ?", (c,)),
          ("UPDATE india_vix_daily SET close = 80.0 WHERE date = ?", (c,)),
          ("UPDATE daily_ohlc SET close = close * 1.08, high = high * 1.08 WHERE date = ?", (c,)),
          ("UPDATE feature_snapshot SET regime = 'R5' WHERE snapshot_id IN (SELECT id FROM chain_snapshot "
           "WHERE substr(ts_ist, 1, 10) = ?)", (c,)),
          drop_triggers=("trg_vfh_no_update", "trg_vfh_no_delete"))
    other = R.run(p, start=START, end=END, write=False)
    assert all(v == 0 for v in other["audit_totals"].values())
    _assert_split(base_run, other, CUT, by="date")
    a, b = _views(base_run), _views(other)
    assert a["2026-10-13"]["session"]["sv_score"] != b["2026-10-13"]["session"]["sv_score"]


# ── hindsight exclusion and the abort triggers ────────────────────────────────

def _insert_v2(p: Path, *, recorded: str, backfilled: bool = False, known_at=None):
    eng = create_engine(f"sqlite:///{p}")
    with Session(eng) as s:
        store.insert_event(s, normalize_event(event_type="US_CPI", event_date="2026-10-14", status="CONFIRMED",
                                              title="CPI", source_id="BLS_SCHEDULE", source_url="https://bls",
                                              origin_tz="UTC", uid_hint="US_CPI:2026-10-14:bf",
                                              event_ts="2026-10-14T12:30:00+00:00", backfilled=backfilled,
                                              known_at=known_at, known_at_basis="test" if known_at else None),
                           entered_by="manual:test", recorded_at=recorded)
        s.commit()
    eng.dispose()


def _no_recon_tables(p: Path) -> bool:
    con = sqlite3.connect(p)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    return not names & set(R.TABLES)


def test_event_v2_visible_at_a_historical_instant_aborts(base_db, tmp_path):
    p = _copy(base_db, tmp_path)
    _insert_v2(p, recorded="2026-10-01T00:00:00+00:00")   # a live (non-backfilled) row recorded before T
    with pytest.raises(R.LeakageAbort, match="event_v2_rows_visible"):
        R.run(p, start=START, end=END)
    assert _no_recon_tables(p)


def test_backfilled_event_v2_with_pit_known_at_also_aborts(base_db, tmp_path):
    """The pre-registration covers the v1-only basis: a citable backfilled
    event_v2 row visible at T is outside it, so the run refuses."""
    p = _copy(base_db, tmp_path)
    _insert_v2(p, recorded="2026-10-01T00:00:00+00:00", backfilled=True, known_at="2026-09-01T00:00:00+00:00")
    with pytest.raises(R.LeakageAbort):
        R.run(p, start=START, end=END)
    assert _no_recon_tables(p)


def test_hindsight_backfilled_row_is_excluded(base_db, base_run, tmp_path):
    """Acceptance (b): backfilled without a PIT known_at ⇒ never visible."""
    p = _copy(base_db, tmp_path)
    _insert_v2(p, recorded="2026-10-01T00:00:00+00:00", backfilled=True, known_at=None)
    res = R.run(p, start=START, end=END)
    assert res["status"] == "WRITTEN" and res["leakage_audit"]["ok"]
    assert res["leakage_audit"]["excluded_rows_reported"]["event_v2_hindsight_rows_backfilled_without_known_at"] == 1
    assert _views(res) == _views(base_run)


def test_fetch_log_row_before_T_aborts(base_db, tmp_path):
    p = _copy(base_db, tmp_path)
    _exec(p, "INSERT INTO event_fetch_log_v2 (source_id, fetched_at, url, http_status, outcome) "
             "VALUES ('BLS_SCHEDULE', '2026-10-01T00:00:00+00:00', 'https://bls', 200, 'ok')")
    with pytest.raises(R.LeakageAbort, match="fetch_log_rows_visible"):
        R.run(p, start=START, end=END)


def test_sql_audit_catches_a_planted_violation(base_db, tmp_path):
    p = _copy(base_db, tmp_path)
    res = R.run(p, start=START, end=END)
    eng = create_engine(f"sqlite:///{p}")
    with eng.begin() as c:
        row = dict(c.execute(text(f"SELECT * FROM {R.TABLE} WHERE run_key = :k AND session_date = '2026-10-05'"),
                             {"k": res["run_key"]}).mappings().one())
        inp = json.loads(row["inputs_json"])
        inp["v1_events"].append("US_NFP|2026-11-06|DOC_US_NFP")   # fine: known since 2024
        inp["schedule_docs"].append("DOC_X")                       # no such doc
        inp["sv"]["vol_last"] = "2026-10-05"                       # dated >= D
        row.update(id=None, run_key="planted", inputs_json=json.dumps(inp))
        cols = [k for k in row if k != "id"]
        c.execute(text(f"INSERT INTO {R.TABLE} ({', '.join(cols)}) VALUES ({', '.join(':' + k for k in cols)})"),
                  row)
        # a v1 row that becomes known only after the instant
        c.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, event_ts, known_at, doc_id, "
                       "source_url, title) VALUES ('US_FOMC', '2026-10-15', NULL, '2026-10-10T00:00:00+00:00', "
                       "'DOC_LATE_X', 'https://x', 'late')"))
        row2 = dict(row, run_key="planted2", inputs_json=json.dumps({**inp, "v1_events": ["US_FOMC|2026-10-15|DOC_LATE_X"],
                                                                     "schedule_docs": [], "sv": {}}))
        c.execute(text(f"INSERT INTO {R.TABLE} ({', '.join(cols)}) VALUES ({', '.join(':' + k for k in cols)})"),
                  row2)
        a1 = R.leakage_audit(c, "planted")
        a2 = R.leakage_audit(c, "planted2")
        clean = R.leakage_audit(c, res["run_key"])
    eng.dispose()
    assert clean["ok"]
    assert not a1["ok"] and a1["counts"]["schedule_docs_used_without_db_row"] == 1
    assert a1["counts"]["vol_history_rows_dated_ge_D"] == 1
    assert not a2["ok"] and a2["counts"]["v1_events_used_not_visible_at_T"] == 1


def test_audited_calendar_records_instants_and_docs():
    base = EV.EventCalendar([_doc("US_CPI")], [_ev("US_CPI", D(2026, 10, 14))], EV.load_taxonomy())
    cal = R.AuditedCalendar(base)
    assert cal.fingerprint() == base.fingerprint()
    T = service.decision_ts(D(2026, 10, 5))
    cal.begin(T)
    assert cal.covered("US_CPI", D(2026, 10, 5), T) is True
    assert cal.covered("US_FOMC", D(2026, 10, 5), T) is False
    cal.known_events(T)
    cal.covered("US_CPI", D(2026, 10, 5), T + dt.timedelta(hours=1))
    cal.covered("US_CPI", D(2026, 10, 5))
    log = cal.end()
    assert log["docs"] == {"DOC_US_CPI"}
    assert log["as_of_after_T"] == 1 and log["as_of_none"] == 1


def test_pit_inputs_forbid_non_pit_reads(base_db):
    eng = create_engine(f"sqlite:///{base_db}")
    with Session(eng) as db:
        pit = R.PITInputs(db, first_day=START, last_day=END)
        for call in (lambda: pit.feed_health(service.decision_ts(START)), lambda: pit.health_inputs(),
                     lambda: pit.listed_expiries("NIFTY", START)):
            with pytest.raises(R.ReconstructionAbort, match="not point-in-time"):
                call()
        inp = pit.sv_inputs(CUT)
        rec = inp["record"]
        assert rec["vol_last"] < CUT.isoformat() and rec["vix_last"] < CUT.isoformat()
        assert rec["bars_last"] < CUT.isoformat() and rec["feature_last"] < CUT.isoformat()
        assert all(b.date < CUT for b in inp["rv_context"].bars)
    eng.dispose()


# ── guards ────────────────────────────────────────────────────────────────────

def test_refuses_when_constants_or_prereg_changed(base_db, tmp_path, monkeypatch):
    p = _copy(base_db, tmp_path)
    monkeypatch.setitem(SC.BASE_IMPORTANCE, "US_CPI", 0.56)
    with pytest.raises(RuntimeError, match="constants"):
        R.run(p, start=START, end=END)
    monkeypatch.undo()
    edited = tmp_path / "prereg.md"
    edited.write_text(CCN.PREREG_PATH.read_text() + "\nedit\n")
    monkeypatch.setattr(CCN, "PREREG_PATH", edited)
    with pytest.raises(RuntimeError, match="edited"):
        R.run(p, start=START, end=END)
    assert _no_recon_tables(p)


def test_cli(base_db, tmp_path):
    from scripts import eventcal_backfill as CLI
    lines = []
    live = tmp_path / "irondesk.db"
    shutil.copy(base_db, live)
    assert CLI.main(["--db", str(live), "--from", START.isoformat(), "--to", END.isoformat()], out=lines.append) == 2
    assert "refusing" in lines[-1] and _no_recon_tables(live)
    p = _copy(base_db, tmp_path, "research_copy.db")
    js = tmp_path / "rep.json"
    assert CLI.main(["--db", str(p), "--from", START.isoformat(), "--to", END.isoformat(), "--json", str(js),
                     "--quiet"], out=lines.append) == 0
    rep = json.loads(js.read_text())
    assert rep["status"] == "WRITTEN" and rep["rows_written"] == len(_days(START, END))
    assert rep["summary"]["ser"]["state_counts"] == {"OK": len(_days(START, END))}
    assert CLI.main(["--db", str(p), "--from", START.isoformat(), "--to", END.isoformat(), "--json", str(js),
                     "--quiet"], out=lines.append) == 0
    assert json.loads(js.read_text())["status"] == "ALREADY_RECONSTRUCTED"
    assert CLI.main(["--db", str(p), "--audit-only", "--quiet"], out=lines.append) == 0
    assert json.loads(lines[-1])["ok"] is True


def test_summary_reports_only_score_side_facts(base_run):
    s = base_run["summary"]
    assert set(s) == {"n_sessions", "n_by_half", "ser", "sv", "coverage", "hold", "composite",
                      "session_list_deviations", "ser_untimed_sensitivity"}
    blob = json.dumps(s).lower()
    for word in ("touch", "return", "gap_target", "realised_vol_5", "pnl", "y1", "rho5"):
        assert word not in blob, word


def test_reconstruction_never_names_an_outcome_column():
    """Outcome-blind by construction: the code that builds the scores never
    names a target column (s7 touch label, terminal close)."""
    for rel in ("backend/eventcal/reconstruction.py", "scripts/eventcal_backfill.py"):
        src = (CCN.REPO_ROOT / rel).read_text().lower()
        for word in ("touched", "first_touch", "terminal_close"):
            assert word not in src, (rel, word)
    assert R.HOLD_COLUMNS == ("session_date", "expiry", "time_exit_session", "rules_fingerprint")


# ── amendment: session-list deviations, untimed sensitivity, run identity ─────

def test_adhoc_closure_counter_is_reported_not_an_abort(base_db, tmp_path, monkeypatch):
    """§2.0: sessions whose window (previous session, D+10) contains an ad-hoc
    closure are counted (reported only); the leakage audit is unaffected."""
    closure = D(2026, 10, 20)                               # a feed.calendar holiday: not a session
    assert not is_trading_day(closure)
    monkeypatch.setattr(CCN, "ADHOC_CLOSURES", {closure: "synthetic test closure"})
    res = R.run(_copy(base_db, tmp_path), start=START, end=END, write=False)
    assert all(v == 0 for v in res["audit_totals"].values())
    sessions = [d for d in _days(START, D(2026, 11, 13))]
    got, want = {}, {}
    for r in res["records"]:
        Dd = D.fromisoformat(r["session"]["session_date"])
        got[Dd] = r["session"]["adhoc_closures_in_window"]
        i = sessions.index(Dd)
        want[Dd] = int(sessions[i - 1] < closure < sessions[i + 10]) if i > 0 else int(closure < sessions[i + 10])
        assert json.loads(r["session"]["session_list_deviations_json"])["adhoc_closures"] == (
            [closure.isoformat()] if got[Dd] else [])
    assert got == want and 0 < sum(got.values()) < len(got)
    dev = res["summary"]["session_list_deviations"]
    assert dev["sessions_with_adhoc_closure_in_window"] == sum(got.values())
    assert res["sample"]["n_sessions_with_reported_counter"]["adhoc_closures_in_window"] == sum(got.values())


def test_frozen_closure_lists():
    assert set(CCN.ADHOC_CLOSURES) == {D(2023, 6, 29), D(2024, 1, 22), D(2024, 5, 20), D(2024, 11, 20),
                                      D(2026, 1, 15)}
    assert set(CCN.MISSING_FILE_NON_SESSIONS) == {D(2021, 3, 30)}
    assert all(d.weekday() < 5 for d in (*CCN.ADHOC_CLOSURES, *CCN.MISSING_FILE_NON_SESSIONS))
    ss = [D(2024, 1, 18), D(2024, 1, 19), D(2024, 1, 23), D(2024, 1, 24)]
    assert CCN.closures_in_window(D(2024, 1, 19), ss) == [D(2024, 1, 22)]
    assert CCN.closures_in_window(D(2024, 1, 23), ss) == [D(2024, 1, 22)]      # (prev session, D+10)
    assert CCN.closures_in_window(D(2024, 1, 24), ss) == []
    assert CCN.closures_in_window(D(2024, 1, 20), ss) is None


def test_untimed_sensitivity_is_computed_from_the_same_context(base_run, base_db):
    """§2.2 sensitivity: SER with every v1 event's time removed, on the same
    decision instant and coverage; stored beside the primary SER."""
    for r in base_run["records"]:
        s = r["session"]
        assert s["ser_untimed_state"] in ("OK", "UNKNOWN")
        assert s["ser_untimed_state"] == s["ser_state"]          # coverage is unchanged by the times
        for c in json.loads(s["ser_untimed_clusters_json"]):
            assert c["offset"] >= 0
    eng = create_engine(f"sqlite:///{base_db}")
    with Session(eng) as db:
        pit = R.PITInputs(db, first_day=START, last_day=END)
        base, _ = pit.calendar()
        u = pit.untimed_calendar()
        assert len(u.events) == len(base.events) and any(e.event_ts for e in base.events)
        assert all(e.event_ts is None for e in u.events)
        assert [(e.event_type, e.event_date, e.known_at) for e in u.events] == \
            [(e.event_type, e.event_date, e.known_at) for e in base.events]
    eng.dispose()


NEW_IDENTITY_FILES = ("backend/feed/calendar.py", "backend/rules/select.py", "backend/rules/gate_inputs.py",
                      "backend/forecast/s7_data.py", "backend/rules/registry.py",
                      "backend/rules/definitions/events.toml", "backend/history/vol_features.py",
                      "backend/quant/pipeline.py", "backend/quant/regime.py", "backend/forecast/stress_labels.py")


@pytest.mark.parametrize("rel", NEW_IDENTITY_FILES)
def test_run_identity_covers_the_file(rel, tmp_path, monkeypatch):
    """§6 run identity: changing any of these files changes code_sha256 and
    therefore the run_key."""
    assert rel in R.CODE_FILES
    for f in R.CODE_FILES:
        src = CCN.REPO_ROOT / f
        assert src.exists(), f
        dst = tmp_path / f
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dst)
    monkeypatch.setattr(R, "REPO_ROOT", tmp_path)
    before = R.code_identity()["code_sha256"]
    with open(tmp_path / rel, "a") as fh:
        fh.write("\n# changed\n")
    assert R.code_identity()["code_sha256"] != before
