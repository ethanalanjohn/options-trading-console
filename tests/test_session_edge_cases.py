"""
Two session edge cases of the evaluation path (temp DBs, synthetic fixtures only).

  1. Late run: the session has ok chain snapshots, but none inside
     LiveSnapshotAdapter's ±15-min decision window.  That is a data-quality
     rejection naming the missing decision-window snapshot — not REJECTED_DTE
     "listed DTEs: none" (at the data_quality gate when the day has an exchange
     listing; at the dte gate only when there is no listing at all, e.g. a
     same-day run).  Sessions with a snapshot in the window are untouched
     (the new branch is never entered for them; pinned for versions 1-4).
  2. Special sessions (Diwali Muhurat, forecast.stress_labels.MUHURAT_SESSIONS):
     not a decision session, not a daily execution session (no fill stamped at
     the 15:30 close of a session that closes at another time), no daily mark;
     the paper evaluation and paper mark jobs skip them with the reason.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
import pytz
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.quant import pricing
from backend.rules import experiment as X
from backend.rules import registry
from backend.rules.evaluate import evaluate_session
from backend.rules.status import Status
from tests.test_s5_experiment import EQUITY, ForceApprove, TestPaperJob, _engine, _q

IST = pytz.timezone("Asia/Kolkata")
DAY = dt.date(2026, 11, 11)


def _dec_time(version: int) -> dt.time:
    h, m, s = (int(x) for x in registry.primary_rules(version)[0].template.entry.decision_time.split(":"))
    return dt.time(h, m, s)


# ── 1. late run: no snapshot in the decision window ─────────────────────────

class TestNoDecisionWindowSnapshot:

    def test_late_paper_run_is_a_data_quality_rejection_naming_the_window(self, tmp_path):
        from backend.rules.paper import paper_rule_version, run_paper_evaluation
        eng = _engine(tmp_path, "late.db")
        at = _dec_time(paper_rule_version())
        late = (dt.datetime.combine(DAY, at) + dt.timedelta(hours=1)).time()       # 16:00 for a 15:00 rule
        TestPaperJob()._live_day(eng, DAY, at=late)
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime.combine(DAY, late)) + dt.timedelta(minutes=5),
                                   wait_s=0)
        assert out["variants"]
        rows = _q(eng, "SELECT status, first_failed_gate, reasons_json FROM rule_evaluation WHERE mode = 'paper'")
        assert rows
        lo = (dt.datetime.combine(DAY, at) - dt.timedelta(minutes=15)).strftime("%H:%M")
        hi = (dt.datetime.combine(DAY, at) + dt.timedelta(minutes=15)).strftime("%H:%M")
        for status, gate, reasons_json in rows:
            reasons = json.dumps(json.loads(reasons_json), ensure_ascii=False)
            assert status == Status.REJECTED_DATA_QUALITY.value and gate == "dte", (status, gate)
            assert "listed DTEs" not in reasons and "REJECTED_DTE" not in reasons
            assert f"decision window {lo}–{hi} IST" in reasons
            assert f"nearest at {late.strftime('%H:%M')}:05 IST" in reasons

    @pytest.mark.parametrize("offset_min, in_window", [(-20, False), (16, False), (14, True), (-14, True)])
    def test_window_edges(self, tmp_path, monkeypatch, offset_min, in_window):
        v = max(r.version for r in registry.RULE_VERSIONS)
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", v)
        at = (dt.datetime.combine(DAY, _dec_time(v)) + dt.timedelta(minutes=offset_min)).time()
        eng = _engine(tmp_path, f"edge{offset_min}.db")
        TestPaperJob()._live_day(eng, DAY, at=at)
        with Session(eng) as db:
            prov = X.LiveProvider(eng, db, rv.template)
            prep = prov.prepare(X.SessionPlan(DAY, True, None, "test"))
        res = evaluate_session(rv, prep.base)
        reasons = json.dumps(res.reasons())
        if in_window:
            assert prep.base.missing_data_reason is None and prep.base.listed_expiries
            assert "decision window" not in reasons
        else:
            assert res.status == Status.REJECTED_DATA_QUALITY and res.first_failed_gate == "dte"
            assert "decision window" in reasons and "listed DTEs" not in reasons

    @pytest.mark.parametrize("version", [1, 2, 3, 4])
    def test_no_window_snapshot_with_an_exchange_listing_fails_data_quality_not_dte(self, tmp_path, version):
        """Integrator review: with a bhavcopy listing for the day (the historical
        case), the real listing is kept, the dte gate evaluates normally and the
        first failure is data_quality naming the window — never 'listed
        expiries unavailable' (the listing WAS available)."""
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", version)
        late = (dt.datetime.combine(DAY, _dec_time(version)) + dt.timedelta(hours=1)).time()
        eng = _engine(tmp_path, f"listed{version}.db")
        TestPaperJob()._live_day(eng, DAY, at=late)
        exps = [r[0] for r in _q(eng, "SELECT DISTINCT expiry FROM chain_snapshot WHERE status = 'ok'")]
        assert exps
        with eng.begin() as c:
            for e in exps:                            # listing rows only (fixture): expiries, no prices used
                c.execute(text(
                    "INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                    "close, settle, volume, underlying_price, lot_size, traded, source_format, source_file, "
                    "ingested_at) VALUES (:d, 'NIFTY', 'OPTIDX', :e, 24000.0, 'CE', 1.0, 1.0, 0, 24000.0, 65, 0, "
                    "'udiff', 'fixture', 'x')"), {"d": DAY.isoformat(), "e": e})
        with Session(eng) as db:
            prep = X.LiveProvider(eng, db, rv.template).prepare(X.SessionPlan(DAY, True, None, "test"))
        assert prep.base.listed_expiries and prep.base.missing_data_reason
        res = evaluate_session(rv, prep.base)
        reasons = json.dumps(res.reasons(), ensure_ascii=False)
        assert res.status == Status.REJECTED_DATA_QUALITY and res.first_failed_gate == "data_quality", \
            (res.status, res.first_failed_gate)
        assert "no session data: no ok chain_snapshot" in reasons and "decision window" in reasons
        assert "listed expiries unavailable" not in reasons

    @pytest.mark.parametrize("version", [1, 2, 3, 4])
    def test_sessions_with_a_window_snapshot_never_take_the_new_branch(self, tmp_path, monkeypatch, version):
        """v1-v4 on a normal session: the no-window branch is not entered, so the
        inputs and therefore the result are what they were."""
        def boom(*a, **k):
            raise AssertionError("no-window branch entered for a session with a window snapshot")
        monkeypatch.setattr(X.LiveProvider, "_no_window_reason", boom)
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", version)
        eng = _engine(tmp_path, f"v{version}.db")
        TestPaperJob()._live_day(eng, DAY, at=_dec_time(version))
        with Session(eng) as db:
            prep = X.LiveProvider(eng, db, rv.template).prepare(X.SessionPlan(DAY, True, None, "test"))
        res = evaluate_session(rv, prep.base)
        assert prep.base.missing_data_reason is None and prep.base.listed_expiries
        # gates 1-8 pass on these quotes exactly as before; the first failure is a forecast/feature gate
        assert res.first_failed_gate not in ("dte", "data_quality", "strikes", "leg_quotes", "liquidity"), \
            (res.status, res.first_failed_gate)


