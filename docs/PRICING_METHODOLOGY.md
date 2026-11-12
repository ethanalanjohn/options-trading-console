# Pricing methodology

How IronDesk prices NIFTY options and computes Greeks. The code is the
authority. This document describes it as of 2026-11-12 (Phase 1 part 1,
`cdc54dc`, plus the review fixes of 2026-11-12):

| Concern | Module |
|---|---|
| Conventions, typed entry points, leg aggregation, FD validation | `backend/quant/pricing.py` |
| Numerical Black-76 kernel (pure formulas, no conventions) | `backend/quant/black76.py` |
| Implied-vol root finder | `backend/quant/iv_solver.py` |
| Put-call-parity / carry forward | `backend/quant/forward.py` |
| Trading calendar, holidays, weighted DTE, session bounds | `backend/feed/calendar.py` |
| Contract facts (lot, strike step, tick, settlement time, expiry weekday) | `backend/quant/contracts.py` + `config.toml [contracts.*]` |

The same conventions are exported as `pricing.CONVENTIONS` and served as the
`pricing_*` entries of `GET /api/definitions`. Every API block that carries a
model price or Greek includes `pricing.pricing_meta(...)`: model, as-of,
IV source, clock, `days_per_year`, forward source, `T_years`, `r` and the
units of vega, theta and delta.

Only `pricing.py` and `iv_solver.py` import the kernel. `tests/test_pricing.py`
enforces this, so the conventions below are applied in one place.

---

## 1. Model

Black-76 on the contract forward `F`:

    d1 = [ln(F/K) + σ²T/2] / (σ√T)        d2 = d1 − σ√T
    C  = e^{−rT} [F N(d1) − K N(d2)]
    P  = e^{−rT} [K N(−d2) − F N(−d1)]

NIFTY index options are European and cash-settled (`[contracts.NIFTY]
exercise_style`, `settlement_style`), so a European model is correct. Carry
sits inside `F`. The model never uses spot directly.

## 2. Inputs

### 2.1 Forward `F`

`pricing.forward(...)` returns `ForwardResult(forward, source, n_pairs)`:

1. **Put-call parity (primary).** For the listed strikes nearest the anchor
   (spot, or the median strike when spot is unknown), compute
   `F_K = K + e^{rT}(C_mid − P_mid)` wherever both mids are > 0 and
   `F_K > 0`. Take the first 3 valid strikes and use the **median**.
2. **Fewer than 2 valid pairs:** use the carry forward `S·e^{(r−q)T}` when
   `q` is passed (`source = "carry"`). Otherwise use the raw spot
   (`source = "spot"`).
3. Nothing usable: `forward = None`, `source = "none"`.

The backtest and the positions fallback have no chain, so they use
`pricing.carry_forward(spot, T)` with `r` and `q` taken from `[quant]`.

### 2.2 Rate and dividend yield

- `r`: `settings.quant.r` (`[quant].r`, currently 0.065). It is stamped on
  `chain_snapshot.r` when the chain is captured. `resolve_rate(None)` reads
  config; there is no literal rate in the code.
- `q`: `[quant].q` (0.013). It is used only in the carry-forward fallback.

### 2.3 Volatility

Decimal and annualised **on the same clock as T** (0.17 = 17 %). Each chain
row's Greeks use that row's own implied vol (`iv_own`). When the solve fails,
they use the fitted smile at that strike (`iv_smile`). If neither exists, the
Greeks are left NULL (`backend/quant/pipeline.py`). India VIX is a
calendar-time vol, so any path driven by VIX uses the calendar clock (§3.2).

### 2.4 Contract facts

Lot size, strike step, tick size, expiry weekday, multiplier and settlement
time come from `contracts.spec_for(symbol, as_of)`. That function merges the
dated `[[contracts.NIFTY.history]]` records whose `effective_from` is on or
before `as_of`. A fact that is not on file is `None`, and the accessor raises
`ContractSpecError` rather than guess. Rules:

- **Before the first dated record**, a field that any record revises (for
  NIFTY: `lot_size`, `strike_step`, `expiry_weekday`) is unknown and refuses.
  A symbol-level value applies to every date only when no record ever
  changes it (`settlement_time`, `multiplier`, `currency`, styles).
  *Fixed 2026-11-12:* `expiry_weekday_for("NIFTY", "2020-06-01")` used to
  return today's Tuesday. It now refuses.
- **During a lot-size transition** (`lot_size_mixed = true`), `lot_size` is
  `None` for the date alone. `contracts.contract_lot_size(spec, expiry,
  printed)` resolves it per contract. The exchange-printed `NewBrdLotQty`
  decides. Without one, the record's old/new rule applies to expiries at most
  `TRANSITION_RULE_MAX_DTE` (60) calendar days out. Otherwise the lot is
  unknown.
- **Strikes:** chain-driven code uses `nearest_listed_strike` (ties go to the
  lower strike). Code with no chain uses `round_to_strike(value, step)`
  (half-way rounds up: 24025 → 24050 on a 50-point grid). `round_to_tick`,
  `floor_to_strike` and `ceil_to_strike` absorb binary-float noise. *Fixed
  2026-11-12:* `round_to_tick(1.025, 0.05)` used to give 1.00 and
  `3 × 0.05` used to give 0.15000000000000002.

