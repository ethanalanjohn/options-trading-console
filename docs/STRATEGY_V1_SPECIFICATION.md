# IRON_CONDOR_V1 — Strategy Specification (version 1)

**Status: NO VALIDATED STRATEGY YET.** This is a rule definition for paper and backtest evaluation only. No performance results exist. Live order code is out of scope.

- **Source of truth:** `backend/rules/definitions/iron_condor_v1.toml`. Loaded and strictly validated at import by `backend/rules/registry.py` (schema in `backend/rules/schema.py`).
- **Not in `config.toml`:** the rules are version-controlled definitions, not runtime settings. `tests/test_rules_v1.py::TestDefinitions::test_rules_are_not_in_config_toml` checks this.
- **Frozen:** version 1 is pinned by content hash in `tests/test_rules_v1.py` (`PINNED_HASHES`, `PINNED_TEMPLATE_HASH`). Template `IC_V1_T1` hashes to `9fcb0d1e4d0f407b40f3a3bc304754932ea000f8df1dcd6c3d95dd4411ccae7b`.
- **Read-only API:** `GET /api/rules`, `GET /api/rules/compare`, `GET /api/rules/{rule_id}?version=N`.

## 1. Rule versions

| rule_id (version 1) | kind | profile |
|---|---|---|
| `IRON_CONDOR_V1_RELAXED` | primary | `RELAXED_P1` |
| `IRON_CONDOR_V1_BALANCED` | primary | `BALANCED_P1` |
| `IRON_CONDOR_V1_STRICT` | primary | `STRICT_P1` |
| `<primary>_NOEV` ×3 | ablation | primary's thresholds; `expected_value` gate off |
| `<primary>_NOFORECAST` ×3 | ablation | primary's thresholds; `stress_probability`, `touch_probability`, `expected_value` gates off |

All 9 versions use the one template `IC_V1_T1`. Profile thresholds are listed in [RULE_VARIANT_COMPARISON.md](RULE_VARIANT_COMPARISON.md).

## 2. Template `IC_V1_T1` (shared by every variant)

TOML paths are relative to `[templates.IC_V1_T1]`.

