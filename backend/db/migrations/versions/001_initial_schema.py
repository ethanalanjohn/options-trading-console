"""Initial schema — all M1 tables.

Revision ID: 001
Revises:
Create Date: 2026-07-27
"""
from __future__ import annotations
from alembic import op
import sqlalchemy as sa

revision: str = "001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "chain_snapshot",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("ts_utc", sa.String(30), nullable=False),
        sa.Column("ts_ist", sa.String(30), nullable=False),
        sa.Column("symbol", sa.String(20), nullable=False),
        sa.Column("expiry", sa.String(20), nullable=False),
        sa.Column("spot", sa.Float),
        sa.Column("forward", sa.Float),
        sa.Column("india_vix", sa.Float),
        sa.Column("r", sa.Float),
        sa.Column("dte_cal", sa.Float),
        sa.Column("dte_eff", sa.Float),
        sa.Column("weekend_weight", sa.Float),
        sa.Column("source", sa.String(30)),
        sa.Column("status", sa.String(20)),
        sa.Column("latency_ms", sa.Integer),
        sa.UniqueConstraint("symbol", "expiry", "ts_utc", name="uq_snapshot"),
    )
    op.create_index("ix_snapshot_symbol_expiry_ts", "chain_snapshot",
                    ["symbol", "expiry", "ts_utc"])

    op.create_table(
        "chain_row",
        sa.Column("snapshot_id", sa.Integer,
                  sa.ForeignKey("chain_snapshot.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("strike", sa.Float, primary_key=True),
        sa.Column("opt_type", sa.String(2), primary_key=True),
        sa.Column("bid", sa.Float), sa.Column("ask", sa.Float),
        sa.Column("mid", sa.Float), sa.Column("ltp", sa.Float),
        sa.Column("bid_qty", sa.Integer), sa.Column("ask_qty", sa.Integer),
        sa.Column("oi", sa.BigInteger), sa.Column("prev_oi", sa.BigInteger),
        sa.Column("volume", sa.BigInteger),
        sa.Column("iv_broker", sa.Float), sa.Column("iv_own", sa.Float),
        sa.Column("iv_smile", sa.Float),
        sa.Column("delta", sa.Float), sa.Column("gamma", sa.Float),
        sa.Column("vega", sa.Float), sa.Column("theta", sa.Float),
        sa.Column("liquid", sa.Boolean),
    )
    op.create_index("ix_chain_row_snapshot", "chain_row", ["snapshot_id"])

    op.create_table(
        "feature_snapshot",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("snapshot_id", sa.Integer,
                  sa.ForeignKey("chain_snapshot.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("iv_atm", sa.Float), sa.Column("iv_rank", sa.Float),
        sa.Column("iv_percentile", sa.Float), sa.Column("rv_20", sa.Float),
        sa.Column("vrp", sa.Float), sa.Column("vrp_z", sa.Float),
        sa.Column("ts_slope", sa.Float), sa.Column("rr_25", sa.Float),
        sa.Column("bf_25", sa.Float), sa.Column("rr_25_z", sa.Float),
        sa.Column("ema_align", sa.Integer), sa.Column("adx_14", sa.Float),
        sa.Column("eff_ratio", sa.Float), sa.Column("range_score", sa.Float),
        sa.Column("ret_z_20", sa.Float), sa.Column("trend", sa.Float),
        sa.Column("em", sa.Float), sa.Column("em_straddle", sa.Float),
        sa.Column("em_model", sa.Float),
        sa.Column("oi_call_wall", sa.Float), sa.Column("oi_put_wall", sa.Float),
        sa.Column("pcr_oi", sa.Float), sa.Column("pin_score", sa.Float),
        sa.Column("event_flag", sa.Float),
        sa.Column("regime", sa.String(20)), sa.Column("regime_confidence", sa.Float),
    )

    op.create_table(
        "recommendation",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("feature_snapshot_id", sa.Integer,
                  sa.ForeignKey("feature_snapshot.id", ondelete="SET NULL")),
        sa.Column("ts_ist", sa.String(30)),
        sa.Column("strategy", sa.String(50)), sa.Column("rank", sa.Integer),
        sa.Column("score", sa.Float),
        sa.Column("legs_json", sa.Text),
        sa.Column("net_credit", sa.Float), sa.Column("max_profit", sa.Float),
        sa.Column("max_loss", sa.Float),
        sa.Column("be_lower", sa.Float), sa.Column("be_upper", sa.Float),
        sa.Column("pop_rn", sa.Float), sa.Column("pop_rv", sa.Float),
        sa.Column("pop_emp", sa.Float), sa.Column("edge_gap", sa.Float),
        sa.Column("ev_rn", sa.Float), sa.Column("ev_rv", sa.Float),
        sa.Column("ev_emp", sa.Float), sa.Column("cvar_5", sa.Float),
        sa.Column("net_delta", sa.Float), sa.Column("net_gamma", sa.Float),
        sa.Column("net_vega", sa.Float), sa.Column("net_theta", sa.Float),
        sa.Column("margin", sa.Float), sa.Column("cost_estimate", sa.Float),
        sa.Column("slippage_estimate", sa.Float), sa.Column("n_lots", sa.Integer),
        sa.Column("entry_window", sa.String(20)),
        sa.Column("profit_target", sa.Float), sa.Column("stop_loss", sa.Float),
        sa.Column("time_stop", sa.String(30)),
        sa.Column("gates_passed", sa.Text), sa.Column("gates_failed", sa.Text),
        sa.Column("taken", sa.Integer, default=0),
    )

    op.create_table(
        "position",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("recommendation_id", sa.Integer),
        sa.Column("strategy", sa.String(50)), sa.Column("symbol", sa.String(20)),
        sa.Column("expiry", sa.String(20)), sa.Column("status", sa.String(20)),
        sa.Column("opened_ist", sa.String(30)), sa.Column("closed_ist", sa.String(30)),
        sa.Column("entry_snapshot_id", sa.Integer),
        sa.Column("exit_snapshot_id", sa.Integer),
        sa.Column("legs_json", sa.Text), sa.Column("n_lots", sa.Integer),
        sa.Column("entry_credit", sa.Float), sa.Column("exit_debit", sa.Float),
        sa.Column("entry_spot", sa.Float), sa.Column("exit_spot", sa.Float),
        sa.Column("entry_iv", sa.Float), sa.Column("exit_iv", sa.Float),
        sa.Column("profit_target", sa.Float), sa.Column("stop_loss", sa.Float),
        sa.Column("time_stop", sa.String(30)),
        sa.Column("realized_pnl", sa.Float), sa.Column("costs", sa.Float),
        sa.Column("net_pnl", sa.Float), sa.Column("exit_reason", sa.String(20)),
        sa.Column("notes", sa.Text),
    )

    op.create_table(
        "position_mark",
        sa.Column("position_id", sa.Integer,
                  sa.ForeignKey("position.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("snapshot_id", sa.Integer, primary_key=True),
        sa.Column("ts_ist", sa.String(30)),
        sa.Column("mtm", sa.Float), sa.Column("pct_of_target", sa.Float),
        sa.Column("pct_of_stop", sa.Float),
        sa.Column("net_delta", sa.Float), sa.Column("net_gamma", sa.Float),
        sa.Column("net_vega", sa.Float), sa.Column("net_theta", sa.Float),
        sa.Column("alerts_json", sa.Text),
    )
    op.create_index("ix_position_mark_position", "position_mark", ["position_id"])

    op.create_table(
        "calibration",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("ts_ist", sa.String(30)),
        sa.Column("weekend_weight", sa.Float),
        sa.Column("weekend_weight_sse", sa.Float),
        sa.Column("iv_solver_fail_rate", sa.Float),
        sa.Column("broker_iv_divergence", sa.Float),
        sa.Column("n_obs", sa.Integer),
    )

    op.create_table(
        "daily_ohlc",
        sa.Column("symbol", sa.String(20), primary_key=True),
        sa.Column("date", sa.String(10), primary_key=True),
        sa.Column("open", sa.Float), sa.Column("high", sa.Float),
        sa.Column("low", sa.Float), sa.Column("close", sa.Float),
    )

    op.create_table(
        "event_calendar",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("date", sa.String(10), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("weight", sa.Float, default=0.5),
        sa.Column("notes", sa.Text),
    )

    op.create_table(
        "killswitch_state",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("active", sa.Boolean, default=False),
        sa.Column("reason", sa.String(100)),
        sa.Column("triggered_ist", sa.String(30)),
        sa.Column("reset_ist", sa.String(30)),
    )


def downgrade() -> None:
    for t in [
        "killswitch_state", "event_calendar", "daily_ohlc", "calibration",
        "position_mark", "position", "recommendation", "feature_snapshot",
        "chain_row", "chain_snapshot",
    ]:
        op.drop_table(t)
