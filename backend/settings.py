"""
settings.py — load config.toml into typed Pydantic models.
Import `get_settings()` everywhere; it caches the result after the first call.
"""
from __future__ import annotations
import datetime as _dt
import logging
import os
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Optional
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sub-models (one per [section] in config.toml)
# ---------------------------------------------------------------------------

class BrokerSettings(BaseModel):
    primary: str = "nse_scrape"
    dhan_access_token: str = ""
    dhan_client_id: str = ""
    upstox_access_token: str = ""
    nifty_security_id: str = "13"


class SymbolSettings(BaseModel):
    symbol: str = "NIFTY"


class ScheduleSettings(BaseModel):
    timezone: str = "Asia/Kolkata"
    regular_times: list[str] = Field(default_factory=lambda: [
        "09:20","09:35","10:00","10:05","10:35","11:05","11:35",
        "12:05","12:35","13:05","13:35","14:05","14:35",
        "15:05","15:15","15:25",
    ])
    expiry_extra_start: str = "13:00"
    expiry_extra_end: str = "14:50"
    expiry_extra_interval_min: int = 10
    eod_time: str = "16:00"
    weekly_refit_time: str = "10:00"
    # Stage-5 event-calendar operations (backend/eventcal/jobs.py; IST).
    # refresh: daily, per-source register cadence gating; horizon watch:
    # daily, after the refresh; verify: weekly re-fetch + last_verified stamps
    # + provider-conflict records.  Missed runs (laptop asleep) run once on
    # wake; an app start runs the cadence-gated catch-up.
    eventcal_jobs_enabled: bool = True
    eventcal_refresh_time: str = "07:30"
    eventcal_horizon_watch_time: str = "07:35"
    eventcal_verify_time: str = "08:00"
    eventcal_verify_day: str = "sun"
    # Decision-window guard (main._decision_quiet): an eventcal_* / history_*
    # background run that STARTS inside [decision time - decision_quiet_before_min,
    # decision_quiet_until) on a trading day — a run missed during sleep firing
    # on wake, or a startup catch-up after a restart — is deferred to ONE run
    # at decision_quiet_until, so it never fetches, writes or occupies a
    # scheduler thread while the decision capture runs.
    decision_quiet_before_min: int = 20
    decision_quiet_until: str = "15:30"
    # Sleep/wake resilience (S1): a lightweight interval job checks, every
    # `catch_up_interval_s`, whether the session is open and the newest ok
    # snapshot is older (in market time) than `catch_up_after_s`; if so it
    # runs one catch-up refresh.  `catch_up_after_s = None` means "twice the
    # longest gap between consecutive `regular_times`" (see
    # catch_up_after_seconds()), so a healthy tick cycle never trips it.
    catch_up_interval_s: int = 60
    catch_up_after_s: Optional[int] = None
    # Multi-expiry capture: every exchange-listed expiry with
    # 0 < calendar days-to-expiry <= capture_horizon_days is snapshotted on
    # each tick, in addition to the weekly/monthly targets (which are always
    # fetched first, even when they fall outside the horizon).
    capture_horizon_days: int = 45
    # Minimum pause between two consecutive feed requests inside one refresh
    # pass (seconds).  A feed that exposes its own token-bucket `limiter` is
    # paced at max(this, 1 / limiter.rate).
    fetch_spacing_s: float = 1.0

    # ── H2: V1-grade forward capture ────────────────────────────────────────
    # IRON_CONDOR_V1 paper evaluation time.  It must equal the paper rule
    # version's template decision time (version 2: 15:00, since 2026-11-12;
    # version 1 was 10:00) — main._build_scheduler warns and uses the rule's
    # time when it does not.  The decision time always gets a full pass: by
    # the eval job right after the decision capture when v1_decision_capture
    # is on, by a regular full tick (full_tick_times) when it is off.
    v1_decision_time: str = "15:00"
    # V1 decision capture (main.capture_decision_quotes): from the decision
    # instant, poll the expiries in the V1 DTE window every
    # v1_decision_poll_s until each has a chain stamped at/after the
    # decision, for at most v1_decision_capture_window_s.  NSE stamps its
    # chain ~20–40 s before we fetch it, so a single fetch at 10:00:00 is
    # always pre-decision and the gate's next-quote bound (I6) is missed.
    # 240 s since rule version 6 (A18, 2026-11-20): it equals v6's I6
    # decision-lag bound (data_quality.max_decision_lag_s; was 90 s with the
    # 60 s bound of v1-v5), must not exceed it, and must end before the next
    # capture tick (15:05): 15:00:00 + 240 s = 15:04:00.
    v1_decision_capture: bool = True
    v1_decision_poll_s: float = 5.0
    v1_decision_capture_window_s: float = 240.0
    # 15-minute marking grid, mark_start → mark_end inclusive.  A grid time
    # that is already a full tick is not registered twice.
    mark_start: str = "09:30"
    mark_end: str = "15:15"
    mark_interval_min: int = 15
    # Which expiries a mark tick fetches:
    #   "full" – everything a regular tick fetches;
    #   "band" – only listed expiries with mark_band_dte_min <= calendar DTE
    #            <= mark_band_dte_max (plus open positions' expiries);
    #   "auto" – "full" unless the estimated pass time exceeds
    #            mark_tick_budget_s, then "band".
    mark_scope: str = "auto"
    mark_band_dte_min: int = 7
    mark_band_dte_max: int = 21
    mark_tick_budget_s: float = 600.0
    # Per-contract fetch time assumed by the estimate when the DB holds no
    # measured latency yet (seconds; NSE needs 2 requests per chain).
    est_chain_fetch_s: float = 2.0

    # ── H2: evening history job (H1 bhavcopy ingest + India VIX refresh) ────
    history_eod_enabled: bool = True
    history_eod_time: str = "18:45"        # NSE publishes the F&O bhavcopy in the evening
    history_eod_backfill_days: int = 7     # also retry the last N days (resumable; done days are skipped)
    history_vix_lookback_days: int = 10
    history_archive_dir: Optional[str] = "data/bhavcopy_raw"   # raw zips kept for provenance; "" = none
    # Late-bhavcopy retries (backend/history/jobs.py; main.history_retry_job):
    # the same ingest for trade dates still not ok in bhavcopy_file_log, at
    # history_retry_evening_time the same day (Mon–Fri) and
    # history_retry_morning_time the next calendar day (Tue–Sat, so Friday's
    # file is retried on Saturday).  A date is eligible only after its own
    # evening retry time; a date tried less than history_retry_min_gap_min ago
    # is skipped (two slots firing together on wake fetch once).
    history_retry_enabled: bool = True
    history_retry_evening_time: str = "21:30"
    history_retry_morning_time: str = "08:30"
    history_retry_lookback_days: int = 3   # calendar days before the latest due trade date
    history_retry_min_gap_min: float = 30.0
    # vol_feature_history (derived, append-only): incremental backfill after
    # every successful bhavcopy ingest; read-only --verify weekly, mismatch
    # count surfaced in /api/calendar/health (rebuild stays manual).
    vol_history_auto_backfill: bool = True
    vol_history_verify_enabled: bool = True
    vol_history_verify_time: str = "08:15"
    vol_history_verify_day: str = "sun"

    def full_tick_times(self) -> list[str]:
        """The times of the regular full-pass cron jobs (snap_HHMM), sorted
        unique "HH:MM".

        Decision capture OFF: regular_times ∪ {v1_decision_time} (the decision
        time is always a full tick).  Decision capture ON: regular_times minus
        v1_decision_time — the decision time's full pass is run by the paper
        eval job right AFTER the capture (main.v1_paper_eval_job), so no
        separate job competes with the capture for the feed in that second."""
        if self.v1_decision_capture:
            return _sorted_hhmm([t for t in self.regular_times
                                 if _hhmm_minutes(t) != _hhmm_minutes(self.v1_decision_time)])
        return _sorted_hhmm([*self.regular_times, self.v1_decision_time])

    def decision_full_pass_by_eval_job(self) -> bool:
        """True when the decision time's full pass runs inside the eval job."""
        return bool(self.v1_decision_capture)

    def mark_times(self) -> list[str]:
        """The 15-minute grid mark_start..mark_end (inclusive), "HH:MM"."""
        start, end = _hhmm_minutes(self.mark_start), _hhmm_minutes(self.mark_end)
        step = int(self.mark_interval_min)
        if step <= 0:
            return []
        return [f"{m // 60:02d}:{m % 60:02d}" for m in range(start, end + 1, step)]

    def mark_only_times(self) -> list[str]:
        """Grid times that are not already full ticks (nor the decision time,
        when the eval job runs its full pass)."""
        full = set(self.full_tick_times())
        if self.decision_full_pass_by_eval_job():
            full |= set(_sorted_hhmm([self.v1_decision_time]))
        return [t for t in self.mark_times() if t not in full]

    def regular_minutes(self) -> list[int]:
        """`regular_times` as sorted minutes-since-midnight."""
        out = []
        for t in self.regular_times:
            h, m = (int(x) for x in t.split(":"))
            out.append(h * 60 + m)
        return sorted(set(out))

    def catch_up_after_seconds(self) -> int:
        """Market-time staleness (s) beyond which the catch-up job fires.

        Explicit `catch_up_after_s` wins.  Otherwise twice the longest gap
        between consecutive regular ticks: during normal operation data is
        never older than one gap, so only a missed tick can exceed this.
        """
        if self.catch_up_after_s is not None:
            return int(self.catch_up_after_s)
        mins = self.regular_minutes()
        gaps = [b - a for a, b in zip(mins, mins[1:]) if b > a]
        if not gaps:
            # Fewer than two regular ticks: nothing to derive the spacing
            # from, so fall back to twice the polling interval.
            return 2 * int(self.catch_up_interval_s)
        return 2 * max(gaps) * 60


