# HISTORICAL EVENT VALIDATION: the Stage 6 calibration of the Calendar & Event Risk scores

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

This document is for the trader and for future engineers. It records what the one
pre-registered historical test of the calendar scores measured, what the numbers were,
and what they do and do not mean. Every number below is copied from the registered
calibration report (run `ECAL-c461229d8c87b1107462976b`, report sha256
`2263b50f697f263880712cd1cd9c48389431b40e2a8f61418176dc9ee26be80c`). The same report is
stored append-only in the live DB table `eventcal_calibration_v1`, rows 1-4 (SER, SV,
COMPOSITE, CC), in the columns `criteria_json`, `halves_json`, `secondary_json`,
`inference_json`, `sample_json` and `leakage_audit_json`.

Binding documents: `docs/EVENTCAL_PREREGISTRATION.md` (frozen; "prereg" below) and
`docs/EVENTCAL_PREREGISTRATION_A1.md` (frozen amendment; "A1" below). Where this
document and those two disagree, they win.

---

## 1. Verdicts at a glance

| Indicator | Verdict | Why |
|---|---|---|
| Scheduled Event Risk (SER) | **PROVISIONAL** (FAIL) | All three criteria failed: IC 0.035 (required ≥ 0.15, p 0.29), tail ratio 1.10 (required ≥ 1.8), AUC 0.538 (required ≥ 0.65). n = 1157. |
| Surprise Vulnerability (SV) | **PROVISIONAL** (FAIL) | IC −0.183 (required ≥ 0.10), p 0.181 (required < 0.05), n = 178. |
| Composite (iron condor) | **PROVISIONAL** (FAIL) | CMP-1: 3 monotonicity violations in each profile (≤ 1 allowed). CMP-2: not passed, insufficient evidence (LOW group n = 8, needs ≥ 30). |
| Calendar Confidence (CC) | **VALIDATED** (definitional only) | CC-1: 491 / 491 gate-incomplete pairs had CC < 70; converse count 0. This checks coverage logic only, not forecasting. |
| Rule 1b (both tiers) | **PROVISIONAL** by rule | No criterion was pre-registered for it (prereg §4.3). Its rates are reported in §6.4. |
| Tail Risk | not tested | Out of scope (prereg §0). It shows `forecast_model_registry` states only. |

A FAIL is a legitimate outcome of a pre-registered study (prereg, opening paragraph). It
is recorded with all its numbers and no criterion is relaxed (prereg §7).

## 2. What was tested, and why this way

### 2.1 The question

The calendar module shows four PROVISIONAL scores (`EVENT_RISK_SCORING_METHODOLOGY.md`).
Methodology §10 defines what would remove the PROVISIONAL label: point-in-time (PIT)
reconstruction of each score on 2021-2026 NIFTY history, then fixed pass criteria
against outcomes that happened afterwards:

* **SER:** does a higher SER at the 15:00 IST decision rank a larger next-session
  absolute NIFTY return?
* **SV:** on days with little scheduled risk (SER < 25), does a higher SV rank a higher
  next-5-session realised vol relative to the same-day HAR forecast?
* **Composite:** does the IRON_CONDOR_V1 structure's short-strike touch rate rise with
  the composite score, and do EXTREME-band structures touch at least twice as often
  as LOW-band ones?
* **CC:** when the gate said "event calendar incomplete", was CC always below 70?

### 2.2 Pre-registration discipline (order of work)

The order below is what makes the result trustworthy. Times are UTC, 2026-11-14.

