# S7 pre-registration: stress, touch and net-EV models for IRON_CONDOR_V1

**Status: FROZEN before any fit (2026-11-12).** The sha256 of this file is pinned in
`backend/forecast/s7_contracts.py` (`PREREG_SHA256`) and asserted by
`tests/test_s7_contracts.py`; it is recorded in the `config` of every
`forecast_model_registry` row the three models write. Any change to this text is a
new pre-registration (a new file version AND a new model `version`), never an edit
of a criterion after results are seen. A model that fails its criteria below is
registered `REJECTED` with its numbers, and its gate stays
`REJECTED_FORECAST_UNAVAILABLE`. That is a legitimate outcome of this study.

Nothing in this document changes a rule: the gate thresholds (stress_prob_max
0.25 / 0.20 / 0.15, touch_prob_max 0.40 / 0.35 / 0.30, EV > 0, emergency 0.35 /
0.50 on 2 consecutive 15-min readings) are read from the frozen rule toml and are
not restated as inputs to anything here except as the points at which calibration
is checked.

## 0. Common conventions

| Item | Rule |
|---|---|
| Session series | the NSE session list the codebase already uses: `fo_bhavcopy_row` NIFTY trade dates ∪ `daily_ohlc` NIFTY dates (`forecast/stress_labels.load_history`). Muhurat sessions stay in the series and get no decision row. |
| Closes | `daily_ohlc` NIFTY close `C_s`, high `H_s`, low `L_s`, open `O_s`; `india_vix_daily` close `V_s`. |
| Returns | `r_s = ln(C_s / C_{s-1})` on consecutive series sessions with both closes. A return across a missing close is undefined and every feature window that contains it is **unavailable** (never interpolated). |
| Decision instant | the template's `entry.decision_time` on session D (15:00:00 IST for the paper version 4; 10:00:00 for version 1). |
| Point-in-time cut `L(as_of)` | the last series session whose 15:30 IST close instant is ≤ `as_of`. For the 15:00 decision on D this is D−1; for a daily EOD mark stamped 15:30 on D it is D. No feature ever reads a close after `L`. The decision-time spot (and VIX) reading on D is used only where the provider observes it at or before the decision instant (live snapshot). |
| Look-ahead guard | every result carries `features_through = L` and `as_of`; the provider refuses a result whose `features_through ≥ session_date` for a decision (`forecast_quality`, I8) and whose `as_of` is after the decision instant. |
| Missing inputs | any missing feature, strike, forecast, cost rate or history makes the result **unavailable with the specific reason**. No default value is ever substituted. |
| Labels | use future data by construction (that is what a label is) and are never joined into a feature. |
| Training data at a decision | only samples whose label window ended strictly before `L − embargo` (same purge + embargo as the OOS splitter). Every model **refits at every decision** from data knowable before it (the RV_HAR pattern), so historical decisions in an experiment are never scored with coefficients fitted on later data. |
| Research DB | `scratchpad/review_scratch/s7_research.db`, built by `scripts/s7_build_research_db.py` from the live DB read-only (its `s7_meta` table records the source mtime, row counts and the sha256 of the A6 CSVs). Fitting and OOS evaluation read it; the runtime reads the live tables through the same loader (`s7_contracts.ResearchData`), which accepts either DB (the research DB exposes `fo_bhavcopy_row` as a view). |
| Stress labels | always computed by `forecast/stress_labels.label_series` from the template `[stress_event]` block (the approved A6 code). The research table `stress_labels_a6` is a cached copy of the same function's output and must match it exactly (tested); it is never the source of truth. |
| Metrics | computed with `backend/forecast/calibration.py` only. |
| Registry row | `register_model(...)` with `kind="probability"` (EV: `kind="point_forecast"`), `config = {"prereg_sha256", "prereg_path", "model", "features", "walk_forward", "acceptance", "research_db": {"path", "s7_meta"}}`, `config_hash = sha256(canonical JSON of config)` (as `forecast/rv.config_hash`), `metrics = {"folds", "overall", "criteria", "authorisation": {"target_end_dates"}, "rows"}`, `status` per §5. |
| Authorisation at a decision D | the latest registry row for the exact (model_id, version, config_hash) has `status == CALIBRATED` **and** ≥ `min_oos_obs = 250` OOS forecasts whose label window ended strictly before D (`calibration.authorisation_count`; same rule as the RV point forecast). Otherwise the input is unavailable with that reason. |
| Randomness | numpy `default_rng(seed)` with `seed = int(sha256(model_id + ISO decision date)[:8], 16)` so every result is reproducible. |

