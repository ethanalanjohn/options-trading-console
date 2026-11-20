# CALENDAR ↔ TRADING RULES INTEGRATION (IRON_CONDOR_V1)

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

Original status: written 2026-11-14 against HEAD `c1293a3`. This document describes how the
CALENDAR & EVENT RISK module relates to the IRON_CONDOR_V1 rule engine
(`backend/rules/`). All calendar scores (SER, SV, Calendar Confidence, composite) are
**PROVISIONAL**. The Stage 6 calibration is pre-registered but **not measured** (true
when written; measured later on 2026-11-14: SER, SV and the composite failed and stay
PROVISIONAL, CC is VALIDATED for coverage consistency only; see
`HISTORICAL_EVENT_VALIDATION.md`). The scores still never gate a trade.
There is **no validated strategy** (`docs/STRATEGY_V1_SPECIFICATION.md` status line).
Paper trading only: no order path exists.

---

## 1. The one rule

**Gate 13 (`event_risk`) is the only event-related trade-blocking mechanism.** The
calendar module's scores and bands are display-only. They **never block and never
permit a trade.** This holds in the code at every layer:

* `scoring.BAND_NOTE`, `fragility.SEMANTICS`, and the API `PERMISSION_NOTE`
  (`backend/api/routes/calendar.py`): "gate 13 (event_risk) only … The composite band
  never grants or withholds permission."
* The Stage 4 commit kept `backend/rules/` byte-identical. Stage 5 made one additive
  change there: the v1-table PIT stamps and triggers in `rules/events.py`. The commit
  message (`git show c1293a3`) states that the gate fingerprint `24bd944a3162020e` and
  `window_input` on 60 dates are bit-identical before and after.
* No code path reads SER/SV/CC/composite into `rules/evaluate.py`.

## 2. Gate 13 mechanics

Code: `backend/rules/evaluate.py`, gate block at lines 1210–1231. Its input is
`EventWindowInput`, built by `rules/events.EventCalendar.window_input()`.

For decision session D at instant T (15:00 IST, v4) and profile window N:

1. **Coverage (A5 + I5, fail-closed).** Every gate-required type (`events.toml`
   `[gate].required_types`: RBI_MPC, IN_CPI, UNION_BUDGET, US_FOMC, US_CPI, US_NFP,
   IN_ELECTION_RESULT) must be covered for **every calendar day** from the previous
   session's date through session D+N. "Covered" means some schedule document of that
   type, with `published_at ≤ T`, covers the day (`EventCalendar.covered`).
   * Missing calendar → `REJECTED_EVENT_RISK` "event calendar unavailable".
   * Partial coverage → `REJECTED_EVENT_RISK` "event calendar incomplete: complete
     through session offset k, window needs 0..N".
   * The session list ending before offset N → the same "incomplete" rejection.
2. **Hits.** A known event (`known_at ≤ T`, not withdrawn by T) whose impact session
   falls at offset 0..N is a rejection: "high-impact event(s) at session offset(s) [..]
   within N". Session mapping is `events.event_session`. A timed event hits the first
   session whose 15:30 IST close is at or after the event instant, so a US 08:30 ET
   release, which is evening IST, hits the **next** session. An untimed event hits the
   session on or after its date.
3. Offset 0 is the decision session itself (assumption I5).

Per-profile exclusion windows (`iron_condor_v1.toml`, `event_window_sessions`; reused
unchanged by the calendar module through `service.profile_windows()`):

| Profile | Window N | Rejects an event at offsets |
|---|---|---|
| RELAXED_P1 | 1 | 0..1 |
| BALANCED_P1 | 2 | 0..2 |
| STRICT_P1 | 3 | 0..3 |

Gate 13 has no prerequisite gate, so it is evaluated on every session. Its outcome is
recorded in `rule_evaluation.metrics_json` even when an earlier gate decided the
status (first failure wins).

## 3. How the gate's calendar is fed

