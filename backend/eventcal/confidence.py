"""
eventcal/confidence.py — Calendar Confidence (CC, 0–100), Stage 4 v0 (PROVISIONAL).

EVENT_RISK_SCORING_METHODOLOGY.md §8, exactly:

    CC = 55·C_cov + 15·C_fresh + 15·C_health + 10·C_status + 5·C_cite

* C_cov ∈ {0,1} — the GATE's answer, never re-derived: 1 iff
  `covered_through_offset` (service.coverage → EventCalendar.window(), the
  test-pinned PIT core) is ≥ the profile's event window N at the 15:00 IST
  decision instant.  Binary on purpose (A5+I5, fail-closed).
* C_fresh ∈ [0,1] — 1 at median "last checked" age ≤ 7 days, linear to 0 at
  35 days.  The "last checked" instant of an event is
  max(latest event_revision_v2.recorded_at visible at T — every fetch that
  changed the event and every `verify` revision writes one —, the latest LIVE
  `unchanged` fetch of its source at or before T — an unchanged fetch proves
  the source still asserts it).  `last_verified` itself is stamped only by a
  verify revision, so it is covered by the first term PIT-correctly.  Rows
  that exist only in the gate's event_calendar_v1 have no last-checked clock
  yet (Stage 5 adds the column): they are excluded from the median and
  counted.  When no in-horizon event carries a clock (none at all, or only
  gate-only rows) the median is taken over the enabled non-manual sources'
  latest live successful fetch at or before T (the sources a verified
  ABSENCE rests on).  Nothing at all on record → 0 with state
  UNKNOWN (the conservative direction for a confidence: never assumed fresh).
* C_health ∈ [0,1] — fraction of enabled, non-manual sources in feed-health
  OK (STALE = 0.5; BLOCKED / PARSE_FAILED / NEVER_FETCHED / REPLAY_ONLY = 0 —
  a replay or a never-attempted fetch is not a live verification), minus 0.25
  if any horizon warning is active (gate `covers_to` or a source schedule
  horizon within 15 sessions), floored at 0.  Manual sources have no fetch by
  design and are not in the denominator.  Health comes from
  service.feed_health (the /api/calendar/health payload) evaluated at the
  decision instant with `pit=True`: only fetch-log rows with fetched_at <= T
  are read, so a fetch logged after T never changes T's C_health.
* C_status ∈ [0,1] — weight-weighted fraction of in-horizon events that are
  CONFIRMED/REVISED.  The weight is the status-FREE part of the scoring
  weight, B(type)·d(k) (the status factor itself would double-penalise).
  No in-horizon event → 1.0 (vacuous: nothing unconfirmed), stated.
* C_cite ∈ [0,1] — fraction of in-horizon events with a non-NULL citable
  known_at; the gate's known_at-NULL v1 rows dated inside the horizon (PIT-
  invisible to the gate and to SER) are added to the denominator as uncited —
  a flagged gap, never silently absent (data-quality §7.7).  No event → 1.0
  (vacuous), stated.

Bands are attached by scoring.py (one band table for every indicator); CC is
a confidence, so a LOW band here means LOW CONFIDENCE.  CC < 70 or C_cov = 0
makes the composite RISK_ASSESSMENT_INCOMPLETE (scoring.composite rule 1).
"""
from __future__ import annotations

import datetime as dt
import statistics
from typing import Iterable, Optional, Sequence

# ── PROVISIONAL constants (methodology §8) ────────────────────────────────────
WEIGHTS = {"C_cov": 55.0, "C_fresh": 15.0, "C_health": 15.0, "C_status": 10.0, "C_cite": 5.0}
CC_MIN = 70.0                                   # composite rule 1 threshold
FRESH_FULL_DAYS = 7.0
FRESH_ZERO_DAYS = 35.0
HEALTH_VALUE = {"OK": 1.0, "STALE": 0.5, "BLOCKED": 0.0, "PARSE_FAILED": 0.0,
                "NEVER_FETCHED": 0.0, "REPLAY_ONLY": 0.0}