## 1. STRESS_TRANSITION_3S_V1 (gate 11, emergency stress reading)

### 1.1 Target
Exactly the rule text (template `[stress_event]`, A6, approved 2026-11-12):
*"India VIX close-to-close +25 % within 3 sessions OR |NIFTY 1-day return| ≥ 2.5 × trailing 20-day stdev within 3 sessions"*, as implemented by `stress_labels.label_series` with readings R-a (VIX base = decision session close), R-b (σ window ends the session before the tested return), R-c (log returns, ddof 1). `y(D) = 1` if the label is True, `0` if False; sessions with an unknown (tri-state None) label are **excluded** from training and scoring. Horizon H = 3 sessions; the label window of decision D is [D+1, D+3], so `t1(D) = index(D) + 3`. Note that the label's VIX base `V_D` is the close of D, after the decision: it belongs to the label, never to a feature.

### 1.2 Features (12), all from closes ≤ L = L(as_of); L = D−1 for the decision
Let `σ20(s)` = sample stdev (ddof 1) of `r_{s-20} .. r_{s-1}` (the A6 σ, point in time); `RVn(s) = sqrt(mean(r_{s-n+1..s}²))`.

| # | name | definition |
|---|---|---|
| 1 | `vix_log` | `ln V_L` |
| 2 | `vix_z60` | `(V_L − mean(V_{L-59..L})) / stdev(V_{L-59..L})` (ddof 1) |
| 3 | `vix_chg1` | `ln(V_L / V_{L-1})` |
| 4 | `vix_chg5` | `ln(V_L / V_{L-5})` |
| 5 | `rv5_rv22` | `ln(RV5(L) / RV22(L))` |
| 6 | `rv22_log` | `ln(sqrt(252) · RV22(L))` |
| 7 | `absret_z1` | `|r_L| / σ20(L)` |
| 8 | `max_absret_z5` | `max_{s ∈ L-4..L} |r_s| / σ20(s)` |
| 9 | `vrp22` | `V_L / 100 − sqrt(252) · RV22(L)` |
| 10 | `since_trigger` | `ln(1 + min(60, L − s*))` where `s*` is the last session ≤ L on which an A6 **trigger** fired (`stress_labels.trigger_sessions` logic: VIX `max_{t∈[s-3,s-1]} V_s/V_t − 1 ≥ 0.25` or MOVE `|r_s| ≥ 2.5 σ20(s)`; both known at the close of s). No trigger within the last 60 sessions → `ln 61`. |
| 11 | `ret5` | `ln(C_L / C_{L-5})` |
| 12 | `ret22` | `ln(C_L / C_{L-22})` |

Every feature needs the full window with no undefined return or missing VIX close, else the sample/decision is unavailable. The set is fixed; no feature is added, dropped or transformed after results are seen. (The decision-time intraday move on D is deliberately **not** in v1: it cannot be evaluated out of sample on the bhavcopy era, where no intraday reading exists; a v2 with it needs its own pre-registration.)

### 1.3 Model form
L2-regularised logistic regression (numpy + `scipy.optimize.minimize`, L-BFGS-B, analytic gradient, `gtol 1e-8`, `maxiter 500`): features standardised with the **training-set** mean and stdev; objective
`J(w, b) = mean_i NLL_i + (λ / (2n)) ‖w‖²`, intercept `b` unpenalised.
Hyper-parameter grid (fixed): `λ ∈ {0.01, 0.1, 1, 10, 100}`.
λ selection (fixed, nested, never touching the outer test fold): inside each training set, an inner `PurgedWalkForward(first_train_sessions = ⌊0.5·n_train_sessions⌋, test_sessions = ⌈0.5·n_train_sessions / 3⌉, embargo_sessions = 3)`; λ minimising the mean inner-OOS log loss; ties → the larger λ. Refit on the whole training set with that λ.

