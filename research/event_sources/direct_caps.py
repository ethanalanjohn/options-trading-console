"""US_CPI / US_FOMC schedule documents from DIRECT fetches of the official
schedule pages, saved verbatim in the repo under research/event_sources/:

  bls/direct/cpi_<YYYYMMDDHHMMSS>.html            https://www.bls.gov/schedule/news_release/cpi.htm
  fomc/direct/fomccalendars_<YYYYMMDDHHMMSS>.html https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm

The 14-digit stamp in the file name is the fetch instant (UTC), exactly as the
Wayback stamp names bls/caps/<prefix>_<ts>.html.  First batch: 2026-11-13
(tests/fixtures/eventcal/MANIFEST.toml fetched_at_utc; the files are byte
identical to tests/fixtures/eventcal/{bls_cpi_schedule,fomc_calendar}.html).

known_at (= published_at) is the FETCH instant.  That is the rule build_seed.py
already applies to the BLS schedule page (the Wayback capture time: "an upper
bound on the true publication time; conservative").  For FOMC the seed uses
the time on the Fed press release that announced each year's tentative schedule.
No such release is saved for 2027, so no earlier publication is claimed.  The
calendar page's "Last Update" date is not used: it is the date of the page's
latest edit, not when the 2027 dates first appeared.  A decision before the
fetch instant therefore never sees these documents or their events.

Ex-post / cross-check discipline (a mismatch aborts with SystemExit, as in
build_seed.py):
  * every file in bls/direct/ and fomc/direct/ is listed in SOURCES.sha256 with
    a matching sha256, and every listed file is present;
  * a direct capture must be later than every schedule document of its type
    already built (so "the first capture listing a date makes it known" holds);
  * BLS: every row's release time is 08:30 AM; every non-withdrawn seeded US_CPI
    event dated inside the capture's span is listed by the capture with the same
    reference month and date; a reference month the seed already holds with
    another date aborts (a reschedule needs a cited withdrawal, never an
    automatic one);
  * FOMC: for every year already seeded, the page's regularly scheduled
    meetings (notation votes / unscheduled meetings excluded, as build_seed.py
    does) equal the seeded final days; a year not yet seeded must list exactly
    the "eight regularly scheduled meetings" the page itself states.

Events: one per (reference month, date) / meeting that the seed does not
already hold.  The existing earlier-known event is never re-emitted.  The FOMC
statement time (14:00 ET on the final day) carries the same cited time_source
as every existing US_FOMC row.  Used by build_seed.py (both modes) and by
tests/test_event_sources_direct.py.  Standard library only.
"""
from __future__ import annotations

import datetime as dt
import glob
import hashlib
import os
import re

BLS_PAGE = "https://www.bls.gov/schedule/news_release/cpi.htm"
BLS_ARCH = "https://www.bls.gov/bls/news-release/cpi.htm"
CAL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FOMC_TIME_SOURCE = ("https://www.federalreserve.gov/newsevents/pressreleases/monetary20240809a.htm (policy statement "
                    "at 2 p.m. ET on the second day of each scheduled meeting)")
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
MON3 = {m[:3]: i + 1 for i, m in enumerate(MONTHS)}
DIRS = ("bls/direct/", "fomc/direct/")
HERE = os.path.dirname(os.path.abspath(__file__))


def _manifest():
    out = {}
    for line in open(os.path.join(HERE, "SOURCES.sha256"), encoding="utf-8").read().splitlines():
        if line and not line.startswith("#"):
            h, p = line.split("  ", 1)
            if p.startswith(DIRS):
                out[p] = h
    return out


def _check_files(src):
    man = _manifest()
    have = sorted(os.path.relpath(p, src).replace(os.sep, "/") for d in DIRS
                  for p in glob.glob(os.path.join(src, d, "*")) if os.path.basename(p) != ".DS_Store")
    if set(have) != set(man):
        raise SystemExit(f"direct captures: files {have} != SOURCES.sha256 entries {sorted(man)}")
    for p in have:
        h = hashlib.sha256(open(os.path.join(src, p), "rb").read()).hexdigest()
        if h != man[p]:
            raise SystemExit(f"direct captures: {p} sha256 {h} != SOURCES.sha256 {man[p]}")


def _stamp(path):
    return dt.datetime.strptime(re.search(r"_(\d{14})\.html$", path).group(1), "%Y%m%d%H%M%S")


def _utc(s, tz):
    from zoneinfo import ZoneInfo
    return dt.datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(tz)).astimezone(dt.timezone.utc)


def _latest_doc(docs, etype):
    ts = [_utc(d["published_at"], d["published_tz"]) for d in docs if d["event_type"] == etype]
    return max(ts) if ts else None


def _text(h):
    h = re.sub(r"<script.*?</script>|<style.*?</style>", " ", h, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h))


