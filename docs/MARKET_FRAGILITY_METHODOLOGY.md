# MARKET FRAGILITY METHODOLOGY: Surprise Vulnerability (SV)

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

**SV Stage 6 verdict: PROVISIONAL (FAIL).** The one pre-registered measurement
(2026-11-14, run `ECAL-c461229d8c87b1107462976b`, `eventcal_calibration_v1` row 2) gave
SV-1 IC −0.183 (required ≥ 0.10), p 0.181 (required < 0.05), n 178. See §11 and
`docs/HISTORICAL_EVENT_VALIDATION.md` §5.

Original status, as written before that measurement: **PROVISIONAL.** Written 2026-11-14 against HEAD `c1293a3`. Every SV number,
band, constant and weight below is uncalibrated. The Stage 6 calibration is
pre-registered (`docs/EVENTCAL_PREREGISTRATION.md`, frozen, sha256 pinned as
`PREREG_SHA256` in `backend/eventcal/calibration_contracts.py`), but **it has not been
measured**. The live DB has no `eventcal_calibration_v1` table and no reconstruction
tables (read-only `.tables` query on `data/irondesk.db`, 2026-11-14). Until a
calibration row says otherwise, SV stays labelled PROVISIONAL (`fragility.py` returns
`"provisional": True, "label": "PROVISIONAL"` unconditionally).

Binding design: `docs/EVENT_RISK_SCORING_METHODOLOGY.md` §6 (components) and §9
(normalisation windows), with the deviations recorded in code
(`backend/eventcal/fragility.py`, `DEVIATIONS`). Where this document and the code
disagree, the code is authoritative and this document is wrong.

---

## 1. What SV measures, and what it does not

SV answers one question: **if a shock lands, how fragile is the current
volatility/market state for a short-premium NIFTY seller?** It ranks the previous
session's vol state against its own trailing history (`fragility.SEMANTICS`,
`fragility.DISCLAIMER`).

SV is **not**:

* **Not a probability that an unforeseen event happens.** No component estimates the
  likelihood of a shock. The UI disclaimer string is "Measures fragility if a shock
  occurs; not the probability of an unforeseen event" (`fragility.DISCLAIMER`).
* **Not calendar-driven.** SV never reads the event calendar. Scheduled events belong
  to Scheduled Event Risk (SER, `backend/eventcal/scoring.py`). The one place where
  the calendar could leak in, regime R6, is re-classified with `event_flag = 0`
  (§10).
* **Not a trading permission.** SV is a display classification. It never blocks or
  permits a trade. Gate 13 (`event_risk`, `backend/rules/evaluate.py`) is the sole
  event-related trade arbiter (see `CALENDAR_TRADING_RULES_INTEGRATION.md`).
* **Not validated.** The one pre-registered test of SV against forward realised vol
  failed (Stage 6, 2026-11-14: IC −0.183, p 0.181, n 178; §11). Its relation to
  touches or P&L has not been tested on its own.

SV does feed the display composite, `C = 100 × (1 − (1 − SER/100) × (1 − 0.5 × SV/100))`
(`scoring._c_formula`, `SV_ALPHA = 0.5`, PROVISIONAL). A single EXTREME component
(SV ≥ 80) makes the composite EXTREME (methodology §8 rule 4). It also feeds the
`SURPRISE_VULNERABILITY_HIGH` alert (`backend/eventcal/alerts.py`). Both are
display-only as well.

## 2. Formula, bands and states

```
SV = 100 × mean( score_c  for every core component c in state OK ),   score_c ∈ [0, 1]
```

(`fragility.surprise_vulnerability`). Scores are clipped to [0, 1] (`_ok`). The result
is rounded to 0.1. Each OK component's `contribution` is `100 × score_c / n_ok`. The
top three contributions are returned as `drivers` with a plain-language text.

Display bands (`fragility.DISPLAY_BANDS`, product spec; these replace the 4-band table
of methodology §8):

| Band | SV |
|---|---|
| LOW | 0–19 |
| MODERATE | 20–39 |
| ELEVATED | 40–59 |
| HIGH | 60–79 |
| EXTREME | 80–100 |
| UNKNOWN | state UNKNOWN (score `None`). **Never rendered as LOW.** |

