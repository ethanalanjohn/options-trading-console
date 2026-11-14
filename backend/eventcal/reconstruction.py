"""
eventcal/reconstruction.py — Stage 6 phase A: the OUTCOME-BLIND point-in-time
reconstruction of the PROVISIONAL Calendar & Event Risk scores for every
pre-registered decision session (docs/EVENTCAL_PREREGISTRATION.md, frozen,
sha256 pinned in calibration_contracts.PREREG_SHA256).

What it does, per decision session D at T(D) = service.decision_ts(D)
(15:00 IST), using ONLY data visible at T(D):

  * SER   scoring.build_context + scoring.daily_ser(ctx, D) — the shipped code
          on the gate's v1 calendar (event_calendar_v1 / event_schedule_doc_v1
          through service.gate_calendar), known_events(T) / covered(.., T);
  * SV    scoring.surprise_vulnerability_component → fragility.surprise_vulnerability
          with the inputs cut strictly before D (vol_feature_history,
          india_vix_daily, feature_snapshot, HAR bars);
  * CC    scoring.calendar_confidence for the exact C_cov per profile; the
          historical CC is the coverage-only CC_hist = 55·C_cov + 45 (prereg
          §2.4), built with confidence.combine with the four non-coverage
          components at their 1.0 upper bound (labelled NOT_RECONSTRUCTED);
  * gate  scoring.gate13_verdicts(ctx) and EventCalendar.window(T, sessions, N)
          per profile window N (the gate's own code; CC-1's sample);
  * hold  scoring.holding_summary with the ONE sanctioned substitution of
          prereg §2.5 (s7_structure_sample expiry / time_exit_session in place
          of the chain-snapshot expiry tick);
  * composite per profile via scoring.composite.

No formula is re-implemented here.  This module is the PIT INPUT PROVIDER
(`PITInputs`, a scoring.Inputs whose non-PIT reads are restricted or
forbidden) plus an auditing EventCalendar subclass that records every
`as_of` and every schedule document a covered() answer rested on.

Hindsight exclusions (prereg §2.1): every event_v2 row is invisible through
the shipped path (Inputs.as_of(T) = store.as_of_from); the run ABORTS if any
event_v2 row is visible at any historical T.  event_fetch_log_v2 rows are
likewise required to be invisible (all fetched 2026-11-13).  Feed health,
the listed-expiry tick and the Tail Risk registry chip are not point-in-time
and are never read (PITInputs raises; the composite gets a NOT_RECONSTRUCTED
Tail Risk stub, which the composite never uses for a number or a band).

Leakage audit (spec Stage 6 acceptance (a)/(b), prereg §2.6): per session the
counters below are recorded and must ALL be zero, else the run aborts with
nothing written; after the rows are inserted (same transaction) an
independent SQL audit (`leakage_audit`) re-checks them against the raw
tables and the transaction rolls back on any non-zero count.

Storage: three additive, append-only research tables (plain DDL, the
s7_structure_sample precedent — never created in the app's metadata), each
with SQLite BEFORE UPDATE / BEFORE DELETE triggers RAISE(ABORT, ...) and a
BEFORE INSERT guard that aborts when a row with the same unique key already
exists (so INSERT OR REPLACE cannot overwrite a row on a raw connection that
lacks PRAGMA recursive_triggers=ON):

  eventcal_reconstruction_run_v1      one row per run (run_key UNIQUE)
  eventcal_reconstruction_v1          one row per (run_key, session_date)
  eventcal_reconstruction_profile_v1  one row per (run_key, session_date, profile_id)

`run_key` = sha256(reconstruction id, prereg sha, constants hash, code sha,
data fingerprint, range): a re-run on the same copy with the same code
inserts nothing.  The code sha covers every file in CODE_FILES (including the
holiday list, the gate's session/bhavcopy adapters, the s7 sample builder, the
rules registry, the events taxonomy TOML and the quant code SV reads), so a
change to any of them yields a different run_key.

Reported-only extras (pre-registration §2.0 / §2.2, never a criterion and
never an abort): per session the ad-hoc exchange closures inside the offset
window (calibration_contracts.ADHOC_CLOSURES) and the missing-file trading
days (MISSING_FILE_NON_SESSIONS) are counted, and SER is also computed with
every v1 event treated as untimed (the §2.2 sensitivity) from the same
context.

OUTCOME-BLIND: nothing here reads a target.  s7_structure_sample is read for
session_date / expiry / time_exit_session / rules_fingerprint ONLY (never the
touch columns); daily_ohlc is read only as HAR input bars dated before D.
Nothing under backend/rules/ is changed.
"""
from __future__ import annotations

import bisect
import datetime as dt
import hashlib
import json
import math
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

import numpy as np
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session

from backend.rules import events as EV

from . import calibration_contracts as CCN
from . import confidence as CF
from . import fragility as FG
from . import scoring as SC
from . import service

UTC = dt.timezone.utc
RECONSTRUCTION_ID = "EVENTCAL_RECONSTRUCTION_V1"
RUN_TABLE = "eventcal_reconstruction_run_v1"
TABLE = "eventcal_reconstruction_v1"
PROFILE_TABLE = "eventcal_reconstruction_profile_v1"
TABLES = (RUN_TABLE, TABLE, PROFILE_TABLE)
REPO_ROOT = CCN.REPO_ROOT

# the source files whose behaviour the reconstruction depends on (code_json /
# run_key); a change to any of them makes a new run_key (a new, separate run)
CODE_FILES = (
    "backend/eventcal/scoring.py", "backend/eventcal/fragility.py", "backend/eventcal/confidence.py",
    "backend/eventcal/dedup.py", "backend/eventcal/service.py", "backend/eventcal/store.py",
    "backend/eventcal/calibration_contracts.py", "backend/eventcal/reconstruction.py",
    "backend/rules/events.py", "backend/rules/evaluate.py", "backend/rules/experiment.py",
    "backend/forecast/rv.py", "backend/forecast/registry.py", "backend/history/vol_features.py",
    "scripts/eventcal_backfill.py",
    # run identity (pre-registration §6): the session list, gate inputs, the
    # structure sample, the rules registry / taxonomy and the quant code SV uses
    "backend/feed/calendar.py", "backend/rules/select.py", "backend/rules/gate_inputs.py",
    "backend/forecast/s7_data.py", "backend/forecast/stress_labels.py", "backend/rules/registry.py",
    "backend/rules/definitions/events.toml", "backend/rules/definitions/iron_condor_v1.toml",
    "backend/eventcal/models.py", "backend/quant/pipeline.py", "backend/quant/regime.py",
    "backend/quant/definitions.py", "backend/quant/pricing.py",
)

TAIL_RISK_STUB = {"state": "NOT_RECONSTRUCTED",
                  "display": "Tail Risk is not reconstructed or calibrated (pre-registration §0): "
                             "registry states only, not point-in-time"}
CC_UPPER_BOUND_NOTE = ("not reconstructible point-in-time (pre-registration §2.4): taken at its best value 1.0, "
                       "so CC_hist = 55*C_cov + 45 is an upper bound")
NON_COVERAGE_CC = ("C_fresh", "C_health", "C_status", "C_cite")

# per-session leakage counters (prereg §2.6 + the §2.1 hindsight rules); every
# one must be zero for every session or the run aborts with nothing written
AUDIT_COUNTERS = (
    "v1_events_used_uncited_or_after_T",      # used v1 event with known_at NULL or > T
    "v1_events_used_withdrawn_by_T",          # used v1 event withdrawn at or before T
    "schedule_docs_used_after_T",             # covered() answer resting on a doc published > T
    "calendar_calls_as_of_none",              # covered()/known_events() asked without an instant
    "calendar_calls_as_of_after_T",           # ... or with an instant later than T
    "event_v2_rows_visible",                  # store.as_of(T) non-empty (all event_v2 is hindsight)
    "event_v2_scored_events",                 # a scored event sourced from event_v2
    "fetch_log_rows_visible",                 # event_fetch_log_v2 rows fetched <= T
    "vol_history_rows_dated_ge_D",            # vol_feature_history rows dated >= D passed to SV
    "vix_rows_dated_ge_D",                    # india_vix_daily rows dated >= D passed to SV
    "feature_rows_dated_ge_D",                # feature_snapshot rows dated >= D passed to SV
    "har_bars_dated_ge_D",                    # daily_ohlc bars dated >= D in the HAR context
    "non_pit_reads",                          # feed health / expiry tick / health inputs requested
    "decision_instant_mismatch",              # ctx.decision_session != D or ctx.T != T(D)
    "scoring_exceptions",                     # SV failed with an exception (a defect, not an UNKNOWN)
)
# reported-only counters (pre-registration §2.0): NOT leakage, never an abort;
# summed into the run's summary and stored per session
REPORTED_COUNTERS = (
    "adhoc_closures_in_window",               # ADHOC_CLOSURES dates in (previous session, D+10)
    "missing_file_days_in_window",            # MISSING_FILE_NON_SESSIONS dates in the same span
)


