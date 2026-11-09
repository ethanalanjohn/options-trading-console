"""
feed/upstox.py — Upstox v2 option chain feed (alternate source).

Auth:  OAuth authorization_code flow → access_token (daily re-auth required).
       The user must paste the access_token into config.toml each morning,
       or implement a token refresh UI in M10.
Endpoints:
  GET /v2/option/chain?instrument_key=NSE_INDEX|Nifty+50&expiry_date=YYYY-MM-DD
  GET /v2/market-quote/option-greeks?instrument_key=...
"""
from __future__ import annotations
import time
import datetime as dt
import logging
from typing import Optional

import requests

from .base import BrokerFeed, ChainSnapshot, OptionLeg, MarginResult

log = logging.getLogger(__name__)

_BASE = "https://api.upstox.com"
_INSTRUMENT_KEY = "NSE_INDEX|Nifty 50"


class UpstoxFeed:
    """Upstox v2 implementation of BrokerFeed."""

    def __init__(self, access_token: str) -> None:
        if not access_token:
            raise ValueError(
                "Upstox access_token must be set in config.toml. "
                "Set broker.primary = 'nse_scrape' to run without credentials."
            )
        self._token = access_token
        self._session = requests.Session()
        self._session.headers.update({
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        })

    @property
    def name(self) -> str:
        return "upstox"

    def _get(self, path: str, params: dict | None = None, timeout: int = 15) -> dict:
        r = self._session.get(f"{_BASE}{path}", params=params, timeout=timeout)
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------
    def expiries(self, symbol: str = "NIFTY") -> list[dt.date]:
        try:
            data = self._get(
                "/v2/option/chain",
                params={"instrument_key": _INSTRUMENT_KEY},
            )
            dates: list[dt.date] = []
            for item in data.get("data", []):
                try:
                    dates.append(dt.date.fromisoformat(item.get("expiry", "")[:10]))
                except ValueError:
                    pass
            return sorted(set(dates))
        except Exception as exc:
            log.warning("Upstox expiry list failed: %s", exc)
            return []

    def spot(self, symbol: str = "NIFTY") -> float:
        raise NotImplementedError("spot comes from chain response")

    def india_vix(self) -> float:
        raise NotImplementedError("India VIX not in Upstox option chain")

    def chain(self, symbol: str, expiry: dt.date) -> ChainSnapshot:
        ts_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ts_ist = _now_ist()
        t0 = time.monotonic()

        try:
            data = self._get(
                "/v2/option/chain",
                params={
                    "instrument_key": _INSTRUMENT_KEY,
                    "expiry_date": expiry.isoformat(),
                },
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            return self._parse_chain(data, symbol, expiry, ts_utc, ts_ist, latency_ms)
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.error("Upstox chain fetch failed for %s %s: %s", symbol, expiry, exc)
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
        spot: Optional[float] = None
        legs: list[OptionLeg] = []

        for row in data.get("data", []):
            strike = _opt_float(row.get("strike_price"))
            if strike is None:
                continue

            for side, key in (("CE", "call_options"), ("PE", "put_options")):
                leg_data = row.get(key) or {}
                mkt = leg_data.get("market_data") or {}
                grk = leg_data.get("option_greeks") or {}

                if spot is None:
                    spot = _opt_float(mkt.get("ltp"))  # approximate from ATM

                legs.append(OptionLeg(
                    strike=strike,
                    opt_type=side,
                    bid=_opt_float(mkt.get("bid_price")),
                    ask=_opt_float(mkt.get("ask_price")),
                    ltp=_opt_float(mkt.get("ltp")),
                    bid_qty=_opt_int(mkt.get("bid_qty")),
                    ask_qty=_opt_int(mkt.get("ask_qty")),
                    oi=_opt_int(mkt.get("oi")),
                    prev_oi=_opt_int(mkt.get("prev_oi")),
                    volume=_opt_int(mkt.get("volume")),
                    iv_broker=_opt_float(grk.get("vega") and grk.get("iv")),
                ))

        return ChainSnapshot(
            symbol=symbol, expiry=expiry,
            ts_utc=ts_utc, ts_ist=ts_ist,
            spot=spot, india_vix=None,
            source=self.name, status="ok", latency_ms=latency_ms,
            legs=legs,
        )

    def margin_for_basket(self, legs: list) -> MarginResult:
        return MarginResult(required=0.0, source="not_implemented")

    def ohlc_daily(self, symbol: str, days: int):
        import pandas as pd
        return pd.DataFrame(columns=["date", "open", "high", "low", "close"])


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
