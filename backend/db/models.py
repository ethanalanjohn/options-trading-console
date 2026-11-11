"""
db/models.py — SQLAlchemy 2.x ORM models matching the §6 schema exactly.
All tables are created here; later milestones add columns via Alembic migrations.
"""
from __future__ import annotations
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger, Boolean, Date, Float, ForeignKey, Index,
    Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# chain_snapshot — one row per feed pull per (symbol, expiry)
# ---------------------------------------------------------------------------
class ChainSnapshot(Base):
    __tablename__ = "chain_snapshot"
    __table_args__ = (
        UniqueConstraint("symbol", "expiry", "ts_utc", name="uq_snapshot"),
        Index("ix_snapshot_symbol_expiry_ts", "symbol", "expiry", "ts_utc"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts_utc: Mapped[str] = mapped_column(String(30), nullable=False)
    ts_ist: Mapped[str] = mapped_column(String(30), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    expiry: Mapped[str] = mapped_column(String(20), nullable=False)   # ISO date str
    spot: Mapped[Optional[float]] = mapped_column(Float)
    forward: Mapped[Optional[float]] = mapped_column(Float)           # M2
    india_vix: Mapped[Optional[float]] = mapped_column(Float)
    r: Mapped[Optional[float]] = mapped_column(Float)
    dte_cal: Mapped[Optional[float]] = mapped_column(Float)
    dte_eff: Mapped[Optional[float]] = mapped_column(Float)
    weekend_weight: Mapped[Optional[float]] = mapped_column(Float)
    source: Mapped[Optional[str]] = mapped_column(String(30))         # dhan|upstox|nse_scrape
    status: Mapped[Optional[str]] = mapped_column(String(20))         # ok|failed
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)
    # H2 (additive, nullable; added to an existing DB by
    # backend/db/migrate.ensure_additive_columns at startup):
    #   data_ts_ist     the feed's own "data as of" stamp exactly as reported
    #                   (NSE records.timestamp, parsed to ISO IST); NULL when
    #                   the feed gave none.  ts_ist equals it when it was usable.
    #   fetched_ts_ist  wall-clock IST time we made the request.  Lets a reader
    #                   tell an exchange-stamped ts_ist from a fetch-time one
    #                   and measure quote age (fetched − data).
    # Rows written before H2 have both NULL.
    data_ts_ist: Mapped[Optional[str]] = mapped_column(String(30))
    fetched_ts_ist: Mapped[Optional[str]] = mapped_column(String(30))

    rows: Mapped[list["ChainRow"]] = relationship(
        "ChainRow", back_populates="snapshot", cascade="all, delete-orphan"
    )
    feature_snapshot: Mapped[Optional["FeatureSnapshot"]] = relationship(
        "FeatureSnapshot", back_populates="snapshot", uselist=False,
        cascade="all, delete-orphan"
    )


# ---------------------------------------------------------------------------
# chain_row — one row per (strike, opt_type) per snapshot
# ---------------------------------------------------------------------------
class ChainRow(Base):
    __tablename__ = "chain_row"
    __table_args__ = (
        Index("ix_chain_row_snapshot", "snapshot_id"),
    )

    snapshot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("chain_snapshot.id", ondelete="CASCADE"), primary_key=True
    )
    strike: Mapped[float] = mapped_column(Float, primary_key=True)
    opt_type: Mapped[str] = mapped_column(String(2), primary_key=True)  # CE|PE

    bid: Mapped[Optional[float]] = mapped_column(Float)
    ask: Mapped[Optional[float]] = mapped_column(Float)
    mid: Mapped[Optional[float]] = mapped_column(Float)
    ltp: Mapped[Optional[float]] = mapped_column(Float)
    bid_qty: Mapped[Optional[int]] = mapped_column(Integer)
    ask_qty: Mapped[Optional[int]] = mapped_column(Integer)
    oi: Mapped[Optional[int]] = mapped_column(BigInteger)
    prev_oi: Mapped[Optional[int]] = mapped_column(BigInteger)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger)

    # Computed in M2 (quant layer)
    iv_broker: Mapped[Optional[float]] = mapped_column(Float)
    iv_own: Mapped[Optional[float]] = mapped_column(Float)
    iv_smile: Mapped[Optional[float]] = mapped_column(Float)
    delta: Mapped[Optional[float]] = mapped_column(Float)
    gamma: Mapped[Optional[float]] = mapped_column(Float)
    vega: Mapped[Optional[float]] = mapped_column(Float)
    theta: Mapped[Optional[float]] = mapped_column(Float)

    # Liquidity flag — computed in M4
    liquid: Mapped[Optional[bool]] = mapped_column(Boolean)

    snapshot: Mapped["ChainSnapshot"] = relationship(
        "ChainSnapshot", back_populates="rows"
    )


