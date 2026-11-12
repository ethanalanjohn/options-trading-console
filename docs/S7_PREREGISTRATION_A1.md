# S7 pre-registration — Amendment A1

**Status: FROZEN 2026-11-13, BEFORE the re-evaluations it governs were run.**
The original pre-registration `docs/S7_PREREGISTRATION.md` is unchanged (sha256
`83f8c9a843feab0d58fcf17db88d6dd287ce6c0b792a2c1c4f6de63e3980ed3c`); this file's
sha256 is pinned in `backend/forecast/s7_contracts.py` (`PREREG_A1_SHA256`),
asserted by tests, and recorded (with the original sha) in the `config` of every
registry row written from this date on.

**What this amendment does NOT do.** No acceptance criterion, no feature
definition, no model form, no hyper-parameter grid, no split scheme and no gate
threshold is changed. Every section below either (a) corrects an implementation
to the frozen text, (b) records a convention the frozen text left ambiguous, or
(c) hardens guards. A correction that changes numbers is handled by an honest
**re-evaluation registered as a new row** — the earlier rows stay in the
append-only registry as evidence, and the status of every row, old or new, is
decided only by the frozen §1.5 / §2.6 / §3.4 criteria.

## 1. Stress sample feature row (defect correction toward the frozen §1.2)

The first evaluation of `STRESS_TRANSITION_3S_V1` (registry row #1) and the fits
feeding it built each training/OOS sample's features at series index `index(D)`
— the 15:30 closes of the decision session D — while the frozen §1.2 defines
every feature at `L = D−1` for the 15:00 decision and §1.1 states that the
label's VIX base `V_D` "belongs to the label, never to a feature". The deployed
prediction path already used `pit_cut(decision_ts) = D−1`, so the registered
skill was measured on an information set no deployed decision has (and the
deployed artefact was applied one session off its training semantics).

Correction (code, not criteria): **the feature row of the sample for decision D
is series index `index(D) − 1`** (= `pit_cut` of the 15:00 decision), in the
sample matrix, in every walk-forward fold and in the deployed per-decision
refit, so training and prediction share one cut and one horizon
(features ≤ D−1, label window [D+1, D+3]). A decision session whose D−1 feature
row is incomplete (or which has no prior session) is not a sample. `t0 =
index(D)` and `t1 = t0 + 3` are unchanged, so the §1.4 splitter, purge and
embargo are unchanged.

The model `version` stays 1: the estimand, the twelve §1.2 feature definitions
(which already say `L = D−1`), the §1.3 form and grid, the §1.4 split and the
§1.5 criteria are all unchanged — this corrects the sample construction to the
frozen text. Registry rows #1 (stress) and #3 (EV, whose validation consumed
row #1's OOS forecasts as `p_s`) remain REJECTED evidence; the re-evaluations
under this amendment are appended as new rows, run only after this file was
frozen, and `docs/S7_MODELS.md` reports both.

## 2. Daily-tier sample instant (stated approximation; deliberately NOT changed)

Daily-tier structure samples (§2.2) stamp the decision at the template's
15:00:00 `decision_time` on D while their state is D's end-of-day data (UDiFF
underlying price, traded closes and the IVs solved from them). Consequently the
touch τ and the EV path grid include D's 15:00–15:30 slice, which the touch
label window (D, E] cannot realise — roughly 1–2 % of a holding period's
variance, in the conservative direction for gate 12 (higher p_touch) and
partially absorbed by the Platt recalibration. This is recorded here and in the
touch/EV registry configs as a **stated approximation of the daily tier**
("sample instant = effectively the close of D"). It is not changed after the
REJECTED results were seen, because removing it would move the evaluation in
the favourable direction; a change of convention would be its own amendment,
followed by a re-evaluation, before any result under it is used.

## 3. Nested λ selection (recording what §1.3/§2.4 left unspecified)

