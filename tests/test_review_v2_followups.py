"""
Review follow-ups (2026-11-12) on rule version 2 (decision at 15:00 IST) and
the decision-capture lock fix.

  1. A missed 15:00 decision run that fires as a misfire catch-up the NEXT
     morning (misfire_grace_time=None, coalesce=True) must not hold the feed
     lock until 15:01:30: the capture skips a run more than 60 s early without
     touching the lock, and the eval job does no decision-time full pass then.
  2. A paper mark job whose grid instant is still hours away on wake (missed
     tick of an earlier day) must not wait the full 600 s budget.
  3. POST /api/experiments refuses a mixed v1+v2 rule set with 400 up front.
  4. The exit log can be filtered by rule version and renders it.
  5. The runs list carries each run's rule version(s) and decision time.
"""
from __future__ import annotations

import datetime as dt
import threading

import pytest

from tests.test_decision_capture import V1_EXPIRY, Clock, LaggedFeed, _snaps, cap  # noqa: F401
from tests.test_h2_capture import _with_schedule
from tests.test_scheduler_catchup import _use_feed, ist, main_db  # noqa: F401


# ── 1. stale catch-up of a missed decision run ────────────────────────────────

class TestStaleDecisionRun:

    def test_wake_next_morning_returns_at_once_with_the_lock_free(self, cap, monkeypatch):
        """Yesterday's 15:00 run fires on wake at 09:30: decision_ts is
        recomputed as TODAY 15:00, hours away → skip, no lock, no fetch."""
        main_mod, Session, clock = cap
        clock.now = ist(2026, 11, 11, 9, 30)
        feed = _use_feed(LaggedFeed(clock, lag_s=30.0))
        held = {"sleeps": 0, "locked": False}

        def sleep(s):
            held["sleeps"] += 1
            held["locked"] |= main_mod._PASS_LOCK.locked()
            clock.sleep(s)

        monkeypatch.setattr(main_mod, "_sleep", sleep)
        acquired = []
        real_lock = main_mod._PASS_LOCK

        class Spy:
            def acquire(self, *a, **k):
                acquired.append(1)
                return real_lock.acquire(*a, **k)

            def release(self):
                real_lock.release()

            def locked(self):
                return real_lock.locked()

        monkeypatch.setattr(main_mod, "_PASS_LOCK", Spy())
        out = main_mod.capture_decision_quotes("NIFTY")             # as the job calls it
        assert out["decision_ts_ist"] == "2026-11-11T15:00:00+05:30"
        assert out.get("stale_early") is True and "stale catch-up" in out["skipped"]
        assert acquired == [] and held["sleeps"] == 0 and not real_lock.locked()
        assert feed.chain_calls == [] and _snaps(Session) == []
        assert clock.now == ist(2026, 11, 11, 9, 30)                # no wait at all

    def test_a_competing_pass_gets_the_feed_during_a_stale_run(self, cap):
        main_mod, _, clock = cap
        clock.now = ist(2026, 11, 11, 9, 30)
        _use_feed(LaggedFeed(clock))
        main_mod.capture_decision_quotes("NIFTY")
        ok = {}
        t = threading.Thread(target=lambda: ok.update(v=main_mod._PASS_LOCK.acquire(timeout=0.5)))
        t.start(); t.join()
        assert ok["v"] is True
        main_mod._PASS_LOCK.release()

    def test_up_to_60_s_early_still_waits_for_the_instant_and_captures(self, cap):
        main_mod, Session, clock = cap
        dec = ist(2026, 11, 11, 10, 0)
        clock.now = dec - dt.timedelta(seconds=main_mod.DECISION_CAPTURE_MAX_EARLY_S)
        feed = _use_feed(LaggedFeed(clock, lag_s=0.0))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=dec)
        assert "skipped" not in out
        assert feed.chain_calls and feed.chain_calls[0][1] >= dec
        assert out["expiries"][V1_EXPIRY.isoformat()]["lag_after_decision_s"] == 0.0
        assert not main_mod._PASS_LOCK.locked()

    def test_61_s_early_is_a_stale_run(self, cap):
        main_mod, _, clock = cap
        dec = ist(2026, 11, 11, 10, 0)
        clock.now = dec - dt.timedelta(seconds=main_mod.DECISION_CAPTURE_MAX_EARLY_S + 1)
        feed = _use_feed(LaggedFeed(clock, lag_s=0.0))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=dec)
        assert out.get("stale_early") is True and feed.chain_calls == []

    def test_lock_held_at_most_early_bound_plus_window(self, cap, monkeypatch):
        """The bounded early wait plus the window: never more than 150 s."""
        main_mod, _, clock = cap
        dec = ist(2026, 11, 11, 10, 0)
        clock.now = dec - dt.timedelta(seconds=59)
        _use_feed(LaggedFeed(clock, lag_s=500.0))                    # never catches up
        held = {"s": 0.0}

        def sleep(s):
            if main_mod._PASS_LOCK.locked():
                held["s"] += s
            clock.sleep(s)

        monkeypatch.setattr(main_mod, "_sleep", sleep)
        main_mod.capture_decision_quotes("NIFTY", decision_ts=dec)
        assert held["s"] <= main_mod.DECISION_CAPTURE_MAX_EARLY_S + 90.0 + 5.0

    def test_eval_job_does_no_full_pass_on_a_stale_run(self, monkeypatch):
        import backend.main as main_mod
        import backend.rules.paper as paper
        calls = []
        monkeypatch.setattr(main_mod, "capture_decision_quotes",
                            lambda *a, **k: calls.append("capture") or {"skipped": "x", "stale_early": True})
        monkeypatch.setattr(main_mod, "refresh_all_chains", lambda *a, **k: calls.append("full_pass") or [])
        monkeypatch.setattr(paper, "run_paper_evaluation",
                            lambda engine: calls.append("evaluate") or {"skipped": "before the decision time"})
        out = main_mod.v1_paper_eval_job()
        assert calls == ["capture", "evaluate"]
        assert out["decision_capture"]["stale_early"] is True


