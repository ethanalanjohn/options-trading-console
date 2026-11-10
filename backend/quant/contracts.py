"""
quant/contracts.py — CONTRACT SPECIFICATIONS: the single source of truth for
every exchange-defined fact about a listed option contract.

    lot size · strike step · tick size · expiry weekday · settlement time ·
    settlement style · exercise style · multiplier · currency

Nothing in this module knows a number.  Every value is READ from
config.toml ([contracts.<SYMBOL>] + its dated [[history]] records, typed by
`backend.settings.ContractSettings`).  A fact that config does not state is
`None`, and the accessor that needs it raises `ContractSpecError` with the
symbol, the date and the field — the caller refuses clearly instead of
falling back to a guess.

Dated records
─────────────
The exchange revises lot sizes (and occasionally the strike step or the
expiry weekday).  Each revision is a `[[contracts.SYMBOL.history]]` record
with an `effective_from` date; `spec_for(symbol, as_of)` merges every record
whose `effective_from <= as_of`, later records overriding earlier ones, on
top of the symbol-level static fields.  A position therefore keeps the lot
size that applied on its entry date, a chain snapshot the one that applied
on its data date, and a change in config is a new record, never an edit.

Strike helpers
──────────────
Two distinct operations, both living here so no module rounds a strike on
its own:
  `nearest_listed_strike(strikes, target)`  — ATM / wing selection from the
      strikes the exchange actually lists (chain-driven builders, features,
      liquidity).
  `round_to_strike(value, step)`           — snap a model price to the
      contract's strike grid when there is no chain (backtest, the positions
      model fallback).  `step` comes from the spec; None refuses.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass, asdict
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

log = logging.getLogger(__name__)

WEEKDAYS: dict[str, int] = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
WEEKDAY_NAMES: dict[int, str] = {v: k for k, v in WEEKDAYS.items()}

# Fields a dated history record may override (everything the exchange revises).
DATED_FIELDS = ("lot_size", "strike_step", "tick_size", "expiry_weekday", "multiplier")
STATIC_FIELDS = ("currency", "settlement_style", "exercise_style", "settlement_time")

AsOf = Union[dt.date, dt.datetime, str, None]


class ContractSpecError(ValueError):
    """A contract fact is required but is not on file in config.toml."""


# ── the spec ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ContractSpec:
    symbol: str
    as_of: dt.date
    # effective_from of the newest history record applied; None when no record
    # covers `as_of` (then every dated field is None → accessors refuse).
    effective_from: Optional[dt.date]
    covered: bool
    lot_size: Optional[int]
    strike_step: Optional[float]
    tick_size: Optional[float]
    expiry_weekday: Optional[int]            # Monday = 0 … Sunday = 6
    settlement_time: Optional[dt.time]       # IST
    settlement_style: Optional[str]          # cash | physical
    exercise_style: Optional[str]            # european | american
    multiplier: Optional[float]              # currency per index point per unit
    currency: Optional[str]
    history: tuple[dict, ...] = ()           # every dated record, oldest first
    source: str = "config.toml [contracts]"

    # ── accessors that refuse clearly ────────────────────────────────────────
    def require(self, field: str) -> Any:
        """The field's value, or ContractSpecError naming what is missing."""
        val = getattr(self, field)
        if val is None:
            raise ContractSpecError(self._missing_msg(field))
        return val

    def _missing_msg(self, field: str) -> str:
        if field in DATED_FIELDS and not self.covered:
            first = self.history[0]["effective_from"] if self.history else None
            return (
                f"{self.symbol} {field} is not on file for {self.as_of.isoformat()}: "
                + (f"the earliest [[contracts.{self.symbol}.history]] record is effective "
                   f"{first} — add a record covering that date in config.toml"
                   if first else
                   f"no [[contracts.{self.symbol}.history]] record exists in config.toml")
            )
        return (
            f"{self.symbol} {field} is not set in config.toml "
            f"([contracts.{self.symbol}] or a [[contracts.{self.symbol}.history]] record "
            f"effective on or before {self.as_of.isoformat()})"
        )

    @property
    def expiry_weekday_name(self) -> Optional[str]:
        return WEEKDAY_NAMES.get(self.expiry_weekday) if self.expiry_weekday is not None else None

    def settlement_datetime(self, expiry: Union[dt.date, str]) -> dt.datetime:
        """Naive IST datetime of the contract's settlement on `expiry`."""
        exp = dt.date.fromisoformat(expiry) if isinstance(expiry, str) else expiry
        return dt.datetime.combine(exp, self.require("settlement_time"))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["as_of"] = self.as_of.isoformat()
        d["effective_from"] = self.effective_from.isoformat() if self.effective_from else None
        d["settlement_time"] = self.settlement_time.strftime("%H:%M") if self.settlement_time else None
        d["expiry_weekday_name"] = self.expiry_weekday_name
        d["history"] = [dict(h) for h in self.history]
        return d


