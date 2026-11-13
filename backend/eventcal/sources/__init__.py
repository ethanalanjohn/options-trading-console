"""eventcal/sources — one fetcher module per register entry (EVENT_SOURCE_REGISTER.md).

Stage 2 ships base.py (the Fetcher protocol + run driver) and manual.py (the
manual-entry writer); the per-agency parsers (bea.py, bls.py, fomc.py, mospi.py,
rbi.py, ecb.py, boe.py, boj.py) build on base.Fetcher.
"""
