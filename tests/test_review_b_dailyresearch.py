"""
Review-B mediums + the DAILYRESEARCH research family (temp DBs and synthetic fixtures only).

  1. run_experiment write transactions: short (per session / time-bounded),
     a concurrent writer is never blocked > 1 s, busy_timeout honoured and
     restored; the failure handler marks only the row it created
  2. run_paper_marks waits at most once per tick (shared deadline)
  3. DAILYRESEARCH: primaries unaffected (hash + behaviour), the family
     differs only in R1–R3, registered as NEW versions via the store,
     haircut against us on entry AND exit, non-traded leg → REJECTED_LIQUIDITY
     (missing row / close → REJECTED_DATA_QUALITY), R3 event coverage only for
     this family
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import sqlite3
import threading
import time

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from backend.db.models import Base
from backend.rules import experiment as X
from backend.rules import registry
from backend.rules.evaluate import evaluate_session
from backend.rules.exits import LegMark, Mark, liquidation_debit
from backend.rules.models import ExperimentRunRow, RULE_TABLES, RuleVersionRow, ensure_rule_triggers
from backend.rules.schema import TOGGLEABLE_GATES, EntryProfile
from backend.rules.status import Status
from backend.rules.store import register_all, register_research
from tests.test_rules_v1 import PINNED_HASHES, PINNED_TEMPLATE_HASH
from tests.test_s5_experiment import (EQUITY, FROM, IST, SESSIONS, TO, ForceApprove, TestPaperJob, _bhav,
                                      _engine, _q)

PROFILES = ("RELAXED", "BALANCED", "STRICT")
R_IDS = tuple(f"IRON_CONDOR_V1_{p}_DAILYRESEARCH" for p in PROFILES)
R2_OFF = {"adx15", "stress_probability", "touch_probability", "expected_value"}
DAY = dt.date(2026, 11, 2)            # a fixture session with data; selects 2026-11-17 (DTE 15)
EXP = dt.date(2026, 11, 17)


def _rule(rid):
    # version 1: this file pins the version-1 DAILYRESEARCH family (version 2,
    # 2026-11-12, is covered by tests/test_rules_v2.py)
    rv = registry.get_rule(rid, 1)
    assert rv is not None, rid
    return rv


@pytest.fixture
def daily_eng(tmp_path):
    eng = _engine(tmp_path)
    _bhav(eng)
    X.ensure_experiment_tables(eng)
    return eng


def _provider(eng, rv):
    db = Session(eng)
    return X.DailyProvider(eng, db, rv.template, max_event_window=3), db


def _plan(prov, day):
    return next(p for p in prov.sessions(FROM, TO) if p.session_date == day)


def _research_inputs(prov, prep, rv, **kw):
    return dataclasses.replace(prep.base, equity_inr=EQUITY, open_risk_inr=0.0,
                               events=prov.research_events(prep.decision_ts, rv.research.event_year_complete_types),
                               **kw)


# ── 1. run_experiment transactions ─────────────────────────────────────────────

class SlowEvaluator:
    """TEST DOUBLE: the real evaluator plus a fixed delay per call (simulates
    a slow session so a long write transaction would be visible)."""

    def __init__(self, delay_s):
        self.delay_s = delay_s
        self.__qualname__ = f"tests.SlowEvaluator({delay_s})"

    def __call__(self, rv, inp):
        time.sleep(self.delay_s)
        return evaluate_session(rv, inp)


def _wal_engine(tmp_path, name, timeout_s=5.0):
    eng = create_engine(f"sqlite:///{tmp_path / name}", connect_args={"timeout": timeout_s,
                                                                      "check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _p(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    import backend.rules.models  # noqa: F401
    Base.metadata.create_all(eng)
    return eng


class Writer(threading.Thread):
    """The live app stand-in: repeatedly takes the write lock (BEGIN IMMEDIATE)
    and records how long each acquisition waited."""

    def __init__(self, path, *, hold_s=0.0, once=False):
        super().__init__(daemon=True)
        self.path, self.hold_s, self.once = path, hold_s, once
        self.waits, self.errors = [], []
        self.stop = threading.Event()
        self.started_hold = threading.Event()

    def run(self):
        c = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        c.execute("CREATE TABLE IF NOT EXISTS app_writes (id INTEGER PRIMARY KEY, t REAL)")
        try:
            while not self.stop.is_set():
                t = time.monotonic()
                try:
                    c.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as e:          # pragma: no cover - reported by the test
                    self.errors.append(str(e))
                    continue
                self.waits.append(time.monotonic() - t)
                c.execute("INSERT INTO app_writes (t) VALUES (?)", (t,))
                if self.hold_s:
                    self.started_hold.set()
                    time.sleep(self.hold_s)
                c.execute("COMMIT")
                if self.once:
                    return
                time.sleep(0.005)
        finally:
            c.close()


class TestRunnerTransactions:

    @pytest.mark.parametrize("delay_s, n_rules", [(0.02, 3), (0.3, 4)])
    def test_concurrent_writer_never_blocked_over_one_second(self, tmp_path, delay_s, n_rules):
        """0.3 s × 4 rules = 1.2 s of evaluation per session: a per-session
        transaction would hold the lock ~1 s; the runner evaluates with no
        write pending and commits each variant's writes at once."""
        eng = _wal_engine(tmp_path, "conc.db")
        days = SESSIONS[:6]
        _bhav(eng, [d for d in days if d != dt.date(2026, 10, 29)])
        # one template per run: pinned to version 4 (NOFORECAST has no version 5, A17)
        rules = ["IRON_CONDOR_V1_BALANCED@4", "IRON_CONDOR_V1_STRICT@4", "IRON_CONDOR_V1_BALANCED_DAILYRESEARCH@4",
                 "IRON_CONDOR_V1_RELAXED_NOFORECAST@4"][:n_rules]
        w = Writer(str(tmp_path / "conc.db"))
        w.start()
        try:
            eid = X.run_experiment(eng, tier="daily", date_from=days[0], date_to=days[-1], rules=rules,
                                   equity=EQUITY, equity_source="test", evaluator=SlowEvaluator(delay_s))
        finally:
            w.stop.set()
            w.join(10)
        assert not w.errors
        assert len(w.waits) >= 5
        assert max(w.waits) < 1.0, f"writer blocked {max(w.waits):.2f} s"
        summ = json.loads(_q(eng, "SELECT summary_json FROM experiment_run WHERE experiment_id = :e", e=eid)[0][0])
        assert summ["write_commits"] >= len(days) * n_rules     # one commit per variant per session
        assert summ["max_write_transaction_s"] < 0.5           # no evaluation inside a write transaction
        assert _q(eng, "SELECT status FROM experiment_run WHERE experiment_id = :e", e=eid)[0][0] == "completed"

    def test_busy_timeout_waits_for_the_app_lock_and_is_restored(self, tmp_path):
        """The engine's own timeout is 0.1 s: without the runner's PRAGMA
        busy_timeout the first write would fail while the app holds the lock."""
        eng = _wal_engine(tmp_path, "busy.db", timeout_s=0.1)
        days = SESSIONS[:3]
        _bhav(eng, days)
        X.ensure_experiment_tables(eng)
        w = Writer(str(tmp_path / "busy.db"), hold_s=1.0, once=True)
        w.start()
        assert w.started_hold.wait(5)
        eid = X.run_experiment(eng, tier="daily", date_from=days[0], date_to=days[-1],
                               rules=["IRON_CONDOR_V1_BALANCED"], equity=EQUITY, equity_source="test",
                               busy_timeout_ms=5000)
        w.join(5)
        assert _q(eng, "SELECT status FROM experiment_run WHERE experiment_id = :e", e=eid)[0][0] == "completed"
        with eng.connect() as c:                               # pooled connections keep the engine's value
            assert c.exec_driver_sql("PRAGMA busy_timeout").scalar() == 100

    def test_failure_handler_never_marks_a_row_it_did_not_create(self, daily_eng):
        eid = "dup-id"
        with Session(daily_eng) as s:
            s.add(ExperimentRunRow(experiment_id=eid, created_at="2026-11-12T00:00:00+05:30", mode="backtest",
                                   tier="daily", data_tier="TIER_B_DAILY", result_label="DERIVED-EOD",
                                   date_from=FROM.isoformat(), date_to=TO.isoformat(), rule_versions_json="[]",
                                   data_sources_json="{}", cost_schedule_version="x", forecaster_versions_json="{}",
                                   starting_equity_inr=EQUITY, equity_source="other run", config_json="{}",
                                   status="running", summary_json="{}"))
            s.commit()
        with pytest.raises(X.ExperimentError, match="already exists"):
            X.run_experiment(daily_eng, tier="daily", date_from=FROM, date_to=TO, rules=["IRON_CONDOR_V1_BALANCED"],
                             equity=EQUITY, equity_source="test", experiment_id=eid)
        assert _q(daily_eng, "SELECT status, summary_json FROM experiment_run WHERE experiment_id = :e",
                  e=eid) == [("running", "{}")]

    def test_failure_handler_marks_its_own_row_failed(self, daily_eng):
        def boom(rv, inp):
            if inp.session_date >= SESSIONS[3]:
                raise RuntimeError("evaluator exploded")
            return evaluate_session(rv, inp)

        other = X.run_experiment(daily_eng, tier="daily", date_from=FROM, date_to=SESSIONS[1],
                                 rules=["IRON_CONDOR_V1_BALANCED"], equity=EQUITY, equity_source="test")
        with pytest.raises(RuntimeError, match="exploded"):
            X.run_experiment(daily_eng, tier="daily", date_from=FROM, date_to=TO, rules=["IRON_CONDOR_V1_BALANCED"],
                             equity=EQUITY, equity_source="test", evaluator=boom, experiment_id="mine")
        st = dict(_q(daily_eng, "SELECT experiment_id, status FROM experiment_run"))
        assert st == {other: "completed", "mine": "failed"}
        # sessions before the failure were committed per session (not lost with the failure)
        assert _q(daily_eng, "SELECT COUNT(*) FROM experiment_session WHERE experiment_id = 'mine'")[0][0] == 3


