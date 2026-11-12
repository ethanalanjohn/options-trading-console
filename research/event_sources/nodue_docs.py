"""NO-EVENT-DUE coverage documents (user decision (b), 2026-11-12), built from
the pages saved under research/event_sources/nodue/.

"A period counts as covered for an event type when a cited source shows no
such event was due; a surprise / announced date is still added when known."

Each document's known_at is the PIB 'Posted On' time of the page that made the
coverage determinable; the supporting legal / convention texts are named in
known_at_basis.  These rows are schedule documents like any other: point in
time (unusable before published_at), never an event.  Every phrase relied on
is checked in the saved page; a missing phrase aborts (SystemExit).

Used by build_seed.py (the full seed generator) and by
tests/test_event_sources.py, which re-derives these rows from the saved pages
and compares them with backend/rules/definitions/event_calendar_seed.toml.
Standard library only.
"""
from __future__ import annotations

import datetime as dt
import os
import re

PIBU = "https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID={}&reg=3&lang=1"
COI_URL = "https://cdnbbsr.s3waas.gov.in/s3978d76676f5e7918f81d28e7d092ca0d/uploads/2021/09/2021092040.pdf"
RPA_URL = "https://www.ceo.kerala.gov.in/ceokerala/backend/public/uploads/pdfs/representation-of-the-people-acti-1951.pdf"
CAB16_URL = "https://www.pib.gov.in/newsite/PrintRelease.aspx?relid=150987"
REFORMS_URL = "https://static.pib.gov.in/WriteReadData/specificdocs/documents/2021/sep/Budgetaryenglish%20.pdf"


def must(x, pattern, what):
    m = re.search(pattern, x)
    if not m:
        raise SystemExit(f"{what}: pattern not found: {pattern}")
    return m


def pib_posted(x):
    m = re.search(r"(?:Posted On|प्रविष्टि तिथि)\s*:?\s*(\d{1,2} [A-Z]{3} \d{4}) (\d{1,2}):(\d{2}) ?([AP])M by PIB Delhi", x)
    d = dt.datetime.strptime(m.group(1).title(), "%d %b %Y")
    h = int(m.group(2)) % 12 + (12 if m.group(4) == "P" else 0)
    return d.replace(hour=h, minute=int(m.group(3)))


def _text(nd, name):
    t = open(os.path.join(nd, name), encoding="utf-8", errors="replace").read()
    if name.endswith(".txt"):
        return re.sub(r"\s+", " ", t)
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", t, flags=re.S)
    x = re.sub(r"&nbsp;|&#160;", " ", re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"\s+", " ", x)