# ---------------------------------------------------------------------------
# feature_snapshot — regime inputs, one per chain_snapshot
# ---------------------------------------------------------------------------
class FeatureSnapshot(Base):
    __tablename__ = "feature_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    snapshot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("chain_snapshot.id", ondelete="CASCADE"), nullable=False
    )

    iv_atm: Mapped[Optional[float]] = mapped_column(Float)
    iv_rank: Mapped[Optional[float]] = mapped_column(Float)
    iv_percentile: Mapped[Optional[float]] = mapped_column(Float)
    rv_20: Mapped[Optional[float]] = mapped_column(Float)
    vrp: Mapped[Optional[float]] = mapped_column(Float)
    vrp_z: Mapped[Optional[float]] = mapped_column(Float)
    ts_slope: Mapped[Optional[float]] = mapped_column(Float)
    rr_25: Mapped[Optional[float]] = mapped_column(Float)
    bf_25: Mapped[Optional[float]] = mapped_column(Float)
    rr_25_z: Mapped[Optional[float]] = mapped_column(Float)
    ema_align: Mapped[Optional[int]] = mapped_column(Integer)
    adx_14: Mapped[Optional[float]] = mapped_column(Float)
    eff_ratio: Mapped[Optional[float]] = mapped_column(Float)
    range_score: Mapped[Optional[float]] = mapped_column(Float)
    ret_z_20: Mapped[Optional[float]] = mapped_column(Float)
    trend: Mapped[Optional[float]] = mapped_column(Float)
    em: Mapped[Optional[float]] = mapped_column(Float)
    em_straddle: Mapped[Optional[float]] = mapped_column(Float)
    em_model: Mapped[Optional[float]] = mapped_column(Float)
    oi_call_wall: Mapped[Optional[float]] = mapped_column(Float)
    oi_put_wall: Mapped[Optional[float]] = mapped_column(Float)
    pcr_oi: Mapped[Optional[float]] = mapped_column(Float)
    pin_score: Mapped[Optional[float]] = mapped_column(Float)
    event_flag: Mapped[Optional[float]] = mapped_column(Float)
    regime: Mapped[Optional[str]] = mapped_column(String(20))
    regime_confidence: Mapped[Optional[float]] = mapped_column(Float)

    snapshot: Mapped["ChainSnapshot"] = relationship(
        "ChainSnapshot", back_populates="feature_snapshot"
    )


