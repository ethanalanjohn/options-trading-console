# CALENDAR & EVENT RISK — Module Specification (Stage 1)

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

Original status: DESIGN — Stage 1 deliverable, 2026-11-13. The design text below is kept
as written; "As built" notes mark where the implementation differs. Stage 6 results:
`HISTORICAL_EVENT_VALIDATION.md`.
Scope: IronDesk CALENDAR & EVENT RISK module. Companion documents:
`EVENT_SOURCE_REGISTER.md`, `EVENT_RISK_SCORING_METHODOLOGY.md`, `CALENDAR_DATA_QUALITY.md`.

Binding constraints carried from the product spec (restated so no later stage drops them):

1. Four separate indicators — **Scheduled Event Risk** (0–100), **Surprise Vulnerability**
   (0–100), **Tail Risk** (existing forecast engine ONLY), **Calendar Confidence** (0–100) —
   plus a strategy-specific composite that never hides a critical component and outputs
   **RISK ASSESSMENT INCOMPLETE** when Calendar Confidence is insufficient.
2. **UNKNOWN is a distinct display state, never rendered as LOW/green.**
3. Heuristic scores carry a **PROVISIONAL** label until the Stage 6 calibration passes.
4. Diminishing returns when combining events; no double counting of related announcements.
5. Full point-in-time provenance per event: `first_discovered`, `last_verified`, revision
   history, announcement-time vs event-time. Hindsight-only data is flagged and excluded
   from historical trade eligibility.
6. Per-profile event exclusion windows are reused **unchanged**: RELAXED_P1 = 1,
   BALANCED_P1 = 2, STRICT_P1 = 3 sessions (`iron_condor_v1.toml`,
   `event_window_sessions`). The live locked rule config is **version 4 (15:00 IST
   decision)**, not the old 10:00.
7. All S7 probability/EV models are currently **REJECTED** in `forecast_model_registry`;
   Tail Risk displays must show Research-only / Unavailable honestly, never a number
   presented as a forecast.
8. Timestamps stored UTC; displayed IST plus origin timezone. Overnight events map to the
   next NSE session (existing `EventCalendar.event_session` rule: first session whose
   15:30 IST close ≥ event instant). Multi-day meetings distinguish meeting dates from
   decision publication.

---

## 1. Position in the existing architecture

```
                 ┌─ Tier-1 feeds (BEA JSON, BLS, Fed, MoSPI, RBI, ECB/BoE/BoJ) ─┐
                 │                 + manual entry (Budget, OPEC, elections…)    │
                 ▼                                                              │
  backend/eventcal/  (NEW ingestion layer)                                      │
    sources/*.py  → normalize.py → store.py  ── writes ──► event_v2 (+head)     │
                                             └─ append ──► event_revision_v2    │
                                             └─ logs ────► event_fetch_log_v2   │
                                             └─ registry ► event_source_v2     ─┘
                 │
                 │  export.py  (deterministic projection, cited rows only)
                 ▼
  event_calendar_v1 / event_schedule_doc_v1   ← UNCHANGED storage of the gate
                 │
                 ▼
  backend/rules/events.py  EventCalendar.window()/covered()   ← REUSED AS-IS
                 │
                 ▼
  Gate 13 event_risk (evaluate.py:1210-1231)                  ← UNTOUCHED
```

Design rule: **the gate path is never rewired.** `backend/rules/events.py`
(`EventCalendar`, `window()`, `covered()`, `event_session`, `known_by`) is the PIT core,
test-pinned by `tests/test_s4_gates.py`, `test_event_sources.py`,
`test_d2_indian_events.py`, and stays the single arbiter of event windows and coverage.
The new module is an ingestion + scoring + display layer around it. The seven
gate-required types (RBI_MPC, IN_CPI, UNION_BUDGET, US_FOMC, US_CPI, US_NFP,
IN_ELECTION_RESULT) continue to reach the gate only through the existing cited-source
discipline: `event_v2` rows of those types are **exported** into
`event_calendar_seed.toml`-equivalent batches and applied via `events.seed_tables()`
semantics, so the gate's provenance (`cal_source` fingerprint) keeps working unchanged.
Non-gate types (ECB, BoE, BoJ, BEA GDP/PCE, WPI, earnings, OPEC, GST, reconstitution)
live only in `event_v2` and feed the display/score, never the gate, until a future
pre-registered rule change promotes one.