class ReconstructionAbort(RuntimeError):
    """The run cannot produce a recordable result (nothing is written)."""


class LeakageAbort(ReconstructionAbort):
    """A leakage-audit counter is non-zero (prereg §2.6)."""


# ── small helpers ─────────────────────────────────────────────────────────────

def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _iso_utc(t: Optional[dt.datetime]) -> Optional[str]:
    return t.astimezone(UTC).isoformat(timespec="seconds") if t is not None else None


def _r(x: Optional[float], nd: int = 6) -> Optional[float]:
    if x is None:
        return None
    if isinstance(x, float) and math.isnan(x):
        return None
    return round(float(x), nd)


def half_of(D: dt.date) -> str:
    return "FIRST" if D < CCN.SECOND_HALF_FROM else "SECOND"


def v1_key(e: EV.Event) -> str:
    """event_calendar_v1's natural key (its UNIQUE constraint): type|date|doc_id."""
    return f"{e.event_type}|{e.event_date.isoformat()}|{e.doc_id or ''}"


# ── the auditing gate calendar ────────────────────────────────────────────────

class AuditedCalendar(EV.EventCalendar):
    """The gate's EventCalendar (same docs, events, taxonomy — fingerprint
    asserted equal), instrumented: every covered()/known_events() call records
    its `as_of`, and every True covered() answer records the schedule document
    it rests on.  Answers are those of EventCalendar itself (super())."""

    def __init__(self, base: EV.EventCalendar):
        super().__init__(base.docs, base.events, base.tax)
        self._log: Optional[dict] = None
        self._memo: dict = {}

    def begin(self, T: dt.datetime) -> None:
        self._log = {"T": T, "as_of_none": 0, "as_of_after_T": 0, "docs": set(), "year_complete_hits": 0}

    def end(self) -> dict:
        log, self._log = self._log, None
        return log or {}

    def _note(self, as_of: Optional[dt.datetime]) -> None:
        if self._log is None:
            return
        if as_of is None:
            self._log["as_of_none"] += 1
        elif as_of > self._log["T"]:
            self._log["as_of_after_T"] += 1

    def _doc_for(self, event_type: str, day: dt.date, as_of: Optional[dt.datetime]) -> Optional[str]:
        for d in self.docs:                                # the first doc covered() itself would accept
            if d.event_type != event_type or d.covers_from is None:
                continue
            if as_of is not None and d.published_at > as_of:
                continue
            if d.covers_from <= day <= d.covers_to:
                return d.doc_id
        return None

    def covered(self, event_type: str, day: dt.date, as_of: Optional[dt.datetime] = None,
                year_complete_types: Sequence[str] = ()) -> bool:
        self._note(as_of)
        k = (event_type, day, as_of, tuple(year_complete_types))
        hit = self._memo.get(k)
        if hit is None:
            ok = super().covered(event_type, day, as_of, year_complete_types)
            hit = self._memo[k] = (ok, self._doc_for(event_type, day, as_of) if ok else None)
        if self._log is not None and hit[0]:
            if hit[1] is not None:
                self._log["docs"].add(hit[1])
            else:
                self._log["year_complete_hits"] += 1
        return hit[0]

    def known_events(self, as_of: dt.datetime) -> list[EV.Event]:
        self._note(as_of)
        return super().known_events(as_of)


class _NoRV:
    """An RV context that could not be built: _rv_gap reports the component
    UNKNOWN with this reason (never a fallback to the non-PIT default read)."""

    def __init__(self, reason: str):
        self._reason = reason

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        raise RuntimeError(self._reason)


# ── the point-in-time input provider ──────────────────────────────────────────

class PITInputs(SC.Inputs):
    """scoring.Inputs restricted to what is visible at each decision instant.

    * calendar()       the gate's own calendar (service.gate_calendar), wrapped
                       in AuditedCalendar; must come from event_calendar_v1
                       (prereg §2.2), else the run aborts;
    * as_of(T)         the shipped store.as_of_from path; the number of visible
                       event_v2 rows is recorded (must be 0, prereg §2.1);
    * fetch_instants   the fetch log read directly (never through HealthInputs,
                       which also reads current event_v2 heads); rows fetched
                       <= T are counted (must be 0);
    * feed_health / health_inputs / listed_expiries  forbidden (not PIT);
    * sv_fn            fragility.surprise_vulnerability with every series cut
                       strictly before D and the HAR bars truncated to < D."""

    def __init__(self, db: Session, *, first_day: dt.date, last_day: dt.date):
        super().__init__(db)
        self.first_day, self.last_day = first_day, last_day
        self._log: Optional[dict] = None
        self._fetch_all = None
        self._sv_loaded = False

    # per-session bookkeeping
    def begin(self, D: dt.date, T: dt.datetime) -> None:
        self._log = {"D": D, "T": T, "event_v2_rows_visible": 0, "fetch_log_rows_visible": 0,
                     "non_pit_reads": [], "sv": None}

    def end(self) -> dict:
        log, self._log = self._log, None
        return log or {}

    def _forbid(self, what: str):
        if self._log is not None:
            self._log["non_pit_reads"].append(what)
        raise ReconstructionAbort(f"{what} is not point-in-time and is excluded by the pre-registration")

    # the gate calendar
    def calendar(self) -> tuple:
        if self._cal is None:
            base, src = service.gate_calendar(self.db)
            if not src.startswith("event_calendar_v1 table"):
                raise ReconstructionAbort(f"the gate calendar is not event_calendar_v1 ({src}): the pre-registration "
                                          "(§2.2) reconstructs SER from the v1 tables only")
            cal = AuditedCalendar(base)
            if cal.fingerprint() != base.fingerprint():
                raise ReconstructionAbort("audited calendar fingerprint differs from the gate calendar's")
            self._cal = (cal, src)
        return self._cal

    def untimed_calendar(self) -> "AuditedCalendar":
        """The §2.2 sensitivity calendar: the gate calendar's docs and events
        with every event_ts set to None (so the shipped untimed rules apply)."""
        if getattr(self, "_ucal", None) is None:
            import dataclasses
            base, _src = self.calendar()
            self._ucal = AuditedCalendar(EV.EventCalendar(
                base.docs, [dataclasses.replace(e, event_ts=None) for e in base.events], base.tax))
        return self._ucal

    # event_v2 (hindsight for every historical session)
    def as_of(self, T: dt.datetime) -> dict:
        out = super().as_of(T)
        if self._log is not None:
            self._log["event_v2_rows_visible"] = max(self._log["event_v2_rows_visible"], len(out))
        return out

    def fetch_instants(self, T: dt.datetime) -> tuple[dict, dict]:
        from .models import EventFetchLogV2
        if self._fetch_all is None:
            self._fetch_all = [tuple(r) for r in self.db.execute(select(
                EventFetchLogV2.source_id, EventFetchLogV2.fetched_at, EventFetchLogV2.outcome,
                EventFetchLogV2.url)).all()]
        if self._log is not None:
            n = 0
            for _sid, fetched_at, _o, _u in self._fetch_all:
                t = CF._parse(fetched_at)
                if t is not None and t <= T:
                    n += 1
            self._log["fetch_log_rows_visible"] = max(self._log["fetch_log_rows_visible"], n)
        return CF.live_fetch_instants_from(self._fetch_all, T)

    def health_inputs(self):
        self._forbid("feed health inputs (event_source_v2 / current event_v2 heads)")

    def feed_health(self, T: dt.datetime) -> dict:
        self._forbid("feed health (fetch log and source register as they stand now)")

    def listed_expiries(self, symbol: str, D: dt.date) -> list:
        self._forbid("the latest chain-snapshot expiry tick (holding period; prereg §2.5 substitutes it)")

    # Surprise Vulnerability inputs, cut strictly before D
    def _load_sv(self) -> None:
        if self._sv_loaded:
            return
        before_max = self.last_day + dt.timedelta(days=1)
        lookback = (before_max - self.first_day).days + FG.FEATURE_LOOKBACK_DAYS
        self.feat = FG.load_feature_series(self.db, before_max, lookback_days=lookback)
        self.feat_dates = [r["date"] for r in self.feat]
        self.feat_hash = [sha256_text(canonical(r)) for r in self.feat]
        self.vix_d, self.vix_c = FG.load_vix_series(self.db, before_max)
        self.vix_hash = [sha256_text(canonical([d, c])) for d, c in zip(self.vix_d, self.vix_c)]
        self.vol = FG.load_vol_history(self.db, before_max, limit=10 ** 9)          # every row < before_max
        self.vol_dates = [r["date"] for r in self.vol]
        self.vol_hash = [sha256_text(canonical(r)) for r in self.vol]
        try:
            from backend.rules.gate_inputs import RVContext
            ctx = RVContext(self.db.get_bind(), self.db)
            self.rv_parts = (ctx.prim, list(ctx.bars), ctx.auth_row, ctx.min_oos)
            self.bar_dates = [b.date for b in self.rv_parts[1]]
            self.bar_hash = [sha256_text(canonical([b.date, b.open, b.high, b.low, b.close]))
                             for b in self.rv_parts[1]]
            self.rv_error = None
        except Exception as exc:                           # each date then reports the component UNKNOWN
            self.rv_parts, self.bar_dates, self.bar_hash = None, [], []
            self.rv_error = f"RV forecaster could not be loaded: {type(exc).__name__}: {exc}"
        self._sv_loaded = True

    def sv_inputs(self, D: dt.date) -> dict:
        """Exactly what load_feature_series(db, D) / load_vix_series(db, D) /
        load_vol_history(db, D) / RVContext would return, cut strictly before D,
        with their fingerprints and max dates (the audit record)."""
        self._load_sv()
        before = D.isoformat()
        cut = (D - dt.timedelta(days=FG.FEATURE_LOOKBACK_DAYS)).isoformat()
        f0, f1 = bisect.bisect_left(self.feat_dates, cut), bisect.bisect_left(self.feat_dates, before)
        series = self.feat[f0:f1]
        kv = bisect.bisect_left(self.vix_d, before)
        kvol = bisect.bisect_left(self.vol_dates, before)
        v0 = max(0, kvol - FG.VOL_HISTORY_ROWS)
        vol = self.vol[v0:kvol]
        if self.rv_parts is not None:
            kb = bisect.bisect_left(self.bar_dates, D)
            prim, bars, auth_row, min_oos = self.rv_parts
            from backend.rules.gate_inputs import RVContext
            rv = RVContext(None, None, parts=(prim, bars[:kb], auth_row, min_oos))
            from backend.forecast import registry as FR
            auth = FR.authorise_point_forecast(auth_row, D, min_oos)
            har = {"model": f"{prim.model_id}@v{prim.version}#{prim.hash[:12]}",
                   "auth_registry_id": getattr(auth_row, "id", None), "authorised": auth.authorised,
                   "auth_n_oos_before_D": auth.n_oos_before}
        else:
            kb = 0
            rv = _NoRV(self.rv_error or "RV forecaster unavailable")
            har = {"model": None, "error": self.rv_error}
        rec = {
            "vol_n": len(vol), "vol_first": vol[0]["date"] if vol else None,
            "vol_last": vol[-1]["date"] if vol else None, "vol_digest": sha256_text("".join(self.vol_hash[v0:kvol])),
            "vix_n": kv, "vix_last": self.vix_d[kv - 1] if kv else None,
            "vix_digest": sha256_text("".join(self.vix_hash[:kv])),
            "feature_n": len(series), "feature_last": series[-1]["date"] if series else None,
            "feature_digest": sha256_text("".join(self.feat_hash[f0:f1])),
            "bars_n": kb, "bars_last": self.bar_dates[kb - 1].isoformat() if kb else None,
            "bars_digest": sha256_text("".join(self.bar_hash[:kb])), "har": har,
        }
        return {"feature_series": series, "vix_series": (self.vix_d[:kv], self.vix_c[:kv]), "vol_history": vol,
                "rv_context": rv, "record": rec}

    def sv_fn(self, last_day: Optional[dt.date] = None) -> Callable:
        def fn(db: Session, D: dt.date) -> dict:
            inp = self.sv_inputs(D)
            if self._log is not None:
                self._log["sv"] = inp["record"]
            return FG.surprise_vulnerability(db, D, rv_context=inp["rv_context"],
                                             feature_series=inp["feature_series"],
                                             vix_series=inp["vix_series"], vol_history=inp["vol_history"])
        return fn


