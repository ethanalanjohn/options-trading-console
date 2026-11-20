# Trading Rules Methodology

This document explains how IronDesk separates *which structure ranks best* from *whether a trade is allowed*, and how rule versions stay immutable. The rules themselves are in [STRATEGY_V1_SPECIFICATION.md](STRATEGY_V1_SPECIFICATION.md).

## 1. Five different questions

| Question | Where it lives | What it can and cannot say |
|---|---|---|
| **Ranking**: which defined-risk structure fits the environment best? | `backend/quant/strategy_scorer.py` (0–100 scores) | A ranking always has a winner. It can never say "stay out", so it is informational only. |
| **Market suitability**: does the regime or VRP suit this payoff category? | `backend/quant/eligibility.py`, layer 2 | A verdict of GREEN, AMBER or RED with reasons. |
| **Trade eligibility**: does this concrete candidate pass the hard gates (fresh data, liquid priced legs, defined risk, positive credit, ≥ 1 lot)? | `eligibility.py`, layer 3; in V1, gates 1–8 of `backend/rules/evaluate.py` | Structural, data and risk checks. |
| **Risk / portfolio approval**: is there room in the risk budget and the position count? | `eligibility.py`, layer 4 (also checks the kill switch); in V1, gates 1 and 8 (`REJECTED_ALREADY_OPEN`, `REJECTED_RISK_BUDGET`) | Sizing in whole lots against the contractual max loss. |
| **Execution approval**: may an order be sent? | `eligibility.py`, layer 5 | Always `PAPER_ONLY`. This project has no live order path. |

There are two engines:

- **Legacy dashboard decision** (`eligibility.decide`). A candidate's final verdict is the worst of its layers (RED > AMBER > GREEN). If no candidate reaches GREEN or AMBER, the portfolio answer is `NO_TRADE`. It is driven by `config.toml [eligibility]`.
- **IRON_CONDOR_V1 rule engine** (`backend/rules/`). This is a separate, versioned, machine-readable decision: one status per (rule version, mode, experiment, session), coming from a fixed gate order. The first failure wins, and every gate's metric, threshold, comparator, source and `as_of` are recorded. It is not wired to the dashboard yet. It is exposed read-only at `/api/rules*`.

The V1 entry gates (IV premium, ADX, stress, touch, event, EV) do not use the R1–R8 regime "confidence", because that is a mixing score and not a calibrated probability (audit §3). Forecast gates accept only calibrated, same-session, non-look-ahead forecasts. Anything else gives `REJECTED_FORECAST_UNAVAILABLE`.

## 2. How the recommendation conflict was fixed

**Symptom** (audit §2). `/api/strategy/score` returned `recommendation='iron_condor'` while `decision.final='NO_TRADE'` (regime R4). The dashboard still drew a green "✓ REC" badge and "Best fit" above the NO_TRADE panel.

**Root cause.** `recommendation` was simply `max(eligible, key=score)`, where "eligible" meant only defined risk. It never consulted the decision, and the UI drew the badge from it.

**Fix:**

1. **`strategy_scorer.gate_recommendation(result, decision)`**, applied in `backend/api/routes/features.py` for `/api/strategy/score`.
   - `recommendation` = `decision.structure` when `decision.final ∈ {GREEN, AMBER}`, otherwise `null`.
   - `ranking_leader` holds the old value.
   - `ranking_leader_blocked` is true whenever the leader is not the approved structure.
   - `ranking_leader_block_reasons` holds the decision's `reasons_against`. If the decision approves a different structure, that is stated first.
   - `eligible` and `confidence` are unchanged. The audit's proposed rename of `eligible` to `defined_risk` was not done.
2. **Frontend** (`frontend/index.html`).
   - `approvedRecommendation()` returns a structure only when the decision is GREEN or AMBER **and** `recommendation` equals `decision.structure`.
   - "✓ REC" and "Best fit" render only for that approved structure.
   - A blocked leader is shown neutrally with a "#1 BLOCKED" pill and the text "Ranked #1 — BLOCKED: \<first reason\>".
   - The decision panel is rendered above the score bars.
3. **Tests** (`tests/test_rules_v1.py::TestRecommendationGate`, `::TestFrontendRecommendationBadge`).
   - R4/NO_TRADE gives `recommendation is None` and `blocked=True`, with reasons.
   - An approved R1 decision keeps `recommendation == decision.structure`.
   - The badge-source checks pass, and the inline script parses with `node --check`.

**Behaviour change:** any client that read `recommendation` as "the leader" must read `ranking_leader` instead. No deprecation alias was added.

## 3. Versioning and immutability

**Identity.** A rule version is `(rule_id, version)` plus `content_hash`. The hash is the sha256 of the canonical JSON: sorted keys, compact separators, `allow_nan=False`.

