"""D1 — dated NIFTY contract-spec history 2021-01-01 → 2025-12-31.

Covers: the cited records in config.toml resolve to the circulars' values on
the right dates; the 2026-01-01 record is unchanged; lot-size transitions are
resolved per contract (exchange-printed lot, else the circular's old/new rule,
else unknown) and never inherited across records; the selector cross-checks
the dated lot with the exchange-printed lot (mismatch → REJECTED_DATA_QUALITY);
the experiment uses the per-contract lot.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

from backend.quant import contracts
from backend.quant.contracts import ContractSpecError, contract_lot_size, lot_size_for, spec_for
from backend.rules.experiment import _resolved_lot
from backend.rules.select import BhavcopyAdapter, select_for_session
from backend.rules.status import Status
from tests.test_rules_select import (DECISION, EXPIRY, SESSION, SPOT, T, _bhav_day, _engine, _live_chain,
                                     _sel)

ROOT = Path(__file__).resolve().parents[1]


def _nifty_history() -> list[dict]:
    return tomllib.loads((ROOT / "config.toml").read_text())["contracts"]["NIFTY"]["history"]


# ── 1. the records in config.toml ──────────────────────────────────────────────

class TestConfigRecords:

    @pytest.mark.parametrize("day,lot,step,weekday", [
        ("2021-01-01", 75, 50.0, "thursday"),       # NSE/FAOP/30449, 47854 ('present 75')
        ("2021-04-29", 75, 50.0, "thursday"),
        ("2021-07-23", 50, 50.0, "thursday"),       # all 75-lot contracts gone (NSE/FAOP/47854)
        ("2024-04-25", 50, 50.0, "thursday"),
        ("2024-04-26", 25, 50.0, "thursday"),       # NSE/FAOP/61415: all contracts from trade date 26-Apr-2024
        ("2024-11-19", 25, 50.0, "thursday"),
        ("2025-01-31", 75, 50.0, "thursday"),       # last 25-lot monthly expired 30-Jan-2025 (NSE/FAOP/64625)
        ("2025-09-01", 75, 50.0, "tuesday"),        # NSE/FAOP/68589, 68747
        ("2025-12-31", 65, 50.0, "tuesday"),        # NSE/FAOP/70616
        ("2026-01-01", 65, 50.0, "tuesday"),        # the pre-existing record
    ])
    def test_dated_values(self, day, lot, step, weekday):
        s = spec_for("NIFTY", day)
        assert (s.lot_size, s.strike_step, s.expiry_weekday_name, s.lot_size_mixed) == (lot, step, weekday, False)

    @pytest.mark.parametrize("day,old,new,last_old", [
        ("2021-04-30", 75, 50, dt.date(2021, 7, 22)),
        ("2021-07-22", 75, 50, dt.date(2021, 7, 22)),
        ("2024-11-20", 25, 75, None),                 # not monotone in expiry → printed lot only
        ("2025-01-30", 25, 75, None),
        ("2025-10-29", 75, 65, dt.date(2025, 12, 30)),
        ("2025-12-30", 75, 65, dt.date(2025, 12, 30)),
    ])
    def test_transition_windows_have_no_date_level_lot(self, day, old, new, last_old):
        s = spec_for("NIFTY", day)
        assert s.lot_size_mixed is True and s.lot_size is None
        assert (s.lot_size_old, s.lot_size_new, s.old_lot_last_expiry) == (old, new, last_old)
        assert s.strike_step == 50.0
        with pytest.raises(ContractSpecError, match="depends on the contract"):
            lot_size_for("NIFTY", day)

    def test_before_the_first_record_still_refuses(self):
        s = spec_for("NIFTY", "2020-12-31")
        assert s.covered is False and s.lot_size is None and s.strike_step is None
        with pytest.raises(ContractSpecError, match="earliest .* record is effective 2021-01-01"):
            lot_size_for("NIFTY", "2020-12-31")

    def test_the_2026_record_is_unchanged(self):
        recs = [r for r in _nifty_history() if r["effective_from"] == dt.date(2026, 1, 1)]
        assert len(recs) == 1
        assert recs[0] == {"effective_from": dt.date(2026, 1, 1), "lot_size": 65, "strike_step": 50}

    def test_every_d1_record_is_cited_with_an_nse_url(self):
        d1 = [r for r in _nifty_history() if r["effective_from"] < dt.date(2026, 1, 1)]
        assert len(d1) == 9
        for r in d1:
            assert r.get("note"), r["effective_from"]
            assert r.get("sources") and all(
                s["url"].startswith("https://nsearchives.nseindia.com/content/circulars/") and s["title"]
                for s in r["sources"]), r["effective_from"]

    def test_history_and_to_dict_are_json_serialisable(self):
        d = spec_for("NIFTY", "2021-05-03").to_dict()
        json.dumps(d)
        assert d["old_lot_last_expiry"] == "2021-07-22" and d["lot_size_mixed"] is True
        assert any(h["sources"] for h in d["history"])


# ── 2. per-contract lot resolution ─────────────────────────────────────────────

class TestContractLotSize:

    def test_outside_a_transition_the_spec_decides_and_printed_cross_checks(self):
        s = spec_for("NIFTY", "2024-06-03")
        assert contract_lot_size(s, "2024-06-13").lot_size == 25
        ok = contract_lot_size(s, "2024-06-13", [25, 25])
        assert ok.lot_size == 25 and ok.mismatch is None and "matches exchange-printed" in ok.source
        bad = contract_lot_size(s, "2024-06-13", [50])
        assert bad.lot_size is None and "25 vs exchange-printed lot 50" in bad.mismatch

    def test_printed_lot_decides_in_a_transition(self):
        s = spec_for("NIFTY", "2024-12-02")
        assert contract_lot_size(s, "2024-12-12", [25]).lot_size == 25
        assert contract_lot_size(s, "2025-01-02", [75]).lot_size == 75
        unknown = contract_lot_size(s, "2024-12-12")
        assert unknown.lot_size is None and unknown.mismatch is None and "phasing in" in unknown.source

    def test_rule_without_printed_lot_2021(self):
        s = spec_for("NIFTY", "2021-07-12")
        assert contract_lot_size(s, "2021-07-22").lot_size == 75
        assert contract_lot_size(s, "2021-07-29").lot_size == 50
        far = contract_lot_size(spec_for("NIFTY", "2021-05-03"), "2021-12-30")   # long-dated: not ruled
        assert far.lot_size is None and "more than 60 days" in far.source

    def test_rule_cross_checks_printed_2025(self):
        s = spec_for("NIFTY", "2025-11-03")
        assert contract_lot_size(s, "2025-11-18", [75]).lot_size == 75
        assert contract_lot_size(s, "2026-01-06", [65]).lot_size == 65
        assert contract_lot_size(s, "2025-11-18", [65]).mismatch

    def test_more_than_one_printed_lot_is_a_mismatch(self):
        assert contract_lot_size(spec_for("NIFTY", "2024-06-03"), "2024-06-13", [25, 50]).mismatch

    def test_transition_fields_are_not_inherited(self):
        # the 2024-11-20 record has no cut-off; the 2021 one must not leak into it
        hist = [{"effective_from": dt.date(2021, 1, 1), "lot_size": 75, "strike_step": 50},
                {"effective_from": dt.date(2021, 4, 30), "lot_size_mixed": True, "lot_size_new": 50,
                 "lot_size_old": 75, "old_lot_last_expiry": dt.date(2021, 7, 22)},
                {"effective_from": dt.date(2021, 7, 23), "lot_size": 50, "lot_size_mixed": False},
                {"effective_from": dt.date(2024, 11, 20), "lot_size_mixed": True, "lot_size_new": 75,
                 "lot_size_old": 25}]
        from tests.test_contracts import _settings_with_history
        cfg = _settings_with_history(hist)
        s = contracts.spec_for("NIFTY", "2024-12-02", cfg)
        assert s.lot_size_mixed and s.old_lot_last_expiry is None and s.lot_size_old == 25
        assert contracts.spec_for("NIFTY", "2022-01-03", cfg).lot_size == 50

    def test_simple_namespace_spec_works(self):
        ns = SimpleNamespace(strike_step=50.0, lot_size=65, multiplier=1.0)
        assert contract_lot_size(ns, EXPIRY).lot_size == 65
        assert contract_lot_size(ns, EXPIRY, [75]).mismatch


# ── 3. selector + experiment wiring ────────────────────────────────────────────

class TestSelectorLot:

    def test_live_chain_without_printed_lot_uses_the_spec(self):
        c = _sel()
        assert c.selected and c.lot_size == 65 and c.lot_size_source == "dated contract spec"

    def test_printed_lot_mismatch_rejects_data_quality(self):
        ch = _live_chain()
        ec = ch.chains[EXPIRY]
        rows = tuple(dataclasses.replace(r, lot_size=75) for r in ec.rows)
        ch2 = dataclasses.replace(ch, chains={EXPIRY: dataclasses.replace(ec, rows=rows)})
        c = _sel(ch2)
        assert c.status == Status.REJECTED_DATA_QUALITY
        assert "lot size" in c.reason and "65 vs exchange-printed lot 75" in c.reason

    def test_transition_spec_takes_the_printed_lot(self):
        ch = _live_chain()
        ec = ch.chains[EXPIRY]
        rows = tuple(dataclasses.replace(r, lot_size=75) for r in ec.rows)
        ch2 = dataclasses.replace(ch, chains={EXPIRY: dataclasses.replace(ec, rows=rows)})
        spec = SimpleNamespace(strike_step=50.0, lot_size=None, multiplier=1.0, lot_size_mixed=True,
                               lot_size_new=65, lot_size_old=75, old_lot_last_expiry=None, as_of=SESSION)
        c = _sel(ch2, spec=spec)
        assert c.selected and c.lot_size == 75 and "exchange-printed" in c.lot_size_source
        assert c.max_loss_inr_per_lot == pytest.approx(c.contractual_max_loss_pts * 75)

    def test_bhavcopy_adapter_carries_the_printed_lot(self, tmp_path):
        eng = _engine(tmp_path)
        _bhav_day(eng, SESSION, [dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 27)], SPOT)
        with eng.begin() as c:
            c.execute(text("UPDATE fo_bhavcopy_row SET lot_size = 65"))
        spec = spec_for("NIFTY", SESSION)
        ok = select_for_session(BhavcopyAdapter(eng), SESSION, T, spec)
        assert ok.selected and ok.lot_size == 65 and "matches exchange-printed" in ok.lot_size_source
        with eng.begin() as c:
            c.execute(text("UPDATE fo_bhavcopy_row SET lot_size = 75 WHERE expiry = :e"), {"e": EXPIRY.isoformat()})
        bad = select_for_session(BhavcopyAdapter(eng), SESSION, T, spec)
        assert bad.status == Status.REJECTED_DATA_QUALITY and "exchange-printed lot 75" in bad.reason

    def test_experiment_uses_the_resolved_lot(self):
        spec = SimpleNamespace(lot_size=None)
        assert _resolved_lot(SimpleNamespace(lot_size=75, lot_size_source="exchange-printed"), spec) == 75
        assert _resolved_lot(SimpleNamespace(lot_size=None, lot_size_source="unknown"), spec) is None
        assert _resolved_lot(SimpleNamespace(lot_size=None, lot_size_source=None),
                             SimpleNamespace(lot_size=65)) == 65
