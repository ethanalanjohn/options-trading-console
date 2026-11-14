"""
tests/test_eventcal_calibrate.py — Stage 6 phase B: the measurement
(backend/eventcal/calibration.py, scripts/eventcal_calibrate.py), the
append-only eventcal_calibration_v1 table and the label read path
(backend/eventcal/calibration_labels.py, GET /api/calendar/calibration),
against docs/EVENTCAL_PREREGISTRATION.md §1-§7 and Appendix A.

ALL SYNTHETIC (tests/eventcal_calib_synth.py): temp DBs with PLANTED
relationships of known strength.  No real score, no real outcome, nothing
under data/ is touched.

  (a) a strong planted SER-|return| relationship -> SER criteria pass (VALIDATED);
  (b) null data -> fail, and the centred bootstrap p is ~uniform under the null;
  (c) a relationship just below a threshold -> fail (no rounding up);
  (d) insufficient evidence -> not passed (None) and the label stays PROVISIONAL;
  (e) COMPOSITE with n_LOW < 30 -> insufficient evidence, PROVISIONAL;
  (f) the SV subset SER < 25 is enforced (strict, inside every resample);
  (g) hash mismatch / unfrozen doc / wrong run_key / pre-commit run / >1 run /
      audit not ok -> refuse;
  (h) determinism: identical report (sha256) twice;
  (i) append-only + the insert guard; a re-registration is refused;
  (j) label_for reverts to PROVISIONAL when the live constants hash changes;
plus the targets' exact formulas, the 123 seed labels, the API and the CLI.
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import math
import sqlite3
from pathlib import Path

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.eventcal import calibration as CAL
from backend.eventcal import calibration_contracts as CCN
from backend.eventcal import calibration_labels as CL
from backend.eventcal import reconstruction as R
from tests import eventcal_calib_synth as SY

B_TEST = 199                       # tests only; a registered run is refused unless B = 9,999


def _measure(p: Path, **kw):
    return CAL.measure(p, SY.RUN_KEY, B=B_TEST, **{**SY.guards(), **kw})


def _crit(res, ind, scope="ALL"):
    I = res["report"]["indicators"][ind]
    cs = I["criteria"] if scope == "ALL" else I["halves"][scope]
    return {c["name"]: c for c in cs}


@pytest.fixture(scope="module")
def strong(tmp_path_factory):
    p = SY.build_copy(tmp_path_factory.mktemp("cal") / "strong.db")
    return p, _measure(p)


@pytest.fixture(scope="module")
def null(tmp_path_factory):
    p = SY.build_copy(tmp_path_factory.mktemp("cal") / "null.db", seed=19, k_ser=0.0, gamma_sv=0.0, touch_slope=0.0)
    return p, _measure(p)


# ── (a) strong planted relationship ───────────────────────────────────────────

def test_a_strong_planted_relationship_validates(strong):
    _, res = strong
    rep = res["report"]
    ser = _crit(res, "SER")
    assert [ser[k]["passed"] for k in ("SER-1.IC", "SER-2.TAILRATIO", "SER-3.AUC")] == [True, True, True]
    assert ser["SER-1.IC"]["observed"]["ic"] >= 0.15 and ser["SER-1.IC"]["observed"]["p"] < 0.01
    assert ser["SER-2.TAILRATIO"]["observed"]["ratio"] >= 1.8
    assert ser["SER-3.AUC"]["observed"]["auc"] >= 0.65
    assert rep["indicators"]["SER"]["verdict"] == "VALIDATED"
    assert rep["indicators"]["SV"]["verdict"] == "VALIDATED"
    assert rep["indicators"]["COMPOSITE"]["verdict"] == "VALIDATED"
    assert rep["indicators"]["CC"]["verdict"] == "VALIDATED"
    # halves are reported, never a veto
    assert all(c["reading"] in ("would pass", "would fail", "not passed (insufficient evidence)")
               for sc in ("H1", "H2") for c in rep["indicators"]["SER"]["halves"][sc])
    # COMPOSITE: all three profiles, CMP-1 and CMP-2 each
    names = sorted(_crit(res, "COMPOSITE"))
    assert names == sorted([f"CMP-1#{p}" for p in CCN.PROFILES] + [f"CMP-2#{p}" for p in CCN.PROFILES])
    # rule 1b reported only, PROVISIONAL
    r1b = rep["indicators"]["COMPOSITE"]["secondary"]["ALL"]["rule_1b"]
    assert set(r1b) == set(CCN.PROFILES)
    assert all(v[k]["label"] == "PROVISIONAL" for v in r1b.values() for k in ("1b_i", "1b_ii"))
    assert "rule 1b" in rep["indicators"]["COMPOSITE"]["scope"] and "PROVISIONAL" in rep["indicators"]["COMPOSITE"]["scope"]


def test_every_appendix_a_label_with_its_exact_seed(strong):
    _, res = strong
    labels = {d["label"]: d for d in res["report"]["inference"]["labels"]}
    assert [d["label"] for d in res["report"]["inference"]["labels"]] == CCN.seed_labels() and len(labels) == 123
    for lab, d in labels.items():
        assert d["label"] == lab and d["seed"] == CCN.seed_for(lab) and d["B"] == B_TEST
        L = int(lab.rsplit("|L", 1)[1])
        assert d["L"] == L
        st = lab.split("|")[2]
        assert (d["p_value"] is not None) == (st in CCN.IC_STATISTICS and d["observed"] is not None)
    doc = CCN.PREREG_PATH.read_text()
    assert all(f"`{lab}`" in doc for lab in labels)


def test_report_contents_cover_the_prereg(strong):
    _, res = strong
    rep = res["report"]
    ex = rep["sample"]["exclusions"]["ALL"]
    assert ex["SER"]["ser_unknown_excluded"] > 0                       # UNKNOWN counted, never silent
    assert "next_session_special" in ex["SER"]["y1_unavailable_by_reason"]   # 2024-10-31 -> Muhurat 2024-11-01
    assert ex["COMPOSITE"]["BALANCED_P1"]["no_s7_row"] > 0 and ex["COMPOSITE"]["BALANCED_P1"]["touched_null"] > 0
    assert ex["COMPOSITE"]["BALANCED_P1"]["incomplete_with_extreme_component"] > 0
    sec = rep["indicators"]["SER"]["secondary"]["ALL"]
    assert set(sec["sensitivities"]) == {"@LB", "@NOADHOC", "@UNTIMED"}
    assert sec["gap"]["ic"] is not None and sec["gap"]["p_naive_spearmanr"] is not None
    assert sec["session_list_counters"]["sessions_with_adhoc_closure_in_window"] > 0
    sv = rep["indicators"]["SV"]["secondary"]["ALL"]["secondaries"]
    assert set(sv) == {"@C2C", "@AUTH"} and sv["@AUTH"]["observed"]["n"] < sv["@C2C"]["observed"]["n"]
    cc = rep["indicators"]["CC"]["secondary"]["ALL"]
    assert "hindsight-inclusive" in cc["c_cite"]["label"]
    s1 = _crit(res, "SER")["SER-1.IC"]["observed"]
    assert s1["p_L10"] is not None and s1["p_L42"] is not None and s1["ci95"] is not None
    assert rep["inference"]["numpy_version"] == np.__version__
    assert rep["preconditions"]["prereg_commit"]["ok"] is True
    assert rep["interpretation_notes"]["R1B-II.RATES"]


def test_half_level_counts_add_up_to_the_whole_sample(strong):
    """Every per-half number is computed on that half's own sessions."""
    _, res = strong
    ex = res["report"]["sample"]["exclusions"]
    assert ex["H1"]["n_decision_sessions"] + ex["H2"]["n_decision_sessions"] == ex["ALL"]["n_decision_sessions"]
    for ind, key in (("SER", "y1_unavailable_by_reason"), ("SER", "ser_state_counts"),
                     ("SV", "rho5_unavailable_by_reason"), ("SV", "sv_state_counts")):
        a, h1, h2 = ex["ALL"][ind][key], ex["H1"][ind][key], ex["H2"][ind][key]
        assert {k: h1.get(k, 0) + h2.get(k, 0) for k in a} == a, key
    for key in ("n_evaluated_ser1", "ser_unknown_excluded"):
        assert ex["H1"]["SER"][key] + ex["H2"]["SER"][key] == ex["ALL"]["SER"][key]
    for pid in CCN.PROFILES:
        for key in ("no_s7_row", "touched_null", "n_cmp1_sample", "n_low_ok"):
            assert ex["H1"]["COMPOSITE"][pid][key] + ex["H2"]["COMPOSITE"][pid][key] == ex["ALL"]["COMPOSITE"][pid][key]
    tr = {sc: res["report"]["indicators"]["COMPOSITE"]["secondary"][sc]["touch_reported"]["BALANCED_P1"]
          for sc in CCN.SCOPES}
    assert tr["H1"]["n_terminal_known"] + tr["H2"]["n_terminal_known"] == tr["ALL"]["n_terminal_known"]
    mix = {sc: res["report"]["indicators"]["SV"]["secondary"][sc]["component_mix"] for sc in CCN.SCOPES}
    assert sum(mix["H1"].values()) + sum(mix["H2"].values()) == sum(mix["ALL"].values())
    sv = {sc: _crit(res, "SV", sc)["SV-1.IC"]["observed"]["n"] for sc in CCN.SCOPES}
    assert sv["H1"] + sv["H2"] == sv["ALL"]


