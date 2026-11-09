"""
feed/nse_scrape.py — NSE public JSON endpoint (last-resort fallback).

NSE blocks automated access: requires a browser-like User-Agent and a valid
session cookie obtained by first loading the human-facing pages.  This feed
should only be used when neither Dhan nor Upstox credentials are configured.
It has no bid/ask depth, breaks frequently, and gives stale LTP rather than
real quotes — that is why it is listed last in the failover chain.

If live data is unavailable, this feed returns status='failed' and never
returns fabricated rows.
"""
from __future__ import annotations
import time
import datetime as dt
import logging
from typing import Optional
from urllib.parse import quote

import requests

from .base import BrokerFeed, ChainSnapshot, OptionLeg, MarginResult

log = logging.getLogger(__name__)

_NSE = "https://www.nseindia.com"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": f"{_NSE}/option-chain",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}


class NSEScrape:
    """NSE public JSON scraper — no credentials needed, but brittle."""

    # Re-warm the session every 20 minutes; NSE cookies expire ~15–30 min.
    _SESSION_TTL = 20 * 60

    def __init__(self) -> None:
        self._session: Optional[requests.Session] = None
        self._session_born: float = 0.0

    @property
    def name(self) -> str:
        return "nse_scrape"

    # ------------------------------------------------------------------
    def _get_session(self) -> requests.Session:
        now = time.monotonic()
        if self._session is not None and (now - self._session_born) < self._SESSION_TTL:
            return self._session
        # Build (or rebuild) a fresh session
        self._session = None
        s = requests.Session()
        s.headers.update(_HEADERS)
        try:
            s.get(_NSE + "/", timeout=10)
            s.get(_NSE + "/option-chain", timeout=10)
        except requests.RequestException:
            pass
        self._session = s
        self._session_born = time.monotonic()
        return s

    def _fetch_json(self, url: str, retries: int = 3) -> dict:
        last_err = ""
        for attempt in range(retries):
            try:
                s = self._get_session()
                r = s.get(url, timeout=15)
                if r.status_code == 200 and r.text.strip().startswith(("{", "[")):
                    return r.json()
                last_err = f"HTTP {r.status_code}"
            except requests.RequestException as exc:
                last_err = str(exc)
            # reset session so next attempt re-warms cookies
            self._session = None
            time.sleep(1.0 + attempt * 1.5)
        raise RuntimeError(f"NSE fetch failed after {retries} attempts: {last_err}")

    # ------------------------------------------------------------------
    def expiries(self, symbol: str = "NIFTY") -> list[dt.date]:
        try:
            j = self._fetch_json(
                f"{_NSE}/api/option-chain-contract-info?symbol={symbol}"
            )
            dates: list[dt.date] = []
            for e in j.get("expiryDates", []):
                try:
                    dates.append(dt.datetime.strptime(e, "%d-%b-%Y").date())
                except ValueError:
                    pass
            return sorted(dates)
        except Exception as exc:
            log.warning("NSE expiry list failed: %s", exc)
            return []

    def spot(self, symbol: str = "NIFTY") -> float:
        j = self._fetch_json(f"{_NSE}/api/allIndices")
        for d in j.get("data", []):
            if d.get("index") == "NIFTY 50":
                return float(d["last"])
        raise RuntimeError("NIFTY 50 not found in allIndices")

    def india_vix(self) -> float:
        j = self._fetch_json(f"{_NSE}/api/allIndices")
        for d in j.get("data", []):
            if d.get("index") == "INDIA VIX":
                return float(d["last"])
        raise RuntimeError("INDIA VIX not found in allIndices")

    def chain(self, symbol: str, expiry: dt.date) -> ChainSnapshot:
        ts_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ts_ist = _now_ist()
        t0 = time.monotonic()

        expiry_str = expiry.strftime("%d-%b-%Y").upper()
        url = (
            f"{_NSE}/api/option-chain-v3?type=Indices&symbol={symbol}"
            f"&expiry={quote(expiry_str)}"
        )
        try:
            # Fetch spot + VIX separately so chain pull can still work if they fail
            spot: Optional[float] = None
            vix: Optional[float] = None
            try:
                j_idx = self._fetch_json(f"{_NSE}/api/allIndices")
                for d in j_idx.get("data", []):
                    if d.get("index") == "NIFTY 50":
                        spot = float(d["last"])
                    elif d.get("index") == "INDIA VIX":
                        vix = float(d["last"])
            except Exception as exc:
                log.warning("NSE allIndices fetch failed: %s", exc)

            j = self._fetch_json(url)
            rec = j.get("records", j)
            if spot is None:
                spot = _opt_float(rec.get("underlyingValue"))
            rows = rec.get("data", [])

            legs: list[OptionLeg] = []
            for row in rows:
                strike = _opt_float(row.get("strikePrice"))
                if strike is None:
                    continue
                for side, key in (("CE", "CE"), ("PE", "PE")):
                    d = row.get(key) or {}
                    if not d:
                        continue
                    # NSE gives no bid/ask; use lastPrice for both
                    ltp = _opt_float(d.get("lastPrice"))
                    legs.append(OptionLeg(
                        strike=strike,
                        opt_type=side,
                        bid=None,          # NSE scrape has no depth
                        ask=None,
                        ltp=ltp,
                        bid_qty=None,
                        ask_qty=None,
                        oi=_opt_int(d.get("openInterest")),
                        prev_oi=_opt_int(d.get("pchangeinOpenInterest")),
                        volume=_opt_int(d.get("totalTradedVolume")),
                        iv_broker=_opt_float(d.get("impliedVolatility")),
                    ))

            latency_ms = int((time.monotonic() - t0) * 1000)
            return ChainSnapshot(
                symbol=symbol, expiry=expiry,
                ts_utc=ts_utc, ts_ist=ts_ist,
                spot=spot, india_vix=vix,
                source=self.name, status="ok", latency_ms=latency_ms,
                legs=legs,
            )
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            log.error("NSE chain fetch failed for %s %s: %s", symbol, expiry, exc)
            return ChainSnapshot.failed(
                symbol=symbol, expiry=expiry,
                ts_utc=ts_utc, ts_ist=ts_ist,
                source=self.name, error=str(exc), latency_ms=latency_ms,
                spot=spot, india_vix=vix,
            )

    def margin_for_basket(self, legs: list) -> MarginResult:
        return MarginResult(required=0.0, source="not_implemented")

    def ohlc_daily(self, symbol: str, days: int):
        import pandas as pd
        try:
            to = dt.date.today()
            fr = to - dt.timedelta(days=int(days * 1.8) + 10)
            url = (
                _NSE + "/api/historical/indicesHistory?indexType="
                + quote("NIFTY 50")
                + f"&from={fr.strftime('%d-%m-%Y')}&to={to.strftime('%d-%m-%Y')}"
            )
            try:
                self._get_session().get(
                    _NSE + "/reports-indices-historical-index-data", timeout=10
                )
            except Exception:
                pass
            j = self._fetch_json(url)
            recs = j.get("data", {}).get("indexCloseOnlineRecords", [])
            rows = sorted(recs, key=lambda x: x.get("EOD_TIMESTAMP", ""))
            data = [
                {
                    "date": r.get("EOD_TIMESTAMP", "")[:10],
                    "open": _opt_float(r.get("EOD_OPEN_INDEX_VAL")),
                    "high": _opt_float(r.get("EOD_HIGH_INDEX_VAL")),
                    "low":  _opt_float(r.get("EOD_LOW_INDEX_VAL")),
                    "close": _opt_float(r.get("EOD_CLOSE_INDEX_VAL")),
                }
                for r in rows
            ]
            return pd.DataFrame(data)
        except Exception as exc:
            log.warning("NSE OHLC fetch failed: %s", exc)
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
