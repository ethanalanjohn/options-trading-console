"""
tests/eventcal_calib_synth.py — SYNTHETIC research copies for the Stage 6
phase B measurement tests (tests/test_eventcal_calibrate.py).

Everything here is invented: a weekday session list 2021-2024 (+ the 2025
feed.calendar days), NIFTY bars whose next-session volatility is driven by a
PLANTED SER (strength `k_ser`) and by a PLANTED persistent latent that the
synthetic SV reads (strength `gamma_sv`), synthetic composites whose touch
probability rises with the score, and one reconstruction run (rows written
straight into reconstruction.DDL's tables, every column filled) that passes
the §5 preconditions.  No market data, no real score, no real outcome.

The A1 §9 git guards are met with FakeGit, an injected blob resolver: no real
repository is read.  The run records FAKE_HEAD (a descendant of the
pre-registration commit in FakeGit) and the sha256 of each CODE_FILES file
of this tree, and FakeGit serves this tree's bytes as the blobs at FAKE_HEAD.
`guards()` gives the keyword arguments every synthetic measure() call passes.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from typing import Optional

import numpy as np
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.db.models import Base
from backend.eventcal import calibration_contracts as CCN
from backend.eventcal import reconstruction as R
from backend.eventcal import scoring as SC
from backend.eventcal import service
from backend.eventcal.models import ensure_eventcal_triggers
from backend.feed.calendar import is_trading_day
from backend.forecast import s7_data as SD
from backend.rules.experiment import special_session

D = dt.date
START, END = D(2023, 1, 2), D(2024, 12, 31)      # synthetic sample: both halves populated
BARS_FROM = D(2021, 1, 4)
GOOD_RECORDED_AT = "2026-11-14T18:30:00+00:00"
GOOD_COPY_STARTED = "2026-11-14T17:48:19Z"
RUN_KEY = "f" * 64
FAKE_HEAD = "a" * 40                               # a synthetic commit descending from the prereg commit


def tree_code_files() -> dict:
    """sha256 of every reconstruction.CODE_FILES file in this tree."""
    return {rel: hashlib.sha256((CCN.REPO_ROOT / rel).read_bytes()).hexdigest() for rel in R.CODE_FILES}


class FakeGit:
    """Injected stand-in for calibration.GitRepo (same methods).  Holds the
    pre-registration commit (with the frozen file at the pinned time) and
    FAKE_HEAD, whose blobs are this tree's files unless overridden."""

    def __init__(self, *, available: bool = True, descendants=None, blobs: Optional[dict] = None,
                 missing: tuple = ()):
        from backend.eventcal import calibration as CAL
        self._available = available
        self.commits = {CAL.PREREG_COMMIT, FAKE_HEAD} | set(descendants or ())
        self.descendants = {CAL.PREREG_COMMIT, FAKE_HEAD} if descendants is None else set(descendants)
        self.overrides = dict(blobs or {})
        self.missing = set(missing)
        self.calls: list = []

    def available(self) -> bool:
        return self._available

    def is_commit(self, rev: str) -> bool:
        return rev in self.commits

    def blob(self, rev: str, path: str) -> Optional[bytes]:
        from backend.eventcal import calibration as CAL
        self.calls.append((rev, path))
        if rev == CAL.PREREG_COMMIT and path == CCN.PREREG_RELPATH:
            return CCN.PREREG_PATH.read_bytes()
        if rev not in self.commits or path in self.missing:
            return None
        if path in self.overrides:
            return self.overrides[path]
        f = CCN.REPO_ROOT / path
        return f.read_bytes() if f.exists() else None

    def commit_time(self, rev: str):
        from backend.eventcal import calibration as CAL
        return CAL.PREREG_COMMITTED_AT_UTC if rev == CAL.PREREG_COMMIT else None

    def descends_from(self, ancestor: str, head: str) -> bool:
        from backend.eventcal import calibration as CAL
        return ancestor == CAL.PREREG_COMMIT and head in self.descendants

    def describe(self) -> str:
        return "fake-git (synthetic)"


def guards(**kw) -> dict:
    """measure()/load_run_checked() keyword arguments for a synthetic copy."""
    return {"git": kw.pop("git", None) or FakeGit(), "_test_sample_range": kw.pop("sample_range", (START, END))}


