"""
H1 history ingest: NSE F&O bhavcopy (legacy + UDiFF) and India VIX.

Fixtures in tests/fixtures/history/ are verbatim line subsets of real NSE
files fetched 2026-11-11 (fo01NOV2021bhav, fo01JUL2024bhav and the UDiFF
files for 2024-07-01 and 2026-11-09).  No test touches the network: HTTP is
a fake session keyed by URL and yfinance is a stub.
"""
from __future__ import annotations

import datetime as dt
import io
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.orm import Session

from backend.db.models import BhavcopyFileLog, FoBhavcopyRow, IndiaVixDaily
from backend.history import bhavcopy_nse as bc
from backend.history import store
from backend.history.fetch import HttpFetcher, ingest_range
from backend.history.report import TIER_LABEL, coverage_report, format_report
from backend.history.vix import fetch_vix_yfinance, rows_from_history_frame

FIX = Path(__file__).parent / "fixtures" / "history"
D21 = dt.date(2021, 11, 1)
D24 = dt.date(2024, 7, 1)
D26 = dt.date(2026, 11, 9)
TODAY = dt.date(2026, 11, 11)


def _zip(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, (FIX / name).read_bytes())
    return buf.getvalue()


LEG21 = _zip("fo01NOV2021bhav.csv")
LEG24 = _zip("fo01JUL2024bhav.csv")
UDF24 = _zip("BhavCopy_NSE_FO_0_0_0_20240701_F_0000.csv")
UDF26 = _zip("BhavCopy_NSE_FO_0_0_0_20261109_F_0000.csv")


class _Resp:
    def __init__(self, status: int, content: bytes = b"") -> None:
        self.status_code, self.content = status, content


class FakeHTTP:
    """URL → status / bytes / exception (or a list of them, consumed in order).
    Anything not listed is a 404."""

    def __init__(self, routes: dict) -> None:
        self.routes = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}
        self.calls: list[str] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        assert headers and "Mozilla" in headers["User-Agent"]
        assert headers["Referer"] == "https://www.nseindia.com/"
        r = self.routes.get(url, 404)
        if isinstance(r, list):
            r = r.pop(0) if len(r) > 1 else r[0]
        if isinstance(r, Exception):
            raise r
        if isinstance(r, bytes):
            return _Resp(200, r)
        return _Resp(r)


def _fetcher(routes: dict, **kw) -> tuple[HttpFetcher, FakeHTTP]:
    http = FakeHTTP(routes)
    sleeps: list[float] = []
    f = HttpFetcher(http, spacing_s=kw.pop("spacing_s", 0.0), sleep=sleeps.append, **kw)
    f.sleeps = sleeps
    return f, http


@pytest.fixture
def engine(tmp_path):
    return store.make_engine(tmp_path / "hist.db")


def _rows(engine, **where):
    with Session(engine) as db:
        q = select(FoBhavcopyRow)
        for k, v in where.items():
            q = q.where(getattr(FoBhavcopyRow, k) == v)
        return list(db.execute(q).scalars())


def _log(engine):
    with Session(engine) as db:
        return {(r.trade_date, r.format): r for r in db.execute(select(BhavcopyFileLog)).scalars()}


# ── URLs and format choice ─────────────────────────────────────────────────────

def test_urls_match_nse_archive_patterns():
    assert bc.legacy_url(D21) == ("https://nsearchives.nseindia.com/content/historical/"
                                  "DERIVATIVES/2021/NOV/fo01NOV2021bhav.csv.zip")
    assert bc.udiff_url(D26) == ("https://nsearchives.nseindia.com/content/fo/"
                                 "BhavCopy_NSE_FO_0_0_0_20261109_F_0000.csv.zip")


def test_format_preference_by_date():
    assert bc.formats_for(dt.date(2023, 12, 29)) == ["legacy"]
    assert bc.formats_for(dt.date(2024, 1, 2)) == ["udiff", "legacy"]
    assert bc.formats_for(D24) == ["udiff", "legacy"]
    assert bc.formats_for(dt.date(2024, 8, 1)) == ["udiff"]
    assert bc.formats_for(D26) == ["udiff"]