*As built:* the `export.py` projection was **not built**. No code writes
`event_calendar_v1` except `rules.events.seed_tables` from the cited
`event_calendar_seed.toml`, so `event_v2` rows never reach gate 13. `event_v2` feeds the
display and scores only.

### Reused as-is (from the audit)

| Need | Reused component |
|---|---|
| Event windows / session mapping / PIT coverage | `backend/rules/events.py` (`EventCalendar.window`, `covered`, `event_session`, `known_by`) |
| Gate storage + taxonomy | `event_calendar_v1`, `event_schedule_doc_v1`, `events.toml`, `event_calendar_seed.toml`, `research/event_sources/build_seed.py` |
| Sessions, expiries, DTE | `backend/feed/calendar.py` (`is_trading_day`, `upcoming_weekly_expiries`, `upcoming_monthly_expiries`, `dte_effective`, `resolve_expiry`) |
| Forecast authorisation (what may be labelled Validated) | `backend/forecast/registry.py` (`authorise_point_forecast`, `latest_matching`, statuses) |
| Fragility / Surprise-Vulnerability inputs | `india_vix_daily`, `daily_ohlc`, `feature_snapshot` (iv_rank, iv_percentile, vrp_z, ts_slope, rr_25_z…), `s7_structure_sample`; functions `yang_zhang`, `HARForecaster.forecast`, `_atm_iv`, `_find_25d_ivs`, `check_strategy_liquidity`, `classify_regime`. *As built:* SV percentiles read `vol_feature_history` only; `feature_snapshot` is read only for `regime` (`fragility.py`; `MARKET_FRAGILITY_METHODOLOGY.md`) |
| NSE fetcher (Akamai cookie session) | existing option-chain fetcher in `backend/feed/nse_scrape.py` — reused later for `holiday-master` / board-meetings, never re-implemented |

### Extended additively

* `event_calendar_v1` / `event_schedule_doc_v1`: nullable columns `first_discovered`,
  `last_verified`; append-only SQLite triggers mirroring
  `trg_fmr_no_update` / `trg_fmr_no_delete` on `forecast_model_registry` (corrections
  enter as withdrawal + new row, now mechanically enforced).
  *As built (Stage 5):* the stamp columns are `last_verified` and `seed_batch_id`;
  `first_discovered` was **not** added (`rules/events.V1_STAMP_COLUMNS`).
* Seed pipeline: verification pass that stamps `last_verified` and warns when any
  `covers_to` horizon falls inside the next N sessions (US_CPI coverage ends 2026-12-10,
  US_FOMC 2026-12-31 — today this expires silently).
  *As built:* coverage was extended to US_CPI → 2027-12-10 and US_FOMC → 2027-12-31
  (`51a5480`), and the horizon watch exists (`eventcal_horizon_watch`, daily 07:35 IST).
* `experiment.py` `cal_source` provenance: extended with the seed-batch id that inserted
  each row group.
  *As built:* deliberately **not** done, because it would change an existing provenance
  field. The link runs the other way: `seed_verify.batches_for_fingerprint` resolves an
  experiment's recorded calendar fingerprint to its seed batch(es)
  (`backend/eventcal/seed_verify.py` docstring).
* `/api/calendar/upcoming` and the in-flight G Trading Calendar tab: absorbed (§4, §5).

### Built new

* `backend/eventcal/` ingestion package, `event_v2` family tables (§6 DDL).
* Scoring engine (`backend/eventcal/scoring.py`) — see `EVENT_RISK_SCORING_METHODOLOGY.md`.
* `event_outcome_v2` actuals table (announcement timestamp + released value) for Stage 6
  surprise measurement — nothing like it exists today.
* APScheduler jobs `eventcal_refresh`, `eventcal_verify`, `eventcal_horizon_watch`
  (none of the current `_build_scheduler` jobs touches event tables).
* Frontend Calendar page loader (`loadCalendar()`), one tab, two panes.

### Explicitly NOT built

