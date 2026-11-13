"""
eventcal/sources/mospi.py — MoSPI Advance Release Calendar PDF
(EVENT_SOURCE_REGISTER.md source #4).

Document shape (Sept-2026 revision, verified 2026-11-13): an 8-page
"Microsoft: Print To PDF" table, one row per scheduled release across the
financial year (April..March), with CID-subset fonts (CIDFont+F1..F6) encoded
Identity-H.  Plain string extraction yields garbage: the text must be decoded
through each font's ToUnicode CMap.  pypdf is NOT in requirements.txt, so the
decoding below is stdlib-only (re + zlib), scoped to exactly what this
document family uses: FlateDecode content streams, `/Fn size Tf` font selects,
`.. Tm` text matrices and `[<hex>..] TJ` / `<hex> Tj` shows of 2-byte CIDs.

Of the calendar's releases, the NIFTY-relevant taxonomy types (scoring doc §2)
are ingested: IN_CPI (B 0.35), IN_GDP (0.20, quarterlies + advance/revised
estimates), IN_IIP (0.08).  PLFS / ASUSE / ISP / Flash-Report / SDG rows carry
no taxonomy type and are not events.

Status: the ARC's own footer says "Dates indicated may change in case of
exigencies" and the register documents 1-2 day slippage (Sep CPI scheduled
12th, released 14th) ⇒ **PROVISIONAL always**, CONFIRMED only on the PIB
release-day confirmation (register #4 failure handling) — the one register
source whose schedule-page dates do NOT enter as CONFIRMED.

Times: CPI/IIP/GDP release at 16:00 IST (register note: since Nov 2024) ⇒
post-close, next-session impact; 16:00 IST = 10:30 UTC.

The PDF's filename carries a churning timestamp prefix, so fetch() first runs
a discovery step against the MoSPI listing page (the homepage is a JS SPA that
renders empty to simple fetchers, but the uploaded PDF and the listing
markup download fine) and falls back to the last-verified URL.  parse() is
pure and works offline from bytes.

Parse failure — wrong document, undecodable fonts, a mangled table, too few
CPI/IIP/GDP rows — raises ParseError, never an empty success (register general
rules / Stage-2 acceptance f).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
import urllib.request
import zlib
from typing import Optional

from ..normalize import NormalizedEvent, normalize_event
from .base import BaseFetcher, FetchResult, ParseError, tls_context

SOURCE_ID = "MOSPI_ARC"
# Last-verified document URL (register, 2026-11-13).  The numeric prefix churns
# per revision — production re-discovers via the listing page, never hardcodes.
PDF_URL = ("https://www.mospi.gov.in/uploads/documents/releaseCalender/"
           "1791356248513-ARC_2026_27_Sept_2026.pdf")
LISTING_URL = "https://www.mospi.gov.in/advance-release-calender"
ORIGIN_TZ = "Asia/Kolkata"
RELEASE_LOCAL = dt.time(16, 0)          # CPI/IIP/GDP release 16:00 IST (since Nov 2024)

KNOWN_AT_BASIS = ("MoSPI Advance Release Calendar (tier-1 PDF; dates 'subject to change', "
                  "observed 1-2 day slippage) — PROVISIONAL until the PIB release-day confirmation")

_TITLE_RE = re.compile(r"ADVANCE RELEASE CALENDAR\s*\((\d{4})-(\d{2})\)")

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_WORD = (r"(January|February|March|April|May|June|July|August|September|Sept|"
               r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)")
# "12 | Nov", "6  | Sep  | 12 |  Sep", "25 |  Oct Flash..." — day first, then month
_DAY_MONTH = re.compile(rf"(?<!\d)(\d{{1,2}})(?!\d)\s*(?:st|nd|rd|th)?\s*[|.\s]*{_MONTH_WORD}\b")
# "April  | 12" — month cell rendered before the day cell (page-1 layout quirk)
_MONTH_DAY = re.compile(rf"\b{_MONTH_WORD}\b\s*[|\s]*(?<!\d)(\d{{1,2}})(?!\d)")
_DAY_ONLY = re.compile(r"^\s*(\d{1,2})(?!\d)\.?\s+\S")
_SERIAL_YEAR = re.compile(r"^\s*\d{1,2}\.?\s+\d{4}\b")        # "1  2026  April …" serial+year echo
_RELEASED_ON = re.compile(r"(?:Released|Launched)\s+on\b.*$", re.I)

_MIN_CPI, _MIN_IIP, _MIN_GDP = 10, 8, 3     # row-count sanity (register failure handling)


def _month_no(word: str) -> int:
    return _MONTHS[word[:3].lower()]


# ── minimal stdlib PDF text extraction (positioned, CMap-decoded) ─────────────

def _objects(raw: bytes) -> dict[int, bytes]:
    objs = {int(m.group(1)): m.group(2)
            for m in re.finditer(rb"(?s)(\d+)\s+0\s+obj(.*?)endobj", raw)}
    if not objs:
        raise ParseError(f"{SOURCE_ID}: no PDF objects found — not a parseable PDF")
    return objs


def _stream(objs: dict[int, bytes], n: int) -> bytes:
    body = objs.get(n)
    if body is None or b"stream" not in body:
        raise ParseError(f"{SOURCE_ID}: PDF object {n} has no stream")
    head, _, rest = body.partition(b"stream")
    data = rest.lstrip(b"\r\n")
    end = data.rfind(b"endstream")
    if end >= 0:
        data = data[:end]
    if b"/FlateDecode" in head:
        try:
            data = zlib.decompress(data)
        except zlib.error as exc:
            raise ParseError(f"{SOURCE_ID}: FlateDecode failed on object {n}: {exc}") from exc
    return data


def _cmap(objs: dict[int, bytes], n: int) -> dict[int, str]:
    """ToUnicode CMap stream → {CID: text} (bfchar + simple bfrange)."""
    raw = _stream(objs, n).decode("latin-1", errors="replace")
    out: dict[int, str] = {}
    for block in re.findall(r"(?s)beginbfchar(.*?)endbfchar", raw):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            pad = dst.rjust((len(dst) + 3) // 4 * 4, "0")
            out[int(src, 16)] = bytes.fromhex(pad).decode("utf-16-be", errors="replace")
    for block in re.findall(r"(?s)beginbfrange(.*?)endbfrange", raw):
        for lo, hi, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            lo_i, hi_i, d0 = int(lo, 16), int(hi, 16), int(dst, 16)
            for i in range(lo_i, min(hi_i, lo_i + 0xFFFF) + 1):
                out[i] = chr(d0 + i - lo_i)
    return out


def _page_objects(objs: dict[int, bytes]) -> list[bytes]:
    """Page dicts in document order (via the /Pages tree, falling back to
    object-number order)."""
    heads = {n: body.split(b"stream", 1)[0] for n, body in objs.items()}
    pages = {n for n, h in heads.items() if b"/Type /Page" in h and b"/Type /Pages" not in h}
    if not pages:
        raise ParseError(f"{SOURCE_ID}: no /Page objects — not a parseable PDF")
    kids: list[int] = []
    for n, h in heads.items():
        if b"/Type /Pages" in h:
            m = re.search(rb"(?s)/Kids\s*\[(.*?)\]", h)
            if m:
                kids = [int(x) for x in re.findall(rb"(\d+)\s+0\s+R", m.group(1))]
            break
    order = [k for k in kids if k in pages] or sorted(pages)
    return [objs[n] for n in order]


def _fonts_of(objs: dict[int, bytes], page_head: bytes) -> dict[str, dict[int, str]]:
    m = re.search(rb"/Resources\s+(\d+)\s+0\s+R", page_head)
    res = objs[int(m.group(1))] if m else page_head
    fonts: dict[str, dict[int, str]] = {}
    for fname, fobj in re.findall(rb"/(F\d+)\s+(\d+)\s+0\s+R", res):
        tu = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", objs[int(fobj)])
        fonts[fname.decode()] = _cmap(objs, int(tu.group(1))) if tu else {}
    return fonts


_TOKEN = re.compile(
    r"/(F\d+)\s+[\d.]+\s+Tf"
    r"|([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+Tm"
    r"|\[(.*?)\]\s*TJ"
    r"|<([0-9A-Fa-f]+)>\s*Tj", re.S)
_HEX = re.compile(r"<([0-9A-Fa-f]+)>")


def _page_lines(raw: bytes) -> list[str]:
    """Decoded text of every page, grouped into reading-order lines."""
    if not raw.startswith(b"%PDF"):
        raise ParseError(f"{SOURCE_ID}: content is not a PDF (no %PDF header)")
    objs = _objects(raw)
    lines: list[str] = []
    saw_text = False
    for page in _page_objects(objs):
        head = page.split(b"stream", 1)[0]
        fonts = _fonts_of(objs, head)
        m = re.search(rb"(?s)/Contents\s*\[(.*?)\]", head)
        refs = ([int(x) for x in re.findall(rb"(\d+)\s+0\s+R", m.group(1))] if m
                else [int(g) for g in re.findall(rb"/Contents\s+(\d+)\s+0\s+R", head)])
        content = b"\n".join(_stream(objs, r) for r in refs).decode("latin-1", errors="replace")
        cmap: Optional[dict[int, str]] = None
        x = y = 0.0
        items: list[tuple[float, float, str]] = []
        for tok in _TOKEN.finditer(content):
            if tok.group(1):
                cmap = fonts.get(tok.group(1), {})
            elif tok.group(2) is not None:
                x, y = float(tok.group(6)), float(tok.group(7))
            else:
                hexes = _HEX.findall(tok.group(8) if tok.group(8) is not None
                                     else f"<{tok.group(9)}>")
                s = "".join((cmap or {}).get(int(h[i:i + 4], 16), "")
                            for h in hexes for i in range(0, len(h) - 3, 4))
                # drop superscript ordinal artifacts ("th"/"st"…) and bullet
                # glyphs: they sit a few points off their row's baseline and
                # would otherwise bridge adjacent rows when clustering
                if s.strip() and s.strip(" |") not in ("th", "st", "nd", "rd", "o"):
                    items.append((y, x, s))
                    saw_text = True
        # cluster into lines by y (tolerance 2pt), left-to-right within a line
        items.sort(key=lambda t: t[0])
        groups: list[list[tuple[float, float, str]]] = []
        for it in items:
            if groups and abs(it[0] - groups[-1][0][0]) <= 2.0:
                groups[-1].append(it)
            else:
                groups.append([it])
        for g in groups:
            g.sort(key=lambda t: t[1])
            lines.append(" ".join(s for _, _, s in g))
    if not saw_text:
        raise ParseError(f"{SOURCE_ID}: no decodable text (ToUnicode CMaps missing/changed)")
    return lines


# ── table semantics: rows → taxonomy events ───────────────────────────────────

_GDP_PARTS = (("Second Advance Estimates", "SAE", "Second Advance Estimates of GDP"),
              ("First Advance Estimates", "FAE", "First Advance Estimates of GDP"),
              ("Provisional Estimates", "PE", "Provisional Estimates of GDP"),
              ("First Revised Estimates", "FRE", "First Revised Estimates of GDP"))


def _classify(text: str) -> Optional[str]:
    if "Consumer Price Index" in text or "(CPI)" in text:
        return "IN_CPI"
    if "Index of Industrial" in text or "(IIP)" in text:
        return "IN_IIP"
    if "GDP" in text and "Estimates of" in text:
        return "IN_GDP"
    return None


def _gdp_label_title(text: str, fy_label: str) -> tuple[str, str]:
    parts: list[tuple[str, str]] = []
    for marker, key, human in _GDP_PARTS:
        if marker in text:
            parts.append((key, human))
    for qn in sorted(set(re.findall(r"\bQ([1-4])\b", text))):
        parts.append((f"Q{qn}", f"Quarterly Estimates of GDP (Q{qn})"))
    if not parts:
        raise ParseError(f"{SOURCE_ID}: GDP row without a recognisable estimate label: {text[:120]!r}")
    label = parts[0][0]
    title = ", ".join(h for _, h in parts) + f" — MoSPI, FY {fy_label}"
    return label, title


def _is_row_start(line: str) -> bool:
    return bool(_DAY_MONTH.search(line) or _MONTH_DAY.search(line) or _DAY_ONLY.match(line))


class MospiArcFetcher(BaseFetcher):
    """MoSPI Advance Release Calendar PDF → IN_CPI / IN_IIP / IN_GDP events."""
    source_id = SOURCE_ID
    url = PDF_URL
    listing_url = LISTING_URL
    cadence = "quarterly"              # register: quarterly re-discovery + monthly existence check
    identified_ua = False              # GoI open-data norms; generic UA

    # ── pure, offline parse ───────────────────────────────────────────────────
    def parse(self, raw: bytes, source_url: str = PDF_URL) -> tuple[NormalizedEvent, ...]:
        lines = _page_lines(raw)
        all_text = "\n".join(lines)
        t = _TITLE_RE.search(all_text)
        if not t:
            raise ParseError(f"{SOURCE_ID}: 'ADVANCE RELEASE CALENDAR (YYYY-YY)' title not found "
                             "— wrong document or layout changed")
        fy_start = int(t.group(1))
        fy_label = f"{t.group(1)}-{t.group(2)}"

        found: dict[str, NormalizedEvent] = {}
        counts = {"IN_CPI": 0, "IN_IIP": 0, "IN_GDP": 0}
        for i, raw_line in enumerate(lines):
            line = _RELEASED_ON.sub("", raw_line)
            day: Optional[int] = None
            month: Optional[int] = None
            pairs = _DAY_MONTH.findall(line)
            if pairs:
                day, month = int(pairs[-1][0]), _month_no(pairs[-1][1])
            elif (m := _MONTH_DAY.search(line)) is not None:
                day, month = int(m.group(2)), _month_no(m.group(1))
            elif (m := _DAY_ONLY.match(line)) is not None and not _SERIAL_YEAR.match(line):
                day = int(m.group(1))                     # month resolved from the description below
            else:
                continue
            # description = this row's cells plus continuation lines up to the next row
            desc = [line]
            for nxt in lines[i + 1:i + 13]:
                nxt = _RELEASED_ON.sub("", nxt)
                if _is_row_start(nxt):
                    break
                desc.append(nxt)
            text = " ".join(" ".join(desc).split())
            etype = _classify(text)
            if etype is None:
                continue                                  # PLFS/ASUSE/ISP/Flash/SDG… — no taxonomy type
            if month is None:                             # month cell rendered on a continuation line
                mw = re.search(rf"\b{_MONTH_WORD}\b", " ".join(desc[1:4]))
                if not mw:
                    raise ParseError(f"{SOURCE_ID}: release row without a month: {text[:120]!r}")
                month = _month_no(mw.group(1))
            year = fy_start if month >= 4 else fy_start + 1
            try:
                date = dt.date(year, month, day)
            except ValueError as exc:
                raise ParseError(f"{SOURCE_ID}: impossible date {year}-{month:02d}-{day:02d} "
                                 f"in row {text[:120]!r}") from exc
            if etype == "IN_CPI":
                uid = f"IN_CPI:{date:%Y-%m}"              # monthly slot — stable across 1-2 day slippage
                title = "All India Consumer Price Index (CPI) — MoSPI"
            elif etype == "IN_IIP":
                uid = f"IN_IIP:{date:%Y-%m}"              # monthly slot, exactly as IN_CPI —
                #   stable across 1-2 day slippage (a slipped date revises the
                #   existing event instead of spawning a duplicate)
                if uid in found and found[uid].event_date != date.isoformat():
                    n = 2                                 # two IIP releases in one calendar
                    while f"IN_IIP:{date:%Y-%m}:{n}" in found:   # month (June: Apr + May data)
                        n += 1
                    uid = f"IN_IIP:{date:%Y-%m}:{n}"
                title = "All India Index of Industrial Production (IIP) — MoSPI"
            else:
                label, title = _gdp_label_title(text, fy_label)
                uid = f"IN_GDP:{fy_label}:{label}"
            if uid in found:                              # e.g. serial-number echo of the same row
                continue
            counts[etype] += 1
            found[uid] = normalize_event(
                event_type=etype,
                event_date=date,
                status="PROVISIONAL",                     # register #4: PROVISIONAL always
                title=title,
                source_id=SOURCE_ID,
                source_url=source_url,                    # citation retained per event
                event_ts=dt.datetime.combine(date, RELEASE_LOCAL),   # naive 16:00 → Asia/Kolkata
                origin_tz=ORIGIN_TZ,
                known_at_basis=f"{KNOWN_AT_BASIS} [ARC {fy_label}]",
                uid_hint=uid,
            )
        if (counts["IN_CPI"] < _MIN_CPI or counts["IN_IIP"] < _MIN_IIP
                or counts["IN_GDP"] < _MIN_GDP):
            raise ParseError(f"{SOURCE_ID}: row-count sanity failed (CPI {counts['IN_CPI']}, "
                             f"IIP {counts['IN_IIP']}, GDP {counts['IN_GDP']}) — table layout changed")
        return tuple(sorted(found.values(), key=lambda e: (e.event_date, e.event_type)))

    # ── network steps (never exercised by tests) ──────────────────────────────
    def discover_url(self) -> Optional[str]:
        """Discovery step (register: the filename prefix churns, never hardcode):
        scan the listing page for the current ARC PDF path.  Returns None when
        the listing yields nothing (JS-SPA fallback) — fetch() then uses the
        last-verified URL."""
        try:
            req = urllib.request.Request(self.listing_url, headers={"User-Agent": self.user_agent()})
            with urllib.request.urlopen(req, context=tls_context(), timeout=30) as resp:
                html = resp.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        m = re.search(r"(?:https://www\.mospi\.gov\.in)?(/?uploads/documents/releaseCalender/"
                      r"[^\"'\s>]+?ARC[^\"'\s>]*\.pdf)", html, re.I)
        if not m:
            return None
        path = m.group(1).lstrip("/")
        return f"https://www.mospi.gov.in/{path}"

    def fetch(self) -> FetchResult:
        url = self.discover_url() or self.url
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent()})
        t0 = time.monotonic()
        with urllib.request.urlopen(req, context=tls_context(), timeout=60) as resp:
            raw = resp.read()
            http_status = resp.status
        latency_ms = int((time.monotonic() - t0) * 1000)
        events = self.parse(raw, source_url=url)
        self._no_silent_empty(events)
        return FetchResult(events=tuple(events), url=url, http_status=http_status,
                           content_sha256=hashlib.sha256(raw).hexdigest(), latency_ms=latency_ms)


__all__ = ["MospiArcFetcher", "SOURCE_ID", "PDF_URL", "LISTING_URL", "ORIGIN_TZ", "RELEASE_LOCAL"]
