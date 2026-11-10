"""
quant/eligibility.py — ranking is not permission.

The composite score says which structure fits the environment *best*.  It
never says whether trading is appropriate at all, and a ranking always has a
winner — so a pure ranking can only ever answer "iron fly" or "iron condor",
never "stay out".  This module separates the two questions into five
independent layers, each with its own verdict and the reasons behind it:

  1. ranking             the existing composite score, informational only
  2. market_suitability  regime / VRP vs the candidate's payoff category
  3. trade_eligibility   hard gates: fresh data, liquid legs, defined risk,
                         positive credit, at least one lot, every leg priced
  4. portfolio_approval  room in the risk budget and the position count,
                         kill switch not active
  5. execution_approval  always PAPER_ONLY — live execution is disabled by
                         design in this project

A candidate's final verdict is the worst of its layers (RED > AMBER > GREEN).
NO_TRADE is the *portfolio-level* answer: when no candidate reaches GREEN or
AMBER, `no_trade(decisions)` aggregates the reasons of the best-ranked few so
the UI can say *why* there is nothing to do.

Everything here is pure: candidates, features, data status and portfolio
come in as plain objects/dicts and nothing touches the DB.  Thresholds come
from `cfg.eligibility` (settings.EligibilitySettings); every attribute is
read with a default so a partial namespace (tests) works.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable, Optional

from .definitions import to_vol_points
from .risk_profile import RiskProfile

GREEN, AMBER, RED, NO_TRADE = "GREEN", "AMBER", "RED", "NO_TRADE"
PAPER_ONLY = "PAPER_ONLY"
_ORDER = {GREEN: 0, AMBER: 1, RED: 2}

# Categories from risk_profile.classify_structure
_SHORT_VOL = ("short_gamma", "directional_credit")   # net sellers of options
_LONG_VOL = ("long_gamma",)
_DIRECTIONAL = ("directional_credit", "directional_debit")


# ── result types ───────────────────────────────────────────────────────────────

@dataclass
class Layer:
    name: str
    verdict: str                       # GREEN | AMBER | RED | PAPER_ONLY
    reasons_for: list[str] = field(default_factory=list)
    reasons_against: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class EligibilityDecision:
    candidate: str
    final: str                         # GREEN | AMBER | RED
    ranking: Layer
    market_suitability: Layer
    trade_eligibility: Layer
    portfolio_approval: Layer
    execution_approval: Layer

    @property
    def layers(self) -> list[Layer]:
        return [self.ranking, self.market_suitability, self.trade_eligibility,
                self.portfolio_approval, self.execution_approval]

    @property
    def tradeable(self) -> bool:
        return self.final in (GREEN, AMBER)

    @property
    def reasons_against(self) -> list[str]:
        out: list[str] = []
        for L in self.layers:
            out.extend(L.reasons_against)
        return out

    @property
    def reasons_for(self) -> list[str]:
        out: list[str] = []
        for L in self.layers:
            out.extend(L.reasons_for)
        return out

    def to_dict(self) -> dict:
        return {
            "candidate": self.candidate,
            "final": self.final,
            "tradeable": self.tradeable,
            "reasons_for": self.reasons_for,
            "reasons_against": self.reasons_against,
            "layers": {L.name: L.to_dict() for L in self.layers},
        }


# ── input normalisation ────────────────────────────────────────────────────────

def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Attribute or key, whichever the object has; None counts as absent."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        v = obj.get(name)
    else:
        v = getattr(obj, name, None)
    return default if v is None else v


def _cfg(cfg: Any, section: str, name: str, default: Any) -> Any:
    return _get(_get(cfg, section), name, default)


def _is_num(x: Any) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


@dataclass
class _Cand:
    """Flat view of an EvaluatedCandidate, a StrategyCandidate, or a dict."""
    name: str
    net_credit: Optional[float]
    premium_type: str
    direction: str
    category: str
    max_loss_kind: str
    liquidity_failures: list[str]
    n_lots: Optional[int]
    capital_at_risk: Optional[float]
    leg_prices: list[Optional[float]]
    composite: Optional[float]


def _view(candidate: Any) -> _Cand:
    # EvaluatedCandidate wraps the StrategyCandidate under `.candidate`
    inner = _get(candidate, "candidate")
    core = inner if inner is not None and not isinstance(inner, str) else candidate

    rp = _get(core, "risk_profile")
    if rp is None:
        try:
            from .strategies import risk_profile_of
            rp = risk_profile_of(core)
        except Exception:
            rp = None
    if isinstance(rp, RiskProfile):
        category, kind = rp.category, rp.max_loss_kind
    else:
        category = str(_get(rp, "category", "other"))
        kind = str(_get(rp, "max_loss_kind", "unknown"))

    legs = _get(core, "legs", []) or []
    prices = _get(core, "leg_prices")
    if prices is None:
        prices = [_get(l, "price") for l in legs]
    prices = list(prices)
    if len(prices) < len(legs):
        prices += [None] * (len(legs) - len(prices))

    score = _get(core, "score")
    composite = _get(score, "composite") if score is not None else _get(candidate, "composite")

    return _Cand(
        name=str(_get(core, "name", "?")),
        net_credit=float(_get(core, "net_credit")) if _is_num(_get(core, "net_credit")) else None,
        premium_type=str(_get(core, "premium_type", "credit")),
        direction=str(_get(core, "direction", "neutral")),
        category=category,
        max_loss_kind=kind,
        liquidity_failures=list(_get(candidate, "liquidity_failures", []) or []),
        n_lots=int(_get(candidate, "n_lots")) if _is_num(_get(candidate, "n_lots")) else None,
        capital_at_risk=float(_get(candidate, "capital_at_risk")) if _is_num(_get(candidate, "capital_at_risk")) else None,
        leg_prices=prices,
        composite=float(composite) if _is_num(composite) else None,
    )


def _worst(*verdicts: str) -> str:
    return max(verdicts, key=lambda v: _ORDER.get(v, 0))


# ── layer 1: ranking ───────────────────────────────────────────────────────────

def layer_ranking(c: _Cand) -> Layer:
    if c.composite is None:
        return Layer("ranking", GREEN, detail={"composite": None},
                     reasons_for=["ranking: no composite score supplied (informational)"])
    return Layer("ranking", GREEN, detail={"composite": round(c.composite, 1)},
                 reasons_for=[f"ranked {c.composite:.0f}/100 (relative fit only, not permission)"])


# ── layer 2: market suitability ────────────────────────────────────────────────

def layer_market_suitability(c: _Cand, features: Any, cfg: Any) -> Layer:
    regime = _get(features, "regime")
    conf = _get(features, "regime_confidence")
    vrp = _get(features, "vrp")
    vrp_vp = to_vol_points(vrp) if _is_num(vrp) else None
    ema_align = _get(features, "ema_align")
    trend = _get(features, "trend")

    red_r = list(_cfg(cfg, "eligibility", "short_gamma_red_regimes", ["R4", "R5", "R6"]))
    amber_r = list(_cfg(cfg, "eligibility", "short_gamma_amber_regimes", ["R3", "R7", "R8"]))
    green_r = list(_cfg(cfg, "eligibility", "short_gamma_green_regimes", ["R1", "R2"]))
    vrp_min = float(_cfg(cfg, "eligibility", "short_gamma_vrp_min_vol_pts", 0.0))
    conf_amber = float(_cfg(cfg, "eligibility", "regime_confidence_amber_below", 0.5))
    dir_amber = list(_cfg(cfg, "eligibility", "directional_amber_regimes", ["R7"]))
    rich_vp = float(_cfg(cfg, "eligibility", "long_gamma_vrp_rich_vol_pts", 2.0))

    against: list[str] = []
    for_: list[str] = []
    verdict = GREEN
    detail = {"regime": regime, "regime_confidence": conf,
              "vrp_vol_pts": round(vrp_vp, 2) if vrp_vp is not None else None,
              "category": c.category}

    regime_txt = regime or "unknown"
    vrp_txt = f"{vrp_vp:+.2f} vol pts" if vrp_vp is not None else "unavailable"

    if vrp_vp is None:
        # No implied-vs-realised evidence at all: nothing is suitable.  This
        # is the state after a feature outage, not a market view.
        return Layer("market_suitability", RED, reasons_against=[
            "IV−RV spread unavailable — no evidence on implied vs realised vol"
        ], detail=detail)

    if c.category in _SHORT_VOL and c.category != "directional_credit":
        # Pure short gamma / short vega (fly, condor)
        if regime in red_r:
            verdict = RED
            against.append(f"regime {regime_txt} is adverse for short gamma/vega")
        elif regime in amber_r:
            verdict = AMBER
            against.append(f"regime {regime_txt} is only marginal for short gamma")
        elif regime in green_r:
            for_.append(f"regime {regime_txt} suits short gamma")
        else:
            verdict = AMBER
            against.append("regime unknown — cannot confirm the environment suits short gamma")

        if vrp_vp <= vrp_min:
            verdict = RED
            against.append(f"IV−RV spread {vrp_txt} ≤ {vrp_min:+.1f}: no premium edge to sell")
        else:
            for_.append(f"IV−RV spread {vrp_txt} > {vrp_min:+.1f}: implied above realised")

        if _is_num(conf) and float(conf) < conf_amber and verdict != RED:
            verdict = AMBER
            against.append(f"regime confidence {float(conf):.0%} < {conf_amber:.0%}")

    elif c.category in _DIRECTIONAL:
        tsign = 0
        if _is_num(ema_align):
            tsign = int(math.copysign(1, float(ema_align))) if float(ema_align) != 0 else 0
        elif _is_num(trend):
            tsign = int(math.copysign(1, float(trend))) if float(trend) != 0 else 0
        detail["trend_sign"] = tsign
        want = {"bullish": 1, "bearish": -1}.get(c.direction, 0)
        if want and tsign and want != tsign:
            verdict = RED
            against.append(f"{c.direction} structure fights the trend "
                           f"(EMA alignment {'down' if tsign < 0 else 'up'})")
        elif want and tsign == 0:
            verdict = RED
            against.append("trend direction unknown — no evidence for a directional structure")
        elif want:
            for_.append(f"{c.direction} structure aligned with the trend")
        if regime in dir_amber:
            verdict = _worst(verdict, AMBER)
            against.append(f"regime {regime_txt} is ambiguous for directional structures")
        if c.category == "directional_credit":
            # a credit vertical is still net short options
            if vrp_vp <= vrp_min:
                verdict = RED
                against.append(f"IV−RV spread {vrp_txt} ≤ {vrp_min:+.1f}: no premium edge to sell")
            if regime in red_r:
                verdict = RED
                against.append(f"regime {regime_txt} is adverse for net short premium")

    elif c.category in _LONG_VOL:
        if vrp_vp > rich_vp:
            verdict = RED
            against.append(f"IV−RV spread {vrp_txt} > {rich_vp:+.1f}: paying rich vol")
        else:
            verdict = AMBER
            against.append("long gamma needs realised vol to exceed implied — no edge confirmed")
    else:
        verdict = AMBER
        against.append(f"payoff category '{c.category}' has no suitability rule")

    return Layer("market_suitability", verdict, reasons_for=for_,
                 reasons_against=against, detail=detail)


# ── layer 3: trade eligibility ─────────────────────────────────────────────────

def layer_trade_eligibility(c: _Cand, data_status: Any) -> Layer:
    against: list[str] = []
    for_: list[str] = []

    if _get(data_status, "blocked", False):
        against.append(f"data: {_get(data_status, 'blocked_reason', 'inputs stale')}")
    else:
        for_.append("chain and price history are fresh")

    if c.liquidity_failures:
        against.append("illiquid legs: " + "; ".join(str(x) for x in c.liquidity_failures))
    else:
        for_.append("every leg passes the liquidity screen")

    if c.max_loss_kind != "defined":
        side = {"unlimited_upside": "on the upside", "unlimited_downside": "on the downside",
                "unlimited_both": "on both sides"}.get(c.max_loss_kind, "")
        against.append(f"undefined risk: expiry payoff loss is uncapped {side} ({c.max_loss_kind})")
    else:
        for_.append("max loss contractually capped")

    if c.premium_type == "credit":
        if c.net_credit is None or c.net_credit <= 0:
            against.append("net credit ≤ 0 for a credit structure")
        else:
            for_.append(f"net credit {c.net_credit:.0f} pts")

    if c.n_lots is None or c.n_lots < 1:
        against.append("n_lots < 1: one lot exceeds the per-trade risk budget")
    else:
        for_.append(f"sized to {c.n_lots} lot{'s' if c.n_lots > 1 else ''}")

    missing = [i for i, p in enumerate(c.leg_prices) if not _is_num(p) or float(p) <= 0]
    if missing or not c.leg_prices:
        against.append("leg price missing" + (f" on leg {missing}" if missing else ""))
    else:
        for_.append("all legs priced from the chain")

    return Layer("trade_eligibility", RED if against else GREEN,
                 reasons_for=for_, reasons_against=against)


# ── layer 4: portfolio approval ────────────────────────────────────────────────

def layer_portfolio_approval(c: _Cand, portfolio: Any, cfg: Any) -> Layer:
    against: list[str] = []
    for_: list[str] = []

    capital = float(_cfg(cfg, "risk", "capital", 0.0))
    per_trade_frac = float(_cfg(cfg, "risk", "risk_per_trade", 0.0))
    max_pos = int(_cfg(cfg, "risk", "max_concurrent_positions", 3))
    budget_frac = _cfg(cfg, "eligibility", "portfolio_budget_frac", None)
    if budget_frac is None:
        budget_frac = per_trade_frac * max_pos
    per_trade_budget = capital * per_trade_frac
    total_budget = capital * float(budget_frac)

    if _get(portfolio, "killswitch_active", False):
        against.append("kill switch is active")

    open_n = int(_get(portfolio, "open_positions", 0) or 0)
    expired = list(_get(portfolio, "expired_unclosed_ids", []) or [])
    live_n = max(open_n - len(expired), 0)
    open_risk = float(_get(portfolio, "total_capital_at_risk_inr", 0.0) or 0.0)
    car = c.capital_at_risk if c.capital_at_risk is not None else 0.0

    if live_n >= max_pos:
        against.append(f"{live_n} open position{'s' if live_n != 1 else ''} ≥ max_concurrent_positions {max_pos}")
    else:
        for_.append(f"{live_n}/{max_pos} positions open")

    if car > per_trade_budget + 1e-6:
        against.append(f"capital at risk ₹{car:,.0f} > per-trade budget ₹{per_trade_budget:,.0f}")
    else:
        for_.append(f"₹{car:,.0f} at risk within per-trade budget ₹{per_trade_budget:,.0f}")

    if open_risk + car > total_budget + 1e-6:
        against.append(f"open risk ₹{open_risk:,.0f} + ₹{car:,.0f} > portfolio budget ₹{total_budget:,.0f}")
    else:
        for_.append(f"portfolio risk ₹{open_risk + car:,.0f} within budget ₹{total_budget:,.0f}")

    if expired:
        for_.append(f"{len(expired)} expired position{'s' if len(expired) != 1 else ''} awaiting close (not counted)")

    return Layer("portfolio_approval", RED if against else GREEN,
                 reasons_for=for_, reasons_against=against,
                 detail={"open_positions": live_n, "open_capital_at_risk_inr": open_risk,
                         "candidate_capital_at_risk_inr": car,
                         "per_trade_budget_inr": per_trade_budget,
                         "portfolio_budget_inr": total_budget})


# ── layer 5: execution approval ────────────────────────────────────────────────

def layer_execution_approval() -> Layer:
    return Layer("execution_approval", PAPER_ONLY,
                 reasons_for=["paper journal only — live execution is disabled by design"],
                 detail={"mode": PAPER_ONLY})


# ── public entry points ────────────────────────────────────────────────────────

def evaluate(candidate: Any, *, features: Any = None, data_status: Any = None,
             portfolio: Any = None, cfg: Any = None,
             composite: Optional[float] = None) -> EligibilityDecision:
    """
    Decide whether `candidate` may be traded, layer by layer.

    candidate   — EvaluatedCandidate, StrategyCandidate, or the dict from
                  enumerator.candidate_to_dict (optionally with "score")
    features    — FeatureSnapshot row / namespace / dict (regime, vrp, …) or None
    data_status — dict from api.common.data_status (blocked, blocked_reason) or None
    portfolio   — dict {open_positions, expired_unclosed_ids,
                  total_capital_at_risk_inr, killswitch_active} or None
    cfg         — Settings (risk + eligibility sections) or a namespace
    composite   — the ranking score, if the candidate does not carry one
    """
    c = _view(candidate)
    if composite is not None and _is_num(composite):
        c.composite = float(composite)
    rank = layer_ranking(c)
    market = layer_market_suitability(c, features, cfg)
    trade = layer_trade_eligibility(c, data_status)
    port = layer_portfolio_approval(c, portfolio, cfg)
    execu = layer_execution_approval()
    final = _worst(market.verdict, trade.verdict, port.verdict)
    return EligibilityDecision(
        candidate=c.name, final=final, ranking=rank, market_suitability=market,
        trade_eligibility=trade, portfolio_approval=port, execution_approval=execu,
    )


def no_trade(decisions: Iterable[EligibilityDecision | dict], top_n: int = 3) -> dict:
    """
    Portfolio-level NO_TRADE summary when nothing reaches GREEN/AMBER.

    `decisions` must already be in rank order; the reasons of the best `top_n`
    are aggregated (de-duplicated, order preserved) so the UI can show why.
    """
    ds = [d.to_dict() if isinstance(d, EligibilityDecision) else d for d in decisions]
    considered = ds[:top_n]
    reasons: list[str] = []
    seen: set[str] = set()
    for d in considered:
        for r in d.get("reasons_against", []):
            if r not in seen:
                seen.add(r)
                reasons.append(r)
    return {
        "final": NO_TRADE,
        "tradeable": False,
        "structure": None,
        "considered": [d.get("candidate") for d in considered],
        "reasons_for": [],
        "reasons_against": reasons or ["no candidate could be built"],
        "execution": PAPER_ONLY,
    }


def decide(decisions: Iterable[EligibilityDecision | dict], top_n: int = 3) -> dict:
    """
    The one answer for a set of rank-ordered decisions: the first GREEN/AMBER
    candidate's decision (with its name under "structure"), else NO_TRADE.
    """
    ds = [d.to_dict() if isinstance(d, EligibilityDecision) else d for d in decisions]
    for d in ds:
        if d.get("final") in (GREEN, AMBER):
            out = dict(d)
            out["structure"] = d.get("candidate")
            out["execution"] = PAPER_ONLY
            return out
    return no_trade(ds, top_n=top_n)