# ── sample and holding-period substitution ────────────────────────────────────

def decision_sample(pit: PITInputs, start: dt.date, end: dt.date) -> tuple[list[dt.date], list[dict]]:
    """Prereg §0/§1: sessions D on the gate list in [start, end] with
    special_session(D) None; the special sessions are returned, never dropped
    silently."""
    from backend.rules.experiment import special_session
    ss = pit.sessions(end)
    out, specials = [], []
    for d in ss:
        if not (start <= d <= end):
            continue
        why = special_session(d)
        if why is None:
            out.append(d)
        else:
            specials.append({"session": d.isoformat(), "reason": why})
    return out, specials


HOLD_COLUMNS = ("session_date", "expiry", "time_exit_session", "rules_fingerprint")


def hold_rows(db: Session) -> tuple[dict, dict]:
    """{session_date: (expiry, time_exit_session)} from s7_structure_sample —
    the structural columns ONLY (never a touch/outcome column) — for rows
    built under the frozen selection rules; plus counts."""
    bind = db.get_bind()
    if not inspect(bind).has_table("s7_structure_sample"):
        return {}, {"table_present": False, "rows": 0, "rows_other_rules": 0}
    from backend.forecast.s7_data import default_rule, rules_fingerprint
    fp = rules_fingerprint(default_rule().template)
    out, other, digest = {}, 0, hashlib.sha256()
    with bind.connect() as c:
        for sd, ex, te, rfp in c.execute(text(f"SELECT {', '.join(HOLD_COLUMNS)} FROM s7_structure_sample "
                                              "ORDER BY session_date")):
            digest.update(canonical([sd, ex, te, rfp]).encode())
            if rfp != fp:
                other += 1
                continue
            out[dt.date.fromisoformat(sd)] = (ex, te)
    return out, {"table_present": True, "rows": len(out), "rows_other_rules": other, "rules_fingerprint": fp,
                 "digest": digest.hexdigest()}


def holding_override(D: dt.date, row: Optional[tuple]) -> dict:
    """Prereg §2.5, verbatim."""
    if row is None:
        return {"state": "UNAVAILABLE", "entry_session": D.isoformat(), "expiry": None, "exit_session": None,
                "reason": "no s7_structure_sample row for this session (pre-registration §2.5): the holding period "
                          "is UNAVAILABLE and rule 1b cannot be evaluated"}
    expiry, exit_session = row
    return {"state": "OK", "entry_session": D.isoformat(), "expiry": expiry, "exit_session": exit_session,
            "expiry_projected": False,
            "exit_session_source": "s7_structure_sample.time_exit_session (pre-registration §2.5 substitution)"}


# ── one session ───────────────────────────────────────────────────────────────

def _cc_hist(cc_profile: dict) -> dict:
    """Prereg §2.4: CC_hist = 55·C_cov + 45 via the shipped confidence.combine,
    with the exact PIT C_cov and the other four components at their 1.0 bound."""
    comps = {"C_cov": dict(cc_profile["components"]["C_cov"])}
    for k in NON_COVERAGE_CC:
        comps[k] = {"value": 1.0, "state": "NOT_RECONSTRUCTED", "why": CC_UPPER_BOUND_NOTE}
    cc = CF.combine(comps)
    cc["band"] = SC.confidence_level(cc["score"])
    cc["profile_id"] = cc_profile.get("profile_id")
    cc["scope"] = "coverage-only historical CC (pre-registration §2.4)"
    return cc


def _compact_clusters(ser: dict) -> list[dict]:
    out = []
    for c in ser.get("clusters") or []:
        out.append({"key": c["cluster_key"], "offset": c["offset"], "w": c["w"],
                    "impact_session": c["impact_session"],
                    "types": sorted({m["event_type"] for m in c["members"]})})
    return out


def _compact_hold_event(g: Optional[dict]) -> Optional[dict]:
    if not g:
        return None
    ev = g.get("event") if isinstance(g.get("event"), dict) else {}
    return {"tier": g.get("tier"), "value": g.get("value"), "is_lower_bound": g.get("is_lower_bound"),
            "source": g.get("source"),
            "event_type": ev.get("event_type") or g.get("event_type"),
            "impact_session": ev.get("impact_session") or g.get("impact_session"),
            "position": ev.get("position"), "session_offset": ev.get("session_offset", g.get("session_offset")),
            "text": g.get("text")}


