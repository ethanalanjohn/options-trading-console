# Volatility methodology

Every number this app shows has exactly one definition, kept in
`backend/quant/definitions.py` and served by `GET /api/definitions`.
`GET /api/features` carries `definitions_version`, `as_of` (the exchange's
own data time for the chain the numbers were computed from) and `source`
(which feed captured that chain). The ⓘ tooltips in the dashboard are built
from the same registry, so a label on screen cannot drift from the code.

This document is the human-readable version of that registry: formula,
units, window, annualisation and the limitations of each metric.

**Definitions version:** 1.0.0

---

## Read this first: the thing called "VRP" is not a variance risk premium

The column `vrp`, the dashboard tile, the regime classifier's pricing layer,
the strategy selector and the backtest gates all use

    vrp = iv_atm − rv_20

an **implied-minus-realised volatility spread** in decimal vol (0.02 = 2 vol
points). It is displayed as "IV−RV spread" in vol points.

The true **variance risk premium** is

    VRP_true = implied variance − E[realised variance over the same horizon]

i.e. σ²_implied − E[σ²_realised], where the implied leg is a model-free
variance swap rate over the life of the option (what the VIX squares to)
and the realised leg is a forecast of variance over that same forward
horizon, not a trailing window. That quantity is **not implemented**. It is
planned for Phase 3, together with a forward realised-vol estimate (e.g. a
HAR-RV or GARCH forecast to expiry) and a horizon-matched implied variance.

Why the difference matters for what you see:

* `vrp` compares a forward-looking number (ATM IV to expiry) with a
  backward-looking one (last 20 days). After a quiet month it reads rich
  even when the market is correctly pricing a known event.
* Vol points are not variance points. At 17% vol, +2 vol points ≈ +0.0072
  variance; at 30% vol the same +2 vol points ≈ +0.0124 variance.
* The two legs are on different time bases (see "Time bases" below).

---

## Time bases

Three different clocks are in use. Each metric says which one it uses.

| Basis | Where | Why |
|---|---|---|
| **252 trading days** | `rv_20`, all historical-vol windows | Realised vol is measured on trading days. |
| **Weighted trading time** `dte_eff = Σ(1.0 per trading day, 0.45 per weekend/holiday) / 252 + remaining session fraction of the as-of day` (`pricing.T_TRADING_WEIGHTED`) | `iv_atm`, `iv_own`, Greeks, `em_model`, every Black-76 call on chain data | Weekends carry some but not full-day variance; 0.45 is the calibrated weight (`config.toml quant.weekend_weight`). |
| **365 calendar days** to the 15:30 IST expiry close (`pricing.T_CALENDAR`) | `em`, `pop`, the positions model fallback, the backtest — anything that uses India VIX as σ | India VIX is an annualised calendar-time number for a 30-calendar-day horizon. |

Consequences: `iv_atm − india_vix/100` (`ts_slope`) mixes bases; `em` and
`em_model` will disagree by the ratio of the two clocks even when ATM IV
equals VIX. Neither is wrong; they answer different questions.

**Rule version 5 (A17, 2026-11-18): the iv_premium gate on one clock.** Stored
`iv_own` / daily IVs are on the weighted trading clock (closed days 0.45); the
RV forecast (`RV_HAR_V1`) is a per-close-to-close-return rate × 252. Version
5's gate rescales each short-strike IV by `sqrt(T_used·252 / N)` — T_used the
T it was solved with, N the close-to-close return units from its as_of to the
15:30 settlement — so the option's total implied variance is compared per
return with the forecast over the option's own span (D..X). The weekend weight
and the holiday list cancel on the IV side; a composition residual remains on
the RV side (a window with more closed days than the forecaster's training
average overstates the matched premium, ≈ +0.37 vol pts on 2026-11-18). The
stored IV values are unchanged.

---

## Metrics

### iv_atm — ATM implied vol
* **Formula:** mean of `iv_own` for the CE and PE at the strike nearest the forward. `iv_own` is the Black-76 implied vol of the quote mid (bid/ask mid if the spread ≤ 15% of mid, otherwise LTP if inside the quote, else mid; skipped below ₹0.50 or when spread/mid exceeds 6% near-ATM / 12% in the wings), solved on `[0.01, 3.0]` with `T = dte_eff`, `r = 0.065`.
* **Units:** decimal annualised vol. **Window:** current snapshot. **Annualisation:** weighted trading time.
* **Limitations:** one strike pair, no interpolation to the exact forward; sensitive to a single bad quote on either side; the forward itself comes from put-call parity on ≤ 3 strikes and falls back to spot.

