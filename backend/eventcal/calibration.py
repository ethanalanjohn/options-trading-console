"""
eventcal/calibration.py — Stage 6 phase B: the MEASUREMENT of the PROVISIONAL
Calendar & Event Risk indicators exactly as docs/EVENTCAL_PREREGISTRATION.md
(FROZEN, sha256 pinned in calibration_contracts.PREREG_SHA256) specifies.
scripts/eventcal_calibrate.py is the CLI.

Order (prereg §5): the run refuses unless
  * check_prereg_frozen() and check_constants_under_test() pass (first thing);
  * the copy holds exactly ONE reconstruction run and it is the named run_key;
  * that run was produced under this pre-registration and these constants,
    after the pre-registration commit (recorded_at and the recorded copy time
    both after PREREG_COMMITTED_AT_UTC; when a git head was recorded and git is
    available, the prereg commit must be its ancestor);
  * its leakage audit is ok: the stored audit and a fresh re-run of
    reconstruction.leakage_audit on the copy are all zeros;
  * the copy's gate session list still has the digest the run recorded;
  * (amendment A1 §9) the run's recorded sample range is exactly
    [SAMPLE_START, SAMPLE_END]; it recorded a git head; that head is the
    pre-registration commit or descends from it; and every file sha256 in its
    code_json equals the git blob at that head (read-only git on the repo
    passed in; git unavailable -> refuse, never skip).

Then, in one pass, from the copy (only the named run_key's rows are read):
  §3 targets      y1 = |ln(C_n(D)/C_D)|, g = |ln(O_n(D)/C_D)|, rho5 =
                  YZ(s_0..s_5, window 5, 252) / sqrt(252 * HAR(bars<=D, s_1, h=5).var_daily),
                  the C2C secondary rho5_c2c = sqrt(RV5 / HAR(bars<D, D, h=5).var_daily),
                  and the s7_structure_sample touch join (touched, first-touch
                  offset, terminal breach — the last two reported only);
  §4 statistics   SER-1..3, SV-1, CMP-1/2 (per profile), CC-1, every reported
                  secondary and sensitivity, whole sample and per half; every
                  one of the 123 Appendix A seed labels through
                  calibration_contracts.run_bootstrap (B = 9,999);
  §6 recording    one append-only eventcal_calibration_v1 row per indicator
                  (with --register), VALIDATED only when every criterion of the
                  indicator passed and the hashes match.

Nothing here re-implements a contract helper: seeds, the stationary draw,
Spearman IC, the centred p, the percentile CI, run_bootstrap, Criterion,
decide_verdict and label_for all come from calibration_contracts.

Interpretation notes (INTERPRETATION_NOTES), frozen in
docs/EVENTCAL_PREREGISTRATION_A1.md (sha256 pinned in AMENDMENTS): the
readings of the reported-only rule 1b groups, the scope of exclusion
§1.2(b), SER-2 undefined (conservative), the touch join's frozen rules
fingerprint (narrowing) and the row counts.  Recorded on every report and
row.
"""
from __future__ import annotations

import bisect
import datetime as dt
import hashlib
import json
import math
import subprocess
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import numpy as np
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from . import calibration_contracts as CCN
from . import reconstruction as R

UTC = dt.timezone.utc

# §5 step 1: the pre-registration and calibration_contracts.py were first
# committed together in this commit (live repo); every measured run must have
# been produced after it.  Verified against git when git is available.
PREREG_COMMIT = "7912140b8585c6d787795d7d5bcd68bf70ae1f52"
PREREG_COMMITTED_AT_UTC = dt.datetime(2026, 11, 14, 17, 48, 8, tzinfo=UTC)
# frozen amendments (relpath, sha256) in force for this measurement
AMENDMENTS: tuple[tuple[str, str], ...] = (
    ("docs/EVENTCAL_PREREGISTRATION_A1.md", "daa3959302d56e3c3fd1f813484c1d01068bd553cc2167e9b52b465635e95062"),
)
# A1 §5 (e): the touch join additionally requires the frozen IRON_CONDOR_V1
# selection-rules fingerprint (s7_data.rules_fingerprint of the §1.1 rule)
FROZEN_S7_RULES_REF = "IRON_CONDOR_V1_BALANCED@v4#4e570b76b7a3"
FROZEN_S7_RULES_FINGERPRINT = "b8e32e44c7b00b64eb45d23cdb4b4a402d80906b26ad9daeb396601c6bd8572f"
S7_OTHER_RULES_REASON = "s7_row_other_rules_fingerprint"
# A1 §6 (f): every table the measurement reads (row counts in data_json)
MEASUREMENT_TABLES_READ = (
    R.RUN_TABLE, R.TABLE, R.PROFILE_TABLE,                 # the reconstruction run
    "daily_ohlc", "s7_structure_sample",                   # targets (§3)
    "fo_bhavcopy_row", "chain_snapshot",                   # the gate session list (service.gate_session_list)
    "event_calendar_v1", "event_schedule_doc_v1", "event_v2", "event_revision_v2",
    "event_fetch_log_v2",                                  # the §2.6 SQL leakage audit re-run
    CCN.TABLE,                                             # the registration check
)
# the measurement code (code_json: reconstruction.CODE_FILES + these)
MEASUREMENT_FILES = ("backend/eventcal/calibration.py", "scripts/eventcal_calibrate.py")
REQUIRED_B = CCN.N_BOOT                      # a registered run always uses B = 9,999
HALF_SCOPES = {"H1": "FIRST", "H2": "SECOND"}
SER_OK = "OK"
GATE_TYPES_NOTE = ("validates 'SER on gate-type events' only (pre-registration §2.2): every non-gate base weight, "
                   "the earnings / BEA / IN_CPI-IIP / budget-survey family rules, status factors other than "
                   "CONFIRMED and the SOURCE CONFLICT downgrade stay PROVISIONAL")
SCOPE_TEXT = {
    "SER": "Scheduled Event Risk on the gate's v1 calendar (seven gate types) at T(D) = 15:00 IST; " + GATE_TYPES_NOTE
           + ". Display: VALIDATED on a day only when every cluster contributing w_c > 0 is a gate type (§6).",
    "SV": "Surprise Vulnerability on the SER < 25 subset against next-5-session Yang-Zhang vol over the same-day "
          "HAR forecast (pre-registration §3.3, §4.2); components as reconstructed point-in-time (§2.3).",
    "COMPOSITE": "Iron-condor composite per profile (RELAXED_P1, BALANCED_P1, STRICT_P1; all three must pass) against "
                 "the s7_structure_sample touch outcome (§3.4, §4.3). Rule 1b (both tiers, 1b(i) and the 1b(ii) "
                 "marker) stays PROVISIONAL whatever this verdict: no criterion for rule 1b is pre-registered "
                 "(§4.3); a COMPOSITE VALIDATED label never extends to rule 1b, and is shown only on days whose SER "
                 "label is VALIDATED (§6).",
    "CC": "Calendar Confidence: coverage consistency only (§4.4). CC_hist = 55*C_cov + 45 (§2.4); a pass validates "
          "only that the coverage component reproduces the gate's fail-closed coverage. C_fresh, C_health, C_status "
          "and C_cite weights and green rendering are not validated by history.",
}
INTERPRETATION_NOTES = {
    "R1B-I.RATES": "rule 1b(i) structures = composites whose rule_fired is '1b' (the rule 1b(i) override decided "
                   "the composite; a 1b(i) event under a rule-1 INCOMPLETE composite is not counted); comparison = "
                   "state OK, band LOW, no rule 1b(ii) marker",
    "R1B-II.RATES": "marked = composites carrying the rule 1b(ii) marker with a band (any state); 'unmarked "
                    "structures of the same band' = the unmarked touch rate per band, weighted by the marked "
                    "structures' band mix (direct standardisation); a marked band with no unmarked structure "
                    "makes the statistic undefined",
    "first_touch_offset": "first_touch_session offset from D counted in positions on the gate session list",
    "return_exclusion_b": "exclusion (b) (next session special) applies to the return targets y1 and g; rho5 / "
                          "rho5_c2c follow the §3.3 unavailability list",
    "SER-2.undefined": "SER-2 with observed mean(y1 | B) = 0 or fewer than 30 valid pairs is undefined and does not "
                       "pass (conservative; A1 §4)",
    "s7_rules_fingerprint": "the s7_structure_sample join additionally requires rules_fingerprint = "
                            "FROZEN_S7_RULES_FINGERPRINT; a row with another fingerprint is excluded under its own "
                            "reason 's7_row_other_rules_fingerprint' (narrowing; A1 §5)",
    "row_counts": "data_json.row_counts.tables_read = count(*) of every table in MEASUREMENT_TABLES_READ (A1 §6)",
}


class CalibrationRefused(RuntimeError):
    """A precondition of the pre-registration does not hold; nothing is measured or written."""


# ── small helpers ─────────────────────────────────────────────────────────────

def canonical(obj: Any) -> str:
    return json.dumps(_clean(obj), sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)


def _clean(x: Any) -> Any:
    """JSON-safe, deterministic: numpy scalars -> python, non-finite floats -> 'inf'/'-inf'/'nan'."""
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, (np.bool_,)):
        return bool(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        f = float(x)
        if math.isnan(f):
            return "nan"
        if math.isinf(f):
            return "inf" if f > 0 else "-inf"
        return f
    if isinstance(x, (dt.date, dt.datetime)):
        return x.isoformat()
    return x


def sha256_file(p: Path) -> Optional[str]:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def _parse_utc(s: Optional[str]) -> Optional[dt.datetime]:
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _git(*args: str, raw: bool = False, repo: Optional[Path] = None) -> Optional[subprocess.CompletedProcess]:
    """Read-only git (no optional locks) in `repo` (default: the measuring tree)."""
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(repo or CCN.REPO_ROOT), *args],
                              capture_output=True, text=not raw, timeout=30)
    except Exception:
        return None