**Only the cited v1 seed feeds the gate.** The new ingestion layer (`event_v2`,
the eight official-source fetchers) feeds display and scoring only.

```
saved official pages (research/event_sources/, sha256 in SOURCES.sha256)
   └─ research/event_sources/build_seed.py  (+ nodue_docs.py, direct_caps.py; cross-checks abort on mismatch)
        └─ backend/rules/definitions/event_calendar_seed.toml   (every row cites its URL)
             └─ rules.events.seed_tables(db)   insert-only, idempotent, never updates
                  └─ event_calendar_v1 / event_schedule_doc_v1
                       └─ rules/experiment.LiveProvider: EventCalendar.calendar_from_db (if the table has rows,
                          else EventCalendar.from_definitions() on the seed file)
                            └─ window_input → gate 13
```

* **No export from `event_v2`.** The Stage 1 spec's `export.py` projection was not
  built. No code writes `event_calendar_v1` except `seed_tables` (grep at HEAD).
* **Append-only since Stage 5.** `rules.events.ensure_v1_pit_hardening` (run by
  `create_all_tables`) adds two nullable stamp columns, `last_verified` and
  `seed_batch_id`, and the triggers `trg_ecv1_*` / `trg_esdv1_*`. These abort every
  DELETE, and every UPDATE that touches anything other than a forward-moving
  `last_verified` or a write-once `seed_batch_id`. A correction is a withdrawal plus a
  new row.
* **Verification.** `backend/eventcal/seed_verify.py` checks the chain sources → seed →
  DB end to end. It runs weekly inside `eventcal_verify` and from the CLI
  `scripts/eventcal_seed_verify.py`. It reports drift and only stamps. At HEAD all 383
  `event_calendar_v1` rows carry both stamps (read-only query).
* **Live content** (read-only query, 2026-11-14): 205 schedule docs, 383 events.
  Coverage horizon (`max(covers_to)`) per required type:

| Type | Covered to | Basis doc (latest) |
|---|---|---|
| UNION_BUDGET | 2027-01-31 | `UNION_BUDGET_2026_DONE_PIB2221458` (no-event-due) |
| RBI_MPC | 2027-03-31 | `RBI_MPC_SCHEDULE_FY2026_27` |
| IN_CPI | 2027-03-31 | `IN_CPI_ARC_FY2026_27_*` |
| US_NFP | 2027-12-03 | `US_NFP_SCHEDULE_WAYBACK_20261101024507` |
| US_CPI | 2027-12-10 | `US_CPI_SCHEDULE_DIRECT_20261113105459` |
| US_FOMC | 2027-12-31 | `FOMC_SCHEDULE_2027_DIRECT_20261113105503` |
| IN_ELECTION_RESULT | 2028-12-22 | `IN_ELECTION_LS18_TERM_PIB2024630` |

* **Coverage fail-closed.** If any type's coverage ends inside a window, the gate
  rejects. It never assumes that an uncovered day has no event.

## 4. Current live rule version: v4

Source: `backend/rules/definitions/iron_condor_v1.toml`. `[experiment].paper_rule_version
= 4`; template `IC_V1_T4` = T1 ← T2 (15:00) ← T3 (sizing) ← T4 (IV premium at short
strikes).