# ── config access ──────────────────────────────────────────────────────────────

def _settings(cfg: Any = None) -> Any:
    if cfg is not None:
        return cfg
    from backend.settings import get_settings
    return get_settings()


def _contracts_of(cfg: Any) -> Mapping[str, Any]:
    return getattr(cfg, "contracts", None) or {}


def _field(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


def primary_symbol(cfg: Any = None) -> str:
    cfg = _settings(cfg)
    return str(getattr(getattr(cfg, "symbols", None), "symbol", None) or "NIFTY")


def symbols(cfg: Any = None) -> list[str]:
    """Symbols that have a [contracts.*] section."""
    return sorted(_contracts_of(_settings(cfg)).keys())


def _to_date(as_of: AsOf) -> dt.date:
    if as_of is None:
        import pytz
        return dt.datetime.now(pytz.timezone("Asia/Kolkata")).date()
    if isinstance(as_of, dt.datetime):
        return as_of.date()
    if isinstance(as_of, dt.date):
        return as_of
    s = str(as_of).strip()
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError as exc:
        raise ContractSpecError(f"as_of {as_of!r} is not an ISO date") from exc


def _parse_weekday(v: Any) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, int):
        if 0 <= v <= 6:
            return v
        raise ContractSpecError(f"expiry_weekday {v} must be 0 (Monday) … 6 (Sunday)")
    key = str(v).strip().lower()
    if key in WEEKDAYS:
        return WEEKDAYS[key]
    if key[:3] in {k[:3] for k in WEEKDAYS}:
        return next(n for name, n in WEEKDAYS.items() if name.startswith(key[:3]))
    raise ContractSpecError(f"expiry_weekday {v!r} is not a weekday name")


def _parse_time(v: Any) -> Optional[dt.time]:
    if v is None:
        return None
    if isinstance(v, dt.time):
        return v
    s = str(v).strip()
    try:
        hh, mm = s.split(":")[:2]
        return dt.time(int(hh), int(mm))
    except Exception as exc:
        raise ContractSpecError(f"settlement_time {v!r} is not HH:MM") from exc


def _record_dict(rec: Any) -> dict:
    d = {"effective_from": _to_date(_field(rec, "effective_from"))}
    for f in DATED_FIELDS + ("note",):
        d[f] = _field(rec, f)
    return d