## 3. Point-in-time convention

For a decision on session **D** (the 15:00 IST instant of live rule version 4,
`fragility.DECISION_TIME_IST`):

1. **Only rows dated strictly before D are read.** `load_vol_history` goes through
   `vol_features.rows_before(db, D)`. `load_vix_series` and `load_feature_series` filter
   `date < D` / `ts_ist < D`. `surprise_vulnerability` re-applies `date < D` to any
   series a caller passes in. A `datetime` argument raises `TypeError`, because rows
   dated D are known only after D's 15:30 close
   (`vol_feature_history.known_after_ts_ist`).
2. **The ranked observation is the previous session**,
   P = `feed.calendar.previous_trading_day(D)`. This is the backtest VIX convention of
   `quant/validation.py` ("close of the last session strictly before the entry"),
   applied to every input. The output field `data_through` = P.
3. **The normalisation window is the 252 observations dated strictly before P**, so the
   ranked observation is never inside its own window.
4. **If P has no row, the component is UNKNOWN.** That covers a feed gap, a bhavcopy
   not yet ingested, or a VIX close not yet stored. An older row is never substituted
   (`_no_history_row`).
5. If D is not a trading day, every series is cut at P (`hist`/`series`/`vd` trimming in
   `surprise_vulnerability`).

Consequence for the trader: at the 15:00 decision, SV describes the state **as of the
previous session's close**. Nothing from D's own session enters SV.

## 4. Components (the core set)

`fragility.CORE` holds nine components. At most `MAX_UNKNOWN_CORE = 2` may be UNKNOWN.

| # | Component (`name`) | Source table / function | Value ranked | Direction (score) | Window |
|---|---|---|---|---|---|
| 1 | `iv_percentile` | `vol_feature_history.iv_atm` via `_ranked_feature` | P's near-expiry ATM IV | **`1 − pct`**: low IV = cheap gamma for a short-vol seller | 252 prior non-NULL `iv_atm`, min 120 |
| 2 | `vrp_z` | `vol_feature_history.vrp`, z recomputed by `_z_values` | P's VRP z-score | **`1 − pct`**: low/negative VRP = thin premium cushion | 252 prior non-NULL z values, min 120. The z itself uses prior rows within 600 calendar days that have an `iv_atm`, min 10 |
| 3 | `vix_level` | `india_vix_daily.close` via `_vix_components` | P's India VIX close | `pct` | 252 prior closes, min 120 |
| 4 | `vix_change_5d` | `india_vix_daily.close` | Δ5 = ln(C_P / C_P−5) | `pct` | 252 prior Δ5 values, min 120 |
| 5 | `term_structure_slope` | `vol_feature_history.ts_slope` | P's near ATM IV − VIX | **`pct`**: positive = backwardation = fragile (§9) | 252 prior, min 120 |
| 6 | `skew_richness` | `vol_feature_history.rr_25`, z recomputed by `_z_values` | \|rr_25_z\| at P | `pct` of \|z\| | 252 prior \|z\|, min 120. The z itself uses the 600-day lookback, min 5 |
| 7 | `realised_vol_gap` | `forecast/rv.py` primary HAR (rules-toml primary) via `rules/gate_inputs.RVContext`, minus `vol_feature_history.iv_atm` (`_rv_gap`) | forecast RV − ATM IV at P, horizon `round(t_years × 252)` | `pct`: forecast RV ≥ IV = fragile | 252 prior gaps, min 120. **Only when `forecast/registry.authorise_point_forecast` passes at D** |
| 8 | `liquidity_stress` | `quant/liquidity.check_strategy_liquidity` | — | `pct` (nominal) | **Always UNKNOWN** (§7) |
| 9 | `regime` | `feature_snapshot.regime` (`quant/regime.classify_regime`) via `load_feature_series` | P's stored regime label | direct map (§10) | not a percentile |

Per-component output fields: `value`, `percentile`, `score`, `direction`,
`contribution`, `state` (OK/UNKNOWN), `source`, `reason`, `window_n`,
`observation_date`, `driver_text`.

