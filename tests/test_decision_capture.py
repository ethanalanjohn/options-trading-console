"""
V1 decision capture (main.capture_decision_quotes).

NSE stamps its option chain ~20–40 s before we fetch it, so the single
10:00:00 tick stored quotes as of ~09:59:30 (pre-decision, refused by I6) and
the next tick's 10:04:39 quotes were 279 s late: every paper evaluation on
2026-11-12 was REJECTED_DATA_QUALITY by construction.

Pins:
  * polling from the decision instant stores the FIRST chain stamped
    at/after 10:00:00, within one poll of it, and no pre-decision chain;
  * only the expiries in the V1 template's DTE window are polled;
  * the window is bounded (a feed that never catches up stops at the deadline);
  * no fetch on a holiday, on a late catch-up run, when disabled, when the
    decision quotes already exist, or while another pass holds the feed;
  * a run that fires early waits for the decision instant;
  * the live snapshot picker then selects that chain and it is inside the
    rules' unchanged 60 s next-quote bound (I6);
  * v1_paper_eval_job captures, then runs the decision-time full pass, then
    evaluates (2026-11-12 lock fix: the full pass is no longer a competing
    cron job in the same second);
  * the capture holds the feed lock for its WHOLE window, so a pass that
    starts while it sleeps between polls cannot take the feed.

The polling tests use a 10:00 decision instant explicitly (decision_ts=…);
the paper rule version (2) decides at 15:00 — tests that use the default
decision time say so.
"""
from __future__ import annotations

import datetime as dt
import logging

import pytest

from backend.db.models import ChainSnapshot as SnapM
from tests.test_h2_capture import _with_schedule
from tests.test_scheduler_catchup import (  # noqa: F401  (main_db is a fixture)
    LISTED, TODAY, _chain, _use_feed, ist, main_db,
)

DECISION = ist(2026, 11, 11, 10, 0)
V1_EXPIRY = dt.date(2026, 11, 23)          # the only LISTED expiry with calendar DTE in 11..17 on TODAY


class Clock:
    def __init__(self, start: dt.datetime):
        self.now = start

    def __call__(self) -> dt.datetime:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += dt.timedelta(seconds=float(s))


class LaggedFeed:
    """Answers with a chain stamped `lag_s` before the (fake) wall clock, like
    NSE; every chain() call takes `fetch_s` of wall time."""
    name = "lagged"

    def __init__(self, clock: Clock, lag_s: float = 30.0, fetch_s: float = 0.0, listed=LISTED):
        self.clock, self.lag_s, self.fetch_s, self.listed = clock, lag_s, fetch_s, list(listed)
        self.chain_calls: list[tuple[dt.date, dt.datetime]] = []

    def expiries(self, symbol):
        return list(self.listed)

    def chain(self, symbol, expiry):
        self.chain_calls.append((expiry, self.clock.now))
        self.clock.sleep(self.fetch_s)
        stamp = self.clock.now - dt.timedelta(seconds=self.lag_s)
        return _chain(expiry, stamp.isoformat(timespec="seconds"))


@pytest.fixture
def cap(main_db, monkeypatch):
    main_mod, Session = main_db
    clock = Clock(DECISION)
    monkeypatch.setattr(main_mod, "_now_ist", clock)
    monkeypatch.setattr(main_mod, "_sleep", clock.sleep)
    monkeypatch.setattr(main_mod, "get_settings",
                        lambda: _with_schedule(v1_decision_poll_s=5.0, v1_decision_capture_window_s=90.0,
                                               fetch_spacing_s=0.0))
    main_mod._last_fetch.clear()
    return main_mod, Session, clock


def _snaps(Session, expiry=V1_EXPIRY):
    with Session() as s:
        return [(r.ts_ist, r.status) for r in
                s.query(SnapM).filter(SnapM.expiry == expiry.isoformat()).order_by(SnapM.ts_ist)]