def reconstruct_session(db: Session, pit: PITInputs, D: dt.date, hold_row: Optional[tuple]) -> dict:
    """Every score, band and state of decision session D at T(D), from the
    shipped functions on PIT inputs, with the per-session leakage audit."""
    T = service.decision_ts(D)
    cal, _src = pit.calendar()
    cal.begin(T)
    pit.begin(D, T)
    try:
        ctx = SC.build_context(db, D, now=T, inputs=pit)
        ser = SC.daily_ser(ctx, D)
        sv = SC.surprise_vulnerability_component(db, D, sv_fn=pit.sv_fn())
        cc_all = SC.calendar_confidence(db, ctx, health={})
        g13 = SC.gate13_verdicts(ctx)
        hold = SC.holding_summary(db, ctx, daily={D: ser}, holding_period_override=holding_override(D, hold_row))
        windows = {pid: cal.window(T, ctx.sessions, n) for pid, n in service.profile_windows().items()}
        cc_hist = {pid: _cc_hist(cc_all[pid]) for pid in cc_all}
        comps = {pid: SC.composite(ser, sv, cc_hist[pid], g13.get(pid, {"verdict": "UNAVAILABLE: no primary rule"}),
                                   TAIL_RISK_STUB, profile_id=pid, coverage=ctx.coverage, holding=hold)
                 for pid in service.profile_windows()}
        lo, hi = D - dt.timedelta(days=7), D + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS)
        used_v1 = [e for e in cal.known_events(T) if e.event_type in cal.required and lo <= e.event_date <= hi]
        # §2.2 sensitivity (reported only): every v1 event untimed, same context otherwise
        ucal = pit.untimed_calendar()
        ucal.begin(T)
        try:
            import dataclasses
            uv1 = SC._v1_events(ucal, T, ctx.sessions, lo, hi)
            ctx_u = dataclasses.replace(ctx, cal=ucal, events=SC.merge_sources(uv1, []), covered_memo={})
            ser_u = SC.daily_ser(ctx_u, D)
        finally:
            ulog = ucal.end()
    finally:
        clog = cal.end()
        plog = pit.end()

    # ── the per-session leakage audit ──
    audit = {k: 0 for k in AUDIT_COUNTERS}
    for e in used_v1:
        if e.known_at is None or e.known_at > T:
            audit["v1_events_used_uncited_or_after_T"] += 1
        if e.withdrawn_at is not None and e.withdrawn_at <= T:
            audit["v1_events_used_withdrawn_by_T"] += 1
    for se in ctx.events:
        if any(str(s).startswith("event_v2") for s in se.sources):
            audit["event_v2_scored_events"] += 1
        if se.known_at is None or se.known_at > T:
            audit["v1_events_used_uncited_or_after_T"] += 1
    docs_by_id = {d.doc_id: d for d in cal.docs}
    used_docs = sorted(set(clog.get("docs") or ()) | set(ulog.get("docs") or ()))
    audit["schedule_docs_used_after_T"] = sum(1 for d in used_docs if docs_by_id[d].published_at > T)
    audit["calendar_calls_as_of_none"] = clog.get("as_of_none", 0) + ulog.get("as_of_none", 0)
    audit["calendar_calls_as_of_after_T"] = clog.get("as_of_after_T", 0) + ulog.get("as_of_after_T", 0)
    audit["event_v2_rows_visible"] = plog.get("event_v2_rows_visible", 0)
    audit["fetch_log_rows_visible"] = plog.get("fetch_log_rows_visible", 0)
    audit["non_pit_reads"] = len(plog.get("non_pit_reads") or [])
    svrec = plog.get("sv") or {}
    Dis = D.isoformat()
    audit["vol_history_rows_dated_ge_D"] = int(bool(svrec.get("vol_last") and svrec["vol_last"] >= Dis))
    audit["vix_rows_dated_ge_D"] = int(bool(svrec.get("vix_last") and svrec["vix_last"] >= Dis))
    audit["feature_rows_dated_ge_D"] = int(bool(svrec.get("feature_last") and svrec["feature_last"] >= Dis))
    audit["har_bars_dated_ge_D"] = int(bool(svrec.get("bars_last") and svrec["bars_last"] >= Dis))
    audit["decision_instant_mismatch"] = int(ctx.decision_session != D or ctx.T != T)
    if not svrec:
        audit["non_pit_reads"] += 1                        # SV did not go through the PIT provider
    if any(str(r).startswith(("Surprise Vulnerability failed", "Surprise Vulnerability module unavailable"))
           for r in sv.get("reasons") or []):
        audit["scoring_exceptions"] += 1

    # ── reported-only session-list counters (§2.0) ──
    adhoc = CCN.closures_in_window(D, ctx.sessions) or []
    missing = CCN.closures_in_window(D, ctx.sessions, CCN.MISSING_FILE_NON_SESSIONS) or []
    reported = {"adhoc_closures_in_window": len(adhoc), "missing_file_days_in_window": len(missing)}

    # ── the stored record ──
    ss_sorted = sorted(set(ctx.sessions))
    prev_gate = ss_sorted[ss_sorted.index(D) - 1] if D in ss_sorted and ss_sorted.index(D) > 0 else None
    cl = _compact_clusters(ser)
    sv_comps = [{"name": c["name"], "state": c["state"], "score": _r(c.get("score"))}
                for c in sv.get("components") or []]
    shared = cc_all[next(iter(cc_all))]["components"]
    hp = hold.get("holding_period") or {}
    ex = hold.get("exposure_ser") or {}
    mx = hold.get("max_daily_ser") or {}
    session = {
        "session_date": Dis, "instant_ist": T.isoformat(timespec="seconds"), "instant_utc": _iso_utc(T),
        "half": half_of(D),
        "ser_state": ser["state"], "ser_score": ser.get("score"), "ser_score_lower_bound": ser.get("score_lower_bound"),
        "ser_band": ser.get("band"), "ser_band_floor": ser.get("band_floor"), "ser_n_clusters": len(cl),
        "ser_lookahead_truncated": int(bool(ser.get("lookahead_truncated"))),
        "ser_n_coverage_gaps": len(ser.get("coverage_gaps") or []),
        "ser_clusters_json": canonical(cl),
        "ser_reasons_json": canonical(ser.get("reasons") or []),
        "ser_untimed_state": ser_u["state"], "ser_untimed_score": ser_u.get("score"),
        "ser_untimed_score_lower_bound": ser_u.get("score_lower_bound"),
        "ser_untimed_clusters_json": canonical(_compact_clusters(ser_u)),
        "adhoc_closures_in_window": reported["adhoc_closures_in_window"],
        "missing_file_days_in_window": reported["missing_file_days_in_window"],
        "session_list_deviations_json": canonical({"adhoc_closures": [d.isoformat() for d in adhoc],
                                                   "missing_file_days": [d.isoformat() for d in missing]}),
        "sv_state": sv.get("state"), "sv_score": sv.get("score"), "sv_band": sv.get("band"),
        "sv_n_ok": sum(1 for c in sv_comps if c["state"] == "OK"),
        "sv_components_json": canonical(sv_comps),
        "sv_data_through": sv.get("data_through"),
        "prev_gate_session": prev_gate.isoformat() if prev_gate else None,
        "cov_covered_through_offset": ctx.coverage.get("covered_through_offset"),
        "cov_calendar_available": int(bool(ctx.coverage.get("calendar_available"))),
        "cov_reason": ctx.coverage.get("reason"),
        "c_status": _r(shared["C_status"]["value"]), "c_cite": _r(shared["C_cite"]["value"]),
        "n_uncited_gate_rows": len([e for e in ctx.uncited_gate_rows]),
        "hold_state": hp.get("state"), "hold_expiry": hp.get("expiry"), "hold_exit_session": hp.get("exit_session"),
        "hold_n_sessions": len(hold.get("sessions") or []),
        "hold_json": canonical({
            "state": hold.get("state"), "max_daily_ser": {"value": mx.get("value"),
                                                          "is_lower_bound": mx.get("is_lower_bound")},
            "exposure": {"state": ex.get("state"), "score": ex.get("score"),
                         "score_lower_bound": ex.get("score_lower_bound")},
            "extreme_grade_events": [{"event_type": g["event_type"], "impact_session": g["impact_session"],
                                      "position": g["position"], "value": g["value"],
                                      "is_lower_bound": g["is_lower_bound"]}
                                     for g in hold.get("extreme_grade_events") or []]}),
    }
    profiles = []
    for pid, n in service.profile_windows().items():
        c = comps[pid]
        w = windows[pid]
        g = g13.get(pid) or {}
        profiles.append({
            "session_date": Dis, "profile_id": pid, "window_sessions": n,
            "c_cov": _r(cc_all[pid]["components"]["C_cov"]["value"]), "cc_hist": cc_hist[pid]["score"],
            "cc_level": cc_hist[pid]["band"],
            "gate_window_available": int(bool(w.calendar_available)),
            "gate_window_covered_through": w.covered_through_offset,
            "gate_window_complete": int(bool(w.calendar_available and w.covered_through_offset >= n)),
            "gate13_state": g.get("state"), "gate13_status": g.get("status"), "gate13_verdict": g.get("verdict"),
            "comp_state": c["state"], "comp_score": c.get("score"), "comp_score_lower_bound": c.get("score_lower_bound"),
            "comp_band": c.get("band"), "comp_band_floor": c.get("band_floor"), "comp_rule": str(c.get("rule_fired")),
            "comp_unknown_json": canonical(c.get("unknown_components") or []),
            "comp_extreme_component_json": canonical(c.get("extreme_component")),
            "hold_1b_i_json": canonical(_compact_hold_event(c.get("holding_period_extreme"))),
            "hold_1b_ii_json": canonical(_compact_hold_event(c.get("hold_extreme"))),
        })
    inputs = {
        "instant_utc": _iso_utc(T),
        "v1_events": sorted(v1_key(e) for e in used_v1),
        "schedule_docs": used_docs,
        "year_complete_hits": clog.get("year_complete_hits", 0),
        "event_v2_visible": audit["event_v2_rows_visible"],
        "fetch_log_rows_visible": audit["fetch_log_rows_visible"],
        "uncited_gate_rows": len(ctx.uncited_gate_rows),
        "sv": svrec,
        "hold": None if hold_row is None else {"expiry": hold_row[0], "exit_session": hold_row[1]},
        "session_list": {"n": len(ctx.sessions), "first": ctx.sessions[0].isoformat() if ctx.sessions else None,
                         "last": ctx.sessions[-1].isoformat() if ctx.sessions else None,
                         "digest": sha256_text(canonical([d.isoformat() for d in ctx.sessions]))},
    }
    session["inputs_json"] = canonical(inputs)
    session["inputs_fingerprint"] = sha256_text(session["inputs_json"])
    session["audit_json"] = canonical(audit)
    return {"session": session, "profiles": profiles, "audit": audit, "reported": reported}


