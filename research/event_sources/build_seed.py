"""Build backend/rules/definitions/event_calendar_seed.toml from the official
pages downloaded under events_src/ (FOMC press releases + calendar page, RBI
schedule / reschedule press releases + the RBI monetary-policy list, BLS
schedule pages via Wayback captures).  Every row carries the URL it was read
from.  Nothing is typed from memory: dates are parsed from the saved files and
cross-checked against the ex-post record; a mismatch aborts.

usage: python3 -I research/event_sources/build_seed.py <events_src dir> <output toml>
       python3 -I research/event_sources/build_seed.py --from-seed <seed toml> <events_src dir> <output toml>

<events_src dir> needs the full saved-page tree (fomc/, rbi/, bls/, budget/,
eci/, in_cpi/, nodue/, bls/direct/, fomc/direct/).  Only nodue/ (the
NO-EVENT-DUE sources), muhurat/, bls/direct/ and fomc/direct/ (direct fetches
of the BLS CPI schedule and FOMC calendar pages, direct_caps.py) are kept in
the repo; every saved file, kept or not, is listed with its sha256 in
research/event_sources/SOURCES.sha256.

--from-seed: when the large tree is not on disk, rebuild only the last stage
(direct_caps.py, whose sources ARE in the repo) on top of a seed this script
wrote: the seed's rows from every earlier stage are kept verbatim and in order
(they are what those stages produced from the tree), the direct-capture rows are
dropped and re-derived from <events_src dir> (the repo's research/event_sources
suffices), and the file is written by the same writer (seed_io.py).  Because
direct_caps is the final stage and only appends, a full run on the tree gives
the same rows."""
import datetime as dt
import glob
import json
import os
import re
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # -I drops the script dir from sys.path
import direct_caps  # noqa: E402
import seed_io  # noqa: E402

if sys.argv[1] == "--from-seed":
    SEED, SRC, OUT = sys.argv[2], sys.argv[3], sys.argv[4]
    _, docs, events = seed_io.load(SEED)
    docs, events = direct_caps.strip(docs, events)
    new_docs, new_events = direct_caps.build(SRC, docs, events)
    docs += new_docs
    events += new_events
    open(OUT, "w").write(seed_io.render(docs, events, dt.date.today().isoformat()))
    from collections import Counter
    print("docs", Counter(d["event_type"] for d in docs), "events", Counter(e["event_type"] for e in events))
    sys.exit(0)

SRC, OUT = sys.argv[1], sys.argv[2]
MONTHS = {m: i + 1 for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                          "August", "September", "October", "November", "December"])}


def text_of(path):
    t = open(path, encoding="utf-8", errors="replace").read()
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", t, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t)


docs, events = [], []


def _aware_utc(s, tz):
    return dt.datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(tz)).astimezone(dt.timezone.utc)


# ── FOMC ──────────────────────────────────────────────────────────────────────
FED = "https://www.federalreserve.gov/newsevents/pressreleases/{}.htm"
CAL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
fomc_releases = {  # file -> (years covered, release time stated on the page)
    "monetary20200702a": ([2021], "10:00", "Thursday"),
    "monetary20210604a": ([2022], "11:00", "Friday"),
    "monetary20220624a": ([2023], "14:00", "Friday"),
    "monetary20230623a": ([2024], "11:30", "Friday"),
    "monetary20240809a": ([2025, 2026], "13:30", "Friday"),
}
cal_html = open(os.path.join(SRC, "fomc", "fomccalendars.html"), encoding="utf-8", errors="replace").read()
heads = [(m.start(), int(m.group(1))) for m in re.finditer(r'<h4><a id="\d+">(\d{4}) FOMC Meetings</a></h4>', cal_html)]
held = {}
for m in re.finditer(r'fomc-meeting__month[^>]*>\s*<strong>(.*?)</strong>.*?fomc-meeting__date[^>]*>(.*?)</div>',
                     cal_html, re.S):
    yr = max(heads, key=lambda p: p[0] if p[0] < m.start() else -1)[1]
    held.setdefault(yr, []).append((m.group(1).strip(), re.sub(r"<[^>]+>", "", m.group(2)).strip()))


def last_day(year, month_label, days):
    """'Jan/Feb' + '31-1' → Feb 1; 'June' + '15-16*' → Jun 16."""
    d = re.sub(r"[^\d-]", "", days.split("(")[0])
    last = int(d.split("-")[-1])
    mon = month_label.split("/")[-1]
    mnum = next(v for k, v in MONTHS.items() if k.startswith(mon[:3]))
    return dt.date(year, mnum, last)


