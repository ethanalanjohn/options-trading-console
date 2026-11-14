# Stage 6 pre-registration: calibration of the PROVISIONAL Calendar & Event Risk indicators

**Status: FROZEN 2026-11-14, before any backfill or measurement.** The sha256 of
this file is pinned in `backend/eventcal/calibration_contracts.py`
(`PREREG_SHA256`) and asserted by `tests/test_eventcal_calibration_contracts.py`.
It is also written on every `eventcal_calibration_v1` row. Any change to this
text is a new pre-registration: a new file, or a frozen amendment in the
`S7_PREREGISTRATION_A1` pattern, made before the run it governs. A criterion is
never edited after results are seen. If an indicator fails its criteria, it
keeps the label PROVISIONAL and its numbers are published (section 7). That is a
legitimate outcome of this study.

**Pre-commit amendment (2026-11-14).** Before this file was first committed, an
adversarial review raised ten issues. The operator decided each one, and this
text carries those decisions: the session-list disclosure (section 2.0), the
full bootstrap specification (section 4.0 and Appendix A), the event-time
approximation (section 2.2), the order of work and the single measured run
(sections 0 and 5), the SV target (section 3.3), rule 1b (sections 4.3 and 6),
the CMP-2 evidence note (section 4.3), the append-only insert guard (section
6), the run identity (section 6) and the C_cite label (section 2.4). No
criterion threshold, sample bound, split or scoring constant was changed.

**Outcome-blind authorship.** No relationship between any score and any outcome
was computed, printed or looked at while this document was written. That
covers returns, gaps, realised vol, touches and P&L. No correlation was run,
even as a sanity check. The only database facts consulted are on the input
side, all from a read-only `.backup` copy of the live DB taken on 2026-11-14:
table date ranges, the gate's schedule-document spans, registry statuses and
the count of RV_HAR out-of-sample target end dates. Section 2 quotes them.
The pre-commit amendment also consulted the following, all on the input side:

- the NIFTY bhavcopy trade-date list (dates only);
- whether `daily_ohlc` and `india_vix_daily` have a row on eight named dates
  (presence only, no value);
- the event times and time sources in `event_calendar_seed.toml`;
- the score-side summary of an outcome-blind reconstruction dry run on that
  copy (state, band and rule counts only; section 4.3 quotes one count).

That copy is stale and has been deleted (section 5).

**Binding sources.** This document is bound by the following:

- `EVENT_RISK_SCORING_METHODOLOGY.md`:
  - section 10, the calibration plan;
  - sections 1-9 as amended. The user's five display bands (LOW 0-19,
    MODERATE 20-39, ELEVATED 40-59, HIGH 60-79, EXTREME 80-100) replace the
    doc's older CRITICAL wording, and the two-tier rule 1b applies.
- `CALENDAR_EVENT_RISK_SPECIFICATION.md` section 7, Stage 6 acceptance (a)-(d).
- `CALENDAR_DATA_QUALITY.md`.

Nothing under `backend/rules/` changes. No gate, threshold, window or rule
version is an input that this study can alter. The scores remain display and
sizing context only. Gate 13 remains the sole trade blocker.

**Constants under test.** `calibration_contracts.scoring_config()` is the
canonical JSON of every scoring constant of methodology sections 2-8, as the
shipped code holds them:

- **SER:** the base importance table, aliases, status factors, H = 10,
  half-life 3, w_max 0.99, untimed ×0.95, earnings step and cap, FOMC SEP
  bonus, the ±3-day and 30-minute conflict rules, and the related-event groups.
- **SV:** 252/120 windows, max 2 UNKNOWN core components, the core list, the
  regime map, Δ5, the z minimums, the lookback and the vol-history method.
- **CC:** weights 55/15/15/10/5, CC_MIN 70, green 85, the freshness ramp
  7→35 days, the health values and the horizon penalty.
- **Composite:** α = 0.5, the EXTREME floor 80, the bands, and the profile
  windows 1/2/3.
- **HAR forecaster:** `RV_HAR_V1` v1, config hash `912908cf5eae…`,
  `min_oos_obs_before_decision` 250.

Its sha256 at freeze (scratch HEAD 901afa8, Stage 4 as deployed) is:

`CONSTANTS_HASH_AT_FREEZE = 30b0761d76dc5af91d75d390b6d815b82547f537aa86e6c1381ed57e27ecf968`

A run refuses to start when the code's hash differs
(`check_constants_under_test`). If a constant in that set changed for a reason
unrelated to outcomes (for example a Stage 5 merge), the change must be listed
in a frozen amendment before the run. Each changed constant must be named with
its old and new value.

## 0. Common conventions

| Item | Rule |
|---|---|
| Indicators under test | Scheduled Event Risk (SER), Surprise Vulnerability (SV), the iron-condor Composite, and Calendar Confidence (CC). Tail Risk is **not** calibrated here: it renders `forecast_model_registry` states only (methodology section 7) and has no constant in the hashed set. |
| Bands | The five user bands on the displayed, 0.1-rounded value, via `scoring.band_of`. Wherever methodology section 10.3 says **CRITICAL**, this document reads **EXTREME (80-100)**. No other band word is used. |
| Decision instant | `T(D) = service.decision_ts(D)`, which is 15:00:00 IST on decision session D (live locked rule config version 4). |
| Session list | `service.gate_session_list(db, through)`. This is the gate's own list: bhavcopy trade dates ∪ ok live-snapshot days ∪ trading days of the complete calendar years. Offsets k and "next session" are positions on this list. It is the **realised** trade-date list, used as a proxy for the annual holiday circular (section 2.0). |
| Decision sessions | Sessions D on the list with `rules.experiment.special_session(D) is None`. Diwali Muhurat sessions from the cited `MUHURAT_SESSIONS` list are therefore excluded. No date is added from memory. Any other irregular session the gate treats as a decision session is kept, exactly as the gate keeps it. |
| Code under test | The shipped functions only, called per D with `now = T(D)` on one `scoring.Inputs`: `build_context`, `daily_ser(ctx, D)`, `surprise_vulnerability_component`, `calendar_confidence` (the C_cov part, section 2.4), `gate13_verdicts`, `holding_summary` (with the one substitution in section 2.5) and `composite`. No formula is re-implemented in the backfill. A defect found later is corrected in code and handled by an amendment and a re-run. It is never patched in the analysis. |
| Score values | The `score` field each function returns (0.1-rounded, the displayed value) and its `state`. The `score_raw` field is not used. |
| Prices | `daily_ohlc` NIFTY: open `O_s`, close `C_s`. Returns are `r_s = ln(C_s / C_{s−1})` on consecutive rows of the series. A target that needs a missing price is **unavailable** for that D: it is counted and never interpolated. |
| Data | A `sqlite3 .backup` copy of the live DB, taken **after** this file is committed. The reconstruction is re-run on that copy from the committed tree, and phase B measures exactly **one** reconstruction `run_key`, the one that run produces (section 5). Its provenance is recorded (section 6). The live DB is never written. |
| Randomness | One generator per seed label: `numpy.random.Generator(numpy.random.PCG64(seed))` with `seed = int.from_bytes(sha256(label.encode("utf-8")).digest()[:8], "big")`. Every label is listed in Appendix A, and the draw and call order are fixed in section 4.0 (`calibration_contracts.seed_for`, `rng_for`, `stationary_resample`). The report reproduces bit-for-bit from the same copy and the same numpy version, which is recorded (acceptance (c)). |
| Libraries | numpy and scipy, both already in requirements.txt. No new dependency. |