### iv_rank — IV rank
* **Formula:** `(iv_atm − min) / (max − min) × 100` where min/max run over the last 252 prior trading days of `iv_atm` **and today's value**.
* **Window:** one value per prior trading day, same tenor series (`dte_cal ≤ 12` weekly vs `> 12` monthly), needs ≥ 10 days.
* **Limitations:** the history is only as long as the app has been capturing chains (weeks, not a year); including today clamps the rank to 0–100 but means a new high prints 100 rather than > 100.

### iv_percentile — IV percentile
* **Formula:** `100 × share of window days with iv_atm < today's iv_atm`.
* **Window / limitations:** as `iv_rank`.

### india_vix — India VIX
* Exchange-published, in percent. Used as σ wherever a calendar-time vol is needed.
* **Limitations:** a 30-day number applied to contracts of any tenor; only the NSE feed supplies it (Dhan/Upstox return none).

### rv_20 — Realised vol, 20-day Yang-Zhang
* **Formula:**
  `σ²_YZ = var(ln O_t/C_{t−1}) + k·var(ln C_t/O_t) + (1−k)·mean(RS_t)`,
  `RS_t = ln(H_t/C_t)·ln(H_t/O_t) + ln(L_t/C_t)·ln(L_t/O_t)`,
  `k = 0.34 / (1.34 + (n+1)/(n−1))`, `rv_20 = sqrt(σ²_YZ × 252)`.
* **Window:** 20 complete daily bars (21 rows) known as of the snapshot time; a bar for today is used only after 15:35 IST.
* **Units:** decimal annualised. **Annualisation:** 252.
* **Limitations:** 20 days is noisy (standard error ≈ 16% of the estimate for close-to-close; YZ roughly halves that); it is a trailing window, not a forecast; depends on the daily OHLC source being current (`/api/health price_history`).

### vrp — IV−RV spread
* **Formula:** `iv_atm − rv_20`. Stored in decimal vol, shown ×100 as vol points. The single conversion function is `definitions.to_vol_points`.
* **Limitations:** see the section at the top. Also: mixed time bases; the sign flips on a single large daily range entering or leaving the 20-day window.

### vrp_z — spread z-score
* **Formula:** `(vrp − mean(past)) / std(past, ddof=0)`, past = one `vrp` per prior trading day in the same tenor series within a 600-calendar-day lookback (not capped at 252), ≥ 10 observations; 0 when std ≈ 0.
* **Limitations:** short history makes the z-score unstable; population std.

### ts_slope — term-structure slope
* **Formula:** `iv_atm − india_vix/100`. **Sign:** positive = backwardation (near IV above the 30-day VIX), negative = contango. The regime classifier reads it with this sign.
* **Limitations:** the "far" leg is the VIX, not a far-month ATM IV; mixed time bases; for a contract near 30 DTE the two legs are nearly the same horizon and the slope says little.

### rr_25 / bf_25 / rr_25_z — 25-delta skew
* **rr_25:** `iv_own(CE with delta nearest +0.25) − iv_own(PE with delta nearest −0.25)`, each within 0.10 of target; positive = calls richer.
* **bf_25:** `(iv_CE25 + iv_PE25)/2 − iv_atm`.
* **rr_25_z:** z-score of `rr_25` against prior days (≥ 5).
* **Limitations:** nearest-strike, not interpolated to exactly 25Δ; deltas are the app's own Black-76 deltas.

### em — expected move (VIX, 1σ)
* **Formula:** `spot × (india_vix/100) × sqrt(dte_cal / 365)`.
* **Units:** index points (1σ). **Horizon:** to expiry.
* **Limitations:** uses the 30-day VIX for any tenor; 1σ of a lognormal with zero drift; calendar days.

### em_straddle — expected move (market straddle)
* **Formula:** CE mid + PE mid at the strike nearest the forward (mid falls back to LTP).
* **Limitations:** a straddle price is ≈ 0.8σ under a normal model, so it is not comparable to `em` without scaling; depends on two quotes.