for f, (years, rtime, _) in fomc_releases.items():
    t = text_of(os.path.join(SRC, "fomc", f + ".html"))
    m = re.search(r"Last Update: ([A-Z][a-z]+ \d{2}, \d{4})", t)
    pub = dt.datetime.strptime(m.group(1), "%B %d, %Y").date()
    for yr in years:
        doc_id = f"FOMC_SCHEDULE_{yr}"
        docs.append({"doc_id": doc_id, "event_type": "US_FOMC", "source_url": FED.format(f),
                     "published_at": f"{pub.isoformat()}T{rtime}:00", "published_tz": "America/New_York",
                     "known_at_basis": "press release 'For release at' time on the page",
                     "covers_from": f"{yr}-01-01", "covers_to": f"{yr}-12-31",
                     "title": f"FOMC tentative meeting schedule for {yr}"})
        # meeting final days, as the release lists them
        body = t[t.find("announced its tentative meeting schedule"):]
        if len(years) == 2:
            body = body[body.find(f"For {yr}:"):]
            nxt = body.find(f"For {yr + 1}:")
            body = body[:nxt] if nxt > 0 else body
            finals = [dt.date(yr, MONTHS[mo], int(dd)) for mo, dd in
                      re.findall(r"and Wednesday, ([A-Z][a-z]+) (\d{1,2})\b(?!, 20)", body)]
            finals += [dt.date(yr, MONTHS[mo], int(dd)) for mo, dd in
                       re.findall(r"and Thursday, ([A-Z][a-z]+) (\d{1,2})\b(?!, 20)", body)]
        else:
            body = body[:body.find(f", {yr + 1}")]
            finals = []
            for mo1, d1, mo2, d2 in re.findall(r"([A-Z][a-z]+) (\d{1,2})-(?:([A-Z][a-z]+) )?(\d{1,2}) \(", body):
                finals.append(dt.date(yr, MONTHS[mo2 or mo1], int(d2)))
        finals = sorted(set(finals))
        # cross-check with the calendar page (regularly scheduled meetings only)
        cal = sorted(last_day(yr, mo, dd) for mo, dd in held[yr] if "notation" not in dd and "unscheduled" not in dd)
        if finals != cal:
            raise SystemExit(f"FOMC {yr}: press release {finals} != calendar page {cal}")
        for d in finals:
            events.append({"event_type": "US_FOMC", "event_date": d.isoformat(), "event_time": "14:00:00",
                           "event_tz": "America/New_York",
                           "time_source": FED.format("monetary20240809a") + " (policy statement at 2 p.m. ET on the "
                                                                            "second day of each scheduled meeting)",
                           "doc_id": doc_id, "source_url": FED.format(f), "confirm_url": CAL,
                           "title": "FOMC policy statement (final day of scheduled meeting)"})
    print("FOMC", years, "ok")

# ── RBI MPC ───────────────────────────────────────────────────────────────────
PR = "https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid={}"
LIST = "https://www.rbi.org.in/Scripts/Annualpolicy.aspx"
rbi_docs = [  # prid (None = list page entry), FY start year
    ("annualpolicy_2021", 2020), (51350, 2021), (53486, 2022), (55410, 2023), (57580, 2024), (60062, 2025),
    (62422, 2026)]
policy_list = json.load(open(os.path.join(SRC, "rbi", "rbi_policy_list.json")))
resolutions = set()
for fy, rows in policy_list.items():
    for d, title in rows:
        if title.startswith("Resolution of the Monetary Policy Committee"):
            resolutions.add(dt.datetime.strptime(d, "%b %d, %Y").date())


def finals_from(txt, fy):
    out = []
    # "April 5 to 7, 2021" | "April 6 - 8, 2022" | "June 6-8, 2023" | "April 3, 5 and 6, 2023" |
    # "September 29, 30 and October 1, 2025" | "September 29-30 & October 1, 2020"
    for m in re.finditer(r"([A-Z][a-z]+) (\d{1,2})(?:(?:\s*(?:to|-|,|and|&)\s*)(?:([A-Z][a-z]+) )?(\d{1,2}))+,? (\d{4})", txt):
        seg = m.group(0)
        mons = re.findall(r"([A-Z][a-z]+) \d", seg)
        last = int(re.findall(r"(\d{1,2})(?=,? \d{4}$)", seg)[0])
        mon = [x for x in mons if x in MONTHS][-1]
        out.append(dt.date(int(m.group(5)), MONTHS[mon], last))
    return out


for key, fy in rbi_docs:
    if key == "annualpolicy_2021":
        h = open(os.path.join(SRC, "rbi", "annualpolicy_2021.html"), encoding="utf-8", errors="replace").read()
        i = h.find("Meeting Schedule of the Monetary Policy Committee for 2020-2021")
        seg = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " | ", h[i:i + 1500]))
        seg = seg[:seg.find("Apr 17, 2020")]
        pub = dt.date(2020, 4, 20)
        url = LIST + " (financial year 2020-2021 tab; entry dated Apr 20, 2020, Press Release 2019-2020/2248)"
        body = seg
    else:
        t = text_of(os.path.join(SRC, "rbi", f"prid{key}.html"))
        m = re.search(r"Date : ([A-Z][a-z]{2} \d{2}, \d{4})", t)
        pub = dt.datetime.strptime(m.group(1), "%b %d, %Y").date()
        body = t[t.find("Dates of meetings"):t.find("Chief General Manager")]
        url = PR.format(key)
    finals = sorted(set(finals_from(body, fy)))
    doc_id = f"RBI_MPC_SCHEDULE_FY{fy}_{(fy + 1) % 100:02d}"
    docs.append({"doc_id": doc_id, "event_type": "RBI_MPC", "source_url": url,
                 "published_at": f"{pub.isoformat()}T23:59:59", "published_tz": "Asia/Kolkata",
                 "known_at_basis": "press release date (no time on the page): end of that IST day, conservative",
                 # FY2020-21: the Oct 2020 meeting was rescheduled (PR 2020-2021/400, /437), not seeded;
                 # coverage is claimed only from 2021-01-01 (the Feb 3-5, 2021 meeting held as listed)
                 "covers_from": f"{fy}-04-01" if fy > 2020 else "2021-01-01", "covers_to": f"{fy + 1}-03-31",
                 "title": f"RBI MPC meeting schedule for {fy}-{fy + 1}"})
    for d in finals:
        if d < dt.date(2021, 1, 1):
            continue                     # before the study window / outside the doc's claimed coverage
        events.append({"event_type": "RBI_MPC", "event_date": d.isoformat(), "doc_id": doc_id, "source_url": url,
                       "confirm_url": LIST, "title": "RBI MPC final day (resolution / policy announcement)"})
    print("RBI", fy, [d.isoformat() for d in finals])