HORIZON_WARNING_PENALTY = 0.25
CONFIRMED_STATUSES = ("CONFIRMED", "REVISED")
GREEN_CC_MIN = 85.0                             # LOW renders green only at HIGH CONFIDENCE (scoring._green_blockers)

# source_id -> the event types its fetcher produces (pinned against the fetcher
# modules by tests/test_eventcal_review_fixes.py).  A source that feeds a
# gate-required type and is not OK blocks a green LOW; one that does not (BoE /
# BoJ / ECB, BEA) only lowers C_health.  A source missing here is assumed to
# feed a gate-required type (fail-closed).
SOURCE_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "BEA_JSON": ("US_GDP", "US_PCE"),
    "BLS_SCHEDULE": ("US_CPI", "US_NFP"),
    "FED_FOMC": ("US_FOMC",),
    "MOSPI_ARC": ("IN_CPI", "IN_IIP", "IN_GDP"),
    "RBI_MPC_SCHEDULE": ("RBI_MPC",),
    "RBI_PRESS_RSS": ("RBI_MPC",),             # the MPC decision confirmation channel
    "ECB_GC_CALENDAR": ("ECB_GC",),
    "BOE_MPC_DATES": ("BOE_MPC",),
    "BOJ_MPM_SCHEDULE": ("BOJ_MPM",),
}


def _clip01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


# ── components (pure) ─────────────────────────────────────────────────────────

def c_cov(covered_through_offset: Optional[int], window: int, *, reason: str = "",
          uncovered: Optional[dict] = None) -> dict:
    """1 iff the gate's covered_through_offset reaches the profile window."""
    ok = covered_through_offset is not None and covered_through_offset >= window
    return {"value": 1.0 if ok else 0.0, "state": "OK",
            "covered_through_offset": covered_through_offset, "window_sessions": window,
            "gate_reason": reason, "uncovered": dict(uncovered or {}),
            "why": (f"gate coverage complete through offset {covered_through_offset} >= window {window}"
                    if ok else
                    f"gate coverage complete only through offset {covered_through_offset}; "
                    f"window needs 0..{window}")}


def fresh_value(age_days: float) -> float:
    """1 at ≤ 7 days, linear to 0 at 35 days."""
    if age_days <= FRESH_FULL_DAYS:
        return 1.0
    if age_days >= FRESH_ZERO_DAYS:
        return 0.0
    return (FRESH_ZERO_DAYS - age_days) / (FRESH_ZERO_DAYS - FRESH_FULL_DAYS)


def c_fresh(event_ages_days: Sequence[float], *, n_without_clock: int = 0,
            source_ages_days: Sequence[float] = ()) -> dict:
    """Median last-checked age → value.  Event ages first; source fetch ages
    only when no in-horizon event carries a clock."""
    if event_ages_days:
        med = statistics.median(event_ages_days)
        basis = f"median last-checked age of {len(event_ages_days)} in-horizon event(s)"
    elif source_ages_days:
        med = statistics.median(source_ages_days)
        basis = (f"no in-horizon event carries a last-checked clock: median age of the latest live "
                 f"successful fetch of {len(source_ages_days)} enabled source(s)")
    else:
        return {"value": 0.0, "state": "UNKNOWN", "median_age_days": None,
                "n_events_without_clock": n_without_clock,
                "why": "no last-checked instant on record for any in-horizon event or enabled source "
                       "(never assumed fresh)"}
    v = fresh_value(med)
    return {"value": v, "state": "OK", "median_age_days": round(med, 3),
            "n_events_without_clock": n_without_clock,
            "why": f"{basis} = {med:.2f} days -> {v:.3f} (1 at <= 7 d, 0 at >= 35 d)"
                   + (f"; {n_without_clock} gate-only event(s) have no last-checked clock yet (Stage 5)"
                      if n_without_clock else "")}


