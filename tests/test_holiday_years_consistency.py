"""
tests/test_holiday_years_consistency.py — the two "holiday list complete"
year sets (the rules experiment's CALENDAR_COMPLETE_YEARS and vol history's
HOLIDAY_LIST_COMPLETE_YEARS) must agree, and every year either claims complete
must have its full NSE holiday circular loaded in backend/feed/calendar.py
(the per-year source set _HOLIDAYS_<year>, not the runtime-mutable
NSE_HOLIDAYS).  A year is added to both only when its circular is in.
"""
from __future__ import annotations

from backend.feed import calendar as cal
from backend.history.vol_features import HOLIDAY_LIST_COMPLETE_YEARS
from backend.rules.experiment import CALENDAR_COMPLETE_YEARS

# an NSE trading-holiday circular lists ~14-16 weekday closures (2025: 14,
# 2026: 16); a one- or two-date set is a placeholder, not a complete year
MIN_HOLIDAYS_PER_COMPLETE_YEAR = 10


def test_complete_year_sets_are_equal():
    assert set(CALENDAR_COMPLETE_YEARS) == set(HOLIDAY_LIST_COMPLETE_YEARS)


def test_every_complete_year_has_its_full_circular_loaded():
    for y in sorted(set(CALENDAR_COMPLETE_YEARS) | set(HOLIDAY_LIST_COMPLETE_YEARS)):
        src = getattr(cal, f"_HOLIDAYS_{y}", None)
        assert src is not None, f"{y}: claimed complete but backend/feed/calendar.py has no _HOLIDAYS_{y}"
        assert all(d.year == y for d in src), f"_HOLIDAYS_{y} holds dates from another year"
        assert len(src) >= MIN_HOLIDAYS_PER_COMPLETE_YEAR, (
            f"{y}: claimed complete but _HOLIDAYS_{y} has only {len(src)} date(s) — a placeholder, "
            "not the NSE circular")


def test_2027_not_claimed_complete_before_its_circular():
    # NSE 2027 trading-holiday circular pending (_HOLIDAYS_2027 is a placeholder);
    # remove this test in the change that loads the full circular
    assert len(cal._HOLIDAYS_2027) < MIN_HOLIDAYS_PER_COMPLETE_YEAR
    assert 2027 not in set(CALENDAR_COMPLETE_YEARS) | set(HOLIDAY_LIST_COMPLETE_YEARS)
