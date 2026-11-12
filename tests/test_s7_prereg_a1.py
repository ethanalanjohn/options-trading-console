"""
tests/test_s7_prereg_a1.py — pre-registration amendment A1 (2026-11-13, frozen
before the re-evaluations it governs).

Pins: the amendment's sha256 and its presence in every registry config, the
authorisation-matching rule it defines (§4), and the registration guards (§5):
an evaluation run with a non-pre-registered λ grid, n_paths or embargo is
REFUSED by register_report, while the frozen values pass.
"""
from __future__ import annotations

import datetime as dt

import pytest

from backend.forecast import s7_contracts as SC


def test_amendment_is_frozen_and_recorded_in_every_config():
    assert SC.PREREG_A1_PATH.exists()
    import hashlib
    assert hashlib.sha256(SC.PREREG_A1_PATH.read_bytes()).hexdigest() == SC.PREREG_A1_SHA256
    SC.check_prereg_frozen()
    text = SC.PREREG_A1_PATH.read_text()
    for needle in ("index(D) − 1", "No acceptance criterion", "authorisation_matching", "never defaulted",
                   "z_mean", "REJECTED", "stated approximation"):
        assert needle in text, needle
    cfg = SC.registry_config(SC.MODEL_STRESS, model_cfg={"lambda_grid": list(SC.LAMBDA_GRID)}, features=["a"],
                             walk_forward={"embargo_sessions": 3}, acceptance={})
    assert cfg["prereg_amendments"] == [{"path": SC.PREREG_A1_RELPATH, "sha256": SC.PREREG_A1_SHA256}]
    assert cfg["authorisation_matching"] == SC.AUTHORISATION_MATCHING


def test_edited_amendment_refuses_fit(tmp_path, monkeypatch):
    edited = tmp_path / "S7_PREREGISTRATION_A1.md"
    edited.write_text(SC.PREREG_A1_PATH.read_text() + "\nrelaxed\n")
    monkeypatch.setattr(SC, "PREREG_A1_PATH", edited)
    with pytest.raises(RuntimeError, match="amendment"):
        SC.check_prereg_frozen()
    monkeypatch.setattr(SC, "PREREG_A1_PATH", tmp_path / "missing.md")
    with pytest.raises(RuntimeError, match="missing"):
        SC.check_prereg_frozen()


def test_frozen_param_violations_finds_overrides_wherever_they_sit():
    ok = {"model_id": SC.MODEL_STRESS[0],
          "model": {"lambda_grid": list(SC.LAMBDA_GRID),
                    "lambda_selection": {"embargo_sessions": 3}},
          "walk_forward": {"embargo_sessions": 3}}
    assert SC.frozen_param_violations(ok) == []
    bad_grid = {"model_id": SC.MODEL_TOUCH[0], "model": {"recalibration": {"lambda_grid": [0.5, 2.0]}},
                "walk_forward": {"embargo_sessions": 13}}
    v = SC.frozen_param_violations(bad_grid)
    assert len(v) == 1 and "lambda_grid" in v[0]
    bad_paths = {"model_id": SC.MODEL_EV[0], "model": {"n_paths": 100}, "walk_forward": {"embargo_sessions": 13}}
    v = SC.frozen_param_violations(bad_paths)
    assert len(v) == 1 and "n_paths" in v[0] and str(SC.N_PATHS) in v[0]
    bad_embargo = {"model_id": SC.MODEL_TOUCH[0], "model": {"recalibration": {"lambda_grid": list(SC.LAMBDA_GRID)}},
                   "walk_forward": {"embargo_sessions": 5}}
    v = SC.frozen_param_violations(bad_embargo)
    assert len(v) == 1 and "embargo_sessions" in v[0] and "13" in v[0]


def _report(cfg: dict) -> SC.OOSReport:
    rows = [SC.OOSRow(dt.date(2023, 1, 2) + dt.timedelta(days=i), dt.date(2023, 1, 5) + dt.timedelta(days=i),
                      0.1, 0.0, 0.1, 0) for i in range(3)]
    crit = [SC.Criterion("n_oos", "≥ 250", 3.0, False)]
    return SC.OOSReport(cfg["model_id"], 1, cfg, [], {"n": 3}, crit, rows)


def test_register_report_refuses_non_preregistered_hyperparameters(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.forecast.registry import ensure_tables, latest
    eng = create_engine(f"sqlite:///{tmp_path / 'g.db'}")
    ensure_tables(eng)
    base = {"model_id": SC.MODEL_EV[0], "version": 1, "prereg_sha256": SC.PREREG_SHA256,
            "model": {"n_paths": SC.N_PATHS}, "walk_forward": {"embargo_sessions": 13}, "research_db": {}}
    with sessionmaker(bind=eng)() as db:
        row = SC.register_report(db, _report(base), kind="point_forecast", target="t")
        db.commit()
        assert latest(db, SC.MODEL_EV[0], 1).id == row.id and row.status == "REJECTED"
        deviant = dict(base, model={"n_paths": 100})
        with pytest.raises(ValueError, match="non-pre-registered"):
            SC.register_report(db, _report(deviant), kind="point_forecast", target="t")
        deviant2 = {"model_id": SC.MODEL_STRESS[0], "version": 1, "prereg_sha256": SC.PREREG_SHA256,
                    "model": {"lambda_grid": [1.0]}, "walk_forward": {"embargo_sessions": 3}, "research_db": {}}
        with pytest.raises(ValueError, match="lambda_grid"):
            SC.register_report(db, _report(deviant2), kind="probability", target="t")
