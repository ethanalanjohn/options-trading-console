"""
feed/nse_scrape.py — NSE public JSON endpoint (last-resort fallback).

NSE blocks automated access: requires a browser-like User-Agent and a valid
session cookie obtained by first loading the human-facing pages.  This feed
should only be used when neither Dhan nor Upstox credentials are configured.
It only exposes the top of the book, breaks frequently, and is delayed by a
minute or two — that is why it is listed last in the failover chain.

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
from .calendar import SESSION_CLOSE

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

    # spot() and india_vix() are polled by the dashboard; share one download.
    _INDEX_TTL = 15.0

    def __init__(self) -> None:
        self._session: Optional[requests.Session] = None
        self._session_born: float = 0.0
        self._idx_cache: Optional[tuple[float, dict[str, float]]] = None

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

    def _index_quotes(self) -> dict[str, float]:
        now = time.monotonic()
        if self._idx_cache and now - self._idx_cache[0] < self._INDEX_TTL:
            return self._idx_cache[1]
        j = self._fetch_json(f"{_NSE}/api/allIndices")
        quotes: dict[str, float] = {}
        for d in j.get("data", []):
            if d.get("index") in ("NIFTY 50", "INDIA VIX"):
                v = _pos_float(d.get("last"))
                if v is not None:
                    quotes[d["index"]] = v
        self._idx_cache = (now, quotes)
        return quotes

    def spot(self, symbol: str = "NIFTY") -> float:
        q = self._index_quotes()
        if "NIFTY 50" not in q:
            raise RuntimeError("NIFTY 50 not found in allIndices")
        return q["NIFTY 50"]

    def india_vix(self) -> float:
        q = self._index_quotes()
        if "INDIA VIX" not in q:
            raise RuntimeError("INDIA VIX not found in allIndices")
        return q["INDIA VIX"]

    # A real NIFTY chain has well over a hundred priced legs; anything below
    # this is an empty/placeholder response (e.g. an expiry that is not listed).
    _MIN_PRICED_LEGS = 20

    def chain(self, symbol: str, expiry: dt.date) -> ChainSnapshot:
        ts_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ts_ist = _now_ist()
        t0 = time.monotonic()

        expiry_str = expiry.strftime("%d-%b-%Y").upper()
        url = (
            f"{_NSE}/api/option-chain-v3?type=Indices&symbol={symbol}"
            f"&expiry={quote(expiry_str)}"
        )
        spot: Optional[float] = None
        vix: Optional[float] = None
        try:
            # VIX only comes from allIndices; spot from there is the fallback.
            idx_spot: Optional[float] = None
            try:
                j_idx = self._fetch_json(f"{_NSE}/api/allIndices")
                for d in j_idx.get("data", []):
                    if d.get("index") == "NIFTY 50":
                        idx_spot = _opt_float(d.get("last"))
                    elif d.get("index") == "INDIA VIX":
                        vix = _opt_float(d.get("last"))
            except Exception as exc:
                log.warning("NSE allIndices fetch failed: %s", exc)

            j = self._fetch_json(url)
            rec = j.get("records", j)
            # Prefer the underlying value published *with* the chain: it is
            # from the same instant as the option prices.
            spot = _pos_float(rec.get("underlyingValue")) or idx_spot
            data_ts = _parse_exchange_ts(rec.get("timestamp"))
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
                    ltp = _pos_float(d.get("lastPrice"))
                    bid = _pos_float(d.get("buyPrice1"))
                    ask = _pos_float(d.get("sellPrice1"))
                    if bid is None or ask is None or ask < bid:
                        bid = ask = None        # one-sided or crossed: unusable
                    oi = _opt_int(d.get("openInterest"))
                    oi_chg = _opt_int(d.get("changeinOpenInterest"))
                    legs.append(OptionLeg(
                        strike=strike,
                        opt_type=side,
                        bid=bid,
                        ask=ask,
                        ltp=ltp,
                        bid_qty=_opt_int(d.get("buyQuantity1")) if bid is not None else None,
                        ask_qty=_opt_int(d.get("sellQuantity1")) if ask is not None else None,
                        oi=oi,
                        prev_oi=(oi - oi_chg) if oi is not None and oi_chg is not None else None,
                        volume=_opt_int(d.get("totalTradedVolume")),
                        iv_broker=_pos_float(d.get("impliedVolatility")),
                    ))

            # Never report an empty or unpriced chain as a successful snapshot.
            n_priced = sum(1 for leg in legs if leg.mid is not None)
            if n_priced < self._MIN_PRICED_LEGS:
                raise RuntimeError(
                    f"exchange returned {len(legs)} legs ({n_priced} priced) for "
                    f"{expiry.isoformat()} — expiry not listed or chain empty"
                )
            if spot is None:
                raise RuntimeError("no underlying value in chain or allIndices")

            latency_ms = int((time.monotonic() - t0) * 1000)
            return ChainSnapshot(
                symbol=symbol, expiry=expiry,
                ts_utc=ts_utc, ts_ist=ts_ist,
                spot=spot, india_vix=vix,
                source=self.name, status="ok", latency_ms=latency_ms,
                legs=legs, data_ts_ist=data_ts,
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
        """Daily OHLC.  NSE's own indicesHistory endpoint stopped returning
        JSON, so history comes from the shared Yahoo-backed source instead."""
        from .ohlc import fetch_daily_ohlc
        return fetch_daily_ohlc(symbol, days=days)

    def today_ohlc(self, symbol: str = "NIFTY") -> Optional[dict]:
        """Today's completed session bar straight from the exchange, or None.

        Only returned once allIndices itself is stamped at/after the 15:30
        close of the current date, so a partial intraday bar can never be
        mistaken for a finished one.
        """
        try:
            j = self._fetch_json(f"{_NSE}/api/allIndices")
            stamp = _parse_exchange_ts(j.get("timestamp"))
            if stamp is None:
                return None
            ts = dt.datetime.fromisoformat(stamp)
            today = dt.datetime.fromisoformat(_now_ist()).date()
            if ts.date() != today or ts.time() < SESSION_CLOSE:
                return None
            for d in j.get("data", []):
                if d.get("index") == "NIFTY 50":
                    bar = {
                        "date": today.isoformat(),
                        "open": _pos_float(d.get("open")),
                        "high": _pos_float(d.get("high")),
                        "low": _pos_float(d.get("low")),
                        "close": _pos_float(d.get("last")),
                    }
                    return bar if all(bar[k] for k in ("open", "high", "low", "close")) else None
        except Exception as exc:
            log.warning("NSE today_ohlc failed: %s", exc)
        return None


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


def _pos_float(v) -> Optional[float]:
    """Float that must be strictly positive (NSE sends 0 for 'no value')."""
    f = _opt_float(v)
    return f if f is not None and f > 0 and f == f else None


def _opt_int(v) -> Optional[int]:
    try:
        return int(float(v)) if v not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None


def _parse_exchange_ts(v) -> Optional[str]:
    """NSE stamps like '09-Nov-2026 15:40:00' or '09-Nov-2026 15:30' -> ISO IST."""
    if not v or not isinstance(v, str):
        return None
    import pytz
    ist = pytz.timezone("Asia/Kolkata")
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
        try:
            return ist.localize(dt.datetime.strptime(v.strip(), fmt)).isoformat(timespec="seconds")
        except ValueError:
            continue
    return None
