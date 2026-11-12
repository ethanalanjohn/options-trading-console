"""
tests/test_s7_contracts.py — forecast/s7_contracts.py (S7 Design).

Pins the frozen pre-registration's sha256, and checks the result mappings,
the status rule and the authorisation rule on SYNTHETIC rows.  The DB test
uses a temp SQLite file with fixture rows (no market history).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest
import pytz

from backend.forecast import s7_contracts as SC

IST = pytz.timezone("Asia/Kolkata")


def test_prereg_is_frozen():
    assert SC.PREREG_PATH.exists()
    assert SC.prereg_sha256() == SC.PREREG_SHA256
    SC.check_prereg_frozen()
    text = SC.PREREG_PATH.read_text()
    for needle in ("STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1", "≥ 250", "PurgedWalkForward",
                   "ECE", "0.05", "REJECTED"):
        assert needle in text


def test_registry_config_carries_prereg_hash_and_refuses_edited_doc(tmp_path, monkeypatch):
    cfg = SC.registry_config(SC.MODEL_STRESS, model_cfg={"lambda_grid": list(SC.LAMBDA_GRID)}, features=["a", "b"],
                             walk_forward={"embargo": 3}, acceptance={"ece_max": 0.05})
    assert cfg["prereg_sha256"] == SC.PREREG_SHA256 and cfg["prereg_path"] == SC.PREREG_RELPATH
    assert SC.config_hash(cfg) == SC.config_hash(json.loads(json.dumps(cfg)))
    edited = tmp_path / "S7_PREREGISTRATION.md"
    edited.write_text(SC.PREREG_PATH.read_text() + "\nrelaxed criterion\n")
    monkeypatch.setattr(SC, "PREREG_PATH", edited)
    with pytest.raises(RuntimeError):
        SC.check_prereg_frozen()
    with pytest.raises(RuntimeError):
        SC.registry_config(SC.MODEL_STRESS, model_cfg={}, features=[], walk_forward={}, acceptance={})


def test_status_rule():
    ok = SC.Criterion("bss", "> 0", 0.1, True)
    bad = SC.Criterion("ece", "≤ 0.05", 0.09, False)
    none = SC.Criterion("coverage@0.15", "≤ 0.20", None, None, "only 12 forecasts")
    assert SC.decide_status([ok, none]) == SC.STATUS_CALIBRATED
    assert SC.decide_status([ok, bad, none]) == SC.STATUS_REJECTED
    assert SC.decide_status([]) == SC.STATUS_CALIBRATED


def test_result_mappings():
    ts = IST.localize(dt.datetime(2026, 11, 12, 15, 0))
    p = SC.PointInTimeProbability("STRESS_TRANSITION_3S_V1", 1, "ab" * 32, 0.12, True, ts, dt.date(2026, 11, 11), "ok")
    fi = p.to_forecast_input("stress")
    assert fi.value == 0.12 and fi.calibrated and fi.as_of == ts and fi.unavailable_reason is None
    assert fi.model_id == p.model_ref == "STRESS_TRANSITION_3S_V1@v1#abababababab"
    rd = p.to_reading()
    assert rd.value == 0.12 and rd.calibrated and rd.as_of == ts
    u = SC.unavailable(SC.MODEL_TOUCH, "cd" * 32, "no selected strikes", ts)
    assert not u.available and u.to_forecast_input("touch").unavailable_reason == "no selected strikes"
    nc = SC.PointInTimeProbability("X", 1, "ef" * 32, 0.3, False, ts, None, "registry status REJECTED: not authorised")
    assert not nc.available and nc.to_forecast_input("x").unavailable_reason.startswith("registry status")
    ev = SC.unavailable(SC.MODEL_EV, "00" * 32, "costs unavailable", ts, ev=True)
    assert isinstance(ev, SC.EVResult) and ev.to_forecast_input("ev").unavailable_reason == "costs unavailable"
    d = p.to_dict()
    assert d["as_of"] == ts.isoformat() and d["features_through"] == "2026-11-11"


def test_feature_vector_and_pit_cut():
    ts = IST.localize(dt.datetime(2026, 11, 12, 15, 0))
    ss = [dt.date(2026, 11, 10), dt.date(2026, 11, 11), dt.date(2026, 11, 12)]
    assert SC.pit_cut(ts, ss) == dt.date(2026, 11, 11)                                    # 15:00 D → D−1
    assert SC.pit_cut(IST.localize(dt.datetime(2026, 11, 12, 15, 30)), ss) == dt.date(2026, 11, 12)
    assert SC.pit_cut(IST.localize(dt.datetime(2026, 11, 10, 9, 0)), ss) is None
    with pytest.raises(ValueError):
        SC.pit_cut(dt.datetime(2026, 11, 12, 15, 0), ss)
    fv = SC.FeatureVector(ts, dt.date(2026, 11, 12), dt.date(2026, 11, 11), {"a": 1.0, "b": 2.0})
    assert fv.complete and fv.vector(["b", "a"]) == [2.0, 1.0]
    bad = SC.FeatureVector(ts, dt.date(2026, 11, 12), None, {"a": 1.0}, missing={"b": "no VIX close"})
    assert not bad.complete
    with pytest.raises(ValueError):
        bad.vector(["a", "b"])


class _Row:
    def __init__(self, id, status, ends, prereg=SC.PREREG_SHA256):
        self.id, self.status = id, status
        self.config_json = json.dumps({"prereg_sha256": prereg})
        self.metrics_json = json.dumps({"authorisation": {"target_end_dates": ends}})


def test_authorise_calibrated():
    ends = [f"2024-01-{d:02d}" for d in range(1, 29)] * 10        # 280 dates
    D = dt.date(2024, 2, 1)
    assert SC.authorise_calibrated(None, D).authorised is False
    assert SC.authorise_calibrated(_Row(1, "REJECTED", ends), D).authorised is False
    a = SC.authorise_calibrated(_Row(2, "CALIBRATED", ends), D)
    assert a.authorised and a.n_oos_before == 280 and a.registry_id == 2
    assert SC.authorise_calibrated(_Row(3, "CALIBRATED", ends), dt.date(2024, 1, 2)).authorised is False
    assert "pre-registration" in SC.authorise_calibrated(_Row(4, "CALIBRATED", ends, "ff" * 32), D).reason
    assert SC.authorise_calibrated(_Row(5, "CALIBRATED", ends[:100]), D).authorised is False


def test_oos_report_registry_metrics_and_seed():
    rows = [SC.OOSRow(dt.date(2024, 1, 2), dt.date(2024, 1, 5), 0.1, 0, 0.1, 0),
            SC.OOSRow(dt.date(2024, 1, 3), dt.date(2024, 1, 8), 0.2, 1, 0.1, 0)]
    rep = SC.OOSReport("STRESS_TRANSITION_3S_V1", 1, {"prereg_sha256": SC.PREREG_SHA256}, [], {"n": 2},
                       [SC.Criterion("n_oos", "≥ 250", 2, False)], rows)
    m = rep.registry_metrics()
    json.dumps(m)
    assert rep.status == "REJECTED" and m["authorisation"]["target_end_dates"] == ["2024-01-05", "2024-01-08"]
    assert rep.trained_until() == dt.date(2024, 1, 8)
    assert SC.seed_for("X", dt.date(2024, 1, 2)) == SC.seed_for("X", dt.date(2024, 1, 2))
    assert SC.seed_for("X", dt.date(2024, 1, 2)) != SC.seed_for("Y", dt.date(2024, 1, 2))


def test_default_splitter_first_fold_on_first_2023_session():
    ss = [dt.date(2022, 12, 28), dt.date(2022, 12, 29), dt.date(2022, 12, 30), dt.date(2023, 1, 2), dt.date(2023, 1, 3)]
    sp = SC.default_splitter(ss, 3)
    assert sp.first_train_sessions == 3 and sp.test_sessions == 63 and sp.embargo_sessions == 3
    with pytest.raises(ValueError):
        SC.default_splitter(ss[:3], 3)


def test_research_data_on_fixture_db(tmp_path):
    from backend.history.store import make_engine
    p = tmp_path / "fixture.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL)")
    c.execute("CREATE TABLE india_vix_daily (date TEXT, close REAL)")
    c.execute("CREATE TABLE fo_bhavcopy_row (symbol TEXT, trade_date TEXT)")
    c.executemany("INSERT INTO daily_ohlc VALUES ('NIFTY', ?, 100, 101, 99, ?)",
                  [("2030-01-01", 100.0), ("2030-01-02", 101.0), ("2030-01-03", None)])
    c.executemany("INSERT INTO india_vix_daily VALUES (?, ?)", [("2030-01-01", 15.0), ("2030-01-02", 16.0)])
    c.execute("INSERT INTO fo_bhavcopy_row VALUES ('NIFTY', '2030-01-06')")
    c.commit(); c.close()
    rd = SC.ResearchData(make_engine(p, read_only=True))
    assert rd.sessions() == [dt.date(2030, 1, 1), dt.date(2030, 1, 2), dt.date(2030, 1, 3), dt.date(2030, 1, 6)]
    assert rd.closes() == {dt.date(2030, 1, 1): 100.0, dt.date(2030, 1, 2): 101.0}
    assert rd.vix_closes()[dt.date(2030, 1, 2)] == 16.0
    assert rd.stress_labels_cached() is None and rd.research_meta() == {} and rd.spot_samples() == []
    assert [b.date for b in rd.daily_bars()] == [dt.date(2030, 1, 1), dt.date(2030, 1, 2)]