# ── 2. special (Muhurat) sessions ────────────────────────────────────────────

MUHURAT = dt.date(2025, 10, 21)                     # NSE/FAOP/70320, 13:45-14:45 IST
D_BEFORE, D_AFTER = dt.date(2025, 10, 20), dt.date(2025, 10, 23)
BHAV_2025 = [dt.date(2025, 10, 16), dt.date(2025, 10, 17), D_BEFORE, MUHURAT, D_AFTER, dt.date(2025, 10, 24)]
EXP_2025 = (dt.date(2025, 10, 28), dt.date(2025, 11, 4), dt.date(2025, 11, 11), dt.date(2025, 11, 18),
            dt.date(2025, 11, 25))


def _bhav_2025(eng, spot=25_000.0, sigma=0.14):
    """Black-76-priced NIFTY rows (fixture only) at the dated spec's lot (75)."""
    from backend.quant.contracts import spec_for
    r, q = pricing.default_rate(), pricing.default_dividend_yield()
    with eng.begin() as c:
        for day in BHAV_2025:
            lot = spec_for("NIFTY", day).lot_size
            for e in (e for e in EXP_2025 if e > day):
                Tm = pricing.time_to_expiry(dt.datetime.combine(day, dt.time(15, 30)), e)
                F = pricing.carry_forward(spot, Tm, r, q)
                for k in range(23_500, 26_501, 50):
                    for ot in ("CE", "PE"):
                        px = round(pricing.value(F, float(k), Tm, r, sigma, ot), 2)
                        tr = px >= 0.5
                        c.execute(text(
                            "INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                            "close, settle, volume, underlying_price, lot_size, traded, source_format, source_file, "
                            "ingested_at) VALUES (:d, 'NIFTY', 'OPTIDX', :e, :k, :ot, :c, :c, :v, :u, :l, :tr, "
                            "'udiff', 'fixture', 'x')"),
                            {"d": day.isoformat(), "e": e.isoformat(), "k": float(k), "ot": ot, "c": px,
                             "v": 100 if tr else 0, "u": spot, "l": lot, "tr": tr})