# score fields: what must not move when only data dated after T changes
SESSION_SCORE_FIELDS = ("ser_state", "ser_score", "ser_score_lower_bound", "ser_band", "ser_band_floor",
                        "ser_n_clusters", "ser_lookahead_truncated", "ser_n_coverage_gaps", "ser_clusters_json",
                        "ser_reasons_json", "ser_untimed_state", "ser_untimed_score", "ser_untimed_score_lower_bound",
                        "ser_untimed_clusters_json", "adhoc_closures_in_window", "missing_file_days_in_window",
                        "sv_state", "sv_score", "sv_band", "sv_n_ok", "sv_components_json",
                        "sv_data_through", "cov_covered_through_offset", "cov_calendar_available", "c_status", "c_cite",
                        "hold_state", "hold_expiry", "hold_exit_session", "hold_n_sessions", "hold_json")
PROFILE_SCORE_FIELDS = ("c_cov", "cc_hist", "cc_level", "gate_window_available", "gate_window_covered_through",
                        "gate_window_complete", "gate13_state", "gate13_status", "gate13_verdict", "comp_state",
                        "comp_score", "comp_score_lower_bound", "comp_band", "comp_band_floor", "comp_rule",
                        "comp_unknown_json", "comp_extreme_component_json", "hold_1b_i_json", "hold_1b_ii_json")


def score_view(rec: dict) -> dict:
    """The score/band/state content of one reconstructed session (no
    fingerprints): two runs agree on a session iff these are equal."""
    s = rec["session"]
    return {"session": {k: s[k] for k in SESSION_SCORE_FIELDS},
            "profiles": [{k: p[k] for k in ("profile_id", *PROFILE_SCORE_FIELDS)} for p in rec["profiles"]]}


# ── storage (append-only research tables) ─────────────────────────────────────

_SESSION_COLS = (
    ("run_key", "TEXT NOT NULL"), ("reconstruction_id", "TEXT NOT NULL"), ("session_date", "TEXT NOT NULL"),
    ("instant_ist", "TEXT NOT NULL"), ("instant_utc", "TEXT NOT NULL"), ("half", "TEXT NOT NULL"),
    ("ser_state", "TEXT NOT NULL"), ("ser_score", "REAL"), ("ser_score_lower_bound", "REAL"), ("ser_band", "TEXT"),
    ("ser_band_floor", "TEXT"), ("ser_n_clusters", "INTEGER NOT NULL"), ("ser_lookahead_truncated", "INTEGER NOT NULL"),
    ("ser_n_coverage_gaps", "INTEGER NOT NULL"), ("ser_clusters_json", "TEXT NOT NULL"),
    ("ser_reasons_json", "TEXT NOT NULL"),
    ("ser_untimed_state", "TEXT NOT NULL"), ("ser_untimed_score", "REAL"), ("ser_untimed_score_lower_bound", "REAL"),
    ("ser_untimed_clusters_json", "TEXT NOT NULL"),
    ("adhoc_closures_in_window", "INTEGER NOT NULL"), ("missing_file_days_in_window", "INTEGER NOT NULL"),
    ("session_list_deviations_json", "TEXT NOT NULL"),
    ("sv_state", "TEXT NOT NULL"), ("sv_score", "REAL"), ("sv_band", "TEXT"), ("sv_n_ok", "INTEGER NOT NULL"),
    ("sv_components_json", "TEXT NOT NULL"), ("sv_data_through", "TEXT"), ("prev_gate_session", "TEXT"),
    ("cov_covered_through_offset", "INTEGER"), ("cov_calendar_available", "INTEGER NOT NULL"), ("cov_reason", "TEXT"),
    ("c_status", "REAL"), ("c_cite", "REAL"), ("n_uncited_gate_rows", "INTEGER NOT NULL"),
    ("hold_state", "TEXT"), ("hold_expiry", "TEXT"), ("hold_exit_session", "TEXT"), ("hold_n_sessions", "INTEGER"),
    ("hold_json", "TEXT NOT NULL"),
    ("inputs_json", "TEXT NOT NULL"), ("inputs_fingerprint", "TEXT NOT NULL"), ("audit_json", "TEXT NOT NULL"),
    ("code_sha256", "TEXT NOT NULL"), ("prereg_sha256", "TEXT NOT NULL"), ("config_hash", "TEXT NOT NULL"),
)
_PROFILE_COLS = (
    ("run_key", "TEXT NOT NULL"), ("session_date", "TEXT NOT NULL"), ("profile_id", "TEXT NOT NULL"),
    ("window_sessions", "INTEGER NOT NULL"), ("c_cov", "REAL NOT NULL"), ("cc_hist", "REAL NOT NULL"),
    ("cc_level", "TEXT"), ("gate_window_available", "INTEGER NOT NULL"), ("gate_window_covered_through", "INTEGER"),
    ("gate_window_complete", "INTEGER NOT NULL"), ("gate13_state", "TEXT"), ("gate13_status", "TEXT"),
    ("gate13_verdict", "TEXT"), ("comp_state", "TEXT NOT NULL"), ("comp_score", "REAL"),
    ("comp_score_lower_bound", "REAL"), ("comp_band", "TEXT"), ("comp_band_floor", "TEXT"),
    ("comp_rule", "TEXT NOT NULL"), ("comp_unknown_json", "TEXT NOT NULL"),
    ("comp_extreme_component_json", "TEXT NOT NULL"), ("hold_1b_i_json", "TEXT NOT NULL"),
    ("hold_1b_ii_json", "TEXT NOT NULL"),
)
_RUN_COLS = (
    ("run_key", "TEXT NOT NULL UNIQUE"), ("reconstruction_id", "TEXT NOT NULL"), ("recorded_at", "TEXT NOT NULL"),
    ("prereg_path", "TEXT NOT NULL"), ("prereg_sha256", "TEXT NOT NULL"), ("config_hash", "TEXT NOT NULL"),
    ("config_json", "TEXT NOT NULL"), ("code_sha256", "TEXT NOT NULL"), ("code_json", "TEXT NOT NULL"),
    ("data_fingerprint", "TEXT NOT NULL"), ("data_json", "TEXT NOT NULL"), ("sample_json", "TEXT NOT NULL"),
    ("audit_json", "TEXT NOT NULL"), ("leakage_audit_json", "TEXT NOT NULL"), ("summary_json", "TEXT NOT NULL"),
    ("n_session_rows", "INTEGER NOT NULL"), ("n_profile_rows", "INTEGER NOT NULL"), ("runtime_s", "REAL NOT NULL"),
)