### em_model — expected move (model straddle)
* **Formula:** `B76_call(F, F, dte_eff, r, iv_atm) + B76_put(F, F, dte_eff, r, iv_atm)`.
* **Limitations:** same 0.8σ caveat; weighted-trading-time basis, so it will not equal `em` even at equal vols.

### pop — probability of profit (lognormal, VIX)
* **Where used:** `GET /api/positions/{id}/live` only. Candidate scoring and the recommender do **not** compute a PoP.
* **Formula:** `Φ(ln(be_upper/spot) / (σ√T)) − Φ(ln(be_lower/spot) / (σ√T))`, `σ = india_vix/100`, `T = dte_remaining/365`, zero drift; breakevens are `atm ± entry_credit` with `atm` rebuilt from the position's short strikes.
* **Units:** probability 0–1.
* **Limitations:** a risk-neutral-style probability with the VIX as σ, not a forecast; ignores skew (the risk-neutral density integrator in `quant/rnd.py` exists but is not wired in); assumes the position is held to expiry; the `Recommendation.pop_rn / pop_rv / pop_emp` columns are declared but never populated.

### adx_14 — ADX(14)
* **Formula:** Wilder ADX over 14 bars (`+DI`, `−DI` from Wilder-smoothed directional movement and true range), computed on the last 43 bars and seeded with the first value.
* **Limitations:** needs ≥ 30 bars; the seeding makes the first values of a short history unreliable.

### eff_ratio / range_score — Kaufman efficiency ratio (20d)
* **eff_ratio:** `|C_t − C_{t−20}| / Σ|C_i − C_{i−1}|`, capped at 1. **range_score:** `1 − eff_ratio`.
* **Limitations:** a 20-day trend measure; says nothing about volatility level.

### ret_z_20, trend, ema_align
* `ret_z_20 = Σ(last 20 log returns) / (std(ddof=1) × √20)`; `trend = EMA20/EMA50 − 1`; `ema_align = sign(EMA20 − EMA50)`.

### OI metrics
* `oi_call_wall` / `oi_put_wall`: strike with the largest call / put OI. `pcr_oi = Σ put OI / Σ call OI`. `pin_score = OI at ATM ± 1 strike / total OI`.
* **Limitations:** single-snapshot numbers; the walls move with every OI print and are not smoothed.

### dte_cal / dte_eff
* `dte_cal = (expiry − exchange data date).days`.
* `dte_eff = Σ over calendar days d in (data date, expiry] of (1.0 if trading day else 0.45) / 252` **plus the fraction of the data day's 09:15–15:30 session still to run** (`backend.quant.pricing.time_to_expiry`, since Phase 1). The expiry day counts in full; a 09:20 snapshot the day before expiry has T ≈ 1.99 trading days (was 1.0), and an expiry-day snapshot keeps a positive T until the 15:30 close (was 0, which skipped the whole quant layer). Closing-print rows (≥ 15:30) are unchanged.

---

## Where each definition is enforced

| Concern | One place |
|---|---|
| `iv_atm − rv_20` | `definitions.iv_rv_spread` (features, backtest) |
| decimal → vol points | `definitions.to_vol_points` (regime, strategy scorer, backtest, routes, positions) |
| expected move (VIX) | `definitions.expected_move_vix` |
| expected move (model) | `definitions.expected_move_model` |
| probability of profit | `definitions.pop_lognormal` (positions `/live`) |
| 1-day IV change (regime input) | `pipeline.iv_change_1d_pct` (pipeline and `/api/features/regime`) |
| lot size on the page | `/api/killswitch/portfolio` → `_LOT_SIZE`; nothing on the page assumes a number |
| VRP display | `fmtVolPts()` in `frontend/index.html`, fed by the stored `vrp` only |

`tests/test_definitions.py` fails if a FeatureSnapshot column is added
without a definition, if a route reintroduces its own `× 100`, or if the
page starts computing an expected move or lot size itself.

### Things the page still estimates client-side
* The **iron-condor fallback ticket** when the chain has too few OTM strikes: flat-vol Black-Scholes with `σ = VIX`, `T = dte_cal/365`, `r = 6.5%`, `q = 1.3%`. It is labelled "estimate (client-side BS: …)" with those inputs. The backend never prices tickets this way.
* The **payoff canvas** on the Ticket tab, which is arithmetic on the chain ticket's legs, not a model.
* The "long-run IV−RV ≈ +2.4 vol pts / ≈ 79% of days" lines on the Ticket tab are literature reference figures, labelled as not measured from this data.

