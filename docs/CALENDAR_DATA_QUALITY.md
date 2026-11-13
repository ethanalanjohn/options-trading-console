# CALENDAR DATA QUALITY & POINT-IN-TIME LIFECYCLE (Stage 1)

Status: DESIGN, 2026-11-13. Governs `event_v2` / `event_revision_v2` /
`event_source_v2` / `event_fetch_log_v2` (DDL in `CALENDAR_EVENT_RISK_SPECIFICATION.md`
§6) and the hardening of the existing `event_calendar_v1` / `event_schedule_doc_v1`.

Prime directive, restated from the product spec and enforced mechanically throughout:
**missing data can never render a green/LOW state.** Absence of information is a
distinct, visible condition (UNKNOWN / RISK ASSESSMENT INCOMPLETE / coverage warning),
never an implicit "no risk". This is the same fail-closed philosophy the gate already
implements (missing coverage ⇒ REJECTED, never silent pass) extended to every display.

---

## 1. Event lifecycle states

| State | Meaning | Typical origin |
|---|---|---|
| `TBA` | Event known to exist, date unknown or only a window | "next OPEC ministerial", next-FY RBI schedule not yet published |
| `ESTIMATED` | Date from a convention/rule, not an official document | Budget Feb-1 convention, WPI 14th-of-month rule |
| `PROVISIONAL` | Official source published it but marked tentative / subject to change, or a single unconfirmed intimation | FOMC "tentative until confirmed", MoSPI ARC "subject to change", board-meeting intimation |
| `CONFIRMED` | Firm date (and time where stated) from a tier-1 document | BLS schedule row, RBI FY schedule, BEA JSON |
| `REVISED` | A material field (date/time) changed **after** CONFIRMED; current values are the new confirmed ones, flagged so consumers see churn | MoSPI slippage (Sep CPI 12th → released 14th) |
| `CANCELLED` | Withdrawn, with citation (`withdrawn`-equivalent) | postponed election phase |
| `COMPLETED` | The event occurred; terminal (actuals attach via `event_outcome_v2`) | nightly completion sweep |

Allowed transitions (anything else is rejected by `store.py`):

```
TBA ──► ESTIMATED ──► PROVISIONAL ──► CONFIRMED ──► COMPLETED
 │           │              │             │  ▲
 │           │              │             ▼  │ (re-confirmation after change)
 │           │              │           REVISED ──► COMPLETED
 └───────────┴──────────────┴──► CANCELLED              (CANCELLED, COMPLETED terminal)
```

Skips forward along the chain are allowed (e.g. a BLS row enters directly as
CONFIRMED); moves backward are not — a CONFIRMED event whose source now shows a
different date becomes REVISED (never silently "PROVISIONAL again"), and a vanished
event becomes CANCELLED only with an explicit basis, otherwise it stays and raises a
conflict (§4). Status affects scoring via `s(status)` (methodology §3) and Calendar
Confidence `C_status`.

Unscheduled events discovered after the fact (off-cycle RBI action detected on the RSS)
enter directly as COMPLETED with `backfilled = 1` where applicable — visible in
history, **excluded from historical trade eligibility** unless `known_at` proves PIT
knowledge.

## 2. PIT provenance per event (the four clocks)

Every event carries four distinguishable time concepts; conflating them is the root PIT
bug this module fixes:

1. **`event_ts_utc` / `event_date`** — when the event happens (scheduled instant).
   Multi-day meetings additionally carry `meeting_start`/`meeting_end` vs
   `decision_ts_utc`: the meeting dates are context; only the decision publication
   instant maps to an impact session.
2. **`known_at`** — the citable basis instant (publishing of the schedule doc), the
   gate's existing concept, unchanged.
3. **`first_discovered`** — when **this system** first stored the fact (UTC,
   `recorded_at` of revision 1). Backtest visibility uses
   `max(first_discovered-semantics via recorded_at, known_at)` as described below.
4. **`last_verified`** — when the fact was last re-checked against the live source
   (stamped by `eventcal_verify`; `confirm_url` finally gets its timestamp).

Stage 6+ adds the fifth clock: **`event_outcome_v2.announced_ts_utc`** — when the
outcome actually hit the wire (vs when it was scheduled), the Part-10 requirement.

**Backtest reconstruction rule** (`store.as_of(db, T)`): an event is visible at
decision instant `T` iff its first revision has `recorded_at ≤ T`, taking the latest
revision with `recorded_at ≤ T`; for rows seeded from historical records
(`backfilled = 1`), visibility additionally requires a citable `known_at ≤ T` — i.e.
the existing `known_by()` discipline. Rows failing both are **hindsight-only**: shown
in history views with an explicit HINDSIGHT badge, excluded from historical trade
eligibility and from Stage 6 calibration inputs.

## 3. Revision history storage

* `event_revision_v2` is **append-only** (SQLite `BEFORE UPDATE/DELETE` triggers raising
  ABORT, byte-for-byte the `forecast_model_registry` pattern). Every revision is a full
  field snapshot (not a diff) with `change_kind`, `change_note`, `entered_by`,
  `fetch_log_id` — so any historical view is a single-row read, and provenance chains
  from score → event head → revision → fetch_log row → content sha256 → source register
  entry.
* The `event_v2` head row is a projection of the latest revision, maintained by
  `store.py` in the same transaction; a consistency checker (part of `eventcal_verify`)
  re-derives heads from revisions and alerts on drift.