# ---------------------------------------------------------------------------
# recommendation — output of the engine, one per feature_snapshot
# ---------------------------------------------------------------------------
class Recommendation(Base):
    __tablename__ = "recommendation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    feature_snapshot_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("feature_snapshot.id", ondelete="SET NULL")
    )
    ts_ist: Mapped[Optional[str]] = mapped_column(String(30))
    strategy: Mapped[Optional[str]] = mapped_column(String(50))
    rank: Mapped[Optional[int]] = mapped_column(Integer)
    score: Mapped[Optional[float]] = mapped_column(Float)
    legs_json: Mapped[Optional[str]] = mapped_column(Text)
    net_credit: Mapped[Optional[float]] = mapped_column(Float)
    max_profit: Mapped[Optional[float]] = mapped_column(Float)
    max_loss: Mapped[Optional[float]] = mapped_column(Float)
    be_lower: Mapped[Optional[float]] = mapped_column(Float)
    be_upper: Mapped[Optional[float]] = mapped_column(Float)
    pop_rn: Mapped[Optional[float]] = mapped_column(Float)
    pop_rv: Mapped[Optional[float]] = mapped_column(Float)
    pop_emp: Mapped[Optional[float]] = mapped_column(Float)
    edge_gap: Mapped[Optional[float]] = mapped_column(Float)
    ev_rn: Mapped[Optional[float]] = mapped_column(Float)
    ev_rv: Mapped[Optional[float]] = mapped_column(Float)
    ev_emp: Mapped[Optional[float]] = mapped_column(Float)
    cvar_5: Mapped[Optional[float]] = mapped_column(Float)
    net_delta: Mapped[Optional[float]] = mapped_column(Float)
    net_gamma: Mapped[Optional[float]] = mapped_column(Float)
    net_vega: Mapped[Optional[float]] = mapped_column(Float)
    net_theta: Mapped[Optional[float]] = mapped_column(Float)
    margin: Mapped[Optional[float]] = mapped_column(Float)
    cost_estimate: Mapped[Optional[float]] = mapped_column(Float)
    slippage_estimate: Mapped[Optional[float]] = mapped_column(Float)
    n_lots: Mapped[Optional[int]] = mapped_column(Integer)
    entry_window: Mapped[Optional[str]] = mapped_column(String(20))
    profit_target: Mapped[Optional[float]] = mapped_column(Float)
    stop_loss: Mapped[Optional[float]] = mapped_column(Float)
    time_stop: Mapped[Optional[str]] = mapped_column(String(30))
    gates_passed: Mapped[Optional[str]] = mapped_column(Text)
    gates_failed: Mapped[Optional[str]] = mapped_column(Text)
    taken: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------------------
# position — an open or closed trade
# ---------------------------------------------------------------------------
class Position(Base):
    __tablename__ = "position"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recommendation_id: Mapped[Optional[int]] = mapped_column(Integer)
    strategy: Mapped[Optional[str]] = mapped_column(String(50))
    symbol: Mapped[Optional[str]] = mapped_column(String(20))
    expiry: Mapped[Optional[str]] = mapped_column(String(20))
    status: Mapped[Optional[str]] = mapped_column(String(20))  # open|closed|paper
    opened_ist: Mapped[Optional[str]] = mapped_column(String(30))
    closed_ist: Mapped[Optional[str]] = mapped_column(String(30))
    entry_snapshot_id: Mapped[Optional[int]] = mapped_column(Integer)
    exit_snapshot_id: Mapped[Optional[int]] = mapped_column(Integer)
    legs_json: Mapped[Optional[str]] = mapped_column(Text)
    n_lots: Mapped[Optional[int]] = mapped_column(Integer)
    entry_credit: Mapped[Optional[float]] = mapped_column(Float)
    exit_debit: Mapped[Optional[float]] = mapped_column(Float)
    entry_spot: Mapped[Optional[float]] = mapped_column(Float)
    exit_spot: Mapped[Optional[float]] = mapped_column(Float)
    entry_iv: Mapped[Optional[float]] = mapped_column(Float)
    exit_iv: Mapped[Optional[float]] = mapped_column(Float)
    profit_target: Mapped[Optional[float]] = mapped_column(Float)
    stop_loss: Mapped[Optional[float]] = mapped_column(Float)
    time_stop: Mapped[Optional[str]] = mapped_column(String(30))
    max_loss_pts: Mapped[Optional[float]] = mapped_column(Float)
    entry_date: Mapped[Optional[str]] = mapped_column(String(10))  # ISO date
    realized_pnl: Mapped[Optional[float]] = mapped_column(Float)
    costs: Mapped[Optional[float]] = mapped_column(Float)
    net_pnl: Mapped[Optional[float]] = mapped_column(Float)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(20))
    notes: Mapped[Optional[str]] = mapped_column(Text)

    marks: Mapped[list["PositionMark"]] = relationship(
        "PositionMark", back_populates="position", cascade="all, delete-orphan"
    )