* No new event store for the gate, no new session calendar, no new RV/IV layer.
* No display of stress-transition / short-strike-touch / net-EV numbers as forecasts
  (all REJECTED in the registry; the honest taxonomy is the registry status).
* The legacy `event_calendar` table (weight-based, 0 rows) is **never repopulated**; the
  dead `features.py:_event_flag` → `regime.py` R6 path is retired or repointed at
  `event_calendar_v1` in Stage 7 as its own decision — repopulating the legacy table
  would inject non-PIT data straight into `feature_snapshot.event_flag`.

---

## 2. New backend package layout

```
backend/eventcal/
    __init__.py
    models.py        # SQLAlchemy models: EventV2, EventRevisionV2, EventSourceV2,
                     # EventFetchLogV2, EventOutcomeV2 (Stage 6) — style of db/models.py
    store.py         # insert/revise/head-maintenance; ALL writes go through here so the
                     # revision invariants hold (one transaction: revision append + head update)
    normalize.py     # source-agnostic normal form: tz → UTC, status mapping,
                     # multi-day meeting → (meeting_start, meeting_end, decision_ts)
    dedup.py         # cluster keys + related-event rules (see scoring doc §5)
    sources/
        base.py      # Fetcher protocol: fetch() -> list[RawEvent], declared cadence,
                     # identified User-Agent policy hook, parse-failure => raise (never
                     # silently empty)
        bea.py bls.py fomc.py mospi.py rbi.py ecb.py boe.py boj.py
        manual.py    # manual-entry writer used by the admin route / CLI
    export.py        # projection of gate-type rows into seed-batch form →
                     # events.seed_tables() (insert-only, idempotent, cited only)
                     # [as built: NOT built — see the §1 as-built note]
    verify.py        # re-fetch & compare pass; stamps last_verified; emits conflicts
    health.py        # per-source feed-health state machine (data-quality doc §5)
    scoring.py       # the four indicators + composite (methodology doc)
    confidence.py    # Calendar Confidence components
    service.py       # read API used by routes: upcoming sessions × events × windows
scripts/
    eventcal_backfill.py   # Stage 6 PIT reconstruction driver
tests/
    test_eventcal_store.py test_eventcal_sources.py test_eventcal_scoring.py
    test_eventcal_api.py   test_eventcal_pit.py
```

Conventions matched: SQLAlchemy 2.x `Mapped`/`mapped_column` declarative style with ISO
string timestamps (`String(40)`, UTC) exactly as `backend/rules/events.py` and
`backend/db/models.py`; append-only enforcement via SQLite `BEFORE UPDATE/DELETE`
triggers raising ABORT, mirroring `forecast_model_registry`.

---

## 3. API endpoints (all under the existing-namespace plan: `/api/calendar/*`)

New route module `backend/api/routes/calendar.py` (there is none today; the route list is
backtest, candidates, chain, …, rules). The in-flight G tab's `/api/calendar/upcoming`
is absorbed into this module unchanged in shape, then enriched.

| Endpoint | Method | Payload (summary) |
|---|---|---|
| `/api/calendar/upcoming` | GET | G tab's expiry ladder + DTE eligibility (from `backend/feed/calendar.py`), **enriched** with `event_hits`: per upcoming session, the known events mapping to it via `EventCalendar.window()` and per-profile offset flags (windows 1/2/3) |
| `/api/calendar/events` | GET | query: `from`, `to`, `types`, `status`; returns `event_v2` head rows with lifecycle status, provenance (`first_discovered`, `last_verified`, revision count), times in UTC + IST + origin tz, session mapping, provisional/confirmed flag |
| `/api/calendar/events/{event_uid}/revisions` | GET | full revision chain for one event (audit view) |
| `/api/calendar/coverage` | GET | per required type: PIT coverage through session offsets 0..3 for the **15:00 IST decision instant**, `covers_to` horizons, days until each horizon expires — exactly the gate's `covered()` math, same numbers as `event_calendar_covered_through_offset` |
| `/api/calendar/risk` | GET | query: `date` (default today), `profile`; the four indicators + composite + display states (`PROVISIONAL`/`VALIDATED`/`RESEARCH_ONLY`/`UNAVAILABLE`/`UNKNOWN`/`RISK ASSESSMENT INCOMPLETE`) with full component breakdown — never a bare number |
| `/api/calendar/health` | GET | per-source feed health, last fetch, last success, horizon warnings, open conflicts |
| `/api/calendar/manual` | POST | manual event entry/correction (admin): requires `entered_by`, `basis_url`, note; writes a revision, never edits in place |

