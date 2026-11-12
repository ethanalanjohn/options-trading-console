"""
S5 — Review-A medium findings (temp DBs and synthetic fixtures only).

  1. Ledger.open checks entry_ts against the candidate's decision instant and
     the tier's session rule (live: same session, at/after the decision;
     daily DERIVED-EOD: the NEXT exchange session).
  2. live_mark_from_snapshot refuses a snapshot of another expiry / symbol and
     leaves a strike the snapshot does not list absent (incomplete mark).
  3. equity_source given to the CLI / POST is recorded on experiment_run.
"""
from __future__ import annotations

import dataclasses
import datetime as dt

import pytest
import pytz
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.rules import registry
from backend.rules.ledger import Ledger, LedgerError, check_entry_timing
from backend.rules.marks import SnapshotMismatch, live_mark_from_snapshot
from backend.rules.store import register_all
from tests.test_rules_s3 import _candidate, _eval

IST = pytz.timezone("Asia/Kolkata")
SESSION = dt.date(2026, 11, 2)          # Monday
EQ = 5_000_000.0


def ist(*a):
    return IST.localize(dt.datetime(*a))


@pytest.fixture
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ra.db'}")

    @event.listens_for(eng, "connect")
    def _fk(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    import backend.rules.models  # noqa: F401
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng)()
    register_all(s)
    s.commit()
    try:
        yield s
    finally:
        s.close()


def _led(db, name="BALANCED"):
    return Ledger(db, registry.get_rule(f"IRON_CONDOR_V1_{name}", 1), "backtest", "E1",
                  initial_equity_inr=EQ, equity_source="test")


def _daily(c):
    return dataclasses.replace(c, data_tier="TIER_B_DAILY", result_label="DERIVED-EOD")


class TestEntryTiming:

    def test_live_entry_before_the_decision_is_refused(self, db):
        led = _led(db)
        ev = _eval(db, led.rv, SESSION)
        with pytest.raises(LedgerError, match="precedes the decision instant"):
            led.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 2, 9, 59, 59))
        assert led.positions() == []

    def test_live_entry_on_a_later_session_is_refused(self, db):
        led = _led(db)
        ev = _eval(db, led.rv, SESSION)
        with pytest.raises(LedgerError, match="not the decision session"):
            led.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 3, 10, 0, 30))

    def test_live_entry_at_or_after_the_decision_is_accepted(self, db):
        led = _led(db)
        ev = _eval(db, led.rv, SESSION)
        pos = led.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 2, 10, 0, 0))
        assert pos.status == "open"

    def test_daily_entry_must_be_the_next_exchange_session(self, db):
        led = _led(db)
        ev = _eval(db, led.rv, SESSION)
        c = _daily(_candidate())
        sessions = [dt.date(2026, 10, 30), SESSION, dt.date(2026, 11, 3), dt.date(2026, 11, 4), dt.date(2026, 11, 16)]
        with pytest.raises(LedgerError, match="not the next exchange session"):        # same session
            led.open(ev, c, entry_ts_ist=ist(2026, 11, 2, 15, 30), sessions=sessions)
        with pytest.raises(LedgerError, match="not the next exchange session 2026-11-03"):   # two sessions later
            led.open(ev, c, entry_ts_ist=ist(2026, 11, 4, 15, 30), sessions=sessions)
        pos = led.open(ev, c, entry_ts_ist=ist(2026, 11, 3, 15, 30), sessions=sessions)
        assert pos.entry_ts_ist.startswith("2026-11-03T15:30")

    def test_daily_next_session_follows_the_supplied_session_list(self):
        """A session list without 11-03 (e.g. an exchange holiday) makes 11-04 the next session."""
        c = _daily(_candidate())
        ev = type("Ev", (), {"id": 1, "decision_ts_ist": c.decision_ts_ist.isoformat()})()
        check_entry_timing(ev, c, ist(2026, 11, 4, 15, 30), [SESSION, dt.date(2026, 11, 4)])
        with pytest.raises(LedgerError):
            check_entry_timing(ev, c, ist(2026, 11, 3, 15, 30), [SESSION, dt.date(2026, 11, 4)])

    def test_daily_without_a_session_list_uses_feed_calendar(self):
        c = _daily(_candidate(session=dt.date(2026, 11, 6)))               # Friday
        ev = type("Ev", (), {"id": 1, "decision_ts_ist": c.decision_ts_ist.isoformat()})()
        check_entry_timing(ev, c, ist(2026, 11, 9, 15, 30), None)          # Monday
        with pytest.raises(LedgerError, match="feed.calendar"):
            check_entry_timing(ev, c, ist(2026, 11, 10, 15, 30), None)

    def test_candidate_and_evaluation_decision_instants_must_agree(self, db):
        led = _led(db)
        ev = _eval(db, led.rv, SESSION)
        c = dataclasses.replace(_candidate(), decision_ts_ist=ist(2026, 11, 2, 9, 0))
        with pytest.raises(LedgerError, match="decision instant"):
            led.open(ev, c, entry_ts_ist=ist(2026, 11, 2, 10, 0, 30))

    def test_unknown_tier_has_no_timing_rule(self):
        c = dataclasses.replace(_candidate(), data_tier="TIER_X")
        ev = type("Ev", (), {"id": 1, "decision_ts_ist": None})()
        with pytest.raises(LedgerError, match="no entry-timing rule"):
            check_entry_timing(ev, c, ist(2026, 11, 2, 10, 1), None)