## 1. Sample

1. **Range.** Every decision session D with 2021-02-15 ≤ D ≤ 2026-10-29. This is
   the `s7_structure_sample` range, which holds 1178 rows, one per
   `session_date`, built by `backend/forecast/s7_data.py` under
   `IRON_CONDOR_V1_BALANCED@v4#4e570b76b7a3`. Each D is evaluated at `T(D)`.
2. **Exclusions by construction.** These are listed and counted, never dropped
   silently:
   - (a) special sessions (`special_session(D)` not None);
   - (b) for the return targets only: a D whose next session is a special
     session, or whose required closes or open are missing.
3. **UNKNOWN is reported, never dropped silently.** Every exclusion is counted
   by reason, per indicator and per half. Each criterion treats UNKNOWN as
   follows:

| Criterion family | Treatment of UNKNOWN / unavailable |
|---|---|
| SER (IC, tails, AUC) | SER state UNKNOWN is **excluded**. SER is UNKNOWN when the look-ahead from the previous session through D+10 contains a day a gate-required type does not cover at T, or when the session list ends early. The count is reported. One example is expected from the schedule spans: the UNION_BUDGET schedule gap of 2024-02-10..2024-07-05. A **sensitivity** run that substitutes `score_lower_bound` is reported but is not a criterion. Unavailable target: excluded and counted. |
| SV | Excluded when SV is UNKNOWN (> 2 core components UNKNOWN), when SER is UNKNOWN (membership of SER < 25 cannot be established), or when the target is unavailable. Each is counted. |
| Composite deciles | Only sessions with composite state `OK` (a number) are used. `RISK_ASSESSMENT_INCOMPLETE` and state `UNKNOWN` are excluded and counted. The count of `extreme_component` markers among the INCOMPLETE sessions is reported. |
| Composite EXTREME vs LOW | EXTREME = every composite whose `band` is EXTREME, in any state. That includes rule 1b(i), rule 3 with an EXTREME floor, rule 4 and rule 5 ≥ 80. LOW = state `OK` and band LOW (rule 5), with or without the rule 1b(ii) marker. The marker split is reported. UNKNOWN without an EXTREME band, and INCOMPLETE, are in neither group (UNKNOWN is never LOW). They are counted. |
| Composite (both) | Excluded when there is no `s7_structure_sample` row for D or when `touched` is NULL. Counted. |
| CC | C_cov is binary from the gate and cannot be UNKNOWN. A (D, profile) pair where the gate's window itself is unavailable (no previous session, D not in the list) counts as gate-incomplete (section 4.4). |

4. **Halves.** The split date is fixed in advance at the calendar-year boundary
   nearest the calendar midpoint of the range, which is 2024-01-06:
   - **FIRST HALF:** D ≤ 2023-12-31;
   - **SECOND HALF:** D ≥ 2024-01-01.

   **No re-fit is planned under this pre-registration.** The shipped constants
   (`CONSTANTS_HASH_AT_FREEZE`) are evaluated on the **whole sample**, which
   decides the verdict. Every statistic and every criterion is also computed
   and **reported for each half**, marked "would pass / would fail". The halves
   have no veto.

   This run measures both halves, so methodology section 10.5's single
   "re-fit on the first half, test on the second" option is **used up** for
   this sample. Any later change of constants needs a new pre-registration,
   and it is tested only on decision sessions dated **after that
   pre-registration's freeze date** (a forward holdout). The 2021-2026 sample
   is never re-used to test changed constants.

## 2. Point-in-time data basis (stated honestly)

### 2.0 The session list is the realised trade-date list (a stated approximation)

For D < 2025 the gate's session list is the set of realised NSE trade dates:
the NIFTY bhavcopy dates, which run through 2026-11-13. For 2025 and 2026 it is
that set ∪ the `feed.calendar` trading days. The 2025 and 2026 holiday lists in
`feed.calendar` were reconciled on 2026-11-09 against the realised daily bars,
so they too equal the realised list. In both cases the list is a proxy for
the annual holiday circular that a decision-maker had at T(D). It is not that
circular. The difference is the closures the exchange announced at short
notice, which a list built at T(D) could not have contained. Offsets 0..10,
the SER look-ahead, the gate window and "next session" all count positions on
this list. Near such a closure they therefore use information from after T(D).
This is a disclosed leak in the session dates only. It carries no price or
event information.

**Enumeration (repo data only).** Every weekday from 2021-01-01 to 2026-11-13
with no NIFTY bhavcopy row was listed and compared with the exchange's annual
holiday lists. The repo holds `feed.calendar`'s lists for 2025 and 2026 only.
For 2021-2024 the comparison is made by date against the published annual
lists, which are not saved in the repo. The scan found 85 such weekdays and no
weekend session. All but the dates below are festival or national holidays of
the annual-circular kind.

| Date | Kind | Announced |
|---|---|---|
| 2023-06-29 (Thu) | Unscheduled shift: the annual list's Bakri Id holiday of Wed 2023-06-28 was moved to 06-29. 06-28 traded. | Late June 2023, days before. The exact circular date is not saved in the repo. |
| 2024-01-22 (Mon) | Ad-hoc closure: Ram Mandir pran pratishtha, a Maharashtra public holiday. The Saturday 2024-01-20 special session is not in the bhavcopy or `daily_ohlc` and is not on the list. | Fri 2024-01-19, one trading day before. |
| 2024-05-20 (Mon) | Ad-hoc closure: Lok Sabha polling in Mumbai. | Before the day. The date is not saved in the repo. |
| 2024-11-20 (Wed) | Ad-hoc closure: Maharashtra Assembly polling. | Before the day. The date is not saved in the repo. |
| 2026-01-15 (Thu) | Ad-hoc closure: Maharashtra municipal elections. This is the one ad-hoc addition in `feed.calendar` (`_HOLIDAYS_2026`). There are no runtime `add_holiday` calls. | Before the day. The date is not saved in the repo. |