@pytest.fixture
def eng25(tmp_path):
    eng = _engine(tmp_path, "muhurat.db")
    _bhav_2025(eng)
    return eng


class TestSpecialSessions:

    def test_special_session_registry(self):
        why = X.special_session(MUHURAT)
        assert "Muhurat 13:45-14:45 IST" in why and "NSE/FAOP/70320" in why and "15:30" in why
        assert X.special_session(D_BEFORE) is None and X.special_session(DAY) is None

    def test_daily_plan_prepare_execute_and_marks(self, eng25):
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", 4)
        with Session(eng25) as db:
            prov = X.DailyProvider(eng25, db, rv.template)
            plans = {p.session_date: p for p in prov.sessions(BHAV_2025[0], BHAV_2025[-1])}
            sp = plans[MUHURAT]
            assert sp.special and not sp.data_present and "Muhurat" in sp.missing_reason
            assert all(plans[d].special is None and plans[d].data_present for d in BHAV_2025 if d != MUHURAT)
            prep = prov.prepare(sp)
            res = evaluate_session(rv, prep.base)
            assert res.status == Status.REJECTED_DATA_QUALITY and "special session" in json.dumps(res.reasons())
            ex = prov.execute(None, D_BEFORE, sp)
            assert ex.candidate is None and "special session" in ex.refusal and "no later day" in ex.refusal
            assert prov.marks_for(None, sp) == []

    @staticmethod
    def _run(eng, start):
        return X.run_experiment(eng, tier="daily", date_from=start, date_to=BHAV_2025[-1],
                                rules=["IRON_CONDOR_V1_BALANCED@1"], equity=EQUITY, equity_source="test fixture",
                                evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))

    def test_position_held_across_the_muhurat_session_gets_no_mark_there(self, eng25):
        eid = self._run(eng25, BHAV_2025[0])           # approved 16 Oct, filled 17 Oct, open over 21 Oct
        pos = _q(eng25, "SELECT id, entry_ts_ist FROM shadow_position WHERE experiment_id = :e", e=eid)
        assert pos and pos[0][1] == "2025-10-17T15:30:00+05:30"
        marks = [r[0] for r in _q(eng25, "SELECT ts_ist FROM shadow_mark WHERE position_id = :p", p=pos[0][0])]
        assert marks and not any(m.startswith(MUHURAT.isoformat()) for m in marks)
        assert any(m.startswith(D_BEFORE.isoformat()) for m in marks)    # normal sessions still marked

    def test_runner_never_fills_or_stamps_on_the_muhurat_session(self, eng25):
        eid = self._run(eng25, D_BEFORE)               # approved 20 Oct -> next session is the Muhurat one
        summ = json.loads(_q(eng25, "SELECT summary_json FROM experiment_run WHERE experiment_id = :e", e=eid)[0][0])
        ref = [r for r in summ["entry_refusals"] if r["decision_date"] == D_BEFORE.isoformat()]
        assert ref and "special session" in ref[0]["reason"], summ["entry_refusals"]
        entries = [r[0] for r in _q(eng25, "SELECT entry_ts_ist FROM shadow_position WHERE experiment_id = :e", e=eid)]
        assert not any(e.startswith(MUHURAT.isoformat()) for e in entries)
        marks = [r[0] for r in _q(eng25, "SELECT m.ts_ist FROM shadow_mark m JOIN shadow_position p ON "
                                         "p.id = m.position_id WHERE p.experiment_id = :e", e=eid)]
        assert not any(m.startswith(MUHURAT.isoformat()) for m in marks)
        st = _q(eng25, "SELECT status, reasons_json FROM rule_evaluation WHERE experiment_id = :e AND "
                       "session_date = :d", e=eid, d=MUHURAT.isoformat())
        # the pending 20-Oct approval counts as open, so gate 1 reports first; the
        # dte gate still records the special session (data-quality status)
        assert st and st[0][0] == Status.REJECTED_ALREADY_OPEN.value
        dte = next(g for g in json.loads(st[0][1]) if g["gate"] == "dte")
        assert dte["status"] == Status.REJECTED_DATA_QUALITY.value and "special session" in dte["reasons"][0]
        sess = _q(eng25, "SELECT data_present, missing_reason FROM experiment_session WHERE experiment_id = :e AND "
                         "session_date = :d", e=eid, d=MUHURAT.isoformat())
        assert sess[0][0] == 0 and "special session" in sess[0][1]

    @pytest.mark.parametrize("day", [MUHURAT, dt.date(2024, 11, 1)])   # holiday-listed and weekday-unlisted
    def test_paper_job_skips_a_special_session_with_the_reason(self, tmp_path, day):
        from backend.rules.paper import run_paper_evaluation
        eng = _engine(tmp_path, "paper_m.db")
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime.combine(day, dt.time(15, 5))), wait_s=0)
        assert "special session: Diwali Muhurat" in out["skipped"]
        assert _q(eng, "SELECT COUNT(*) FROM rule_evaluation")[0][0] == 0


