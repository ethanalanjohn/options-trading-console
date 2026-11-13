"""
eventcal/dedup.py — cluster keys + related-event rules
(EVENT_RISK_SCORING_METHODOLOGY.md §5: a cluster is the aggregation unit;
within a cluster w_c = max(w_i), never a sum — no double counting).

Rules implemented:
  1. Same real-world event, multiple sources/docs → key (event_type, event_date).
  2. Same-release family on the same impact session → declared related groups,
     key = group id + impact-session date.
  3. Earnings on the same impact session → one EARNINGS cluster per session
     (the additive-exception weighting lives in Stage-4 scoring, not here).
  4. Distinct macro families on the same session stay separate clusters.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Optional, Sequence

# §5 rule 2 — declared related groups (same-release families)
RELATED_GROUPS: dict[str, tuple[str, ...]] = {
    "BUDGET_FAMILY": ("UNION_BUDGET", "ECONOMIC_SURVEY"),
    "FOMC_FAMILY": ("US_FOMC", "US_FOMC_DECISION", "US_FOMC_SEP", "US_FOMC_PRESSER"),
    "IN_CPI_FAMILY": ("IN_CPI", "IN_IIP"),                 # both 12th / same MoSPI release window
    "BEA_FAMILY": ("US_GDP", "US_PCE"),                    # when BEA publishes them the same instant
    "RBI_FAMILY": ("RBI_MPC", "RBI_MPC_DECISION", "RBI_MPC_MINUTES"),
}

_GROUP_OF: dict[str, str] = {t: g for g, types in RELATED_GROUPS.items() for t in types}

# §5 rule 3 — all NIFTY_EARNINGS_* on one impact session form one cluster
_EARNINGS_PREFIX = "NIFTY_EARNINGS_"
EARNINGS_GROUP = "EARNINGS"


def related_group(event_type: str) -> Optional[str]:
    """The declared related-family id for a type, or None (rule 4: no group ⇒
    the type clusters alone with others of its exact type/date)."""
    if event_type.startswith(_EARNINGS_PREFIX):
        return EARNINGS_GROUP
    return _GROUP_OF.get(event_type)


def cluster_key(event_type: str, impact_date: dt.date | str) -> str:
    """The cluster key stored on event_v2.cluster_key.

    `impact_date` is the impact-session date where known (Stage 3+ computes it
    via EventCalendar.event_session); the event's own local date is the
    Stage-2 stand-in, which rule 1 requires anyway."""
    d = impact_date.isoformat() if isinstance(impact_date, dt.date) else str(impact_date)
    group = related_group(event_type)
    if group is not None:
        return f"{group}:{d}"                              # rules 2 and 3
    return f"{event_type}:{d}"                             # rules 1 and 4


def same_cluster(a_type: str, a_date: dt.date | str, b_type: str, b_date: dt.date | str) -> bool:
    return cluster_key(a_type, a_date) == cluster_key(b_type, b_date)


def assign_clusters(events: Sequence) -> dict[str, list]:
    """Group event objects (anything with .event_type and .event_date) by
    cluster key — the aggregation unit for the Stage-4 noisy-OR."""
    out: dict[str, list] = defaultdict(list)
    for ev in events:
        out[cluster_key(ev.event_type, ev.event_date)].append(ev)
    return dict(out)


__all__ = ["RELATED_GROUPS", "EARNINGS_GROUP", "related_group", "cluster_key",
           "same_cluster", "assign_clusters"]
