"""
api/routes/killswitch.py — killswitch management endpoints.

GET  /api/killswitch             — current state
POST /api/killswitch/activate    — activate with reason (blocks recommendations)
POST /api/killswitch/reset       — reset after user confirms risk acknowledgement
GET  /api/killswitch/portfolio   — live portfolio risk snapshot
"""
from __future__ import annotations
import datetime as dt
import logging
from typing import Optional

import pytz
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import KillswitchState, Position
from backend.settings import get_settings
from backend.quant import contracts
from backend.quant.contracts import ContractSpecError

router = APIRouter()
log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


# ── helpers ────────────────────────────────────────────────────────────────────

def _get_or_create_ks(db: Session) -> KillswitchState:
    ks = db.query(KillswitchState).first()
    if ks is None:
        ks = KillswitchState(active=False)
        db.add(ks)
        db.commit()
        db.refresh(ks)
    return ks


def _portfolio_summary(db: Session, lot_size: Optional[int] = None) -> dict:
    """Aggregate open/paper positions into a portfolio risk snapshot.

    Each position is scaled by the lot size its contract spec gives for its
    own symbol and entry date (`contracts.lot_size_for`).  `lot_size` is kept
    only as the deprecated fallback for a position whose spec is not on file;
    None means such a position is reported under `spec_errors` and excluded
    from the capital-at-risk total instead of being guessed.
    """
    positions = (
        db.query(Position)
        .filter(Position.status.in_(["open", "paper"]))
        .all()
    )
    from backend.api.routes.positions import _is_expired, _lot_size_of

    total_max_loss = 0.0
    total_positions = 0
    expired_ids: list[int] = []
    spec_errors: dict[int, str] = {}
    lot_of: dict[int, Optional[int]] = {}
    for p in positions:
        try:
            lot_of[p.id] = _lot_size_of(p)
        except ContractSpecError as exc:
            if lot_size is not None:
                lot_of[p.id] = int(lot_size)
            else:
                lot_of[p.id] = None
                spec_errors[p.id] = str(exc)
        # An expired contract has already settled: it still needs closing in
        # the journal, but it is no longer capital at risk.
        if _is_expired(p.expiry, symbol=p.symbol):
            expired_ids.append(p.id)
        elif p.max_loss_pts and p.n_lots and lot_of[p.id]:
            total_max_loss += p.max_loss_pts * p.n_lots * lot_of[p.id]
        total_positions += 1
    out = {
        "open_positions": total_positions,
        "expired_unclosed_ids": expired_ids,
        "total_capital_at_risk_inr": round(total_max_loss, 2),
        "positions": [
            {
                "id": p.id,
                "strategy": p.strategy,
                "n_lots": p.n_lots,
                "max_loss_pts": p.max_loss_pts,
                "lot_size": lot_of[p.id],
                "capital_at_risk_inr": 0.0 if p.id in expired_ids else (
                    round((p.max_loss_pts or 0) * (p.n_lots or 0) * lot_of[p.id], 2)
                    if lot_of[p.id] else None
                ),
                "status": p.status,
                "expired": p.id in expired_ids,
            }
            for p in positions
        ],
    }
    if spec_errors:
        out["spec_errors"] = spec_errors
    return out


# ── routes ─────────────────────────────────────────────────────────────────────

@router.get("/killswitch")
def get_killswitch(db: Session = Depends(get_db)):
    """Return the current killswitch state."""
    ks = _get_or_create_ks(db)
    cfg = get_settings()
    return {
        "active":           ks.active,
        "reason":           ks.reason,
        "triggered_ist":    ks.triggered_ist,
        "reset_ist":        ks.reset_ist,
        "confirmation_required": cfg.killswitch.confirmation_string,
    }


class ActivateRequest(BaseModel):
    reason: str = "Manual activation"


@router.post("/killswitch/activate")
def activate_killswitch(req: ActivateRequest, db: Session = Depends(get_db)):
    """Activate the killswitch — blocks all recommendations until reset."""
    ks = _get_or_create_ks(db)
    now = dt.datetime.now(IST).isoformat()
    ks.active = True
    ks.reason = req.reason[:100]
    ks.triggered_ist = now
    ks.reset_ist = None
    db.commit()
    log.warning("Killswitch ACTIVATED: %s at %s", req.reason, now)
    return {"status": "activated", "reason": ks.reason, "triggered_ist": now}


class ResetRequest(BaseModel):
    confirmation: str


@router.post("/killswitch/reset")
def reset_killswitch(req: ResetRequest, db: Session = Depends(get_db)):
    """
    Reset the killswitch.

    Requires the exact confirmation string from config (default:
    "I understand the risks and confirm reset"). This prevents accidental resets.
    """
    cfg = get_settings()
    expected = cfg.killswitch.confirmation_string
    if req.confirmation.strip() != expected:
        raise HTTPException(
            status_code=400,
            detail=f"Confirmation mismatch. Expected exactly: '{expected}'",
        )
    ks = _get_or_create_ks(db)
    if not ks.active:
        return {"status": "already_inactive", "message": "Killswitch was not active."}
    now = dt.datetime.now(IST).isoformat()
    ks.active = False
    ks.reset_ist = now
    db.commit()
    log.info("Killswitch RESET at %s", now)
    return {"status": "reset", "reset_ist": now}


@router.get("/killswitch/portfolio")
def portfolio_risk(db: Session = Depends(get_db)):
    """Return a real-time portfolio risk snapshot (open positions aggregated)."""
    cfg = get_settings()
    # `lot_size` stays in the response: the primary symbol's lot size as of
    # today (what a NEW trade carries).  Open positions are each scaled by
    # the lot size in force on their own entry date (see _portfolio_summary).
    spec = contracts.spec_for(None, None, cfg)
    lot_size = spec.lot_size
    capital = cfg.risk.capital
    summary = _portfolio_summary(db)

    risk_frac = cfg.risk.risk_per_trade
    max_risk_pct = risk_frac * 100
    used_pct = (summary["total_capital_at_risk_inr"] / capital * 100) if capital else 0

    return {
        "capital": capital,
        "lot_size": lot_size,
        "contract": spec.to_dict(),
        "risk_budget_pct": max_risk_pct,
        "capital_at_risk_inr": summary["total_capital_at_risk_inr"],
        "capital_at_risk_pct": round(used_pct, 2),
        "budget_remaining_inr": round(max(0.0, capital * risk_frac - summary["total_capital_at_risk_inr"]), 2),
        "over_budget": used_pct > max_risk_pct,
        **summary,
    }