# ── (b) null data ─────────────────────────────────────────────────────────────

def test_b_null_data_fails(null):
    _, res = null
    rep = res["report"]
    assert rep["indicators"]["SER"]["verdict"] == "PROVISIONAL"
    assert rep["indicators"]["SV"]["verdict"] == "PROVISIONAL"
    assert rep["indicators"]["COMPOSITE"]["verdict"] == "PROVISIONAL"
    ser = _crit(res, "SER")
    assert ser["SER-1.IC"]["passed"] is False and ser["SER-1.IC"]["observed"]["p"] > 0.01
    assert _crit(res, "SV")["SV-1.IC"]["passed"] is False


def test_b_centred_p_is_roughly_uniform_under_the_null():
    """Independent x, y: the centred stationary-bootstrap p is not piled up
    near 0 (it approximates the null), and a strong signal reaches 1/(B+1)."""
    rng = np.random.default_rng(3)
    ps = []
    for _ in range(40):
        x, y = rng.normal(size=300), rng.normal(size=300)
        f = CAL.make_stat({"kind": "ic", "x": x, "y": y, "valid": np.ones(300, bool)})
        ps.append(CCN.run_bootstrap(f, 300, scope="ALL", statistic="SER-1.IC", L=21, B=99).p_value)
    ps = np.array(ps)
    assert 0.3 < ps.mean() < 0.75
    assert (ps < 0.05).mean() <= 0.15 and (ps < 0.01).mean() <= 0.1
    x = rng.normal(size=300)
    f = CAL.make_stat({"kind": "ic", "x": x, "y": x + 0.3 * rng.normal(size=300), "valid": np.ones(300, bool)})
    assert CCN.run_bootstrap(f, 300, scope="ALL", statistic="SER-1.IC", L=21, B=99).p_value == pytest.approx(0.01)


# ── (c) just below a threshold ────────────────────────────────────────────────

def _inf_stub(scope, stats, **obs):
    out = {}
    for st in stats:
        for L in ((21, 10, 42) if st in CCN.IC_STATISTICS else (21,)):
            out[CCN.seed_label(scope, st, L)] = {"observed": obs.get("ic"), "p_value": obs.get("p"), "ci": None,
                                                 "n_undefined": 0, "p_naive_spearmanr": None}
    return out


def _frame(n, **arrays):
    f = {"n": n, "ser_ok": np.ones(n, bool), "y1_ok": np.ones(n, bool), "noadhoc": np.ones(n, bool),
         "ser_u_ok": np.ones(n, bool), "ser_lb_ok": np.ones(n, bool), "E": np.zeros(n, np.int64),
         "E_u": np.zeros(n, np.int64), "sv_ok": np.ones(n, bool), "rho5_ok": np.ones(n, bool),
         "rho5_c2c_ok": np.ones(n, bool), "auth": np.ones(n, bool), "g_ok": np.ones(n, bool)}
    f.update(arrays)
    for k in ("ser", "y1", "sv", "rho5", "rho5_c2c", "g"):
        f.setdefault(k, np.zeros(n))
    f.setdefault("ser_lbx", f["ser"])
    f.setdefault("ser_u", f["ser"])
    return f


@pytest.mark.parametrize("top, passed", [(9.0, True), (8.9995, False), (8.95, False), (9.05, True)])
def test_c_tail_ratio_boundary_has_no_rounding_up(top, passed):
    # bottom mean 5.0: ratio 1.8 exactly passes; 1.7999 (which rounds to 1.80) fails
    n = 200
    ser = np.concatenate([np.zeros(100), np.linspace(1, 99, 80), np.full(20, 100.0)])
    y1 = np.where(ser == 0, 5.0, np.where(ser == 100.0, top, 6.5))
    f = _frame(n, ser=ser, y1=y1)
    c = CAL.crit_ser2(f, _inf_stub("ALL", ["SER-2.TAILRATIO"]), "ALL")
    assert c.passed is passed, c.observed
    assert round(c.observed["ratio"], 2) >= 1.79
    assert c.observed["n_bottom"] == 100 and c.observed["n_top"] == 20


@pytest.mark.parametrize("ic, p, passed", [(0.15, 0.0099, True), (0.1499999, 0.0001, False),
                                           (0.40, 0.01, False), (0.40, 0.00999, True)])
def test_c_ic_and_p_boundaries(ic, p, passed):
    f = _frame(100, ser=np.arange(100.0), y1=np.arange(100.0))
    assert CAL.crit_ser1(f, _inf_stub("ALL", ["SER-1.IC"], ic=ic, p=p), "ALL").passed is passed


def test_c_auc_just_below_065_fails_and_exact_065_passes():
    # 40 events x 40 non-events; P(y_E > y_N) set exactly by construction
    def run(wins):
        e = np.array([1] * 40 + [0] * 40)
        yN = np.arange(40, dtype=float)
        # each event beats exactly `wins` non-events on average: AUC = mean wins / 40
        yE = np.array([w - 0.5 for w in wins], float)
        f = _frame(80, ser=np.arange(80.0), y1=np.concatenate([yE, yN]), E=e)
        return CAL.crit_ser3(f, _inf_stub("ALL", ["SER-3.AUC"]), "ALL")
    exact = run([26] * 40)                                  # 26/40 = 0.65
    assert exact.observed["auc"] == pytest.approx(0.65) and exact.passed is True
    below = run([26] * 39 + [25])                           # 0.649375: rounds to 0.65, still fails
    assert round(below.observed["auc"], 2) == 0.65 and below.passed is False


