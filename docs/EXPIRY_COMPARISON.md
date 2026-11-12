# Cross-expiry comparison

`GET /api/expiries/compare?symbol=NIFTY` (route `backend/api/routes/expiries.py`,
logic `backend/quant/expiry_compare.py::compare_expiries`). It asks the
`/api/strategy/score` question ("iron fly or iron condor, and may I?") for
**every** unexpired expiry with a fresh chain, and sets the answers side by
side. `GET /api/strategy/score` also carries `expiry_rank`
(`expiry_rank_for`), which shows where its own expiry stands in this
comparison.

Paper only. A `recommended` row has `execution: "PAPER_ONLY"`. Ranking is not
permission.

Nothing is cached. Every call recomputes from the snapshots in the DB, and
`now` is the IST wall clock (`api.common.now_ist`).

---

## 1. Which expiries are compared

1. **Candidates.** Every expiry of the symbol that has at least one `ok`
   snapshot and has not settled. Today's expiry counts until 15:30 IST
   (`SESSION_CLOSE`).
2. **Snapshot.** For each candidate: the newest ok snapshot of that contract
   (`api.common.primary_snapshot(db, symbol, expiry)`).
3. **Freshness.** `api.common.data_status(..., snap=snap)` judges *that*
   contract's chain against `[killswitch].data_staleness_min` (15 min of
   market time). A stale contract goes into `excluded` with its reason and
   `chain_market_age_s`. It is not scored.

The scheduler captures every listed expiry within
`[schedule].capture_horizon_days` (45) on each tick, and always the weekly
and monthly targets. So in practice the comparison covers about the next six
weeks plus the monthly target. The response echoes `horizon_days`.

## 2. Per-expiry row

| Field | How it is computed |
|---|---|
| `tenor` | `"monthly"` when the expiry is the last exchange-listed expiry of its calendar month, otherwise `"weekly"`. Without the exchange list (or for a date not on it), the calendar rule is used: the last expiry weekday of the month, holiday-adjusted (`nifty_monthly_expiry`). |
| `dte_cal`, `dte_eff` | Stamped on the snapshot at capture. `dte_eff` = trading-weighted T in years (see `PRICING_METHODOLOGY.md` §3.1). |
| `atm_iv` | Mean of the CE and PE `iv_own` at the listed strike nearest F (`features._atm_iv`), with F = `snap.forward`, or spot when there is no forward. If that is missing it falls back to the stored feature `iv_atm` (`atm_iv_source = "features"`). Decimal, trading clock. |
| `rv_horizon` | Yang-Zhang realised vol (annualised √252) over `rv_window` daily bars, where `rv_window = max([features].rv_horizon_min_window (5), sessions_left)` and `sessions_left` = trading days in (data date, expiry]. Returns None with fewer than `rv_window + 1` bars. |
| `vrp_horizon` | `(atm_iv − rv_horizon) × 100`, in vol points. Each expiry's IV is set against realised vol over *its own* remaining life. |
| `vrp_20`, `vrp_z` | The stored 20-day features (the same for every row that shares a features snapshot). |
| `em` | Expected move = Black-76 ATM straddle `C(F,F) + P(F,F)` at the row's `atm_iv`, with T = `dte_eff` and `r = snap.r` (`definitions.expected_move_model`). Index points. |
| `em_vix` | The stored VIX-based 1σ move, `spot × VIX/100 × √(dte_cal/365)`. Shown for comparison only. |
| `term_structure` | Relative to the **nearest compared** expiry with an ATM IV: `iv_vs_near_vol_pts = (atm_iv − near_atm_iv) × 100`. `shape` is `"flat"` (the near row itself, or a difference that rounds to 0.00 vp), `"above near (contango)"` (later expiry has higher IV, an upward-sloping curve) or `"below near (backwardation)"` (near IV above the later one). This matches the app-wide sign: positive `ts_slope` = backwardation. *Fixed 2026-11-12:* the two labels were swapped. |
| `data` | `market_open`, `chain_market_age_s`, `chain_stale`, `ohlc_blocking`, `blocked`, `blocked_reason` for this contract. |

**No look-ahead:** daily bars are loaded with `pipeline._load_ohlc_df(db,
symbol, snap.ts_ist)`. A snapshot stamped before 15:30 sees bars up to the
previous session. One stamped at or after 15:30 also sees its own day. Bars
are cached per (data date, at-or-after-close), so all snapshots sharing that
key see the same history.

## 3. Per-structure block (`structures.iron_fly`, `structures.iron_condor`)

Each block is built from the same functions `/strategy/score` uses, so a row
here and `/strategy/score?expiry=…` on the same snapshot print the same
numbers:

- **Ticket.** `strategies.build_iron_fly / build_iron_condor(snap, rows)`,
  serialised by `api.common.ticket_payload`. Fills: sell at bid, buy at ask.
  Greeks are the chain rows' stored Black-76 Greeks under the pipeline
  conventions. ₹ per lot uses the dated contract lot size.
