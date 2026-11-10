"""
api/routes/positions.py — position tracking CRUD.

POST   /api/positions              — open (track) a new position
GET    /api/positions              — list positions (?status=open|paper|closed)
GET    /api/positions/{id}         — position detail + latest mark
PATCH  /api/positions/{id}         — update notes / mark as closed
GET    /api/positions/{id}/marks   — full MTM time series
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Optional

import pytz
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.quant.definitions import pop_lognormal, to_vol_points
from backend.db.session import get_db
from backend.db.models import (
    Position,
    PositionMark,
    ChainSnapshot as SnapModel,
    ChainRow,
    FeatureSnapshot,
)
from backend.settings import get_settings
from backend.quant.playbook import _target_frac, _loss_multiple, mark_position
from backend.quant import pricing
from backend.quant import contracts
from backend.quant.contracts import ContractSpecError

router = APIRouter()
log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


# ── request / response schemas ─────────────────────────────────────────────────

class LegIn(BaseModel):
    strike: float
    opt_type: str       # CE | PE
    direction: str      # buy | sell
    entry_price: float


class OpenPositionRequest(BaseModel):
    snapshot_id: int
    strategy_name: str
    n_lots: int
    entry_credit: float     # net pts collected
    max_loss: float         # pts (positive number)
    entry_dte: float        # calendar DTE at entry
    legs: list[LegIn]
    notes: Optional[str] = None


class ManualPositionRequest(BaseModel):
    """Log a trade that has already been placed in your broker."""
    strategy_name: str                      # iron_fly | iron_condor | …
    expiry_date:   str                      # ISO date, e.g. "2026-07-29"
    n_lots:        int
    entry_credit:  float                    # net pts received
    max_loss_pts:  float                    # per-lot capped max loss in pts
    entry_spot:    float = 0.0
    entry_date:    Optional[str] = None     # ISO date; defaults to today
    entry_iv:      Optional[float] = None   # India VIX (%) at entry
    symbol:        str  = "NIFTY"
    notes:         Optional[str] = None
    legs: list[LegIn] = []                  # leg detail — needed for marking


class PatchPositionRequest(BaseModel):
    notes: Optional[str] = None
    status: Optional[str] = None          # "closed" to manually close
    closed_ist: Optional[str] = None
    exit_debit: Optional[float] = None    # cost to close in pts
    exit_spot: Optional[float] = None
    exit_reason: Optional[str] = None
    realized_pnl: Optional[float] = None
    costs: Optional[float] = None
    net_pnl: Optional[float] = None
    entry_credit: Optional[float] = None  # correct fills after entry


# ── helpers ────────────────────────────────────────────────────────────────────

def _today_ist() -> dt.date:
    return dt.datetime.now(IST).date()


def _is_expired(expiry: Optional[str], now: Optional[dt.datetime] = None,
                symbol: Optional[str] = None) -> bool:
    """True once the contract has settled: after [contracts].settlement_time
    IST on the expiry date (15:30 for NIFTY)."""
    try:
        exp = dt.date.fromisoformat(str(expiry))
    except (TypeError, ValueError):
        return False
    now = now or dt.datetime.now(IST)
    settle = contracts.settlement_time_for(symbol)
    return exp < now.date() or (exp == now.date() and now.time() > settle)


def _lot_size_of(pos: Position, cfg=None) -> int:
    """The lot size that applied to this position: its symbol's spec as of
    its entry date (ContractSpecError when config.toml has no record)."""
    as_of = pos.entry_date or (pos.opened_ist or "")[:10] or None
    return contracts.lot_size_for(pos.symbol, as_of or None, cfg)


def _legs_of(pos: Position) -> list[dict]:
    try:
        legs = json.loads(pos.legs_json) if pos.legs_json else []
        return legs if isinstance(legs, list) else []
    except (TypeError, ValueError):
        return []


def _intrinsic_value(legs: list[dict], spot: float) -> float:
    """Cost to close a structure at expiry (pts): short intrinsic − long intrinsic."""
    total = 0.0
    for leg in legs:
        k = float(leg["strike"])
        intr = max(spot - k, 0.0) if str(leg["opt_type"]).upper() == "CE" else max(k - spot, 0.0)
        total += intr if str(leg.get("direction", "")).lower() == "sell" else -intr
    return total


def _position_to_dict(pos: Position) -> dict:
    return {
        "expired":       pos.status != "closed" and _is_expired(pos.expiry, symbol=pos.symbol),
        "has_legs":      bool(_legs_of(pos)),
        "id":            pos.id,
        "strategy":      pos.strategy,
        "strategy_name": pos.strategy,
        "symbol":        pos.symbol,
        "expiry":        pos.expiry,
        "status":        pos.status,
        "entry_date":    pos.entry_date,
        "opened_ist":    pos.opened_ist,
        "closed_ist":    pos.closed_ist,
        "n_lots":        pos.n_lots,
        "entry_credit":  pos.entry_credit,
        "max_loss_pts":  pos.max_loss_pts,
        "entry_spot":    pos.entry_spot,
        "exit_debit":    pos.exit_debit,
        "realized_pnl":  pos.realized_pnl,
        "costs":         pos.costs,
        "net_pnl":       pos.net_pnl,
        "profit_target": pos.profit_target,
        "stop_loss":     pos.stop_loss,
        "time_stop":     pos.time_stop,
        "exit_reason":   pos.exit_reason,
        "notes":         pos.notes,
    }


def _mark_to_dict(mark: PositionMark) -> dict:
    return {
        "snapshot_id":  mark.snapshot_id,
        "ts_ist":       mark.ts_ist,
        "mtm":          mark.mtm,
        "pct_of_target": mark.pct_of_target,
        "pct_of_stop":  mark.pct_of_stop,
        "net_delta":    mark.net_delta,
        "net_gamma":    mark.net_gamma,
        "net_vega":     mark.net_vega,
        "net_theta":    mark.net_theta,
        "alerts":       json.loads(mark.alerts_json) if mark.alerts_json else [],
    }


# ── routes ─────────────────────────────────────────────────────────────────────

@router.post("/positions", status_code=201)
def open_position(
    req: OpenPositionRequest,
    db: Session = Depends(get_db),
):
    """
    Open (track) a new position.

    Computes profit_target and stop_loss thresholds from config.
    Sets status='paper' when paper_mode=true (default), 'open' otherwise.
    Does NOT place any orders.
    """
    if req.n_lots < 1:
        raise HTTPException(status_code=400, detail="n_lots must be ≥ 1")

    snap = db.get(SnapModel, req.snapshot_id)
    if snap is None:
        raise HTTPException(
            status_code=404,
            detail=f"Snapshot {req.snapshot_id} not found",
        )

    cfg   = get_settings()
    exits = cfg.exits

    tf = _target_frac(req.strategy_name, exits)
    lm = _loss_multiple(req.strategy_name, exits)

    # profit_target stored as the current_value threshold (pts)
    profit_target_pts = req.entry_credit * (1.0 - tf)
    # stop_loss stored as the loss pts trigger
    stop_loss_pts = req.entry_credit * lm
    time_stop = f"{exits.time_stop_hour:02d}:{exits.time_stop_minute:02d}"

    now_ist = dt.datetime.now(IST).isoformat()
    status  = "paper" if cfg.ui.paper_mode else "open"

    legs_json = json.dumps([leg.model_dump() for leg in req.legs])

    pos = Position(
        strategy=req.strategy_name,
        symbol=snap.symbol,
        expiry=snap.expiry,
        status=status,
        opened_ist=now_ist,
        entry_snapshot_id=req.snapshot_id,
        legs_json=legs_json,
        n_lots=req.n_lots,
        entry_credit=req.entry_credit,
        entry_spot=snap.spot,
        entry_iv=snap.india_vix,
        profit_target=profit_target_pts,
        stop_loss=stop_loss_pts,
        time_stop=time_stop,
        notes=req.notes,
    )
    db.add(pos)
    db.commit()
    db.refresh(pos)

    return {
        "id":                pos.id,
        "status":            pos.status,
        "strategy":          pos.strategy,
        "symbol":            pos.symbol,
        "expiry":            pos.expiry,
        "n_lots":            pos.n_lots,
        "entry_credit":      pos.entry_credit,
        "profit_target_pts": profit_target_pts,
        "stop_loss_pts":     stop_loss_pts,
        "time_stop":         time_stop,
        "opened_ist":        pos.opened_ist,
        "paper_mode":        cfg.ui.paper_mode,
    }


@router.post("/positions/manual", status_code=201)
def open_position_manual(
    req: ManualPositionRequest,
    db: Session = Depends(get_db),
):
    """
    Log a trade you have already placed in your broker.

    Does not require a live chain snapshot — all fields are provided directly.
    Computes profit_target and stop_loss thresholds from config.
    """
    if req.n_lots < 1:
        raise HTTPException(status_code=400, detail="n_lots must be ≥ 1")
    if req.entry_credit <= 0:
        raise HTTPException(status_code=400, detail="entry_credit must be > 0")
    if req.max_loss_pts <= 0:
        raise HTTPException(status_code=400, detail="max_loss_pts must be > 0")

    cfg   = get_settings()
    exits = cfg.exits

    tf = _target_frac(req.strategy_name, exits)
    lm = _loss_multiple(req.strategy_name, exits)

    profit_target_pts = req.entry_credit * (1.0 - tf)
    stop_loss_pts     = req.entry_credit * lm
    time_stop         = f"{exits.time_stop_hour:02d}:{exits.time_stop_minute:02d}"

    try:
        expiry_d = dt.date.fromisoformat(req.expiry_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="expiry_date must be an ISO date (YYYY-MM-DD)")
    for leg in req.legs:
        if leg.opt_type.upper() not in ("CE", "PE") or leg.direction.lower() not in ("buy", "sell"):
            raise HTTPException(status_code=400, detail="each leg needs opt_type CE|PE and direction buy|sell")

    now_ist    = dt.datetime.now(IST).isoformat()
    entry_date = req.entry_date or _today_ist().isoformat()
    try:
        if dt.date.fromisoformat(entry_date) > expiry_d:
            raise HTTPException(status_code=400, detail="entry_date is after expiry_date")
    except ValueError:
        raise HTTPException(status_code=400, detail="entry_date must be an ISO date (YYYY-MM-DD)")
    status     = "paper" if cfg.ui.paper_mode else "open"
    # The lot size this trade carries is the one in force on its entry date;
    # refuse the row rather than journal it against an unknown contract.
    try:
        lot_size = contracts.lot_size_for(req.symbol, entry_date, cfg)
    except ContractSpecError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    legs_json = json.dumps([
        {**leg.model_dump(), "opt_type": leg.opt_type.upper(), "direction": leg.direction.lower()}
        for leg in req.legs
    ]) if req.legs else None

    pos = Position(
        strategy=req.strategy_name,
        symbol=req.symbol,
        expiry=req.expiry_date,
        status=status,
        entry_date=entry_date,
        opened_ist=now_ist,
        legs_json=legs_json,
        n_lots=req.n_lots,
        entry_credit=req.entry_credit,
        max_loss_pts=req.max_loss_pts,
        entry_spot=req.entry_spot or None,
        entry_iv=req.entry_iv,
        profit_target=profit_target_pts,
        stop_loss=stop_loss_pts,
        time_stop=time_stop,
        notes=req.notes,
    )
    db.add(pos)
    db.commit()
    db.refresh(pos)

    capital_at_risk = req.max_loss_pts * req.n_lots * lot_size
    log.info(
        "Manual position logged: %s %s %d lots cr=%.1f ml=%.1f cap_risk=%.0f",
        req.strategy_name, req.expiry_date, req.n_lots,
        req.entry_credit, req.max_loss_pts, capital_at_risk,
    )
    return {
        "id":                  pos.id,
        "status":              pos.status,
        "strategy":            pos.strategy,
        "symbol":              pos.symbol,
        "expiry":              pos.expiry,
        "entry_date":          pos.entry_date,
        "n_lots":              pos.n_lots,
        "entry_credit":        pos.entry_credit,
        "max_loss_pts":        pos.max_loss_pts,
        "capital_at_risk_inr": capital_at_risk,
        "profit_target_pts":   profit_target_pts,
        "stop_loss_pts":       stop_loss_pts,
        "time_stop":           time_stop,
        "opened_ist":          pos.opened_ist,
        "paper_mode":          cfg.ui.paper_mode,
    }


@router.get("/positions")
def list_positions(
    status: Optional[str] = Query(None),
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    """Return all tracked positions, optionally filtered by status."""
    q = db.query(Position).filter(Position.symbol == symbol)
    if status:
        q = q.filter(Position.status == status)
    positions = q.order_by(Position.id.desc()).all()
    return [_position_to_dict(p) for p in positions]


@router.get("/positions/{position_id}")
def get_position(position_id: int, db: Session = Depends(get_db)):
    """Return position detail including the latest MTM mark."""
    pos = db.get(Position, position_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")

    d = _position_to_dict(pos)

    latest_mark = (
        db.query(PositionMark)
        .filter(PositionMark.position_id == position_id)
        .order_by(PositionMark.snapshot_id.desc())
        .first()
    )
    d["latest_mark"] = _mark_to_dict(latest_mark) if latest_mark else None
    return d


@router.patch("/positions/{position_id}")
def patch_position(
    position_id: int,
    req: PatchPositionRequest,
    db: Session = Depends(get_db),
):
    """Update notes, status, or close-out fields for a position."""
    pos = db.get(Position, position_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")

    if req.entry_credit is not None:
        pos.entry_credit = req.entry_credit
    if req.notes is not None:
        pos.notes = req.notes
    if req.status is not None:
        pos.status = req.status
    if req.closed_ist is not None:
        pos.closed_ist = req.closed_ist
    if req.exit_debit is not None:
        pos.exit_debit = req.exit_debit
    if req.exit_spot is not None:
        pos.exit_spot = req.exit_spot
    if req.exit_reason is not None:
        pos.exit_reason = req.exit_reason
    if req.realized_pnl is not None:
        pos.realized_pnl = req.realized_pnl
    if req.costs is not None:
        pos.costs = req.costs
    if req.net_pnl is not None:
        pos.net_pnl = req.net_pnl

    db.commit()
    return _position_to_dict(pos)


@router.get("/positions/{position_id}/marks")
def get_marks(position_id: int, db: Session = Depends(get_db)):
    """Return the full MTM mark history for a position (chronological)."""
    pos = db.get(Position, position_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")

    marks = (
        db.query(PositionMark)
        .filter(PositionMark.position_id == position_id)
        .order_by(PositionMark.snapshot_id.asc())
        .all()
    )
    return [_mark_to_dict(m) for m in marks]


# ── helpers for /live ──────────────────────────────────────────────────────────

# Model fallback for /live: Black-76 (quant/pricing) on the carry forward
# S·e^{(r−q)T} at a flat σ = India VIX, T on the calendar ACT/365 clock the
# VIX is quoted on.  Returns the cost to close (+ = value left in the shorts).
_T_CONVENTION = pricing.T_CALENDAR


def _model_value_legs(legs: list[dict], spot: float, T: float, r: float, q: float,
                      sigma: float) -> float:
    """Model value of the position's ACTUAL legs (any structure)."""
    if T <= 0 or sigma <= 0:
        return max(0.0, _intrinsic_value(legs, spot))
    F = pricing.carry_forward(spot, T, r, q)
    return pricing.price_legs(legs, F=F, T=T, r=r, sigma=sigma,
                              t_convention=_T_CONVENTION).net_premium


