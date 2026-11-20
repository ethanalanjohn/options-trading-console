"""
rules/experiment.py — the IRON_CONDOR_V1 experiment runner (step S5).

    eid = run_experiment(engine, tier="daily", date_from=..., date_to=...,
                         rules=None, equity=500000, equity_source="CLI --equity")

One run = one NEW `experiment_run` row (uuid4 id; runs never overwrite each
other) plus, under that id:
  experiment_session  every exchange session iterated, with data present or the
                      reason it is missing
  rule_evaluation     exactly ONE row per (rule version, session): APPROVED or
                      the specific REJECTED_* (mode 'backtest')
  shadow_ledger       one INDEPENDENT ledger per rule version, all with the same
                      starting equity (recorded with its source)
  shadow_position / shadow_mark   entries, marks and exits (rules.ledger, S3)

Tiers
  daily  TIER_B_DAILY, every result labelled DERIVED-EOD.  The decision for
         session d is made on d's bhavcopy closes (rules.select.BhavcopyAdapter;
         the evaluator's decision instant is still recorded at the template time because
         the evaluator requires the template time).  An APPROVED entry executes
         at the NEXT exchange session's traded closes of the same four
         contracts — the daily analogue of "next executable quote", so a
         decision is never filled on the bar it was made from.  If any leg has
         no traded close that session, the entry is refused (no substitution,
         no later day).  Marks: each later session's closes (DERIVED-EOD).
         Under version 1 an APPROVED daily evaluation cannot occur: gate 3
         requires an exchange quote stamp and gate 5 a bid/ask, which daily
         data does not have.  The daily tier is therefore a rejection-funnel
         study; the execution path exists for a rule version that defines a
         daily data-quality regime, and is tested with a test-double evaluator.
         The DAILYRESEARCH family (rule_ids *_DAILYRESEARCH, named explicitly,
         daily tier only) is such a regime: R1 traded-leg data quality with a
         spread haircut against us on the fill and the marks, R2 adx15/stress/
         touch/EV off, R3 year-complete event coverage for UNION_BUDGET and
         IN_ELECTION_RESULT (its own event input; every other variant gets the
         strict one).  Results: DERIVED-EOD, not execution-grade.
  live   TIER_B_SNAPSHOT.  The decision-time snapshot rule of rules.select.
         LiveSnapshotAdapter (the template's entry.decision_time: 10:00 for
         version 1, 15:00 for version 2; "10:00" below reads as that time);
         an APPROVED entry fills at that snapshot's quotes (sell bid, buy ask;
         I6 requires them stamped at/after the decision and within the
         template's data_quality.decision_lag_bound_s: 60 s for v1-v5,
         240 s for v6, A18).
         One run = one template: default_rules() is the LATEST version only.
         Marks: every later ok snapshot of the position's expiry.

Order inside one session (per variant)
  daily  10:00 decision (an entry approved on d−1 and not yet executed counts
         as open: REJECTED_ALREADY_OPEN) → execute d−1's approval at d's close →
         mark positions entered before d at d's close → keep d's approval
         pending for d+1.
  live   marks stamped before 10:00 → 10:00 decision → fill on approval →
         marks stamped after the decision.
  A position still open on/after its expiry date (no complete mark reached an
  exit) is marked 'unresolved' — never closed at a made-up price.

No look-ahead: the decision for d reads bhavcopy rows dated ≤ d (IV from d−1,
RV fitted on bars < d, events known by 10:00 d).  The exchange SESSION LIST
(dates only, used for the holding horizon and the event window) is treated as
known in advance, as the NSE holiday calendar is published ahead of the year.
The only rows dated > d that are read for d are the next session's closes of
an approved entry's four contracts (its execution price).

Sessions
  daily  bhavcopy trade dates ∪ feed.calendar trading days for years whose
         holiday list is complete (CALENDAR_COMPLETE_YEARS).  A calendar
         trading day with no bhavcopy rows is a session with MISSING DATA (it
         is still evaluated: every variant gets REJECTED_DATA_QUALITY with the
         reason).  Outside those years a missing file cannot be told apart
         from a holiday; the session source says so.
  live   feed.calendar trading days (complete years) ∪ days with ok snapshots.

Write transactions (Review-B): see the note above run_experiment — each
variant is evaluated with no write pending and its writes are committed at
once, on a connection with PRAGMA busy_timeout, so the live app's snapshot
writes are never blocked for more than a few milliseconds by a run.

Starting equity is never read silently from config.toml [risk].capital: it
must be passed explicitly (CLI --equity) or set in the rules toml
`[experiment].starting_equity_inr` (version 1 ships without it).  The value
and its source are recorded on experiment_run and on every shadow_ledger row.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import math
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

import pytz
from sqlalchemy import event as sa_event, inspect, text
from sqlalchemy.orm import Session

from . import costs_dated as C
from . import registry
from .evaluate import EvaluationInputs, FeatureInput, evaluate_session, select_expiry
from .exits import ROLES, last_session_before_expiry, leg_close_price
from .ledger import Ledger, LedgerError, LedgerRefusal
from .models import (RULE_TABLES, ExperimentRunRow, ExperimentSessionRow, ShadowMarkRow, ShadowPositionRow,
                     ensure_rule_triggers)
from .schema import RuleVersion
from .store import record_evaluation, register_all, register_research

log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")
MODE = "backtest"
TIER_DAILY, TIER_LIVE = "daily", "live"
DATA_TIER = {TIER_DAILY: "TIER_B_DAILY", TIER_LIVE: "TIER_B_SNAPSHOT"}
RESULT_LABEL = {TIER_DAILY: "DERIVED-EOD", TIER_LIVE: None}
# feed/calendar.py: 2025 and 2026 carry the full NSE holiday list; 2027 holds
# only the holidays the exchange's own expiry list implied (partial).
CALENDAR_COMPLETE_YEARS = (2025, 2026)
REPO_ROOT = Path(__file__).resolve().parents[2]


class ExperimentError(RuntimeError):
    pass


def _now() -> str:
    return dt.datetime.now(IST).isoformat(timespec="seconds")


def _iso(x):
    if isinstance(x, (dt.datetime, dt.date)):
        return x.isoformat()
    return x


def _dumps(x) -> str:
    return json.dumps(x, default=_iso, sort_keys=False)


# ── provenance helpers ────────────────────────────────────────────────────────

def git_sha(root: Path = REPO_ROOT) -> Optional[str]:
    """The commit in .git/HEAD (None when there is no .git).  Uncommitted
    working-tree changes are NOT reflected; the config records that."""
    g = root / ".git"
    try:
        head = (g / "HEAD").read_text().strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return head or None
    ref = head.split(":", 1)[1].strip()
    try:
        return (g / ref).read_text().strip()
    except OSError:
        pass
    try:
        for line in (g / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split(" ", 1)[0]
    except OSError:
        pass
    return None


def resolve_equity(explicit: Optional[float], explicit_source: Optional[str] = None) -> tuple[float, str]:
    if explicit is not None:
        v = float(explicit)
        if not (math.isfinite(v) and v > 0):
            raise ExperimentError(f"starting equity must be finite and > 0, got {explicit!r}")
        return v, explicit_source or "explicit argument"
    cfg = registry.load_model_config().get("experiment", {})
    v = cfg.get("starting_equity_inr")
    if v is not None:
        v = float(v)
        if not (math.isfinite(v) and v > 0):
            raise ExperimentError(f"rules toml [experiment].starting_equity_inr must be > 0, got {v!r}")
        return v, "rules toml [experiment].starting_equity_inr"
    raise ExperimentError("no starting equity: pass it explicitly (CLI --equity N). The rules toml has no "
                          "[experiment].starting_equity_inr, and config.toml [risk].capital is never used silently.")


def default_rules() -> list[RuleVersion]:
    """The primaries and ablations of the LATEST rule version (version 2 since
    2026-11-12).  One experiment's session loop runs one template, and
    versions differ in their template (v2 decides at 15:00:00, v1 at
    10:00:00), so the default is one version, never a mix.  Earlier versions
    stay runnable by name: 'RULE_ID@1' (resolve_rules)."""
    latest = max(r.version for r in registry.RULE_VERSIONS)
    return [r for r in registry.RULE_VERSIONS if r.version == latest]


def resolve_rules(spec: Optional[Iterable[str]]) -> list[RuleVersion]:
    """'RULE_ID' (latest version) or 'RULE_ID@N'.  None/empty → default_rules()."""
    if not spec:
        return default_rules()
    out = []
    for s in spec:
        rid, _, ver = str(s).partition("@")
        rv = registry.get_rule(rid.strip(), int(ver) if ver else None)
        if rv is None:
            raise ExperimentError(f"unknown rule version {s!r}")
        if rv not in out:
            out.append(rv)
    return out


def check_single_template(rvs: Iterable[RuleVersion]) -> None:
    """Refuse a rule set whose versions sit on different templates (e.g. v1
    at 10:00 and v2 at 15:00): one run is one session loop on one template.
    Called by run_experiment and, before a run is started, by the API."""
    rvs = list(rvs)
    if rvs and any(r.template_hash != rvs[0].template_hash for r in rvs):
        got = sorted({(r.template.template_id, r.version) for r in rvs})
        raise ExperimentError("rule versions on different templates cannot share one session loop "
                              f"(got template/version {got}); run each version separately, e.g. "
                              "--rules IRON_CONDOR_V1_RELAXED@1 and IRON_CONDOR_V1_RELAXED@2")


def ensure_experiment_tables(engine) -> list[str]:
    """Create the rule / experiment / event / forecast-registry tables if
    missing (additive), the immutability triggers, and the S3 nullable
    shadow_position columns.  Returns the columns added."""
    from backend.db.models import Base
    from backend.db.migrate import ensure_additive_columns
    from backend.forecast import registry as FR
    from . import events as EV
    Base.metadata.create_all(engine, tables=list(RULE_TABLES) + [EV.EventCalendarV1Row.__table__,
                                                                 EV.EventScheduleDocRow.__table__])
    FR.ensure_tables(engine)
    ensure_rule_triggers(engine)
    try:
        return ensure_additive_columns(engine)
    except Exception as exc:                  # a DB without the legacy tables (tests)
        log.debug("ensure_additive_columns skipped: %s", exc)
        return []


def _decision_ts(rv_or_template, d: dt.date) -> dt.datetime:
    t = getattr(rv_or_template, "template", rv_or_template)
    h, m, s = (int(x) for x in t.entry.decision_time.split(":"))
    return IST.localize(dt.datetime.combine(d, dt.time(h, m, s)))


def _scalar(bind, sql: str, params: dict) -> Any:
    with bind.connect() as c:
        return c.execute(text(sql), params).scalar()


def _has_table(bind, name: str) -> bool:
    return name in set(inspect(bind).get_table_names())


def special_session(d: dt.date) -> Optional[str]:
    """Why `d` is NOT a normal decision session, or None.

    A Diwali Muhurat session is a one-hour special session (hours per the NSE
    circular saved for it, forecast.stress_labels.MUHURAT_SESSIONS — the one
    cited list; a date is never added from memory).  It has no template
    decision instant (10:00 / 15:00 IST) and does not close at
    feed.calendar.SESSION_CLOSE (15:30), so it is neither a decision session,
    nor an execution session (a daily fill stamped 15:30), nor a daily mark
    session.  Its stored closes stay in the price SERIES (IV / RV / event
    windows), exactly as stress_labels keeps them.

    Only dates listed in MUHURAT_SESSIONS are recognised: the list holds past,
    circular-backed dates, so a FUTURE Muhurat session is treated as a normal
    session unless its date is added (with its saved NSE circular) before the
    day."""
    from backend.forecast.stress_labels import MUHURAT_SESSIONS
    m = MUHURAT_SESSIONS.get(d)
    if m is None:
        return None
    return (f"special session: Diwali Muhurat {m['hours_ist']} IST ({m['circular']}) — no template decision "
            f"instant and no 15:30 IST close, so not a decision, execution or mark session")


def _calendar_trading_days(a: dt.date, b: dt.date) -> list[dt.date]:
    from backend.feed.calendar import is_trading_day
    out, d = [], a
    while d <= b:
        if d.year in CALENDAR_COMPLETE_YEARS and is_trading_day(d):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


# ── per-session preparation (shared by every variant) ─────────────────────────

@dataclass
class SessionPlan:
    session_date: dt.date
    data_present: bool
    missing_reason: Optional[str]
    source: str
    notes: list = field(default_factory=list)
    special: Optional[str] = None          # special_session(d): not a decision/execution/mark session


def _special_plan(d: dt.date, why: str, src: str) -> SessionPlan:
    return SessionPlan(d, False, why, src, special=why)


@dataclass
class Prepared:
    session_date: dt.date
    decision_ts: dt.datetime
    base: EvaluationInputs                 # per-variant fields filled in by the runner
    candidate: Any = None                  # rules.select.CondorCandidate (selected or not)
    chain: Any = None
    notes: dict = field(default_factory=dict)


@dataclass
class Execution:
    candidate: Any
    entry_ts: dt.datetime
    reprice: Optional[str] = None
    refusal: Optional[str] = None
    # status recorded with a refusal in the run's entry_refusals; None →
    # "EXECUTION_UNAVAILABLE".  DAILYRESEARCH (R1) sets REJECTED_LIQUIDITY for a
    # leg that did not trade on the execution session, REJECTED_DATA_QUALITY for
    # a leg with no row / no positive close.
    refusal_status: Optional[str] = None


class _GateInputsMixin:
    """RV forecast + authorisation, event calendar and unbuilt models — the
    gate-9..14 inputs that do not depend on the tier's chain."""

    def _init_gate_inputs(self, engine, db: Session):
        from backend.forecast import registry as FR
        from backend.forecast.rv import forecasters_from_rules_toml, load_daily_bars
        from . import events as EV
        self.FR = FR
        self.bars = load_daily_bars(engine, self.symbol)
        cfg = registry.load_model_config()["forecasters"]
        self.fcs = forecasters_from_rules_toml()
        self.prim_name = cfg["IV_PREMIUM"]["primary_model"]
        self.prim = self.fcs[self.prim_name]
        self.min_oos = int(cfg["IV_PREMIUM"]["min_oos_obs_before_decision"])
        self.auth_row = (FR.latest(db, self.prim.model_id, self.prim.version, self.prim.hash)
                         if _has_table(engine, "forecast_model_registry") else None)
        n_ev = _scalar(engine, "SELECT COUNT(*) FROM event_calendar_v1", {}) \
            if _has_table(engine, "event_calendar_v1") else 0
        if n_ev:
            self.cal = EV.calendar_from_db(db)
            fp = self.cal.fingerprint()
            self.cal_source = (f"event_calendar_v1 table ({fp['events']} events, {fp['schedule_docs']} schedule docs, "
                               f"calendar sha256 {fp['sha256']})")
        else:
            self.cal = EV.EventCalendar.from_definitions()
            fp = self.cal.fingerprint()
            self.cal_source = (f"rules/definitions/event_calendar_seed.toml sha256 {EV.seed_file_sha256()} "
                               f"({fp['events']} events, {fp['schedule_docs']} schedule docs, calendar sha256 "
                               f"{fp['sha256']}; event_calendar_v1 table empty or absent)")
        self.unbuilt = (FR.StressTransitionModel(db, template=getattr(self, "T", None)),
                        FR.TouchProbabilityModel(db), FR.ExpectedValueModel(db))
        # S7: the stress / touch / EV gate inputs and the 15-min readings are
        # built from these adapters (legacy "unbuilt" input when the DB holds
        # no registry row matching the built model; see rules/gate_inputs.py)
        from . import gate_inputs as GI
        self.s7 = GI.S7Inputs(engine, db, getattr(self, "T", None), self.unbuilt, symbol=self.symbol,
                              rv=GI.RVContext(engine, db, symbol=self.symbol,
                                              parts=(self.prim, self.bars, self.auth_row, self.min_oos)),
                              cost_schedule=getattr(self, "sched", None))

    def forecaster_versions(self) -> dict:
        out = {"iv_premium_primary": f"{self.prim.model_id}@v{self.prim.version}#{self.prim.hash}",
               "iv_premium_min_oos_obs_before_decision": self.min_oos,
               "rv_forecasters": {k: f"{f.model_id}@v{f.version}#{f.hash}" for k, f in self.fcs.items()},
               "authorisation_registry_row": (self.auth_row.id if self.auth_row is not None else None),
               "unbuilt_models": [f"{m.model_id}@v{m.version} ({m.registry_row().status if m.registry_row() else 'not registered'})"
                                  for m in self.unbuilt],
               "s7_models": self.s7.statuses(),
               "event_calendar": self.cal_source}
        feat = registry.load_model_config()["features"].get("ADX15")
        if feat:
            out["adx15_features_config_sha256"] = hashlib.sha256(
                json.dumps(feat, sort_keys=True).encode()).hexdigest()[:16]
        return out

    def _iv_premium(self, d: dt.date, dts: dt.datetime, expiry: Optional[dt.date], iv_obs, sessions):
        ivf, _rvf, info = self._iv_inputs(d, dts, expiry, iv_obs, sessions)
        return ivf, info

    def _iv_inputs(self, d: dt.date, dts: dt.datetime, expiry: Optional[dt.date], iv_obs, sessions):
        """(ATM premium input, RV-forecast-only input (version 4, A16), info):
        ONE forecast / authorisation feeds both measures."""
        from . import gate_inputs as GI
        from .evaluate import ForecastInput
        if expiry is None or iv_obs is None:
            return None, None, {}
        h, hdesc = GI.holding_horizon_sessions(d, expiry, sessions)
        auth = self.FR.authorise_point_forecast(self.auth_row, d, self.min_oos)
        fc = self.prim.forecast(self.bars, d, h) if h else None
        info = {"h": h, "iv": iv_obs.iv, "iv_reason": iv_obs.reason, "rv_available": bool(fc and fc.available),
                "authorised": auth.authorised}
        if fc is None:
            ivf = ForecastInput(None, False, dts, model_id=self.prim.model_id,
                                source=f"iv_premium[{iv_obs.source}]",
                                unavailable_reason=f"holding horizon unavailable: {hdesc}")
            rvf = ForecastInput(None, False, dts, model_id=self.prim.model_id, source="rv",
                                unavailable_reason=f"holding horizon unavailable: {hdesc}")
        else:
            ivf = GI.iv_premium_input(dts, iv_obs, fc, auth, horizon_desc=hdesc,
                                      max_quote_age_s=self._decision_lag_bound_s())
            rvf = GI.rv_forecast_input(dts, fc, auth, horizon_desc=hdesc)
        return ivf, rvf, info

    def _decision_lag_bound_s(self) -> int:
        """The I6 decision-lag bound of this run's template (seconds after the
        decision a live IV may be observed): data_quality.decision_lag_bound_s
        — 60 for v1-v5 (= max_quote_age_s), 240 for v6 (A18).  60 when the
        provider carries no template (the helper's historical default)."""
        dq = getattr(getattr(self, "T", None), "data_quality", None)
        return int(dq.decision_lag_bound_s) if dq is not None else 60

    def _matched_clock(self) -> bool:
        """Version 5 (A17): does this run's template gate on the session-matched clock?"""
        from .schema import IV_CLOCK_SESSION_MATCHED
        fq = getattr(getattr(self, "T", None), "forecast_quality", None)
        return getattr(fq, "iv_premium_clock", None) == IV_CLOCK_SESSION_MATCHED

    def _rv_input(self, d: dt.date, dts: dt.datetime, h: Optional[int], hdesc: str):
        """The authorised RV forecast (vol points) over h sessions from bars < d —
        the same forecaster / authorisation / look-ahead checks as _iv_inputs."""
        from . import gate_inputs as GI
        from .evaluate import ForecastInput
        if not h:
            return ForecastInput(None, False, dts, model_id=self.prim.model_id, source="rv",
                                 unavailable_reason=f"horizon unavailable: {hdesc}")
        auth = self.FR.authorise_point_forecast(self.auth_row, d, self.min_oos)
        fc = self.prim.forecast(self.bars, d, h)
        return GI.rv_forecast_input(dts, fc, auth, horizon_desc=hdesc)

    def _session_matched(self, s, d: dt.date, dts: dt.datetime, expiry: Optional[dt.date], sessions, rvf_v4, *,
                         atm_iv: Optional[float], t_used_source: str, conformance: Optional[str] = None):
        """Version 5 (A17): the short-strike IV input with the session-matched
        clock filled in — N (session_units_to_settlement on R = sessions ∪
        Muhurat), the gate's RV forecast over D..X (a SECOND forecaster call;
        `rvf_v4`, the D..E forecast, still feeds everything else and is kept as
        the informational raw premium's RV), the ATM IV and the R / daily_ohlc
        consistency check.  Unchanged input for any other template."""
        import dataclasses as _dc
        from . import gate_inputs as GI
        from .schema import IV_RV_HORIZON_EXPIRY
        if s is None or expiry is None or not self._matched_clock():
            return s
        R = GI.return_date_index(sessions)
        h4, _h4desc = GI.holding_horizon_sessions(d, expiry, sessions)
        info: list = [("t_used_source", t_used_source), ("h_v4", h4)]
        if rvf_v4 is None:
            # no ATM IV observation (or no expiry) for this session: version 4's
            # short-strike gate is unavailable here (its RV input is None), so
            # version 5's is too — v5 changes the clock, not when the gate can
            # be evaluated (A17 item 8; no fallback)
            from .evaluate import ForecastInput
            rv_gate = ForecastInput(None, False, dts, model_id=self.prim.model_id, source="rv",
                                    unavailable_reason="no ATM IV observation for this session: the RV input is "
                                                       "unavailable, exactly as in version 4 (A17)")
            info.append(("h", None))
        elif self.T.forecast_quality.iv_premium_rv_horizon == IV_RV_HORIZON_EXPIRY:
            h5, h5desc = GI.expiry_horizon_sessions(d, expiry, R)
            rv_gate = self._rv_input(d, dts, h5, h5desc)
            info.append(("h", h5))
        else:
            rv_gate = rvf_v4
            info.append(("h", h4))
        n, ndesc = GI.session_units_to_settlement(s.clock_as_of, expiry, R)
        if n is not None:
            prior = [r for r in R if r < d]
            if not hasattr(self, "_bar_dates"):
                self._bar_dates = [b.date for b in self.bars]
            why = GI.return_index_consistency(R, self._bar_dates, max(prior) if prior else d, expiry)
            if why:
                n, ndesc = None, why
        if s.clock_as_of is not None:
            from backend.quant import pricing
            d0 = pricing._as_ist_datetime(s.clock_as_of).date()
            span = (expiry - d0).days
            info.append(("closed_days_to_expiry", span - sum(1 for r in R if d0 < r <= expiry)))
        if conformance is not None:
            info.append(("t_used_conformance", conformance))
        return _dc.replace(s, rv_forecast=rv_gate, rv_forecast_v4_horizon=rvf_v4, clock_n=n, clock_desc=ndesc,
                           atm_iv=atm_iv, clock_info=tuple(info))

    def _short_strike_measure(self) -> bool:
        """Version 4 (A16): does this run's template gate on the short-strike IV?"""
        from .schema import IV_MEASURE_SHORT_STRIKES_MEAN
        fq = getattr(getattr(self, "T", None), "forecast_quality", None)
        return getattr(fq, "iv_premium_measure", None) == IV_MEASURE_SHORT_STRIKES_MEAN

    def _common_inputs(self, dts: dt.datetime, sessions, max_n: int, *, session_date: Optional[dt.date] = None,
                       candidate=None, rvf=None, lot_size: Optional[int] = None, multiplier: float = 1.0,
                       daily: bool = False, decision_reading: Optional[dict] = None) -> dict:
        """The event input and the S7 stress / touch / EV inputs (gates 11, 12,
        14).  Without a registry row matching a built model the input is the
        legacy unbuilt one (unchanged evaluation); otherwise the model's result
        at the decision instant, with the candidate's strikes / legs / credit
        and the authorised RV forecast (`rvf`, vol points) as σ_fc."""
        d = session_date or dts.astimezone(IST).date()
        gates = set(getattr(getattr(self, "T", None), "entry_gates", ()) or
                    ("stress_probability", "touch_probability", "expected_value"))
        # Version 5 (A17): a gate the template does not have gets NO input (the
        # S7 models are not even consulted); v1-v4 have all three.
        stress = touch = ev = stress_res = None
        if {"stress_probability", "expected_value"} & gates:
            stress, stress_res = self.s7.stress_input(d, dts, decision_reading=decision_reading)
            if "stress_probability" not in gates:
                stress = None
        if "touch_probability" in gates:
            touch, _ = self.s7.touch_input(d, dts, candidate, rvf, sessions)
        if "expected_value" in gates:
            ev, _ = self.s7.ev_input(d, dts, candidate, rvf, sessions, stress_res, lot_size=lot_size,
                                     multiplier=multiplier, daily=daily)
        return dict(events=self.cal.window_input(dts, sessions, max_n), stress_prob=stress, touch_prob=touch,
                    ev_net_inr=ev)