* Corrections, including manual ones, are **always new revisions**. There is no edit
  path; there is no delete path. A mistaken entry is CANCELLED with a note.
* Existing v1 tables (Stage 5, additive): `first_discovered`/`last_verified` nullable
  columns; append-only triggers with a single whitelisted exception (`UPDATE OF
  last_verified` only); the current hand convention "correction = withdrawal + new row"
  becomes mechanically enforced. Pre-existing rows keep NULL `first_discovered`
  (honest: unknown), displayed as such.

## 4. Conflict detection between providers

A **conflict** exists when two enabled sources assert incompatible values for the same
cluster `(event_type, event_date ± 3 calendar days)` — different date, different
decision time (> 30 min apart), or one asserting CANCELLED while another asserts
scheduled.

Resolution policy (automatic, logged):
* Head takes the **highest-tier** source; tie within tier → the source with the later
  `published_at`/known_at basis.
* The head's status is **downgraded to PROVISIONAL** while the conflict is open
  (confidence must drop when sources disagree), and `C_status` in Calendar Confidence
  feels it.
* Tier-4 (media/aggregator) input can **never** override tier-1 — it can only open a
  conflict for human review (observed in verification: conflicting OPEC dates on
  aggregators).
* Each conflict is a revision pair + an open item in `/api/calendar/health`; it closes
  when a source re-fetch or a manual entry (with basis) re-confirms one side, writing a
  `change_kind=status_change` revision back to CONFIRMED/REVISED.
* Conflicts are never auto-closed by time.

## 5. Feed-health states (per source, `health.py`)

```
OK ──missed 2 cadence windows──► STALE ──► (recovers on success)
OK/STALE ──HTTP 402/403/anti-bot──► BLOCKED        (manual re-enable after review)
OK/STALE ──parse error──► PARSE_FAILED             (alert; fetcher raised, no silent empty)
any ──covers_to / schedule horizon within 15 sessions──► + HORIZON_EXPIRING flag (orthogonal)
operator switch ──► DISABLED
```

* Health state and last success/failure per source are returned by
  `/api/calendar/health` and shown in the Calendar tab.
* Health feeds `C_health` in Calendar Confidence; any BLOCKED/PARSE_FAILED source whose
  categories include a gate-required type forces a visible warning banner even if
  coverage is still formally intact (the docs may still cover today, but renewal is at
  risk — the exact failure mode of today's silent US_CPI 2026-12-10 horizon).
* `HORIZON_EXPIRING` fires from `eventcal_horizon_watch` for both source schedule
  horizons (e.g. RBI FY gap each Jan–Mar) and gate `covers_to` limits — the alarm the
  audit found missing.
* Every state transition is a row in `event_fetch_log_v2` (outcome column) — the health
  state is derivable, not stored mutable-only.

## 6. Manual-entry audit trail

Manual entries (admin route `/api/calendar/manual` or CLI `sources/manual.py`) are
first-class revisions, not a side channel:

* Required fields: `entered_by` (operator identity, stored as `manual:<name>`),
  `basis_url` (the tier-1 page/document the human read — a manual entry with no basis is
  rejected; "heard it somewhere" is not enterable), `change_note`, and the lifecycle
  status being asserted (a human may assert ESTIMATED/PROVISIONAL/CONFIRMED/CANCELLED;
  COMPLETED only with an announcement URL).
* Manual entries land in `event_revision_v2` with `source_id = MANUAL_<category>` and
  `fetch_log_id` NULL; the revision log therefore shows exactly who asserted what, when,
  on what basis — and corrections of manual entries are again revisions.
* Manual sources appear in `event_source_v2` like any other (tier recorded as the tier
  of the *basis*, i.e. a manual Budget entry citing PIB is tier 1 with
  `feed_type=manual`).
* The UI provenance drawer renders the full chain for manual rows identically to
  fetched rows; manual events additionally carry a small "M" marker so a reviewer can
  audit the human-entered subset in one filter.

## 7. The missing-data rule, mechanically

Enumerated enforcement points (each is an acceptance test in the staged map):

1. **Gate (already correct, untouched):** missing coverage ⇒ REJECTED_EVENT_RISK
   "event calendar incomplete", never a pass.
2. **Composite:** `C_cov = 0` or `CC < 70` ⇒ `RISK_ASSESSMENT_INCOMPLETE` banner — rule 1
   of the override order, nothing outranks it.
3. **Indicators:** any indicator whose inputs are missing returns state `UNKNOWN` with a
   reason; the API schema makes the state enum mandatory and the number optional, so a
   client cannot even deserialize a bare number.
4. **UI tokens:** UNKNOWN is grey and labelled; green/LOW is a reachable style only on
   `state == OK/VALIDATED|PROVISIONAL` **and** value in the LOW band **and** no active
   coverage/health banner. There is no default style — a renderer that receives an
   unrecognised state shows UNKNOWN.
5. **Empty calendar ≠ calm calendar:** "no events in the next 10 sessions" renders LOW
   only when Calendar Confidence passes; with CC failing, the same empty list renders
   RISK ASSESSMENT INCOMPLETE. (SER = 0 is a claim about verified absence — exactly the
   no-event-due cited-doc philosophy of commit 2425dd3.)
6. **Scores never silently substitute:** no component ever defaults to 0, the median, or
   "last known" — a stale component past its window is UNKNOWN.
7. **known_at-NULL rows** (46/363 today): remain PIT-invisible to the gate as now, but
   become *visible as a flagged gap* — counted in `C_cite`, listed in the health view —
   instead of silently absent.
