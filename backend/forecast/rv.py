"""
forecast/rv.py — realised-volatility POINT forecasts for the IV-premium gate (step S4).

Two baseline forecasters on daily NIFTY bars (daily_ohlc):

  EWMA    σ²_t = λ σ²_{t−1} + (1 − λ) v_{t−1}   (RiskMetrics recursion; λ from the
          rules toml `[forecasters.RV_EWMA].lambda_`).  The h-session forecast is
          flat: h × σ²_D.
  HAR-RV  Corsi (2009), DIRECT h-step:  mean(r²_{t+1..t+h}) = b0 + b_d v_t
          + b_w mean(v_{t−4..t}) + b_m mean(v_{t−21..t}), fitted by OLS on every
          origin whose WHOLE target window lies before the decision date.
          Window: expanding (default) or rolling (`rolling_obs` rows).

Daily variance measure v_t (`rv_measure`):
  "c2c"    r_t² = ln(C_t / C_{t−1})²
  "on_rs"  ln(O_t / C_{t−1})² + Rogers–Satchell_t — the per-day overnight and
           intraday building blocks of the Yang–Zhang estimator (quant/realized.py;
           YZ itself is a window estimator, so its k-weighting has no per-day form).
The forecast TARGET is always close-to-close: Σ r² over the horizon sessions.

NO LOOK-AHEAD (the invariant the tests pin): a forecast for decision date D
(10:00 IST) uses only bars with date < D.  The last input is the D−1 close;
the HAR training set contains only origins t with t + h ≤ index(D−1), so no
training target touches D or later.  Changing any bar dated ≥ D cannot change
the forecast.

Holding horizon (decision → planned time exit, 15:00 on the last session
before expiry): h = number of sessions in [D, E] where E is the time-exit
session.  The realised target Σ_{s=D..E} r_s² spans C_{D−1} → C_E, i.e. it
includes D's pre-10:00 move and E's last 30 minutes: an approximation of
10:00 D → 15:00 E on daily data, documented here and on every result.

Annualisation: × 252 per session (trading days), matching the IV clock
`trading_weighted_252` of pricing.py up to its weekend weight.

This is a POINT forecast, not a probability.  It may authorise the IV-premium
gate only once its out-of-sample evaluation exists (forecast/registry.py,
rules/gate_inputs.py); its model reference (model_id@vN#config-hash) is
recorded on every evaluation.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable, Optional, Sequence

import numpy as np

HORIZON_NOTE = ("target = Σ close-to-close r² over sessions D..E (C_{D−1}→C_E), approximating "
                "10:00 D → 15:00 E on daily bars")


@dataclass(frozen=True)
class DailyBar:
    date: dt.date
    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]


def config_hash(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ── daily variance series ─────────────────────────────────────────────────────

def _pos(*xs) -> bool:
    return all(x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in xs)


def clean_bars(bars: Iterable[DailyBar]) -> list[DailyBar]:
    """Sorted, de-duplicated bars with a positive close (rows without a close are dropped)."""
    by = {}
    for b in bars:
        if _pos(b.close):
            by[b.date] = b
    return [by[d] for d in sorted(by)]


def daily_series(bars: Sequence[DailyBar], measure: str) -> tuple[list[dt.date], np.ndarray, np.ndarray]:
    """(dates, v, r2) for bars[1:]: v_t = the `measure` variance of day t, r2_t =
    squared close-to-close log return (the target).  Day t uses bar t and the
    PREVIOUS ROW's close; a missing session in daily_ohlc makes that return span
    two sessions (callers report gaps)."""
    if measure not in ("c2c", "on_rs"):
        raise ValueError(f"unknown rv_measure {measure!r}")
    dates, v, r2 = [], [], []
    for prev, b in zip(bars, bars[1:]):
        rc = math.log(b.close / prev.close)
        if measure == "c2c":
            vt = rc * rc
        else:
            if not _pos(b.open, b.high, b.low):
                vt = rc * rc                       # documented fallback for a bar without OHLC
            else:
                on = math.log(b.open / prev.close)
                rs = (math.log(b.high / b.close) * math.log(b.high / b.open)
                      + math.log(b.low / b.close) * math.log(b.low / b.open))
                vt = on * on + max(rs, 0.0)
        dates.append(b.date)
        v.append(vt)
        r2.append(rc * rc)
    return dates, np.asarray(v, float), np.asarray(r2, float)


# ── forecast result ───────────────────────────────────────────────────────────

@dataclass
class RVForecast:
    model_id: str
    version: int
    config_hash: str
    decision_date: dt.date
    horizon_sessions: int
    available: bool
    reason: str
    vol_ann: Optional[float] = None          # decimal annualised vol over the horizon
    var_daily: Optional[float] = None        # forecast mean daily variance
    trained_until: Optional[dt.date] = None  # last bar date used (always < decision_date)
    n_train: int = 0
    fit_window: str = ""
    params: dict = field(default_factory=dict)
    note: str = HORIZON_NOTE

    @property
    def model_ref(self) -> str:
        return f"{self.model_id}@v{self.version}#{self.config_hash[:12]}"

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("decision_date", "trained_until"):
            if d[k] is not None:
                d[k] = d[k].isoformat()
        d["model_ref"] = self.model_ref
        return d


def _history(bars: Sequence[DailyBar], decision_date: dt.date) -> list[DailyBar]:
    """STRICTLY before the decision date — the no-look-ahead cut."""
    return [b for b in clean_bars(bars) if b.date < decision_date]


class EWMAForecaster:
    kind = "RV_EWMA"

    def __init__(self, cfg: dict):
        self.cfg = dict(cfg)
        self.lam = float(cfg["lambda_"])
        if not (0.0 < self.lam < 1.0):
            raise ValueError(f"EWMA lambda must be in (0, 1), got {self.lam}")
        self.measure = cfg.get("rv_measure", "c2c")
        self.init_obs = int(cfg.get("init_obs", 20))
        self.min_history = int(cfg.get("min_history", 60))
        self.ann = float(cfg.get("annualize", 252))
        self.model_id, self.version = cfg["model_id"], int(cfg["version"])
        self.hash = config_hash(self.cfg)

    def _result(self, d, h, ok, reason, **kw) -> RVForecast:
        return RVForecast(self.model_id, self.version, self.hash, d, h, ok, reason,
                          fit_window="recursive (all history before the decision date)", **kw)

    def forecast_from_series(self, dates, v, decision_date: dt.date, h: int) -> RVForecast:
        n = len(v)
        if n < max(self.min_history, self.init_obs + 1):
            return self._result(decision_date, h, False,
                                f"insufficient history: {n} daily returns before {decision_date} "
                                f"(need {max(self.min_history, self.init_obs + 1)})", n_train=n)
        s2 = float(np.mean(v[: self.init_obs]))
        for x in v[self.init_obs:]:
            s2 = self.lam * s2 + (1.0 - self.lam) * float(x)
        return self._result(decision_date, h, True, "ok", vol_ann=math.sqrt(self.ann * s2), var_daily=s2,
                            trained_until=dates[-1], n_train=n, params={"lambda": self.lam, "sigma2_last": s2})

    def forecast(self, bars: Sequence[DailyBar], decision_date: dt.date, h: int) -> RVForecast:
        hist = _history(bars, decision_date)
        dates, v, _ = daily_series(hist, self.measure)
        return self.forecast_from_series(dates, v, decision_date, h)


class HARForecaster:
    kind = "RV_HAR"

    def __init__(self, cfg: dict):
        self.cfg = dict(cfg)
        self.measure = cfg.get("rv_measure", "c2c")
        self.lags = tuple(int(x) for x in cfg.get("lags", (1, 5, 22)))
        if self.lags[0] != 1 or list(self.lags) != sorted(self.lags):
            raise ValueError(f"HAR lags must start at 1 and increase, got {self.lags}")
        self.window = cfg.get("window", "expanding")
        if self.window not in ("expanding", "rolling"):
            raise ValueError(f"HAR window must be expanding or rolling, got {self.window!r}")
        self.rolling_obs = int(cfg.get("rolling_obs", 500))
        self.min_train = int(cfg.get("min_train_obs", 250))
        self.ann = float(cfg.get("annualize", 252))
        self.model_id, self.version = cfg["model_id"], int(cfg["version"])
        self.hash = config_hash(self.cfg)

    def _features(self, v: np.ndarray) -> np.ndarray:
        """Row i = [1, mean(v[i-l+1..i]) for l in lags]; NaN until the longest lag fills."""
        n = len(v)
        X = np.full((n, 1 + len(self.lags)), np.nan)
        X[:, 0] = 1.0
        cs = np.concatenate([[0.0], np.cumsum(v)])
        for j, L in enumerate(self.lags):
            if n >= L:
                X[L - 1:, 1 + j] = (cs[L:] - cs[:n + 1 - L]) / L    # row i: mean(v[i-L+1..i])
        return X

    def forecast_from_series(self, dates, v, r2, decision_date: dt.date, h: int) -> RVForecast:
        wdesc = (f"{self.window}" + (f" ({self.rolling_obs} rows)" if self.window == "rolling" else "")
                 + "; origins t with target t+1..t+h before the decision date")
        res = lambda ok, reason, **kw: RVForecast(self.model_id, self.version, self.hash, decision_date, h,  # noqa: E731
                                                  ok, reason, fit_window=wdesc, **kw)
        n = len(v)
        if h < 1:
            return res(False, f"horizon {h} < 1 session")
        L = self.lags[-1]
        if n < L:
            return res(False, f"insufficient history: {n} daily returns before {decision_date}", n_train=0)
        X = self._features(v)
        # origin i is trainable iff its whole target window i+1..i+h is inside the history (< D)
        last_origin = n - 1 - h
        idx = np.arange(L - 1, last_origin + 1)
        if self.window == "rolling":
            idx = idx[-self.rolling_obs:]
        if len(idx) < self.min_train:
            return res(False, f"insufficient training rows: {len(idx)} origins with a complete {h}-session "
                              f"target before {decision_date} (need {self.min_train})", n_train=int(len(idx)))
        cs = np.concatenate([[0.0], np.cumsum(r2)])
        y = np.array([(cs[i + 1 + h] - cs[i + 1]) / h for i in idx])
        beta, *_ = np.linalg.lstsq(X[idx], y, rcond=None)
        x_now = X[n - 1]
        var = float(x_now @ beta)
        params = {"beta": [float(b) for b in beta], "lags": list(self.lags),
                  "train_first_origin": dates[int(idx[0])].isoformat(),
                  "train_last_origin": dates[int(idx[-1])].isoformat(),
                  "train_last_target_date": dates[int(idx[-1]) + h].isoformat()}
        if not (var > 0) or not math.isfinite(var):
            return res(False, f"HAR forecast variance {var:.3e} is not positive", n_train=int(len(idx)),
                       trained_until=dates[-1], params=params)
        return res(True, "ok", vol_ann=math.sqrt(self.ann * var), var_daily=var, trained_until=dates[-1],
                   n_train=int(len(idx)), params=params)

    def forecast(self, bars: Sequence[DailyBar], decision_date: dt.date, h: int) -> RVForecast:
        hist = _history(bars, decision_date)
        dates, v, r2 = daily_series(hist, self.measure)
        return self.forecast_from_series(dates, v, r2, decision_date, h)


def make_forecaster(kind: str, cfg: dict):
    if kind == "RV_EWMA":
        return EWMAForecaster(cfg)
    if kind == "RV_HAR":
        return HARForecaster(cfg)
    raise ValueError(f"unknown forecaster {kind!r}")


def forecasters_from_rules_toml() -> dict:
    from backend.rules.registry import load_model_config
    f = load_model_config()["forecasters"]
    return {k: make_forecaster(k, f[k]) for k in ("RV_EWMA", "RV_HAR")}


# ── data access ───────────────────────────────────────────────────────────────

def load_daily_bars(bind, symbol: str = "NIFTY") -> list[DailyBar]:
    from sqlalchemy import text
    with bind.connect() as c:
        rows = c.execute(text("SELECT date, open, high, low, close FROM daily_ohlc WHERE symbol = :s ORDER BY date"),
                         {"s": symbol}).fetchall()
    return clean_bars(DailyBar(dt.date.fromisoformat(d), o, h, l, cl) for d, o, h, l, cl in rows)


# ── out-of-sample evaluation ──────────────────────────────────────────────────

def qlike(real_var: float, fc_var: float) -> float:
    """Patton (2011) QLIKE on variances: r/f − ln(r/f) − 1 (0 at a perfect forecast)."""
    q = real_var / fc_var
    return q - math.log(q) - 1.0


def _metrics(rows: list[dict], key: str) -> dict:
    ok = [r for r in rows if r.get(key) is not None]
    if not ok:
        return {"n": 0}
    e = np.array([r[key] - r["realised_vol_ann"] for r in ok]) * 100.0
    ql = [qlike(r["realised_var_ann"], r[key] ** 2) for r in ok if r["realised_var_ann"] > 0]
    return {"n": len(ok), "mae_volpts": float(np.mean(np.abs(e))), "rmse_volpts": float(np.sqrt(np.mean(e * e))),
            "bias_volpts": float(np.mean(e)), "qlike": float(np.mean(ql)) if ql else None}


def evaluate_oos(bars: Sequence[DailyBar], forecasters: dict, *, horizon_for: Callable[[dt.date], Optional[int]],
                 horizon_label: str, decision_dates: Optional[Sequence[dt.date]] = None,
                 benchmark_window: int = 20) -> dict:
    """Expanding out-of-sample evaluation.  For every decision date D (the
    daily_ohlc dates unless given) with horizon h = horizon_for(D), each
    forecaster forecasts from bars < D, and the realised target is the
    annualised close-to-close vol over sessions D..D+h−1 of the bar list.
    A trailing `benchmark_window`-session close-to-close RV (bars < D) is
    reported as a naive benchmark.  Returns per-year and overall metrics plus
    the per-forecast rows."""
    bars = clean_bars(bars)
    dates_all, _, r2_all = daily_series(bars, "c2c")
    pos = {d: i for i, d in enumerate(dates_all)}
    series = {k: daily_series(bars, f.measure) for k, f in forecasters.items()}
    rows: list[dict] = []
    skipped = {"no_horizon": 0, "target_beyond_data": 0}
    for D in (decision_dates or dates_all):
        h = horizon_for(D)
        if h is None or h < 1:
            skipped["no_horizon"] += 1
            continue
        if D not in pos or pos[D] + h > len(dates_all):
            skipped["target_beyond_data"] += 1
            continue
        i0 = pos[D]                                   # return of session D is index i0
        real_var_daily = float(np.mean(r2_all[i0:i0 + h]))
        row = {"decision_date": D.isoformat(), "year": D.year, "h": h,
               "target_end": dates_all[i0 + h - 1].isoformat(),
               "realised_var_ann": 252.0 * real_var_daily, "realised_vol_ann": math.sqrt(252.0 * real_var_daily)}
        for k, f in forecasters.items():
            ds, v, r2 = series[k]
            cut = i0                                   # series index of D == i0 (both start at bars[1])
            if isinstance(f, HARForecaster):
                fc = f.forecast_from_series(ds[:cut], v[:cut], r2[:cut], D, h)
            else:
                fc = f.forecast_from_series(ds[:cut], v[:cut], D, h)
            assert fc.trained_until is None or fc.trained_until < D
            row[k] = fc.vol_ann if fc.available else None
        if i0 >= benchmark_window:
            row["BENCH_TRAILING_RV%d" % benchmark_window] = math.sqrt(252.0 * float(np.mean(r2_all[i0 - benchmark_window:i0])))
        rows.append(row)
    keys = list(forecasters) + ["BENCH_TRAILING_RV%d" % benchmark_window]
    years = sorted({r["year"] for r in rows})
    by_year = {y: {k: _metrics([r for r in rows if r["year"] == y], k) for k in keys} for y in years}
    # common sample: rows where every forecaster produced a value (fair comparison)
    common = [r for r in rows if all(r.get(k) is not None for k in keys)]
    return {"horizon": horizon_label, "n_rows": len(rows), "skipped": skipped,
            "by_year": by_year, "overall": {k: _metrics(rows, k) for k in keys},
            "overall_common_sample": {k: _metrics(common, k) for k in keys}, "n_common": len(common),
            "models": {k: {"model_ref": f"{f.model_id}@v{f.version}#{f.hash[:12]}", "config": f.cfg}
                       for k, f in forecasters.items()},
            "target_note": HORIZON_NOTE, "rows": rows}


__all__ = ["DailyBar", "RVForecast", "EWMAForecaster", "HARForecaster", "make_forecaster",
           "forecasters_from_rules_toml", "load_daily_bars", "daily_series", "evaluate_oos", "qlike",
           "config_hash", "HORIZON_NOTE"]
