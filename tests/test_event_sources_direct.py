"""
tests/test_event_sources_direct.py — US_CPI / US_FOMC coverage into 2027 from
the 2026-11-13 direct fetches of the BLS CPI schedule page and the FOMC
calendar page (research/event_sources/{bls,fomc}/direct/, stage
research/event_sources/direct_caps.py of build_seed.py).

Pins: the saved pages are the manifest fixtures; the seed rows are reproduced
from them and regeneration is deterministic; the new documents' coverage and
events; point in time (nothing new is visible before the fetch instant); the
gate window is complete through offset 3 for the December 2026 / early January
2027 decisions that were REJECTED_EVENT_RISK before; and the deploy path
(seed_tables on a DB holding the previous seed) inserts exactly the new rows.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import pytz

from backend.rules import events as EV

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "research" / "event_sources"
FIX = ROOT / "tests" / "fixtures" / "eventcal"
IST = pytz.timezone("Asia/Kolkata")
UTC = pytz.utc

CPI_DOC = "US_CPI_SCHEDULE_DIRECT_20261113105459"
FOMC_DOC = "FOMC_SCHEDULE_2027_DIRECT_20261113105503"
CPI_KNOWN = UTC.localize(dt.datetime(2026, 11, 13, 10, 54, 59))
FOMC_KNOWN = UTC.localize(dt.datetime(2026, 11, 13, 10, 55, 3))
NEW_CPI = ["2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14",
           "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10"]
NEW_FOMC = ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-10-27",
            "2027-11-17"]
DECISION_DAYS = [dt.date(2026, 12, 8), dt.date(2026, 12, 10), dt.date(2026, 12, 15), dt.date(2026, 12, 24),
                 dt.date(2026, 12, 31), dt.date(2027, 1, 4)]


def _mod(name):
    spec = importlib.util.spec_from_file_location(name, SRC / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _ist(d: dt.date, h=15, mi=0) -> dt.datetime:
    return IST.localize(dt.datetime.combine(d, dt.time(h, mi)))


def _sessions(a=dt.date(2026, 11, 2), b=dt.date(2027, 2, 26)):
    from backend.feed.calendar import is_trading_day
    return [a + dt.timedelta(i) for i in range((b - a).days + 1) if is_trading_day(a + dt.timedelta(i))]


@pytest.fixture(scope="module")
def cal():
    return EV.EventCalendar.from_definitions()


@pytest.fixture(scope="module")
def old_cal(cal):
    """The calendar as it was before this batch (the live DB's rows, fingerprint 84c4d571995e747e)."""
    return EV.EventCalendar([d for d in cal.docs if "_DIRECT_" not in d.doc_id],
                            [e for e in cal.events if "_DIRECT_" not in (e.doc_id or "")], cal.tax)


# ── sources ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key,rel", [("bls_cpi_schedule", "bls/direct/cpi_20261113105459.html"),
                                     ("fomc_calendar", "fomc/direct/fomccalendars_20261113105503.html")])
def test_saved_pages_are_the_manifest_fixtures(key, rel):
    man = tomllib.loads((FIX / "MANIFEST.toml").read_text())[key]
    saved = (SRC / rel).read_bytes()
    assert saved == (FIX / man["file"]).read_bytes()
    assert hashlib.sha256(saved).hexdigest() == man["sha256"]
    stamp = dt.datetime.strptime(rel.rsplit("_", 1)[1][:14], "%Y%m%d%H%M%S")
    assert stamp.strftime("%Y-%m-%dT%H:%M:%SZ") == man["fetched_at_utc"]       # file name = fetch instant


def test_old_fingerprint_is_the_live_one(old_cal):
    assert old_cal.fingerprint() == {"schedule_docs": 203, "events": 363, "sha256": "84c4d571995e747e"}


# ── reproducibility ───────────────────────────────────────────────────────────

def test_seed_writer_round_trips_the_committed_seed():
    io = _mod("seed_io")
    g, docs, events = io.load(EV.SEED_FILE)
    assert io.render(docs, events, g) == EV.SEED_FILE.read_text(encoding="utf-8")


def test_direct_rows_are_reproduced_from_the_saved_pages():
    io, dc = _mod("seed_io"), _mod("direct_caps")
    _, docs, events = io.load(EV.SEED_FILE)
    prior_d, prior_e = dc.strip(docs, events)
    built_d, built_e = dc.build(str(SRC), prior_d, prior_e, log=lambda *a: None)
    assert built_d == [d for d in docs if "_DIRECT_" in d["doc_id"]]
    seeded = [e for e in events if "_DIRECT_" in (e.get("doc_id") or "")]
    key = lambda e: (e["event_type"], e["event_date"])          # noqa: E731
    assert sorted(built_e, key=key) == sorted(seeded, key=key)
    assert len(prior_d) == 203 and len(prior_e) == 363


