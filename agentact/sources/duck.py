"""The built-in SYNTHETIC demo warehouse as a Source."""
from __future__ import annotations

from .. import warehouse as wh
from . import MAX_ROWS, guard_sql, normalize_rows


class DuckDBSource:
    dialect = "duckdb"

    def __init__(self, name: str = "demo"):
        self.name = name

    async def schema(self) -> list[dict]:
        rows = wh.select(
            """SELECT table_name, column_name, data_type FROM information_schema.columns
               WHERE table_schema = 'main' ORDER BY table_name, ordinal_position""")
        out: dict[str, list] = {}
        for r in rows:
            out.setdefault(r["table_name"], []).append({"name": r["column_name"], "type": r["data_type"]})
        return [{"table": t, "columns": c} for t, c in out.items()]

    async def query(self, sql: str) -> list[dict]:
        return normalize_rows(wh.select(guard_sql(sql, self.dialect))[:MAX_ROWS])

    def actions(self) -> list[str]:
        return ["pause_campaign", "resume_campaign"]

    async def act(self, action: str, args: dict) -> dict:
        cid = str(args.get("campaign_id", ""))
        if action == "pause_campaign":
            return {"ok": wh.pause_campaign(cid)}
        if action == "resume_campaign":
            return {"ok": wh.resume_campaign(cid)}
        return {"ok": False, "error": f"unknown action {action}"}