def _hhmm_minutes(s: str) -> int:
    h, m = (int(x) for x in str(s).split(":"))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"bad HH:MM time {s!r}")
    return h * 60 + m


def _sorted_hhmm(times) -> list[str]:
    mins = sorted({_hhmm_minutes(t) for t in times})
    return [f"{m // 60:02d}:{m % 60:02d}" for m in mins]


class QuantSettings(BaseModel):
    r: float = 0.065
    q: float = 0.013
    weekend_weight: float = 0.45
    smile_model: str = "spline"
    solver_iv_lo: float = 0.01
    solver_iv_hi: float = 3.0
    max_spread_pct_atm: float = 0.06
    max_spread_pct_wing: float = 0.12
    min_option_price: float = 0.5


class FeaturesSettings(BaseModel):
    iv_rank_window: int = 252
    rv_window: int = 20
    ema_short: int = 20
    ema_long: int = 50
    adx_period: int = 14
    # Horizon-matched realised vol (quant/expiry_compare.py): the Yang-Zhang
    # window for an expiry is the number of trading sessions left in
    # (data date, expiry] — the same day set dte_eff counts — but never fewer
    # than this many bars (a 2-session window is noise, not a vol estimate).
    rv_horizon_min_window: int = 5


class ExpiryCompareSettings(BaseModel):
    """[expiry_compare] — the cross-expiry ranking (quant/expiry_compare.py).

    expiry_score for one (expiry, structure) = 100 × Σ w_i·c_i / Σ w_i over
    four components, each clipped to [0, 1] as value / *_full (0 at ≤ 0):
      vrp_horizon     ATM IV − horizon-matched realised vol, in vol points
      credit_to_risk  net credit / contractual max loss
      be_width_ratio  (be_upper − be_lower) / expected move (model straddle)
      theta_to_risk   net theta per trading day / contractual max loss
    A component that cannot be computed contributes 0 and is listed under
    `missing` in the response.  Weights are relative (they need not sum to 1).
    """
    w_vrp_horizon: float = 0.35
    w_credit_to_risk: float = 0.20
    w_be_width_ratio: float = 0.25
    w_theta_to_risk: float = 0.20
    # value at which each component saturates at 1.0
    vrp_horizon_full_vol_pts: float = 3.0   # IV 3 vol pts above matched RV = full marks
    credit_to_risk_full: float = 0.50       # credit = half the max loss
    be_width_ratio_full: float = 2.0        # breakevens one expected move away on each side
    theta_to_risk_full: float = 0.05        # 5 % of max loss decays per trading day

    def weights(self) -> dict[str, float]:
        return {
            "vrp_horizon":    float(self.w_vrp_horizon),
            "credit_to_risk": float(self.w_credit_to_risk),
            "be_width_ratio": float(self.w_be_width_ratio),
            "theta_to_risk":  float(self.w_theta_to_risk),
        }

    def full_values(self) -> dict[str, float]:
        return {
            "vrp_horizon":    float(self.vrp_horizon_full_vol_pts),
            "credit_to_risk": float(self.credit_to_risk_full),
            "be_width_ratio": float(self.be_width_ratio_full),
            "theta_to_risk":  float(self.theta_to_risk_full),
        }


