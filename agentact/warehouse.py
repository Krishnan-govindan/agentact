"""The numbers: campaign rows, metrics and the action log (DuckDB, primary backend).

Reads go through `select()`, which accepts exactly one SELECT/WITH statement.
The only writes agents may trigger are `pause_campaign`, `resume_campaign` and
`log_action`. `simulate.py` (the synthetic data source) uses `_replace_rows`.
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AGENTACT_DATA_DIR") or ROOT / "data").resolve()
DB_PATH = DATA_DIR / "agentact.duckdb"
_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
  campaign_id VARCHAR PRIMARY KEY, name VARCHAR, channel VARCHAR, objective VARCHAR,
  status VARCHAR, daily_budget DOUBLE, keyword VARCHAR, owner VARCHAR);
CREATE TABLE IF NOT EXISTS campaign_hourly (
  row_id VARCHAR PRIMARY KEY, campaign_id VARCHAR, hour_ts TIMESTAMP,
  spend DOUBLE, impressions BIGINT, clicks BIGINT, conversions BIGINT, revenue DOUBLE);
CREATE TABLE IF NOT EXISTS actions_log (
  action_id VARCHAR PRIMARY KEY, ts TIMESTAMP, agent VARCHAR, action_type VARCHAR,
  campaign_id VARCHAR, status VARCHAR, reason VARCHAR, order_id VARCHAR,
  lesson_id VARCHAR, incident_id VARCHAR, approved_by VARCHAR, channel VARCHAR,
  detail VARCHAR);
"""

ACTION_COLS = [
    "action_id", "ts", "agent", "action_type", "campaign_id", "status", "reason",
    "order_id", "lesson_id", "incident_id", "approved_by", "channel", "detail",
]


@contextmanager
def _conn():
    with _LOCK:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        con = duckdb.connect(str(DB_PATH))
        try:
            con.execute("SET TimeZone='UTC'")
            con.execute(SCHEMA)
            yield con
        finally:
            con.close()


def _normalize(sql: str) -> str:
    """Hotdata-style names (default.public.t) map to the local tables."""
    return re.sub(r"\bdefault\.public\.", "", sql, flags=re.IGNORECASE).strip().rstrip(";")


class ReadOnlyError(ValueError):
    pass


def select(sql: str, params: list | None = None) -> list[dict[str, Any]]:
    """Run exactly one read-only SELECT/WITH statement and return rows as dicts."""
    sql = _normalize(sql)
    if len(sql) > 8000:
        raise ReadOnlyError("query too long")
    with _conn() as con:
        stmts = con.extract_statements(sql)
        if len(stmts) != 1 or stmts[0].type != duckdb.StatementType.SELECT:
            raise ReadOnlyError("only a single SELECT/WITH statement is allowed")
        cur = con.execute(sql, params or [])
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---- the three allowed writes -------------------------------------------------

def _set_status(campaign_id: str, status: str) -> bool:
    with _conn() as con:
        n = con.execute(
            "UPDATE campaigns SET status = ? WHERE campaign_id = ? RETURNING campaign_id",
            [status, campaign_id],
        ).fetchall()
        return bool(n)


def pause_campaign(campaign_id: str) -> bool:
    return _set_status(campaign_id, "paused")


def resume_campaign(campaign_id: str) -> bool:
    return _set_status(campaign_id, "active")


def log_action(**fields: Any) -> str:
    """Keyed upsert of one actions_log row. Returns action_id."""
    row = {c: None for c in ACTION_COLS}
    row.update({k: v for k, v in fields.items() if k in row})
    row["action_id"] = row["action_id"] or f"A-{uuid.uuid4().hex[:8]}"
    row["ts"] = row["ts"] or now_utc()
    if isinstance(row["detail"], (dict, list)):
        row["detail"] = json.dumps(row["detail"], default=str)
    with _conn() as con:
        existing = con.execute(
            "SELECT * FROM actions_log WHERE action_id = ?", [row["action_id"]]
        ).fetchone()
        if existing:
            old = dict(zip(ACTION_COLS, existing))
            for k, v in row.items():
                if v is None or (k == "ts" and "ts" not in fields):
                    row[k] = old[k]
        con.execute(
            f"INSERT OR REPLACE INTO actions_log ({','.join(ACTION_COLS)}) "
            f"VALUES ({','.join('?' * len(ACTION_COLS))})",
            [row[c] for c in ACTION_COLS],
        )
    return row["action_id"]


def get_action(action_id: str) -> dict | None:
    rows = select("SELECT * FROM actions_log WHERE action_id = ?", [action_id])
    return rows[0] if rows else None


# ---- used only by simulate.py (synthetic data source) --------------------------

def _replace_rows(table: str, rows: list[dict], *, where: str | None = None, params=None) -> None:
    assert table in {"campaigns", "campaign_hourly"}
    with _conn() as con:
        if where:
            con.execute(f"DELETE FROM {table} WHERE {where}", params or [])
        else:
            con.execute(f"DELETE FROM {table}")
        if rows:
            import pyarrow as pa  # one bulk insert: executemany costs ~2 ms a row (35 days of history = 7 s)

            cols = list(rows[0].keys())
            con.register("_agentact_rows", pa.Table.from_pylist([{c: r[c] for c in cols} for r in rows]))
            try:
                con.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) "
                            f"SELECT {','.join(cols)} FROM _agentact_rows")
            finally:
                con.unregister("_agentact_rows")