def _t_used_conformance(ec) -> Optional[str]:
    """Version 5 (A17), live, NON-GATING: does the stored dte_eff equal
    pricing.time_to_expiry(data_ts_ist, X, weekend_weight=the snapshot's) within
    1e-12 years?  A later edit of the holiday list can make them differ; the gate
    always uses the stored dte_eff (the T the IV was solved with)."""
    if ec is None or ec.T_years is None or ec.data_ts_ist is None:
        return None
    try:
        from backend.quant import pricing
        t = pricing.time_to_expiry(ec.data_ts_ist, ec.expiry, weekend_weight=ec.weekend_weight)
    except Exception as exc:                       # informational only
        return f"recompute failed: {type(exc).__name__}"
    diff = abs(float(t) - float(ec.T_years))
    return "ok" if diff <= 1e-12 else f"MISMATCH: recompute {t!r} vs stored dte_eff {ec.T_years!r} ({diff:.3e} yr)"


def _resolved_lot(sel, spec) -> Optional[int]:
    """The lot size the evaluation uses: the selector's per-contract lot once it
    resolved one for the selected expiry (dated spec cross-checked with the
    exchange-printed lot; the printed lot during a lot-size transition),
    otherwise the dated spec's lot for the session (None during a transition)."""
    if getattr(sel, "lot_size_source", None) is not None:
        return sel.lot_size
    return getattr(spec, "lot_size", None)