class GitRepo:
    """Read-only access to the git repository holding PREREG_COMMIT and the
    reconstruction run's recorded head (A1 §9).  Only cat-file / show /
    merge-base are run; nothing is written.  Tests inject a fake with the same
    methods instead of a real repository."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _run(self, *args: str, raw: bool = False):
        return _git(*args, raw=raw, repo=self.path)

    def available(self) -> bool:
        r = self._run("cat-file", "-e", f"{PREREG_COMMIT}^{{commit}}")
        return r is not None and r.returncode == 0

    def is_commit(self, rev: str) -> bool:
        r = self._run("cat-file", "-e", f"{rev}^{{commit}}")
        return r is not None and r.returncode == 0

    def blob(self, rev: str, path: str) -> Optional[bytes]:
        """The bytes of `path` at commit `rev`, or None when it has no such blob."""
        r = self._run("cat-file", "blob", f"{rev}:{path}", raw=True)
        return r.stdout if r is not None and r.returncode == 0 else None

    def commit_time(self, rev: str) -> Optional[dt.datetime]:
        r = self._run("show", "-s", "--format=%cI", rev)
        return _parse_utc(r.stdout.strip()) if r is not None and r.returncode == 0 else None

    def descends_from(self, ancestor: str, head: str) -> bool:
        """True when `ancestor` is `head` or an ancestor of it."""
        r = self._run("merge-base", "--is-ancestor", ancestor, head)
        return r is not None and r.returncode == 0

    def describe(self) -> str:
        return str(self.path)


def _pos(*xs) -> bool:
    return all(x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in xs)


# ── refusal checks (§5) ───────────────────────────────────────────────────────

def check_amendments() -> list[dict]:
    out = []
    for rel, sha in AMENDMENTS:
        got = sha256_file(CCN.REPO_ROOT / rel)
        if got != sha:
            raise CalibrationRefused(f"frozen amendment {rel} sha256 {got} != pinned {sha}")
        out.append({"path": rel, "sha256": sha})
    return out


def prereg_commit_check(run: dict, git=None) -> dict:
    """The run was produced after the pre-registration commit (§0, §5).
    Evidence: the run's recorded_at and its recorded copy time, both strictly
    after PREREG_COMMITTED_AT_UTC; the pre-registration commit holds the
    frozen text at the pinned time; and (A1 §9) the run recorded a git head
    that is PREREG_COMMIT or descends from it.  `git` is a GitRepo (read-only)
    or a test fake; git unavailable -> refuse, never skip."""
    git = git if git is not None else GitRepo(CCN.REPO_ROOT)
    out: dict = {"prereg_commit": PREREG_COMMIT, "prereg_committed_at_utc": PREREG_COMMITTED_AT_UTC.isoformat(),
                 "git_repo": git.describe()}
    if not git.available():
        raise CalibrationRefused(f"git is unavailable or {git.describe()} does not hold the pre-registration "
                                 f"commit {PREREG_COMMIT[:12]}: the run's provenance cannot be verified, so it is "
                                 "refused (A1 §9; never skipped)")
    out["git_available"] = True
    pb = git.blob(PREREG_COMMIT, CCN.PREREG_RELPATH)
    blob = hashlib.sha256(pb).hexdigest() if pb is not None else None
    if blob != CCN.PREREG_SHA256:
        raise CalibrationRefused(f"git commit {PREREG_COMMIT[:12]} does not hold the frozen pre-registration "
                                 f"(sha256 {blob})")
    when = git.commit_time(PREREG_COMMIT)
    if when != PREREG_COMMITTED_AT_UTC:
        raise CalibrationRefused(f"git commit time {when} != pinned {PREREG_COMMITTED_AT_UTC}")
    recorded = _parse_utc(run.get("recorded_at"))
    data = json.loads(run.get("data_json") or "{}")
    src = data.get("source") or {}
    copy_started = _parse_utc(src.get("copy_started_utc"))
    copy_finished = _parse_utc(src.get("copy_finished_utc"))
    out.update(run_recorded_at=run.get("recorded_at"), copy_started_utc=src.get("copy_started_utc"),
               copy_finished_utc=src.get("copy_finished_utc"), source_db=src.get("source_db"))
    if recorded is None or recorded <= PREREG_COMMITTED_AT_UTC:
        raise CalibrationRefused(f"reconstruction run recorded_at {run.get('recorded_at')} is not after the "
                                 f"pre-registration commit {PREREG_COMMITTED_AT_UTC.isoformat()} (§5)")
    if copy_started is None:
        raise CalibrationRefused("the reconstruction run did not record its copy time (data_json.source."
                                 "copy_started_utc): the copy cannot be shown to postdate the pre-registration "
                                 "commit (§0, §5)")
    if copy_started <= PREREG_COMMITTED_AT_UTC:
        raise CalibrationRefused(f"the DB copy was started {src.get('copy_started_utc')}, not after the "
                                 f"pre-registration commit {PREREG_COMMITTED_AT_UTC.isoformat()} (§5 step 2)")
    if copy_finished is not None and copy_finished < copy_started:
        raise CalibrationRefused("recorded copy_finished_utc precedes copy_started_utc")
    if recorded < copy_started:
        raise CalibrationRefused("the run's recorded_at precedes the copy it measured")
    code = json.loads(run.get("code_json") or "{}")
    head = code.get("git_head")
    out["run_git_head"] = head
    if not head or not isinstance(head, str):
        raise CalibrationRefused("the reconstruction run recorded no git head (code_json.git_head): its code "
                                 "cannot be tied to the pre-registration commit (A1 §9)")
    if not git.is_commit(head):
        raise CalibrationRefused(f"the run's git head {head[:12]} is not a commit in {git.describe()} (A1 §9)")
    if not git.descends_from(PREREG_COMMIT, head):
        raise CalibrationRefused(f"the run's git head {head[:12]} does not descend from the pre-registration "
                                 f"commit {PREREG_COMMIT[:12]}")
    out["ancestry"] = "verified" if head != PREREG_COMMIT else "verified (head is the pre-registration commit)"
    out["ok"] = True
    return out


def code_files_check(run: dict, git) -> dict:
    """A1 §9: the run's code_json.files lists exactly reconstruction.CODE_FILES
    and every recorded sha256 equals the sha256 of the git blob of that path at
    the run's recorded head (read-only `git cat-file blob <head>:<path>`)."""
    code = json.loads(run.get("code_json") or "{}")
    head = code.get("git_head")
    files = code.get("files")
    if not head:
        raise CalibrationRefused("the reconstruction run recorded no git head (code_json.git_head) (A1 §9)")
    if not isinstance(files, dict) or not files:
        raise CalibrationRefused("the reconstruction run recorded no code file hashes (code_json.files) (A1 §9)")
    want = set(R.CODE_FILES)
    if set(files) != want:
        missing, extra = sorted(want - set(files)), sorted(set(files) - want)
        raise CalibrationRefused(f"the run's code_json.files is not reconstruction.CODE_FILES "
                                 f"(missing {missing}, extra {extra}) (A1 §9)")
    bad = []
    for rel in sorted(files):
        b = git.blob(head, rel)
        got = hashlib.sha256(b).hexdigest() if b is not None else None
        if got is None or got != files[rel]:
            bad.append(f"{rel}: recorded {files[rel]}, blob at {head[:12]} {got}")
    if bad:
        raise CalibrationRefused(f"{len(bad)} file hash(es) of the run's code_json differ from the git blobs at its "
                                 f"recorded head (A1 §9): " + "; ".join(bad))
    return {"git_head": head, "n_files": len(files), "all_match_git_blobs": True}


def table_row_counts(conn) -> dict:
    """A1 §6 (f): count(*) of every table the measurement reads (None = absent)."""
    tables = set(inspect(conn).get_table_names())
    return {t: (int(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar()) if t in tables else None)
            for t in MEASUREMENT_TABLES_READ}


def load_run_checked(conn, run_key: str, *, git=None, _test_sample_range: Optional[tuple] = None
                     ) -> tuple[dict, dict]:
    """Every §5 precondition (and the A1 §9 guards) on the copy; returns
    (run row, checks).  `git`: a GitRepo on the repository holding the
    pre-registration commit (default: the measuring tree).
    `_test_sample_range` is for the SYNTHETIC tests only (their copies span a
    short range); the CLI never sets it, and a registered measurement always
    requires [SAMPLE_START, SAMPLE_END]."""
    insp = inspect(conn)
    if not insp.has_table(R.RUN_TABLE):
        raise CalibrationRefused("the copy holds no reconstruction run table")
    runs = [dict(r) for r in conn.execute(text(f"SELECT * FROM {R.RUN_TABLE} ORDER BY id")).mappings()]
    if not runs:
        raise CalibrationRefused("the copy holds no reconstruction run")
    if len(runs) > 1:
        raise CalibrationRefused(f"the copy holds {len(runs)} reconstruction runs: phase B measures exactly one "
                                 "(§5 step 5); measure a copy holding only the run produced after the commit")
    run = runs[0]
    if run["run_key"] != run_key:
        raise CalibrationRefused(f"run_key {run_key!r} is not the copy's reconstruction run "
                                 f"({run['run_key']}); any other run needs a frozen amendment first (§5)")
    if run["prereg_sha256"] != CCN.PREREG_SHA256:
        raise CalibrationRefused(f"the run was produced under pre-registration {run['prereg_sha256']}, not "
                                 f"{CCN.PREREG_SHA256}")
    if run["config_hash"] != CCN.CONSTANTS_HASH_AT_FREEZE:
        raise CalibrationRefused(f"the run's constants hash {run['config_hash']} != pre-registered "
                                 f"{CCN.CONSTANTS_HASH_AT_FREEZE}")
    lo, hi = _test_sample_range or (CCN.SAMPLE_START, CCN.SAMPLE_END)
    want_range = [lo.isoformat(), hi.isoformat()]
    got_range = (json.loads(run["sample_json"] or "{}") or {}).get("range")
    if got_range != want_range:
        raise CalibrationRefused(f"the run's recorded sample range {got_range} is not the pre-registered "
                                 f"{want_range} exactly (§1.1, A1 §9)")
    totals = json.loads(run["audit_json"])
    stored = json.loads(run["leakage_audit_json"])
    if any(v for v in totals.values()) or not stored.get("ok"):
        raise CalibrationRefused(f"the run's leakage audit is not all zeros (§2.6): {totals} / ok={stored.get('ok')}")
    fresh = R.leakage_audit(conn, run_key)
    if not fresh["ok"]:
        raise CalibrationRefused(f"the SQL leakage audit re-run on the copy is not all zeros: {fresh['counts']}")
    bad = conn.execute(text(f"SELECT count(*) FROM {R.TABLE} WHERE run_key = :k AND (prereg_sha256 != :p OR "
                            "config_hash != :c OR code_sha256 != :s)"),
                       {"k": run_key, "p": run["prereg_sha256"], "c": run["config_hash"],
                        "s": run["code_sha256"]}).scalar()
    if bad:
        raise CalibrationRefused(f"{bad} session row(s) of the run carry a different prereg / constants / code hash")
    n = conn.execute(text(f"SELECT count(*) FROM {R.TABLE} WHERE run_key = :k"), {"k": run_key}).scalar()
    if n != run["n_session_rows"]:
        raise CalibrationRefused(f"the run records {run['n_session_rows']} session rows but the copy holds {n}")
    git = git if git is not None else GitRepo(CCN.REPO_ROOT)
    commit = prereg_commit_check(run, git)
    files = code_files_check(run, git)
    counts = table_row_counts(conn)
    return run, {"single_run": True, "prereg_commit": commit, "code_files": files, "stored_audit_ok": True,
                 "fresh_sql_audit": fresh, "n_session_rows": n, "sample_range": want_range,
                 "row_counts": counts}


