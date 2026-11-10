"""
settings.py — load config.toml into typed Pydantic models.
Import `get_settings()` everywhere; it caches the result after the first call.
"""
from __future__ import annotations
import datetime as _dt
import logging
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
        "09:20","09:35","10:05","10:35","11:05","11:35",
        "12:05","12:35","13:05","13:35","14:05","14:35",
        "15:05","15:15","15:25",
    ])
    expiry_extra_start: str = "13:00"
    expiry_extra_end: str = "14:50"
    expiry_extra_interval_min: int = 10
    eod_time: str = "16:00"
    weekly_refit_time: str = "10:00"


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
    risk: RiskSettings = Field(default_factory=RiskSettings)
    exits: ExitsSettings = Field(default_factory=ExitsSettings)
    costs: CostsSettings = Field(default_factory=CostsSettings)
    liquidity: LiquiditySettings = Field(default_factory=LiquiditySettings)
    killswitch: KillswitchSettings = Field(default_factory=KillswitchSettings)
    ui: UISettings = Field(default_factory=UISettings)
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


@lru_cache(maxsize=1)
def get_settings(config_path: Optional[str] = None) -> Settings:
    path = Path(config_path) if config_path else _find_config()
    with open(path, "rb") as f:
        data = tomllib.load(f)
    try:
        return Settings(**data)
    except Exception as exc:
        raise ValueError(
            f"config.toml validation failed — fix before starting: {exc}"
        ) from exc
