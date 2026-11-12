"""D2 — Indian event types in the cited event calendar seed (IN_CPI, UNION_BUDGET, IN_ELECTION_RESULT).

Checks the generated seed (definitions/event_calendar_seed.toml) only; no network, no DB beyond tmp.
"""
import collections
import datetime as dt

import pytest
import pytz

from backend.rules import events as EV

IST = pytz.timezone("Asia/Kolkata")


def _ist(y, m, d, h=10, mi=0):
    return IST.localize(dt.datetime(y, m, d, h, mi))


@pytest.fixture(scope="module")
def cal():
    return EV.EventCalendar.from_definitions()


def _of(cal, t):
    return [e for e in cal.events if e.event_type == t], [d for d in cal.docs if d.event_type == t]


def test_every_new_row_is_cited_and_point_in_time(cal):
    for t in ("IN_CPI", "UNION_BUDGET", "IN_ELECTION_RESULT"):
        evs, docs = _of(cal, t)
        assert docs and evs
        assert all(d.source_url.startswith("https://") and d.published_at.tzinfo for d in docs)
        assert all(e.source_url.startswith("https://") for e in evs)
        if t != "UNION_BUDGET":       # the pre-D2 2025 budget row is an ex-post record without known_at (kept)
            assert all(e.known_at is not None and e.doc_id for e in evs)


def test_in_cpi_complete_one_release_per_month_on_weekdays(cal):
    t = {(r["event_type"], r["year"]): r for r in cal.coverage_table(range(2021, 2027))}
    assert all(t[("IN_CPI", y)]["coverage"] == "complete" for y in range(2021, 2027))
    evs, _ = _of(cal, "IN_CPI")
    live = [e for e in evs if e.withdrawn_at is None]
    per_month = collections.Counter((e.event_date.year, e.event_date.month) for e in live)
    assert all(per_month[(y, m)] == 1 for y in range(2021, 2027) for m in range(1, 13))
    assert all(e.event_date.weekday() < 5 for e in evs)


def test_in_cpi_release_time_switch_cited(cal):
    evs, _ = _of(cal, "IN_CPI")
    for e in evs:
        local = e.event_ts.astimezone(IST)
        want = dt.time(16, 0) if e.event_date >= dt.date(2024, 11, 12) else dt.time(17, 30)
        assert local.time() == want and "PRID=2070932" in e.time_source


def test_in_cpi_revision_is_point_in_time(cal):
    """May 2025: the PSD 12-month calendar of 1 Jun 2024 listed 12 May; the FY 2025-26 ARC lists 13 May."""
    evs, _ = _of(cal, "IN_CPI")
    old = next(e for e in evs if e.event_date == dt.date(2025, 5, 12))
    new = next(e for e in evs if e.event_date == dt.date(2025, 5, 13))
    assert old.known_by(_ist(2024, 6, 3)) and not new.known_by(_ist(2024, 6, 3))
    assert not old.known_by(_ist(2025, 3, 3)) and new.known_by(_ist(2025, 3, 3))


def test_in_cpi_after_close_release_hits_the_next_session(cal):
    """A CPI release at 17:30 IST on session D-1 must count at offset 0 of D (not be lost on D-1)."""
    ss = [dt.date(2023, 6, d) for d in (9, 12, 13, 14, 15, 16)]
    w = cal.window(_ist(2023, 6, 13), ss, 3)                 # CPI scheduled 12 Jun 2023 (Mon) 17:30 IST
    hits = [x for x in w.events_in_window if x["event_type"] == "IN_CPI"]
    assert hits and hits[0]["event_date"] == "2023-06-12" and hits[0]["offset"] == 0


def test_union_budget_and_election_coverage_states(cal):
    """With the cited NO-EVENT-DUE documents (user decision (b), 2026-11-12; static table, ignores known_at):
    2024 stays partial for both types (interim budget -> full budget date not determinable until July;
    general election due but not yet scheduled 16 Dec 2023 .. 15 Mar 2024); 2023 is partial for the election
    (the earliest notification date of the 17th Lok Sabha's successor was 16 Dec 2023)."""
    t = {(r["event_type"], r["year"]): r["coverage"] for r in cal.coverage_table(range(2021, 2027))}
    assert all(t[("UNION_BUDGET", y)] == "complete" for y in (2021, 2022, 2023, 2025, 2026))
    assert t[("UNION_BUDGET", 2024)] == "partial"
    assert all(t[("IN_ELECTION_RESULT", y)] == "complete" for y in (2021, 2022, 2025, 2026))
    assert t[("IN_ELECTION_RESULT", 2023)] == "partial" and t[("IN_ELECTION_RESULT", 2024)] == "partial"


