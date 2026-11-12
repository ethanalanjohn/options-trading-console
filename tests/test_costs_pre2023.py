"""
tests/test_costs_pre2023.py — D3: the cost schedule before 2023-04-01.

  * every component's rate on sample dates 2021-01-01 .. 2023-03-31, each from
    its cited record (no value back-filled from a later record)
  * coverage start: first fully covered date stays 2023-04-01.  NSE/FA/56129
    (24 Mar 2023) shows Rs 0.01/crore IPFT only as the "existing" value of a
    circular effective 1 Apr 2023; by the file's precedents (nse_txn under
    NSE/FA/46730, STT exercise under NSE/FATAX/32385) an "existing" value is
    not recorded from the circular's publication date, so no record is added
    (integrator decision 2026-11-12; a policy change is the user's call)
  * the remaining gap (2021-01-01 .. 2023-03-31, nse_ipft only) still refuses
  * every record is unchanged

Reads backend/rules/definitions/costs_in_fo.toml only; no DB.
"""
from __future__ import annotations

import datetime as dt

import pytest

from backend.rules import costs_dated as C

SCHED = C.load_schedule()
D = dt.date


# (date, component) -> expected value, each traceable to one record of the file
@pytest.mark.parametrize("date,expected", [
    (D(2021, 1, 1), {"brokerage": 20.0, "stt_sell_premium": 0.0005, "stt_exercise_intrinsic": 0.00125,
                     "nse_txn": 0.00053, "sebi_fee": 0.0000005, "stamp_duty_buy": 0.00003, "gst": 0.18}),
    (D(2021, 3, 31), {"sebi_fee": 0.0000005, "nse_txn": 0.00053}),          # last day of SEBI 50% window
    (D(2021, 4, 1), {"sebi_fee": 0.000001}),                                # full SEBI fee again
    (D(2021, 6, 1), {"sebi_fee": 0.000001}),                                # no June-2021 change recorded
    (D(2022, 6, 15), {"brokerage": 20.0, "stt_sell_premium": 0.0005, "nse_txn": 0.00053,
                      "sebi_fee": 0.000001, "stamp_duty_buy": 0.00003, "gst": 0.18}),
    (D(2023, 3, 31), {"nse_txn": 0.00053, "stt_sell_premium": 0.0005}),
    (D(2023, 4, 1), {"nse_ipft": 0.000005, "nse_txn": 0.0005, "stt_sell_premium": 0.000625}),
])
def test_rates_on_sample_dates(date, expected):
    for comp, v in expected.items():
        r = SCHED.record_on(comp, date)
        assert r is not None, f"{comp} uncovered on {date}"
        assert r.value == v, (comp, date, r.value)
        assert r.effective_from <= date


def test_coverage_starts_2023_04_01():
    assert SCHED.first_covered_date() == D(2023, 4, 1)
    ok, bad = SCHED.coverage([D(2023, 3, 24), D(2023, 3, 31), D(2023, 4, 1)])
    assert ok == [D(2023, 4, 1)]
    assert bad == {D(2023, 3, 24): ("nse_ipft",), D(2023, 3, 31): ("nse_ipft",)}


@pytest.mark.parametrize("date", [D(2021, 1, 1), D(2021, 6, 1), D(2022, 1, 3), D(2022, 12, 30), D(2023, 3, 24), D(2023, 3, 31)])
def test_remaining_gap_refuses_nse_ipft_only(date):
    with pytest.raises(C.CostsUnavailable) as ei:
        SCHED.rates_on(date)
    assert tuple(ei.value.missing) == ("nse_ipft",)
    assert "no cited start date" in str(ei.value)    # the gap reason is surfaced
    with pytest.raises(C.CostsUnavailable):
        C.order_costs(SCHED, date, [C.Fill("short_put", "sell", 10.0, 65.0)])


def test_before_2021_still_refuses_more_components():
    with pytest.raises(C.CostsUnavailable) as ei:
        SCHED.rates_on(D(2020, 12, 31))
    assert set(ei.value.missing) == {"nse_txn", "nse_ipft"}


def test_nse_ipft_records_and_gap_unchanged():
    assert [(r.effective_from, r.value) for r in SCHED.records("nse_ipft")] == [
        (D(2023, 4, 1), 0.000005), (D(2026, 3, 1), 0.000000001)]
    gap = [g for g in SCHED.gaps if g["component"] == "nse_ipft"]
    assert gap == [gap[0]] and gap[0]["before"] == "2023-04-01"


def test_pre_d3_records_unchanged():
    """Every non-IPFT record keeps its value and date."""
    before_d3 = {
        "brokerage": [(D(2020, 12, 2), 20.0), (D(2024, 10, 12), 20.0)],
        "stt_sell_premium": [(D(2016, 6, 1), 0.0005), (D(2023, 4, 1), 0.000625), (D(2024, 10, 1), 0.001),
                             (D(2026, 4, 1), 0.0015)],
        "stt_exercise_intrinsic": [(D(2016, 6, 1), 0.00125), (D(2026, 4, 1), 0.0015)],
        "nse_txn": [(D(2021, 1, 1), 0.00053), (D(2023, 4, 1), 0.0005), (D(2024, 4, 1), 0.000495),
                    (D(2024, 10, 1), 0.0003503), (D(2026, 3, 1), 0.000355299)],
        "sebi_fee": [(D(2019, 4, 1), 0.000001), (D(2020, 6, 1), 0.0000005), (D(2021, 4, 1), 0.000001)],
        "stamp_duty_buy": [(D(2020, 7, 1), 0.00003)],
        "gst": [(D(2017, 7, 1), 0.18)],
    }
    for comp, want in before_d3.items():
        assert [(r.effective_from, r.value) for r in SCHED.records(comp)] == want, comp
