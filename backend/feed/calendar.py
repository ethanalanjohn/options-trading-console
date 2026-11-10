"""
feed/calendar.py — NSE trading calendar and expiry resolution.

Key market facts (verified Jul 2026):
  - NIFTY weekly expiry: Tuesday (changed from Thursday on 1 Sep 2025) —
    read from config.toml [contracts.NIFTY].expiry_weekday, not hardcoded
  - NIFTY monthly expiry: last expiry weekday of the month
  - Holiday rule: expiry shifts to the PREVIOUS trading day
  - BANKNIFTY: monthly only (no weeklies since Nov 2024), last Tuesday

Users should verify and update NSE_HOLIDAYS when NSE publishes the annual list.
"""
from __future__ import annotations
import calendar as _cal
import datetime as _dt
from datetime import date, timedelta
from functools import lru_cache
from typing import Iterable, Optional

# ---------------------------------------------------------------------------
# Holiday list — update annually from the official NSE circular
# ---------------------------------------------------------------------------
# Both lists below were reconciled on 2026-11-09 against (a) every day NIFTY
# actually printed a daily bar from Jan 2025 onward and (b) the expiry dates
# the exchange itself lists.  The previous 2026 list had been copied from 2025
# and was wrong on 16 dates, which made the app skip real trading days and
# request expiries (e.g. 2026-11-10, 2026-11-24) that do not exist.
#
# 2025 NSE trading holidays
_HOLIDAYS_2025: set[date] = {
    date(2025, 2, 26),   # Mahashivratri
    date(2025, 3, 14),   # Holi
    date(2025, 3, 31),   # Id-Ul-Fitr
    date(2025, 4, 10),   # Mahavir Jayanti
    date(2025, 4, 14),   # Dr. Ambedkar Jayanti
    date(2025, 4, 18),   # Good Friday
    date(2025, 5, 1),    # Maharashtra Day
    date(2025, 8, 15),   # Independence Day
    date(2025, 8, 27),   # Ganesh Chaturthi
    date(2025, 10, 2),   # Gandhi Jayanti / Dussehra
    date(2025, 10, 21),  # Diwali Laxmi Pujan (Muhurat session only)
    date(2025, 10, 22),  # Diwali Balipratipada
    date(2025, 11, 5),   # Gurunanak Jayanti
    date(2025, 12, 25),  # Christmas
}

# 2026 NSE trading holidays
_HOLIDAYS_2026: set[date] = {
    date(2026, 1, 15),   # Municipal elections (Maharashtra)
    date(2026, 1, 26),   # Republic Day
    date(2026, 3, 3),    # Holi
    date(2026, 3, 26),   # Ram Navami
    date(2026, 3, 31),   # Mahavir Jayanti
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Dr. Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 5, 28),   # Bakri Id
    date(2026, 6, 26),   # Muharram
    date(2026, 9, 14),   # Ganesh Chaturthi
    date(2026, 10, 2),   # Gandhi Jayanti
    date(2026, 10, 20),  # Dussehra
    date(2026, 11, 10),  # Diwali Balipratipada   (weekly expiry moved to 9 Nov)
    date(2026, 11, 24),  # Gurunanak Jayanti      (monthly expiry moved to 23 Nov)
    date(2026, 12, 25),  # Christmas
}

# 2027: only what the exchange's own expiry list already implies.  Add the
# full list when NSE publishes the circular; until then expiries are taken
# from the exchange list at runtime (see resolve_expiry), not from this file.
_HOLIDAYS_2027: set[date] = {
    date(2027, 1, 26),   # Republic Day           (monthly expiry moved to 25 Jan)
}

NSE_HOLIDAYS: set[date] = _HOLIDAYS_2025 | _HOLIDAYS_2026 | _HOLIDAYS_2027


def add_holiday(d: date) -> None:
    """Programmatically add a holiday (e.g., from the admin UI)."""
    NSE_HOLIDAYS.add(d)


def remove_holiday(d: date) -> None:
    NSE_HOLIDAYS.discard(d)


# ---------------------------------------------------------------------------
# Core helpers
# ---------------------------------------------------------------------------

def is_weekend(d: date) -> bool:
    return d.weekday() >= 5  # Saturday=5, Sunday=6


def is_holiday(d: date) -> bool:
    return d in NSE_HOLIDAYS


def is_trading_day(d: date) -> bool:
    """True iff the NSE is open on this date."""
    return not is_weekend(d) and not is_holiday(d)


def previous_trading_day(d: date) -> date:
    """Last trading day strictly before d."""
    prev = d - timedelta(days=1)
    while not is_trading_day(prev):
        prev -= timedelta(days=1)
    return prev