class TestPolling:
    def test_first_stored_chain_is_within_one_poll_of_the_decision(self, cap):
        main_mod, Session, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=30.0))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        rec = out["expiries"][V1_EXPIRY.isoformat()]
        assert 0.0 <= rec["lag_after_decision_s"] <= 5.0
        # 10:00:00, :05, … :30 → the 7th fetch is the first stamped >= 10:00:00
        assert len(feed.chain_calls) == 7
        assert rec["fetch_statuses"][:-1] == ["skipped:before_not_before"] * 6
        assert rec["fetch_statuses"][-1] == "ok"
        assert _snaps(Session) == [("2026-11-11T10:00:00+05:30", "ok")]     # no pre-decision chain stored

    def test_only_the_v1_dte_window_is_polled(self, cap):
        main_mod, _, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=12.0))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert {e for e, _ in feed.chain_calls} == {V1_EXPIRY}
        assert out["dte_window"] == [11, 17]

    def test_two_expiries_in_the_window_both_get_decision_quotes(self, cap):
        main_mod, Session, clock = cap
        listed = LISTED + [dt.date(2026, 11, 26)]          # 15 DTE: a second expiry in 11..17
        feed = _use_feed(LaggedFeed(clock, lag_s=22.0, listed=sorted(listed)))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert set(out["expiries"]) == {"2026-11-23", "2026-11-26"}
        for rec in out["expiries"].values():
            assert rec["first_at_or_after_decision"] is not None
            assert 0.0 <= rec["lag_after_decision_s"] <= 5.0
        assert {e for e, _ in feed.chain_calls} == {dt.date(2026, 11, 23), dt.date(2026, 11, 26)}

    def test_a_feed_that_never_catches_up_stops_at_the_deadline(self, cap, caplog):
        main_mod, Session, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=200.0))
        with caplog.at_level(logging.WARNING):
            out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert out["expiries"][V1_EXPIRY.isoformat()]["first_at_or_after_decision"] is None
        assert clock.now <= DECISION + dt.timedelta(seconds=95)
        assert all(t <= DECISION + dt.timedelta(seconds=90) for _, t in feed.chain_calls)
        assert len(feed.chain_calls) == 19                   # 10:00:00 … 10:01:30 every 5 s
        assert _snaps(Session) == []
        assert "NO quotes stamped at/after" in caplog.text

    def test_failed_fetches_are_retried(self, cap):
        main_mod, Session, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=25.0))
        real = feed.chain
        n = {"i": 0}

        def flaky(symbol, expiry):
            n["i"] += 1
            if n["i"] <= 2:
                feed.chain_calls.append((expiry, clock.now))
                return _chain(expiry, None, status="failed")
            return real(symbol, expiry)

        feed.chain = flaky
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        rec = out["expiries"][V1_EXPIRY.isoformat()]
        assert rec["fetch_statuses"][:2] == ["failed", "failed"]
        assert 0.0 <= rec["lag_after_decision_s"] <= 5.0

    def test_fired_early_waits_for_the_decision_instant(self, cap):
        main_mod, Session, clock = cap
        clock.now = DECISION - dt.timedelta(seconds=3)
        feed = _use_feed(LaggedFeed(clock, lag_s=0.0))
        main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert feed.chain_calls and feed.chain_calls[0][1] >= DECISION
        assert all(ts >= "2026-11-11T10:00:00+05:30" for ts, _ in _snaps(Session))

    def test_spacing_between_expiries_in_one_poll(self, cap, monkeypatch):
        main_mod, _, clock = cap
        monkeypatch.setattr(main_mod, "get_settings",
                            lambda: _with_schedule(v1_decision_poll_s=5.0, v1_decision_capture_window_s=90.0,
                                                   fetch_spacing_s=1.5))
        listed = sorted(LISTED + [dt.date(2026, 11, 26)])
        feed = _use_feed(LaggedFeed(clock, lag_s=0.0, listed=listed))
        main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        (e1, t1), (e2, t2) = feed.chain_calls[:2]
        assert e1 != e2 and (t2 - t1).total_seconds() >= 1.5


