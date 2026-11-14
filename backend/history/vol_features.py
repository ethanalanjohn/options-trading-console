"""
history/vol_features.py — vol_feature_history: one end-of-day row of volatility
features per bhavcopy session, rebuilt from history (2021 → today).

WHY: the Surprise Vulnerability score (EVENT_RISK_SCORING_METHODOLOGY.md §6/§9)
needs 120–252 PRIOR daily observations of the vol features.  feature_snapshot
only holds rows since the live scrapes started (2026-07-27), so this table
holds the same features recomputed from the NSE F&O bhavcopy closes already in
fo_bhavcopy_row, india_vix_daily and daily_ohlc.

STRICTLY ADDITIVE.  A NEW table on the app's single Base, created through the
normal metadata path (db.session.create_all_tables imports this module, exactly
as it imports backend.eventcal.models) or by `ensure_tables` for an isolated DB.
Nothing here reads or writes feature_snapshot / chain_snapshot / chain_row, and
nothing here ever UPDATEs or DELETEs: the backfill inserts missing dates only
(INSERT OR IGNORE on the (symbol, date) primary key).  BEFORE UPDATE / BEFORE
DELETE triggers RAISE(ABORT) on the table (ensure_vol_history_triggers, wired
into create_all_tables exactly like eventcal's).  They do not block DROP TABLE,
which is the documented rebuild (scripts/backfill_vol_history.py: the table is
derived-only, so dropping and re-running loses nothing).

STALENESS: INSERT OR IGNORE means a late or corrected input never reaches an
already-stored row.  `verify` recomputes every stored row from today's inputs
and compares inputs_sha256 (read-only); a normal run warns when it inserts a
date earlier than the latest stored one (later rows were computed without it).

REUSED MATH (nothing re-derived here):
  * chain → IV / delta: rules.select.BhavcopyAdapter.expiry_chain — the
    DAILYRESEARCH daily-tier (TIER_B_DAILY, DERIVED-EOD) path: forward from
    put-call parity on the traded closes (pricing.forward), Black-76
    pricing.implied_vol on every traded OTM close, pricing.price_option delta.
  * underlying: BhavcopyAdapter._underlying (UDiFF UndrlygPric, else the
    daily_ohlc close for the same date) — as gate_inputs.daily_atm_iv uses it.
  * ATM IV: rules.gate_inputs.atm_iv_from_rows on the traded rows — THE
    daily-tier ATM IV definition (linear in strike between the nearest OTM put
    below and OTM call above the forward, both within 1 % of it).  This is
    exactly what gate_inputs.daily_atm_iv returns for decision D+1 (it reads
    the previous session's chain); here the row is stamped with D itself.
    It differs from the live feature_snapshot.iv_atm (mean of the CE+PE own IV
    at the listed strike nearest the forward), which needs both sides solved
    at one strike; the bhavcopy tier only solves OTM closes.
  * every feature value: quant.features.compute_features — the function that
    fills feature_snapshot — fed (a) a snapshot stand-in carrying D's EOD spot,
    forward, India VIX close, DTE and T, (b) the traded OTM rows with their
    solved IV/delta (so compute_features' own _find_25d_ivs picks the 25-delta
    wings) plus a CE/PE pair AT the forward carrying the daily-tier ATM IV (so
    its _atm_iv returns exactly that IV, or None), (c) daily_ohlc bars <= D
    via quant.pipeline._load_ohlc_df (Yang-Zhang rv_20), (d) the prior rows of
    THIS table as past_feat_df (iv_rank / iv_percentile / vrp_z / rr_25_z),
    with the live _load_past_features_df rules: dates strictly before D, a
    600-calendar-day lookback, rows whose iv_atm is NULL excluded, one row per
    day.  compute_features' iv_atm / rr_25 are then checked against the inputs
    (a drift guard: a mismatch raises instead of storing a silently different
    definition).

TENOR SERIES ("near"): the nearest listed expiry with MIN_DTE_CAL <= calendar
DTE <= pipeline.TENOR_SPLIT_DAYS (12, the live near/far split).  The live near
series spans DTE 4–12 (feature_snapshot, 2026-07-27..), so the front weekly is
rolled once it has fewer than 4 calendar days left: the last 1–3 sessions of a
weekly are dominated by pin / gamma noise on daily closes.  No such expiry →
every chain feature NULL with a reason (never another tenor substituted).
The rule is part of the method (METHOD_VERSION vol_history_v1 = this rule) and
is recorded in every row's inputs provenance as inputs["method"].

HOLIDAYS: T (trading_weighted_252) comes from pricing.time_to_expiry, which
counts feed.calendar's NSE holiday list; that list is complete only for
HOLIDAY_LIST_COMPLETE_YEARS (2025, 2026).  A row whose (D, expiry] window
touches any other year (every pre-2025 row) counts unlisted exchange holidays
as trading days, so its T can be slightly overstated; the math is unchanged
and the row says so in inputs["time_to_expiry_note"].

POINT IN TIME: row D uses only fo_bhavcopy_row with trade_date = D, the
india_vix_daily close dated D, daily_ohlc bars dated <= D and rows of this
table dated < D.  All of D's inputs are END-OF-DAY: the row is known only after
D's 15:30 IST close (`known_after_ts_ist`).  A decision taken on session D
(15:00 IST, rule config v4) must read rows dated STRICTLY BEFORE D —
`rows_before` / `prior_values` below enforce that, as eventcal/fragility.py
does for its windows.

HONEST GAPS: a feature that cannot be computed is NULL and `null_reasons`
(JSON {feature: "CODE: detail"}) says why; a value is never filled, carried or
substituted.  Dates with no bhavcopy at all (exchange holidays, a missing
file, or a session not ingested yet) get NO row, so a later ingest can still
add them.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Optional, Sequence

import pandas as pd
from sqlalchemy import Float, Integer, String, Text, event, inspect, select, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from backend.db.models import Base

TABLE = "vol_feature_history"
SOURCE = "bhavcopy_eod"
DATA_TIER = "TIER_B_DAILY"
TENOR_SERIES = "near"
METHOD_VERSION = "vol_history_v1"   # = the near-expiry roll rule below + the reused math above
MIN_DTE_CAL = 4
MAX_DTE_CAL = 12                    # = quant.pipeline.TENOR_SPLIT_DAYS (asserted in select_near_expiry)
NEAR_EXPIRY_RULE = (f"nearest listed expiry with {MIN_DTE_CAL} <= calendar DTE <= {MAX_DTE_CAL} "
                    f"(front weekly rolled once fewer than {MIN_DTE_CAL} calendar days remain; "
                    f"none in the band -> chain features NULL, no other tenor substituted)")
METHOD = {"method_version": METHOD_VERSION, "tenor_series": "near", "near_expiry_rule": NEAR_EXPIRY_RULE,
          "min_dte_cal": MIN_DTE_CAL, "max_dte_cal": MAX_DTE_CAL}
# Years for which backend/feed/calendar.py holds the full NSE holiday list.
HOLIDAY_LIST_COMPLETE_YEARS = frozenset({2025, 2026})
PAST_LOOKBACK_DAYS = 600          # = pipeline._load_past_features_df default
KNOWN_AFTER_HHMM = "15:30"        # feed/calendar SESSION_CLOSE: EOD values exist only after the close

# The feature columns, in feature_snapshot's own names and units (decimal vol;
# iv_rank / iv_percentile 0–100).
FEATURES = ("iv_atm", "iv_rank", "iv_percentile", "rv_20", "vrp", "vrp_z",
            "ts_slope", "rr_25", "bf_25", "rr_25_z")

# compute_features' own minimum-history thresholds (quoted in the NULL reasons
# only; the values themselves are always computed by compute_features).
_MIN_PRIOR_IV = 10
_MIN_PRIOR_VRP = 10
_MIN_PRIOR_RR = 5

_REPO = Path(__file__).resolve().parent.parent.parent
# Every source file whose code decides a stored value (code_sha256).
CODE_FILES = (
    "backend/history/vol_features.py",
    "backend/quant/features.py", "backend/quant/pricing.py", "backend/quant/black76.py",
    "backend/quant/iv_solver.py", "backend/quant/forward.py", "backend/quant/realized.py",
    "backend/quant/definitions.py", "backend/quant/contracts.py", "backend/quant/pipeline.py",
    "backend/rules/select.py", "backend/rules/gate_inputs.py", "backend/feed/calendar.py",
)


class VolFeatureHistory(Base):
    """One EOD vol-feature row per (symbol, bhavcopy session).  Append-only by
    convention: the backfill inserts missing dates and never updates a row."""
    __tablename__ = TABLE

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    date: Mapped[str] = mapped_column(String(10), primary_key=True)        # session D (IST)
    source: Mapped[str] = mapped_column(String(20), nullable=False)        # "bhavcopy_eod"
    data_tier: Mapped[str] = mapped_column(String(20), nullable=False)     # "TIER_B_DAILY"
    tenor_series: Mapped[str] = mapped_column(String(10), nullable=False)  # "near"
    known_after_ts_ist: Mapped[str] = mapped_column(String(30), nullable=False)  # D 15:30 IST
    expiry: Mapped[Optional[str]] = mapped_column(String(10))
    dte_cal: Mapped[Optional[int]] = mapped_column(Integer)
    t_years: Mapped[Optional[float]] = mapped_column(Float)                # trading_weighted_252
    spot: Mapped[Optional[float]] = mapped_column(Float)
    spot_source: Mapped[Optional[str]] = mapped_column(Text)
    forward: Mapped[Optional[float]] = mapped_column(Float)
    forward_source: Mapped[Optional[str]] = mapped_column(Text)
    india_vix: Mapped[Optional[float]] = mapped_column(Float)              # close dated D, in %
    iv_atm: Mapped[Optional[float]] = mapped_column(Float)
    iv_rank: Mapped[Optional[float]] = mapped_column(Float)
    iv_percentile: Mapped[Optional[float]] = mapped_column(Float)
    rv_20: Mapped[Optional[float]] = mapped_column(Float)
    vrp: Mapped[Optional[float]] = mapped_column(Float)
    vrp_z: Mapped[Optional[float]] = mapped_column(Float)
    ts_slope: Mapped[Optional[float]] = mapped_column(Float)
    rr_25: Mapped[Optional[float]] = mapped_column(Float)
    bf_25: Mapped[Optional[float]] = mapped_column(Float)
    rr_25_z: Mapped[Optional[float]] = mapped_column(Float)
    iv_call_25: Mapped[Optional[float]] = mapped_column(Float)
    iv_put_25: Mapped[Optional[float]] = mapped_column(Float)
    n_prior_iv_obs: Mapped[Optional[int]] = mapped_column(Integer)         # obs in the iv_rank window
    n_prior_vrp_obs: Mapped[Optional[int]] = mapped_column(Integer)        # obs behind vrp_z
    n_prior_rr_obs: Mapped[Optional[int]] = mapped_column(Integer)         # obs behind rr_25_z
    null_reasons: Mapped[str] = mapped_column(Text, nullable=False)        # JSON {feature: "CODE: detail"}
    inputs: Mapped[str] = mapped_column(Text, nullable=False)              # JSON provenance of the inputs
    inputs_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    code_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    method_version: Mapped[str] = mapped_column(String(20), nullable=False)
    computed_at: Mapped[str] = mapped_column(String(40), nullable=False)   # UTC ISO


VOL_HISTORY_TABLES = (VolFeatureHistory.__table__,)
_ROW_COLUMNS = tuple(c.name for c in VolFeatureHistory.__table__.columns)


# ── append-only triggers (as eventcal.models' trg_erv2_no_update / _no_delete) ──
# DROP TABLE is not an UPDATE or DELETE: these never block the documented
# rebuild (drop the derived table, re-run the backfill).

_TRIGGERS = (
    f"CREATE TRIGGER IF NOT EXISTS trg_vfh_no_update BEFORE UPDATE ON {TABLE} "
    f"BEGIN SELECT RAISE(ABORT, '{TABLE} is append-only'); END",
    f"CREATE TRIGGER IF NOT EXISTS trg_vfh_no_delete BEFORE DELETE ON {TABLE} "
    f"BEGIN SELECT RAISE(ABORT, '{TABLE} is append-only'); END",
)


@event.listens_for(VolFeatureHistory.__table__, "after_create")
def _vfh_after_create(target, connection, **kw):
    for ddl in _TRIGGERS:
        connection.execute(text(ddl))


def ensure_vol_history_triggers(bind) -> None:
    """Additive: create the append-only triggers on an existing table
    (idempotent; a no-op when the table does not exist), exactly as
    eventcal.models.ensure_eventcal_triggers does for its tables."""
    if not table_present(bind):
        return
    with bind.begin() as c:
        for ddl in _TRIGGERS:
            c.execute(text(ddl))


def ensure_tables(bind) -> None:
    """Create vol_feature_history + its append-only triggers if missing
    (idempotent).  ONLY this table: pointing the backfill at the live DB cannot
    create or alter anything else.  The app's normal path
    (db.session.create_all_tables) covers it too."""
    VolFeatureHistory.__table__.create(bind=bind, checkfirst=True)
    ensure_vol_history_triggers(bind)


def table_present(bind) -> bool:
    return TABLE in set(inspect(bind).get_table_names())


def code_sha256() -> str:
    h = hashlib.sha256()
    for rel in CODE_FILES:
        p = _REPO / rel
        h.update(rel.encode())
        h.update(p.read_bytes() if p.exists() else b"<missing>")
    return h.hexdigest()


def known_after(d: dt.date) -> str:
    return f"{d.isoformat()}T{KNOWN_AFTER_HHMM}:00+05:30"


# ── per-date computation ──────────────────────────────────────────────────────

@dataclass
class _Row:
    """The attribute shape compute_features reads from a chain row."""
    strike: float
    opt_type: str
    iv_own: Optional[float]
    delta: Optional[float] = None
    oi: Optional[int] = None
    mid: Optional[float] = None
    ltp: Optional[float] = None


@dataclass
class DayResult:
    date: dt.date
    values: dict[str, Any]                       # column → value (no computed_at)
    null_reasons: dict[str, str] = field(default_factory=dict)

    def history_point(self) -> Optional[dict]:
        """The past_feat_df record this day contributes (None when iv_atm is
        NULL: _load_past_features_df only keeps rows with an iv_atm)."""
        if self.values.get("iv_atm") is None:
            return None
        return {"date": self.date.isoformat(), "iv_atm": self.values["iv_atm"],
                "vrp": self.values.get("vrp"), "rr_25": self.values.get("rr_25")}


def holiday_list_note(d: dt.date, expiry: dt.date) -> Optional[str]:
    """Provenance note (math unchanged) when T for (D, expiry] was computed
    with an incomplete holiday list: any year in the window outside
    HOLIDAY_LIST_COMPLETE_YEARS (every pre-2025 row)."""
    years = set(range(d.year, expiry.year + 1))
    missing = sorted(years - HOLIDAY_LIST_COMPLETE_YEARS)
    if not missing:
        return None
    return (f"HOLIDAY_LIST_INCOMPLETE: feed.calendar has the full NSE holiday list only for "
            f"{', '.join(map(str, sorted(HOLIDAY_LIST_COMPLETE_YEARS)))}; t_years for {d} -> {expiry} "
            f"(trading_weighted_252) counts any unlisted exchange holiday in "
            f"{', '.join(map(str, missing))} as a trading day, so T may be slightly overstated")


def select_near_expiry(session_date: dt.date, listed: Sequence[dt.date]) -> tuple[Optional[dt.date], str]:
    """NEAR_EXPIRY_RULE.  MAX_DTE_CAL must equal the live near/far split."""
    from backend.quant.pipeline import TENOR_SPLIT_DAYS
    if TENOR_SPLIT_DAYS != MAX_DTE_CAL:
        raise RuntimeError(f"pipeline.TENOR_SPLIT_DAYS {TENOR_SPLIT_DAYS} != MAX_DTE_CAL {MAX_DTE_CAL}: "
                           "the recorded near-expiry rule no longer matches; bump METHOD_VERSION")
    ok = [e for e in sorted(listed) if MIN_DTE_CAL <= (e - session_date).days <= TENOR_SPLIT_DAYS]
    if ok:
        return ok[0], "ok"
    nxt = [e for e in sorted(listed) if (e - session_date).days >= MIN_DTE_CAL]
    return None, (f"NO_NEAR_EXPIRY: no listed expiry with {MIN_DTE_CAL} <= calendar DTE <= "
                  f"{TENOR_SPLIT_DAYS} on {session_date} (next: "
                  f"{nxt[0].isoformat() + ' DTE ' + str((nxt[0] - session_date).days) if nxt else 'none'})")


class Inputs:
    """Read-only access to the three input tables of one DB, point in time."""

    def __init__(self, bind, symbol: str = "NIFTY"):
        from backend.rules.select import BhavcopyAdapter
        from backend.quant.pipeline import _load_ohlc_df
        self.bind, self.symbol = bind, symbol
        self.adapter = BhavcopyAdapter(bind, symbol=symbol)
        with Session(bind) as s:
            # All bars once; each date slices date <= D (what _load_ohlc_df
            # returns for an as-of at/after D's 15:30 close).
            self._ohlc = _load_ohlc_df(s, symbol, None)
        with bind.connect() as c:
            self._vix = {d: (float(v) if v is not None else None) for d, v in
                         c.execute(text("SELECT date, close FROM india_vix_daily")).fetchall()}

    def sessions(self, start: Optional[dt.date] = None, end: Optional[dt.date] = None) -> list[dt.date]:
        return self.adapter.sessions(start, end)

    def frontier(self) -> dict[str, Optional[str]]:
        """Latest date present in each input table."""
        with self.bind.connect() as c:
            b = c.execute(text("SELECT MAX(trade_date) FROM fo_bhavcopy_row WHERE symbol = :s"),
                          {"s": self.symbol}).scalar()
            o = c.execute(text("SELECT MAX(date) FROM daily_ohlc WHERE symbol = :s"), {"s": self.symbol}).scalar()
        v = max(self._vix) if self._vix else None
        return {"fo_bhavcopy_row": b, "india_vix_daily": v, "daily_ohlc": o}

    def vix_close(self, d: dt.date) -> Optional[float]:
        return self._vix.get(d.isoformat())

    def ohlc_upto(self, d: dt.date) -> pd.DataFrame:
        if self._ohlc.empty:
            return self._ohlc
        return self._ohlc[self._ohlc["date"] <= d.isoformat()].reset_index(drop=True)

    def raw_chain_rows(self, d: dt.date, expiry: dt.date) -> list[tuple]:
        with self.bind.connect() as c:
            return [tuple(x) for x in c.execute(text(
                "SELECT strike, opt_type, close, volume, traded, underlying_price, source_format "
                "FROM fo_bhavcopy_row WHERE symbol = :s AND trade_date = :d AND expiry = :e "
                "ORDER BY strike, opt_type"),
                {"s": self.symbol, "d": d.isoformat(), "e": expiry.isoformat()}).fetchall()]


def _past_df(history: dict[str, dict], d: dt.date) -> pd.DataFrame:
    """past_feat_df for D: prior days within the lookback, ascending, iv_atm
    present (pipeline._load_past_features_df's rules, on this table)."""
    lo = (d - dt.timedelta(days=PAST_LOOKBACK_DAYS)).isoformat()
    hi = d.isoformat()
    recs = [history[k] for k in sorted(history) if lo <= k < hi]
    if not recs:
        return pd.DataFrame()
    return pd.DataFrame(recs)


def _finite(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def compute_day(inp: Inputs, d: dt.date, history: dict[str, dict], *, features_cfg=None) -> DayResult:
    """Every vol feature for session D from inputs dated <= D and `history`
    rows dated < D.  Pure with respect to the DB: reads only."""
    from backend.quant import pricing
    from backend.quant.features import compute_features
    from backend.rules.gate_inputs import IV_SOURCE_DAILY, atm_iv_from_rows

    reasons: dict[str, str] = {}
    prov: dict[str, Any] = {"session": d.isoformat(), "symbol": inp.symbol, "method": dict(METHOD)}
    vals: dict[str, Any] = {c: None for c in _ROW_COLUMNS}
    vals.update(symbol=inp.symbol, date=d.isoformat(), source=SOURCE, data_tier=DATA_TIER,
                tenor_series=TENOR_SERIES, known_after_ts_ist=known_after(d), method_version=METHOD_VERSION)

    fk = {}
    if features_cfg is not None:
        fk = {"iv_rank_window": features_cfg.iv_rank_window, "rv_window": features_cfg.rv_window,
              "ema_short": features_cfg.ema_short, "ema_long": features_cfg.ema_long,
              "adx_period": features_cfg.adx_period}
    rv_window = fk.get("rv_window", 20)
    iv_rank_window = fk.get("iv_rank_window", 252)
    r = pricing.resolve_rate(inp.adapter.r)
    q = pricing.default_dividend_yield() if inp.adapter.q is None else inp.adapter.q
    prov["params"] = {"r": r, "q": q, "rv_window": rv_window, "iv_rank_window": iv_rank_window,
                      "min_dte_cal": MIN_DTE_CAL, "past_lookback_days": PAST_LOOKBACK_DAYS}

    # ── chain: near expiry, underlying, forward, IVs (daily tier) ─────────────
    listed = inp.adapter.listed_expiries(d)
    prov["listed_expiries"] = [e.isoformat() for e in listed]
    expiry, why_exp = select_near_expiry(d, listed)
    chain_reason: Optional[str] = None
    raw_rows: list[tuple] = []
    rows_for_features: list[_Row] = []
    iv_atm_in: Optional[float] = None
    atm_reason: Optional[str] = None
    spot = F = T = None
    if expiry is None:
        chain_reason = why_exp
    else:
        vals["expiry"] = expiry.isoformat()
        vals["dte_cal"] = (expiry - d).days
        spot, ssrc, unotes = inp.adapter._underlying(d)
        vals["spot"], vals["spot_source"] = spot, ssrc
        raw_rows = inp.raw_chain_rows(d, expiry)
        prov["bhavcopy"] = {"trade_date": d.isoformat(), "expiry": expiry.isoformat(), "n_rows": len(raw_rows),
                            "n_traded": sum(1 for x in raw_rows if x[4]),
                            "source_format": sorted({x[6] for x in raw_rows}), "underlying_notes": unotes}
        if spot is None:
            chain_reason = "NO_UNDERLYING: " + "; ".join(unotes or ["no underlying price for the session"])
        else:
            ec = inp.adapter.expiry_chain(d, expiry, spot)
            F, T = ec.forward, ec.T_years
            vals["forward"], vals["forward_source"], vals["t_years"] = F, ec.forward_source, T
            solved = [x for x in ec.rows if x.iv is not None]
            prov["bhavcopy"]["n_iv_solved"] = len(solved)
            note = holiday_list_note(d, expiry)
            if note:
                prov["time_to_expiry_note"] = note
            prov["chain_notes"] = list(ec.notes)
            if not (T and T > 0):
                chain_reason = f"NO_TIME_TO_EXPIRY: T={T} for {expiry} at {d} close"
            elif not _finite(F) or F <= 0:
                chain_reason = f"NO_FORWARD: forward {F!r} ({ec.forward_source})"
            else:
                obs = atm_iv_from_rows([x for x in ec.rows if x.traded], F, spot, as_of=ec.captured_ts_ist,
                                       source=f"{IV_SOURCE_DAILY}, session {d}")
                prov["atm"] = {"reason": obs.reason, **{k: v for k, v in obs.detail.items()}}
                if obs.iv is not None:
                    iv_atm_in = float(obs.iv)
                else:
                    atm_reason = ("ATM_TOO_FAR: " if "not near ATM" in obs.reason else "ATM_NOT_BRACKETED: ") + obs.reason
                rows_for_features = [_Row(float(x.strike), x.opt_type, float(x.iv), x.delta) for x in solved]
                # the daily-tier ATM IV, carried AT the forward so _atm_iv returns it (or None)
                rows_for_features += [_Row(float(F), "CE", iv_atm_in), _Row(float(F), "PE", iv_atm_in)]

    # ── VIX and OHLC (<= D) ────────────────────────────────────────────────────
    vix = inp.vix_close(d)
    vals["india_vix"] = vix
    prov["vix"] = {"date": d.isoformat(), "close": vix}
    ohlc = inp.ohlc_upto(d)
    last_bar = str(ohlc["date"].iloc[-1]) if not ohlc.empty else None
    prov["ohlc"] = {"n_bars_upto_d": int(len(ohlc)), "last_bar": last_bar}
    ohlc_reason = None
    if last_bar != d.isoformat():
        ohlc_reason = f"NO_OHLC_BAR: no daily_ohlc bar dated {d} (last bar <= D: {last_bar})"
        ohlc_for_features = ohlc.iloc[0:0]
    elif len(ohlc) < rv_window + 1:
        ohlc_reason = f"INSUFFICIENT_OHLC: {len(ohlc)} daily_ohlc bars <= {d}, Yang-Zhang needs {rv_window + 1}"
        ohlc_for_features = ohlc
    else:
        ohlc_for_features = ohlc
    # rv only needs the last window+1 bars; keep the frame compute_features sees
    tail = ohlc_for_features.tail(rv_window + 1)
    prov["ohlc"]["rv_bars"] = [str(x) for x in tail["date"].tolist()[:1] + tail["date"].tolist()[-1:]]

    # ── history (< D) ──────────────────────────────────────────────────────────
    past = _past_df(history, d)
    n_iv = int(past["iv_atm"].dropna().shape[0]) if not past.empty else 0
    n_vrp = int(past["vrp"].dropna().shape[0]) if not past.empty else 0
    n_rr = int(past["rr_25"].dropna().shape[0]) if not past.empty else 0
    prov["history"] = {"n_rows": int(len(past)), "first": (str(past["date"].iloc[0]) if not past.empty else None),
                       "last": (str(past["date"].iloc[-1]) if not past.empty else None)}

    # ── the features: compute_features (the feature_snapshot function) ─────────
    snap = SimpleNamespace(spot=spot, forward=F, india_vix=vix, dte_cal=vals["dte_cal"], dte_eff=T, r=r,
                           expiry=vals["expiry"] or d.isoformat(), ts_ist=known_after(d))
    feats = compute_features(snap, rows_for_features, ohlc_for_features,
                             past if not past.empty else pd.DataFrame(), [], **fk)

    # drift guard: compute_features must have used exactly the daily-tier inputs
    if not _same(feats.get("iv_atm"), iv_atm_in):
        raise RuntimeError(f"{d}: compute_features iv_atm {feats.get('iv_atm')!r} != daily-tier ATM IV "
                           f"{iv_atm_in!r}: the shim no longer matches compute_features")
    ce25, pe25 = _wings(rows_for_features)
    if ce25 is not None and pe25 is not None and not _same(feats.get("rr_25"), ce25.iv_own - pe25.iv_own):
        raise RuntimeError(f"{d}: compute_features rr_25 {feats.get('rr_25')!r} != 25-delta wings")
    vals["iv_call_25"] = ce25.iv_own if ce25 is not None else None
    vals["iv_put_25"] = pe25.iv_own if pe25 is not None else None
    prov["call_25"] = ({"strike": ce25.strike, "delta": ce25.delta, "iv": ce25.iv_own} if ce25 else None)
    prov["put_25"] = ({"strike": pe25.strike, "delta": pe25.delta, "iv": pe25.iv_own} if pe25 else None)

    for k in FEATURES:
        v = feats.get(k)
        vals[k] = float(v) if _finite(v) else None
    vals["n_prior_iv_obs"] = min(n_iv, iv_rank_window) if vals["iv_atm"] is not None else None
    vals["n_prior_vrp_obs"] = n_vrp if vals["vrp"] is not None else None
    vals["n_prior_rr_obs"] = n_rr if vals["rr_25"] is not None else None

    # ── a reason for every NULL ────────────────────────────────────────────────
    base_iv = chain_reason or atm_reason
    if vals["iv_atm"] is None:
        reasons["iv_atm"] = base_iv or "UNCLASSIFIED: compute_features returned no ATM IV"
    if vals["rv_20"] is None:
        reasons["rv_20"] = ohlc_reason or "RV_DEGENERATE: Yang-Zhang returned a non-finite value"
    for k in ("iv_rank", "iv_percentile"):
        if vals[k] is None:
            reasons[k] = ("UPSTREAM_NULL: iv_atm" if vals["iv_atm"] is None else
                          f"INSUFFICIENT_HISTORY: {n_iv} prior iv_atm obs < {_MIN_PRIOR_IV}")
    if vals["vrp"] is None:
        reasons["vrp"] = "UPSTREAM_NULL: " + ", ".join(k for k in ("iv_atm", "rv_20") if vals[k] is None)
    if vals["vrp_z"] is None:
        reasons["vrp_z"] = ("UPSTREAM_NULL: vrp" if vals["vrp"] is None else
                            f"INSUFFICIENT_HISTORY: {n_vrp} prior vrp obs < {_MIN_PRIOR_VRP}")
    if vals["ts_slope"] is None:
        reasons["ts_slope"] = ("UPSTREAM_NULL: iv_atm" if vals["iv_atm"] is None else
                               f"NO_VIX: no india_vix_daily close dated {d}")
    if vals["rr_25"] is None:
        if chain_reason:
            reasons["rr_25"] = chain_reason
        else:
            miss = [n for n, w in (("call", ce25), ("put", pe25)) if w is None]
            reasons["rr_25"] = (f"NO_25D_WING: no traded OTM {'/'.join(miss)} with a solved IV and |delta| within "
                                f"0.10 of 0.25 on {d}")
    if vals["bf_25"] is None:
        reasons["bf_25"] = "UPSTREAM_NULL: " + ", ".join(k for k in ("rr_25", "iv_atm") if vals[k] is None)
    if vals["rr_25_z"] is None:
        reasons["rr_25_z"] = ("UPSTREAM_NULL: rr_25" if vals["rr_25"] is None else
                              f"INSUFFICIENT_HISTORY: {n_rr} prior rr_25 obs < {_MIN_PRIOR_RR}")
    for k in FEATURES:                                   # completeness: never a silent NULL
        if vals[k] is None and k not in reasons:
            reasons[k] = "UNCLASSIFIED: compute_features returned None"
    vals["null_reasons"] = json.dumps(reasons, sort_keys=True)
    vals["inputs"] = json.dumps(prov, sort_keys=True, default=str)
    vals["inputs_sha256"] = _sha({
        "chain": raw_rows, "spot": spot, "vix": vix,
        "ohlc": tail[["date", "open", "high", "low", "close"]].values.tolist() if not tail.empty else [],
        "history": past.values.tolist() if not past.empty else [], "params": prov["params"],
    })
    return DayResult(d, vals, reasons)


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= 1e-12


def _wings(rows: list[_Row]) -> tuple[Optional[_Row], Optional[_Row]]:
    """The rows quant.features._find_25d_ivs picks (same key, same tolerance) —
    provenance only; the stored rr_25 / bf_25 are compute_features' values and
    are checked against these."""
    ce = [x for x in rows if x.opt_type == "CE" and x.delta is not None and x.iv_own is not None]
    pe = [x for x in rows if x.opt_type == "PE" and x.delta is not None and x.iv_own is not None]
    c = min(ce, key=lambda x: abs(x.delta - 0.25)) if ce else None
    p = min(pe, key=lambda x: abs(x.delta + 0.25)) if pe else None
    c = c if (c is not None and abs(c.delta - 0.25) < 0.10) else None
    p = p if (p is not None and abs(p.delta + 0.25) < 0.10) else None
    return c, p


# ── backfill driver ────────────────────────────────────────────────────────────

@dataclass
class BackfillReport:
    considered: list[str] = field(default_factory=list)      # sessions in [from, to]
    skipped_existing: int = 0
    inserted: list[str] = field(default_factory=list)
    would_insert: list[str] = field(default_factory=list)    # dry run
    warmup_computed: int = 0                                  # pre-range days computed for history only
    null_counts: dict[str, int] = field(default_factory=dict)
    null_reason_codes: dict[str, dict[str, int]] = field(default_factory=dict)
    frontier: dict[str, Optional[str]] = field(default_factory=dict)
    range_from: Optional[str] = None
    range_to: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    latest_stored_before_run: Optional[str] = None
    inserted_before_latest: list[str] = field(default_factory=list)   # out-of-order inserts
    warnings: list[str] = field(default_factory=list)


def existing_rows(bind, symbol: str = "NIFTY") -> dict[str, dict]:
    if not table_present(bind):
        return {}
    with bind.connect() as c:
        res = c.execute(select(VolFeatureHistory.__table__).where(VolFeatureHistory.symbol == symbol))
        return {row.date: dict(row._mapping) for row in res}


def backfill(bind, *, symbol: str = "NIFTY", start: Optional[dt.date] = None, end: Optional[dt.date] = None,
             dry_run: bool = False, cap_at_frontier: bool = True, features_cfg=None,
             batch_size: int = 100, progress=None) -> BackfillReport:
    """Insert every missing (symbol, date) row for bhavcopy sessions in
    [start, end].  Never updates an existing row.  History for the derived
    features (rank / z) comes from stored rows where present, else from
    in-memory recomputation of the prior sessions (warm-up; not inserted when
    outside the range)."""
    rep = BackfillReport()
    inp = Inputs(bind, symbol)
    rep.frontier = inp.frontier()
    if features_cfg is None:
        from backend.settings import get_settings
        features_cfg = get_settings().features
    all_sessions = inp.sessions()
    if not all_sessions:
        rep.notes.append("no fo_bhavcopy_row sessions: nothing to do")
        return rep
    lo = start or all_sessions[0]
    hi = end or all_sessions[-1]
    if cap_at_frontier:
        # Do not freeze NULLs for a late-arriving input: stop at the last date
        # every input table has reached.
        fr = [dt.date.fromisoformat(v) for v in rep.frontier.values() if v]
        cap = min(fr) if len(fr) == 3 else None
        if cap is None:
            rep.notes.append("an input table is empty: frontier cap = none, nothing written past it")
            hi = min(hi, lo - dt.timedelta(days=1))
        elif hi > cap:
            rep.notes.append(f"range end capped at the input frontier {cap} (latest date present in all of "
                             f"{', '.join(f'{k}={v}' for k, v in rep.frontier.items())})")
            hi = cap
    rep.range_from, rep.range_to = lo.isoformat(), hi.isoformat()
    in_range = [s for s in all_sessions if lo <= s <= hi]
    rep.considered = [s.isoformat() for s in in_range]
    warm_lo = lo - dt.timedelta(days=PAST_LOOKBACK_DAYS)
    todo = [s for s in all_sessions if warm_lo <= s <= hi]

    stored = existing_rows(bind, symbol)
    latest = max(stored) if stored else None
    rep.latest_stored_before_run = latest
    history: dict[str, dict] = {}
    code_sha = code_sha256()
    pending: list[dict] = []
    if not dry_run:
        ensure_tables(bind)
    ins = VolFeatureHistory.__table__.insert().prefix_with("OR IGNORE")

    def flush():
        if pending and not dry_run:
            with bind.begin() as c:
                c.execute(ins, pending)
        pending.clear()

    for i, d in enumerate(todo):
        key = d.isoformat()
        if key in stored:
            row = stored[key]
            if lo <= d:
                rep.skipped_existing += 1
            if row.get("iv_atm") is not None:
                history[key] = {"date": key, "iv_atm": row["iv_atm"], "vrp": row["vrp"], "rr_25": row["rr_25"]}
            continue
        res = compute_day(inp, d, history, features_cfg=features_cfg)
        hp = res.history_point()
        if hp is not None:
            history[key] = hp
        if d < lo:
            rep.warmup_computed += 1
            continue
        vals = dict(res.values)
        vals["code_sha256"] = code_sha
        vals["computed_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        (rep.would_insert if dry_run else rep.inserted).append(key)
        if latest is not None and key < latest:
            rep.inserted_before_latest.append(key)
        for k in FEATURES:
            if vals[k] is None:
                rep.null_counts[k] = rep.null_counts.get(k, 0) + 1
                code = res.null_reasons.get(k, "UNCLASSIFIED").split(":", 1)[0]
                rep.null_reason_codes.setdefault(k, {})
                rep.null_reason_codes[k][code] = rep.null_reason_codes[k].get(code, 0) + 1
        pending.append(vals)
        if len(pending) >= batch_size:
            flush()
        if progress is not None:
            progress(i + 1, len(todo), key)
    flush()
    for k in FEATURES:
        rep.null_counts.setdefault(k, 0)
    if rep.inserted_before_latest:
        late = rep.inserted_before_latest
        rep.warnings.append(
            f"{'would insert' if dry_run else 'inserted'} {len(late)} date(s) EARLIER than the latest stored "
            f"date {latest} ({late[0]} .. {late[-1]}): stored rows after them were computed without them "
            f"(their iv_rank / iv_percentile / vrp_z / rr_25_z history is stale, and never updated). "
            f"Run --verify; to repair, rebuild (drop {TABLE} and re-run; see the script docstring)")
    return rep


# ── staleness check (read-only) ────────────────────────────────────────────────

@dataclass
class VerifyReport:
    checked: int = 0
    matched: int = 0
    mismatches: list[dict] = field(default_factory=list)     # {date, stored_sha, recomputed_sha, ...}
    code_sha_changed: int = 0                                 # rows stored by different code (info)
    range_from: Optional[str] = None
    range_to: Optional[str] = None
    notes: list[str] = field(default_factory=list)


def _json_diff_keys(a: str, b: str) -> list[str]:
    try:
        ja, jb = json.loads(a), json.loads(b)
    except (TypeError, ValueError):
        return ["<unparseable>"]
    return sorted(k for k in set(ja) | set(jb) if ja.get(k) != jb.get(k))


def verify(bind, *, symbol: str = "NIFTY", start: Optional[dt.date] = None, end: Optional[dt.date] = None,
           features_cfg=None, progress=None) -> VerifyReport:
    """Recompute every stored row in [start, end] from the inputs as they are
    NOW and compare inputs_sha256.  Changes nothing (works on a read-only
    engine).  History for the rank / z features is the recomputed series —
    what a rebuild would store — so a changed input on D also flags the later
    rows whose history it feeds; each mismatch says whether its own inputs or
    only earlier history diverged ("cause")."""
    vr = VerifyReport()
    stored = existing_rows(bind, symbol)
    keys = sorted(k for k in stored if (start is None or k >= start.isoformat())
                  and (end is None or k <= end.isoformat()))
    if not keys:
        vr.notes.append("no stored rows in range: nothing to verify")
        return vr
    vr.range_from, vr.range_to = keys[0], keys[-1]
    if features_cfg is None:
        from backend.settings import get_settings
        features_cfg = get_settings().features
    inp = Inputs(bind, symbol)
    lo, hi = dt.date.fromisoformat(keys[0]), dt.date.fromisoformat(keys[-1])
    warm_lo = lo - dt.timedelta(days=PAST_LOOKBACK_DAYS)
    todo = [s for s in inp.sessions() if warm_lo <= s <= hi]
    sess_keys = {s.isoformat() for s in todo}
    for k in keys:
        if k not in sess_keys:
            vr.mismatches.append({"date": k, "stored_sha": stored[k]["inputs_sha256"], "recomputed_sha": None,
                                  "cause": "NO_INPUTS_NOW: no fo_bhavcopy_row session for this date any more",
                                  "features_changed": [], "inputs_keys_changed": []})
    want = set(keys)
    code_sha = code_sha256()
    history: dict[str, dict] = {}
    history_diverged = False
    for i, d in enumerate(todo):
        key = d.isoformat()
        res = compute_day(inp, d, history, features_cfg=features_cfg)
        hp = res.history_point()
        if hp is not None:
            history[key] = hp
        row = stored.get(key)
        if row is not None:
            srow = {"date": key, "iv_atm": row["iv_atm"], "vrp": row["vrp"], "rr_25": row["rr_25"]}
            own_hist_diverged = history_diverged
            if key in want:
                vr.checked += 1
                if row.get("code_sha256") != code_sha:
                    vr.code_sha_changed += 1
                if row["inputs_sha256"] == res.values["inputs_sha256"]:
                    vr.matched += 1
                else:
                    vr.mismatches.append({
                        "date": key, "stored_sha": row["inputs_sha256"],
                        "recomputed_sha": res.values["inputs_sha256"],
                        "cause": ("HISTORY_OR_OWN_INPUTS: an earlier row's recomputed values differ from the "
                                  "stored ones" if own_hist_diverged else "OWN_INPUTS: this session's inputs changed"),
                        "features_changed": [f for f in FEATURES if not _same_or_both_none(row[f], res.values[f])],
                        "inputs_keys_changed": _json_diff_keys(row["inputs"], res.values["inputs"])})
            if hp != (srow if row["iv_atm"] is not None else None):
                history_diverged = True
        elif hp is not None and lo <= d <= hi:
            # a session now has inputs but no stored row: later rows lack it in their history
            history_diverged = True
            vr.notes.append(f"{key}: session has inputs but no stored row (insert it, then rebuild later rows)")
        if progress is not None:
            progress(i + 1, len(todo), key)
    vr.mismatches.sort(key=lambda m: m["date"])
    return vr


def _same_or_both_none(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return float(a) == float(b)


# ── readers (for eventcal/fragility.py) ────────────────────────────────────────

def _check_before(before) -> str:
    """Only a plain date.  A datetime is a date subclass, and a 15:00 IST
    decision timestamp on D would compare as "D" and return row D, which is
    known only after D's 15:30 close: refuse it instead of guessing."""
    if isinstance(before, dt.datetime) or not isinstance(before, dt.date):
        raise TypeError(f"`before` must be a datetime.date (the decision session D), not "
                        f"{type(before).__name__} {before!r}: rows dated D are known only after D's "
                        f"{KNOWN_AFTER_HHMM} IST close, so pass D itself")
    return before.isoformat()


def _fetch(db, stmt) -> list:
    """Run a read.  An ORM Session reads through session.execute(), inside the
    caller's transaction (so it sees the caller's own uncommitted writes and
    never opens a second connection); a Connection is used as-is; an Engine
    gets a short-lived connection.  [] when the table does not exist."""
    if isinstance(db, Session):
        if not table_present(db.connection()):
            return []
        return db.execute(stmt).fetchall()
    from sqlalchemy.engine import Connection
    if isinstance(db, Connection):
        return db.execute(stmt).fetchall() if table_present(db) else []
    if not table_present(db):
        return []
    with db.connect() as c:
        return c.execute(stmt).fetchall()


def rows_before(bind, before: dt.date, *, limit: int = 252, symbol: str = "NIFTY") -> list[dict]:
    """The last `limit` rows dated STRICTLY BEFORE `before`, ascending by date.
    A decision on session D passes before=D: row D (known only after D's 15:30
    close) is never returned.  Empty list when the table does not exist.
    `before` must be a plain datetime.date (TypeError for a datetime).
    `bind` may be an Engine, a Connection or an ORM Session (read inside the
    session's transaction).  Same shape as eventcal.fragility.load_feature_series:
    dicts with "date" plus the feature columns under feature_snapshot's names
    (and source="bhavcopy_eod")."""
    b = _check_before(before)
    t = VolFeatureHistory.__table__
    res = _fetch(bind, select(t).where(t.c.symbol == symbol, t.c.date < b)
                 .order_by(t.c.date.desc()).limit(int(limit)))
    return [dict(r._mapping) for r in res][::-1]


def prior_values(bind, feature: str, before: dt.date, *, window: int = 252,
                 symbol: str = "NIFTY") -> list[tuple[str, float]]:
    """(date, value) of the last `window` NON-NULL observations of `feature`
    dated strictly before `before`, ascending.  The caller applies its own
    minimum (SV: 120 → else UNKNOWN).  Same `before` / `bind` rules as
    rows_before."""
    if feature not in FEATURES and feature != "india_vix":
        raise ValueError(f"unknown vol_feature_history feature {feature!r}")
    b = _check_before(before)
    t = VolFeatureHistory.__table__
    col = t.c[feature]
    res = _fetch(bind, select(t.c.date, col).where(t.c.symbol == symbol, t.c.date < b, col.isnot(None))
                 .order_by(t.c.date.desc()).limit(int(window)))
    return [(d, float(v)) for d, v in res][::-1]


__all__ = ["VolFeatureHistory", "VOL_HISTORY_TABLES", "FEATURES", "TABLE", "SOURCE", "ensure_tables",
           "ensure_vol_history_triggers", "table_present", "compute_day", "backfill", "verify",
           "VerifyReport", "rows_before", "prior_values", "BackfillReport", "select_near_expiry",
           "MIN_DTE_CAL", "MAX_DTE_CAL", "NEAR_EXPIRY_RULE", "METHOD", "holiday_list_note", "Inputs"]