| Step | When | What | Evidence |
|---|---|---|---|
| 1 | 17:48:08 | Pre-registration committed in `7912140` before any backfill or measurement. Authorship was outcome-blind: no score-outcome relationship was computed or looked at (prereg, "Outcome-blind authorship"). | prereg sha256 `e91d595f3057…` pinned in `calibration_contracts.PREREG_SHA256`; commit time pinned |
| 2 | 17:48:19-17:48:21 | Fresh `sqlite3 .backup` copy of the live DB (read-only source), after the commit. The older pre-commit scratch copy was deleted unmeasured (prereg §5.2). | report `provenance.source` |
| 3 | recorded 17:55:45 | One PIT reconstruction run by `scripts/eventcal_backfill.py` from git HEAD `7912140` on that copy. It reads no target column. | `run_key = ceaa1fe42e6d1144eef46b717ad313162ddedc288f2945f2d1e7e8e22b1a01b7` |
| 4 | 19:17:45 | Amendment A1 committed in `057fc97`, outcome-blind, before the measurement. It changes no criterion, threshold, statistic, seed, B, L, range, split or constant. It records readings (rule 1b groups, exclusion scope), one conservative reading (SER-2 undefined does not pass), one narrowing (the touch join requires the frozen rules fingerprint), and refusal guards. It names the single `run_key` above. | A1 sha256 `daa39593…5062`, pinned in `calibration.AMENDMENTS` |
| 5 | registered 19:23:32 | `scripts/eventcal_calibrate.py` measured that one `run_key` once, from the `057fc97` tree, and appended rows 1-4 of `eventcal_calibration_v1`. Runtime 337 s. | `run_id ECAL-c461229d8c87b1107462976b` |

Guards that could only refuse, never pass, all held: the prereg and A1 hashes matched;
the scoring-constants hash was `30b0761d76dc5af91d75d390b6d815b82547f537aa86e6c1381ed57e27ecf968`
(`CONSTANTS_HASH_AT_FREEZE`); the run's sample range was exactly
2021-02-15..2026-10-29; its recorded git head was the prereg commit, and all 28 recorded
code-file sha256 values equalled the git blobs at that head; the copy held exactly one
reconstruction run; the leakage audit was all zero (stored and re-run); the gate
session-list digest was unchanged.

Disclosed, as A1 §7 requires: four files of the reconstruction's code identity differ
between the reconstruction tree (`7912140`) and the measuring tree (`057fc97`), because
Stage 5 landed in between: `backend/eventcal/models.py`, `backend/eventcal/service.py`,
`backend/eventcal/store.py` and `backend/rules/events.py`. They are inputs to the
reconstruction's identity, not to the measurement. A1 §8 records that
`gate_session_list` is textually unchanged, and the session-list digest check confirmed
the list.

**Why one run.** Measuring a second reconstruction, or re-measuring after a code or
copy change, would need a frozen amendment first (prereg §5). Without that rule, a
researcher could re-run until a result looked good. This study measured once.

### 2.3 The statistics

* **IC** = Spearman rank correlation (mid-ranks for ties).
* **p-values** come from a centred stationary bootstrap (Politis-Romano) on the full
  chronological session index: mean block length L = 21 sessions, B = 9,999 resamples,
  one seeded generator per label (123 labels, prereg Appendix A). This handles
  volatility clustering, SER's 10-session look-ahead and the 4-session overlap of the
  SV target windows. p at L = 10 and L = 42 and the naive `spearmanr` p are reported,
  not used. numpy 2.5.1, scipy 1.18.0.
* **95 % CIs** are percentile intervals from the L = 21 resamples.
* **Verdict rule:** an indicator is VALIDATED only if every one of its criteria passes.
  "Not passed (insufficient evidence)" never promotes (prereg §4.5).
* **Halves** (H1: D ≤ 2023-12-31; H2: D ≥ 2024-01-01) are reported only. They have no
  veto and cannot rescue a whole-sample fail (prereg §1.4).

## 3. The point-in-time data basis, and its honest limits

The reconstruction used only data visible at T(D) = 15:00:00 IST on each decision
session D, through the shipped scoring functions, with no formula re-implemented.

### 3.1 What the history could and could not contain

* **Gate-type v1 events only.** Historical SER was computed from the gate's own v1
  calendar (`event_calendar_v1` / `event_schedule_doc_v1`; 383 events, 205 schedule
  documents, calendar fingerprint `24bd944a3162020e`). It holds only the seven gate
  types: RBI_MPC, IN_CPI, UNION_BUDGET, US_FOMC, US_CPI, US_NFP, IN_ELECTION_RESULT.
  The live SER also scores non-gate events (ECB, BoE, BoJ, BEA GDP/PCE, MoSPI IIP/WPI/GDP,
  earnings, manual categories). **None of those weights was tested.** A pass would
  have validated "SER on gate-type events" only (prereg §2.2). Status factors other than
  CONFIRMED and the SOURCE CONFLICT downgrade were not tested either.