class TestNoFetch:
    def test_holiday(self, cap):
        main_mod, _, clock = cap
        clock.now = ist(2026, 11, 14, 10, 0)                 # Saturday
        feed = _use_feed(LaggedFeed(clock))
        out = main_mod.capture_decision_quotes("NIFTY")
        assert out["skipped"] == "not a trading day" and feed.chain_calls == []

    def test_late_catch_up_run(self, cap):
        main_mod, _, clock = cap
        clock.now = DECISION + dt.timedelta(minutes=5)
        feed = _use_feed(LaggedFeed(clock))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert "after the capture window" in out["skipped"] and feed.chain_calls == []

    def test_laptop_opens_at_1520_default_decision_time(self, cap):
        """Version 2 decides at 15:00; a late (catch-up) run at 15:20 skips the
        capture — it never stores a chain and never waits."""
        main_mod, _, clock = cap
        from backend.rules.paper import decision_hm
        assert decision_hm() == (15, 0)
        clock.now = ist(2026, 11, 11, 15, 20)
        feed = _use_feed(LaggedFeed(clock))
        out = main_mod.capture_decision_quotes("NIFTY")
        assert out["decision_ts_ist"] == "2026-11-11T15:00:00+05:30"
        assert "after the capture window" in out["skipped"] and feed.chain_calls == []
        assert clock.now == ist(2026, 11, 11, 15, 20)                    # no wait at all

    def test_disabled(self, cap, monkeypatch):
        main_mod, _, clock = cap
        monkeypatch.setattr(main_mod, "get_settings", lambda: _with_schedule(v1_decision_capture=False))
        feed = _use_feed(LaggedFeed(clock))
        assert "disabled" in main_mod.capture_decision_quotes("NIFTY")["skipped"]
        assert feed.chain_calls == []

    def test_decision_quotes_already_captured(self, cap):
        main_mod, Session, clock = cap
        with Session() as s:
            s.add(SnapM(ts_utc="x", ts_ist="2026-11-11T10:00:04+05:30", symbol="NIFTY",
                        expiry=V1_EXPIRY.isoformat(), spot=25000.0, dte_cal=12, dte_eff=0.03,
                        source="t", status="ok"))
            s.commit()
        clock.now = DECISION + dt.timedelta(seconds=40)
        feed = _use_feed(LaggedFeed(clock))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert feed.chain_calls == [] and out["polls"] == 0
        assert out["expiries"][V1_EXPIRY.isoformat()]["lag_after_decision_s"] == 4.0

    def test_feed_held_by_another_pass_for_the_whole_window(self, cap, monkeypatch):
        main_mod, _, clock = cap
        feed = _use_feed(LaggedFeed(clock))
        monkeypatch.setattr(main_mod, "_PASS_LOCK", _NeverFree())
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert feed.chain_calls == [] and "error" not in out

    def test_never_raises(self, cap, monkeypatch):
        main_mod, _, clock = cap
        monkeypatch.setattr(main_mod, "decision_capture_entries", lambda *a: 1 / 0)
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert out["error"].startswith("ZeroDivisionError")


class _NeverFree:
    def acquire(self, timeout=None):
        return False

    def release(self):                                    # pragma: no cover
        raise AssertionError("never acquired")