def test_c_cmp2_ratio_exactly_two_passes_just_below_fails():
    t = np.array([1.0] * 20 + [0.0] * 30 + [1.0] * 10 + [0.0] * 40)         # EXTREME 20/50 = 0.4, LOW 10/50 = 0.2
    def frame(t):
        n = len(t)
        prof = {pid: {"present": np.ones(n, bool), "extreme": np.array([True] * 50 + [False] * 50),
                      "low": np.array([False] * 50 + [True] * 50), "mark": np.zeros(n, bool),
                      "ok": np.ones(n, bool), "state": np.array(["OK"] * n, object)} for pid in CCN.PROFILES}
        return {"n": n, "touched": t, "touch_ok": np.ones(n, bool), "profiles": prof}
    inf = _inf_stub("ALL", [f"CMP-2.RATES#{p}" for p in CCN.PROFILES])
    assert CAL.crit_cmp2(frame(t), inf, "ALL", "BALANCED_P1").passed is True
    t2 = t.copy()
    t2[50 + 10] = 1.0                                        # LOW 11/50 = 0.22 -> ratio 1.818 < 2
    assert CAL.crit_cmp2(frame(t2), inf, "ALL", "BALANCED_P1").passed is False


def test_tail_m_is_an_exact_ceiling_and_ties_are_never_split():
    # 0.10 * 1170 = 117.00000000000001 in floating point: m must be 117, not 118
    x = np.arange(1170, dtype=float)
    g = CAL.tail_groups(x, np.ones(1170))
    assert g["m"] == 117 and g["n_bottom"] == 117 and g["n_top"] == 117
    x = np.array([0.0] * 600 + list(range(1, 571)), float)       # a heap of zeros is one group
    g = CAL.tail_groups(x, np.ones(len(x)))
    assert g["v_lo"] == 0.0 and g["n_bottom"] == 600
    g = CAL.tail_groups(np.full(100, 7.0), np.ones(100))        # v_lo >= v_hi -> undefined, the criterion fails
    assert "does not separate" in g["undefined"]


def test_decile_bins_by_mid_rank():
    s = np.array([1.0, 1.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0])
    b = CAL.decile_bins(s)
    assert list(b[:3]) == [2, 2, 2]                          # avgrank 2 -> ceil(10*2/10) = 2, ties share a bin
    assert list(b[3:]) == [4, 5, 6, 7, 8, 9, 10]
    cur = CAL.decile_curve(np.arange(10.0), np.array([0, 1, 0, 1, 0, 1, 0, 1, 0, 1], float))
    assert cur["violations"] == 4 and cur["nonempty"] == 10


# ── (d) / (e) insufficient evidence ───────────────────────────────────────────

def test_d_insufficient_evidence_never_promotes(tmp_path):
    p = SY.build_copy(tmp_path / "sparse.db", max_events=20)
    res = _measure(p)
    ser = _crit(res, "SER")
    assert ser["SER-1.IC"]["passed"] is True and ser["SER-2.TAILRATIO"]["passed"] is True
    assert ser["SER-3.AUC"]["passed"] is None and "insufficient evidence" in ser["SER-3.AUC"]["detail"]
    assert ser["SER-3.AUC"]["observed"]["n_event"] < 30
    assert res["report"]["indicators"]["SER"]["verdict"] == "PROVISIONAL"
    row = {r["indicator"]: r for r in CAL.rows_for(res)}["SER"]
    assert CCN.label_for(row, CCN.CONSTANTS_HASH_AT_FREEZE) == "PROVISIONAL"


def test_d_sv_subset_below_100_is_insufficient_evidence():
    n = 150
    ser = np.where(np.arange(n) < 90, 10.0, 60.0)                # only 90 sessions with SER < 25
    sv = np.arange(n, dtype=float)
    f = _frame(n, ser=ser, sv=sv, rho5=sv.copy())
    c = CAL.crit_sv1(f, _inf_stub("ALL", ["SV-1.IC"], ic=0.9, p=0.0001), "ALL")
    assert c.passed is None and c.observed["n"] == 90


def test_e_composite_low_below_30_is_insufficient(tmp_path):
    p = SY.build_copy(tmp_path / "lowfew.db", low_n=25)
    res = _measure(p)
    comp = _crit(res, "COMPOSITE")
    for pid in CCN.PROFILES:
        assert comp[f"CMP-2#{pid}"]["passed"] is None
        assert comp[f"CMP-2#{pid}"]["observed"]["n_low"] < 30
        assert comp[f"CMP-1#{pid}"]["passed"] is not None
    assert res["report"]["indicators"]["COMPOSITE"]["verdict"] == "PROVISIONAL"


# ── (f) the SV subset is SER < 25, strictly, inside each resample ─────────────

def test_f_sv_subset_ser_below_25_is_enforced():
    rng = np.random.default_rng(5)
    n = 400
    ser = np.where(np.arange(n) % 2 == 0, 10.0, 50.0)
    ser[::10] = 25.0                                             # exactly 25 is outside the subset
    sv = rng.uniform(0, 100, n)
    rho = np.where(ser < 25.0, rng.uniform(0, 1, n), sv / 100.0)  # relationship ONLY where SER >= 25
    ser_ok = np.ones(n, bool)
    ser_ok[1::40] = False                                        # SER UNKNOWN: excluded too
    f = _frame(n, ser=ser, sv=sv, rho5=rho, ser_ok=ser_ok)
    inp = CAL.statistic_inputs(f, "SV-1.IC")
    assert not inp["valid"][ser >= 25.0].any() and not inp["valid"][~ser_ok].any()
    assert inp["valid"].sum() == int(((ser < 25.0) & ser_ok).sum())
    inf = {}
    for L in (21, 10, 42):
        inf[CCN.seed_label("ALL", "SV-1.IC", L)] = CCN.run_bootstrap(CAL.make_stat(inp), n, scope="ALL",
                                                                     statistic="SV-1.IC", L=L, B=99).to_dict()
    c = CAL.crit_sv1(f, inf, "ALL")
    assert c.passed is False and abs(c.observed["ic"]) < 0.2
    # the whole sample (no subset) would have shown a relationship: the subset is what is measured
    assert CCN.spearman_ic(sv[ser_ok], rho[ser_ok]) > c.observed["ic"]
    # inside a resample the subset is re-selected: positions of SER >= 25 never enter
    stat = CAL.make_stat(inp)
    pos = np.where(ser >= 25.0)[0]
    assert stat(pos) is None                                     # no valid pair at all


# ── (g) refusals ──────────────────────────────────────────────────────────────

def _refused(p, match, run_key=SY.RUN_KEY, **kw):
    with pytest.raises(CAL.CalibrationRefused, match=match):
        CAL.measure(p, run_key, B=9, **{**SY.guards(), **kw})


def test_g_wrong_run_key_refuses(strong):
    p, _ = strong
    _refused(p, "is not the copy's reconstruction run", run_key="0" * 64)


def test_g_more_than_one_run_refuses(tmp_path):
    _refused(SY.build_copy(tmp_path / "two.db", extra_run=True), "holds 2 reconstruction runs")


