"""
eventcal/calibration_labels.py — how the app READS the Stage 6 calibration
(docs/EVENTCAL_PREREGISTRATION.md §6 "How a label is read", §7).

* The latest eventcal_calibration_v1 row per indicator decides its label via
  calibration_contracts.label_for(row, live constants hash): VALIDATED only
  when that row says VALIDATED, carries this pre-registration's sha256 and the
  live constants still hash to the row's config_hash.  No table / no row ->
  PROVISIONAL.  Any constant change reverts every label automatically.
* Display scope (§6): SER is VALIDATED on a day only when every cluster
  contributing w_c > 0 is a gate type; COMPOSITE only when its own label is
  VALIDATED and that day's SER label is VALIDATED; rule 1b (both tiers) is
  ALWAYS PROVISIONAL; CC carries "coverage consistency only"; Tail Risk is not
  calibrated here.
* §7: every criterion is returned with observed vs required, so a failure is
  shown with its numbers.

Read-only; nothing under backend/rules/ is touched.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from . import calibration_contracts as CCN

NON_GATE_REASON = "non-gate event weights not calibrated (Stage 6 validated gate-type events only)"
RULE_1B_REASON = ("rule 1b (both tiers) stays PROVISIONAL whatever the COMPOSITE verdict: no criterion for "
                  "rule 1b is pre-registered (pre-registration §4.3); its touch rates are reported only")
NO_ROW_REASON = "no Stage 6 calibration row recorded: uncalibrated (PROVISIONAL)"
SCOPE_NOTE = {"SER": "gate-type events only", "SV": "SER < 25 subset", "COMPOSITE": "rule 1b excluded",
              "CC": "coverage consistency only"}


def latest_rows(db: Session) -> dict[str, dict]:
    bind = db.get_bind()
    if not inspect(bind).has_table(CCN.TABLE):
        return {}
    rows = db.execute(text(
        f"SELECT * FROM {CCN.TABLE} WHERE id IN (SELECT max(id) FROM {CCN.TABLE} WHERE calibration_id = :c "
        "GROUP BY indicator)"), {"c": CCN.CALIBRATION_ID}).mappings().all()
    return {r["indicator"]: dict(r) for r in rows}


def _short(c: dict) -> str:
    o = c.get("observed") or {}
    parts = []
    for k in ("ic", "p", "ratio", "auc", "violations", "rate_extreme", "rate_low", "share", "n"):
        v = o.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            parts.append(f"{k} {v:.4g}" if isinstance(v, float) else f"{k} {v}")
    return ", ".join(parts)


def _criterion_view(c: dict) -> dict:
    st = {True: "PASSED", False: "FAILED", None: "NOT PASSED (insufficient evidence)"}[c.get("passed")]
    return {"name": c.get("name"), "required": c.get("required"), "observed": c.get("observed"),
            "observed_summary": _short(c), "passed": c.get("passed"), "status": st, "detail": c.get("detail")}


def _reason(ind: str, row: dict, label: str, live_hash: str) -> str:
    when = f"run {str(row.get('recorded_at'))[:10]} #{row.get('id')}"
    if label == CCN.LABEL_VALIDATED:
        return f"{ind} VALIDATED — Stage 6 calibration passed ({SCOPE_NOTE[ind]}); {when}"
    if row.get("verdict") == CCN.LABEL_VALIDATED:
        if row.get("prereg_sha256") != CCN.PREREG_SHA256:
            return f"{ind} PROVISIONAL — calibrated under a different pre-registration; {when}"
        return (f"{ind} PROVISIONAL — scoring constants changed since calibration (live hash "
                f"{live_hash[:12]}… != {str(row.get('config_hash'))[:12]}…); {when}")
    crit = json.loads(row.get("criteria_json") or "[]")
    bad = [c for c in crit if c.get("passed") is not True]
    txt = "; ".join(f"{c['name']}: {_short(c) or 'n/a'} (required {c['required']})"
                    + (" — insufficient evidence" if c.get("passed") is None else "") for c in bad)
    return f"{ind} PROVISIONAL — Stage 6 calibration failed: {txt}; {when}"


def calibration_status(db: Session, live_hash: Optional[str] = None) -> dict:
    """The /api/calendar/calibration payload: per indicator the latest row's
    label (label_for), verdict, criteria (observed vs required), halves and
    scope; rule 1b always PROVISIONAL; absent rows -> PROVISIONAL."""
    rows = latest_rows(db)
    live_hash = live_hash if live_hash is not None else CCN.scoring_config_hash()
    out: dict = {"calibration_id": CCN.CALIBRATION_ID, "prereg_sha256": CCN.PREREG_SHA256,
                 "live_config_hash": live_hash, "rows_present": bool(rows), "indicators": {}}
    for ind in CCN.INDICATORS:
        row = rows.get(ind)
        label = CCN.label_for(row, live_hash)
        if row is None:
            out["indicators"][ind] = {"indicator": ind, "label": label, "verdict": None, "row_id": None,
                                      "recorded_at": None, "reason": NO_ROW_REASON, "criteria": [], "halves": None,
                                      "scope": None, "scope_note": SCOPE_NOTE[ind]}
            continue
        out["indicators"][ind] = {
            "indicator": ind, "label": label, "verdict": row["verdict"], "row_id": row["id"],
            "run_id": row["run_id"], "recorded_at": row["recorded_at"],
            "reconstruction_run_key": row["reconstruction_run_key"],
            "prereg_sha256_matches": row["prereg_sha256"] == CCN.PREREG_SHA256,
            "config_hash_matches": row["config_hash"] == live_hash,
            "reason": _reason(ind, row, label, live_hash),
            "criteria": [_criterion_view(c) for c in json.loads(row["criteria_json"] or "[]")],
            "halves": json.loads(row["halves_json"] or "null"),
            "scope": row["scope"], "scope_note": SCOPE_NOTE[ind], "report_sha256": row["report_sha256"]}
    comp = rows.get("COMPOSITE")
    r1b = None
    if comp is not None:
        sec = json.loads(comp["secondary_json"] or "{}")
        r1b = ((sec.get("ALL") or {}).get("rule_1b"))
    out["rule_1b"] = {"label": CCN.LABEL_PROVISIONAL, "reason": RULE_1B_REASON, "reported_rates": r1b}
    out["tail_risk"] = {"calibrated": False, "note": "Tail Risk is not calibrated by Stage 6 (registry states only, "
                                                     "pre-registration §0)"}
    return out


def ser_day_scope(ser: Optional[dict]) -> dict:
    """§6 display scope of a day's SER: gate types only iff every cluster
    with w_c > 0 has only gate-required members."""
    ser = ser or {}
    live = {c.get("cluster_key") for c in ser.get("clusters") or [] if (c.get("w") or 0) > 0}
    non_gate = sorted({r.get("event_type") for r in ser.get("events") or []
                       if r.get("cluster_key") in live and not r.get("gate_required")})
    return {"ser_gate_types_only": not non_gate, "non_gate_types": non_gate,
            "rule": "SER / COMPOSITE VALIDATED on a day only when every cluster contributing w_c > 0 is a gate "
                    "type (pre-registration §6)"}


def day_labels(status: dict, ser: Optional[dict]) -> dict[str, Any]:
    """The labels to display for one day (§6 display scope)."""
    sc = ser_day_scope(ser)
    ind = status["indicators"]
    out: dict = {}
    s = ind["SER"]
    if s["label"] == CCN.LABEL_VALIDATED and not sc["ser_gate_types_only"]:
        out["SER"] = {"label": CCN.LABEL_PROVISIONAL, "reason": NON_GATE_REASON + ": " + ", ".join(sc["non_gate_types"])}
    else:
        out["SER"] = {"label": s["label"], "reason": s["reason"]}
    out["SV"] = {"label": ind["SV"]["label"], "reason": ind["SV"]["reason"]}
    c = ind["COMPOSITE"]
    if c["label"] == CCN.LABEL_VALIDATED and out["SER"]["label"] != CCN.LABEL_VALIDATED:
        out["COMPOSITE"] = {"label": CCN.LABEL_PROVISIONAL,
                            "reason": "COMPOSITE is VALIDATED only on days whose SER label is VALIDATED (§6): "
                                      + out["SER"]["reason"]}
    else:
        out["COMPOSITE"] = {"label": c["label"], "reason": c["reason"]}
    out["CC"] = {"label": ind["CC"]["label"], "reason": ind["CC"]["reason"]}
    out["rule_1b"] = {"label": CCN.LABEL_PROVISIONAL, "reason": RULE_1B_REASON}
    out["scope"] = sc
    return out


__all__ = ["latest_rows", "calibration_status", "ser_day_scope", "day_labels", "NON_GATE_REASON", "RULE_1B_REASON"]
