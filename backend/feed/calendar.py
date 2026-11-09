"""
feed/calendar.py — NSE trading calendar and expiry resolution.

Key market facts (verified Jul 2026):
  - NIFTY weekly expiry: Tuesday (changed from Thursday on 1 Sep 2025)
  - NIFTY monthly expiry: last Tuesday of the month
  - Holiday rule: expiry shifts to the PREVIOUS trading day
  - BANKNIFTY: monthly only (no weeklies since Nov 2024), last Tuesday

Users should verify and update NSE_HOLIDAYS when NSE publishes the annual list.
"""
from __future__ import annotations
import calendar as _cal
from datetime import date, timedelta
from functools import lru_cache
from typing import Optional

# ---------------------------------------------------------------------------
# Holiday list — update annually from the official NSE circular
# ---------------------------------------------------------------------------
# 2025 NSE trading holidays
_HOLIDAYS_2025: set[date] = {
    date(2025, 2, 26),   # Mahashivratri
    date(2025, 3, 14),   # Holi
    date(2025, 4, 10),   # Good Friday
    date(2025, 4, 14),   # Dr. Ambedkar Jayanti
    date(2025, 4, 18),   # Good Friday (Western)
    date(2025, 5, 1),    # Maharashtra Day
    date(2025, 8, 15),   # Independence Day
    date(2025, 8, 27),   # Ganesh Chaturthi
    date(2025, 10, 2),   # Gandhi Jayanti / Dussehra
    date(2025, 10, 24),  # Diwali Laxmi Puja
    date(2025, 11, 5),   # Gurunanak Jayanti
    date(2025, 12, 25),  # Christmas
}

# 2026 NSE trading holidays (verify against NSE circular)
_HOLIDAYS_2026: set[date] = {
    date(2026, 1, 26),   # Republic Day
    date(2026, 3, 17),   # Holi
    date(2026, 4, 2),    # Gudi Padwa
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Dr. Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 8, 15),   # Independence Day (Saturday — verify Sat trading)
    date(2026, 9, 4),    # Ganesh Chaturthi
    date(2026, 10, 2),   # Gandhi Jayanti
    date(2026, 10, 23),  # Diwali Laxmi Puja
    date(2026, 11, 5),   # Gurunanak Jayanti
    date(2026, 12, 25),  # Christmas
}

NSE_HOLIDAYS: set[date] = _HOLIDAYS_2025 | _HOLIDAYS_2026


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


def nifty_monthly_expiry(year: int, month: int) -> date:
    """Last Tuesday of the month, rolling back to the previous trading day
    if the natural Tuesday is a NSE holiday."""
    d = _last_weekday_of_month(year, month, weekday=1)  # Tuesday = 1
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def nifty_weekly_expiries_in_month(year: int, month: int) -> list[date]:
    """All Tuesdays in (year, month), each resolved to the previous trading
    day if the Tuesday itself is a holiday.  Returns a sorted list."""
    result: list[date] = []
    d = date(year, month, 1)
    # advance to first Tuesday
    while d.weekday() != 1:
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
    """True if d is a NIFTY expiry day (any weekly or monthly Tuesday expiry)."""
    if d.weekday() != 1:                       # must be a Tuesday
        # could still be a Monday rollback of a Tuesday holiday
        pass
    # check if d is any upcoming weekly expiry
    exps = nifty_weekly_expiries_in_month(d.year, d.month)
    return d in exps


def is_nse_open_now(now_ist) -> bool:  # type: ignore[valid-type]
    """True if the NSE is currently in its trading session (09:15–15:30 IST)."""
    from datetime import time as dtime
    return is_trading_day(now_ist.date()) and dtime(9, 15) <= now_ist.time() <= dtime(15, 30)