@pytest.mark.parametrize("kw, match", [
    ({"recorded_at": "2026-11-14T17:00:00+00:00"}, "not after the pre-registration commit"),
    ({"copy_started": "2026-11-14T17:40:00Z"}, "not after the pre-registration commit"),
    ({"copy_started": None}, "did not record its copy time"),
])
def test_g_pre_commit_run_refuses(tmp_path, kw, match):
    _refused(SY.build_copy(tmp_path / "pre.db", **kw), match)


def test_g_run_constants_hash_mismatch_refuses(tmp_path):
    _refused(SY.build_copy(tmp_path / "hash.db", config_hash="0" * 64), "constants hash")


def test_g_audit_not_ok_refuses(tmp_path):
    _refused(SY.build_copy(tmp_path / "audit1.db", run_audit_bad=True), "leakage audit is not all zeros")
    _refused(SY.build_copy(tmp_path / "audit2.db", session_audit_bad=True), "SQL leakage audit re-run")


def test_g_unfrozen_doc_or_live_hash_change_refuses(strong, tmp_path, monkeypatch):
    p, _ = strong
    edited = tmp_path / "prereg.md"
    edited.write_text(CCN.PREREG_PATH.read_text() + "\nedited\n")
    with monkeypatch.context() as m:
        m.setattr(CCN, "PREREG_PATH", edited)
        with pytest.raises(RuntimeError, match="sha256"):
            CAL.measure(p, SY.RUN_KEY, B=9, **SY.guards())
    with monkeypatch.context() as m:
        m.setattr(CCN, "scoring_config_hash", lambda: "1" * 64)
        with pytest.raises(RuntimeError, match="constants hash"):
            CAL.measure(p, SY.RUN_KEY, B=9, **SY.guards())


def test_g_git_ancestry_is_checked_when_a_head_is_recorded():
    run = {"recorded_at": SY.GOOD_RECORDED_AT, "data_json": json.dumps({"source": {
        "copy_started_utc": SY.GOOD_COPY_STARTED}}), "code_json": json.dumps({"git_head": "abc123"})}
    with pytest.raises(CAL.CalibrationRefused, match="does not descend"):
        CAL.prereg_commit_check(run, _git_with_commit("abc123", descends=False))
    assert CAL.prereg_commit_check(run, _git_with_commit("abc123", descends=True))["ancestry"] == "verified"


def _git_with_commit(head, descends):
    g = SY.FakeGit()
    g.commits.add(head)
    if descends:
        g.descendants.add(head)
    return g


def test_g_changed_session_list_refuses(tmp_path):
    p = SY.build_copy(tmp_path / "sl.db")
    con = sqlite3.connect(p)
    con.execute("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, traded, "
                "source_format, source_file, ingested_at) VALUES ('2023-06-03', 'NIFTY', 'OPTIDX', '2023-06-03', 0, "
                "'CE', 0, 'udiff', 't', 'x')")                   # a Saturday session appears after the run
    con.commit()
    con.close()
    _refused(p, "session list differs")


# ── (h) determinism ───────────────────────────────────────────────────────────

def test_h_identical_output_twice(strong):
    p, res = strong
    again = _measure(p)
    assert again["report_sha256"] == res["report_sha256"]
    assert CAL.canonical(again["report"]) == CAL.canonical(res["report"])


# ── (i) append-only + insert guard; registration is one-shot ──────────────────