# ── parsers ───────────────────────────────────────────────────────────────────

def test_parse_legacy_keeps_only_nifty_optidx():
    rows = bc.parse_payload(LEG21, "legacy", expected_date=D21)
    assert len(rows) == 34
    assert {r["symbol"] for r in rows} == {"NIFTY"}
    assert {r["instrument"] for r in rows} == {"OPTIDX"}
    assert {r["opt_type"] for r in rows} == {"CE", "PE"}
    assert {r["expiry"] for r in rows} == {"2021-11-03", "2021-11-18", "2021-11-25"}
    r = next(r for r in rows if r["expiry"] == "2021-11-18" and r["strike"] == 18500 and r["opt_type"] == "CE")
    assert (r["open"], r["high"], r["low"], r["close"], r["settle"]) == (55, 77.5, 42.05, 71.95, 71.95)
    assert r["volume"] == 2287 and r["oi"] == 69900 and r["oi_change"] == 28450
    assert r["traded_value"] == pytest.approx(21219.67e5)      # VAL_INLAKH → rupees
    assert r["underlying_price"] is None and r["prev_close"] is None
    assert r["source_format"] == "legacy" and r["trade_date"] == "2021-11-01"


def test_parse_udiff_maps_ido_and_excludes_other_indices():
    rows = bc.parse_payload(UDF26, "udiff", expected_date=D26)
    assert len(rows) == 16
    assert {r["symbol"] for r in rows} == {"NIFTY"}              # not NIFTYNXT50 / NIFTYFPI
    assert {r["instrument"] for r in rows} == {"OPTIDX"}         # IDO → OPTIDX; IDF dropped
    r = next(r for r in rows if r["expiry"] == "2026-11-23" and r["strike"] == 25000 and r["opt_type"] == "CE")
    assert r["close"] == 331.40 and r["settle"] == 331.40 and r["prev_close"] == 348.40
    assert r["volume"] == 217153 and r["oi"] == 4807920 and r["oi_change"] == -426530
    assert r["underlying_price"] == 25044.65 and r["lot_size"] == 65 and r["n_trades"] == 129900
    assert r["traded_value"] == pytest.approx(357085767194.00)


def test_zero_volume_close_is_kept_but_not_traded():
    rows = bc.parse_payload(UDF26, "udiff", expected_date=D26)
    # Audit example: 23-Nov-2026 21750 CE, volume 0, close == prev close, theoretical settle.
    r = next(r for r in rows if r["expiry"] == "2026-11-23" and r["strike"] == 21750 and r["opt_type"] == "CE")
    assert r["volume"] == 0 and r["traded"] is False
    assert r["close"] == 2172.65 == r["prev_close"] and r["settle"] == 3342.57
    assert sum(not x["traded"] for x in rows) == 2
    assert all(x["traded"] == (x["volume"] > 0) for x in rows)
    leg = bc.parse_payload(LEG21, "legacy", expected_date=D21)
    assert sum(not x["traded"] for x in leg) == 6


def test_both_formats_agree_on_overlap_date():
    leg = {(r["expiry"], r["strike"], r["opt_type"]): r for r in bc.parse_payload(LEG24, "legacy", expected_date=D24)}
    udf = {(r["expiry"], r["strike"], r["opt_type"]): r for r in bc.parse_payload(UDF24, "udiff", expected_date=D24)}
    assert leg.keys() == udf.keys() and len(leg) == 12
    for k in leg:
        for f in ("open", "high", "low", "close", "settle", "volume", "oi", "oi_change"):
            assert leg[k][f] == pytest.approx(udf[k][f]), (k, f)
        # legacy publishes turnover truncated to 0.01 lakh (₹1,000), e.g. 396583.12 lakh vs
        # UDiFF ₹39,658,312,866.25 — so legacy is low by less than ₹1,000
        assert 0.0 <= udf[k]["traded_value"] - leg[k]["traded_value"] < 1000.0


def test_parser_rejects_wrong_date_html_and_bad_header():
    with pytest.raises(bc.BhavcopyFormatError, match="trade date"):
        bc.parse_payload(UDF26, "udiff", expected_date=dt.date(2026, 11, 6))
    with pytest.raises(bc.BhavcopyFormatError, match="HTML"):
        bc.parse_payload(b"<html>blocked</html>", "udiff")
    with pytest.raises(bc.BhavcopyFormatError, match="missing columns"):
        bc.parse_payload(LEG21, "udiff")


