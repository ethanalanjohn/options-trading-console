# S7 — Forecast models behind gates 11, 12 and 14 (stress, touch, EV)

Status on 2026-11-13 (research DB extracted from the live DB on 2026-11-12 17:16; re-evaluated under amendment A1): **all three models are REJECTED by their pre-registered criteria**. Gates 11 (stress_probability), 12 (touch_probability) and 14 (expected_value) therefore remain `REJECTED_FORECAST_UNAVAILABLE`, with the registry's reason on the gate metric instead of "no model built". That is the pre-registered outcome of an honest evaluation, not a defect: the rules were not changed to accommodate the models, and the models were not retuned after seeing their results.

Pre-registration: `docs/S7_PREREGISTRATION.md` (frozen; sha256 `83f8c9a843feab0d58fcf17db88d6dd287ce6c0b792a2c1c4f6de63e3980ed3c`) plus the frozen **amendment A1** `docs/S7_PREREGISTRATION_A1.md` (2026-11-13; sha256 pinned as `s7_contracts.PREREG_A1_SHA256`, asserted by tests and embedded, with the original sha, in every registry row's config). Everything below follows them; nothing here relaxes a criterion.

**Why there are two evaluations per model (registry rows #1–#3 vs #4–#6).** A 2026-11-13 review found that the first stress evaluation (row #1) built its training/OOS features at the CLOSE of the decision session D — 30 minutes after the 15:00 decision it certified — while the frozen §1.2 defines every feature at L = D−1 (the cut the deployed prediction always used). Row #1's metrics therefore overstate the deployed skill (BSS 0.0194 at the D close vs 0.0099 at the honest D−1 cut), and row #3 (EV) inherited those forecasts as its p_s input. Amendment A1 §1 corrected the sample construction to the frozen text (feature row = index(D) − 1 in training, OOS and the deployed refit — one cut, one horizon), and the evaluations were re-run and appended as rows #4 (stress), #5 (touch; byte-identical numbers to row #2 — nothing in its pipeline changed) and #6 (EV). Rows #1–#3 remain in the append-only registry as evidence and were always REJECTED; no criterion, feature definition, grid, split or threshold moved.

## 1. What each model is

| gate | model | form | inputs at decision D (15:00 IST) | label / target |
|---|---|---|---|---|
| 11 stress_probability | `STRESS_TRANSITION_3S_V1` (`backend/forecast/stress.py`) | L2 logistic regression on 12 fixed features from NIFTY / India VIX closes ≤ D−1 (`vix_log`, `vix_z60`, `vix_chg1`, `vix_chg5`, `rv5_rv22`, `rv22_log`, `absret_z1`, `max_absret_z5`, `vrp22`, `since_trigger`, `ret5`, `ret22`); λ from {0.01, 0.1, 1, 10, 100} by a nested purged walk-forward inside the training set; refit at every decision on labels resolved ≥ 3 sessions before D | closes through D−1 only (the decision-time spot/VIX reading is recorded, never used: not evaluable OOS on the bhavcopy era) | A6 stress event within [D+1, D+3] (template `stress_event`, APPROVED 2026-11-12; `forecast/stress_labels.label_series`) |
| 12 touch_probability | `SHORT_STRIKE_TOUCH_V1` (`backend/forecast/touch.py`, sample in `s7_data.py`) | analytical double-barrier (method of images, driftless log-spot, |k| ≤ 10) touch probability under the authorised `RV_HAR_V1` forecast and trading-clock τ, recalibrated by an extended Platt layer `α + β·logit p_base + γ1·z_vix_vs_fc + γ2·z_rv5_rv22` (L2 on γ only, same λ rule) | the selected short strikes and spot from the decision snapshot, σ_fc = the authorised RV forecast feeding the iv_premium gate, VIX and RV5/RV22 at D−1 | daily high/low touches either short strike on some session in [D+1, E] (E = time-exit session); structure sample rebuilt with the frozen DTE/strike/wing rules on the bhavcopy (1,178 sessions, 2021-02-15..2026-10-29; cached in the additive table `s7_structure_sample`) |
| 14 expected_value | `NET_EV_PATH_V1` (`backend/forecast/ev_path.py`) | 2,000 Monte-Carlo paths on the 15-min grid from the decision to 15:00 on E; variance σ_fc²/252 per session with a point-in-time overnight share; stress mixture with probability p_s resampling an A6 trigger; sticky-strike Black-76 at entry IVs; liquidation at model ± max(5 %, 0.05); the frozen exits of `rules/exits.decide_exit` (vectorised, equality-tested); dated opening + closing costs; EV = mean net INR per lot | the selected candidate's four legs (live: sell bid / buy ask + snapshot IVs; daily: closes less the R1 haircut), gross credit, lot size (lots = 1), the AVAILABLE stress probability, the CALIBRATED touch model's deployed fit, σ_fc, the dated cost schedule | validation against the realised log-return (PIT), 90 % coverage, the realised touch frequency, and the dependency "stress and touch CALIBRATED" |

No model has a parameter chosen after a result was seen. Features use data knowable at the decision instant only (`s7_contracts.pit_cut`: the last session whose 15:30 close ≤ as_of). Every OOS evaluation is a purged + embargoed expanding walk-forward (`forecast/calibration.PurgedWalkForward`, embargo = the label horizon: 3 sessions for stress, 13 for touch / EV), first test fold 2023-01-02, 63-session steps, `assert_no_leakage` on every fold — and, since A1 §7, a **feature-level point-in-time check**: every stress sample row must equal the features rebuilt at index(D) − 1 (with sampled truncated-series rebuilds), every touch sample's σ_fc / z / τ / p_base must equal the model's own point-in-time recomputation, and every OOS row records its `features_through`. A mismatch aborts the evaluation; nothing is registered.

## 2. Out-of-sample results (research DB, registered rows)

Metrics are computed by `backend/forecast/calibration.py` only; the criteria are the pre-registered ones.

### STRESS_TRANSITION_3S_V1 — registry row #4 (A1 re-evaluation), **REJECTED**

14 folds, 645 pooled OOS decisions (label windows ending 2023-03-28..2026-11-11), base rate 0.0930; features at the deployed D−1 cut (A1 §1). 948 usable samples of 1,348 known labels: 400 known-label sessions are excluded because `vix_z60` needs 60 consecutive VIX closes and `india_vix_daily` (yfinance) has 16 sessions without a close, each blanking the next 60 feature rows (the rule applied literally; a v2 pre-registration could fill the gaps from NSE's official history — a data fix, not a rule change).

| criterion | required | observed | result |
|---|---|---|---|
| n_oos | ≥ 250 | 645 | PASS |
| BSS vs fold-training climatology | > 0 | 0.0099 (Brier 0.0841 vs 0.0850) | PASS |
| log-loss skill | > 0 | 0.0119 | PASS |
| ECE (10 equal-count bins) | ≤ 0.05 | 0.0461 | PASS |
| reliability, every bin with ≥ 30 obs | \|obs − mean p\| ≤ 0.05 | worst gap 0.1003 (4 of 10 bins exceed) | **FAIL** |
| pass-region honesty @0.15 / 0.20 / 0.25 | obs ≤ τ + 0.05 | 0.0826 / 0.0903 / 0.0933 | PASS |

(Superseded row #1 — the pre-A1 evaluation with features at the close of D, an information set no 15:00 decision has — showed BSS 0.0194 / LL skill 0.0307 / ECE 0.0408 / worst gap 0.0906 on 648 rows, i.e. roughly double the honest skill. Both rows are REJECTED; row #1 stays as evidence.)

Reading: small real skill and honest pass regions (the observed stress rate is ≈ 8–9 % wherever the gate would pass), but not reliable bin by bin; with 87 positives each bin holds ≈ 6 events, which is why the per-bin criterion was pre-registered as it is. Decision forecast 2026-11-12 15:00 (research only, not a gate input): P = 0.0637 under the corrected, horizon-aligned fit.

### SHORT_STRIKE_TOUCH_V1 — registry row #5 (A1 re-registration; numbers identical to row #2), **REJECTED**

15 folds, 790 pooled OOS decisions (959 samples 2022-04-08..2026-10-29; touch rate 0.479; mean p_base 0.590). Row #5 re-registers the evaluation under the A1 config (recorded conventions, feature-level PIT checks, `features_through` on every row); nothing in the touch pipeline changed, and every metric equals row #2's.

| criterion | required | observed | result |
|---|---|---|---|
| n_oos | ≥ 250 | 790 | PASS |
| BSS vs fold climatology | > 0 | −0.0183 | **FAIL** |
| log-loss skill | > 0 | −0.0147 | **FAIL** |
| ECE | ≤ 0.05 | 0.0944 | **FAIL** |
| reliability bins ≥ 30 | ≤ 0.05 | worst 0.2316 | **FAIL** |
| pass-region honesty @0.30 / 0.35 | obs ≤ τ + 0.05 | 0.533 (n 15) / 0.556 (n 27) | no evidence (< 30) |
| pass-region honesty @0.40 | obs ≤ 0.45 | 0.583 (n 60) | **FAIL** |
| emergency coverage @0.50 | obs ≥ 0.40 | 0.471 (n 357) | PASS |

Reading: the analytical base over-predicts (0.59 vs 0.48 observed; its σ_fc is biased high vs the realised holding-window vol) and the observed touch rate is flat across barrier-distance buckets — the 16-delta selection already normalises barrier distance — so the recalibration collapses to the climatology (β → ≈ −0.1). Overlapping windows (lag-1 autocorrelation 0.55) make the effective sample far smaller than 790. Bias statement (on every result): the daily-H/L label over-counts touches relative to the live 15-min-sampled reading, so p is biased upward — conservative for gate 12 and the emergency exit. Candidate 2026-11-12 15:00 (24550 PE / 26000 CE, expiry 2026-11-23; research only): p = 0.463.

### NET_EV_PATH_V1 — registry row #3, **REJECTED**

532 OOS sessions simulated (246 touch-sample sessions skipped for lack of a stress OOS forecast on that date, 7 for uncited costs in March 2023, 5 for a session list not reaching the expiry).

| criterion | required | observed | result |
|---|---|---|---|
| n_oos | ≥ 250 | 532 | PASS |
| PIT KS p (ln C_E/S_D) | ≥ 0.05 | 0.0000 (D = 0.1126) | **FAIL** |
| 90 % interval coverage | ∈ [0.85, 0.95] | 0.9417 | PASS |
| \|mean simulated touch − realised\| | ≤ 0.05 | 0.1769 (0.637 vs 0.461) | **FAIL** |
| touch BSS | > 0 | −0.166 | **FAIL** |
| dependency | stress and touch CALIBRATED | both REJECTED | **FAIL** |

Mean simulated EV −1,568 INR per lot with exits emergency 0.46 / stop A 0.47 / profit target 0.07 (the simulated touch readings inherit the touch model's upward bias, so the emergency leg fires far too often on paths). The DAILYRESEARCH trade-level check is reported (n = 4 of 9 usable) and is underpowered by construction, not a criterion. Candidate 2026-11-12 (research only): EV unavailable — stress probability unavailable.

## 3. How the system uses them

* `backend/forecast/registry.py`: `StressTransitionModel`, `TouchProbabilityModel`, `ExpectedValueModel` are adapters over the built models. Each finds the latest `forecast_model_registry` row whose config — minus the `research_db` provenance block — equals the built model's identity, so a row evaluated on the research extraction authorises the same model on the live DB. This matching rule is itself pre-registered (A1 §4), recorded in every config as `authorisation_matching` and surfaced by `/api/rules/models`; the provenance stays in the row, it just does not decide the match.
  * no matching row → the legacy "unbuilt" input (byte-identical to the pre-S7 evaluation; the golden fixtures and `tests/test_s7_integration.py` pin it);
  * matching row not CALIBRATED → unavailable with `"<model> v1: registry status REJECTED: not authorised (registry #id; failed pre-registered criteria: …)"`; no value is computed;
  * CALIBRATED → the model's value at the decision; `calibrated` on the gate input means authorised: ≥ 250 OOS label windows ended before the decision (`s7_contracts.authorise_calibrated`).
* `backend/rules/gate_inputs.py` `S7Inputs`: builds the three gate inputs for both providers (`rules/experiment.py` `DailyProvider` / `LiveProvider`): the registry status is checked before any prerequisite; touch needs the selected short strikes and the authorised RV forecast (one σ_fc for every model, the same forecast the iv_premium gate uses); EV needs the selected candidate's legs and credit, lots = 1 (gate unit INR per lot), the dated costs, the AVAILABLE stress probability and the CALIBRATED touch model's deployed fit. A model exception becomes an unavailable input; nothing raises into a gate.
* 15-min readings: `rules/marks.attach_forecast_readings` adds the stress and touch readings (as_of = the mark) to every live mark in the live-tier experiment and the paper mark job (`rules/paper.run_paper_marks`). The stress reading has daily resolution (constant within a session, stated); the touch reading uses the mark's spot, τ from the mark instant and the reading session's own authorised RV forecast. Unavailable → `rules/exits.py` records "emergency check unavailable" and never exits (unchanged semantics). Daily marks carry no readings (the emergency rule needs two consecutive 15-min readings).
* API `GET /api/rules/models` and the "Forecast models" panel of the TRADING RULES tab: status, registry row, pre-registered criteria with the observed numbers, the frozen pre-registration hash, today's authorisation and the latest paper decision's three gate outputs — displayed as the API gives them, nothing computed on the page.
* Rules toml `[forecasters.STRESS|TOUCH|EV]` (not hashed) name the models; the gate thresholds are the frozen profiles' and were not touched.

## 4. Limitations

* The gates are unavailable until a model is CALIBRATED: the strategy still cannot be APPROVED by a primary variant. That is the honest state.
* Stress: the VIX gaps reduce the usable sample by 29 %; the per-bin reliability criterion is noisy at 87 positives. A v2 (official VIX history, or a different feature set) requires a new pre-registration and model version.
* Touch: the daily-H/L label is not the live 15-min-sampled event (upward bias, conservative); overlapping windows inflate n; the analytical base adds no information beyond the delta-based selection.
* EV: inherits both; the PIT test rejects the path law (ln C_E/S_D) at every sample size used; the trade-level check is underpowered (n = 4).
* The research DB and the live DB must share the session series for the touch identity to match (the walk-forward config records the first test session index); `scripts/s7_register_models.py` prints what the gates will see on the target so a mismatch is visible at deploy time.
* Daily-tier backtests get no readings; emergency exits are a live-tier feature.

## 5. How to re-evaluate / register

```
# from the live irondesk/ directory (uvicorn --reload watches backend/ only; DB writes do not restart it)
python -m scripts.s7_register_models --db data/irondesk.db                 # full evaluation (≈ 20 min)
python -m scripts.s7_register_models --db data/irondesk.db --from-registry <research.db>   # copy rows from a research run
python -m scripts.s7_register_models --db data/irondesk.db --dry-run --models stress       # evaluate, write nothing
```

* `--db` is the target: the script extracts the compact research DB (`scripts/s7_build_research_db.py`, read-only on the source; default `<db dir>/s7_research.db`, labels from `<db dir>/research/`), builds the structure sample, runs the three walk-forward evaluations in order and APPENDS one row each. A row with the same config hash (same research DB) is never re-inserted; a rebuilt research DB makes a new row. Rows are never updated (append-only triggers).
* The individual scripts remain: `scripts/stress_oos_eval.py`, `scripts/touch_oos_eval.py`, `scripts/ev_oos_eval.py` (`--register`), `scripts/s7_structure_sample.py`.
* A CALIBRATED model needs no code change: the adapters pick up the row at the next decision / mark.
* Changing a criterion, feature, form, grid or split means a new pre-registration document (new sha256 in `s7_contracts.PREREG_SHA256`) and a new model version; the old rows stay as evidence.
