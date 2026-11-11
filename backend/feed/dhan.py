"""
feed/dhan.py — DhanHQ v2 option chain feed (primary source).

API:  POST https://api.dhan.co/v2/optionchain
Rate: 1 request per 3 seconds (enforced via DHAN_LIMITER token bucket).
Auth: access-token + client-id headers.

The feed recomputes IV/greeks from its own Black-76 in M2; Dhan's broker
values are stored in iv_broker for cross-checking only.
"""
from __future__ import annotations
import time
import datetime as dt
import logging
from typing import Optional

import requests

from .base import BrokerFeed, ChainSnapshot, OptionLeg, MarginResult
from .ratelimit import DHAN_LIMITER
from .calendar import is_trading_day

log = logging.getLogger(__name__)

_BASE = "https://api.dhan.co"


class DhanFeed:
    """DhanHQ v2 implementation of BrokerFeed."""

    # Exposed so the scheduler can pace a multi-expiry refresh pass at the
    # limiter's rate instead of queueing on it (main.refresh_all_chains).
    limiter = DHAN_LIMITER

    def __init__(
        self,
        access_token: str,
        client_id: str,
        nifty_security_id: str = "13",
    ) -> None:
        if not access_token or not client_id:
            raise ValueError(
                "Dhan access_token and client_id must be set in config.toml "
                "to use the Dhan feed.  Set broker.primary = 'nse_scrape' "
                "to run without broker credentials."
            )
        self._token = access_token
        self._client_id = client_id
        self._nifty_sid = nifty_security_id
        self._session = requests.Session()
        self._session.headers.update(self._base_headers())

    # ------------------------------------------------------------------
    @property
    def name(self) -> str:
        return "dhan"

    def _base_headers(self) -> dict:
        return {
            "access-token": self._token,
            "client-id": self._client_id,
            "Content-Type": "application/json",
        }

    def _post(self, path: str, payload: dict, timeout: int = 15) -> dict:
        """Rate-limited POST.  Raises on HTTP error or parse failure."""
        DHAN_LIMITER.wait_and_acquire()
        t0 = time.monotonic()
        r = self._session.post(f"{_BASE}{path}", json=payload, timeout=timeout)
        latency_ms = int((time.monotonic() - t0) * 1000)
        r.raise_for_status()
        return r.json(), latency_ms

    def _get(self, path: str, params: dict | None = None, timeout: int = 15):
        DHAN_LIMITER.wait_and_acquire()
        r = self._session.get(f"{_BASE}{path}", params=params, timeout=timeout)
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------
    def expiries(self, symbol: str = "NIFTY") -> list[dt.date]:
        """Fetch expiry list from the companion endpoint."""
        try:
            data = self._get(
                "/v2/optionchain/expirylist",
                params={"UnderlyingScrip": self._nifty_sid, "UnderlyingIndex": symbol},
            )
            raw = data.get("data", data) if isinstance(data, dict) else data
            dates: list[dt.date] = []
            for item in raw:
                d_str = item if isinstance(item, str) else item.get("expiry", "")
                try:
                    dates.append(dt.date.fromisoformat(d_str[:10]))
                except ValueError:
                    pass
            return sorted(dates)
        except Exception as exc:
            log.warning("Dhan expiry list failed: %s", exc)
            return []

    def spot(self, symbol: str = "NIFTY") -> float:
        raise NotImplementedError("spot price comes from the chain response in Dhan")

    def india_vix(self) -> float:
        raise NotImplementedError("India VIX not in Dhan option chain; use NSE endpoint")

    def chain(self, symbol: str, expiry: dt.date) -> ChainSnapshot:
        ts_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ts_ist = _now_ist()
        t0 = time.monotonic()

        payload = {
            "UnderlyingScrip": self._nifty_sid,
            "UnderlyingIndex": symbol,
            "ExpiryDate": expiry.isoformat(),
        }
        try:
            data, latency_ms = self._post("/v2/optionchain", payload)
            return self._parse_chain(data, symbol, expiry, ts_utc, ts_ist, latency_ms)
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.error("Dhan chain fetch failed for %s %s: %s", symbol, expiry, exc)
            return ChainSnapshot.failed(
                symbol=symbol, expiry=expiry,
                ts_utc=ts_utc, ts_ist=ts_ist,
                source=self.name, error=str(exc), latency_ms=latency_ms,
            )

    def _parse_chain(
        self,
        data: dict,
        symbol: str,
        expiry: dt.date,
        ts_utc: str,
        ts_ist: str,
        latency_ms: int,
    ) -> ChainSnapshot:
        """Parse the DhanHQ /v2/optionchain response into a ChainSnapshot."""
        raw = data.get("data", {})
        # Underlying price lives at data.last_price
        spot = _opt_float(raw.get("last_price") or raw.get("lastPrice"))

        legs: list[OptionLeg] = []
        for row in raw.get("oc", raw.get("optionData", [])):
            strike = _opt_float(row.get("strike_price") or row.get("strikePrice"))
            if strike is None:
                continue
            for side, key in (("CE", "ce"), ("PE", "pe")):
                leg_data = row.get(key) or {}
                if not leg_data:
                    continue
                legs.append(OptionLeg(
                    strike=strike,
                    opt_type=side,
                    bid=_opt_float(leg_data.get("top_bid_price")),
                    ask=_opt_float(leg_data.get("top_ask_price")),
                    ltp=_opt_float(leg_data.get("last_price")),
                    bid_qty=_opt_int(leg_data.get("top_bid_quantity")),
                    ask_qty=_opt_int(leg_data.get("top_ask_quantity")),
                    oi=_opt_int(leg_data.get("oi")),
                    prev_oi=_opt_int(leg_data.get("previous_oi")),
                    volume=_opt_int(leg_data.get("volume")),
                    iv_broker=_opt_float(leg_data.get("implied_volatility")),
                ))

        return ChainSnapshot(
            symbol=symbol, expiry=expiry,
            ts_utc=ts_utc, ts_ist=ts_ist,
            spot=spot, india_vix=None,   # Dhan chain has no VIX; fetch separately
            source=self.name, status="ok", latency_ms=latency_ms,
            legs=legs,
        )

    def margin_for_basket(self, legs: list) -> MarginResult:
        return MarginResult(required=0.0, source="not_implemented")

    def ohlc_daily(self, symbol: str, days: int):
        import pandas as pd
        return pd.DataFrame(columns=["date", "open", "high", "low", "close"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_ist() -> str:
    import pytz
    ist = pytz.timezone("Asia/Kolkata")
    return dt.datetime.now(ist).isoformat(timespec="seconds")


def _opt_float(v) -> Optional[float]:
    try:
        return float(v) if v not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None


def _opt_int(v) -> Optional[int]:
    try:
        return int(v) if v not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None