- **Hashed payload:** `rule_id`, `version`, `kind`, `ablation_of`, `description`, the full template, the profile, and all assumptions (id, title, decision text, status).
- **Not hashed:** `created_at`.

**Enforcement:**

| Layer | Mechanism | Test |
|---|---|---|
| Definition file | Strict builder: unknown, missing or wrongly typed keys, unknown status strings and unequal quantities all fail at import | `TestStrictLoading` |
| Registry | Primaries of one version must share one template hash, and their profiles may differ only in threshold fields; `(rule_id, version)` must be unique | `TestStrictLoading`, `TestDefinitions` |
| Code | All dataclasses are frozen | `TestHashing::test_frozen` |
| Pinned hashes | The 9 version-1 content hashes and the template hash are pinned; the hash is the same in a fresh subprocess | `TestHashing::test_pinned_hashes`, `::test_hash_stable_across_processes` |
| Store | `register()`: same hash is a no-op; a different hash under the same version raises `RuleVersionConflict` | `TestStore` |
| Database | SQLite triggers on `rule_version` refuse DELETE and every UPDATE, except setting `superseded_by` once (from NULL to a hash). `rule_evaluation` is append-only. | `TestStore`, `TestDecisionLog` |
| Startup | `register_at_startup` registers all versions idempotently. On a conflict it writes nothing and reports the error on `GET /api/rules`. | `TestRulesAPI::test_conflict_at_startup_is_reported_not_written` |

**What counts as a new version.** Any change to the hashed payload. In practice this includes:

- any profile threshold or enabled gate;
- the DTE rule, strike or delta rule, delta convention, wing rule or quantities;
- entry time or execution timing;
- concurrency, sizing, any exit parameter, the emergency thresholds (including setting the I7 extreme threshold), data-quality or forecast-quality rules, or comparators;
- `cost_model_id` or `execution_assumptions_id`;
- the stress-event definition;
- **any assumption's text or status.** Approving A6 or confirming an I-choice changes every version's hash, and therefore needs version 2 of every rule.

**Version 2 (2026-11-12) — the first version bump.** The decision time moved from 10:00:00 to 15:00:00 IST on the user's operational instruction (the laptop running the paper job is usually closed at 10:00) — explicitly **not** a performance-driven change. Mechanics used, all hash-neutral for version 1:

- `[templates.IC_V1_T2] extends = "IC_V1_T1"` with only `entry.decision_time` overridden; the loader deep-merges and strips `extends` before building, so the version-2 template hash covers the fully materialised template.
- `[[version_assumptions]]` (with a `version` key) attaches A14 to version 2 only; the shared `[[assumptions]]` list — and so every version-1 hash — is unchanged. (The `Assumption` dataclass did not change.)
- Optional per-rule `created_at` (metadata, not hashed) and `research_families.versions` (selects which primaries a research family derives from; not hashed).
- `[experiment].paper_rule_version = 2` chooses which registered version runs on paper; `[experiment]` is not part of any hash.
- `register_all` inserted the version-2 rows and linked each version-1 row's `superseded_by` to its version-2 hash; no other column of a stored row was written.

**Version 3 (2026-11-12) — risk sizing.** On the user's instruction (₹2,00,000 of surplus capital they accept losing; an experienced trader; "the trade risk is not some small number like 2500") the per-trade limit became 25 % of equity and the aggregate open-risk limit 25 % of equity per variant ledger. A **risk preference, not a performance-driven change**: no result was consulted. Same mechanics as version 2: `[templates.IC_V1_T3] extends = "IC_V1_T2"` overriding only the two `sizing` fractions; A14 (restated) and A15 attached with `version = 3`; `research_families.versions = [2, 3]` for the 15:00 DAILYRESEARCH regime; `[experiment].paper_rule_version = 3` and the new `[experiment].starting_equity_inr = 200000` (neither hashed). Versions 1 and 2 keep their pinned hashes; `register_all` inserted 12 rows and linked each version-2 row's `superseded_by` to version 3. Margin is not modelled: about 3 lots of a hedged NIFTY condor fit ₹2,00,000, which the rule does not check. Pins: `tests/test_rules_v3.py`.