Definitions of the underlying features (`backend/quant/features.compute_features`):
`vrp = iv_atm − rv_20` (Yang-Zhang 20-day RV, the IV−RV spread);
`rr_25 = IV(25Δ call) − IV(25Δ put)`; `ts_slope = iv_atm − VIX/100`. All are decimal
vol.

## 5. Normalisation windows and the percentile convention

* Window: **252 prior observations; minimum 120**, else the component is UNKNOWN
  (`WINDOW_OBS = 252`, `MIN_OBS = 120`; methodology §9).
* Percentile: `pct = mean(window < x)` ∈ [0, 1] (`percentile_of`). This is
  `compute_features`' own `iv_percentile` convention. Ties count as "not below".
* No winsorisation beyond the percentile transform.
* Read depth: one read of the last `VOL_HISTORY_ROWS = 1000` `vol_feature_history`
  rows before D (about 4 years). That covers the 253 ranked rows plus the 600-day
  z lookback of the oldest. A row whose 600-day lookback is not fully inside the read
  gets **no z**. It is never given a z over a truncated window (`_z_values`,
  `complete_from`).
* `regime` is the only live input. `load_feature_series` keeps one row per day: the
  latest in-session near-tenor `feature_snapshot` row (expiry-day rows excluded), with
  a 600-day lookback (`FEATURE_LOOKBACK_DAYS`).

## 6. The `vol_feature_history` backfill

### 6.1 What it is

`vol_feature_history` (`backend/history/vol_features.py`) holds one end-of-day row of
vol features per bhavcopy session, rebuilt from the NSE F&O bhavcopy closes already in
`fo_bhavcopy_row`, plus `india_vix_daily` and `daily_ohlc`. It exists because
`feature_snapshot` only holds rows since the live scrapes started (2026-07-27, per the
module docstring). That is far too short for 120–252 prior observations.

* **Method `vol_history_v1`**, source `bhavcopy_eod`, tier `TIER_B_DAILY`.
* **Tenor series "near":** the nearest listed expiry with 4 ≤ calendar DTE ≤ 12 (12 =
  `quant.pipeline.TENOR_SPLIT_DAYS`). The front weekly is rolled once fewer than 4
  calendar days remain. If no expiry is in the band, every chain feature is NULL with
  a reason. Another tenor is never substituted.
* **Reused math, nothing re-derived:** chain → IV/delta via
  `rules.select.BhavcopyAdapter.expiry_chain` (forward from put-call parity on traded
  closes, Black-76 `pricing.implied_vol`). ATM IV is
  `rules.gate_inputs.atm_iv_from_rows`, the daily-tier definition: linear in strike
  between the nearest OTM put below and the nearest OTM call above the forward, both
  within 1 % of it. Every feature value comes from `quant.features.compute_features`.
  A drift guard raises if `compute_features`' `iv_atm`/`rr_25` disagree with the
  inputs.
* **Point in time:** row D uses `fo_bhavcopy_row` with trade_date = D, the VIX close
  dated D, `daily_ohlc` bars ≤ D, and prior rows of this table. It is known only after
  D 15:30 IST.
* **Append-only and derived-only:** `INSERT OR IGNORE` on (symbol, date). The triggers
  `trg_vfh_no_update` / `trg_vfh_no_delete` abort UPDATE and DELETE. `DROP TABLE` is
  not blocked; dropping and rebuilding is the documented procedure
  (`CALENDAR_EVENT_RISK_OPERATIONS.md` §4.2).
* **Provenance per row:** `inputs` (JSON), `inputs_sha256`, `code_sha256` (over
  `vol_features.CODE_FILES`), `method_version`, `null_reasons`, `computed_at`.
* **Staleness:** a late or corrected input never reaches a stored row. `verify`
  recomputes every row and compares `inputs_sha256`, read-only. It runs weekly (Sun
  08:15 IST) and on demand with `--verify`.

Live state (read-only queries on `data/irondesk.db`, 2026-11-14):

| Fact | Value |
|---|---|
| Rows | 1446, 2021-01-01 .. 2026-11-13, all `vol_history_v1` / `bhavcopy_eod` |
| NULL `iv_atm` / `vrp` / `ts_slope` / `rr_25` | 30 / 50 / 43 / 30 |
| Latest verify (`eventcal_job_run_v2`, job `vol_history_verify`, trigger startup, 2026-11-14T18:22:57Z) | checked 1446, matched 1446, mismatches 0, `code_sha_changed` 0 |
| `india_vix_daily` | 2021-01-04 .. 2026-11-13 |
| `daily_ohlc` | 2021-02-15 .. 2026-11-13 |