These five dates are frozen as `calibration_contracts.ADHOC_CLOSURES`.

**A missing file, disclosed separately.** 2021-03-30 (Tue) has no NIFTY
bhavcopy rows, but `daily_ohlc` and `india_vix_daily` both have the date. The
exchange traded that day, and the list (D < 2025) omits it. It is not a
closure. It is frozen as `MISSING_FILE_NON_SESSIONS`, and its window counter is
reported, but it is not part of the sensitivity below. 2021-03-30 is therefore
not a decision session. The gate also omits it, and the gate's behaviour is
what is under test.

**Audit counter (reported only, never an abort).** For every decision session
the reconstruction records `adhoc_closures_in_window`: the number of
ADHOC_CLOSURES dates c with `prev(D) < c < s(D+10)`. Here prev(D) is the
previous listed session and s(D+10) is the session at offset 10, or the last
listed session if the list ends sooner. It also records
`missing_file_days_in_window` in the same way. The run reports the number of
decision sessions with a nonzero counter, overall and per half.

**Sensitivity (reported only, not a criterion).** SER-1, SER-2 and SER-3 are
recomputed on the sample with every session whose `adhoc_closures_in_window >
0` excluded. The seed labels carry the suffix `@NOADHOC`. The results are
reported beside the primary criteria and never decide a verdict.

### 2.1 event_v2 is hindsight for every historical session

All 239 `event_v2` heads and 296 `event_revision_v2` revisions were first
recorded between 2026-11-13 16:22 and 16:35 UTC by the live ingest. None is
`backfilled`, and every `known_at` is NULL. Under `store.as_of` the rule
"first revision `recorded_at` ≤ T" holds, so none of them exists at any
`T(D)` ≤ 2026-10-29 15:00 IST. They are **hindsight and excluded**, by the
shipped code path (`Inputs.as_of(T)`). The backfill also asserts, for every D,
that `_v2_events` returned zero rows. If any event_v2 row is visible at a
historical T, the run **aborts**. This pre-registration covers the v1-only
basis and nothing else.

The same holds for `event_fetch_log_v2`, whose 27 rows were all fetched on
2026-11-13.

### 2.2 Historical SER uses only the gate's v1 calendar, which covers the seven gate types

Historical SER is computed from `event_calendar_v1` / `event_schedule_doc_v1`
through `service.gate_calendar` → `EventCalendar`, at T:

- **Events:** `known_events(T)`, meaning `known_at ≤ T` and not withdrawn at or
  before T (the gate's `known_by` discipline). They are scored with status
  CONFIRMED, per `scoring._v1_events`.
- **Coverage:** `covered(type, day, T)`, meaning a schedule document with
  `published_at ≤ T` that covers the day.

**Event times are as recorded, a stated approximation.** An event's
`event_ts` decides its impact session. For some v1 rows the time of day was
taken from a source posted **after** the row's `known_at`. The date was
citable at `known_at`, but the time was not. The affected rows, from
`event_calendar_seed.toml`, are:

- **IN_CPI: 56 rows,** event dates 2020-11-12..2025-06-12 (the 2020-11..2024
  releases and the first half of 2025). The 17:30 or 16:00 IST time comes from
  the PIB release of 2024-11-05, and every one of these rows has `known_at`
  before that.
- **US_FOMC: 32 rows,** the 2021-2024 meetings. The 14:00 ET time comes from
  the Federal Reserve release of 2024-08-09. The schedule documents of these
  rows were published 2020-07-02..2023-06-23.
- **UNION_BUDGET: 2 rows,** 2021-02-01 and 2022-02-01. The 11:00 IST time comes
  from PIB items posted after the date's first citation. The 2026-02-01 time
  comes from the same item as the date and is not affected.

The primary SER uses the times as recorded. **Sensitivity (reported only, a
secondary):** SER is recomputed in the same reconstruction run with every v1
event's `event_ts` set to None. The shipped untimed rules then apply: the
event lands on the session of its event date (or the next session), with the
×0.95 untimed haircut. The reconstruction stores this as
`ser_untimed_state`, `ser_untimed_score` and `ser_untimed_clusters_json`.
SER-1..SER-3 are reported under it, with seed labels suffixed `@UNTIMED`. It
is not a criterion.

Rows with NULL `known_at` (1 UNION_BUDGET row) are invisible. They are
counted, as in C_cite. This is the data-quality "citable known_at ≤ T" rule
for rows entered from historical records. The v1 rows have no
`first_discovered` column in Stage 4. Their visibility rests solely on the
cited `known_at` and `published_at`, and each row's citation is the source
URL it was read from.

The v1 calendar contains only the **seven gate types**: RBI_MPC, IN_CPI,
UNION_BUDGET, US_FOMC, US_CPI, US_NFP, IN_ELECTION_RESULT. The live SER also
scores non-gate events from event_v2: ECB_GC, BOE_MPC, BOJ_MPM, US_GDP/US_PCE
(BEA) and IN_GDP/IN_IIP/IN_WPI (MoSPI), plus the manual categories. Therefore:

- **This calibration validates "SER on gate-type events" only.** A pass leaves
  every non-gate base weight in section 2 PROVISIONAL. That covers ECB_GC 0.20,
  BOE_MPC 0.10, BOJ_MPM 0.30, US_GDP/US_PCE 0.25, IN_GDP 0.20, IN_WPI/IN_IIP
  0.08, STATE_ELECTION_RESULT, the earnings types, GST_COUNCIL, OPEC_MINISTERIAL
  and INDEX_RECONSTITUTION.
- **The section 5 rules that only non-gate events exercise are not tested.**
  These are the earnings additive rule and the BEA, IN_CPI/IN_IIP and
  budget/economic-survey families.
- **Status factors other than CONFIRMED are not tested,** because v1 rows have
  no lifecycle. The SOURCE CONFLICT downgrade is not tested either.

### 2.3 SV is point-in-time by construction

SV is computed by `fragility.surprise_vulnerability` on the copy. It reads
`vol_feature_history` (method `vol_history_v1`, 2021-01-01..2026-11-13, 1446
rows) only through `rows_before(db, D)`, and `india_vix_daily` (from
2021-01-04) only for dates before D. Two more inputs apply:

- **regime:** reads `feature_snapshot`, whose NIFTY rows start 2026-07-27. It is
  therefore UNKNOWN before then.
- **liquidity_stress:** always UNKNOWN in Stage 4.

The realised-vol-gap component exists only where `authorise_point_forecast`
passes at D. It passes against registry row #2 (`RV_HAR_V1`, OOS_EVALUATED),
whose 250th out-of-sample target end date is 2023-04-24. Authorisation is a
pure count of OOS target windows that ended before D. The windows come from
the walk-forward evaluation, so authorisation is computable point-in-time,
although the registry row itself was written in 2026-11. It is stated here,
not hidden.

**Expected consequence.** Before 2023-04-25, three core components (liquidity,
regime and realised-vol gap) are UNKNOWN, so SV is UNKNOWN. SV is therefore
expected to be measurable only from 2023-04-25 onward. The regime component
joins from 2026-07-27. The component mix per session is recorded, and the mix
per half is reported.

### 2.4 Calendar Confidence has no point-in-time history except C_cov

C_fresh and C_health come from `event_fetch_log_v2` and verification
revisions, which begin on 2026-11-13. At every historical T,
`confidence.health_is_pit` is False. Those components **cannot be
reconstructed** and are not reconstructed.

The **historical CC is the coverage component only:**

`CC_hist(D, profile) = 55 · C_cov(D, profile) + 45`

This is the largest value CC can reach given the reconstructed C_cov. The
other four components are taken at their best value of 1.0, which is an upper
bound. C_cov is the gate's own answer: `service.coverage(...)
covered_through_offset ≥ N`, with N = 1/2/3 for RELAXED_P1/BALANCED_P1/STRICT_P1.
So `CC_hist < 70 ⟺ C_cov = 0`.

The historical composite applies rule 1 with `CC_hist`. That means rule 1
fires iff C_cov = 0. The backfill passes `composite()` a CC dict whose score is
`CC_hist` and whose C_cov component is the exact PIT one.

C_status and C_cite **are** computable from v1 rows. Their reconstructed
values are reported as secondary information, but are deliberately not part of
`CC_hist`, which is coverage-only. **C_cite is labelled hindsight-inclusive**
wherever it is reported. Every citation URL behind it was collected in 2026,
so at T(D) it judges citability with today's citation set. **Green rendering (`_green_blockers`) is not
reconstructed and is not tested.**

### 2.5 Holding period (composite rule 1b): the one sanctioned substitution

The live `holding_period` takes its candidate expiry from the latest
chain-snapshot expiry tick. That is not point-in-time for history. For a D
with an `s7_structure_sample` row, the backfill passes
`{"state": "OK", "entry_session": D, "expiry": row.expiry, "exit_session":
row.time_exit_session, "expiry_projected": False}` in its place. Everything
downstream is the shipped math, unchanged:

- truncated daily SERs over [D, E];
- `extreme_grade_events`;
- the held-to-exit exposure;
- `holding_extreme`;
- `hold_extreme_marker`.

The row's expiry comes from the same frozen DTE rule: 11-17 calendar days,
closest to 14, ties to the later expiry. It is the structure whose touch is
measured, so the holding period and the target share one span.

A D with no row gets holding period UNAVAILABLE, so rule 1b cannot be
evaluated. Such a D is outside every composite criterion anyway.

### 2.6 Leakage audit (acceptance (a), (b))

For every D the backfill records the counts below. **All must be zero, or the
run aborts with no recordable result:**

- v1 events used with `known_at > T` or `known_at` NULL, or withdrawn at or
  before T;
- schedule docs used with `published_at > T`;
- event_v2 rows visible;
- `vol_feature_history` / `india_vix_daily` / `feature_snapshot` rows dated
  ≥ D read by SV;
- HAR bars dated ≥ D used in any score.

The section 2.0 counters (`adhoc_closures_in_window`,
`missing_file_days_in_window`) are **reported only**. They are not leakage
counters and never abort a run.

`event_outcome_v2` actuals, populated in Stage 6 from cited records, are
**not** an input to any score and **not** used by any criterion here. Using
them for a surprise or consensus criterion needs its own pre-registration.

## 3. Targets (exact definitions)

The targets are labels. They use data after T by construction and are never
joined into a score.

Let `n(D)` be the next session after D on the gate list. Let `s_0 = D, s_1, …`
be the consecutive `daily_ohlc` NIFTY dates from D onward.

1. **Next-session absolute return.** `y1(D) = |ln(C_{n(D)} / C_D)|`. It needs
   `n(D)` to be the next `daily_ohlc` date after D, with both closes present.
   This is the target of every SER criterion.
2. **Overnight gap.** `g(D) = |ln(O_{n(D)} / C_D)|`. **This is reported only, not
   a criterion**, because methodology section 10.3 attaches no criterion to it.
   It reports Spearman IC(SER, g) with its p-value, and the top and bottom
   group means.
3. **Next-5-session realised vol over the same-day HAR forecast** (the SV
   target). This is methodology section 10.2's "next-5-session realized vol
   (yang_zhang) / same-day HAR forecast".
   - **Realised:** `YZ5(D) = quant.realized.yang_zhang(rows s_0..s_5,
     window=5, annualize=252)`. It is the Yang-Zhang vol over the five series
     sessions **after** D (s_1..s_5), with C_D as the first previous close.
     The function returns an annualised decimal, `sqrt(252 · σ²_YZ,daily)`.
   - **Forecast:** `HAR5(D) = HARForecaster.forecast(bars_≤D, s_1, h=5)`.
     This is the rules-toml primary `RV_HAR_V1` (c2c, lags 1/5/22, expanding,
     min_train 250), built by `forecasters_from_rules_toml()` on
     `load_daily_bars` restricted to bars dated **on or before D**. It is the
     forecast made at D's close for s_1..s_5, the "same-day HAR".
   - **Target:** `ρ5(D) = YZ5(D) / sqrt(252 · HAR5(D).var_daily)`.
     **Annualisation is consistent.** The numerator is annualised inside
     `yang_zhang` with 252. The denominator annualises the forecast's mean daily
     variance with the same 252. It does not use `vol_ann`, which would depend
     on the forecaster config's `annualize`. The ratio therefore equals the
     ratio of daily vols, and the factor cancels.
   - **The HAR forecast is a normaliser inside the target, not an input to
     SV.** SV still reads only data dated before D (sections 2.3 and 2.6). The
     denominator uses D's close, which is after T(D), but it lives only inside
     the label, as every target does.
   - **Rationale:**
     - It matches the methodology wording on all three points: the next five
       sessions, Yang-Zhang, and the same-day HAR.
     - Realised and forecast cover the same five sessions, s_1..s_5, and both
       are cut at the same information set (C_D).
     - The pre-commit draft used close-to-close over D..D+4. That window
       included the 09:15-15:30 move of D itself and departed from the
       methodology's estimator. Measuring the sessions strictly after the
       decision session is the plain reading of "next-5-session".
   - **Reported secondary (not a criterion):** the earlier close-to-close
     version, `ρ5_c2c(D) = sqrt(RV5(D) / HAR5_<D(D))`. Here
     `RV5(D) = (1/5) Σ_{j=0..4} r²_{s_j}` over D..D+4 (C_{D−1}→C_{s_4}), and
     `HAR5_<D(D) = HARForecaster.forecast(bars_<D, D, h=5).var_daily`. This is
     the window convention under which `RV_HAR_V1` was out-of-sample
     evaluated. Its IC carries the seed labels `SV-1.IC@C2C`.
   - **Authorisation gating.** The denominator does **not** require
     `authorise_point_forecast`. It is a deterministic point-in-time
     normaliser inside a label, and authorisation governs the display and
     gate use of the forecast. It requires only HAR's own availability
     (`fc.available`, which needs ≥ 250 training origins). The IC on the
     authorised subset (registry row #2, 250 OOS ends before D) is reported
     under `SV-1.IC@AUTH`. Section 2.3 expects every SV-known session before
     2026-07-27 to be authorised anyway.
   - **Unavailable:** any of the six bars s_0..s_5 missing (open, high, low or
     close), `yang_zhang` returning NaN, or HAR unavailable. Each is counted.
4. **Touch outcome** (the composite target). Join `s7_structure_sample` on
   `session_date = D` exactly. The table's primary key is `session_date`, so
   there is exactly one structure per session. That structure is the frozen
   IRON_CONDOR_V1 selector's condor, built on that session's bhavcopy, with
   its own `expiry` and `time_exit_session` E.
   - **Target:** `touched ∈ {0, 1}`, meaning any session in [D+1, E] with
     `L ≤ K_p` or `H ≥ K_c` (S7 pre-registration section 2.1). NULL is
     excluded and counted.
   - **Reported only:** `first_touch_session` as the offset from D, and terminal
     breach `1{terminal_close < short_put or > short_call}`.

## 4. Pass criteria (methodology section 10.3, exact) and inference

### 4.0 Common statistics

**Spearman IC.** The Pearson correlation of average ranks
(`scipy.stats.rankdata(method="average")`), so ties get mid-ranks. If either
variable is constant on the sample, the IC is undefined and the criterion
**fails**.

**Inference.** One method for every IC p-value: a **centred stationary
bootstrap** (Politis-Romano 1994), implemented as
`calibration_contracts.run_bootstrap`. It runs on the full chronological index
of the scope's decision sessions, including sessions later excluded. The scope
is the whole sample, or one half for the half-level numbers. Positions are
0..n−1 in date order.

- **Parameters:** mean block length **L = 21 sessions**, circular wrap,
  **B = 9,999** resamples. The reported block-length variants are L = 10 and
  L = 42, for IC p-values only.
- **The draw (exact).** Each label gets one generator,
  `rng = numpy.random.Generator(numpy.random.PCG64(seed))`, with
  `seed = int.from_bytes(sha256(label.encode("utf-8")).digest()[:8], "big")`.
  For b = 0, 1, …, B−1 in order, one resample is built from that same
  generator:
  1. `start = rng.integers(0, n)`, i.e. U{0..n−1};
  2. `length = rng.geometric(1/L)`, i.e. Geometric(p = 1/L) on {1, 2, …};
  3. append positions `start, start+1, …, start+length−1`, each mod n;
  4. repeat 1-3 until n positions are held, truncating the last block.

  There are exactly two generator calls per block, in the order start then
  length. No other call touches the generator. Implementation:
  `stationary_resample` and `stationary_resamples`. The first ten positions of
  the first resample of label `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC|L21` with
  n = 1178 are pinned by a test.
- **Per resample:** the statistic is recomputed on the sessions at the
  resampled positions (duplicates kept) after applying the same inclusion
  rules: state, subset, target availability, and for `@NOADHOC` the window
  counter. The observed statistic T is the same function on positions 0..n−1.
- **Undefined resamples.** A resampled statistic is **undefined** in any of
  these cases:
  - fewer than 30 valid pairs;
  - a variable with zero variance (constant ranks), so the IC is undefined;
  - `v_lo ≥ v_hi`, or mean(y1 | B) = 0, for the tail ratio;
  - an empty class for the AUC;
  - an empty group for a rate ratio;
  - any non-finite value.

  For a p-value, an undefined resample **counts as an exceedance**. This is
  the conservative choice: it can only raise p. For a CI, undefined resamples
  are left out of the quantiles. In both cases their number (`n_undefined`) is
  reported for every label.
- **Two-sided centred p** (IC statistics only):
  `p = (1 + #{b : T*_b undefined or |T*_b − T| ≥ |T|}) / (B + 1)`. The centred
  replicate is `T*_b − T`, the bootstrap deviation around the observed IC.
  Centring makes its spread approximate the null distribution of IC around
  zero (Hall-Wilson). The smallest attainable p is 1e-4. If T itself is
  undefined, there is no p and the criterion **fails**.
- **95 % percentile CI:** `numpy.quantile(defined T*_b, [0.025, 0.975],
  method="linear")`, from the L = 21 resamples of the statistic's own label.
  A vector statistic gets one CI per component: the two rates and their
  ratio for CMP-2 and rule 1b, and the two group means and their ratio for
  SER-2.
- **Seed labels.** The label is
  `"EVENTCAL_CALIBRATION_V1|<scope>|<statistic>|L<L>"`, with scope ALL, H1
  (D ≤ 2023-12-31) or H2 (D ≥ 2024-01-01). There are two kinds of statistic:
  - **IC statistics,** at L21, L10 and L42, each giving a p-value. The CI comes
    from L21. They are:
    - `SER-1.IC`, plus `@LB`, `@NOADHOC` and `@UNTIMED`;
    - `SER.GAP.IC`;
    - `SV-1.IC`, plus `@C2C` and `@AUTH`.
  - **CI-only statistics,** at L21 only. They are:
    - `SER-2.TAILRATIO` and `SER-3.AUC`, each with the same three variants;
    - `CMP-2.RATES#<profile>`;
    - `R1B-I.RATES#<profile>`;
    - `R1B-II.RATES#<profile>`.

  That makes 41 labels per scope and **123 in all**. They are listed exactly
  in Appendix A, in `seed_labels()` order. No other label may be used. CMP-1
  is a count of violations and is not bootstrapped.
- **Why this method:**
  - Next-session |returns| show volatility clustering.
  - SER is serially dependent by design (10-session look-ahead with decay).
  - The SV target windows of adjacent sessions overlap by four sessions.
  - Its subset (SER < 25) is non-contiguous, which rules out HAC on a gapped
    series. Resampling the full index and selecting the subset afterwards
    handles it naturally.
  - L = 21 sessions (about one month) exceeds both SER's 10-session
    dependence and the 5-session overlap, and spans the monthly macro
    release cycle.
  - The value is fixed here, not chosen from the data.
- **Reported, not criteria:**
  - p at L = 10 and L = 42;
  - the naive t-approximation p from `scipy.stats.spearmanr`;
  - a 95 % percentile CI for every bootstrapped statistic;
  - the SER sensitivities `@LB` (section 1), `@NOADHOC` (section 2.0) and
    `@UNTIMED` (section 2.2);
  - the SV secondaries `@C2C` and `@AUTH` (section 3.3);
  - every statistic per half.

### 4.1 SER: all three criteria must pass (sample: SER state OK, y1 available)

| # | Criterion | Exact definition | Required |
|---|---|---|---|
| SER-1 | Spearman IC(SER, y1) | Section 4.0 | IC ≥ 0.15 **and** two-sided bootstrap p < 0.01 |
| SER-2 | Top/bottom tail ratio | Let n be the sample size, m = ⌈0.10·n⌉, and x the SER values ascending. `v_lo = x_(m)` and `v_hi = x_(n−m+1)`. Bottom group B = {SER ≤ v_lo}, top group T = {SER ≥ v_hi}. Ties are never split: the whole tie mass at a boundary joins its group, so a heap of identical SER values, at 0 or anywhere else, is one indivisible group. Group sizes are reported. If `v_lo ≥ v_hi` the indicator does not separate the tails, and the criterion **fails**. | mean(y1 \| T) ≥ 1.8 × mean(y1 \| B) |
| SER-3 | Event-session discrimination AUC | Label E(D) = 1 iff the SER evaluation of D contains a cluster with `offset = 1` (impact session n(D), the session whose return is y1) and w_c > 0. Otherwise E(D) = 0. AUC = P(y1 of a random E = 1 session > y1 of a random E = 0 session), with ties counted as ½ (Mann-Whitney U / (n₁n₀)). This reads section 10.3's "event-session vs non-event discrimination" as: do the sessions SER marks as event-impact sessions realise larger moves. If either class has fewer than 30 sessions, the criterion is **not passed**. | AUC ≥ 0.65 |

**SER sensitivities (reported only).** SER-1..SER-3 are also computed under
`@LB` (`score_lower_bound` substituted for UNKNOWN sessions), `@NOADHOC`
(section 2.0) and `@UNTIMED` (section 2.2), with the same definitions and
thresholds. They are shown as "would pass / would fail" and never change the
verdict.

### 4.2 SV (sample: SER state OK and SER < 25.0, SV state OK, ρ5 available)

| # | Criterion | Required |
|---|---|---|
| SV-1 | Spearman IC(SV, ρ5) on the subset, with p from the section 4.0 bootstrap. The SER < 25 subset is selected inside each resample. | IC ≥ 0.10 **and** two-sided p < 0.05 |

If the subset has fewer than 100 sessions, SV-1 is **not passed** (insufficient
evidence).

### 4.3 Composite: per profile (RELAXED_P1, BALANCED_P1, STRICT_P1); the indicator passes only if **every** criterion passes for **all three** profiles

The composite number and band do not depend on the profile except through
rule 1 (C_cov, window N). Requiring all three is the conservative reading.

| # | Criterion | Exact definition | Required |
|---|---|---|---|
| CMP-1 | Monotone decile touch-rate curve | Sample: composite state OK and `touched` known. Bins are on the composite `score`, by mid-rank: `bin = min(10, max(1, ⌈10 · avgrank / n⌉))`, so tied values always share a bin. Touch rate per bin. A **violation** is an adjacent pair of non-empty bins (j, j′) with j < j′ and nothing non-empty in between, where `rate_j′ < rate_j` (any strict decrease, no tolerance). This is section 10.3's "isotonic violation ≤ 1 decile pair". With fewer than 5 non-empty bins the criterion is **not passed**. | violations ≤ 1 |
| CMP-2 | EXTREME vs LOW touch rate (section 10.3's CRITICAL **is EXTREME**) | EXTREME and LOW groups as in section 1. Rates = mean(touched). With fewer than 30 structures in either group, the criterion is **not passed**. | `rate_EXTREME ≥ 2 × rate_LOW` **and** `rate_EXTREME > rate_LOW` |

**Rule 1b check (reported, not a promotion criterion).** Methodology rule 1b is
a "PROVISIONAL operator decision, to be tested in Stage 6". Its EXTREME
sessions are already inside the CMP-2 EXTREME group. The following are
reported in addition, per profile, with bootstrap CIs:

- the touch rate of the rule 1b(i) structures against LOW-band structures with
  no marker;
- the rate of rule 1b(ii)-marked structures against unmarked structures of the
  same band.

These numbers are shown beside rule 1b in the UI whatever the composite
verdict.

**Rule 1b stays PROVISIONAL.** Both tiers, rule 1b(i) and the rule 1b(ii)
marker, keep the label PROVISIONAL **whatever the COMPOSITE verdict**, because
no criterion for rule 1b is pre-registered here. Its touch rates are reported
only. A COMPOSITE VALIDATED label never extends to rule 1b.

**CMP-2 is expected to be insufficient evidence (frozen note).** The
outcome-blind reconstruction dry run on the pre-commit copy counted only
about **8** composite sessions per profile with state `OK` and band LOW. That
is a score-side count (section 1), and it is below CMP-2's floor of 30. CMP-2
is therefore expected to return "not passed (insufficient evidence)", and
**COMPOSITE cannot be promoted under this pre-registration.** The LOW
definition is **not** changed. Widening it now, after the band counts were
seen, would choose a criterion around the data. CMP-1 and CMP-2 are still
computed and reported in full. Promoting COMPOSITE needs a future
pre-registration, evaluated only on decision sessions dated after its own
freeze.

### 4.4 CC: the definitional consistency check only

The sample is every (D, profile) pair the gate calls calendar-incomplete:
`EventCalendar.window(T(D), sessions, N).covered_through_offset < N`. That
includes the window being unavailable, i.e. gate 13's
`REJECTED_EVENT_RISK "event calendar incomplete"` or unavailable path for that
profile's window. It is evaluated through `gate13_verdicts` / `window_input`,
the gate's own code.

| # | Criterion | Required |
|---|---|---|
| CC-1 | Share of gate-incomplete pairs with `CC_hist < 70` (section 2.4) | exactly 100 % (equivalently: C_cov = 0 on every such pair) |

**Also reported:** the converse count, meaning pairs with C_cov = 0 where the
gate's window is complete. It must be 0. A nonzero count is reported as a
defect in the identity "C_cov is the gate's answer", not as a criterion.

If there are no gate-incomplete pairs at all, CC-1 is **not passed** (no
evidence). A pass validates **only** that CC's coverage component reproduces
the gate's fail-closed coverage, so that missing coverage always yields
INCOMPLETE. The weights and behaviour of C_fresh, C_health, C_status and
C_cite are **not** validated by history. The CC calibration row records this
scope.

### 4.5 Multiplicity and the verdict rule

An indicator is promoted only if **all** of its criteria pass. This is an
intersection-union test, so the family is at most at each criterion's stated
level and no multiplicity correction is applied.

`calibration_contracts.decide_verdict`: VALIDATED iff there is at least one
criterion and every `passed is True`. A "not passed (insufficient evidence)"
criterion is `passed = None` or `False`, and it **never** promotes. This
differs on purpose from S7's `decide_status`, where None does not fail.

## 5. Order of work (phase B, after this file is committed)

1. **Commit** this file and `calibration_contracts.py` first. Every script
   calls `check_prereg_frozen()` and `check_constants_under_test()` before it
   does anything else.
2. **After the commit,** take a fresh `.backup` copy of the live DB and record
   its provenance. The pre-commit scratch copy (`data/s6_recon.db` and its
   WAL and SHM files) was stale and has been deleted. Nothing from it is
   measured.
3. **Re-run** `scripts/eventcal_backfill.py` from the committed tree on that
   copy. It computes SER (with the section 2.2 untimed sensitivity), SV,
   CC_hist, the C_cov components, the three composites and the section 2.0
   counters for every D, together with the section 2.6 audit. It reads no
   target column. It produces exactly one reconstruction `run_key`.
4. Run the leakage audit (section 2.6). It must be all zeros.
5. Run the measurement script **on that one `run_key` only.** It computes the
   section 3 targets and the section 4 statistics in one pass and produces the
   report JSON. The script refuses any other `run_key`, and it refuses a copy
   holding more than one reconstruction run.
6. Run with `--register`. This appends one `eventcal_calibration_v1` row per
   indicator. Each row records the measured reconstruction `run_key` in
   `reconstruction_run_key`.

**One measured run.** Phase B measures exactly one reconstruction `run_key`:
the one produced in step 3, after the commit, from a copy taken after the
commit. Measuring any other reconstruction run requires a frozen amendment
first. That covers a re-take of the copy, a code change (which changes the
`run_key`, section 6) or a different range, and the amendment must name the
new `run_key`'s inputs and its reason before any result of it is seen.

Phase B tests cover acceptance (d). They use synthetic data built to pass and
built to fail, and check that each branch yields VALIDATED or PROVISIONAL per
indicator. Steps 3-5 are deterministic given the copy, the code and the seeds
(acceptance (c)).

## 6. Recording: `eventcal_calibration_v1` (append-only)

The table is new and additive: `backend/eventcal/models.py`, created by
`create_all`. It has SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers that
`RAISE(ABORT, 'eventcal_calibration_v1 is append-only')`, the
`trg_fmr_no_update` / `trg_fmr_no_delete` pattern. It also has a
**`BEFORE INSERT` guard** (`calibration_contracts.CALIBRATION_TRIGGERS`) that
aborts when a row with the same unique key `(calibration_id, run_id,
indicator)`, or the same explicit `id`, already exists. Without it, `INSERT OR
REPLACE` could overwrite a row. The live app's `db/session.py` sets
`PRAGMA recursive_triggers=ON` on every connection, which makes REPLACE's
implicit delete fire the delete trigger. The guard is added anyway, for
scripts that open raw connections. The three reconstruction tables carry the
same guard on their own unique keys. Each run writes one row per indicator
(SER, SV, COMPOSITE, CC). The columns are:

`id` (pk), `calibration_id` = "EVENTCAL_CALIBRATION_V1", `run_id`, `recorded_at`
(UTC), `indicator`, `verdict` (VALIDATED | PROVISIONAL), `prereg_path`,
`prereg_sha256`, `amendments_json` (path + sha of each frozen amendment),
`reconstruction_run_key` (the one measured reconstruction run, section 5),
`config_hash` (= `scoring_config_hash()` of the code that ran), `config_json`
(the full `scoring_config()`), `scope` (the section 2.2 / 4.4 scope text, and
for COMPOSITE the note that rule 1b stays PROVISIONAL), `code_json` (git HEAD
and the sha256 of every file in `reconstruction.CODE_FILES` plus the
measurement script; see **Run identity** below), `data_json` (source DB path
and mtime, copy time, row counts of every table read, the gate calendar's
`fingerprint()`, the session-list digest, the registry row id used for HAR
authorisation),
`sample_json` (range, split date, n per half, every exclusion count by reason),
`criteria_json` (whole-sample `Criterion` dicts: name, required, observed,
passed, detail), `halves_json` (the same per half, labelled "reported only"),
`secondary_json` (every reported-only statistic of sections 2-4, with C_cite
labelled hindsight-inclusive), `inference_json` (B, L, numpy version, and for
every label its seed, `n_undefined`, p and CI), `leakage_audit_json` (with the
section 2.0 reported counters), and `report_sha256` (sha256 of the canonical
JSON of the full report).

**Run identity.** The reconstruction `run_key` hashes the code sha of every
file in `reconstruction.CODE_FILES`. Besides the eventcal modules, the scripts
and the rules files already listed there, these are:

- `backend/feed/calendar.py` (the holiday list);
- `backend/rules/select.py` and `backend/rules/gate_inputs.py`;
- `backend/forecast/s7_data.py` and `backend/forecast/stress_labels.py` (the
  Muhurat list);
- `backend/rules/registry.py`;
- `backend/rules/definitions/events.toml` (the taxonomy) and
  `backend/rules/definitions/iron_condor_v1.toml`;
- `backend/eventcal/models.py`;
- `backend/history/vol_features.py`;
- the quant code SV reads: `backend/quant/pipeline.py`, `regime.py`,
  `definitions.py` and `pricing.py`.

Changing any of them yields a different `run_key`. A test asserts this.

**How a label is read.** `label_for(row, live_hash)` returns VALIDATED only
when all of the following hold:

- the latest row for that indicator has verdict VALIDATED;
- that row's `prereg_sha256` equals `PREREG_SHA256`;
- that row's `config_hash` equals the hash of the constants now loaded.

Any change to any hashed constant after calibration therefore **reverts every
indicator to PROVISIONAL automatically**, because the config hash no longer
matches. Promotion is **per indicator**: SER may be VALIDATED while SV stays
PROVISIONAL.

**Display scope of a VALIDATED label:**

- **SER:** shown VALIDATED on a given day only if every cluster contributing
  w_c > 0 to that day's SER is a gate type. If any non-gate cluster
  contributes, the label is PROVISIONAL with the reason "non-gate event
  weights not calibrated (Stage 6 validated gate-type events only)".
- **Composite:** VALIDATED only if its own criteria passed **and** that day's
  SER label is VALIDATED in the sense above. Section 4.3 expects CMP-2 to be
  insufficient evidence, so COMPOSITE is not expected to be promotable under
  this pre-registration. **Rule 1b (both tiers) is always PROVISIONAL**
  (section 4.3).
- **CC:** VALIDATED carries the scope "coverage consistency only".
- **Tail Risk:** unaffected.

## 7. What happens on FAIL

- The indicator's label **stays PROVISIONAL**. The PROVISIONAL row is appended
  with every number, so the failure is part of the append-only record.
- **Criteria are never relaxed.** No threshold, sample, target, statistic, tie
  rule, block length or split is changed after a result is seen. A failed
  indicator is not re-run on this sample under a modified procedure.
- **Failures are shown in the UI with the numbers.** The indicator's badge
  tooltip and the calibration panel show each failed criterion: observed
  value, required value, p-value or n where relevant, the run date and the row
  id. For example: "SER PROVISIONAL — Stage 6 calibration failed: IC 0.08
  (required ≥ 0.15), p 0.03 (required < 0.01); run 2026-11-xx #12". Passed
  criteria and the half-level numbers are shown too.
- **Any new attempt** (changed constants, a new estimator, or a re-fit) needs a
  new frozen pre-registration and is tested on a forward holdout (section 1).

## 8. What this study does not do

- It changes no gate, rule, threshold, window, profile or rule version. Gate 13
  remains the sole trade blocker, and every score stays display and sizing
  context.
- It does not validate the non-gate event weights or non-CONFIRMED status
  factors (section 2.2). It does not validate the C_fresh, C_health, C_status or
  C_cite weights (section 2.4), green rendering, or Tail Risk.
- It does not use event_v2 or event_outcome_v2 data for any historical
  session, and it does not mix synthetic data into market history. Synthetic
  data appears only in tests.
- It does not pick a statistic, bin rule, block length, subset or split after
  seeing an outcome.
- It does not validate rule 1b (section 4.3), the session dates as they were
  known at T (section 2.0), or the as-recorded event times (section 2.2).

## Appendix A. Seed labels (exact, in `seed_labels()` order)

Each label is hashed as a UTF-8 string. `seed = int.from_bytes(sha256(label)[:8], "big")`.

- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@LB|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@LB|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@LB|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@NOADHOC|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@NOADHOC|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@UNTIMED|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-1.IC@UNTIMED|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SER.GAP.IC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER.GAP.IC|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SER.GAP.IC|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC@C2C|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC@C2C|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC@C2C|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC@AUTH|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC@AUTH|L10`
- `EVENTCAL_CALIBRATION_V1|ALL|SV-1.IC@AUTH|L42`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-2.TAILRATIO|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-2.TAILRATIO@LB|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-2.TAILRATIO@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-2.TAILRATIO@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-3.AUC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-3.AUC@LB|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-3.AUC@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|SER-3.AUC@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|CMP-2.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|CMP-2.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|CMP-2.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|R1B-I.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|R1B-I.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|R1B-I.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|R1B-II.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|R1B-II.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|ALL|R1B-II.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@LB|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@LB|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@LB|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@NOADHOC|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@NOADHOC|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@UNTIMED|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SER-1.IC@UNTIMED|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SER.GAP.IC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER.GAP.IC|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SER.GAP.IC|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC@C2C|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC@C2C|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC@C2C|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC@AUTH|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC@AUTH|L10`
- `EVENTCAL_CALIBRATION_V1|H1|SV-1.IC@AUTH|L42`
- `EVENTCAL_CALIBRATION_V1|H1|SER-2.TAILRATIO|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-2.TAILRATIO@LB|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-2.TAILRATIO@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-2.TAILRATIO@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-3.AUC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-3.AUC@LB|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-3.AUC@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|H1|SER-3.AUC@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|H1|CMP-2.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|CMP-2.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|CMP-2.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|R1B-I.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|R1B-I.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|R1B-I.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|R1B-II.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|R1B-II.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H1|R1B-II.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@LB|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@LB|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@LB|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@NOADHOC|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@NOADHOC|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@UNTIMED|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SER-1.IC@UNTIMED|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SER.GAP.IC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER.GAP.IC|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SER.GAP.IC|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC@C2C|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC@C2C|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC@C2C|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC@AUTH|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC@AUTH|L10`
- `EVENTCAL_CALIBRATION_V1|H2|SV-1.IC@AUTH|L42`
- `EVENTCAL_CALIBRATION_V1|H2|SER-2.TAILRATIO|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-2.TAILRATIO@LB|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-2.TAILRATIO@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-2.TAILRATIO@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-3.AUC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-3.AUC@LB|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-3.AUC@NOADHOC|L21`
- `EVENTCAL_CALIBRATION_V1|H2|SER-3.AUC@UNTIMED|L21`
- `EVENTCAL_CALIBRATION_V1|H2|CMP-2.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|CMP-2.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|CMP-2.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|R1B-I.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|R1B-I.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|R1B-I.RATES#STRICT_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|R1B-II.RATES#RELAXED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|R1B-II.RATES#BALANCED_P1|L21`
- `EVENTCAL_CALIBRATION_V1|H2|R1B-II.RATES#STRICT_P1|L21`