## 3. Time to expiry `T` (the clocks)

`pricing.time_to_expiry(as_of, expiry, convention=..., weekend_weight=...,
intraday=True, symbol=None)` returns years, never negative. The as-of value is
normalised to naive IST:

- A tz-aware datetime is converted to Asia/Kolkata.
- A naive datetime is taken to be IST already.
- A bare `dt.date` **or a bare ISO date string** means 15:30 IST on that day.
  *Fixed 2026-11-12:* a string such as `"2026-11-12"` used to be read as
  00:00, which added one whole session (1/252 yr) compared with the same
  date as a `dt.date`.

### 3.1 `trading_weighted_252` (default; the clock of every stored IV and Greek)

    T = [ Σ_{d ∈ (as-of day, expiry]} w(d)  +  f_session(as-of) ] / 252
    w(d) = 1.0 on a trading day, quant.weekend_weight (0.45) on a weekend or NSE holiday
    f_session = share of the 09:15–15:30 IST session still to run (1.0 before 09:15,
                0 after 15:30); counted only when the as-of day is a trading day

The holiday sets live in `feed/calendar.py` (2025 and 2026 reconciled against
exchange data on 2026-11-09; 2027 so far has only 26 Jan). The weighted
sum is `calendar.dte_effective`. `snap.dte_eff` is this value, stamped at
capture time (`main._stamp_and_persist`, re-stamped by
`scripts/rebuild_derived.py`).

How this clock behaves:

- During a session, T falls linearly. Overnight, T does not change: Monday
  15:30 equals Tuesday 09:15.
- The weight of a weekend day or holiday drops out **all at once at
  midnight** when the as-of date moves onto it, not spread across the day.
- Expiry day: T > 0 until 15:30 (for example, 15:00 → 30/375/252 yr). After
  that T = 0.
- `intraday=False` drops `f_session` and gives the integer-day value of
  `calendar.dte_effective`.

### 3.2 `calendar_act365` (variant)

    T = (settlement instant on expiry − as-of instant) in seconds / (365 × 86400)

The settlement instant is `[contracts.<symbol>].settlement_time` (15:30 for
NIFTY). This clock is used wherever σ is a calendar-time vol: PoP from India
VIX, the positions Black-76 fallback, and the backtest (`_T_CONVENTION`).

### 3.3 Consistency rule

A vol and a T must be on the same clock. An IV solved on the trading clock
gives the same price only with T on the trading clock. The σ√T product is
what matters, and the IV solve preserves it, so delta and gamma barely depend
on which clock is used as long as it is the same one for the solve and the
reprice. Theta per day does depend on the clock (§4).

## 4. Outputs and units

All values are per **unit** (one index point of premium per unit; 1 lot =
`lot_size` units; multiplier ₹1 per point per unit for NIFTY).

| Output | Definition | Unit |
|---|---|---|
| `price` | Black-76 value | index points per unit |
| `delta` | ∂P/∂F (forward delta). Call `e^{−rT}N(d1)`, put `−e^{−rT}N(−d1)`; \|Δ\| ≤ e^{−rT} | per 1 index point of **F** (spot delta = forward delta × e^{(r−q)T}) |
| `gamma` | ∂²P/∂F² = `e^{−rT} n(d1) / (F σ √T)` | per index point² of F |
| `vega_per_volpt` (`.vega`) | ∂P/∂σ × 0.01 = `e^{−rT} F n(d1) √T / 100` | points per **1 vol point** |
| `vega_per_vol` | kernel vega, ∂P/∂σ | points per 1.00 of vol |
| `theta_per_day` (`.theta`) | ∂P/∂t ÷ days_per_year, with Θ_year = `rP − e^{−rT} F n(d1) σ / (2√T)` | points per **one day of the T clock**: ÷252 per trading day on the default clock, ÷365 per calendar day on the calendar clock. Negative = decay for a long option. On the trading clock a weekend day decays 0.45 × this. |
| `rho` | ∂P/∂r **with F held fixed** = −T·P | points per 1.00 of rate |

**Leg signs** are applied once, in `price_legs` / `aggregate_greeks`:

    net_greek   = Σ (+1 buy / −1 sell) × qty × greek
    net_premium = Σ (+1 sell / −1 buy) × qty × price     (= net credit = cost to close)

Per-leg Greeks are long-option values. A short structure therefore has
negative gamma and vega, positive theta and a positive `net_premium`.
`scale = lot_size × n_lots` turns per-unit values into position values.

### 4.1 Degenerate inputs