### 6.2 How it was validated

There are two separate checks.

**(a) Point-in-time exactness.** The Stage 4 commit message (`git show 901afa8`)
reports "PIT-verified (12/12 exact truncated recomputes), all pre-existing tables
bit-identical". The tests are in `tests/test_vol_history_backfill.py`.

**(b) Agreement with live, on the scale SV consumes.** `scripts/validate_vol_history.py`
does this. It is read-only (`sqlite mode=ro`) and should be run on a `.backup` copy.
Thresholds were fixed before it ran:

* For each date D with both a backfill row and a collapsed live row, rank **both** the
  live value and the backfill value against the same backfill history:
  `P(x, D)` = fraction of the last 252 non-NULL backfill values dated < D that are
  < x, undefined if fewer than 120. Then dP = P_live − P_bf.
* **Live daily collapse:** the last near-tenor (`dte_cal ≤ 12`, status ok, NIFTY)
  `feature_snapshot` row with `ts_ist` in [15:00:00, 15:30:00] IST. Ties go to the
  smallest `dte_cal`, then the highest snapshot id. Expiry mismatches are counted,
  not dropped.
* **PASS iff** Spearman(P_live, P_bf) ≥ 0.80 **and** median |dP| ≤ 0.10 **and**
  |mean dP| ≤ 0.05, with n ≥ 20 (else `INSUFFICIENT_N`). An undefined correlation is
  FAIL.

**Verdicts.** The script prints PASS / FAIL / INSUFFICIENT_N per feature. In this
document, **MIXABLE** means PASS: the live and backfill series rank days the same way
within the thresholds. **BACKFILL_ONLY** means FAIL: the live and backfill values must
not be ranked in one window. These two labels are this document's names. The script
does not emit them.

| Feature | Script verdict | Classification |
|---|---|---|
| `iv_atm` | PASS | MIXABLE |
| `rv_20` | PASS | MIXABLE |
| `vrp` | PASS | MIXABLE |
| `ts_slope` | PASS | MIXABLE |
| `rr_25` | PASS | MIXABLE |
| `iv_rank` | FAIL | BACKFILL_ONLY |
| `iv_percentile` | FAIL | BACKFILL_ONLY |
| `vrp_z` | FAIL | BACKFILL_ONLY |
| `bf_25` | FAIL | BACKFILL_ONLY |
| `rr_25_z` | FAIL | BACKFILL_ONLY |

Source of the verdicts: `fragility.HISTORY_NOTE` and methodology §6 "Source
amendment". Both state that the validation "passed the raw features (iv_atm, rv_20,
vrp, ts_slope, rr_25) against live but failed the derived ones (iv_rank,
iv_percentile, vrp_z, bf_25, rr_25_z)". The stated cause: live derived values are
ranked over only ~56 sessions of live history.

**Recorded statistics.** These were not saved in the repo when this document was first
written. They come from one run of `scripts/validate_vol_history.py` with `--json` on a
read-only `.backup` copy of the live DB, made 2026-11-14 (the script opens the DB with
`mode=ro`). Settings as the script fixes them: thresholds rank corr ≥ 0.80, median
|dP| ≤ 0.10, |mean dP| ≤ 0.05; `MIN_N` 20; history window 252, minimum 120; live
collapse window [15:00:00, 15:30:00] IST; near tenor `dte_cal` ≤ 12.

| Fact | Value |
|---|---|
| Backfill rows on the copy | 1445 |
| Live dates with a collapsed near-tenor row | 31 |
| Matched dates (live and backfill) | 29, 2026-07-28 .. 2026-11-12 |
| Expiry mismatches among matched dates (counted, not dropped) | 6 |

