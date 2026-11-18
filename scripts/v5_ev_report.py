"""
scripts/v5_ev_report.py — the ONE pre-registered expected-value simulation of
rule version 5 (docs/IRON_CONDOR_V5_EV_PREREGISTRATION.md, sha256 pinned below).

    python -m scripts.v5_ev_report --db PATH_TO_A_DB_COPY --out OUT_PREFIX
        [--accept-pending-assumption R2_V5] [--rerun-reason "why"]

Runs, through the existing experiment runner (tier daily), the three
IRON_CONDOR_V1_<PROFILE>_DAILYRESEARCH@5 variants and, for comparison on the
same code path, the same three @4, over the FROZEN range 2021-01-01 ..
2026-11-18 (DATE_TO; rows after it are ignored), on ₹2,00,000; then writes
OUT_PREFIX.json and OUT_PREFIX.md with, per
variant: completed trades, trades/month (primary denominator: months from the
cost model's first fully covered date, 2023-04-01; the full-range figure is
also given, labelled), EV (mean net P&L per completed trade,
INR, after costs), EV per lot, median, win rate, average win / loss, worst
trade, total net, max drawdown and the stationary-bootstrap 95 % CI of EV
(B = 10 000, seed 12345); n < 30 is labelled INSUFFICIENT EVIDENCE.

DESCRIPTIVE ONLY.  No rule may be changed because of the result.

Refuses to run when: the pre-registration file's sha256 differs from
PREREG_SHA256; the git tree is dirty (untracked files included; the
pre-registration and every CODE_FILES entry must be tracked and equal to
HEAD); --db resolves inside the live repo (the live DB is served by the running
app — use a copy); the DB's last bhavcopy date is before DATE_TO; an output
file already exists; a research assumption of the six rules is not APPROVED
(approvals.toml) and not named with --accept-pending-assumption (recorded in
the run_key, the JSON and the markdown header); the run ledger RUN_LEDGER
(tracked, docs/V5_EV_RUN.json) already holds a run and no --rerun-reason is
given; an experiment of this run_key already exists in --db.

ONE RUN: the first run recorded in the ledger is binding.  A later run (after a
crash or a data fix) needs --rerun-reason, is APPENDED to the ledger (never
replaces an entry) and must be reported next to the binding run, never instead
of it.  Commit the ledger after every run (the next run refuses a dirty tree).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
PREREG_RELPATH = "docs/IRON_CONDOR_V5_EV_PREREGISTRATION.md"
PREREG_PATH = REPO_ROOT / PREREG_RELPATH
PREREG_SHA256 = "f04c75c3060b735bb7717ca906e440bafa83cfa84eff58e831282b6abd09134c"
LIVE_REPO = Path("/Users/rakhy/Downloads/files (1)/irondesk")

PROFILES = ("RELAXED", "BALANCED", "STRICT")
V5_RULES = tuple(f"IRON_CONDOR_V1_{p}_DAILYRESEARCH@5" for p in PROFILES)
V4_RULES = tuple(f"IRON_CONDOR_V1_{p}_DAILYRESEARCH@4" for p in PROFILES)
DATE_FROM = dt.date(2021, 1, 1)
DATE_TO = dt.date(2026, 11, 18)      # FROZEN: the last NIFTY bhavcopy date at the pre-registration
RUN_LEDGER_RELPATH = "docs/V5_EV_RUN.json"
RUN_LEDGER = REPO_ROOT / RUN_LEDGER_RELPATH
EQUITY_INR = 200_000.0
EQUITY_SOURCE = "v5 EV pre-registration: ₹2,00,000 (the user's paper equity)"
BOOT_B, BOOT_SEED = 10_000, 12_345
MIN_N = 30
LABEL_INSUFFICIENT = "INSUFFICIENT EVIDENCE"
# the code whose bytes the run_key binds (besides git HEAD)
CODE_FILES = (
    "scripts/v5_ev_report.py", "backend/rules/experiment.py", "backend/rules/evaluate.py",
    "backend/rules/gate_inputs.py", "backend/rules/select.py", "backend/rules/schema.py",
    "backend/rules/registry.py", "backend/rules/exits.py", "backend/rules/ledger.py", "backend/rules/marks.py",
    "backend/rules/costs_dated.py", "backend/rules/events.py", "backend/rules/reports.py",
    "backend/rules/definitions/iron_condor_v1.toml", "backend/rules/definitions/costs_in_fo.toml",
    "backend/quant/pricing.py", "backend/quant/validation.py", "backend/forecast/rv.py",
)


class EVReportError(RuntimeError):
    pass


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def prereg_sha256(path: Path = PREREG_PATH) -> str:
    return _sha_file(path)


# ── metrics (pure) ────────────────────────────────────────────────────────────

def ev_metrics(net: Sequence[float], lots: Sequence[int], *, starting_equity: float,
               equity_curve: Optional[Sequence[float]] = None, months_in_range: Optional[int] = None,
               entries: Optional[int] = None, months_full_range: Optional[int] = None,
               B: int = BOOT_B, seed: int = BOOT_SEED) -> dict:
    """The pre-registered per-variant metrics from the completed trades' net
    P&L (exit order) and lots.  `equity_curve` (per session, after
    `starting_equity`) gives the max drawdown; without it the trade-by-trade
    curve is used.  `months_in_range` is the PRIMARY trades/month denominator
    (months from the cost model's first fully covered date to date_to);
    `months_full_range` (date_from..date_to) gives the labelled secondary."""
    from backend.quant.validation import stationary_bootstrap_mean
    x = [float(v) for v in net]
    n = len(x)
    if len(lots) != n:
        raise EVReportError("net and lots differ in length")
    wins, losses = [v for v in x if v > 0], [v for v in x if v < 0]
    curve = [float(starting_equity)] + [float(c) for c in (equity_curve if equity_curve is not None
                                                          else _cum(starting_equity, x))]
    peak, dd_inr, dd_frac = curve[0], 0.0, 0.0
    for c in curve:
        peak = max(peak, c)
        dd_inr = max(dd_inr, peak - c)
        dd_frac = max(dd_frac, (peak - c) / peak if peak > 0 else 0.0)
    ci = stationary_bootstrap_mean(x, B=B, seed=seed)
    per_lot = [v / int(l) for v, l in zip(x, lots) if l]
    return {
        "completed_trades": n,
        "label": LABEL_INSUFFICIENT if n < MIN_N else "n >= 30",
        "entries": entries,
        "trades_per_month": (entries / months_in_range) if (entries is not None and months_in_range) else None,
        "months_tradeable": months_in_range,
        "trades_per_month_full_range": ((entries / months_full_range)
                                        if (entries is not None and months_full_range) else None),
        "months_full_range": months_full_range,
        "ev_inr_per_trade": (sum(x) / n) if n else None,
        "ev_inr_per_lot": (sum(per_lot) / len(per_lot)) if per_lot else None,
        "median_inr": statistics.median(x) if n else None,
        "win_rate": (len(wins) / n) if n else None,
        "avg_win_inr": (sum(wins) / len(wins)) if wins else None,
        "avg_loss_inr": (sum(losses) / len(losses)) if losses else None,
        "worst_trade_inr": min(x) if n else None,
        "total_net_inr": sum(x),
        "max_drawdown_inr": dd_inr,
        "max_drawdown_frac": dd_frac,
        "ev_ci95": {"low": ci.ci_lo, "high": ci.ci_hi, "method": ci.method, "verdict": ci.verdict},
    }


def _cum(e0: float, x: Sequence[float]) -> list[float]:
    out, e = [], float(e0)
    for v in x:
        e += v
        out.append(e)
    return out


# ── provenance ────────────────────────────────────────────────────────────────

def git_head(root: Path = REPO_ROOT,
             must_track: Sequence[str] = (PREREG_RELPATH,) + CODE_FILES) -> tuple[Optional[str], bool]:
    """(HEAD sha or None, tree clean?).  Clean = no modified, staged or
    UNTRACKED file (gitignored files such as data/ do not count) and every
    path of `must_track` tracked and identical to HEAD, so only committed
    bytes can run."""
    def g(*args, check=True):
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=check)
    try:
        head = g("rev-parse", "HEAD").stdout.strip()
        if g("status", "--porcelain", "--untracked-files=all").stdout.strip():
            return head, False
        if must_track:
            if g("ls-files", "--error-unmatch", "--", *must_track, check=False).returncode != 0:
                return head, False
            if g("diff", "--quiet", "HEAD", "--", *must_track, check=False).returncode != 0:
                return head, False
        return head, True
    except (OSError, subprocess.CalledProcessError):
        return None, False


# ── the run ledger (tracked file: the one-run rule outlives any DB copy) ─────

def read_ledger(path: Path = None) -> list:
    path = RUN_LEDGER if path is None else Path(path)
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise EVReportError(f"{path} is not a v5 EV run ledger")
    return data["runs"]


def write_ledger(runs: list, path: Path = None) -> None:
    path = RUN_LEDGER if path is None else Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "about": "v5 EV run ledger (docs/IRON_CONDOR_V5_EV_PREREGISTRATION.md). Append-only: the FIRST "
                 "completed run is binding; any later run is reported next to it, never instead of it. "
                 "Commit this file after every run.",
        "runs": runs}, indent=1, sort_keys=True, default=str) + "\n")


def ledger_check(runs: list, rerun_reason: Optional[str]) -> None:
    if runs and not (rerun_reason and rerun_reason.strip()):
        raise EVReportError(f"{RUN_LEDGER_RELPATH} already records {len(runs)} run(s) (first: "
                            f"{runs[0].get('run_key')}, status {runs[0].get('status')}); the pre-registered run "
                            f"happens once — a re-run needs --rerun-reason and is reported next to the binding run")


def binding_run(runs: list) -> Optional[dict]:
    return next((r for r in runs if r.get("status") == "completed"), None)


# ── research-assumption approvals ─────────────────────────────────────────────

def research_assumption_status() -> dict:
    """{assumption id: {approval_status, hashed_status, rules}} for every
    research assumption (R*) of the six rules, read through backend.rules.approvals
    against each rule's own text."""
    from backend.rules import approvals as AP
    from backend.rules.experiment import resolve_rules
    out: dict[str, dict] = {}
    for rv in resolve_rules(list(V5_RULES) + list(V4_RULES)):
        for a in rv.assumptions:
            if not a.id.startswith("R"):
                continue
            st = AP.approval_info(a, rv.template.stress_event)["approval_status"]
            e = out.setdefault(a.id, {"approval_status": st, "hashed_status": a.status, "rules": []})
            if e["approval_status"] != st:
                e["approval_status"] = AP.STALE
            e["rules"].append(f"{rv.rule_id}@{rv.version}")
    return out


def unapproved(status: dict, accepted: Sequence[str]) -> list:
    from backend.rules import approvals as AP
    return sorted(k for k, v in status.items() if v["approval_status"] != AP.APPROVED and k not in set(accepted))


def db_facts(engine) -> dict:
    """What the run's data is: max bhavcopy date, row counts, event-calendar
    fingerprint, cost-schedule version (read-only)."""
    from sqlalchemy import inspect, text
    from sqlalchemy.orm import Session
    from backend.rules import costs_dated as C
    from backend.rules import events as EV
    from backend.rules.experiment import _cost_schedule_version
    tables = set(inspect(engine).get_table_names())
    out: dict[str, Any] = {}
    with engine.connect() as c:
        if "fo_bhavcopy_row" in tables:
            out["fo_bhavcopy_max_trade_date"] = c.execute(text(
                "SELECT MAX(trade_date) FROM fo_bhavcopy_row WHERE symbol = 'NIFTY'")).scalar()
            out["fo_bhavcopy_rows"] = c.execute(text("SELECT COUNT(*) FROM fo_bhavcopy_row")).scalar()
        if "daily_ohlc" in tables:
            out["daily_ohlc_rows"] = c.execute(text("SELECT COUNT(*) FROM daily_ohlc WHERE symbol = 'NIFTY'")).scalar()
            out["daily_ohlc_max_date"] = c.execute(text(
                "SELECT MAX(date) FROM daily_ohlc WHERE symbol = 'NIFTY'")).scalar()
    if "event_calendar_v1" in tables:
        with Session(engine) as s:
            fp = EV.calendar_from_db(s).fingerprint()
        out["event_calendar_sha256"] = fp.get("sha256")
    else:
        out["event_calendar_sha256"] = EV.EventCalendar.from_definitions().fingerprint().get("sha256")
    out["cost_schedule_version"] = _cost_schedule_version(C.load_schedule())
    return out


def rule_hashes() -> dict:
    from backend.rules.experiment import resolve_rules
    return {f"{r.rule_id}@{r.version}": r.content_hash for r in resolve_rules(list(V5_RULES) + list(V4_RULES))}


def compute_run_key(prereg: str, code: dict, head: Optional[str], rules: dict, facts: dict,
                    accepted_pending: Sequence[str] = (), date_to: dt.date = DATE_TO) -> str:
    blob = json.dumps({"prereg_sha256": prereg, "code_sha256": code, "git_head": head, "rules": rules,
                       "db_facts": facts, "accepted_pending_assumptions": sorted(accepted_pending),
                       "date_to": date_to.isoformat()}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


# ── the run ───────────────────────────────────────────────────────────────────

def tradeable_from(date_from: dt.date) -> dt.date:
    """The primary trades/month denominator starts at the cost model's first
    fully covered date (gate 7 is unavailable before it, so no entry can open)."""
    from backend.rules import costs_dated as C
    first = C.load_schedule().first_covered_date()
    return max(date_from, first) if first else date_from


def _variant_metrics(engine, eid: str) -> dict:
    from backend.rules import reports as R
    exp = R.experiment(engine, eid)
    sess = [s["session_date"] for s in R._sessions(engine, eid)]
    allpos = R._positions(engine, eid)
    d0, d1 = dt.date.fromisoformat(exp["date_from"]), dt.date.fromisoformat(exp["date_to"])
    months_full = R._months(d0, d1)
    t0 = tradeable_from(d0)
    months = R._months(t0, d1) if t0 <= d1 else []
    fr = {v["variant"]: v for v in R.frequency(engine, eid)["variants"]}
    out = {}
    for v in R._variants(exp):
        k = R._vkey(v)
        pos = [p for p in allpos if p["rule_id"] == v["rule_id"] and p["version"] == v["version"]]
        done = R._completed(pos)
        curve = R.equity_curve(float(exp["starting_equity_inr"]), sess, done)
        m = ev_metrics([p["net_pnl_inr"] for p in done], [p["lots"] for p in done],
                       starting_equity=float(exp["starting_equity_inr"]), equity_curve=curve,
                       months_in_range=len(months), months_full_range=len(months_full),
                       entries=fr.get(k, {}).get("entries"))
        m["tradeable_from"] = t0.isoformat()
        m["excluded"] = {"open_at_end": sum(1 for p in pos if p["status"] == "open"),
                         "unresolved": sum(1 for p in pos if p["status"] == "unresolved"),
                         "closed_unknown_net": sum(1 for p in pos if p["status"] == "closed"
                                                   and p["net_pnl_inr"] is None)}
        m["content_hash"] = v.get("content_hash")
        out[k] = m
    return out


def run(engine, *, run_key: str, provenance: dict, date_to: dt.date = DATE_TO, date_from: dt.date = DATE_FROM,
        evaluator: Optional[Callable] = None, provider_factory: Optional[Callable] = None,
        progress: Optional[Callable[[str], None]] = None) -> dict:
    """Both experiments (v5, then v4) and the report dict.  `evaluator` /
    `provider_factory` are test hooks only (the real run passes neither)."""
    from backend.rules import experiment as X
    from backend.rules.models import ExperimentRunRow
    from sqlalchemy.orm import Session
    ids = {"v5": f"v5ev-{run_key}-v5", "v4": f"v5ev-{run_key}-v4"}
    X.ensure_experiment_tables(engine)
    with Session(engine) as s:
        clash = [e for e in ids.values() if s.query(ExperimentRunRow).filter(ExperimentRunRow.experiment_id == e).count()]
    if clash:
        raise EVReportError(f"run_key {run_key} already ran ({clash}): the pre-registered run happens once")
    extra = {"v5_ev_run_key": run_key, "prereg_sha256": provenance.get("prereg_sha256"),
             "prereg": PREREG_RELPATH}
    report: dict[str, Any] = {"run_key": run_key, "prereg": PREREG_RELPATH, "provenance": provenance,
                              "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
                              "starting_equity_inr": EQUITY_INR, "descriptive_only": True,
                              "note": "DERIVED-EOD research family, not execution-grade; ADX15 not tested (daily "
                                      "data); no rule may be changed because of this report",
                              "experiments": ids, "variants": {}, "runtime_s": {},
                              "research_assumptions": provenance.get("research_assumptions"),
                              "accepted_pending_assumptions": provenance.get("accepted_pending_assumptions") or [],
                              "rerun_of": provenance.get("rerun_of"),
                              "earlier_incomplete_runs": provenance.get("earlier_incomplete_runs") or [],
                              "rerun_reason": provenance.get("rerun_reason")}
    for tag, rules in (("v5", V5_RULES), ("v4", V4_RULES)):
        t0 = dt.datetime.now()
        kw = {}
        if evaluator is not None:
            kw["evaluator"] = evaluator
        if provider_factory is not None:
            kw["provider"] = provider_factory(rules)
        X.run_experiment(engine, tier="daily", date_from=date_from, date_to=date_to, rules=list(rules),
                         equity=EQUITY_INR, equity_source=EQUITY_SOURCE, experiment_id=ids[tag],
                         config_extra={**extra, "ev_report_part": tag}, progress=progress, **kw)
        report["runtime_s"][tag] = (dt.datetime.now() - t0).total_seconds()
        report["variants"].update(_variant_metrics(engine, ids[tag]))
    return report


def _f(v, nd=0):
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:,.{nd}f}" if math.isfinite(v) else str(v)
    return str(v)


def to_markdown(rep: dict) -> str:
    L = [f"# IRON_CONDOR_V1 v5 expected value — run {rep['run_key']}", ""]
    if rep.get("rerun_of"):
        L += [f"**RE-RUN — NOT the binding run.** The binding run is `{rep['rerun_of']}`; report this one next to "
              f"it, never instead of it. Reason: {rep.get('rerun_reason')}", ""]
    elif rep.get("earlier_incomplete_runs"):
        L += [f"First COMPLETED run (binding). Earlier incomplete attempts, disclosed: "
              f"{', '.join(rep['earlier_incomplete_runs'])}. Reason for this run: {rep.get('rerun_reason')}", ""]
    pend = rep.get("accepted_pending_assumptions") or []
    if pend:
        L += [f"**Runs on research assumption(s) NOT approved by the user: {', '.join(pend)}** (status "
              f"PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER, accepted for this run with --accept-pending-assumption).",
              ""]
    ra = rep.get("research_assumptions") or {}
    if ra:
        L += ["Research assumptions: " + "; ".join(f"{k} {v['approval_status']}" for k, v in sorted(ra.items()))
              + ".", ""]
    L += [
         f"Pre-registration: `{rep['prereg']}` (sha256 {rep['provenance'].get('prereg_sha256')}). "
         f"Range {rep['date_from']} .. {rep['date_to']}, ₹{rep['starting_equity_inr']:,.0f} starting equity. "
         f"{rep['note']}.", "",
         "trades/mo = entries / months from the cost model's first fully covered date (2023-04-01; no entry can "
         "open before it); in brackets entries / all months of the range.", "",
         "| variant | n | label | trades/mo (full range) | EV ₹/trade | 95 % CI | EV ₹/lot | median | win | avg win | "
         "avg loss | worst | total | max DD ₹ | max DD |", "|" + "---|" * 15]
    for k, m in rep["variants"].items():
        ci = m["ev_ci95"]
        L.append(f"| {k} | {m['completed_trades']} | {m['label']} | {_f(m['trades_per_month'], 2)} ({_f(m.get('trades_per_month_full_range'), 2)}) | "
                 f"{_f(m['ev_inr_per_trade'])} | {_f(ci['low'])} .. {_f(ci['high'])} | {_f(m['ev_inr_per_lot'])} | "
                 f"{_f(m['median_inr'])} | {_f(m['win_rate'], 3)} | {_f(m['avg_win_inr'])} | "
                 f"{_f(m['avg_loss_inr'])} | {_f(m['worst_trade_inr'])} | {_f(m['total_net_inr'])} | "
                 f"{_f(m['max_drawdown_inr'])} | {_f(m['max_drawdown_frac'], 4)} |")
    L += ["", f"Experiments: {rep['experiments']}. Runtime (s): {rep['runtime_s']}.",
          f"Provenance: `{json.dumps(rep['provenance'], sort_keys=True, default=str)}`", ""]
    return "\n".join(L)


def write_outputs(rep: dict, out_prefix: Path) -> tuple[Path, Path]:
    out_prefix = Path(out_prefix)
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    j, m = output_paths(out_prefix)
    if j.exists() or m.exists():
        raise EVReportError(f"output {j} or {m} already exists: outputs are never overwritten")
    j.write_text(json.dumps(rep, indent=1, sort_keys=True, default=str) + "\n")
    m.write_text(to_markdown(rep))
    return j, m


def output_paths(out_prefix: Path) -> tuple[Path, Path]:
    out_prefix = Path(out_prefix)
    return out_prefix.with_suffix(".json"), out_prefix.with_suffix(".md")


def _inside(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, type=Path, help="a COPY of the IronDesk DB (written: new experiments)")
    ap.add_argument("--out", required=True, type=Path, help="output prefix: writes <out>.json and <out>.md")
    ap.add_argument("--accept-pending-assumption", action="append", default=[], metavar="ID",
                    help="run although research assumption ID is not APPROVED (recorded in the run_key and "
                         "printed in the report header)")
    ap.add_argument("--rerun-reason", default=None,
                    help="required when the run ledger already holds a run; the new run is appended, not binding")
    a = ap.parse_args(argv)

    def refuse(msg: str) -> int:
        print(f"refused: {msg}", file=sys.stderr)
        return 2
    if _inside(a.db, LIVE_REPO):
        return refuse(f"{a.db} is inside the live repo {LIVE_REPO}; run on a copy")
    if not a.db.exists():
        return refuse(f"{a.db} does not exist")
    pre = prereg_sha256()
    if pre != PREREG_SHA256:
        return refuse(f"{PREREG_RELPATH} sha256 {pre} != pinned {PREREG_SHA256}")
    j, m = output_paths(a.out)
    if j.exists() or m.exists():
        return refuse(f"output {j} or {m} already exists")
    try:
        runs = read_ledger()
        ledger_check(runs, a.rerun_reason)
    except EVReportError as exc:
        return refuse(str(exc))
    head, clean = git_head()
    if not clean:
        return refuse("the git tree is dirty, has untracked files, or the pre-registration / code files are not "
                      "committed (or not a git checkout): commit first")
    sys.path.insert(0, str(REPO_ROOT))
    ra = research_assumption_status()
    bad = unapproved(ra, a.accept_pending_assumption)
    if bad:
        return refuse(f"research assumption(s) {bad} not APPROVED in approvals.toml "
                      f"({ {k: ra[k]['approval_status'] for k in bad} }); approve them, or name each with "
                      f"--accept-pending-assumption (recorded in the report)")
    accepted = sorted(k for k in set(a.accept_pending_assumption) if k in ra and ra[k]["approval_status"] != "APPROVED")
    from sqlalchemy import create_engine
    eng = create_engine(f"sqlite:///{a.db.resolve()}")
    facts = db_facts(eng)
    mx = facts.get("fo_bhavcopy_max_trade_date")
    if not mx:
        return refuse("no NIFTY fo_bhavcopy_row data in the DB")
    if dt.date.fromisoformat(str(mx)[:10]) < DATE_TO:
        return refuse(f"the DB's last NIFTY bhavcopy date {mx} is before the frozen DATE_TO {DATE_TO}")
    code = {f: _sha_file(REPO_ROOT / f) for f in CODE_FILES}
    rules = rule_hashes()
    key = compute_run_key(pre, code, head, rules, facts, accepted, DATE_TO)
    first = binding_run(runs)
    prov = {"prereg_sha256": pre, "git_head": head, "code_sha256": code, "rules": rules, "db_facts": facts,
            "db_path": str(a.db.resolve()), "started_at": dt.datetime.now().isoformat(timespec="seconds"),
            "research_assumptions": ra, "accepted_pending_assumptions": accepted,
            "rerun_of": first["run_key"] if first else None,
            "earlier_incomplete_runs": [f"{r.get('run_key')} ({r.get('status')})" for r in runs
                                        if r.get("status") != "completed"],
            "rerun_reason": a.rerun_reason if runs else None}
    entry = {"run_key": key, "status": "started", "git_head": head, "started_at": prov["started_at"],
             "date_from": DATE_FROM.isoformat(), "date_to": DATE_TO.isoformat(), "db_facts": facts,
             "accepted_pending_assumptions": accepted, "binding": first is None,
             "rerun_reason": prov["rerun_reason"], "outputs": None}
    runs.append(entry)
    write_ledger(runs)                       # before the run: a crash still leaves a record
    try:
        rep = run(eng, date_to=DATE_TO, run_key=key, provenance=prov, progress=lambda msg: print(msg, file=sys.stderr))
        jp, mp = write_outputs(rep, a.out)
    except EVReportError as exc:
        entry.update(status="refused", error=str(exc))
        write_ledger(runs)
        return refuse(str(exc))
    except BaseException as exc:
        entry.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        write_ledger(runs)
        raise
    entry.update(status="completed", finished_at=dt.datetime.now().isoformat(timespec="seconds"),
                 outputs={"json": str(jp), "json_sha256": _sha_file(jp), "md": str(mp), "md_sha256": _sha_file(mp)})
    write_ledger(runs)
    print(json.dumps({"run_key": key, "json": str(jp), "markdown": str(mp), "ledger": RUN_LEDGER_RELPATH,
                      "binding": entry["binding"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