# ── 2. paper marks: one wait per tick ─────────────────────────────────────────

class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s
        self.slept += s


class TestPaperMarksSharedDeadline:

    def test_waits_at_most_once_per_tick(self, tmp_path, monkeypatch):
        from backend.rules import paper as P
        monkeypatch.setattr(P, "paper_equity", lambda: (EQUITY, "test fixture"))
        eng = _engine(tmp_path, "pm.db")
        TestPaperJob()._live_day(eng, DAY)
        ids = ["IRON_CONDOR_V1_BALANCED", "IRON_CONDOR_V1_STRICT", "IRON_CONDOR_V1_RELAXED"]
        P.run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 10, 3)), wait_s=0,
                               rules=[registry.get_rule(r, 1) for r in ids], evaluator=ForceApprove(set(ids)))
        assert _q(eng, "SELECT COUNT(*) FROM shadow_position WHERE mode = 'paper' AND status = 'open'")[0][0] == 3
        clk = FakeClock()
        out = P.run_paper_marks(eng, now=IST.localize(dt.datetime(2026, 11, 2, 11, 1)),
                                grid_ts=IST.localize(dt.datetime(2026, 11, 2, 11, 0)), wait_s=600, poll_s=15,
                                sleep=clk.sleep, clock=clk)
        assert len(out["positions"]) == 3
        assert clk.slept <= 600 + 1e-9                         # not 3 × 600
        assert clk.slept >= 600 - 15                           # the one wait was used