def test_regeneration_is_deterministic(tmp_path):
    seed = EV.SEED_FILE.read_text(encoding="utf-8")
    outs = []
    src_seed = EV.SEED_FILE
    for i in range(2):
        out = tmp_path / f"seed{i}.toml"
        r = subprocess.run([sys.executable, "-I", str(SRC / "build_seed.py"), "--from-seed", str(src_seed), str(SRC),
                            str(out)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        outs.append(out.read_text(encoding="utf-8"))
        src_seed = out                                               # rebuilding its own output is a fixed point
    assert outs[0] == outs[1]
    body = lambda s: [ln for ln in s.split("\n") if not ln.startswith("generated_at = ")]   # noqa: E731
    assert body(outs[0]) == body(seed)


def test_a_contradicting_capture_aborts(tmp_path):
    """Ex-post discipline: if the page disagreed with a seeded date the stage would abort, not overwrite."""
    import shutil
    io, dc = _mod("seed_io"), _mod("direct_caps")
    _, docs, events = io.load(EV.SEED_FILE)
    prior_d, prior_e = dc.strip(docs, events)
    bad = [dict(e, event_date="2026-12-09") if e["event_type"] == "US_CPI" and e["event_date"] == "2026-12-10" else e
           for e in prior_e]
    with pytest.raises(SystemExit, match="CPI for November 2026"):
        dc.build(str(SRC), prior_d, bad, log=lambda *a: None)
    bad = [e for e in prior_e if not (e["event_type"] == "US_FOMC" and e["event_date"] == "2026-12-09")]
    with pytest.raises(SystemExit, match="FOMC 2026 calendar page"):
        dc.build(str(SRC), prior_d, bad, log=lambda *a: None)
    # a saved page that does not match SOURCES.sha256 aborts too
    t = tmp_path / "src"
    for d in ("bls/direct", "fomc/direct"):
        shutil.copytree(SRC / d, t / d)
    p = t / "bls/direct/cpi_20261113105459.html"
    p.write_bytes(p.read_bytes().replace(b"Jan. 13, 2027", b"Jan. 14, 2027"))
    with pytest.raises(SystemExit, match="sha256"):
        dc.build(str(t), prior_d, prior_e, log=lambda *a: None)


# ── the new rows ──────────────────────────────────────────────────────────────

def test_new_docs_cover_into_2027(cal):
    by = {d.doc_id: d for d in cal.docs}
    c, f = by[CPI_DOC], by[FOMC_DOC]
    assert (c.event_type, c.covers_from, c.covers_to, c.published_at) == \
        ("US_CPI", dt.date(2026, 11, 10), dt.date(2027, 12, 10), CPI_KNOWN)
    assert (f.event_type, f.covers_from, f.covers_to, f.published_at) == \
        ("US_FOMC", dt.date(2027, 1, 1), dt.date(2027, 12, 31), FOMC_KNOWN)
    assert c.source_url == "https://www.bls.gov/schedule/news_release/cpi.htm"
    assert f.source_url == "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
    assert "fetch time of a direct capture" in c.known_at_basis and "fetch time of a direct capture" in f.known_at_basis
    for t, to in (("US_CPI", dt.date(2027, 12, 10)), ("US_FOMC", dt.date(2027, 12, 31))):
        assert max(d.covers_to for d in cal.docs if d.event_type == t and d.covers_to) == to


def test_new_events_and_times(cal):
    et = pytz.timezone("America/New_York")
    cpi = [e for e in cal.events if e.doc_id == CPI_DOC]
    fomc = [e for e in cal.events if e.doc_id == FOMC_DOC]
    assert [e.event_date.isoformat() for e in cpi] == NEW_CPI
    assert [e.event_date.isoformat() for e in fomc] == NEW_FOMC
    assert all(e.known_at == CPI_KNOWN and e.withdrawn_at is None for e in cpi)
    assert all(e.known_at == FOMC_KNOWN and e.withdrawn_at is None for e in fomc)
    assert all(e.event_ts.astimezone(et).time() == dt.time(8, 30) for e in cpi)
    assert all(e.event_ts.astimezone(et).time() == dt.time(14, 0) for e in fomc)
    assert cpi[0].title == "CPI for December 2026" and cpi[-1].title == "CPI for November 2027"
    # the Nov / Dec 2026 releases stay the earlier-known Wayback rows (not re-emitted)
    dec = [e for e in cal.events if e.event_type == "US_CPI" and e.event_date == dt.date(2026, 12, 10)]
    assert len(dec) == 1 and dec[0].doc_id == "US_CPI_SCHEDULE_WAYBACK_20260207070202"
    t = {(r["event_type"], r["year"]): r["coverage"] for r in cal.coverage_table([2026, 2027])}
    assert t[("US_FOMC", 2027)] == "complete" and t[("US_CPI", 2027)] == "partial"   # CPI: through 10 Dec 2027


# ── point in time ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("as_of", [_ist(dt.date(2026, 11, 12)), _ist(dt.date(2026, 11, 13)),
                                   CPI_KNOWN - dt.timedelta(seconds=1)])
