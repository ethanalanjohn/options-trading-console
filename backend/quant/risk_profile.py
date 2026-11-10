"""
quant/risk_profile.py — generic, numeric risk classification of an option structure.

Pure functions, no DB and no strategy names: the classification comes from the
expiry payoff of the legs themselves, so a "jade lizard" with a naked put is
reported as undefined-risk on the downside no matter what it is called, and a
hand-built 3-leg structure gets the same treatment as a registry strategy.

Method
──────
The expiry payoff of a basket of vanilla options is piecewise linear in the
settlement price with kinks only at the strikes.  So evaluating it at

    0, every strike, and two points beyond the highest strike

is exact: every max/min on [0, ∞) sits on one of those nodes, every breakeven
lies on a segment between two of them, and the slope of the last segment tells
whether the loss keeps growing as the underlying rises.  On the downside the
settlement price is floored at 0, so a short put's loss is *theoretically*
finite (strike − credit) but *contractually* uncapped — there is no long
option that stops it.  Both numbers are reported.

Conventions
───────────
  • strikes / premiums in index points, per unit (one lot = qty 1)
  • net_credit > 0 for a credit structure, < 0 for a debit
  • losses are reported as positive numbers
  • action "buy" = long leg, "sell" = short leg; qty (or ratio) is a positive
    multiplier per leg
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Iterable, Optional, Sequence

_EPS = 1e-9

MAX_LOSS_KINDS = ("defined", "unlimited_upside", "unlimited_downside", "unlimited_both")
CATEGORIES = ("short_gamma", "long_gamma", "directional_credit",
              "directional_debit", "calendar", "other")


# ── leg normalisation ──────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Leg:
    strike: float
    opt_type: str     # CE | PE
    sign: float       # +1 long, -1 short  (already multiplied by qty)
    expiry: Optional[str] = None


def _field(obj: Any, *names: str, default: Any = None) -> Any:
    """Read the first present attribute/key among `names` from a dict or object."""
    for n in names:
        if isinstance(obj, dict):
            if n in obj and obj[n] is not None:
                return obj[n]
        else:
            v = getattr(obj, n, None)
            if v is not None:
                return v
    return default


def normalise_legs(legs: Iterable[Any]) -> list[_Leg]:
    """
    Accept legs as dicts or objects with  strike, opt_type (CE|PE, also
    call/put/C/P), action|side|direction (buy|sell, also long/short) and
    qty or ratio.
    Raises ValueError on anything it cannot interpret.
    """
    out: list[_Leg] = []
    for raw in legs:
        strike = float(_field(raw, "strike"))
        ot = str(_field(raw, "opt_type", "type", default="")).strip().upper()
        if ot in ("CE", "C", "CALL"):
            ot = "CE"
        elif ot in ("PE", "P", "PUT"):
            ot = "PE"
        else:
            raise ValueError(f"unknown opt_type {ot!r}")
        # `direction` is the key used by position legs_json
        act = str(_field(raw, "action", "side", "direction", default="")).strip().lower()
        if act in ("buy", "long", "b"):
            s = 1.0
        elif act in ("sell", "short", "s", "write"):
            s = -1.0
        else:
            raise ValueError(f"unknown action {act!r}")
        qty = float(_field(raw, "qty", "ratio", "quantity", default=1.0))
        if qty <= 0:
            raise ValueError(f"qty must be positive, got {qty}")
        expiry = _field(raw, "expiry")
        out.append(_Leg(strike, ot, s * qty, str(expiry) if expiry is not None else None))
    return out


# ── payoff ─────────────────────────────────────────────────────────────────────

def terminal_payoff(spot_T: float, legs: Iterable[Any], net_credit: float) -> float:
    """Expiry P&L (points, per unit) of the structure at settlement `spot_T`."""
    legs = list(legs)
    if not all(isinstance(l, _Leg) for l in legs):
        legs = normalise_legs(legs)
    pnl = float(net_credit)
    for leg in legs:
        if leg.opt_type == "CE":
            intrinsic = max(spot_T - leg.strike, 0.0)
        else:
            intrinsic = max(leg.strike - spot_T, 0.0)
        pnl += leg.sign * intrinsic
    return pnl


# ── result type ────────────────────────────────────────────────────────────────

@dataclass
class RiskProfile:
    max_loss_kind: str                     # defined | unlimited_upside | unlimited_downside | unlimited_both
    is_defined_risk: bool
    contractual_max_loss: Optional[float]  # finite only when a long leg caps every tail
    theoretical_max_loss: Optional[float]  # finite when the loss is bounded on [0, ∞); None when unlimited
    max_profit: Optional[float]            # None when unbounded (profit keeps growing with spot)
    max_profit_unbounded: bool
    breakevens: list[float]
    gamma_sign: int                        # +1 long gamma, -1 short gamma, 0 flat/unknown
    vega_sign: int
    greeks_source: str                     # "legs" | "structure"
    category: str                          # short_gamma | long_gamma | directional_credit | directional_debit | calendar | other
    slope_below: float                     # d(payoff)/d(spot) below the lowest strike
    slope_above: float                     # d(payoff)/d(spot) above the highest strike
    n_legs: int
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("contractual_max_loss", "theoretical_max_loss", "max_profit",
                  "slope_below", "slope_above"):
            if d[k] is not None:
                d[k] = round(float(d[k]), 4)
        d["breakevens"] = [round(float(b), 2) for b in self.breakevens]
        return d


# ── helpers ────────────────────────────────────────────────────────────────────

def _sign(v: float, tol: float = _EPS) -> int:
    if v > tol:
        return 1
    if v < -tol:
        return -1
    return 0


def _breakevens(nodes: list[float], vals: list[float]) -> list[float]:
    """Zero crossings of a piecewise-linear function sampled at its kinks."""
    bes: list[float] = []
    for i in range(len(nodes) - 1):
        x0, x1 = nodes[i], nodes[i + 1]
        y0, y1 = vals[i], vals[i + 1]
        if abs(y0) <= _EPS and abs(y1) <= _EPS:
            continue                                  # flat at zero: not a crossing
        if abs(y0) <= _EPS:
            bes.append(x0)
        elif abs(y1) <= _EPS:
            bes.append(x1)
        elif (y0 < 0) != (y1 < 0):
            bes.append(x0 - y0 * (x1 - x0) / (y1 - y0))
    out: list[float] = []
    for b in bes:
        if not out or abs(b - out[-1]) > 1e-6:
            out.append(float(b))
    return out


def _structural_greek_sign(legs: Sequence[_Leg], spot: Optional[float], net_credit: float) -> int:
    """
    Net gamma/vega sign without greeks: options near the money dominate both
    gamma and vega, so weight each leg by its proximity to spot.  If the
    structure is balanced (e.g. no spot given and strikes symmetric), fall
    back on the premium sign: net credit ⇒ net short options ⇒ short gamma.
    """
    if not legs:
        return 0
    if spot is None or spot <= 0:
        strikes = [l.strike for l in legs]
        spot = (min(strikes) + max(strikes)) / 2.0
    net = 0.0
    for l in legs:
        m = abs(l.strike - spot) / spot            # moneyness distance
        w = 1.0 / (1.0 + (m / 0.02) ** 2)          # ~ATM weight 1, 2 % OTM 0.5, 6 % OTM 0.1
        net += l.sign * w
    s = _sign(net, 1e-6)
    if s == 0:
        s = -_sign(net_credit)
    return s


def _greek_sign_from_legs(legs: Sequence[_Leg], values: Optional[Sequence[Optional[float]]]) -> Optional[int]:
    """Net sign of a per-leg greek (buy +, sell −); None if any leg lacks it."""
    if values is None or len(values) != len(legs):
        return None
    net = 0.0
    for l, v in zip(legs, values):
        if v is None:
            return None
        net += l.sign * float(v)
    return _sign(net, 1e-12)


# ── public entry point ─────────────────────────────────────────────────────────

def classify_structure(
    legs: Iterable[Any],
    net_credit: float,
    *,
    spot: Optional[float] = None,
    leg_gammas: Optional[Sequence[Optional[float]]] = None,
    leg_vegas: Optional[Sequence[Optional[float]]] = None,
) -> RiskProfile:
    """
    Classify an option structure purely from its legs and net premium.

    legs        — iterable of {strike, opt_type CE|PE, action buy|sell, qty|ratio}
                  (dicts or objects; optional per-leg `expiry` for calendars)
    net_credit  — premium received (+) or paid (−), points per unit
    spot        — optional, only used for the structural gamma/vega heuristic
    leg_gammas / leg_vegas — optional per-leg greeks (per unit, before qty) in
                  the same order as `legs`; used for the sign when complete
    """
    L = normalise_legs(legs)
    net_credit = float(net_credit)
    notes: list[str] = []

    if not L:
        return RiskProfile(
            max_loss_kind="defined", is_defined_risk=True,
            contractual_max_loss=max(-net_credit, 0.0),
            theoretical_max_loss=max(-net_credit, 0.0),
            max_profit=max(net_credit, 0.0), max_profit_unbounded=False,
            breakevens=[], gamma_sign=0, vega_sign=0, greeks_source="structure",
            category="other", slope_below=0.0, slope_above=0.0, n_legs=0,
            notes=["no legs"],
        )

    strikes = sorted({l.strike for l in L})
    k_min, k_max = strikes[0], strikes[-1]
    span = max(k_max - k_min, 0.5 * k_max, 1.0)

    # Exact nodes: 0, strikes, two points beyond the top strike.
    far1 = k_max + span
    far2 = k_max + 2.0 * span
    nodes = [0.0] + strikes + [far1, far2]
    vals = [terminal_payoff(x, L, net_credit) for x in nodes]

    slope_above = (vals[-1] - vals[-2]) / (far2 - far1)
    if k_min > 0:
        below_mid = 0.5 * k_min
        slope_below = (terminal_payoff(below_mid, L, net_credit) - vals[0]) / below_mid
    else:
        slope_below = 0.0

    # Loss is unbounded on the upside if the payoff keeps falling as spot rises;
    # it is contractually uncapped on the downside if it keeps falling as spot
    # drops towards 0 (the floor at 0 is the exchange's, not a long option's).
    up_unlimited = slope_above < -_EPS
    dn_uncapped  = slope_below > _EPS

    if up_unlimited and dn_uncapped:
        kind = "unlimited_both"
    elif up_unlimited:
        kind = "unlimited_upside"
    elif dn_uncapped:
        kind = "unlimited_downside"
    else:
        kind = "defined"
    is_defined = kind == "defined"

    # Max/min on [0, far1]: far1 already represents the whole tail when the
    # slope there is ≤ 0 (loss side) — beyond it the payoff only continues
    # linearly.  Use the nodes up to far1 for the finite extrema.
    core_vals = vals[:-1]                       # 0, strikes, far1
    worst = min(core_vals)
    best  = max(core_vals)

    theoretical: Optional[float]
    if up_unlimited:
        theoretical = None
    else:
        theoretical = max(-worst, 0.0)          # bounded loss on [0, ∞)
    contractual = theoretical if is_defined else None

    if slope_above > _EPS:
        max_profit: Optional[float] = None
        profit_unbounded = True
    else:
        max_profit = float(best)
        profit_unbounded = False

    # Breakevens on the finite part; the tails are linear so none hide beyond far1.
    bes = _breakevens(nodes[:-1], core_vals)

    # ── greeks sign ──────────────────────────────────────────────────────────
    g = _greek_sign_from_legs(L, leg_gammas)
    v = _greek_sign_from_legs(L, leg_vegas)
    if g is None or v is None:
        s = _structural_greek_sign(L, spot, net_credit)
        if g is None:
            g = s
        if v is None:
            v = s
        source = "structure"
    else:
        source = "legs"

    # ── category ─────────────────────────────────────────────────────────────
    expiries = {l.expiry for l in L if l.expiry is not None}
    tail_dn = vals[0]                           # settlement at 0
    if up_unlimited:
        tail_up = float("-inf")
    elif profit_unbounded:
        tail_up = float("inf")
    else:
        tail_up = vals[-2]                      # flat beyond the top strike

    if len(expiries) > 1:
        category = "calendar"
        notes.append("multi-expiry structure: payoff classified as if all legs settle together")
        # A long calendar (every short leg covered by a longer-dated long leg of
        # the same type and strike) risks only its debit; anything else cannot
        # be capped by an expiry payoff alone.
        # Coverage is by quantity, per (type, strike): selling two near-dated
        # calls against one far-dated call leaves one call naked.
        covered = True
        for s_leg in (l for l in L if l.sign < 0):
            same = [l for l in L if l.opt_type == s_leg.opt_type
                    and abs(l.strike - s_leg.strike) < 1e-9]
            short_qty = sum(-l.sign for l in same if l.sign < 0)
            latest_short = max((l.expiry or "") for l in same if l.sign < 0)
            long_qty = sum(l.sign for l in same if l.sign > 0
                           and (l.expiry or "") >= latest_short)
            if long_qty + 1e-9 < short_qty:
                covered = False
                break
        max_profit, profit_unbounded = None, False
        notes.append("calendar: max profit depends on the far leg's value at the near expiry")
        if covered and net_credit <= 0:
            kind = "defined"
            is_defined = True
            contractual = theoretical = -net_credit
        else:
            contractual = theoretical = None
            if is_defined:
                notes.append("short far-dated leg: cap not derivable from expiry payoff")
                is_defined = False
                kind = "unlimited_upside" if any(l.sign < 0 and l.opt_type == "CE" for l in L) \
                       else "unlimited_downside"
    else:
        # Neutral short-vol structures lose in BOTH tails and peak in between;
        # neutral long-vol structures win in both tails and trough in between;
        # anything that wins on one side and loses on the other is directional.
        # "Tail at the worst/best" is judged within a quarter of the payoff
        # range so an iron fly with slightly uneven wings stays neutral.
        rng = best - worst
        tol = 1e-6 * max(1.0, abs(best), abs(worst))
        band = 0.25 * rng
        both_tails_worst = (tail_dn <= worst + band) and (tail_up <= worst + band)
        both_tails_best  = (tail_dn >= best - band) and (tail_up >= best - band)
        if rng <= tol:
            category = "other"                   # flat payoff
        elif both_tails_worst:
            category = "short_gamma"
        elif both_tails_best:
            category = "long_gamma"
        else:
            category = "directional_credit" if net_credit > 0 else "directional_debit"

    return RiskProfile(
        max_loss_kind=kind,
        is_defined_risk=is_defined,
        contractual_max_loss=contractual,
        theoretical_max_loss=theoretical,
        max_profit=max_profit,
        max_profit_unbounded=profit_unbounded,
        breakevens=bes,
        gamma_sign=int(g),
        vega_sign=int(v),
        greeks_source=source,
        category=category,
        slope_below=float(slope_below),
        slope_above=float(slope_above),
        n_legs=len(L),
        notes=notes,
    )


def sizing_max_loss(rp: RiskProfile) -> float:
    """
    The number a position sizer should use: the contractual cap when there is
    one, else the theoretical bound (naked put: strike − credit), else +inf.
    """
    if rp.contractual_max_loss is not None:
        return float(rp.contractual_max_loss)
    if rp.theoretical_max_loss is not None:
        return float(rp.theoretical_max_loss)
    return float("inf")
