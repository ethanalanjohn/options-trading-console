"""
tests/test_frontend_canonical.py — the dashboard consumes the central
calculations (S3).

Source scan of frontend/index.html:
  • the page's own pricing is gone (_bsPrice, _normCDF, buildCondorFromBS,
    buildTicketFromBS, buildTicketFromChain, buildCondorFromChain)
  • no literal lot size / strike step / 365 in any sizing path, no
    client-side sqrt / option pricing
  • the page reads GET /api/expiries/compare and the fields the cards, the
    Expiries table, the sizing panel and the payoff canvas need
  • quickLogTrade sends the API ticket's legs, n_lots and strategy_name
  • each card gates on its row's own decision; the localStorage capital /
    risk % survive only as a labelled what-if
  • `node --check` on the extracted inline script (skipped without node)

TestClient checks of the fields added for the page:
  • ticket.payoff (per lot, points and ₹) matches quant/risk_profile exactly
  • ticket.lot_size / net_credit_inr_per_lot / max_loss_inr_per_lot
  • /expiries/compare.sizing and structures[*].capital_at_risk_pct come
    from config.toml [risk]; /strategy/score tickets carry the same payoff
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

from tests.test_expiry_compare import _build_api, _rich_settings, EXPIRIES

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = (ROOT / "frontend" / "index.html").read_text()
JS = HTML[HTML.find("<script>") + len("<script>"):HTML.rfind("</script>")]

DELETED = ("_bsPrice", "_normCDF", "buildCondorFromBS", "buildTicketFromBS",
           "buildTicketFromChain", "buildCondorFromChain")


def _fn(name: str) -> str:
    """Body of one top-level `function name(` / `async function name(`."""
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", JS)
    assert m, f"function {name} not found"
    start = m.start()
    nxt = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", JS[m.end():])
    return JS[start: m.end() + nxt.start()] if nxt else JS[start:]


# ── 1. source scan ─────────────────────────────────────────────────────────────

class TestPagePricingIsGone:

    @pytest.mark.parametrize("name", DELETED)
    def test_deleted_function_names_are_absent(self, name):
        assert name not in HTML, f"{name} still referenced in index.html"

    def test_no_model_priced_fallback_ticket(self):
        assert "estimate (client-side BS" not in HTML
        assert "allChainSnaps" not in JS
        assert "Math.sqrt(" not in JS            # no sqrt(T) anywhere
        assert "Math.exp(" not in JS and "Math.log(" not in JS

    def test_no_contract_or_calendar_literals_in_sizing_paths(self):
        from backend.quant import contracts
        from backend.settings import get_settings
        cfg = get_settings()
        lot = contracts.lot_size_for(None, None, cfg)
        step = contracts.spec_for(None, None, cfg).strike_step
        assert re.search(rf"\*\s*{lot}\b|\b{lot}\s*\*", JS) is None, "lot size literal"
        assert re.search(rf"/\s*{int(step)}\)\s*\*\s*{int(step)}", JS) is None, "strike step literal"
        assert re.search(r"\b365\b\s*/", JS) is None and re.search(r"/\s*365\b", JS) is None, "365 literal"
        assert re.search(r"_LOT_SIZE\s*\|\|\s*\d", JS) is None
        # the only floor() left is the labelled what-if line
        floors = [m.start() for m in re.finditer(r"Math\.floor\(", JS)]
        body = _fn("renderSizingPanel")
        assert all(JS[i - 2000:i + 200].find("What-if") >= 0 for i in floors)
        assert len(floors) <= 1 and (not floors or "Math.floor(" in body)

    def test_no_client_side_credit_or_max_loss_arithmetic(self):
        # the old one-sided max loss and credit sums are gone
        assert "sellCe+sellPe-buyCe-buyPe" not in JS.replace(" ", "")
        assert "(wingUp-atm)" not in JS.replace(" ", "")
        assert "(lc-sc)-credit" not in JS.replace(" ", "")
        assert "t.atm-t.credit" not in JS.replace(" ", "")
        assert "_annualised(" not in JS


class TestPageReadsTheComparison:

    def test_endpoint_and_loader(self):
        assert "api('/api/expiries/compare')" in JS
        assert "async function loadCompare()" in JS
        assert "loadCompare()" in _fn("refreshAll")
        assert "api('/api/chain/expiries')" not in JS          # replaced
        assert "api(`/api/chain?expiry=" not in JS             # no per-expiry chain re-pricing

    @pytest.mark.parametrize("field", [
        "rows", "excluded", "recommended", "best_ranked", "structures", "best_structure",
        "decision", "ts_ist", "tenor", "dte_cal", "atm_iv_vol_pts", "rv_horizon_vol_pts",
        "rv_window", "rv_window_basis", "vrp_horizon", "em", "n_lots", "capital_at_risk",
        "capital_at_risk_pct", "lot_size", "credit_to_risk", "theta_per_day_per_lot",
        "be_width_ratio", "score", "score_detail", "rank", "eligibility", "reasons_against",
        "reasons_for", "net_credit", "max_loss", "be_lower", "be_upper", "net_delta", "net_theta",
        "net_credit_inr_per_lot", "max_loss_inr_per_lot", "payoff", "pnl_pts", "max_profit_pts",
        "max_loss_pts", "max_profit_inr", "max_loss_inr", "breakevens", "sizing", "risk_budget_inr",
        "risk_per_trade", "as_of", "pricing", "expiry_rank_detail", "blocked_reason",
    ])
    def test_field_is_read(self, field):
        assert re.search(rf"\.{re.escape(field)}\b", JS), f"page never reads `{field}`"

    def test_one_card_per_expiry_with_its_own_decision(self):
        card = _fn("_structureCard")
        assert "structureDecision(row, name)" in card
        assert "isRecommendedPair(row.expiry, name)" in card
        assert "_pricedAsOf(t,row)" in card                      # pricing as-of on every card
        assert "row.ts_ist" in _fn("_pricedAsOf")
        assert "decision evaluated on the" not in JS             # no borrowed primary decision
        full = _fn("renderFullTicket")
        assert "rows.map(r=>" in full and "_structureCard(r, name, 'ticket'" in full
        dash = _fn("renderDashboardTicket")
        assert "_structureCard(row, 'iron_fly', 'dash')" in dash
        assert "_structureCard(row, 'iron_condor', 'dash')" in dash
        # honest empty / excluded / error states, log disabled
        assert "No ${label} ticket for this expiry" in card
        assert "Nothing is estimated in its place" in card
        assert "const canLog = !err && decisionTradeable(dec) && lots>=1" in card
        assert "cmpExcluded()" in dash and "cmpExcluded()" in full

    def test_greeks_payoff_and_sizing_come_from_the_api(self):
        assert "stratScore.fly_ticket" not in _fn("renderTicketGreeks")
        g = _fn("renderTicketGreeks")
        assert "focusStructure()" in g and "t.net_delta" in g and "t.net_theta" in g
        p = _fn("renderPayoff")
        assert "t.payoff" in p and "po.points" in p and "pnl_pts" in p
        assert "po.max_profit_pts" in p and "po.max_loss_pts" in p
        assert "pnl=" not in p.replace(" ", "")                 # no payoff formula in JS
        sz = _fn("renderSizingPanel")
        assert "cmpData.sizing" in sz and "s.n_lots" in sz and "s.capital_at_risk" in sz
        assert "t.max_loss_inr_per_lot" in sz and "s.capital_at_risk_pct" in sz

    def test_expiries_table(self):
        assert 'id="cmp-table"' in HTML
        t = _fn("renderExpiryTable")
        for col in ("Expiry", "DTE", "ATM IV", "RV horizon", "VRP", "EM", "Fly cr/risk",
                    "Condor cr/risk", "Θ/day", "BE/EM", "Decision", "Score", "Rank"):
            assert col in t, col
        assert "cmp-rec" in t and "cmp-excl" in t and "cmp-detail" in t
        assert "toggleCmpRow(" in t and 'title="${escHtml(reasons' in t   # hover + expand
        assert "class=\"tbl-wrap\" id=\"cmp-table\"" in HTML                # scrolls on phone width
        assert ".tbl-wrap{overflow-x:auto}" in HTML
        assert "@media(max-width:700px){.ticket-pair{grid-template-columns:1fr}" in HTML


class TestLoggingSendsTheApiTicket:

    def test_quick_log_trade_body(self):
        q = _fn("quickLogTrade")
        assert "async function quickLogTrade(structure, expiry, source)" in q
        assert "strategy_name: structure" in q
        assert "strategy_name: 'iron_fly'" not in q
        assert "const lots = s.n_lots;" in q
        assert "n_lots:        lots" in q
        assert "t.legs.map(l=>({strike:l.strike, opt_type:l.opt_type, direction:l.action, entry_price:l.price}))" in q
        assert "entry_credit:  t.net_credit" in q and "max_loss_pts:  t.max_loss" in q
        assert "confirmLogAllowed(structureDecision(row, structure))" in q
        assert "_WHATIF_" not in q and "localStorage" not in q
        assert "Math.floor" not in q
        # condor button logs a condor
        card = _fn("_structureCard")
        assert "quickLogTrade('${name}','${row.expiry}','${source}')" in card

    def test_whatif_is_labelled_and_isolated(self):
        assert "let _WHATIF_CAPITAL" in JS and "let _WHATIF_RISK_PCT" in JS
        assert "_CAPITAL * _RISK_BUDGET_PCT" not in JS
        assert "What-if (browser only, never logged)" in JS
        assert "what-if · browser only" in HTML
        # nothing outside the sizing what-if line and the Risk tab reads them
        users = {m.group(1) for m in re.finditer(r"function\s+(\w+)\s*\([^)]*\)\s*\{[^\0]*?_WHATIF_", JS)}
        for name in ("quickLogTrade", "_structureCard", "renderDashboardTicket", "renderFullTicket",
                     "renderExpiryTable", "renderPayoff"):
            assert "_WHATIF_" not in _fn(name), name

    def test_no_decision_means_no_log(self):
        c = _fn("confirmLogAllowed")
        assert "return false" in c.split("if(!d)")[1].split("}")[0]
        assert "Log this trade anyway" not in c.split("AMBER")[0]


class TestInlineScriptParses:

    def test_node_check(self, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")
        js = tmp_path / "inline.js"
        js.write_text(JS)
        rc = subprocess.run([node, "--check", str(js)], capture_output=True, text=True)
        assert rc.returncode == 0, rc.stderr


# ── 2. the API fields added for the page ──────────────────────────────────────

@pytest.fixture
def api(tmp_path, monkeypatch):
    _rich_settings(monkeypatch)
    with _build_api(tmp_path, monkeypatch) as c:
        yield c


def _payoff_check(ticket, lot_size):
    from backend.quant.risk_profile import terminal_payoff
    po = ticket["payoff"]
    pts = po["points"]
    assert len(pts) >= 4
    spots = [p["spot"] for p in pts]
    assert spots == sorted(spots) and len(set(spots)) == len(spots)
    legs = [{"strike": l["strike"], "opt_type": l["opt_type"], "action": l["action"], "qty": l["qty"]}
            for l in ticket["legs"]]
    for p in pts:
        assert p["pnl_pts"] == pytest.approx(terminal_payoff(p["spot"], legs, ticket["net_credit"]), abs=0.02)
        assert p["pnl_inr"] == pytest.approx(p["pnl_pts"] * lot_size, abs=0.02 * lot_size)
    strikes = sorted({l["strike"] for l in ticket["legs"]})
    assert po["strikes"] == strikes
    assert all(k in spots for k in strikes)                      # every kink is a point
    assert po["range"][0] < strikes[0] and po["range"][1] > strikes[-1]
    assert po["lot_size"] == lot_size
    assert po["max_profit_pts"] == pytest.approx(max(p["pnl_pts"] for p in pts), abs=0.02)
    assert po["max_loss_pts"] == pytest.approx(-min(p["pnl_pts"] for p in pts), abs=0.02)
    assert po["max_loss_pts"] == pytest.approx(ticket["max_loss"], abs=0.02)
    assert po["max_profit_inr"] == pytest.approx(po["max_profit_pts"] * lot_size, abs=0.02 * lot_size)
    assert po["max_loss_inr"] == pytest.approx(po["max_loss_pts"] * lot_size, abs=0.02 * lot_size)
    assert po["breakevens"] == ticket["risk_profile"]["breakevens"]
    for b in po["breakevens"]:
        assert b in spots
    assert "terminal_payoff" in po["basis"]


class TestTicketPayoffAndInr:

    def test_every_compare_ticket_carries_payoff_and_inr_per_lot(self, api):
        from backend.quant import contracts
        from backend.settings import get_settings
        body = api.get("/api/expiries/compare").json()
        assert len(body["rows"]) == len(EXPIRIES)
        for row in body["rows"]:
            lot = contracts.lot_size_for("NIFTY", row["ts_ist"], get_settings())
            for name in ("iron_fly", "iron_condor"):
                s = row["structures"][name]
                t = s["ticket"]
                assert t["lot_size"] == lot == s["lot_size"]
                assert t["net_credit_inr_per_lot"] == pytest.approx(t["net_credit"] * lot, abs=0.01 * lot)
                assert t["max_loss_inr_per_lot"] == pytest.approx(t["max_loss"] * lot, abs=0.01 * lot)
                _payoff_check(t, lot)

    def test_strategy_score_tickets_carry_the_same_payoff(self, api):
        cmp_ = api.get("/api/expiries/compare").json()
        for row in cmp_["rows"]:
            sc = api.get(f"/api/strategy/score?expiry={row['expiry']}").json()
            assert sc["fly_ticket"]["payoff"] == row["structures"]["iron_fly"]["ticket"]["payoff"]
            assert sc["condor_ticket"]["payoff"] == row["structures"]["iron_condor"]["ticket"]["payoff"]
            assert sc["fly_ticket"]["lot_size"] == row["structures"]["iron_fly"]["ticket"]["lot_size"]
            _payoff_check(sc["fly_ticket"], sc["fly_ticket"]["lot_size"])

    def test_fly_payoff_shape(self, api):
        body = api.get("/api/expiries/compare").json()
        t = body["rows"][0]["structures"]["iron_fly"]["ticket"]
        po = t["payoff"]
        atm = [l["strike"] for l in t["legs"] if l["action"] == "sell"][0]
        peak = next(p for p in po["points"] if p["spot"] == atm)
        assert peak["pnl_pts"] == pytest.approx(t["net_credit"], abs=0.02)
        assert po["points"][0]["pnl_pts"] == pytest.approx(-t["max_loss"], abs=0.02)
        assert po["points"][-1]["pnl_pts"] == pytest.approx(-t["max_loss"], abs=0.02)
        assert len(po["breakevens"]) == 2 and po["breakevens"][0] < atm < po["breakevens"][1]


class TestSizingBlock:

    def test_sizing_comes_from_config_risk(self, api):
        from backend.settings import get_settings
        cfg = get_settings()
        body = api.get("/api/expiries/compare").json()
        sz = body["sizing"]
        assert sz["capital"] == cfg.risk.capital
        assert sz["risk_per_trade"] == cfg.risk.risk_per_trade
        assert sz["risk_budget_inr"] == pytest.approx(cfg.risk.capital * cfg.risk.risk_per_trade)
        assert sz["source"] == "config.toml [risk]"
        for row in body["rows"]:
            for name in ("iron_fly", "iron_condor"):
                s = row["structures"][name]
                assert s["n_lots"] == int(sz["risk_budget_inr"] // (s["ticket"]["max_loss"] * s["lot_size"]))
                # ticket.max_loss is rounded to 2 dp; capital_at_risk is sized on the raw value
                assert s["capital_at_risk"] == pytest.approx(
                    s["ticket"]["max_loss"] * s["lot_size"] * s["n_lots"], abs=0.01 * s["lot_size"] * s["n_lots"])
                assert s["capital_at_risk_pct"] == pytest.approx(100 * s["capital_at_risk"] / cfg.risk.capital, abs=0.01)

    def test_every_row_has_its_timestamps(self, api):
        body = api.get("/api/expiries/compare").json()
        for row in body["rows"]:
            assert row["ts_ist"]
            for name in ("iron_fly", "iron_condor"):
                pr = row["structures"][name]["ticket"]["pricing"]
                assert pr["as_of"] and pr["model"] and pr["price_source"]

    def test_missing_contract_spec_gives_points_only(self, monkeypatch):
        """Without a lot size the ticket keeps its points and reports null ₹
        instead of guessing."""
        import types
        from backend.api import common
        from backend.quant import contracts
        from backend.quant.strategies import Leg, StrategyCandidate
        monkeypatch.setattr(common, "ticket_lot_size", lambda snap, cfg=None: None)
        cand = StrategyCandidate(
            name="iron_fly_6pct",
            legs=[Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"), Leg(25400, "CE", "buy"), Leg(22600, "PE", "buy")],
            net_credit=300.0, max_profit=300.0, max_loss=1100.0, be_lower=23700.0, be_upper=24300.0,
            leg_prices=[320.0, 290.0, 160.0, 150.0],
        )
        snap = types.SimpleNamespace(symbol="NIFTY", ts_ist="2026-11-11T13:55:00+05:30", spot=24000.0,
                                     forward=24100.0, r=0.065, dte_eff=4.0, dte_cal=6, expiry="2026-11-17")
        t = common.ticket_payload(cand, snap, pricing_block={"model": "x"})
        assert t["lot_size"] is None and t["net_credit_inr_per_lot"] is None and t["max_loss_inr_per_lot"] is None
        assert t["payoff"]["max_loss_inr"] is None
        assert all(p["pnl_inr"] is None for p in t["payoff"]["points"])
        assert t["payoff"]["max_loss_pts"] == pytest.approx(1100.0)
        assert t["payoff"]["max_profit_pts"] == pytest.approx(300.0)
        assert t["payoff"]["breakevens"] == [23700.0, 24300.0]
        assert contracts  # imported for clarity of what was stubbed
