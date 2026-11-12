"""
rules/marks.py — build exit marks (rules.exits.Mark) from STORED data (step S3).

  daily_marks_from_bhavcopy   one mark per bhavcopy session after the entry, each
                              leg at its own contract's traded CLOSE (TIER_B_DAILY,
                              labelled DERIVED-EOD).  Untraded / zero-volume rows
                              stay in the mark as they are, so the exit logic
                              records the mark as incomplete.  No interpolation,
                              no other strike, no model price.
  live_mark_from_snapshot     one mark from a chain_snapshot (TIER_B_SNAPSHOT):
                              shorts bought at ASK, longs sold at BID.
  bhavcopy_lot_sizes          the contract lot size the exchange printed in the
                              bhavcopy (UDiFF NewBrdLotQty) for each leg.

Forecast readings are not attached here: no calibrated stress / touch
forecast exists yet, so every mark's emergency check is "unavailable".
"""
from __future__ import annotations

import datetime as dt
from typing import Mapping, Optional

import pytz
from sqlalchemy import text

from .exits import LegMark, Mark

IST = pytz.timezone("Asia/Kolkata")
TIER_DAILY = "TIER_B_DAILY"
TIER_LIVE = "TIER_B_SNAPSHOT"


def _q(bind, sql: str, params: dict) -> list:
    with bind.connect() as c:
        return list(c.execute(text(sql), params).fetchall())


def bhavcopy_sessions(bind, symbol: str, start: dt.date, end: dt.date) -> list[dt.date]:
    rows = _q(bind, "SELECT DISTINCT trade_date FROM fo_bhavcopy_row WHERE symbol = :s AND trade_date >= :a "
                    "AND trade_date <= :b ORDER BY trade_date",
              {"s": symbol, "a": start.isoformat(), "b": end.isoformat()})
    return [dt.date.fromisoformat(r[0]) for r in rows]


def bhavcopy_lot_sizes(bind, symbol: str, session: dt.date, expiry: dt.date,
                       legs: Mapping[str, tuple[float, str]]) -> dict[str, Optional[int]]:
    out = {}
    for role, (k, ot) in legs.items():
        rows = _q(bind, "SELECT lot_size FROM fo_bhavcopy_row WHERE symbol = :s AND trade_date = :d AND "
                        "expiry = :e AND strike = :k AND opt_type = :o",
                  {"s": symbol, "d": session.isoformat(), "e": expiry.isoformat(), "k": float(k), "o": ot})
        out[role] = int(rows[0][0]) if rows and rows[0][0] is not None else None
    return out


def daily_mark_on(bind, symbol: str, expiry: dt.date, legs: Mapping[str, tuple[float, str]],
                  session: dt.date) -> Mark:
    """The DERIVED-EOD mark of one bhavcopy session: each leg at its own
    contract's traded close (15:30 IST).  Rows dated after `session` are never
    read.  A contract absent from the day's file stays absent (incomplete)."""
    from backend.feed.calendar import SESSION_CLOSE
    lm = {}
    for role, (k, ot) in legs.items():
        rows = _q(bind, "SELECT close, volume, traded FROM fo_bhavcopy_row WHERE symbol = :s AND "
                        "trade_date = :d AND expiry = :e AND strike = :k AND opt_type = :o",
                  {"s": symbol, "d": session.isoformat(), "e": expiry.isoformat(), "k": float(k), "o": ot})
        if rows:
            c, v, tr = rows[0]
            lm[role] = LegMark(role=role, close=c, volume=v, traded=bool(tr))
    return Mark(ts_ist=IST.localize(dt.datetime.combine(session, SESSION_CLOSE)), data_tier=TIER_DAILY,
                legs=lm, daily=True, source=f"nse_bhavcopy {session.isoformat()} closes (DERIVED-EOD)")


def daily_marks_from_bhavcopy(bind, symbol: str, expiry: dt.date, legs: Mapping[str, tuple[float, str]],
                              after: dt.date, through: Optional[dt.date] = None) -> list[Mark]:
    """Marks for every bhavcopy session in (after, min(through, expiry)).
    `legs` maps role -> (strike, opt_type).  Mark time = 15:30 IST (the close)."""
    end = min(through or expiry, expiry - dt.timedelta(days=1))
    return [daily_mark_on(bind, symbol, expiry, legs, d)
            for d in bhavcopy_sessions(bind, symbol, after + dt.timedelta(days=1), end)]


class SnapshotMismatch(ValueError):
    """The snapshot is not of the position's contracts (wrong expiry / symbol)."""


def live_mark_from_snapshot(bind, snapshot_id: int, legs: Mapping[str, tuple[float, str]], *,
                            expiry, symbol: Optional[str] = None) -> Mark:
    """One TIER_B_SNAPSHOT mark of the position's four contracts.

    Review-A: the snapshot must be of the position's EXPIRY (and symbol, when
    given) — a different expiry's chain has the same strikes but other
    contracts, so it raises SnapshotMismatch instead of pricing the position on
    them.  Each leg is read only at its own (strike, opt_type); a strike the
    snapshot does not list stays absent, so the exit logic records the mark as
    incomplete (never another strike)."""
    want = expiry.isoformat() if isinstance(expiry, dt.date) else str(expiry)
    snap = _q(bind, "SELECT ts_ist, expiry, symbol FROM chain_snapshot WHERE id = :i AND status = 'ok'",
              {"i": snapshot_id})
    if not snap:
        raise LookupError(f"chain_snapshot {snapshot_id} not found or not ok")
    ts_raw, s_exp, s_sym = snap[0]
    if str(s_exp)[:10] != want[:10]:
        raise SnapshotMismatch(f"chain_snapshot {snapshot_id} is expiry {s_exp}, the position's expiry is {want}")
    if symbol is not None and s_sym != symbol:
        raise SnapshotMismatch(f"chain_snapshot {snapshot_id} is symbol {s_sym}, the position's symbol is {symbol}")
    ts = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
    ts = IST.localize(ts) if ts.tzinfo is None else ts.astimezone(IST)
    lm, missing = {}, []
    for role, (k, ot) in legs.items():
        rows = _q(bind, "SELECT bid, ask FROM chain_row WHERE snapshot_id = :i AND strike = :k AND opt_type = :o",
                  {"i": snapshot_id, "k": float(k), "o": ot})
        if rows:
            lm[role] = LegMark(role=role, bid=rows[0][0], ask=rows[0][1])
        else:
            missing.append(f"{role} {float(k):g}{ot}")
    src = f"chain_snapshot {snapshot_id} (expiry {want}) top of book"
    if missing:
        src += "; strikes not in this snapshot: " + ", ".join(missing)
    return Mark(ts_ist=ts, data_tier=TIER_LIVE, legs=lm, daily=False, source=src)


__all__ = ["daily_marks_from_bhavcopy", "daily_mark_on", "live_mark_from_snapshot", "bhavcopy_lot_sizes",
           "bhavcopy_sessions", "SnapshotMismatch"]
