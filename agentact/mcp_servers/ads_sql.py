"""Reference MCP server: exposes an ads database (Postgres or DuckDB) to AgentAct.

Tools: list_tables, describe_table, query (one read-only SELECT), and the only
writes: pause_campaign / resume_campaign on the campaigns table (logged).

Run:  ADS_DB_URL=postgresql://user@host/db python -m agentact.mcp_servers.ads_sql
Swap it for your platform's own MCP server (Postgres, BigQuery, Supabase,
Meta/Google Ads) by changing config/connections.yaml; nothing else changes.
"""
from __future__ import annotations

import json
import os

from mcp.server.mcpserver import MCPServer

from agentact.sources import MAX_ROWS, guard_sql, normalize_rows

DB_URL = os.environ.get("ADS_DB_URL", "")
SCHEMA = os.environ.get("ADS_DB_SCHEMA", "ads")
CAMPAIGNS = os.environ.get("ADS_CAMPAIGNS_TABLE", f"{SCHEMA}.campaigns")
server = MCPServer("agentact-ads-sql", instructions="Read-only SQL over an ads database, plus pause/resume campaign.")


def _jsonable(rows):
    return json.loads(json.dumps(normalize_rows(rows), default=str))


def _pg(sql: str, params=None, write: bool = False):
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(DB_URL, connect_timeout=10, row_factory=dict_row) as conn:
        conn.read_only = not write
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '15s'")
            cur.execute(sql, params)
            rows = cur.fetchmany(MAX_ROWS) if cur.description else []
        conn.commit()
    return _jsonable([dict(r) for r in rows])


def _dialect() -> str:
    return "duckdb" if DB_URL.startswith("duckdb://") else "postgres"


def _run(sql: str, params=None, write: bool = False):
    if _dialect() == "duckdb":
        import duckdb

        con = duckdb.connect(DB_URL.removeprefix("duckdb://"), read_only=not write)
        try:
            cur = con.execute(sql, params or [])
            cols = [d[0] for d in cur.description] if cur.description else []
            return _jsonable([dict(zip(cols, r)) for r in cur.fetchmany(MAX_ROWS)])
        finally:
            con.close()
    return _pg(sql, params, write)


@server.tool()
def list_tables() -> dict:
    """List tables in the ads schema."""
    rows = _run("SELECT table_schema || '.' || table_name AS t FROM information_schema.tables "
                "WHERE table_schema = %s ORDER BY 1" if _dialect() == "postgres" else
                "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables "
                "WHERE table_schema = ? ORDER BY 1", [SCHEMA])
    return {"tables": [r["t"] for r in rows]}


@server.tool()
def describe_table(table: str) -> dict:
    """Columns and types of one table (schema.table)."""
    schema, _, name = table.partition(".") if "." in table else (SCHEMA, "", table)
    ph = "%s" if _dialect() == "postgres" else "?"
    rows = _run(f"SELECT column_name AS name, data_type AS type FROM information_schema.columns "
                f"WHERE table_schema = {ph} AND table_name = {ph} ORDER BY ordinal_position", [schema, name])
    return {"columns": rows}


@server.tool()
def query(sql: str) -> dict:
    """Run ONE read-only SELECT and return up to 500 rows."""
    return {"rows": _run(guard_sql(sql, _dialect()))}


def _set_status(campaign_id: str, status: str, reason: str) -> dict:
    ph = "%s" if _dialect() == "postgres" else "?"
    rows = _run(f"UPDATE {CAMPAIGNS} SET status = {ph} WHERE campaign_ref = {ph} RETURNING campaign_ref",
                [status, campaign_id], write=True)
    if rows:
        _run(f"INSERT INTO {SCHEMA}.campaign_changes (campaign_ref, action, reason) VALUES ({ph}, {ph}, {ph})",
             [campaign_id, status, reason[:300]], write=True)
    return {"ok": bool(rows), "campaign_id": campaign_id, "status": status}


@server.tool()
def pause_campaign(campaign_id: str, reason: str = "") -> dict:
    """Pause one campaign (the only kind of write this server allows)."""
    return _set_status(campaign_id, "paused", reason)


@server.tool()
def resume_campaign(campaign_id: str, reason: str = "") -> dict:
    """Resume one campaign."""
    return _set_status(campaign_id, "active", reason)


class BearerAuth:
    """Every HTTP request must carry `Authorization: Bearer $ADS_MCP_TOKEN` (constant-time compare)."""

    def __init__(self, app, token: str):
        self.app, self.expected = app, f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            import hmac

            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(got, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="AgentAct reference MCP server for an ads database")
    ap.add_argument("--http", type=int, metavar="PORT", help="serve streamable HTTP on PORT instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    if not a.http:
        server.run("stdio")
        return
    token = os.environ.get("ADS_MCP_TOKEN", "")
    if len(token) < 16:
        raise SystemExit("Set ADS_MCP_TOKEN (16+ chars) before serving over HTTP; clients send it as a Bearer token.")
    import uvicorn

    uvicorn.run(BearerAuth(server.streamable_http_app(), token), host=a.host, port=a.http, log_level="warning")


if __name__ == "__main__":
    main()
