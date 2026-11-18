"""
forecast/s7_data.py — the S7 historical STRUCTURE SAMPLE (pre-registration §2.2)
and its realised outcomes: the condor the frozen rules would have selected on
every bhavcopy session, the realised short-strike TOUCH label (§2.1) and the
terminal close.  Consumed by SHORT_STRIKE_TOUCH_V1 (forecast/touch.py) and by
NET_EV_PATH_V1 (forecast/ev_path.py).

Reconstruction (one call per session, nothing re-implemented here):
  * `rules.select.select_for_session(BhavcopyAdapter, D, template, spec)` at the
    template's decision time on D — the SAME selector the DAILYRESEARCH tier
    runs: expiry by the frozen DTE rule on D's listed expiries, spot = UDiFF
    UndrlygPric majority value else the daily_ohlc close, forward / IV / delta
    from traded EOD closes (Black-76, trading-weighted clock), shorts = nearest
    OTM traded strike to |Δ| 0.16 within 0.03, wings = nearest listed strike at
    least ceil(1 % spot / step)·step beyond each short, dated contract spec.
    A session on which the selector rejects (no listed expiry in the DTE
    window, strike grid mismatch, no valid pair, untraded wing, ...) is NOT a
    sample — exactly the sessions the rule would not have traded.
  * Time-exit session E = the last series session strictly before the expiry
    (`rules.exits.last_session_before_expiry` on the series), known only when
    the series reaches the expiry (`gate_inputs.holding_horizon_sessions`).
    A session whose expiry lies beyond the stored series has no sample yet.
  * Touch label y(D) = 1 iff some session s in [D+1, E] has daily_ohlc
    low_s ≤ K_put or high_s ≥ K_call; 0 iff every session in [D+1, E] has a
    high and a low and none touches; None (excluded) otherwise.  Stated
    approximations: the post-decision slice of D (15:00–15:30) is not
    observable in daily data and is excluded; the last 30 minutes of E (after
    the 15:00 time exit) are included.
  * BIAS DIRECTION (stated, not corrected): daily highs/lows are the session's
    true intraday extremes, while the live emergency rule and the live touch
    statistic observe spot on 15-minute samples (bar ends).  Sampled extremes
    never exceed true extremes, so the daily-H/L label counts MORE touches
    than a 15-minute sampler would record.  A model calibrated on this label
    is therefore biased UPWARD relative to the 15-minute-sampled touch
    frequency — conservative for the gate (p ≤ touch_prob_max is harder to
    pass) and for the emergency exit (fires earlier), never the other way.

Cache: the additive table `s7_structure_sample` (one row per session_date;
a pure function of stored fo_bhavcopy_row / daily_ohlc rows and the frozen
rules, so a row can always be recomputed and compared — tests/test_s7_data.py
does that on a fixture DB).  Written with plain sqlite3 (no journal-mode
change on the research DB); read through s7_contracts.ResearchData's engine.
Nothing here writes to any other table.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

import pytz

from .s7_contracts import ResearchData, StructureSample

IST = pytz.timezone("Asia/Kolkata")
TABLE = "s7_structure_sample"
BUILDER = "backend/forecast/s7_data.py"
ROLES = ("short_put", "long_put", "short_call", "long_call")
LABEL_NOTE = ("touch label from daily_ohlc highs/lows over [D+1, E]: D's post-decision slice excluded, E's last 30 min "
              "included; daily extremes ≥ 15-min-sampled extremes, so the label over-counts touches relative to the "
              "live 15-min reading (upward bias in p; conservative for the gate and the emergency exit)")

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} ("
    "session_date TEXT PRIMARY KEY, expiry TEXT NOT NULL, time_exit_session TEXT NOT NULL, spot REAL NOT NULL, "
    "spot_source TEXT, forward REAL, short_put REAL NOT NULL, long_put REAL NOT NULL, short_call REAL NOT NULL, "
    "long_call REAL NOT NULL, entry_prices_json TEXT NOT NULL, entry_ivs_json TEXT NOT NULL, lot_size INTEGER, "
    "strike_step REAL, touched INTEGER, first_touch_session TEXT, terminal_close REAL, holding_sessions INTEGER NOT NULL, "
    "notes_json TEXT NOT NULL, rules_ref TEXT NOT NULL, rules_fingerprint TEXT NOT NULL, built_at TEXT NOT NULL, "
    "builder TEXT NOT NULL)"
)


# ── rules identity ────────────────────────────────────────────────────────────

def _plain(x):
    if hasattr(x, "__dataclass_fields__"):
        return {k: _plain(getattr(x, k)) for k in x.__dataclass_fields__}
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    if isinstance(x, (dt.date, dt.datetime)):
        return x.isoformat()
    return x


def rules_fingerprint(template) -> str:
    """sha256 of the selection rules the sample depends on (DTE, strikes, wings,
    decision time) — the cache is valid only for an identical set."""
    blob = {"dte": _plain(template.dte), "strikes": _plain(template.strikes), "wings": _plain(template.wings),
            "decision_time": template.entry.decision_time}
    return hashlib.sha256(json.dumps(blob, sort_keys=True, default=str).encode()).hexdigest()


def default_rule():
    """The primary BALANCED rule at the S7 rule version
    (s7_contracts.S7_RULE_VERSION = 4: the version the S7 models were built and
    registered on; pinned 2026-11-18 so version 5 does not move their identity).
    DTE / strikes / wings are identical in every version, so the sample is the
    same for all of them."""
    from backend.rules import registry
    from .s7_contracts import S7_RULE_VERSION
    rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", S7_RULE_VERSION)
    if rv is None:
        raise RuntimeError(f"IRON_CONDOR_V1_BALANCED v{S7_RULE_VERSION} is not registered")
    return rv


def rules_ref(rv) -> str:
    return f"{rv.rule_id}@v{rv.version}#{rv.content_hash[:12]}"


def decision_ts_on(template, session_date: dt.date) -> dt.datetime:
    h, m, s = (int(x) for x in template.entry.decision_time.split(":"))
    return IST.localize(dt.datetime.combine(session_date, dt.time(h, m, s)))


# ── time-exit session and touch label (pure) ──────────────────────────────────

def time_exit_session(expiry: dt.date, sessions: Sequence[dt.date]) -> tuple[Optional[dt.date], str]:
    """E = last series session strictly before `expiry`, only when the series
    reaches the expiry (otherwise a later session could be missing from it)."""
    from backend.rules.exits import last_session_before_expiry
    ss = sorted(set(sessions))
    if not ss or ss[-1] < expiry:
        return None, f"session series ends at {ss[-1] if ss else None}, before expiry {expiry}: time-exit session unknown"
    try:
        E, src = last_session_before_expiry(expiry, ss)
    except ValueError as exc:
        return None, str(exc)
    return E, src


def touch_label(ohlc: Mapping[dt.date, tuple], sessions: Sequence[dt.date], decision: dt.date, time_exit: dt.date,
                short_put: float, short_call: float) -> tuple[Optional[bool], Optional[dt.date], list[str]]:
    """§2.1: (touched, first touch session, notes) over the sessions in
    (decision, time_exit].  None when any of those sessions lacks a high or a
    low — a missing bar is never read as 'no touch'."""
    window = [s for s in sorted(set(sessions)) if decision < s <= time_exit]
    notes: list[str] = []
    if not window:
        return None, None, [f"no session in ({decision}, {time_exit}]: label undefined"]
    first = None
    for s in window:
        bar = ohlc.get(s)
        hi = bar[1] if bar else None
        lo = bar[2] if bar else None
        if not (_finite_pos(hi) and _finite_pos(lo)):
            return None, None, [f"daily_ohlc high/low missing on {s}: touch label unknown"]
        if first is None and (lo <= short_put or hi >= short_call):
            first = s
    return first is not None, first, notes


def _finite_pos(x) -> bool:
    try:
        return x is not None and float(x) > 0 and float(x) == float(x)
    except (TypeError, ValueError):
        return False


# ── one session → StructureSample ─────────────────────────────────────────────

@dataclass
class BuildStats:
    sessions: int = 0
    samples: int = 0
    labelled: int = 0
    touched: int = 0
    rejected: dict = field(default_factory=dict)      # selector outcome -> count
    expiry_beyond_series: int = 0
    label_unknown: int = 0

    def to_dict(self) -> dict:
        return {"sessions": self.sessions, "samples": self.samples, "labelled": self.labelled, "touched": self.touched,
                "touch_rate": (self.touched / self.labelled) if self.labelled else None,
                "rejected_by_selector": dict(self.rejected), "expiry_beyond_series": self.expiry_beyond_series,
                "label_unknown": self.label_unknown}


def build_sample(data: ResearchData, session_date: dt.date, *, bh=None, rv=None, spec=None, stats: Optional[BuildStats] = None
                 ) -> Optional[StructureSample]:
    """The structure sample of one bhavcopy session, or None when the selector
    rejects or the expiry lies beyond the stored series."""
    from backend.quant.contracts import spec_for
    from backend.rules.select import BhavcopyAdapter, select_for_session
    rv = rv or default_rule()
    tpl = rv.template
    bh = bh or BhavcopyAdapter(data.engine, data.symbol)
    spec = spec or spec_for(data.symbol, as_of=session_date)
    st = stats if stats is not None else BuildStats()
    st.sessions += 1
    cand = select_for_session(bh, session_date, tpl, spec, decision_ts=decision_ts_on(tpl, session_date))
    if not cand.selected:
        st.rejected[cand.outcome] = st.rejected.get(cand.outcome, 0) + 1
        return None
    sessions = data.sessions()
    E, esrc = time_exit_session(cand.expiry, sessions)
    if E is None:
        st.expiry_beyond_series += 1
        return None
    if E < session_date:
        st.rejected["time_exit_before_decision"] = st.rejected.get("time_exit_before_decision", 0) + 1
        return None
    ohlc = data.ohlc()
    kp, kc = cand.legs["short_put"].strike, cand.legs["short_call"].strike
    touched, first, lnotes = touch_label(ohlc, sessions, session_date, E, kp, kc)
    bar_E = ohlc.get(E)
    term = float(bar_E[3]) if bar_E and _finite_pos(bar_E[3]) else None
    hold = sum(1 for s in sessions if session_date <= s <= E)
    notes = [f"time exit 15:00 on {E} ({esrc})", LABEL_NOTE, *lnotes, f"selector: {cand.reason}"]
    sample = StructureSample(
        session_date=session_date, expiry=cand.expiry, time_exit_session=E, spot=float(cand.spot),
        spot_source=cand.spot_source or "", forward=cand.forward,
        short_put=kp, long_put=cand.legs["long_put"].strike, short_call=kc, long_call=cand.legs["long_call"].strike,
        entry_prices={r: float(cand.legs[r].price) for r in ROLES if cand.legs[r].price is not None},
        entry_ivs={r: float(cand.legs[r].iv) for r in ROLES if cand.legs[r].iv is not None},
        lot_size=cand.lot_size, strike_step=float(spec.strike_step) if getattr(spec, "strike_step", None) else None,
        touched=touched, first_touch_session=first, terminal_close=term, holding_sessions=hold, notes=tuple(notes))
    st.samples += 1
    if touched is None:
        st.label_unknown += 1
    else:
        st.labelled += 1
        st.touched += int(touched)
    return sample


def build_structure_sample(data: ResearchData, *, rv=None, start: Optional[dt.date] = None, end: Optional[dt.date] = None,
                           sessions: Optional[Iterable[dt.date]] = None, progress: Optional[Callable[[int, int], None]] = None
                           ) -> tuple[list[StructureSample], BuildStats]:
    """Every bhavcopy session (or `sessions`) in [start, end] → samples + stats."""
    from backend.quant.contracts import spec_for
    from backend.rules.select import BhavcopyAdapter
    rv = rv or default_rule()
    bh = BhavcopyAdapter(data.engine, data.symbol)
    days = sorted(sessions) if sessions is not None else bh.sessions(start, end)
    if sessions is not None:
        days = [d for d in days if (start is None or d >= start) and (end is None or d <= end)]
    stats = BuildStats()
    out: list[StructureSample] = []
    for i, d in enumerate(days):
        try:
            spec = spec_for(data.symbol, as_of=d)
        except Exception as exc:                                   # no dated spec for the day: not a sample
            stats.sessions += 1
            stats.rejected[f"no_contract_spec ({type(exc).__name__})"] = \
                stats.rejected.get(f"no_contract_spec ({type(exc).__name__})", 0) + 1
            continue
        s = build_sample(data, d, bh=bh, rv=rv, spec=spec, stats=stats)
        if s is not None:
            out.append(s)
        if progress is not None:
            progress(i + 1, len(days))
    return out, stats


# ── cache (additive table, plain sqlite3) ─────────────────────────────────────

def sample_to_row(s: StructureSample, *, rules_ref_: str, fingerprint: str, built_at: str) -> tuple:
    return (s.session_date.isoformat(), s.expiry.isoformat(), s.time_exit_session.isoformat(), s.spot, s.spot_source,
            s.forward, s.short_put, s.long_put, s.short_call, s.long_call, json.dumps(s.entry_prices, sort_keys=True),
            json.dumps(s.entry_ivs, sort_keys=True), s.lot_size, s.strike_step,
            None if s.touched is None else int(s.touched),
            s.first_touch_session.isoformat() if s.first_touch_session else None, s.terminal_close, s.holding_sessions,
            json.dumps(list(s.notes)), rules_ref_, fingerprint, built_at, BUILDER)


_COLS = ("session_date, expiry, time_exit_session, spot, spot_source, forward, short_put, long_put, short_call, long_call, "
         "entry_prices_json, entry_ivs_json, lot_size, strike_step, touched, first_touch_session, terminal_close, "
         "holding_sessions, notes_json, rules_ref, rules_fingerprint, built_at, builder")


def row_to_sample(r: Sequence) -> StructureSample:
    (sd, ex, te, spot, ssrc, fwd, sp, lp, sc, lc, epj, eij, lot, step, touched, first, term, hold, notes, *_) = r
    return StructureSample(
        session_date=dt.date.fromisoformat(sd), expiry=dt.date.fromisoformat(ex),
        time_exit_session=dt.date.fromisoformat(te), spot=float(spot), spot_source=ssrc or "",
        forward=float(fwd) if fwd is not None else None, short_put=float(sp), long_put=float(lp), short_call=float(sc),
        long_call=float(lc), entry_prices={k: float(v) for k, v in json.loads(epj).items()},
        entry_ivs={k: float(v) for k, v in json.loads(eij).items()}, lot_size=int(lot) if lot is not None else None,
        strike_step=float(step) if step is not None else None, touched=None if touched is None else bool(touched),
        first_touch_session=dt.date.fromisoformat(first) if first else None,
        terminal_close=float(term) if term is not None else None, holding_sessions=int(hold),
        notes=tuple(json.loads(notes)))


def write_cache(db_path: str | Path, samples: Sequence[StructureSample], rv, *, replace: bool = True) -> int:
    """INSERT (OR REPLACE) the samples into `s7_structure_sample` of `db_path`.
    Plain sqlite3, default journal mode: the file's journal mode is not
    changed.  Returns the number of rows written."""
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(p)
    fp, ref = rules_fingerprint(rv.template), rules_ref(rv)
    now = dt.datetime.now(IST).isoformat(timespec="seconds")
    rows = [sample_to_row(s, rules_ref_=ref, fingerprint=fp, built_at=now) for s in samples]
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    con = sqlite3.connect(p, timeout=60)
    try:
        con.execute(_DDL)
        con.executemany(f"{verb} INTO {TABLE} ({_COLS}) VALUES ({', '.join('?' * 23)})", rows)
        con.commit()
    finally:
        con.close()
    return len(rows)


def read_cache(data: ResearchData, rv=None, *, require_fingerprint: bool = True) -> list[StructureSample]:
    """The cached samples for the rules of `rv` (default rule), sorted by date.
    Rows built under another selection-rule fingerprint are ignored (or, with
    require_fingerprint False, returned regardless)."""
    if not data.has_table(TABLE):
        return []
    rv = rv or default_rule()
    fp = rules_fingerprint(rv.template)
    sql = f"SELECT {_COLS} FROM {TABLE}"
    params: dict = {}
    if require_fingerprint:
        sql += " WHERE rules_fingerprint = :fp"
        params["fp"] = fp
    rows = data._rows(sql + " ORDER BY session_date", params)
    return [row_to_sample(r) for r in rows]


def cache_meta(data: ResearchData) -> dict:
    if not data.has_table(TABLE):
        return {"table": TABLE, "present": False}
    rows = data._rows(f"SELECT COUNT(*), MIN(session_date), MAX(session_date), SUM(touched IS NOT NULL), SUM(touched = 1), "
                      f"MIN(built_at), MAX(built_at) FROM {TABLE}")
    n, lo, hi, nl, nt, b0, b1 = rows[0]
    refs = data._rows(f"SELECT DISTINCT rules_ref, rules_fingerprint FROM {TABLE}")
    return {"table": TABLE, "present": True, "rows": int(n or 0), "first": lo, "last": hi,
            "labelled": int(nl or 0), "touched": int(nt or 0), "built_at": [b0, b1],
            "rules": [{"ref": r, "fingerprint": f} for r, f in refs]}


def samples_or_build(data: ResearchData, rv=None, *, cache_path: Optional[str | Path] = None,
                     progress=None) -> tuple[list[StructureSample], dict]:
    """Cached samples when present; otherwise build them (and cache them when
    `cache_path` is given).  Returns (samples, info)."""
    rv = rv or default_rule()
    cached = read_cache(data, rv)
    if cached:
        return cached, {"source": "cache", **cache_meta(data)}
    samples, stats = build_structure_sample(data, rv=rv, progress=progress)
    info = {"source": "built", "stats": stats.to_dict()}
    if cache_path is not None:
        info["cached_rows"] = write_cache(cache_path, samples, rv)
    return samples, info


__all__ = ["TABLE", "BUILDER", "LABEL_NOTE", "BuildStats", "rules_fingerprint", "rules_ref", "default_rule",
           "decision_ts_on", "time_exit_session", "touch_label", "build_sample", "build_structure_sample",
           "sample_to_row", "row_to_sample", "write_cache", "read_cache", "cache_meta", "samples_or_build"]