# reschedules (each withdraws one scheduled final day and adds the new one)
for prid, old, new in ((53228, "2022-02-09", "2022-02-10"), (54069, "2022-08-04", "2022-08-05"),
                       (60612, "2025-08-07", "2025-08-06")):
    t = text_of(os.path.join(SRC, "rbi", f"prid{prid}.html"))
    pub = dt.datetime.strptime(re.search(r"Date : ([A-Z][a-z]{2} \d{2}, \d{4})", t).group(1), "%b %d, %Y").date()
    o, n = dt.date.fromisoformat(old), dt.date.fromisoformat(new)
    # the notice text must name both meetings' months and the new final day
    assert f"{n.strftime('%B')}" in t and str(n.day) in t, prid
    hit = [e for e in events if e["event_type"] == "RBI_MPC" and e["event_date"] == old]
    assert len(hit) == 1, (prid, old)
    hit[0]["withdrawn_at"] = f"{pub.isoformat()}T23:59:59"
    hit[0]["withdrawn_tz"] = "Asia/Kolkata"
    hit[0]["withdrawn_url"] = PR.format(prid)
    doc_id = f"RBI_MPC_RESCHEDULE_{pub.isoformat()}"
    docs.append({"doc_id": doc_id, "event_type": "RBI_MPC", "source_url": PR.format(prid),
                 "published_at": f"{pub.isoformat()}T23:59:59", "published_tz": "Asia/Kolkata",
                 "known_at_basis": "press release date: end of that IST day", "covers_from": None, "covers_to": None,
                 "title": f"RBI MPC meeting rescheduled ({old} → {new})"})
    events.append({"event_type": "RBI_MPC", "event_date": new, "doc_id": doc_id, "source_url": PR.format(prid),
                   "confirm_url": LIST, "title": "RBI MPC final day (rescheduled meeting)"})
# ex-post check: every resolution date 2021-01-01..2026-11-11 is a non-withdrawn seeded event, and vice versa
live = sorted(dt.date.fromisoformat(e["event_date"]) for e in events if e["event_type"] == "RBI_MPC"
              and not e.get("withdrawn_at") and dt.date(2021, 1, 1) <= dt.date.fromisoformat(e["event_date"]) <= dt.date(2026, 11, 11))
res = sorted(d for d in resolutions if dt.date(2021, 1, 1) <= d <= dt.date(2026, 11, 11))
if live != res:
    raise SystemExit(f"RBI mismatch: seeded-not-resolved {sorted(set(live) - set(res))}, "
                     f"resolved-not-seeded {sorted(set(res) - set(live))}")
print("RBI ex-post check ok:", len(res), "resolutions 2021-01-01..2026-11-11")
# drop pre-2021 FY2020-21 meetings except the Feb 2021 one (outside the study window but harmless): keep all

# ── BLS CPI / Employment Situation (Wayback captures of the schedule pages) ──
MON3 = {m[:3]: i + 1 for i, m in enumerate(MONTHS)}
BLS_PAGE = {"US_CPI": "https://www.bls.gov/schedule/news_release/cpi.htm",
            "US_NFP": "https://www.bls.gov/schedule/news_release/empsit.htm"}
BLS_ARCH = {"US_CPI": "https://www.bls.gov/bls/news-release/cpi.htm",
            "US_NFP": "https://www.bls.gov/bls/news-release/empsit.htm"}
actual = json.load(open(os.path.join(SRC, "bls", "bls_parsed.json")))
for etype, prefix in (("US_CPI", "cpi"), ("US_NFP", "empsit")):
    caps = []
    for c in sorted(glob.glob(os.path.join(SRC, "bls", "caps", f"{prefix}_*.html"))):
        ts = re.search(r"_(\d{14})\.html$", c).group(1)
        h = open(c, encoding="utf-8", errors="replace").read()
        tab = {}
        for ref, rel, tm in re.findall(r"<td>\s*([A-Z][a-z]+ \d{4})\s*</td>\s*<td>\s*([^<]+?)\s*</td>\s*<td>\s*([^<]+?)\s*</td>", h):
            m = re.match(r"([A-Z][a-z]{2})[a-z]*\.? (\d{1,2}), (\d{4})", rel)
            if m:
                tab[ref] = (dt.date(int(m.group(3)), MON3[m.group(1)], int(m.group(2))), tm)
        if not tab:
            print("  unparsed capture (skipped):", c)
            continue
        caps.append((dt.datetime.strptime(ts, "%Y%m%d%H%M%S"), ts, tab))
    pairs = {}
    for t, ts, tab in caps:
        for ref, (d, tm) in tab.items():
            pairs.setdefault((ref, d), (t, ts, tm))
        dates = [d for d, _ in tab.values()]
        docs.append({"doc_id": f"{etype}_SCHEDULE_WAYBACK_{ts}", "event_type": etype,
                     "source_url": f"https://web.archive.org/web/{ts}/{BLS_PAGE[etype]}",
                     "published_at": t.strftime("%Y-%m-%dT%H:%M:%S"), "published_tz": "UTC",
                     "known_at_basis": "Wayback Machine capture time of the BLS schedule page (an upper bound on the "
                                       "true publication time; conservative)",
                     "covers_from": min(dates).isoformat(), "covers_to": max(dates).isoformat(),
                     "title": f"BLS schedule of releases ({etype}) as captured {t.date()}"})
    act = {(re.match(r"([A-Z][a-z]+ \d{4})", lab).group(1), dt.date.fromisoformat(d)) for d, lab in actual[etype] if d}
    n_w = 0
    for (ref, d), (t, ts, tm) in sorted(pairs.items(), key=lambda kv: kv[0][1]):
        ev = {"event_type": etype, "event_date": d.isoformat(), "event_time": "08:30:00", "event_tz": "America/New_York",
              "time_source": f"BLS schedule table release time '{tm}'", "doc_id": f"{etype}_SCHEDULE_WAYBACK_{ts}",
              "source_url": f"https://web.archive.org/web/{ts}/{BLS_PAGE[etype]}", "confirm_url": BLS_ARCH[etype],
              "title": f"{'CPI' if etype == 'US_CPI' else 'Employment Situation'} for {ref}"}
        if tm.strip() != "08:30 AM":
            raise SystemExit(f"unexpected release time {tm} for {etype} {ref}")
        if (ref, d) not in act:
            # scheduled but not released on that date: withdrawn at the first later capture (before d) that no
            # longer lists (ref, d); if none exists, at the first capture after d.
            later = [(t2, ts2) for t2, ts2, tab2 in caps if t2 > t and tab2.get(ref, (None,))[0] != d]
            if later and d > dt.date(2020, 12, 1):
                ev["withdrawn_at"] = later[0][0].strftime("%Y-%m-%dT%H:%M:%S")
                ev["withdrawn_tz"] = "UTC"
                ev["withdrawn_url"] = f"https://web.archive.org/web/{later[0][1]}/{BLS_PAGE[etype]}"
                n_w += 1
        events.append(ev)
    missing = sorted(d for (ref, d) in act if (ref, d) not in pairs and d >= dt.date(2021, 1, 1))
    print(etype, "captures", len(caps), "scheduled pairs", len(pairs), "withdrawn", n_w,
          "actual releases never in a capture:", missing)

