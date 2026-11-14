"""
eventcal/sources/base.py — the Fetcher protocol + fetch driver.

General rules binding every fetcher (EVENT_SOURCE_REGISTER.md):
  * Identified, polite client where the publisher's policy asks for it (BLS);
    generic UA elsewhere; the identification contact is a generic client name,
    never the trader's personal details.
  * Parse failure ⇒ RAISE ParseError.  run_fetch logs outcome=parse_failed and
    re-raises — NEVER a silent empty success on a layout change.
  * Every fetched document's sha256 travels as content_sha256 so unchanged
    content short-circuits to an 'unchanged' fetch-log row (store.ingest).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Optional, Protocol, Sequence, runtime_checkable

from sqlalchemy.orm import Session

from .. import store


# ---------------------------------------------------------------------------
# TLS: verify certificates against certifi's CA bundle.
# ---------------------------------------------------------------------------
# The python.org macOS framework build ships no system CA bundle for the
# stdlib ssl module (until "Install Certificates.command" is run), so a bare
# urlopen() fails CERTIFICATE_VERIFY_FAILED on every https source.  certifi is
# already installed as a dependency of `requests`.  Verification is NEVER
# disabled: without certifi we fall back to the stdlib default context, which
# then fails loudly, as the parse/fetch-failure contract requires.
_TLS_CONTEXT = None


def tls_context():
    global _TLS_CONTEXT
    if _TLS_CONTEXT is None:
        import ssl
        try:
            import certifi
            _TLS_CONTEXT = ssl.create_default_context(cafile=certifi.where())
        except ImportError:                      # pragma: no cover
            _TLS_CONTEXT = ssl.create_default_context()
    return _TLS_CONTEXT
from ..normalize import NormalizedEvent

# Generic, privacy-preserving client identification (no personal details).
GENERIC_UA = "irondesk-eventcal/1.0 (+automated economic-calendar client)"


def contact_email() -> Optional[str]:
    """Operator contact for publishers whose access policy asks automated
    clients to identify themselves (BLS).  Never in code or config.toml:
    env IRONDESK_EVENTCAL_CONTACT wins, else [eventcal] contact_email in the
    git-ignored secrets.toml next to config.toml.  None when unset."""
    import os
    v = (os.environ.get("IRONDESK_EVENTCAL_CONTACT") or "").strip()
    if v:
        return v
    try:
        import tomllib
        from backend.settings import _find_config
        sec = _find_config().with_name("secrets.toml")
        if sec.exists():
            with open(sec, "rb") as f:
                v = str((tomllib.load(f).get("eventcal") or {}).get("contact_email") or "").strip()
            return v or None
    except Exception:
        return None
    return None


def identified_ua() -> str:
    """UA for identified_ua fetchers: the generic client plus the operator
    contact when one is configured (falls back to GENERIC_UA otherwise, which
    such publishers may refuse - surfaced as BLOCKED in /health)."""
    c = contact_email()
    return (f"irondesk-eventcal/1.0 (automated economic-calendar client; contact: {c})"
            if c else GENERIC_UA)

CADENCES = ("daily", "weekly", "quarterly", "manual")


class ParseError(RuntimeError):
    """A source's content could not be parsed to the normal form.  Fetchers
    raise this (or let any exception escape) instead of returning [] — an
    empty result from a layout change is the failure mode the register bans."""


@dataclass(frozen=True)
class FetchResult:
    """What one fetch produced: the normalized events plus transport metadata
    for the fetch log."""
    events: tuple[NormalizedEvent, ...]
    url: str
    http_status: Optional[int] = 200
    content_sha256: Optional[str] = None
    latency_ms: Optional[int] = None


@runtime_checkable
class Fetcher(Protocol):
    """One register entry's fetcher.  Implementations declare:
      source_id        the register key ("BEA_JSON", "BLS_SCHEDULE", ...)
      url              the canonical fetch URL
      cadence          declared refresh cadence, one of CADENCES
      identified_ua    True where the publisher's policy asks for an
                       identified client (BLS); False → generic UA
    and implement fetch(), which returns the parsed, normalized events or
    RAISES (ParseError for content/layout problems) — never an empty success."""
    source_id: str
    url: str
    cadence: str

    def user_agent(self) -> str:
        """UA policy hook: the string sent with every request."""
        ...

    def fetch(self) -> FetchResult:
        ...


class BaseFetcher:
    """Convenience base: generic UA by default; subclasses set identified_ua
    True (and may extend user_agent()) where the publisher's policy asks for
    an identified client.  parse() raising is the contract; fetch() must call
    self._no_silent_empty(events) before returning."""
    source_id: str = "UNSET"
    url: str = ""
    cadence: str = "weekly"
    identified_ua: bool = False

    def user_agent(self) -> str:
        # The contact is sent ONLY to publishers whose policy asks for it.
        return identified_ua() if self.identified_ua else GENERIC_UA

    def _no_silent_empty(self, events: Sequence[NormalizedEvent]) -> None:
        if not events:
            raise ParseError(f"{self.source_id}: parsed zero events from {self.url} — "
                             "treating as a layout change, not an empty calendar")

    def fetch(self) -> FetchResult:            # pragma: no cover - abstract
        raise NotImplementedError


# HTTP statuses that mean "this publisher refuses us" (payment-required /
# forbidden / anti-bot rate wall) — data-quality §5: BLOCKED, never 'timeout'.
BLOCKED_HTTP_STATUSES = (402, 403, 429)


def run_fetch(db: Session, fetcher, *, fetched_at: Optional[dt.datetime | str] = None,
              verify: bool = False, verify_note: Optional[str] = None):
    """Drive one fetch through the store under the parse-failure contract
    (Stage-2 acceptance f): success → store.ingest (idempotent); ParseError →
    an event_fetch_log_v2 row with outcome=parse_failed, then RE-RAISED so no
    caller can mistake it for an empty success.  Returns the fetch-log row.

    An HTTP 402/403/429 (urllib HTTPError — an OSError subclass) is logged as
    outcome='blocked' with the status (Stage 5; Stage 2 filed it under
    'timeout', which feed health still also reads as BLOCKED from the error
    text).  verify=True is the weekly eventcal_verify pass (store.ingest)."""
    import urllib.error
    if fetcher.cadence not in CADENCES:
        raise ValueError(f"{fetcher.source_id}: undeclared cadence {fetcher.cadence!r}")
    try:
        res = fetcher.fetch()
    except ParseError as exc:
        store.record_fetch_failure(db, source_id=fetcher.source_id, url=fetcher.url,
                                   outcome="parse_failed", error=str(exc), fetched_at=fetched_at)
        raise
    except urllib.error.HTTPError as exc:
        blocked = exc.code in BLOCKED_HTTP_STATUSES
        store.record_fetch_failure(db, source_id=fetcher.source_id, url=fetcher.url,
                                   outcome="blocked" if blocked else "timeout",
                                   error=f"{type(exc).__name__}: {exc}", fetched_at=fetched_at,
                                   http_status=exc.code)
        raise
    except (TimeoutError, OSError) as exc:
        store.record_fetch_failure(db, source_id=fetcher.source_id, url=fetcher.url,
                                   outcome="timeout", error=f"{type(exc).__name__}: {exc}",
                                   fetched_at=fetched_at)
        raise
    if not res.events:
        store.record_fetch_failure(db, source_id=fetcher.source_id, url=res.url,
                                   outcome="parse_failed", fetched_at=fetched_at,
                                   error=f"{fetcher.source_id}: fetch returned zero events — "
                                         "an empty success is never written")
        raise ParseError(f"{fetcher.source_id}: fetch returned zero events")
    return store.ingest(db, source_id=fetcher.source_id, url=res.url, events=res.events,
                        fetched_at=fetched_at, http_status=res.http_status,
                        content_sha256=res.content_sha256, latency_ms=res.latency_ms,
                        verify=verify, verify_note=verify_note)


__all__ = ["Fetcher", "BaseFetcher", "FetchResult", "ParseError", "run_fetch", "BLOCKED_HTTP_STATUSES",
           "GENERIC_UA", "CADENCES"]
