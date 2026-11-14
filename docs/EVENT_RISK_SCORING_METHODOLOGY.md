# EVENT RISK SCORING METHODOLOGY (Stage 1 — PROVISIONAL design)

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

As built: implemented in Stage 4 (`901afa8`); the constants are still PROVISIONAL. The
Stage 6 results are in `HISTORICAL_EVENT_VALIDATION.md`.

Original status: DESIGN, 2026-11-13. **Every numeric constant in this document is PROVISIONAL**:
chosen by reasoned heuristic, labelled PROVISIONAL in every display, and subject to the
Stage 6 calibration (§10), which alone can remove the label. The structure (formulas,
state machine, override rules) is the binding part; the constants are the tunable part.

Decision instant convention: all "today"/offset-0 computations are anchored at the live
locked rule config **version 4: 15:00 IST decision** (NOT the old 10:00). Session
mapping of events reuses `EventCalendar.event_session`: a timed event maps to the first
NSE session whose 15:30 IST close ≥ the event instant (so a US release at 18:00+ IST
hits the NEXT session); an untimed event maps to the session on/after its date.
Per-profile exclusion windows are reused unchanged (1/2/3 sessions); the scores below
are **display/sizing context only — Gate 13 remains the sole trade blocker.**

The four indicators and the composite:

| Indicator | Range | Source of truth | Label today |
|---|---|---|---|
| Scheduled Event Risk (SER) | 0–100 | event_v2 calendar | PROVISIONAL |
| Surprise Vulnerability (SV) | 0–100 | vol_feature_history + india_vix_daily + forecast engine (feature_snapshot for regime only; §6 "Source amendment") | PROVISIONAL |
| Tail Risk (TR) | state (+number only if authorised) | forecast_model_registry ONLY | honest registry states |
| Calendar Confidence (CC) | 0–100 | coverage + health + provenance | PROVISIONAL |
| Composite | banded + number | f(SER, SV, TR, CC) with overrides | PROVISIONAL |

---

## 1. Display-state taxonomy (shared by all indicators)

`VALIDATED` (calibration passed / registry-authorised) · `PROVISIONAL` (heuristic,
uncalibrated — amber badge) · `RESEARCH_ONLY` (model exists but REJECTED/not authorised
— no number rendered as a forecast) · `UNAVAILABLE` (no model / no data path) ·
`UNKNOWN` (inputs missing at this instant — grey, **never rendered as LOW/green**) ·
`RISK_ASSESSMENT_INCOMPLETE` (composite-level: Calendar Confidence insufficient).

---

## 2. Event taxonomy and base importance table (PROVISIONAL)

Base importance `B(type) ∈ [0,1)` = heuristic prior probability-weight that the event
dominates next-session NIFTY variance. Gate-required types (\*) keep their existing
gate semantics regardless of these weights.

| event_type | B | Timing (origin tz) | IST impact session | Notes |
|---|---|---|---|---|
| UNION_BUDGET \* | 0.95 | ~11:00 IST speech | same session (special session possible) | highest single-day vol event |
| IN_ELECTION_RESULT \* (Lok Sabha) | 0.95 | counting from 08:00 IST | same session | D2 decision: general elections only in gate |
| RBI_MPC \* | 0.85 | ~10:00 IST decision, day 3 of meeting | same session (intraday) | decision day scores; meeting days 1–2 score 0 |
| US_FOMC \* | 0.80 | 14:00 ET = 00:30 IST next day (23:30 DST) | next session | SEP meetings +0.05 |
| US_CPI \* | 0.55 | 08:30 ET = 19:00 IST (18:00 DST) | next session | |
| US_NFP \* | 0.45 | 08:30 ET | next session | |
| STATE_ELECTION_RESULT | 0.35 | 08:00 IST counting | same session | display only, not in gate |
| IN_CPI \* | 0.35 | 16:00 IST | next session | |
| NIFTY_EARNINGS_HEAVY | 0.30 | post-close usually | next session | RELIANCE, HDFCBANK, ICICIBANK, INFY, TCS |
| BOJ_MPM | 0.30 | UNFIXED ~midday JST ≈ 08:30–09:30 IST | **same session, intraday** | only G3 decision inside NIFTY hours |
| GST_COUNCIL | 0.30 | varies | next session typically | manual |
| OPEC_MINISTERIAL | 0.25 | varies | next session | manual |
| US_GDP / US_PCE | 0.25 | 13:30 UTC = 19:00 IST | next session | BEA feed |
| ECB_GC | 0.20 | 14:15 CET = 18:45 IST | next session | |
| IN_GDP | 0.20 | 16:00 IST | next session | MoSPI quarterlies + advance estimates |
| INDEX_RECONSTITUTION | 0.15 | effective date open | same session | flow event |
| NIFTY_EARNINGS_OTHER | 0.10 | post-close | next session | remaining constituents |
| BOE_MPC | 0.10 | 12:00 London = 17:30 IST | next session | |
| IN_WPI / IN_IIP | 0.08 | 12:00 / 16:00 IST | next session | ESTIMATED-rule dates |

