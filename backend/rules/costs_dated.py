"""
rules/costs_dated.py — date-effective Indian index-option transaction costs (step S3).

    schedule = load_schedule()                       # definitions/costs_in_fo.toml
    rates    = schedule.rates_on(date)               # CostsUnavailable if any component is uncited
    cb       = order_costs(schedule, date, fills, lot_size=65, lots=1)

Every component is a list of dated records (effective_from + value + cited
sources).  The value in force on a date is the latest record with
effective_from <= date.  A date before a component's first record has NO
value: the model raises `CostsUnavailable` naming the components and the
date.  It never substitutes today's rate for a historical date.

Components (all on premium; one side = one buy or one sell):

  brokerage            ₹ per executed order (broker-plan assumption), each leg, each side
  stt_sell_premium     rate × SELL premium                     (seller)
  stt_exercise_intrinsic rate × intrinsic value of an exercised long (purchaser) — only
                       if a long is held to expiry; V1 exits before expiry
  nse_txn              rate × premium, each side
  nse_ipft             rate × premium, each side (IPFT contribution; included, conservative)
  sebi_fee             rate × premium, each side
  stamp_duty_buy       rate × BUY premium
  gst                  rate × (brokerage + nse_txn + nse_ipft + sebi_fee)

Amounts are unrounded floats (₹); round only for display.  Contract notes
round per order, so a real bill can differ by paise.

Closing a position reverses each leg (a short is BOUGHT back: stamp duty, no
STT; a long is SOLD: STT, no stamp duty).
"""
from __future__ import annotations

import datetime as dt
import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

DEFINITIONS_DIR = Path(__file__).resolve().parent / "definitions"
COSTS_FILE = DEFINITIONS_DIR / "costs_in_fo.toml"

_UNITS = {"rate", "inr_per_order"}
_QUALITY = {"primary", "secondary"}
_RECORD_KEYS = {"component", "effective_from", "value", "unit", "basis", "source_quality", "note", "sources"}
_TOP_KEYS = {"schedule_id", "scope", "retrieved", "gst_base", "components", "required_for_trade",
             "records", "gaps"}


class CostScheduleError(ValueError):
    """The cost definition file is malformed."""


class CostsUnavailable(LookupError):
    """No cited value for one or more components on a date."""

    def __init__(self, date: dt.date, missing: Sequence[str], detail: str = ""):
        self.date = date
        self.missing = tuple(missing)
        msg = f"costs unavailable for {date.isoformat()}: no cited record for {', '.join(self.missing)}"
        if detail:
            msg += f" ({detail})"
        super().__init__(msg)


@dataclass(frozen=True)
class CostRecord:
    component: str
    effective_from: dt.date
    value: float
    unit: str
    basis: str
    source_quality: str
    sources: tuple[tuple[str, str], ...]        # (title, url)
    note: str = ""

    def to_dict(self) -> dict:
        return {"component": self.component, "effective_from": self.effective_from.isoformat(),
                "value": self.value, "unit": self.unit, "source_quality": self.source_quality,
                "sources": [{"title": t, "url": u} for t, u in self.sources]}


@dataclass(frozen=True)
class RatesOnDate:
    schedule_id: str
    date: dt.date
    records: Mapping[str, CostRecord]            # component -> record in force
    gst_base: tuple[str, ...]

    def value(self, component: str) -> float:
        return self.records[component].value

    def citations(self) -> dict:
        return {c: r.to_dict() for c, r in self.records.items()}