* `n_train_sessions` of the inner split: the stress builder uses `a − embargo`
  (sessions from the series start, `a` = the first test/decision index); the
  touch builder uses the span of its training samples
  (`t1.max − t0.min + 1`, rebased at `t0.min`). Both definitions are recorded
  in each model's config; they are result-independent and are NOT unified
  retroactively.
* "mean inner-OOS log loss" is read as the **pooled** per-sample log loss over
  the concatenated inner test predictions (both builders).
* A training set on which **no inner fold can be scored is an error** — λ is
  never defaulted. `touch.select_lambda`'s former largest-λ fallback is
  removed (it never fired in any registered evaluation); it now raises, as the
  stress builder always did.

## 4. Authorisation matching rule (clarification of §0)

§0's "the latest registry row for the exact (model_id, version, config_hash)"
is implemented as: **the latest row of (model_id, version) whose config MINUS
the `research_db` provenance block equals the built model's identity config**
(`registry.identity_hash_of` / `latest_matching`). The `research_db` block
records the extraction the evaluation ran on (path, source mtime, row counts,
sha256 of the A6 CSVs) and remains in every row as provenance, but the live DB
cannot reproduce it at run time, so a literal hash-equality could never
authorise anything. Every modelling choice (features, form, grid, λ rule,
splits, criteria, A6 parameters, this amendment's sha) stays inside the
identity; the stress adapter additionally refuses a template whose A6
parameters differ from the registered model's. The rule is recorded in every
config as `authorisation_matching` and surfaced by `/api/rules/models`.

## 5. Registration and reporting guards

* `--register` refuses an evaluation run with non-pre-registered
  hyper-parameters: a λ grid ≠ §1.3's, `n_paths` ≠ 2,000, or an inner/outer
  embargo ≠ §4's value for that model (`s7_contracts.register_report`).
  Research overrides remain available without `--register`.
* `scripts/ev_oos_eval.py --candidate`: the number printed and stored as the
  **gate input** is produced only through the §3.2 path — `p_s` from the
  stress model itself (with its registry authorisation), the touch layer only
  from a CALIBRATED touch registry row's deployed fit. An operator-supplied
  stress probability and the base-only touch layer appear ONLY in the
  labelled sensitivity block, never under the gate-input label.

## 6. No silent defaults inside the EV path model (§0 compliance)

* A trigger session whose VIX rise is undefined (missing VIX closes around s*)
  is **excluded from the stress pool and counted**, instead of entering with
  ρ defaulted to 0; the §3.3 pool-minimum check counts only usable triggers.
  (No registered run contained such a trigger; the registered numbers are
  unaffected.)
* The touch Platt layer artefact must carry its `z_mean` / `z_std` scaler;
  `ev_path.touch_layer_from_params` refuses a layer without one (the EV
  becomes unavailable with the reason) instead of treating the raw z terms as
  already standardised.

## 7. Feature-level point-in-time checks (guards; they can only abort, never pass, a result)

Each OOS evaluation now verifies features, not only label windows:

* stress: every sample row of the matrix must equal `features_at` at
  `index(D) − 1`, and a sampled subset is re-derived from a series rebuilt on
  data truncated at the feature cut; every OOS row records its
  `features_through` date.
* touch: every sample's σ_fc, z features, τ and p_base are recomputed through
  the model's own forecaster/builder at the decision instant and must match
  the dataset exactly, with `features_through < D`; every OOS row records
  `features_through`.
* EV: a stress OOS row whose recorded `features_through` is not before the
  decision date is refused as a p_s input.

A mismatch raises and the evaluation produces no registrable result.

## Re-evaluation under this amendment

After freezing this file: `scripts/stress_oos_eval.py --register`, then
`scripts/touch_oos_eval.py --register`, then `scripts/ev_oos_eval.py
--register` on the research DB, in that order (the EV validation reads the new
stress/touch rows). Statuses are decided solely by the frozen criteria; a
REJECTED outcome is registered with every number, and the gates stay
`REJECTED_FORECAST_UNAVAILABLE`.