Taxonomy extends `backend/rules/definitions/events.toml` additively; the seven gate
types keep their exact existing names.

---

## 3. Per-event time decay

Let `k` = session offset of the event's impact session from the decision session
(offset 0 = decision session, per the gate's convention). Decay:

```
d(k) = 1.0                      for k = 0 or 1
d(k) = 2^(−(k − 1) / 3)         for k ≥ 2        (half-life 3 sessions)
d(k) = 0                        for k > H, horizon H = 10 sessions
```

Rationale: an iron condor opened at 15:00 IST carries overnight risk immediately, so
k ∈ {0,1} is undiscounted; beyond that, theta harvesting and the ability to exit before
the event justify geometric discounting; the 3-session half-life makes a STRICT_P1
window event (k ≤ 3) still carry ≥ 63 % of its base weight, aligning score salience with
the strictest gate profile. Events past H=10 are listed in the UI but score 0.

Status factor `s(status)`: CONFIRMED/REVISED 1.00 · PROVISIONAL 0.85 · ESTIMATED 0.70 ·
TBA 0.60 (date-window midpoint used for k, flagged) · CANCELLED/COMPLETED 0.
A dated-but-untimed event (`event_ts_utc` NULL) uses the untimed session-mapping rule
and takes a ×0.95 haircut (time uncertainty straddles two sessions).

Per-event weight: **`w_i = B(type_i) × d(k_i) × s(status_i)` , clipped to [0, 0.99].**

Multi-day meetings: only the **decision publication** (`decision_ts_utc`) generates a
scoring event; meeting days are displayed (context) with w = 0. Overnight/after-close
events never score on the session that already closed — `event_session` guarantees this.

## 4. Diminishing-returns aggregation (exact formula)

```
SER = 100 × ( 1 − ∏_c (1 − w_c) )          over deduplicated clusters c (§5)
```

— the noisy-OR / complementary-product form. Chosen over a capped log-sum because it is:
(a) exactly the probability that "at least one event dominates" under independence, which
is the semantic of the indicator; (b) bounded in [0,100) with no arbitrary cap
parameter; (c) order-independent and monotone in every `w_c`; (d) naturally diminishing —
adding a second 0.5-weight event moves 50 → 75, not 100; (e) zero events ⇒ exactly 0.
Worked examples (PROVISIONAL weights): FOMC alone at k=1 → 80. FOMC + US_CPI same week
(k=1, k=3): 100×(1−0.20×(1−0.55×0.63)) = 87. Budget at k=0 → 95; Budget + RBI_MPC +
US_NFP → 100×(1−0.05×0.15×0.55) = 99.6, not 225.

## 5. Related-event dedup rules (no double counting)

A **cluster** is the aggregation unit: `w_c = max(w_i : i ∈ c)` (never sum within a
cluster). `cluster_key` is stored on `event_v2` by `dedup.py`:

1. **Same real-world event, multiple sources/docs**: key `(event_type, event_date)` —
   two providers listing the same CPI print are one cluster (head row + conflict
   handling per the data-quality doc, not two scores).
2. **Same-release family on the same impact session**: declared related groups —
   `{UNION_BUDGET, ECONOMIC_SURVEY}`, `{US_FOMC_DECISION, US_FOMC_SEP, US_FOMC_PRESser}`,
   `{IN_CPI, IN_IIP}` (both 12th/same MoSPI release window), `{US_GDP, US_PCE}` when BEA
   publishes them the same instant, `{RBI_MPC_DECISION, RBI_MPC_MINUTES}` (minutes weight
   0.05 anyway). Key: group id + impact-session date.
3. **Earnings same session**: all NIFTY_EARNINGS_* mapping to one impact session form
   one cluster at `max(w) + 0.05 × (n_heavy − 1)` capped at 0.45 — the sole additive
   exception, because five heavyweight prints in one evening genuinely stack
   (PROVISIONAL, revisit in Stage 6).
4. Distinct macro prints on the same session but different families (e.g. US_CPI and
   ECB_GC) are separate clusters — genuinely independent shocks.

## 6. Surprise Vulnerability (SV, 0–100)

Semantic: *if* a shock lands, how fragile is the current vol/market state — computed
from market state, independent of the calendar. `SV = 100 × mean(available component
percentiles)`, with each component a percentile in **[0,1]** over its normalisation
window; components UNKNOWN are excluded from the mean and listed; if more than 2 of the
core set are UNKNOWN, SV itself is UNKNOWN (never defaults LOW).

**Computable TODAY from audited services** (core set):

| Component | Source (exists today) | Direction |
|---|---|---|
| IV percentile | `feature_snapshot.iv_percentile` (252-obs window, computed in `compute_features`) | low IV ⇒ cheap-gamma fragility: use `1 − pct` **and** high-IV stress: use `pct`; component = `max(pct, 1 − pct)` distance-from-mid ×2 … PROVISIONAL: use `1 − pct` (short-vol seller's true vulnerability is being short cheap vol into an event) |
| VRP z-score | `feature_snapshot.vrp_z` → percentile of z | negative VRP (IV < subsequent RV risk) ⇒ fragile: `1 − pct(vrp_z)` |
| VIX level percentile | `india_vix_daily.close` vs trailing window (backtest convention: close strictly before entry, per `quant/validation.py`) | `pct` |
| VIX 5-session change | derived from `india_vix_daily` | `pct(Δ5)` |
| Term-structure slope | `feature_snapshot.ts_slope`, stored as `iv_atm − VIX` (near ATM IV minus the VIX proxy), so **positive = backwardation** (near IV above the index-vol proxy: an inverted, fragile curve) and negative = contango | inversion (backwardation) ⇒ fragile. With the stored sign that is **`pct(ts_slope)`** — a higher (more positive) slope ranks higher and scores more fragile (implemented in `fragility.py`; the earlier "`1 − pct`" wording assumed the opposite sign convention) |
| Skew richness | `feature_snapshot.rr_25_z` percentile | `pct(|z|)` |
| Realized-vol gap | `HARForecaster.forecast` / `EWMAForecaster.forecast` vs `iv_atm` — **only at dates where `authorise_point_forecast` passes** (both OOS_EVALUATED, trained_until 2026-11-11); otherwise this component is UNKNOWN, never a default | forecast RV ≥ IV ⇒ fragile |
| Liquidity stress | `check_strategy_liquidity` spread% vs caps | wide ⇒ fragile |
| Regime | `classify_regime` output mapped {low-vol trend: 0.3, …, vol-spike R5: 1.0} | direct |

**Source amendment (vol_feature_history).** The `feature_snapshot` sources above are
replaced, for every percentile component, by `vol_feature_history` (`bhavcopy_eod`,
method `vol_history_v1`; `backend/history/vol_features.py`, filled by
`python -m scripts.backfill_vol_history`), read only through `rows_before(db, D)`
(rows dated strictly before D, plain date). Both the 252-obs window and the ranked
previous-session observation come from that series alone; IV percentile, VRP z and
`rr_25_z` are recomputed in `fragility.py` from its raw `iv_atm` / `vrp` / `rr_25`
(compute_features' formulas), term structure is its `ts_slope` (`pct`), and the
realised-vol gap uses its `iv_atm`. Live intraday `feature_snapshot` values are not used
for SV percentiles: the pre-set validation passed the raw features against live but
failed the derived ones (iv_rank, iv_percentile, vrp_z, bf_25, rr_25_z) because live
derived values are ranked over only ~56 sessions of live history. VIX components stay on
`india_vix_daily`; the regime component still reads `feature_snapshot.regime`. If the
table is absent or empty, those components are UNKNOWN ("volatility history not
backfilled - run python -m scripts.backfill_vol_history"), never a fallback to the live
window.

**Deferred (not computable today — do NOT fake):** market breadth (no breadth data
exists anywhere in the app — scoped separately or dropped); true multi-expiry IV term
curve (only the near-IV-vs-VIX proxy exists); consensus dispersion / positioning
(needs `event_outcome_v2` consensus capture, Stage 6+); spot-forward basis percentile
(derivable from `ChainSnapshot.spot/forward` — cheap to add in Stage 4 if trivial,
else deferred).

## 7. Tail Risk (TR) — forecast engine only

TR is **not** a heuristic score. It renders exclusively what
`forecast_model_registry` authorises, via `authorise_point_forecast` /
`authorise_calibrated` (`latest_matching` for identity):

| Model (current registry rows, live DB) | Status today | TR display |
|---|---|---|
| RV_EWMA_V1 v1, RV_HAR_V1 v1 | OOS_EVALUATED (trained_until 2026-11-11) | **Validated-for-display** point RV forecasts at dates where `authorise_point_forecast` passes (≥ min_oos_obs with target windows ended before the decision date); *Provisional* before min_oos_obs accrues |
| STRESS_TRANSITION_3S_V1 (×2 configs) | REJECTED | **Research-only**: render "evaluated and rejected — pre-registered OOS criteria failed", with a link to metrics; **never the number as a forecast** |
| SHORT_STRIKE_TOUCH_V1 (×2) | REJECTED | same |
| NET_EV_PATH_V1 (×2) | REJECTED | same |
| any model with no matching registry row | — | UNAVAILABLE |

No CALIBRATED row exists today, so no probability/EV number is displayable at all.
The TR tile therefore currently shows: authorised RV forecasts (when authorised) +
three "Research-only (rejected)" entries. There is no TR 0–100 score until a
probability model reaches CALIBRATED; the composite treats TR as a state, not a number,
until then.

## 8. Calendar Confidence (CC, 0–100) and the composite

```
CC = 55·C_cov + 15·C_fresh + 15·C_health + 10·C_status + 5·C_cite
```

* `C_cov` ∈ {0,1}: PIT coverage of **every** gate-required type for every calendar day
  from the previous session through session D+N (N = the active profile's window),
  evaluated at the 15:00 IST decision instant — **exactly** `EventCalendar.covered()` /
  the gate's `covered_through_offset`. Binary on purpose: partial coverage of required
  types is a hard failure, same as the gate (A5+I5, fail-closed).
* `C_fresh` ∈ [0,1]: 1 at median `last_verified` age ≤ 7 days, linear to 0 at 35 days.
* `C_health` ∈ [0,1]: fraction of enabled sources in health OK (STALE = 0.5,
  BLOCKED/PARSE_FAILED = 0), minus 0.25 if any horizon warning is active
  (`covers_to` or source horizon within 15 sessions). Point-in-time: computed from
  fetch-log rows with `fetched_at ≤ T` only. Every enabled source counts here; only the
  sources feeding a gate-required type additionally block green (rule 5 below).
* `C_status` ∈ [0,1]: weight-weighted fraction of in-horizon events CONFIRMED/REVISED.
* `C_cite` ∈ [0,1]: fraction of in-horizon events with non-NULL `known_at`
  (the 46/363 known_at-NULL class counts against this, surfaced instead of silent).
  *As built:* "46/363" is a Stage 1 figure whose basis is not stated. The live
  `event_calendar_v1` has 383 rows, 1 with `known_at` NULL (UNION_BUDGET 2025-02-01;
  read-only query 2026-11-14; the same count is in the Stage 6 leakage audit).

CC is a confidence, not a risk: it is labelled with confidence wording only, never a
risk band word — **HIGH CONFIDENCE ≥ 85 · ADEQUATE 70–84 · INSUFFICIENT < 70**.

**Composite (iron-condor-specific) with never-hide-critical overrides**, evaluated in
this order — earlier rules cannot be overridden by later ones:

1. **`C_cov = 0` or `CC < 70` ⇒ composite = `RISK_ASSESSMENT_INCOMPLETE`.** No number,
   no band; the banner names the missing types/days. (This mirrors but does not replace
   the gate: the gate will independently reject.) Nothing outranks rule 1 — but it never
   hides a critical component: when SER (or its lower bound), SV or the holding period
   is EXTREME, the INCOMPLETE composite carries an **`extreme_component`** marker and
   its chip reads e.g. "INCOMPLETE · contains EXTREME SER 95".
1b. **Holding period: never hide an EXTREME before the exit — two tiers.** *PROVISIONAL
   operator decision (2026-11), to be tested in Stage 6 calibration.* The spec's
   requirement is that "a low overall score must not conceal an Extreme Scheduled Event
   Risk immediately before an open position's expiry". Held-to-exit exposure uses
   undecayed weights, so any FOMC/RBI/Budget inside a ~2-week hold reached EXTREME and
   the earlier blanket override read most Nov–Dec 2026 days EXTREME (no discrimination);
   the rule is narrowed to the sessions that matter most. A hold session is
   **EXTREME-grade** when its **own offset-0 events** — the noisy-OR of the clusters whose
   impact session is that session, never the look-ahead daily SER (which carries decayed
   weight from later events) — reach ≥ 80, and it is credited to its top contributor (the
   **EXTREME-grade event**); on the entry session an event published at or before the
   15:00 IST entry instant is excluded, exactly as in the held-to-exit exposure.
   * **(i) Full override.** An EXTREME-grade event on the **entry** session, or within
     the **last two sessions** up to and including the time-exit session ⇒ composite
     band EXTREME and never green, however low the selected day's own score
     (`rule_fired = "1b"`, `holding_period_extreme`); the reason names the event and its
     session (e.g. "Union Budget on exit session 2026-12-14"). The /risk/range row
     carries the same `holding_period_extreme` flag for the heatmap.
   * **(ii) Marker.** Otherwise, if the hold contains any EXTREME-grade event, or its
     held-to-exit exposure / max daily SER is EXTREME (or its lower bound ≥ 80), the
     composite keeps the band of rules 3–5 but is **never green**, and carries the
     mandatory, always-rendered marker `hold_extreme = {event, date, session_offset,
     value}` (plus the source, lower-bound flag and a detail string). Its display and
     chip read e.g. "LOW 19.2 · HOLD EXTREME FOMC 2026-12-09" in a non-green style; the
     /risk/range row carries `hold_extreme` and the heatmap day cell shows a distinct
     red corner marker. Rule 1 (INCOMPLETE) names it in `extreme_component` when no
     component is itself EXTREME.
2. Gate 13 verdict is always displayed verbatim next to the composite (REJECTED_EVENT_RISK
   with its offsets string, or pass) — the composite can never look calmer than the gate.
3. Any component in state UNKNOWN ⇒ composite band at best **UNKNOWN-capped**: shown as
   "≥ <band from known components> (component X unknown)" — never green/LOW. An SER
   whose H = 10 look-ahead is cut short by the end of the gate session list, or has
   days where a gate-required type is uncovered, is itself UNKNOWN (with a lower bound).
4. **Any component EXTREME (≥ 80) ⇒ composite EXTREME** regardless of the other
   components — an unknown one included (a critical component is never averaged away).
5. Otherwise numeric composite:
   `C = 100 × (1 − (1 − SER/100) × (1 − 0.5 × SV/100))` — SER floor-preserving
   (C ≥ SER always), SV amplifies but cannot alone create event risk; α = 0.5
   PROVISIONAL. TR enters as a state chip beside the band (and, once any probability
   model is CALIBRATED, as a pre-registered third factor — not before).

   | Band | Composite / SER / SV value |
   |---|---|
   | LOW | 0–19 |
   | MODERATE | 20–39 |
   | ELEVATED | 40–59 |
   | HIGH | 60–79 |
   | EXTREME | 80–100 |

   (The band is taken on the displayed, 0.1-rounded value; UNKNOWN is never LOW.)
   LOW renders green **only if** no override above fired, no rule 1b(ii) `hold_extreme`
   marker is present, every component is present, every in-horizon gate-required event
   is CONFIRMED-grade with no SOURCE_CONFLICT, and none of these feed-health blockers is
   active: (a) a source feeding a **gate-required** event type is not OK (the
   `source_id → event types` map is `confidence.SOURCE_EVENT_TYPES`; a source missing
   from it is assumed gate-feeding, and feed health that cannot be read at all blocks
   too), (b) any coverage horizon warning, (c) CC < 85 (below HIGH CONFIDENCE).
   Non-gate sources (BoE / BoJ / ECB, BEA) that are not OK lower `C_health` and so CC
   as before, but do not by themselves block green. Otherwise LOW renders neutral (not
   green).

## 9. Normalisation windows

All percentile components use a trailing window of **252 prior observations**
(matching the existing `iv_rank`/`iv_percentile` convention in `compute_features`),
strictly prior to the decision session (no same-day value in its own window). Minimum
120 observations, else that component is UNKNOWN. Windows are computed on
`feature_snapshot` / `india_vix_daily` history, which exist from 2021 — so backfilled
scoring starts 2021-07 at the earliest for full windows. No winsorisation beyond the
percentile transform itself.

*As built:* `feature_snapshot` starts 2026-07-27. The SV windows come from
`vol_feature_history` (2021-01-01 onward) and `india_vix_daily` (2021-01-04 onward).
Historically SV is measurable only from 2023-04-25: `liquidity_stress` is always
UNKNOWN, `regime` is UNKNOWN before 2026-07-27, and the realised-vol gap needs HAR
authorisation, which starts then (prereg §2.3). In the Stage 6 reconstruction, SV
state was OK on 836 of 1403 sessions.

## 10. Calibration plan (Stage 6 — what removes PROVISIONAL)

Pre-registered before any measurement (a `S7_PREREGISTRATION`-style doc,
`docs/EVENTCAL_PREREGISTRATION.md`, committed before the backfill runs):

1. **Reconstruction**: `scripts/eventcal_backfill.py` computes SER, SV, CC and the
   composite for every session 2021-02-15..2026-10-29 at the 15:00 IST instant using
   only `as_of()`-visible, non-hindsight data (leakage audit: zero rows with
   `first_discovered` or `known_at` after the instant; `backfilled`-without-PIT rows
   excluded).
2. **Targets** (all already in the DB): next-session `|log return|` and overnight gap
   from `daily_ohlc`; next-session realized vol (`yang_zhang`) vs same-day HAR forecast
   ratio; `s7_structure_sample` outcomes (`touched`, `first_touch_session`,
   terminal loss) joined on session_date.
3. **Pre-registered pass criteria (exact, two-sided honesty — a fail keeps PROVISIONAL):**
   * SER: Spearman IC(SER, next-session |return|) ≥ 0.15 with p < 0.01; top-decile
     mean |return| ≥ 1.8× bottom-decile; event-session vs non-event discrimination
     AUC ≥ 0.65.
   * SV: among sessions with SER < 25 (no scheduled event), Spearman IC(SV,
     next-5-session realized vol / HAR forecast ratio) ≥ 0.10, p < 0.05.
   * Composite: monotone non-decreasing decile curve of `s7_structure_sample` touch
     rate (isotonic violation ≤ 1 decile pair); CRITICAL-band structures touch at
     ≥ 2× the LOW-band rate. (CRITICAL is read as the **EXTREME** band, 80–100; prereg
     §0, CMP-2.)
   * CC: on sessions where the gate said "calendar incomplete", CC < 70 in 100 % of
     cases (consistency check — definitional, must be exact).
4. **Recording**: calibration results written append-only (either new rows in
   `forecast_model_registry` under kind `probability` for any calibrated band mapping,
   or a dedicated `eventcal_calibration_v1` append-only table) with config hash of all
   constants in §2–§8, so a constant change re-triggers PROVISIONAL automatically.
5. **Outcome**: per-indicator promotion only. E.g. SER may become VALIDATED while SV
   stays PROVISIONAL. Constants may be re-fit ONCE on the first half of the sample and
   tested on the second (split pre-registered); further tuning restarts the process.

**Outcome (measured 2026-11-14, `eventcal_calibration_v1` rows 1-4).** SER, SV and the
composite failed their criteria and stay PROVISIONAL. CC passed its definitional
consistency check and is VALIDATED with the scope "coverage consistency only". Rule 1b
stays PROVISIONAL. The pre-registration measured both halves, so the re-fit option in
item 5 is used up for the 2021-2026 sample (prereg §1.4): changed constants need a new
pre-registration and are tested only on sessions after its freeze. Numbers:
`HISTORICAL_EVENT_VALIDATION.md`.
