"""
api/routes/contracts.py — GET /api/contracts

The contract specifications the backend sizes, rounds and settles with,
exactly as `backend.quant.contracts` resolves them from config.toml.  The
frontend reads lot size, strike step, the day-count clocks and the pricing
inputs from here (or from the `contract` block on /api/killswitch/portfolio)
instead of carrying any literal.

  GET /api/contracts                 every symbol, as of today (IST)
  GET /api/contracts?as_of=YYYY-MM-DD  … as of that date (dated records)
  GET /api/contracts/{symbol}        one symbol (404 when not configured)
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from backend.settings import get_settings
from backend.quant import contracts
from backend.quant.contracts import ContractSpecError
from backend.quant import pricing
from backend.quant.definitions import DEFINITIONS_VERSION
from backend.feed.calendar import SESSION_OPEN, SESSION_CLOSE, CLOSING_PRINT_GRACE

router = APIRouter()
log = logging.getLogger(__name__)


def _common(cfg, as_of: Optional[str]) -> dict:
    return {
        "primary_symbol": contracts.primary_symbol(cfg),
        "as_of": contracts._to_date(as_of).isoformat(),
        "source": "config.toml [contracts.<SYMBOL>] + dated [[history]] records",
        "strike_rounding": {
            "listed": "nearest_listed_strike(strikes, target): the exchange-listed strike closest "
                      "to the target, ties to the lower strike (ATM/wing selection on a chain)",
            "grid": "round_to_strike(value, strike_step): nearest multiple of strike_step, "
                    "half-way rounds up (backtest / model fallback without a chain)",
        },
        # day-count bases of the two pricing clocks (see /api/definitions pricing_T)
        "clocks": dict(pricing.DAYS_PER_YEAR),
        "session_ist": {
            "open": SESSION_OPEN.strftime("%H:%M"),
            "close": SESSION_CLOSE.strftime("%H:%M"),
            "closing_print_grace": CLOSING_PRINT_GRACE.strftime("%H:%M"),
        },
        # [quant] inputs a model price needs besides the contract (never literals)
        "pricing_inputs": {
            "r": cfg.quant.r, "q": cfg.quant.q, "weekend_weight": cfg.quant.weekend_weight,
            "source": "config.toml [quant]",
        },
        "deprecated": {
            "risk.lot_size": cfg.risk.lot_size,
            "note": "[risk].lot_size is an alias of the primary symbol's lot_size as of today; "
                    "read symbols.<SYMBOL>.lot_size instead",
        },
        "definitions_version": DEFINITIONS_VERSION,
    }


@router.get("/contracts")
def list_contracts(as_of: Optional[str] = Query(None, description="ISO date; default today (IST)")):
    cfg = get_settings()
    try:
        specs = contracts.all_specs(as_of, cfg)
    except ContractSpecError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {**_common(cfg, as_of), "symbols": {s: sp.to_dict() for s, sp in specs.items()}}


@router.get("/contracts/{symbol}")
def get_contract(symbol: str, as_of: Optional[str] = Query(None)):
    cfg = get_settings()
    try:
        spec = contracts.spec_for(symbol, as_of, cfg)
    except ContractSpecError as exc:
        status = 404 if "no [contracts." in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc))
    return {**_common(cfg, as_of), "symbol": spec.symbol, "spec": spec.to_dict()}