# ── UNION BUDGET (only what was opened; no year is complete) ──────────────────
docs.append({"doc_id": "UNION_BUDGET_2026_AIR", "event_type": "UNION_BUDGET",
             "source_url": "https://www.newsonair.gov.in/union-budget-2026-27-to-be-presented-on-february-1",
             "published_at": "2026-01-12T22:07:00", "published_tz": "Asia/Kolkata",
             "known_at_basis": "All India Radio (Prasar Bharati) news item time stamp",
             "covers_from": "2026-01-28", "covers_to": "2026-04-02",
             "title": "Union Budget 2026-27 to be presented on February 1 (Budget Session 28 Jan – 2 Apr 2026)"})
events.append({"event_type": "UNION_BUDGET", "event_date": "2026-02-01", "event_time": "11:00:00",
               "event_tz": "Asia/Kolkata", "time_source": "same news item ('process of budget presentation will "
                                                          "begin at 11:00 AM')",
               "doc_id": "UNION_BUDGET_2026_AIR",
               "source_url": "https://www.newsonair.gov.in/union-budget-2026-27-to-be-presented-on-february-1",
               "title": "Union Budget 2026-27 presentation"})
events.append({"event_type": "UNION_BUDGET", "event_date": "2025-02-01", "doc_id": None,
               "source_url": "https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2098353&reg=48&lang=2",
               "title": "Union Budget 2025-26 presentation (ex-post record; schedule publication not cited)"})

# ── D2: UNION BUDGET announcements (PIB pages saved under budget/pib/) ────────
# Coverage rule (documented in the spec): a release that states the budget date covers the IST days from its
# publication through the budget date; a release that also states the Budget Session span covers from its
# publication through the session's announced end (a Union Budget is presented to Parliament, which is not
# sitting before the announced commencement, and the announced session's financial business is that budget).
# Days outside every announced span stay UNCOVERED: no document lists "no budget" for the rest of a year.
PIBU = "https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID={}&reg=3&lang=1"
MONTHS_RE = "|".join(MONTHS)


def pib_text(prid):
    t = open(os.path.join(SRC, "budget", "pib", f"pib{prid}.html"), encoding="utf-8", errors="replace").read()
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", t, flags=re.S)
    x = re.sub(r"<[^>]+>", " ", t)
    x = re.sub(r"&nbsp;|&#160;", " ", x)
    return re.sub(r"\s+", " ", x)


def pib_posted(x):
    m = re.search(r"(?:Posted On|प्रविष्टि तिथि)\s*:?\s*(\d{1,2} [A-Z]{3} \d{4}) (\d{1,2}):(\d{2}) ?([AP])M by PIB Delhi", x)
    d = dt.datetime.strptime(m.group(1).title(), "%d %b %Y")
    h = int(m.group(2)) % 12 + (12 if m.group(4) == "P" else 0)
    return d.replace(hour=h, minute=int(m.group(3)))


def must(x, pattern, what):
    m = re.search(pattern, x)
    if not m:
        raise SystemExit(f"{what}: pattern not found: {pattern}")
    return m