# ── loading (only the named run_key) ──────────────────────────────────────────

SESSION_FIELDS = ("session_date", "half", "ser_state", "ser_score", "ser_score_lower_bound", "ser_clusters_json",
                  "ser_untimed_state", "ser_untimed_score", "ser_untimed_clusters_json", "adhoc_closures_in_window",
                  "missing_file_days_in_window", "sv_state", "sv_score", "sv_components_json", "inputs_json",
                  "c_status", "c_cite", "n_uncited_gate_rows", "hold_state", "hold_expiry", "hold_exit_session")
PROFILE_FIELDS = ("session_date", "profile_id", "window_sessions", "c_cov", "cc_hist", "gate_window_available",
                  "gate_window_covered_through", "gate_window_complete", "comp_state", "comp_score", "comp_band",
                  "comp_rule", "comp_extreme_component_json", "hold_1b_i_json", "hold_1b_ii_json")


def load_reconstruction(conn, run_key: str) -> tuple[list[dict], dict]:
    S = [dict(r) for r in conn.execute(text(f"SELECT {', '.join(SESSION_FIELDS)} FROM {R.TABLE} WHERE run_key = :k "
                                            "ORDER BY session_date"), {"k": run_key}).mappings()]
    P: dict = {}
    for r in conn.execute(text(f"SELECT {', '.join(PROFILE_FIELDS)} FROM {R.PROFILE_TABLE} WHERE run_key = :k "
                               "ORDER BY session_date, profile_id"), {"k": run_key}).mappings():
        P.setdefault(r["profile_id"], {})[r["session_date"]] = dict(r)
    return S, P


def load_prices(conn) -> list[tuple]:
    return [(dt.date.fromisoformat(d), o, h, lo, c) for d, o, h, lo, c in conn.execute(text(
        "SELECT date, open, high, low, close FROM daily_ohlc WHERE symbol = 'NIFTY' ORDER BY date"))]


def load_touch(conn) -> tuple[dict, dict]:
    """s7_structure_sample rows built under the FROZEN IRON_CONDOR_V1 selection
    rules (A1 §5: rules_fingerprint = FROZEN_S7_RULES_FINGERPRINT), keyed by
    session_date.  Rows under another fingerprint are not joined; their
    sessions are listed (meta['sessions_other_rules']) and excluded under
    their own reason.  Refuses when the code's fingerprint of the §1.1 rule is
    not the frozen one."""
    from backend.forecast.s7_data import default_rule, rules_fingerprint
    fp = rules_fingerprint(default_rule().template)
    if fp != FROZEN_S7_RULES_FINGERPRINT:
        raise CalibrationRefused(f"the code's IRON_CONDOR_V1 rules fingerprint {fp} is not the frozen "
                                 f"{FROZEN_S7_RULES_FINGERPRINT} ({FROZEN_S7_RULES_REF}; A1 §5)")
    if not inspect(conn).has_table("s7_structure_sample"):
        return {}, {"table_present": False, "rows": 0, "rows_other_rules": 0, "rules_fingerprint": fp,
                    "sessions_other_rules": []}
    out, other = {}, []
    for r in conn.execute(text("SELECT session_date, expiry, time_exit_session, touched, first_touch_session, "
                               "terminal_close, short_put, short_call, rules_fingerprint FROM s7_structure_sample "
                               "ORDER BY session_date")).mappings():
        if r["rules_fingerprint"] != FROZEN_S7_RULES_FINGERPRINT:
            other.append(r["session_date"])
            continue
        out[r["session_date"]] = dict(r)
    return out, {"table_present": True, "rows": len(out), "rows_other_rules": len(other), "rules_fingerprint": fp,
                 "sessions_other_rules": sorted(set(other) - set(out))}


# ── §3 targets ────────────────────────────────────────────────────────────────

def _har():
    from backend.forecast.rv import forecasters_from_rules_toml
    return forecasters_from_rules_toml()["RV_HAR"]


def build_targets(dates: Sequence[dt.date], gate_sessions: Sequence[dt.date], prices: Sequence[tuple],
                  bars: Sequence, special: Callable[[dt.date], Optional[str]]) -> list[dict]:
    """Per decision session D: y1, g, rho5, rho5_c2c (None + reason when
    unavailable).  `prices` are the raw daily_ohlc NIFTY rows (s_0 = D,
    s_1, ... consecutive rows); `bars` are load_daily_bars (HAR input)."""
    import pandas as pd
    from backend.quant.realized import yang_zhang
    har = _har()
    pos = {p[0]: i for i, p in enumerate(prices)}
    ss = sorted(set(gate_sessions))
    bar_dates = [b.date for b in bars]
    out = []
    for D in dates:
        t: dict = {"next_session": None}
        i = pos.get(D)
        k = bisect.bisect_right(ss, D)
        nD = ss[k] if k < len(ss) else None
        t["next_session"] = nD.isoformat() if nD else None
        # y1 / g (§3.1-3.2; exclusion (b) of §1.2)
        why = None
        if nD is None:
            why = "no_next_session_on_gate_list"
        elif special(nD) is not None:
            why = "next_session_special"
        elif i is None:
            why = "no_daily_ohlc_row_on_D"
        elif i + 1 >= len(prices) or prices[i + 1][0] != nD:
            why = "next_session_not_next_daily_ohlc_row"
        if why is None:
            cD, cn, on = prices[i][4], prices[i + 1][4], prices[i + 1][1]
            if not _pos(cD, cn):
                t["y1"], t["y1_why"] = None, "close_missing"
            else:
                t["y1"], t["y1_why"] = abs(math.log(cn / cD)), None
            if not _pos(cD, on):
                t["g"], t["g_why"] = None, ("close_missing" if not _pos(cD) else "open_missing")
            else:
                t["g"], t["g_why"] = abs(math.log(on / cD)), None
        else:
            t["y1"], t["y1_why"], t["g"], t["g_why"] = None, why, None, why
        # rho5 (§3.3): YZ over s_1..s_5 with C_D as first previous close / same-day HAR
        t["rho5"], t["rho5_why"], t["yz5"], t["har5_var"] = None, None, None, None
        if i is None:
            t["rho5_why"] = "no_daily_ohlc_row_on_D"
        elif i + 5 >= len(prices):
            t["rho5_why"] = "fewer_than_5_daily_ohlc_rows_after_D"
        else:
            rows = prices[i:i + 6]
            if not all(_pos(*r[1:5]) for r in rows):
                t["rho5_why"] = "bar_missing_in_s0_s5"
            else:
                df = pd.DataFrame([{"open": r[1], "high": r[2], "low": r[3], "close": r[4]} for r in rows])
                yz = yang_zhang(df, window=5, annualize=252)
                if yz is None or not math.isfinite(yz):
                    t["rho5_why"] = "yang_zhang_nan"
                else:
                    kb = bisect.bisect_right(bar_dates, D)                  # bars dated on or before D
                    fc = har.forecast(bars[:kb], rows[1][0], 5)
                    t["yz5"] = float(yz)
                    if not fc.available or fc.var_daily is None:
                        t["rho5_why"] = "har_unavailable"
                    else:
                        t["har5_var"] = float(fc.var_daily)
                        t["rho5"] = float(yz) / math.sqrt(252.0 * float(fc.var_daily))
        # rho5_c2c (§3.3 reported secondary): RV5 over D..D+4 (C_{D-1} -> C_{s_4}) / HAR(bars < D, D, h=5)
        t["rho5_c2c"], t["rho5_c2c_why"] = None, None
        if i is None:
            t["rho5_c2c_why"] = "no_daily_ohlc_row_on_D"
        elif i < 1:
            t["rho5_c2c_why"] = "no_previous_daily_ohlc_row"
        elif i + 4 >= len(prices):
            t["rho5_c2c_why"] = "fewer_than_4_daily_ohlc_rows_after_D"
        else:
            cl = [prices[j][4] for j in range(i - 1, i + 5)]
            if not _pos(*cl):
                t["rho5_c2c_why"] = "close_missing"
            else:
                rv5 = sum(math.log(cl[j + 1] / cl[j]) ** 2 for j in range(5)) / 5.0
                kb = bisect.bisect_left(bar_dates, D)                       # bars dated before D
                fc = har.forecast(bars[:kb], D, 5)
                if not fc.available or fc.var_daily is None:
                    t["rho5_c2c_why"] = "har_unavailable"
                else:
                    t["rho5_c2c"] = math.sqrt(rv5 / float(fc.var_daily))
        out.append(t)
    return out


# ── statistics (§4; each returns None when undefined) ─────────────────────────