class RegimesSettings(BaseModel):
    r1_iv_percentile_min: float = 55.0
    r1_vrp_min: float = 1.5
    r1_range_score_min: float = 0.6
    r1_adx_max: float = 20.0
    r1_ts_slope_max: float = 0.02
    r2_iv_percentile_max: float = 30.0
    r2_vrp_max: float = 0.5
    r2_range_score_min: float = 0.6
    r5_iv_chg_1d_min: float = 12.0
    r5_ts_slope_min: float = 0.05
    r5_rr_25_z_min: float = 1.5
    r6_event_flag_min: float = 0.5


class EligibilitySettings(BaseModel):
    """Thresholds for quant/eligibility.py (market suitability + portfolio layers).

    Regime lists are matched against the stored regime label (R1–R8).  VRP
    thresholds are in vol points (the stored `vrp` column ×100).
    """
    # short-gamma / short-vega structures (iron fly, iron condor, credit spreads)
    short_gamma_red_regimes: list[str] = Field(default_factory=lambda: ["R4", "R5", "R6"])
    short_gamma_amber_regimes: list[str] = Field(default_factory=lambda: ["R3", "R7", "R8"])
    short_gamma_green_regimes: list[str] = Field(default_factory=lambda: ["R1", "R2"])
    short_gamma_vrp_min_vol_pts: float = 0.0        # VRP must be strictly above this
    regime_confidence_amber_below: float = 0.5      # AMBER when the classifier is unsure
    # directional structures (credit/debit verticals)
    directional_amber_regimes: list[str] = Field(default_factory=lambda: ["R7"])
    # long-gamma structures (straddles/strangles bought)
    long_gamma_vrp_rich_vol_pts: float = 2.0        # RED when paying this much over realised
    # portfolio layer: total open capital-at-risk allowed, as a fraction of
    # capital.  None → risk_per_trade × max_concurrent_positions.
    portfolio_budget_frac: Optional[float] = None