def _ddl(table: str, cols, extra: str) -> str:
    body = ", ".join(["id INTEGER PRIMARY KEY AUTOINCREMENT"] + [f"{c} {t}" for c, t in cols]) + extra
    return f"CREATE TABLE IF NOT EXISTS {table} ({body})"


DDL = (
    _ddl(RUN_TABLE, _RUN_COLS, ""),
    _ddl(TABLE, _SESSION_COLS, ", UNIQUE (run_key, session_date)"),
    _ddl(PROFILE_TABLE, _PROFILE_COLS, ", UNIQUE (run_key, session_date, profile_id)"),
    f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_session ON {TABLE} (session_date)",
)


# BEFORE UPDATE / BEFORE DELETE abort + a BEFORE INSERT guard on each table's
# unique key (INSERT OR REPLACE cannot overwrite, recursive_triggers or not)
UNIQUE_KEYS = {RUN_TABLE: ("run_key",), TABLE: ("run_key", "session_date"),
               PROFILE_TABLE: ("run_key", "session_date", "profile_id")}
TRIGGERS = (CCN.append_only_triggers(RUN_TABLE, "ecrr", UNIQUE_KEYS[RUN_TABLE])
            + CCN.append_only_triggers(TABLE, "ecr", UNIQUE_KEYS[TABLE])
            + CCN.append_only_triggers(PROFILE_TABLE, "ecrp", UNIQUE_KEYS[PROFILE_TABLE]))


def ensure_tables(bind) -> None:
    """Create the three reconstruction tables + append-only / no-replace triggers (idempotent)."""
    with bind.begin() as c:
        for ddl in (*DDL, *TRIGGERS):
            c.execute(text(ddl))


# ── provenance ────────────────────────────────────────────────────────────────

def code_identity() -> dict:
    files = {}
    for rel in CODE_FILES:
        p = REPO_ROOT / rel
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
    head = None
    try:
        r = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                           timeout=10)
        head = r.stdout.strip() or None if r.returncode == 0 else None
    except Exception:
        head = None
    return {"git_head": head, "files": files, "code_sha256": sha256_text(canonical(files))}


def _table_stats(bind) -> dict:
    """Counts and max keys of every table the reconstruction reads (cheap)."""
    insp = inspect(bind)
    q = {
        "event_calendar_v1": "SELECT count(*), max(known_at), sum(known_at IS NULL), sum(withdrawn_at IS NOT NULL) "
                             "FROM event_calendar_v1",
        "event_schedule_doc_v1": "SELECT count(*), max(published_at) FROM event_schedule_doc_v1",
        "event_v2": "SELECT count(*), max(first_discovered), sum(backfilled), sum(backfilled AND known_at IS NULL) "
                    "FROM event_v2",
        "event_revision_v2": "SELECT count(*), min(recorded_at), max(recorded_at) FROM event_revision_v2",
        "event_fetch_log_v2": "SELECT count(*), min(fetched_at), max(fetched_at) FROM event_fetch_log_v2",
        "vol_feature_history": "SELECT count(*), min(date), max(date) FROM vol_feature_history",
        "india_vix_daily": "SELECT count(*), min(date), max(date) FROM india_vix_daily",
        "fo_bhavcopy_row": "SELECT max(rowid) FROM fo_bhavcopy_row",
        "chain_snapshot": "SELECT max(rowid) FROM chain_snapshot",
        "feature_snapshot": "SELECT max(rowid) FROM feature_snapshot",
        "forecast_model_registry": "SELECT count(*), max(id) FROM forecast_model_registry",
    }
    out = {}
    with bind.connect() as c:
        for t, sql in q.items():
            out[t] = list(c.execute(text(sql)).fetchone()) if insp.has_table(t) else None
    return out


def data_identity(db: Session, pit: PITInputs, holds_meta: dict, *, source: Optional[dict] = None) -> dict:
    cal, src = pit.calendar()
    pit._load_sv()
    ss = pit.sessions(pit.last_day)
    body = {
        "calendar_source": src, "calendar_fingerprint": cal.fingerprint(),
        "tables": _table_stats(db.get_bind()),
        "session_list": {"n": len(ss), "first": ss[0].isoformat() if ss else None,
                         "last": ss[-1].isoformat() if ss else None,
                         "digest": sha256_text(canonical([d.isoformat() for d in ss]))},
        "vol_feature_history_digest": sha256_text("".join(pit.vol_hash)),
        "india_vix_digest": sha256_text("".join(pit.vix_hash)),
        "feature_series_digest": sha256_text("".join(pit.feat_hash)),
        "har_bars_digest": sha256_text("".join(pit.bar_hash)),
        "har_auth_registry_id": getattr(pit.rv_parts[2], "id", None) if pit.rv_parts else None,
        "s7_structure_sample": holds_meta,
    }
    fp = sha256_text(canonical(body))
    return {**body, "data_fingerprint": fp, "source": source or {}}


# ── summaries (score distributions only — never an outcome) ───────────────────

def _quantiles(xs: Sequence[float]) -> Optional[dict]:
    if not xs:
        return None
    a = np.asarray(xs, dtype=float)
    q = np.quantile(a, [0.0, 0.10, 0.25, 0.50, 0.75, 0.90, 1.0])
    return {"n": int(a.size), "mean": round(float(a.mean()), 3),
            **{k: round(float(v), 3) for k, v in zip(("min", "p10", "p25", "p50", "p75", "p90", "max"), q)}}


def summarise(records: Sequence[dict]) -> dict:
    """Non-outcome facts only: state counts, score distributions, band counts."""
    S = [r["session"] for r in records]
    P = [p for r in records for p in r["profiles"]]
    out: dict = {"n_sessions": len(S), "n_by_half": dict(Counter(s["half"] for s in S))}
    ser_ok = [s["ser_score"] for s in S if s["ser_state"] == "OK"]
    out["ser"] = {"state_counts": dict(Counter(s["ser_state"] for s in S)),
                  "state_counts_by_half": {h: dict(Counter(s["ser_state"] for s in S if s["half"] == h))
                                           for h in ("FIRST", "SECOND")},
                  "ok_fraction_zero": round(sum(1 for x in ser_ok if x == 0.0) / len(ser_ok), 4) if ser_ok else None,
                  "ok_n_zero": sum(1 for x in ser_ok if x == 0.0),
                  "ok_score": _quantiles(ser_ok),
                  "ok_band_counts": dict(Counter(s["ser_band"] for s in S if s["ser_state"] == "OK")),
                  "unknown_band_floor_counts": dict(Counter(s["ser_band_floor"] for s in S
                                                            if s["ser_state"] != "OK")),
                  "unknown_with_coverage_gaps": sum(1 for s in S if s["ser_state"] != "OK"
                                                    and s["ser_n_coverage_gaps"]),
                  "unknown_with_truncated_lookahead": sum(1 for s in S if s["ser_state"] != "OK"
                                                          and s["ser_lookahead_truncated"]),
                  "unknown_sessions": [s["session_date"] for s in S if s["ser_state"] != "OK"][:200]}
    sv_ok = [s["sv_score"] for s in S if s["sv_state"] == "OK"]
    comp_mix: dict = {}
    for h in ("FIRST", "SECOND"):
        cnt: Counter = Counter()
        n = 0
        for s in S:
            if s["half"] != h:
                continue
            n += 1
            for c in json.loads(s["sv_components_json"]):
                cnt[(c["name"], c["state"])] += 1
        comp_mix[h] = {"n_sessions": n, "ok_counts": {k[0]: v for k, v in sorted(cnt.items()) if k[1] == "OK"}}
    out["sv"] = {"state_counts": dict(Counter(s["sv_state"] for s in S)),
                 "state_counts_by_half": {h: dict(Counter(s["sv_state"] for s in S if s["half"] == h))
                                          for h in ("FIRST", "SECOND")},
                 "first_ok_session": min((s["session_date"] for s in S if s["sv_state"] == "OK"), default=None),
                 "ok_score": _quantiles(sv_ok),
                 "ok_band_counts": dict(Counter(s["sv_band"] for s in S if s["sv_state"] == "OK")),
                 "n_ok_components_counts": dict(Counter(s["sv_n_ok"] for s in S)),
                 # fragility ranks the feed.calendar previous trading day; where that is not the gate
                 # list's previous session (an exchange holiday feed.calendar does not list) every
                 # dated input is missing for it and SV is UNKNOWN (shipped behaviour, reported)
                 "data_through_differs_from_prev_gate_session": sum(
                     1 for s in S if s["sv_data_through"] != s["prev_gate_session"]),
                 "data_through_differs_by_half": {h: sum(1 for s in S if s["half"] == h
                                                         and s["sv_data_through"] != s["prev_gate_session"])
                                                  for h in ("FIRST", "SECOND")},
                 "unknown_and_data_through_differs": sum(1 for s in S if s["sv_state"] != "OK"
                                                         and s["sv_data_through"] != s["prev_gate_session"]),
                 "component_ok_counts_by_half": comp_mix}
    out["session_list_deviations"] = {
        "sessions_with_adhoc_closure_in_window": sum(1 for s in S if s["adhoc_closures_in_window"]),
        "sessions_with_adhoc_closure_in_window_by_half": {
            h: sum(1 for s in S if s["half"] == h and s["adhoc_closures_in_window"]) for h in ("FIRST", "SECOND")},
        "sessions_with_missing_file_day_in_window": sum(1 for s in S if s["missing_file_days_in_window"]),
        "rule": "reported only (pre-registration §2.0): realised trade-date list used as a proxy for the annual "
                "holiday circular"}
    out["ser_untimed_sensitivity"] = {
        "state_counts": dict(Counter(s["ser_untimed_state"] for s in S)),
        "ok_score": _quantiles([s["ser_untimed_score"] for s in S if s["ser_untimed_state"] == "OK"]),
        "rule": "reported only (pre-registration §2.2): every v1 event treated as untimed"}
    out["coverage"] = {"covered_through_offset_counts": dict(Counter(s["cov_covered_through_offset"] for s in S)),
                       "n_uncited_gate_rows_sessions": sum(1 for s in S if s["n_uncited_gate_rows"])}
    out["hold"] = {"state_counts": dict(Counter(s["hold_state"] for s in S))}
    prof: dict = {}
    for pid in sorted({p["profile_id"] for p in P}):
        pp = [p for p in P if p["profile_id"] == pid]
        prof[pid] = {
            "c_cov_counts": dict(Counter(p["c_cov"] for p in pp)),
            "cc_hist_counts": dict(Counter(p["cc_hist"] for p in pp)),
            "gate_window_incomplete": sum(1 for p in pp if not p["gate_window_complete"]),
            "gate13_status_counts": dict(Counter(str(p["gate13_status"]) for p in pp)),
            "comp_state_counts": dict(Counter(p["comp_state"] for p in pp)),
            "comp_band_counts_all_states": dict(Counter(str(p["comp_band"]) for p in pp)),
            "comp_ok_band_counts": dict(Counter(p["comp_band"] for p in pp if p["comp_state"] == "OK")),
            "comp_ok_score": _quantiles([p["comp_score"] for p in pp if p["comp_state"] == "OK"]),
            "comp_rule_counts": dict(Counter(p["comp_rule"] for p in pp)),
            "rule_1b_i": sum(1 for p in pp if p["hold_1b_i_json"] != "null"),
            "rule_1b_ii_marker": sum(1 for p in pp if p["hold_1b_ii_json"] != "null"),
            "incomplete_with_extreme_component": sum(1 for p in pp if p["comp_state"] == "RISK_ASSESSMENT_INCOMPLETE"
                                                     and p["comp_extreme_component_json"] != "null"),
        }
    out["composite"] = prof
    return out


