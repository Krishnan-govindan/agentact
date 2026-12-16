"""Direct Postgres source. Every query runs in a READ ONLY transaction with a timeout.

Use a read-only database role as well; the DSN comes from an env var named in
config/connections.yaml (dsn_env), never from memory.
"""
from __future__ import annotations

import asyncio
import os

import psycopg
from psycopg.rows import dict_row

from . import MAX_ROWS, SourceError, guard_sql, normalize_rows


class PostgresSource:
    dialect = "postgres"

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.dsn = os.environ.get(cfg.get("dsn_env", ""), "") or cfg.get("dsn", "")
        if not self.dsn:
            raise SourceError(f"connection {name!r}: set the env var named in dsn_env")
        self.schemas = cfg.get("schemas") or ["public"]
        self.action_sql = cfg.get("actions") or {}

    def _run(self, sql: str, params=None, write: bool = False) -> list[dict]:
        with psycopg.connect(self.dsn, autocommit=False, connect_timeout=10, row_factory=dict_row) as conn:
            conn.read_only = not write
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '15s'")
                cur.execute(sql, params)
                rows = cur.fetchmany(MAX_ROWS) if cur.description else []
            conn.commit()
        return normalize_rows([dict(r) for r in rows])

    async def schema(self) -> list[dict]:
        rows = await asyncio.to_thread(
            self._run,
            """SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns
               WHERE table_schema = ANY(%s) ORDER BY table_schema, table_name, ordinal_position""",
            (self.schemas,))
        out: dict[str, list] = {}
        for r in rows:
            out.setdefault(f"{r['table_schema']}.{r['table_name']}", []).append(
                {"name": r["column_name"], "type": r["data_type"]})
        return [{"table": t, "columns": c} for t, c in out.items()]

    async def query(self, sql: str) -> list[dict]:
        return await asyncio.to_thread(self._run, guard_sql(sql, self.dialect))

    def actions(self) -> list[str]:
        return list(self.action_sql)

    async def act(self, action: str, args: dict) -> dict:
        """Admin-defined parameterised statements only (config/connections.yaml)."""
        sql = self.action_sql.get(action)
        if not sql:
            return {"ok": False, "error": f"action {action} is not configured"}
        rows = await asyncio.to_thread(self._run, sql, {"campaign_id": str(args.get("campaign_id", ""))}, True)
        return {"ok": True, "rows": rows}