class TestNotBefore:
    def test_refuses_an_earlier_exchange_stamp_and_accepts_the_instant(self, cap):
        main_mod, Session, _ = cap
        from backend.settings import get_settings
        cfg = get_settings()
        early = _chain(V1_EXPIRY, "2026-11-11T09:59:59+05:30")
        assert main_mod._stamp_and_persist(early, ist(2026, 11, 11, 10, 0), cfg,
                                           not_before=DECISION) == "skipped:before_not_before"
        exact = _chain(V1_EXPIRY, "2026-11-11T10:00:00+05:30")
        assert main_mod._stamp_and_persist(exact, ist(2026, 11, 11, 10, 0), cfg, not_before=DECISION) == "ok"
        assert _snaps(Session) == [("2026-11-11T10:00:00+05:30", "ok")]

    def test_default_behaviour_unchanged(self, cap):
        main_mod, Session, _ = cap
        from backend.settings import get_settings
        early = _chain(V1_EXPIRY, "2026-11-11T09:59:30+05:30")
        assert main_mod._stamp_and_persist(early, ist(2026, 11, 11, 10, 0), get_settings()) == "ok"

    def test_throttle_still_applies_without_the_override(self, cap):
        main_mod, _, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=0.0))
        assert main_mod.write_snapshot("NIFTY", expiry=V1_EXPIRY) == "ok"
        assert main_mod.write_snapshot("NIFTY", expiry=V1_EXPIRY) == "skipped:throttled"
        assert len(feed.chain_calls) == 1


class TestRulesSeeTheCapture:
    def test_live_picker_selects_the_capture_and_it_is_inside_i6(self, cap):
        """The snapshot-selection rule and the 60 s bound are untouched; the
        capture simply lands inside them (2026-11-12 it was 279 s)."""
        main_mod, Session, clock = cap
        from backend.rules import registry
        from backend.rules.select import LiveSnapshotAdapter
        # what the 10:00:00 regular tick stores (pre-decision), then the decision capture
        main_mod._stamp_and_persist(_chain(V1_EXPIRY, "2026-11-11T09:59:31+05:30"), DECISION,
                                    __import__("backend.settings", fromlist=["x"]).get_settings())
        _use_feed(LaggedFeed(clock, lag_s=29.0))
        main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        engine = Session.kw["bind"]
        pick = LiveSnapshotAdapter(engine, "NIFTY")._pick_snapshots(TODAY, DECISION)[V1_EXPIRY]
        t, pos = pick[0], pick[-1]
        assert pos == "at_or_after_decision"
        max_lag = registry.RULE_VERSIONS[0].template.data_quality.max_quote_age_s
        assert max_lag == 60                                    # the rule bound is unchanged
        assert 0 <= (t - DECISION).total_seconds() <= max_lag
        fetched = dt.datetime.fromisoformat(pick[5])
        assert (fetched - t).total_seconds() <= max_lag         # quote age (A2) also inside


class TestPaperJob:
    @pytest.fixture
    def calls(self, monkeypatch):
        import backend.main as main_mod
        import backend.rules.paper as paper
        calls = []
        monkeypatch.setattr(main_mod, "capture_decision_quotes", lambda *a, **k: calls.append("capture") or {"x": 1})
        monkeypatch.setattr(main_mod, "refresh_all_chains",
                            lambda *a, **k: calls.append("full_pass") or [{"status": "ok"}] * 3)
        monkeypatch.setattr(paper, "run_paper_evaluation", lambda engine: calls.append("evaluate") or {"date": "d"})
        # Part 12: the post-decision alert run is pinned in tests/test_eventcal_alerts.py;
        # here it must never reach the app's default DB
        monkeypatch.setattr(main_mod, "_paper_decision_alerts", lambda: {"outcome": "stubbed"})
        return calls

    def test_capture_then_full_pass_then_evaluation(self, calls):
        import backend.main as main_mod
        out = main_mod.v1_paper_eval_job()
        assert calls == ["capture", "full_pass", "evaluate"]
        assert out["decision_capture"] == {"x": 1, "full_pass_contracts": 3}

    def test_no_full_pass_in_the_job_when_the_capture_is_off(self, calls, monkeypatch):
        """Capture off → the decision time is a regular full tick (snap_HHMM)."""
        import backend.main as main_mod
        monkeypatch.setattr(main_mod, "get_settings", lambda: _with_schedule(v1_decision_capture=False))
        main_mod.v1_paper_eval_job()
        assert calls == ["capture", "evaluate"]

    def test_full_pass_failure_still_evaluates(self, calls, monkeypatch):
        import backend.main as main_mod
        monkeypatch.setattr(main_mod, "refresh_all_chains", lambda *a, **k: 1 / 0)
        out = main_mod.v1_paper_eval_job()
        assert calls == ["capture", "evaluate"]
        assert out["decision_capture"]["full_pass_error"].startswith("ZeroDivisionError")

    def test_evaluation_failure_still_reports_the_capture(self, calls, monkeypatch):
        import backend.main as main_mod
        import backend.rules.paper as paper
        monkeypatch.setattr(paper, "run_paper_evaluation", lambda engine: 1 / 0)
        out = main_mod.v1_paper_eval_job()
        assert out["error"].startswith("ZeroDivisionError") and out["decision_capture"]["x"] == 1