Rules: every scored response carries its state enum alongside any number; a missing input
yields state `UNKNOWN` with reason text, never `0`/`LOW`. `/api/calendar/risk` returns
HTTP 200 with `"composite": {"state": "RISK_ASSESSMENT_INCOMPLETE", ...}` when Calendar
Confidence is insufficient — the frontend renders exactly that string.

---

## 4. Frontend

`frontend/index.html` single-file structure (tab bar lines 238–246, index-coupled
`switchTab` names array at line 942). Plan — **absorb, don't duplicate**:

* ONE new tab: `Calendar` (`page-calendar`), coordinated with the in-flight G Trading
  Calendar branch so exactly one entry is appended to the tab bar and to the
  `switchTab` names array (three coordinated edits total: tab div, page div, array +
  `loadCalendar()` loader).
* `page-calendar` has two panes:
  * **(a) Trading mechanics** — the G tab's expiry ladder / DTE eligibility view,
    unchanged, backed by `/api/calendar/upcoming`.
  * **(b) EVENT RISK** — per-session event strip for the next ~10 sessions with
    per-profile window shading (1/2/3), the four indicator tiles + composite banner,
    coverage/horizon status, feed health, and the provenance drawer (revisions) per event.
* Display states are visually distinct tokens: UNKNOWN (grey, labelled), PROVISIONAL
  (amber badge on the score), RESEARCH_ONLY / UNAVAILABLE (no number for Tail Risk;
  text "evaluated and rejected — see registry" where applicable), RISK ASSESSMENT
  INCOMPLETE (full-width banner replacing the composite). Green/LOW is only reachable
  when every required input is present and CONFIRMED-grade.
