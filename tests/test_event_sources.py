"""
tests/test_event_sources.py — the saved sources behind the NO-EVENT-DUE seed
documents and the Muhurat special sessions are in the repo
(research/event_sources/), match their recorded sha256, and still reproduce
what the seed / the label code says; and the experiment provenance tells a
calendar with the NO-EVENT-DUE documents apart from one without them.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import re
import tomllib
from pathlib import Path

import pytest

from backend.forecast import stress_labels as SL
from backend.rules import events as EV

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "research" / "event_sources"


def _manifest() -> dict[str, str]:
    out = {}
    for line in (SRC / "SOURCES.sha256").read_text().splitlines():
        if line and not line.startswith("#"):
            h, p = line.split("  ", 1)
            out[p] = h
    return out


def _nodue():
    spec = importlib.util.spec_from_file_location("nodue_docs", SRC / "nodue_docs.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_repo_sources_match_the_manifest():
    man = _manifest()
    files = sorted(str(p.relative_to(SRC)) for d in ("nodue", "muhurat", "bls/direct", "fomc/direct")
                   for p in (SRC / d).rglob("*") if p.is_file() and p.name != ".DS_Store")
    assert files, "saved sources missing from research/event_sources/"
    for f in files:
        assert f in man, f"{f} not listed in SOURCES.sha256"
        assert hashlib.sha256((SRC / f).read_bytes()).hexdigest() == man[f], f
    assert {p for p in man if p.startswith(("nodue/", "muhurat/", "bls/direct/", "fomc/direct/"))} == set(files)


def test_no_event_due_rows_are_reproduced_from_the_saved_pages():
    built = {d["doc_id"]: d for d in _nodue().build(str(SRC / "nodue"), log=lambda *a: None)}
    with open(EV.SEED_FILE, "rb") as fh:
        seed = {d["doc_id"]: d for d in tomllib.load(fh)["schedule_docs"] if d["title"].startswith("NO-EVENT-DUE")}
    assert set(built) == set(seed) and len(seed) == 9
    for k, d in built.items():
        assert d == seed[k], k


def test_budget_basis_does_not_overstate_art_112():
    docs, _ = EV.load_seed()
    ub = [d for d in docs if d.event_type == "UNION_BUDGET" and d.title.startswith("NO-EVENT-DUE")]
    assert len(ub) == 7
    for d in ub:
        assert "one annual financial statement" not in d.known_at_basis
        assert "rests on the 1-February convention since 2017" in d.known_at_basis
        assert "'in respect of every financial year'" in d.known_at_basis
    tax = (EV.DEFINITIONS / "events.toml").read_text()
    assert "(art. 112(1); 1-February convention since 2017)" not in tax


def test_missing_phrase_aborts_the_build(tmp_path):
    import shutil
    nd = tmp_path / "nodue"
    shutil.copytree(SRC / "nodue", nd)
    p = nd / "coi_2020_legis.txt"
    p.write_text(p.read_text().replace("in respect of every financial year", "in respect of a financial year"))
    with pytest.raises(SystemExit, match="art. 112"):
        _nodue().build(str(nd), log=lambda *a: None)


_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]


@pytest.mark.parametrize("day", sorted(SL.MUHURAT_SESSIONS))
def test_each_muhurat_session_is_backed_by_a_saved_nse_circular(day):
    info = SL.MUHURAT_SESSIONS[day]
    name = info["url"].rsplit("/", 1)[-1]
    assert (SRC / "muhurat" / name).is_file()
    txt = re.sub(r"\s+", " ", (SRC / "muhurat" / name.replace(".pdf", ".txt")).read_text())
    when = f"{day.strftime('%A')}, {_MONTHS[day.month - 1]} {day.day:02d}, {day.year}"
    assert re.search(rf"held on {when},? on account of Muhurat trading on Diwali", txt), (day, txt[:300])
    assert info["circular"].split(" ")[0] in txt.replace("Download Ref No: ", "")


# ── calendar provenance (experiment cal_source) ───────────────────────────────

def test_fingerprint_changes_when_only_schedule_docs_are_added():
    docs, events = EV.load_seed()
    tax = EV.load_taxonomy()
    full = EV.EventCalendar(docs, events, tax).fingerprint()
    old = EV.EventCalendar([d for d in docs if not d.title.startswith("NO-EVENT-DUE")], events, tax).fingerprint()
    assert full["events"] == old["events"]                       # the deploy adds 0 events ...
    assert full["schedule_docs"] == old["schedule_docs"] + 9     # ... and 9 schedule docs
    assert full["sha256"] != old["sha256"]
    # order-independent and blind to citation text
    import dataclasses
    re_ = EV.EventCalendar(list(reversed(docs)), list(reversed(events)), tax).fingerprint()
    retitled = EV.EventCalendar([dataclasses.replace(d, title=d.title + "x") for d in docs], events, tax).fingerprint()
    assert re_ == full == retitled
    shifted = [dataclasses.replace(d, covers_to=d.covers_to + dt.timedelta(days=1)) if d.covers_to else d
               for d in docs[:1]] + docs[1:]
    assert EV.EventCalendar(shifted, events, tax).fingerprint()["sha256"] != full["sha256"]


def test_experiment_cal_source_records_docs_and_digest(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.db.models import Base
    from backend.rules import experiment as X

    class P(X._GateInputsMixin):
        symbol = "NIFTY"

    eng = create_engine(f"sqlite:///{tmp_path / 'e.db'}")
    from backend.forecast.registry import ForecastModelRow
    Base.metadata.create_all(eng, tables=[EV.EventCalendarV1Row.__table__, EV.EventScheduleDocRow.__table__,
                                          ForecastModelRow.__table__])
    from sqlalchemy import text
    with eng.begin() as cx:                                          # empty fixture table for the RV bars
        cx.execute(text("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, "
                        "close REAL)"))
    docs, events = EV.load_seed()
    old = [d for d in docs if not d.title.startswith("NO-EVENT-DUE")]
    S = sessionmaker(bind=eng)
    srcs = []
    with S() as s:
        p = P()
        p._init_gate_inputs(eng, s)
        srcs.append(p.cal_source)                                   # empty table: toml fallback
        EV.seed_tables(s, old, events)
        s.commit()
        p = P()
        p._init_gate_inputs(eng, s)
        srcs.append(p.cal_source)
        EV.seed_tables(s)
        s.commit()
        p = P()
        p._init_gate_inputs(eng, s)
        srcs.append(p.cal_source)
        assert p.forecaster_versions()["event_calendar"] == p.cal_source
    assert f"event_calendar_seed.toml sha256 {EV.seed_file_sha256()}" in srcs[0]
    assert f"{len(events)} events, {len(old)} schedule docs" in srcs[1]
    assert f"{len(events)} events, {len(docs)} schedule docs" in srcs[2]
    assert len(set(srcs)) == 3
    assert srcs[2].split("calendar sha256 ")[1][:16] == srcs[0].split("calendar sha256 ")[1][:16]