def next_trading_day(d: date) -> date:
    """First trading day strictly after d."""
    nxt = d + timedelta(days=1)
    while not is_trading_day(nxt):
        nxt += timedelta(days=1)
    return nxt


def trading_days_between(start: date, end: date) -> int:
    """Count of trading days in [start, end), i.e. start inclusive, end exclusive."""
    count = 0
    d = start
    while d < end:
        if is_trading_day(d):
            count += 1
        d += timedelta(days=1)
    return count


# ---------------------------------------------------------------------------
# Weighted DTE (§1.7)
# ---------------------------------------------------------------------------

def dte_effective(start: date, expiry: date, weekend_weight: float = 0.45) -> float:
    """Weighted time from start to expiry in 252-unit years.

    Trading days count as 1.0; Saturdays, Sundays, and holidays count as
    `weekend_weight` (default 0.45, calibrated).  This is used in every
    Black-76 pricing call so theta is never blind to the weekend effect.
    """
    total = 0.0
    d = start
    while d < expiry:
        d += timedelta(days=1)
        if is_weekend(d) or is_holiday(d):
            total += weekend_weight
        else:
            total += 1.0
    return total / 252.0


# ---------------------------------------------------------------------------
# Expiry resolution
# ---------------------------------------------------------------------------

def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of `weekday` (Mon=0…Sun=6) in (year, month)."""
    last_day = _cal.monthrange(year, month)[1]
    d = date(year, month, last_day)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def expiry_weekday(symbol: Optional[str] = None) -> int:
    """The contract's expiry weekday (Monday = 0) from config.toml
    [contracts.<symbol>].expiry_weekday — Tuesday for NIFTY since Sep 2025.
    Raises ContractSpecError when config does not state it."""
    from backend.quant.contracts import expiry_weekday_for
    return expiry_weekday_for(symbol)


def nifty_monthly_expiry(year: int, month: int, weekday: Optional[int] = None) -> date:
    """Last expiry weekday of the month (contract spec; Tuesday for NIFTY),
    rolling back to the previous trading day if that day is a NSE holiday."""
    wd = expiry_weekday() if weekday is None else int(weekday)
    d = _last_weekday_of_month(year, month, weekday=wd)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def nifty_weekly_expiries_in_month(year: int, month: int, weekday: Optional[int] = None) -> list[date]:
    """All expiry weekdays (contract spec; Tuesdays for NIFTY) in (year,
    month), each resolved to the previous trading day if the day itself is a
    holiday.  Returns a sorted list."""
    wd = expiry_weekday() if weekday is None else int(weekday)
    result: list[date] = []
    d = date(year, month, 1)
    # advance to the first expiry weekday
    while d.weekday() != wd:
        d += timedelta(days=1)
    while d.month == month:
        exp = d
        while not is_trading_day(exp):
            exp -= timedelta(days=1)
        if exp not in result:
            result.append(exp)
        d += timedelta(days=7)
    return sorted(result)


def upcoming_monthly_expiries(from_date: date, n: int = 3) -> list[date]:
    """Return the next `n` NIFTY monthly expiry dates on or after from_date."""
    results: list[date] = []
    year, month = from_date.year, from_date.month
    while len(results) < n:
        exp = nifty_monthly_expiry(year, month)
        if exp >= from_date:
            results.append(exp)
        month += 1
        if month > 12:
            month = 1
            year += 1
    return results


def upcoming_weekly_expiries(from_date: date, n: int = 5) -> list[date]:
    """Return the next `n` NIFTY weekly (Tuesday) expiry dates on or after from_date."""
    results: list[date] = []
    year, month = from_date.year, from_date.month
    while len(results) < n:
        for exp in nifty_weekly_expiries_in_month(year, month):
            if exp >= from_date and exp not in results:
                results.append(exp)
                if len(results) == n:
                    break
        month += 1
        if month > 12:
            month = 1
            year += 1
    return sorted(results)[:n]


def nearest_expiry(
    from_date: date,
    expiry_type: str = "monthly",
    target_dte: Optional[int] = None,
) -> date:
    """Pick the best expiry for a new entry.

    expiry_type: "monthly" | "weekly"
    target_dte:  target trading days to expiry.  If None, uses 21 for monthly, 5 for weekly.

    Picks the future expiry whose trading-day DTE is closest to target_dte,
    but never the expiry on the same day (you can't enter a trade expiring today).
    """
    if target_dte is None:
        target_dte = 21 if expiry_type == "monthly" else 5

    candidates = (
        upcoming_monthly_expiries(from_date, n=3)
        if expiry_type == "monthly"
        else upcoming_weekly_expiries(from_date, n=6)
    )
    # exclude today's expiry
    candidates = [e for e in candidates if e > from_date]
    if not candidates:
        raise RuntimeError(f"No future {expiry_type} expiry found from {from_date}")

    return min(
        candidates,
        key=lambda e: abs(trading_days_between(from_date, e) - target_dte),
    )


# ---------------------------------------------------------------------------
# Expiry-Tuesday detection (used by scheduler to add extra refreshes)
# ---------------------------------------------------------------------------

def is_expiry_tuesday(d: date) -> bool:
    """True if d is a NIFTY expiry day (any weekly or monthly expiry on the
    contract's expiry weekday, or its holiday roll-back).  The name predates
    the configurable weekday and is kept for the scheduler."""
    exps = nifty_weekly_expiries_in_month(d.year, d.month)
    return d in exps


SESSION_OPEN = _dt.time(9, 15)
SESSION_CLOSE = _dt.time(15, 30)
# The exchange keeps publishing the closing print for a few minutes after the
# close; rows stamped in (SESSION_CLOSE, CLOSING_PRINT_GRACE] are "the close".
CLOSING_PRINT_GRACE = _dt.time(15, 45)


def is_nse_open_now(now_ist) -> bool:  # type: ignore[valid-type]
    """True if the NSE is currently in its trading session (09:15–15:30 IST)."""
    return is_trading_day(now_ist.date()) and SESSION_OPEN <= now_ist.time() <= SESSION_CLOSE


def last_market_moment(now_ist: _dt.datetime) -> _dt.datetime:
    """The most recent instant at which the market was open.

    During a session this is `now_ist` itself; otherwise it is 15:30 IST on
    the latest trading day whose session has already ended.  Data "age" must
    be measured against this, not the wall clock: at 22:00 a 15:30 snapshot is
    as fresh as data can be, while a 14:00 snapshot is 90 minutes behind.
    """
    if is_nse_open_now(now_ist):
        return now_ist
    d = now_ist.date()
    if not (is_trading_day(d) and now_ist.time() > SESSION_CLOSE):
        d = previous_trading_day(d)
    return now_ist.replace(
        year=d.year, month=d.month, day=d.day,
        hour=SESSION_CLOSE.hour, minute=SESSION_CLOSE.minute, second=0, microsecond=0,
    )


def last_completed_session_date(now_ist: _dt.datetime, settle: _dt.time = _dt.time(16, 15)) -> date:
    """Date of the latest session whose daily bar should already be stored.

    `settle` leaves room for the 16:00 end-of-day job to run before today's
    bar is expected.
    """
    d = now_ist.date()
    if is_trading_day(d) and now_ist.time() >= settle:
        return d
    return previous_trading_day(d)


def market_age_seconds(ts_ist: str | _dt.datetime, now_ist: _dt.datetime) -> float:
    """Seconds of *market time we could have had data for* since `ts_ist`.

    0 when `ts_ist` is at or after the last market moment (e.g. the exchange's
    15:40 closing print viewed that evening).  `ts_ist` may be an ISO string;
    naive values are taken to be IST.  Raises ValueError on an unparseable
    string so callers can fail closed.
    """
    ts = _dt.datetime.fromisoformat(ts_ist) if isinstance(ts_ist, str) else ts_ist
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=now_ist.tzinfo)
    return max(0.0, (last_market_moment(now_ist) - ts).total_seconds())


# ---------------------------------------------------------------------------
# Exchange-listed expiries (authoritative) with calendar fallback
# ---------------------------------------------------------------------------

def monthly_expiries_from_listed(listed: Iterable[date]) -> list[date]:
    """The monthly contract is the last listed expiry in each calendar month."""
    last: dict[tuple[int, int], date] = {}
    for e in listed:
        key = (e.year, e.month)
        if key not in last or e > last[key]:
            last[key] = e
    return sorted(last.values())


def resolve_expiry(
    from_date: date,
    expiry_type: str = "monthly",
    target_dte: Optional[int] = None,
    listed: Optional[Iterable[date]] = None,
) -> date:
    """Like nearest_expiry(), but prefers the exchange's own expiry list.

    `listed` is whatever the feed returned from expiries().  When it has at
    least one future date we choose from it, so a wrong or missing holiday in
    this file can no longer make us ask for an expiry that does not exist.
    Falls back to the calendar rules when the list is empty.
    """
    if target_dte is None:
        target_dte = 21 if expiry_type == "monthly" else 5

    future = sorted({e for e in (listed or []) if e > from_date})
    if not future:
        return nearest_expiry(from_date, expiry_type=expiry_type, target_dte=target_dte)

    if expiry_type == "monthly":
        candidates = [e for e in monthly_expiries_from_listed(future)][:3]
    else:
        candidates = future[:6]

    return min(
        candidates,
        key=lambda e: abs(trading_days_between(from_date, e) - target_dte),
    )