| Feature | n | Rank corr (P_live, P_bf) | Median \|dP\| | Mean dP | Verdict |
|---|---|---|---|---|---|
| `iv_atm` | 28 | 0.988 | 0.008 | +0.002 | PASS |
| `rv_20` | 29 | 0.957 | 0.016 | −0.015 | PASS |
| `vrp` | 28 | 0.950 | 0.022 | +0.014 | PASS |
| `ts_slope` | 27 | 0.933 | 0.020 | +0.004 | PASS |
| `rr_25` | 28 | 0.958 | 0.030 | −0.022 | PASS |
| `iv_rank` | 21 | 0.883 | 0.341 | +0.310 | FAIL (median, mean) |
| `iv_percentile` | 21 | 0.900 | 0.198 | +0.125 | FAIL (median, mean) |
| `vrp_z` | 21 | 0.851 | 0.179 | −0.044 | FAIL (median) |
| `bf_25` | 28 | 0.917 | 0.069 | +0.067 | FAIL (mean) |
| `rr_25_z` | 25 | 0.767 | 0.123 | −0.103 | FAIL (corr, median, mean) |

The verdicts match the PASS / FAIL split above. The "FAIL (…)" notes name the
thresholds each feature missed, read from the numbers. Every n is at least 20 but at
most 29. The sample covers one regime, Jul-Nov 2026. To reproduce the statistics, run
on a copy:

```
sqlite3 data/irondesk.db ".backup /tmp/irondesk_copy.db"
python -m scripts.validate_vol_history --db /tmp/irondesk_copy.db --json /tmp/vol_validation.json
```

A later copy holds more live dates, so its numbers will differ from the table.

### 6.3 Why SV percentiles use the backfill series exclusively

Every percentile component (IV percentile, VRP z, term structure, skew, and the IV side
of the RV gap) takes **both** the 252-observation window **and** the ranked
previous-session observation from `vol_feature_history` alone. Live
`feature_snapshot` values are never used for them. This is enforced by
`test_percentile_components_use_the_backfill_only` in
`tests/test_eventcal_fragility.py`.

1. **The derived features failed (BACKFILL_ONLY).** Live `iv_percentile`, `vrp_z` and
   `rr_25_z` are ranked over a ~56-session live window, so they mean something
   different from a 252-session rank. SV therefore recomputes them from the
   backfill's raw columns (`iv_atm`, `vrp`, `rr_25`) with `compute_features`'
   formulas. The stored derived columns are not read either.
2. **Even the MIXABLE raw features are different definitions.** Daily-tier ATM IV is
   interpolated between OTM closes, while live `iv_atm` is the CE+PE own-IV mean at
   the strike nearest the forward (`vol_features.py` docstring). A PASS means the
   ranks agreed on ≤ 29 dates (§6.2). It does not mean the values are identical. Mixing
   would "rank one definition inside a window of another" (`fragility.HISTORY_NOTE`).
3. **The PIT convention needs an EOD observation of the previous session**, which the
   backfill provides. Live intraday values of session D would break §3.
4. **If the table is absent or empty, the history components go UNKNOWN** with
   `NOT_BACKFILLED_REASON` ("volatility history not backfilled - run python -m
   scripts.backfill_vol_history"). There is no fallback to the short live window.

## 7. UNKNOWN rules

A component is UNKNOWN (with a `reason`; never 0, never LOW) when:

* P has no row in its source table (vol history, VIX, or feature_snapshot for regime);
* P's value is NULL (e.g. `iv_atm` NULL: no expiry in the 4–12 DTE band, see
  `null_reasons`);
* fewer than 120 prior observations exist in the window;
* a z-score cannot be formed: fewer than 10 (`vrp`) / 5 (`rr_25`) prior obs in the
  600-day lookback, or a lookback cut off by the 1000-row read;
* **realised-vol gap:** the RV forecaster cannot be loaded, `authorise_point_forecast`
  fails at D, or the forecast for P is unavailable;
