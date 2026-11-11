"""
history/bhavcopy_nse.py — parse NSE F&O bhavcopy files into fo_bhavcopy_row dicts.

Two published formats (headers confirmed against real files fetched
2026-11-11: fo01NOV2021bhav, fo01JUL2024bhav, BhavCopy_NSE_FO_0_0_0_20240701,
BhavCopy_NSE_FO_0_0_0_20261109):

legacy  https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{YYYY}/{MON}/fo{DD}{MON}{YYYY}bhav.csv.zip
        INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,
        SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP,   (trailing comma)
        dates "03-Nov-2021" / "01-NOV-2021".  Observed 200 up to 2024-07-05.

udiff   https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{YYYYMMDD}_F_0000.csv.zip
        TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,
        FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,
        LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,
        TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1..4
        ISO dates.  FinInstrmTp IDO = index option (→ OPTIDX), IDF = index future.
        Observed 200 from 2024-01-02.

Unit check on the 2024-07-01 file published in BOTH formats: for the same
contract CONTRACTS == TtlTradgVol (contracts), OPEN_INT == OpnIntrst (units),
and VAL_INLAKH × 1e5 ≈ TtlTrfVal (notional rupees, ≈ contracts × lot ×
(strike + premium); legacy truncates to 0.01 lakh, so it is up to ₹1,000
lower).  The parser normalises turnover to rupees.

Only SYMBOL == "NIFTY" (exact; NIFTYNXT50 / NIFTYFPI are other indices) and
index options are kept.  Prices are kept as published; `traded` is
volume > 0 and is the only thing that says a close is a trade price.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import zipfile
from typing import Iterable, Optional

LEGACY = "legacy"
UDIFF = "udiff"

LEGACY_URL = ("https://nsearchives.nseindia.com/content/historical/DERIVATIVES/"
              "{yyyy}/{mon}/fo{dd}{mon}{yyyy}bhav.csv.zip")
UDIFF_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{ymd}_F_0000.csv.zip"

# First date UDiFF answered 200 (audit 2026-11-11); UDiFF is preferred from here.
UDIFF_FIRST_DATE = dt.date(2024, 1, 2)
# Last date the legacy archive answered 200 was 2024-07-05 (2024-07-08 → 404).
# Legacy is tried as a fallback for UDiFF 404s only up to this date.
LEGACY_FALLBACK_LAST_DATE = dt.date(2024, 7, 31)

_MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
_MON_IDX = {m: i + 1 for i, m in enumerate(_MON)}

LEGACY_REQUIRED = ("INSTRUMENT", "SYMBOL", "EXPIRY_DT", "STRIKE_PR", "OPTION_TYP", "OPEN", "HIGH",
                   "LOW", "CLOSE", "SETTLE_PR", "CONTRACTS", "VAL_INLAKH", "OPEN_INT",
                   "CHG_IN_OI", "TIMESTAMP")
UDIFF_REQUIRED = ("TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "OpnPric",
                  "HghPric", "LwPric", "ClsPric", "SttlmPric", "PrvsClsgPric", "TtlTradgVol",
                  "TtlTrfVal", "OpnIntrst", "ChngInOpnIntrst", "UndrlygPric")


class BhavcopyFormatError(ValueError):
    """The file is not the bhavcopy we asked for (bad zip, header, or date)."""


# ── URLs and format choice ─────────────────────────────────────────────────────

def legacy_url(d: dt.date) -> str:
    mon = _MON[d.month - 1]
    return LEGACY_URL.format(yyyy=d.year, mon=mon, dd=f"{d.day:02d}")


def udiff_url(d: dt.date) -> str:
    return UDIFF_URL.format(ymd=d.strftime("%Y%m%d"))


def url_for(d: dt.date, fmt: str) -> str:
    if fmt == LEGACY:
        return legacy_url(d)
    if fmt == UDIFF:
        return udiff_url(d)
    raise ValueError(f"unknown bhavcopy format {fmt!r}")


def formats_for(d: dt.date) -> list[str]:
    """Formats to try for a trade date, preferred first.

    UDiFF from 2024-01-02 (the overlap with legacy runs to Jul 2024; only one
    is ever stored for a date), legacy before that.  Legacy is the fallback
    for a UDiFF 404 inside the overlap window only.
    """
    if d >= UDIFF_FIRST_DATE:
        return [UDIFF, LEGACY] if d <= LEGACY_FALLBACK_LAST_DATE else [UDIFF]
    return [LEGACY]


def file_name(url: str) -> str:
    return url.rsplit("/", 1)[-1]


# ── payload → CSV text ────────────────────────────────────────────────────────

def sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def csv_text(payload: bytes) -> str:
    """The CSV inside a bhavcopy zip (or the payload itself if it is a CSV)."""
    if payload[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as z:
                members = [n for n in z.namelist() if n.lower().endswith(".csv")]
                if len(members) != 1:
                    raise BhavcopyFormatError(f"expected one CSV in zip, found {members}")
                raw = z.read(members[0])
        except zipfile.BadZipFile as e:
            raise BhavcopyFormatError(f"bad zip: {e}") from e
    else:
        raw = payload
    text = raw.decode("utf-8-sig", errors="strict")
    if text.lstrip()[:1] == "<":
        raise BhavcopyFormatError("payload is HTML, not a bhavcopy CSV")
    return text


# ── field parsers ─────────────────────────────────────────────────────────────

def _f(v: Optional[str]) -> Optional[float]:
    if v is None:
        return None
    s = v.strip()
    if s == "" or s == "-":
        return None
    return float(s)


def _i(v: Optional[str]) -> Optional[int]:
    x = _f(v)
    return None if x is None else int(round(x))


def parse_legacy_date(s: str) -> dt.date:
    """'03-Nov-2021' / '01-NOV-2021' → date."""
    parts = s.strip().split("-")
    if len(parts) != 3 or parts[1].upper() not in _MON_IDX:
        raise BhavcopyFormatError(f"unparseable legacy date {s!r}")
    return dt.date(int(parts[2]), _MON_IDX[parts[1].upper()], int(parts[0]))


def _reader(text: str, required: Iterable[str]) -> csv.DictReader:
    rd = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (rd.fieldnames or [])]
    rd.fieldnames = header
    missing = [c for c in required if c not in header]
    if missing:
        raise BhavcopyFormatError(f"missing columns {missing}; header={header[:20]}")
    return rd


def _check_trade_date(found: dt.date, expected: Optional[dt.date]) -> None:
    if expected is not None and found != expected:
        raise BhavcopyFormatError(f"file trade date {found} != requested {expected}")


def _row(trade_date, symbol, expiry, strike, opt_type, *, open_, high, low, close, settle,
         prev_close, volume, traded_value, oi, oi_change, underlying, n_trades, lot_size,
         fmt) -> dict:
    return {
        "trade_date": trade_date.isoformat(),
        "symbol": symbol,
        "instrument": "OPTIDX",
        "expiry": expiry.isoformat(),
        "strike": strike,
        "opt_type": opt_type,
        "open": open_, "high": high, "low": low, "close": close, "settle": settle,
        "prev_close": prev_close,
        "volume": volume,
        "traded_value": traded_value,
        "oi": oi, "oi_change": oi_change,
        "underlying_price": underlying,
        "n_trades": n_trades,
        "lot_size": lot_size,
        "traded": bool(volume and volume > 0),
        "source_format": fmt,
    }


# ── parsers ───────────────────────────────────────────────────────────────────

def parse_legacy(text: str, symbol: str = "NIFTY",
                 expected_date: Optional[dt.date] = None) -> list[dict]:
    rd = _reader(text, LEGACY_REQUIRED)
    out: list[dict] = []
    for r in rd:
        if (r.get("INSTRUMENT") or "").strip() != "OPTIDX":
            continue
        if (r.get("SYMBOL") or "").strip() != symbol:
            continue
        opt = (r.get("OPTION_TYP") or "").strip().upper()
        if opt not in ("CE", "PE"):
            raise BhavcopyFormatError(f"OPTIDX row with option type {opt!r}")
        td = parse_legacy_date(r["TIMESTAMP"])
        _check_trade_date(td, expected_date)
        val_lakh = _f(r["VAL_INLAKH"])
        out.append(_row(
            td, symbol, parse_legacy_date(r["EXPIRY_DT"]), float(r["STRIKE_PR"]), opt,
            open_=_f(r["OPEN"]), high=_f(r["HIGH"]), low=_f(r["LOW"]), close=_f(r["CLOSE"]),
            settle=_f(r["SETTLE_PR"]), prev_close=None,
            volume=_i(r["CONTRACTS"]),
            traded_value=None if val_lakh is None else round(val_lakh * 1e5, 2),
            oi=_i(r["OPEN_INT"]), oi_change=_i(r["CHG_IN_OI"]),
            underlying=None, n_trades=None, lot_size=None, fmt=LEGACY,
        ))
    return out


def parse_udiff(text: str, symbol: str = "NIFTY",
                expected_date: Optional[dt.date] = None) -> list[dict]:
    rd = _reader(text, UDIFF_REQUIRED)
    out: list[dict] = []
    for r in rd:
        if (r.get("FinInstrmTp") or "").strip() != "IDO":
            continue
        if (r.get("TckrSymb") or "").strip() != symbol:
            continue
        opt = (r.get("OptnTp") or "").strip().upper()
        if opt not in ("CE", "PE"):
            raise BhavcopyFormatError(f"IDO row with option type {opt!r}")
        td = dt.date.fromisoformat(r["TradDt"].strip())
        _check_trade_date(td, expected_date)
        out.append(_row(
            td, symbol, dt.date.fromisoformat(r["XpryDt"].strip()), float(r["StrkPric"]), opt,
            open_=_f(r["OpnPric"]), high=_f(r["HghPric"]), low=_f(r["LwPric"]),
            close=_f(r["ClsPric"]), settle=_f(r["SttlmPric"]), prev_close=_f(r["PrvsClsgPric"]),
            volume=_i(r["TtlTradgVol"]), traded_value=_f(r["TtlTrfVal"]),
            oi=_i(r["OpnIntrst"]), oi_change=_i(r["ChngInOpnIntrst"]),
            underlying=_f(r["UndrlygPric"]),
            n_trades=_i(r.get("TtlNbOfTxsExctd")), lot_size=_i(r.get("NewBrdLotQty")),
            fmt=UDIFF,
        ))
    return out


def parse_payload(payload: bytes, fmt: str, symbol: str = "NIFTY",
                  expected_date: Optional[dt.date] = None) -> list[dict]:
    """Zip/CSV bytes in `fmt` → fo_bhavcopy_row dicts (without file/ingest stamps).

    Raises BhavcopyFormatError on a bad payload or a duplicate contract key.
    """
    text = csv_text(payload)
    rows = (parse_legacy if fmt == LEGACY else parse_udiff)(text, symbol, expected_date)
    seen: set[tuple] = set()
    for r in rows:
        k = (r["trade_date"], r["symbol"], r["expiry"], r["strike"], r["opt_type"])
        if k in seen:
            raise BhavcopyFormatError(f"duplicate contract row {k}")
        seen.add(k)
    return rows