# ── the SQL leakage audit (acceptance (a)/(b)) ────────────────────────────────

LEAKAGE_QUERIES = {
    # v1 events used whose DB row is not visible at the instant
    "v1_events_used_not_visible_at_T": f"""
        SELECT count(*) FROM {TABLE} r, json_each(r.inputs_json, '$.v1_events') j
        JOIN event_calendar_v1 e ON (e.event_type || '|' || e.event_date || '|' || coalesce(e.doc_id, '')) = j.value
        WHERE r.run_key = :k AND (e.known_at IS NULL OR julianday(e.known_at) > julianday(r.instant_utc)
              OR (e.withdrawn_at IS NOT NULL AND julianday(e.withdrawn_at) <= julianday(r.instant_utc)))""",
    # v1 event keys recorded as used with no DB row behind them
    "v1_events_used_without_db_row": f"""
        SELECT count(*) FROM {TABLE} r, json_each(r.inputs_json, '$.v1_events') j
        WHERE r.run_key = :k AND NOT EXISTS (SELECT 1 FROM event_calendar_v1 e WHERE
              (e.event_type || '|' || e.event_date || '|' || coalesce(e.doc_id, '')) = j.value)""",
    # schedule documents a coverage answer rested on, published after the instant
    "schedule_docs_used_after_T": f"""
        SELECT count(*) FROM {TABLE} r, json_each(r.inputs_json, '$.schedule_docs') j
        JOIN event_schedule_doc_v1 d ON d.doc_id = j.value
        WHERE r.run_key = :k AND julianday(d.published_at) > julianday(r.instant_utc)""",
    "schedule_docs_used_without_db_row": f"""
        SELECT count(*) FROM {TABLE} r, json_each(r.inputs_json, '$.schedule_docs') j
        WHERE r.run_key = :k AND NOT EXISTS (SELECT 1 FROM event_schedule_doc_v1 d WHERE d.doc_id = j.value)""",
    # acceptance (a): an event_v2 row first discovered after the date was used
    "event_v2_used_any": f"""
        SELECT count(*) FROM {TABLE} r WHERE r.run_key = :k
        AND (json_extract(r.inputs_json, '$.event_v2_visible') > 0
             OR json_extract(r.audit_json, '$.event_v2_scored_events') > 0)""",
    # structural proof, independent of the code path: no event_v2 revision recorded at or before
    # any reconstructed instant that store.as_of could show (a backfilled head needs a citable
    # known_at <= T; conservative: ANY such revision counts, not only the latest one)
    "event_v2_revisions_visible_by_T": f"""
        SELECT count(*) FROM {TABLE} r JOIN event_revision_v2 v
        ON julianday(v.recorded_at) <= julianday(r.instant_utc)
        LEFT JOIN event_v2 h ON h.event_uid = v.event_uid
        WHERE r.run_key = :k AND NOT (coalesce(h.backfilled, 0) = 1
              AND (v.known_at IS NULL OR julianday(v.known_at) > julianday(r.instant_utc)))""",
    # acceptance (a): no head first discovered after the instant can have been used — none
    # discovered at/before it is eligible either (hindsight heads excepted, as in store.as_of)
    "event_v2_first_discovered_by_T": f"""
        SELECT count(*) FROM {TABLE} r JOIN event_v2 h
        ON julianday(h.first_discovered) <= julianday(r.instant_utc)
        WHERE r.run_key = :k AND NOT (h.backfilled = 1
              AND (h.known_at IS NULL OR julianday(h.known_at) > julianday(r.instant_utc)))""",
    # acceptance (b): hindsight-only rows (backfilled without PIT known_at) — none may be used
    "hindsight_rows_used": f"""
        SELECT count(*) FROM {TABLE} r JOIN event_v2 h
        ON h.backfilled = 1 AND (h.known_at IS NULL OR julianday(h.known_at) > julianday(r.instant_utc))
        WHERE r.run_key = :k AND json_extract(r.inputs_json, '$.event_v2_visible') > 0""",
    "fetch_log_rows_by_T": f"""
        SELECT count(*) FROM {TABLE} r JOIN event_fetch_log_v2 f
        ON julianday(f.fetched_at) <= julianday(r.instant_utc) WHERE r.run_key = :k""",
    "vol_history_rows_dated_ge_D": f"""
        SELECT count(*) FROM {TABLE} r WHERE r.run_key = :k
        AND json_extract(r.inputs_json, '$.sv.vol_last') >= r.session_date""",
    "vix_rows_dated_ge_D": f"""
        SELECT count(*) FROM {TABLE} r WHERE r.run_key = :k
        AND json_extract(r.inputs_json, '$.sv.vix_last') >= r.session_date""",
    "feature_rows_dated_ge_D": f"""
        SELECT count(*) FROM {TABLE} r WHERE r.run_key = :k
        AND json_extract(r.inputs_json, '$.sv.feature_last') >= r.session_date""",
    "har_bars_dated_ge_D": f"""
        SELECT count(*) FROM {TABLE} r WHERE r.run_key = :k
        AND json_extract(r.inputs_json, '$.sv.bars_last') >= r.session_date""",
    "sessions_without_sv_input_record": f"""
        SELECT count(*) FROM {TABLE} r WHERE r.run_key = :k AND json_extract(r.inputs_json, '$.sv') IS NULL""",
    "nonzero_session_audit_counters": f"""
        SELECT count(*) FROM {TABLE} r, json_each(r.audit_json) a WHERE r.run_key = :k AND a.value != 0""",
}
# tables a query needs; a query whose table is absent counts 0 rows by construction
_QUERY_TABLES = {"v1_events_used_not_visible_at_T": "event_calendar_v1",
                 "v1_events_used_without_db_row": "event_calendar_v1",
                 "schedule_docs_used_after_T": "event_schedule_doc_v1",
                 "schedule_docs_used_without_db_row": "event_schedule_doc_v1",
                 "event_v2_revisions_visible_by_T": "event_revision_v2",
                 "event_v2_first_discovered_by_T": "event_v2", "hindsight_rows_used": "event_v2",
                 "fetch_log_rows_by_T": "event_fetch_log_v2"}