| Parameter | v4 value | Key |
|---|---|---|
| Decision | **15:00:00 IST**, once per trading session | `entry.decision_time` (T2) |
| DTE | target 14 calendar days, window **11–17**, closest to target, tie → later | `dte.*` |
| Short strikes | nearest listed OTM by \|delta\| to **0.16**, max deviation 0.03; Black-76 forward delta, trading-weighted 252 | `strikes.*` |
| Wings | **1 % of spot** at decision, rounded up to the strike interval; nearest listed ≥ width beyond the short; no substitution | `wings.*` |
| Execution | next executable quotes after the decision; sell bid / buy ask; quotes stamped ≥ 15:00:00 and ≤ 60 s later (I6, A14; ≤ 240 s for version 6, A18) | `entry.*`, `data_quality.*` |
| Sizing | max contractual loss per trade **25 % of equity**; aggregate open risk 25 %; equity at entry; whole lots, min 1 | `sizing.*` (T3) |
| Starting equity | **₹2,00,000** (not hashed) | `[experiment].starting_equity_inr` |
| IV premium | mean IV(short put, short call) − RV forecast (A16) | `forecast_quality.iv_premium_measure` (T4) |
| Exits | profit target at 50 % of credit; stop A at debit 2× credit; stop B at 50 % of max loss; **time exit 15:00 on the last trading session before expiry**; first trigger wins | `exits.*` |
| Concurrency | 1 open per variant; no averaging, pyramiding, rolling or adjusting | `concurrency.*` |

Paper record (read-only query): version-4 paper evaluations on 2026-11-12 (12 ×
`REJECTED_IV_PREMIUM`) and 2026-11-13 (12 × `REJECTED_DTE`). No paper position has been
opened. All 9 `shadow_position` rows are closed `backtest` rows.

## 5. The per-profile permission table (UI)

The Calendar page's "per-profile permission — gate 13 decides, the composite only
describes" table (`frontend/index.html: calPermTable`) renders
`GET /api/calendar/risk` → `permissions`:

* `backend/eventcal/scoring.py: gate13_verdicts(ctx)` runs the **real evaluator**
  (`rules.evaluate.evaluate_session`) for each primary rule of the **latest** version
  (v4). The inputs are `events = ctx.cal.window_input(decision_ts, sessions, max_N)`
  and `open_positions_this_variant = 0`. It reads only the `event_risk` gate's outcome.
  `ctx.cal` is chosen exactly as `LiveProvider` does (`service.gate_calendar`).
* `backend/api/routes/calendar.py: _permission` maps the gate state: passed → **ALLOW**;
  failed or unavailable → **BLOCK** (unavailable is `REJECTED_EVENT_RISK`, A5); any
  other state verbatim (DISABLED, NOT_EVALUATED, or UNAVAILABLE).
* Columns: profile and window, gate 13 pill and status, gate reasons, composite chip,
  composite rule.

Read it correctly. **ALLOW means only that gate 13 would pass at that session's 15:00
decision.** The other 13 gates (DTE, strikes, liquidity, IV premium, ADX, the S7
forecast gates, which are currently unavailable because every S7 model is REJECTED,
and so on) still decide. The composite in the same row is description, not permission.
The same `gate13_verdicts` drives the `ENTRY_BECAME_INELIGIBLE` alert for the next 5
decision sessions (`[eventcal.alerts].gate_watch_sessions`).

## 6. Holding-period evaluation and rule 1b

`scoring.holding_period(db, ctx)` builds the hold of a **hypothetical entry** on the
selected decision session:

* expiry = the 11–17 DTE candidate on the `/upcoming` ladder
  (`feed/expiry_projection.build_upcoming_calendar`, listed expiries first);
* exit = `rules.exits.last_session_before_expiry(expiry, gate session list)` at
  15:00:00 IST, the v4 time exit;
* UNAVAILABLE (with a reason) when there is no candidate, or when the gate session list
  ends before the day preceding expiry.

The hold is summarised by `holding_summary`: held-to-exit exposure with undecayed
weights, max daily SER, and the EXTREME-grade sessions. The composite applies **rule
1b, two tiers** (`scoring.holding_extreme`, `hold_extreme_marker`; methodology §8; a
PROVISIONAL operator decision of 2026-11; NOT tested by Stage 6 - no criterion was
pre-registered (prereg §4.3), its rates are reported in HISTORICAL_EVENT_VALIDATION.md,
and it stays PROVISIONAL):