def test_invisible_before_known_at(cal, old_cal, as_of):
    assert not cal.covered("US_CPI", dt.date(2026, 12, 11), as_of)
    assert not cal.covered("US_FOMC", dt.date(2027, 1, 1), as_of)
    assert cal.known_events(as_of) == old_cal.known_events(as_of)
    ss = _sessions()
    if as_of.astimezone(IST).date() in ss:
        assert cal.window(as_of, ss, 30) == old_cal.window(as_of, ss, 30)


def test_decision_before_known_at_sees_no_new_coverage(cal):
    w = cal.window(_ist(dt.date(2026, 11, 12)), _sessions(), 30)
    assert "US_CPI uncovered 2026-12-11" in w.reason
    assert not any(x["event_date"] >= "2027-01-01" for x in w.events_in_window)
    # one second after the CPI fetch the CPI gap closes, the FOMC document 4 s later
    assert cal.covered("US_CPI", dt.date(2026, 12, 11), CPI_KNOWN)
    assert not cal.covered("US_FOMC", dt.date(2027, 1, 1), CPI_KNOWN)
    assert cal.covered("US_FOMC", dt.date(2027, 1, 1), FOMC_KNOWN)


# ── gate coverage on the dates that were rejected ────────────────────────────

@pytest.mark.parametrize("day", DECISION_DAYS)
def test_window_complete_through_offset_3(cal, old_cal, day):
    ss = _sessions()
    assert day in ss
    wi = cal.window_input(_ist(day), ss, 3)
    assert wi.calendar_available and wi.covered_through_offset == 3 and wi.unavailable_reason is None
    before = old_cal.window_input(_ist(day), ss, 3)
    assert before.covered_through_offset < 3 and "incomplete" in before.unavailable_reason


def test_deploy_path_inserts_only_the_new_rows(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.db.models import Base
    eng = create_engine(f"sqlite:///{tmp_path / 'e.db'}")
    Base.metadata.create_all(eng, tables=[EV.EventCalendarV1Row.__table__, EV.EventScheduleDocRow.__table__])
    docs, events = EV.load_seed()
    S = sessionmaker(bind=eng)
    with S() as s:
        EV.seed_tables(s, [d for d in docs if "_DIRECT_" not in d.doc_id],
                       [e for e in events if "_DIRECT_" not in (e.doc_id or "")])
        s.commit()
        assert EV.calendar_from_db(s).fingerprint()["sha256"] == "84c4d571995e747e"
        before = {r.doc_id: (r.covers_from, r.covers_to, r.published_at) for r in s.query(EV.EventScheduleDocRow)}
        assert EV.seed_tables(s) == {"docs_inserted": 2, "events_inserted": 20}
        s.commit()
        after = {r.doc_id: (r.covers_from, r.covers_to, r.published_at) for r in s.query(EV.EventScheduleDocRow)}
        assert {k: after[k] for k in before} == before
        assert after[CPI_DOC] == ("2026-11-10", "2027-12-10", "2026-11-13T10:54:59+00:00")
        assert after[FOMC_DOC] == ("2027-01-01", "2027-12-31", "2026-11-13T10:55:03+00:00")
        assert EV.seed_tables(s) == {"docs_inserted": 0, "events_inserted": 0}
        db_cal = EV.calendar_from_db(s)
    ref = EV.EventCalendar.from_definitions()
    assert db_cal.fingerprint() == ref.fingerprint()
    ss = _sessions()
    for day in DECISION_DAYS + [dt.date(2026, 11, 12)]:
        assert db_cal.window(_ist(day), ss, 3) == ref.window(_ist(day), ss, 3)


def test_fingerprint_moves_with_the_batch(cal, old_cal):
    new, old = cal.fingerprint(), old_cal.fingerprint()
    assert (new["schedule_docs"], new["events"]) == (old["schedule_docs"] + 2, old["events"] + 20)
    assert new["sha256"] != old["sha256"]
