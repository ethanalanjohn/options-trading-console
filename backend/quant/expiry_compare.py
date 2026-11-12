"""
quant/expiry_compare.py — the same question for every captured expiry.

/api/strategy/score answers "fly or condor, and may I?" for ONE contract.
This module asks it for every unexpired expiry that has a fresh chain and
puts the answers side by side on a common footing:

  * tickets, sizing and the five-layer gate are exactly the ones
    /strategy/score uses (api.common.ticket_payload, enumerator.evaluate_candidate,
    eligibility.evaluate) — a row here and /strategy/score?expiry=… for the same
    snapshot print the same numbers;
  * each expiry's ATM IV is set against a realised vol of its OWN span
    (`rv_horizon`: Yang-Zhang over the sessions left to expiry) rather than
    the single trailing 20-day window the stored `vrp` uses;
  * a transparent `expiry_score` per (expiry, structure) with weights from
    config.toml [expiry_compare] (definitions.py documents the formula).

Ranking is not permission: only a GREEN/AMBER (expiry, structure) can be
`recommended`.  When nothing passes, `recommended` is null and the response
names the best-ranked row together with the reasons that block it.

Nothing here is cached across calls; every number is recomputed from the
snapshots in the DB.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from typing import Any, Optional

import pandas as pd

from backend.db.models import ChainRow, ChainSnapshot as SnapModel
from backend.feed.calendar import (
    SESSION_CLOSE, monthly_expiries_from_listed, trading_days_between,
)
from .definitions import (
    DEFINITIONS_VERSION, expected_move_model, iv_rv_spread, to_vol_points,
)
from .realized import yang_zhang

log = logging.getLogger(__name__)

STRUCTURES: tuple[str, ...] = ("iron_fly", "iron_condor")
SCORE_COMPONENTS: tuple[str, ...] = (
    "vrp_horizon", "credit_to_risk", "be_width_ratio", "theta_to_risk",
)


# ── helpers ───────────────────────────────────────────────────────────────────

def _is_num(x: Any) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def _r(x: Optional[float], nd: int = 4) -> Optional[float]:
    return round(float(x), nd) if _is_num(x) else None


def exchange_listed_expiries(symbol: str) -> list[dt.date]:
    """The exchange's own expiry list as the snapshot writer caches it
    (main._listed_expiries); [] when the app (and so its feed) is not
    running in this process, e.g. under a route-level test."""
    import sys
    main_mod = sys.modules.get("backend.main")
    if main_mod is None:
        return []
    try:
        return list(main_mod._listed_expiries(symbol) or [])
    except Exception as exc:                         # pragma: no cover - defensive
        log.debug("exchange expiry list unavailable: %s", exc)
        return []


def tenor_label(expiry: dt.date, listed: list[dt.date], symbol: Optional[str] = None) -> str:
    """"monthly" when `expiry` is the last listed expiry of its calendar month,
    "weekly" for any other listed date.  A date the exchange list does not
    carry (or no list at all) falls back to the calendar rule
    (feed.calendar.nifty_monthly_expiry, holiday-adjusted)."""
    if listed and expiry in set(listed):
        return "monthly" if expiry in set(monthly_expiries_from_listed(listed)) else "weekly"
    try:
        from backend.feed.calendar import nifty_monthly_expiry
        return "monthly" if nifty_monthly_expiry(expiry.year, expiry.month) == expiry else "weekly"
    except Exception:
        return "unknown"


def horizon_rv_window(data_date: dt.date, expiry: dt.date, min_window: int) -> tuple[int, int]:
    """(window, sessions_left): the Yang-Zhang window for this expiry.

    sessions_left = trading days in (data_date, expiry] — the same day set
    dte_eff counts (expiry day in full, the as-of day already under way).
    window = max(min_window, sessions_left).
    """
    sessions = trading_days_between(data_date + dt.timedelta(days=1), expiry + dt.timedelta(days=1))
    return max(int(min_window), int(sessions)), int(sessions)


def horizon_rv(ohlc_df: pd.DataFrame, window: int) -> Optional[float]:
    """Yang-Zhang realised vol over `window` complete bars, or None when the
    history is too short or degenerate."""
    if ohlc_df is None or ohlc_df.empty or len(ohlc_df) < window + 1:
        return None
    rv = yang_zhang(ohlc_df, window=window)
    return float(rv) if _is_num(rv) else None


def structure_metrics(cand, ec, em: Optional[float]) -> dict:
    """The common-footing numbers for one priced, sized structure.

    cand — StrategyCandidate (net_credit, max_loss, breakevens, net_theta)
    ec   — EvaluatedCandidate from enumerator.evaluate_candidate (n_lots,
           capital_at_risk, lot_size, liquidity_failures)
    em   — expected move (model straddle) for this expiry, index points
    """
    max_loss = float(cand.max_loss) if _is_num(cand.max_loss) and cand.max_loss > 0 else None
    credit = float(cand.net_credit) if _is_num(cand.net_credit) else None
    lot_size = ec.lot_size if ec is not None else None

    credit_to_risk = (credit / max_loss) if (credit is not None and credit > 0 and max_loss) else None
    theta_per_lot = (float(cand.net_theta) * float(lot_size)) if (
        _is_num(cand.net_theta) and lot_size) else None
    theta_to_risk = (float(cand.net_theta) / max_loss) if (_is_num(cand.net_theta) and max_loss) else None

    be_width = None
    be_width_ratio = None
    if _is_num(cand.be_lower) and _is_num(cand.be_upper):
        be_width = float(cand.be_upper) - float(cand.be_lower)
        if _is_num(em) and float(em) > 0:
            be_width_ratio = be_width / float(em)

    return {
        "n_lots":          int(ec.n_lots) if ec is not None else None,
        "capital_at_risk": _r(ec.capital_at_risk, 2) if ec is not None else None,
        "lot_size":        lot_size,
        "liquidity_failures": list(ec.liquidity_failures) if ec is not None else [],
        "credit_to_risk":  _r(credit_to_risk),
        "theta_per_day_per_lot": _r(theta_per_lot, 2),
        "theta_to_risk":   _r(theta_to_risk, 6),
        "be_width":        _r(be_width, 2),
        "be_width_ratio":  _r(be_width_ratio),
    }


def expiry_score(values: dict, ec_cfg) -> dict:
    """Transparent score for one (expiry, structure) — see definitions
    `expiry_score`.  `values` carries the raw component inputs (vol points /
    ratios); `ec_cfg` is settings.ExpiryCompareSettings (weights, full
    values).  Returns the score with every component laid out."""
    weights = ec_cfg.weights()
    fulls = ec_cfg.full_values()
    total_w = sum(weights.values())
    components: dict[str, Optional[float]] = {}
    missing: list[str] = []
    acc = 0.0
    for key in SCORE_COMPONENTS:
        v = values.get(key)
        full = fulls[key]
        if not _is_num(v) or full <= 0:
            components[key] = None
            missing.append(key)
            continue
        c = min(1.0, max(0.0, float(v) / full))
        components[key] = round(c, 4)
        acc += weights[key] * c
    score = 100.0 * acc / total_w if total_w > 0 else 0.0
    return {
        "score":      round(score, 1),
        "components": components,
        "inputs":     {k: _r(values.get(k)) for k in SCORE_COMPONENTS},
        "weights":    weights,
        "full":       fulls,
        "missing":    missing,
    }


# ── the comparison ─────────────────────────────────────────────────────────────

def _unexpired(expiry: dt.date, now: dt.datetime) -> bool:
    today = now.date()
    return expiry > today or (expiry == today and now.time() <= SESSION_CLOSE)


def _candidate_expiries(db, symbol: str, now: dt.datetime) -> list[dt.date]:
    """Every contract with at least one ok snapshot that has not yet settled."""
    out: list[dt.date] = []
    for (e,) in (
        db.query(SnapModel.expiry)
        .filter(SnapModel.symbol == symbol, SnapModel.status == "ok",
                SnapModel.expiry >= now.date().isoformat())
        .distinct()
    ):
        try:
            d = dt.date.fromisoformat(str(e)[:10])
        except (TypeError, ValueError):
            continue
        if _unexpired(d, now):
            out.append(d)
    return sorted(set(out))


def compare_expiries(db, symbol: str, now: dt.datetime, cfg, *,
                     listed_expiries: Optional[list[dt.date]] = None) -> dict:
    """Per-expiry rows, a ranking over (expiry, structure) and the one
    recommendation (or null with the best-ranked row's blocking reasons).

    now  — IST datetime the freshness of every chain is judged at
    cfg  — Settings (killswitch, features, expiry_compare, risk, …)
    listed_expiries — the exchange's list for tenor labels; fetched from the
           writer's cache when None
    """
    from backend.api.common import (
        data_status, features_for, primary_snapshot, ticket_payload, ticket_pricing_block,
    )
    from backend.api.routes.killswitch import _portfolio_summary
    from backend.db.models import KillswitchState
    from .eligibility import decide, evaluate as evaluate_eligibility
    from .enumerator import evaluate_candidate
    from .features import _atm_iv
    from .pipeline import _load_ohlc_df
    from .pricing import CONVENTIONS, T_TRADING_WEIGHTED, resolve_rate
    from .strategies import build_iron_condor, build_iron_fly
    from .strategy_scorer import score_strategies

    listed = list(listed_expiries) if listed_expiries is not None else exchange_listed_expiries(symbol)
    staleness_min = cfg.killswitch.data_staleness_min
    min_window = int(getattr(cfg.features, "rv_horizon_min_window", 5))
    ec_cfg = cfg.expiry_compare

    ks = db.query(KillswitchState).order_by(KillswitchState.id.desc()).first()
    portfolio = _portfolio_summary(db)
    portfolio["killswitch_active"] = bool(ks and ks.active)

    builders = {"iron_fly": build_iron_fly, "iron_condor": build_iron_condor}
    ohlc_cache: dict[tuple[str, bool], pd.DataFrame] = {}

    rows: list[dict] = []
    excluded: list[dict] = []

    for expiry in _candidate_expiries(db, symbol, now):
        snap = primary_snapshot(db, symbol, expiry.isoformat())
        if snap is None:                             # cannot happen: query above found one
            continue
        ds = data_status(db, symbol, staleness_min, now=now, snap=snap)
        if ds["chain_stale"]:
            excluded.append({
                "expiry": expiry.isoformat(), "snapshot_id": snap.id, "ts_ist": snap.ts_ist,
                "reason": ds["blocked_reason"] or "data stale",
                "chain_market_age_s": ds["chain_market_age_s"],
            })
            continue

        feat = features_for(db, snap)
        chain_rows = db.query(ChainRow).filter(ChainRow.snapshot_id == snap.id).all()
        F = float(snap.forward or snap.spot or 0.0)

        # ATM IV from this chain's own implied vols (same helper as the pipeline)
        atm_iv = _atm_iv(chain_rows, F) if chain_rows and F > 0 else None
        atm_iv_source = "chain"
        if atm_iv is None and feat is not None and _is_num(feat.iv_atm):
            atm_iv, atm_iv_source = float(feat.iv_atm), "features"

        # Horizon-matched realised vol
        data_date = dt.date.fromisoformat(str(snap.ts_ist)[:10])
        at_or_after_close = str(snap.ts_ist)[11:16] >= SESSION_CLOSE.strftime("%H:%M")
        key = (data_date.isoformat(), at_or_after_close)
        if key not in ohlc_cache:
            ohlc_cache[key] = _load_ohlc_df(db, symbol, snap.ts_ist)
        ohlc_df = ohlc_cache[key]
        window, sessions_left = horizon_rv_window(data_date, expiry, min_window)
        rv_h = horizon_rv(ohlc_df, window)
        vrp_h_vp = to_vol_points(iv_rv_spread(atm_iv, rv_h))

        # Expected move from this expiry's own ATM IV and T
        r = resolve_rate(snap.r)
        em = expected_move_model(F, snap.dte_eff, r, atm_iv)

        feats = {
            "vrp":       getattr(feat, "vrp", None),
            "adx_14":    getattr(feat, "adx_14", None),
            "eff_ratio": getattr(feat, "eff_ratio", None),
            "pin_score": getattr(feat, "pin_score", None),
        } if feat is not None else {}
        dte = float(snap.dte_cal or 0)
        pricing_block = ticket_pricing_block(snap)

        cands = {name: builders[name](snap, chain_rows) for name in STRUCTURES}
        ranking_result = score_strategies(feats, dte, risk_profiles=dict(cands))

        structures: dict[str, Optional[dict]] = {}
        decisions: list[dict] = []
        for name in STRUCTURES:
            cand = cands[name]
            if cand is None:
                structures[name] = None
                continue
            try:
                ec = evaluate_candidate(cand, snap, chain_rows, cfg)
                dec = evaluate_eligibility(
                    ec, features=feat, data_status=ds, portfolio=portfolio, cfg=cfg,
                    composite=ranking_result["scores"].get(name),
                )
            except Exception as exc:
                log.warning("expiry_compare: %s %s could not be evaluated: %s", expiry, name, exc)
                structures[name] = {"ticket": ticket_payload(cand, snap, pricing_block),
                                    "error": str(exc), "score": None, "rank": None,
                                    "eligibility": None}
                continue
            d = dec.to_dict()
            d["candidate"] = name
            decisions.append(d)
            metrics = structure_metrics(cand, ec, em)
            capital = float(getattr(cfg.risk, "capital", 0) or 0)
            metrics["capital_at_risk_pct"] = (
                _r(100.0 * float(ec.capital_at_risk) / capital, 2)
                if capital > 0 and _is_num(ec.capital_at_risk) else None
            )
            sc = expiry_score({"vrp_horizon": vrp_h_vp, **metrics}, ec_cfg)
            structures[name] = {
                "ticket": ticket_payload(cand, snap, pricing_block, lot_size=ec.lot_size),
                **metrics,
                "composite": _r(ranking_result["scores"].get(name), 1),
                "score": sc["score"],
                "score_detail": sc,
                "rank": None,                          # filled after the global sort
                "eligibility": d,
                "final": d["final"],
                "tradeable": d["tradeable"],
            }
        ordered = sorted(decisions, key=lambda d: -(ranking_result["scores"].get(d["candidate"]) or 0))
        decision = decide(ordered, top_n=len(STRUCTURES))

        scored = [(n, s) for n, s in structures.items() if s and _is_num(s.get("score"))]
        best = max(scored, key=lambda ns: ns[1]["score"])[0] if scored else None

        rows.append({
            "expiry":      expiry.isoformat(),
            "tenor":       tenor_label(expiry, listed, symbol),
            "dte_cal":     snap.dte_cal,
            "dte_eff":     snap.dte_eff,
            "snapshot_id": snap.id,
            "ts_ist":      snap.ts_ist,
            "spot":        snap.spot,
            "forward":     snap.forward,
            "india_vix":   snap.india_vix,
            "atm_iv":      _r(atm_iv, 6),
            "atm_iv_vol_pts": _r(to_vol_points(atm_iv), 2),
            "atm_iv_source": atm_iv_source,
            "rv_horizon":  _r(rv_h, 6),
            "rv_horizon_vol_pts": _r(to_vol_points(rv_h), 2),
            "rv_window":   window,
            "rv_sessions_left": sessions_left,
            "rv_window_basis": (
                f"Yang-Zhang over {window} daily bars = max(min window {min_window}, "
                f"{sessions_left} trading sessions in ({data_date.isoformat()}, {expiry.isoformat()}])"
            ),
            "rv_bars_available": int(len(ohlc_df)) if ohlc_df is not None else 0,
            "vrp_horizon": _r(vrp_h_vp, 2),             # vol points
            "vrp_20":      _r(to_vol_points(getattr(feat, "vrp", None)), 2),
            "vrp_z":       _r(getattr(feat, "vrp_z", None), 3),
            "em":          _r(em, 2),                   # model straddle at this expiry's ATM IV
            "em_vix":      _r(getattr(feat, "em", None), 2),
            "regime":      getattr(feat, "regime", None),
            "regime_confidence": getattr(feat, "regime_confidence", None),
            "features_snapshot_id": feat.snapshot_id if feat is not None else None,
            "features_as_of": None,                    # filled below (needs a query)
            "data": {
                "market_open":        ds["market_open"],
                "chain_market_age_s": ds["chain_market_age_s"],
                "chain_stale":        ds["chain_stale"],
                "ohlc_blocking":      ds["ohlc_blocking"],
                "blocked":            ds["blocked"],
                "blocked_reason":     ds["blocked_reason"],
            },
            "term_structure": None,                    # filled once every row is known
            "structures":  structures,
            "best_structure": best,
            "decision":    decision,
        })
        if feat is not None:
            fs = snap if feat.snapshot_id == snap.id else db.get(SnapModel, feat.snapshot_id)
            rows[-1]["features_as_of"] = fs.ts_ist if fs is not None else None

    # ── term structure relative to the nearest compared expiry ────────────
    near = next((r for r in rows if _is_num(r["atm_iv"])), None)
    for r_ in rows:
        if near is None or not _is_num(r_["atm_iv"]):
            r_["term_structure"] = {"near_expiry": near["expiry"] if near else None,
                                    "near_atm_iv": near["atm_iv"] if near else None,
                                    "iv_vs_near_vol_pts": None}
            continue
        # r_ is a LATER expiry than `near`.  A later expiry above the near one
        # is an upward-sloping curve = contango; below it = backwardation
        # (near IV > far IV), the app-wide sign (features.ts_slope,
        # definitions).  Review 2026-11-12: the two labels were swapped.
        diff_vp = to_vol_points(r_["atm_iv"] - near["atm_iv"])
        r_["term_structure"] = {
            "near_expiry":  near["expiry"],
            "near_atm_iv":  near["atm_iv"],
            "iv_vs_near_vol_pts": _r(diff_vp, 2),
            "shape": ("flat" if (r_ is near or round(diff_vp, 2) == 0.0) else
                      "above near (contango)" if diff_vp > 0
                      else "below near (backwardation)"),
        }

    # ── global ranking over (expiry, structure) ───────────────────────────
    entries: list[dict] = []
    for r_ in rows:
        for name, s in r_["structures"].items():
            if s is None or not _is_num(s.get("score")):
                continue
            entries.append({
                "expiry": r_["expiry"], "tenor": r_["tenor"], "dte_cal": r_["dte_cal"],
                "structure": name, "score": s["score"],
                "final": s["final"], "tradeable": s["tradeable"],
                "reasons_for": s["eligibility"]["reasons_for"],
                "reasons_against": s["eligibility"]["reasons_against"],
                "_score_detail": s["score_detail"],
            })
    entries.sort(key=lambda e: (-e["score"], float(e["dte_cal"] or 0), e["structure"]))
    by_key = {(r_["expiry"], n): s for r_ in rows for n, s in r_["structures"].items() if s}
    for i, e in enumerate(entries, start=1):
        e["rank"] = i
        by_key[(e["expiry"], e["structure"])]["rank"] = i

    def _why(e: dict) -> list[str]:
        sd = e["_score_detail"]
        inp = sd["inputs"]
        parts = []
        if inp.get("vrp_horizon") is not None:
            parts.append(f"IV−RV (horizon) {inp['vrp_horizon']:+.2f} vol pts")
        if inp.get("credit_to_risk") is not None:
            parts.append(f"credit/risk {inp['credit_to_risk']:.2f}")
        if inp.get("be_width_ratio") is not None:
            parts.append(f"breakeven width {inp['be_width_ratio']:.2f}× expected move")
        if inp.get("theta_to_risk") is not None:
            parts.append(f"theta {100 * inp['theta_to_risk']:.2f}% of max loss per day")
        head = f"expiry_score {e['score']:.1f} (rank {e['rank']} of {len(entries)}): " + ", ".join(parts)
        if sd["missing"]:
            head += f"; missing {', '.join(sd['missing'])}"
        return [head]

    recommended = None
    best_ranked = None
    if entries:
        top = entries[0]
        best_ranked = {
            "expiry": top["expiry"], "tenor": top["tenor"], "structure": top["structure"],
            "score": top["score"], "rank": top["rank"], "final": top["final"],
            "tradeable": top["tradeable"],
            "blocking_reasons": [] if top["tradeable"] else list(top["reasons_against"]),
            "reasons": _why(top),
        }
        first_ok = next((e for e in entries if e["tradeable"]), None)
        if first_ok is not None:
            recommended = {
                "expiry": first_ok["expiry"], "tenor": first_ok["tenor"],
                "structure": first_ok["structure"], "score": first_ok["score"],
                "rank": first_ok["rank"], "final": first_ok["final"],
                "reasons": _why(first_ok) + list(first_ok["reasons_for"]),
                "execution": "PAPER_ONLY",
            }

    ranking = [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]

    # expiry-level order: each expiry by its best structure's score
    exp_order = sorted(
        (r_ for r_ in rows if r_["best_structure"]),
        key=lambda r_: (-r_["structures"][r_["best_structure"]]["score"], float(r_["dte_cal"] or 0)),
    )
    expiry_ranking = [
        {"rank": i, "expiry": r_["expiry"], "structure": r_["best_structure"],
         "score": r_["structures"][r_["best_structure"]]["score"]}
        for i, r_ in enumerate(exp_order, start=1)
    ]

    return {
        "symbol":        symbol,
        "as_of":         now.isoformat(timespec="seconds"),
        "horizon_days":  int(cfg.schedule.capture_horizon_days),
        "rows":          rows,
        "excluded":      excluded,
        "ranking":       ranking,
        "expiry_ranking": expiry_ranking,
        "recommended":   recommended,
        "best_ranked":   best_ranked,
        "score_config": {"weights": ec_cfg.weights(), "full": ec_cfg.full_values(),
                         "rv_horizon_min_window": min_window},
        # The inputs every row's n_lots / capital_at_risk were sized with
        # (enumerator.evaluate_candidate): config.toml [risk], not the page.
        "sizing": {
            "capital":         float(cfg.risk.capital),
            "risk_per_trade":  float(cfg.risk.risk_per_trade),
            "risk_budget_inr": round(float(cfg.risk.capital) * float(cfg.risk.risk_per_trade), 2),
            "rule": "n_lots = floor(capital × risk_per_trade / (max_loss_pts × lot_size)); "
                    "capital_at_risk = max_loss_pts × lot_size × n_lots",
            "source": "config.toml [risk]",
        },
        "pricing": {
            "model": CONVENTIONS.get("model"),
            "conventions_ref": CONVENTIONS.get("definitions_ref"),
            "t_convention": T_TRADING_WEIGHTED,
            "iv_source": "chain_row.iv_own (Black-76 implied from quote mid; iv_smile when own IV fails)",
            "price_source": "chain fills: sell at bid, buy at ask",
            "note": "each row's tickets carry their own as_of / forward / T in ticket.pricing; "
                    "em is the Black-76 ATM straddle at the row's atm_iv with T = dte_eff",
        },
        "definitions_version": DEFINITIONS_VERSION,
    }


def expiry_rank_for(db, symbol: str, expiry: str, now: dt.datetime, cfg) -> dict:
    """Where `expiry` stands in compare_expiries(): rank among the compared
    expiries (by best structure score), or null with the exclusion reason."""
    cmp = compare_expiries(db, symbol, now, cfg)
    n = len(cmp["expiry_ranking"])
    hit = next((e for e in cmp["expiry_ranking"] if e["expiry"] == expiry), None)
    out = {
        "rank": hit["rank"] if hit else None,
        "of": n,
        "score": hit["score"] if hit else None,
        "structure": hit["structure"] if hit else None,
        "compared": [e["expiry"] for e in cmp["expiry_ranking"]],
        "recommended": (
            {"expiry": cmp["recommended"]["expiry"], "structure": cmp["recommended"]["structure"],
             "score": cmp["recommended"]["score"]}
            if cmp["recommended"] else None
        ),
        "excluded_reason": next((x["reason"] for x in cmp["excluded"] if x["expiry"] == expiry), None),
        "as_of": cmp["as_of"],
    }
    if hit is None and out["excluded_reason"] is None:
        out["excluded_reason"] = "no scored structure for this expiry"
    return out