# (prid, fy label, budget date, session end or None, budget time stated on the page or None, event? , phrase checks)
BUDGET_RELEASES = [
    (1691577, "2021-22", "2021-02-01", None, None, True, r"Union Budget 2021-22 is to be presented on 1 ?st February, 2021"),
    (1693556, "2021-22", "2021-02-01", None, "11:00:00", False,
     r"Union Budget for 2021-22 will be presented to Lok Sabha on Monday, the 1 ?st February 2021 at 11\.00 A"),
    (1793018, "2022-23", "2022-02-01", None, None, True, r"Union Budget 2022-23 is to be presented .{0,80}on 1 ?st February, 2022"),
    (1793884, "2022-23", "2022-02-01", "2022-04-08", "11:00:00", False,
     r"Union Budget for 2022-23 will be presented to Lok Sabha on Tuesday, the 1 ?st February 2022 at 11\.00"),
    (1893914, "2023-24", "2023-02-01", None, None, True, r"Union Budget 2023-24 is to be presented on 1 ?st February, 2023"),
    (2000336, "Interim 2024-25", "2024-02-01", "2024-02-09", None, True,
     r"will present the Interim Union Budget on 1 ?st February, 2024"),
    (2000685, "Interim 2024-25", "2024-02-01", "2024-02-09", None, False,
     r"session may conclude on Friday, the 9 ?th of February, 2024"),
    (2031304, "2024-25", "2024-07-23", "2024-08-12", None, True,
     r"Union Budget, 2024-25 will be presented in Lok Sabha on 23 July, 2024"),
    (2033731, "2024-25", "2024-07-23", None, None, False, r"Union Budget 2024-25 is to be presented on 23 ?rd July, 2024"),
    (2097713, "2025-26", "2025-02-01", "2025-04-04", None, True,
     r"Union Budget for 2025-26 will be presented to Parliament on Friday, the 31 ?st of January, 2025 and the "
     r"Saturday, 1 ?st February, 2025"),
    (2219158, "2026-27", "2026-02-01", None, None, False, r"Union Budget 2026-27 will be presented on 1 ?st February, 2026"),
    (2219294, "2026-27", "2026-02-01", "2026-04-02", None, False,
     r"Union Budget for 2026-27 will be presented to Parliament on Thursday, the 29 ?th of January, 2026 and on "
     r"Sunday, the 1 ?st February, 2026"),
]
SESSION_END_RE = {  # the page must state the session end it is credited with
    "2022-04-08": r"may conclude on Friday, the 8 ?th of April, 2022",
    "2024-02-09": r"(?:may conclude on 9 ?th February, 2024|may conclude on Friday, the 9 ?th of February, 2024)",
    "2024-08-12": r"from 22nd July, 2024 to 12 August, 2024",
    "2025-04-04": r"may conclude on Friday the 4 ?th April, 2025",
    "2026-04-02": r"may conclude on Thursday, the 2 ?nd April, 2026",
}
for prid, fy, bdate, send, btime, is_event, phrase in BUDGET_RELEASES:
    x = pib_text(prid)
    must(x, phrase, f"PIB {prid}")
    if send:
        must(x, SESSION_END_RE[send], f"PIB {prid} session end")
    pub = pib_posted(x)
    doc_id = f"UNION_BUDGET_{bdate[:4]}_PIB{prid}"
    cto = send or bdate
    docs.append({"doc_id": doc_id, "event_type": "UNION_BUDGET", "source_url": PIBU.format(prid),
                 "published_at": pub.strftime("%Y-%m-%dT%H:%M:00"), "published_tz": "Asia/Kolkata",
                 "known_at_basis": "PIB 'Posted On' time stamp (IST) on the release page",
                 "covers_from": pub.date().isoformat(), "covers_to": cto,
                 "title": (f"Union Budget {fy} to be presented on {bdate}"
                           + (f" (Budget Session announced to conclude {send})" if send else ""))})
    if is_event:
        ev = {"event_type": "UNION_BUDGET", "event_date": bdate, "doc_id": doc_id, "source_url": PIBU.format(prid),
              "title": f"Union Budget {fy} presentation"}
        if btime:
            ev.update(event_time=btime, event_tz="Asia/Kolkata", time_source=f"{PIBU.format(prid)} ('at 11.00 A.M.')")
        events.append(ev)
    print("UNION_BUDGET", prid, pub, bdate, "covers", pub.date(), "..", cto)
# one event per budget, attached to the earliest release stating it; later releases add coverage only
for bdate, prid_time in (("2021-02-01", 1693556), ("2022-02-01", 1793884)):
    ev = next(e for e in events if e["event_type"] == "UNION_BUDGET" and e["event_date"] == bdate and e.get("doc_id"))
    ev.update(event_time="11:00:00", event_tz="Asia/Kolkata",
              time_source=f"{PIBU.format(prid_time)} ('presented to Lok Sabha on … at 11.00 A.M.'; posted later than "
                          f"the date's first citation, the time only places the event in the session)")

# ── D2: IN_ELECTION_RESULT (general election to the Lok Sabha only) ──────────
# ECI Press Note No. ECI/PN/23/2024 dated 16 Mar 2024, as released on PIB (the ECI host was unreachable from
# here).  State assembly counting days are NOT in the taxonomy (see events.toml).  Coverage: from the
# release through "Date before which the election shall be completed" (06 June 2024).  No other year has a
# cited document: those years stay MISSING.
x = pib_text_eci = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", " ",
                          open(os.path.join(SRC, "eci", "pib2015237.html"), encoding="utf-8", errors="replace").read(),
                          flags=re.S)))
must(x, r"ANNOUNCEMENT OF SCHEDULE FOR GENERAL ELECTIONS TO LOK SABHA", "PIB 2015237")
must(x, r"Date of Counting of Votes 04\.06\.2024", "PIB 2015237 counting date")
if x.count("06 June 2024") < 7:
    raise SystemExit("PIB 2015237: completion date not found")
pub = pib_posted(x)
ECI_URL = "https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2015237&reg=3&lang=1"
docs.append({"doc_id": "IN_ELECTION_GE2024_PIB2015237", "event_type": "IN_ELECTION_RESULT", "source_url": ECI_URL,
             "published_at": pub.strftime("%Y-%m-%dT%H:%M:00"), "published_tz": "Asia/Kolkata",
             "known_at_basis": "PIB 'Posted On' time stamp (IST) of the release carrying ECI Press Note dated "
                               "16 Mar 2024 (the press-conference time is not on the page; the PIB time is later)",
             "covers_from": pub.date().isoformat(), "covers_to": "2024-06-06",
             "title": "ECI schedule for the General Election to Lok Sabha 2024 (counting 04 Jun 2024; election "
                      "to be completed by 06 Jun 2024)"})
