"""
S5 — experiment runner, reports, paper job (temp DBs and synthetic fixtures only).

  1. runner: one evaluation per variant per session (missing-data sessions
     included), no look-ahead (spy on every bhavcopy query + perturbation of
     every row after the decision date), next-session execution, independent
     ledgers, never-overwrite, equity never silent
  2. reports on a tiny synthetic experiment with hand-computed values
  3. statistics helpers (bootstrap, VaR/ES, PBO, DSR)
  4. paper job: scheduler registration, idempotency, marks
  5. API: read-only GETs and the POST run lock
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import statistics

import pytest
import pytz
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend.db.models import Base
from backend.quant import pricing
from backend.rules import experiment as X
from backend.rules import registry
from backend.rules import reports as R
from backend.rules.evaluate import evaluate_session
from backend.rules.status import Status

IST = pytz.timezone("Asia/Kolkata")
SPOT = 25_000.0
SIGMA = 0.14
EQUITY = 5_000_000.0
MISSING = dt.date(2026, 10, 29)
EXPIRIES = (dt.date(2026, 11, 3), dt.date(2026, 11, 9), dt.date(2026, 11, 17), dt.date(2026, 11, 24),
            dt.date(2026, 12, 1), dt.date(2026, 12, 8))
FROM, TO = dt.date(2026, 10, 26), dt.date(2026, 11, 20)


def _days():
    out, d = [], FROM
    while d <= TO:
        if d.weekday() < 5 and d != dt.date(2026, 11, 10):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


SESSIONS = _days()
BHAV_DAYS = [d for d in SESSIONS if d != MISSING]


def _engine(tmp_path, name="s5.db"):
    eng = create_engine(f"sqlite:///{tmp_path / name}")

    @event.listens_for(eng, "connect")
    def _fk(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    import backend.rules.models  # noqa: F401
    Base.metadata.create_all(eng)
    return eng


def _bhav(eng, days=BHAV_DAYS, *, bump_after=None, bump=1.0):
    """NIFTY option rows priced by Black-76 at a constant spot / sigma (fixture
    only).  Rows dated after `bump_after` are scaled (spot and prices) by `bump`."""
    r, q = pricing.default_rate(), pricing.default_dividend_yield()
    with eng.begin() as c:
        for day in days:
            f = bump if (bump_after is not None and day > bump_after) else 1.0
            spot = SPOT * f
            for e in (e for e in EXPIRIES if e >= day):
                Tm = pricing.time_to_expiry(dt.datetime.combine(day, dt.time(15, 30)), e)
                if Tm <= 0:
                    continue
                F = pricing.carry_forward(spot, Tm, r, q)
                for k in range(23_500, 26_501, 50):
                    for ot in ("CE", "PE"):
                        px = round(pricing.value(F, float(k), Tm, r, SIGMA, ot), 2)
                        tr = px >= 0.5
                        c.execute(text(
                            "INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                            "close, settle, volume, underlying_price, lot_size, traded, source_format, source_file, "
                            "ingested_at) VALUES (:d, 'NIFTY', 'OPTIDX', :e, :k, :ot, :c, :c, :v, :u, 65, :tr, "
                            "'udiff', 'fixture', 'x')"),
                            {"d": day.isoformat(), "e": e.isoformat(), "k": float(k), "ot": ot, "c": px,
                             "v": 100 if tr else 0, "u": spot, "tr": tr})


class ForceApprove:
    """TEST DOUBLE: runs the real evaluator, then forces APPROVED for the named
    rule ids whenever that variant has no open/pending position — so the
    runner's execution / ledger / exit path can be exercised although V1 can
    never approve on daily data (gate 3)."""

    def __init__(self, rule_ids):
        self.rule_ids = set(rule_ids)
        self.calls = []
        self.__qualname__ = "tests.ForceApprove(evaluate_session)"

    def __call__(self, rv, inp):
        res = evaluate_session(rv, inp)
        self.calls.append((rv.rule_id, inp.session_date, inp))
        if rv.rule_id in self.rule_ids and inp.open_positions_this_variant == 0 and inp.listed_expiries:
            return dataclasses.replace(res, status=Status.APPROVED, first_failed_gate=None, lots=None)
        return res


# The latest registered rule version (what an unversioned rule name and the
# experiment default resolve to) — derived, so adding a version moves it.
LATEST = max(r.version for r in registry.RULE_VERSIONS)


def set_experiment_cfg(monkeypatch, **experiment):
    """Monkeypatch the rules toml's [experiment] block (paper_rule_version /
    starting_equity_inr) for one test; a value of None removes the key.  The
    forecaster / feature blocks stay the real ones."""
    real = registry.load_model_config

    def _cfg(*a, **k):
        cfg = real(*a, **k)
        exp = dict(cfg.get("experiment", {}))
        for key, v in experiment.items():
            if v is None:
                exp.pop(key, None)
            else:
                exp[key] = v
        return {**cfg, "experiment": exp}
    monkeypatch.setattr(registry, "load_model_config", _cfg)


def paper_decision_time() -> dt.time:
    from backend.rules.paper import decision_hm
    return dt.time(*decision_hm())


# unversioned → the latest version; the research ablation of the latest
# version (v5, A17: NOADX15 — v5 has no NOFORECAST_NOADX15, its stress / touch /
# EV gates are not part of the rule)
RESEARCH_ABLATION = ("IRON_CONDOR_V1_BALANCED_NOADX15" if LATEST >= 5
                     else "IRON_CONDOR_V1_BALANCED_NOFORECAST_NOADX15")
RULES = ["IRON_CONDOR_V1_BALANCED", "IRON_CONDOR_V1_STRICT", RESEARCH_ABLATION]


def _run(eng, **kw):
    kw.setdefault("rules", RULES)
    kw.setdefault("equity", EQUITY)
    kw.setdefault("equity_source", "test fixture")
    return X.run_experiment(eng, tier="daily", date_from=FROM, date_to=TO, **kw)


def _q(eng, sql, **p):
    with eng.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), p)]


@pytest.fixture
def daily_eng(tmp_path):
    eng = _engine(tmp_path)
    _bhav(eng)
    return eng


# ── 1. runner ─────────────────────────────────────────────────────────────────

class TestRunnerCoverage:

    def test_one_evaluation_per_variant_per_session(self, daily_eng):
        eid = _run(daily_eng)
        n_sess = _q(daily_eng, "SELECT COUNT(*) FROM experiment_session WHERE experiment_id = :e", e=eid)[0][0]
        assert n_sess == len(SESSIONS)                       # the missing day is a session too
        rows = _q(daily_eng, "SELECT rule_id, session_date, COUNT(*) FROM rule_evaluation WHERE experiment_id = :e "
                             "GROUP BY 1, 2", e=eid)
        assert len(rows) == len(SESSIONS) * len(RULES)
        assert {r[2] for r in rows} == {1}
        assert {r[1] for r in rows} == {d.isoformat() for d in SESSIONS}

    def test_missing_data_session_is_reported_and_rejected_as_data_quality(self, daily_eng):
        eid = _run(daily_eng)
        s = _q(daily_eng, "SELECT data_present, missing_reason FROM experiment_session WHERE experiment_id = :e "
                          "AND session_date = :d", e=eid, d=MISSING.isoformat())[0]
        assert s[0] == 0 and "no fo_bhavcopy_row rows" in s[1]
        ev = _q(daily_eng, "SELECT status, first_failed_gate, reasons_json FROM rule_evaluation WHERE "
                           "experiment_id = :e AND session_date = :d", e=eid, d=MISSING.isoformat())
        assert len(ev) == len(RULES)
        assert all(r[0] == "REJECTED_DATA_QUALITY" and r[1] == "dte" and "no fo_bhavcopy_row" in r[2] for r in ev)
        summ = R.experiment(daily_eng, eid)["summary"]
        assert [m["date"] for m in summ["sessions_missing_data"]] == [MISSING.isoformat()]

    def test_v1_daily_rejects_at_data_quality_and_is_labelled(self, daily_eng):
        """With the real evaluator no daily session can be APPROVED (gate 3)."""
        eid = _run(daily_eng)
        st = _q(daily_eng, "SELECT DISTINCT status, first_failed_gate FROM rule_evaluation WHERE experiment_id = :e",
                e=eid)
        assert {s for s, _ in st} <= {"REJECTED_DATA_QUALITY", "REJECTED_DTE"}
        assert _q(daily_eng, "SELECT COUNT(*) FROM shadow_position WHERE experiment_id = :e", e=eid)[0][0] == 0
        exp = R.experiment(daily_eng, eid)
        assert exp["data_tier"] == "TIER_B_DAILY" and exp["result_label"] == "DERIVED-EOD"
        assert exp["status"] == "completed" and exp["mode"] == "backtest"
        assert [v["rule_id"] for v in exp["rule_versions"]] == RULES
        assert all(len(v["content_hash"]) == 64 for v in exp["rule_versions"])
        assert exp["data_sources"]["fo_bhavcopy_row"]["rows_in_range"] > 0
        assert "NSE_FO" in exp["cost_schedule_version"] or exp["cost_schedule_version"]
        assert exp["forecaster_versions"]["iv_premium_primary"].startswith("RV_HAR_V1@v1#")

    def test_default_rules_are_all_primaries_and_ablations(self):
        # 2026-11-12: the default is the LATEST version only (one template per
        # run); earlier versions stay runnable by name ('RULE_ID@1')
        versions = sorted({r.version for r in registry.RULE_VERSIONS})
        assert versions == list(range(1, LATEST + 1))
        # 12 variants in versions 1-4; version 5 (A17) has 3 primaries + 3 NOADX15
        per = {v: len([r for r in registry.RULE_VERSIONS if r.version == v]) for v in versions}
        assert per == {v: (12 if v <= 4 else 6) for v in versions}
        assert len(X.default_rules()) == per[LATEST]
        assert {r.version for r in X.default_rules()} == {LATEST}
        assert len({r.template_hash for r in X.default_rules()}) == 1
        assert {r.kind for r in X.default_rules()} == {"primary", "ablation"}
        assert X.resolve_rules(["IRON_CONDOR_V1_BALANCED@1"])[0].version == 1
        assert X.resolve_rules(["IRON_CONDOR_V1_BALANCED"])[0].version == LATEST
        assert [r.version for r in X.resolve_rules(None)] == [r.version for r in X.default_rules()]

    def test_mixed_versions_are_refused_with_a_clear_error(self, daily_eng):
        with pytest.raises(X.ExperimentError, match="run each version separately"):
            _run(daily_eng, rules=["IRON_CONDOR_V1_BALANCED@1", "IRON_CONDOR_V1_BALANCED@2"])


class TestNoLookAhead:

    def test_decision_reads_no_bhavcopy_row_after_the_decision_date(self, daily_eng, monkeypatch):
        import backend.rules.marks as M
        import backend.rules.select as S
        state = {"d": None, "violations": []}
        real_s, real_m = S._q, M._q

        def spy(real):
            def f(bind, sql, params=None):
                p = params or {}
                if state["d"] is not None and "fo_bhavcopy_row" in sql and "d" in p:
                    if p["d"] > state["d"].isoformat():
                        state["violations"].append((state["d"], p["d"], sql[:60]))
                return real(bind, sql, params) if real is real_s else real(bind, sql, p)
            return f

        monkeypatch.setattr(S, "_q", spy(real_s))
        monkeypatch.setattr(M, "_q", spy(real_m))
        real_prepare = X.DailyProvider.prepare

        def prepare(self, plan):
            state["d"] = plan.session_date
            try:
                return real_prepare(self, plan)
            finally:
                state["d"] = None

        monkeypatch.setattr(X.DailyProvider, "prepare", prepare)
        _run(daily_eng, evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        assert state["violations"] == []

    def test_perturbing_rows_after_d_changes_nothing_up_to_d(self, tmp_path):
        cut = dt.date(2026, 11, 4)
        a, b = _engine(tmp_path, "a.db"), _engine(tmp_path, "b.db")
        _bhav(a)
        _bhav(b, bump_after=cut, bump=1.03)
        fa, fb = ForceApprove({"IRON_CONDOR_V1_BALANCED"}), ForceApprove({"IRON_CONDOR_V1_BALANCED"})
        ea, eb = _run(a, evaluator=fa), _run(b, evaluator=fb)
        sql = ("SELECT rule_id, session_date, status, first_failed_gate, reasons_json, metrics_json, selected_expiry, "
               "short_put_strike, short_call_strike FROM rule_evaluation WHERE experiment_id = :e AND session_date "
               "<= :c ORDER BY rule_id, session_date")
        assert _q(a, sql, e=ea, c=cut.isoformat()) == _q(b, sql, e=eb, c=cut.isoformat())

        def fp(calls):
            out = []
            for rid, d, inp in calls:
                if d <= cut and inp.chain is not None:
                    ec = next(iter(inp.chain.chains.values()), None)
                    out.append((rid, d, inp.spot_at_decision, inp.est_round_trip_costs_inr_per_lot,
                                tuple((r.strike, r.opt_type, r.close, r.delta) for r in ec.rows) if ec else None))
            return out
        assert fp(fa.calls) == fp(fb.calls)
        # sanity: the perturbation is visible after the cut
        later = "SELECT spot FROM (SELECT DISTINCT underlying_price AS spot FROM fo_bhavcopy_row WHERE trade_date > :c)"
        assert _q(a, later, c=cut.isoformat()) != _q(b, later, c=cut.isoformat())


class TestExecutionAndLedgers:

    def test_approval_fills_at_the_next_sessions_close(self, daily_eng):
        eid = _run(daily_eng, evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        pos = _q(daily_eng, "SELECT id, entry_ts_ist, legs_json, entry_evaluation_id, status, exit_reason, "
                            "net_pnl_inr, result_label FROM shadow_position WHERE experiment_id = :e ORDER BY id",
                 e=eid)
        assert pos, "the forced approval must open a position"
        pid, entry_ts, legs_json, ev_id, status, reason, net, label = pos[0]
        ev_day = _q(daily_eng, "SELECT session_date FROM rule_evaluation WHERE id = :i", i=ev_id)[0][0]
        nxt = min(d for d in BHAV_DAYS if d.isoformat() > ev_day)
        assert entry_ts == IST.localize(dt.datetime.combine(nxt, dt.time(15, 30))).isoformat()
        assert label == "DERIVED-EOD"
        doc = json.loads(legs_json)
        for l in doc["legs"]:
            close = _q(daily_eng, "SELECT close FROM fo_bhavcopy_row WHERE trade_date = :d AND expiry = :e AND "
                                  "strike = :k AND opt_type = :o", d=nxt.isoformat(), e=doc["expiry"],
                       k=l["strike"], o=l["opt_type"])[0][0]
            assert l["entry_price"] == pytest.approx(close)
        assert doc["execution_reprice"]["reason"].startswith("daily tier: decided on")
        # the session after the approval is ALREADY_OPEN (the pending entry counts)
        st = _q(daily_eng, "SELECT status FROM rule_evaluation WHERE experiment_id = :e AND rule_id = "
                           "'IRON_CONDOR_V1_BALANCED' AND session_date = :d", e=eid, d=nxt.isoformat())[0][0]
        assert st == "REJECTED_ALREADY_OPEN"
        # exits ran: the first position is closed (time exit at the latest) with net P&L
        assert status == "closed" and reason in ("time", "profit_target", "stop_a", "stop_b") and net is not None
        marks = _q(daily_eng, "SELECT ts_ist FROM shadow_mark WHERE position_id = :p ORDER BY ts_ist", p=pid)
        assert marks and all(m[0] > entry_ts for m in marks)
        assert MISSING.isoformat() not in {m[0][:10] for m in marks}

    def test_ledgers_are_independent(self, daily_eng):
        eid = _run(daily_eng, evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        led = _q(daily_eng, "SELECT rule_id, initial_equity_inr, equity_source, aggregate_scope FROM shadow_ledger "
                            "WHERE experiment_id = :e ORDER BY rule_id", e=eid)
        assert [r[0] for r in led] == sorted(RULES)
        assert {r[1] for r in led} == {EQUITY} and {r[2] for r in led} == {"test fixture"}
        assert {r[3] for r in led} == {"per_variant_ledger"}
        by_rule = dict(_q(daily_eng, "SELECT rule_id, COUNT(*) FROM shadow_position WHERE experiment_id = :e "
                                     "GROUP BY 1", e=eid))
        assert set(by_rule) == {"IRON_CONDOR_V1_BALANCED"}
        other = _q(daily_eng, "SELECT COUNT(*) FROM rule_evaluation WHERE experiment_id = :e AND rule_id != "
                              "'IRON_CONDOR_V1_BALANCED' AND status = 'REJECTED_ALREADY_OPEN'", e=eid)[0][0]
        assert other == 0
        pf = R.performance(daily_eng, eid, bootstrap_B=200)
        # RULES name no version → the latest registered version
        strict = next(v for v in pf["variants"] if v["variant"] == f"IRON_CONDOR_V1_STRICT@v{LATEST}")
        assert strict["ending_equity_inr"] == EQUITY and strict["completed_trades"] == 0

    def test_two_runs_never_overwrite(self, daily_eng):
        e1 = _run(daily_eng)
        n1 = _q(daily_eng, "SELECT COUNT(*) FROM rule_evaluation WHERE experiment_id = :e", e=e1)[0][0]
        e2 = _run(daily_eng)
        assert e1 != e2
        assert _q(daily_eng, "SELECT COUNT(*) FROM rule_evaluation WHERE experiment_id = :e", e=e1)[0][0] == n1
        assert _q(daily_eng, "SELECT COUNT(*) FROM experiment_run", )[0][0] == 2
        with pytest.raises(X.ExperimentError, match="never overwrite"):
            _run(daily_eng, experiment_id=e1)
        with pytest.raises((IntegrityError, OperationalError), match="frozen|never deleted|append-only"):
            with daily_eng.begin() as c:
                c.execute(text("UPDATE experiment_run SET summary_json = '{}' WHERE experiment_id = :e"), {"e": e1})
        with pytest.raises((IntegrityError, OperationalError), match="never deleted"):
            with daily_eng.begin() as c:
                c.execute(text("DELETE FROM experiment_run WHERE experiment_id = :e"), {"e": e1})

    def test_equity_is_never_taken_silently_from_config(self, daily_eng, monkeypatch):
        # a rules toml WITHOUT [experiment].starting_equity_inr: no fallback to
        # config.toml [risk].capital — the run is refused before any row
        set_experiment_cfg(monkeypatch, starting_equity_inr=None)
        with pytest.raises(X.ExperimentError, match="never used silently"):
            X.run_experiment(daily_eng, tier="daily", date_from=FROM, date_to=TO, rules=RULES)
        assert _q(daily_eng, "SELECT COUNT(*) FROM experiment_run")[0][0] == 0
        # with the key set, the value is used AND named as its source (never silent)
        set_experiment_cfg(monkeypatch, starting_equity_inr=123_456)
        assert X.resolve_equity(None) == (123_456.0, "rules toml [experiment].starting_equity_inr")
        assert X.resolve_equity(7.0, "cli") == (7.0, "cli")

    def test_execution_refused_when_a_leg_has_no_traded_close(self, daily_eng):
        """No substitution: if the next session lacks a traded close, no entry."""
        with daily_eng.begin() as c:
            c.execute(text("UPDATE fo_bhavcopy_row SET traded = 0, volume = 0 WHERE trade_date = '2026-10-27'"))
        eid = _run(daily_eng, evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        refs = R.experiment(daily_eng, eid)["summary"]["entry_refusals"]
        first = [r for r in refs if r["decision_date"] == "2026-10-26"]
        assert first and first[0]["status"] == "EXECUTION_UNAVAILABLE" and "no traded close" in first[0]["reason"]
        assert not _q(daily_eng, "SELECT 1 FROM shadow_position WHERE experiment_id = :e AND "
                                 "substr(entry_ts_ist,1,10) = '2026-10-27'", e=eid)


# ── 2. reports on a hand-built experiment ─────────────────────────────────────

def _hand_experiment(eng):
    """4 completed trades of IRON_CONDOR_V1_BALANCED, nets +1000, −500, +2000,
    −1500 (exit order), on 6 sessions, E0 = ₹1,00,000, max loss ₹10,000 each."""
    from backend.rules.models import (ExperimentRunRow, ExperimentSessionRow, RuleEvaluationRow,
                                      ShadowPositionRow)
    from backend.rules.store import register_all
    X.ensure_experiment_tables(eng)
    db = Session(eng)
    register_all(db)
    rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)
    eid = "HAND"
    db.add(ExperimentRunRow(experiment_id=eid, created_at="t", mode="backtest", tier="daily",
                            data_tier="TIER_B_DAILY", result_label="DERIVED-EOD", date_from="2026-01-05",
                            date_to="2026-02-27",
                            rule_versions_json=json.dumps([{"rule_id": rv.rule_id, "version": 1,
                                                            "content_hash": rv.content_hash, "kind": rv.kind}]),
                            data_sources_json="{}", forecaster_versions_json="{}", starting_equity_inr=100_000.0,
                            equity_source="hand", config_json="{}", status="completed", summary_json="{}"))
    db.flush()
    days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-02-02", "2026-02-03", "2026-02-04"]
    for d in days:
        db.add(ExperimentSessionRow(experiment_id=eid, session_date=d, data_present=1, session_source="hand"))
    gates_ok = {g: {"state": "passed"} for g in R.GATE_ORDER}
    evs = []
    for i, d in enumerate(days):
        m = dict(gates_ok)
        status, ffg = "APPROVED", None
        if i in (1, 4):
            m = {**gates_ok, "data_quality": {"state": "failed"}}
            status, ffg = "REJECTED_DATA_QUALITY", "data_quality"
        if i == 5:
            m = {**gates_ok, "already_open": {"state": "failed"}}
            status, ffg = "REJECTED_ALREADY_OPEN", "already_open"
        e = RuleEvaluationRow(rule_id=rv.rule_id, version=1, content_hash=rv.content_hash, mode="backtest",
                              experiment_id=eid, session_date=d, decision_ts_ist=d + "T10:00:00+05:30",
                              status=status, first_failed_gate=ffg, reasons_json="[]", metrics_json=json.dumps(m),
                              created_at="t")
        db.add(e); db.flush(); evs.append(e)
    # trades: (entry day, exit day, net, entry cost, exit cost)
    tr = [("2026-01-05", "2026-01-06", 1000.0, 100.0, 90.0), ("2026-01-06", "2026-01-07", -500.0, 100.0, 90.0),
          ("2026-01-07", "2026-02-02", 2000.0, 100.0, 90.0), ("2026-02-02", "2026-02-03", -1500.0, 100.0, 90.0)]
    for i, (a, b, net, ec, xc) in enumerate(tr):
        db.add(ShadowPositionRow(rule_id=rv.rule_id, version=1, content_hash=rv.content_hash, mode="backtest",
                                 experiment_id=eid, entry_evaluation_id=evs[0].id, symbol="NIFTY", expiry="2026-03-03",
                                 legs_json=json.dumps({"legs": [], "provenance": {}}), lots=1, lot_size=65,
                                 entry_ts_ist=a + "T15:30:00+05:30", entry_credit_gross_pts=50.0,
                                 entry_credit_net_inr=0.0, entry_costs_inr=ec, max_contractual_loss_inr=10_000.0,
                                 status="closed", exit_ts_ist=b + "T15:30:00+05:30", exit_reason="time",
                                 exit_debit_pts=0.0, exit_costs_inr=xc, net_pnl_inr=net, gross_pnl_inr=net + ec + xc,
                                 created_at="t"))
    db.commit()
    db.close()
    return eid


class TestReportsHandComputed:

    @pytest.fixture
    def hand(self, tmp_path):
        eng = _engine(tmp_path, "hand.db")
        return eng, _hand_experiment(eng)

    def test_performance(self, hand):
        eng, eid = hand
        v = R.performance(eng, eid, bootstrap_B=500)["variants"][0]
        assert v["completed_trades"] == 4
        assert v["evidence"].startswith("insufficient evidence")
        assert v["total_return"] == pytest.approx(0.01)
        assert v["net_expectancy_inr"] == pytest.approx(250.0)
        assert v["profit_factor"] == pytest.approx(1.5)
        assert v["win_rate"] == pytest.approx(0.5)
        assert v["avg_win_inr"] == pytest.approx(1500.0) and v["avg_loss_inr"] == pytest.approx(-1000.0)
        assert v["worst_trade_inr"] == -1500.0 and v["max_consecutive_losses"] == 1
        assert v["var95_trade_inr"] == pytest.approx(1500.0) and v["es95_trade_inr"] == pytest.approx(1500.0)
        assert v["max_drawdown"] == pytest.approx(1500.0 / 102_500.0)
        assert v["max_drawdown_duration_sessions"] == 2
        assert v["return_on_allocated_risk"] == pytest.approx(1000.0 / 40_000.0)
        assert v["costs_inr"] == {"entry": 400.0, "exit": 360.0}
        # Sharpe by hand: equity on the 6 sessions = 101000, 100500, 102500, 101000, 101000 after day 1
        curve = [100_000, 101_000, 100_500, 102_500, 101_000, 101_000]
        prev = [100_000] + curve[:-1]
        r = [c / p - 1 for c, p in zip(curve, prev)]
        assert v["sharpe"] == pytest.approx(statistics.mean(r) / statistics.stdev(r) * math.sqrt(252))
        dd = math.sqrt(sum(min(x, 0) ** 2 for x in r) / len(r))
        assert v["sortino"] == pytest.approx(statistics.mean(r) / dd * math.sqrt(252))
        cagr = (101_000 / 100_000) ** (252 / 6) - 1
        assert v["cagr"] == pytest.approx(cagr)
        assert v["calmar"] == pytest.approx(cagr / (1500.0 / 102_500.0))
        ci = v["expectancy_ci95"]
        assert ci["block_length"] == 2 and ci["ci95_low"] <= 250.0 <= ci["ci95_high"]
        assert v["regimes"] == {"regime unavailable": {"n": 4, "net_inr": 1000.0, "mean_inr": 250.0,
                                                       "win_rate": 0.5, "evidence": v["evidence"]}}
        assert not v["deflated_sharpe"]["computed"]

    def test_funnel(self, hand):
        eng, eid = hand
        f = R.funnel(eng, eid)["variants"][0]
        st = {s["stage"]: s["count"] for s in f["stages"]}
        assert st["sessions"] == 6 and st["evaluations"] == 6 and st["with data for the tier"] == 6
        assert st["01 no position already open"] == 5
        assert st["03 data quality"] == 3
        assert st["14 expected value"] == 3 and st["APPROVED"] == 3 and st["entered (filled)"] == 4
        assert f["status_counts"] == {"APPROVED": 3, "REJECTED_DATA_QUALITY": 2, "REJECTED_ALREADY_OPEN": 1}

    def test_frequency_and_monthly(self, hand):
        eng, eid = hand
        f = R.frequency(eng, eid)["variants"][0]
        assert f["sessions"] == 6 and f["entries"] == 4 and f["completed_trades"] == 4
        assert f["pct_sessions_with_entries"] == pytest.approx(400 / 6)
        assert f["months_in_range"] == 2 and f["avg_trades_per_month"] == 2.0 and f["median_trades_per_month"] == 2
        assert f["active_months"] == 2 and f["longest_gap_sessions_without_entry"] == 2
        assert f["avg_holding_sessions"] == pytest.approx(1.0)
        assert f["avg_holding_calendar_days"] == pytest.approx((1 + 1 + 26 + 1) / 4)
        assert f["rejections_already_open"] == 1
        m = {r["month"]: r for r in R.monthly(eng, eid)["variants"][0]["months"]}
        assert m["2026-01"]["exits"] == 2 and m["2026-01"]["net_pnl_inr"] == 500.0
        assert m["2026-02"]["exits"] == 2 and m["2026-02"]["net_pnl_inr"] == 500.0

    def test_selection_never_promotes(self, hand):
        eng, eid = hand
        s = R.selection(eng, eid)
        assert s["promoted"] is False and s["overall"] == "NO VALIDATED STRATEGY YET"
        assert s["insufficient_evidence"] == ["IRON_CONDOR_V1_BALANCED@v1"]
        assert s["best_risk_adjusted"] == "none eligible"

    def test_exports(self, hand):
        eng, eid = hand
        csv_ = R.export_csv(eng, eid, "trades")
        assert csv_.splitlines()[0].startswith("# experiment HAND") and len(csv_.splitlines()) == 2 + 4
        x = R.export_xlsx(eng, eid)
        assert x is None or x[:2] == b"PK"
        ev = R.evaluations(eng, eid, page=2, page_size=4)
        assert ev["total"] == 6 and len(ev["evaluations"]) == 2


# ── 3. statistics helpers ─────────────────────────────────────────────────────

class TestStats:

    def test_bootstrap_constant_and_deterministic(self):
        c = R.circular_block_bootstrap_mean([5.0] * 27, B=300)
        assert c["ci95_low"] == c["ci95_high"] == 5.0 and c["block_length"] == 3
        x = [1.0, -2.0, 3.0, 0.5, -1.0, 2.0, 4.0, -3.0]
        assert R.circular_block_bootstrap_mean(x, B=300) == R.circular_block_bootstrap_mean(x, B=300)
        assert R.circular_block_bootstrap_mean([1.0]) is None

    def test_var_es(self):
        x = [-10.0, -5.0] + [1.0] * 38          # n = 40 → k = 2
        assert R.var_es(x) == (5.0, 7.5)

    def test_pbo_zero_when_the_is_best_is_always_best(self):
        m = [[2.0, 1.0, 0.0] for _ in range(16)]
        assert R.pbo_cscv(m)["pbo"] == 0.0

    def test_pbo_one_when_is_best_is_oos_worst(self):
        m = [[1.0, -1.0] if i < 8 else [-1.0, 1.0] for i in range(16)]
        r = R.pbo_cscv(m)
        assert r["computed"] and r["pbo"] == 1.0 and r["splits"] == 12870

    def test_pbo_and_dsr_not_computed_without_data(self):
        assert not R.pbo_cscv([[1.0, 2.0]] * 10)["computed"]
        d = R.deflated_sharpe({"a": [1.0, 2.0, 3.0], "b": []})
        assert not d["a"]["computed"] and "trials" in d["a"]["reason"]

    def test_dsr_formula(self):
        from scipy.stats import norm
        a = [1.0, 2.0, -0.5, 3.0, 0.5, 1.5]
        b = [0.2, -0.1, 0.3, -0.4, 0.1, 0.0]
        d = R.deflated_sharpe({"a": a, "b": b})
        sr = {k: statistics.mean(x) / statistics.stdev(x) for k, x in (("a", a), ("b", b))}
        V = statistics.variance(sr.values())
        sr0 = math.sqrt(V) * ((1 - R.EULER_GAMMA) * norm.ppf(0.5) + R.EULER_GAMMA * norm.ppf(1 - 1 / (2 * math.e)))
        n = len(a); mu = statistics.mean(a); m2 = sum((v - mu) ** 2 for v in a) / n
        g3 = sum((v - mu) ** 3 for v in a) / n / m2 ** 1.5; g4 = sum((v - mu) ** 4 for v in a) / n / m2 ** 2
        z = (sr["a"] - sr0) * math.sqrt(n - 1) / math.sqrt(1 - g3 * sr["a"] + (g4 - 1) / 4 * sr["a"] ** 2)
        assert d["a"]["computed"] and d["a"]["dsr"] == pytest.approx(norm.cdf(z))

    def test_drawdown_duration(self):
        assert R.drawdown([100, 110, 105, 104, 111, 90]) == (pytest.approx(21 / 111), 2)


# ── 4. paper job ──────────────────────────────────────────────────────────────

def _jobs():
    import logging
    import backend.main as main_mod
    from backend.settings import get_settings
    logging.disable(logging.WARNING)
    try:
        return {j.id: j for j in main_mod._build_scheduler(get_settings()).get_jobs()}
    finally:
        logging.disable(logging.NOTSET)


class TestPaperJob:

    def test_registered_at_the_decision_time_and_on_the_mark_grid(self):
        from apscheduler.triggers.cron import CronTrigger
        from backend.settings import get_settings
        jobs = _jobs()
        j = jobs["v1paper_eval"]
        assert isinstance(j.trigger, CronTrigger) and j.func.__name__ == "v1_paper_eval_job"
        assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1
        nxt = j.trigger.get_next_fire_time(None, IST.localize(dt.datetime(2026, 11, 14, 0, 0)))   # Saturday
        # the paper rule version's decision time: version 2, 15:00 (user instruction 2026-11-12)
        assert nxt == IST.localize(dt.datetime(2026, 11, 16, 15, 0))
        marks = sorted(k for k in jobs if k.startswith("v1paper_mark_"))
        assert marks == sorted(f"v1paper_mark_{t.replace(':', '')}" for t in get_settings().schedule.mark_times())
        assert all(jobs[k].func.__name__ == "v1_paper_mark_job" for k in marks)

    def _live_day(self, eng, day, *, sid0=1, data_ts=True, at=dt.time(10, 0)):
        """One snapshot per listed expiry, stamped 5 s after `at` (the decision
        time: 10:00 for version 1, 15:00 for version 2), with bid/ask and
        Black-76 deltas."""
        r, q = pricing.default_rate(), pricing.default_dividend_yield()
        with eng.begin() as c:
            for i, e in enumerate(e for e in EXPIRIES if e > day):
                ts = IST.localize(dt.datetime.combine(day, at.replace(second=5)))
                Tm = pricing.time_to_expiry(dt.datetime.combine(day, at), e)
                F = pricing.carry_forward(SPOT, Tm, r, q)
                sid = sid0 + i
                c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, forward, status, "
                               "data_ts_ist, fetched_ts_ist) VALUES (:i, :u, :t, 'NIFTY', :e, :s, :f, 'ok', :d, :fe)"),
                          {"i": sid, "u": f"u{sid}", "t": ts.isoformat(), "e": e.isoformat(), "s": SPOT, "f": F,
                           "d": ts.isoformat() if data_ts else None,
                           "fe": (ts + dt.timedelta(seconds=10)).isoformat() if data_ts else None})
                for k in range(23_500, 26_501, 50):
                    for ot in ("CE", "PE"):
                        pr = pricing.price_option(F, float(k), Tm, r, SIGMA, ot)
                        px = pricing.value(F, float(k), Tm, r, SIGMA, ot)
                        c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask, bid_qty, ask_qty, "
                                       "iv_own, delta) VALUES (:i, :k, :o, :b, :a, 100, 100, :iv, :d)"),
                                  {"i": sid, "k": float(k), "o": ot, "b": round(px * 0.99, 2), "a": round(px * 1.01, 2),
                                   "iv": SIGMA, "d": pr.delta})

    def test_paper_evaluation_is_idempotent(self, tmp_path):
        from backend.rules.paper import run_paper_evaluation
        eng = _engine(tmp_path, "paper.db")
        from backend.rules.paper import paper_rule_version
        pv, at = paper_rule_version(), paper_decision_time()   # the configured paper version
        day = dt.date(2026, 11, 11)
        self._live_day(eng, day, at=at)
        now = IST.localize(dt.datetime.combine(day, at)) + dt.timedelta(minutes=2)
        out = run_paper_evaluation(eng, now=now, wait_s=0)
        from backend.rules.paper import paper_rules
        n = len(paper_rules())                                # 12 in v1-v4, 6 in v5 (A17)
        assert len(out["variants"]) == n and out["rule_version"] == pv
        rows = _q(eng, "SELECT COUNT(*), COUNT(DISTINCT rule_id) FROM rule_evaluation WHERE mode = 'paper' AND "
                       "experiment_id IS NULL AND session_date = '2026-11-11'")[0]
        assert rows == (n, n)
        assert _q(eng, "SELECT COUNT(*) FROM shadow_ledger WHERE mode = 'paper'")[0][0] == n
        again = run_paper_evaluation(eng, now=now + dt.timedelta(minutes=30), wait_s=0)
        assert all(v.startswith("no-op") for v in again["variants"].values())
        assert _q(eng, "SELECT COUNT(*) FROM rule_evaluation WHERE mode = 'paper'")[0][0] == n
        # and the UNIQUE key itself refuses a second row for the day
        assert _q(eng, "SELECT DISTINCT version FROM rule_evaluation WHERE mode = 'paper'") == [(pv,)]
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", pv)
        from backend.rules.store import record_evaluation
        res = evaluate_session(rv, X._missing_inputs(day, X._decision_ts(rv, day), "TIER_B_SNAPSHOT", "x"))
        with Session(eng) as db, pytest.raises(IntegrityError):
            record_evaluation(db, rv, res, mode="paper", experiment_id=None)

    def test_paper_skips_non_trading_days_and_before_the_decision(self, tmp_path):
        from backend.rules.paper import run_paper_evaluation
        eng = _engine(tmp_path, "paper2.db")
        assert run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 14, 10, 5)),
                                    wait_s=0)["skipped"] == "not a trading day"
        assert run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 11, 9, 50)),
                                    wait_s=0)["skipped"] == "before the decision time"
        # version 2 decides at 15:00: 14:59 is still before the decision
        assert run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 11, 14, 59)),
                                    wait_s=0)["skipped"] == "before the decision time"
        assert _q(eng, "SELECT COUNT(*) FROM rule_evaluation")[0][0] == 0

    def test_paper_ledger_at_config_capital_refuses_one_lot(self, tmp_path, monkeypatch):
        """With NO [experiment].starting_equity_inr in the rules toml,
        config.toml [risk].capital (₹5,00,000) is the recorded paper default;
        version 1's 0.5 % of it cannot carry one lot of a 1 %-of-spot-wing
        condor.  (The shipped toml sets ₹2,00,000 since 2026-11-12; this test
        sets up its own no-key toml to keep covering the fallback.)"""
        from backend.rules.paper import run_paper_evaluation
        set_experiment_cfg(monkeypatch, starting_equity_inr=None)
        eng = _engine(tmp_path, "paper4.db")
        self._live_day(eng, dt.date(2026, 11, 2))
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 10, 3)), wait_s=0,
                                   rules=[registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)],
                                   evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        assert "NOT opened: REJECTED_RISK_BUDGET" in out["variants"]["IRON_CONDOR_V1_BALANCED"]
        src = _q(eng, "SELECT equity_source FROM shadow_ledger WHERE mode = 'paper'")[0][0]
        assert src.startswith("config.toml [risk].capital")

    def test_paper_approval_opens_shadow_position_and_marks_exit(self, tmp_path, monkeypatch):
        """Forced approval (test double) → shadow position at the snapshot's
        bid/ask; the mark job then applies exits from later snapshots."""
        from backend.rules import paper as P
        from backend.rules.paper import run_paper_evaluation, run_paper_marks
        monkeypatch.setattr(P, "paper_equity", lambda: (EQUITY, "test fixture"))
        eng = _engine(tmp_path, "paper3.db")
        day = dt.date(2026, 11, 2)
        self._live_day(eng, day)
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 10, 3)), wait_s=0,
                                   rules=[registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)],
                                   evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        assert "SHADOW position" in out["variants"]["IRON_CONDOR_V1_BALANCED"], out
        pos = _q(eng, "SELECT id, entry_ts_ist, legs_json, expiry FROM shadow_position WHERE mode = 'paper'")
        assert len(pos) == 1
        pid, entry_ts, legs_json, expiry = pos[0]
        assert entry_ts == IST.localize(dt.datetime(2026, 11, 2, 10, 0, 5)).isoformat()
        legs = {l["role"]: l for l in json.loads(legs_json)["legs"]}
        assert legs["short_put"]["price_side"] == "bid" and legs["long_put"]["price_side"] == "ask"
        # a later snapshot of that expiry where every leg is nearly worthless → profit target
        with eng.begin() as c:
            ts = IST.localize(dt.datetime(2026, 11, 2, 11, 0, 3))
            c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status) VALUES "
                           "(900, 'u900', :t, 'NIFTY', :e, :s, 'ok')"), {"t": ts.isoformat(), "e": expiry, "s": SPOT})
            for l in legs.values():
                c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask) VALUES "
                               "(900, :k, :o, 0.05, 0.1)"), {"k": l["strike"], "o": l["opt_type"]})
        m = run_paper_marks(eng, now=IST.localize(dt.datetime(2026, 11, 2, 11, 1)), wait_s=0)
        assert m["positions"][pid]["status"] == "closed" and m["positions"][pid]["exit_reason"] == "profit_target"
        n = _q(eng, "SELECT COUNT(*) FROM shadow_mark WHERE position_id = :p", p=pid)[0][0]
        run_paper_marks(eng, now=IST.localize(dt.datetime(2026, 11, 2, 11, 16)), wait_s=0)
        assert _q(eng, "SELECT COUNT(*) FROM shadow_mark WHERE position_id = :p", p=pid)[0][0] == n
        # no order anywhere: the legacy position table is untouched
        assert _q(eng, "SELECT COUNT(*) FROM position")[0][0] == 0


# ── 5. live tier through the runner ───────────────────────────────────────────

class TestLiveTier:

    @pytest.mark.parametrize("version, at", [(1, dt.time(10, 0)), (2, dt.time(15, 0))])
    def test_live_tier_rejects_primaries_without_forecasts(self, tmp_path, version, at):
        eng = _engine(tmp_path, "live.db")
        tp = TestPaperJob()
        tp._live_day(eng, dt.date(2026, 11, 2), sid0=1, at=at)
        tp._live_day(eng, dt.date(2026, 11, 3), sid0=100, at=at)
        eid = X.run_experiment(eng, tier="live", date_from=dt.date(2026, 11, 2), date_to=dt.date(2026, 11, 3),
                               rules=[f"IRON_CONDOR_V1_BALANCED@{version}"], equity=EQUITY, equity_source="test")
        cfg = R.experiment(eng, eid)["config"]
        assert cfg["decision_time"] == at.strftime("%H:%M:%S")
        assert f"the {at.strftime('%H:%M')} snapshot's quotes" in cfg["execution"]
        ev = _q(eng, "SELECT session_date, status, first_failed_gate FROM rule_evaluation WHERE experiment_id = :e "
                     "ORDER BY session_date", e=eid)
        assert [e[0] for e in ev] == ["2026-11-02", "2026-11-03"]
        # gates 1–8 pass on good live quotes; the RV forecast is not authorised → gate 9
        assert ev[0][1] == "REJECTED_FORECAST_UNAVAILABLE" and ev[0][2] == "iv_premium", ev
        assert R.experiment(eng, eid)["data_tier"] == "TIER_B_SNAPSHOT"


# ── 6. API ────────────────────────────────────────────────────────────────────

class TestAPI:

    @pytest.fixture
    def client(self, daily_eng):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sqlalchemy.orm import sessionmaker
        from backend.api.routes import experiments as E
        from backend.db.session import get_db
        app = FastAPI()
        app.include_router(E.router, prefix="/api")
        S = sessionmaker(bind=daily_eng)

        def _db():
            s = S()
            try:
                yield s
            finally:
                s.close()
        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[E._engine] = lambda: daily_eng
        return TestClient(app), daily_eng, E

    def test_gets(self, client):
        c, eng, _ = client
        eid = _run(eng)
        assert c.get("/api/experiments").json()["experiments"][0]["experiment_id"] == eid
        assert c.get(f"/api/experiments/{eid}").json()["status"] == "completed"
        for p in ("funnel", "frequency", "monthly", "performance", "trades", "evaluations?page=1&page_size=5"):
            r = c.get(f"/api/experiments/{eid}/{p}")
            assert r.status_code == 200, (p, r.text)
        assert c.get(f"/api/experiments/{eid}/performance").json()["selection"]["promoted"] is False
        assert len(c.get(f"/api/experiments/{eid}/evaluations?page_size=5").json()["evaluations"]) == 5
        r = c.get(f"/api/experiments/{eid}/export.csv?kind=funnel")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert c.get("/api/experiments/nope").status_code == 404

    def test_post_validates_and_locks(self, client, monkeypatch):
        import time
        c, eng, E = client
        set_experiment_cfg(monkeypatch, starting_equity_inr=None)     # no toml equity → body.equity required
        assert c.post("/api/experiments", json={"tier": "daily", "from": "2026-10-26", "to": "2026-10-30"}
                      ).status_code == 400                                   # no equity
        assert E.RUN_LOCK.acquire(blocking=False)
        try:
            r = c.post("/api/experiments", json={"tier": "daily", "from": "2026-10-26", "to": "2026-10-30",
                                                 "equity": EQUITY, "rules": RULES})
            assert r.status_code == 409
        finally:
            E.RUN_LOCK.release()
        r = c.post("/api/experiments", json={"tier": "daily", "from": "2026-10-26", "to": "2026-10-30",
                                             "equity": EQUITY, "rules": RULES})
        assert r.status_code == 202
        eid = r.json()["experiment_id"]
        for _ in range(300):
            if E.RUNS[eid]["state"] in ("completed", "failed"):
                break
            time.sleep(0.1)
        assert E.RUNS[eid]["state"] == "completed", E.RUNS[eid]
        assert c.get(f"/api/experiments/{eid}").json()["equity_source"] == "POST /api/experiments body.equity"