### 1.4 Walk-forward (outer, OOS)
Session index over the decision-session series from 2021-02-15 (first NIFTY close). Samples: sessions with a known label and complete features (`t0 = index(D)`, `t1 = t0 + 3`).
`PurgedWalkForward(first_train_sessions = index(first session of 2023), test_sessions = 63, embargo_sessions = 3, min_train = 100)`. The first test fold starts on the first session of 2023 (training 2021-03 .. 2022-12, which holds 419 known labels / 40 positives on the research DB as built); folds step by 63 sessions to the last session with a known label. Reference (climatology) forecast for a test sample = the positive rate of **its fold's training set**.

### 1.5 Acceptance criteria for `CALIBRATED` (all must hold on the pooled OOS rows)
| criterion | required |
|---|---|
| `n_oos` | ≥ 250 |
| Brier skill score vs the fold climatology | > 0 |
| log-loss skill vs the fold climatology | > 0 |
| ECE (10 equal-count bins) | ≤ 0.05 |
| reliability: every bin with ≥ 30 obs | \|obs − mean p\| ≤ 0.05 |
| pass-region honesty at the gate thresholds τ ∈ {0.15, 0.20, 0.25}: among OOS forecasts with p ≤ τ (≥ 30 of them) | observed rate ≤ τ + 0.05 (a τ with < 30 forecasts is reported, not failed) |
Else `REJECTED` with every number recorded.