| Input | Result |
|---|---|
| `T ≤ 0` (expired) | Undiscounted intrinsic; delta ±1 / 0; gamma, vega, theta, rho = 0; d1, d2 = ±∞ |
| `σ ≤ 0`, `T > 0` | The σ → 0 limit: **discounted** intrinsic `e^{−rT}·max(±(F−K),0)`, delta ±e^{−rT}, theta `r·P` per year, rho −T·P, gamma = vega = 0. *Fixed 2026-11-12:* this used to be the undiscounted intrinsic. |
| `F ≤ 0` or `K ≤ 0` | `ValueError` |
| Any input NaN or ±∞ | `ValueError` (*fixed 2026-11-12:* NaN used to pass the `≤ 0` checks and return a NaN price) |
| `price_many` with some σ ≤ 0 or non-finite | Those elements get the σ → 0 limit above (not NaN). `F` must be positive and finite. When `T ≤ 0`, d1 and d2 are ±∞ like `price()`. |
| `price_legs` with σ None / ≤ 0 / NaN for a leg | The leg is `missing`: its Greeks are None, it contributes 0, and `all_priced = False` |

## 5. Implied volatility

`pricing.implied_vol` / `implied_vols` call `iv_solver.iv_from_mid` /
`batch_iv` with the bounds and filters from `[quant]`:

1. **Filters (return None):** mid is None, non-finite or below
   `min_option_price` (0.5); spread/mid above the limit when both bid and
   ask are > 0 (`batch_iv`: `max_spread_pct_atm` within 3 % of F,
   `max_spread_pct_wing` elsewhere; single solve default 0.12);
   `T ≤ 0`, `F ≤ 0` or `K ≤ 0`.
2. **Bracket:** price(σ_lo) − mid and price(σ_hi) − mid must differ in sign,
   with `σ ∈ [solver_iv_lo, solver_iv_hi] = [0.01, 3.0]`. If not, None. This
   covers a mid below the discounted intrinsic, a mid implying σ < 1 %, and a
   mid above the 300 % price.
3. **Newton–Raphson** from σ = 0.3, clamped to the bounds, with tolerance
   1e-6 and at most 50 steps. The result is accepted only when |Δ| at the
   root is in [0.02, 0.98] and vega ≥ 1e-12.
4. **Brent** on [lo, hi] (xtol 1e-6) as the fallback.

The IV is on the clock of the `T` passed in. Chain IVs use the trading clock.

## 6. Validation

`pricing.validate_greeks_fd(inputs, bump=None)` recomputes every Greek by
central finite differences on `price()` and returns `{greek: {analytic, fd,
abs_err, rel_err}}` plus `max`. The default bumps are scale-aware:

| Greek | Bump |
|---|---|
| delta | F ± 1 % of the one-σ move F·σ√T |
| gamma | F ± 5 % of F·σ√T (second difference) |
| vega | σ ± min(1e-4, σ/2). *Fixed 2026-11-12:* the lower bump can no longer cross σ = 0. |
| theta | T ± 0.1 % of T, sign flipped (θ = −∂P/∂T), ÷ days_per_year |
| rho | r ± 1e-4 |

`tests/test_pricing.py` runs this as a Hypothesis property over 400 draws
(F 15 000–30 000, K/F 0.8–1.2, T 1/365–1 yr, σ 5 %–100 %, CE/PE). It
requires agreement within `5e-4` relative (plus a `1e-6·max(1,|Δ|)` floor)
for all five Greeks. It also checks put-call parity
`C − P = e^{−rT}(F − K)`, monotonicity in strike, the IV round trip
(< 1e-5), the leg-sign convention and the unit conventions.
`tests/test_review_phase1b_pricing.py` pins the 2026-11-12 fixes.

## 7. Known limitations

- **Holiday list.** 2027 is incomplete until NSE publishes its circular.
  Each missing holiday overstates a 2027 expiry's trading-clock T by
  (1 − 0.45)/252.
- **Weekend weight.** 0.45 is a calibrated constant (`[quant].weekend_weight`,
  refit by the Sunday job, bounded by `weekend_weight_max`). Snapshots store
  the weight they were stamped with. A refit does not retroactively change
  stored `dte_eff` unless `rebuild_derived.py` is run.
- **Lumpy non-trading decay.** On the trading clock a weekend day's or
  holiday's weight drops out at midnight (§3.1). Prices compared across that
  midnight jump by about 0.45 × theta.
- **Trading-clock session bounds** are the NSE session (09:15–15:30). A
  contract whose settlement time differs from the session close would need
  its own fraction. The calendar clock already reads the per-contract
  settlement time.
- **`_settlement_time` fallback.** If the config has no contract section, or
  the section has no settlement time, `time_to_expiry` quietly falls back to
  15:30. `ContractSpec.settlement_datetime` refuses instead.
- **Rho holds F fixed.** In reality F moves with r through carry. Rho here
  is only the discounting sensitivity.
- **Delta is a forward delta.** To hedge with spot or futures, multiply by
  dF/dS = e^{(r−q)T}, or use the futures directly.
- **FD relative error** is meaningless where the analytic Greek is near 0
  (deep OTM, tiny T). `rel_err` uses a floor of 1e-12 for the denominator,
  so look at `abs_err` there.
- **The σ < 1 % and σ > 300 % bounds** make the solver return None for
  quotes outside that range. It does not report an extreme vol.
- **Constant σ per leg.** Greeks use the row's own IV (sticky-strike). Smile
  dynamics are not modelled.
- **American / early exercise** is not modelled; it does not apply to NIFTY
  index options.