def _missing_inputs(d: dt.date, dts: dt.datetime, data_tier: str, reason: str) -> EvaluationInputs:
    return EvaluationInputs(session_date=d, decision_ts_ist=dts, open_positions_this_variant=0,
                            data_tier=data_tier, listed_expiries=None, missing_data_reason=reason)


class DailyProvider(_GateInputsMixin):
    """Bhavcopy (TIER_B_DAILY, DERIVED-EOD) inputs."""
    tier = TIER_DAILY
    data_tier = DATA_TIER[TIER_DAILY]
    result_label = RESULT_LABEL[TIER_DAILY]

    def __init__(self, engine, db: Session, template, *, symbol: str = "NIFTY", schedule=None, max_event_window=3):
        from .select import BhavcopyAdapter
        self.engine, self.db, self.T, self.symbol = engine, db, template, symbol
        self.sched = schedule or C.load_schedule()
        self.bh = BhavcopyAdapter(engine, symbol)
        self.all_sessions = self.bh.sessions()
        self.max_n = max_event_window
        self._init_gate_inputs(engine, db)

    # sessions ----------------------------------------------------------------
    def sessions(self, a: dt.date, b: dt.date) -> list[SessionPlan]:
        from backend.feed.calendar import is_trading_day
        have = {d for d in self.all_sessions if a <= d <= b}
        cal = set(_calendar_trading_days(a, b))
        out = []
        for d in sorted(have | cal):
            complete = d.year in CALENDAR_COMPLETE_YEARS
            src = ("bhavcopy trade dates ∪ feed.calendar trading days" if complete else
                   "bhavcopy trade dates only (feed.calendar has no complete holiday list for this year: a day "
                   "with no file cannot be told apart from a holiday)")
            why = special_session(d)
            if why is not None:
                out.append(_special_plan(d, why, src))
            elif d in have:
                notes = [] if (not complete or is_trading_day(d)) else \
                    ["feed.calendar lists this date as a holiday/weekend, but the bhavcopy has rows (kept)"]
                out.append(SessionPlan(d, True, None, src, notes))
            else:
                out.append(SessionPlan(d, False, "exchange trading day per feed.calendar, but no fo_bhavcopy_row "
                                                 f"rows for {self.symbol} on this date", src))
        return out

    def sessions_through(self, expiry: dt.date) -> Optional[list[dt.date]]:
        """An exchange session list that reaches `expiry` (for the time-exit
        session), or None (the ledger then falls back to feed.calendar, labelled)."""
        ss = sorted(self.all_sessions)
        if ss and ss[-1] >= expiry:
            return ss
        if expiry.year in CALENDAR_COMPLETE_YEARS and ss:
            return sorted(set(ss) | set(_calendar_trading_days(ss[-1] + dt.timedelta(days=1), expiry)))
        return None

    def next_session(self, d: dt.date, plans: Sequence[SessionPlan]) -> Optional[SessionPlan]:
        later = [p for p in plans if p.session_date > d]
        return later[0] if later else None

    # inputs --------------------------------------------------------------------
    def prepare(self, plan: SessionPlan) -> Prepared:
        from backend.quant.contracts import spec_for
        from . import gate_inputs as GI
        from .select import select_condor
        d = plan.session_date
        dts = _decision_ts(self.T, d)
        if not plan.data_present:
            return Prepared(d, dts, _missing_inputs(d, dts, self.data_tier, plan.missing_reason))
        chain = self.bh.load(d, dts, template=self.T)
        ch = select_expiry(d, chain.listed_expiries, self.T.dte)
        iv_obs = GI.daily_atm_iv(self.bh, d, ch.expiry, self.all_sessions) if ch.expiry else None
        ivf, rvf, ivinfo = self._iv_inputs(d, dts, ch.expiry, iv_obs, self.all_sessions)
        # version 4 (A16): the IVs of the PREVIOUS session's own target-|delta|
        # wings, from the SAME closes the daily ATM IV uses (no look-ahead into
        # d's closes; not d's strikes looked up on d-1's chain)
        strike_iv = (GI.daily_strike_ivs(self.bh, d, ch.expiry, self.all_sessions, rvf,
                                         target_abs_delta=self.T.strikes.short_abs_delta_target,
                                         max_abs_delta_deviation=self.T.strikes.short_abs_delta_max_deviation)
                     if self._short_strike_measure() and ch.expiry else None)
        # version 5 (A17): the IV session's T (ExpiryChain.T_years at its 15:30
        # close, f = 0) and N from that close to the settlement
        strike_iv = self._session_matched(strike_iv, d, dts, ch.expiry, self.all_sessions, rvf,
                                          atm_iv=iv_obs.iv if iv_obs is not None else None,
                                          t_used_source="IV session's ExpiryChain.T_years (15:30 close)")
        spec = spec_for(self.symbol, d)
        sel = select_condor(chain, dts, None, self.T, spec)
        est, est_why = (None, "no selected structure")
        lot = _resolved_lot(sel, spec)
        if sel.selected and lot:
            est, est_why = C.est_round_trip_costs_inr_per_lot(self.sched, sel, d)
        ec = chain.chains.get(ch.expiry) if ch.expiry else None
        adx = FeatureInput(None, None, source=f"bhavcopy ({self.data_tier})", unavailable_reason=GI.ADX_BHAVCOPY_REASON)
        base = EvaluationInputs(
            session_date=d, decision_ts_ist=dts, open_positions_this_variant=0, data_tier=chain.data_tier,
            listed_expiries=chain.listed_expiries, listed_strikes=ec.strikes if ec else None,
            contract_strike_step=spec.strike_step, lot_size=lot,
            multiplier=float(getattr(spec, "multiplier", None) or 1.0),
            spot_at_decision=chain.spot, iv_minus_forecast_rv_volpts=ivf, adx15=adx, chain=chain,
            est_round_trip_costs_inr_per_lot=est, iv_premium_short_strikes=strike_iv,
            **self._common_inputs(dts, self.all_sessions, self.max_n, session_date=d, candidate=sel, rvf=rvf,
                                  lot_size=lot, multiplier=float(getattr(spec, "multiplier", None) or 1.0),
                                  daily=True))
        return Prepared(d, dts, base, candidate=sel, chain=chain,
                        notes={"selector": sel.outcome, "cost_estimate": est_why, **ivinfo})

    def research_events(self, decision_ts: dt.datetime, year_complete_types: Sequence[str]):
        """DAILYRESEARCH R3: the event-gate input with the year-complete
        coverage rule for `year_complete_types` (same calendar, sessions and
        window as the strict input every other variant gets)."""
        key = (decision_ts, tuple(year_complete_types))
        memo = self.__dict__.setdefault("_research_events_memo", {})
        if key not in memo:
            memo.clear()                                   # one session at a time
            memo[key] = self.cal.window_input(decision_ts, self.all_sessions, self.max_n,
                                              tuple(year_complete_types))
        return memo[key]

    # execution / marks -----------------------------------------------------------
    def execute(self, candidate, decision_date: dt.date, exec_plan: Optional[SessionPlan],
                research=None) -> Execution:
        """Fill an approval made on `decision_date` at the NEXT session's traded
        closes of the same four contracts (DERIVED-EOD).  With `research`
        (DAILYRESEARCH, R1) every leg must have traded that session and the
        fill applies the regime's spread haircut against us."""
        from backend.feed.calendar import SESSION_CLOSE
        from .marks import daily_mark_on
        if exec_plan is None:
            return Execution(None, None, refusal="no next exchange session in the experiment range")
        nd = exec_plan.session_date
        if exec_plan.special:
            # the daily fill is stamped at the 15:30 close; a special session
            # closes at another time, so it is never filled (nor substituted)
            return Execution(None, None, refusal=f"next session {nd} is a {exec_plan.special}: no fill at its "
                                                 f"closes, and no later day is substituted",
                             refusal_status=research.missing_price_status if research is not None else None)
        if not exec_plan.data_present:
            return Execution(None, None, refusal=f"next session {nd} has no data ({exec_plan.missing_reason}); "
                                                 f"no later day is substituted",
                             refusal_status=research.missing_price_status if research is not None else None)
        sess = self.sessions_through(candidate.expiry)
        tsess, _ = last_session_before_expiry(candidate.expiry, sess)
        if nd >= tsess:
            return Execution(None, None, refusal=f"next session {nd} is on/after the time-exit session {tsess}: "
                                                 f"no entry")
        legs = {r: (candidate.legs[r].strike, candidate.legs[r].opt_type) for r in ROLES}
        mark = daily_mark_on(self.engine, self.symbol, candidate.expiry, legs, nd)
        new_legs, missing = {}, []
        untraded = False
        for r in ROLES:
            lm = mark.legs.get(r)
            px, _, why = leg_close_price(r, lm, daily=True)
            if px is None:
                missing.append(f"{r} {legs[r][0]:g}{legs[r][1]}: {why}")
                if lm is not None and (not lm.traded or (lm.volume is not None and lm.volume <= 0)):
                    untraded = True
                continue
            if research is not None and research.require_traded_on_execution_session and \
                    (lm.volume is None or lm.volume <= 0):
                missing.append(f"{r} {legs[r][0]:g}{legs[r][1]}: volume {lm.volume!r} is not > 0 (R1)")
                untraded = True
                continue
            if research is not None:
                side = candidate.legs[r].side
                fill = research.entry_price(side, px)
                new_legs[r] = dataclasses.replace(
                    candidate.legs[r], price=fill, close=px, volume=lm.volume, traded=lm.traded,
                    price_side="close - haircut" if side == "sell" else "close + haircut",
                    price_label=f"next-session close {nd} {'-' if side == 'sell' else '+'} spread haircut "
                                f"{research.haircut_pts(px):.4f} (R1; {research.result_note})")
            else:
                new_legs[r] = dataclasses.replace(
                    candidate.legs[r], price=px, close=px, volume=lm.volume, traded=lm.traded, price_side="close",
                    price_label=f"next-session close {nd} (DERIVED-EOD execution; not a bid/ask)")
        if missing:
            st = None
            if research is not None:
                st = research.untraded_leg_status if untraded else research.missing_price_status
            return Execution(None, None, refusal=f"execution session {nd}: no traded close for "
                                                 + "; ".join(missing) + " (no substitution)", refusal_status=st)
        # the exchange may re-lot a live contract overnight (e.g. NSE/FAOP/61415:
        # every NIFTY contract traded from 2024-04-26 at 25); the decision's lot
        # must still be the contract's lot on the execution session
        from .marks import bhavcopy_lot_sizes
        exec_lots = {v for v in bhavcopy_lot_sizes(self.engine, self.symbol, nd, candidate.expiry, legs).values()
                     if v is not None}
        if exec_lots and exec_lots != {candidate.lot_size}:
            return Execution(None, None, refusal=f"execution session {nd}: exchange-printed lot {sorted(exec_lots)} "
                                                 f"differs from the decision's lot {candidate.lot_size} "
                                                 f"(lot-size revision between decision and execution)")
        credit = (new_legs["short_put"].price + new_legs["short_call"].price
                  - new_legs["long_put"].price - new_legs["long_call"].price)
        if not credit > 0:
            return Execution(None, None, refusal=f"execution session {nd}: net credit at the closes {credit:.2f} "
                                                 f"is not positive")
        wp, wc = candidate.wing_actual_pts["put"], candidate.wing_actual_pts["call"]
        mlp = max(wp, wc) - credit
        lot = candidate.lot_size
        exec_c = dataclasses.replace(
            candidate, legs=new_legs, net_credit_pts=credit,
            net_credit_basis=(f"next-session closes {nd} (DERIVED-EOD)" if research is None else
                              f"next-session closes {nd} with the R1 spread haircut against us "
                              f"({research.result_note})"),
            contractual_max_loss_pts=mlp,
            max_loss_inr_per_lot=(mlp * lot * float(candidate.multiplier or 1.0)) if lot else None,
            notes=list(candidate.notes) + [f"decided on {decision_date} closes, executed at {nd} closes"])
        return Execution(exec_c, IST.localize(dt.datetime.combine(nd, SESSION_CLOSE)),
                         reprice=f"daily tier: decided on {decision_date} closes, filled at the next session's "
                                 f"({nd}) closes")

    def marks_for(self, pos: ShadowPositionRow, plan: SessionPlan, *, before: Optional[dt.datetime] = None,
                  after_decision: bool = True) -> list:
        from .marks import daily_mark_on
        if not after_decision or not plan.data_present:
            return []                                   # daily marks are at the close (after the decision)
        d = plan.session_date
        expiry = dt.date.fromisoformat(pos.expiry)
        if d >= expiry or dt.datetime.fromisoformat(pos.entry_ts_ist).date() >= d:
            return []
        legs = {l["role"]: (l["strike"], l["opt_type"]) for l in json.loads(pos.legs_json)["legs"]}
        return [daily_mark_on(self.engine, self.symbol, expiry, legs, d)]

    def data_sources(self, a: dt.date, b: dt.date) -> dict:
        e = self.engine
        p = {"s": self.symbol, "a": a.isoformat(), "b": b.isoformat()}
        return {
            "fo_bhavcopy_row": {"rows_in_range": _scalar(e, "SELECT COUNT(*) FROM fo_bhavcopy_row WHERE symbol=:s "
                                                            "AND trade_date BETWEEN :a AND :b", p),
                                "traded_rows_in_range": _scalar(e, "SELECT COUNT(*) FROM fo_bhavcopy_row WHERE "
                                                                   "symbol=:s AND trade_date BETWEEN :a AND :b AND "
                                                                   "traded=1", p),
                                "sessions_in_range": sum(1 for d in self.all_sessions if a <= d <= b),
                                "sessions_total": len(self.all_sessions),
                                "role": "chain, listing, underlying (UndrlygPric), daily IV, marks, execution"},
            "daily_ohlc": {"rows_through_to": _scalar(e, "SELECT COUNT(*) FROM daily_ohlc WHERE symbol=:s AND "
                                                         "date <= :b", p),
                           "role": "RV forecaster bars (< decision date); underlying fallback"},
            "event_calendar": self.cal_source,
            "forecast_model_registry": (_scalar(e, "SELECT COUNT(*) FROM forecast_model_registry", {})
                                        if _has_table(e, "forecast_model_registry") else "absent"),
        }