class TestLiveMarkVerification:

    @pytest.fixture
    def eng(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
        Base.metadata.create_all(eng)
        with eng.begin() as c:
            for sid, exp, sym in ((1, "2026-11-17", "NIFTY"), (2, "2026-11-24", "NIFTY"), (3, "2026-11-17", "BANKNIFTY")):
                c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, status) VALUES "
                               "(:i, :u, '2026-11-02T11:00:03+05:30', :s, :e, 'ok')"),
                          {"i": sid, "u": f"u{sid}", "s": sym, "e": exp})
                for k, ot in ((25000.0, "PE"), (24800.0, "PE"), (26500.0, "CE")):      # 26700 CE not listed
                    c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask) VALUES "
                                   "(:i, :k, :o, 1.0, 1.2)"), {"i": sid, "k": k, "o": ot})
        return eng

    LEGS = {"short_put": (25000.0, "PE"), "long_put": (24800.0, "PE"), "short_call": (26500.0, "CE"),
            "long_call": (26700.0, "CE")}

    def test_matching_expiry_marks_listed_strikes_only(self, eng):
        m = live_mark_from_snapshot(eng, 1, self.LEGS, expiry=dt.date(2026, 11, 17), symbol="NIFTY")
        assert set(m.legs) == {"short_put", "long_put", "short_call"}
        assert "strikes not in this snapshot: long_call 26700CE" in m.source

    def test_other_expiry_is_refused(self, eng):
        with pytest.raises(SnapshotMismatch, match="expiry 2026-11-24"):
            live_mark_from_snapshot(eng, 2, self.LEGS, expiry="2026-11-17")

    def test_other_symbol_is_refused(self, eng):
        with pytest.raises(SnapshotMismatch, match="symbol BANKNIFTY"):
            live_mark_from_snapshot(eng, 3, self.LEGS, expiry="2026-11-17", symbol="NIFTY")

    def test_expiry_is_required(self, eng):
        with pytest.raises(TypeError):
            live_mark_from_snapshot(eng, 1, self.LEGS)


class TestEquitySourceRecorded:

    def test_cli_records_the_given_equity_source(self, tmp_path, capsys):
        from scripts.run_experiment import main
        from tests.test_s5_experiment import _bhav, _engine
        eng = _engine(tmp_path, "cli.db")
        _bhav(eng, days=[dt.date(2026, 10, 26), dt.date(2026, 10, 27)])
        src = "research equity — test"
        rc = main(["--db", str(tmp_path / "cli.db"), "--tier", "daily", "--from", "2026-10-26", "--to", "2026-10-27",
                   "--rules", "IRON_CONDOR_V1_BALANCED", "--equity", "3000000", "--equity-source", src])
        assert rc == 0
        with eng.connect() as c:
            row = c.execute(text("SELECT starting_equity_inr, equity_source FROM experiment_run")).one()
            led = c.execute(text("SELECT DISTINCT equity_source FROM shadow_ledger")).scalars().all()
        assert row == (3_000_000.0, src) and led == [src]