def _bs_iron_fly_value(spot, K, Ku, Kd, T, r, q, sigma) -> float:
    """Model value of an iron fly reconstructed from (K, Ku, Kd) — only for
    positions that carry no legs_json."""
    legs = [
        {"strike": K,  "opt_type": "CE", "direction": "sell"},
        {"strike": K,  "opt_type": "PE", "direction": "sell"},
        {"strike": Ku, "opt_type": "CE", "direction": "buy"},
        {"strike": Kd, "opt_type": "PE", "direction": "buy"},
    ]
    return _model_value_legs(legs, spot, T, r, q, sigma)


def _live_pricing_meta(mark_source: str, data_ts, current_vix, current_dte, r,
                       greeks_as_of) -> dict:
    """The `pricing` block of /positions/{id}/live."""
    if mark_source == "chain":
        meta = pricing.pricing_meta(as_of=data_ts, iv_source="chain quote mids (no model)",
                                    t_convention=pricing.T_TRADING_WEIGHTED, r=r)
        meta["model"] = "chain_mid"
    elif mark_source.startswith("bs_estimate"):
        meta = pricing.pricing_meta(
            as_of=data_ts, iv_source=f"india_vix flat ({current_vix:.2f}%)",
            t_convention=_T_CONVENTION, forward_source="carry",
            T_years=max(0.0, float(current_dte or 0) / pricing.days_per_year(_T_CONVENTION)), r=r,
        )
    else:
        meta = pricing.pricing_meta(as_of=data_ts, iv_source="none (intrinsic at settlement)",
                                    t_convention=_T_CONVENTION, T_years=0.0, r=r)
        meta["model"] = "intrinsic"
    meta["greeks_source"] = "position_mark (chain greeks × n_lots × lot_size)"
    meta["greeks_as_of"] = greeks_as_of
    return meta


