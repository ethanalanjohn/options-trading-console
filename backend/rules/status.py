"""
rules/status.py — the machine-readable outcome of one rule evaluation.

Exactly one status per (rule version, mode, experiment, session).  The
evaluator (rules/evaluate.py) runs its gates in a fixed order and reports the
status of the FIRST gate that fails; every gate's own outcome is recorded
alongside it in `rule_evaluation.metrics_json`.

`REJECTED_FEATURE_UNAVAILABLE` is an extension to the user's list: it is the
status of a gate whose *feature* input (not a forecast) cannot be computed,
e.g. ADX(14) on 15-minute bars before any 15-minute bar source exists
(assumption A10: daily ADX is never substituted).
"""
from __future__ import annotations

from enum import Enum


class Status(str, Enum):
    APPROVED = "APPROVED"
    REJECTED_IV_PREMIUM = "REJECTED_IV_PREMIUM"
    REJECTED_ADX = "REJECTED_ADX"
    REJECTED_STRESS_PROBABILITY = "REJECTED_STRESS_PROBABILITY"
    REJECTED_TOUCH_PROBABILITY = "REJECTED_TOUCH_PROBABILITY"
    REJECTED_EVENT_RISK = "REJECTED_EVENT_RISK"
    REJECTED_EXPECTED_VALUE = "REJECTED_EXPECTED_VALUE"
    REJECTED_LIQUIDITY = "REJECTED_LIQUIDITY"
    REJECTED_DATA_QUALITY = "REJECTED_DATA_QUALITY"
    REJECTED_RISK_BUDGET = "REJECTED_RISK_BUDGET"
    REJECTED_DTE = "REJECTED_DTE"
    REJECTED_ALREADY_OPEN = "REJECTED_ALREADY_OPEN"
    REJECTED_NO_VALID_STRIKES = "REJECTED_NO_VALID_STRIKES"
    REJECTED_FORECAST_UNAVAILABLE = "REJECTED_FORECAST_UNAVAILABLE"
    # extension (documented above): a feature input is not computable
    REJECTED_FEATURE_UNAVAILABLE = "REJECTED_FEATURE_UNAVAILABLE"

    def __str__(self) -> str:          # json/f-strings print the bare code
        return self.value


EXTENSION_STATUSES = frozenset({Status.REJECTED_FEATURE_UNAVAILABLE})
ALL_STATUSES = tuple(s.value for s in Status)


def is_valid_status(value: str) -> bool:
    return value in ALL_STATUSES


MODES = ("backtest", "paper", "live_shadow")