# ── ingest: storage, idempotency, overlap ─────────────────────────────────────

def test_ingest_creates_only_history_tables(engine):
    f, _ = _fetcher({bc.legacy_url(D21): LEG21})
    ingest_range(engine, D21, D21, fetcher=f, today=TODAY)
    assert set(inspect(engine).get_table_names()) == {
        "fo_bhavcopy_row", "bhavcopy_file_log", "india_vix_daily"}


def test_ingest_is_idempotent_and_unique(engine):
    f, http = _fetcher({bc.legacy_url(D21): LEG21})
    s1 = ingest_range(engine, D21, D21, fetcher=f, today=TODAY)
    assert (s1.ok, s1.rows_kept) == (1, 34)
    s2 = ingest_range(engine, D21, D21, fetcher=f, today=TODAY)
    assert s2.skipped_done == 1 and len(http.calls) == 1           # not refetched
    s3 = ingest_range(engine, D21, D21, fetcher=f, today=TODAY, force=True)
    assert s3.ok == 1 and len(http.calls) == 2
    assert len(_rows(engine)) == 34                                 # replaced, not doubled
    with engine.begin() as c, pytest.raises(Exception, match="UNIQUE"):
        c.execute(text("""INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike,
            opt_type, traded, source_format, source_file, ingested_at)
            VALUES ('2021-11-01','NIFTY','OPTIDX','2021-11-18',18500,'CE',1,'legacy','x','x')"""))


def test_overlap_date_prefers_udiff_and_stores_once(engine):
    f, http = _fetcher({bc.udiff_url(D24): UDF24, bc.legacy_url(D24): LEG24})
    s = ingest_range(engine, D24, D24, fetcher=f, today=TODAY)
    assert s.ok == 1 and s.formats_used == {"udiff": 1}
    assert http.calls == [bc.udiff_url(D24)]                         # legacy never requested
    rows = _rows(engine, trade_date="2024-07-01")
    assert len(rows) == 12 and {r.source_format for r in rows} == {"udiff"}
    assert {r.source_file for r in rows} == {"BhavCopy_NSE_FO_0_0_0_20240701_F_0000.csv.zip"}
    assert _log(engine)[("2024-07-01", "udiff")].status == "ok"


def test_overlap_falls_back_to_legacy_on_udiff_404(engine):
    f, http = _fetcher({bc.udiff_url(D24): 404, bc.legacy_url(D24): LEG24})
    s = ingest_range(engine, D24, D24, fetcher=f, today=TODAY)
    assert s.ok == 1 and s.formats_used == {"legacy": 1}
    log = _log(engine)
    assert log[("2024-07-01", "udiff")].status == "holiday_or_missing"
    assert log[("2024-07-01", "legacy")].status == "ok"
    assert {r.source_format for r in _rows(engine)} == {"legacy"}


# ── HTTP behaviour ────────────────────────────────────────────────────────────

def test_404_is_logged_as_holiday_or_missing(engine):
    d = dt.date(2021, 11, 4)          # Diwali 2021: no file (fake 404)
    f, _ = _fetcher({})
    s = ingest_range(engine, d, d, fetcher=f, today=TODAY)
    assert (s.ok, s.missing, s.error) == (0, 1, 0)
    r = _log(engine)[("2021-11-04", "legacy")]
    assert r.status == "holiday_or_missing" and r.http_status == 404 and r.rows_kept == 0
    assert _rows(engine) == []


def test_known_holiday_is_logged_without_request(engine):
    d = dt.date(2026, 11, 10)         # in backend/feed/calendar.py
    f, http = _fetcher({})
    s = ingest_range(engine, d, d, fetcher=f, today=TODAY)
    assert s.known_holidays == 1 and s.missing == 1 and http.calls == []
    r = _log(engine)[("2026-11-10", "udiff")]
    assert r.status == "holiday_or_missing" and r.http_status is None