def tail_groups(x: np.ndarray, y: np.ndarray) -> dict:
    """SER-2 groups (§4.1): m = ceil(0.10 n) computed exactly; v_lo = x_(m),
    v_hi = x_(n-m+1); ties never split."""
    n = int(len(x))
    out: dict = {"n": n}
    if n < CCN.MIN_VALID_PAIRS:
        out["undefined"] = f"fewer than {CCN.MIN_VALID_PAIRS} valid pairs"
        return out
    frac = Fraction(str(CCN.TAIL_FRACTION)) * n
    m = -((-frac.numerator) // frac.denominator)                         # exact ceil
    xs = np.sort(x)
    v_lo, v_hi = float(xs[m - 1]), float(xs[n - m])
    bot, top = x <= v_lo, x >= v_hi
    out.update(m=int(m), v_lo=v_lo, v_hi=v_hi, n_bottom=int(bot.sum()), n_top=int(top.sum()))
    if v_lo >= v_hi:
        out["undefined"] = "v_lo >= v_hi: the indicator does not separate the tails"
        return out
    mb, mt = float(np.mean(y[bot])), float(np.mean(y[top]))
    out.update(mean_top=mt, mean_bottom=mb)
    if mb == 0.0:
        out["undefined"] = "mean(y1 | B) = 0"
        return out
    out["ratio"] = mt / mb
    if not all(math.isfinite(v) for v in (mt, mb, out["ratio"])):
        out["undefined"] = "non-finite value"
    return out


def tail_ratio(x: np.ndarray, y: np.ndarray) -> Optional[tuple]:
    g = tail_groups(x, y)
    if "undefined" in g:
        return None
    return (g["mean_top"], g["mean_bottom"], g["ratio"])


def auc(e: np.ndarray, y: np.ndarray) -> Optional[float]:
    """Mann-Whitney U / (n1 n0) with mid-ranks (ties count 1/2); None with
    fewer than 30 valid pairs or an empty class."""
    from scipy.stats import rankdata
    n = len(y)
    if n < CCN.MIN_VALID_PAIRS:
        return None
    n1 = int(np.sum(e))
    n0 = n - n1
    if n1 == 0 or n0 == 0:
        return None
    r = rankdata(y, method="average")
    u = float(np.sum(r[e.astype(bool)])) - n1 * (n1 + 1) / 2.0
    v = u / (n1 * n0)
    return v if math.isfinite(v) else None


def rate_pair(t: np.ndarray, a: np.ndarray, b: np.ndarray) -> Optional[tuple]:
    """(rate_a, rate_b, rate_a / rate_b) on touch indicator t; None when a
    group is empty, fewer than 30 structures enter, or a value is non-finite."""
    na, nb = int(a.sum()), int(b.sum())
    if na == 0 or nb == 0 or na + nb < CCN.MIN_VALID_PAIRS:
        return None
    ra, rb = float(t[a].mean()), float(t[b].mean())
    ratio = ra / rb if rb > 0 else math.inf
    return (ra, rb, ratio)


def rate_pair_standardised(t: np.ndarray, marked: np.ndarray, unmarked: np.ndarray, band: np.ndarray
                           ) -> Optional[tuple]:
    """R1B-II (reading in INTERPRETATION_NOTES): rate of the marked structures
    vs the unmarked rate of the same band, weighted by the marked band mix."""
    nm, nu = int(marked.sum()), int(unmarked.sum())
    if nm == 0 or nu == 0 or nm + nu < CCN.MIN_VALID_PAIRS:
        return None
    rm = float(t[marked].mean())
    acc = 0.0
    for b in sorted(set(band[marked].tolist())):
        sel = unmarked & (band == b)
        if not sel.any():
            return None
        acc += (int((marked & (band == b)).sum()) / nm) * float(t[sel].mean())
    ratio = rm / acc if acc > 0 else math.inf
    return (rm, acc, ratio)


def decile_bins(score: np.ndarray) -> np.ndarray:
    """CMP-1: bin = min(10, max(1, ceil(10 * avgrank / n))) by mid-rank, exact."""
    from scipy.stats import rankdata
    n = len(score)
    r2 = np.rint(2.0 * rankdata(score, method="average")).astype(np.int64)    # 2*avgrank is an integer
    b = -((-CCN.N_BINS * r2) // (2 * n))
    return np.minimum(CCN.N_BINS, np.maximum(1, b))


def decile_curve(score: np.ndarray, touched: np.ndarray) -> dict:
    out: dict = {"n": int(len(score)), "bins": []}
    if len(score) == 0:
        out.update(nonempty=0, violations=None, violating_pairs=[])
        return out
    bins = decile_bins(score)
    rows = []
    for j in range(1, CCN.N_BINS + 1):
        sel = bins == j
        if sel.any():
            rows.append({"bin": j, "n": int(sel.sum()), "touch_rate": float(touched[sel].mean()),
                         "score_min": float(score[sel].min()), "score_max": float(score[sel].max())})
    viol = [(a["bin"], b["bin"]) for a, b in zip(rows, rows[1:]) if b["touch_rate"] < a["touch_rate"]]
    out.update(bins=rows, nonempty=len(rows), violations=len(viol), violating_pairs=viol)
    return out


# ── the per-session frame ─────────────────────────────────────────────────────

def _offset1_event(clusters_json: str) -> int:
    for c in json.loads(clusters_json or "[]"):
        w = c.get("w")
        if c.get("offset") == 1 and w is not None and float(w) > 0.0:
            return 1
    return 0


def build_frame(S: list[dict], P: dict, targets: list[dict], touch: dict, gate_sessions: Sequence[dt.date],
                touch_other: Sequence[str] = ()) -> dict:
    """Numpy arrays over the full chronological index of decision sessions.
    `touch_other`: sessions whose structure row carries another rules
    fingerprint (A1 §5): not joined, counted under their own reason."""
    n = len(S)
    f: dict = {"n": n, "dates": [s["session_date"] for s in S],
               "half": np.array([s["half"] for s in S])}
    nan = np.nan
    f["ser_ok"] = np.array([s["ser_state"] == SER_OK and s["ser_score"] is not None for s in S])
    f["ser"] = np.array([s["ser_score"] if s["ser_score"] is not None else nan for s in S], float)
    f["ser_lb"] = np.array([s["ser_score_lower_bound"] if s["ser_score_lower_bound"] is not None else nan
                            for s in S], float)
    f["ser_lbx"] = np.where(f["ser_ok"], f["ser"], f["ser_lb"])          # @LB: lower bound for UNKNOWN
    f["ser_lb_ok"] = f["ser_ok"] | ((~f["ser_ok"]) & np.isfinite(f["ser_lb"]))
    f["ser_u_ok"] = np.array([s["ser_untimed_state"] == SER_OK and s["ser_untimed_score"] is not None for s in S])
    f["ser_u"] = np.array([s["ser_untimed_score"] if s["ser_untimed_score"] is not None else nan for s in S], float)
    f["E"] = np.array([_offset1_event(s["ser_clusters_json"]) for s in S], np.int64)
    f["E_u"] = np.array([_offset1_event(s["ser_untimed_clusters_json"]) for s in S], np.int64)
    f["noadhoc"] = np.array([int(s["adhoc_closures_in_window"] or 0) == 0 for s in S])
    f["sv_ok"] = np.array([s["sv_state"] == SER_OK and s["sv_score"] is not None for s in S])
    f["sv"] = np.array([s["sv_score"] if s["sv_score"] is not None else nan for s in S], float)
    auth = []
    for s in S:
        har = ((json.loads(s["inputs_json"] or "{}").get("sv") or {}).get("har") or {})
        auth.append(bool(har.get("authorised")))
    f["auth"] = np.array(auth)
    for k in ("y1", "g", "rho5", "rho5_c2c"):
        f[k] = np.array([t[k] if t[k] is not None else nan for t in targets], float)
        f[k + "_ok"] = np.isfinite(f[k])
    f["targets"] = targets
    # composite / CC per profile
    ss = sorted(set(gate_sessions))
    idx = {d.isoformat(): i for i, d in enumerate(ss)}
    f["profiles"] = {}
    tch, ftoff, tbreach, has_row = [], [], [], []
    for s in S:
        row = touch.get(s["session_date"])
        has_row.append(row is not None)
        tv = None if row is None or row["touched"] is None else int(row["touched"])
        tch.append(nan if tv is None else float(tv))
        fts = row.get("first_touch_session") if row else None
        ftoff.append(idx[fts] - idx[s["session_date"]] if fts in idx and s["session_date"] in idx else None)
        tc = row.get("terminal_close") if row else None
        tbreach.append(None if tc is None else int(tc < row["short_put"] or tc > row["short_call"]))
    f["has_s7"] = np.array(has_row)
    other = set(touch_other)
    f["s7_other_rules"] = np.array([(not h) and s["session_date"] in other for h, s in zip(has_row, S)], bool)
    f["touched"] = np.array(tch, float)
    f["touch_ok"] = np.isfinite(f["touched"])
    f["first_touch_offset"] = ftoff
    f["terminal_breach"] = tbreach
    for pid in CCN.PROFILES:
        rows = P.get(pid, {})
        g: dict = {}
        get = [rows.get(s["session_date"]) for s in S]
        g["present"] = np.array([r is not None for r in get])
        g["state"] = np.array([(r or {}).get("comp_state") for r in get], object)
        g["score"] = np.array([(r or {}).get("comp_score") if (r or {}).get("comp_score") is not None else nan
                               for r in get], float)
        g["band"] = np.array([(r or {}).get("comp_band") for r in get], object)
        g["rule"] = np.array([str((r or {}).get("comp_rule")) for r in get], object)
        g["mark"] = np.array([((r or {}).get("hold_1b_ii_json") or "null") != "null" for r in get])
        g["hp_ext"] = np.array([((r or {}).get("hold_1b_i_json") or "null") != "null" for r in get])
        g["xcomp"] = np.array([((r or {}).get("comp_extreme_component_json") or "null") != "null" for r in get])
        g["ok"] = (g["state"] == "OK") & np.isfinite(g["score"])
        g["extreme"] = g["band"] == "EXTREME"
        g["low"] = (g["state"] == "OK") & (g["band"] == "LOW")
        g["r1b_i"] = g["rule"] == "1b"
        g["has_band"] = np.array([b is not None for b in g["band"]])
        g["c_cov"] = np.array([(r or {}).get("c_cov") if (r or {}).get("c_cov") is not None else nan for r in get],
                              float)
        g["cc_hist"] = np.array([(r or {}).get("cc_hist") if (r or {}).get("cc_hist") is not None else nan
                                 for r in get], float)
        g["gate_complete"] = np.array([bool((r or {}).get("gate_window_complete")) for r in get])
        g["gate_available"] = np.array([bool((r or {}).get("gate_window_available")) for r in get])
        f["profiles"][pid] = g
    f["c_status"] = [s["c_status"] for s in S]
    f["c_cite"] = [s["c_cite"] for s in S]
    f["sv_components"] = [json.loads(s["sv_components_json"] or "[]") for s in S]
    f["missing_file"] = np.array([int(s["missing_file_days_in_window"] or 0) for s in S])
    f["adhoc"] = np.array([int(s["adhoc_closures_in_window"] or 0) for s in S])
    f["ser_state"] = [s["ser_state"] for s in S]
    f["sv_state"] = [s["sv_state"] for s in S]
    return f


def scope_index(f: dict, scope: str) -> np.ndarray:
    if scope == "ALL":
        return np.arange(f["n"], dtype=np.int64)
    return np.where(f["half"] == HALF_SCOPES[scope])[0].astype(np.int64)


def _sub(f: dict, idx: np.ndarray) -> dict:
    """The scope's arrays (positions 0..n_scope-1 in date order)."""
    n = f["n"]
    out = {}
    for k, v in f.items():
        if k in ("profiles", "n"):
            continue
        if isinstance(v, np.ndarray):
            out[k] = v[idx]
        elif isinstance(v, list) and len(v) == n:
            out[k] = [v[i] for i in idx]
        else:
            raise TypeError(f"frame field {k!r} cannot be cut to a scope")
    out["profiles"] = {pid: {k: v[idx] for k, v in g.items()} for pid, g in f["profiles"].items()}
    out["n"] = int(len(idx))
    return out


# ── statistic definitions (one per pre-registered statistic name) ─────────────

def _ser_variant(f: dict, variant: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(x, E, valid-without-target) for a SER variant."""
    if variant == "":
        return f["ser"], f["E"], f["ser_ok"]
    if variant == "@LB":
        return f["ser_lbx"], f["E"], f["ser_lb_ok"]
    if variant == "@NOADHOC":
        return f["ser"], f["E"], f["ser_ok"] & f["noadhoc"]
    if variant == "@UNTIMED":
        return f["ser_u"], f["E_u"], f["ser_u_ok"]
    raise ValueError(variant)


def statistic_inputs(f: dict, statistic: str) -> dict:
    """The arrays and kind of one pre-registered statistic on scope frame f."""
    if statistic.startswith("SER-1.IC") or statistic.startswith("SER-2.TAILRATIO") or statistic.startswith("SER-3.AUC"):
        variant = statistic[statistic.index("@"):] if "@" in statistic else ""
        x, e, v = _ser_variant(f, variant)
        kind = {"SER-1.IC": "ic", "SER-2.TAILRATIO": "tail", "SER-3.AUC": "auc"}[statistic.split("@")[0]]
        return {"kind": kind, "x": x, "y": f["y1"], "e": e, "valid": v & f["y1_ok"]}
    if statistic == "SER.GAP.IC":
        return {"kind": "ic", "x": f["ser"], "y": f["g"], "valid": f["ser_ok"] & f["g_ok"]}
    if statistic.startswith("SV-1.IC"):
        sub = f["ser_ok"] & (f["ser"] < CCN.SV_SER_MAX) & f["sv_ok"]
        if statistic == "SV-1.IC":
            return {"kind": "ic", "x": f["sv"], "y": f["rho5"], "valid": sub & f["rho5_ok"]}
        if statistic == "SV-1.IC@C2C":
            return {"kind": "ic", "x": f["sv"], "y": f["rho5_c2c"], "valid": sub & f["rho5_c2c_ok"]}
        if statistic == "SV-1.IC@AUTH":
            return {"kind": "ic", "x": f["sv"], "y": f["rho5"], "valid": sub & f["rho5_ok"] & f["auth"]}
    if "#" in statistic:
        name, pid = statistic.split("#")
        g = f["profiles"][pid]
        t = np.nan_to_num(f["touched"], nan=0.0)
        tok = f["touch_ok"] & g["present"]
        if name == "CMP-2.RATES":
            return {"kind": "rates", "t": t, "a": g["extreme"] & tok, "b": g["low"] & tok}
        if name == "R1B-I.RATES":
            return {"kind": "rates", "t": t, "a": g["r1b_i"] & tok, "b": g["low"] & ~g["mark"] & tok}
        if name == "R1B-II.RATES":
            band = np.array([b if b is not None else "" for b in g["band"]], object)
            return {"kind": "rates_std", "t": t, "a": g["mark"] & g["has_band"] & tok,
                    "b": ~g["mark"] & g["has_band"] & tok, "band": band}
    raise ValueError(f"not a pre-registered statistic: {statistic}")


def make_stat(inp: dict) -> Callable[[np.ndarray], Any]:
    """stat(positions): the statistic on the sessions at `positions`
    (duplicates kept), inclusion rules applied inside (§4.0)."""
    kind = inp["kind"]
    if kind == "ic":
        x, y, v = inp["x"], inp["y"], inp["valid"]

        def f(pos):
            m = v[pos]
            return CCN.spearman_ic(x[pos][m], y[pos][m])
        return f
    if kind == "tail":
        x, y, v = inp["x"], inp["y"], inp["valid"]

        def f(pos):
            m = v[pos]
            return tail_ratio(x[pos][m], y[pos][m])
        return f
    if kind == "auc":
        e, y, v = inp["e"], inp["y"], inp["valid"]

        def f(pos):
            m = v[pos]
            return auc(e[pos][m], y[pos][m])
        return f
    if kind == "rates":
        t, a, b = inp["t"], inp["a"], inp["b"]

        def f(pos):
            return rate_pair(t[pos], a[pos], b[pos])
        return f
    if kind == "rates_std":
        t, a, b, band = inp["t"], inp["a"], inp["b"], inp["band"]

        def f(pos):
            return rate_pair_standardised(t[pos], a[pos], b[pos], band[pos])
        return f
    raise ValueError(kind)


def _naive_p(x: np.ndarray, y: np.ndarray) -> Optional[float]:
    from scipy.stats import spearmanr
    if len(x) < 3 or np.all(x == x[0]) or np.all(y == y[0]):
        return None
    p = float(spearmanr(x, y).pvalue)
    return p if math.isfinite(p) else None


def run_inference(f: dict, *, B: int = REQUIRED_B, progress: Optional[Callable[[str], None]] = None) -> dict:
    """Every Appendix A label, in seed_labels() order: {label: result dict}."""
    out: dict = {}
    for scope in CCN.SCOPES:
        sf = _sub(f, scope_index(f, scope))
        n = sf["n"]
        jobs = [(st, L) for st in CCN.IC_STATISTICS for L in CCN.IC_BLOCKS] + \
               [(st, CCN.MEAN_BLOCK_SESSIONS) for st in CCN.CI_STATISTICS]
        for st, L in jobs:
            label = CCN.seed_label(scope, st, L)
            inp = statistic_inputs(sf, st)
            if n == 0:
                out[label] = {"label": label, "seed": CCN.seed_for(label), "n": 0, "L": L, "B": B, "observed": None,
                              "p_value": None, "ci": None, "n_undefined": B, "detail": {"empty_scope": True}}
                continue
            res = CCN.run_bootstrap(make_stat(inp), n, scope=scope, statistic=st, L=L, B=B)
            d = res.to_dict()
            d["n_valid_observed"] = int(inp["valid"].sum() if "valid" in inp else (inp["a"] | inp["b"]).sum())
            if inp["kind"] == "ic":
                m = inp["valid"]
                d["p_naive_spearmanr"] = _naive_p(inp["x"][m], inp["y"][m])
            out[label] = d
            if progress is not None:
                progress(label)
    missing = set(CCN.seed_labels()) - set(out)
    extra = set(out) - set(CCN.seed_labels())
    if missing or extra:
        raise AssertionError(f"inference labels differ from Appendix A: missing {sorted(missing)}, "
                             f"extra {sorted(extra)}")
    return {lab: out[lab] for lab in CCN.seed_labels()}


# ── criteria (§4.1-§4.4) ──────────────────────────────────────────────────────

def _lab(inf: dict, scope: str, st: str, L: int = CCN.MEAN_BLOCK_SESSIONS) -> dict:
    return inf[CCN.seed_label(scope, st, L)]


def _reading(passed: Optional[bool]) -> str:
    return {True: "would pass", False: "would fail", None: "not passed (insufficient evidence)"}[passed]


def crit_ser1(f, inf, scope, variant="") -> CCN.Criterion:
    st = f"SER-1.IC{variant}"
    r = _lab(inf, scope, st)
    inp = statistic_inputs(f, st)
    n = int(inp["valid"].sum())
    ic, p = r["observed"], r["p_value"]
    obs = {"ic": ic, "p": p, "n": n, "ci95": r["ci"], "n_undefined": r["n_undefined"],
           "p_L10": _lab(inf, scope, st, 10)["p_value"], "p_L42": _lab(inf, scope, st, 42)["p_value"],
           "p_naive_spearmanr": r.get("p_naive_spearmanr")}
    if ic is None:
        return CCN.Criterion("SER", st, f"IC >= {CCN.SER_IC_MIN} and two-sided bootstrap p < {CCN.SER_IC_P_MAX}",
                             obs, False, "IC undefined (fewer than 30 valid pairs or a constant variable): there is "
                                         "no p and the criterion fails (§4.0)")
    ok = bool(ic >= CCN.SER_IC_MIN and p is not None and p < CCN.SER_IC_P_MAX)
    return CCN.Criterion("SER", st, f"IC >= {CCN.SER_IC_MIN} and two-sided bootstrap p < {CCN.SER_IC_P_MAX}", obs, ok,
                         f"IC {ic:.6f} (required >= {CCN.SER_IC_MIN}), p {p:.6f} (required < {CCN.SER_IC_P_MAX}), "
                         f"n {n}")


def crit_ser2(f, inf, scope, variant="") -> CCN.Criterion:
    st = f"SER-2.TAILRATIO{variant}"
    inp = statistic_inputs(f, st)
    m = inp["valid"]
    g = tail_groups(inp["x"][m], inp["y"][m])
    r = _lab(inf, scope, st)
    obs = {**g, "ci95_mean_top_mean_bottom_ratio": r["ci"], "n_undefined": r["n_undefined"]}
    req = f"mean(y1 | T) >= {CCN.SER_TAIL_RATIO_MIN} x mean(y1 | B)"
    if "undefined" in g:
        return CCN.Criterion("SER", st, req, obs, False, f"undefined ({g['undefined']}): the criterion fails")
    ok = bool(g["mean_top"] >= CCN.SER_TAIL_RATIO_MIN * g["mean_bottom"])
    return CCN.Criterion("SER", st, req, obs, ok,
                         f"ratio {g['ratio']:.6f} (required >= {CCN.SER_TAIL_RATIO_MIN}); top n {g['n_top']} "
                         f"(SER >= {g['v_hi']}), bottom n {g['n_bottom']} (SER <= {g['v_lo']})")


def crit_ser3(f, inf, scope, variant="") -> CCN.Criterion:
    st = f"SER-3.AUC{variant}"
    inp = statistic_inputs(f, st)
    m = inp["valid"]
    e, y = inp["e"][m], inp["y"][m]
    n1, n0 = int(e.sum()), int(len(e) - e.sum())
    a = auc(e, y) if n1 and n0 else None
    r = _lab(inf, scope, st)
    obs = {"auc": a, "n_event": n1, "n_non_event": n0, "ci95": r["ci"], "n_undefined": r["n_undefined"]}
    req = f"AUC >= {CCN.SER_AUC_MIN} (each class >= {CCN.MIN_VALID_PAIRS} sessions)"
    if n1 < CCN.MIN_VALID_PAIRS or n0 < CCN.MIN_VALID_PAIRS:
        return CCN.Criterion("SER", st, req, obs, None, f"not passed (insufficient evidence): class sizes "
                                                         f"E=1 {n1}, E=0 {n0} (each needs >= {CCN.MIN_VALID_PAIRS})")
    if a is None:
        return CCN.Criterion("SER", st, req, obs, False, "AUC undefined: the criterion fails")
    return CCN.Criterion("SER", st, req, obs, bool(a >= CCN.SER_AUC_MIN),
                         f"AUC {a:.6f} (required >= {CCN.SER_AUC_MIN}), E=1 {n1}, E=0 {n0}")


SV_MIN_SUBSET = 100


def crit_sv1(f, inf, scope, variant="") -> CCN.Criterion:
    st = f"SV-1.IC{variant}"
    r = _lab(inf, scope, st)
    inp = statistic_inputs(f, st)
    n = int(inp["valid"].sum())
    ic, p = r["observed"], r["p_value"]
    obs = {"ic": ic, "p": p, "n": n, "ci95": r["ci"], "n_undefined": r["n_undefined"],
           "p_L10": _lab(inf, scope, st, 10)["p_value"], "p_L42": _lab(inf, scope, st, 42)["p_value"],
           "p_naive_spearmanr": r.get("p_naive_spearmanr")}
    req = (f"IC >= {CCN.SV_IC_MIN} and two-sided p < {CCN.SV_IC_P_MAX} on the SER < {CCN.SV_SER_MAX:g} subset "
           f"(>= {SV_MIN_SUBSET} sessions)")
    if n < SV_MIN_SUBSET:
        return CCN.Criterion("SV", st, req, obs, None, f"not passed (insufficient evidence): subset n {n} < "
                                                        f"{SV_MIN_SUBSET}")
    if ic is None:
        return CCN.Criterion("SV", st, req, obs, False, "IC undefined: the criterion fails (§4.0)")
    ok = bool(ic >= CCN.SV_IC_MIN and p is not None and p < CCN.SV_IC_P_MAX)
    return CCN.Criterion("SV", st, req, obs, ok, f"IC {ic:.6f} (required >= {CCN.SV_IC_MIN}), p {p:.6f} "
                                                 f"(required < {CCN.SV_IC_P_MAX}), n {n}")


def crit_cmp1(f, pid) -> CCN.Criterion:
    g = f["profiles"][pid]
    m = g["ok"] & f["touch_ok"] & g["present"]
    cur = decile_curve(g["score"][m], f["touched"][m])
    req = f"violations <= {CCN.COMPOSITE_MAX_VIOLATIONS} (>= {CCN.MIN_NONEMPTY_BINS} non-empty bins)"
    name = f"CMP-1#{pid}"
    if cur["nonempty"] < CCN.MIN_NONEMPTY_BINS:
        return CCN.Criterion("COMPOSITE", name, req, cur, None,
                             f"not passed (insufficient evidence): {cur['nonempty']} non-empty bins")
    return CCN.Criterion("COMPOSITE", name, req, cur, bool(cur["violations"] <= CCN.COMPOSITE_MAX_VIOLATIONS),
                         f"{cur['violations']} violation(s) over {cur['nonempty']} non-empty bins, n {cur['n']}")


def _rates_obs(t, a, b) -> dict:
    na, nb = int(a.sum()), int(b.sum())
    ra = float(t[a].mean()) if na else None
    rb = float(t[b].mean()) if nb else None
    if ra is None or rb is None:
        ratio = None
    elif rb > 0:
        ratio = ra / rb
    else:
        ratio = math.inf if ra > 0 else None
    return {"n_a": na, "n_b": nb, "rate_a": ra, "rate_b": rb, "ratio": ratio}


def crit_cmp2(f, inf, scope, pid) -> CCN.Criterion:
    st = f"CMP-2.RATES#{pid}"
    inp = statistic_inputs(f, st)
    o = _rates_obs(inp["t"], inp["a"], inp["b"])
    g = f["profiles"][pid]
    tok = f["touch_ok"] & g["present"]
    r = _lab(inf, scope, st)
    obs = {"n_extreme": o["n_a"], "n_low": o["n_b"], "rate_extreme": o["rate_a"], "rate_low": o["rate_b"],
           "ratio": o["ratio"], "n_low_with_1b_ii_marker": int((g["low"] & g["mark"] & tok).sum()),
           "n_low_without_marker": int((g["low"] & ~g["mark"] & tok).sum()),
           "ci95_rate_extreme_rate_low_ratio": r["ci"], "n_undefined": r["n_undefined"]}
    req = (f"rate_EXTREME >= {CCN.COMPOSITE_EXTREME_LOW_RATIO:g} x rate_LOW and rate_EXTREME > rate_LOW "
           f"(each group >= {CCN.MIN_BAND_N})")
    name = f"CMP-2#{pid}"
    if o["n_a"] < CCN.MIN_BAND_N or o["n_b"] < CCN.MIN_BAND_N:
        return CCN.Criterion("COMPOSITE", name, req, obs, None,
                             f"not passed (insufficient evidence): EXTREME n {o['n_a']}, LOW n {o['n_b']} "
                             f"(each needs >= {CCN.MIN_BAND_N})")
    ok = bool(o["rate_a"] >= CCN.COMPOSITE_EXTREME_LOW_RATIO * o["rate_b"] and o["rate_a"] > o["rate_b"])
    return CCN.Criterion("COMPOSITE", name, req, obs, ok,
                         f"rate EXTREME {o['rate_a']:.6f} vs LOW {o['rate_b']:.6f}")


def crit_cc1(f) -> CCN.Criterion:
    inc_n = ok_n = conv = 0
    per: dict = {}
    for pid, g in f["profiles"].items():
        inc = g["present"] & ~g["gate_complete"]
        below = inc & (g["cc_hist"] < CCN.CC_THRESHOLD)
        cv = g["present"] & g["gate_complete"] & (g["c_cov"] == 0.0)
        per[pid] = {"gate_incomplete": int(inc.sum()), "cc_hist_below_70": int(below.sum()),
                    "gate_window_unavailable": int((g["present"] & ~g["gate_available"]).sum()),
                    "converse_c_cov_0_with_gate_complete": int(cv.sum())}
        inc_n += int(inc.sum())
        ok_n += int(below.sum())
        conv += int(cv.sum())
    share = (ok_n / inc_n) if inc_n else None
    obs = {"n_gate_incomplete_pairs": inc_n, "n_cc_hist_below_70": ok_n, "share": share, "per_profile": per,
           "converse_count": conv}
    req = f"share of gate-incomplete (session, profile) pairs with CC_hist < {CCN.CC_THRESHOLD:g} = 100 %"
    if inc_n == 0:
        return CCN.Criterion("CC", "CC-1", req, obs, None, "not passed (no evidence): no gate-incomplete pair")
    return CCN.Criterion("CC", "CC-1", req, obs, bool(ok_n == inc_n),
                         f"{ok_n}/{inc_n} gate-incomplete pairs have CC_hist < {CCN.CC_THRESHOLD:g}; converse "
                         f"count {conv} (must be 0; a nonzero count is a defect, not a criterion)")


def criteria_for(f: dict, inf: dict, scope: str) -> dict[str, list[CCN.Criterion]]:
    return {
        "SER": [crit_ser1(f, inf, scope), crit_ser2(f, inf, scope), crit_ser3(f, inf, scope)],
        "SV": [crit_sv1(f, inf, scope)],
        "COMPOSITE": [crit_cmp1(f, p) for p in CCN.PROFILES] + [crit_cmp2(f, inf, scope, p) for p in CCN.PROFILES],
        "CC": [crit_cc1(f)],
    }


# ── exclusions and secondaries ────────────────────────────────────────────────

def exclusions(f: dict) -> dict:
    T = f["targets"]
    out: dict = {"n_decision_sessions": f["n"]}
    out["SER"] = {
        "ser_state_counts": dict(Counter(f["ser_state"])),
        "ser_unknown_excluded": int((~f["ser_ok"]).sum()),
        "y1_unavailable_by_reason": dict(Counter(t["y1_why"] for t in T if t["y1_why"])),
        "y1_unavailable_among_ser_ok": int((f["ser_ok"] & ~f["y1_ok"]).sum()),
        "n_evaluated_ser1": int((f["ser_ok"] & f["y1_ok"]).sum()),
        "gap_unavailable_by_reason": dict(Counter(t["g_why"] for t in T if t["g_why"])),
        "lb_sensitivity_unknown_without_lower_bound": int((~f["ser_ok"] & ~f["ser_lb_ok"]).sum()),
        "noadhoc_excluded_sessions": int((~f["noadhoc"]).sum()),
        "untimed_state_unknown": int((~f["ser_u_ok"]).sum()),
    }
    sub_ser = f["ser_ok"] & (f["ser"] < CCN.SV_SER_MAX)
    out["SV"] = {
        "sv_state_counts": dict(Counter(f["sv_state"])),
        "excluded_sv_unknown": int((~f["sv_ok"]).sum()),
        "excluded_ser_unknown": int((~f["ser_ok"]).sum()),
        "excluded_ser_ge_25": int((f["ser_ok"] & ~(f["ser"] < CCN.SV_SER_MAX)).sum()),
        "rho5_unavailable_by_reason": dict(Counter(t["rho5_why"] for t in T if t["rho5_why"])),
        "rho5_unavailable_in_subset": int((sub_ser & f["sv_ok"] & ~f["rho5_ok"]).sum()),
        "rho5_c2c_unavailable_by_reason": dict(Counter(t["rho5_c2c_why"] for t in T if t["rho5_c2c_why"])),
        "n_evaluated_sv1": int((sub_ser & f["sv_ok"] & f["rho5_ok"]).sum()),
        "n_authorised_subset": int((sub_ser & f["sv_ok"] & f["rho5_ok"] & f["auth"]).sum()),
    }
    comp: dict = {}
    for pid, g in f["profiles"].items():
        comp[pid] = {
            "state_counts": dict(Counter(str(s) for s in g["state"])),
            "no_s7_row": int((~f["has_s7"] & ~f["s7_other_rules"]).sum()),
            S7_OTHER_RULES_REASON: int(f["s7_other_rules"].sum()),
            "touched_null": int((f["has_s7"] & ~f["touch_ok"]).sum()),
            "excluded_incomplete": int((g["state"] == "RISK_ASSESSMENT_INCOMPLETE").sum()),
            "excluded_unknown_without_extreme_band": int(((g["state"] == "UNKNOWN") & ~g["extreme"]).sum()),
            "incomplete_with_extreme_component": int(((g["state"] == "RISK_ASSESSMENT_INCOMPLETE")
                                                      & g["xcomp"]).sum()),
            "n_cmp1_sample": int((g["ok"] & f["touch_ok"] & g["present"]).sum()),
            "n_extreme_any_state": int((g["extreme"] & f["touch_ok"]).sum()),
            "n_low_ok": int((g["low"] & f["touch_ok"]).sum()),
            "profile_row_missing": int((~g["present"]).sum()),
        }
    out["COMPOSITE"] = comp
    out["CC"] = {pid: {"pairs": int(g["present"].sum()), "gate_incomplete": int((g["present"]
                                                                                 & ~g["gate_complete"]).sum())}
                 for pid, g in f["profiles"].items()}
    return out


def _dist(xs: Sequence[Optional[float]]) -> Optional[dict]:
    v = np.array([x for x in xs if x is not None], float)
    if v.size == 0:
        return None
    q = np.quantile(v, [0.0, 0.25, 0.5, 0.75, 1.0])
    return {"n": int(v.size), "mean": float(v.mean()), "min": float(q[0]), "p25": float(q[1]),
            "median": float(q[2]), "p75": float(q[3]), "max": float(q[4])}


def secondaries(f: dict, inf: dict, scope: str) -> dict:
    ser: dict = {"sensitivities": {}}
    for v in ("@LB", "@NOADHOC", "@UNTIMED"):
        cs = [crit_ser1(f, inf, scope, v), crit_ser2(f, inf, scope, v), crit_ser3(f, inf, scope, v)]
        ser["sensitivities"][v] = [{**c.to_dict(), "reading": _reading(c.passed),
                                    "note": "reported only, never a criterion"} for c in cs]
    gi = statistic_inputs(f, "SER.GAP.IC")
    gr = _lab(inf, scope, "SER.GAP.IC")
    m = gi["valid"]
    gg = tail_groups(gi["x"][m], gi["y"][m])
    ser["gap"] = {"ic": gr["observed"], "p": gr["p_value"], "ci95": gr["ci"], "n": int(m.sum()),
                  "p_L10": _lab(inf, scope, "SER.GAP.IC", 10)["p_value"],
                  "p_L42": _lab(inf, scope, "SER.GAP.IC", 42)["p_value"],
                  "p_naive_spearmanr": gr.get("p_naive_spearmanr"),
                  "top_group_mean": gg.get("mean_top"), "bottom_group_mean": gg.get("mean_bottom"),
                  "groups": {k: gg.get(k) for k in ("n_top", "n_bottom", "v_lo", "v_hi", "undefined")},
                  "note": "overnight gap |ln(O_n/C_D)|: reported only (methodology §10.3 attaches no criterion)"}
    ser["session_list_counters"] = {
        "sessions_with_adhoc_closure_in_window": int((f["adhoc"] > 0).sum()),
        "sessions_with_missing_file_day_in_window": int((f["missing_file"] > 0).sum()),
        "note": "reported only (§2.0), never an abort"}
    sv: dict = {"secondaries": {}}
    for v in ("@C2C", "@AUTH"):
        c = crit_sv1(f, inf, scope, v)
        sv["secondaries"][v] = {**c.to_dict(), "reading": _reading(c.passed), "note": "reported only"}
    mix: Counter = Counter()
    for comps, ok in zip(f["sv_components"], f["sv_ok"]):
        mix[",".join(sorted(c["name"] for c in comps if c.get("state") == "OK"))] += 1
    sv["component_mix"] = dict(mix)
    comp: dict = {"rule_1b": {}, "touch_reported": {}}
    t = f["touched"]
    for pid in CCN.PROFILES:
        g = f["profiles"][pid]
        tok = f["touch_ok"] & g["present"]
        for st, key in ((f"R1B-I.RATES#{pid}", "1b_i"), (f"R1B-II.RATES#{pid}", "1b_ii")):
            inp = statistic_inputs(f, st)
            r = _lab(inf, scope, st)
            if key == "1b_i":
                o = _rates_obs(inp["t"], inp["a"], inp["b"])
                desc = {"group_a": "rule 1b(i) structures", "group_b": "LOW band, no marker"}
            else:
                obs_t = rate_pair_standardised(inp["t"], inp["a"], inp["b"], inp["band"])
                per_band = {}
                for b in sorted(set(inp["band"][inp["a"] | inp["b"]].tolist())):
                    ma, mb = inp["a"] & (inp["band"] == b), inp["b"] & (inp["band"] == b)
                    per_band[b] = {"n_marked": int(ma.sum()), "n_unmarked": int(mb.sum()),
                                   "rate_marked": float(t[ma].mean()) if ma.any() else None,
                                   "rate_unmarked": float(t[mb].mean()) if mb.any() else None}
                o = {"n_a": int(inp["a"].sum()), "n_b": int(inp["b"].sum()),
                     "rate_a": obs_t[0] if obs_t else None, "rate_b": obs_t[1] if obs_t else None,
                     "ratio": obs_t[2] if obs_t else None, "per_band": per_band}
                desc = {"group_a": "rule 1b(ii)-marked structures", "group_b": "unmarked structures of the same band"}
            comp["rule_1b"].setdefault(pid, {})[key] = {**desc, **o, "ci95_rate_a_rate_b_ratio": r["ci"],
                                                       "n_undefined": r["n_undefined"],
                                                       "reading": INTERPRETATION_NOTES[st.split("#")[0]],
                                                       "label": CCN.LABEL_PROVISIONAL,
                                                       "note": "reported only: rule 1b stays PROVISIONAL (§4.3)"}
        fo = [f["first_touch_offset"][i] for i in range(f["n"]) if tok[i] and t[i] == 1.0]
        tb = [f["terminal_breach"][i] for i in range(f["n"]) if tok[i] and f["terminal_breach"][i] is not None]
        grp = {}
        for name, sel in (("EXTREME", g["extreme"] & tok), ("LOW", g["low"] & tok), ("OK", g["ok"] & tok)):
            b = [f["terminal_breach"][i] for i in np.where(sel)[0] if f["terminal_breach"][i] is not None]
            grp[name] = {"n": int(sel.sum()), "terminal_breach_rate": (sum(b) / len(b)) if b else None}
        comp["touch_reported"][pid] = {
            "first_touch_offset_sessions": _dist(fo), "terminal_breach_rate": (sum(tb) / len(tb)) if tb else None,
            "n_terminal_known": len(tb), "by_group": grp,
            "incomplete_with_extreme_component": int(((g["state"] == "RISK_ASSESSMENT_INCOMPLETE")
                                                      & g["xcomp"]).sum())}
    comp["touch_reported"]["note"] = ("first_touch_session offset and terminal breach "
                                      "1{terminal_close < short_put or > short_call}: reported only (§3.4)")
    cc = {"c_status": _dist(f["c_status"]),
          "c_cite": {**(_dist(f["c_cite"]) or {}), "label": "hindsight-inclusive (§2.4): every citation URL was "
                                                              "collected in 2026"},
          "note": "C_status and C_cite are reported only; CC_hist is coverage-only (§2.4)"}
    return {"SER": ser, "SV": sv, "COMPOSITE": comp, "CC": cc}


# ── the measurement ───────────────────────────────────────────────────────────

def code_identity() -> dict:
    files = {}
    for rel in (*R.CODE_FILES, *MEASUREMENT_FILES):
        files[rel] = sha256_file(CCN.REPO_ROOT / rel)
    head = None
    r = _git("rev-parse", "HEAD")
    if r is not None and r.returncode == 0:
        head = r.stdout.strip() or None
    return {"git_head": head, "files": files,
            "code_sha256": hashlib.sha256(canonical(files).encode()).hexdigest()}


def measure(db_path: str | Path, run_key: str, *, B: int = REQUIRED_B,
            progress: Optional[Callable[[str], None]] = None, repo: Optional[str | Path] = None, git=None,
            _test_sample_range: Optional[tuple] = None) -> dict:
    """§5 step 5: refuse or measure.  Returns {report, report_sha256, rows,
    provenance}; writes nothing.  `repo`: the git repository (read-only) that
    holds the pre-registration commit and the run's recorded head (default:
    the measuring tree); `git` overrides it with a resolver object (tests).
    `_test_sample_range`: synthetic tests only."""
    CCN.check_prereg_frozen()
    CCN.check_constants_under_test()
    amendments = check_amendments()
    p = Path(db_path)
    if not p.exists():
        raise CalibrationRefused(f"no such DB: {p}")
    eng = create_engine(f"sqlite:///{p}")
    try:
        with eng.connect() as conn:
            run, checks = load_run_checked(conn, run_key,
                                           git=git if git is not None else GitRepo(repo or CCN.REPO_ROOT),
                                           _test_sample_range=_test_sample_range)
            S, P = load_reconstruction(conn, run_key)
            prices = load_prices(conn)
            touch, touch_meta = load_touch(conn)
        rdata = json.loads(run["data_json"])
        rsample = json.loads(run["sample_json"])
        start, end = (dt.date.fromisoformat(x) for x in rsample["range"])
        from backend.eventcal import service
        from backend.forecast.rv import load_daily_bars
        from backend.rules.experiment import special_session
        with Session(eng) as db:
            ss_end = service.gate_session_list(db, end)
            ss = service.gate_session_list(db, end + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS))
        digest = R.sha256_text(R.canonical([d.isoformat() for d in ss_end]))
        if digest != (rdata.get("session_list") or {}).get("digest"):
            raise CalibrationRefused("the copy's gate session list differs from the one the reconstruction run "
                                     "recorded (session_list digest): the copy changed after the run")
        bars = load_daily_bars(eng)
    finally:
        eng.dispose()
    dates = [dt.date.fromisoformat(s["session_date"]) for s in S]
    specials_in_sample = [d.isoformat() for d in dates if special_session(d) is not None]
    targets = build_targets(dates, ss, prices, bars, special_session)
    f = build_frame(S, P, targets, touch, ss, touch_meta.get("sessions_other_rules") or ())
    inf = run_inference(f, B=B, progress=progress)
    crit = {scope: criteria_for(_sub(f, scope_index(f, scope)), inf, scope) for scope in CCN.SCOPES}
    sec = {scope: secondaries(_sub(f, scope_index(f, scope)), inf, scope) for scope in CCN.SCOPES}
    excl = {scope: exclusions(_sub(f, scope_index(f, scope))) for scope in CCN.SCOPES}
    live_hash = CCN.scoring_config_hash()
    hashes_match = (run["prereg_sha256"] == CCN.PREREG_SHA256 and live_hash == CCN.CONSTANTS_HASH_AT_FREEZE
                    and run["config_hash"] == live_hash)
    code = code_identity()
    rcode = json.loads(run["code_json"])
    drift = sorted(k for k, v in (rcode.get("files") or {}).items() if code["files"].get(k) != v)
    code["reconstruction_code_sha256"] = run["code_sha256"]
    code["files_changed_since_reconstruction"] = drift
    import scipy
    indicators: dict = {}
    for ind in CCN.INDICATORS:
        cs = crit["ALL"][ind]
        verdict = CCN.decide_verdict(cs)
        if not hashes_match:
            verdict = CCN.LABEL_PROVISIONAL
        indicators[ind] = {
            "verdict": verdict, "scope": SCOPE_TEXT[ind],
            "criteria": [c.to_dict() for c in cs],
            "halves": {"note": "reported only: the halves have no veto (§1.4)",
                       **{sc: [{**c.to_dict(), "scope": sc, "reading": _reading(c.passed)} for c in crit[sc][ind]]
                          for sc in ("H1", "H2")}},
            "secondary": {sc: sec[sc][ind] for sc in CCN.SCOPES},
        }
    n_by_half = {sc: int(len(scope_index(f, sc))) for sc in CCN.SCOPES}
    sample = {"range": rsample["range"], "split": {"first_half_through": "2023-12-31",
                                                   "second_half_from": CCN.SECOND_HALF_FROM.isoformat()},
              "n_decision_sessions": f["n"], "n_by_scope": n_by_half,
              "reconstruction_sample": {k: rsample.get(k) for k in ("n_decision_sessions", "n_by_half",
                                                                    "n_excluded_special_sessions",
                                                                    "n_without_s7_row")},
              "excluded_special_sessions": rsample.get("excluded_special_sessions"),
              "special_sessions_in_sample": specials_in_sample,
              "exclusions": excl}
    data = {"reconstruction_run_id": run["id"], "reconstruction_recorded_at": run["recorded_at"],
            "reconstruction_data_fingerprint": run["data_fingerprint"],
            "calendar_fingerprint": rdata.get("calendar_fingerprint"),
            "session_list": {"n": len(ss_end), "digest": digest, "n_through_horizon": len(ss)},
            "har_auth_registry_id": rdata.get("har_auth_registry_id"),
            "row_counts": {"eventcal_reconstruction_v1": len(S),
                           "eventcal_reconstruction_profile_v1": sum(len(v) for v in P.values()),
                           "daily_ohlc_nifty": len(prices), "daily_bars_clean": len(bars),
                           "s7_structure_sample": touch_meta,
                           "tables_read": checks["row_counts"]}}
    import numpy
    inference = {"B": B, "L": CCN.MEAN_BLOCK_SESSIONS, "sensitivity_L": list(CCN.SENSITIVITY_BLOCKS),
                 "numpy_version": numpy.__version__, "scipy_version": scipy.__version__,
                 "n_labels": len(inf), "label_order": "Appendix A / seed_labels() order",
                 "labels": [inf[lab] for lab in CCN.seed_labels()]}
    leak = {"stored": json.loads(run["leakage_audit_json"]), "stored_totals": json.loads(run["audit_json"]),
            "fresh_sql_audit": checks["fresh_sql_audit"],
            "reported_counters": {sc: sec[sc]["SER"]["session_list_counters"] for sc in CCN.SCOPES}}
    report = {"calibration_id": CCN.CALIBRATION_ID,
              "prereg": {"path": CCN.PREREG_RELPATH, "sha256": CCN.PREREG_SHA256, "commit": PREREG_COMMIT,
                         "committed_at_utc": PREREG_COMMITTED_AT_UTC.isoformat()},
              "amendments": amendments, "reconstruction_run_key": run_key,
              "config_hash": live_hash, "hashes_match": hashes_match, "code": code, "data": data,
              "sample": sample, "indicators": indicators, "inference": inference, "leakage_audit": leak,
              "preconditions": {"prereg_commit": checks["prereg_commit"], "code_files": checks["code_files"],
                                "sample_range": checks["sample_range"], "single_run": True},
              "interpretation_notes": INTERPRETATION_NOTES}
    report = json.loads(canonical(report))
    rsha = hashlib.sha256(canonical(report).encode()).hexdigest()
    st = p.stat()
    provenance = {"db_path": str(p.resolve()),
                  "db_mtime_utc": dt.datetime.fromtimestamp(st.st_mtime, UTC).isoformat(timespec="seconds"),
                  "copy": checks["prereg_commit"], "source": rdata.get("source")}
    run_id = "ECAL-" + hashlib.sha256(canonical({"id": CCN.CALIBRATION_ID, "run_key": run_key,
                                                 "prereg": CCN.PREREG_SHA256,
                                                 "config_hash": live_hash}).encode()).hexdigest()[:24]
    return {"report": report, "report_sha256": rsha, "run_id": run_id, "provenance": provenance,
            "config_json": CCN.scoring_config(), "B": B}


def rows_for(res: dict, recorded_at: Optional[str] = None) -> list[dict]:
    rep = res["report"]
    recorded_at = recorded_at or dt.datetime.now(UTC).isoformat(timespec="seconds")
    out = []
    for ind in CCN.INDICATORS:
        I = rep["indicators"][ind]
        out.append({
            "calibration_id": CCN.CALIBRATION_ID, "run_id": res["run_id"], "recorded_at": recorded_at,
            "indicator": ind, "verdict": I["verdict"], "prereg_path": CCN.PREREG_RELPATH,
            "prereg_sha256": rep["prereg"]["sha256"], "amendments_json": canonical(rep["amendments"]),
            "reconstruction_run_key": rep["reconstruction_run_key"], "config_hash": rep["config_hash"],
            "config_json": canonical(res["config_json"]), "scope": I["scope"],
            "code_json": canonical(rep["code"]),
            "data_json": canonical({**rep["data"], "provenance": res["provenance"]}),
            "sample_json": canonical(rep["sample"]), "criteria_json": canonical(I["criteria"]),
            "halves_json": canonical(I["halves"]), "secondary_json": canonical(I["secondary"]),
            "inference_json": canonical(rep["inference"]),
            "leakage_audit_json": canonical(rep["leakage_audit"]), "report_sha256": res["report_sha256"]})
    return out


def register(db_path: str | Path, res: dict, *, recorded_at: Optional[str] = None) -> list[int]:
    """§5 step 6: append one eventcal_calibration_v1 row per indicator.
    Refuses a second registration of the same reconstruction run_key (one
    measured run) and any result not computed with B = 9,999."""
    from .models import EventcalCalibrationV1, ensure_calibration_table
    if res["B"] != REQUIRED_B:
        raise CalibrationRefused(f"B = {res['B']} != {REQUIRED_B}: only the pre-registered bootstrap is recorded")
    eng = create_engine(f"sqlite:///{Path(db_path)}")
    try:
        ensure_calibration_table(eng)
        key = res["report"]["reconstruction_run_key"]
        with eng.begin() as c:
            n = c.execute(text(f"SELECT count(*) FROM {CCN.TABLE} WHERE reconstruction_run_key = :k"),
                          {"k": key}).scalar()
            if n:
                raise CalibrationRefused(f"reconstruction run {key[:12]}… is already registered ({n} row(s)); "
                                         "eventcal_calibration_v1 is append-only and phase B measures one run")
            ids = []
            for row in rows_for(res, recorded_at):
                r = c.execute(EventcalCalibrationV1.__table__.insert().values(**row))
                ids.append(int(r.inserted_primary_key[0]))
        return ids
    finally:
        eng.dispose()


def already_registered(db_path: str | Path, run_key: str) -> int:
    eng = create_engine(f"sqlite:///{Path(db_path)}")
    try:
        if not inspect(eng).has_table(CCN.TABLE):
            return 0
        with eng.connect() as c:
            return int(c.execute(text(f"SELECT count(*) FROM {CCN.TABLE} WHERE reconstruction_run_key = :k"),
                                 {"k": run_key}).scalar())
    finally:
        eng.dispose()


# ── the human report ──────────────────────────────────────────────────────────

def _fmt(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def _crit_line(c: dict) -> str:
    st = {True: "PASS", False: "FAIL", None: "NOT PASSED (insufficient evidence)"}[c["passed"]]
    return f"    {c['name']:<28} {st:<36} required: {c['required']}\n      {c['detail']}"


def render_text(res: dict) -> str:
    rep = res["report"]
    L = [f"EVENTCAL_CALIBRATION_V1 — reconstruction run {rep['reconstruction_run_key']}",
         f"pre-registration {rep['prereg']['sha256'][:12]}… (commit {rep['prereg']['commit'][:7]}), constants "
         f"{rep['config_hash'][:12]}…, B = {rep['inference']['B']}, numpy {rep['inference']['numpy_version']}",
         f"report sha256 {res['report_sha256']}",
         f"sample: {rep['sample']['n_decision_sessions']} decision sessions {rep['sample']['range'][0]}.."
         f"{rep['sample']['range'][1]} (H1 {rep['sample']['n_by_scope']['H1']}, H2 {rep['sample']['n_by_scope']['H2']})",
         ""]
    for ind in CCN.INDICATORS:
        I = rep["indicators"][ind]
        L.append(f"{ind}: {I['verdict']}")
        for c in I["criteria"]:
            L.append(_crit_line(c))
        for sc in ("H1", "H2"):
            L.append(f"    [{sc}, reported only] " + "; ".join(f"{c['name']} {c['reading']}" for c in I["halves"][sc]))
        L.append("")
    sec = rep["indicators"]["SER"]["secondary"]["ALL"]
    L.append("SER sensitivities (reported only): " + "; ".join(
        f"{v}: " + ", ".join(f"{c['name'].split('@')[0]} {c['reading']}" for c in cs)
        for v, cs in sec["sensitivities"].items()))
    L.append(f"SER gap IC (reported only): {_fmt(sec['gap']['ic'])}, p {_fmt(sec['gap']['p'])}, n {sec['gap']['n']}")
    sv = rep["indicators"]["SV"]["secondary"]["ALL"]["secondaries"]
    L.append("SV secondaries (reported only): " + "; ".join(
        f"{v}: IC {_fmt(c['observed']['ic'])} p {_fmt(c['observed']['p'])} n {c['observed']['n']} ({c['reading']})"
        for v, c in sv.items()))
    L.append("Rule 1b: PROVISIONAL regardless of the COMPOSITE verdict (§4.3); rates in secondary_json.")
    drift = rep["code"]["files_changed_since_reconstruction"]
    if drift:
        L.append(f"note: files changed since the reconstruction run (reported): {', '.join(drift)}")
    return "\n".join(L)


__all__ = ["CalibrationRefused", "measure", "register", "rows_for", "render_text", "build_targets", "tail_groups",
           "tail_ratio", "auc", "rate_pair", "rate_pair_standardised", "decile_bins", "decile_curve",
           "statistic_inputs", "make_stat", "run_inference", "criteria_for", "load_run_checked",
           "prereg_commit_check", "PREREG_COMMIT", "PREREG_COMMITTED_AT_UTC", "INTERPRETATION_NOTES",
           "already_registered", "code_identity", "MEASUREMENT_FILES", "REQUIRED_B", "AMENDMENTS",
           "check_amendments", "GitRepo", "code_files_check", "table_row_counts", "MEASUREMENT_TABLES_READ",
           "FROZEN_S7_RULES_FINGERPRINT", "FROZEN_S7_RULES_REF", "S7_OTHER_RULES_REASON"]
