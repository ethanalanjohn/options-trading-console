"""
feed/base.py — BrokerFeed protocol and shared data types.

All three feed implementations (Dhan, Upstox, NSE scrape) satisfy this
Protocol so the rest of the code is indifferent to the active backend.
ChainSnapshot is the canonical data contract; it is what gets persisted.
"""
from __future__ import annotations
import dataclasses
from datetime import date
from typing import Optional, Protocol, runtime_checkable

import pandas as pd


# ---------------------------------------------------------------------------
# Per-strike leg data
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class OptionLeg:
    strike: float
    opt_type: str           # "CE" | "PE"
    bid: Optional[float]
    ask: Optional[float]
    ltp: Optional[float]
    bid_qty: Optional[int]
    ask_qty: Optional[int]
    oi: Optional[int]
    prev_oi: Optional[int]
    volume: Optional[int]
    iv_broker: Optional[float]  # broker-supplied IV (may be None)

    # A two-sided quote wider than this fraction of its own mid is not trusted
    # on its own (typical of far wings and of the post-close order book).
    WIDE_QUOTE_FRAC = 0.15

    @property
    def mid(self) -> Optional[float]:
        """Best single estimate of the option's current price.

        - no usable two-sided quote            -> last traded price
        - tight quote                          -> quote mid
        - wide quote, last trade inside it     -> last traded price
        - wide quote, last trade outside it    -> quote mid (the trade is stale)
        """
        bid, ask, ltp = self.bid, self.ask, self.ltp
        if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
            return ltp
        qmid = (bid + ask) / 2.0
        if (ask - bid) <= self.WIDE_QUOTE_FRAC * qmid:
            return qmid
        if ltp is not None and bid <= ltp <= ask:
            return ltp
        return qmid


# ---------------------------------------------------------------------------
# Chain snapshot — the unit of storage
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class ChainSnapshot:
    symbol: str
    expiry: date
    ts_utc: str                     # ISO-8601 UTC string
    ts_ist: str                     # ISO-8601 IST string
    spot: Optional[float]
    india_vix: Optional[float]
    source: str                     # "dhan" | "upstox" | "nse_scrape"
    status: str                     # "ok" | "failed"
    latency_ms: Optional[int]
    legs: list[OptionLeg] = dataclasses.field(default_factory=list)
    error: Optional[str] = None     # populated when status == "failed"
    # Exchange's own "data as of" time (ISO-8601, IST) when the feed exposes
    # one.  When set, the snapshot is stamped and de-duplicated by this time
    # rather than by when we happened to download it.
    data_ts_ist: Optional[str] = None

    # filled in by the scheduler after snapshot is constructed
    dte_cal: Optional[float] = None
    dte_eff: Optional[float] = None
    weekend_weight: Optional[float] = None
    r: Optional[float] = None
    # Wall-clock IST time of the request (set by the scheduler; persisted as
    # chain_snapshot.fetched_ts_ist).  Last so positional construction is
    # unchanged.
    fetched_ts_ist: Optional[str] = None

    @classmethod
    def failed(
        cls,
        symbol: str,
        expiry: date,
        ts_utc: str,
        ts_ist: str,
        source: str,
        error: str,
        latency_ms: Optional[int] = None,
        spot: Optional[float] = None,
        india_vix: Optional[float] = None,
    ) -> "ChainSnapshot":
        return cls(
            symbol=symbol,
            expiry=expiry,
            ts_utc=ts_utc,
            ts_ist=ts_ist,
            spot=spot,
            india_vix=india_vix,
            source=source,
            status="failed",
            latency_ms=latency_ms,
            legs=[],
            error=error,
        )


# ---------------------------------------------------------------------------
# Margin result (stub — real margin comes from broker API in M5)
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class MarginResult:
    required: float
    available: Optional[float] = None
    source: str = "estimate"


# ---------------------------------------------------------------------------
# BrokerFeed protocol
# ---------------------------------------------------------------------------
@runtime_checkable
class BrokerFeed(Protocol):
    """Interface that Dhan, Upstox, and NSE scrape all satisfy."""

    @property
    def name(self) -> str:
        """Short identifier: "dhan", "upstox", "nse_scrape"."""
        ...

    def expiries(self, symbol: str) -> list[date]:
        """Return available expiry dates for the symbol, sorted ascending."""
        ...

    def chain(self, symbol: str, expiry: date) -> ChainSnapshot:
        """Fetch the full option chain.  MUST return a ChainSnapshot even on
        failure — set status='failed' rather than raising."""
        ...

    def spot(self, symbol: str) -> float:
        """Current underlying price."""
        ...

    def india_vix(self) -> float:
        """Current India VIX value (as a percentage, e.g. 14.2)."""
        ...

    def margin_for_basket(self, legs: list) -> MarginResult:
        """SPAN+exposure margin for a basket of legs."""
        ...

    def ohlc_daily(self, symbol: str, days: int) -> pd.DataFrame:
        """Daily OHLC DataFrame with columns [date, open, high, low, close]."""
        ...