def _bls(src, docs, events, log):
    out_d, out_e = [], []
    for c in sorted(glob.glob(os.path.join(src, "bls", "direct", "cpi_*.html"))):
        t = _stamp(c)
        ts = t.strftime("%Y%m%d%H%M%S")
        rel = os.path.relpath(c, src).replace(os.sep, "/")
        last = _latest_doc(docs + out_d, "US_CPI")
        if last is not None and t.replace(tzinfo=dt.timezone.utc) <= last:
            raise SystemExit(f"{rel}: capture {t} is not later than the latest US_CPI schedule document {last}")
        h = open(c, encoding="utf-8", errors="replace").read()
        if "Schedule of Releases for the Consumer Price Index" not in _text(h):
            raise SystemExit(f"{rel}: not the BLS CPI schedule page")
        tab = {}
        for ref, rel_d, tm in re.findall(r"<td>\s*([A-Z][a-z]+ \d{4})\s*</td>\s*<td>\s*([^<]+?)\s*</td>\s*<td>\s*"
                                         r"([^<]+?)\s*</td>", h):
            m = re.match(r"([A-Z][a-z]{2})[a-z]*\.? (\d{1,2}), (\d{4})", rel_d)
            if not m:
                raise SystemExit(f"{rel}: unparsed release date {rel_d!r} for {ref}")
            if tm.strip() != "08:30 AM":
                raise SystemExit(f"{rel}: unexpected release time {tm} for {ref}")
            if ref in tab:
                raise SystemExit(f"{rel}: two rows for {ref}")
            tab[ref] = dt.date(int(m.group(3)), MON3[m.group(1)], int(m.group(2)))
        if not tab:
            raise SystemExit(f"{rel}: no schedule rows parsed")
        lo, hi = min(tab.values()), max(tab.values())
        doc_id = f"US_CPI_SCHEDULE_DIRECT_{ts}"
        live = [e for e in events + out_e if e["event_type"] == "US_CPI" and not e.get("withdrawn_at")]
        by_ref = {e["title"][len("CPI for "):]: dt.date.fromisoformat(e["event_date"]) for e in live}
        # every seeded (still scheduled) release inside the span must be on the page, unchanged
        for e in live:
            d = dt.date.fromisoformat(e["event_date"])
            ref = e["title"][len("CPI for "):]
            if lo <= d <= hi and tab.get(ref) != d:
                raise SystemExit(f"{rel}: seeded {e['title']} on {d} (doc {e['doc_id']}) is listed as "
                                 f"{tab.get(ref)} by the capture")
        new = []
        for ref, d in sorted(tab.items(), key=lambda kv: kv[1]):
            if ref in by_ref:
                if by_ref[ref] != d:
                    raise SystemExit(f"{rel}: CPI for {ref} seeded on {by_ref[ref]}, capture lists {d} "
                                     f"(a reschedule needs a cited withdrawal)")
                continue
            new.append({"event_type": "US_CPI", "event_date": d.isoformat(), "event_time": "08:30:00",
                        "event_tz": "America/New_York", "time_source": "BLS schedule table release time '08:30 AM'",
                        "doc_id": doc_id, "source_url": BLS_PAGE, "confirm_url": BLS_ARCH, "title": f"CPI for {ref}"})
        out_d.append({"doc_id": doc_id, "event_type": "US_CPI", "source_url": BLS_PAGE,
                      "published_at": t.strftime("%Y-%m-%dT%H:%M:%S"), "published_tz": "UTC",
                      "known_at_basis": f"fetch time of a direct capture of the BLS schedule page, saved verbatim as "
                                        f"research/event_sources/{rel} (sha256 in SOURCES.sha256): an upper bound on "
                                        f"the true publication time; conservative (the rule of the Wayback captures)",
                      "covers_from": lo.isoformat(), "covers_to": hi.isoformat(),
                      "title": f"BLS schedule of releases (US_CPI) as fetched directly {t.date()}"})
        out_e.extend(new)
        log("US_CPI direct", ts, "covers", lo, "..", hi, "rows", len(tab), "new events", len(new))
    return out_d, out_e


def _last_day(year, month_label, days):
    """'Jan/Feb' + '31-1' → Feb 1; 'June' + '15-16*' → Jun 16 (as build_seed.last_day)."""
    d = re.sub(r"[^\d-]", "", days.split("(")[0])
    last = int(d.split("-")[-1])
    mon = month_label.split("/")[-1]
    mnum = next(i + 1 for i, k in enumerate(MONTHS) if k.startswith(mon[:3]))
    return dt.date(year, mnum, last)