def weekdays(a: dt.date, b: dt.date) -> list[dt.date]:
    out, d = [], a
    while d <= b:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def session_dates() -> list[dt.date]:
    """bhavcopy dates (weekdays through 2024) + feed.calendar days early 2025."""
    tail, d = [], D(2025, 1, 1)
    while d <= D(2025, 3, 31):
        if is_trading_day(d):
            tail.append(d)
        d += dt.timedelta(days=1)
    return weekdays(BARS_FROM, D(2024, 12, 31)) + tail


def _session_defaults(Dis: str, half: str) -> dict:
    return {
        "run_key": RUN_KEY, "reconstruction_id": R.RECONSTRUCTION_ID, "session_date": Dis,
        "instant_ist": f"{Dis}T15:00:00+05:30", "instant_utc": f"{Dis}T09:30:00+00:00", "half": half,
        "ser_state": "OK", "ser_score": 0.0, "ser_score_lower_bound": None, "ser_band": "LOW", "ser_band_floor": None,
        "ser_n_clusters": 0, "ser_lookahead_truncated": 0, "ser_n_coverage_gaps": 0, "ser_clusters_json": "[]",
        "ser_reasons_json": "[]", "ser_untimed_state": "OK", "ser_untimed_score": 0.0,
        "ser_untimed_score_lower_bound": None, "ser_untimed_clusters_json": "[]", "adhoc_closures_in_window": 0,
        "missing_file_days_in_window": 0, "session_list_deviations_json": "{}", "sv_state": "OK", "sv_score": 50.0,
        "sv_band": "ELEVATED", "sv_n_ok": 3, "sv_components_json": "[]", "sv_data_through": None,
        "prev_gate_session": None, "cov_covered_through_offset": 3, "cov_calendar_available": 1, "cov_reason": None,
        "c_status": 1.0, "c_cite": 1.0, "n_uncited_gate_rows": 0, "hold_state": "OK", "hold_expiry": None,
        "hold_exit_session": None, "hold_n_sessions": 5, "hold_json": "{}", "inputs_json": "{}",
        "inputs_fingerprint": "0" * 64, "audit_json": json.dumps({k: 0 for k in R.AUDIT_COUNTERS}),
        "code_sha256": "c" * 64, "prereg_sha256": CCN.PREREG_SHA256, "config_hash": CCN.CONSTANTS_HASH_AT_FREEZE,
    }


