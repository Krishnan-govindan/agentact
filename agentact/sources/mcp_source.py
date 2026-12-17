"""Any MCP server as a data source: SQL through its query tool, actions through its tools.

Configured by the admin in config/connections.yaml (presets for every database
family are in config/connections.example.yaml), e.g.

  pg:
    type: mcp
    transport: stdio                 # or http (streamable HTTP) with url: and headers:
    command: npx
    args: ["-y", "@bytebase/dbhub@2.2.0", "--transport=stdio", "--config=config/dbhub/readonly.toml"]
    env: {DBHUB_DSN: "${PG_URL}"}
    dialect: postgres                # sqlglot dialect the SQL is written in
    tools: {query: execute_sql}      # the server's SQL tool
    query_arg: sql                   # its argument name
    query_extra: {}                  # other fixed arguments (e.g. Neon's projectId)
    schemas: [public]                # optional: which schemas/datasets to read
    pass_env: [GOOGLE_APPLICATION_CREDENTIALS]   # copied through when set
    actions: {pause_campaign: pause_campaign}    # optional writes, behind Guard

The schema is read through the server's own list_tables/describe_table tools only
when `tools:` names both (the bundled ads_sql server); otherwise through one
catalog SELECT on the query tool (sources/catalog.py), which every SQL server can run.
Results are parsed by sources/mcp_results.py, whatever the server's shape.
"""
from __future__ import annotations

import os
import time
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from . import MAX_ROWS, ROOT, SourceError, guard_sql
from . import catalog, mcp_results

_BASE_ENV = ("PATH", "HOME", "LANG", "PYTHONPATH", "TMPDIR", "USER")
_LOG_MAX = 1_000_000  # bytes; the log rolls over to .1 past this


def _log_dir() -> Path:
    return Path(os.environ.get("AGENTACT_DATA_DIR") or ROOT / "data").resolve() / "logs"


_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}  # (connection, sql) -> answer
_CACHE_MAX = 400


