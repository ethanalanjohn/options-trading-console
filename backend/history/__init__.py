"""
backend/history — historical data ingest (H1).

  bhavcopy_nse.py  parse NSE F&O bhavcopy files (legacy CSV and UDiFF)
  fetch.py         polite, resumable downloader + day-by-day ingest
  store.py         engine helpers, table creation, row writers
  vix.py           India VIX daily history (yfinance ^INDIAVIX)
  report.py        read-only coverage report (CLI and /api/history/coverage)

Everything here writes only to the H1 tables (fo_bhavcopy_row,
bhavcopy_file_log, india_vix_daily).  Data tier: TIER_B_DAILY — exact
contracts, end-of-day only, not execution-grade.
"""