def _reconstruct_wings(entry_credit: float, max_loss_pts: float, atm: float):
    wing_width = entry_credit + max_loss_pts
    return atm + wing_width, atm - wing_width


def _compute_pop(spot: float, be_lower: float, be_upper: float,
                 dte_rem: float, vix_pct: float) -> Optional[float]:
    """Probability of expiring within [be_lower, be_upper].

    The formula lives in quant/definitions.py (`pop`): zero-drift lognormal,
    σ = India VIX, T = calendar days / 365.  Rounded to 3 dp for display.
    """
    p = pop_lognormal(spot, be_lower, be_upper, dte_rem, vix_pct)
    return None if p is None else round(p, 3)


def _gamma_level(dte_rem: float, spot: Optional[float],
                 be_lower: Optional[float], be_upper: Optional[float]) -> tuple[str, float]:
    """
    Returns (label, 0-1 score).  Gamma risk grows near expiry AND near a breakeven.
    """
    if dte_rem is None:
        return ("Unknown", 0.0)
    if   dte_rem <= 1:  base = 1.00
    elif dte_rem <= 3:  base = 0.80
    elif dte_rem <= 7:  base = 0.55
    elif dte_rem <= 14: base = 0.30
    else:               base = 0.10

    if spot and be_lower and be_upper:
        half_range = (be_upper - be_lower) / 2.0
        dist_to_be = min(abs(spot - be_lower), abs(spot - be_upper))
        if half_range > 0:
            prox = max(0.0, 1.0 - dist_to_be / half_range)
            base = min(1.0, base + prox * 0.30)

    if   base >= 0.80: label = "CRITICAL"
    elif base >= 0.55: label = "HIGH"
    elif base >= 0.30: label = "MEDIUM"
    else:              label = "LOW"
    return (label, base)


