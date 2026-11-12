"""
rules/ledger.py — independent shadow (paper) ledgers per rule variant (step S3).

    led = Ledger(db, rule_version, mode="backtest", experiment_id="X",
                 initial_equity_inr=500000, equity_source="config.toml [risk].capital")
    pos = led.open(evaluation_row, candidate, entry_ts_ist=..., schedule=...)
    dec = led.process_mark(pos, mark)            # writes shadow_mark; closes on an exit

One ledger per (rule_id, version, mode, experiment_id), stored in
shadow_ledger.  Each ledger is an independent portfolio:

  equity          starting equity + realised NET P&L of this ledger's closed
                  positions (equity_reference = equity at entry).  A closed
                  position whose net P&L is unknown (exit costs unavailable)
                  makes the equity unknown — it is never treated as zero.
  open position   at most one (template max_open_per_variant = 1; the
                  partial unique index on shadow_position enforces it too).
  open risk       contractual max loss of THIS ledger's open position(s).

Decision I2 (aggregate-risk scope).  The hashed version-1 template says
`aggregate_scope = all_v1_variants_same_mode_and_experiment` and assumption I2
describes one account across variants.  The user's decision is that each
variant is an independent portfolio with its own equity.  Changing the v1
text would change every v1 content hash, so v1 is left untouched and the
ledger applies the decision as LEDGER BEHAVIOUR: the 2 % aggregate limit is
checked against the variant's own ledger equity and open risk
(`AGGREGATE_SCOPE = "per_variant_ledger"`, recorded on every ledger row).
A trade in one variant therefore never changes another variant's equity,
open risk, sizing or one-open-position check.  A version 2 should pin this
in its definition.

Net P&L = gross − opening costs − closing costs, every component stored
(shadow_position.costs_json, gross_pnl_inr, entry_costs_inr, exit_costs_inr,
net_pnl_inr).  Costs come from the dated schedule (rules.costs_dated); a
date without cited costs refuses the entry, or (at exit) leaves the exit
costs and net P&L NULL with the reason recorded.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any, Iterable, Optional

import pytz
from sqlalchemy.orm import Session

from . import costs_dated as C
from .evaluate import condor_max_loss_per_lot, size_by_risk_budget
from .exits import (EmergencyState, ExitDecision, Mark, PositionView, decide_exit,
                    last_session_before_expiry, ROLES)
from .models import ShadowLedgerRow, ShadowMarkRow, ShadowPositionRow
from .schema import RuleVersion
from .status import MODES, Status
from .store import RuleVersionConflict, get_row

IST = pytz.timezone("Asia/Kolkata")
AGGREGATE_SCOPE = "per_variant_ledger"          # decision I2, ledger behaviour (see module doc)


class LedgerRefusal(RuntimeError):
    def __init__(self, status: Any, reason: str):
        self.status = str(status)
        self.reason = reason
        super().__init__(f"{self.status}: {reason}")


class LedgerError(RuntimeError):
    pass


def _now() -> str:
    return dt.datetime.now(IST).isoformat(timespec="seconds")


def _iso(x):
    if isinstance(x, (dt.datetime, dt.date)):
        return x.isoformat()
    return x


def _aware(ts: dt.datetime, what: str) -> dt.datetime:
    if not isinstance(ts, dt.datetime) or ts.tzinfo is None:
        raise ValueError(f"{what} must be a timezone-aware datetime")
    return ts.astimezone(IST)


ENTRY_TIER_SAME_SESSION = "TIER_B_SNAPSHOT"     # live: fill on the decision session (decision-time snapshot rule)
ENTRY_TIER_NEXT_SESSION = "TIER_B_DAILY"        # daily DERIVED-EOD: fill on the NEXT exchange session


def check_entry_timing(evaluation_row, candidate, entry_ts: dt.datetime,
                       sessions: Optional[Iterable[dt.date]] = None) -> None:
    """Review-A: an entry may never precede the decision it executes, and it
    must fall in the session the tier rule allows:

      TIER_B_SNAPSHOT  entry on the decision session, at/after the decision instant
      TIER_B_DAILY     entry on the NEXT exchange session after the decision
                       session (`sessions` when given, else feed.calendar)

    The decision instant is the candidate's decision_ts_ist; it must agree with
    the evaluation row's decision_ts_ist.  Raises LedgerError otherwise."""
    entry_ts = _aware(entry_ts, "entry_ts_ist")
    cdec = getattr(candidate, "decision_ts_ist", None)
    if not isinstance(cdec, dt.datetime) or cdec.tzinfo is None:
        raise LedgerError(f"candidate has no timezone-aware decision_ts_ist ({cdec!r}): entry timing unverifiable")
    cdec = cdec.astimezone(IST)
    edec_raw = getattr(evaluation_row, "decision_ts_ist", None)
    if edec_raw:
        edec = dt.datetime.fromisoformat(edec_raw)
        edec = IST.localize(edec) if edec.tzinfo is None else edec.astimezone(IST)
        if edec != cdec:
            raise LedgerError(f"candidate decision instant {cdec.isoformat()} != evaluation {evaluation_row.id} "
                              f"decision instant {edec.isoformat()}")
    if entry_ts < cdec:
        raise LedgerError(f"entry {entry_ts.isoformat()} precedes the decision instant {cdec.isoformat()} "
                          f"(look-ahead)")
    dday, eday = cdec.date(), entry_ts.date()
    tier = getattr(candidate, "data_tier", None)
    if tier == ENTRY_TIER_SAME_SESSION:
        if eday != dday:
            raise LedgerError(f"{tier}: entry session {eday} is not the decision session {dday} "
                              f"(live tier fills on the decision session only)")
    elif tier == ENTRY_TIER_NEXT_SESSION:
        later = sorted(s for s in (sessions or ()) if s > dday)
        if later:
            nxt, src = later[0], "the supplied exchange session list"
        else:
            from backend.feed.calendar import next_trading_day
            nxt, src = next_trading_day(dday), "feed.calendar next_trading_day"
        if eday != nxt:
            raise LedgerError(f"{tier} (DERIVED-EOD): entry session {eday} is not the next exchange session {nxt} "
                              f"after the decision session {dday} (per {src})")
    else:
        raise LedgerError(f"candidate data_tier {tier!r} has no entry-timing rule")