def c_health(health: Optional[dict]) -> dict:
    """From the /api/calendar/health payload (service.feed_health)."""
    if not health:
        return {"value": 0.0, "state": "UNKNOWN", "why": "feed health unavailable"}
    rows = [s for s in health.get("sources", [])
            if s.get("enabled") and s.get("registered", True) and s.get("feed_type") != "manual"]
    if not rows:
        return {"value": 0.0, "state": "UNKNOWN", "sources": [],
                "why": "no enabled non-manual source registered: no feed health on record"}
    per = [{"source_id": s["source_id"], "state": s.get("state"),
            "value": HEALTH_VALUE.get(s.get("state"), 0.0),
            "event_types": list(SOURCE_EVENT_TYPES.get(s["source_id"], ())) or None} for s in rows]
    frac = sum(p["value"] for p in per) / len(per)
    warns = list(health.get("horizon_warnings") or []) + list(health.get("source_horizon_warnings") or [])
    v = max(0.0, frac - (HORIZON_WARNING_PENALTY if warns else 0.0))
    return {"value": v, "state": "OK", "fraction_ok": round(frac, 4), "sources": per,
            "horizon_warnings": warns,
            "why": f"{sum(1 for p in per if p['state'] == 'OK')}/{len(per)} enabled source(s) OK "
                   f"(STALE counts 0.5) = {frac:.3f}"
                   + (f"; -{HORIZON_WARNING_PENALTY} for {len(warns)} active horizon warning(s)" if warns else "")}


def gate_feed_not_ok(health_component: dict, required: Iterable[str], health: Optional[dict] = None) -> list[dict]:
    """The C_health sources not OK that feed a gate-required event type (or
    whose types are unknown: fail-closed) — each blocks a green LOW.  So does a
    disabled or UNREGISTERED row of health['sources'] (outside C_health) whose
    SOURCE_EVENT_TYPES feed a gate-required type (fail-closed)."""
    req = set(required)
    out = []
    for s in (health or {}).get("sources") or []:
        unreg = s.get("registered") is False or s.get("state") == "UNREGISTERED"
        if not unreg and s.get("enabled"):
            continue
        hit = req & set(SOURCE_EVENT_TYPES.get(s.get("source_id"), ()))
        if hit:
            out.append({"source_id": s["source_id"], "state": "UNREGISTERED" if unreg else "DISABLED",
                        "event_types": sorted(hit),
                        "why": "feeds a gate-required event type but is "
                               + ("not in the source register" if unreg else "disabled")})
    for p in health_component.get("sources") or []:
        if p.get("state") == "OK":
            continue
        types = SOURCE_EVENT_TYPES.get(p["source_id"])
        if types is None:
            out.append({"source_id": p["source_id"], "state": p.get("state"), "event_types": None,
                        "why": "event types unknown (not in SOURCE_EVENT_TYPES): assumed gate-feeding"})
        elif req & set(types):
            out.append({"source_id": p["source_id"], "state": p.get("state"),
                        "event_types": sorted(req & set(types)), "why": "feeds a gate-required event type"})
    return out


def c_status(items: Iterable[tuple[float, str]]) -> dict:
    """items: (status-free weight B·d(k), status) per in-horizon event."""
    items = [(float(w), s) for w, s in items if w is not None and w > 0]
    tot = sum(w for w, _ in items)
    if tot <= 0:
        return {"value": 1.0, "state": "OK", "n_events": 0,
                "why": "no weighted in-horizon event: nothing unconfirmed (vacuous 1.0)"}
    conf = sum(w for w, s in items if s in CONFIRMED_STATUSES)
    v = conf / tot
    return {"value": v, "state": "OK", "n_events": len(items),
            "n_confirmed": sum(1 for _, s in items if s in CONFIRMED_STATUSES),
            "why": f"CONFIRMED/REVISED share of in-horizon weight B*d(k) = {conf:.3f}/{tot:.3f} = {v:.3f}"}


def c_cite(n_cited: int, n_scored: int, n_uncited_gate_rows: int = 0) -> dict:
    n = n_scored + n_uncited_gate_rows
    if n == 0:
        return {"value": 1.0, "state": "OK", "n_events": 0,
                "why": "no in-horizon event: nothing uncited (vacuous 1.0)"}
    v = n_cited / n
    return {"value": v, "state": "OK", "n_events": n, "n_cited": n_cited,
            "n_uncited_gate_rows": n_uncited_gate_rows,
            "why": f"{n_cited}/{n} in-horizon event(s) carry a citable known_at"
                   + (f" ({n_uncited_gate_rows} known_at-NULL gate row(s) counted as uncited gaps)"
                      if n_uncited_gate_rows else "")}