# ── 3. DAILYRESEARCH family ───────────────────────────────────────────────────

class TestPrimariesUnaffected:

    def test_hashes_and_registry_sets(self):
        got = {r.rule_id: r.content_hash for r in registry.RULE_VERSIONS if r.version == 1}
        assert {k: got[k] for k in PINNED_HASHES} == PINNED_HASHES
        assert len(got) == 12 and not set(R_IDS) & {r.rule_id for r in registry.RULE_VERSIONS}
        versions = sorted({r.version for r in registry.RULE_VERSIONS})
        assert versions[:3] == [1, 2, 3]
        # 12 variants per version 1-4; versions 5 (A17) and 6 (A18): 3 primaries + 3 NOADX15
        assert len(registry.RULE_VERSIONS) == sum(12 if v <= 4 else 6 for v in versions)
        for v in versions:                       # the family exists for versions 1-5; not for 6 (A18: the
            # daily tier has no quote stamps, so DAILYRESEARCH@6 would be @5 under a new hash)
            assert [r.rule_id for r in registry.research_rules(v)] == (list(R_IDS) if v <= 5 else [])
        for rid in PINNED_HASHES:
            rv = _rule(rid)
            assert rv.research is None and "research" not in rv.payload()
        assert all(r.research is None for r in X.default_rules())
        from backend.rules.paper import paper_rules
        assert all(r.research is None for r in paper_rules())

    def test_primary_evaluation_identical_with_and_without_the_family_in_the_run(self, tmp_path):
        a, b = _engine(tmp_path, "a.db"), _engine(tmp_path, "b.db")
        _bhav(a), _bhav(b)
        # pinned to version 5, the latest version with a DAILYRESEARCH family (version 6, A18, has none)
        prim = ["IRON_CONDOR_V1_RELAXED@5", "IRON_CONDOR_V1_BALANCED@5", "IRON_CONDOR_V1_STRICT@5"]
        ea = X.run_experiment(a, tier="daily", date_from=FROM, date_to=TO, rules=prim, equity=EQUITY,
                              equity_source="t")
        eb = X.run_experiment(b, tier="daily", date_from=FROM, date_to=TO, rules=prim + [f"{r}@5" for r in R_IDS],
                              equity=EQUITY, equity_source="t")
        sql = ("SELECT rule_id, session_date, status, first_failed_gate, reasons_json, metrics_json, content_hash "
               "FROM rule_evaluation WHERE experiment_id = :e AND rule_id IN ('IRON_CONDOR_V1_RELAXED', "
               "'IRON_CONDOR_V1_BALANCED', 'IRON_CONDOR_V1_STRICT') ORDER BY 1, 2")
        ra, rb = _q(a, sql, e=ea), _q(b, sql, e=eb)
        assert ra == rb and len(ra) == 3 * len(SESSIONS)
        assert {r[2] for r in ra} <= {"REJECTED_DATA_QUALITY", "REJECTED_DTE"}       # still strict
        # the primaries' event input is the strict one; the family's carries R3
        srcs = {r[0]: json.loads(r[1])["event_risk"]["metrics"][0]["source"] for r in _q(
            b, "SELECT rule_id, metrics_json FROM rule_evaluation WHERE experiment_id = :e AND session_date = :d",
            e=eb, d=DAY.isoformat())}
        assert srcs["IRON_CONDOR_V1_BALANCED"] == "rules.events:event_calendar_v1"
        assert "DAILYRESEARCH R3" in srcs["IRON_CONDOR_V1_BALANCED_DAILYRESEARCH"]

    def test_primary_still_rejects_daily_at_data_quality(self, daily_eng):
        pr, rv = _rule("IRON_CONDOR_V1_BALANCED"), _rule("IRON_CONDOR_V1_BALANCED_DAILYRESEARCH")
        prov, db = _provider(daily_eng, pr)
        prep = prov.prepare(_plan(prov, DAY))
        base = dataclasses.replace(prep.base, equity_inr=EQUITY, open_risk_inr=0.0)
        rp = evaluate_session(pr, base)
        assert rp.status == Status.REJECTED_DATA_QUALITY and rp.first_failed_gate == "data_quality"
        assert "quotes have no exchange data timestamp (data_ts_ist)" in rp.gate("data_quality").reasons
        rr = evaluate_session(rv, _research_inputs(prov, prep, rv))
        assert rr.gate("data_quality").state == "passed"
        db.close()