### 1.6 Outputs at run time
* **Decision** (`predict(features, as_of = decision_ts)`): `ProbabilityResult(value = p, calibrated = authorised per §0, as_of = decision_ts, features_through = D−1, model_ref)`. The provider maps it to `ForecastInput(value, calibrated, as_of, model_id, source, unavailable_reason)`.
* **15-min emergency reading** (`reading(as_of = mark_ts)`): the same model at `L(mark_ts)`; `as_of = mark_ts`. Inside one live session the stress reading is therefore constant (daily resolution; stated honestly — the touch reading is the intraday one). An unavailable reading is recorded as "emergency check unavailable" and never causes an exit (`rules/exits.py`).
* **Deployed fit**: at each decision on D, refit on all samples with `t1 < index(D) − 3` (the splitter's training rule with `a = index(D)` and embargo 3: labels resolved and embargoed before the decision) using the §1.3 rule; cached per session.

## 2. SHORT_STRIKE_TOUCH_V1 (gate 12, emergency touch reading)

### 2.1 Target
Exactly the rule text: *P(spot touches either short strike before the time exit)*. For decision D with selected expiry E_x, time-exit session E = last series session before E_x (`exits.last_session_before_expiry`) and short strikes `K_p < S < K_c`:
`y(D) = 1` if any session `s ∈ [D+1, E]` has `L_s ≤ K_p` or `H_s ≥ K_c` (daily_ohlc high/low), else 0. `t1(D) = index(E)`. Both strikes and all highs/lows through E must exist, else the sample is excluded. Approximations, stated: the post-decision slice of D (15:00–15:30) is not observable in daily data and is excluded; the last 30 minutes of E (after the 15:00 time exit) are included.

### 2.2 Historical structure sample (the strikes the model is scored on)
For each bhavcopy session D: expiry by the frozen DTE rule (closest to 14 calendar days in [11, 17], tie → later) on the listed expiries of D; spot = UDiFF `UndrlygPric` majority value, else the daily_ohlc close of D; forward and per-row IV / delta exactly as `rules/select.BhavcopyAdapter.expiry_chain` (Black-76 on traded closes, trading-weighted clock, [quant].r/q); shorts = nearest OTM traded strike to |Δ| 0.16 within 0.03 (`select.nearest_otm_short`, daily price required); wings = nearest listed strike at least `ceil(1 % spot / step) · step` beyond each short (`select.wing_strike`; step from the dated contract spec). Sessions with no valid pair are not samples. The sample is cached in an additive table `s7_structure_sample` (a pure function of stored rows; a test recomputes random rows).

### 2.3 Inputs at a decision / reading
`S` (spot at the instant: live snapshot spot; daily tier: the session's underlying as above), `K_p`, `K_c`, `σ_fc` = the **authorised** RV_HAR forecast over the holding horizon (`gate_inputs.rv_forecast_input`, vol points / 100; unavailable → touch unavailable), `τ` = remaining time in years on the trading clock: `(n_sessions_after_now_through_E + fraction_of_current_session_remaining) / 252` (for the decision at 15:00 on D: sessions D+1..E plus 0.5 h / 6.25 h of D), `V_L`, `RV5(L)/RV22(L)`.

### 2.4 Model form
**Base** (analytical, no fitted parameter): driftless Brownian motion in log-spot with variance rate `σ_fc²`, barriers `a = ln(K_p/S) < 0 < b = ln(K_c/S)`, `s = σ_fc √τ`;
`P_stay = Σ_{k=-10..10} [Φ((b−2kΔ)/s) − Φ((a−2kΔ)/s) − Φ((b−2a−2kΔ)/s) + Φ((−a−2kΔ)/s)]`, `Δ = b − a` (method of images), `p_base = 1 − P_stay`, clipped to [1e-6, 1−1e-6]. (Tested against Monte Carlo.)
**Recalibration layer** (fixed choice: Platt, extended): `logit p = α + β·logit(p_base) + γ₁·z₁ + γ₂·z₂` with `z₁ = ln(V_L/100) − ln σ_fc`, `z₂ = ln(RV5(L)/RV22(L))`, fitted by the §1.3 optimiser on the training samples; α, β unpenalised; L2 `λ/(2n)·(γ₁² + γ₂²)` with the same grid `{0.01, 0.1, 1, 10, 100}` and the same nested inner rule (embargo 13). z₁, z₂ standardised with training mean/stdev. Isotonic is **not** used.

### 2.5 Walk-forward
Same session index. Samples: sessions from the first D on which RV_HAR has a forecast (bars < D, `min_train_obs 250`) with a valid structure and a known touch label. `PurgedWalkForward(first_train_sessions = index(first session of 2023), test_sessions = 63, embargo_sessions = 13, min_train = 100)` (13 sessions = the longest holding horizon of a 17-calendar-day expiry). Climatology = the fold's training touch rate.

### 2.6 Acceptance criteria for `CALIBRATED`
| criterion | required |
|---|---|
| `n_oos` | ≥ 250 |
| BSS vs fold climatology | > 0 |
| log-loss skill vs fold climatology | > 0 |
| ECE (10 equal-count bins) | ≤ 0.05 |
| reliability, bins with ≥ 30 obs | \|obs − mean p\| ≤ 0.05 |
| pass-region honesty at τ ∈ {0.30, 0.35, 0.40} (≥ 30 forecasts with p ≤ τ) | observed touch rate ≤ τ + 0.05 |
| coverage at the emergency threshold 0.50: among forecasts with p ≥ 0.50 (≥ 30) | observed rate ≥ 0.40 (the emergency region is not crying wolf) |
The base model's own metrics are recorded alongside (informational). Else `REJECTED`.

### 2.7 Outputs at run time
* **Decision**: `ProbabilityResult(value = p, calibrated = authorised, as_of = decision_ts, features_through = D−1 for V_L / RV ratio; spot and strikes as of the decision snapshot)`. Prerequisite: the strikes gate passed (the evaluator's prerequisite); otherwise unavailable "no selected strikes".
* **15-min reading**: `S` = the mark snapshot's spot, `τ` from the mark instant, `σ_fc` = the decision day's authorised forecast re-used unchanged (the horizon forecast is made once per decision; a later session's reading uses that session's own forecast from bars < that session), recalibration fitted at `L(mark_ts)`. `as_of = mark_ts`. Unavailable → "emergency check unavailable", never an exit.

## 3. NET_EV_PATH_V1 (gate 14)

### 3.1 Target
Exactly the rule text: *forecast net EV after costs per lot > 0* — the expected net P&L in INR per lot of the selected condor from the decision to the exit the rules would take, after dated costs. `kind = "point_forecast"`.

### 3.2 Inputs (all required; any missing → unavailable with the reason)
Selected legs with entry prices (live: sell bid / buy ask of the decision snapshot; daily tier: traded closes less the R1 haircut 5 % / 0.05 pt min) and per-leg entry IVs (live `iv_own`; daily: IV solved from the session's traded closes), gross credit `C`, contractual max loss `Lmax`, lot size and multiplier, `S`, `σ_fc` (authorised RV_HAR), the **calibrated, authorised** stress probability `p_s` at D (§1), the touch artefact (§2, for the emergency reading on paths), the dated cost schedule covering D and every possible exit date (`costs_dated`; `CostsUnavailable` → unavailable), the exchange session list through E_x, `[quant].r, q, weekend_weight`.

### 3.3 Path simulation (Monte Carlo, N = 2,000 paths, fixed seed per §0)
* **Grid**: 15-minute bars 09:15–15:30 IST (25 per session) from the decision instant (the remaining bars of D) through 15:00 on E, with one overnight step between sessions. τ at each bar = `pricing.time_to_expiry(bar instant, E_x)` on the trading-weighted clock (precomputed; deterministic).
* **Diffusion**: per-session variance `v = σ_fc² / 252`. Overnight share `ω = var(ln O_s/C_{s−1}) / var(r_s)` over the 250 series sessions ending at L (point in time), clipped to [0.05, 0.60]; overnight step `N(0, ω v)`, each intraday bar `N(0, (1−ω) v / 25)`. No drift. Returns are Gaussian in the non-stress regime.
* **Stress mixture**: with probability `p_s` the path is a stress path. A stress path resamples one historical **trigger session** `s*` from the point-in-time pool (A6 trigger sessions with `s* ≤ L`, each with its signed return `r_{s*}` and VIX rise `ρ = max_{t∈[s*−3, s*−1]} V_{s*}/V_t − 1`, floored at 0), uniformly; the jump `r_{s*}` is added to the overnight step into a session chosen uniformly from the 3 sessions after D (the A6 window; sessions after E are dropped from the choice), and from that step on every diffusion increment is scaled by `m = 1 + ρ` and every leg's IV is multiplied by `m` (sticky-strike at the entry IV with a proportional stress uplift; VIX is a 30-day IV index, so its rise is applied as a proportional IV rise). Fewer than 10 trigger sessions in the pool → unavailable.
* **Leg marks** at each bar: `F = S · e^{(r−q)τ}`, Black-76 (`quant/pricing`) with each leg's entry IV (× m after a stress jump). Liquidation prices against us: shorts at `model + h`, longs at `model − h`, `h = max(0.05 · model, 0.05)` (the R1 haircut convention, the only spread model available for the bhavcopy era; live validation may replace it only by a new pre-registration).
* **Intrabar touch** of a short strike: bar-end crossing, plus the Brownian-bridge crossing probability `exp(−2·ln(K/S_i)·ln(K/S_{i+1}) / σ_bar²)` for bars that do not cross at their ends (used for the touch-frequency statistic only; exits act on bar-end prices).
* **Exits** on every bar in the frozen order and with the frozen thresholds of `rules/exits.decide_exit`: emergency (touch reading = §2 model at the bar's spot and τ; the stress reading is held at `p_s` for the whole path — a later session's stress forecast is not simulated; since any approved entry has `p_s < 0.25 < 0.35` the stress leg of the emergency rule never fires on a path, stated honestly), stop A (`debit ≥ 2.0 C`), stop B (`debit − C ≥ 0.5 Lmax`), time (first bar at/after 15:00 on E), profit target (`debit ≤ 0.5 C`); within a bar the template's `simultaneous_priority` (emergency > stop > time > profit_target). Fill at the bar's liquidation prices. A vectorised numpy implementation is allowed only with a test proving equality with `exits.decide_exit` on sampled paths.
* **Costs**: `costs_dated.order_costs` opening fills at the entry prices on D and closing fills at the path's exit prices on the exit date (vectorised linear form, tested equal to `order_costs`).
* **Net P&L per lot** `= (C − debit_exit) · lot_size · multiplier − costs_open − costs_close`. `EV = mean over paths`. Also reported: median, P(loss), 5 % CVaR, exit mix, mean path touch frequency `f_D`, the terminal log-return distribution.

### 3.4 Validation (OOS, every session of the §2.5 sample from the first 2023 session; `p_s` and the touch layer taken from their own walk-forward OOS fits for that session, never from a fit that saw it)
| criterion | required |
|---|---|
| `n_oos` | ≥ 250 |
| PIT of the realised `ln(C_E / S_D)` under each session's simulated terminal distribution (empirical CDF of the N terminal values; C_E is the 15:30 close, 30 min after the simulated 15:00 end — stated) — KS test vs U(0,1) | p ≥ 0.05 |
| 90 % central interval coverage (5th–95th simulated percentiles) | ∈ [0.85, 0.95] |
| touch agreement: `|mean f_D − mean y_D|` over the OOS sessions (y from §2.1) | ≤ 0.05 |
| touch agreement: BSS of `f_D` vs the §2 fold climatology | > 0 |
| dependency | STRESS_TRANSITION_3S_V1 and SHORT_STRIKE_TOUCH_V1 both `CALIBRATED` |
**Trade-level check (reported, NOT a criterion):** for every DAILYRESEARCH shadow trade in the research DB (9 at build time), predicted EV at its decision vs realised net P&L: mean error, sign agreement, Spearman correlation. With n < 30 this is underpowered by construction and is stated as such; it can neither pass nor fail the model.
`CALIBRATED` iff all criteria hold, else `REJECTED`.

### 3.5 Outputs at run time
`EVResult(value = EV in INR per lot, calibrated = authorised (status CALIBRATED and ≥ 250 OOS sessions whose E ended before D), as_of = decision_ts, detail = the §3.3 report)` → `ForecastInput` for gate 14. Prerequisite: the net_credit gate passed. No 15-min reading (EV is not an exit input).

## 4. Walk-forward summary and minimum OOS count

| model | first test fold | step | embargo | purge | min OOS before authorisation |
|---|---|---|---|---|---|
| stress | first session of 2023 | 63 sessions | 3 | label window `[D+1, D+3]` must end before `a − 3` | 250 |
| touch | first session of 2023 | 63 sessions | 13 | label window `[D+1, E]` must end before `a − 13` | 250 |
| EV | first session of 2023 (no fit) | 63 sessions (reporting) | 13 | as touch | 250 |

The splitter is `calibration.PurgedWalkForward`; `calibration.assert_no_leakage` is called on every fold in every evaluation script.

## 5. What is written to the registry
One row per (model, evaluation) with the §0 config, `status ∈ {CALIBRATED, REJECTED}`, `trained_until` = the last label end date used, `metrics` holding the per-fold and pooled numbers, every criterion with its required value, observed value and pass/fail, `authorisation.target_end_dates` (the label end date of every OOS forecast), and the OOS rows (decision date, label end, forecast, outcome). Rows are append-only; a re-evaluation appends. `scripts/stress_oos_eval.py`, `scripts/touch_oos_eval.py`, `scripts/ev_oos_eval.py` (`--register` appends; default read-only) mirror `scripts/rv_oos_eval.py`.

## 6. What this study does not do
* It does not touch any threshold, DTE, strike, wing, exit or sizing rule.
* It does not pick features, λ, bins, folds or criteria after seeing results. If the numbers say REJECTED, the gates stay unavailable and the paper system keeps rejecting on `REJECTED_FORECAST_UNAVAILABLE`.
* It does not mix synthetic data into market history; synthetic series appear only in tests.
* It is paper only; scheduler jobs that call these models catch every exception and record "unavailable".