def combine(components: dict) -> dict:
    """CC = Σ weight·component (methodology §8), with the breakdown."""
    parts = {k: round(WEIGHTS[k] * components[k]["value"], 4) for k in WEIGHTS}
    score = sum(parts.values())
    return {"score": round(score, 2), "score_raw": score, "state": "OK", "label": "PROVISIONAL",
            "formula": "CC = 55*C_cov + 15*C_fresh + 15*C_health + 10*C_status + 5*C_cite",
            "points": parts, "components": components, "threshold": CC_MIN,
            "sufficient": components["C_cov"]["value"] == 1.0 and score >= CC_MIN}


# ── DB-facing helpers ─────────────────────────────────────────────────────────

def _parse(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts)
    return t if t.tzinfo is not None else t.replace(tzinfo=dt.timezone.utc)


def live_fetch_instants(db, T: dt.datetime) -> tuple[dict, dict]:
    """Per source_id: (latest live 'unchanged' fetch <= T, latest live
    'ok'/'unchanged' fetch <= T).  Offline-fixture replays are never live."""
    from sqlalchemy import select
    from .models import EventFetchLogV2
    rows = db.execute(select(EventFetchLogV2.source_id, EventFetchLogV2.fetched_at, EventFetchLogV2.outcome,
                             EventFetchLogV2.url)
                      .where(EventFetchLogV2.outcome.in_(("ok", "unchanged")))).all()
    return live_fetch_instants_from(rows, T)


def live_fetch_instants_from(rows, T: dt.datetime) -> tuple[dict, dict]:
    """live_fetch_instants over pre-read (source_id, fetched_at, outcome, url)
    rows (any outcome; non-successes are skipped) — one fetch-log read serves
    every T of a /risk/range request."""
    from .service import REPLAY_URL_PREFIX
    unchanged: dict[str, dt.datetime] = {}
    success: dict[str, dt.datetime] = {}
    for sid, fetched_at, outcome, url in rows:
        if outcome not in ("ok", "unchanged"):
            continue
        if url and url.startswith(REPLAY_URL_PREFIX):
            continue
        t = _parse(fetched_at)
        if t is None or t > T:
            continue
        if t > success.get(sid, dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
            success[sid] = t
        if outcome == "unchanged" and t > unchanged.get(sid, dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
            unchanged[sid] = t
    return unchanged, success


def source_fetch_ages(health: Optional[dict], success: dict, T: dt.datetime) -> list[float]:
    """Ages (days, at T) of the latest live success of each enabled non-manual source."""
    if not health:
        return []
    out = []
    for s in health.get("sources", []):
        if not s.get("enabled") or s.get("feed_type") == "manual":
            continue
        t = success.get(s["source_id"])
        if t is not None:
            out.append((T - t).total_seconds() / 86400.0)
    return out


def health_is_pit(db, T: dt.datetime) -> bool:
    """False when the fetch log holds rows after T (feed_health reads the log
    as it stands, so a past decision's health is then the CURRENT state)."""
    from sqlalchemy import func, select
    from .models import EventFetchLogV2
    last = db.execute(select(func.max(EventFetchLogV2.fetched_at))).scalar_one_or_none()
    t = _parse(last)
    return t is None or t <= T


__all__ = ["WEIGHTS", "CC_MIN", "GREEN_CC_MIN", "SOURCE_EVENT_TYPES", "gate_feed_not_ok",
           "HEALTH_VALUE", "CONFIRMED_STATUSES", "c_cov", "c_fresh", "fresh_value",
           "c_health", "c_status", "c_cite", "combine", "live_fetch_instants", "live_fetch_instants_from",
           "source_fetch_ages",
           "health_is_pit"]