class ContractRecordSettings(BaseModel):
    """One dated [[contracts.<SYMBOL>.history]] record.

    Only `effective_from` is required; every other field is a fact that took
    (or takes) effect on that date and overrides the same field of earlier
    records.  A field left out is inherited from the previous record.
    """
    effective_from: _dt.date
    lot_size: Optional[int] = None
    strike_step: Optional[float] = None
    tick_size: Optional[float] = None
    expiry_weekday: Optional[str] = None     # "tuesday" … (case-insensitive)
    multiplier: Optional[float] = None
    note: Optional[str] = None
    # Lot-size revision phasing in contract by contract (NSE revises new
    # contracts first; existing ones keep the old lot until expiry).  While
    # `lot_size_mixed` is true the date alone does not determine the lot:
    # spec.lot_size is None and `contracts.contract_lot_size()` resolves it
    # per expiry from the exchange-printed lot (UDiFF NewBrdLotQty) or, for
    # a weekly / near-month expiry, from the circular's rule "expiries on or
    # before `old_lot_last_expiry` keep `lot_size_old`, later ones `lot_size_new`".
    lot_size_mixed: Optional[bool] = None
    lot_size_new: Optional[int] = None
    lot_size_old: Optional[int] = None
    old_lot_last_expiry: Optional[_dt.date] = None
    # Citations: [{title = "...", url = "..."}]; carried into spec.history.
    sources: Optional[list[dict]] = None


class ContractSettings(BaseModel):
    """[contracts.<SYMBOL>] — static facts plus the dated history.

    Nothing here has a code default on purpose: a fact that is not written in
    config.toml is unknown (None) and `quant/contracts.py` refuses to use it.
    """
    currency: Optional[str] = None
    settlement_style: Optional[str] = None   # cash | physical
    exercise_style: Optional[str] = None     # european | american
    settlement_time: Optional[str] = None    # "HH:MM" IST
    expiry_weekday: Optional[str] = None
    multiplier: Optional[float] = None
    tick_size: Optional[float] = None
    lot_size: Optional[int] = None           # allowed at symbol level; a history record overrides
    strike_step: Optional[float] = None
    history: list[ContractRecordSettings] = Field(default_factory=list)