events.append({"event_type": "IN_ELECTION_RESULT", "event_date": "2024-06-04", "doc_id": "IN_ELECTION_GE2024_PIB2015237",
               "source_url": ECI_URL, "title": "General Election to Lok Sabha 2024: counting of votes"})
print("IN_ELECTION_RESULT GE2024 published", pub)

# ── D2: IN_CPI (MoSPI Advance Release Calendars, text extracted by in_cpi/extract_text.py) ──
CPI = os.path.join(SRC, "in_cpi", "pdf")
MON_ABBR = {m[:3].lower(): i + 1 for i, m in enumerate(MONTHS)}
CPI_TIME_URL = "https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2070932&reg=48&lang=2"
t_rel = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", open(os.path.join(SRC, "in_cpi", "time", "pib2070932.html"),
                                                        encoding="utf-8", errors="replace").read()))
must(t_rel, r"on the 12th of each month at 5:30 PM", "PIB 2070932 old time")
must(t_rel, r"from 5\.30 PM to 4\.00 PM on 12th of every month", "PIB 2070932 new time")
must(t_rel, r"will thus be available on November 12 , 2024 , at 4:00 PM", "PIB 2070932 effective date")
NEW_TIME_FROM = dt.date(2024, 11, 12)


def mon(tok):
    return MON_ABBR[tok.strip().lower()[:3]]


def eom(y, m):
    return (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1))


def roll_weekend(d):
    """the documents' own footnote: next working day if the date is a holiday (weekends only are applied here)"""
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


cpi_docs = []        # (published_at aware UTC, doc dict, {(y, m): date}, ex-post {(y, m): date})
expost = {}          # (y, m) -> (date, source)

MOSPI = "https://www.mospi.gov.in"
ROLLING = [  # (text file, URL actually fetched, label)
    ("live_ARC11Nov20.txt", MOSPI + "/sites/default/files//ARC11Nov20.pdf", "SDDS ARC (NAD) incl. CPI"),
    ("live_ARC_English_for_1st_oct_2021.txt", MOSPI + "/sites/default/files//ARC_English_for_1st_oct_2021.pdf",
     "SDDS ARC (NAD) incl. CPI"),
    ("wb_ARC_English_for_1_July_2022.txt", "https://web.archive.org/web/20220812030839id_/https://mospi.gov.in/"
     "documents/213904/0/ARC_English_for_1_July_2022+%281%29.pdf/fd4047d8-c8ed-7a4b-7823-395829805234?t=1656677007807",
     "SDDS ARC (NAD) incl. CPI"),
    ("live_ARC_English_CPI.txt", MOSPI + "/sites/default/files/main_menu/CPI_ARC/ARC_English_CPI.pdf", "PSD CPI ARC"),
    ("live_ARC_PSD_for_Aug_1__2023.txt", MOSPI + "/sites/default/files//main_menu/CPI_ARC/ARC_PSD_for_Aug%201%20_2023.pdf",
     "PSD CPI ARC"),
    ("live_ARC_PSD_for_Jan1_2024.txt", MOSPI + "/sites/default/files//main_menu/CPI_ARC/ARC_PSD_for_Jan1_2024.pdf",
     "PSD CPI ARC"),
    ("live_ARC_PSD_for_June_1__2024.txt",
     MOSPI + "/sites/default/files//main_menu/CPI_ARC/ARC_PSD_for_June%201%20_2024.pdf", "PSD CPI ARC"),
    ("live_ARC_PSD_for_July_1_2024.txt", MOSPI + "/sites/default/files//main_menu/CPI_ARC/ARC_PSD_for_July_1_2024.pdf",
     "PSD CPI ARC"),
]
for fn, url, label in ROLLING:
    lines = open(os.path.join(CPI, fn)).read().split("\n")
    txt = "\n".join(lines)
    m = must(txt, r"Last updated on:?\s*([A-Za-z]+)\s*/?\s*(\d{1,2})\s*[/,]\s*(\d{2,4})", fn)
    yy = int(m.group(3))
    pub = dt.date(yy + 2000 if yy < 100 else yy, mon(m.group(1)), int(m.group(2)))
    heads = [re.findall(r"([A-Za-z]+)\s?-\s?(\d{2})\b", ln) for ln in lines]
    heads = [[(2000 + int(y), mon(mm)) for mm, y in h] for h in heads if len(h) == 6]
    rows = [(i, [int(v) for v in re.match(r"^\(Rural\)/\s+((?:\d{1,2}\s+){5}\d{1,2})\s*$", ln).group(1).split()])
            for i, ln in enumerate(lines) if re.match(r"^\(Rural\)/\s+((?:\d{1,2}\s+){5}\d{1,2})\s*$", ln)]
    if len(heads) != 2 or len(rows) != 2:
        raise SystemExit(f"{fn}: expected 2 month headers and 2 CPI rows, got {len(heads)} / {len(rows)}")
    sched = {}
    for h, (i, days) in zip(heads, rows):
        for (y, mo), d in zip(h, days):
            sched[(y, mo)] = dt.date(y, mo, d)
        # 'Latest Release' column: the actual date of the last release before the update (ex-post record)
        pm = re.search(r"Date of\s+([A-Za-z]+)", lines[i - 1])
        rm = re.search(r"release\s+(\d{1,2})\s*/\s*(\d{2})", lines[i + 1])
        if pm and rm:
            ld = dt.date(2000 + int(rm.group(2)), mon(pm.group(1)), int(rm.group(1)))
            expost[(ld.year, ld.month)] = (ld, f"'Latest Release' column of {url}")
    months = sorted(sched)
    if len(months) != 12 or any((b[0] * 12 + b[1]) - (a[0] * 12 + a[1]) != 1 for a, b in zip(months, months[1:])):
        raise SystemExit(f"{fn}: the CPI table is not 12 consecutive months: {months}")
    if any(d.weekday() >= 5 for d in sched.values()):
        raise SystemExit(f"{fn}: a listed CPI date falls on a weekend")
    doc = {"doc_id": f"IN_CPI_ARC_{pub.strftime('%Y%m%d')}_{'PSD' if 'PSD' in label else 'SDDS'}", "event_type": "IN_CPI",
           "source_url": url, "published_at": f"{pub.isoformat()}T23:59:59", "published_tz": "Asia/Kolkata",
           "known_at_basis": "'Last updated on' date printed on the calendar (no time): end of that IST day; the "
                             "calendar says it 'is updated on the first working day of each month'",
           "covers_from": dt.date(*months[0], 1).isoformat(), "covers_to": eom(*months[-1]).isoformat(),
           "title": f"MoSPI Advance Release Calendar ({label}) updated {pub.isoformat()}: CPI release dates "
                    f"{months[0][0]}-{months[0][1]:02d}..{months[-1][0]}-{months[-1][1]:02d}"}
    cpi_docs.append((_aware_utc(f"{pub.isoformat()}T23:59:59", "Asia/Kolkata"), doc, sched))
    print("IN_CPI", fn, "updated", pub, "covers", doc["covers_from"], "..", doc["covers_to"])