class CostSchedule:
    def __init__(self, schedule_id: str, records: Iterable[CostRecord], *, components: Sequence[str],
                 required_for_trade: Sequence[str], gst_base: Sequence[str], gaps: Sequence[dict] = (),
                 scope: str = "", retrieved: str = ""):
        self.schedule_id = schedule_id
        self.components = tuple(components)
        self.required_for_trade = tuple(required_for_trade)
        self.gst_base = tuple(gst_base)
        self.gaps = tuple(gaps)
        self.scope, self.retrieved = scope, retrieved
        by: dict[str, list[CostRecord]] = {c: [] for c in self.components}
        for r in records:
            if r.component not in by:
                raise CostScheduleError(f"record for unknown component {r.component!r}")
            by[r.component].append(r)
        for c, lst in by.items():
            lst.sort(key=lambda r: r.effective_from)
            ds = [r.effective_from for r in lst]
            if len(set(ds)) != len(ds):
                raise CostScheduleError(f"{c}: two records share an effective_from date")
        self._by = {c: tuple(v) for c, v in by.items()}
        for c in self.required_for_trade + self.gst_base:
            if c not in self._by:
                raise CostScheduleError(f"{c!r} is required but not a declared component")

    def records(self, component: str) -> tuple[CostRecord, ...]:
        return self._by[component]

    def record_on(self, component: str, date: dt.date) -> Optional[CostRecord]:
        cur = None
        for r in self._by[component]:
            if r.effective_from <= date:
                cur = r
            else:
                break
        return cur

    def first_covered_date(self, components: Optional[Sequence[str]] = None) -> Optional[dt.date]:
        comps = tuple(components or self.required_for_trade)
        firsts = [self._by[c][0].effective_from if self._by[c] else None for c in comps]
        if any(f is None for f in firsts):
            return None
        return max(firsts)

    def rates_on(self, date: dt.date, components: Optional[Sequence[str]] = None) -> RatesOnDate:
        if isinstance(date, dt.datetime):
            date = date.date()
        comps = tuple(components or self.required_for_trade)
        found, missing = {}, []
        for c in comps:
            r = self.record_on(c, date)
            if r is None:
                missing.append(c)
            else:
                found[c] = r
        if missing:
            gaps = [g for g in self.gaps if g.get("component") in missing]
            detail = "; ".join(f"{g['component']}: {g['reason']}" for g in gaps)
            raise CostsUnavailable(date, missing, detail)
        return RatesOnDate(self.schedule_id, date, found, self.gst_base)

    def coverage(self, dates: Iterable[dt.date]) -> tuple[list[dt.date], dict[dt.date, tuple[str, ...]]]:
        """(covered dates, {uncovered date: missing components})."""
        ok, bad = [], {}
        for d in dates:
            try:
                self.rates_on(d)
                ok.append(d)
            except CostsUnavailable as e:
                bad[d] = e.missing
        return ok, bad


# ── loading ────────────────────────────────────────────────────────────────────

def _to_date(v, where: str) -> dt.date:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    raise CostScheduleError(f"{where}: effective_from must be a TOML date, got {v!r}")