# ── 2. paper mark job misfiring the next morning ──────────────────────────────

class TestStaleMarkJob:

    @pytest.fixture
    def marks(self, monkeypatch):
        import backend.main as main_mod
        import backend.rules.paper as paper
        seen = []
        monkeypatch.setattr(paper, "run_paper_marks", lambda engine, **k: seen.append(k) or {"positions": {}})
        return main_mod, seen

    def test_future_grid_on_wake_marks_without_waiting(self, marks, monkeypatch):
        main_mod, seen = marks
        monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(2026, 11, 3, 9, 30))
        out = main_mod.v1_paper_mark_job("15:00")
        assert seen == [{"grid_ts": None, "wait_s": 0.0}]
        assert "no wait" in out["catch_up_note"]

    def test_on_time_grid_still_waits_for_its_capture(self, marks, monkeypatch):
        main_mod, seen = marks
        now = ist(2026, 11, 3, 15, 0)
        monkeypatch.setattr(main_mod, "_now_ist", lambda: now)
        main_mod.v1_paper_mark_job("15:00")
        assert seen == [{"grid_ts": now}]                            # default wait budget

    def test_past_grid_same_day_keeps_its_grid(self, marks, monkeypatch):
        main_mod, seen = marks
        monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(2026, 11, 3, 14, 30))
        main_mod.v1_paper_mark_job("14:00")
        assert seen == [{"grid_ts": ist(2026, 11, 3, 14, 0)}]

    def test_real_marks_do_not_sleep_on_a_future_grid(self, tmp_path, monkeypatch):
        """End to end with a real open paper position (the reviewer's repro):
        the job must not sleep the 600 s budget."""
        import backend.main as main_mod
        from backend.rules import paper as P, registry
        from tests.test_s5_experiment import EQUITY, IST, ForceApprove, TestPaperJob, _engine, _q
        from tests.test_review_b_dailyresearch import DAY
        monkeypatch.setattr(P, "paper_equity", lambda: (EQUITY, "t"))
        eng = _engine(tmp_path, "pm.db")
        TestPaperJob()._live_day(eng, DAY)
        ids = ["IRON_CONDOR_V1_BALANCED"]
        P.run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 10, 3)), wait_s=0,
                               rules=[registry.get_rule(r, 1) for r in ids], evaluator=ForceApprove(set(ids)))
        assert _q(eng, "SELECT COUNT(*) FROM shadow_position WHERE mode='paper' AND status='open'")[0][0] == 1
        wake = IST.localize(dt.datetime(2026, 11, 3, 9, 30))
        monkeypatch.setattr(P, "_now", lambda: wake)
        monkeypatch.setattr(main_mod, "_now_ist", lambda: wake)
        import backend.db.session as S
        monkeypatch.setattr(S, "_engine", eng)
        slept = []
        real = P.run_paper_marks
        monkeypatch.setattr(P, "run_paper_marks",
                            lambda engine, **k: real(engine, sleep=slept.append, **k))
        out = main_mod.v1_paper_mark_job("14:00")
        assert "error" not in out and slept == []
        assert list(out["positions"].values())[0]["status"] == "open"


