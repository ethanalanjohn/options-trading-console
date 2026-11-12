"""
forecast/bars.py — 15-minute NIFTY bars from live snapshot spot samples, and ADX(14) on them (step S4).

Source: chain_snapshot.spot at each capture instant (ts_ist), status = 'ok'.
One capture writes one snapshot per expiry; the samples of one instant are
de-duplicated (median of their spots, normally identical).  There is no tick
or 1-minute feed, so a bar is built from SAMPLES:

  grid    session bars [09:15, 09:30), …, [15:15, 15:30) IST on trading days
          (feed.calendar); a sample outside the session is ignored (A13-style
          filter, never deleted).
  OHLC    open = first sample, high / low = sample extremes, close = LAST
          sample in the bar.  H/L are sample extremes, NOT traded extremes —
          they understate the true range when sampling is sparse (labelled).
  gap     a bar with fewer than `min_samples_per_bar` samples is a GAP bar
          (complete = False).  Every grid bar is emitted, gaps included.

ADX(14) (Wilder): TR, +DM, −DM per bar against the previous bar; Wilder
smoothing of TR/±DM over `period`, DX = 100·|+DI − −DI|/(+DI + −DI), ADX =
Wilder average of DX over `period`.  The first ADX needs 2·period bars plus
the prior bar; the rule (A10) asks for that PLUS `warmup_bars` more:

  AVAILABLE only if the last  2·period + warmup_bars + 1  grid bars ending at
  the decision are ALL complete (no gap anywhere in the run).  Consecutive
  means consecutive on the session grid: the 15:15 bar of one session is
  followed by the 09:15 bar of the next (the overnight move enters through
  TR via the previous close).  Otherwise REJECTED_FEATURE_UNAVAILABLE with
  the reason.  Daily ADX is never substituted.

At the 10:00:00 decision the last usable bar is [09:45, 10:00): its close is
the last sample strictly before 10:00, so no data at or after the decision
is used; the reading's as_of is that sample's timestamp.
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence

import pytz

IST = pytz.timezone("Asia/Kolkata")
BAR_NOTE = "15-min bars from sampled snapshot spot: H/L are sample extremes, not traded extremes"


@dataclass(frozen=True)
class Bar:
    start: dt.datetime            # tz-aware IST
    end: dt.datetime
    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]
    n_samples: int
    last_sample_ts: Optional[dt.datetime]
    complete: bool


def _t(s: str) -> dt.time:
    h, m, sec = (int(x) for x in s.split(":"))
    return dt.time(h, m, sec)


def session_grid(day: dt.date, bar_minutes: int = 15, open_: str = "09:15:00",
                 close: str = "15:30:00") -> list[tuple[dt.datetime, dt.datetime]]:
    a = IST.localize(dt.datetime.combine(day, _t(open_)))
    z = IST.localize(dt.datetime.combine(day, _t(close)))
    out = []
    while a < z:
        b = min(a + dt.timedelta(minutes=bar_minutes), z)
        out.append((a, b))
        a = b
    return out


def dedupe_samples(samples: Iterable[tuple[dt.datetime, float]]) -> list[tuple[dt.datetime, float]]:
    by: dict[dt.datetime, list[float]] = {}
    for ts, px in samples:
        if ts is None or px is None or not math.isfinite(px) or px <= 0:
            continue
        if ts.tzinfo is None:
            raise ValueError(f"sample timestamp {ts!r} is timezone-naive")
        by.setdefault(ts.astimezone(IST), []).append(float(px))
    return [(t, statistics.median(v)) for t, v in sorted(by.items())]


def build_bars(samples: Iterable[tuple[dt.datetime, float]], sessions: Sequence[dt.date], *,
               bar_minutes: int = 15, open_: str = "09:15:00", close: str = "15:30:00",
               min_samples_per_bar: int = 1, until: Optional[dt.datetime] = None) -> list[Bar]:
    """Every grid bar of every session in `sessions` (sorted), ending at or
    before `until` when given.  Samples at or after `until` are never used."""
    ss = dedupe_samples(samples)
    if until is not None:
        ss = [(t, p) for t, p in ss if t < until]
    out: list[Bar] = []
    j = 0
    for day in sorted(set(sessions)):
        for a, b in session_grid(day, bar_minutes, open_, close):
            if until is not None and b > until:
                break
            while j < len(ss) and ss[j][0] < a:
                j += 1
            k = j
            pts = []
            while k < len(ss) and ss[k][0] < b:
                pts.append(ss[k])
                k += 1
            if pts:
                px = [p for _, p in pts]
                out.append(Bar(a, b, px[0], max(px), min(px), px[-1], len(pts), pts[-1][0],
                               len(pts) >= min_samples_per_bar))
            else:
                out.append(Bar(a, b, None, None, None, None, 0, None, False))
            j = k
    return out


def wilder_adx(bars: Sequence[Bar], period: int = 14) -> list[Optional[float]]:
    """ADX per bar (None until defined).  Bars must be complete."""
    n = len(bars)
    adx: list[Optional[float]] = [None] * n
    if n < 2 * period + 1:
        return adx
    tr, pdm, mdm = [0.0] * n, [0.0] * n, [0.0] * n
    for i in range(1, n):
        h, l, pc = bars[i].high, bars[i].low, bars[i - 1].close
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - bars[i - 1].high, bars[i - 1].low - l
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
    s_tr, s_p, s_m = sum(tr[1:period + 1]), sum(pdm[1:period + 1]), sum(mdm[1:period + 1])
    dx: list[Optional[float]] = [None] * n

    def _dx(st, sp, sm):
        if st <= 0:
            return 0.0
        pdi, mdi = 100.0 * sp / st, 100.0 * sm / st
        return 0.0 if pdi + mdi == 0 else 100.0 * abs(pdi - mdi) / (pdi + mdi)

    dx[period] = _dx(s_tr, s_p, s_m)
    for i in range(period + 1, n):
        s_tr = s_tr - s_tr / period + tr[i]
        s_p = s_p - s_p / period + pdm[i]
        s_m = s_m - s_m / period + mdm[i]
        dx[i] = _dx(s_tr, s_p, s_m)
    first = 2 * period
    a = sum(dx[period:first]) / period            # mean of the first `period` DX values
    adx[first - 1] = a
    for i in range(first, n):
        a = (a * (period - 1) + dx[i]) / period
        adx[i] = a
    return adx


@dataclass
class ADXReading:
    available: bool
    reason: str
    value: Optional[float] = None
    as_of: Optional[dt.datetime] = None
    bars_required: int = 0
    complete_run: int = 0
    gaps_in_window: int = 0
    last_bar_end: Optional[dt.datetime] = None
    source: str = ""
    notes: list = field(default_factory=list)


def required_bars(period: int, warmup_bars: int) -> int:
    return 2 * period + warmup_bars + 1


def adx_at_decision(samples: Iterable[tuple[dt.datetime, float]], sessions: Sequence[dt.date],
                    decision_ts: dt.datetime, cfg: dict) -> ADXReading:
    """ADX(period) on 15-min bars at the decision instant, or unavailable with the reason."""
    if decision_ts.tzinfo is None:
        raise ValueError("decision_ts must be tz-aware")
    period = int(cfg.get("period", 14))
    warm = int(cfg.get("warmup_bars", 14))
    need = required_bars(period, warm)
    day = decision_ts.astimezone(IST).date()
    sess = sorted(s for s in set(sessions) if s <= day)
    src = f"forecast.bars ADX({period}) on {cfg.get('bar_minutes', 15)}-min bars; {BAR_NOTE}"
    if not sess or sess[-1] != day:
        return ADXReading(False, f"decision date {day} is not in the session list", bars_required=need, source=src)
    from backend.feed.calendar import SESSION_CLOSE
    close = cfg.get("session_close", SESSION_CLOSE.strftime("%H:%M:%S"))
    if close != SESSION_CLOSE.strftime("%H:%M:%S"):
        raise ValueError(f"[features.ADX15].session_close {close} != feed.calendar.SESSION_CLOSE {SESSION_CLOSE}")
    bars = build_bars(samples, sess, bar_minutes=int(cfg.get("bar_minutes", 15)),
                      open_=cfg.get("session_open", "09:15:00"), close=close,
                      min_samples_per_bar=int(cfg.get("min_samples_per_bar", 1)), until=decision_ts)
    if not bars:
        return ADXReading(False, "no 15-min bars end at or before the decision", bars_required=need, source=src)
    window = bars[-need:]
    run = 0
    for b in reversed(bars):
        if not b.complete:
            break
        run += 1
    gaps = sum(1 for b in window if not b.complete)
    last = bars[-1]
    base = dict(bars_required=need, complete_run=run, gaps_in_window=gaps, last_bar_end=last.end, source=src)
    if len(bars) < need:
        return ADXReading(False, f"only {len(bars)} grid bars up to the decision; ADX({period}) needs {need} "
                                 f"consecutive complete bars (2×{period} + {warm} warm-up + 1)", **base)
    if run < need:
        return ADXReading(False, f"{gaps} gap bar(s) among the last {need} 15-min bars (complete run {run} < "
                                 f"{need} = 2×{period} + {warm} warm-up + 1): ADX unavailable", **base)
    vals = wilder_adx(window, period)
    v = vals[-1]
    if v is None or not math.isfinite(v):
        return ADXReading(False, "ADX undefined on the bar window", **base)
    return ADXReading(True, "ok", value=float(v), as_of=last.last_sample_ts, **base)


def load_spot_samples(bind, symbol: str = "NIFTY") -> list[tuple[dt.datetime, float]]:
    """(capture instant, spot) from chain_snapshot (status ok, spot not null)."""
    from sqlalchemy import text
    with bind.connect() as c:
        rows = c.execute(text("SELECT ts_ist, spot FROM chain_snapshot WHERE symbol = :s AND status = 'ok' "
                              "AND spot IS NOT NULL"), {"s": symbol}).fetchall()
    out = []
    for ts, spot in rows:
        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = IST.localize(t)
        out.append((t.astimezone(IST), float(spot)))
    return out


__all__ = ["Bar", "build_bars", "session_grid", "wilder_adx", "adx_at_decision", "ADXReading",
           "required_bars", "load_spot_samples", "dedupe_samples", "BAR_NOTE"]
