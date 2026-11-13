"""
backend/eventcal — CALENDAR & EVENT RISK ingestion layer (Stage 2 core).

Design docs (binding): docs/CALENDAR_EVENT_RISK_SPECIFICATION.md,
docs/EVENT_SOURCE_REGISTER.md, docs/EVENT_RISK_SCORING_METHODOLOGY.md,
docs/CALENDAR_DATA_QUALITY.md.

The gate path (backend/rules/events.py, Gate 13, event_calendar_v1) is NEVER
rewired by this package: event_v2 and its revision/fetch-log/source tables are
an ingestion + provenance layer around it.  ALL writes to the event_v2 family
go through store.py so the head/revision invariants hold.
"""