---

## Not implemented (Phase 3)

* **True variance risk premium**: implied variance (model-free, horizon-matched) − expected realised variance (forecast to expiry). Requires a variance-swap replication from the smile and a forward RV model.
* Risk-neutral PoP from the fitted smile (`rnd.pop_from_rnd`) and realised/empirical PoP variants.
* Interpolated 25Δ skew and an ATM IV interpolated to the forward.

---

## Phase 0 changes (2026-11-09)

What changed in the volatility and risk numbers during Phase 0, so a reader of an older
snapshot of this document or of stored history knows which values moved.

### Definitions became single-sourced (no value changes)
* `backend/quant/definitions.py` (v1.0.0, 31 entries) is the registry; `GET /api/definitions` and `GET /api/definitions/{name}` serve it.
* `vrp = iv_atm − rv_20` is computed once (`iv_rv_spread`) and converted once (`to_vol_points`); the hand-written `× 100` in `regime.py`, `strategy_scorer.py`, `backtest.py`, `routes/features.py` and `routes/positions.py` are gone. Stored `feature_snapshot.vrp` values are unchanged.
* `em` and `em_model` go through `expected_move_vix` / `expected_move_model`; the dashboard no longer computes `spot × VIX × sqrt(dte/252)` in the browser (it overstated the move by ~20%) and shows the API's `em`.
* `pop` on `/api/positions/{id}/live` is `pop_lognormal` (`math.erf`); identical values to the previous scipy implementation to 1e-9.
* `iv_chg_1d` (regime input) has one implementation, `pipeline.iv_change_1d_pct`, used by the pipeline and `/api/features/regime`.
* The dashboard's second VRP formula (`india_vix − rv_20 × 100`, which overwrote the tile) was deleted; every "IV−RV spread" on the page is the stored `vrp` via one `fmtVolPts()`, with the feature row's `as_of` beside it.
* `/api/features` carries `as_of` (= snapshot `ts_ist`), `source` and `definitions_version`; `/api/features/regime` carries `as_of`; `/api/strategy/score` carries `features_as_of` (which may lag `ts_ist` when features were borrowed from an earlier snapshot of the same contract); `/api/positions/{id}/live` carries `features_as_of`.
* Labels corrected: "Realised vol (20d Yang-Zhang)" (was "21d"), "IV percentile (252d)", "Term slope (ATM IV − VIX)" in vol pts, "Expected move (VIX, 1σ)". The "+2.4 vol pts / 79% of days" lines are marked as literature figures, not measured here.

### Risk numbers that did change
* **Max loss is now classified from the expiry payoff** (`quant/risk_profile.py`), not from a ±50%-of-spot scan. For the 13 defined-risk builders `max_loss`, `max_profit`, `be_lower`, `be_upper` are bit-identical to before (verified at three spots in `tests/test_risk_profile.py`). The **jade lizard** changed: its max loss is the put-to-zero bound (short put strike − credit, ≈ 23,000 pts) instead of the scan edge (≈ 11,000 pts), and it is classified `unlimited_downside`, so it can never be recommended.
* **Backtest lot sizing** uses the wider wing (`_structure_max_loss`) when strike snapping makes the put side wider than the call side; identical for symmetric wings. Stored `backtest_trade` rows were not recomputed.
* Long straddle / long strangle keep the old scan-edge `max_profit` (their profit is unbounded; the number exists only so the reward/risk score has an input) and are flagged `max_profit_unbounded = true`.
* A 1×2 calendar (two short near-dated, one long far-dated, same strike) is no longer reported as defined-risk; coverage is per (option type, strike) by quantity.

### Freshness
* `data_status()` accepts the snapshot being described (`snap=`). `/api/strategy/score?expiry=X` and `/api/recommend?expiry=X` judge X's own chain, so a days-old non-primary expiry no longer inherits the weekly's freshness. `blocked_reason` names the expiry and its market-time age.