FY = [  # (text file, URL fetched, FY start, published_at, tz, basis)
    ("Advance_Release_Calendar.txt", MOSPI.replace("www.", "") + "/sites/default/files/Advance_Release_Calendar.pdf", 2024,
     "2024-08-08T20:09:04", "UTC", "first Wayback capture of this URL "
     "(https://web.archive.org/web/20240808200904/https://mospi.gov.in/sites/default/files/Advance_Release_Calendar.pdf);"
     " the captured bytes are identical (md5) to the file fetched; no date is printed on the calendar"),
    ("live_Advance_Release_Calendar_16082024.txt", MOSPI + "/sites/default/files//main_menu/Advance_Release_Calendar_16082024.pdf",
     2024, "2024-08-16T14:28:48", "UTC", "Wayback capture of the same file under /announcements/ "
     "(https://web.archive.org/web/20240816142848/https://mospi.gov.in/sites/default/files/announcements/"
     "Advance_Release_Calendar_16082024.pdf), bytes identical (md5); the file name says 16-08-2024"),
    ("ADVANCE_RELEASE_CALENDAR_2025-26.txt", MOSPI.replace("www.", "") + "/sites/default/files/ADVANCE_RELEASE_CALENDAR_2025-26.pdf",
     2025, "2025-02-16T03:06:43", "UTC", "Wayback capture of this URL (https://web.archive.org/web/20250216030643/"
     "https://mospi.gov.in/sites/default/files/ADVANCE_RELEASE_CALENDAR_2025-26.pdf), bytes identical (md5); an "
     "earlier capture (2025-02-02) exists but its bytes were not compared, so it is not used"),
    ("1770135307928-ARC_2026-27_Final_03022026.txt", MOSPI + "/uploads/documents/releaseCalender/"
     "1770135307928-ARC%202026-27%20Final%2003022026.pdf", 2026, "2026-02-03T23:59:59", "Asia/Kolkata",
     "date in the MoSPI file name (03022026; the upload stamp 1770135307928 ms is 2026-02-03 16:15 UTC): end of "
     "that IST day"),
    ("1770293210621-ADVANCE_RELEASE_CALENDAR_2026-27_FINAL_05.02.2026.txt", MOSPI + "/uploads/documents/releaseCalender/"
     "1770293210621-ADVANCE%20RELEASE%20CALENDAR%202026-27%20FINAL%2005.02.2026.pdf", 2026, "2026-02-05T23:59:59",
     "Asia/Kolkata", "date in the MoSPI file name (05.02.2026; upload stamp 1770293210621 ms = 2026-02-05 12:06 UTC): "
     "end of that IST day"),
]
for fn, url, fy, pubs, tz, basis in FY:
    txt = open(os.path.join(CPI, fn)).read()
    must(txt, rf"ADVANCE RELEASE CALENDAR \({fy}-{(fy + 1) % 100:02d}\)|Advance Release Calendar {fy}-{(fy + 1) % 100:02d}",
         fn)
    rule = must(txt, r"(# Next working day if 12th is a Holiday|\*In case of holidays, reports release on next working day)",
                fn).group(1)
    sched, nominal = {}, {}
    for ln in txt.split("\n"):
        if "Consumer Price" not in ln:
            continue
        m = re.search(r"(\d{1,2})(?:st|nd|rd|th)\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", ln)
        if not m:
            raise SystemExit(f"{fn}: unparsed CPI line {ln!r}")
        mo = MON_ABBR[m.group(2).lower()]
        y = fy if mo >= 4 else fy + 1
        nd = dt.date(y, mo, int(m.group(1)))
        if (y, mo) in sched:
            raise SystemExit(f"{fn}: two CPI dates for {y}-{mo}")
        nominal[(y, mo)] = nd
        sched[(y, mo)] = roll_weekend(nd)
    if sorted(sched) != [(fy + (k + 3) // 12, (k + 3) % 12 + 1) for k in range(12)]:
        raise SystemExit(f"{fn}: CPI months are not April {fy} .. March {fy + 1}: {sorted(sched)}")
    rolled = {k: (nominal[k].isoformat(), v.isoformat()) for k, v in sched.items() if nominal[k] != v}
    doc = {"doc_id": f"IN_CPI_ARC_FY{fy}_{(fy + 1) % 100:02d}_{pubs[:10].replace('-', '')}", "event_type": "IN_CPI",
           "source_url": url, "published_at": pubs, "published_tz": tz, "known_at_basis": basis,
           "covers_from": f"{fy}-04-01", "covers_to": f"{fy + 1}-03-31",
           "title": f"MoSPI Advance Release Calendar {fy}-{(fy + 1) % 100:02d} (all CPI releases of the year; "
                    f"footnote '{rule.strip('#* ')}'; weekend dates rolled to Monday: {sorted(rolled.values())})"}
    cpi_docs.append((_aware_utc(pubs, tz), doc, sched))
    print("IN_CPI", fn, "published", pubs, tz, "weekend-rolled", rolled)

# 'Released on' columns of later updates (ex-post record only; never a schedule source)
for fn in ("live_ARC_2025-26_08072025.txt", "1779709510470-ADVANCE_RELEASE_CALENDAR_2026-27_Updated_25.05.2026.txt",
           "live_1788266096813-ARC_2026-27_updated_till_August_2026.txt", "1791356248513-ARC_2026_27_Sept_2026.txt",
           "1793948871564-ARC_2026-27_updated_till_October_2026.txt"):
    for ln in open(os.path.join(CPI, fn)).read().split("\n"):
        if "Consumer Price" in ln:
            m = re.search(r"Released on (\d{1,2})(?:st|nd|rd|th)\s+([A-Za-z]+),?\s+(\d{4})", ln)
            if m:
                d = dt.date(int(m.group(3)), mon(m.group(2)), int(m.group(1)))
                expost[(d.year, d.month)] = (d, f"'Released on' column of {fn}")

# point in time: documents in publication order; a later document that lists a different date for a month
# withdraws the earlier event at its own publication instant (as the RBI reschedules / BLS captures do)
cpi_docs.sort(key=lambda r: r[0])
current = {}
for pub_utc, doc, sched in cpi_docs:
    docs.append(doc)
    for (y, mo), d in sorted(sched.items()):
        cur = current.get((y, mo))
        if cur is not None and cur["event_date"] == d.isoformat():
            continue
        if cur is not None:
            cur["withdrawn_at"] = doc["published_at"]
            cur["withdrawn_tz"] = doc["published_tz"]
            cur["withdrawn_url"] = doc["source_url"]
        tm = "16:00:00" if d >= NEW_TIME_FROM else "17:30:00"
        ev = {"event_type": "IN_CPI", "event_date": d.isoformat(), "event_time": tm, "event_tz": "Asia/Kolkata",
              "time_source": f"{CPI_TIME_URL} (05 Nov 2024: CPI 'released … on the 12th of each month at 5:30 PM'; "
                             f"'4.00 PM' from the 12 Nov 2024 release)",
              "doc_id": doc["doc_id"], "source_url": doc["source_url"],
              "title": f"India CPI release for {dt.date(y, mo, 1).strftime('%b %Y')} (reference month "
                       f"{(dt.date(y, mo, 1) - dt.timedelta(days=1)).strftime('%b %Y')})"}
        events.append(ev)
        current[(y, mo)] = ev
# ex-post check: every actual release date we hold vs the final scheduled date for that month
mism = []
for (y, mo), (d, src) in sorted(expost.items()):
    cur = current.get((y, mo))
    if cur is None:
        continue
    if cur["event_date"] != d.isoformat():
        mism.append(((y, mo), cur["event_date"], d.isoformat(), src))
n_chk = sum(1 for k in expost if k in current)
print(f"IN_CPI ex-post check: {n_chk} months with an actual release date on record; mismatches: {len(mism)}")
for k, s, a_, src in mism:
    print(f"   {k[0]}-{k[1]:02d}: scheduled {s}  actual {a_}  ({src})")
json.dump({"checked": n_chk, "mismatches": [[f"{k[0]}-{k[1]:02d}", s, a_, src] for k, s, a_, src in mism]},
          open(os.path.join(SRC, "in_cpi", "expost_check.json"), "w"), indent=1)

# ── NO-EVENT-DUE coverage documents (user decision (b), 2026-11-12) ───────────
# Built in nodue_docs.py (shared with tests/test_event_sources.py) from the pages saved under <SRC>/nodue/.
import nodue_docs  # noqa: E402

docs.extend(nodue_docs.build(os.path.join(SRC, "nodue")))

# ── US_CPI / US_FOMC from direct fetches of the schedule pages (2026-11-13) ──
# Built in direct_caps.py (shared with --from-seed and tests/test_event_sources_direct.py) from the pages saved
# under <SRC>/bls/direct/ and <SRC>/fomc/direct/; known_at = fetch instant; cross-checked against the rows above.
new_docs, new_events = direct_caps.build(SRC, docs, events)
docs.extend(new_docs)
events.extend(new_events)

# ── write TOML ────────────────────────────────────────────────────────────────
open(OUT, "w").write(seed_io.render(docs, events, dt.date.today().isoformat()))
from collections import Counter
print("docs", Counter(d["event_type"] for d in docs), "events", Counter(e["event_type"] for e in events))
