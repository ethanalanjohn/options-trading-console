"""
feed/ — broker feed selection and failover.
"""
from __future__ import annotations
import logging
from typing import Optional

from .base import BrokerFeed, ChainSnapshot
from .calendar import nearest_expiry

log = logging.getLogger(__name__)

_active_feed: Optional[BrokerFeed] = None
_active_source: str = "unconfigured"


def build_feed(settings) -> BrokerFeed:
    """Construct the feed based on config.toml [broker].primary, with automatic
    failover: dhan → upstox → nse_scrape."""
    primary = settings.broker.primary

    if primary == "dhan":
        try:
            from .dhan import DhanFeed
            feed = DhanFeed(
                settings.broker.dhan_access_token,
                settings.broker.dhan_client_id,
                settings.broker.nifty_security_id,
            )
            log.info("Feed: Dhan (primary)")
            return feed
        except ValueError as exc:
            log.warning("Dhan init failed (%s); falling back to nse_scrape", exc)

    if primary == "upstox":
        try:
            from .upstox import UpstoxFeed
            feed = UpstoxFeed(settings.broker.upstox_access_token)
            log.info("Feed: Upstox (primary)")
            return feed
        except ValueError as exc:
            log.warning("Upstox init failed (%s); falling back to nse_scrape", exc)

    from .nse_scrape import NSEScrape
    log.info("Feed: NSE scrape (fallback)")
    return NSEScrape()


def get_active_feed() -> Optional[BrokerFeed]:
    return _active_feed


def set_active_feed(feed: BrokerFeed) -> None:
    global _active_feed, _active_source
    _active_feed = feed
    _active_source = feed.name


def get_active_source() -> str:
    return _active_source