# Regime risk contribution table (0-1 additive to risk_score)
_REGIME_RISK: dict[str, float] = {
    "R5": 0.22, "R6": 0.14, "R4": 0.11, "R3": 0.06,
    "R7": 0.0,  "R2": -0.02, "R1": -0.06, "R8": -0.04,
}
_REGIME_DESC = {
    "R5": "Vol spike regime — crash risk elevated",
    "R6": "Event window — binary risk, hold cautiously",
    "R4": "Strong trend — directional risk to fly",
    "R3": "Vol expanding — straddle cost rising",
    "R1": "Sweet-spot regime — calm, rich vol tailwind",
    "R8": "Recovery regime — vol falling, theta working",
    "R2": "Cheap vol — edge thinner but range-bound",
    "R7": "Ambiguous regime — no clear edge or risk",
}


def _recommendation(
    pct_captured: float,
    pct_of_stop: float,
    dte_rem: float,
    alerts: list,
    regime: Optional[str],
    *,
    spot: Optional[float] = None,
    be_lower: Optional[float] = None,
    be_upper: Optional[float] = None,
    entry_iv: Optional[float] = None,   # VIX % at entry
    current_iv: Optional[float] = None, # VIX % now
    vrp_pts: Optional[float] = None,    # current VRP in vol points
    pop: Optional[float] = None,
) -> dict:
    """
    Compute a risk-scored EXIT / WATCH / HOLD signal with contributing factors.

    risk_score (0-100):  0-30 = HOLD, 31-55 = WATCH, 56+ = EXIT
    Each factor is returned so the UI can show why the signal fired.
    """
    alert_rules = {a.get("rule", "") for a in (alerts or [])}
    factors: list[dict] = []

    def _add(name: str, desc: str, impact: str, color: str) -> None:
        factors.append({"name": name, "desc": desc, "impact": impact, "color": color})

    def _out(signal, color, reason, risk_score=None):
        return {
            "signal":      signal,
            "color":       color,
            "reason":      reason,
            "factors":     factors,
            "pop":         pop,
            "risk_score":  round(risk_score, 1) if risk_score is not None else None,
        }

    # ── Hard exits (override everything) ─────────────────────────────────────
    if "stop_loss" in alert_rules or pct_of_stop >= 1.0:
        _add("Stop hit", f"Loss = {pct_of_stop*100:.0f}% of max-loss", "CRIT", "red")
        return _out("EXIT", "red",
                    f"Stop-loss triggered — loss is {pct_of_stop*100:.0f}% of max. Close to protect capital.", 100)

    if dte_rem is not None and dte_rem <= 1:
        _add("Expiry today", "Pin risk and extreme gamma", "CRIT", "red")
        return _out("EXIT", "red",
                    f"Expiry in {dte_rem:.0f} day — pin risk extreme. Close or roll immediately.", 95)

    if "profit_target" in alert_rules or pct_captured >= 0.75:
        _add("Target reached", f"{pct_captured*100:.0f}% of credit captured", "POSITIVE", "green")
        return _out("EXIT", "green",
                    f"Profit target reached — {pct_captured*100:.0f}% of credit captured. Lock in the gain.", 0)

    # ── Gamma/DTE risk ────────────────────────────────────────────────────────
    gamma_label, gamma_score = _gamma_level(dte_rem, spot, be_lower, be_upper)

    # Near-expiry with reasonable profit → take it
    if dte_rem is not None and dte_rem <= 5 and pct_captured >= 0.55:
        _add("Expiry + profit", f"{pct_captured*100:.0f}% captured, {dte_rem:.0f}d left", "POSITIVE", "green")
        return _out("EXIT", "green",
                    f"{pct_captured*100:.0f}% profit with only {dte_rem:.0f}d remaining — close to eliminate gamma risk.", 5)
    if dte_rem is not None and dte_rem <= 7 and pct_captured >= 0.50:
        _add("Expiry + profit", f"{pct_captured*100:.0f}% captured, {dte_rem:.0f}d left", "POSITIVE", "green")
        return _out("EXIT", "green",
                    f"Strong profit ({pct_captured*100:.0f}%) with {dte_rem:.0f}d left — gamma risk rising, take the gain.", 10)

    # ── Risk factor scoring ───────────────────────────────────────────────────
    risk = 0.0

    # 1. Stop proximity (0–45 pts)
    risk += pct_of_stop * 45
    if pct_of_stop >= 0.70:
        _add("High stop usage", f"{pct_of_stop*100:.0f}% of max-loss used", "HIGH", "red")
    elif pct_of_stop >= 0.35:
        _add("Stop proximity", f"{pct_of_stop*100:.0f}% of max-loss used", "MED", "orange")
    elif pct_of_stop > 0.05:
        _add("Minor loss", f"{pct_of_stop*100:.0f}% of max-loss", "LOW", "yellow")

    # 2. Gamma pressure (0–30 pts)
    gamma_pts = gamma_score * 30
    risk += gamma_pts
    gamma_color = {"CRITICAL": "red", "HIGH": "orange", "MEDIUM": "yellow", "LOW": "green"}.get(gamma_label, "muted")
    if gamma_label in ("CRITICAL", "HIGH"):
        _add(f"Gamma {gamma_label}", f"{dte_rem:.0f}d to expiry{'— near breakeven' if gamma_score > 0.65 else ''}", "HIGH", gamma_color)
    elif gamma_label == "MEDIUM":
        _add("Gamma MEDIUM", f"{dte_rem:.0f}d remaining — fluctuations amplified", "MED", gamma_color)
    else:
        _add("Gamma LOW", f"{dte_rem:.0f}d remaining — small moves expected", "POSITIVE", "green")

    # 3. Regime (−6 to +22 pts)
    rr = _REGIME_RISK.get(regime or "R7", 0.0)
    risk += rr * 100
    rdesc = _REGIME_DESC.get(regime or "R7", "")
    rcolor = "red" if rr > 0.12 else "orange" if rr > 0.05 else "green" if rr < 0 else "muted"
    rimpact = "HIGH" if rr > 0.12 else "MED" if rr > 0.05 else "POSITIVE" if rr < 0 else "LOW"
    _add(f"Regime {regime or '—'}", rdesc, rimpact, rcolor)

    # 4. IV shift since entry (0–20 pts)
    if entry_iv and current_iv and entry_iv > 0:
        iv_ratio = current_iv / entry_iv
        if iv_ratio >= 1.50:
            risk += 20
            _add("VIX surge", f"VIX +{(iv_ratio-1)*100:.0f}% since entry — position under pressure", "HIGH", "red")
        elif iv_ratio >= 1.25:
            risk += 12
            _add("VIX rising", f"VIX +{(iv_ratio-1)*100:.0f}% since entry — short vega hurts", "MED", "orange")
        elif iv_ratio >= 1.10:
            risk += 5
            _add("VIX up", f"VIX +{(iv_ratio-1)*100:.0f}% since entry", "LOW", "yellow")
        elif iv_ratio <= 0.80:
            risk -= 5
            _add("VIX fell", f"VIX −{(1-iv_ratio)*100:.0f}% since entry — tailwind for short vol", "POSITIVE", "green")
        else:
            _add("VIX stable", f"VIX ~flat since entry (×{iv_ratio:.2f})", "POSITIVE", "green")

    # 5. VRP context (−3 to +8 pts)
    if vrp_pts is not None:
        if vrp_pts < -0.5:
            risk += 8
            _add("VRP negative", f"RV > IV by {abs(vrp_pts):.1f} vp — implied too cheap, edge gone", "MED", "orange")
        elif vrp_pts < 0:
            risk += 3
            _add("VRP near zero", f"Marginal VRP ({vrp_pts:.1f} vp) — edge thin", "LOW", "yellow")
        elif vrp_pts >= 2.0:
            risk -= 3
            _add("VRP rich", f"+{vrp_pts:.1f} vp — implied rich, edge intact", "POSITIVE", "green")
        else:
            _add("VRP positive", f"+{vrp_pts:.1f} vp — edge present", "POSITIVE", "green")

    # 6. Probability of profit (0–15 pts)
    if pop is not None:
        if pop < 0.20:
            risk += 15
            _add("Low PoP", f"{pop*100:.0f}% chance of expiring profitable — spot outside range", "HIGH", "red")
        elif pop < 0.30:
            risk += 8
            _add("Declining PoP", f"{pop*100:.0f}% probability of profit at expiry", "MED", "orange")
        elif pop >= 0.45:
            risk -= 4
            _add("Good PoP", f"{pop*100:.0f}% probability of expiring profitable", "POSITIVE", "green")
        else:
            _add("PoP moderate", f"{pop*100:.0f}% probability of profit", "LOW", "yellow")

    # 7. Profit capture reduces risk (up to −15 pts)
    if pct_captured >= 0.50:
        risk -= 15
        _add("Strong capture", f"{pct_captured*100:.0f}% of credit locked in", "POSITIVE", "green")
    elif pct_captured >= 0.25:
        risk -= 7
        _add("Partial capture", f"{pct_captured*100:.0f}% of credit captured", "POSITIVE", "green")

    risk = max(0.0, min(100.0, risk))

    # ── Map score to signal ────────────────────────────────────────────────────
    if risk >= 58:
        primary = next((f for f in factors if f["impact"] in ("CRIT", "HIGH")), factors[0] if factors else {})
        reason = primary.get("desc", f"Multiple risk factors elevated (score {risk:.0f}/100).")
        return _out("EXIT", "red", reason + " Consider closing.", risk)

    if risk >= 32:
        primary = next((f for f in factors if f["impact"] in ("HIGH", "MED")), factors[0] if factors else {})
        reason = primary.get("desc", f"Risk score {risk:.0f}/100 — monitor closely.")
        return _out("WATCH", "orange", reason + " No action required yet, but watch.", risk)

    # HOLD
    if pct_captured > 0:
        reason = f"{pct_captured*100:.0f}% of credit captured — theta working. Hold to target."
    elif pct_captured < -0.10:
        reason = f"Position at a loss ({pct_captured*100:.0f}%). Normal variance — hold unless stop is reached."
    else:
        reason = f"{dte_rem:.0f} days remaining. Position on track — no action needed."
    return _out("HOLD", "green", reason, risk)