**Version 4 (2026-11-12) — IV premium at the short strikes.** On the user's instruction ("go with option 1") the iv_premium gate measures mean(IV(short put), IV(short call)) − forecast RV instead of ATM IV − forecast RV, because the condor sells the ~16-delta wings (put skew). Reason: **measurement correctness for the structure traded; not tuned on any backtest**, thresholds unchanged. Mechanics: `[templates.IC_V1_T4] extends = "IC_V1_T3"` overriding only `forecast_quality.iv_premium_measure = "short_strikes_mean"`; A14, A15 (restated) and **A16** attached with `version = 4`; `research_families.versions = [2, 3, 4]`; `[experiment].paper_rule_version = 4`. The measure had to be **hashed rule content** (a new schema field), not the unhashed `[forecasters.IV_PREMIUM]` config, which would have silently changed versions 1–3. To keep their hashes the new field is omitted from the canonical JSON at its legacy default `"atm"` (`schema.OMIT_IF_LEGACY_DEFAULT`); all 45 earlier canonical JSONs are byte-identical, and 540 stored pre-change evaluations (`tests/fixtures/rules_v1_v3_eval_golden.json`) pin their behaviour. The gate's prerequisite is now explicit per measure (`evaluate.IV_PREMIUM_PREREQUISITES`): version 4 needs the strikes gate (else `not_evaluated`); a missing short-leg IV is `REJECTED_FORECAST_UNAVAILABLE`, never an ATM fallback; the ATM premium is recorded as the informational `atm_iv_minus_forecast_rv` on every version-4 iv_premium outcome (also when the gate is not evaluated or disabled). Daily tier: the IVs are those of the previous session's own target-|delta| short wings (the template's short rule applied to the D−1 chain), not the D-selected strikes looked up on D−1, whose delta can be far from 0.16 after a large move (review correction 2026-11-12, before registration). `register_all` inserts 12 rows and links each version-3 row's `superseded_by` to version 4. Pins: `tests/test_rules_v4.py`. IC_V1_T4 `b95eab68fa92…`.