class MCPSource:
    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self.dialect = cfg.get("dialect", "postgres")
        self.tools = {"query": "query", **(cfg.get("tools") or {})}
        self.query_arg = cfg.get("query_arg", "sql")
        self.query_extra = dict(cfg.get("query_extra") or {})
        self.action_tools = cfg.get("actions") or {}
        self.schemas = [s.strip() for x in (cfg.get("schemas") or []) for s in str(x).split(",") if s.strip()]
        self.timeout = float(cfg.get("timeout", 60))
        # cache_seconds: answer the same SQL from memory for this long (a server with a query quota,
        # like the public ClickHouse playground's 20 runs of each kind of query an hour)
        self.cache_seconds = float(cfg.get("cache_seconds", 0) or 0)
        explicit = cfg.get("tools") or {}
        self.schema_via = cfg.get("schema_from") or (
            "tools" if "list_tables" in explicit and "describe_table" in explicit else "sql")
        self.last_schema_rows = 0  # catalog rows read last time (doctor warns when a server cap may cut them)

    @asynccontextmanager
    async def _session(self):
        transport = self.cfg.get("transport", "stdio")
        if transport == "stdio":
            # TZ=UTC: naive timestamps then mean UTC in DuckDB, ClickHouse local, etc. (cfg env may override)
            env = {"TZ": "UTC", **{k: v for k, v in os.environ.items() if k in _BASE_ENV}}
            env.update({k: os.environ[k] for k in self.cfg.get("pass_env") or [] if os.environ.get(k)})
            env.update({k: str(v) for k, v in (self.cfg.get("env") or {}).items()})
            cmd = self.cfg["command"]
            if cmd in ("python", "python3"):
                cmd = sys.executable  # the same interpreter (and venv) AgentAct runs in
            params = StdioServerParameters(command=cmd, args=[str(a) for a in self.cfg.get("args", [])],
                                           env=env, cwd=self.cfg.get("cwd") or str(ROOT))
            # the server's own stderr (banners, warnings, errors) goes to data/logs/mcp-<name>.log
            with self._open_log() as errlog:
                async with stdio_client(params, errlog=errlog) as (read, write):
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

    @property
    def log_path(self) -> Path:
        return _log_dir() / f"mcp-{self.name}.log"

    def _open_log(self):
        path = self.log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _LOG_MAX:
            path.replace(path.with_suffix(".log.1"))
        return open(path, "a", encoding="utf-8")

    def log_tail(self, lines: int = 8) -> str:
        """The last lines the server wrote to stderr (what `cli doctor` shows on a failure)."""
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        except OSError:
            return ""
        return "\n".join(line[:200] for line in text[-lines:])

    async def _payload(self, session, tool: str, args: dict):
        res = await session.call_tool(tool, args, read_timeout_seconds=self.timeout)
        return mcp_results.payload(res)

    async def _call(self, tool: str, args: dict):
        async with self._session() as s:
            return await self._payload(s, tool, args)

    def _query_args(self, sql: str) -> dict:
        return {**self.query_extra, self.query_arg: sql}

    async def tool_specs(self) -> list[dict]:
        """Every tool the server offers, with its argument names (for `cli doctor`)."""
        async with self._session() as s:
            res = await s.list_tools()
            return [{"name": t.name,
                     "args": list(((getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {})
                                   .get("properties") or {}))}
                    for t in res.tools]

    async def list_tools(self) -> list[str]:
        return [t["name"] for t in await self.tool_specs()]

    async def schema(self) -> list[dict]:
        if self.schema_via == "tools":
            return await self._schema_from_tools()
        sql = catalog.catalog_sql(self.dialect, self.schemas, self.cfg.get("catalog"))
        async with self._session() as s:
            rows = mcp_results.rows(await self._payload(s, self.tools["query"],
                                                        self._query_args(guard_sql(sql, self.dialect))))
        self.last_schema_rows = len(rows)
        return catalog.tables_from_catalog(rows, self.dialect, self.cfg.get("default_catalog") or None)[:200]

    async def _schema_from_tools(self) -> list[dict]:
        async with self._session() as s:
            tables = await self._payload(s, self.tools["list_tables"], {})
            if isinstance(tables, dict):
                tables = tables.get("tables", [])
            out = []
            for t in tables[:50]:
                name = t if isinstance(t, str) else t.get("table") or t.get("name")
                cols = await self._payload(s, self.tools["describe_table"], {"table": name})
                if isinstance(cols, dict):
                    cols = cols.get("columns", [])
                out.append({"table": name, "columns": cols})
        return out

    async def query(self, sql: str) -> list[dict]:
        sql = guard_sql(sql, self.dialect)
        key = (self.name, sql)
        if self.cache_seconds:
            hit = _CACHE.get(key)
            if hit and time.monotonic() - hit[0] < self.cache_seconds:
                return [dict(r) for r in hit[1]]
        data = await self._call(self.tools["query"], self._query_args(sql))
        rows = mcp_results.rows(data)
        if len(rows) < MAX_ROWS and mcp_results.truncated(data):
            # a short, cut answer would hide rows (a breaching campaign, a chart's bars): refuse it
            raise SourceError(f"{self.name}: the MCP server cut the result to {len(rows)} rows; raise its "
                              f"row or size limit (see config/connections.example.yaml)")
        rows = rows[:MAX_ROWS]
        if self.cache_seconds:
            if len(_CACHE) >= _CACHE_MAX:  # drop the oldest
                for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:_CACHE_MAX // 4]:
                    _CACHE.pop(k, None)
            _CACHE[key] = (time.monotonic(), [dict(r) for r in rows])
        return rows

    def actions(self) -> list[str]:
        return list(self.action_tools)

    async def act(self, action: str, args: dict) -> dict:
        tool = self.action_tools.get(action)
        if not tool:
            return {"ok": False, "error": f"action {action} is not configured for {self.name}"}
        res = await self._call(tool, args)
        return res if isinstance(res, dict) else {"ok": True, "result": res}