def spec_for(symbol: Optional[str] = None, as_of: AsOf = None, cfg: Any = None) -> ContractSpec:
    """The contract spec of `symbol` as it stood on `as_of` (default today, IST).

    Raises ContractSpecError when the symbol has no [contracts] section.
    Fields no record covers are None; use `spec.require(field)` or the
    `*_for()` helpers below to refuse clearly.
    """
    cfg = _settings(cfg)
    symbol = (symbol or primary_symbol(cfg)).upper()
    contracts = _contracts_of(cfg)
    section = contracts.get(symbol)
    if section is None:
        raise ContractSpecError(
            f"no [contracts.{symbol}] section in config.toml "
            f"(known: {', '.join(sorted(contracts)) or 'none'})"
        )
    day = _to_date(as_of)

    history = sorted((_record_dict(r) for r in (_field(section, "history") or [])),
                     key=lambda r: r["effective_from"])
    merged: dict[str, Any] = {f: _field(section, f) for f in DATED_FIELDS}
    effective: Optional[dt.date] = None
    covered = False
    for rec in history:
        if rec["effective_from"] > day:
            break
        covered = True
        effective = rec["effective_from"]
        for f in DATED_FIELDS:
            if rec.get(f) is not None:
                merged[f] = rec[f]
    # Symbol-level values are asserted for every date; a history record only
    # overrides from its effective_from on.  So with lot_size written only in
    # a record, an earlier as_of sees lot_size=None and the accessor refuses.

    lot = merged.get("lot_size")
    step = merged.get("strike_step")
    tick = merged.get("tick_size")
    mult = merged.get("multiplier")
    hist_out = tuple(
        {**r, "effective_from": r["effective_from"].isoformat()} for r in history
    )
    return ContractSpec(
        symbol=symbol,
        as_of=day,
        effective_from=effective,
        covered=covered or not history,
        lot_size=int(lot) if lot is not None else None,
        strike_step=float(step) if step is not None else None,
        tick_size=float(tick) if tick is not None else None,
        expiry_weekday=_parse_weekday(merged.get("expiry_weekday")),
        settlement_time=_parse_time(_field(section, "settlement_time")),
        settlement_style=_field(section, "settlement_style"),
        exercise_style=_field(section, "exercise_style"),
        multiplier=float(mult) if mult is not None else None,
        currency=_field(section, "currency"),
        history=hist_out,
    )


def all_specs(as_of: AsOf = None, cfg: Any = None) -> dict[str, ContractSpec]:
    cfg = _settings(cfg)
    return {s: spec_for(s, as_of, cfg) for s in symbols(cfg)}


# ── typed accessors (each refuses clearly) ─────────────────────────────────────

_alias_warned = False


def lot_size_for(symbol: Optional[str] = None, as_of: AsOf = None, cfg: Any = None) -> int:
    """Lot size (units per lot) of `symbol` on `as_of`.

    Reads the contract spec.  When the config has no [contracts] section for
    the symbol it falls back to the DEPRECATED [risk].lot_size alias (logged
    once); when neither exists it raises ContractSpecError.
    """
    global _alias_warned
    cfg = _settings(cfg)
    sym = (symbol or primary_symbol(cfg)).upper()
    if sym in _contracts_of(cfg):
        return int(spec_for(sym, as_of, cfg).require("lot_size"))
    legacy = getattr(getattr(cfg, "risk", None), "lot_size", None)
    if legacy:
        if not _alias_warned:
            log.warning("lot_size for %s read from the deprecated [risk].lot_size alias — "
                        "add a [contracts.%s] section", sym, sym)
            _alias_warned = True
        return int(legacy)
    raise ContractSpecError(
        f"no [contracts.{sym}] section and no [risk].lot_size alias in config.toml"
    )


def strike_step_for(symbol: Optional[str] = None, as_of: AsOf = None, cfg: Any = None) -> float:
    return float(spec_for(symbol, as_of, cfg).require("strike_step"))


def tick_size_for(symbol: Optional[str] = None, as_of: AsOf = None, cfg: Any = None) -> float:
    return float(spec_for(symbol, as_of, cfg).require("tick_size"))


def multiplier_for(symbol: Optional[str] = None, as_of: AsOf = None, cfg: Any = None) -> float:
    return float(spec_for(symbol, as_of, cfg).require("multiplier"))


def expiry_weekday_for(symbol: Optional[str] = None, as_of: AsOf = None, cfg: Any = None) -> int:
    return int(spec_for(symbol, as_of, cfg).require("expiry_weekday"))