* **event_v2 is hindsight for every historical session.** All 239 `event_v2` heads and
  296 revisions were first recorded on 2026-11-13, so none exists at any historical
  T. They were excluded by the shipped `as_of` path, and the run asserted that zero
  `event_v2` rows were visible on every D (prereg §2.1).
* **The session list is a proxy.** For D < 2025 the gate's session list is the
  realised NSE trade-date list, not the holiday circular a trader had at T(D). Five
  short-notice closures are frozen as `ADHOC_CLOSURES` (2023-06-29, 2024-01-22,
  2024-05-20, 2024-11-20, 2026-01-15). Near them, offsets and "next session" use session
  dates from after T(D). This leaks session dates only, no prices or events (prereg
  §2.0). 55 decision sessions had an ad-hoc closure inside their window (H1 11, H2 44).
  11 sessions (all H1) had the missing-file day 2021-03-30 in their window. The
  `@NOADHOC` sensitivity below removes the 55.
* **v1 event times are an approximation.** For 56 IN_CPI rows (2020-11..2025-06), 32
  US_FOMC rows (2021-2024) and 2 UNION_BUDGET rows (2021, 2022), the date was citable
  at `known_at` but the time of day came from a source published later (prereg §2.2).
  The `@UNTIMED` sensitivity below drops every v1 event time.
