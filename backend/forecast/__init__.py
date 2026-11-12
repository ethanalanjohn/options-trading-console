"""
backend/forecast — gate-input models for IRON_CONDOR_V1 (step S4).

  rv.py        realised-volatility POINT forecasts (EWMA, HAR-RV) on daily
               bars, fitted only on data strictly before the decision date,
               plus the out-of-sample evaluation (MAE / RMSE / QLIKE by year)
  bars.py      15-minute underlying bars from live snapshot spot samples and
               ADX(14) on them, with an explicit gap / warm-up rule
  registry.py  the forecast-model registry (model_id, version, trained_until,
               calibration metrics, status) and the stress-transition /
               touch-probability / expected-value interfaces, which return
               "unavailable" with a specific reason until S7 builds them

Nothing here prices an option as a fill or places an order.
"""