**Approvals record (2026-11-12) — recording a decision without a version bump.** Changing an assumption's hashed `status` to "approved" would need a new version of every rule. Instead, the user's approvals live in `backend/rules/definitions/approvals.toml`, which is version-controlled but **not hashed** and not read by the rule loader (`registry.py` / `schema.py`). Each entry is `{assumption_id, text_sha256, decision = "APPROVED", by = "user", date, source, note}`; for A6 it also pins `stress_event_sha256`, the template `[stress_event]` block without its `status` field (the parameters the A6 text points to).
- `text_sha256` = sha256 of `canonical_json({"id", "title", "decision"})` of the assumption as it stands in `iron_condor_v1.toml`. The status field is excluded, so a later version that restates the status does not void the approval.
- `backend/rules/approvals.py: approval_status(assumption, stress_event)` returns **APPROVED** only while every pinned hash matches the current text. It returns **STALE** after any edit of the text or of the A6 parameters, and **NONE** when there is no record. Never edit a hash to "re-approve"; add a new record for the new text.
- `approvals.resolve_info(id, rule_version=…, template=…)` checks the text of a SPECIFIC rule version (or every variant on the provider's template) and names it (`checked_in`). The `STRESS_TRANSITION_3S_V1` unavailability reason uses the evaluated provider's template, so a later version with a changed A6 cannot make a v3 reason say STALE (or the reverse). A STALE reason quotes `stale_reasons`, i.e. whether the text or only the `stress_event` parameters changed.
- Recorded on 2026-11-12 (chat, multiple-choice answers): **A6** (stress-event definition, as drafted) and **R1, R2, R3** (DAILYRESEARCH family, EOD backtest research only). The hashed `status` strings stay `DRAFT_PENDING_USER_APPROVAL` / `PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER` in v1–v3, and every pinned hash is unchanged (`tests/test_approvals.py`).
- `GET /api/rules` reports each assumption with `approval_status` (and `approval` details), `research_assumptions` (R1–R3) and an `approvals` list. The Trading Rules tab shows a separate *approval* column next to the hashed status.
- An approval is not a model. The stress gate stays `REJECTED_FORECAST_UNAVAILABLE`: no calibrated `STRESS_TRANSITION_3S_V1` is registered (S7). Only its reason text, which is code and not hash, now says the label is approved rather than "still DRAFT".

**How to make one.** Add a new `[templates.*]` and/or `[profiles.*]` block, plus new `[[rules]]` entries with `version + 1`. Leave the version-1 blocks byte-for-byte untouched. `register_all` inserts the new rows and links `superseded_by` on the old ones. Historical rows and their evaluations keep pointing at the old hash.

**Known gaps** (inputs that affect behaviour but are referenced only by id or name, so they are not covered by the hash):

- **Cost rates** in `config.toml [costs]`, under `cost_model_id = ..._UNDATED_V0`.
- **Dated contract specs** (lot size, strike step) in `config.toml`.
- **The code** in `evaluate.py` and `pricing.py`.

The planned S5 experiment record (rule hash + code sha + data-manifest hash) is what will close these gaps. Until then, a change to any of them must be handled as a version change by convention.

**Version 5 (2026-11-18, A17): absent gates.** A template may now name the toggleable gates its rule has (`StrategyTemplate.entry_gates`, omitted from the canonical JSON at its legacy default "all six", so v1–v4 hash as before). Version 5 has iv_premium, adx15 and event_risk only: the stress / touch / EV gates are not "disabled" or "unavailable" but absent (not evaluated, not recorded). A primary must enable every gate of its template; an ablation may only switch off gates its primary has (`registry._derive_ablation`), so NOEV / NOFORECAST / NOFORECAST_NOADX15 are derived for versions 1–4 only (`[[ablations]].versions`, not hashed) and version 5 has NOADX15. Thresholds were not re-fit. The S7 models stay bound to version 4 (`s7_contracts.S7_RULE_VERSION`).

**Version 6 (2026-11-20, A18): decision lag split from staleness.** `DataQualityRule.max_decision_lag_s` (omitted from the canonical JSON at its legacy default `None`, so v1–v5 hash as before) bounds how long after the decision the first quotes may be stamped; `decision_lag_bound_s` falls back to `max_quote_age_s` when unset. Version 6 (`IC_V1_T6`) sets 240 s; staleness (`fetched_ts − data_ts`) stays 60 s. Every decision-lag / look-ahead check reads `decision_lag_bound_s`, every staleness check reads `max_quote_age_s`. Operational data-timing change (NSE stamps arriving > 60 s after 15:00), not tuned on any backtest. v5 evaluations are pinned in `tests/fixtures/rules_v5_eval_golden.json`.

## 4. Decision log and shadow ledger

- **`rule_evaluation`:** one row per `(rule_id, version, mode, COALESCE(experiment_id,''), session_date)`, enforced by a unique expression index. `mode` is one of `backtest`, `paper` or `live_shadow`. There is a foreign key to `rule_version.content_hash`.
  - Each row stores the status, the first failing gate, `reasons_json`, and `metrics_json`, which covers every gate in order.
- **`shadow_position` / `shadow_mark` (A11):** a separate paper ledger for each variant. A partial unique index allows only one `open` row per variant.
  - Written by `rules/ledger.Ledger`, which the experiment runner (`rules/experiment.py`)
    and the paper job (`rules/paper.py`) use. (An earlier version of this document said
    no code wrote them.) Read-only query of the live DB, 2026-11-14: 9 `shadow_position`
    rows, all `backtest` and closed, and 45 `shadow_mark` rows.
- **Additive only:** all four tables are new and are created by `create_all_tables()`. No existing table is altered (`TestAdditiveCreation`).

## 5. Forecast models that feed the gates (S7)

Three gates read a model output: stress probability (11), short-strike touch probability (12) and net expected value (14). The models that produce these inputs are not part of any rule version's hash — the thresholds the gates apply are — and they are governed by a separate discipline so that a historical result can never be made to look better by adjusting them:

1. **Pre-registration before any fit.** `docs/S7_PREREGISTRATION.md` fixes, for each model, the target, the feature set, the model form, the hyper-parameter grid and its selection rule, the walk-forward split (purged by label-window overlap, embargoed by the label horizon) and the acceptance criteria. The document is frozen: its sha256 is a constant in code (`backend/forecast/s7_contracts.py`), asserted by a test, and written into every registry row's config; a fit against an edited document is refused. Clarifications and defect corrections are their own frozen documents: amendment A1 (`docs/S7_PREREGISTRATION_A1.md`, 2026-11-13, sha pinned the same way and frozen BEFORE the re-evaluations it governs) corrected the stress sample's feature cut to the frozen D−1 text, recorded conventions the original left ambiguous, and hardened the registration guards — changing no criterion, feature, grid, split or threshold; the affected evaluations were honestly re-run and appended as new rows, with the old rows kept as evidence.
2. **A failed criterion is a REJECTED row, with the numbers.** Status is decided only by the criteria (`s7_contracts.decide_status`). A REJECTED model leaves its gate `REJECTED_FORECAST_UNAVAILABLE` with the registry's reason — a legitimate outcome, recorded in the decision log like any other unavailable input. Nothing is retuned after seeing the result; a different feature set, form or criterion is a new pre-registration and a new model version.
3. **Point in time everywhere.** Features at a decision use closes through the previous session (plus the decision-time snapshot where the gate's input is that snapshot's own quote); labels use future data by construction and are never features; the deployed model is refit at every decision on labels that had resolved at least one label horizon earlier.
4. **Authorisation is data-dated.** A CALIBRATED row authorises a decision only through the out-of-sample label windows that ended before that decision (≥ 250), so a 2026 evaluation cannot authorise a 2023 backtest decision.
5. **Append-only registry.** `forecast_model_registry` rows are never updated or deleted; a re-evaluation appends. The UI (`/api/rules/models`, TRADING RULES → Forecast models) shows statuses, the criteria with their observed values and the latest decision's three outputs exactly as stored.

Current state (2026-11-13, after the A1 re-evaluations): all three models are REJECTED on the research evaluation (`docs/S7_MODELS.md`); the gates remain unavailable and no primary variant can be APPROVED. That is what the discipline is for.