def test_no_event_due_docs_are_cited_and_add_no_events(cal):
    nd = [d for d in cal.docs if d.title.startswith("NO-EVENT-DUE")]
    assert {d.doc_id for d in nd} == {
        "IN_ELECTION_LS17_TERM_PIB1573018", "IN_ELECTION_LS18_TERM_PIB2024630",
        "UNION_BUDGET_2020_DONE_PIB1601475", "UNION_BUDGET_2021_DONE_PIB1693907", "UNION_BUDGET_2022_DONE_PIB1794167",
        "UNION_BUDGET_2023_DONE_PIB1895315", "UNION_BUDGET_2024_DONE_PIB2035563", "UNION_BUDGET_2025_DONE_PIB2098352",
        "UNION_BUDGET_2026_DONE_PIB2221458"}
    for d in nd:
        assert d.source_url.startswith("https://www.pib.gov.in/") and "user decision (b)" in d.known_at_basis
        assert not any(e.doc_id == d.doc_id for e in cal.events)          # coverage only, never an event
    # no document follows the 2024 INTERIM budget (the full budget's date was not determinable)
    assert not any(d.covers_from and dt.date(2024, 2, 10) <= d.covers_from <= dt.date(2024, 7, 5)
                   for d in cal.docs if d.event_type == "UNION_BUDGET")


def test_no_event_due_coverage_is_point_in_time(cal):
    # 18th Lok Sabha: the term document is known from its PIB posting (12 Jun 2024 13:42 IST), not before
    day = dt.date(2026, 11, 12)
    assert not cal.covered("IN_ELECTION_RESULT", dt.date(2024, 6, 10), _ist(2024, 6, 11))
    assert cal.covered("IN_ELECTION_RESULT", dt.date(2024, 6, 10), _ist(2024, 6, 12, 14))
    assert not cal.covered("IN_ELECTION_RESULT", dt.date(2024, 6, 20), _ist(2024, 6, 12, 13, 30))
    assert cal.covered("IN_ELECTION_RESULT", day, _ist(2026, 11, 12, 15))
    assert cal.covered("IN_ELECTION_RESULT", dt.date(2028, 12, 22), _ist(2026, 11, 12, 15))
    assert not cal.covered("IN_ELECTION_RESULT", dt.date(2028, 12, 23), _ist(2026, 11, 12, 15))
    # 17th Lok Sabha: known from 31 May 2019 20:39 IST; ends the day before the earliest notification date
    assert cal.covered("IN_ELECTION_RESULT", dt.date(2021, 3, 1), _ist(2021, 3, 1))
    assert cal.covered("IN_ELECTION_RESULT", dt.date(2023, 12, 15), _ist(2023, 12, 1))
    assert not cal.covered("IN_ELECTION_RESULT", dt.date(2023, 12, 16), _ist(2023, 12, 1))
    assert not cal.covered("IN_ELECTION_RESULT", dt.date(2024, 1, 15), _ist(2024, 1, 15))
    # Union Budget 2026-27: no budget due 2 Feb 2026 .. 31 Jan 2027, known from 1 Feb 2026 13:14 IST
    assert not cal.covered("UNION_BUDGET", dt.date(2026, 11, 12), _ist(2026, 2, 1, 13))
    assert cal.covered("UNION_BUDGET", dt.date(2026, 11, 12), _ist(2026, 2, 1, 13, 30))
    assert cal.covered("UNION_BUDGET", dt.date(2027, 1, 31), _ist(2026, 11, 12, 15))
    assert not cal.covered("UNION_BUDGET", dt.date(2027, 2, 1), _ist(2026, 11, 12, 15))
    # a backtest date before the July 2024 budget was presented: the post-budget document is not yet usable
    assert not cal.covered("UNION_BUDGET", dt.date(2024, 9, 2), _ist(2024, 7, 22))
    assert cal.covered("UNION_BUDGET", dt.date(2024, 9, 2), _ist(2024, 9, 2))
    assert not cal.covered("UNION_BUDGET", dt.date(2024, 4, 15), _ist(2024, 4, 15))   # after the interim budget