def test_5xx_and_timeouts_retry_with_backoff_then_succeed():
    import requests
    url = bc.legacy_url(D21)
    f, http = _fetcher({url: [503, requests.Timeout("slow"), LEG21]}, retries=3, backoff_s=2.0)
    res = f.get(url)
    assert res.status == 200 and res.attempts == 3 and len(http.calls) == 3
    assert f.sleeps == [2.0, 4.0]


def test_persistent_5xx_is_error_and_retried_next_run(engine):
    url = bc.legacy_url(D21)
    f, http = _fetcher({url: 502}, retries=2, backoff_s=0.0)
    s = ingest_range(engine, D21, D21, fetcher=f, today=TODAY)
    assert s.error == 1 and len(http.calls) == 3
    assert _log(engine)[("2021-11-01", "legacy")].status == "error"
    f2, http2 = _fetcher({url: LEG21})
    s2 = ingest_range(engine, D21, D21, fetcher=f2, today=TODAY)
    assert s2.ok == 1 and len(http2.calls) == 1
    assert _log(engine)[("2021-11-01", "legacy")].status == "ok"


def test_403_is_error_without_retry():
    f, http = _fetcher({bc.legacy_url(D21): 403}, retries=3)
    res = f.get(bc.legacy_url(D21))
    assert res.status == 403 and res.error == "HTTP 403" and len(http.calls) == 1


def test_spacing_between_requests():
    t = [0.0]
    sleeps: list[float] = []
    http = FakeHTTP({})
    f = HttpFetcher(http, spacing_s=1.0, sleep=lambda s: (sleeps.append(s), t.__setitem__(0, t[0] + s)),
                    clock=lambda: t[0])
    f.get("u1"); t[0] += 0.25; f.get("u2"); f.get("u3")
    assert sleeps == pytest.approx([0.75, 1.0])


def test_unparseable_payload_is_error_not_ok(engine):
    f, _ = _fetcher({bc.legacy_url(D21): b"<html>Access denied</html>"})
    s = ingest_range(engine, D21, D21, fetcher=f, today=TODAY)
    assert s.error == 1 and s.ok == 0 and _rows(engine) == []
    assert "parse" in _log(engine)[("2021-11-01", "legacy")].detail


# ── resumability ──────────────────────────────────────────────────────────────

def test_resume_skips_done_dates_and_rechecks_recent_missing(engine):
    start, end = dt.date(2021, 10, 29), dt.date(2021, 11, 2)      # Fri, Mon, Tue (+ weekend)
    f, http = _fetcher({bc.legacy_url(D21): LEG21}, )
    s = ingest_range(engine, start, end, fetcher=f, today=TODAY, limit_days=2)
    assert s.weekdays == 3 and s.stopped_by_limit and len(http.calls) == 2
    assert (s.ok, s.missing) == (1, 1)                              # 29 Oct: fake 404
    s2 = ingest_range(engine, start, end, fetcher=f, today=TODAY)
    assert s2.skipped_done == 2 and http.calls[-1] == bc.legacy_url(dt.date(2021, 11, 2))
    assert len(http.calls) == 3
    # a 404 younger than MISSING_RECHECK_DAYS is asked again (file may be late)
    s3 = ingest_range(engine, start, end, fetcher=f, today=dt.date(2021, 11, 3))
    assert s3.skipped_done == 1 and len(http.calls) == 5


def test_dry_run_makes_no_request_and_no_write(tmp_path):
    db = tmp_path / "dry.db"
    eng = create_engine(f"sqlite:///{db}")
    f, http = _fetcher({})
    s = ingest_range(eng, dt.date(2021, 11, 1), dt.date(2021, 11, 5), fetcher=f, dry_run=True, today=TODAY)
    assert len(s.planned) == 5 and http.calls == []
    assert inspect(eng).get_table_names() == []