def test_i_register_append_only_and_idempotent(tmp_path, monkeypatch):
    p = SY.build_copy(tmp_path / "reg.db")
    res = _measure(p)
    with pytest.raises(CAL.CalibrationRefused, match="B = 199"):
        CAL.register(p, res)                                     # only B = 9,999 is ever recorded
    monkeypatch.setattr(CAL, "REQUIRED_B", B_TEST)
    ids = CAL.register(p, res, recorded_at="2026-11-15T10:00:00+00:00")
    assert len(ids) == 4
    con = sqlite3.connect(p)
    rows = con.execute(f"SELECT indicator, verdict, reconstruction_run_key, prereg_sha256, config_hash, "
                       f"report_sha256, run_id FROM {CCN.TABLE} ORDER BY id").fetchall()
    assert [r[0] for r in rows] == list(CCN.INDICATORS)
    assert all(r[2] == SY.RUN_KEY and r[3] == CCN.PREREG_SHA256 and r[4] == CCN.CONSTANTS_HASH_AT_FREEZE
               and r[5] == res["report_sha256"] for r in rows)
    assert con.execute("PRAGMA recursive_triggers").fetchone()[0] == 0          # a raw connection
    for sql in (f"UPDATE {CCN.TABLE} SET verdict = 'VALIDATED'", f"DELETE FROM {CCN.TABLE}",
                f"INSERT OR REPLACE INTO {CCN.TABLE} SELECT * FROM {CCN.TABLE} WHERE id = {ids[0]}",
                f"INSERT INTO {CCN.TABLE} (calibration_id, run_id, recorded_at, indicator, verdict, prereg_path, "
                f"prereg_sha256, amendments_json, reconstruction_run_key, config_hash, config_json, scope, code_json, "
                f"data_json, sample_json, criteria_json, halves_json, secondary_json, inference_json, "
                f"leakage_audit_json, report_sha256) SELECT calibration_id, run_id, recorded_at, indicator, "
                f"'VALIDATED', prereg_path, prereg_sha256, amendments_json, reconstruction_run_key, config_hash, "
                f"config_json, scope, code_json, data_json, sample_json, criteria_json, halves_json, secondary_json, "
                f"inference_json, leakage_audit_json, report_sha256 FROM {CCN.TABLE} WHERE id = {ids[1]}"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute(sql)
    assert con.execute(f"SELECT count(*) FROM {CCN.TABLE}").fetchone()[0] == 4
    con.close()
    with pytest.raises(CAL.CalibrationRefused, match="already registered"):
        CAL.register(p, res)
    # the stored row is the report: every number round-trips
    row = sqlite3.connect(p).execute(f"SELECT criteria_json, inference_json FROM {CCN.TABLE} WHERE indicator = 'SER'"
                                     ).fetchone()
    assert json.loads(row[0]) == res["report"]["indicators"]["SER"]["criteria"]
    assert len(json.loads(row[1])["labels"]) == 123


def test_i_table_is_created_by_the_app_metadata_path_with_its_triggers(tmp_path):
    from backend.db.models import Base
    from backend.eventcal.models import ensure_eventcal_triggers
    eng = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    Base.metadata.create_all(eng)
    ensure_eventcal_triggers(eng)
    con = sqlite3.connect(tmp_path / "app.db")
    trg = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    assert {"trg_ecal_no_update", "trg_ecal_no_delete", "trg_ecal_no_replace"} <= trg
    sql = con.execute(f"SELECT sql FROM sqlite_master WHERE name = '{CCN.TABLE}'").fetchone()[0]
    for col in ("calibration_id", "run_id", "recorded_at", "indicator", "verdict", "prereg_path", "prereg_sha256",
                "amendments_json", "reconstruction_run_key", "config_hash", "config_json", "scope", "code_json",
                "data_json", "sample_json", "criteria_json", "halves_json", "secondary_json", "inference_json",
                "leakage_audit_json", "report_sha256"):
        assert col in sql
    con.close()
    eng.dispose()


# ── (j) labels revert when the live constants change ──────────────────────────

def _registered(tmp_path, monkeypatch, name="lab.db"):
    p = SY.build_copy(tmp_path / name)
    res = _measure(p)
    monkeypatch.setattr(CAL, "REQUIRED_B", B_TEST)
    CAL.register(p, res)
    return p, res


def test_j_label_reverts_when_live_constants_hash_changes(tmp_path, monkeypatch):
    p, res = _registered(tmp_path, monkeypatch)
    eng = create_engine(f"sqlite:///{p}")
    with sessionmaker(bind=eng)() as db:
        ok = CL.calibration_status(db, live_hash=CCN.CONSTANTS_HASH_AT_FREEZE)
        assert ok["rows_present"] and ok["indicators"]["SER"]["label"] == "VALIDATED"
        moved = CL.calibration_status(db, live_hash="2" * 64)
        assert all(moved["indicators"][i]["label"] == "PROVISIONAL" for i in CCN.INDICATORS)
        assert "constants changed" in moved["indicators"]["SER"]["reason"]
        # label_for itself, on the stored row
        row = CL.latest_rows(db)["SER"]
        assert CCN.label_for(row, CCN.CONSTANTS_HASH_AT_FREEZE) == "VALIDATED"
        assert CCN.label_for(row, "2" * 64) == "PROVISIONAL"
        assert CCN.label_for({**row, "prereg_sha256": "x"}, CCN.CONSTANTS_HASH_AT_FREEZE) == "PROVISIONAL"
    eng.dispose()


def test_day_scope_rule_1b_and_composite_display(tmp_path, monkeypatch):
    p, _ = _registered(tmp_path, monkeypatch, "scope.db")
    eng = create_engine(f"sqlite:///{p}")
    with sessionmaker(bind=eng)() as db:
        st = CL.calibration_status(db, live_hash=CCN.CONSTANTS_HASH_AT_FREEZE)
    eng.dispose()
    gate = {"clusters": [{"cluster_key": "a", "w": 0.4}],
            "events": [{"cluster_key": "a", "event_type": "US_CPI", "gate_required": True, "w": 0.4}]}
    mixed = {"clusters": [{"cluster_key": "a", "w": 0.4}, {"cluster_key": "b", "w": 0.1}],
             "events": [{"cluster_key": "a", "event_type": "US_CPI", "gate_required": True, "w": 0.4},
                        {"cluster_key": "b", "event_type": "ECB_GC", "gate_required": False, "w": 0.1}]}
    d = CL.day_labels(st, gate)
    assert d["SER"]["label"] == "VALIDATED" and d["COMPOSITE"]["label"] == "VALIDATED"
    assert d["rule_1b"]["label"] == "PROVISIONAL"                 # rule 1b is never VALIDATED
    m = CL.day_labels(st, mixed)
    assert m["SER"]["label"] == "PROVISIONAL" and "non-gate" in m["SER"]["reason"]
    assert m["COMPOSITE"]["label"] == "PROVISIONAL" and m["SV"]["label"] == "VALIDATED"
    assert st["rule_1b"]["label"] == "PROVISIONAL" and st["rule_1b"]["reported_rates"]


# ── the API and the CLI ───────────────────────────────────────────────────────

def _client(path: Path) -> TestClient:
    from backend.api.routes import calendar as cal_routes
    from backend.db.session import get_db
    eng = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    S = sessionmaker(bind=eng)

    def override():
        db = S()
        try:
            yield db
        finally:
            db.close()
    app = FastAPI()
    app.include_router(cal_routes.router, prefix="/api")
    app.dependency_overrides[get_db] = override
    return TestClient(app)


def test_api_without_rows_is_provisional(tmp_path):
    p = tmp_path / "empty.db"
    sqlite3.connect(p).close()
    j = _client(p).get("/api/calendar/calibration").json()
    assert j["rows_present"] is False
    assert all(j["indicators"][i]["label"] == "PROVISIONAL" and j["indicators"][i]["row_id"] is None
               for i in CCN.INDICATORS)
    assert j["rule_1b"]["label"] == "PROVISIONAL"


def test_api_with_rows_reports_label_and_observed_vs_required(tmp_path, monkeypatch):
    p = SY.build_copy(tmp_path / "api.db", k_ser=0.0)            # SER fails, SV / COMPOSITE / CC pass
    res = _measure(p)
    monkeypatch.setattr(CAL, "REQUIRED_B", B_TEST)
    CAL.register(p, res)
    j = _client(p).get("/api/calendar/calibration").json()
    assert j["rows_present"] is True and j["live_config_hash"] == CCN.CONSTANTS_HASH_AT_FREEZE
    ser = j["indicators"]["SER"]
    assert ser["label"] == "PROVISIONAL" and ser["verdict"] == "PROVISIONAL"
    assert "Stage 6 calibration failed" in ser["reason"] and "required" in ser["reason"]
    c1 = {c["name"]: c for c in ser["criteria"]}["SER-1.IC"]
    assert c1["required"].startswith("IC >= 0.15") and "ic" in c1["observed"] and c1["status"] == "FAILED"
    assert j["indicators"]["CC"]["label"] == "VALIDATED" and j["indicators"]["CC"]["scope_note"]
    assert j["rule_1b"]["label"] == "PROVISIONAL"
    with monkeypatch.context() as m:                             # a constant change reverts every label
        m.setattr(CCN, "scoring_config_hash", lambda: "3" * 64)
        j2 = _client(p).get("/api/calendar/calibration").json()
        assert all(j2["indicators"][i]["label"] == "PROVISIONAL" for i in CCN.INDICATORS)


def test_cli(tmp_path, monkeypatch, capsys):
    from scripts import eventcal_calibrate as CLI
    p = SY.build_copy(tmp_path / "cli.db")
    monkeypatch.setattr(CAL, "measure", functools.partial(CAL.measure, B=B_TEST, **SY.guards()))
    monkeypatch.setattr(CAL, "REQUIRED_B", B_TEST)
    live = tmp_path / "irondesk.db"
    sqlite3.connect(live).close()
    lines = []
    assert CLI.main(["--db", str(live), "--run-key", SY.RUN_KEY], out=lines.append) == 2
    assert CLI.main(["--db", str(p), "--run-key", "0" * 64], out=lines.append) == 2
    n_rows = lambda: sqlite3.connect(p).execute(f"SELECT count(*) FROM {CCN.TABLE}").fetchone()[0]  # noqa: E731
    assert n_rows() == 0
    out = tmp_path / "rep.json"
    lines = []
    assert CLI.main(["--db", str(p), "--run-key", SY.RUN_KEY, "--json", str(out)], out=lines.append) == 0
    assert n_rows() == 0                                         # without --register nothing is written
    txt = "\n".join(lines)
    assert "SER: VALIDATED" in txt and "required:" in txt and "Rule 1b: PROVISIONAL" in txt
    assert json.loads(out.read_text())["report"]["reconstruction_run_key"] == SY.RUN_KEY
    assert CLI.main(["--db", str(p), "--run-key", SY.RUN_KEY, "--register", "--quiet"], out=lines.append) == 0
    assert CLI.main(["--db", str(p), "--run-key", SY.RUN_KEY, "--register", "--quiet"], out=lines.append) == 3
    assert sqlite3.connect(p).execute(f"SELECT count(*) FROM {CCN.TABLE}").fetchone()[0] == 4


# ── §3 targets: the exact formulas ────────────────────────────────────────────

def test_targets_exact_formulas():
    import pandas as pd
    from backend.forecast.rv import DailyBar, forecasters_from_rules_toml
    from backend.quant.realized import yang_zhang
    rng = np.random.default_rng(1)
    days = SY.weekdays(dt.date(2022, 1, 3), dt.date(2023, 12, 29))
    px, rows = 100.0, []
    for d in days:
        o = px * math.exp(rng.normal(0, 0.003))
        c = o * math.exp(rng.normal(0, 0.008))
        rows.append((d, o, max(o, c) * 1.002, min(o, c) * 0.998, c))
        px = c
    bars = [DailyBar(d, o, h, lo, c) for d, o, h, lo, c in rows]
    D, i = days[400], 400
    gate = list(days)
    t = CAL.build_targets([D], gate, rows, bars, lambda d: None)[0]
    assert t["y1"] == pytest.approx(abs(math.log(rows[i + 1][4] / rows[i][4])))
    assert t["g"] == pytest.approx(abs(math.log(rows[i + 1][1] / rows[i][4])))
    har = forecasters_from_rules_toml()["RV_HAR"]
    yz = yang_zhang(pd.DataFrame([{"open": r[1], "high": r[2], "low": r[3], "close": r[4]} for r in rows[i:i + 6]]),
                    window=5, annualize=252)
    fc = har.forecast([b for b in bars if b.date <= D], days[i + 1], 5)
    assert t["rho5"] == pytest.approx(yz / math.sqrt(252 * fc.var_daily))
    rv5 = np.mean([math.log(rows[j][4] / rows[j - 1][4]) ** 2 for j in range(i, i + 5)])
    fc0 = har.forecast([b for b in bars if b.date < D], D, 5)
    assert t["rho5_c2c"] == pytest.approx(math.sqrt(rv5 / fc0.var_daily))
    # a bar dated after D+5 never changes rho5; changing s_5 does
    rows2 = list(rows)
    rows2[i + 7] = (rows[i + 7][0], 1.0, 2.0, 0.5, 1.5)
    assert CAL.build_targets([D], gate, rows2, bars, lambda d: None)[0]["rho5"] == t["rho5"]
    # exclusions: next session special; next gate session is not the next bar; a missing open
    sp = CAL.build_targets([D], gate, rows, bars, lambda d: "muhurat" if d == days[i + 1] else None)[0]
    assert sp["y1"] is None and sp["y1_why"] == "next_session_special" and sp["rho5"] == t["rho5"]
    gap = CAL.build_targets([D], [d for d in gate if d != days[i + 1]], rows, bars, lambda d: None)[0]
    assert gap["y1_why"] == "next_session_not_next_daily_ohlc_row"
    rows3 = list(rows)
    rows3[i + 1] = (rows[i + 1][0], None, rows[i + 1][2], rows[i + 1][3], rows[i + 1][4])
    m = CAL.build_targets([D], gate, rows3, bars, lambda d: None)[0]
    assert m["y1"] is not None and m["g"] is None and m["g_why"] == "open_missing"
    assert m["rho5"] is None and m["rho5_why"] == "bar_missing_in_s0_s5"
    early = CAL.build_targets([days[100]], gate, rows, bars, lambda d: None)[0]
    assert early["rho5_why"] == "har_unavailable"                # < 250 training origins


def test_measurement_never_touches_the_reconstruction_writers():
    """The measurement reads the run; it never calls the reconstruction's
    writers or creates its tables (only the calibration table is written)."""
    src = Path(CAL.__file__).read_text()
    assert "R.run(" not in src and "R.ensure_tables(" not in src and "R._insert(" not in src
    assert "INSERT INTO" not in src.replace("eventcal_calibration_v1", "")


# ── plumbing: the measurement reads a REAL reconstruction run's rows ──────────

def test_measures_a_real_reconstruction_run(tmp_path, monkeypatch):
    """The phase A code writes the run (tests/test_eventcal_backfill's
    synthetic DB, 2026-10-05..16); phase B reads its columns as written.  Too
    few sessions for any criterion: nothing may be promoted."""
    from tests.test_eventcal_backfill import END, START, _build
    p = _build(tmp_path / "real.db")
    ident = R.code_identity()
    monkeypatch.setattr(R, "code_identity", lambda: {**ident, "git_head": SY.FAKE_HEAD})   # the tree has no .git
    out = R.run(p, start=START, end=END, write=True,
                source={"copy_started_utc": "2026-11-14T17:50:00Z", "copy_finished_utc": "2026-11-14T17:50:01Z"})
    assert out["status"] == "WRITTEN"
    res = CAL.measure(p, out["run_key"], B=19, **SY.guards(sample_range=(START, END)))
    rep = res["report"]
    assert rep["sample"]["n_by_scope"]["H1"] == 0 and rep["sample"]["n_by_scope"]["H2"] == out["sample"][
        "n_decision_sessions"]
    assert all(rep["indicators"][i]["verdict"] == "PROVISIONAL" for i in ("SER", "SV", "COMPOSITE"))
    assert len(rep["inference"]["labels"]) == 123
    h1 = [d for d in rep["inference"]["labels"] if "|H1|" in d["label"]]
    assert h1 and all(d["detail"].get("empty_scope") for d in h1)
    ex = rep["sample"]["exclusions"]["ALL"]
    assert ex["COMPOSITE"]["BALANCED_P1"]["no_s7_row"] >= 1     # the fixture's session without a structure
    assert rep["data"]["row_counts"]["eventcal_reconstruction_v1"] == out["rows_written"]


# ── the risk UI badge reads the label from /api/calendar/calibration ──────────

def test_ui_badge_reads_the_calibration_label(tmp_path):
    from tests import test_calendar_page_ui as UI
    assert "calLoadCalib()" in UI._fn("loadCalendar") and "'/api/calendar/calibration'" in UI.CAL_JS
    body = r"""
out.none = calProv(true, 'SV');
CAL.calib = {rows_present:true, indicators:{
  SER:{label:'VALIDATED', reason:'SER VALIDATED — Stage 6 calibration passed'},
  SV:{label:'PROVISIONAL', reason:'SV PROVISIONAL — Stage 6 calibration failed: SV-1.IC: ic 0.05 (required IC >= 0.1)'},
  COMPOSITE:{label:'VALIDATED', reason:'COMPOSITE VALIDATED'}, CC:{label:'VALIDATED', reason:'CC VALIDATED'}}};
out.serGate = calProv(true, 'SER', {ser_gate_types_only:true});
out.serMixed = calProv(true, 'SER', {ser_gate_types_only:false, non_gate_types:['ECB_GC']});
out.serNoScope = calProv(true, 'SER');
out.sv = calProv(true, 'SV');
out.comp = calProv(false, 'COMPOSITE', {ser_gate_types_only:true});
out.compMixed = calProv(false, 'COMPOSITE', {ser_gate_types_only:false});
out.cc = calProv(true, 'CC');
out.generic = calProv(true);
out.scope = calSerScope({clusters:[{cluster_key:'a', w:0.3}, {cluster_key:'b', w:0}],
  events:[{cluster_key:'a', event_type:'US_CPI', gate_required:true}, {cluster_key:'b', event_type:'ECB_GC', gate_required:false}]});
out.scopeMixed = calSerScope({clusters:[{cluster_key:'b', w:0.2}],
  events:[{cluster_key:'b', event_type:'ECB_GC', gate_required:false}]});
CAL.calib = {rows_present:false, indicators:{SER:{label:'VALIDATED'}}};
out.noRows = calProv(true, 'SER', {ser_gate_types_only:true});
CAL.calib = null;
out.failed = calProv(true, 'CC');
"""
    r = UI.node_render(body, {}, tmp_path)
    prov = '>PROVISIONAL</span>'
    assert prov in r["none"] and "unless the Stage 6 calibration validated its indicator" in r["none"]
    assert 'class="rk-val"' in r["serGate"] and ">VALIDATED</span>" in r["serGate"]
    assert prov in r["serMixed"] and "non-gate event weights not calibrated" in r["serMixed"]
    assert prov in r["serNoScope"]                               # no day scope: never VALIDATED
    assert prov in r["sv"] and "required IC &gt;= 0.1" in r["sv"]  # the failure numbers in the tooltip
    assert ">V</span>" in r["comp"] and ">P</span>" in r["compMixed"]
    assert ">VALIDATED</span>" in r["cc"] and prov in r["generic"]
    assert r["scope"]["ser_gate_types_only"] is True
    assert r["scopeMixed"] == {"ser_gate_types_only": False, "non_gate_types": ["ECB_GC"]}
    assert prov in r["noRows"] and prov in r["failed"]           # absent rows / failed fetch -> PROVISIONAL
    # rule 1b markers keep their PROVISIONAL tag regardless (HP / HOLD EXTREME titles)
    assert "· PROVISIONAL`)}\"></span>" in UI._fn("calHoldCorner")


# ── amendment A1 (docs/EVENTCAL_PREREGISTRATION_A1.md): pin + guards ──────────

A1_RELPATH = "docs/EVENTCAL_PREREGISTRATION_A1.md"
MEASURED_RUN_KEY = "ceaa1fe42e6d1144eef46b717ad313162ddedc288f2945f2d1e7e8e22b1a01b7"


def _checked(p: Path, **kw):
    """load_run_checked on a synthetic copy (cheap: no targets, no bootstrap)."""
    eng = create_engine(f"sqlite:///{p}")
    try:
        with eng.connect() as conn:
            return CAL.load_run_checked(conn, SY.RUN_KEY, **{**SY.guards(), **kw})
    finally:
        eng.dispose()


def _checked_refused(p: Path, match: str, **kw):
    with pytest.raises(CAL.CalibrationRefused, match=match):
        _checked(p, **kw)


def test_a1_is_pinned_and_verified_by_check_amendments(strong, monkeypatch):
    import hashlib
    assert [rel for rel, _ in CAL.AMENDMENTS] == [A1_RELPATH]
    sha = hashlib.sha256((CCN.REPO_ROOT / A1_RELPATH).read_bytes()).hexdigest()
    assert CAL.AMENDMENTS[0][1] == sha
    assert CAL.check_amendments() == [{"path": A1_RELPATH, "sha256": sha}]
    _, res = strong
    assert res["report"]["amendments"] == [{"path": A1_RELPATH, "sha256": sha}]
    assert json.loads(CAL.rows_for(res)[0]["amendments_json"]) == [{"path": A1_RELPATH, "sha256": sha}]
    monkeypatch.setattr(CAL, "AMENDMENTS", ((A1_RELPATH, "0" * 64),))
    with pytest.raises(CAL.CalibrationRefused, match="frozen amendment"):
        CAL.check_amendments()
    p, _ = strong
    _refused(p, "frozen amendment")


def test_a1_text_records_every_operator_decision():
    txt = " ".join((CCN.REPO_ROOT / A1_RELPATH).read_text().split())
    for needle in (CCN.PREREG_SHA256, CAL.PREREG_COMMIT, MEASURED_RUN_KEY, "2021-02-15..2026-10-29",
                   "c1293a3", "rule_fired", "holding_period_extreme", "direct standardisation",
                   "y1 and g only", "mean(y1 | B) = 0", CAL.FROZEN_S7_RULES_FINGERPRINT, CAL.S7_OTHER_RULES_REASON,
                   "every table the measurement reads", "gate_session_list", "refuses", "outcome-blind",
                   "None of these readings can change a criterion verdict", CCN.CONSTANTS_HASH_AT_FREEZE):
        assert needle in txt, needle
    for t in CAL.MEASUREMENT_TABLES_READ:
        assert f"`{t}`" in txt or t in ("eventcal_reconstruction_run_v1", "eventcal_reconstruction_v1",
                                        "eventcal_reconstruction_profile_v1"), t
    # the frozen pre-registration itself is untouched
    CCN.check_prereg_frozen()
    CCN.check_constants_under_test()


def test_a1_guard_sample_range_must_equal_the_preregistered_range(tmp_path):
    p = SY.build_copy(tmp_path / "rng.db")                       # synthetic run: 2023-01-02..2024-12-31
    _checked_refused(p, r"sample range .* is not the pre-registered \['2021-02-15', '2026-10-29'\]",
                     _test_sample_range=None)
    _refused(p, "is not the pre-registered", _test_sample_range=None)          # through measure()
    full = SY.build_copy(tmp_path / "full.db", sample_range=(CCN.SAMPLE_START, CCN.SAMPLE_END))
    run, checks = _checked(full, _test_sample_range=None)        # the guard passes on the exact range
    assert checks["sample_range"] == ["2021-02-15", "2026-10-29"]
    off = SY.build_copy(tmp_path / "off.db", sample_range=(CCN.SAMPLE_START, CCN.SAMPLE_END - dt.timedelta(days=1)))
    _checked_refused(off, "is not the pre-registered", _test_sample_range=None)


def test_a1_guard_git_head_must_be_recorded(tmp_path):
    p = SY.build_copy(tmp_path / "nohead.db", git_head=None)
    _checked_refused(p, r"recorded no git head \(code_json.git_head\)")
    _refused(p, "recorded no git head")


def test_a1_guard_git_head_must_be_or_descend_from_the_prereg_commit(tmp_path):
    p = SY.build_copy(tmp_path / "head.db", git_head="b" * 40)
    g = SY.FakeGit()
    g.commits.add("b" * 40)                                      # a commit, but not a descendant
    _checked_refused(p, "does not descend from the pre-registration commit", git=g)
    _checked_refused(p, "is not a commit", git=SY.FakeGit())    # unknown to the repository
    g.descendants.add("b" * 40)
    _, checks = _checked(p, git=g)
    assert checks["prereg_commit"]["ancestry"] == "verified"
    exact = SY.build_copy(tmp_path / "exact.db", git_head=CAL.PREREG_COMMIT)
    _, checks = _checked(exact)
    assert checks["prereg_commit"]["ancestry"].startswith("verified (head is the pre-registration commit)")
    assert checks["code_files"] == {"git_head": CAL.PREREG_COMMIT, "n_files": len(R.CODE_FILES),
                                    "all_match_git_blobs": True}


def test_a1_guard_every_recorded_file_hash_equals_the_git_blob_at_the_head(tmp_path):
    p = SY.build_copy(tmp_path / "files.db")
    g = SY.FakeGit()
    _, checks = _checked(p, git=g)
    assert checks["code_files"]["all_match_git_blobs"] is True
    assert {path for rev, path in g.calls if rev == SY.FAKE_HEAD} == set(R.CODE_FILES)   # every file looked up
    _checked_refused(p, r"backend/eventcal/scoring.py: recorded [0-9a-f]{64}, blob at aaaaaaaaaaaa [0-9a-f]{64}",
                     git=SY.FakeGit(blobs={"backend/eventcal/scoring.py": b"# changed\n"}))
    _checked_refused(p, r"backend/forecast/s7_data.py: recorded [0-9a-f]{64}, blob at aaaaaaaaaaaa None",
                     git=SY.FakeGit(missing=("backend/forecast/s7_data.py",)))
    _refused(p, "differ from the git blobs", git=SY.FakeGit(blobs={"backend/eventcal/service.py": b"x"}))
    files = SY.tree_code_files()
    files.pop("backend/eventcal/store.py")
    _checked_refused(SY.build_copy(tmp_path / "short.db", code_files=files),
                     r"is not reconstruction.CODE_FILES \(missing \['backend/eventcal/store.py'\]")
    _checked_refused(SY.build_copy(tmp_path / "empty.db", code_files={}), "recorded no code file hashes")


def test_a1_guard_git_unavailable_refuses_never_skips(tmp_path):
    p = SY.build_copy(tmp_path / "nogit.db")
    _checked_refused(p, "git is unavailable", git=SY.FakeGit(available=False))
    norepo = tmp_path / "not_a_repo"
    norepo.mkdir()
    _checked_refused(p, "git is unavailable", git=CAL.GitRepo(norepo))
    _refused(p, "git is unavailable", git=None, repo=norepo)     # measure(repo=...) builds a GitRepo
    import subprocess as sp
    real = sp.run
    sp_calls = []

    def no_git(cmd, *a, **k):                                    # the git binary itself missing
        sp_calls.append(cmd)
        raise FileNotFoundError("git")
    try:
        sp.run = no_git
        _checked_refused(p, "git is unavailable", git=CAL.GitRepo(norepo))
    finally:
        sp.run = real
    assert sp_calls and sp_calls[0][0] == "git"


def test_a1_git_resolver_reads_blobs_read_only(tmp_path):
    import shutil
    import subprocess as sp
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    sp.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "a.txt").write_bytes(b"alpha\n")
    sp.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    sp.run(["git", "-C", str(repo), *env, "commit", "-q", "-m", "one"], check=True)
    head = sp.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "a.txt").write_bytes(b"working tree edit\n")         # the blob, not the working tree, is read
    g = CAL.GitRepo(repo)
    assert g.blob(head, "a.txt") == b"alpha\n"
    assert g.blob(head, "missing.txt") is None
    assert g.is_commit(head) and not g.is_commit("0" * 40)
    assert g.descends_from(head, head)
    assert not g.available()                                     # it does not hold the prereg commit
    status = sp.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert status.strip() == "M a.txt"                           # nothing staged or written by the resolver