### Identity
| Parameter | Value | TOML key |
|---|---|---|
| Family / instrument / structure | `IRON_CONDOR_V1` / `NIFTY` / `iron_condor` | `family`, `instrument`, `structure` |
| Holding horizon | `entry_to_time_exit` | `holding_horizon` |
| Cost model id | `NSE_COSTS_CONFIG_TOML_UNDATED_V0` (today's `backend/quant/costs.py`; the dated model is step S3) | `cost_model_id` |
| Execution assumptions id | `EXEC_NEXT_QUOTE_BID_ASK_V1` | `execution_assumptions_id` |

### Expiry (DTE)
| Parameter | Value | TOML key |
|---|---|---|
| Target | 14 calendar days | `dte.target_calendar_days` |
| Window | 11–17, inclusive | `dte.window_min_days`, `dte.window_max_days` |
| Selection / tie-break | closest to target / later expiry | `dte.selection`, `dte.tie_break` |
| Day count | calendar days from the decision date | `dte.day_count` |
| No eligible expiry | `REJECTED_DTE` | `dte.no_eligible_status` |

### Strikes and wings
| Parameter | Value | TOML key |
|---|---|---|
| Short selection | nearest listed OTM strike by \|delta\| | `strikes.short_selection` |
| Short \|delta\| target / max deviation | 0.16 / 0.03 | `strikes.short_abs_delta_target`, `strikes.short_abs_delta_max_deviation` |
| No valid strikes | `REJECTED_NO_VALID_STRIKES` | `strikes.no_valid_status` |
| Delta convention (A4) | `black76_forward_delta_trading_weighted_252` | `strikes.delta_convention` |
| Strike interval (A3) | dated contract spec cross-checked with listed strikes; mismatch → `REJECTED_DATA_QUALITY` | `strikes.strike_interval_source`, `strikes.strike_interval_mismatch_status` |
| Wing width | 1.0% × spot at decision, rounded **up** to the strike interval | `wings.width_frac_of_spot = 0.01`, `wings.spot_reference`, `wings.rounding` |
| Long leg | nearest listed strike at least the wing width beyond the short; no substitution | `wings.long_leg_rule`, `wings.allow_substitution = false` |
| Quantities | 1:1:1:1 (the schema refuses unequal quantities) | `quantities.*` |

### Entry and execution
| Parameter | Value | TOML key |
|---|---|---|
| Decision time | 10:00:00 Asia/Kolkata, once per trading session | `entry.decision_time`, `entry.timezone`, `entry.frequency` |
| Execution | next executable quotes after the decision; sell at bid, buy at ask (the schema refuses mid fills) | `entry.execution_timing`, `entry.sell_at`, `entry.buy_at` |
| Net credit | must be positive after estimated costs; round-trip cost basis (I4) | `entry.require_positive_net_credit_after_costs`, `entry.credit_cost_basis` |

### Concurrency and sizing
| Parameter | Value | TOML key |
|---|---|---|
| Open positions per variant | max 1, else `REJECTED_ALREADY_OPEN` | `concurrency.max_open_per_variant`, `concurrency.already_open_status` |
| Averaging / pyramiding / rolling / adjusting | all false | `concurrency.allow_*` |
| Risk measure | contractual max loss | `sizing.risk_measure` |
| Per-trade limit | 0.5% of equity at entry | `sizing.max_loss_per_trade_frac_equity = 0.005`, `sizing.equity_reference` |
| Aggregate open risk | 2.0% of equity, scoped across all V1 variants in the same mode and experiment (I2) | `sizing.max_aggregate_open_risk_frac_equity = 0.02`, `sizing.aggregate_scope` |
| Lots | floor to whole lots, minimum 1; one lot over budget → `REJECTED_RISK_BUDGET` | `sizing.lot_rounding`, `sizing.min_lots`, `sizing.over_budget_status` |

Max loss per lot is `(wider wing − gross credit) × lot_size × multiplier` (`evaluate.condor_max_loss_per_lot`).

### Exits (identical for all variants; first trigger wins)
| Exit | Rule | TOML key |
|---|---|---|
| Profit target | liquidation debit ≤ 0.50 × initial net credit | `exits.profit_target_debit_frac_of_credit` |
| Stop A (A1) | liquidation debit ≥ 2.0 × initial gross net credit | `exits.stop_a_debit_multiple_of_credit` |
| Stop B | mark-to-liquidation loss ≥ 0.50 × max contractual loss | `exits.stop_b_loss_frac_of_max_loss` |
| Liquidation pricing | buy shorts at ask, sell longs at bid | `exits.liquidation_pricing` |
| Time exit | 15:00:00 IST on the last trading session before expiry | `exits.time_exit_time`, `exits.time_exit_session` |
| Emergency | stress-transition prob (3 sessions) ≥ 0.35 **or** touch prob ≥ 0.50, on 2 consecutive 15-min readings | `exits.emergency.*` |
| Extreme emergency (immediate action) | **not set**, so the rule is inactive (I7) | `exits.emergency.extreme_*_threshold` (absent) |
| Unresolved bar | adverse first (the stop is assumed to fire before the target) | `exits.unresolved_bar_rule = "adverse_first"` |
| Same-bar priority | emergency > stop > time > profit_target | `exits.simultaneous_priority` |

**Implementation state:** the exits are defined and validated by the schema. No code evaluates them yet (step S3), and nothing writes `shadow_position` or `shadow_mark` yet.

### Data quality and liquidity
| Parameter | Value | TOML key |
|---|---|---|
| Max quote age | 60 s, measured as snapshot `fetched_ts − data_ts` (A2) | `data_quality.max_quote_age_s`, `data_quality.quote_age_source` |
| Exchange stamp required; quotes at or after the decision (I6) | true / true | `data_quality.require_exchange_stamp`, `data_quality.require_quotes_at_or_after_decision` |
| bid > 0, ask ≥ bid, valid mid | all required → `REJECTED_DATA_QUALITY` | `data_quality.require_*`, `data_quality.data_quality_status` |
| Spread | ≤ 10% of mid → else `REJECTED_LIQUIDITY` | `data_quality.max_spread_frac_of_mid = 0.10`, `data_quality.liquidity_status` |
| Depth | quantity > 0 on the traded side, only if depth is present (I3) | `data_quality.depth_check` |
| Stale after-hours snapshots (A13) | excluded by a filter, never deleted | `data_quality.stale_snapshot_handling` |

### Forecast quality, comparators, stress event
| Parameter | Value | TOML key |
|---|---|---|
| Forecast must be | calibrated, no look-ahead, `as_of` on the decision session (I8), in range | `forecast_quality.*` |
| Unavailable forecast / feature | `REJECTED_FORECAST_UNAVAILABLE` / `REJECTED_FEATURE_UNAVAILABLE` | `forecast_quality.unavailable_status`, `forecast_quality.feature_unavailable_status` |
| Comparators | IV premium `≥`, ADX `<`, stress `<`, touch `≤`, EV `>` 0 | `comparators.*` |
| Stress event (A6, **DRAFT**) | India VIX close-to-close +25% within 3 sessions OR \|NIFTY 1-day return\| ≥ 2.5 × trailing 20-session stdev within 3 sessions | `stress_event.*` |

## 3. Assumptions

Each assumption is listed under `[[assumptions]]` with an id and status, and is part of every version's content hash.

| Id | Topic | Status |
|---|---|---|
| A1 | Stop A = liquidation debit ≥ 2× credit (a loss of about 1× credit) | ACCEPTED_DEFAULT |
| A2 | Quote age = snapshot `fetched_ts_ist − data_ts_ist` (there are no per-quote timestamps); labelled `snapshot_data_ts_vs_fetched_ts` | ACCEPTED_DEFAULT |
| A3 | Strike interval = dated contract spec, cross-checked with that day's listed step; a mismatch or a missing value → `REJECTED_DATA_QUALITY` | ACCEPTED_DEFAULT |
| A4 | Delta = pricing.py default (Black-76 forward delta, trading-weighted T), pinned | ACCEPTED_DEFAULT |
| A5 | No event calendar → `REJECTED_EVENT_RISK`, reason `event calendar unavailable` (chosen over FORECAST_UNAVAILABLE because a calendar is not a forecast) | ACCEPTED_DEFAULT |
| A6 | Stress event definition (above) | **DRAFT_PENDING_USER_APPROVAL** |
| A7 | Primaries reject when the stress forecast is unavailable; the separate NOFORECAST ablation omits forecast gates | ACCEPTED_DEFAULT |
| A8 | Tier C bhavcopy backtest acceptability (audit decision 8) | **not recorded**: not in the definition file; open, and outside the rule |
| A9 | Scraper changes (audit decision 9) | **not recorded**: an operational decision, not in the definition file |
| A10 | ADX(14) only on 15-min bars; missing → `REJECTED_FEATURE_UNAVAILABLE`; daily ADX never substituted | ACCEPTED_DEFAULT |
| A11 | Shadow ledgers in new tables (`shadow_position`, `shadow_mark`) | ACCEPTED_DEFAULT |
| A12 | Historical cost-rate sourcing (audit decision 12) | **not recorded**: open; the cost model is still `..._UNDATED_V0` |
| A13 | Stale after-hours snapshots filtered, never deleted | ACCEPTED_DEFAULT |

Gaps that the spec leaves open were filled and flagged as **PROPOSED_IMPLEMENTATION_CHOICE**. The user should confirm them:

- **I1:** a non-positive net credit after costs, or a missing cost estimate → `REJECTED_NO_VALID_STRIKES`. This check is structural and is never ablated.
- **I2:** the 2% aggregate limit spans all V1 variants in the same mode and experiment.
- **I3:** the depth check means quantity > 0 on the traded side, with no size threshold.
- **I4:** the credit check uses estimated round-trip costs.
- **I5:** the event window covers session offsets 0..N.
- **I6:** execution quotes must be stamped at or after 10:00:00. The evaluator also bounds them from above: they must be on the session date and stamped no more than `max_quote_age_s` (60 s) after the decision instant, so later quotes (look-ahead) fail `REJECTED_DATA_QUALITY`. This is how the evaluator reads the existing flag; the hashed version-1 config is unchanged. A different window needs a new version with its own field.
- **I2 (input contract):** `open_risk_inr` has no default. If it is missing, non-finite or negative, the `risk_budget` gate is unavailable and the session is `REJECTED_RISK_BUDGET`. It is never clamped to zero.
- **I7:** the extreme emergency threshold is unset.
- **I8:** a forecast must be dated on the decision session and not after the decision instant.

## 4. Status codes

Defined in `backend/rules/status.py`. There is exactly one status per (rule version, mode, experiment, session).

`APPROVED`, `REJECTED_IV_PREMIUM`, `REJECTED_ADX`, `REJECTED_STRESS_PROBABILITY`, `REJECTED_TOUCH_PROBABILITY`, `REJECTED_EVENT_RISK`, `REJECTED_EXPECTED_VALUE`, `REJECTED_LIQUIDITY`, `REJECTED_DATA_QUALITY`, `REJECTED_RISK_BUDGET`, `REJECTED_DTE`, `REJECTED_ALREADY_OPEN`, `REJECTED_NO_VALID_STRIKES`, `REJECTED_FORECAST_UNAVAILABLE`.

**Extension:** `REJECTED_FEATURE_UNAVAILABLE` is not in the user's list. It is used when a feature input (not a forecast) cannot be computed, for example 15-min ADX.

## 5. Gate order

`backend/rules/evaluate.py` (`GATE_ORDER`). Every gate records its state: `passed`, `failed`, `unavailable`, `disabled` or `not_evaluated`. The result is the status of the **first** gate that is failed or unavailable.

| # | Gate | Status when failed or unavailable | Prerequisites |
|---|---|---|---|
| 1 | already_open | REJECTED_ALREADY_OPEN | — |
| 2 | dte | REJECTED_DTE | — |
| 3 | data_quality (stamp, age, quotes after decision, lot size, strike interval) | REJECTED_DATA_QUALITY | — |
| 4 | strikes (validates a supplied candidate) | REJECTED_NO_VALID_STRIKES | 2, 3 |
| 5 | leg_quotes (bid > 0, ask ≥ bid, mid) | REJECTED_DATA_QUALITY | 4 |
| 6 | liquidity (spread, depth) | REJECTED_LIQUIDITY | 5 |
| 7 | net_credit (I1) | REJECTED_NO_VALID_STRIKES | 5 |
| 8 | risk_budget | REJECTED_RISK_BUDGET | 7 |
| 9 | iv_premium | REJECTED_IV_PREMIUM / _FORECAST_UNAVAILABLE | 2 |
| 10 | adx15 | REJECTED_ADX / _FEATURE_UNAVAILABLE | — |
| 11 | stress_probability | REJECTED_STRESS_PROBABILITY / _FORECAST_UNAVAILABLE | — |
| 12 | touch_probability | REJECTED_TOUCH_PROBABILITY / _FORECAST_UNAVAILABLE | 4 |
| 13 | event_risk | REJECTED_EVENT_RISK | — |
| 14 | expected_value | REJECTED_EXPECTED_VALUE / _FORECAST_UNAVAILABLE | 7 |

- Gates 1–8 are always on.
- Gates 9–14 can be switched off by a profile, which is how ablations work. A disabled gate never decides the status.
- The kill switch is **not** a V1 gate.
- The evaluator raises an error unless `decision_ts_ist` is timezone-aware, falls on `session_date` and is exactly 10:00:00.

## 6. What a session evaluates to today

The following was checked by running `evaluate_session` in the scratch copy:

- **Strike selection is not built (step S2).** With no candidate, gate 4 is `unavailable`, and every variant, primaries and ablations alike, returns **`REJECTED_NO_VALID_STRIKES`**. This status therefore currently also means "selector not built", not only "no valid strikes exist". Read it with `metrics_json` (state `unavailable`).
- **With a supplied candidate and good quotes,** but no forecasts, ADX or calendar, primaries return `REJECTED_FORECAST_UNAVAILABLE` from gate 9 (`TestUnavailable::test_nothing_built_yet_rejects_forecast_unavailable`).
- **Historically,** gate 3 or gate 5 fails on almost every stored session, because bid/ask exist only from 2026-11-09 15:40 onward (`docs/IRON_CONDOR_V1_AUDIT.md` §4).
