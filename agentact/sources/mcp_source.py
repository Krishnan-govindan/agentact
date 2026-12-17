"""Any MCP server as a data source: SQL through its query tool, actions through its tools.

Configured by the admin in config/connections.yaml, e.g.

  ads:
    type: mcp
    transport: stdio                 # or http (streamable HTTP) with url:
    command: python
    args: ["-m", "agentact.mcp_servers.ads_sql"]
    env: {ADS_DB_URL: "${ADS_DB_URL}"}
    dialect: postgres
    tools: {query: query, list_tables: list_tables, describe_table: describe_table}
    query_arg: sql
    actions: {pause_campaign: pause_campaign, resume_campaign: resume_campaign}

Works with any MCP server that runs SQL (the official Postgres server's
`query`, Supabase's `execute_sql`, BigQuery servers, ...) and with ad-platform
servers that expose pause tools.
"""
from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from . import MAX_ROWS, SourceError, guard_sql


def _rows_from_result(result) -> list[dict] | dict:
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        texts = [getattr(c, "text", "") for c in (result.content or [])]
        raise SourceError("MCP tool error: " + " ".join(texts)[:300])
    structured = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
    if structured:
        data = structured.get("result", structured) if isinstance(structured, dict) else structured
    else:
        text = "".join(getattr(c, "text", "") for c in (result.content or []))
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {"text": text}
    if isinstance(data, dict) and "rows" in data:
        return data["rows"]
    return data


class MCPSource:
    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self.dialect = cfg.get("dialect", "postgres")
        self.tools = {"query": "query", **(cfg.get("tools") or {})}
        self.query_arg = cfg.get("query_arg", "sql")
        self.action_tools = cfg.get("actions") or {}

    @asynccontextmanager
    async def _session(self):
        transport = self.cfg.get("transport", "stdio")
        if transport == "stdio":
            env = {**{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "PYTHONPATH")},
                   **{k: str(v) for k, v in (self.cfg.get("env") or {}).items()}}
            cmd = self.cfg["command"]
            if cmd in ("python", "python3"):
                cmd = sys.executable  # the same interpreter (and venv) AgentAct runs in
            params = StdioServerParameters(command=cmd, args=self.cfg.get("args", []),
                                           env=env, cwd=self.cfg.get("cwd"))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
        elif transport == "http":
            from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

            headers = {k: str(v) for k, v in (self.cfg.get("headers") or {}).items()}
            async with create_mcp_http_client(headers=headers) as client:
                async with streamable_http_client(self.cfg["url"], http_client=client) as streams:
                    read, write = streams[0], streams[1]
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session
        else:
            raise SourceError(f"unknown MCP transport {transport!r}")

    async def _call(self, tool: str, args: dict):
        async with self._session() as s:
            return _rows_from_result(await s.call_tool(tool, args, read_timeout_seconds=30))

    async def list_tools(self) -> list[str]:
        async with self._session() as s:
            res = await s.list_tools()
            return [t.name for t in res.tools]

    async def schema(self) -> list[dict]:
        tables = await self._call(self.tools.get("list_tables", "list_tables"), {})
        if isinstance(tables, dict):
            tables = tables.get("tables", [])
        out = []
        for t in tables[:50]:
            name = t if isinstance(t, str) else t.get("table") or t.get("name")
            cols = await self._call(self.tools.get("describe_table", "describe_table"), {"table": name})
            if isinstance(cols, dict):
                cols = cols.get("columns", [])
            out.append({"table": name, "columns": cols})
        return out

    async def query(self, sql: str) -> list[dict]:
        rows = await self._call(self.tools["query"], {self.query_arg: guard_sql(sql, self.dialect)})
        if not isinstance(rows, list):
            raise SourceError(f"query tool returned {type(rows).__name__}, expected rows")
        return rows[:MAX_ROWS]

    def actions(self) -> list[str]:
        return list(self.action_tools)

    async def act(self, action: str, args: dict) -> dict:
        tool = self.action_tools.get(action)
        if not tool:
            return {"ok": False, "error": f"action {action} is not configured for {self.name}"}
        res = await self._call(tool, args)
        return res if isinstance(res, dict) else {"ok": True, "result": res}