* **One v1 row is invisible:** `known_at` NULL (the UNION_BUDGET 2025-02-01 row).
* **SV could only be measured from 2023-04-25.** `liquidity_stress` is always UNKNOWN;
  `regime` reads `feature_snapshot`, which starts 2026-07-27; the realised-vol-gap
  component needs HAR authorisation (registry row #2), which the out-of-sample count
  first allows on 2023-04-25. With more than two core components UNKNOWN, SV is
  UNKNOWN (prereg §2.3). SV state was OK on 161 of 708 H1 sessions, and H1 contributes
  only 44 sessions to the SV-1 sample. The `regime` component
  appears in only 50 sessions, all in H2.
* **CC has no history except coverage.** Feed freshness and health begin 2026-11-13,
  so the historical CC is `CC_hist = 55 × C_cov + 45`, an upper bound with the other
  components at 1.0 (prereg §2.4). C_cite is hindsight-inclusive: every citation URL
  was collected in 2026.
* **Holding period (rule 1b):** the structure's own expiry and time-exit session from
  `s7_structure_sample` replaced the live chain-based holding period (prereg §2.5).

### 3.2 Leakage audit (all zero; a nonzero count would have aborted the run)

Fresh SQL audit over 1403 sessions, every count 0: v1 events used that were not
visible at T or had no DB row; schedule documents used after T or without a DB row;
any `event_v2` use, revision or first discovery visible by T; fetch-log rows by T;
`vol_feature_history`, `india_vix_daily` and feature rows dated ≥ D; HAR bars dated ≥ D;
hindsight rows used; sessions without an SV input record; nonzero session audit
counters. The stored per-session audit agreed (also all 0, including
`decision_instant_mismatch`, `non_pit_reads` and `scoring_exceptions`).

### 3.3 Sample

* **1403 decision sessions**, 2021-02-15..2026-10-29 (H1 708, H2 695).
* Excluded by construction: three Diwali Muhurat sessions (2021-11-04, 2022-10-24,
  2024-11-01), which have no 15:00 decision or 15:30 close.
* 227 sessions have no `s7_structure_sample` row, so they are outside the composite
  criteria. No structure row carried another rules fingerprint (A1 §5).
* Per-indicator exclusions are in each section below.

## 4. Scheduled Event Risk (SER): FAIL

Sample: SER state OK and next-session return available. 241 sessions had SER UNKNOWN
(H1 64, H2 177) and 5 SER-OK sessions had no target (next session special, or not the
next `daily_ohlc` row). **n = 1157.**

Target y1 = |ln(C_next / C_D)|, the next session's absolute close-to-close log return.

### 4.1 Criteria (whole sample, decide the verdict)

| Criterion | Required | Observed | 95 % CI | p (L = 21) | Result |
|---|---|---|---|---|---|
| SER-1 IC(SER, y1) | IC ≥ 0.15 **and** p < 0.01 | **0.0352** | [−0.029, 0.102] | **0.2905** (L10 0.2926, L42 0.2668; naive 0.231) | FAIL |
| SER-2 top/bottom tail ratio | mean y1(top) ≥ 1.8 × mean y1(bottom) | **1.098** (top 0.690 % vs bottom 0.629 %) | ratio [0.819, 1.435]; top mean [0.545 %, 0.801 %]; bottom mean [0.489 %, 0.780 %] | — | FAIL |
| SER-3 event-session AUC | AUC ≥ 0.65, each class ≥ 30 | **0.538** (E=1: 226, E=0: 931) | [0.497, 0.578] | — | FAIL |

Tail groups: top = 117 sessions with SER ≥ 83.1, bottom = 133 sessions with SER = 0.0
(ties are never split). For every criterion the whole 95 % CI lies below the required
value.

### 4.2 Halves (reported only, no veto)

| Half | SER-1 IC (p, CI) | SER-2 ratio (CI) | SER-3 AUC (CI) | n |
|---|---|---|---|---|
| H1 | 0.0031 (p 0.938, [−0.074, 0.083]) | 0.853 ([0.657, 1.198]); top 66 ≥ 82.6, bottom 80 | 0.522 ([0.470, 0.572]); 124 / 518 | 642 |
| H2 | 0.0782 (p 0.129, [−0.025, 0.182]) | 1.470 ([0.952, 2.254]); top 52 ≥ 84.3, bottom 53 | 0.556 ([0.491, 0.619]); 102 / 413 | 515 |

Each criterion would fail in each half.

### 4.3 Sensitivities (reported only, never a criterion)

| Variant | What changes | SER-1 IC (p, CI) | SER-2 ratio (CI) | SER-3 AUC (CI) | n |
|---|---|---|---|---|---|
| `@LB` | UNKNOWN sessions scored at their lower bound instead of excluded | 0.0387 (0.1886, [−0.019, 0.097]) | 1.208 ([0.892, 1.686]) | 0.537 ([0.500, 0.573]) | 1397 |
| `@NOADHOC` | 55 sessions with an ad-hoc closure in the window removed | 0.0388 (0.2417, [−0.026, 0.105]) | 1.117 ([0.834, 1.464]) | 0.541 ([0.500, 0.580]) | 1135 |
| `@UNTIMED` | every v1 event time dropped (untimed rules, ×0.95) | 0.0431 (0.1849, [−0.020, 0.107]) | 1.104 ([0.844, 1.438]) | 0.511 ([0.470, 0.553]) | 1157 |

Per half (all "would fail"):

| Variant | H1 IC (p) / ratio / AUC, n | H2 IC (p) / ratio / AUC, n |
|---|---|---|
| `@LB` | 0.0069 (0.858) / 0.853 / 0.517, 705 | 0.0755 (0.0665) / 1.765 / 0.556, 692 |
| `@NOADHOC` | −0.0012 (0.977) / 0.827 / 0.522, 631 | 0.0908 (0.079) / 1.572 / 0.562, 504 |
| `@UNTIMED` | 0.0395 (0.381) / 0.916 / 0.520, 642 | 0.0486 (0.316) / 1.497 / 0.502, 515 |

The two disclosed approximations (session list, event times) do not change the
picture: no variant comes close to the SER-1 or SER-3 thresholds. The closest any
reported-only number came to a threshold was the H2 `@LB` tail ratio, 1.765 against
1.8. That is one of many reported-only numbers and carries no weight.

### 4.4 Overnight gap (reported only; methodology §10.3 attaches no criterion)

IC(SER, |ln(O_next / C_D)|): whole sample **0.0276**, p 0.3716, CI [−0.031, 0.091],
n 1157 (top-group mean 0.437 %, bottom 0.347 %). H1 −0.0184 (p 0.602); H2 0.0914
(p 0.0563, CI [−0.001, 0.186]).

## 5. Surprise Vulnerability (SV): FAIL

Sample: SER state OK and SER < 25.0, SV state OK, target available. Per-reason
exclusion counts (a session can fall under more than one): SER UNKNOWN 241, SER ≥ 25
834, SV UNKNOWN 567. SV state: OK 836, UNKNOWN 567. **n = 178** (H1 44, H2 134). All
178 were HAR-authorised.

Target ρ5 = Yang-Zhang realised vol over the five sessions after D, divided by the
same-day HAR five-session forecast vol (prereg §3.3).

| Criterion | Required | Observed | 95 % CI | p (L = 21) | Result |
|---|---|---|---|---|---|
| SV-1 IC(SV, ρ5), SER < 25 subset | IC ≥ 0.10 **and** p < 0.05, subset ≥ 100 | **−0.1831** | [−0.444, 0.092] | **0.1807** (L10 0.1469, L42 0.1686; naive 0.0144) | FAIL |

| Reported only | IC | p | 95 % CI | n | Reading |
|---|---|---|---|---|---|
| H1 | −0.3159 | 0.437 | [−0.724, 0.251] | 44 | not passed (insufficient evidence, n < 100) |
| H2 | −0.1839 | 0.2604 | [−0.495, 0.145] | 134 | would fail |
| `@AUTH` (authorised subset) | −0.1831 | 0.1731 | [−0.434, 0.086] | 178 | would fail |
| `@C2C` (close-to-close target, D..D+4) | −0.1493 | 0.1794 | [−0.369, 0.071] | 178 | would fail |
| `@AUTH` H1 / H2 | −0.3159 / −0.1839 | 0.4366 / 0.2593 | — | 44 / 134 | insufficient / would fail |
| `@C2C` H1 / H2 | −0.4184 / −0.0819 | 0.3166 / 0.4609 | — | 44 / 134 | insufficient / would fail |

The naive `spearmanr` p (0.014) is not the pre-registered inference. It treats the 178
sessions as independent, but adjacent targets share four of their five sessions. In
any case the point estimate is negative, and SV-1 requires IC ≥ +0.10, so no p-value
could have passed it.

## 6. Composite (iron condor): FAIL

Target: `touched` of the frozen IRON_CONDOR_V1 structure for D in
`s7_structure_sample` (any session up to its time exit with low ≤ short put or
high ≥ short call). The composite passes only if every criterion passes for all three
profiles.

Exclusions (BALANCED_P1; the other profiles are close): composite state OK 654,
RISK_ASSESSMENT_INCOMPLETE 163, UNKNOWN 586; no structure row 227. CMP-1 sample n = 556
in every profile.

### 6.1 CMP-1: monotone decile touch-rate curve. FAIL (required ≤ 1 violation; observed 3)

The three profiles produced identical bins (same n, score ranges and touch rates):

| Bin | Composite score range | n | Touch rate |
|---|---|---|---|
| 1 | 13.2-27.8 | 55 | 0.400 |
| 2 | 27.9-35.6 | 56 | 0.464 |
| 3 | 35.8-46.5 | 54 | 0.537 |
| 4 | 46.6-56.1 | 57 | 0.614 |
| 5 | 56.2-65.4 | 56 | 0.518 |
| 6 | 65.5-70.5 | 55 | 0.400 |
| 7 | 70.6-76.0 | 56 | 0.446 |
| 8 | 76.1-80.8 | 55 | 0.491 |
| 9 | 80.9-87.1 | 55 | 0.491 |
| 10 | 87.2-96.3 | 57 | 0.351 |

Violating adjacent pairs: (4, 5), (5, 6), (9, 10). The highest-score decile had the
lowest touch rate. Halves (reported only): H1 3 violations (n 116), H2 4 violations
(n 440), each profile.

### 6.2 CMP-2: EXTREME vs LOW touch rate. Not passed (insufficient evidence)

Required: rate_EXTREME ≥ 2 × rate_LOW and rate_EXTREME > rate_LOW, each group ≥ 30.

| Profile | EXTREME n, rate (CI) | LOW n, rate (CI) | Ratio (CI) |
|---|---|---|---|
| RELAXED_P1 | 244, 0.500 ([0.407, 0.597]) | 8, 0.250 ([0.077, 1.000]) | 2.000 ([0.474, 6.636]) |
| BALANCED_P1 | 241, 0.506 ([0.409, 0.609]) | 8, 0.250 ([0.077, 1.000]) | 2.025 ([0.479, 6.706]) |
| STRICT_P1 | 237, 0.511 ([0.417, 0.609]) | 8, 0.250 ([0.077, 1.000]) | 2.042 ([0.491, 6.695]) |

The LOW group has 8 structures (2 touched), far below the floor of 30. The prereg
predicted this before measurement, from a score-side count only (prereg §4.3, "CMP-2
is expected to be insufficient evidence"), and froze the LOW definition rather than
widen it after seeing band counts. The point ratios near 2.0 rest on 8 structures, and
the ratio CI runs from 0.47 to 6.7. **They are not evidence that EXTREME structures
touch twice as often.** Halves: H1 LOW n 1, H2 LOW n 7; insufficient in both.

### 6.3 Other reported numbers (no criterion)

* Terminal breach (close beyond a short strike at expiry), BALANCED_P1: overall 0.258
  (n 1176); composite-OK group 0.284 (n 556); EXTREME 0.286 (n 241); LOW 0.125 (n 8).
* First-touch offset for touched structures (n 585): median 5 sessions, inter-quartile
  4-7, range 1-12.
* INCOMPLETE composites carrying an EXTREME component: RELAXED 79, BALANCED 84,
  STRICT 90.

### 6.4 Rule 1b: reported rates (rule 1b stays PROVISIONAL whatever happens)

Rule 1b(i) structures (A1 §1: composites decided by the 1b(i) override) against
LOW-band structures with no marker:

| Profile | 1b(i) n, touch rate (CI) | LOW, no marker: n, rate | Ratio (CI) |
|---|---|---|---|
| RELAXED_P1 | 74, 0.419 ([0.286, 0.560]) | 8, 0.250 | 1.676 ([0.370, 5.879]) |
| BALANCED_P1 | 74, 0.419 ([0.283, 0.564]) | 8, 0.250 | 1.676 ([0.366, 5.914]) |
| STRICT_P1 | 72, 0.431 ([0.291, 0.575]) | 8, 0.250 | 1.722 ([0.378, 6.048]) |

Rule 1b(ii)-marked structures against unmarked structures of the same band (A1 §2:
direct standardisation to the marked rows' band mix):

| Profile | Marked n, rate (CI) | Unmarked n, standardised rate (CI) | Ratio (CI) |
|---|---|---|---|
| RELAXED_P1 | 330, 0.515 ([0.435, 0.598]) | 326, 0.448 ([0.329, 0.573]) | 1.150 ([0.899, 1.551]) |
| BALANCED_P1 | 327, 0.520 ([0.438, 0.603]) | 326, 0.448 ([0.329, 0.572]) | 1.161 ([0.905, 1.562]) |
| STRICT_P1 | 324, 0.522 ([0.441, 0.607]) | 325, 0.452 ([0.333, 0.581]) | 1.155 ([0.902, 1.556]) |

Per band, BALANCED_P1 (marked n, rate / unmarked n, rate): EXTREME 175, 0.531 / 66,
0.439; HIGH 101, 0.505 / 85, 0.412; ELEVATED 45, 0.556 / 52, 0.558; MODERATE 6, 0.167 /
115, 0.478; LOW 0 marked / 8, 0.250.

Every rule 1b ratio CI includes 1.0. No criterion exists, and none is implied here.

## 7. Calendar Confidence (CC): VALIDATED, definitional only

| Criterion | Required | Observed | Result |
|---|---|---|---|
| CC-1: share of gate-incomplete (session, profile) pairs with CC_hist < 70 | exactly 100 % | **491 / 491 = 100 %** (RELAXED 156, BALANCED 163, STRICT 172); converse count (C_cov = 0 where the gate's window was complete) **0** | PASS |

Halves: H1 49 / 49, H2 442 / 442; would pass. Reported only: C_status was 1.0 on every
session; C_cite (hindsight-inclusive) mean 0.997, minimum 0.5.

**What this does and does not show.** `CC_hist < 70` holds exactly when C_cov = 0, and
C_cov is the gate's own coverage answer (prereg §2.4). The pass therefore confirms that
the CC code reproduces the gate's fail-closed coverage on every historical pair:
missing coverage always produced RISK ASSESSMENT INCOMPLETE. It is a consistency check
of the coverage logic and nothing more. It does not validate the C_fresh, C_health,
C_status or C_cite weights, the green rendering, or any forecasting ability. The label
carries the scope "coverage consistency only".

## 8. Interpretation (careful, non-causal)

This section offers readings of the numbers. Statements marked **hypothesis** are
possible explanations that this study did not test. None of them is a finding.

1. **SER.** On 2021-2026 NIFTY data, the scheduled gate-type event calendar, as scored
   by SER at 15:00 IST, did not rank next-session move size. The IC was near zero
   (0.035), event-impact sessions were barely distinguishable from others (AUC 0.538),
   and the top group (about the top 10 %, SER ≥ 83.1) moved about 10 % more than the
   SER = 0 group, not the required 80 %.
   Every whole-sample 95 % CI sat below its threshold, and neither disclosed
   approximation changed this.
   * **Hypothesis:** scheduled event risk is already priced into option IV and absorbed
     by the market, so event days do not systematically produce larger NIFTY moves
     than other days. This is consistent with the result. It was not tested: no IV
     comparison was part of the study.
   * **Hypothesis:** unscheduled news and volatility clustering dominate the variation
     in next-session moves, so a calendar-only score has little to rank.
   * **Hypothesis:** the scoring constants (base weights, decay, noisy-OR aggregation)
     could be mis-specified even if events do matter.
   * What the result does **not** say: it does not show that scheduled events have no
     effect on NIFTY, and it says nothing about the non-gate event types, which were
     not in the history at all.
2. **SV.** The point estimate was negative (IC −0.183): on the low-SER subset, higher
   SV went with slightly lower realised vol relative to the HAR forecast. It was not
   significant (p 0.181) on n = 178 sessions from 2023-04-25 onward. The CI
   [−0.444, 0.092] is wide but excludes the required +0.10. Read this as "no evidence
   that SV ranks forward vol surprise", not as evidence of a reliable inverse
   relation.
   * **Hypothesis:** SV's equal-weight mix of correlated vol-level inputs
     (`MARKET_FRAGILITY_METHODOLOGY.md` §12) and its mixed directions (low IV scores as
     fragile) blur any signal.
   * **Hypothesis:** HAR already conditions on recent realised vol, so a vol-state
     score has less left to explain in the forecast ratio.
3. **Composite.** The touch-rate curve rose over the first four deciles and then fell,
   with the top decile lowest. This is not monotone, and with about 55 structures per
   bin the curve is noisy.
   * **Hypothesis:** the frozen selector places strikes by IV, so a high-risk day may
     already have wider strikes. Touch rate would then not track the score.
   * CMP-2 could not be evaluated: the LOW band is almost empty in history.
4. **CC.** CC passed because its coverage component is the gate's coverage by
   construction. It validates the coverage logic only, not forecasting.

## 9. What it means for trading

* **The scores stay PROVISIONAL display aids.** SER, SV and the composite failed their
  pre-registered criteria and keep the PROVISIONAL label, with the failed numbers
  shown in the UI (prereg §7). CC's VALIDATED label means "coverage consistency only".
  Do not read the calendar tiles as forecasts of move size, vol surprise or touch risk.
  On this history they did not rank those outcomes.
* **They never gated a trade, and they still do not.** Nothing under `backend/rules/`
  imports the calendar scoring package. The scores were display and context only
  before this study and remain so after it. This study changed no gate, rule,
  threshold, window, profile or rule version.
* **The gate 13 event exclusion is a separate rule, and its value was NOT tested
  here.** Gate 13 (`event_risk`) rejects an entry when a known high-impact gate-type
  event falls within the profile's window (1/2/3 sessions), and fails closed when
  coverage is incomplete (`CALENDAR_TRADING_RULES_INTEGRATION.md`). This study asked
  whether a *score* ranks outcomes. It did not ask whether *skipping event windows*
  improves an iron condor's results. The SER result does not show that gate 13 is
  useless, and it does not show that gate 13 is useful.
* **The with-vs-without event-filter backtest (product spec Part 10.1) is future
  work.** No registered variant switches gate 13 off while keeping the other gates
  (`RULE_VARIANT_COMPARISON.md` ablation table), and no such comparison has been run.
  It would need its own pre-registration. Note also that every S7 model is REJECTED,
  so no primary variant can currently be APPROVED (`TRADING_RULES_METHODOLOGY.md` §5),
  which limits what any such backtest could show today.

## 10. What would be needed to revisit

* **A new frozen pre-registration** (a new file, or a frozen amendment in the A1
  pattern), committed before any run it governs.
* **Fresh data only.** Any changed constant, estimator or criterion is tested only on
  decision sessions dated after that pre-registration's freeze date. The 2021-2026
  sample is never reused to test changed constants. Methodology §10.5's single "re-fit
  on the first half" option is used up for this sample (prereg §1.4).
* **Criteria are never relaxed** for this study. No threshold, sample, target,
  statistic, tie rule, block length or split is changed after a result is seen, and a
  failed indicator is not re-run on this sample under a modified procedure (prereg §7).
* **What the forward data could add.** `event_v2` rows accumulate point-in-time from
  2026-11-13 onward, so a forward study could include the non-gate event types and the
  feed-health components that history could not reconstruct.
* **How long that takes (rough arithmetic, not a plan).** In H2, 134 of 695 sessions
  (about 19 %) qualified for SV-1, so 100 new qualifying sessions would take roughly
  520 sessions, about two years. In H2, 7 of 695 composites were OK-and-LOW. At that
  rate, CMP-2's floor of 30 would take about 3,000 sessions, roughly 12 years, so CMP-2
  as defined is not a practical forward criterion. A future pre-registration would have to define its comparison
  before seeing new data. It could not reuse this sample to pick one.
* **Any automatic revert still applies.** A label is VALIDATED only while the latest row
  says so, carries the prereg sha256 and matches the live constants hash. Changing any
  scoring constant reverts every label to PROVISIONAL (prereg §6).

## 11. Provenance and reproduction

| Item | Value |
|---|---|
| Calibration id / run id | `EVENTCAL_CALIBRATION_V1` / `ECAL-c461229d8c87b1107462976b` |
| Registered rows | `eventcal_calibration_v1` ids 1-4, recorded 2026-11-14T19:23:32Z |
| Report sha256 | `2263b50f697f263880712cd1cd9c48389431b40e2a8f61418176dc9ee26be80c` (sha256 of `calibration.canonical(report)`: sorted keys, compact separators) |
| Pre-registration | `docs/EVENTCAL_PREREGISTRATION.md`, sha256 `e91d595f30572560e7c4b2b0fc1d4914ee44c4e093921913863120ab96111c42`, commit `7912140` |
| Amendment | `docs/EVENTCAL_PREREGISTRATION_A1.md`, sha256 `daa3959302d56e3c3fd1f813484c1d01068bd553cc2167e9b52b465635e95062`, commit `057fc97` |
| Reconstruction run | `run_key ceaa1fe42e6d1144eef46b717ad313162ddedc288f2945f2d1e7e8e22b1a01b7`, git `7912140`, reconstruction code sha256 `ca762754…6103` |
| Measuring tree | git `057fc97`, code sha256 `5bdddb5a…bc0d` |
| Constants hash | `30b0761d76dc5af91d75d390b6d815b82547f537aa86e6c1381ed57e27ecf968` |
| Data | `sqlite3 .backup` of the live DB, 2026-11-14 17:48:19-17:48:21Z; calendar fingerprint `24bd944a3162020e`; session-list digest `c9c80e20…09d0` (1446 sessions); HAR authorisation registry row 2 |
| Inference | B 9,999, L 21 (10 and 42 for reported IC p), 123 seed labels, numpy 2.5.1, scipy 1.18.0 |

To reproduce: the report is deterministic given the database copy, the code and the
seeds (spec Stage 6 acceptance (c)). The measurement CLI is
`python -m scripts.eventcal_calibrate --db <copy> --run-key <key> --repo <repo> --json <out>`,
run from `057fc97` (A1, "Measurement under this amendment";
`CALENDAR_EVENT_RISK_OPERATIONS.md` §4.5-§4.6). Without `--register` it writes nothing.
With `--register`, a `run_key` that is already registered is refused (exit 3), so
nothing is overwritten. Measuring any reconstruction run other than the registered
one, for the record, needs a frozen amendment first (prereg §5).