def test_archive_dir_reads_local_zip_and_saves_downloads(engine, tmp_path):
    arc = tmp_path / "raw"
    arc.mkdir()
    (arc / "fo01NOV2021bhav.csv.zip").write_bytes(LEG21)
    f, http = _fetcher({bc.udiff_url(D26): UDF26})
    ingest_range(engine, D21, D21, fetcher=f, today=TODAY, archive_dir=arc)
    ingest_range(engine, D26, D26, fetcher=f, today=TODAY, archive_dir=arc)
    assert http.calls == [bc.udiff_url(D26)]
    assert (arc / "BhavCopy_NSE_FO_0_0_0_20261109_F_0000.csv.zip").read_bytes() == UDF26
    assert _log(engine)[("2021-11-01", "legacy")].sha256 == bc.sha256_hex(LEG21)


# ── report ────────────────────────────────────────────────────────────────────

def _ingest_all_fixtures(engine):
    f, _ = _fetcher({bc.legacy_url(D21): LEG21, bc.udiff_url(D24): UDF24, bc.udiff_url(D26): UDF26,
                     bc.legacy_url(D24): LEG24})
    for d in (D21, dt.date(2021, 11, 2), D24, D26, dt.date(2026, 11, 10)):
        ingest_range(engine, d, d, fetcher=f, today=TODAY)


def test_report_counts_on_fixture_data(engine):
    _ingest_all_fixtures(engine)
    rep = coverage_report(engine)
    assert rep["data_tier"] == TIER_LABEL
    y = {e["year"]: e for e in rep["years"]}
    assert set(y) == {2021, 2024, 2026}
    e21 = y[2021]
    assert (e21["sessions"], e21["expiries_listed"], e21["rows"], e21["rows_traded"]) == (1, 3, 34, 28)
    assert e21["avg_strikes_per_expiry"] == pytest.approx(5.7)     # (6 + 5 + 6) / 3
    assert e21["pct_rows_traded"] == pytest.approx(82.35)
    assert e21["v1_sessions"] == 1                                  # 18-Nov-2021 is 17 DTE
    assert e21["file_log"] == {"ok": 1, "holiday_or_missing": 1}    # 2 Nov: fake 404
    assert e21["formats"] == {"legacy": 1}
    assert y[2024]["v1_sessions"] == 1 and y[2024]["formats"] == {"udiff": 1}   # 18-Jul = 17 DTE
    e26 = y[2026]
    assert (e26["rows"], e26["rows_traded"], e26["v1_sessions"]) == (16, 14, 1)  # 23-Nov = 14 DTE
    assert e26["avg_strikes_per_expiry"] == 4.0
    assert rep["totals"]["sessions"] == 3 and rep["totals"]["v1_sessions"] == 3
    assert rep["totals"]["first_session"] == "2021-11-01" and rep["totals"]["last_session"] == "2026-11-09"
    narrow = coverage_report(engine, dte_min=14, dte_max=14)
    assert narrow["totals"]["v1_sessions"] == 1
    assert "TIER_B_DAILY" in format_report(rep)