def test_a1_row_counts_cover_every_table_read(strong):
    p, res = strong
    counts = res["report"]["data"]["row_counts"]["tables_read"]
    assert set(counts) == set(CAL.MEASUREMENT_TABLES_READ)            # canonical JSON sorts the keys
    con = sqlite3.connect(p)
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for t, n in counts.items():
        assert n == (con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] if t in have else None), t
    con.close()
    assert counts[R.RUN_TABLE] == 1 and counts["daily_ohlc"] > 0 and counts["s7_structure_sample"] > 0


def test_a1_measurement_reads_no_table_outside_the_counted_list(tmp_path):
    """sqlite trace of a whole measure(): every table any statement names on
    the copy is in MEASUREMENT_TABLES_READ (so row_counts covers it)."""
    import re
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    p = SY.build_copy(tmp_path / "trace.db")
    stmts: list = []

    def on_connect(dbapi_conn, _rec):
        try:
            files = [r[2] for r in dbapi_conn.execute("PRAGMA database_list").fetchall()]
        except Exception:
            return
        if any(f and Path(f).resolve() == p.resolve() for f in files):
            dbapi_conn.set_trace_callback(stmts.append)
    event.listen(Engine, "connect", on_connect)
    try:
        CAL.measure(p, SY.RUN_KEY, B=9, **SY.guards())
    finally:
        event.remove(Engine, "connect", on_connect)
    con = sqlite3.connect(p)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    con.close()
    named = {t for t in tables if any(re.search(rf"\b{re.escape(t)}\b", s) for s in stmts)}
    assert stmts and R.TABLE in named and "daily_ohlc" in named
    assert named <= set(CAL.MEASUREMENT_TABLES_READ), sorted(named - set(CAL.MEASUREMENT_TABLES_READ))