class RiskSettings(BaseModel):
    capital: float = 500_000.0
    # DEPRECATED alias of contracts.<primary symbol> lot_size as of today.
    # Filled by Settings.model_post_init from the contract spec; a value in
    # [risk] is only honoured when the symbol has no [contracts] section.
    # Read `backend.quant.contracts.lot_size_for()` instead.
    lot_size: Optional[int] = None
    risk_per_trade: float = 0.02
    vega_budget_per_lakh: float = -1200.0
    delta_limit_per_lakh: float = 0.5
    margin_utilization_max: float = 0.60
    max_concurrent_positions: int = 3
    kelly_min_trades: int = 30


class ExitsSettings(BaseModel):
    iron_fly_target_frac: float = 0.50
    iron_condor_target_frac_short: float = 0.50
    iron_condor_target_frac_long: float = 0.40
    credit_spread_target_frac: float = 0.50
    debit_spread_target_frac: float = 0.65
    time_weighted_profit_min: float = 0.60
    time_weighted_time_max: float = 0.50
    remaining_value_floor: float = 0.25
    loss_multiple_fly: float = 2.0
    loss_multiple_spread: float = 1.5
    time_stop_hour: int = 14
    time_stop_minute: int = 45


class CostsSettings(BaseModel):
    brokerage_per_order: float = 20.0
    stt_rate: float = 0.001
    stt_exercise_rate: float = 0.00125
    exchange_txn_rate: float = 0.0003503
    sebi_fee_per_crore: float = 10.0
    gst_rate: float = 0.18
    stamp_duty_rate: float = 0.00003


class LiquiditySettings(BaseModel):
    atm_oi_min: int = 100_000
    wing_oi_min: int = 25_000
    atm_volume_min: int = 10_000
    wing_volume_min: int = 2_000
    atm_spread_max_pct: float = 0.04
    wing_spread_max_pct: float = 0.10
    wing_spread_max_abs: float = 3.0
    atm_depth_min_lots: int = 5
    wing_depth_min_lots: int = 3


class KillswitchSettings(BaseModel):
    drawdown_trigger_pct: float = 8.0
    loss_streak_n: int = 3
    daily_loss_pct: float = 4.0
    data_staleness_min: int = 15
    model_disagreement_threshold: float = 0.20
    weekend_weight_max: float = 0.8
    iv_solver_fail_rate_max: float = 0.10
    confirmation_string: str = "I understand the risks and confirm reset"


class EventcalAlertsSettings(BaseModel):
    """[eventcal.alerts] — Part 12 alerts (backend/eventcal/alerts.py).  Every
    alert is STORED whatever its level (append-only history); `min_level` is
    the NOTIFICATION level: the calendar page's alerts panel lists, and the
    tab badge counts, unacknowledged alerts at or above it by default.
    Delivery is in-app only — no e-mail, push or external service exists."""
    enabled: bool = True
    min_level: str = "WARN"                # INFO | WARN | CRITICAL
    lookback_days: int = 14                # revisions / discoveries older than this never alert
    gate_watch_sessions: int = 5           # future decision sessions whose gate-13 verdict is watched
    cluster_window_sessions: int = 3       # risk cluster: >= cluster_min clusters within this many sessions
    cluster_min: int = 2

    def model_post_init(self, __context) -> None:
        lv = str(self.min_level).strip().upper()
        if lv not in ("INFO", "WARN", "CRITICAL"):
            raise ValueError(f"[eventcal.alerts].min_level must be INFO, WARN or CRITICAL, not {self.min_level!r}")
        self.min_level = lv


class EventcalSettings(BaseModel):
    """[eventcal] — CALENDAR & EVENT RISK administration (Part 13).
    `disabled_sources`: operator switch per event source (the admin pane's
    enable/disable toggle writes this list; it never deletes data — a disabled
    source is shown DISABLED and is not fetched by the scheduler)."""
    disabled_sources: list[str] = Field(default_factory=list)
    alerts: EventcalAlertsSettings = Field(default_factory=EventcalAlertsSettings)