### Still true after Phase 0 (not fixed, documented here so nobody assumes otherwise)
* `vrp` is an IV−RV **spread**, not a variance risk premium (Phase 3).
* `ts_slope` mixes weighted-trading-time IV with calendar-time VIX (~−1 vol-pt bias) and its sign meaning inverts when the primary snapshot is the monthly (dte > 30).
* Tenor series for `iv_rank` / `vrp_z` are split by `dte_cal ≤ 12` at each snapshot, not by contract, so a contract migrates between series as it ages.
* History for every rank / z-score is the app's own captures (≈ 8 weeks of in-session rows), not a year.
* The iron-condor **client-side** Black-Scholes fallback on the dashboard (flat VIX σ, `T = dte_cal/365`, r = 6.5%, q = 1.3%) still exists, labelled "estimate (client-side BS: …)"; the fly/condor ticket cards are still priced in the browser from `/api/chain` legs with a one-sided max loss (Phase 1 replaces them with `/api/strategy/score`'s tickets).
* No PoP enters candidate ranking; `rnd.py` is still unused (Phase 4).
* Time bases remain three (252 / weighted 252 / 365); nothing converts between them before a subtraction (Phase 3).

---

## Phase 1 changes (2026-11-10) — one pricing engine

`backend/quant/pricing.py` is now the only module that prices options or
computes Greeks (`black76.py` is its numerical kernel; `tests/test_pricing.py`
asserts no other backend module imports the kernel).  Its conventions are
exported as `pricing.CONVENTIONS` and served as the `pricing_*` entries of
`GET /api/definitions` (definitions v1.1.0).  Every API response that carries
a model price or Greek (`/api/chain`, `/api/features`, `/api/strategy/score`
and its tickets, `/api/candidates`, `/api/recommend`, `/api/positions/{id}/live`)
now includes a `pricing` block: `model`, `conventions_ref`, `as_of`,
`iv_source`, `t_convention`, `forward_source`, `T_years`, `r`.

### Values that did NOT change
* Kernel prices and delta / gamma / theta / rho are bit-identical (probe: max
  abs diff 0 over a 1,080-point grid and a 122-row synthetic chain through
  `compute_quant_for_snapshot`); analytic Greeks agree with central finite
  differences to ≤ 2.3 × 10⁻⁴ relative over F ∈ [15k, 30k], K/F ∈ [0.8, 1.2],
  T ∈ [1/365, 1], σ ∈ [0.05, 1.0] (14,994-point sweep; hypothesis tests).
* `dte_eff` for rows stamped at or after 15:30 (every closing print and the
  historical rows `iv_rank` / `vrp_z` compare against).

### Values that DID change (deliberate)
* **Vega is per vol point.** `chain_row.vega`, candidate / ticket `net_vega`
  and `position_mark.net_vega` are the kernel's per-1.00-vol value ÷ 100.
  Rows written before this change are in the old unit; run
  `scripts/rebuild_derived.py` to restamp `chain_row` (marks are append-only).
  Theta stays per weighted trading day (the clock the stored IVs live on);
  the dashboard now labels both.
* **Intraday T.** New snapshots' `dte_eff` include the remaining session
  fraction (see `dte_cal / dte_eff` above).  This removes the spurious
  morning IV inflation near expiry (audit: +41 % "IV jump" at 09:20 the day
  before expiry) and lets expiry-day snapshots be priced.
* **Backtest time basis** is calendar ACT/365 to the expiry close (was
  calendar days / 252): entry credits fall ≈ 10 % at the same σ, so stored
  `backtest_trade` rows and new runs are not comparable.
* **Forward fallback** when fewer than two parity pairs price is the carry
  forward `S·e^{(r−q)T}` (was raw spot, ≈ 100 pts low for a monthly).
* **`[quant].solver_iv_lo / solver_iv_hi`** are now honoured (they were dead).
* **`/api/positions/{id}/live` model fallback prices the position's actual
  legs** (any structure) and its breakevens come from the payoff; an iron
  condor was previously valued and breakeven-ed as an iron fly at one
  strike (audit probe #7: 490.6 pts vs the true 134.7).  Iron flies are
  unchanged except for the carry (exp instead of linear: ≤ 0.003 pts).
* `strategies._evaluate` no longer classifies a payoff against a literal
  24000 when the snapshot has no spot (falls back to the forward, then the
  structure's centre).