# ---------------------------------------------------------------------------
# position_mark — MTM for each open position at each refresh
# ---------------------------------------------------------------------------
class PositionMark(Base):
    __tablename__ = "position_mark"
    __table_args__ = (
        Index("ix_position_mark_position", "position_id"),
    )

    position_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("position.id", ondelete="CASCADE"), primary_key=True
    )
    snapshot_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts_ist: Mapped[Optional[str]] = mapped_column(String(30))
    mtm: Mapped[Optional[float]] = mapped_column(Float)
    pct_of_target: Mapped[Optional[float]] = mapped_column(Float)
    pct_of_stop: Mapped[Optional[float]] = mapped_column(Float)
    net_delta: Mapped[Optional[float]] = mapped_column(Float)
    net_gamma: Mapped[Optional[float]] = mapped_column(Float)
    net_vega: Mapped[Optional[float]] = mapped_column(Float)
    net_theta: Mapped[Optional[float]] = mapped_column(Float)
    alerts_json: Mapped[Optional[str]] = mapped_column(Text)

    position: Mapped["Position"] = relationship("Position", back_populates="marks")


# ---------------------------------------------------------------------------
# calibration — fitted weekend_weight and solver diagnostics
# ---------------------------------------------------------------------------
class Calibration(Base):
    __tablename__ = "calibration"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts_ist: Mapped[Optional[str]] = mapped_column(String(30))
    weekend_weight: Mapped[Optional[float]] = mapped_column(Float)
    weekend_weight_sse: Mapped[Optional[float]] = mapped_column(Float)
    iv_solver_fail_rate: Mapped[Optional[float]] = mapped_column(Float)
    broker_iv_divergence: Mapped[Optional[float]] = mapped_column(Float)
    n_obs: Mapped[Optional[int]] = mapped_column(Integer)


# ---------------------------------------------------------------------------
# daily_ohlc — Nifty daily OHLC for realized-vol and feature computation
# ---------------------------------------------------------------------------
class DailyOHLC(Base):
    __tablename__ = "daily_ohlc"

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    date: Mapped[str] = mapped_column(String(10), primary_key=True)  # ISO date
    open: Mapped[Optional[float]] = mapped_column(Float)
    high: Mapped[Optional[float]] = mapped_column(Float)
    low: Mapped[Optional[float]] = mapped_column(Float)
    close: Mapped[Optional[float]] = mapped_column(Float)


# ---------------------------------------------------------------------------
# event_calendar — scheduled events with impact weight
# ---------------------------------------------------------------------------
class EventCalendar(Base):
    __tablename__ = "event_calendar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[str] = mapped_column(String(10), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    weight: Mapped[float] = mapped_column(Float, default=0.5)
    notes: Mapped[Optional[str]] = mapped_column(Text)


# ---------------------------------------------------------------------------
# backtest_run — one header row per theoretical backtest run
# ---------------------------------------------------------------------------
class BacktestRun(Base):
    __tablename__ = "backtest_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts_ist: Mapped[Optional[str]] = mapped_column(String(30))
    config_json: Mapped[Optional[str]] = mapped_column(Text)   # JSON of BacktestConfig
    start_date: Mapped[Optional[str]] = mapped_column(String(10))
    end_date: Mapped[Optional[str]] = mapped_column(String(10))
    n_trades: Mapped[Optional[int]] = mapped_column(Integer)
    n_wins: Mapped[Optional[int]] = mapped_column(Integer)
    win_rate: Mapped[Optional[float]] = mapped_column(Float)
    total_pnl_inr: Mapped[Optional[float]] = mapped_column(Float)
    annualized_return_pct: Mapped[Optional[float]] = mapped_column(Float)
    max_drawdown_pct: Mapped[Optional[float]] = mapped_column(Float)
    sharpe_ratio: Mapped[Optional[float]] = mapped_column(Float)
    avg_pnl_pts: Mapped[Optional[float]] = mapped_column(Float)
    best_trade_pts: Mapped[Optional[float]] = mapped_column(Float)
    worst_trade_pts: Mapped[Optional[float]] = mapped_column(Float)

    trades: Mapped[list["BacktestTradeRow"]] = relationship(
        "BacktestTradeRow", back_populates="run", cascade="all, delete-orphan"
    )