def build_copy(path: Path, *, seed: int = 7, k_ser: float = 4.0, gamma_sv: float = 0.9, event_cut: float = 40.0,
               max_events: Optional[int] = None, low_n: Optional[int] = None, n_unknown: int = 12,
               touch_slope: float = 0.8,
               recorded_at: str = GOOD_RECORDED_AT, copy_started: Optional[str] = GOOD_COPY_STARTED,
               extra_run: bool = False, run_audit_bad: bool = False, session_audit_bad: bool = False,
               config_hash: str = CCN.CONSTANTS_HASH_AT_FREEZE, git_head: Optional[str] = FAKE_HEAD,
               code_files: Optional[dict] = None, sample_range: Optional[tuple] = None,
               s7_other_rules_every: Optional[int] = None) -> Path:
    """One synthetic research copy holding one reconstruction run (RUN_KEY)."""
    rng = np.random.default_rng(seed)
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    ensure_eventcal_triggers(eng)
    R.ensure_tables(eng)
    days = session_dates()
    bh = [d for d in days if d.year <= 2024]
    dec = [d for d in days if START <= d <= END and special_session(d) is None]
    dec_set = set(dec)
    # ── planted scores ──
    ser = {}
    for d in dec:
        ser[d] = 0.0 if rng.random() < 0.5 else round(float(rng.uniform(0.0, 100.0)), 1)
    lat, l = {}, 0.0                                       # persistent latent -> next-day vol, read by SV
    for d in days:
        l = 0.9 * l + math.sqrt(1 - 0.81) * float(rng.standard_normal())
        lat[d] = l
    # ── bars: sigma of day t from SER(t-1) and latent(t-1) ──
    with eng.begin() as c:
        c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, traded, "
                       "source_format, source_file, ingested_at) VALUES (:d, 'NIFTY', 'OPTIDX', :d, 0.0, 'CE', 0, "
                       "'udiff', 't', 'x')"), [{"d": d.isoformat()} for d in bh])
        px, bars, prev = 18000.0, [], None
        for d in days:
            s_prev = ser.get(prev, 0.0) if prev is not None else 0.0
            lp = lat[prev] if prev is not None else 0.0
            sig = 0.008 * (1.0 + k_ser * s_prev / 100.0) * math.exp(gamma_sv * lp)
            u = float(rng.normal(0, 0.4 * sig))
            dd = float(rng.normal(0, 0.9 * sig))
            o = px * math.exp(u)
            cl = o * math.exp(dd)
            h = max(o, cl) * math.exp(abs(float(rng.normal(0, 0.3 * sig))))
            lo = min(o, cl) * math.exp(-abs(float(rng.normal(0, 0.3 * sig))))
            bars.append({"d": d.isoformat(), "o": o, "h": h, "l": lo, "c": cl})
            px, prev = cl, d
        c.execute(text("INSERT INTO daily_ohlc (symbol, date, open, high, low, close) VALUES ('NIFTY', :d, :o, :h, "
                       ":l, :c)"), bars)
    # ── reconstruction rows ──
    idx = {d: i for i, d in enumerate(days)}
    n_events = 0
    srows, prows = [], []
    unknown_at = set(dec[5:5 + n_unknown * 7:7]) if n_unknown else set()
    u_seq = (np.arange(len(dec)) * 0.6180339887498949) % 1.0
    for j, d in enumerate(dec):
        Dis = d.isoformat()
        half = "FIRST" if d < CCN.SECOND_HALF_FROM else "SECOND"
        r = _session_defaults(Dis, half)
        s = ser[d]
        nxt = days[idx[d] + 1]
        clusters = []
        if s > event_cut and (max_events is None or n_events < max_events):
            clusters.append({"key": "C1", "offset": 1, "w": round(s / 100.0, 6), "impact_session": nxt.isoformat(),
                             "types": ["US_CPI"]})
            n_events += 1
        elif s > 0:
            clusters.append({"key": "C3", "offset": 3, "w": round(s / 200.0, 6), "impact_session": None,
                             "types": ["RBI_MPC"]})
        r.update(ser_score=s, ser_band=SC.band_of(s), ser_clusters_json=json.dumps(clusters),
                 ser_untimed_score=round(s * 0.95, 1), ser_untimed_clusters_json=json.dumps(clusters),
                 ser_n_clusters=len(clusters))
        if d in unknown_at:
            r.update(ser_state="UNKNOWN", ser_score=None, ser_band=None, ser_score_lower_bound=round(s, 1),
                     ser_band_floor=SC.band_of(s), ser_untimed_state="UNKNOWN", ser_untimed_score=None)
        if j % 50 == 3:
            r["adhoc_closures_in_window"] = 1
        sv = float(np.clip(50.0 + 18.0 * lat[d], 0.0, 100.0))
        r.update(sv_score=round(sv, 1), sv_band=SC.band_of(sv))
        if j % 23 == 0:
            r.update(sv_state="UNKNOWN", sv_score=None, sv_band=None)
        prevd = days[idx[d] - 1].isoformat()
        r["inputs_json"] = json.dumps({"v1_events": [], "schedule_docs": [], "event_v2_visible": 0,
                                       "sv": {"vol_last": prevd, "vix_last": prevd, "feature_last": None,
                                              "bars_last": prevd, "har": {"authorised": d >= D(2023, 4, 25)}}})
        if session_audit_bad and j == 10:
            r["audit_json"] = json.dumps({**{k: 0 for k in R.AUDIT_COUNTERS}, "event_v2_rows_visible": 1})
        srows.append(r)
        # composites: score uniform, touched rises with the score (deterministic low-discrepancy draw)
        if low_n is not None:
            score = round(float(20.0 + 80.0 * rng.random()), 1) if j >= low_n else round(float(19.0 * rng.random()), 1)
        else:
            score = round(float(100.0 * rng.random()), 1)
        state, band, rule = "OK", SC.band_of(score), "5"
        if j % 31 == 7:
            state, band, rule, score_v = "RISK_ASSESSMENT_INCOMPLETE", None, "1", None
        else:
            score_v = score
        r1b_i = "null"
        if state == "OK" and band == "EXTREME" and j % 5 == 0:
            rule = "1b"
            r1b_i = json.dumps({"tier": "OVERRIDE", "value": 85.0})
        mark = json.dumps({"tier": "MARKER", "value": 81.0}) if (j % 9 == 4 and state == "OK") else "null"
        complete = 0 if j % 37 == 11 else 1
        for pid, n in service.profile_windows().items():
            prows.append({"run_key": RUN_KEY, "session_date": Dis, "profile_id": pid, "window_sessions": n,
                          "c_cov": float(complete), "cc_hist": 55.0 * complete + 45.0,
                          "cc_level": "HIGH" if complete else "LOW", "gate_window_available": 1,
                          "gate_window_covered_through": n if complete else n - 1,
                          "gate_window_complete": complete, "gate13_state": None, "gate13_status": None,
                          "gate13_verdict": None, "comp_state": state, "comp_score": score_v,
                          "comp_score_lower_bound": None, "comp_band": band, "comp_band_floor": None,
                          "comp_rule": rule, "comp_unknown_json": "[]",
                          "comp_extreme_component_json": json.dumps({"component": "SER"}) if (
                              state != "OK" and j % 2 == 1) else "null",
                          "hold_1b_i_json": r1b_i, "hold_1b_ii_json": mark})
        p_touch = 0.5 + touch_slope * (score / 100.0 - 0.5)
        r["_touched"] = int(u_seq[j] < p_touch)
    # ── s7_structure_sample: touch labels (structural columns dummy) ──
    con = sqlite3.connect(path)
    con.execute(SD._DDL)
    fp, ref = SD.rules_fingerprint(SD.default_rule().template), SD.rules_ref(SD.default_rule())
    for j, r in enumerate(srows):
        if j % 41 == 2:
            continue                                       # no structure row
        touched = None if j % 43 == 5 else r["_touched"]
        d = D.fromisoformat(r["session_date"])
        exp = d + dt.timedelta(days=14)
        first = days[min(idx[d] + 2, len(days) - 1)].isoformat() if touched else None
        other = s7_other_rules_every is not None and j % s7_other_rules_every == 1
        con.execute(f"INSERT INTO {SD.TABLE} (session_date, expiry, time_exit_session, spot, short_put, long_put, "
                    "short_call, long_call, entry_prices_json, entry_ivs_json, holding_sessions, notes_json, "
                    "rules_ref, rules_fingerprint, built_at, builder, touched, first_touch_session, terminal_close) "
                    "VALUES (?, ?, ?, 100, 90, 85, 110, 115, '{}', '{}', 9, '[]', ?, ?, 'x', 'test', ?, ?, ?)",
                    (r["session_date"], exp.isoformat(), exp.isoformat(), ref, "0" * 64 if other else fp,
                     touched, first,
                     120.0 if (touched and j % 3 == 0) else 100.0))
    con.commit()
    con.close()
    for r in srows:
        r.pop("_touched")
    with Session(eng) as db:
        digest = R.sha256_text(R.canonical([x.isoformat() for x in service.gate_session_list(db, END)]))
    data = {"calendar_fingerprint": "synthetic", "session_list": {"digest": digest},
            "har_auth_registry_id": 1, "source": {"copy_started_utc": copy_started,
                                                  "copy_finished_utc": "2026-11-14T17:48:21Z"}
            if copy_started else {}}
    run = {"run_key": RUN_KEY, "reconstruction_id": R.RECONSTRUCTION_ID, "recorded_at": recorded_at,
           "prereg_path": CCN.PREREG_RELPATH, "prereg_sha256": CCN.PREREG_SHA256, "config_hash": config_hash,
           "config_json": "{}", "code_sha256": "c" * 64,
           "code_json": json.dumps({"git_head": git_head,
                                    "files": tree_code_files() if code_files is None else code_files}),
           "data_fingerprint": "d" * 64, "data_json": json.dumps(data),
           "sample_json": json.dumps({"range": [x.isoformat() for x in (sample_range or (START, END))],
                                      "n_decision_sessions": len(dec),
                                      "excluded_special_sessions": [{"session": "2024-11-01", "reason": "muhurat"}]}),
           "audit_json": json.dumps({k: (1 if run_audit_bad and k == "non_pit_reads" else 0)
                                     for k in R.AUDIT_COUNTERS}),
           "leakage_audit_json": json.dumps({"ok": True}), "summary_json": "{}", "n_session_rows": len(srows),
           "n_profile_rows": len(prows), "runtime_s": 1.0}
    with eng.begin() as c:
        R._insert(c, R.TABLE, srows)
        R._insert(c, R.PROFILE_TABLE, prows)
        R._insert(c, R.RUN_TABLE, [run])
        if extra_run:
            R._insert(c, R.RUN_TABLE, [{**run, "run_key": "e" * 64}])
    eng.dispose()
    assert dec_set
    return path