class LiveProvider(_GateInputsMixin):
    """Live snapshot (TIER_B_SNAPSHOT) inputs: the decision-time snapshot rule (10:00 v1, 15:00 v2)."""
    tier = TIER_LIVE
    data_tier = DATA_TIER[TIER_LIVE]
    result_label = RESULT_LABEL[TIER_LIVE]

    def __init__(self, engine, db: Session, template, *, symbol: str = "NIFTY", schedule=None, max_event_window=3,
                 window_min: int = 15):
        from backend.forecast import bars as BARS
        from .select import BhavcopyAdapter, LiveSnapshotAdapter
        self.engine, self.db, self.T, self.symbol = engine, db, template, symbol
        self.sched = schedule or C.load_schedule()
        self.bh = BhavcopyAdapter(engine, symbol)
        self.bh_sessions = self.bh.sessions() if _has_table(engine, "fo_bhavcopy_row") else []
        self.live = LiveSnapshotAdapter(engine, symbol, window_min=window_min,
                                        exchange_listing=self.bh if self.bh_sessions else None)
        self.live_sessions = self.live.sessions()
        self.samples = BARS.load_spot_samples(engine, symbol)
        self.adx_cfg = registry.load_model_config()["features"]["ADX15"]
        self.max_n = max_event_window
        self._init_gate_inputs(engine, db)

    def _session_list(self, through: dt.date) -> list[dt.date]:
        """Exchange sessions: bhavcopy dates ∪ live-snapshot days ∪ feed.calendar
        trading days (complete years) through `through`."""
        base = set(self.bh_sessions) | set(self.live_sessions)
        lo = min(base) if base else through
        return sorted(base | set(_calendar_trading_days(lo, through)))

    def sessions(self, a: dt.date, b: dt.date) -> list[SessionPlan]:
        have = {d for d in self.live_sessions if a <= d <= b}
        cal = set(_calendar_trading_days(a, b))
        out = []
        for d in sorted(have | cal):
            src = "live chain_snapshot days ∪ feed.calendar trading days"
            why = special_session(d)
            if why is not None:
                out.append(_special_plan(d, why, src))
            elif d in have:
                out.append(SessionPlan(d, True, None, src))
            else:
                out.append(SessionPlan(d, False, f"exchange trading day per feed.calendar, but no ok chain_snapshot "
                                                 f"for {self.symbol} on this date", src))
        return out

    def sessions_through(self, expiry: dt.date) -> Optional[list[dt.date]]:
        ss = self._session_list(expiry)
        return ss if ss and ss[-1] >= expiry - dt.timedelta(days=1) else None

    def next_session(self, d, plans):
        later = [p for p in plans if p.session_date > d]
        return later[0] if later else None

    def _no_window_reason(self, d: dt.date, dts: dt.datetime) -> str:
        from .select import _parse_ts
        w = self.live.window
        lo, hi = (dts - w).astimezone(IST), (dts + w).astimezone(IST)
        with self.engine.connect() as c:
            stamps = [_parse_ts(r[0]) for r in c.execute(text(
                "SELECT ts_ist FROM chain_snapshot WHERE symbol = :s AND status = 'ok' AND substr(ts_ist, 1, 10) = :d"),
                {"s": self.symbol, "d": d.isoformat()})]
        stamps = sorted(t for t in stamps if t is not None)
        near = min(stamps, key=lambda t: abs((t - dts).total_seconds())) if stamps else None
        return (f"no ok chain_snapshot for {self.symbol} inside the decision window {lo:%H:%M}–{hi:%H:%M} IST "
                f"(decision {dts:%H:%M} ± {int(w.total_seconds() // 60)} min) on {d}; "
                + (f"{len(stamps)} ok snapshot(s) that day, nearest at {near:%H:%M:%S} IST (outside the window: "
                   f"a late or missed decision capture, not used)" if near else "no ok snapshot that day"))

    def prepare(self, plan: SessionPlan) -> Prepared:
        from backend.forecast import bars as BARS
        from backend.quant.contracts import spec_for
        from . import gate_inputs as GI
        from .select import select_condor
        d = plan.session_date
        dts = _decision_ts(self.T, d)
        if not plan.data_present:
            return Prepared(d, dts, _missing_inputs(d, dts, self.data_tier, plan.missing_reason))
        chain = self.live.load(d, dts, template=self.T)
        if not chain.chains:
            # The session has ok snapshots, but none inside the adapter's
            # decision window (e.g. the job ran late): a DATA problem, not a
            # DTE verdict on an empty listing.  The real exchange listing is
            # kept when there is one, so the dte gate evaluates normally and
            # the data_quality gate rejects ("no session data: no ok
            # chain_snapshot ... inside the decision window"); only when there
            # is no listing at all (same-day run, no bhavcopy yet, no captured
            # expiries) is listed_expiries None, which the dte gate reports as
            # REJECTED_DATA_QUALITY with the same reason.  Any session with at
            # least one snapshot in the window is untouched by this branch.
            why = self._no_window_reason(d, dts)
            inp = EvaluationInputs(session_date=d, decision_ts_ist=dts, open_positions_this_variant=0,
                                   data_tier=self.data_tier, listed_expiries=chain.listed_expiries or None,
                                   missing_data_reason=why)
            return Prepared(d, dts, inp, chain=chain, notes={"selector": "no decision-window snapshot"})
        ch = select_expiry(d, chain.listed_expiries, self.T.dte)
        ec = chain.chains.get(ch.expiry) if ch.expiry else None
        sessions = self._session_list(d + dt.timedelta(days=60))
        iv_obs = GI.live_atm_iv(chain, ch.expiry) if ch.expiry else None
        ivf, rvf, ivinfo = self._iv_inputs(d, dts, ch.expiry, iv_obs, sessions)
        # version 4 (A16): the short strikes' IVs from the SAME decision snapshot
        # of the selected expiry that the evaluator selects the legs from
        strike_iv = (GI.live_strike_ivs(chain, ch.expiry, dts, rvf,
                                         max_quote_age_s=self.T.data_quality.decision_lag_bound_s)
                     if self._short_strike_measure() and ch.expiry else None)
        if strike_iv is not None and self._matched_clock():
            strike_iv = self._session_matched(strike_iv, d, dts, ch.expiry, sessions, rvf,
                                              atm_iv=iv_obs.iv if iv_obs is not None else None,
                                              t_used_source="chain_snapshot.dte_eff of the decision snapshot",
                                              conformance=_t_used_conformance(ec))
        adx = GI.adx15_input(BARS.adx_at_decision(self.samples, self.live_sessions, dts, self.adx_cfg))
        spec = spec_for(self.symbol, d)
        sel = select_condor(chain, dts, None, self.T, spec)
        est, est_why = (None, "no selected structure")
        lot = _resolved_lot(sel, spec)
        if sel.selected and lot:
            est, est_why = C.est_round_trip_costs_inr_per_lot(self.sched, sel, d)
        base = EvaluationInputs(
            session_date=d, decision_ts_ist=dts, open_positions_this_variant=0, data_tier=chain.data_tier,
            data_ts_ist=ec.data_ts_ist if ec else None, fetched_ts_ist=ec.fetched_ts_ist if ec else None,
            listed_expiries=chain.listed_expiries, listed_strikes=ec.strikes if ec else None,
            contract_strike_step=spec.strike_step, lot_size=lot,
            multiplier=float(getattr(spec, "multiplier", None) or 1.0),
            spot_at_decision=chain.spot, iv_minus_forecast_rv_volpts=ivf, adx15=adx, chain=chain,
            est_round_trip_costs_inr_per_lot=est, iv_premium_short_strikes=strike_iv,
            **self._common_inputs(dts, sessions, self.max_n, session_date=d, candidate=sel, rvf=rvf, lot_size=lot,
                                  multiplier=float(getattr(spec, "multiplier", None) or 1.0), daily=False,
                                  decision_reading={"spot": chain.spot, "as_of": _iso(chain.as_of),
                                                    "source": "decision snapshot (not a model input, §1.2)"}))
        return Prepared(d, dts, base, candidate=sel, chain=chain,
                        notes={"selector": sel.outcome, "cost_estimate": est_why, **ivinfo})

    def execute(self, candidate, decision_date, exec_plan=None, chain=None) -> Execution:
        """Live: the fill IS the decision snapshot's quotes (sell bid / buy ask),
        stamped with that snapshot's exchange data time (I6 already bounds it to
        [decision, decision + data_quality.decision_lag_bound_s]: 60 s for
        v1-v5, 240 s for v6, A18)."""
        ec = chain.chains.get(candidate.expiry) if chain is not None else None
        ts = (ec.data_ts_ist or ec.captured_ts_ist) if ec is not None else (candidate.data_ts_ist or candidate.as_of)
        if ts is None:
            return Execution(None, None, refusal="no timestamp for the decision snapshot's quotes")
        return Execution(candidate, ts)

    def marks_for(self, pos: ShadowPositionRow, plan: SessionPlan, *, before: Optional[dt.datetime] = None,
                  after_decision: bool = True) -> list:
        from .marks import attach_forecast_readings, live_mark_from_snapshot
        from .select import _parse_ts
        if not plan.data_present:
            return []
        d = plan.session_date
        with self.engine.connect() as c:
            rows = list(c.execute(text(
                "SELECT id, ts_ist FROM chain_snapshot WHERE symbol = :s AND status = 'ok' AND expiry = :e AND "
                "substr(ts_ist, 1, 10) = :d ORDER BY ts_ist, id"),
                {"s": self.symbol, "e": pos.expiry, "d": d.isoformat()}).fetchall())
        entry = dt.datetime.fromisoformat(pos.entry_ts_ist)
        dts = _decision_ts(self.T, d)
        legs = {l["role"]: (l["strike"], l["opt_type"]) for l in json.loads(pos.legs_json)["legs"]}
        expiry = dt.date.fromisoformat(pos.expiry)
        sessions = self.sessions_through(expiry) or []
        out, seen = [], set()
        for sid, ts in rows:
            t = _parse_ts(ts)
            if t is None or t <= entry or t in seen:
                continue
            if (t < dts) == after_decision:          # pre-decision marks first, the rest after the decision
                continue
            seen.add(t)
            mark = live_mark_from_snapshot(self.engine, sid, legs, expiry=pos.expiry, symbol=self.symbol)
            # S7: the 15-min stress / touch readings for the emergency check
            # (as_of = the mark; unavailable → "emergency check unavailable")
            out.append(attach_forecast_readings(self.engine, mark, self.s7, snapshot_id=sid, legs=legs,
                                                expiry=expiry, sessions=sessions))
        return out

    def data_sources(self, a: dt.date, b: dt.date) -> dict:
        e = self.engine
        p = {"s": self.symbol, "a": a.isoformat(), "b": (b + dt.timedelta(days=1)).isoformat()}
        return {
            "chain_snapshot": {"ok_rows_in_range": _scalar(e, "SELECT COUNT(*) FROM chain_snapshot WHERE symbol=:s "
                                                              "AND status='ok' AND ts_ist >= :a AND ts_ist < :b", p),
                               "days_in_range": sum(1 for d in self.live_sessions if a <= d <= b),
                               "rows_with_data_ts": _scalar(e, "SELECT COUNT(*) FROM chain_snapshot WHERE symbol=:s "
                                                               "AND status='ok' AND ts_ist >= :a AND ts_ist < :b AND "
                                                               "data_ts_ist IS NOT NULL", p),
                               "role": "chain, quotes (bid/ask), spot samples for 15-min ADX, marks"},
            "chain_row": {"rows_in_range": _scalar(e, "SELECT COUNT(*) FROM chain_row r JOIN chain_snapshot s ON "
                                                      "s.id = r.snapshot_id WHERE s.symbol=:s AND s.status='ok' AND "
                                                      "s.ts_ist >= :a AND s.ts_ist < :b", p)},
            "fo_bhavcopy_row": {"sessions_total": len(self.bh_sessions), "role": "exchange expiry listing"},
            "daily_ohlc": {"rows_through_to": _scalar(e, "SELECT COUNT(*) FROM daily_ohlc WHERE symbol=:s AND "
                                                         "date < :b", p),
                           "role": "RV forecaster bars (< decision date)"},
            "event_calendar": self.cal_source,
        }


