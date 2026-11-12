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


def test_union_budget_and_election_stay_incomplete(cal):
    t = {(r["event_type"], r["year"]): r["coverage"] for r in cal.coverage_table(range(2021, 2027))}
    assert all(t[("UNION_BUDGET", y)] == "partial" for y in range(2021, 2027))
    assert t[("IN_ELECTION_RESULT", 2024)] == "partial"
    assert all(t[("IN_ELECTION_RESULT", y)] == "missing" for y in (2021, 2022, 2023, 2025, 2026))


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
    assert docs[0].covers_from == dt.date(2024, 3, 16) and docs[0].covers_to == dt.date(2024, 6, 6)