class Ledger:
    def __init__(self, db: Session, rv: RuleVersion, mode: str, experiment_id: Optional[str] = None, *,
                 initial_equity_inr: Optional[float] = None, equity_source: Optional[str] = None,
                 schedule: Optional[C.CostSchedule] = None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
        if get_row(db, rv.rule_id, rv.version) is None:
            raise RuleVersionConflict(f"{rv.rule_id} v{rv.version} is not registered")
        self.db, self.rv, self.mode, self.experiment_id = db, rv, mode, experiment_id
        self.schedule = schedule or C.load_schedule()
        row = self._ledger_row()
        if row is None:
            if initial_equity_inr is None or not equity_source:
                raise LedgerError(f"ledger {self.key} does not exist: initial_equity_inr and equity_source "
                                  f"are required to create it")
            if not (isinstance(initial_equity_inr, (int, float)) and math.isfinite(initial_equity_inr)
                    and initial_equity_inr > 0):
                raise ValueError(f"initial_equity_inr must be finite and > 0, got {initial_equity_inr!r}")
            row = ShadowLedgerRow(rule_id=rv.rule_id, version=rv.version, content_hash=rv.content_hash,
                                  mode=mode, experiment_id=experiment_id,
                                  initial_equity_inr=float(initial_equity_inr), equity_source=equity_source,
                                  aggregate_scope=AGGREGATE_SCOPE, cost_schedule_id=self.schedule.schedule_id,
                                  created_at=_now())
            db.add(row)
            db.flush()
        elif initial_equity_inr is not None and abs(row.initial_equity_inr - float(initial_equity_inr)) > 1e-9:
            raise LedgerError(f"ledger {self.key} exists with starting equity {row.initial_equity_inr}; "
                              f"it cannot be restarted with {initial_equity_inr}")
        if row.content_hash != rv.content_hash:
            raise RuleVersionConflict(f"ledger {self.key} belongs to hash {row.content_hash[:12]}…")
        self.row = row

    # ── identity / queries ───────────────────────────────────────────────────
    @property
    def key(self) -> tuple:
        return (self.rv.rule_id, self.rv.version, self.mode, self.experiment_id)

    def _filter(self, q, model):
        q = q.filter(model.rule_id == self.rv.rule_id, model.version == self.rv.version, model.mode == self.mode)
        if self.experiment_id is None:
            return q.filter(model.experiment_id.is_(None))
        return q.filter(model.experiment_id == self.experiment_id)

    def _ledger_row(self) -> Optional[ShadowLedgerRow]:
        return self._filter(self.db.query(ShadowLedgerRow), ShadowLedgerRow).one_or_none()

    def positions(self, status: Optional[str] = None) -> list[ShadowPositionRow]:
        q = self._filter(self.db.query(ShadowPositionRow), ShadowPositionRow)
        if status:
            q = q.filter(ShadowPositionRow.status == status)
        return q.order_by(ShadowPositionRow.id).all()

    def open_positions(self) -> list[ShadowPositionRow]:
        return self.positions("open")

    def open_risk_inr(self) -> float:
        return float(sum(p.max_contractual_loss_inr for p in self.open_positions()))

    def realized_net_pnl_inr(self) -> float:
        tot = 0.0
        for p in self.positions():
            if p.status == "open":
                continue
            if p.net_pnl_inr is None:
                raise LedgerError(f"position {p.id} ({p.status}) has no net P&L "
                                  f"({json.loads(p.costs_json or '{}').get('exit_unavailable', 'unknown')}): "
                                  f"ledger equity is unknown")
            tot += p.net_pnl_inr
        return tot

    def equity_inr(self) -> float:
        return self.row.initial_equity_inr + self.realized_net_pnl_inr()

    # ── entry ────────────────────────────────────────────────────────────────
    def open(self, evaluation_row, candidate, *, entry_ts_ist: dt.datetime, allow_unapproved: Optional[str] = None,
             lot_size: Optional[int] = None, sessions: Optional[Iterable[dt.date]] = None,
             provenance: Optional[dict] = None, execution_reprice: Optional[str] = None) -> ShadowPositionRow:
        """Open the candidate in this ledger.

        `evaluation_row` is the rule_evaluation row of this variant / mode /
        experiment for the session.  It must be APPROVED unless
        `allow_unapproved` names why it is opened anyway (recorded in the
        position; used only for hand-picked engineering runs)."""
        rv, T = self.rv, self.rv.template
        entry_ts = _aware(entry_ts_ist, "entry_ts_ist")
        sessions = list(sessions) if sessions is not None else None
        ev = evaluation_row
        if (ev.rule_id, ev.version, ev.content_hash, ev.mode, ev.experiment_id) != \
                (rv.rule_id, rv.version, rv.content_hash, self.mode, self.experiment_id):
            raise LedgerError(f"evaluation {ev.id} belongs to {ev.rule_id} v{ev.version} {ev.mode}/"
                              f"{ev.experiment_id}, not ledger {self.key}")
        if candidate is None or not getattr(candidate, "selected", False):
            raise LedgerRefusal(Status.REJECTED_NO_VALID_STRIKES, "no selected candidate to open")
        if ev.session_date != candidate.session_date.isoformat():
            raise LedgerError(f"evaluation session {ev.session_date} != candidate session {candidate.session_date}")
        if ev.status != Status.APPROVED.value and not allow_unapproved:
            raise LedgerRefusal(ev.status, f"evaluation {ev.id} is {ev.status}, not APPROVED: no entry")
        check_entry_timing(ev, candidate, entry_ts, sessions)
        # Chronology: positions are opened in time order.  A new entry must come
        # after every earlier position's entry AND exit, otherwise two positions
        # overlap (max_open_per_variant) and equity_inr() — which adds every
        # closed position's realised P&L — would size this trade on P&L realised
        # after its entry (look-ahead).
        for p in self.positions():
            p_entry = dt.datetime.fromisoformat(p.entry_ts_ist)
            if entry_ts <= p_entry:
                raise LedgerError(f"entry {entry_ts.isoformat()} is not after position {p.id}'s entry "
                                  f"{p.entry_ts_ist}: ledger {self.key} positions must be opened in time order")
            if p.exit_ts_ist and entry_ts <= dt.datetime.fromisoformat(p.exit_ts_ist):
                raise LedgerError(f"entry {entry_ts.isoformat()} is not after position {p.id}'s exit "
                                  f"{p.exit_ts_ist}: it would overlap that position and size on P&L realised "
                                  f"after this entry (look-ahead)")
        n_open = len(self.open_positions())
        if n_open >= T.concurrency.max_open_per_variant:
            raise LedgerRefusal(T.concurrency.already_open_status,
                                f"{n_open} open position(s) in ledger {self.key} (max "
                                f"{T.concurrency.max_open_per_variant})")
        ls = lot_size if lot_size is not None else candidate.lot_size
        if not (isinstance(ls, int) and ls > 0):
            raise LedgerRefusal(T.data_quality.data_quality_status, f"lot size unknown ({ls!r}): cannot size")
        mult = float(candidate.multiplier or 1.0)
        credit = candidate.net_credit_pts
        if not (isinstance(credit, (int, float)) and math.isfinite(credit) and credit > 0):
            raise LedgerRefusal(T.strikes.no_valid_status, f"gross credit {credit!r} is not positive")
        wp, wc = candidate.wing_actual_pts.get("put"), candidate.wing_actual_pts.get("call")
        max_loss_pts = max(wp, wc) - credit
        if candidate.contractual_max_loss_pts is not None and \
                abs(candidate.contractual_max_loss_pts - max_loss_pts) > 1e-6:
            raise LedgerError(f"max loss mismatch: candidate {candidate.contractual_max_loss_pts} vs "
                              f"wings {max_loss_pts}")
        mlpl = condor_max_loss_per_lot(wp, wc, credit, ls, mult)

        equity = self.equity_inr()
        open_risk = self.open_risk_inr()
        rb = size_by_risk_budget(equity, mlpl, open_risk, T.sizing)
        if rb.status is not None:
            raise LedgerRefusal(rb.status, f"{rb.reason} (ledger equity ₹{equity:,.2f}, open risk "
                                           f"₹{open_risk:,.2f}, scope {AGGREGATE_SCOPE})")
        lots = rb.lots
        if ev.lots is not None and ev.lots != lots and not execution_reprice:
            raise LedgerError(f"evaluation sized {ev.lots} lot(s), ledger sizes {lots}")

        try:
            o_cost, est_close = C.condor_round_trip_estimate(self.schedule, candidate, entry_ts.date(),
                                                             lots=lots, lot_size=ls)
        except C.CostsUnavailable as e:
            raise LedgerRefusal(T.strikes.no_valid_status, str(e)) from e
        units = ls * lots * mult
        gross_credit_inr = credit * units
        net_after_rt = gross_credit_inr - o_cost.total - est_close.total
        if T.entry.require_positive_net_credit_after_costs and not net_after_rt > 0:
            raise LedgerRefusal(T.strikes.no_valid_status,
                                f"credit ₹{gross_credit_inr:,.2f} − estimated round-trip costs "
                                f"₹{o_cost.total + est_close.total:,.2f} = ₹{net_after_rt:,.2f} is not positive (I1/I4)")

        tsess, tsrc = last_session_before_expiry(candidate.expiry, sessions)
        legs = []
        for r in ROLES:
            l = candidate.legs[r]
            legs.append({"role": r, "side": l.side, "opt_type": l.opt_type, "strike": l.strike, "qty": l.qty,
                         "entry_price": l.price, "price_side": l.price_side, "price_label": l.price_label,
                         "delta": l.delta, "bid": l.bid, "ask": l.ask, "close": l.close, "volume": l.volume,
                         "source": l.source, "data_tier": l.data_tier})
        legs_doc = {
            "legs": legs, "decision_ts_ist": _iso(candidate.decision_ts_ist), "entry_ts_ist": entry_ts.isoformat(),
            "source": candidate.source, "data_tier": candidate.data_tier, "result_label": candidate.result_label,
            "expiry": candidate.expiry.isoformat(), "dte": candidate.actual_dte, "spot": candidate.spot,
            "wing_target_pts": candidate.wing_target_pts, "wing_actual_pts": candidate.wing_actual_pts,
            "max_loss_pts": max_loss_pts, "multiplier": mult,
            "time_exit_session": tsess.isoformat(), "time_exit_session_source": tsrc,
            "sizing": {"equity_at_entry_inr": equity, "open_risk_inr": open_risk, "lots": lots,
                       "max_loss_per_lot_inr": mlpl, "binding": rb.binding, "budget_inr": rb.budget_inr,
                       "aggregate_scope": AGGREGATE_SCOPE},
            "evaluation": {"id": ev.id, "status": ev.status, "first_failed_gate": ev.first_failed_gate},
            "allow_unapproved": allow_unapproved,
            "execution_reprice": ({"reason": execution_reprice, "evaluation_lots": ev.lots, "ledger_lots": lots}
                                  if execution_reprice else None),
            "provenance": provenance or {},
        }
        costs_doc = {"schedule_id": self.schedule.schedule_id, "entry": o_cost.to_dict(),
                     "entry_citations": o_cost.citations,
                     "round_trip_estimate_at_entry": {"opening": o_cost.total, "closing_estimate": est_close.total,
                                                      "basis": "exit legs reversed at entry prices on the entry "
                                                               "date's rates (I4)"},
                     "net_credit_after_round_trip_estimate_inr": net_after_rt}
        pos = ShadowPositionRow(
            rule_id=rv.rule_id, version=rv.version, content_hash=rv.content_hash, mode=self.mode,
            experiment_id=self.experiment_id, entry_evaluation_id=ev.id, symbol=T.instrument,
            expiry=candidate.expiry.isoformat(), legs_json=json.dumps(legs_doc, default=_iso), lots=lots,
            lot_size=ls, entry_ts_ist=entry_ts.isoformat(), entry_credit_gross_pts=float(credit),
            entry_credit_net_inr=gross_credit_inr - o_cost.total, entry_costs_inr=o_cost.total,
            max_contractual_loss_inr=mlpl * lots, status="open", created_at=_now(),
            data_tier=candidate.data_tier, result_label=candidate.result_label,
            costs_json=json.dumps(costs_doc, default=_iso))
        self.db.add(pos)
        self.db.flush()
        return pos

    # ── marks / exits ────────────────────────────────────────────────────────
    def _own(self, pos: ShadowPositionRow) -> None:
        if (pos.rule_id, pos.version, pos.mode, pos.experiment_id) != self.key:
            raise LedgerError(f"position {pos.id} is not in ledger {self.key}")

    def position_view(self, pos: ShadowPositionRow) -> PositionView:
        doc = json.loads(pos.legs_json)
        return PositionView(entry_credit_pts=pos.entry_credit_gross_pts, max_loss_pts=float(doc["max_loss_pts"]),
                            expiry=dt.date.fromisoformat(pos.expiry),
                            last_session_before_expiry=dt.date.fromisoformat(doc["time_exit_session"]),
                            last_session_source=doc.get("time_exit_session_source", ""),
                            entry_ts_ist=dt.datetime.fromisoformat(pos.entry_ts_ist))

    def _emergency_state(self, pos: ShadowPositionRow) -> EmergencyState:
        last = (self.db.query(ShadowMarkRow).filter(ShadowMarkRow.position_id == pos.id)
                .order_by(ShadowMarkRow.ts_ist.desc()).first())
        if last is None:
            return EmergencyState()
        return EmergencyState(consecutive=last.emergency_consecutive or 0,
                              last_reading_ts=dt.datetime.fromisoformat(last.ts_ist))

    def process_mark(self, pos: ShadowPositionRow, mark: Mark) -> ExitDecision:
        self._own(pos)
        if pos.status != "open":
            raise LedgerError(f"position {pos.id} is {pos.status}: no further marks")
        ts = _aware(mark.ts_ist, "mark.ts_ist")
        if ts <= dt.datetime.fromisoformat(pos.entry_ts_ist):
            raise LedgerError(f"mark {ts.isoformat()} is not after the entry {pos.entry_ts_ist}")
        last = (self.db.query(ShadowMarkRow).filter(ShadowMarkRow.position_id == pos.id)
                .order_by(ShadowMarkRow.ts_ist.desc()).first())
        if last is not None and ts <= dt.datetime.fromisoformat(last.ts_ist):
            raise LedgerError(f"mark {ts.isoformat()} is not after the previous mark {last.ts_ist}")
        view = self.position_view(pos)
        # DAILYRESEARCH (R1): the regime's spread haircut against us on a daily
        # mark's closes; None for every primary / ablation (unchanged)
        dec = decide_exit(view, mark, self.rv.template.exits, self._emergency_state(pos),
                          research=self.rv.research)
        units = pos.lot_size * pos.lots * float(json.loads(pos.legs_json).get("multiplier", 1.0))
        mpnl = None if dec.liquidation_debit_pts is None else \
            (pos.entry_credit_gross_pts - dec.liquidation_debit_pts) * units
        self.db.add(ShadowMarkRow(
            position_id=pos.id, ts_ist=ts.isoformat(), data_tier=mark.data_tier,
            liquidation_debit_pts=dec.liquidation_debit_pts, mark_pnl_inr=mpnl,
            stress_prob=mark.stress_prob.value if mark.stress_prob else None,
            touch_prob=mark.touch_prob.value if mark.touch_prob else None,
            emergency_consecutive=dec.emergency_consecutive,
            detail_json=json.dumps({**dec.to_dict(), "source": mark.source,
                                    "mark_pnl_basis": "gross, before costs"}, default=_iso)))
        self.db.flush()
        if dec.exit_reason:
            self._close(pos, dec, ts, units)
        return dec

    def _close(self, pos: ShadowPositionRow, dec: ExitDecision, ts: dt.datetime, units: float) -> None:
        prices = {r: dec.leg_prices[r]["price"] for r in ROLES}
        costs = json.loads(pos.costs_json or "{}")
        exit_costs = None
        try:
            cb = C.order_costs(self.schedule, ts.date(),
                               C.closing_fills(prices, lot_size=pos.lot_size, lots=pos.lots,
                                               multiplier=units / (pos.lot_size * pos.lots)))
            exit_costs = cb.total
            costs["exit"] = cb.to_dict()
            costs["exit_citations"] = cb.citations
            if dec.exit_debit_pts is not None and abs(dec.exit_debit_pts - (dec.liquidation_debit_pts or 0)) > 1e-9:
                costs["exit_note"] = ("closing costs computed on the bar-close leg prices; the stop fill "
                                      "(bar worst debit) has no per-leg prices")
        except C.CostsUnavailable as e:
            costs["exit_unavailable"] = str(e)
        gross = (pos.entry_credit_gross_pts - dec.exit_debit_pts) * units
        pos.status = "closed"
        pos.exit_ts_ist = ts.isoformat()
        pos.exit_reason = dec.exit_reason
        pos.exit_debit_pts = dec.exit_debit_pts
        pos.exit_costs_inr = exit_costs
        pos.gross_pnl_inr = gross
        pos.net_pnl_inr = None if exit_costs is None else gross - pos.entry_costs_inr - exit_costs
        costs["pnl"] = {"gross_inr": gross, "opening_costs_inr": pos.entry_costs_inr,
                        "closing_costs_inr": exit_costs, "net_inr": pos.net_pnl_inr,
                        "formula": "net = gross - opening costs - closing costs; gross = (entry credit - exit "
                                   "debit) x lot_size x lots x multiplier"}
        pos.costs_json = json.dumps(costs, default=_iso)
        self.db.flush()

    def mark_unresolved(self, pos: ShadowPositionRow, reason: str) -> None:
        """E.g. the position reached expiry without any complete mark at or after
        its time exit: it cannot be priced, so it is not closed at a made-up price."""
        self._own(pos)
        if pos.status != "open":
            raise LedgerError(f"position {pos.id} is {pos.status}")
        costs = json.loads(pos.costs_json or "{}")
        costs["unresolved"] = reason
        pos.costs_json = json.dumps(costs)
        pos.status = "unresolved"
        self.db.flush()

    def summary(self) -> dict:
        try:
            eq = self.equity_inr()
        except LedgerError as e:
            eq = f"unknown: {e}"
        return {"key": list(self.key), "initial_equity_inr": self.row.initial_equity_inr,
                "equity_source": self.row.equity_source, "aggregate_scope": self.row.aggregate_scope,
                "equity_inr": eq, "open_positions": len(self.open_positions()),
                "open_risk_inr": self.open_risk_inr(), "n_positions": len(self.positions())}


__all__ = ["Ledger", "LedgerRefusal", "LedgerError", "AGGREGATE_SCOPE", "check_entry_timing"]