* All times displayed IST + origin timezone (e.g. "FOMC 00:30 IST (14:00 ET) → hits
  next session"), stored UTC.

---

## 5. Absorbing the G Trading Calendar work

The scratch-tree G tab adds: tab + `page-calendar` + `/api/calendar/upcoming` on
`backend/feed/calendar.py`. Integration contract:

1. The G tab's endpoint moves into `backend/api/routes/calendar.py` verbatim; its
   response shape is preserved and extended with an optional `event_hits` key (additive,
   so the G frontend code keeps working before pane (b) ships).
2. Only one `switchTab` names-array entry is added across both efforts; whichever lands
   second rebases onto the existing `page-calendar` div and adds its pane inside it.
3. `loadCalendar()` makes two fetches (`/upcoming`, `/risk`) and renders panes
   independently, so a scoring failure never blanks the expiry ladder.

---

## 6. SQL data model (DDL sketch)

Style: SQLAlchemy 2.x per `backend/db/models.py` / `backend/rules/events.py` — integer
autoincrement PKs, ISO-string UTC timestamps in `String(40)`, `String(10)` local dates,
`UniqueConstraint`/`Index` in `__table_args__`. Append-only via SQLite triggers as on
`forecast_model_registry`.

```python
# backend/eventcal/models.py
class EventSourceV2(Base):
    """Register row per source (see EVENT_SOURCE_REGISTER.md)."""
    __tablename__ = "event_source_v2"
    __table_args__ = (UniqueConstraint("source_id", name="uq_event_source_v2"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)   # e.g. "BEA_JSON"
    name: Mapped[str] = mapped_column(Text, nullable=False)
    tier: Mapped[int] = mapped_column(Integer, nullable=False)           # 1|2|3|4
    country: Mapped[str] = mapped_column(String(20), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    feed_type: Mapped[str] = mapped_column(String(20), nullable=False)   # json|ics|html|pdf|rss|manual
    access_policy: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_cadence: Mapped[str] = mapped_column(String(40), nullable=False)  # "daily"|"weekly"|"quarterly"|"manual"
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    verified_at: Mapped[Optional[str]] = mapped_column(String(40))       # register verification date
    notes: Mapped[Optional[str]] = mapped_column(Text)

class EventV2(Base):
    """HEAD row: current best view of one real-world event. Maintained ONLY by
    store.py in the same transaction as its revision append; the revision table is
    the source of truth and the head is a projection of the latest revision."""
    __tablename__ = "event_v2"
    __table_args__ = (
        UniqueConstraint("event_uid", name="uq_event_v2_uid"),
        Index("ix_event_v2_type_date", "event_type", "event_date"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(80), nullable=False)   # "<type>:<date>:<seq>"
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)  # taxonomy (scoring doc §2)
    cluster_key: Mapped[Optional[str]] = mapped_column(String(80))       # dedup/related-event group
    event_date: Mapped[str] = mapped_column(String(10), nullable=False)  # local date of impact
    event_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))      # scheduled instant; NULL = untimed
    origin_tz: Mapped[Optional[str]] = mapped_column(String(40))         # "America/New_York" etc.
    meeting_start: Mapped[Optional[str]] = mapped_column(String(10))     # multi-day meetings:
    meeting_end: Mapped[Optional[str]] = mapped_column(String(10))       #   dates of the meeting itself
    decision_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))   #   publication of the decision
    status: Mapped[str] = mapped_column(String(12), nullable=False)      # TBA|ESTIMATED|PROVISIONAL|CONFIRMED|REVISED|CANCELLED|COMPLETED
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)   # FK-by-convention → event_source_v2.source_id
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_doc_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    first_discovered: Mapped[str] = mapped_column(String(40), nullable=False)  # when WE first stored it (UTC)
    known_at: Mapped[Optional[str]] = mapped_column(String(40))          # citable PIT basis (doc published_at); NULL = not citable
    known_at_basis: Mapped[Optional[str]] = mapped_column(Text)
    last_verified: Mapped[Optional[str]] = mapped_column(String(40))     # last re-check against the live source
    backfilled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # backfilled=1 → entered from ex-post records: EXCLUDED from historical
    # eligibility except where known_at proves PIT knowledge (spec constraint 5)
    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    gate_exported: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # gate_exported=1 → a seed batch carried this row into event_calendar_v1

class EventRevisionV2(Base):
    """APPEND-ONLY full history: one row per assertion ever made about an event,
    including the first. PIT reconstruction = latest revision with
    recorded_at <= decision instant. Protected by trg_erv2_no_update/no_delete."""
    __tablename__ = "event_revision_v2"
    __table_args__ = (
        UniqueConstraint("event_uid", "revision_seq", name="uq_event_revision_v2"),
        Index("ix_event_revision_v2_uid", "event_uid"),
        Index("ix_event_revision_v2_recorded", "recorded_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(80), nullable=False)
    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)  # UTC, when this revision entered the DB
    # full snapshot of the asserted fields (same columns as head):
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_date: Mapped[str] = mapped_column(String(10), nullable=False)
    event_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))
    origin_tz: Mapped[Optional[str]] = mapped_column(String(40))
    meeting_start: Mapped[Optional[str]] = mapped_column(String(10))
    meeting_end: Mapped[Optional[str]] = mapped_column(String(10))
    decision_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_doc_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    known_at: Mapped[Optional[str]] = mapped_column(String(40))
    known_at_basis: Mapped[Optional[str]] = mapped_column(Text)
    change_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #   discovered|date_change|time_change|status_change|cancel|complete|verify|manual_correction
    change_note: Mapped[Optional[str]] = mapped_column(Text)
    entered_by: Mapped[str] = mapped_column(String(40), nullable=False)   # "fetcher:<source_id>" | "manual:<user>"
    fetch_log_id: Mapped[Optional[int]] = mapped_column(Integer)          # provenance → event_fetch_log_v2.id

class EventFetchLogV2(Base):
    """One row per fetch attempt per source (append-only by convention)."""
    __tablename__ = "event_fetch_log_v2"
    __table_args__ = (Index("ix_event_fetch_log_v2_src_ts", "source_id", "fetched_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), nullable=False)
    fetched_at: Mapped[str] = mapped_column(String(40), nullable=False)   # UTC
    url: Mapped[str] = mapped_column(Text, nullable=False)
    http_status: Mapped[Optional[int]] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)      # ok|parse_failed|blocked|timeout|unchanged
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    events_seen: Mapped[Optional[int]] = mapped_column(Integer)
    events_new: Mapped[Optional[int]] = mapped_column(Integer)
    events_revised: Mapped[Optional[int]] = mapped_column(Integer)
    error: Mapped[Optional[str]] = mapped_column(Text)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)

class EventOutcomeV2(Base):   # Stage 6 — actuals for surprise measurement
    __tablename__ = "event_outcome_v2"
    __table_args__ = (UniqueConstraint("event_uid", name="uq_event_outcome_v2"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(80), nullable=False)
    announced_ts_utc: Mapped[Optional[str]] = mapped_column(String(40))  # ACTUAL publication instant
    released_value: Mapped[Optional[str]] = mapped_column(Text)          # headline figure, free-form + units
    consensus_value: Mapped[Optional[str]] = mapped_column(Text)
    surprise_note: Mapped[Optional[str]] = mapped_column(Text)
    recorded_at: Mapped[str] = mapped_column(String(40), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
```

Append-only triggers (migration SQL, mirroring `trg_fmr_no_update`/`no_delete`):

```sql
CREATE TRIGGER trg_erv2_no_update BEFORE UPDATE ON event_revision_v2
BEGIN SELECT RAISE(ABORT, 'event_revision_v2 is append-only'); END;
CREATE TRIGGER trg_erv2_no_delete BEFORE DELETE ON event_revision_v2
BEGIN SELECT RAISE(ABORT, 'event_revision_v2 is append-only'); END;
-- same pair on event_fetch_log_v2, and (Stage 5, additive migration) on
-- event_calendar_v1 and event_schedule_doc_v1 after first_discovered /
-- last_verified columns are added (updates permitted ONLY via a
-- whitelisted last_verified-stamping statement: implemented as
-- withdrawal+insert for data fields, trigger allows UPDATE OF last_verified only).
```

*As built:* the v1 update trigger also allows a write-once `seed_batch_id` stamp, and
`last_verified` may only move forward (`rules/events._v1_pit_trigger_ddl`).

PIT query contract (`store.as_of(db, instant)`): for each `event_uid`, the revision with
the greatest `revision_seq` where `recorded_at <= instant`; rows whose first revision has
`recorded_at > instant` do not exist at `instant`; `backfilled` heads additionally require
`known_at <= instant` to count as known — the same discipline as `known_by()`.

---

## 7. Staged delivery map (Stages 2–7) with acceptance tests

**Stage 2 — data model + ingestion core.**
Tables + triggers + `store.py` + `normalize.py` + fetchers for the recommended initial
set in order: BEA JSON, BLS CPI/Employment Situation, Fed FOMC, MoSPI ARC PDF, RBI MPC
page + RSS confirmation, ECB/BoE/BoJ; `manual.py` + manual categories seeded
(Budget Feb-1 convention as ESTIMATED, OPEC TBA). NSE holiday-master deferred.
*Acceptance:* (a) each fetcher parses a saved sample fixture to the normal form, UTC
times correct against the fixture (FOMC 14:00 ET → 19:00/18:30 UTC; BLS 08:30 ET;
MoSPI 16:00 IST); (b) re-running a fetch with unchanged content writes a fetch_log row
`unchanged` and zero revisions (idempotence); (c) a changed date writes exactly one
revision with `change_kind=date_change` and head `status=REVISED`; (d) UPDATE/DELETE on
`event_revision_v2` raises; (e) `as_of()` reproduces the pre-change view at an instant
before the revision; (f) parse failure raises and logs `parse_failed`, never an empty
success.

**Stage 3 — API + frontend absorption.**
`backend/api/routes/calendar.py` with all §3 endpoints except `/risk`; G tab absorbed
per §5; pane (a) live; pane (b) shows events + coverage + provenance drawer without
scores. *Acceptance:* (a) `/api/calendar/coverage` equals the gate's
`covered_through_offset` for the same decision instant (property test against
`EventCalendar.covered()` over 50 random dates); (b) `/upcoming` response is a superset
of the G tab's shape (contract test); (c) one and only one `switchTab` array entry
added; (d) an event with `event_ts_utc` 18:00 IST maps to the NEXT session in the UI
exactly as `event_session` does; (e) every timestamp rendered carries IST + origin tz.

**Stage 4 — scoring v0 (PROVISIONAL).**
`scoring.py` + `confidence.py` + `/api/calendar/risk` + indicator tiles. All formulas
exactly per `EVENT_RISK_SCORING_METHODOLOGY.md`; every score badge PROVISIONAL; Tail
Risk tile driven only by registry statuses. *Acceptance:* (a) golden-value tests of the
noisy-OR aggregation incl. dedup clusters; (b) zero events → Scheduled Event Risk 0 with
state OK, but missing coverage → `RISK_ASSESSMENT_INCOMPLETE` (never 0/LOW); (c) with
all three S7 models REJECTED the Tail Risk tile renders "Research-only — evaluated and
rejected" and no number (snapshot test); (d) deleting `feature_snapshot` inputs for a
date makes Surprise Vulnerability `UNKNOWN`, not LOW; (e) composite override table
(methodology §8) exercised case by case. *As built:* SV's history inputs are
`vol_feature_history` rows, so (d) applies to those; a missing `feature_snapshot`
affects only the regime component.

**Stage 5 — operations + PIT hardening.**
APScheduler jobs `eventcal_refresh` (daily 07:30 IST, per-source cadence gating),
`eventcal_verify` (weekly re-fetch + `last_verified` stamp + conflict detection),
`eventcal_horizon_watch` (daily: any gate-type `covers_to` or source horizon within 15
sessions → health warning surfaced in `/health` and the UI); v1-table additive columns +
triggers; seed-pipeline verification pass; `cal_source` seed-batch linkage.
*Acceptance:* (a) simulated clock at 2026-11-25 flags US_CPI horizon (2026-12-10) as
expiring (a test scenario on the horizon as it was then; the live US_CPI horizon is now
2027-12-10); (b) a source blocked twice in a row transitions health OK→STALE→BLOCKED and
Calendar Confidence drops accordingly; (c) v1 tables reject UPDATE/DELETE except the
whitelisted `last_verified` stamp; (d) the gate's behaviour is bit-identical before/after
(re-run `test_s4_gates.py`, `test_d2_indian_events.py` unchanged).

**Stage 6 — historical reconstruction + calibration + actuals.**
`scripts/eventcal_backfill.py` builds PIT scores for every session 2021-02-15..2026-10-29
(the s7_structure_sample range) using only `as_of()`-visible data; `event_outcome_v2` populated for past
gate-type events from cited records; calibration per methodology §10 with pre-registered
criteria; PROVISIONAL removed per-indicator only on pass. *Acceptance:* (a) backfilled
score at any historical date uses zero rows with `first_discovered` after that date
(leakage audit query returns empty); (b) hindsight-flagged (`backfilled` without PIT
`known_at`) events excluded from historical eligibility; (c) calibration report
reproduces from a fixed seed; (d) criteria evaluated exactly as pre-registered — a fail
leaves the label PROVISIONAL (test both branches with synthetic data).

**Stage 7 — composite integration + cleanup.**
Composite surfaced beside the ticket/dashboard (display only — the gate remains the only
trade-blocking mechanism); decision on the dead `_event_flag` path (retire, or repoint
at `event_calendar_v1` with taxonomy impact — separate sign-off since it feeds regime
R6); optional NSE holiday-master/board-meetings ingestion via the existing Akamai
fetcher; earnings-season manual workflow. *Acceptance:* (a) ticket view shows the
composite with its state machine incl. INCOMPLETE banner; (b) no change to any gate
decision in a replay of the last 60 sessions; (c) if `_event_flag` is retired,
`feature_snapshot.event_flag` is frozen/annotated, and `classify_regime` R6 behaviour
change is test-pinned.

---

## 8. Open risks

* NSE/BSE anti-bot fragility → deferred to Stage 7, reuse existing fetcher only.
* MoSPI PDF filename churn → discovery step each quarter, alert on miss (Stage 5 health).
* RBI page layout churn → defensive regex, parse failure alerts rather than silent drop.
* The G tab branch may move — integration contract in §5 is the coordination point.