def leakage_audit(conn, run_key: str) -> dict:
    """Run every LEAKAGE_QUERIES count for `run_key` on `conn` (a SQLAlchemy
    Connection).  ok = every count is zero.  Also reports (not a failure) how
    many hindsight-only event_v2 rows and NULL-known_at v1 rows exist at all."""
    tables = set(inspect(conn).get_table_names())
    counts = {}
    for name, sql in LEAKAGE_QUERIES.items():
        need = _QUERY_TABLES.get(name)
        if need is not None and need not in tables:
            counts[name] = 0
            continue
        counts[name] = int(conn.execute(text(sql), {"k": run_key}).scalar() or 0)
    n_rows = int(conn.execute(text(f"SELECT count(*) FROM {TABLE} WHERE run_key = :k"), {"k": run_key}).scalar())
    excluded = {
        "event_v2_rows_total": int(conn.execute(text("SELECT count(*) FROM event_v2")).scalar())
        if "event_v2" in tables else 0,
        "event_v2_hindsight_rows_backfilled_without_known_at": int(conn.execute(text(
            "SELECT count(*) FROM event_v2 WHERE backfilled = 1 AND known_at IS NULL")).scalar())
        if "event_v2" in tables else 0,
        "event_calendar_v1_rows_known_at_null": int(conn.execute(text(
            "SELECT count(*) FROM event_calendar_v1 WHERE known_at IS NULL")).scalar())
        if "event_calendar_v1" in tables else 0,
    }
    return {"run_key": run_key, "n_sessions_audited": n_rows, "counts": counts,
            "ok": n_rows > 0 and all(v == 0 for v in counts.values()),
            "excluded_rows_reported": excluded,
            "rule": "every count must be 0 (pre-registration §2.6; spec Stage 6 acceptance (a)/(b))"}


# ── the run ───────────────────────────────────────────────────────────────────

def _insert(conn, table: str, rows: Sequence[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    conn.execute(text(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"),
                 list(rows))


def existing_run(bind, run_key: str) -> Optional[dict]:
    if not inspect(bind).has_table(RUN_TABLE):
        return None
    with bind.connect() as c:
        r = c.execute(text(f"SELECT id, run_key, recorded_at, n_session_rows, n_profile_rows FROM {RUN_TABLE} "
                           "WHERE run_key = :k"), {"k": run_key}).mappings().fetchone()
    return dict(r) if r else None


def run(db_path: str | Path, *, start: dt.date = CCN.SAMPLE_START, end: dt.date = CCN.SAMPLE_END,
        write: bool = True, source: Optional[dict] = None,
        progress: Optional[Callable[[int, int, dt.date], None]] = None) -> dict:
    """Reconstruct every decision session in [start, end] on the DB copy at
    `db_path`.  write=False computes and audits without writing (records are
    returned).  Raises ReconstructionAbort / LeakageAbort with nothing written."""
    CCN.check_prereg_frozen()
    CCN.check_constants_under_test()
    t0 = time.monotonic()
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(p)
    eng = create_engine(f"sqlite:///{p}")
    try:
        with Session(eng) as db:
            pit = PITInputs(db, first_day=start, last_day=end)
            pit.sessions(end + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS))
            holds, holds_meta = hold_rows(db)
            data = data_identity(db, pit, holds_meta, source=source)
            code = code_identity()
            cfg_hash = CCN.scoring_config_hash()
            run_key = sha256_text(canonical({"id": RECONSTRUCTION_ID, "prereg": CCN.PREREG_SHA256,
                                             "config_hash": cfg_hash, "code": code["code_sha256"],
                                             "data": data["data_fingerprint"], "range": [start, end]}))
            prior = existing_run(eng, run_key) if write else None
            if prior is not None:
                return {"status": "ALREADY_RECONSTRUCTED", "run_key": run_key, "rows_written": 0,
                        "profile_rows_written": 0, "existing": prior,
                        "runtime_s": round(time.monotonic() - t0, 2)}
            sessions, specials = decision_sample(pit, start, end)
            if not sessions:
                raise ReconstructionAbort(f"no decision session in {start}..{end} on the gate session list")
            records = []
            for i, D in enumerate(sessions):
                records.append(reconstruct_session(db, pit, D, holds.get(D)))
                if progress is not None:
                    progress(i + 1, len(sessions), D)
            totals = {k: sum(r["audit"][k] for r in records) for k in AUDIT_COUNTERS}
            reported_totals = {k: sum(1 for r in records if r["reported"][k]) for k in REPORTED_COUNTERS}
            bad = {k: v for k, v in totals.items() if v}
            if bad:
                offenders = [r["session"]["session_date"] for r in records if any(r["audit"][k] for k in bad)][:20]
                raise LeakageAbort(f"leakage audit failed (pre-registration §2.6), nothing written: {bad}; "
                                   f"sessions {offenders}")
            db.rollback()
        sample = {"range": [start.isoformat(), end.isoformat()], "n_decision_sessions": len(sessions),
                  "n_by_half": dict(Counter(half_of(d) for d in sessions)),
                  "split": {"first_half_through": "2023-12-31", "second_half_from": CCN.SECOND_HALF_FROM.isoformat()},
                  "excluded_special_sessions": specials, "n_excluded_special_sessions": len(specials),
                  "n_without_s7_row": sum(1 for d in sessions if d not in holds),
                  "n_sessions_with_reported_counter": reported_totals,
                  "sessions_without_s7_row": [d.isoformat() for d in sessions if d not in holds]}
        summary = summarise(records)
        runtime = round(time.monotonic() - t0, 2)
        out = {"status": "DRY_RUN" if not write else "WRITTEN", "run_key": run_key, "sample": sample,
               "summary": summary, "audit_totals": totals, "data": data, "code": code, "config_hash": cfg_hash,
               "records": records}
        if not write:
            out.update(rows_written=0, profile_rows_written=0, runtime_s=runtime)
            return out
        ensure_tables(eng)
        common = {"run_key": run_key, "code_sha256": code["code_sha256"], "prereg_sha256": CCN.PREREG_SHA256,
                  "config_hash": cfg_hash}
        srows = [{"reconstruction_id": RECONSTRUCTION_ID, **common, **r["session"]} for r in records]
        prows = [{"run_key": run_key, **p} for r in records for p in r["profiles"]]
        with eng.begin() as conn:
            _insert(conn, TABLE, srows)
            _insert(conn, PROFILE_TABLE, prows)
            audit = leakage_audit(conn, run_key)
            if not audit["ok"]:
                raise LeakageAbort(f"SQL leakage audit failed, transaction rolled back: {audit['counts']}")
            runtime = round(time.monotonic() - t0, 2)
            _insert(conn, RUN_TABLE, [{
                "run_key": run_key, "reconstruction_id": RECONSTRUCTION_ID,
                "recorded_at": dt.datetime.now(UTC).isoformat(timespec="seconds"),
                "prereg_path": CCN.PREREG_RELPATH, "prereg_sha256": CCN.PREREG_SHA256, "config_hash": cfg_hash,
                "config_json": canonical(CCN.scoring_config()), "code_sha256": code["code_sha256"],
                "code_json": canonical(code), "data_fingerprint": data["data_fingerprint"],
                "data_json": canonical(data), "sample_json": canonical(sample), "audit_json": canonical(totals),
                "leakage_audit_json": canonical(audit), "summary_json": canonical(summary),
                "n_session_rows": len(srows), "n_profile_rows": len(prows), "runtime_s": runtime}])
        out.update(rows_written=len(srows), profile_rows_written=len(prows), leakage_audit=audit, runtime_s=runtime)
        return out
    finally:
        eng.dispose()


__all__ = ["RECONSTRUCTION_ID", "RUN_TABLE", "TABLE", "PROFILE_TABLE", "AUDIT_COUNTERS", "REPORTED_COUNTERS",
           "UNIQUE_KEYS", "TRIGGERS", "CODE_FILES", "AuditedCalendar",
           "PITInputs", "ReconstructionAbort", "LeakageAbort", "reconstruct_session", "decision_sample",
           "hold_rows", "holding_override", "score_view", "summarise", "leakage_audit", "ensure_tables",
           "existing_run", "run", "code_identity", "LEAKAGE_QUERIES"]