class TestCaptureHoldsTheFeedLock:
    """Review finding 2026-11-12: the capture released _PASS_LOCK during its
    poll sleep, so a full pass firing in the same second took the feed and
    pushed the first post-decision stamp past I6's 60 s bound."""

    def test_lock_is_held_across_the_poll_sleeps(self, cap, monkeypatch):
        main_mod, _, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=30.0))
        held_during_sleep = []
        real_sleep = clock.sleep

        def sleep(s):
            held_during_sleep.append(main_mod._PASS_LOCK.locked())
            real_sleep(s)

        monkeypatch.setattr(main_mod, "_sleep", sleep)
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert len(held_during_sleep) >= 6 and all(held_during_sleep)       # 6 poll sleeps before 10:00:30
        assert not main_mod._PASS_LOCK.locked()                             # released at the end
        assert out["expiries"][V1_EXPIRY.isoformat()]["lag_after_decision_s"] <= 5.0
        assert len(feed.chain_calls) == 7

    def test_a_competing_pass_waits_for_the_whole_capture(self, cap, monkeypatch):
        """A full pass that starts while the capture sleeps between polls can
        only run after the capture — so the capture's 7 polls run back to back
        and the first post-decision chain is still within one poll."""
        import threading
        main_mod, _, clock = cap
        feed = _use_feed(LaggedFeed(clock, lag_s=30.0))
        order = []
        started = threading.Event()
        finished = threading.Event()

        def competing_pass():
            started.set()
            with main_mod._PASS_LOCK:              # what refresh_all_chains does first
                order.append(("pass", len(feed.chain_calls)))
            finished.set()

        real_sleep = clock.sleep
        t = threading.Thread(target=competing_pass)

        def sleep(s):
            if not started.is_set():
                t.start()
                started.wait(1.0)
                finished.wait(0.2)                 # it must NOT get the lock while we sleep
            real_sleep(s)

        monkeypatch.setattr(main_mod, "_sleep", sleep)
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        t.join(2.0)
        # the competing pass got the feed only after ALL 7 capture polls
        assert order == [("pass", 7)]
        assert out["expiries"][V1_EXPIRY.isoformat()]["lag_after_decision_s"] <= 5.0

    def test_fired_early_holds_the_lock_and_waits_inside_the_window(self, cap):
        main_mod, Session, clock = cap
        clock.now = DECISION - dt.timedelta(seconds=3)
        _use_feed(LaggedFeed(clock, lag_s=0.0))
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert out["expiries"][V1_EXPIRY.isoformat()]["lag_after_decision_s"] == 0.0
        assert not main_mod._PASS_LOCK.locked()

    def test_lock_released_after_an_exception(self, cap, monkeypatch):
        main_mod, _, clock = cap
        _use_feed(LaggedFeed(clock))
        monkeypatch.setattr(main_mod, "write_snapshot", lambda *a, **k: 1 / 0)
        out = main_mod.capture_decision_quotes("NIFTY", decision_ts=DECISION)
        assert out["error"].startswith("ZeroDivisionError")
        assert not main_mod._PASS_LOCK.locked()