* **liquidity_stress: always** (see below);
* **regime:** no stored regime, an unmapped label, or **R7 with confidence 0** ("pricing
  state unknown (no VRP)");
* `vol_feature_history` absent or empty: all five history components UNKNOWN.

**SV as a whole is UNKNOWN** when more than 2 core components are UNKNOWN, or when none
is OK. The score is then `None`, the band UNKNOWN, and the reason names every missing
component.

Practical consequence: `liquidity_stress` is permanently UNKNOWN, so **only one more
core component may drop before SV goes UNKNOWN.** One missing VIX close for P removes
two components (level and 5-session change), so SV goes UNKNOWN. One missing
`vol_feature_history` row for P removes five, so SV goes UNKNOWN. The prereg (§2.3)
also notes that `regime` is UNKNOWN before 2026-07-27 (no `feature_snapshot`) and the
RV gap before 2023-04-25 (authorisation). Historically SV is therefore expected to be
measurable only from 2023-04-25.

## 8. Deferred inputs: NOT computed

These appear in the output as `not_computed` with state `NOT_COMPUTED`
(`fragility.DEFERRED`). They are not faked.

| Input | Why not computed |
|---|---|
| Market breadth | No breadth data exists anywhere in the app |
| Multi-expiry IV term curve | Only the near-IV-vs-VIX proxy (`ts_slope`) exists; a true multi-expiry curve is not built |
| Consensus dispersion / positioning | Needs `event_outcome_v2` consensus capture (Stage 6+) |
| Spot-forward basis | Not built in Stage 4 (derivable from `ChainSnapshot.spot/forward`) |

**Liquidity stress** is in the core set but is always UNKNOWN.
`check_strategy_liquidity` is a per-candidate pass/fail check over a strategy's legs.
It returns no spread % to normalise, and SV has no strategy candidate at the
market-state level (`LIQUIDITY_UNKNOWN_REASON`). It counts against the
2-UNKNOWN allowance.

## 9. `ts_slope` sign convention

`ts_slope = iv_atm − VIX/100` (`quant/features.py`, line 282; the same in the backfill).
**Positive = backwardation**: near-expiry ATM IV above the 30-day VIX proxy, an
inverted, fragile curve. `quant/regime.py` documents the same sign. Methodology §6
originally said "inversion (negative) ⇒ fragile: 1 − pct", which assumed the opposite
sign and would have scored normal contango as fragile. The **semantic** (inversion ⇒
fragile) is implemented: **score = pct(ts_slope)**. A more positive slope scores as
more fragile (`fragility.DEVIATIONS`; methodology §6 has been amended to match).

Known caveat (`docs/IRONDESK_CURRENT_STATE.md`, findings table): `iv_atm − VIX/100`
mixes weighted-trading-time IV with calendar-time VIX, which gives about a −1 vol-pt
bias. For a monthly (DTE > 30) snapshot the sign semantics invert. The SV series is
the 4–12 DTE near tenor, so the monthly inversion does not apply. The bias is not
removed. A constant bias does not change a percentile, but a DTE-dependent one can.

## 10. Regime map (PROVISIONAL)

Methodology §6 anchors only "low-vol … 0.3" and "vol-spike R5: 1.0" and elides the
rest. The full map in `fragility.REGIME_MAP` is a PROVISIONAL constant:

| Regime | Score | Description (code) |
|---|---|---|
| R1 | 0.3 | Sweet Spot (rich vol, stable, range) |
| R2 | 0.5 | Cheap Vol (cheap, stable, range) |
| R3 | 0.8 | Expanding (cheap vol, building) |
| R4 | 0.7 | Strong Trend (breakout) |
| R5 | 1.0 | Vol Spike |
| R6 | — | Not mapped: re-classified with `event_flag = 0` (SV is calendar-independent) |
| R7 | 0.5 | Ambiguous (UNKNOWN if confidence is 0) |
| R8 | 0.6 | Recovery (elevated vol contracting) |

R6 is the `event_flag` override in `classify_regime`. The legacy `event_calendar` table
that feeds `event_flag` has 0 rows, and no stored `feature_snapshot` row is R6
(11076 rows, 0 with `event_flag > 0`, 0 with regime R6; read-only query 2026-11-14).
The re-classification is therefore defensive.

## 11. Stage 6 calibration (measured 2026-11-14: FAIL, stays PROVISIONAL)

Prereg §4.2, criterion SV-1: on sessions with SER state OK and SER < 25.0 and SV state
OK, Spearman IC(SV, ρ5) ≥ 0.10 **and** two-sided bootstrap p < 0.05. ρ5 is the
next-5-session realised-vol ratio defined in prereg §3. With fewer than 100 sessions
in the subset, SV-1 is not passed. A fail keeps PROVISIONAL and the numbers are
published (prereg §7). (When this document was first written, none of this had been
run.)

**Result** (`eventcal_calibration_v1` row 2, verdict PROVISIONAL; details in
`docs/HISTORICAL_EVENT_VALIDATION.md` §5):

| | IC | p (bootstrap, L 21) | 95 % CI | n | Reading |
|---|---|---|---|---|---|
| SV-1, whole sample | −0.183 | 0.181 | [−0.444, 0.092] | 178 | **FAIL** |
| H1 (reported only) | −0.316 | 0.437 | [−0.724, 0.251] | 44 | insufficient evidence (n < 100) |
| H2 (reported only) | −0.184 | 0.260 | [−0.495, 0.145] | 134 | would fail |
| `@C2C` secondary | −0.149 | 0.179 | [−0.369, 0.071] | 178 | would fail |
| `@AUTH` secondary | −0.183 | 0.173 | [−0.434, 0.086] | 178 | would fail |

The point estimate is negative but not significant. The sample starts 2023-04-25,
because SV is UNKNOWN before the RV gap is authorised (§7). SV stays PROVISIONAL. Any
new attempt needs a new pre-registration, tested only on sessions after its freeze
date.

## 12. Limitations (stated plainly)

* **Uncalibrated.** Weights (equal), directions, the regime map, the Δ5 definition and
  the 2-UNKNOWN allowance are heuristics. The one pre-registered test found no evidence
  that SV ranks forward realised vol over the HAR forecast (SV-1 FAIL, §11).
* **Equal-weight mean of correlated inputs.** IV percentile, VIX level, VRP and the RV
  gap share the IV/VIX factor, so SV over-weights the vol-level factor. Nothing
  corrects for that.
* **Mixed directions are by design.** Low IV raises `iv_percentile`'s score, while high
  VIX raises `vix_level`'s. A calm low-vol day and a stressed day can both reach
  middling SV for different reasons. Read the `drivers`, not just the number.
* **One session stale.** SV ranks P's close. An intraday shock on D is not in SV at the
  15:00 decision.
* **Brittle to single gaps.** With liquidity permanently UNKNOWN, one missing VIX close
  or vol-history row makes SV UNKNOWN (§7).
* **Holiday calendar.** P comes from `feed.calendar.previous_trading_day`, whose
  holiday list is complete only for 2025–2026 (`HOLIDAY_LIST_COMPLETE_YEARS`; 2027
  holds only 2027-01-26). In other years P can be an unlisted exchange holiday. P then
  has no row, and the components go UNKNOWN rather than being substituted.
  `backend/eventcal/reconstruction.py` reports this as shipped behaviour. The same
  incomplete list can overstate `t_years` for pre-2025 rows
  (`inputs["time_to_expiry_note"]`).
* **Validation is narrow.** Agreement with live was tested on ≤ 29 dates, in one
  regime (Jul–Nov 2026), on the percentile scale only. The statistics are in §6.2.
* **The regime component is live-only** (from 2026-07-27) and uses intraday-collapsed
  `feature_snapshot` rows, unlike the EOD backfill.
* **Stale history is possible between verifies.** A re-ingested bhavcopy or a revised
  VIX close never updates stored rows. It is detected by the weekly verify and fixed
  only by the manual rebuild.

## 13. Code map

| What | Where |
|---|---|
| SV entry point | `backend/eventcal/fragility.py: surprise_vulnerability` |
| Component builders | `_ranked_feature`, `_vix_components`, `_rv_gap`, `_regime` |
| z recomputation | `_z_values`, `vol_series_from_history` |
| History readers | `backend/history/vol_features.py: rows_before`, `prior_values` |
| Backfill / verify | `vol_features.backfill`, `vol_features.verify`; CLI `scripts/backfill_vol_history.py` |
| Validation | `scripts/validate_vol_history.py` |
| Incremental refresh / weekly verify / health | `backend/history/jobs.py: vol_history_incremental`, `vol_history_verify`, `vol_history_health` |
| Consumer | `backend/eventcal/scoring.py: surprise_vulnerability_component`, `composite` |
| Tests | `tests/test_eventcal_fragility.py`, `tests/test_vol_history_backfill.py` |