class TestFamilyDiffersOnlyAsDocumented:

    @pytest.mark.parametrize("p", PROFILES)
    def test_only_r1_r2_r3_differ(self, p):
        prim, rv = _rule(f"IRON_CONDOR_V1_{p}"), _rule(f"IRON_CONDOR_V1_{p}_DAILYRESEARCH")
        assert rv.version == 1 and rv.kind == "ablation" and rv.ablation_of == prim.rule_id
        assert rv.template is prim.template and rv.template_hash == prim.template_hash == PINNED_TEMPLATE_HASH
        for f in EntryProfile.THRESHOLD_FIELDS:
            if f != "require_positive_ev":
                assert getattr(rv.profile, f) == getattr(prim.profile, f), f
        assert rv.profile.require_positive_ev is False                    # mirrors the EV gate (R2)
        assert set(rv.disabled_gates) == R2_OFF == set(rv.research.disabled_gates)
        assert set(rv.profile.enabled_gates) == set(TOGGLEABLE_GATES) - R2_OFF
        pa, pb = prim.payload(), rv.payload()
        assert set(pb) - set(pa) == {"research"}
        differ = {k for k in pa if pa[k] != pb[k]}
        assert differ == {"rule_id", "kind", "ablation_of", "description", "profile", "assumptions"}
        assert pb["assumptions"][:len(pa["assumptions"])] == pa["assumptions"]
        extra = pb["assumptions"][len(pa["assumptions"]):]
        assert [a["id"] for a in extra] == ["R1", "R2", "R3"]
        assert {a["status"] for a in extra} == {"PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER"}
        r = rv.research
        assert (r.spread_haircut_frac_of_close, r.spread_haircut_min_pts) == (0.05, 0.05)
        assert r.untraded_leg_status == "REJECTED_LIQUIDITY" and r.missing_price_status == "REJECTED_DATA_QUALITY"
        assert set(r.event_year_complete_types) == {"UNION_BUDGET", "IN_ELECTION_RESULT"}
        assert "not execution-grade" in r.result_note

    def test_registered_as_new_versions_via_the_store(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        S = sessionmaker(bind=eng)
        with S() as s:
            v1 = [r for r in registry.RULE_VERSIONS if r.version == 1]
            assert register_all(s, v1)["inserted"] == 12
            s.commit()
            res = register_research(s, registry.research_rules(1))
            s.commit()
            assert res["inserted"] == 3 and res["superseded_linked"] == 0
            assert register_research(s, registry.research_rules(1))["inserted"] == 0   # idempotent
            rows = {r.rule_id: r for r in s.query(RuleVersionRow)}
            assert {k: rows[k].content_hash for k in PINNED_HASHES} == PINNED_HASHES
            for rid in R_IDS:
                row = rows[rid]
                assert row.version == 1 and row.kind == "ablation" and row.superseded_by is None
                assert row.content_hash == _rule(rid).content_hash
                assert json.loads(row.canonical_json)["research"]["regime_id"] == "DAILY_RESEARCH_V1"
            with pytest.raises(ValueError):
                register_research(s, [_rule("IRON_CONDOR_V1_BALANCED")])

    def test_live_tier_refused(self, daily_eng):
        with pytest.raises(X.ExperimentError, match="daily tier"):
            X.run_experiment(daily_eng, tier="live", date_from=FROM, date_to=TO, rules=[R_IDS[1]],
                             equity=EQUITY, equity_source="t")

    def test_evaluator_refuses_research_on_another_tier(self, daily_eng):
        rv = _rule(R_IDS[1])
        prov, db = _provider(daily_eng, rv)
        prep = prov.prepare(_plan(prov, DAY))
        r = evaluate_session(rv, _research_inputs(prov, prep, rv, data_tier="TIER_B_SNAPSHOT"))
        assert r.status == Status.REJECTED_DATA_QUALITY and r.first_failed_gate == "data_quality"
        assert any("defined for TIER_B_DAILY only" in x for x in r.gate("data_quality").reasons)
        db.close()


class TestHaircut:

    def test_entry_haircut_in_the_evaluator(self, daily_eng):
        rv = _rule(R_IDS[1])
        reg = rv.research
        prov, db = _provider(daily_eng, rv)
        prep = prov.prepare(_plan(prov, DAY))
        r = evaluate_session(rv, _research_inputs(prov, prep, rv))
        for g in ("data_quality", "strikes", "leg_quotes", "liquidity", "net_credit", "risk_budget"):
            assert r.gate(g).state == "passed", (g, r.gate(g).reasons)
        legs = prep.candidate.legs
        raw = legs["short_put"].close + legs["short_call"].close - legs["long_put"].close - legs["long_call"].close
        want = sum((c.close - max(0.05 * c.close, 0.05)) if c.side == "sell" else -(c.close + max(0.05 * c.close, 0.05))
                   for c in legs.values())
        got = next(m.value for m in r.gate("net_credit").metrics if m.name == "gross_credit_pts")
        assert got == pytest.approx(want) and got < raw
        assert got == pytest.approx(raw - sum(reg.haircut_pts(c.close) for c in legs.values()))
        db.close()

    def test_haircut_floor_and_sides(self):
        reg = _rule(R_IDS[0]).research
        assert reg.haircut_pts(100.0) == pytest.approx(5.0)
        assert reg.haircut_pts(0.4) == pytest.approx(0.05)               # floor of one tick
        assert reg.entry_price("sell", 100.0) == pytest.approx(95.0)
        assert reg.entry_price("buy", 100.0) == pytest.approx(105.0)
        assert reg.exit_price(True, 100.0) == pytest.approx(105.0)       # buy the short back higher
        assert reg.exit_price(False, 100.0) == pytest.approx(95.0)       # sell the long lower
        assert reg.exit_price(False, 0.04) == 0.0                        # never negative

    def test_exit_haircut_in_liquidation_debit_only_for_research(self):
        reg = _rule(R_IDS[2]).research
        legs = {"short_put": LegMark("short_put", close=20.0, volume=5, traded=True),
                "long_put": LegMark("long_put", close=8.0, volume=5, traded=True),
                "short_call": LegMark("short_call", close=18.0, volume=5, traded=True),
                "long_call": LegMark("long_call", close=6.0, volume=5, traded=True)}
        m = Mark(ts_ist=IST.localize(dt.datetime(2026, 11, 5, 15, 30)), data_tier="TIER_B_DAILY", legs=legs, daily=True)
        d0, _, _ = liquidation_debit(m)
        d1, prices, missing = liquidation_debit(m, reg)
        assert not missing and d0 == pytest.approx(24.0)
        assert d1 == pytest.approx((20 + 1.0) + (18 + 0.9) - (8 - 0.4) - (6 - 0.3))
        assert prices["short_put"]["side"] == "close + haircut" and prices["long_call"]["side"] == "close - haircut"
        live = dataclasses.replace(m, daily=False, data_tier="TIER_B_SNAPSHOT",
                                   legs={k: LegMark(k, bid=v.close, ask=v.close) for k, v in legs.items()})
        assert liquidation_debit(live, reg)[0] == liquidation_debit(live)[0]   # only daily marks

    def test_end_to_end_entry_and_exit_haircut(self, daily_eng):
        rid = R_IDS[1]
        eid = X.run_experiment(daily_eng, tier="daily", date_from=FROM, date_to=TO, rules=[rid], equity=EQUITY,
                               equity_source="t", evaluator=ForceApprove({rid}))
        pos = _q(daily_eng, "SELECT id, legs_json, entry_credit_gross_pts FROM shadow_position WHERE "
                            "experiment_id = :e ORDER BY id", e=eid)
        assert pos, _q(daily_eng, "SELECT summary_json FROM experiment_run WHERE experiment_id = :e", e=eid)
        reg = _rule(rid).research
        pid, legs_json, credit = pos[0]
        doc = json.loads(legs_json)
        legs = {l["role"]: l for l in doc["legs"]}
        for role, l in legs.items():
            want = reg.entry_price(l["side"], l["close"])
            assert l["entry_price"] == pytest.approx(want)
            assert l["price_side"] == ("close - haircut" if l["side"] == "sell" else "close + haircut")
        raw = legs["short_put"]["close"] + legs["short_call"]["close"] - legs["long_put"]["close"] - \
            legs["long_call"]["close"]
        assert credit == pytest.approx(raw - sum(reg.haircut_pts(l["close"]) for l in legs.values()))
        assert doc["provenance"]["research_family"] == "DAILYRESEARCH"
        assert "not execution-grade" in doc["provenance"]["research_note"]
        marks = _q(daily_eng, "SELECT liquidation_debit_pts, detail_json FROM shadow_mark WHERE position_id = :p "
                              "ORDER BY ts_ist", p=pid)
        assert marks
        debit, detail = marks[0]
        lp = json.loads(detail)["leg_prices"]
        assert lp["short_put"]["price"] == pytest.approx(reg.exit_price(True, lp["short_put"]["close"]))
        assert lp["long_put"]["price"] == pytest.approx(reg.exit_price(False, lp["long_put"]["close"]))
        assert debit == pytest.approx(lp["short_put"]["price"] + lp["short_call"]["price"]
                                      - lp["long_put"]["price"] - lp["long_call"]["price"])
        cfg = json.loads(_q(daily_eng, "SELECT config_json FROM experiment_run WHERE experiment_id = :e", e=eid)[0][0])
        assert "not execution-grade" in cfg["research_family"][rid]["result_note"]


class TestNonTradedLeg:
    """Documented outcome (R1): a leg that did not TRADE → REJECTED_LIQUIDITY;
    a leg with no bhavcopy row / no positive close → REJECTED_DATA_QUALITY."""

    def _set(self, eng, day, strike, ot, **cols):
        sets = ", ".join(f"{k} = :{k}" for k in cols)
        with eng.begin() as c:
            n = c.execute(text(f"UPDATE fo_bhavcopy_row SET {sets} WHERE trade_date = :d AND expiry = :e AND "
                               f"strike = :k AND opt_type = :o"),
                          {**cols, "d": day.isoformat(), "e": EXP.isoformat(), "k": float(strike), "o": ot}).rowcount
        assert n == 1

    def _eval(self, eng, rid):
        rv = _rule(rid)
        prov, db = _provider(eng, rv)
        prep = prov.prepare(_plan(prov, DAY))
        inp = _research_inputs(prov, prep, rv) if rv.research else \
            dataclasses.replace(prep.base, equity_inr=EQUITY, open_risk_inr=0.0)
        r = evaluate_session(rv, inp)
        db.close()
        return r, prep

    def test_untraded_long_leg_on_decision_session(self, daily_eng):
        _, prep = self._eval(daily_eng, R_IDS[1])
        lp = prep.candidate.legs["long_put"].strike
        self._set(daily_eng, DAY, lp, "PE", traded=0, volume=0)
        r, _ = self._eval(daily_eng, R_IDS[1])
        assert r.status == Status.REJECTED_LIQUIDITY and r.first_failed_gate == "strikes"
        assert any(m.name == "long_put_traded_on_decision_session" for m in r.gate("strikes").metrics)
        rp, prep_p = self._eval(daily_eng, "IRON_CONDOR_V1_BALANCED")      # primary unchanged
        assert rp.status == Status.REJECTED_DATA_QUALITY and rp.first_failed_gate == "data_quality"
        assert prep_p.candidate.status == Status.REJECTED_NO_VALID_STRIKES     # selector status unchanged

    def test_short_leg_without_volume_on_decision_session(self, daily_eng):
        _, prep = self._eval(daily_eng, R_IDS[1])
        sp = prep.candidate.legs["short_put"].strike
        self._set(daily_eng, DAY, sp, "PE", volume=None)        # traded flag set, volume unknown
        r, prep2 = self._eval(daily_eng, R_IDS[1])
        assert prep2.candidate.legs["short_put"].strike == sp
        assert r.status == Status.REJECTED_LIQUIDITY and r.first_failed_gate == "liquidity"
        assert r.gate("leg_quotes").state == "passed"

    def _exec(self, eng, mutate):
        rv = _rule(R_IDS[1])
        prov, db = _provider(eng, rv)
        prep = prov.prepare(_plan(prov, DAY))
        nxt = prov.next_session(DAY, prov.sessions(FROM, TO))
        mutate(prep.candidate, nxt.session_date)
        ex = prov.execute(prep.candidate, DAY, nxt, research=rv.research)
        db.close()
        return ex, prep, nxt

    def test_execution_session_untraded_leg_is_liquidity(self, daily_eng):
        ex, _, nxt = self._exec(daily_eng, lambda c, d: self._set(
            daily_eng, d, c.legs["short_call"].strike, "CE", traded=0, volume=0))
        assert ex.candidate is None and ex.refusal_status == "REJECTED_LIQUIDITY"
        assert str(nxt.session_date) in ex.refusal

    def test_execution_session_zero_volume_is_liquidity(self, daily_eng):
        ex, _, _ = self._exec(daily_eng, lambda c, d: self._set(
            daily_eng, d, c.legs["long_call"].strike, "CE", volume=None))
        assert ex.candidate is None and ex.refusal_status == "REJECTED_LIQUIDITY" and "(R1)" in ex.refusal

    def test_execution_session_missing_row_is_data_quality(self, daily_eng):
        def drop(c, d):
            with daily_eng.begin() as cx:
                cx.execute(text("DELETE FROM fo_bhavcopy_row WHERE trade_date = :d AND expiry = :e AND strike = :k "
                                "AND opt_type = 'PE'"), {"d": d.isoformat(), "e": EXP.isoformat(),
                                                         "k": float(c.legs["long_put"].strike)})
        ex, _, _ = self._exec(daily_eng, drop)
        assert ex.candidate is None and ex.refusal_status == "REJECTED_DATA_QUALITY"

    def test_execution_ok_applies_haircut(self, daily_eng):
        ex, prep, nxt = self._exec(daily_eng, lambda c, d: None)
        reg = _rule(R_IDS[1]).research
        assert ex.refusal is None
        for role, l in ex.candidate.legs.items():
            assert l.price == pytest.approx(reg.entry_price(l.side, l.close))
        # the primary path (no research) still fills at the raw closes
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        prov, db = _provider(daily_eng, rv)
        ex0 = prov.execute(prep.candidate, DAY, nxt)
        db.close()
        assert all(l.price == l.close for l in ex0.candidate.legs.values())
        assert ex.candidate.net_credit_pts < ex0.candidate.net_credit_pts

    def test_runner_records_liquidity_refusal(self, daily_eng):
        rid = R_IDS[1]
        rv = _rule(rid)
        prov, db = _provider(daily_eng, rv)
        first = next(p for p in prov.sessions(FROM, TO) if p.data_present)
        prep = prov.prepare(first)
        nxt = prov.next_session(first.session_date, prov.sessions(FROM, TO))
        db.close()
        k = prep.candidate.legs["short_put"].strike
        with daily_eng.begin() as c:
            c.execute(text("UPDATE fo_bhavcopy_row SET traded = 0, volume = 0 WHERE trade_date = :d AND expiry = :e "
                           "AND strike = :k AND opt_type = 'PE'"),
                      {"d": nxt.session_date.isoformat(), "e": prep.candidate.expiry.isoformat(), "k": float(k)})
        eid = X.run_experiment(daily_eng, tier="daily", date_from=FROM, date_to=TO, rules=[rid], equity=EQUITY,
                               equity_source="t", evaluator=ForceApprove({rid}))
        summ = json.loads(_q(daily_eng, "SELECT summary_json FROM experiment_run WHERE experiment_id = :e",
                             e=eid)[0][0])
        first_ref = summ["entry_refusals"][0]
        assert first_ref["decision_date"] == first.session_date.isoformat()
        assert first_ref["status"] == "REJECTED_LIQUIDITY"


class TestEventCoverageR3:

    def _cal(self):
        from backend.rules.events import Event, EventCalendar, ScheduleDoc, load_taxonomy
        tax = load_taxonomy()
        utc = dt.timezone.utc
        known = dt.datetime(2026, 1, 20, 12, 0, tzinfo=utc)
        doc = ScheduleDoc("B26", "UNION_BUDGET", "https://example.invalid/b", known, "test", dt.date(2026, 1, 20),
                          dt.date(2026, 2, 1), "budget")
        ev = Event("UNION_BUDGET", dt.date(2026, 2, 1), None, known, "B26", "https://example.invalid/b", "budget")
        return EventCalendar([doc], [ev], tax), known

    def test_year_complete_point_in_time_and_only_named_types(self):
        cal, known = self._cal()
        day = dt.date(2026, 6, 15)
        after, before = known + dt.timedelta(days=1), known - dt.timedelta(days=1)
        assert not cal.covered("UNION_BUDGET", day, after)                                   # primaries
        assert cal.covered("UNION_BUDGET", day, after, ("UNION_BUDGET", "IN_ELECTION_RESULT"))  # family
        assert not cal.covered("UNION_BUDGET", day, before, ("UNION_BUDGET",))               # not yet known
        assert not cal.covered("IN_ELECTION_RESULT", day, after, ("UNION_BUDGET", "IN_ELECTION_RESULT"))
        assert not cal.covered("IN_CPI", day, after, ("UNION_BUDGET", "IN_ELECTION_RESULT"))   # unchanged type
        assert not cal.covered("UNION_BUDGET", dt.date(2025, 6, 15), after, ("UNION_BUDGET",))  # other year

    def test_seed_years_complete_as_documented(self):
        from backend.rules.events import EventCalendar
        cal = EventCalendar.from_definitions()
        budget = {y for y in range(2020, 2028) if cal.year_complete_since("UNION_BUDGET", y)}
        election = {y for y in range(2020, 2028) if cal.year_complete_since("IN_ELECTION_RESULT", y)}
        assert budget == set(range(2021, 2027))
        assert election == {2024}

    def test_window_only_relaxed_for_the_family(self):
        from backend.rules.events import EventCalendar
        cal = EventCalendar.from_definitions()
        sessions = [d for d in (dt.date(2024, 8, 1) + dt.timedelta(i) for i in range(30)) if d.weekday() < 5]
        dts = IST.localize(dt.datetime(2024, 8, 20, 10, 0))
        strict = cal.window(dts, sessions, 2)
        relaxed = cal.window(dts, sessions, 2, ("UNION_BUDGET", "IN_ELECTION_RESULT"))
        assert relaxed.covered_through_offset >= strict.covered_through_offset
        for t in ("UNION_BUDGET", "IN_ELECTION_RESULT"):
            assert t not in relaxed.uncovered