@router.get("/positions/{position_id}/live")
def get_position_live(position_id: int, db: Session = Depends(get_db)):
    """
    Real-time analytics for an open position.

    Always recomputes MTM from the current chain (or BS fallback) so that P&L
    is never stale.  The persisted PositionMark is used ONLY for Greeks.
    Returns a dynamic risk recommendation driven by regime, IV shift, PoP,
    gamma exposure, VRP, and breakeven proximity.
    """
    pos = db.get(Position, position_id)
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")

    cfg      = get_settings()
    sym      = pos.symbol or contracts.primary_symbol(cfg)
    try:
        lot_size = _lot_size_of(pos, cfg)
        spec     = contracts.spec_for(sym, pos.entry_date or None, cfg)
    except ContractSpecError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    now_ist  = dt.datetime.now(IST)
    expired  = _is_expired(pos.expiry, now_ist, symbol=sym)

    # ── chain snapshot for this expiry (freshest prices) ─────────────────────
    latest_snap = (
        db.query(SnapModel)
        .filter(SnapModel.symbol == sym,
                SnapModel.expiry == pos.expiry,
                SnapModel.status == "ok")
        .order_by(SnapModel.ts_ist.desc(), SnapModel.id.desc())
        .first()
    )
    any_snap = latest_snap or (
        db.query(SnapModel)
        .filter(SnapModel.symbol == sym, SnapModel.status == "ok")
        .order_by(SnapModel.ts_ist.desc(), SnapModel.id.desc())
        .first()
    )

    current_spot = float(any_snap.spot or 0) if any_snap else float(pos.entry_spot or 0)
    current_vix  = float(any_snap.india_vix or 16.7) if any_snap else 16.7  # VIX as %
    data_ts      = any_snap.ts_ist if any_snap else None

    # DTE from today's IST date so it's always current (never stale)
    try:
        expiry_d   = dt.date.fromisoformat(pos.expiry)
        current_dte = float(max(0, (expiry_d - now_ist.date()).days))
    except Exception:
        expiry_d   = None
        current_dte = float(latest_snap.dte_cal or 0) if latest_snap else 0.0

    # ── an expired position is valued at its settlement, not at today's spot ──
    settlement_spot: Optional[float] = None
    if expired:
        from backend.db.models import DailyOHLC
        bar = db.get(DailyOHLC, (sym, pos.expiry))
        if bar is not None and bar.close:
            settlement_spot = float(bar.close)
            current_spot = settlement_spot
            data_ts = contracts.settlement_iso(pos.expiry, sym, cfg)
    else:
        # ── override spot/vix with a fresh feed call (bypasses stale DB snaps) ─
        # NSE allIndices is light and fast; chain fetch may fail while this succeeds.
        try:
            from backend.feed import get_active_feed
            _feed = get_active_feed()
            if _feed is not None:
                current_spot = float(_feed.spot(sym))
                current_vix  = float(_feed.india_vix())
                data_ts = now_ist.isoformat(timespec="seconds")
        except Exception:
            pass  # keep DB values — don't let a feed failure break the response

    # ── position geometry ────────────────────────────────────────────────────
    entry_credit = float(pos.entry_credit or 0)
    max_loss_pts = float(pos.max_loss_pts or entry_credit * 2)
    n_lots       = pos.n_lots or 1
    entry_spot   = float(pos.entry_spot or current_spot or 24000)

    # Reconstruct strikes from stored legs if available, else from credit+max-loss.
    # Without legs the geometry has to be snapped to the contract's strike
    # grid, which config.toml must state; with legs the strikes are the legs'.
    legs = _legs_of(pos)
    step = spec.strike_step
    if not legs and step is None:
        raise HTTPException(status_code=422, detail=spec._missing_msg("strike_step")
                            + " (needed to reconstruct a position logged without legs)")
    _grid = (lambda x: contracts.round_to_strike(x, step)) if step is not None else (lambda x: float(x))
    atm    = _grid(entry_spot)
    Ku, Kd = _reconstruct_wings(entry_credit, max_loss_pts, atm)
    Ku = _grid(Ku)
    Kd = _grid(Kd)
    try:
        if legs:
            sells = [l for l in legs if l.get("direction") == "sell"]
            buys  = [l for l in legs if l.get("direction") == "buy"]
            if sells:
                atm = _grid(sum(l["strike"] for l in sells) / len(sells))
            if len(buys) >= 2:
                bstrikes = sorted(l["strike"] for l in buys)
                Kd, Ku = int(bstrikes[0]), int(bstrikes[-1])
    except Exception:
        pass

    be_upper = atm + entry_credit
    be_lower = atm - entry_credit
    if legs:
        # Breakevens of the actual payoff (iron fly → atm ± credit as before;
        # a condor or vertical gets its own, not the fly's).
        try:
            from backend.quant.risk_profile import classify_structure
            _rp = classify_structure(legs, entry_credit, spot=entry_spot or None)
            _below = [b for b in _rp.breakevens if b <= (current_spot or entry_spot)]
            _above = [b for b in _rp.breakevens if b > (current_spot or entry_spot)]
            if _below:
                be_lower = float(max(_below))
            if _above:
                be_upper = float(min(_above))
        except Exception as exc:
            log.debug("breakevens from legs failed for position %d: %s", pos.id, exc)

    # ── price the position: chain rows if fresh, BS otherwise ────────────────
    # "Fresh" is judged in market time: the closing chain stays valid all
    # evening, but a chain that is more than CHAIN_MAX_AGE_MIN of trading
    # behind is skipped so yesterday's prices never mask today's moves.
    from backend.api.common import snapshot_market_age_s
    CHAIN_MAX_AGE_MIN = 30

    net_delta = net_gamma = net_vega = net_theta = None
    mark_source = "bs_estimate"
    chain_value = None
    chain_snap_age_min: Optional[float] = None

    if latest_snap and not expired:
        age_s = snapshot_market_age_s(latest_snap.ts_ist, now_ist)
        chain_snap_age_min = age_s / 60 if age_s is not None else None
        snap_is_fresh = chain_snap_age_min is not None and chain_snap_age_min <= CHAIN_MAX_AGE_MIN

        if snap_is_fresh:
            crows = db.query(ChainRow).filter(ChainRow.snapshot_id == latest_snap.id).all()
            if legs:
                # Exact legs are known: value precisely those contracts.
                from backend.quant.playbook import _index_rows, compute_current_value
                value, all_found = compute_current_value(legs, _index_rows(crows))
                if all_found:
                    chain_value = value
                    mark_source = "chain"
            else:
                idx = {(int(r.strike), r.opt_type): r for r in crows}

                def _px(row) -> Optional[float]:
                    if row is None:
                        return None
                    v = row.mid if row.mid else row.ltp
                    return float(v) if v is not None else None

                atm_ce_px  = _px(idx.get((int(atm), "CE")))
                atm_pe_px  = _px(idx.get((int(atm), "PE")))
                wing_ce_px = _px(idx.get((int(Ku),  "CE")))
                wing_pe_px = _px(idx.get((int(Kd),  "PE")))

                if all(v is not None for v in [atm_ce_px, atm_pe_px, wing_ce_px, wing_pe_px]):
                    chain_value = (atm_ce_px + atm_pe_px) - (wing_ce_px + wing_pe_px)
                    mark_source = "chain"

    if expired:
        # Cash settlement: only intrinsic value is left.
        if legs:
            current_value = max(0.0, _intrinsic_value(legs, current_spot))
        else:
            current_value = _bs_iron_fly_value(current_spot, atm, Ku, Kd, 0.0,
                                               cfg.quant.r, cfg.quant.q, 0.0)
        mark_source = (
            "expiry_settlement" if settlement_spot is not None
            else "expired — settlement close not in price history yet (using last spot)"
        )
    elif chain_value is None:
        # Fall back to the model when chain is absent or stale.
        # Uses the live spot + VIX obtained from the feed above, so the model
        # price reflects today's market even when chain snapshots haven't been
        # written.  With legs known the ACTUAL structure is priced; the
        # iron-fly reconstruction is only for positions without legs_json.
        T_rem = max(0.0, current_dte / pricing.days_per_year(_T_CONVENTION))
        sigma = current_vix / 100.0
        if legs:
            current_value = _model_value_legs(
                legs, current_spot, T_rem, cfg.quant.r, cfg.quant.q, sigma
            )
        else:
            current_value = _bs_iron_fly_value(
                current_spot, atm, Ku, Kd, T_rem, cfg.quant.r, cfg.quant.q, sigma
            )
        if chain_snap_age_min is not None:
            mark_source = f"bs_estimate ({chain_snap_age_min:.0f}m stale chain)"
    else:
        current_value = chain_value

    mtm_pts      = entry_credit - current_value
    pct_captured = mtm_pts / entry_credit if entry_credit > 0 else 0.0
    pct_of_stop  = max(0.0, -mtm_pts) / max_loss_pts if max_loss_pts > 0 else 0.0

    # ── fresh exit-signal evaluation ─────────────────────────────────────────
    from backend.quant.playbook import evaluate_exits
    entry_dte_used = float(getattr(pos, "entry_dte", None) or 21.0)
    raw_alerts = evaluate_exits(
        current_value=current_value,
        entry_credit=entry_credit,
        max_loss=max_loss_pts,
        entry_dte=entry_dte_used,
        current_dte=current_dte,
        snap_ts_ist=data_ts or dt.datetime.now(IST).isoformat(),
        exits_cfg=cfg.exits,
        strategy_name=pos.strategy or "iron_fly",
    )
    alerts = [{"rule": a.rule, "message": a.message,
               "severity": a.severity, "value": a.value} for a in raw_alerts]

    # ── Greeks: take from latest stored mark (scheduled job) ─────────────────
    latest_mark = (
        db.query(PositionMark)
        .filter(PositionMark.position_id == position_id)
        .order_by(PositionMark.snapshot_id.desc())
        .first()
    )
    if latest_mark:
        net_delta = latest_mark.net_delta
        net_gamma = latest_mark.net_gamma
        net_vega  = latest_mark.net_vega
        net_theta = latest_mark.net_theta

    # ── market context + regime ───────────────────────────────────────────────
    from backend.api.common import primary_snapshot, features_for
    feat = features_for(db, primary_snapshot(db, sym))
    feat_snap = db.get(SnapModel, feat.snapshot_id) if feat else None
    features_as_of = feat_snap.ts_ist if feat_snap else None
    regime  = feat.regime  if feat else None
    vrp_raw = feat.vrp     if feat else None   # stored as decimal (e.g. 0.024)
    rv_20   = feat.rv_20   if feat else None
    vrp_vp  = round(to_vol_points(vrp_raw), 2) if vrp_raw is not None else None  # → vol points

    # ── probability of profit & gamma level ──────────────────────────────────
    pop         = _compute_pop(current_spot, be_lower, be_upper, current_dte, current_vix)
    gamma_label, gamma_score = _gamma_level(current_dte, current_spot, be_lower, be_upper)

    # ── dynamic recommendation ────────────────────────────────────────────────
    entry_iv_pct = float(pos.entry_iv) if getattr(pos, "entry_iv", None) else None
    rec = _recommendation(
        pct_captured, pct_of_stop, current_dte, alerts, regime,
        spot=current_spot,
        be_lower=be_lower,
        be_upper=be_upper,
        entry_iv=entry_iv_pct,
        current_iv=current_vix,
        vrp_pts=vrp_vp,
        pop=pop,
    )

    if expired:
        where = (f"settled at {settlement_spot:,.2f}" if settlement_spot is not None
                 else "settlement close not available yet")
        rec = {
            "signal": "EXPIRED", "color": "orange",
            "reason": (f"Contract expired on {pos.expiry} ({where}); "
                       f"{current_value:.1f} pts of the {entry_credit:.1f} pt credit was paid back. "
                       "Close it in the journal to book the result."),
            "factors": [], "pop": None, "risk_score": None,
        }
        pop = None

    # ── P&L in ₹ ────────────────────────────────────────────────────────────
    pnl_inr          = mtm_pts * n_lots * lot_size
    current_val_inr  = current_value * n_lots * lot_size
    profit_target_pts = float(pos.profit_target or entry_credit * 0.75)
    stop_loss_pts     = float(pos.stop_loss    or entry_credit * 2)
    profit_at_target_inr = (entry_credit - profit_target_pts) * n_lots * lot_size
    loss_at_stop_inr     = (stop_loss_pts - entry_credit) * n_lots * lot_size

    # ── % elapsed of total trade ──────────────────────────────────────────────
    pct_elapsed = None
    try:
        entry_d     = dt.date.fromisoformat(pos.entry_date or pos.opened_ist[:10])
        expiry_d    = dt.date.fromisoformat(pos.expiry)
        today       = now_ist.date()
        total_cal   = (expiry_d - entry_d).days or 1
        elapsed_cal = (today - entry_d).days
        pct_elapsed = min(1.0, elapsed_cal / total_cal)
    except Exception:
        pass

    return {
        "position_id":         pos.id,
        "strategy":            pos.strategy,
        "symbol":              pos.symbol,
        "expiry":              pos.expiry,
        "n_lots":              n_lots,
        "lot_size":            lot_size,
        "status":              pos.status,
        "expired":             expired,
        "settlement_spot":     settlement_spot,
        "has_legs":            bool(legs),
        "entry_date":          pos.entry_date,
        "entry_credit":        entry_credit,
        "max_loss_pts":        max_loss_pts,
        "entry_spot":          entry_spot,
        # breakevens
        "be_upper":            round(be_upper, 1),
        "be_lower":            round(be_lower, 1),
        # live market
        "current_spot":        current_spot,
        "current_vix":         current_vix,
        "current_dte":         current_dte,
        "data_ts":             data_ts,
        "mark_source":         mark_source,
        # How current_value / greeks were produced (GET /api/definitions → pricing_*)
        "pricing":             _live_pricing_meta(mark_source, data_ts, current_vix,
                                                  current_dte, cfg.quant.r,
                                                  latest_mark.ts_ist if latest_mark else None),
        # P&L (always fresh)
        "current_value":       round(current_value, 1),
        "mtm_pts":             round(mtm_pts, 1),
        "pnl_inr":             round(pnl_inr, 0),
        "current_val_inr":     round(current_val_inr, 0),
        "pct_captured":        round(pct_captured, 4),
        "pct_of_stop":         round(pct_of_stop, 4),
        # thresholds
        "profit_target_pts":   round(profit_target_pts, 1),
        "stop_loss_pts":       round(stop_loss_pts, 1),
        "profit_at_target_inr": round(profit_at_target_inr, 0),
        "loss_at_stop_inr":    round(loss_at_stop_inr, 0),
        # Greeks (from scheduled mark — may be slightly lagged but expensive to recompute)
        "net_delta":           net_delta,
        "net_gamma":           net_gamma,
        "net_vega":            net_vega,
        "net_theta":           net_theta,
        # risk analytics
        "pop":                 pop,
        "gamma_level":         gamma_label,
        "gamma_score":         round(gamma_score, 3),
        # context
        "regime":              regime,
        "vrp_pts":             vrp_vp,
        "features_as_of":      features_as_of,
        "rv_20":               round(rv_20 * 100, 1) if rv_20 is not None else None,
        "pct_elapsed":         round(pct_elapsed, 3) if pct_elapsed is not None else None,
        # signal
        "recommendation":      rec,
        "alerts":              alerts,
    }
