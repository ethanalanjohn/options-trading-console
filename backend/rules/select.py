"""
rules/select.py — IRON_CONDOR_V1 expiry / strike / wing selection on STORED chains (step S2).

    select_condor(chain, decision_ts, spot, template, spec) -> CondorCandidate

One selector, two data sources behind one adapter interface (`ChainAdapter`):

  LiveSnapshotAdapter   chain_snapshot + chain_row (the app's own NSE scrape).
                        Stored delta / greeks / iv, bid / ask / qty, ltp.
                        Tier TIER_B_SNAPSHOT: level-1 top of book sampled every
                        ~5–30 min, no per-quote timestamp, no depth.
  BhavcopyAdapter       fo_bhavcopy_row (NSE F&O daily bhavcopy, legacy + UDiFF).
                        Exact listed contracts with close / settle / volume and
                        a `traded` flag.  NO bid / ask and NO stored delta.
                        Tier TIER_B_DAILY; every result is labelled DERIVED-EOD:
                        it is an end-of-day reconstruction, never a test of the
                        intraday decision-time rule (10:00 in version 1, 15:00
                        in version 2).

The selector never prices a leg from a model (no Black-76 price is ever a
fill), never invents a bid or ask, never moves a leg to a different strike
than the rule names, and never treats a zero-volume bhavcopy row as a price.

Rules applied (template IC_V1_T1, all values from the frozen template):

  expiry   S1 `evaluate.select_expiry` over the expiries listed that session
           (calendar DTE 11–17, closest to 14, tie → later).  None → REJECTED_DTE.
  step     dated contract spec strike_step (`spec.strike_step`) must equal the
           smallest gap of the selected expiry's listed strikes, and every listed
           strike must sit on that grid (A3).  Otherwise REJECTED_DATA_QUALITY.
  shorts   among listed strikes that are OUT OF THE MONEY against BOTH the spot
           and the forward (put K < min(S, F); call K > max(S, F)) and carry a
           delta of the right sign, the one whose |delta| is nearest 0.16.
           TIE (two strikes exactly as near, to 1e-9): the FURTHER-OTM strike
           (smaller |delta|) — the conservative choice; recorded in `notes`.
           |(|delta| − 0.16)| > 0.03 → REJECTED_NO_VALID_STRIKES.
           Live: delta is the stored chain delta (pricing.py default, A4).
           Daily: delta is computed by pricing.py from the row's TRADED close
           (implied vol on the trading_weighted_252 clock, Black-76 forward
           delta, forward from put-call parity of traded closes → carry → spot),
           only for rows with traded = true and close > 0; untraded rows have no
           delta and cannot be selected.
  wings    W = ceil_to_strike(1 % × spot, step).  Long put = highest listed strike
           ≤ short put − W; long call = lowest listed strike ≥ short call + W
           (template long_leg_rule).  No such strike → REJECTED_NO_VALID_STRIKES.
           The chosen long strike must also be PRICED for the source
           (daily: traded and close > 0) — if it is not, the selector does NOT
           move further out (allow_substitution = false) → REJECTED_NO_VALID_STRIKES.
  prices   live: sell legs at BID, buy legs at ASK (no mid, no ltp fallback).
           A leg without its trade-side quote → REJECTED_DATA_QUALITY (the
           strikes are valid; the quote is missing).  Daily: the traded CLOSE,
           labelled "close (EOD, not executable)".

Outputs: CondorCandidate with target / actual DTE, target / actual wing,
deltas, per-leg prices by side with their source and tier, net credit,
contractual max loss (risk_profile.classify_structure), breakevens and net
greeks (pricing.aggregate_greeks, when every leg has greeks).
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping, Optional, Protocol, Sequence

import pytz

from backend.quant.contracts import ceil_to_strike, contract_lot_size, is_on_strike_grid, listed_strike_step

from .schema import StrategyTemplate
from .status import Status

IST = pytz.timezone("Asia/Kolkata")

SOURCE_LIVE = "live_snapshot"
SOURCE_DAILY = "nse_bhavcopy"
TIER_LIVE = "TIER_B_SNAPSHOT"
TIER_DAILY = "TIER_B_DAILY"
LABEL_DERIVED_EOD = "DERIVED-EOD"
LIVE_TIER_NOTE = ("TIER_B_SNAPSHOT: level-1 top of book from the NSE website scrape, sampled every "
                  "~5–30 min; no per-quote timestamp, no depth")
DAILY_TIER_NOTE = ("TIER_B_DAILY / DERIVED-EOD: NSE bhavcopy end-of-day closes; no bid/ask, no intraday "
                   "path; NOT a test of the intraday decision-time rule")
DAILY_PRICE_LABEL = "close (EOD, not executable)"

_EPS = 1e-9
ROLES = ("short_put", "long_put", "short_call", "long_call")
_ROLE_SIDE = {"short_put": ("sell", "PE"), "long_put": ("buy", "PE"),
              "short_call": ("sell", "CE"), "long_call": ("buy", "CE")}


# ── chain model (the adapter output) ──────────────────────────────────────────

@dataclass(frozen=True)
class ChainQuote:
    strike: float
    opt_type: str                            # "PE" | "CE"
    delta: Optional[float] = None
    gamma: Optional[float] = None
    vega: Optional[float] = None
    theta: Optional[float] = None
    iv: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    bid_qty: Optional[int] = None
    ask_qty: Optional[int] = None
    ltp: Optional[float] = None
    close: Optional[float] = None
    volume: Optional[int] = None
    traded: Optional[bool] = None            # bhavcopy flag; None for live rows
    delta_source: str = ""
    lot_size: Optional[int] = None           # exchange-printed lot (UDiFF NewBrdLotQty); None if not printed


@dataclass(frozen=True)
class ExpiryChain:
    expiry: dt.date
    rows: tuple[ChainQuote, ...]
    forward: Optional[float] = None
    forward_source: Optional[str] = None
    T_years: Optional[float] = None
    snapshot_id: Optional[int] = None
    captured_ts_ist: Optional[dt.datetime] = None
    data_ts_ist: Optional[dt.datetime] = None
    fetched_ts_ist: Optional[dt.datetime] = None
    notes: tuple[str, ...] = ()
    # live: the snapshot's stored weekend weight (the T_years = dte_eff clock);
    # informational (v5 T_used conformance check, A17)
    weekend_weight: Optional[float] = None

    @property
    def strikes(self) -> tuple[float, ...]:
        return tuple(sorted({float(r.strike) for r in self.rows}))

    def row(self, strike: float, opt_type: str) -> Optional[ChainQuote]:
        for r in self.rows:
            if abs(r.strike - strike) < _EPS and r.opt_type == opt_type:
                return r
        return None


@dataclass(frozen=True)
class SessionChain:
    source: str                              # SOURCE_LIVE | SOURCE_DAILY
    data_tier: str                           # TIER_LIVE | TIER_DAILY
    session_date: dt.date
    listed_expiries: tuple[dt.date, ...]
    listed_expiries_source: str
    chains: Mapping[dt.date, ExpiryChain]
    spot: Optional[float] = None
    spot_source: Optional[str] = None
    as_of: Optional[dt.datetime] = None      # when the prices were observed
    notes: tuple[str, ...] = ()

    @property
    def result_label(self) -> Optional[str]:
        return LABEL_DERIVED_EOD if self.source == SOURCE_DAILY else None


# ── output ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SelectedLeg:
    role: str
    side: str                                # "sell" | "buy"
    opt_type: str
    strike: float
    delta: Optional[float]
    delta_source: str
    price: Optional[float]                   # the price this leg trades at for the source
    price_side: str                          # "bid" | "ask" | "close"
    price_label: str
    source: str
    data_tier: str
    bid: Optional[float] = None
    ask: Optional[float] = None
    bid_qty: Optional[int] = None
    ask_qty: Optional[int] = None
    close: Optional[float] = None
    volume: Optional[int] = None
    traded: Optional[bool] = None
    iv: Optional[float] = None
    gamma: Optional[float] = None
    vega: Optional[float] = None
    theta: Optional[float] = None
    qty: int = 1


@dataclass
class CondorCandidate:
    source: str
    data_tier: str
    result_label: Optional[str]
    session_date: dt.date
    decision_ts_ist: dt.datetime
    status: Optional[Status]                 # None = a complete structure was selected
    reason: str
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    as_of: Optional[dt.datetime] = None
    listed_expiries_source: Optional[str] = None
    expiry: Optional[dt.date] = None
    target_dte: Optional[int] = None
    actual_dte: Optional[int] = None
    expiries_in_window: tuple = ()
    spot: Optional[float] = None
    spot_source: Optional[str] = None
    forward: Optional[float] = None
    forward_source: Optional[str] = None
    strike_step_spec: Optional[float] = None
    strike_step_listed: Optional[float] = None
    listed_strikes: tuple[float, ...] = ()
    wing_target_pts: Optional[float] = None
    wing_actual_pts: dict = field(default_factory=dict)
    delta_deviation: dict = field(default_factory=dict)
    legs: dict = field(default_factory=dict)              # role -> SelectedLeg
    net_credit_pts: Optional[float] = None
    net_credit_basis: Optional[str] = None
    contractual_max_loss_pts: Optional[float] = None
    max_loss_inr_per_lot: Optional[float] = None
    lot_size: Optional[int] = None
    lot_size_source: Optional[str] = None
    multiplier: Optional[float] = None
    breakevens: list = field(default_factory=list)
    net_greeks: Optional[dict] = None
    snapshot_id: Optional[int] = None
    data_ts_ist: Optional[dt.datetime] = None
    fetched_ts_ist: Optional[dt.datetime] = None

    @property
    def selected(self) -> bool:
        return self.status is None

    @property
    def outcome(self) -> str:
        return "SELECTED" if self.status is None else self.status.value

    @property
    def strikes(self) -> dict:
        return {r: self.legs[r].strike for r in ROLES if r in self.legs}

    def to_evaluation_candidate(self, est_round_trip_costs_inr_per_lot: Optional[float] = None):
        """An evaluate.Candidate.  Bid / ask are copied only where the source has
        them (live); a daily candidate carries bid = ask = None, so the
        evaluator's leg-quote gate rejects it — a close is never a bid or ask."""
        from .evaluate import Candidate, LegQuote
        if len(self.legs) != 4 or self.expiry is None:
            return None
        legs = tuple(LegQuote(side=l.side, opt_type=l.opt_type, strike=l.strike, qty=l.qty,
                              bid=l.bid, ask=l.ask, delta=l.delta, bid_qty=l.bid_qty, ask_qty=l.ask_qty)
                     for l in (self.legs[r] for r in ROLES))
        return Candidate(expiry=self.expiry, legs=legs,
                         est_round_trip_costs_inr_per_lot=est_round_trip_costs_inr_per_lot,
                         source=f"rules.select:{self.source}")

    def to_dict(self) -> dict:
        def conv(v):
            if isinstance(v, (dt.datetime, dt.date)):
                return v.isoformat()
            if isinstance(v, Status):
                return v.value
            if isinstance(v, dict):
                return {k: conv(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [conv(x) for x in v]
            if isinstance(v, SelectedLeg):
                return conv(asdict(v))
            return v
        d = {k: conv(getattr(self, k)) for k in self.__dataclass_fields__}
        d["outcome"] = self.outcome
        return d


# ── pure helpers ───────────────────────────────────────────────────────────────

def _finite(x: Any) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(float(x))


def otm_bounds(spot: Optional[float], forward: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    """(put strikes must be < lo, call strikes must be > hi): OTM against BOTH
    the spot and the forward when both are known."""
    refs = [float(x) for x in (spot, forward) if _finite(x) and x > 0]
    if not refs:
        return None, None
    return min(refs), max(refs)


def is_otm(opt_type: str, strike: float, spot: Optional[float], forward: Optional[float]) -> bool:
    lo, hi = otm_bounds(spot, forward)
    if lo is None:
        return False
    return strike < lo if opt_type == "PE" else strike > hi


def _priced_daily(r: ChainQuote) -> bool:
    return bool(r.traded) and _finite(r.close) and r.close > 0 and (r.volume is None or r.volume > 0)


def nearest_otm_short(rows: Iterable[ChainQuote], opt_type: str, spot: Optional[float],
                      forward: Optional[float], target_abs_delta: float, *,
                      require_daily_price: bool = False) -> tuple[Optional[ChainQuote], Optional[float], list[str]]:
    """The OTM row of `opt_type` whose |delta| is nearest the target.

    Returns (row, deviation, notes).  Rows without a finite delta of the right
    sign are not candidates.  Tie (equal deviation to 1e-9) → smaller |delta|
    (further OTM), noted."""
    notes: list[str] = []
    cands = []
    for r in rows:
        if r.opt_type != opt_type or not _finite(r.delta):
            continue
        if require_daily_price and not _priced_daily(r):
            continue
        if not is_otm(opt_type, r.strike, spot, forward):
            continue
        if (opt_type == "PE" and r.delta >= 0) or (opt_type == "CE" and r.delta <= 0):
            notes.append(f"{opt_type} {r.strike:g} delta {r.delta} has the wrong sign: not a candidate")
            continue
        cands.append(r)
    if not cands:
        return None, None, notes
    key = lambda r: (round(abs(abs(r.delta) - target_abs_delta), 9), abs(r.delta))   # noqa: E731
    cands.sort(key=key)
    best = cands[0]
    if len(cands) > 1 and key(cands[1])[0] == key(best)[0]:
        notes.append(f"delta tie for {opt_type}: {best.strike:g} (|Δ| {abs(best.delta):.4f}) and "
                     f"{cands[1].strike:g} (|Δ| {abs(cands[1].delta):.4f}) are equally near "
                     f"{target_abs_delta}; the further-OTM strike {best.strike:g} is taken")
    return best, abs(abs(best.delta) - target_abs_delta), notes


def wing_strike(listed: Sequence[float], short_strike: float, width: float, opt_type: str) -> Optional[float]:
    """Nearest listed strike at least `width` beyond the short (template long_leg_rule)."""
    if opt_type == "PE":
        return max((k for k in listed if k <= short_strike - width + _EPS), default=None)
    return min((k for k in listed if k >= short_strike + width - _EPS), default=None)


def _decision_session(decision_ts: dt.datetime) -> dt.date:
    if decision_ts.tzinfo is None:
        raise ValueError("decision_ts must be timezone-aware (Asia/Kolkata)")
    return decision_ts.astimezone(IST).date()


# ── the selector ───────────────────────────────────────────────────────────────

def select_condor(chain: SessionChain, decision_ts: dt.datetime, spot: Optional[float],
                  template: StrategyTemplate, spec: Any) -> CondorCandidate:
    """Select the IRON_CONDOR_V1 structure for one session from a stored chain.

    `spec`  the DATED contract spec for the session (contracts.spec_for(...,
            as_of=session)); only .strike_step, .lot_size and .multiplier are read.
    `spot`  spot at decision (live) / underlying close (daily); None → the chain's.
    """
    from backend.quant import pricing
    from backend.quant.risk_profile import classify_structure
    from .evaluate import select_expiry

    session = _decision_session(decision_ts)
    if session != chain.session_date:
        raise ValueError(f"decision_ts {decision_ts.isoformat()} is not on chain session {chain.session_date}")
    if spot is None:
        spot = chain.spot
    tdte, tst, tw = template.dte, template.strikes, template.wings
    out = CondorCandidate(
        source=chain.source, data_tier=chain.data_tier, result_label=chain.result_label,
        session_date=session, decision_ts_ist=decision_ts, status=None, reason="",
        as_of=chain.as_of, listed_expiries_source=chain.listed_expiries_source,
        target_dte=tdte.target_calendar_days, spot=spot, spot_source=chain.spot_source,
        lot_size=getattr(spec, "lot_size", None), multiplier=getattr(spec, "multiplier", None),
        notes=list(chain.notes) + [LIVE_TIER_NOTE if chain.source == SOURCE_LIVE else DAILY_TIER_NOTE],
    )

    def reject(status: Status, reason: str) -> CondorCandidate:
        out.status = status
        out.reason = reason
        out.reasons.append(reason)
        return out

    # expiry
    ch = select_expiry(session, chain.listed_expiries, tdte)
    out.expiries_in_window = tuple((e.isoformat(), d) for e, d in ch.in_window)
    if ch.status is not None:
        return reject(Status(tdte.no_eligible_status), ch.reason)
    out.expiry, out.actual_dte = ch.expiry, ch.dte
    ec = chain.chains.get(ch.expiry)
    if ec is None or not ec.rows:
        return reject(Status(template.data_quality.data_quality_status),
                      f"selected expiry {ch.expiry} (DTE {ch.dte}) is listed ({chain.listed_expiries_source}) "
                      f"but no chain for it was stored for this session")
    # every stamp the expiry's chain carries must be on the decision session
    # (a SessionChain for day D must not carry another day's snapshot)
    for what, ts in (("captured", ec.captured_ts_ist), ("exchange data", ec.data_ts_ist)):
        if ts is not None and (ts.tzinfo is None or ts.astimezone(IST).date() != session):
            return reject(Status(template.data_quality.data_quality_status),
                          f"chain for {ch.expiry}: {what} timestamp {ts.isoformat()} is not on the decision "
                          f"session {session}" + (" (timezone-naive)" if ts.tzinfo is None else ""))
    out.forward, out.forward_source = ec.forward, ec.forward_source
    out.snapshot_id, out.data_ts_ist, out.fetched_ts_ist = ec.snapshot_id, ec.data_ts_ist, ec.fetched_ts_ist
    out.notes.extend(ec.notes)
    if ec.captured_ts_ist is not None:
        out.as_of = ec.captured_ts_ist

    if not (_finite(spot) and spot > 0):
        return reject(Status(template.data_quality.data_quality_status),
                      f"spot at decision unavailable ({spot!r}): wing width cannot be set")

    # strike interval (A3)
    listed = ec.strikes
    out.listed_strikes = listed
    spec_step = getattr(spec, "strike_step", None)
    lst_step = listed_strike_step(listed) if listed else None
    out.strike_step_spec, out.strike_step_listed = spec_step, lst_step
    dq = Status(tst.strike_interval_mismatch_status)
    if spec_step is None or lst_step is None or abs(float(spec_step) - float(lst_step)) > _EPS:
        return reject(dq, f"strike interval: dated contract spec {spec_step} vs listed grid {lst_step} "
                          f"for {ch.expiry} (A3: mismatch or missing)")
    off = [k for k in listed if not is_on_strike_grid(k, spec_step)]
    if off:
        return reject(dq, f"{len(off)} listed strike(s) off the {spec_step:g} grid (e.g. {off[0]:g}) (A3)")

    # lot size of the selected expiry: dated spec, cross-checked with the lot the
    # exchange printed for the series (UDiFF bhavcopy); during a lot-size
    # transition the printed lot decides (contracts.contract_lot_size)
    cl = contract_lot_size(spec, ch.expiry, (r.lot_size for r in ec.rows), session=session)
    out.lot_size, out.lot_size_source = cl.lot_size, cl.source
    if cl.mismatch:
        return reject(Status(template.data_quality.data_quality_status),
                      f"lot size: {cl.mismatch} (dated contract spec cross-checked with the exchange-printed lot)")
    if cl.lot_size is None:
        out.notes.append(f"lot size unknown: {cl.source}")

    # shorts
    daily = chain.source == SOURCE_DAILY
    tgt, tol = tst.short_abs_delta_target, tst.short_abs_delta_max_deviation
    nsv = Status(tst.no_valid_status)
    picks: dict[str, ChainQuote] = {}
    for role, ot in (("short_put", "PE"), ("short_call", "CE")):
        row, dev, notes = nearest_otm_short(ec.rows, ot, spot, ec.forward, tgt, require_daily_price=daily)
        out.notes.extend(notes)
        if row is None:
            return reject(nsv, f"no OTM {ot} with a {'computable' if daily else 'stored'} delta "
                               f"({tst.delta_convention}) for {ch.expiry}")
        out.delta_deviation[role] = dev
        if dev > tol + _EPS:
            return reject(nsv, f"{role}: nearest OTM {ot} {row.strike:g} has |delta| {abs(row.delta):.4f}, "
                               f"{dev:.4f} from {tgt} (max {tol})")
        picks[role] = row

    # wings
    W = ceil_to_strike(tw.width_frac_of_spot * float(spot), spec_step)
    out.wing_target_pts = W
    for role, short_role, ot in (("long_put", "short_put", "PE"), ("long_call", "short_call", "CE")):
        k = wing_strike(listed, picks[short_role].strike, W, ot)
        if k is None:
            return reject(nsv, f"{role}: no listed {ot} strike at least {W:g} beyond short "
                               f"{picks[short_role].strike:g} (no substitution)")
        row = ec.row(k, ot)
        if row is None:
            return reject(nsv, f"{role}: strike {k:g} listed but no {ot} row (no substitution)")
        if daily and not _priced_daily(row):
            # informational marker (not a dataclass field, so the candidate's
            # dict shape and its status are unchanged): the DAILYRESEARCH
            # evaluator reports this case as REJECTED_LIQUIDITY (R1)
            out.untraded_leg = role
            return reject(nsv,f"{role}: {ot} {k:g} has no traded close (volume {row.volume}, traded "
                               f"{row.traded}): a zero-volume row is not a price; no substitution")
        picks[role] = row
    out.wing_actual_pts = {"put": picks["short_put"].strike - picks["long_put"].strike,
                           "call": picks["long_call"].strike - picks["short_call"].strike}
    if not (picks["long_put"].strike < picks["short_put"].strike < picks["short_call"].strike
            < picks["long_call"].strike):
        return reject(nsv, "strikes not ordered long put < short put < short call < long call")

    # leg prices by side
    missing_quote: list[str] = []
    for role in ROLES:
        side, ot = _ROLE_SIDE[role]
        r = picks[role]
        if daily:
            px, pside, plabel = r.close, "close", DAILY_PRICE_LABEL
        else:
            pside = "bid" if side == "sell" else "ask"
            px = r.bid if side == "sell" else r.ask
            plabel = f"{pside} (snapshot top of book)"
            if not (_finite(px) and px > 0):
                missing_quote.append(f"{role} {ot} {r.strike:g} has no {pside} ({px!r})")
                px = None
        out.legs[role] = SelectedLeg(
            role=role, side=side, opt_type=ot, strike=float(r.strike), delta=r.delta,
            delta_source=r.delta_source, price=px, price_side=pside, price_label=plabel,
            source=chain.source, data_tier=chain.data_tier, bid=r.bid, ask=r.ask,
            bid_qty=r.bid_qty, ask_qty=r.ask_qty, close=r.close, volume=r.volume, traded=r.traded,
            iv=r.iv, gamma=r.gamma, vega=r.vega, theta=r.theta)

    legs_list = [{"strike": l.strike, "opt_type": l.opt_type, "action": l.side, "qty": l.qty}
                 for l in out.legs.values()]
    rows_by_key = {(l.strike, l.opt_type): picks[l.role] for l in out.legs.values()}
    g = pricing.aggregate_greeks(legs_list, rows_by_key)
    if all(_finite(getattr(picks[r], x)) for r in ROLES for x in ("delta", "gamma", "vega", "theta")):
        out.net_greeks = {k: g[k] for k in ("delta", "gamma", "vega", "theta")}
        out.net_greeks["basis"] = ("stored chain greeks" if not daily
                                   else "pricing.py greeks at the IV implied by each traded close")
    else:
        out.notes.append("net greeks unavailable: not every leg has stored delta/gamma/vega/theta")

    if missing_quote:
        return reject(Status(template.data_quality.data_quality_status),
                      "valid strikes but no executable quote: " + "; ".join(missing_quote))

    credit = sum((l.price if l.side == "sell" else -l.price) for l in out.legs.values())
    out.net_credit_pts = credit
    out.net_credit_basis = ("sell at bid, buy at ask (snapshot)" if not daily
                            else "sell / buy at traded EOD close (DERIVED-EOD, not executable)")
    rp = classify_structure(legs_list, credit, spot=spot)
    out.contractual_max_loss_pts = rp.contractual_max_loss
    out.breakevens = [float(b) for b in rp.breakevens]
    if rp.contractual_max_loss is not None and out.lot_size:
        out.max_loss_inr_per_lot = rp.contractual_max_loss * out.lot_size * (out.multiplier or 1.0)
    elif not out.lot_size:
        out.notes.append(f"lot size unknown ({out.lot_size_source or 'not in the dated contract spec'}): "
                         f"max loss in ₹ per lot unavailable")
    out.reason = (f"{ch.expiry} DTE {ch.dte}: {picks['long_put'].strike:g}/{picks['short_put'].strike:g}PE "
                  f"{picks['short_call'].strike:g}/{picks['long_call'].strike:g}CE, wing target {W:g}")
    return out


# ── adapters ───────────────────────────────────────────────────────────────────

class ChainAdapter(Protocol):
    source: str

    def sessions(self, start: Optional[dt.date] = None, end: Optional[dt.date] = None) -> list[dt.date]: ...

    def load(self, session_date: dt.date, decision_ts: dt.datetime) -> SessionChain: ...


def _session_close() -> dt.time:
    from backend.feed.calendar import SESSION_CLOSE
    return SESSION_CLOSE


def _parse_ts(s: Optional[str]) -> Optional[dt.datetime]:
    if not s:
        return None
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = IST.localize(t)
    return t.astimezone(IST)


def _q(bind, sql: str, params: Optional[dict] = None) -> list:
    from sqlalchemy import text
    with bind.connect() as c:
        return list(c.execute(text(sql), params or {}).fetchall())


class BhavcopyAdapter:
    """fo_bhavcopy_row → SessionChain (TIER_B_DAILY, DERIVED-EOD).

    Underlying: the UDiFF UndrlygPric when present on the day's rows, else the
    daily_ohlc close for that date, else none (→ REJECTED_DATA_QUALITY at the
    wing step).  Delta: pricing.py from the traded close; only OTM rows (vs
    underlying and forward) with traded = true and close > 0 are solved."""
    source = SOURCE_DAILY

    def __init__(self, bind, symbol: str = "NIFTY", r: Optional[float] = None, q: Optional[float] = None):
        self.bind, self.symbol = bind, symbol
        self.r, self.q = r, q

    def sessions(self, start=None, end=None) -> list[dt.date]:
        rows = _q(self.bind, "SELECT DISTINCT trade_date FROM fo_bhavcopy_row WHERE symbol = :s "
                             "AND trade_date >= :a AND trade_date <= :b ORDER BY trade_date",
                  {"s": self.symbol, "a": (start or dt.date(1900, 1, 1)).isoformat(),
                   "b": (end or dt.date(2999, 1, 1)).isoformat()})
        return [dt.date.fromisoformat(r[0]) for r in rows]

    def listed_expiries(self, session_date: dt.date) -> tuple[dt.date, ...]:
        rows = _q(self.bind, "SELECT DISTINCT expiry FROM fo_bhavcopy_row WHERE symbol = :s AND trade_date = :d",
                  {"s": self.symbol, "d": session_date.isoformat()})
        return tuple(sorted(dt.date.fromisoformat(r[0]) for r in rows))

    def _underlying(self, session_date: dt.date) -> tuple[Optional[float], Optional[str], list[str]]:
        notes: list[str] = []
        rows = _q(self.bind, "SELECT underlying_price, COUNT(*) FROM fo_bhavcopy_row WHERE symbol = :s AND "
                             "trade_date = :d AND underlying_price IS NOT NULL GROUP BY 1 ORDER BY 2 DESC",
                  {"s": self.symbol, "d": session_date.isoformat()})
        if rows:
            if len(rows) > 1:
                notes.append(f"{len(rows)} distinct UndrlygPric values on the day; the most common is used")
            return float(rows[0][0]), "bhavcopy UDiFF UndrlygPric (EOD)", notes
        rows = _q(self.bind, "SELECT close FROM daily_ohlc WHERE symbol = :s AND date = :d",
                  {"s": self.symbol, "d": session_date.isoformat()})
        if rows and rows[0][0] is not None:
            return float(rows[0][0]), "daily_ohlc close (yfinance ^NSEI, EOD)", notes
        return None, None, ["no underlying price for the day (no UndrlygPric, no daily_ohlc close)"]

    def expiry_chain(self, session_date: dt.date, expiry: dt.date, spot: Optional[float]) -> ExpiryChain:
        from backend.quant import pricing
        raw = _q(self.bind, "SELECT strike, opt_type, close, volume, traded, lot_size FROM fo_bhavcopy_row "
                            "WHERE symbol = :s AND trade_date = :d AND expiry = :e",
                 {"s": self.symbol, "d": session_date.isoformat(), "e": expiry.isoformat()})
        raw = [tuple(x) for x in raw]
        printed_lot = {(float(x[0]), x[1]): (int(x[5]) if x[5] is not None else None) for x in raw}
        rows = [x[:5] for x in raw]
        notes: list[str] = []
        as_of = dt.datetime.combine(session_date, pricing.EXPIRY_CLOSE_IST)     # naive IST, EOD
        T = pricing.time_to_expiry(as_of, expiry)
        r = pricing.resolve_rate(self.r)
        q = pricing.default_dividend_yield() if self.q is None else self.q
        traded = [(float(k), ot, float(c)) for k, ot, c, v, tr in rows
                  if tr and c is not None and c > 0 and (v is None or v > 0)]
        ce = {k: c for k, ot, c in traded if ot == "CE"}
        pe = {k: c for k, ot, c in traded if ot == "PE"}
        F = fsrc = None
        if spot and T > 0:
            fr = pricing.forward(sorted(set(ce) | set(pe)), ce, pe, T=T, r=r, q=q, spot=spot)
            F, fsrc = fr.forward, f"{fr.source} (traded EOD closes, {fr.n_pairs} pairs)"
        out: list[ChainQuote] = []
        n_solved = 0
        for k, ot, c, v, tr in rows:
            k = float(k)
            is_tr = bool(tr) and c is not None and c > 0 and (v is None or v > 0)
            delta = gamma = vega = theta = iv = None
            if is_tr and F and T > 0 and is_otm(ot, k, spot, F):
                iv = pricing.implied_vol(F, k, T, r, float(c), ot)
                if iv is not None:
                    pr = pricing.price_option(F, k, T, r, iv, ot)
                    delta, gamma, vega, theta = pr.delta, pr.gamma, pr.vega, pr.theta
                    n_solved += 1
            out.append(ChainQuote(strike=k, opt_type=ot, delta=delta, gamma=gamma, vega=vega, theta=theta,
                                  iv=iv, close=float(c) if c is not None else None,
                                  volume=int(v) if v is not None else None, traded=bool(tr),
                                  lot_size=printed_lot.get((k, ot)),
                                  delta_source=("pricing.py black76 forward delta, IV from traded close, "
                                                "trading_weighted_252" if delta is not None else "")))
        notes.append(f"daily delta: {n_solved} OTM traded rows solved; T={T:.5f} on trading_weighted_252 "
                     f"(holiday list in feed/calendar.py covers 2025–2027; delta depends on σ√T, which the "
                     f"IV solve preserves, so the clock choice barely moves it)")
        return ExpiryChain(expiry=expiry, rows=tuple(out), forward=F, forward_source=fsrc, T_years=T,
                           captured_ts_ist=IST.localize(as_of), notes=tuple(notes))

    def load(self, session_date: dt.date, decision_ts: dt.datetime, *, template: Optional[StrategyTemplate] = None
             ) -> SessionChain:
        """All listed expiries; the chain is built only for the expiry the DTE
        rule selects (when `template` is given), else for every expiry."""
        from .evaluate import select_expiry
        listed = self.listed_expiries(session_date)
        spot, ssrc, notes = self._underlying(session_date)
        if template is not None:
            ch = select_expiry(session_date, listed, template.dte)
            want = [ch.expiry] if ch.expiry else []
        else:
            want = list(listed)
        chains = {e: self.expiry_chain(session_date, e, spot) for e in want}
        return SessionChain(source=SOURCE_DAILY, data_tier=TIER_DAILY, session_date=session_date,
                            listed_expiries=listed, listed_expiries_source="nse_bhavcopy (exchange listing)",
                            chains=chains, spot=spot, spot_source=ssrc,
                            as_of=IST.localize(dt.datetime.combine(session_date, _session_close())),
                            notes=tuple(notes))


class LiveSnapshotAdapter:
    """chain_snapshot + chain_row → SessionChain (TIER_B_SNAPSHOT).

    Each expiry is a separate snapshot.  For each captured expiry the snapshot
    used is the FIRST one at or after the decision instant within
    +window_min; failing that, the LAST one before it within −window_min
    (labelled `before_decision`: evaluate_session's data_quality gate checks
    the selected snapshot's own captured/data stamps against I6 — at/after
    the decision, same session, within data_quality.decision_lag_bound_s —
    and rejects such quotes; select_condor alone does not).
    Holidays (feed.calendar) and failed snapshots are excluded (A13: filtered,
    never deleted).  Listed expiries: the exchange listing for the day from
    `exchange_listing` (a BhavcopyAdapter) when it has the day, else the
    captured expiries (labelled: may be incomplete)."""
    source = SOURCE_LIVE

    def __init__(self, bind, symbol: str = "NIFTY", window_min: int = 15,
                 exchange_listing: Optional[BhavcopyAdapter] = None):
        self.bind, self.symbol, self.window = bind, symbol, dt.timedelta(minutes=window_min)
        self.exchange_listing = exchange_listing

    def sessions(self, start=None, end=None) -> list[dt.date]:
        from backend.feed.calendar import is_trading_day
        rows = _q(self.bind, "SELECT DISTINCT substr(ts_ist, 1, 10) FROM chain_snapshot WHERE symbol = :s "
                             "AND status = 'ok' ORDER BY 1", {"s": self.symbol})
        out = []
        for (d,) in rows:
            day = dt.date.fromisoformat(d)
            if (start and day < start) or (end and day > end) or not is_trading_day(day):
                continue
            out.append(day)
        return out

    def _pick_snapshots(self, session_date: dt.date, decision_ts: dt.datetime) -> dict[dt.date, tuple]:
        lo = (decision_ts - self.window).astimezone(IST)
        hi = (decision_ts + self.window).astimezone(IST)
        # dte_eff / weekend_weight (v5, A17): the T the snapshot's iv_own was
        # solved with (quant/pipeline), carried as ExpiryChain.T_years.  A DB
        # without the columns (old test fixtures) gives None (v5 gate unavailable).
        if not hasattr(self, "_has_clock_cols"):
            try:
                from sqlalchemy import inspect as _insp
                cols = {c["name"] for c in _insp(self.bind).get_columns("chain_snapshot")}
            except Exception:
                cols = set()
            self._has_clock_cols = {"dte_eff", "weekend_weight"} <= cols
        extra = ", dte_eff, weekend_weight" if self._has_clock_cols else ", NULL, NULL"
        rows = _q(self.bind, "SELECT id, ts_ist, expiry, spot, forward, data_ts_ist, fetched_ts_ist" + extra +
                             " FROM chain_snapshot WHERE symbol = :s AND status = 'ok' AND substr(ts_ist,1,10) = :d",
                  {"s": self.symbol, "d": session_date.isoformat()})
        by_exp: dict[dt.date, list] = {}
        for sid, ts, exp, spot, fwd, dts, fts, dte_eff, ww in rows:
            t = _parse_ts(ts)
            if t is None or not (lo <= t <= hi):
                continue
            by_exp.setdefault(dt.date.fromisoformat(exp), []).append((t, sid, spot, fwd, dts, fts, dte_eff, ww))
        pick = {}
        for e, lst in by_exp.items():
            after = sorted(x for x in lst if x[0] >= decision_ts)
            before = sorted(x for x in lst if x[0] < decision_ts)
            if after:
                pick[e] = after[0] + ("at_or_after_decision",)
            elif before:
                pick[e] = before[-1] + ("before_decision",)
        return pick

    def load(self, session_date: dt.date, decision_ts: dt.datetime, *, template=None) -> SessionChain:
        picks = self._pick_snapshots(session_date, decision_ts)
        chains: dict[dt.date, ExpiryChain] = {}
        spots = []
        for e, (t, sid, spot, fwd, dts, fts, dte_eff, ww, pos) in picks.items():
            rows = _q(self.bind, "SELECT strike, opt_type, bid, ask, bid_qty, ask_qty, ltp, volume, iv_own, "
                                 "delta, gamma, vega, theta FROM chain_row WHERE snapshot_id = :i", {"i": sid})
            q = tuple(ChainQuote(strike=float(k), opt_type=ot, bid=b, ask=a, bid_qty=bq, ask_qty=aq, ltp=l,
                                 volume=v, iv=iv, delta=d, gamma=g, vega=vg, theta=th,
                                 delta_source="stored chain_row.delta (pricing.py default, A4)" if d is not None else "")
                      for k, ot, b, a, bq, aq, l, v, iv, d, g, vg, th in rows)
            chains[e] = ExpiryChain(expiry=e, rows=q, forward=fwd, forward_source="chain_snapshot.forward",
                                    snapshot_id=sid, captured_ts_ist=t, data_ts_ist=_parse_ts(dts),
                                    fetched_ts_ist=_parse_ts(fts),
                                    T_years=float(dte_eff) if dte_eff is not None else None,
                                    weekend_weight=float(ww) if ww is not None else None,
                                    notes=(f"snapshot {sid} captured {t.isoformat()} ({pos})",))
            if spot:
                spots.append((abs((t - decision_ts).total_seconds()), spot))
        listed: tuple[dt.date, ...] = ()
        lsrc = ""
        if self.exchange_listing is not None:
            listed = self.exchange_listing.listed_expiries(session_date)
            lsrc = "nse_bhavcopy (exchange listing for the day)"
        if not listed:
            listed = tuple(sorted(chains))
            lsrc = "captured snapshots in the decision window (may be incomplete)"
        spot = min(spots)[1] if spots else None
        return SessionChain(source=SOURCE_LIVE, data_tier=TIER_LIVE, session_date=session_date,
                            listed_expiries=listed, listed_expiries_source=lsrc, chains=chains,
                            spot=spot, spot_source="chain_snapshot.spot (snapshot nearest the decision)",
                            as_of=decision_ts)


def select_for_session(adapter, session_date: dt.date, template: StrategyTemplate, spec: Any,
                       decision_ts: Optional[dt.datetime] = None) -> CondorCandidate:
    """Load the session's chain through `adapter` and run select_condor at the
    template decision time (entry.decision_time: 10:00:00 IST in version 1,
    15:00:00 IST in version 2)."""
    if decision_ts is None:
        h, m, s = (int(x) for x in template.entry.decision_time.split(":"))
        decision_ts = IST.localize(dt.datetime.combine(session_date, dt.time(h, m, s)))
    chain = adapter.load(session_date, decision_ts, template=template)
    return select_condor(chain, decision_ts, None, template, spec)


__all__ = [
    "ChainQuote", "ExpiryChain", "SessionChain", "SelectedLeg", "CondorCandidate", "ChainAdapter",
    "BhavcopyAdapter", "LiveSnapshotAdapter", "select_condor", "select_for_session",
    "nearest_otm_short", "wing_strike", "is_otm", "otm_bounds",
    "SOURCE_LIVE", "SOURCE_DAILY", "TIER_LIVE", "TIER_DAILY", "LABEL_DERIVED_EOD",
]