class TestPaperMarksSpecialSession:

    @pytest.mark.parametrize("day", [MUHURAT, dt.date(2024, 11, 1)])
    def test_paper_marks_skip_a_special_session_without_raising(self, tmp_path, day):
        from backend.rules.paper import run_paper_marks
        eng = _engine(tmp_path, "marks_m.db")
        out = run_paper_marks(eng, now=IST.localize(dt.datetime.combine(day, dt.time(14, 30))), wait_s=0)
        assert "special session: Diwali Muhurat" in out["skipped"]
        assert out["positions"] == {}

    def test_special_session_snapshot_is_never_a_mark_on_a_later_tick(self, tmp_path, monkeypatch):
        """A paper position open across a special session: the next day's tick
        does not replay that day's snapshots as marks (matches
        LiveProvider.marks_for).  The special day is injected via monkeypatch
        on a synthetic fixture; MUHURAT_SESSIONS itself is not touched."""
        from backend.rules import paper as P
        from backend.rules.paper import run_paper_evaluation, run_paper_marks
        from tests.test_s5_experiment import SPOT
        monkeypatch.setattr(P, "paper_equity", lambda: (EQUITY, "test fixture"))
        special = dt.date(2026, 11, 3)
        monkeypatch.setattr(P, "special_session",
                            lambda d: "special session: Diwali Muhurat (test)" if d == special else None)
        eng = _engine(tmp_path, "marks_later.db")
        TestPaperJob()._live_day(eng, dt.date(2026, 11, 2))
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 10, 3)), wait_s=0,
                                   rules=[registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)],
                                   evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        assert "SHADOW position" in out["variants"]["IRON_CONDOR_V1_BALANCED"], out
        pid, legs_json, expiry = _q(eng, "SELECT id, legs_json, expiry FROM shadow_position WHERE mode = 'paper'")[0]
        legs = json.loads(legs_json)["legs"]

        def worthless(sid, ts):
            with eng.begin() as c:
                c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status) VALUES "
                               "(:i, :u, :t, 'NIFTY', :e, :s, 'ok')"),
                          {"i": sid, "u": f"u{sid}", "t": ts.isoformat(), "e": expiry, "s": SPOT})
                for l in legs:
                    c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask) VALUES "
                                   "(:i, :k, :o, 0.05, 0.1)"), {"i": sid, "k": l["strike"], "o": l["opt_type"]})

        worthless(900, IST.localize(dt.datetime(2026, 11, 3, 11, 0, 3)))          # on the special day
        assert "special session" in run_paper_marks(
            eng, now=IST.localize(dt.datetime(2026, 11, 3, 11, 1)), wait_s=0)["skipped"]
        m = run_paper_marks(eng, now=IST.localize(dt.datetime(2026, 11, 4, 9, 20)), wait_s=0)
        assert m["positions"][pid]["status"] == "open" and m["positions"][pid]["marks"] == []
        assert _q(eng, "SELECT COUNT(*) FROM shadow_mark WHERE position_id = :p", p=pid)[0][0] == 0
        worthless(901, IST.localize(dt.datetime(2026, 11, 4, 11, 0, 3)))          # a normal session
        m = run_paper_marks(eng, now=IST.localize(dt.datetime(2026, 11, 4, 11, 1)), wait_s=0)
        assert m["positions"][pid]["status"] == "closed" and m["positions"][pid]["exit_reason"] == "profit_target"