class UISettings(BaseModel):
    paper_mode: bool = True
    port_api: int = 8420
    port_frontend: int = 5173


class Settings(BaseModel):
    broker: BrokerSettings = Field(default_factory=BrokerSettings)
    symbols: SymbolSettings = Field(default_factory=SymbolSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    quant: QuantSettings = Field(default_factory=QuantSettings)
    features: FeaturesSettings = Field(default_factory=FeaturesSettings)
    regimes: RegimesSettings = Field(default_factory=RegimesSettings)
    eligibility: EligibilitySettings = Field(default_factory=EligibilitySettings)
    expiry_compare: ExpiryCompareSettings = Field(default_factory=ExpiryCompareSettings)
    risk: RiskSettings = Field(default_factory=RiskSettings)
    exits: ExitsSettings = Field(default_factory=ExitsSettings)
    costs: CostsSettings = Field(default_factory=CostsSettings)
    liquidity: LiquiditySettings = Field(default_factory=LiquiditySettings)
    killswitch: KillswitchSettings = Field(default_factory=KillswitchSettings)
    ui: UISettings = Field(default_factory=UISettings)
    eventcal: EventcalSettings = Field(default_factory=EventcalSettings)
    # [contracts.<SYMBOL>] — the single source of truth for lot size, strike
    # step, tick size, expiry weekday, settlement.  See quant/contracts.py.
    contracts: dict[str, ContractSettings] = Field(default_factory=dict)

    def model_post_init(self, __context) -> None:
        """Sync the deprecated [risk].lot_size alias from the contract spec.

        The alias is the primary symbol's lot size AS OF TODAY; dated reads
        go through `contracts.lot_size_for(symbol, as_of)`.
        """
        sym = self.symbols.symbol
        if sym not in self.contracts:
            return
        from backend.quant.contracts import spec_for   # lazy: avoids an import cycle
        spec = spec_for(sym, cfg=self)
        if spec.lot_size is None:
            return
        if self.risk.lot_size is not None and int(self.risk.lot_size) != int(spec.lot_size):
            log.warning(
                "[risk].lot_size=%s is deprecated and ignored: [contracts.%s] says %s "
                "(effective %s)", self.risk.lot_size, sym, spec.lot_size, spec.effective_from,
            )
        self.risk.lot_size = int(spec.lot_size)


# ---------------------------------------------------------------------------
# Loader — searches config.toml relative to the repo root
# ---------------------------------------------------------------------------

def _find_config() -> Path:
    """Walk up from this file until we find config.toml."""
    here = Path(__file__).resolve().parent
    for candidate in [here, here.parent, here.parent.parent]:
        p = candidate / "config.toml"
        if p.exists():
            return p
    raise FileNotFoundError(
        "config.toml not found — run from the irondesk/ directory"
    )


# Credentials never live in config.toml (it is committed).  They come from a
# git-ignored secrets.toml next to config.toml ([broker] keys only) and/or
# environment variables, which win over the file.
SECRET_KEYS = ("dhan_access_token", "dhan_client_id", "upstox_access_token")


def _overlay_secrets(data: dict, config_path: Path) -> dict:
    broker = dict(data.get("broker") or {})
    secrets_path = config_path.with_name("secrets.toml")
    if secrets_path.exists():
        with open(secrets_path, "rb") as f:
            sec = (tomllib.load(f).get("broker") or {})
        for k in SECRET_KEYS:
            if sec.get(k):
                broker[k] = str(sec[k])
    for k in SECRET_KEYS:
        v = os.environ.get(f"IRONDESK_{k.upper()}")
        if v:
            broker[k] = v
    data = dict(data)
    data["broker"] = broker
    return data


@lru_cache(maxsize=1)
def get_settings(config_path: Optional[str] = None) -> Settings:
    path = Path(config_path) if config_path else _find_config()
    with open(path, "rb") as f:
        data = tomllib.load(f)
    data = _overlay_secrets(data, path)
    try:
        return Settings(**data)
    except Exception as exc:
        raise ValueError(
            f"config.toml validation failed — fix before starting: {exc}"
        ) from exc