# ── 3. mixed-version experiment refused up front ──────────────────────────────

def _api(eng):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from backend.api.routes import experiments as E
    from backend.db.session import get_db
    app = FastAPI()
    app.include_router(E.router, prefix="/api")
    S = sessionmaker(bind=eng)

    def _db():
        s = S()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[E._engine] = lambda: eng
    return TestClient(app), E


class TestMixedVersionsRefusedUpFront:

    def test_post_mixed_v1_v2_is_400_and_starts_nothing(self, tmp_path):
        from tests.test_s5_experiment import EQUITY, _engine
        eng = _engine(tmp_path, "mix.db")
        c, E = _api(eng)
        before = dict(E.RUNS)
        r = c.post("/api/experiments", json={"tier": "daily", "from": "2026-10-26", "to": "2026-10-30",
                                             "equity": EQUITY,
                                             "rules": ["IRON_CONDOR_V1_RELAXED@1", "IRON_CONDOR_V1_RELAXED@2"]})
        assert r.status_code == 400 and "run each version separately" in r.json()["detail"]
        assert E.RUNS == before and not E.RUN_LOCK.locked()

    def test_helper_accepts_one_template(self):
        from backend.rules.experiment import ExperimentError, check_single_template, resolve_rules
        check_single_template(resolve_rules(["IRON_CONDOR_V1_RELAXED@1", "IRON_CONDOR_V1_STRICT@1"]))
        check_single_template(resolve_rules(None))
        check_single_template([])
        with pytest.raises(ExperimentError):
            check_single_template(resolve_rules(["IRON_CONDOR_V1_STRICT@1", "IRON_CONDOR_V1_STRICT@2"]))


# ── 4/5. exit log version filter, runs list version / decision time ──────────

@pytest.fixture
def forced_v1(tmp_path):
    from tests.test_s5_experiment import ForceApprove, _bhav, _engine, _run
    eng = _engine(tmp_path, "fv1.db")
    _bhav(eng)
    eid = _run(eng, rules=["IRON_CONDOR_V1_BALANCED@1"], evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
    return eng, eid


class TestVersionVisibility:

    def test_exit_log_version_filter(self, forced_v1):
        from backend.rules import reports as R
        eng, eid = forced_v1
        allm = R.exit_log(eng, eid, page_size=1000)
        assert allm["total"] > 0 and {m["version"] for m in allm["marks"]} == {1}
        assert R.exit_log(eng, eid, version=1)["total"] == allm["total"]
        assert R.exit_log(eng, eid, version=2)["total"] == 0
        c, _ = _api(eng)
        assert c.get(f"/api/experiments/{eid}/exits?version=2").json()["total"] == 0
        assert c.get(f"/api/experiments/{eid}/exits?version=1").json()["total"] == allm["total"]
        assert c.get("/api/paper/exits?version=2").status_code == 200
        assert c.get("/api/paper/exits?version=0").status_code == 422

    def test_runs_list_shows_version_and_decision_time(self, forced_v1):
        from backend.rules import reports as R
        from tests.test_s5_experiment import _run
        eng, eid1 = forced_v1
        from tests.test_s5_experiment import LATEST
        eid2 = _run(eng, rules=["IRON_CONDOR_V1_BALANCED"])          # no version → the latest
        rows = {r["experiment_id"]: r for r in R.list_experiments(eng)}
        assert LATEST >= 2
        assert rows[eid1]["versions"] == [1] and rows[eid1]["decision_time"] == "10:00"
        assert rows[eid2]["versions"] == [LATEST] and rows[eid2]["decision_time"] == "15:00"
        assert rows[eid1]["n_rule_versions"] == rows[eid2]["n_rule_versions"] == 1
        assert "config_json" not in rows[eid1] and "rule_versions_json" not in rows[eid1]

    def test_ui_renders_version_in_exit_log_and_runs(self):
        from pathlib import Path
        body = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text()
        assert 'id="tr-d-version"' in body and "q.set('version', version)" in body
        assert "<td>v${trDash(m.version)}</td>" in body
        assert "<th>v · decision</th>" in body and "x.decision_time" in body