* A hold session is **EXTREME-grade** when the noisy-OR of its **own offset-0 events**
  is ≥ 80. Decayed look-ahead weight from later events does not count. On the entry
  session, events published at or before the 15:00 entry instant are excluded.
* **(i) Full override:** an EXTREME-grade event on the **entry** session, or within the
  **last two sessions up to and including the time-exit session**
  (`HOLD_OVERRIDE_TAIL_SESSIONS = 2`), makes the composite **EXTREME**, never green,
  with `rule_fired = "1b"` and the `holding_period_extreme` flag.
* **(ii) Marker:** an EXTREME-grade event elsewhere in the hold, or EXTREME held-to-exit
  exposure / max daily SER (lower bound ≥ 80 included), leaves the band unchanged but
  never green, with a mandatory `hold_extreme` marker (e.g. "HOLD EXTREME FOMC
  2026-12-09").

Rule 1b is display-only like everything else here, and stays PROVISIONAL regardless of
calibration (prereg note in `git show 7912140`).

## 7. Open-position overlay: what exists and what does not

**Exists:**

* `POSITION_EVENT_APPROACHING` alert (`backend/eventcal/alerts.py: open_positions`,
  `check_positions`). It reads `shadow_position` rows with `status = 'open'` AND `mode = 'paper'`
  (`alerts.PAPER_MODE`; backtest and live_shadow rows never alert),
  computes its time-exit session (`last_session_before_expiry` on the gate session
  list), and raises one alert per (position, high-impact event) whose impact session
  falls in the remaining hold. The level is CRITICAL if the event is at offset ≤ 1 from
  the decision session, otherwise WARN. "High-impact" means a gate-required type or a
  high-impact taxonomy type with a positive status factor, not yet published.
* The paper ledger (`rules/paper.py` → `rules/ledger.Ledger.open`) does write
  `shadow_position` / `shadow_mark` when a variant is APPROVED. So the alert would fire
  for a real paper position.

**Does not exist:**

* There is **no open position today**: 0 rows with `status = 'open'` (read-only query).
  The overlay has never fired on live data.
* There is **no calendar-page overlay** of open positions (no position band on the
  heatmap, no position rows in the day drawer). The holding period on `/risk` is for a
  hypothetical entry on the selected day (§6), not for an actual position.
* There is **no action**. The alert never closes, adjusts or flags a position for exit.
  The rule's exits (`rules/exits.py`) do not read the calendar. The emergency exits
  need calibrated S7 models, and all are REJECTED.
* The legacy manual `position` table (5 rows, closed/paper) is not read.
* Fixed in Stage 7: `open_positions` previously did not filter by `mode`, so an open
  `backtest` or experiment row would also have alerted. It now reads paper rows only.

## 8. Horizon watch and the 2027 session-list cliff

`eventcal_horizon_watch` (daily 07:35 IST) and every `/api/calendar/health` read
evaluate three kinds of horizon (`backend/eventcal/service.py`):

* **gate-type coverage:** `_horizon_watch` checks contiguous coverage per required
  type, and warns when it ends within 15 sessions (`HORIZON_WARN_SESSIONS`) or is
  missing;
* **source schedule horizons** (`_source_schedule_horizon`): same threshold;
* **the gate's session list** (`gate_horizon_session_list`, `_session_list_horizon`):
  where `LiveProvider._session_list` ends. The list is bhavcopy dates ∪ ok
  live-snapshot days ∪ `feed.calendar` trading days of `CALENDAR_COMPLETE_YEARS`. The
  watch warns when the end is within 15 sessions or inside the 60-day span the gate
  builds its list over (`GATE_SESSION_HORIZON_DAYS = 60`).

**Current cliff (live alert #1, `CALENDAR_HORIZON_WARNING`, WARN, first seen
2026-11-14T18:23:05Z).** `CALENDAR_COMPLETE_YEARS = (2025, 2026)`
(`backend/rules/experiment.py`), so the gate session list **ends 2026-12-31**. A window
whose offsets run past it is "incomplete", which the gate rejects:

| Profile | Blocked by gate 13 from |
|---|---|
| STRICT_P1 | 2026-12-29 |
| BALANCED_P1 | 2026-12-30 |
| RELAXED_P1 | 2026-12-31 |

That is every profile from 2026-12-31, with 47 days remaining at the 2026-11-14 watch
run (job-run summary). The holding period also goes UNAVAILABLE once the list cannot
reach the day before expiry.

**Fix** (the code's own remedy text, a reviewed change, never a fetch):

1. Obtain the NSE trading-holiday circular for 2027 (expected ~December 2026 per
   `EVENT_SOURCE_REGISTER.md` §7). Save it with its source.
2. Replace the partial `_HOLIDAYS_2027` set in `backend/feed/calendar.py` with the full
   list. It currently holds only 2027-01-26.
3. Add `2027` to `CALENDAR_COMPLETE_YEARS` in `backend/rules/experiment.py`.
4. Also add 2027 to `HOLIDAY_LIST_COMPLETE_YEARS` in `backend/history/vol_features.py`,
   which governs the `t_years` note.
5. Both `feed/calendar.py` and `vol_features.py` are in `vol_features.CODE_FILES`. The
   next verify will show `code_sha_changed` (information only). Rows whose T window
   reaches into 2027 may also report input mismatches. If so, rebuild
   (`CALENDAR_EVENT_RISK_OPERATIONS.md` §4.2).
6. Confirm: the horizon watch's `SESSION_LIST_ENDING` clears, and `/api/calendar/risk`
   for a date in early January shows gate 13 evaluating rather than "the session list
   ends before offset k".

No content hash moves: rule hashes cover `iron_condor_v1.toml` only (`git show
51a5480`). Whether this needs formal review as a rules change is the operator's call.
The code labels it "a reviewed rules change". The next coverage horizons after the
session list are UNION_BUDGET (2027-01-31) and then RBI_MPC / IN_CPI (2027-03-31).
See the annual checklist in `CALENDAR_EVENT_RISK_OPERATIONS.md` §9.

## 9. Late-bhavcopy retries

`backend/history/jobs.py` (and `main.history_retry_job`) re-run the same ingest
(`history/fetch.ingest_range`) only for trade dates still not `ok` in
`bhavcopy_file_log`:

* 18:45 IST Mon–Fri: `history_eod` (also retries the last 7 days, resumable);
* **21:30 IST Mon–Fri** (`history_retry_evening`) and **08:30 IST Tue–Sat**
  (`history_retry_morning`, so Friday's file is retried Saturday);
* eligible dates are weekdays within 3 days of the latest due date, excluding known
  holidays, only after their own 21:30 has passed, never an `ok` date, and not one
  tried in the last 30 min;
* after any successful ingest, `vol_feature_history` is extended
  (`vol_history_incremental`, INSERT OR IGNORE up to the input frontier).

Why it matters (module docstring): on 2026-11-13 NSE published after the 18:45 run
(HTTP 404 at 18:50). Without a retry, Monday's 15:00 decision would have lacked
Friday's options data. That data feeds the gate session list (bhavcopy dates), the
daily research tier and SV. Residual gap: if Friday's file is still missing after the
Saturday 08:30 retry, the next automatic attempt is Monday's 18:45 EOD run, which is
after Monday's decision. A startup catch-up or the manual
`scripts/ingest_history` command (operations runbook §4.4) closes it.

## 10. Decision-window guard (14:40–15:30 IST)

`backend/main.py: _decision_quiet`, `_decision_quiet_bounds`. The window is
[decision time − `decision_quiet_before_min` (20), `decision_quiet_until` (15:30)) on
trading days, with the decision time read from the paper rule version (15:00, so
**14:40–15:30**). An `eventcal_*`, `history_*` or `vol_history_verify` run that
**starts** inside it, typically a missed run firing on laptop wake, is deferred to
**one** run at 15:30 (`<job>_deferred`). Module-lock waits are capped at the window
start and re-checked after the lock is acquired (`backend/quiet_window.py`). The admin
per-source Verify returns HTTP 409 inside the window. Post-decision alerts run as their
own job (`eventcal_alerts_v1paper`). The chain-capture, decision, mark, EOD and refit
jobs are never wrapped. Purpose: nothing contends with `v1_paper_eval_job`'s
15:00 quote capture.

## 11. What would need a new rule version

By `docs/TRADING_RULES_METHODOLOGY.md` §3, any change to the hashed payload is a new
version, created by adding blocks and never by editing v1–v4. For this module:

* **Any numerical event-risk threshold that gates a trade**, e.g. "reject if composite
  ≥ X", "reject if SV is EXTREME", or "reject on a rule 1b override". That is a new
  gate or profile field, so a new version. Per the user's spec it must also be **a
  separate, pre-registered experiment**. It is not a by-product of the Stage 6
  calibration, which only decides whether the display label PROVISIONAL can be
  removed.
* Changing `event_window_sessions` for any profile, or enabling/disabling the
  `event_risk` gate.
* Changing the event semantics the gate applies: required types, session mapping, or
  offset counting (I5). These live in `events.toml` / `rules/events.py`, outside the
  hash. By the methodology's "known gaps" convention, a behaviour change in unhashed
  code should be handled as a version change.

**Not** a version change (precedent `51a5480`): adding cited schedule documents to the
seed as a pure superset. No hash moved, and decisions before the capture instant
cannot see them.

## 12. Legacy `event_flag` → regime R6 path (decision open)

State at HEAD:

* `backend/quant/pipeline.py` reads the **legacy** `event_calendar` table
  (`session.query(EventCalendar).all()`). `quant/features._event_flag` returns the max
  `weight` of events between today and expiry. `quant/regime.classify_regime` forces
  **R6** when `event_flag ≥ 0.5`.
* The legacy table has **0 rows** and no writer. Of 11076 `feature_snapshot` rows, 0
  have `event_flag > 0` and 0 are R6 (read-only query). The path is dead: R6 never
  fires.
* Consumers of R6 if it were revived: the legacy dashboard eligibility
  (`quant/eligibility.py`, `short_gamma_red_regimes` default `["R4","R5","R6"]` → RED)
  and SV's regime component, which neutralises R6 anyway (§10 of the fragility doc).
  IRON_CONDOR_V1 gates do not use the regime.
* The spec explicitly forbids repopulating the legacy table, because it would inject
  non-PIT data into `feature_snapshot.event_flag`.

The two options in the spec (Stage 7) are to **retire** the path (freeze/annotate
`event_flag`, pin R6 as unreachable) or to **repoint** it at `event_calendar_v1` with
PIT `known_by()`. **Repointing changes regime behaviour**: R6 would start firing in
event windows, flipping the legacy dashboard to RED and changing stored regimes from
then on. **This decision is left to the user.** Nothing in this document recommends
one over the other.

## 13. Limitations

* The permission table evaluates gate 13 in isolation. It is not a full entry
  decision.
* Gate coverage depends on hand-maintained, cited seed batches and on the NSE holiday
  list. Both expire annually (§8; operations §9). The horizon watch warns but does
  not fix.
* `event_v2` (eight fetchers, revisions, conflicts) never reaches the gate. A revision
  seen there (e.g. a moved FOMC date) changes the display only. The gate changes after
  a cited withdrawal and new row enter the seed.
* There is no open-position action; the overlay is alert-only and has never fired
  (§7).
* Everything numeric on the calendar page is PROVISIONAL, and Stage 6 is unmeasured
  (as written; Stage 6 was measured later on 2026-11-14: SER, SV and the composite stay
  PROVISIONAL, CC is VALIDATED for coverage consistency only).