PROVIDERS = {TIER_DAILY: DailyProvider, TIER_LIVE: LiveProvider}


# ── the runner ────────────────────────────────────────────────────────────────

@dataclass
class _Pending:
    evaluation_row: Any
    candidate: Any
    decision_date: dt.date
    est_risk_inr: float


def _cost_schedule_version(schedule) -> str:
    try:
        h = hashlib.sha256(C.COSTS_FILE.read_bytes()).hexdigest()[:16]
    except OSError:
        h = "unknown"
    return f"{schedule.schedule_id} (costs_in_fo.toml sha256:{h}; first fully covered date " \
           f"{schedule.first_covered_date()})"


# ── write-transaction discipline (Review-B) ───────────────────────────────────
# The live app writes snapshots into the same SQLite file.  The runner therefore
# never holds one write transaction across many sessions — nor across any
# computation: per session it first does the heavy read-only work (chain load,
# selection, IV, events: no write pending), then for each variant reads the
# ledger state and EVALUATES with no write pending, writes that variant's rows
# (evaluation, execution, marks, exits) and commits at once.  A write
# transaction therefore spans only one variant's inserts/updates (milliseconds),
# never an evaluation.  The session row is written with the last variant's
# commit.  The runner's own connection waits up to BUSY_TIMEOUT_MS when the app
# holds the lock (PRAGMA busy_timeout) instead of failing "database is locked".
BUSY_TIMEOUT_MS = 30_000