- **Sizing.** `enumerator.evaluate_candidate`:
  `n_lots = floor(capital × risk_per_trade / (max_loss_pts × lot_size))`,
  `capital_at_risk = max_loss_pts × lot_size × n_lots`. Inputs come from
  `config.toml [risk]`, echoed under `sizing`.
- **Gate.** `eligibility.evaluate` (the five-layer gate, including the
  kill switch and portfolio limits), with the composite score from
  `strategy_scorer.score_strategies`. `final` is GREEN / AMBER / RED /
  NO_TRADE, and `tradeable` follows from it. Each row's `decision` is
  `eligibility.decide` over its structures ordered by composite.
- **Common-footing metrics** (`structure_metrics`), all per unit unless
  stated:
  - `credit_to_risk = net_credit / max_loss`. None when the loss is uncapped
    or the credit is ≤ 0.
  - `theta_to_risk = net_theta / max_loss`. Net theta is per day of the
    trading clock, so this is the share of max loss that decays per trading
    day.
  - `theta_per_day_per_lot = net_theta × lot_size` (points; × ₹1 multiplier
    = ₹).
  - `be_width = be_upper − be_lower`, and `be_width_ratio = be_width / em`.
  - `capital_at_risk_pct = 100 × capital_at_risk / [risk].capital`.

An exception while sizing or gating one structure is logged. That structure
then carries `error`, `score: null` and `eligibility: null`, and the rest of
the comparison goes on.

## 4. `expiry_score`

    expiry_score = 100 × Σ w_i · c_i / Σ w_i
    c_i = clip(value_i / full_i, 0, 1)

| Component | Value | Weight `w_i` | Full marks `full_i` |
|---|---|---|---|
| `vrp_horizon` | ATM IV − horizon RV, vol pts | 0.35 | 3.0 vp |
| `credit_to_risk` | credit / max loss | 0.20 | 0.50 |
| `be_width_ratio` | breakeven width / em | 0.25 | 2.0 |
| `theta_to_risk` | theta per trading day / max loss | 0.20 | 0.05 |

The weights and full-mark values are `config.toml [expiry_compare]`
(`settings.ExpiryCompareSettings`), echoed under `score_config`. A component
that cannot be computed scores 0 and is listed in `score_detail.missing`.
Negative values clip to 0. `score_detail` shows every input, component,
weight and full value.

## 5. Ranking and recommendation

- `ranking`: every scored (expiry, structure), sorted by score descending,
  then `dte_cal` ascending, then structure name. `rank` is 1-based and is
  written back into each structure block.
- `expiry_ranking`: each expiry ranked by its best structure's score (ties go
  to the nearer expiry).
- `recommended`: the **highest-ranked tradeable** (GREEN/AMBER) entry, with
  its score breakdown and the gate's `reasons_for`. It is null when nothing
  is tradeable.
- `best_ranked`: always the top entry, with `blocking_reasons` (the gate's
  `reasons_against`) when it is not tradeable.

## 6. Caveats

- **The score is a heuristic ranking, not an expected return.** The weights
  and saturation points are configuration choices. They have not been fitted
  or backtested.
- **Clock mismatch in `vrp_horizon`.** `atm_iv` is annualised on the
  trading-weighted clock (weekends at 0.45). Yang-Zhang RV is annualised over
  √252 trading sessions with no weekend term. The two are close for a
  multi-week expiry but can differ by a few tenths of a vol point for an
  expiry with a weekend inside a short horizon.
- **Short horizons are noisy.** With `sessions_left` < 5 the RV window is
  floored at 5 bars. It then covers more history than the expiry has left,
  and a five-bar YZ estimate is itself very noisy.
- **Expiry-day and very near contracts.** T is tiny, so `em` → 0 and
  `be_width_ratio` and `theta_to_risk` saturate at full marks. Such a row can
  rank top on score. The eligibility gate (DTE windows, liquidity, risk)
  decides whether it is tradeable, and `best_ranked` may name it while
  `recommended` does not.
- **`em` is a straddle price**, about 0.8 × the 1σ move. It is not the 1σ
  move itself. `be_width_ratio = 2` means each breakeven is about one straddle
  away from the centre for a symmetric structure.
- **Features may come from another snapshot.** `vrp_20`, `vrp_z`, regime,
  ADX and the other inputs to the composite score are the features stored for
  `features_for(db, snap)`. `features_snapshot_id` / `features_as_of` say
  which. The term-structure feature `ts_slope` (near IV − VIX) is a different
  quantity from `term_structure` here (row IV − nearest-row IV).
- **Snapshots are not simultaneous.** Each row uses its own contract's newest
  ok chain. Within one tick these are seconds to minutes apart (paced by
  `fetch_spacing_s`). Across a stale/fresh boundary they can be up to the
  staleness limit apart.
- **Cost.** `/strategy/score` calls `expiry_rank_for`, which runs the full
  comparison on every request (all expiries, both structures).
- **Lot-size transitions.** On a session where a lot-size revision is phasing
  in, the ₹ figures need the contract's own lot. Where it cannot be resolved,
  the ticket shows points only (`lot_size: null`).