def build_schedule(data: dict) -> CostSchedule:
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise CostScheduleError(f"unknown top-level key(s) {sorted(unknown)}")
    for k in ("schedule_id", "components", "required_for_trade", "gst_base", "records"):
        if k not in data:
            raise CostScheduleError(f"missing top-level key {k!r}")
    recs = []
    for i, r in enumerate(data["records"]):
        where = f"records[{i}]"
        bad = set(r) - _RECORD_KEYS
        if bad:
            raise CostScheduleError(f"{where}: unknown key(s) {sorted(bad)}")
        for k in ("component", "effective_from", "value", "unit", "basis", "source_quality", "sources"):
            if k not in r:
                raise CostScheduleError(f"{where}: missing {k!r}")
        if r["unit"] not in _UNITS:
            raise CostScheduleError(f"{where}: unit {r['unit']!r} not in {sorted(_UNITS)}")
        if r["source_quality"] not in _QUALITY:
            raise CostScheduleError(f"{where}: source_quality {r['source_quality']!r} not in {sorted(_QUALITY)}")
        v = r["value"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise CostScheduleError(f"{where}: value must be a finite number >= 0, got {v!r}")
        if r["unit"] == "rate" and v >= 1:
            raise CostScheduleError(f"{where}: a rate must be a fraction < 1, got {v!r}")
        srcs = r["sources"]
        if not srcs or not all(isinstance(s, dict) and s.get("url", "").startswith("http") and s.get("title")
                               for s in srcs):
            raise CostScheduleError(f"{where}: every record needs at least one source with a title and an http(s) url")
        recs.append(CostRecord(component=r["component"], effective_from=_to_date(r["effective_from"], where),
                               value=float(v), unit=r["unit"], basis=r["basis"],
                               source_quality=r["source_quality"],
                               sources=tuple((s["title"], s["url"]) for s in srcs), note=r.get("note", "")))
    gaps = []
    for g in data.get("gaps", []):
        gaps.append({"component": g["component"], "before": _to_date(g["before"], "gaps").isoformat(),
                     "reason": g["reason"]})
    return CostSchedule(data["schedule_id"], recs, components=data["components"],
                        required_for_trade=data["required_for_trade"], gst_base=data["gst_base"],
                        gaps=gaps, scope=data.get("scope", ""), retrieved=data.get("retrieved", ""))


_CACHE: dict[str, CostSchedule] = {}


def load_schedule(path: Optional[Path] = None) -> CostSchedule:
    p = Path(path or COSTS_FILE)
    key = str(p.resolve())
    if key not in _CACHE:
        with open(p, "rb") as fh:
            _CACHE[key] = build_schedule(tomllib.load(fh))
    return _CACHE[key]


# ── computation ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Fill:
    """One executed leg order.  `side` is the action of THIS order."""
    role: str
    side: str                     # "sell" | "buy"
    price: float                  # premium per unit (index points)
    units: float                  # lot_size × lots × qty × multiplier  (₹ per point)
    orders: int = 1


@dataclass
class CostBreakdown:
    date: dt.date
    schedule_id: str
    brokerage: float = 0.0
    stt: float = 0.0
    nse_txn: float = 0.0
    nse_ipft: float = 0.0
    sebi_fee: float = 0.0
    stamp_duty: float = 0.0
    gst: float = 0.0
    buy_premium_inr: float = 0.0
    sell_premium_inr: float = 0.0
    n_orders: int = 0
    per_leg: list = field(default_factory=list)
    citations: dict = field(default_factory=dict)

    @property
    def total(self) -> float:
        return (self.brokerage + self.stt + self.nse_txn + self.nse_ipft + self.sebi_fee
                + self.stamp_duty + self.gst)

    def __add__(self, other: "CostBreakdown") -> "CostBreakdown":
        out = CostBreakdown(date=self.date, schedule_id=self.schedule_id)
        for f in ("brokerage", "stt", "nse_txn", "nse_ipft", "sebi_fee", "stamp_duty", "gst",
                  "buy_premium_inr", "sell_premium_inr", "n_orders"):
            setattr(out, f, getattr(self, f) + getattr(other, f))
        out.per_leg = list(self.per_leg) + list(other.per_leg)
        out.citations = {**self.citations, **other.citations}
        return out

    def to_dict(self, digits: int = 4) -> dict:
        r = lambda x: round(x, digits)   # noqa: E731
        return {"date": self.date.isoformat(), "schedule_id": self.schedule_id,
                "brokerage": r(self.brokerage), "stt": r(self.stt), "nse_txn": r(self.nse_txn),
                "nse_ipft": r(self.nse_ipft), "sebi_fee": r(self.sebi_fee), "stamp_duty": r(self.stamp_duty),
                "gst": r(self.gst), "total": r(self.total), "n_orders": self.n_orders,
                "buy_premium_inr": r(self.buy_premium_inr), "sell_premium_inr": r(self.sell_premium_inr),
                "per_leg": self.per_leg}


def _leg(rates: RatesOnDate, f: Fill) -> dict:
    if f.side not in ("sell", "buy"):
        raise ValueError(f"fill side must be 'sell' or 'buy', got {f.side!r}")
    if not (isinstance(f.price, (int, float)) and math.isfinite(f.price) and f.price >= 0):
        raise ValueError(f"{f.role}: fill price {f.price!r} is not a finite non-negative number")
    prem = f.price * f.units
    v = rates.value
    brk = v("brokerage") * f.orders
    stt = v("stt_sell_premium") * prem if f.side == "sell" else 0.0
    txn = v("nse_txn") * prem
    ipft = v("nse_ipft") * prem
    sebi = v("sebi_fee") * prem
    stamp = v("stamp_duty_buy") * prem if f.side == "buy" else 0.0
    gst_base = {"brokerage": brk, "nse_txn": txn, "nse_ipft": ipft, "sebi_fee": sebi}
    gst = v("gst") * sum(gst_base[c] for c in rates.gst_base)
    return {"role": f.role, "side": f.side, "price": f.price, "premium_inr": prem, "orders": f.orders,
            "brokerage": brk, "stt": stt, "nse_txn": txn, "nse_ipft": ipft, "sebi_fee": sebi,
            "stamp_duty": stamp, "gst": gst, "total": brk + stt + txn + ipft + sebi + stamp + gst}


def order_costs(schedule: CostSchedule, trade_date: dt.date, fills: Sequence[Fill]) -> CostBreakdown:
    """Costs of a set of fills executed on `trade_date` (raises CostsUnavailable)."""
    if isinstance(trade_date, dt.datetime):
        trade_date = trade_date.date()
    rates = schedule.rates_on(trade_date)
    out = CostBreakdown(date=trade_date, schedule_id=schedule.schedule_id, citations=rates.citations())
    for f in fills:
        d = _leg(rates, f)
        out.per_leg.append({k: (round(x, 6) if isinstance(x, float) else x) for k, x in d.items()})
        out.brokerage += d["brokerage"]; out.stt += d["stt"]; out.nse_txn += d["nse_txn"]
        out.nse_ipft += d["nse_ipft"]; out.sebi_fee += d["sebi_fee"]; out.stamp_duty += d["stamp_duty"]
        out.gst += d["gst"]; out.n_orders += f.orders
        if f.side == "buy":
            out.buy_premium_inr += d["premium_inr"]
        else:
            out.sell_premium_inr += d["premium_inr"]
    return out


def exercise_stt(schedule: CostSchedule, expiry: dt.date, intrinsic_inr: float) -> tuple[float, CostRecord]:
    """STT on the intrinsic value of an exercised long (only if a long is held
    to expiry; V1 never is).  Raises CostsUnavailable without a record."""
    r = schedule.record_on("stt_exercise_intrinsic", expiry)
    if r is None:
        raise CostsUnavailable(expiry, ("stt_exercise_intrinsic",))
    return r.value * max(0.0, float(intrinsic_inr)), r


# ── condor helpers ─────────────────────────────────────────────────────────────

ROLES = ("short_put", "long_put", "short_call", "long_call")
_OPEN_SIDE = {"short_put": "sell", "short_call": "sell", "long_put": "buy", "long_call": "buy"}
_CLOSE_SIDE = {"short_put": "buy", "short_call": "buy", "long_put": "sell", "long_call": "sell"}


def _units(lot_size: int, lots: int, multiplier: float, qty: int = 1) -> float:
    if not (isinstance(lot_size, int) and lot_size > 0):
        raise ValueError(f"lot_size must be a positive int, got {lot_size!r}")
    if not (isinstance(lots, int) and lots > 0):
        raise ValueError(f"lots must be a positive int, got {lots!r}")
    return float(lot_size * lots * qty) * float(multiplier or 1.0)


def opening_fills(prices: Mapping[str, float], *, lot_size: int, lots: int, multiplier: float = 1.0,
                  qty: Optional[Mapping[str, int]] = None) -> list[Fill]:
    return [Fill(role=r, side=_OPEN_SIDE[r], price=float(prices[r]),
                 units=_units(lot_size, lots, multiplier, (qty or {}).get(r, 1))) for r in ROLES]


def closing_fills(prices: Mapping[str, float], *, lot_size: int, lots: int, multiplier: float = 1.0,
                  qty: Optional[Mapping[str, int]] = None) -> list[Fill]:
    return [Fill(role=r, side=_CLOSE_SIDE[r], price=float(prices[r]),
                 units=_units(lot_size, lots, multiplier, (qty or {}).get(r, 1))) for r in ROLES]


def candidate_prices(candidate) -> dict[str, float]:
    """role -> the price the leg trades at in a rules.select.CondorCandidate."""
    out = {}
    for r in ROLES:
        leg = candidate.legs.get(r)
        if leg is None or leg.price is None:
            raise ValueError(f"candidate has no price for {r}")
        out[r] = float(leg.price)
    return out


def condor_opening_costs(schedule: CostSchedule, candidate, trade_date: dt.date, *, lots: int,
                         lot_size: Optional[int] = None) -> CostBreakdown:
    ls = lot_size if lot_size is not None else candidate.lot_size
    return order_costs(schedule, trade_date, opening_fills(candidate_prices(candidate), lot_size=ls, lots=lots,
                                                           multiplier=candidate.multiplier or 1.0))


def condor_round_trip_estimate(schedule: CostSchedule, candidate, trade_date: dt.date, *, lots: int = 1,
                               lot_size: Optional[int] = None) -> tuple[CostBreakdown, CostBreakdown]:
    """(opening, estimated closing) costs for `lots` lots.  The closing leg of
    the ESTIMATE reverses every leg at its ENTRY price on the ENTRY date's
    rates (I4 'round_trip_estimate'); actual closing costs are computed from
    the actual exit prices on the exit date."""
    ls = lot_size if lot_size is not None else candidate.lot_size
    px = candidate_prices(candidate)
    mult = candidate.multiplier or 1.0
    o = order_costs(schedule, trade_date, opening_fills(px, lot_size=ls, lots=lots, multiplier=mult))
    c = order_costs(schedule, trade_date, closing_fills(px, lot_size=ls, lots=lots, multiplier=mult))
    return o, c


def est_round_trip_costs_inr_per_lot(schedule: CostSchedule, candidate, trade_date: dt.date,
                                     lot_size: Optional[int] = None) -> tuple[Optional[float], str]:
    """The evaluator's gate-7 input (I4): estimated round-trip ₹ per lot, or
    (None, reason) when costs are unavailable for the date or the candidate
    has no complete prices."""
    try:
        o, c = condor_round_trip_estimate(schedule, candidate, trade_date, lots=1, lot_size=lot_size)
    except CostsUnavailable as e:
        return None, str(e)
    except ValueError as e:
        return None, f"round-trip cost estimate unavailable: {e}"
    return o.total + c.total, f"{schedule.schedule_id} on {trade_date.isoformat()} (entry + estimated exit at entry prices)"


__all__ = [
    "CostSchedule", "CostRecord", "CostBreakdown", "CostsUnavailable", "CostScheduleError", "Fill",
    "RatesOnDate", "load_schedule", "build_schedule", "order_costs", "exercise_stt", "opening_fills",
    "closing_fills", "condor_opening_costs", "condor_round_trip_estimate", "est_round_trip_costs_inr_per_lot",
    "COSTS_FILE",
]