def test_report_on_db_without_history_tables(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    rep = coverage_report(eng)
    assert rep["years"] == [] and not any(rep["tables_present"].values())
    assert inspect(eng).get_table_names() == []


def test_history_report_cli_is_read_only(engine, tmp_path):
    from scripts.history_report import main
    _ingest_all_fixtures(engine)
    db = engine.url.database
    engine.dispose()
    out: list[str] = []
    assert main(["--db", db], out=out.append) == 0
    assert "TIER_B_DAILY" in out[0] and "2026" in out[0]
    ro = store.make_engine(db, read_only=True)
    with ro.begin() as c, pytest.raises(Exception, match="readonly"):
        c.execute(text("DELETE FROM fo_bhavcopy_row"))
    assert main(["--db", str(tmp_path / "nope.db")], out=out.append) == 2


def test_coverage_api(engine):
    from fastapi.testclient import TestClient
    from backend.db.session import get_db
    from backend.main import app
    _ingest_all_fixtures(engine)

    def override():
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    try:
        r = TestClient(app).get("/api/history/coverage")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert r.status_code == 200
    body = r.json()
    assert body["data_tier"] == "TIER_B_DAILY (NSE bhavcopy, EOD only — not execution-grade)"
    assert body["totals"]["v1_sessions"] == 3 and len(body["years"]) == 3


# ── India VIX ─────────────────────────────────────────────────────────────────

def _vix_frame():
    idx = pd.DatetimeIndex(["2021-11-01", "2021-11-02", "2021-11-03", "2021-11-06", "2021-11-08"],
                           tz="Asia/Kolkata")
    return pd.DataFrame({
        "Open":  [16.10, 16.40, float("nan"), 15.0, 15.90],
        "High":  [16.90, 16.80, 17.00, 15.5, 16.50],
        "Low":   [15.80, 15.70, 16.00, 14.9, 16.60],     # 8 Nov: low > open → inconsistent
        "Close": [16.50, 16.00, 16.20, 15.2, 16.10],
        "Volume": [0, 0, 0, 0, 0],
    }, index=idx)


class _YF:
    def __init__(self, frame):
        self.frame, self.calls = frame, []

    def Ticker(self, sym):  # noqa: N802
        outer = self

        class T:
            def history(self, **kw):
                outer.calls.append((sym, kw))
                return outer.frame
        return T()


def test_vix_rows_are_cleaned_not_repaired():
    rows, dropped = rows_from_history_frame(_vix_frame(), dt.date(2021, 11, 1), dt.date(2021, 11, 8),
                                            now_ist=dt.datetime(2026, 11, 11, 18, 0))
    assert [r["date"] for r in rows] == ["2021-11-01", "2021-11-02"]
    assert dropped == 3                                  # NaN open, Saturday, bad low
    assert rows[0] == {"date": "2021-11-01", "open": 16.1, "high": 16.9, "low": 15.8,
                       "close": 16.5, "prev_close": None}


def test_vix_cli_stores_with_source_label(tmp_path):
    from scripts.ingest_history import main
    yf = _YF(_vix_frame())
    db = tmp_path / "vix.db"
    out: list[str] = []
    rc = main(["--db", str(db), "--from", "2021-11-01", "--to", "2021-11-08", "--vix-only"],
              yf_module=yf, today=TODAY, out=out.append)
    assert rc == 0 and yf.calls[0][0] == "^INDIAVIX"
    assert yf.calls[0][1]["end"] == "2021-11-09"         # yfinance end is exclusive
    eng = store.make_engine(db)
    with Session(eng) as s:
        rows = list(s.execute(select(IndiaVixDaily).order_by(IndiaVixDaily.date)).scalars())
    assert [(r.date, r.close, r.source) for r in rows] == [
        ("2021-11-01", 16.5, "yfinance"), ("2021-11-02", 16.0, "yfinance")]
    # rerun upserts, no duplicates
    main(["--db", str(db), "--from", "2021-11-01", "--to", "2021-11-08", "--vix-only"],
         yf_module=yf, today=TODAY, out=out.append)
    with Session(eng) as s:
        assert s.execute(select(func.count()).select_from(IndiaVixDaily)).scalar() == 2


def test_vix_fetch_passes_dates_to_stub():
    yf = _YF(_vix_frame())
    rows, _ = fetch_vix_yfinance(dt.date(2021, 11, 2), dt.date(2021, 11, 2), yf_module=yf,
                                 now_ist=dt.datetime(2026, 11, 11, 18, 0))
    assert [r["date"] for r in rows] == ["2021-11-02"]


# ── CLI end-to-end with fakes ─────────────────────────────────────────────────

def test_ingest_cli_summary(tmp_path):
    from scripts.ingest_history import main
    f, _ = _fetcher({bc.legacy_url(D21): LEG21})
    out: list[str] = []
    rc = main(["--db", str(tmp_path / "cli.db"), "--from", "2021-11-01", "--to", "2021-11-02"],
              fetcher=f, today=TODAY, out=out.append)
    text_out = "\n".join(out)
    assert rc == 0
    assert "days ok                 1" in text_out
    assert "days holiday/missing    1" in text_out
    assert "rows kept               34" in text_out


def test_ingest_cli_dry_run_on_missing_db(tmp_path):
    from scripts.ingest_history import main
    db = tmp_path / "absent.db"
    out: list[str] = []
    assert main(["--db", str(db), "--from", "2021-11-01", "--to", "2021-11-05", "--dry-run"],
                today=TODAY, out=out.append) == 0
    assert not db.exists() and "would fetch             5 dates" in "\n".join(out)
