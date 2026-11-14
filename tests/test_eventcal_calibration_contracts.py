"""
tests/test_eventcal_calibration_contracts.py — Stage 6 pre-registration pinning.

Pins the frozen docs/EVENTCAL_PREREGISTRATION.md sha256 (the s7_contracts
pattern), the constants-under-test hash, the frozen numeric criteria, and the
verdict / label rules: VALIDATED only when every criterion passed (insufficient
evidence never promotes), and a constant change reverts the label to
PROVISIONAL automatically.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3

import numpy as np
import pytest

from backend.eventcal import calibration_contracts as CC


def test_prereg_is_frozen():
    assert CC.PREREG_PATH.exists()
    assert CC.prereg_sha256() == CC.PREREG_SHA256
    assert hashlib.sha256(CC.PREREG_PATH.read_bytes()).hexdigest() == CC.PREREG_SHA256
    CC.check_prereg_frozen()
    text = CC.PREREG_PATH.read_text()
    for needle in ("FROZEN", "Outcome-blind", "EXTREME (80-100)", "2021-02-15", "2026-10-29", "2023-12-31",
                   "No re-fit is planned", "hindsight and excluded", "gate-type events",
                   "CC_hist(D, profile) = 55 · C_cov(D, profile) + 45", "Politis-Romano 1994",
                   "L = 21 sessions", "B = 9,999", "Ties are never split", "IC ≥ 0.15", "p < 0.01",
                   "1.8 × mean", "AUC ≥ 0.65", "SER < 25.0", "IC ≥ 0.10", "p < 0.05", "violations ≤ 1",
                   "2 × rate_LOW", "exactly 100 %", "eventcal_calibration_v1", "stays PROVISIONAL",
                   "never relaxed", CC.CONSTANTS_HASH_AT_FREEZE):
        assert needle in text, needle


def test_edited_or_missing_prereg_refuses(tmp_path, monkeypatch):
    edited = tmp_path / "EVENTCAL_PREREGISTRATION.md"
    edited.write_text(CC.PREREG_PATH.read_text() + "\nrelaxed criterion\n")
    with pytest.raises(RuntimeError, match="edited"):
        CC.check_prereg_frozen(edited)
    monkeypatch.setattr(CC, "PREREG_PATH", tmp_path / "missing.md")
    with pytest.raises(RuntimeError, match="missing"):
        CC.check_prereg_frozen()


def test_constants_under_test_are_the_frozen_ones(monkeypatch):
    assert CC.scoring_config_hash() == CC.CONSTANTS_HASH_AT_FREEZE
    CC.check_constants_under_test()
    from backend.eventcal import scoring as SC
    monkeypatch.setitem(SC.BASE_IMPORTANCE, "US_FOMC", 0.81)
    assert CC.scoring_config_hash() != CC.CONSTANTS_HASH_AT_FREEZE
    with pytest.raises(RuntimeError, match="constants"):
        CC.check_constants_under_test()


def test_frozen_parameters():
    assert (CC.SAMPLE_START, CC.SAMPLE_END) == (dt.date(2021, 2, 15), dt.date(2026, 10, 29))
    assert CC.SECOND_HALF_FROM == dt.date(2024, 1, 1) and CC.REFIT_PLANNED is False
    assert CC.DECISION_TIME_IST == dt.time(15, 0)
    assert (CC.N_BOOT, CC.MEAN_BLOCK_SESSIONS, CC.TAIL_FRACTION, CC.N_BINS) == (9_999, 21, 0.10, 10)
    assert (CC.SER_IC_MIN, CC.SER_IC_P_MAX, CC.SER_TAIL_RATIO_MIN, CC.SER_AUC_MIN) == (0.15, 0.01, 1.8, 0.65)
    assert (CC.SV_SER_MAX, CC.SV_IC_MIN, CC.SV_IC_P_MAX) == (25.0, 0.10, 0.05)
    assert (CC.COMPOSITE_MAX_VIOLATIONS, CC.COMPOSITE_EXTREME_LOW_RATIO) == (1, 2.0)
    assert (CC.CC_THRESHOLD, CC.CC_REQUIRED_SHARE) == (70.0, 1.0)
    assert CC.INDICATORS == ("SER", "SV", "COMPOSITE", "CC")
    assert CC.MIN_VALID_PAIRS == 30 and CC.CI_LEVELS == (0.025, 0.975)
    assert CC.PROFILES == ("RELAXED_P1", "BALANCED_P1", "STRICT_P1")
    from backend.eventcal import service
    assert tuple(sorted(service.profile_windows())) == tuple(sorted(CC.PROFILES))


def test_verdict_rule_insufficient_evidence_never_promotes():
    ok = CC.Criterion("SER", "SER-1", "IC >= 0.15 and p < 0.01", 0.2, True)
    fail = CC.Criterion("SER", "SER-2", "ratio >= 1.8", 1.2, False)
    none = CC.Criterion("SER", "SER-3", "AUC >= 0.65", None, None, "fewer than 30 per class")
    assert CC.decide_verdict([ok]) == CC.LABEL_VALIDATED
    assert CC.decide_verdict([ok, fail]) == CC.LABEL_PROVISIONAL
    assert CC.decide_verdict([ok, none]) == CC.LABEL_PROVISIONAL
    assert CC.decide_verdict([]) == CC.LABEL_PROVISIONAL


def test_label_reverts_on_constant_or_prereg_change():
    h = CC.CONSTANTS_HASH_AT_FREEZE
    row = {"verdict": "VALIDATED", "prereg_sha256": CC.PREREG_SHA256, "config_hash": h}
    assert CC.label_for(row, h) == "VALIDATED"
    assert CC.label_for(row, "0" * 64) == "PROVISIONAL"                     # a constant changed
    assert CC.label_for({**row, "prereg_sha256": "x"}, h) == "PROVISIONAL"   # another pre-registration
    assert CC.label_for({**row, "verdict": "PROVISIONAL"}, h) == "PROVISIONAL"
    assert CC.label_for(None, h) == "PROVISIONAL"


# ── §4.0 bootstrap: labels, seeds, the draw, p-values (amendment of 2026-11-14) ─

PINNED_LABEL = "EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC|L21"


def test_seed_labels_are_enumerated_and_in_the_document():
    labels = CC.seed_labels()
    assert len(labels) == len(set(labels)) == 123
    assert labels[0] == PINNED_LABEL and labels[-1] == "EVENTCAL_CALIBRATION_V1|H2|R1B-II.RATES#STRICT_P1|L21"
    assert CC.IC_STATISTICS == ("SER-1.IC", "SER-1.IC@LB", "SER-1.IC@NOADHOC", "SER-1.IC@UNTIMED", "SER.GAP.IC",
                                "SV-1.IC", "SV-1.IC@C2C", "SV-1.IC@AUTH")
    assert len(CC.CI_STATISTICS) == 17 and CC.IC_BLOCKS == (21, 10, 42)
    text = CC.PREREG_PATH.read_text()
    for lab in labels:
        assert f"`{lab}`" in text, lab
    with pytest.raises(ValueError):
        CC.seed_label("ALL", "SER-2.TAILRATIO", 10)         # CI statistics: L21 only
    with pytest.raises(ValueError):
        CC.seed_label("ALL", "SER-9.NEW", 21)               # nothing outside the frozen list


def test_seed_formula():
    want = int.from_bytes(hashlib.sha256(PINNED_LABEL.encode("utf-8")).digest()[:8], "big")
    assert CC.seed_for(PINNED_LABEL) == want == 4458994530925720623
    a, b = CC.rng_for(PINNED_LABEL), np.random.Generator(np.random.PCG64(want))
    assert a.integers(0, 1000) == b.integers(0, 1000)


def test_stationary_draw_is_pinned():
    """The first resample of the pinned label at n = 1178, L = 21: start 1016
    with length 1, then start 130 with length 28 (call order: integers(0, n)
    then geometric(1/L) per block)."""
    first = next(CC.stationary_resamples(1178, 21, 9_999, PINNED_LABEL))
    assert first[:10].tolist() == [1016, 130, 131, 132, 133, 134, 135, 136, 137, 138]
    assert len(first) == 1178 and first.min() >= 0 and first.max() < 1178
    rng = CC.rng_for(PINNED_LABEL)
    assert [(int(rng.integers(0, 1178)), int(rng.geometric(1 / 21))) for _ in range(2)] == [(1016, 1), (130, 28)]


def test_stationary_draw_wraps_and_truncates():
    rng = np.random.Generator(np.random.PCG64(7))
    for _ in range(200):
        idx = CC.stationary_resample(13, 5, rng)
        assert len(idx) == 13 and 0 <= idx.min() and idx.max() < 13
    rng = np.random.Generator(np.random.PCG64(1))
    idx = CC.stationary_resample(5, 10_000, rng)            # one long block: start, start+1, ... wrapping
    assert idx.tolist() == [(idx[0] + k) % 5 for k in range(5)]


def test_centred_p_value_and_undefined_resamples():
    assert CC.centred_p_value(0.2, [0.2, 0.25, 0.0, -0.1]) == (1 + 2) / 5    # |T*-T| >= |T|: 0.0 and -0.1
    assert CC.centred_p_value(0.2, [None, float("nan"), 0.2]) == (1 + 2) / 4  # undefined = exceedance
    assert CC.centred_p_value(None, [0.1, 0.2]) is None
    assert CC.percentile_ci([None, 1.0, 2.0, 3.0]) == (1.05, 2.95)
    assert CC.percentile_ci([None]) is None
    assert CC.spearman_ic([1.0] * 40, list(range(40))) is None                # zero variance -> undefined
    assert CC.spearman_ic(list(range(29)), list(range(29))) is None           # fewer than 30 pairs
    assert CC.spearman_ic(list(range(40)), list(range(40))) == pytest.approx(1.0)


def test_run_bootstrap_end_to_end():
    x = np.arange(60, dtype=float)
    y = x + np.sin(x)

    def stat(idx):
        return CC.spearman_ic(x[idx], y[idx])

    r = CC.run_bootstrap(stat, 60, scope="ALL", statistic="SER-1.IC", L=21, B=99)
    assert r.label == PINNED_LABEL and r.seed == CC.seed_for(PINNED_LABEL) and r.B == 99
    assert r.p_value is not None and 1 / 100 <= r.p_value <= 1 and r.ci is not None
    again = CC.run_bootstrap(stat, 60, scope="ALL", statistic="SER-1.IC", L=21, B=99)
    assert (again.p_value, again.ci, again.n_undefined) == (r.p_value, r.ci, r.n_undefined)
    t = CC.run_bootstrap(lambda idx: (float(x[idx].mean()), float(y[idx].mean())), 60, scope="H1",
                         statistic="CMP-2.RATES#BALANCED_P1", B=50)
    assert t.p_value is None and len(t.ci) == 2


def test_calibration_table_guard_blocks_insert_or_replace():
    """§6: the planned eventcal_calibration_v1 table's BEFORE INSERT guard."""
    con = sqlite3.connect(":memory:")
    con.execute(f"CREATE TABLE {CC.TABLE} (id INTEGER PRIMARY KEY AUTOINCREMENT, calibration_id TEXT NOT NULL, "
                "run_id TEXT NOT NULL, indicator TEXT NOT NULL, verdict TEXT NOT NULL, "
                "reconstruction_run_key TEXT NOT NULL, UNIQUE (calibration_id, run_id, indicator))")
    for ddl in CC.CALIBRATION_TRIGGERS:
        con.execute(ddl)
    ins = (f"INTO {CC.TABLE} (calibration_id, run_id, indicator, verdict, reconstruction_run_key) "
           "VALUES (?, ?, ?, ?, ?)")
    con.execute("INSERT " + ins, (CC.CALIBRATION_ID, "r1", "SER", "PROVISIONAL", "k"))
    con.execute("INSERT " + ins, (CC.CALIBRATION_ID, "r1", "SV", "PROVISIONAL", "k"))
    assert con.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
    for verb in ("INSERT OR REPLACE ", "REPLACE ", "INSERT "):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(verb + ins, (CC.CALIBRATION_ID, "r1", "SER", "VALIDATED", "k"))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute(f"INSERT OR REPLACE INTO {CC.TABLE} (id, calibration_id, run_id, indicator, verdict, "
                    "reconstruction_run_key) VALUES (1, ?, 'r2', 'CC', 'VALIDATED', 'k')", (CC.CALIBRATION_ID,))
    for sql in (f"UPDATE {CC.TABLE} SET verdict = 'VALIDATED'", f"DELETE FROM {CC.TABLE}"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(sql)
    assert [r[0] for r in con.execute(f"SELECT verdict FROM {CC.TABLE} ORDER BY id")] == ["PROVISIONAL"] * 2
    con.execute("INSERT " + ins, (CC.CALIBRATION_ID, "r2", "SER", "PROVISIONAL", "k"))   # a new key is fine
    assert CC.RECONSTRUCTION_RUN_KEY_COLUMN == "reconstruction_run_key"
    assert CC.CALIBRATION_UNIQUE_KEY == ("calibration_id", "run_id", "indicator")