def test_a1_touch_join_requires_the_frozen_rules_fingerprint(tmp_path, monkeypatch):
    from backend.forecast import s7_data as SD
    assert SD.rules_fingerprint(SD.default_rule().template) == CAL.FROZEN_S7_RULES_FINGERPRINT
    assert SD.rules_ref(SD.default_rule()) == CAL.FROZEN_S7_RULES_REF
    p = SY.build_copy(tmp_path / "s7.db", s7_other_rules_every=10)
    con = sqlite3.connect(p)
    other = {r[0] for r in con.execute("SELECT session_date FROM s7_structure_sample WHERE rules_fingerprint != ?",
                                       (CAL.FROZEN_S7_RULES_FINGERPRINT,))}
    dec = [r[0] for r in con.execute(f"SELECT session_date FROM {R.TABLE} WHERE run_key = ?", (SY.RUN_KEY,))]
    s7 = {r[0] for r in con.execute("SELECT session_date FROM s7_structure_sample")}
    con.close()
    assert other
    res = CAL.measure(p, SY.RUN_KEY, B=9, **SY.guards())
    meta = res["report"]["data"]["row_counts"]["s7_structure_sample"]
    assert meta["rows_other_rules"] == len(other) and meta["sessions_other_rules"] == sorted(other)
    for pid in CCN.PROFILES:
        ex = res["report"]["sample"]["exclusions"]["ALL"]["COMPOSITE"][pid]
        assert ex[CAL.S7_OTHER_RULES_REASON] == len(other & set(dec))       # its own reason
        assert ex["no_s7_row"] == len(set(dec) - s7)                          # not folded into no_s7_row
    monkeypatch.setattr(SD, "rules_fingerprint", lambda template: "1" * 64)
    _refused(p, "rules fingerprint .* is not the frozen")


def test_a1_ser2_zero_bottom_mean_or_small_n_is_undefined_and_fails():
    x = np.arange(40, dtype=float)
    y = np.where(x < 10, 0.0, 1.0)
    g = CAL.tail_groups(x, y)
    assert g["undefined"] == "mean(y1 | B) = 0" and CAL.tail_ratio(x, y) is None
    assert "undefined" in CAL.tail_groups(x[:29], y[:29] + 1.0)
    assert CAL.INTERPRETATION_NOTES["SER-2.undefined"].startswith("SER-2 with observed mean(y1 | B) = 0")


def test_a1_cli_passes_repo_and_refuses_without_git(tmp_path, monkeypatch):
    from scripts import eventcal_calibrate as CLI
    p = SY.build_copy(tmp_path / "clirepo.db")
    monkeypatch.setattr(CAL, "measure", functools.partial(CAL.measure, B=B_TEST,
                                                          _test_sample_range=(SY.START, SY.END)))
    norepo = tmp_path / "plain_dir"
    norepo.mkdir()
    lines: list = []
    assert CLI.main(["--db", str(p), "--run-key", SY.RUN_KEY, "--repo", str(norepo)], out=lines.append) == 2
    assert any("git is unavailable" in s and str(norepo) in s for s in lines)