def _fomc(src, docs, events, log):
    out_d, out_e = [], []
    for c in sorted(glob.glob(os.path.join(src, "fomc", "direct", "fomccalendars_*.html"))):
        t = _stamp(c)
        ts = t.strftime("%Y%m%d%H%M%S")
        rel = os.path.relpath(c, src).replace(os.sep, "/")
        last = _latest_doc(docs + out_d, "US_FOMC")
        if last is not None and t.replace(tzinfo=dt.timezone.utc) <= last:
            raise SystemExit(f"{rel}: capture {t} is not later than the latest US_FOMC schedule document {last}")
        h = open(c, encoding="utf-8", errors="replace").read()
        txt = _text(h)
        if "The FOMC holds eight regularly scheduled meetings during the year" not in txt:
            raise SystemExit(f"{rel}: the 'eight regularly scheduled meetings' statement is missing")
        if "Each meeting date is tentative until confirmed at the meeting immediately preceding it" not in txt:
            raise SystemExit(f"{rel}: the 'tentative until confirmed' statement is missing")
        heads = [(m.start(), int(m.group(1))) for m in
                 re.finditer(r'<h4><a id="\d+">(\d{4}) FOMC Meetings</a></h4>', h)]
        held = {}
        for m in re.finditer(r'fomc-meeting__month[^>]*>\s*<strong>(.*?)</strong>.*?fomc-meeting__date[^>]*>(.*?)'
                             r'</div>', h, re.S):
            before = [p for p in heads if p[0] < m.start()]
            if not before:
                raise SystemExit(f"{rel}: meeting row before any year heading")
            yr = max(before)[1]
            held.setdefault(yr, []).append((m.group(1).strip(), re.sub(r"<[^>]+>", "", m.group(2)).strip()))
        regular = {yr: sorted(_last_day(yr, mo, dd) for mo, dd in rows if "notation" not in dd
                              and "unscheduled" not in dd) for yr, rows in held.items()}
        seeded_years = {int(d["covers_from"][:4]) for d in docs + out_d
                        if d["event_type"] == "US_FOMC" and d.get("covers_from")}
        live = [e for e in events + out_e if e["event_type"] == "US_FOMC" and not e.get("withdrawn_at")]
        checked = []
        for yr in sorted(regular):
            if yr in seeded_years:
                have = sorted(dt.date.fromisoformat(e["event_date"]) for e in live if e["event_date"][:4] == str(yr))
                if have != regular[yr]:
                    raise SystemExit(f"{rel}: FOMC {yr} calendar page {regular[yr]} != seeded {have}")
                checked.append(yr)
                continue
            if seeded_years and yr != max(seeded_years) + 1:
                raise SystemExit(f"{rel}: FOMC {yr} would leave a gap after the seeded years {sorted(seeded_years)}")
            if len(regular[yr]) != 8 or len(held[yr]) != 8:
                raise SystemExit(f"{rel}: FOMC {yr}: {len(regular[yr])} regular meetings listed, the page states eight")
            doc_id = f"FOMC_SCHEDULE_{yr}_DIRECT_{ts}"
            out_d.append({"doc_id": doc_id, "event_type": "US_FOMC", "source_url": CAL,
                          "published_at": t.strftime("%Y-%m-%dT%H:%M:%S"), "published_tz": "UTC",
                          "known_at_basis": f"fetch time of a direct capture of the FOMC calendar page, saved verbatim "
                                            f"as research/event_sources/{rel} (sha256 in SOURCES.sha256); no press "
                                            f"release announcing the {yr} schedule is saved, so no earlier "
                                            f"publication is claimed; conservative",
                          "covers_from": f"{yr}-01-01", "covers_to": f"{yr}-12-31",
                          "title": f"FOMC tentative meeting schedule for {yr} (FOMC calendar page as fetched "
                                   f"directly {t.date()}; 'each meeting date is tentative until confirmed at the "
                                   f"meeting immediately preceding it')"})
            for d in regular[yr]:
                out_e.append({"event_type": "US_FOMC", "event_date": d.isoformat(), "event_time": "14:00:00",
                              "event_tz": "America/New_York", "time_source": FOMC_TIME_SOURCE, "doc_id": doc_id,
                              "source_url": CAL, "title": "FOMC policy statement (final day of scheduled meeting)"})
            seeded_years.add(yr)
            log("US_FOMC direct", ts, yr, [d.isoformat() for d in regular[yr]])
        log("US_FOMC direct", ts, "calendar page agrees with the seeded years", checked)
    return out_d, out_e


def build(src, docs, events, log=print):
    """New (docs, events) from <src>/bls/direct and <src>/fomc/direct, given the rows already built (`docs`,
    `events`: row dicts as build_seed.py builds them / seed_io.load returns them, WITHOUT this stage's rows)."""
    if any("_DIRECT_" in d["doc_id"] for d in docs):
        raise SystemExit("direct_caps.build: the prior rows already contain direct-capture documents")
    _check_files(src)
    bd, be = _bls(src, docs, events, log)
    fd, fe = _fomc(src, docs + bd, events + be, log)
    return bd + fd, be + fe


def strip(docs, events):
    """The rows NOT produced by this stage (for re-deriving it from a committed seed)."""
    ids = {d["doc_id"] for d in docs if "_DIRECT_" in d["doc_id"]}
    return [d for d in docs if d["doc_id"] not in ids], [e for e in events if e.get("doc_id") not in ids]