def test_live_window_2026_11_12_is_complete_for_indian_types(cal):
    """The paper job (v3, 15:00 IST, max event window 3 sessions): the two types that were uncovered on
    2026-11-12 are now complete through offset 3."""
    from backend.feed.calendar import is_trading_day
    ss, d = [], dt.date(2026, 11, 1)
    while len(ss) < 20:
        if is_trading_day(d):
            ss.append(d)
        d += dt.timedelta(days=1)
    for day in (dt.date(2026, 11, 12), dt.date(2026, 11, 13)):
        w = cal.window(IST.localize(dt.datetime.combine(day, dt.time(15, 0))), ss, 3)
        assert "UNION_BUDGET" not in w.uncovered and "IN_ELECTION_RESULT" not in w.uncovered, w.reason


def test_budget_announcement_known_only_after_posting(cal):
    evs, _ = _of(cal, "UNION_BUDGET")
    jul = next(e for e in evs if e.event_date == dt.date(2024, 7, 23))
    assert not jul.known_by(_ist(2024, 7, 5)) and jul.known_by(_ist(2024, 7, 8))
    assert not cal.covered("UNION_BUDGET", dt.date(2024, 7, 23), _ist(2024, 7, 5))
    assert cal.covered("UNION_BUDGET", dt.date(2024, 7, 23), _ist(2024, 7, 8))
    assert not cal.covered("UNION_BUDGET", dt.date(2024, 8, 13), _ist(2024, 7, 8))    # after the announced session


def test_general_election_2024(cal):
    evs, docs = _of(cal, "IN_ELECTION_RESULT")
    assert [e.event_date for e in evs] == [dt.date(2024, 6, 4)]
    assert not evs[0].known_by(_ist(2024, 3, 16, 10)) and evs[0].known_by(_ist(2024, 3, 18))
    ge = next(d for d in docs if d.doc_id == "IN_ELECTION_GE2024_PIB2015237")
    assert ge.covers_from == dt.date(2024, 3, 16) and ge.covers_to == dt.date(2024, 6, 6)


def test_seeding_an_existing_db_adds_only_the_no_event_due_docs(tmp_path):
    """Deploy path: the live DB already holds the earlier seed; seed_tables adds the 9 new documents only
    (additive, never updates a row) and is idempotent."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.db.models import Base
    eng = create_engine(f"sqlite:///{tmp_path / 'e.db'}")
    Base.metadata.create_all(eng, tables=[EV.EventCalendarV1Row.__table__, EV.EventScheduleDocRow.__table__])
    docs, events = EV.load_seed()
    old = [d for d in docs if not d.title.startswith("NO-EVENT-DUE")]
    S = sessionmaker(bind=eng)
    with S() as s:
        EV.seed_tables(s, old, events)
        s.commit()
        before = {r.doc_id: (r.covers_from, r.covers_to, r.published_at) for r in s.query(EV.EventScheduleDocRow)}
        assert EV.seed_tables(s) == {"docs_inserted": 9, "events_inserted": 0}
        s.commit()
        after = {r.doc_id: (r.covers_from, r.covers_to, r.published_at) for r in s.query(EV.EventScheduleDocRow)}
        assert {k: after[k] for k in before} == before                    # existing rows untouched
        assert EV.seed_tables(s) == {"docs_inserted": 0, "events_inserted": 0}
        cal = EV.calendar_from_db(s)
    ref = EV.EventCalendar.from_definitions()
    d = IST.localize(dt.datetime(2026, 11, 12, 15))
    ss = [dt.date(2026, 11, x) for x in (11, 12, 13, 16, 17, 18)]
    assert cal.window(d, ss, 3) == ref.window(d, ss, 3)
    assert cal.window(d, ss, 3).covered_through_offset == 3