def settlement_time_for(symbol: Optional[str] = None, cfg: Any = None) -> dt.time:
    return spec_for(symbol, None, cfg).require("settlement_time")


def settlement_datetime(expiry: Union[dt.date, str], symbol: Optional[str] = None,
                        cfg: Any = None) -> dt.datetime:
    """Naive IST datetime at which the contract expiring on `expiry` settles."""
    return spec_for(symbol, expiry, cfg).settlement_datetime(expiry)


def settlement_iso(expiry: Union[dt.date, str], symbol: Optional[str] = None,
                   cfg: Any = None, tz_suffix: str = "+05:30") -> str:
    """ISO string of the settlement instant: '<expiry>T<settlement_time>:00<tz_suffix>'."""
    return settlement_datetime(expiry, symbol, cfg).isoformat(timespec="seconds") + tz_suffix


# ── strike / price grid helpers (the only place strikes are rounded) ───────────

def _require_step(step: Optional[float], what: str = "strike_step") -> float:
    if step is None or not (step > 0):
        raise ContractSpecError(f"{what} is unknown (None) — set it in config.toml [contracts] before rounding")
    return float(step)


def round_to_strike(value: float, step: Optional[float]) -> float:
    """Nearest multiple of `step` (half-way rounds away from zero, so
    24025 → 24050 on a 50-point grid, never Python's banker's rounding)."""
    s = _require_step(step)
    return math.floor(float(value) / s + 0.5) * s


def floor_to_strike(value: float, step: Optional[float]) -> float:
    s = _require_step(step)
    return math.floor(float(value) / s) * s


def ceil_to_strike(value: float, step: Optional[float]) -> float:
    s = _require_step(step)
    return math.ceil(float(value) / s) * s


def is_on_strike_grid(strike: float, step: Optional[float], tol: float = 1e-6) -> bool:
    s = _require_step(step)
    return abs(float(strike) / s - round(float(strike) / s)) < tol


def nearest_listed_strike(strikes: Iterable[float], target: float) -> float:
    """The listed strike closest to `target` (ties → the lower strike).

    This is THE ATM / wing selector for every chain-driven builder.  It does
    not need the strike step: the exchange's own list is the grid.
    """
    ks = sorted(float(k) for k in strikes)
    if not ks:
        raise ContractSpecError("nearest_listed_strike: no strikes to choose from")
    t = float(target)
    return min(ks, key=lambda k: (abs(k - t), k))


atm_strike = nearest_listed_strike   # alias: ATM = listed strike nearest the forward


def listed_strike_step(strikes: Sequence[float]) -> Optional[float]:
    """The smallest positive gap between listed strikes (what the exchange
    is actually quoting), or None with fewer than two strikes.  Used to
    cross-check the configured strike_step, never to replace it."""
    ks = sorted({float(k) for k in strikes})
    gaps = [b - a for a, b in zip(ks, ks[1:]) if b - a > 0]
    return min(gaps) if gaps else None


def round_to_tick(price: float, tick: Optional[float]) -> float:
    """Snap a premium to the contract's tick (refuses while tick_size is unset)."""
    t = _require_step(tick, "tick_size")
    return math.floor(float(price) / t + 0.5) * t


__all__ = [
    "ContractSpec", "ContractSpecError", "WEEKDAYS", "WEEKDAY_NAMES", "DATED_FIELDS",
    "spec_for", "all_specs", "symbols", "primary_symbol",
    "lot_size_for", "strike_step_for", "tick_size_for", "multiplier_for",
    "expiry_weekday_for", "settlement_time_for", "settlement_datetime", "settlement_iso",
    "round_to_strike", "floor_to_strike", "ceil_to_strike", "is_on_strike_grid",
    "nearest_listed_strike", "atm_strike", "listed_strike_step", "round_to_tick",
]
