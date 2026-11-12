"""
db/migrate.py — idempotent, additive-only column migration for SQLite.

`Base.metadata.create_all` creates missing *tables* but never adds a column to
a table that already exists, so a nullable column added to a model would be
missing from the live DB and every INSERT naming it would fail.  This helper
closes that gap for the columns listed in ADDITIVE_COLUMNS:

  * a column is added only when its table exists and the column does not;
  * only `ALTER TABLE … ADD COLUMN <name> <type>` is ever issued — nullable,
    no default, no constraint — which SQLite applies as a schema-only change
    (existing rows read the new column as NULL; nothing is rewritten);
  * running it again is a no-op.

Nothing is ever dropped, renamed or retyped.  Add a new entry here whenever a
nullable column is added to an existing table in models.py.
"""
from __future__ import annotations

import logging
import re

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)

# (table, column, SQLite type).  Must match the model definition.
ADDITIVE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("chain_snapshot", "data_ts_ist", "VARCHAR(30)"),
    ("chain_snapshot", "fetched_ts_ist", "VARCHAR(30)"),
    # S3 shadow ledgers (backend/rules/models.py ShadowPositionRow)
    ("shadow_position", "gross_pnl_inr", "FLOAT"),
    ("shadow_position", "data_tier", "VARCHAR(20)"),
    ("shadow_position", "result_label", "VARCHAR(20)"),
    ("shadow_position", "costs_json", "TEXT"),
)

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TYPE = re.compile(r"^[A-Z]+(\(\d+\))?$")


def ensure_additive_columns(engine: Engine,
                            columns: tuple[tuple[str, str, str], ...] = ADDITIVE_COLUMNS,
                            ) -> list[str]:
    """Add every missing column in `columns`; return "table.column" for each
    one added.  Tables that do not exist are left alone (create_all makes
    them, with every column, on its own)."""
    added: list[str] = []
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for table, column, sqltype in columns:
        if not (_IDENT.match(table) and _IDENT.match(column) and _TYPE.match(sqltype)):
            raise ValueError(f"refusing unsafe migration spec {table!r}.{column!r} {sqltype!r}")
        if table not in tables:
            continue
        present = {c["name"] for c in inspect(engine).get_columns(table)}
        if column in present:
            continue
        with engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {sqltype}'))
        added.append(f"{table}.{column}")
        log.info("migrate: added column %s.%s %s", table, column, sqltype)
    return added