# ---------------------------------------------------------------------------
# backtest_trade — one row per simulated trade within a backtest run
# ---------------------------------------------------------------------------
class BacktestTradeRow(Base):
    __tablename__ = "backtest_trade"
    __table_args__ = (Index("ix_backtest_trade_run", "run_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("backtest_run.id", ondelete="CASCADE"), nullable=False
    )
    entry_date: Mapped[Optional[str]] = mapped_column(String(10))
    expiry_date: Mapped[Optional[str]] = mapped_column(String(10))
    spot_entry: Mapped[Optional[float]] = mapped_column(Float)
    spot_exit: Mapped[Optional[float]] = mapped_column(Float)
    vix_entry: Mapped[Optional[float]] = mapped_column(Float)
    K: Mapped[Optional[float]] = mapped_column(Float)
    Ku: Mapped[Optional[float]] = mapped_column(Float)
    Kd: Mapped[Optional[float]] = mapped_column(Float)
    dte_cal: Mapped[Optional[int]] = mapped_column(Integer)
    credit_pts: Mapped[Optional[float]] = mapped_column(Float)
    max_loss_pts: Mapped[Optional[float]] = mapped_column(Float)
    n_lots: Mapped[Optional[int]] = mapped_column(Integer)
    gross_pnl_pts: Mapped[Optional[float]] = mapped_column(Float)
    gross_pnl_inr: Mapped[Optional[float]] = mapped_column(Float)
    cost_inr: Mapped[Optional[float]] = mapped_column(Float)
    net_pnl_inr: Mapped[Optional[float]] = mapped_column(Float)
    cum_pnl_inr: Mapped[Optional[float]] = mapped_column(Float)
    exit_type: Mapped[Optional[str]] = mapped_column(String(20))
    regime: Mapped[Optional[str]] = mapped_column(String(10))
    sigma_source: Mapped[Optional[str]] = mapped_column(String(20))
    strategy_name: Mapped[Optional[str]] = mapped_column(String(30))
    Ksc: Mapped[Optional[float]] = mapped_column(Float)   # short call strike
    Ksp: Mapped[Optional[float]] = mapped_column(Float)   # short put strike

    run: Mapped["BacktestRun"] = relationship("BacktestRun", back_populates="trades")


# ---------------------------------------------------------------------------
# killswitch_state — persisted across restarts (M9; schema seeded now)
# ---------------------------------------------------------------------------
class KillswitchState(Base):
    __tablename__ = "killswitch_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[Optional[str]] = mapped_column(String(100))
    triggered_ist: Mapped[Optional[str]] = mapped_column(String(30))
    reset_ist: Mapped[Optional[str]] = mapped_column(String(30))


# ===========================================================================
# Historical (Tier B-daily / Tier D) tables — H1 history ingest.
#
# Additive only: these tables are written by scripts/ingest_history.py and
# read by scripts/history_report.py and GET /api/history/coverage.  Nothing in
# the live intraday pipeline reads them, so an EOD bhavcopy row can never
# become a "latest" chain snapshot.  Dates are ISO strings like the rest of
# the schema.
# ===========================================================================

class FoBhavcopyRow(Base):
    """One NSE F&O bhavcopy row for a NIFTY index option on one trade date.

    Units (normalised across the two NSE formats):
      volume        number of contracts traded   (legacy CONTRACTS, UDiFF TtlTradgVol)
      traded_value  notional turnover in rupees  (legacy VAL_INLAKH × 1e5, UDiFF TtlTrfVal)
      oi, oi_change open interest in units       (legacy OPEN_INT/CHG_IN_OI, UDiFF OpnIntrst/ChngInOpnIntrst)
    Prices are stored exactly as published.  On a day with volume 0 NSE still
    prints a carried-forward close and a theoretical settle; those are NOT
    trade prices, so `traded` is False and readers must not use them as marks.
    """
    __tablename__ = "fo_bhavcopy_row"
    __table_args__ = (
        UniqueConstraint("trade_date", "symbol", "expiry", "strike", "opt_type",
                         name="uq_fo_bhavcopy_contract_day"),
        Index("ix_fo_bhavcopy_contract", "symbol", "expiry", "strike", "opt_type", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_date: Mapped[str] = mapped_column(String(10), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    instrument: Mapped[str] = mapped_column(String(10), nullable=False)   # OPTIDX
    expiry: Mapped[str] = mapped_column(String(10), nullable=False)
    strike: Mapped[float] = mapped_column(Float, nullable=False)
    opt_type: Mapped[str] = mapped_column(String(2), nullable=False)      # CE|PE
    open: Mapped[Optional[float]] = mapped_column(Float)
    high: Mapped[Optional[float]] = mapped_column(Float)
    low: Mapped[Optional[float]] = mapped_column(Float)
    close: Mapped[Optional[float]] = mapped_column(Float)
    settle: Mapped[Optional[float]] = mapped_column(Float)
    prev_close: Mapped[Optional[float]] = mapped_column(Float)            # UDiFF only
    volume: Mapped[Optional[int]] = mapped_column(BigInteger)
    traded_value: Mapped[Optional[float]] = mapped_column(Float)
    oi: Mapped[Optional[int]] = mapped_column(BigInteger)
    oi_change: Mapped[Optional[int]] = mapped_column(BigInteger)
    underlying_price: Mapped[Optional[float]] = mapped_column(Float)      # UDiFF only
    n_trades: Mapped[Optional[int]] = mapped_column(BigInteger)           # UDiFF only
    lot_size: Mapped[Optional[int]] = mapped_column(Integer)              # UDiFF only
    traded: Mapped[bool] = mapped_column(Boolean, nullable=False)         # volume > 0
    source_format: Mapped[str] = mapped_column(String(10), nullable=False)  # legacy|udiff
    source_file: Mapped[str] = mapped_column(String(200), nullable=False)
    ingested_at: Mapped[str] = mapped_column(String(30), nullable=False)


class BhavcopyFileLog(Base):
    """One row per (trade_date, format) fetch attempt — makes ingest resumable."""
    __tablename__ = "bhavcopy_file_log"
    __table_args__ = (
        UniqueConstraint("trade_date", "format", name="uq_bhavcopy_file_log"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_date: Mapped[str] = mapped_column(String(10), nullable=False)
    format: Mapped[str] = mapped_column(String(10), nullable=False)       # legacy|udiff
    url: Mapped[Optional[str]] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), nullable=False)       # ok|holiday_or_missing|error
    http_status: Mapped[Optional[int]] = mapped_column(Integer)
    rows_kept: Mapped[Optional[int]] = mapped_column(Integer)
    sha256: Mapped[Optional[str]] = mapped_column(String(64))
    detail: Mapped[Optional[str]] = mapped_column(Text)
    fetched_at: Mapped[str] = mapped_column(String(30), nullable=False)


class IndiaVixDaily(Base):
    """India VIX daily bar.  A 30-day implied-vol index: an IV proxy for
    regime/filter research (Tier D), not the IV of any 14-DTE contract."""
    __tablename__ = "india_vix_daily"
    __table_args__ = (UniqueConstraint("date", name="uq_india_vix_daily_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[str] = mapped_column(String(10), nullable=False)
    open: Mapped[Optional[float]] = mapped_column(Float)
    high: Mapped[Optional[float]] = mapped_column(Float)
    low: Mapped[Optional[float]] = mapped_column(Float)
    close: Mapped[Optional[float]] = mapped_column(Float)
    prev_close: Mapped[Optional[float]] = mapped_column(Float)            # null when the source omits it
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    ingested_at: Mapped[str] = mapped_column(String(30), nullable=False)


# The only tables the history ingest may create (Base.metadata.create_all(tables=...)).
HISTORY_TABLES = (FoBhavcopyRow.__table__, BhavcopyFileLog.__table__, IndiaVixDaily.__table__)
