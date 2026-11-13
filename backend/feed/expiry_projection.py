"""
feed/expiry_projection.py — upcoming Trading Calendar (additive, read-only).

Answers one question for the next N calendar days: on which NSE sessions can
the 15:00 IST paper decision POSSIBLY produce an entry, given only the hard
calendar facts — (a) the exchange is open, and (b) some NIFTY expiry sits at
11–17 calendar DTE.  Passing this screen is NECESSARY, never sufficient: the
IV-premium, event-window, ADX15 and S7 forecast gates still decide at 15:00.

Sources, in order of trust:
  1. Listed expiries — the DISTINCT future expiry dates among the most recent
     tick of chain_snapshot rows in the app DB (the exchange's own list).
  2. Projected expiries — beyond the listed horizon the weekly ladder is
     projected: the expiry weekday is DERIVED from the listed expiries (modal
     weekday — not hardcoded, so an exchange change shows up here), and an
     expiry falling on an NSE holiday shifts to the previous trading day
     (NSE's rule, same as feed/calendar.py).  Every projected expiry is
     marked projected=True.

DTE arithmetic is not reimplemented: the candidate per session comes from
backend.rules.evaluate.select_expiry under the registered DTERule of the
latest rule version (band identical in versions 1–4), i.e. literally the same
code and parameters as the paper evaluator's dte gate.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.db.models import ChainSnapshot
from backend.feed.calendar import NSE_HOLIDAYS, is_trading_day
from backend.rules.evaluate import select_expiry
from backend.rules.registry import RULE_VERSIONS
from backend.rules.schema import DTERule

IST = ZoneInfo("Asia/Kolkata")

# Snapshots written within this long of the newest one count as the same tick
# (mirrors backend/api/common._TICK_WINDOW; kept here so this module stays
# importable without the API layer).
_TICK_WINDOW = timedelta(minutes=20)

def _calendar_verified_through() -> date:
    """Last 31 Dec of a year whose NSE holiday list in backend/feed/calendar.py
    looks complete (>= 10 entries; NSE publishes ~14-16 a year).  2027 holds
    only Republic Day until the exchange circular lands, so this currently
    resolves to 2026-12-31 and advances by itself when the 2027 list is
    filled in.  Sessions after this date are flagged calendar_unverified=True
    instead of silently trusting an incomplete list."""
    by_year: dict[int, int] = {}
    for h in NSE_HOLIDAYS:
        by_year[h.year] = by_year.get(h.year, 0) + 1
    complete = [y for y, n in by_year.items() if n >= 10]
    return date(max(complete), 12, 31) if complete else date.min


CALENDAR_VERIFIED_THROUGH: date = _calendar_verified_through()

# The decision the calendar describes fires at 15:00 IST (v1paper_eval).
DECISION_TIME_IST = dt.time(15, 0)


def dte_rule() -> DTERule:
    """The registered dte gate of the LATEST PRIMARY rule version (identical
    in versions 1–4): target 14, window [11, 17] calendar days, tie → later.
    Taken from the registered (non-research) family's newest primary so a
    research/ablation entry appended later can never redefine the band here."""
    return max(
        (r for r in RULE_VERSIONS if r.kind == "primary"),
        key=lambda r: r.version,
    ).template.dte


# ---------------------------------------------------------------------------
# Measured entry-frequency constants (single source of truth for the API)
# ---------------------------------------------------------------------------
# Source: measured 2026-11-13, read-only, from this app's own stored data —
# the version-1 backtest's dte gate over 1444 NSE sessions (2021-01-01..
# 2026-11-11), the version-4 iv_premium measure recomputed with the app's own
# gate code on the 849 DTE-eligible sessions where it is computable, and
# event-window rejection on the ~190 calendar-complete sessions.  The full
# derivation is PROVENANCE below; these numbers describe the NOFORECAST
# ablation profiles, not the primary variants (whose S7 gates are REJECTED).
MEASURED_CONSTANTS: dict = {
    "dte_eligible_days_per_month": 20.9,
    "iv_pass_given_dte": {"relaxed": 0.21, "balanced": 0.161, "strict": 0.12},
    "expected_entries_per_month": {
        "relaxed": "1-2 (2-4 qualifying signal days per 21-session month: "
                   "21 x 0.997 x [0.184..0.238] x event-pass [0.567..0.702] = 2.2-3.5, "
                   "capped near 2 by max_open_per_variant=1 with ~9-12-session holds)",
        "balanced": "1-2 (1-2 signal days: 21 x 0.997 x [0.138..0.188] x [0.437..0.578] = 1.3-2.3)",
        "strict": "0-1 (roughly 1 signal day: 21 x 0.997 x [0.100..0.144] x [0.350..0.489] = 0.7-1.5)",
    },
}

PROVENANCE: str = (
    "Entry-frequency estimates for IRON_CONDOR_V1 version 4 (NOFORECAST ablation profiles) "
    "at the 15:00 IST decision, from recorded data only. DTE eligibility: 1439/1444 NSE sessions "
    "(2021-01-01..2026-11-11) had a listed NIFTY expiry at 11-17 calendar DTE, from the stored "
    "version-1 backtest's dte gate (band identical in versions 1-4); about 20.9 of 21 sessions "
    "per month, but 4 of the 5 historical misses plus the live 2026-11-13 miss fall after "
    "2025-09 (2026 rate 98.1%). IV-premium pass rates use the version-4 measure (mean "
    "short-strike IV minus the authorised RV_HAR_V1 forecast) recomputed read-only with the "
    "app's own gate code under the registered daily-tier convention (previous session's closes, "
    "that session's own ~16-delta wings) on the 849 DTE-eligible sessions where the measure is "
    "computable (2023-04-25..2026-10-29; earlier sessions lack HAR authorisation): RELAXED "
    "21.0%, BALANCED 16.1%, STRICT 12.0% (the recomputation reproduces all 859 stored ATM-gate "
    "values to 15 decimal places). Event-window rejection, measured only on calendar-complete "
    "sessions (n about 190, mostly 2025-2026): 36%/49%/58% for windows 1/2/3. Combining, and "
    "with at most one open position per profile holding ~2 weeks: roughly 1-2 entries per month "
    "(RELAXED/BALANCED) and 0-1 (STRICT). These figures describe the NOFORECAST ablations; the "
    "primary variants cannot trade until the S7 stress/touch/EV models are calibrated, and the "
    "ADX15 gate has been unavailable on both live sessions so far."
)


# ---------------------------------------------------------------------------
# Listed expiries from the DB
# ---------------------------------------------------------------------------

def listed_future_expiries(db: Session, symbol: str, asof: date) -> list[date]:
    """DISTINCT future expiry dates among the most recent tick of ok
    chain_snapshot rows (every row within _TICK_WINDOW of the newest one).

    Restricting to the latest tick matters: older snapshots can carry expiry
    dates the exchange has since corrected (e.g. pre-holiday-fix 2026-11-10).
    """
    base = db.query(ChainSnapshot).filter(
        ChainSnapshot.symbol == symbol, ChainSnapshot.status == "ok"
    )
    latest = base.order_by(ChainSnapshot.ts_ist.desc(), ChainSnapshot.id.desc()).first()
    if latest is None:
        return []
    try:
        window_start = (
            dt.datetime.fromisoformat(latest.ts_ist) - _TICK_WINDOW
        ).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        window_start = latest.ts_ist
    rows = (
        base.filter(ChainSnapshot.ts_ist >= window_start)
        .with_entities(ChainSnapshot.expiry)
        .distinct()
        .all()
    )
    out: set[date] = set()
    for (e,) in rows:
        try:
            d = date.fromisoformat(str(e))
        except (TypeError, ValueError):
            continue
        if d > asof:
            out.add(d)
    return sorted(out)


# ---------------------------------------------------------------------------
# Weekday derivation + weekly-ladder projection
# ---------------------------------------------------------------------------

def derive_expiry_weekday(listed: Sequence[date]) -> Optional[int]:
    """Modal weekday (Mon=0…Sun=6) of the listed expiries, or None when the
    list is empty.  Holiday-shifted expiries (e.g. a Monday where the Tuesday
    is a holiday) are a minority, so the mode recovers the nominal weekday.
    A tie goes to the weekday of the LATEST listed expiry among the tied ones
    (the most recent exchange behaviour)."""
    if not listed:
        return None
    counts = Counter(e.weekday() for e in listed)
    top = max(counts.values())
    tied = {wd for wd, c in counts.items() if c == top}
    for e in sorted(listed, reverse=True):
        if e.weekday() in tied:
            return e.weekday()
    return None  # unreachable


def project_weekly_expiries(
    weekday: int, start: date, end: date, known: Sequence[date] = ()
) -> list[date]:
    """Projected weekly expiries whose NOMINAL date lies in [start, end]:
    every `weekday` in that range, each shifted to the previous trading day
    when it is not a trading day (NSE's holiday rule).  A date is dropped
    when it, or any date in its ISO week, is already in `known` (the listed
    ladder): listed expiries take precedence, one weekly per week."""
    known_set = set(known)
    known_weeks = {k.isocalendar()[:2] for k in known}
    out: list[date] = []
    d = start
    while d.weekday() != weekday:
        d += timedelta(days=1)
    while d <= end:
        exp = d
        while not is_trading_day(exp):
            exp -= timedelta(days=1)
        # one weekly per week: skip any week the exchange already lists an
        # expiry in, so a listed shift we could not predict (special session,
        # unknown holiday) never gains a phantom projected twin
        if (exp not in known_set and exp not in out
                and exp.isocalendar()[:2] not in known_weeks):
            out.append(exp)
        d += timedelta(days=7)
    return sorted(out)


# ---------------------------------------------------------------------------
# Calendar build
# ---------------------------------------------------------------------------

@dataclass
class SessionDay:
    date: date
    weekday: str
    dtes: list[dict] = field(default_factory=list)       # [{dte, expiry, projected}]
    candidate: Optional[dict] = None                     # {expiry, dte, projected} | None
    eligible: bool = False
    calendar_unverified: bool = False

    def to_dict(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "weekday": self.weekday,
            "dtes": self.dtes,
            "candidate": self.candidate,
            "eligible": self.eligible,
            "calendar_unverified": self.calendar_unverified,
        }


def build_upcoming_calendar(
    start: date,
    days: int,
    listed: Sequence[date],
    fallback_weekday: Optional[int] = None,
) -> dict:
    """Sessions among the `days` calendar days starting at `start`.

    `listed` is the exchange's own expiry list (listed_future_expiries).
    NSE lists only a handful of weeklies ahead, so the weekly ladder is
    projected over the WHOLE range [start, horizon_end + window_max] — gaps
    inside the listed horizon included (e.g. a weekly two months out that is
    not yet listed) — from the derived weekday (or `fallback_weekday`, e.g.
    the config contract spec, when nothing is listed).  A projected expiry is
    dropped when its date, or any date in its ISO week, is already listed, so
    listed dates always take precedence (including holiday-shifted ones).
    Eligibility per session is select_expiry() — the evaluator's own dte gate
    code — over the combined ladder.
    """
    rule = dte_rule()
    horizon_end = start + timedelta(days=days - 1)

    wd = derive_expiry_weekday(listed)
    weekday_source = "derived_from_listed"
    if wd is None and fallback_weekday is not None:
        wd, weekday_source = int(fallback_weekday), "config_fallback"

    known = sorted(set(listed))
    projected: list[date] = []
    if wd is not None:
        # project over the whole range (NSE lists only ~4 weeklies ahead, so
        # unlisted weeklies can sit INSIDE the listed horizon); the ladder
        # must reach far enough that the last session still sees its full
        # [min,max] window.  known dates take precedence via dedupe.
        proj_end = horizon_end + timedelta(days=rule.window_max_days)
        projected = project_weekly_expiries(wd, start, proj_end, known)

    ladder: list[tuple[date, bool]] = [(e, False) for e in known] + [(e, True) for e in projected]
    ladder.sort()
    by_date = {e: proj for e, proj in ladder}
    all_expiries = [e for e, _ in ladder]

    sessions: list[SessionDay] = []
    d = start
    while d <= horizon_end:
        if is_trading_day(d):
            row = SessionDay(date=d, weekday=d.strftime("%a"),
                             calendar_unverified=d > CALENDAR_VERIFIED_THROUGH)
            for e in all_expiries:
                dte = (e - d).days  # the gate's day count: calendar days from decision date
                if rule.window_min_days <= dte <= rule.window_max_days:
                    row.dtes.append({"dte": dte, "expiry": e.isoformat(),
                                     "projected": by_date[e]})
            ch = select_expiry(d, all_expiries, rule)
            if ch.expiry is not None:
                row.candidate = {"expiry": ch.expiry.isoformat(), "dte": ch.dte,
                                 "projected": by_date[ch.expiry]}
                row.eligible = True
            sessions.append(row)
        d += timedelta(days=1)

    return {
        "start": start.isoformat(),
        "end": horizon_end.isoformat(),
        "days": days,
        "sessions": [s.to_dict() for s in sessions],
        "listed_expiries": [e.isoformat() for e in known],
        "projected_expiries": [e.isoformat() for e in projected],
        "expiry_weekday": None if wd is None else {
            "weekday": wd,
            "name": ("Monday", "Tuesday", "Wednesday", "Thursday",
                     "Friday", "Saturday", "Sunday")[wd],
            "source": weekday_source,
        },
        "dte_window": {"min": rule.window_min_days, "max": rule.window_max_days,
                       "target": rule.target_calendar_days, "tie_break": rule.tie_break,
                       "day_count": rule.day_count},
        "calendar_verified_through": CALENDAR_VERIFIED_THROUGH.isoformat(),
    }