def _months_back(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    return dt.date(y, m + 1, d.day)


# IN_ELECTION_RESULT (Lok Sabha general election counting).  The House continues for five years from the date
# appointed for its first meeting (art. 83(2)), i.e. its duration expires the day before the fifth anniversary
# (ECI/PN/23/2019: 16th Lok Sabha, first met 04 Jun 2014, "due to expire on 03rd June, 2019"); a general
# election held otherwise than on dissolution cannot be notified earlier than six months before that expiry
# (RP Act s. 14(2)), and counting follows the poll, which follows the notification.  So no general-election
# counting is due from the constitution of the House through the day BEFORE the earliest possible notification.
# A premature dissolution (art. 85(2)(b)) is the surprise case: its ECI schedule is added as an event when it
# is announced (decision (b)); this document does not claim to foresee it.
LS_TERMS = [  # (doc_id, saved PIB page, page phrase, first meeting, covers_from)
    ("IN_ELECTION_LS17_TERM_PIB1573018", "pib1573018.html",
     r"approved the summoning of the 17 ?th Lok Sabha on Monday, the 17 ?th of June, 2019", "2019-06-17", "2019-05-31"),
    ("IN_ELECTION_LS18_TERM_PIB2024630", "pib2024630.html",
     r"The first session of 18 ?th Lok Sabha will be held from 24 ?th June, 2024", "2024-06-24", "2024-06-07"),
]

# UNION_BUDGET.  Art. 112(1) requires an annual financial statement to be laid "in respect of every financial
# year"; it does NOT limit the number (FY2024-25 had an interim statement on 2024-02-01 and the full budget on
# 2024-07-23).  The "no Union Budget before the next 1 February" claim rests on the 1-February convention since
# 2017 (Cabinet decision of 21 Sep 2016 to advance it from the last day of February; first presented on
# 1 Feb 2017), approved by the user as decision (b) — not on art. 112(1).  After a FULL budget is presented the
# next Union Budget is, by that convention, the next year's 1-Feb budget (an interim one in a general-election
# year is also presented on 1 Feb), so none is due from the day after the presentation through 31 January.
# After an INTERIM budget (2024) the full budget's date is not determinable: no document — those months stay
# uncovered until its announcement (PIB 2031304).
BUDGET_DONE = [  # (prid, FY, presentation date, page phrase) — full budgets only
    (1601475, "2020-21", "2020-02-01", r"Presenting the first Union Budget of the third decade"),
    (1693907, "2021-22", "2021-02-01", r"Presenting the first ever digital Union Budget"),
    (1794167, "2022-23", "2022-02-01", r"while presenting the Union Budget in Parliament today"),
    (1895315, "2023-24", "2023-02-01", r"presented the Union Budget 2023-24 in Parliament today"),
    (2035563, "2024-25", "2024-07-23", r"while presenting the Union Budget 2024-25 in Parliament today"),
    (2098352, "2025-26", "2025-02-01", r"presented the Union Budget 2025-26 in Parliament today"),
    (2221458, "2026-27", "2026-02-01", r"presented the Union Budget 2026-2027 in Parliament today"),
]


def build(nd: str, log=print) -> list[dict]:
    """The NO-EVENT-DUE [[schedule_docs]] rows, from the saved pages in `nd`."""
    coi = _text(nd, "coi_2020_legis.txt")
    must(coi, r"\(2\) The House of the People, unless sooner dissolved, shall continue for \d?\[?five years\]? from "
              r"the date appointed for its first meeting and no longer", "Constitution art. 83(2)")
    must(coi, r"\(b\) dissolve the House of the People", "Constitution art. 85(2)(b)")
    must(coi, r"112\. Annual financial statement\.—\(1\) The President shall in respect of every financial year "
              r"cause to be laid before both the Houses of Parliament", "Constitution art. 112(1)")
    rpa = _text(nd, "rp_act_1951.txt")
    must(rpa, r"no such notification shall be issued at any time earlier than six months prior to the date on which "
              r"the duration of that House would expire under the provisions of clause \(2\) of article 83",
         "RP Act s. 14(2)")
    cab = _text(nd, "pib_relid150987.html")
    must(cab, r"advancement of the date of Budget presentation from the last day of February", "PIB relid 150987")
    must(cab, r"21-September-2016", "PIB relid 150987 date")
    ref = _text(nd, "pib_budgetary_reforms_2021.txt")
    must(ref, r"On February 1, 2017, when India.s budget for the new financial year was presented",
         "PIB Budgetary Reforms")

    docs = []
    for doc_id, page, phrase, first_meeting, cfrom in LS_TERMS:
        x = _text(nd, os.path.join("pib", page))
        must(x, phrase, page)
        pub = pib_posted(x)
        fm = dt.date.fromisoformat(first_meeting)
        expiry = fm.replace(year=fm.year + 5) - dt.timedelta(days=1)
        earliest_notification = _months_back(expiry, 6)
        cto = earliest_notification - dt.timedelta(days=1)
        prid = re.search(r"\d+", page).group(0)
        docs.append({"doc_id": doc_id, "event_type": "IN_ELECTION_RESULT", "source_url": PIBU.format(prid),
                     "published_at": pub.strftime("%Y-%m-%dT%H:%M:00"), "published_tz": "Asia/Kolkata",
                     "known_at_basis": (f"PIB 'Posted On' time stamp (IST): the date appointed for the House's first "
                                        f"meeting ({first_meeting}). NO-EVENT-DUE coverage (user decision (b), "
                                        f"2026-11-12): Constitution art. 83(2) (duration five years from the first "
                                        f"meeting, expiring {expiry}) and RP Act 1951 s. 14(2) (no notification "
                                        f"earlier than six months before expiry, i.e. before {earliest_notification}); "
                                        f"texts: {COI_URL} ; {RPA_URL} . A premature dissolution (art. 85(2)(b)) is "
                                        f"not foreseen here: its ECI schedule is added when announced."),
                     "covers_from": cfrom, "covers_to": cto.isoformat(),
                     "title": (f"NO-EVENT-DUE: no Lok Sabha general-election counting due {cfrom}..{cto} (House "
                               f"first meets {first_meeting}; duration expires {expiry}; earliest notification "
                               f"{earliest_notification})")})
        log("IN_ELECTION_RESULT no-event-due", doc_id, pub, cfrom, "..", cto)

    for prid, fy, bdate, phrase in BUDGET_DONE:
        x = _text(nd, os.path.join("pib", f"pib{prid}.html"))
        must(x, phrase, f"PIB {prid}")
        pub = pib_posted(x)
        if pub.date().isoformat() != bdate:
            raise SystemExit(f"PIB {prid}: posted {pub.date()} is not the presentation date {bdate}")
        b = dt.date.fromisoformat(bdate)
        cfrom, cto = b + dt.timedelta(days=1), dt.date(b.year + 1, 1, 31)
        docs.append({"doc_id": f"UNION_BUDGET_{fy[:4]}_DONE_PIB{prid}", "event_type": "UNION_BUDGET",
                     "source_url": PIBU.format(prid),
                     "published_at": pub.strftime("%Y-%m-%dT%H:%M:00"), "published_tz": "Asia/Kolkata",
                     "known_at_basis": (f"PIB 'Posted On' time stamp (IST) of the budget-day release (Union Budget "
                                        f"{fy} presented {bdate}). NO-EVENT-DUE coverage (user decision (b), "
                                        f"2026-11-12) rests on the 1-February convention since 2017 ({CAB16_URL} ; "
                                        f"{REFORMS_URL}): by that convention the next Union Budget is the "
                                        f"{b.year + 1} 1-February one, added as an event when announced. "
                                        f"Constitution art. 112(1) ({COI_URL}) only requires an annual financial "
                                        f"statement to be laid 'in respect of every financial year'; it does not "
                                        f"limit the number or fix the date (FY2024-25 had an interim and a full "
                                        f"budget)."),
                     "covers_from": cfrom.isoformat(), "covers_to": cto.isoformat(),
                     "title": f"NO-EVENT-DUE: Union Budget {fy} presented {bdate}; no Union Budget due {cfrom}..{cto}"})
        log("UNION_BUDGET no-event-due", prid, pub, cfrom, "..", cto)
    return docs