@contextlib.contextmanager
def _runner_connection(engine, busy_timeout_ms: int):
    """A dedicated connection for the runner's Session with busy_timeout set;
    the previous value is restored before it goes back to the pool."""
    conn = engine.connect()
    prev = None
    sqlite = engine.dialect.name == "sqlite"
    try:
        if sqlite:
            prev = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
            conn.exec_driver_sql(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            conn.commit()
        yield conn
    finally:
        try:
            if conn.in_transaction():
                conn.rollback()
            if sqlite and prev is not None:
                conn.exec_driver_sql(f"PRAGMA busy_timeout = {int(prev)}")
                conn.commit()
        finally:
            conn.close()


def run_experiment(engine, *, tier: str, date_from: dt.date, date_to: dt.date,
                   rules: Optional[Iterable] = None, equity: Optional[float] = None,
                   equity_source: Optional[str] = None, symbol: str = "NIFTY",
                   evaluator: Optional[Callable] = None, provider: Any = None,
                   experiment_id: Optional[str] = None, commit_every: int = 20,
                   progress: Optional[Callable[[str], None]] = None, config_extra: Optional[dict] = None,
                   busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> str:
    """Run one experiment; returns its experiment_id.  See the module doc.

    Writes are committed after every variant of every session (see the
    write-transaction note above); `commit_every` now only sets how often the
    run's progress counter is refreshed."""
    if tier not in PROVIDERS:
        raise ExperimentError(f"tier must be one of {sorted(PROVIDERS)}, got {tier!r}")
    if date_to < date_from:
        raise ExperimentError(f"date_to {date_to} precedes date_from {date_from}")
    rvs: list[RuleVersion] = []
    for r in (rules or []):
        for x in ([r] if isinstance(r, RuleVersion) else resolve_rules([r])):
            if x not in rvs:
                rvs.append(x)
    rvs = rvs or default_rules()
    if not rvs:
        raise ExperimentError("no rule versions to run")
    research_rvs = [r for r in rvs if r.research is not None]
    bad_tier = [r.rule_id for r in research_rvs if DATA_TIER[tier] != r.research.applies_to_data_tier]
    if bad_tier:
        raise ExperimentError(f"research rule version(s) {bad_tier} are defined for the daily tier "
                              f"(TIER_B_DAILY) only, not tier {tier!r}")
    eq, eq_src = resolve_equity(equity, equity_source)
    evaluate = evaluator or evaluate_session
    eid = experiment_id or str(uuid.uuid4())
    say = progress or (lambda m: log.info("%s", m))
    commit_every = max(1, int(commit_every))

    ensure_experiment_tables(engine)
    t0 = time.time()
    with _runner_connection(engine, busy_timeout_ms) as conn:
        db = Session(bind=conn, expire_on_commit=False)
        txn = {"commits": 0, "max_write_s": 0.0, "first_write": None}

        @sa_event.listens_for(db, "after_flush")
        def _wrote(session, flush_context):                          # noqa: ARG001
            if txn["first_write"] is None:
                txn["first_write"] = time.monotonic()

        def commit():
            db.commit()
            if txn["first_write"] is not None:
                txn["max_write_s"] = max(txn["max_write_s"], time.monotonic() - txn["first_write"])
            txn["first_write"] = None
            txn["commits"] += 1

        created_row_id: Optional[int] = None          # the run row THIS call inserted (failure handler)
        try:
            register_all(db)
            if research_rvs:
                register_research(db, research_rvs)    # NEW rule_ids, via the immutable store
            commit()
            if db.query(ExperimentRunRow).filter(ExperimentRunRow.experiment_id == eid).count():
                raise ExperimentError(f"experiment {eid} already exists: runs never overwrite (use a new id)")
            T = rvs[0].template
            check_single_template(rvs)
            sched = C.load_schedule()
            max_n = max(r.profile.event_window_sessions for r in rvs)
            prov = provider or PROVIDERS[tier](engine, db, T, symbol=symbol, schedule=sched, max_event_window=max_n)
            if research_rvs and not callable(getattr(prov, "research_events", None)):
                raise ExperimentError("research rule versions need a provider with research_events() (R3)")
            plans = prov.sessions(date_from, date_to)
            missing = [p for p in plans if not p.data_present]
            cfg = {"tier": tier, "symbol": symbol, "decision_time": T.entry.decision_time,
                   "execution": ("next session's traded closes of the four contracts (DERIVED-EOD daily analogue of "
                                 "'next executable quote'; no same-bar fill)" if tier == TIER_DAILY else
                                 f"the {T.entry.decision_time[:5]} snapshot's quotes: sell at bid, buy at ask "
                                 f"(I6: stamped >= {T.entry.decision_time}, <= "
                                 f"{T.data_quality.decision_lag_bound_s} s)"),
                   "marks": ("each later session's closes (DERIVED-EOD)" if tier == TIER_DAILY else
                             "every later ok snapshot of the position's expiry"),
                   "aggregate_scope": "per_variant_ledger (I2 decision, S3)",
                   "calendar_complete_years": list(CALENDAR_COMPLETE_YEARS),
                   "evaluator": getattr(evaluate, "__qualname__", repr(evaluate)),
                   "code_note": "code_git_sha is .git HEAD; uncommitted working-tree changes are not captured",
                   "max_event_window_sessions": max_n,
                   "write_transactions": f"evaluate with no write pending; commit after each variant's writes; "
                                         f"busy_timeout {busy_timeout_ms} ms",
                   **({"research_family": {
                       r.rule_id: {"regime": r.research.regime_id, "result_note": r.research.result_note,
                                   "assumptions": list(r.research.assumption_ids),
                                   "spread_haircut": f"max({r.research.spread_haircut_frac_of_close} x close, "
                                                     f"{r.research.spread_haircut_min_pts} pts) per leg, against us "
                                                     f"on entry and exit",
                                   "event_year_complete_types": list(r.research.event_year_complete_types)}
                       for r in research_rvs}} if research_rvs else {}),
                   **(config_extra or {})}
            row = ExperimentRunRow(
                experiment_id=eid, created_at=_now(), mode=MODE, tier=tier, data_tier=DATA_TIER[tier],
                result_label=RESULT_LABEL[tier], date_from=date_from.isoformat(), date_to=date_to.isoformat(),
                rule_versions_json=_dumps([{"rule_id": r.rule_id, "version": r.version,
                                            "content_hash": r.content_hash, "kind": r.kind,
                                            "ablation_of": r.ablation_of, "template_hash": r.template_hash,
                                            **({"research_family": r.research.family_suffix}
                                               if r.research is not None else {})} for r in rvs]),
                code_git_sha=git_sha(), data_sources_json=_dumps(prov.data_sources(date_from, date_to)),
                cost_schedule_version=_cost_schedule_version(sched),
                forecaster_versions_json=_dumps(prov.forecaster_versions()),
                starting_equity_inr=eq, equity_source=eq_src, config_json=_dumps(cfg), status="running",
                summary_json=_dumps({"sessions": len(plans), "progress": 0}))
            db.add(row)
            commit()
            created_row_id = row.id
            say(f"experiment {eid}: {tier} {date_from}..{date_to}, {len(rvs)} rule versions, {len(plans)} sessions "
                f"({len(missing)} with missing data), equity ₹{eq:,.2f} [{eq_src}]")

            ledgers = {r.content_hash: Ledger(db, r, MODE, eid, initial_equity_inr=eq, equity_source=eq_src,
                                              schedule=sched) for r in rvs}
            commit()
            pending: dict[str, _Pending] = {}
            refusals: list[dict] = []
            unresolved: list[dict] = []
            counts = {r.rule_id + f"@v{r.version}": {} for r in rvs}

            def do_marks(led: Ledger, plan: SessionPlan, after_decision: bool):
                for pos in led.open_positions():
                    for m in prov.marks_for(pos, plan, after_decision=after_decision):
                        if pos.status != "open":
                            break
                        led.process_mark(pos, m)

            def settle_expired(led: Ledger, plan: SessionPlan):
                for pos in led.open_positions():
                    if plan.session_date >= dt.date.fromisoformat(pos.expiry):
                        why = (f"reached expiry {pos.expiry} without a complete mark that triggered an exit "
                               f"(last checked on session {plan.session_date})")
                        led.mark_unresolved(pos, why)
                        unresolved.append({"rule_id": led.rv.rule_id, "position_id": pos.id, "reason": why})

            def open_entry(led: Ledger, ev_row, cand, decision_date: dt.date, ex: Execution):
                rv = led.rv
                if ex.refusal:
                    refusals.append({"rule_id": rv.rule_id, "version": rv.version, "decision_date": decision_date,
                                     "evaluation_id": ev_row.id,
                                     "status": ex.refusal_status or "EXECUTION_UNAVAILABLE",
                                     "reason": ex.refusal})
                    return None
                prov_doc = {"experiment_id": eid, "tier": tier, "label": RESULT_LABEL[tier],
                            "decision_date": decision_date.isoformat()}
                if rv.research is not None:
                    prov_doc.update({"research_family": rv.research.family_suffix,
                                     "research_regime": rv.research.regime_id,
                                     "research_note": rv.research.result_note})
                try:
                    return led.open(ev_row, ex.candidate, entry_ts_ist=ex.entry_ts,
                                    sessions=prov.sessions_through(ex.candidate.expiry),
                                    execution_reprice=ex.reprice, provenance=prov_doc)
                except LedgerRefusal as e:
                    refusals.append({"rule_id": rv.rule_id, "version": rv.version, "decision_date": decision_date,
                                     "evaluation_id": ev_row.id, "status": e.status, "reason": e.reason})
                    return None

            for i, plan in enumerate(plans):
                d = plan.session_date
                # heavy, read-only preparation first: no write lock is held here
                prep = prov.prepare(plan)
                research_events = {}
                if research_rvs and plan.data_present:
                    for rv in research_rvs:
                        key = tuple(rv.research.event_year_complete_types)
                        if key not in research_events:
                            research_events[key] = prov.research_events(prep.decision_ts, key)
                for rv in rvs:
                    led = ledgers[rv.content_hash]
                    if tier == TIER_LIVE:
                        do_marks(led, plan, after_decision=False)
                    pend = pending.get(rv.content_hash)
                    try:
                        eq_now = led.equity_inr()
                    except LedgerError:
                        eq_now = None
                    n_open = len(led.open_positions()) + (1 if pend else 0)
                    risk = led.open_risk_inr() + (pend.est_risk_inr if pend else 0.0)
                    over = {}
                    if rv.research is not None and plan.data_present:
                        over["events"] = research_events[tuple(rv.research.event_year_complete_types)]
                    inp = dataclasses.replace(prep.base, open_positions_this_variant=n_open, equity_inr=eq_now,
                                              open_risk_inr=risk, **over)
                    res = evaluate(rv, inp)
                    ev_row = record_evaluation(db, rv, res, mode=MODE, experiment_id=eid)
                    key = rv.rule_id + f"@v{rv.version}"
                    counts[key][res.status.value] = counts[key].get(res.status.value, 0) + 1
                    # daily: yesterday's approval fills at today's close
                    if pend is not None:
                        ex = (prov.execute(pend.candidate, pend.decision_date, plan, research=rv.research)
                              if rv.research is not None else prov.execute(pend.candidate, pend.decision_date, plan))
                        open_entry(led, pend.evaluation_row, pend.candidate, pend.decision_date, ex)
                        pending.pop(rv.content_hash, None)
                    if res.approved:
                        cand = prep.candidate
                        if cand is None or not getattr(cand, "selected", False):
                            refusals.append({"rule_id": rv.rule_id, "version": rv.version, "decision_date": d,
                                             "evaluation_id": ev_row.id, "status": "EXECUTION_UNAVAILABLE",
                                             "reason": "approved, but the runner holds no selected candidate"})
                        elif tier == TIER_LIVE:
                            open_entry(led, ev_row, cand, d, prov.execute(cand, d, chain=prep.chain))
                        else:
                            mll = cand.max_loss_inr_per_lot or 0.0
                            pending[rv.content_hash] = _Pending(ev_row, cand, d, mll * (res.lots or 1))
                    do_marks(led, plan, after_decision=True)
                    settle_expired(led, plan)
                    commit()                           # one variant's writes only; never across an evaluation
                db.add(ExperimentSessionRow(experiment_id=eid, session_date=d.isoformat(),
                                            data_present=int(plan.data_present), missing_reason=plan.missing_reason,
                                            session_source=plan.source[:120],
                                            notes_json=_dumps(plan.notes) if plan.notes else None))
                if (i + 1) % commit_every == 0:
                    row.summary_json = _dumps({"sessions": len(plans), "progress": i + 1})
                commit()
                if (i + 1) % (commit_every * 10) == 0:
                    say(f"  {i + 1}/{len(plans)} sessions ({time.time() - t0:.0f} s)")

            end_pending = [{"rule_id": ledgers[h].rv.rule_id, "decision_date": p.decision_date,
                            "reason": "approved on the last session of the range; its execution session is "
                                      "outside the range"} for h, p in pending.items()]
            summary = {
                "sessions": len(plans), "sessions_with_data": len(plans) - len(missing),
                "sessions_missing_data": [{"date": p.session_date, "reason": p.missing_reason} for p in missing],
                "session_sources": sorted({p.source for p in plans}),
                "status_counts": counts,
                "entry_refusals": refusals, "pending_at_end": end_pending, "unresolved_positions": unresolved,
                "ledgers": {f"{l.rv.rule_id}@v{l.rv.version}": l.summary() for l in ledgers.values()},
                "elapsed_s": round(time.time() - t0, 1),
                "result_label": RESULT_LABEL[tier],
                "write_commits": txn["commits"] + 1,
                "max_write_transaction_s": round(txn["max_write_s"], 4),
            }
            if research_rvs:
                summary["research_note"] = {r.rule_id: r.research.result_note for r in research_rvs}
            row.summary_json = _dumps(summary)
            row.status = "completed"
            row.finished_at = _now()
            commit()
            say(f"experiment {eid} completed in {summary['elapsed_s']} s")
            return eid
        except Exception as exc:
            db.rollback()
            # Review-B: only the run row THIS call created is ever marked failed
            # (never another run that happens to share the id, e.g. a refused
            # duplicate id while the original is still running).
            if created_row_id is not None:
                try:
                    r = db.get(ExperimentRunRow, created_row_id)
                    if r is not None and r.experiment_id == eid and r.status == "running":
                        r.status = "failed"
                        r.finished_at = _now()
                        r.summary_json = _dumps({"error": f"{type(exc).__name__}: {exc}",
                                                 "traceback": traceback.format_exc()[-4000:]})
                        db.commit()
                except Exception:                                       # pragma: no cover - best effort
                    db.rollback()
            raise
        finally:
            db.close()


__all__ = ["run_experiment", "DailyProvider", "LiveProvider", "ExperimentError", "resolve_equity",
           "resolve_rules", "default_rules", "git_sha", "ensure_experiment_tables", "CALENDAR_COMPLETE_YEARS",
           "TIER_DAILY", "TIER_LIVE", "MODE"]
