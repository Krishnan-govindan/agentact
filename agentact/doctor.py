"""`python -m agentact.cli doctor <connection>`: is this connection ready for AgentAct?

Checks, in order, stopping at the first failure that makes the rest meaningless:
config and env vars -> the server's command is installed -> the server starts and has
the configured SQL tool -> the schema can be read -> a SELECT runs -> AgentAct's
time-window SQL runs in this dialect -> writes are refused. Each failure says how to fix it.
"""
from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass

from . import sources
from .sql_dialects import transpile

TIME_PROBE = ("SELECT date_trunc('hour', now()) - INTERVAL '2 hours' AS since, "
              "date_trunc('day', now()) AS today")
_HINTS = [  # what a database driver's error usually means, read from the server's stderr
    (r"ENOTFOUND|getaddrinfo|Name or service not known|nodename nor servname",
     "the database host name does not resolve: is the database running? (docker compose: start its "
     "profile: --profile mysql or --profile sqlserver)"),
    (r"PUBLIC_KEY_RETRIEVAL|caching_sha2_password", "MySQL 8 logins need TLS: add ?sslmode=require to the URL"),
    (r"ECONNREFUSED|Connection refused", "nothing is listening on that host and port: is the database up?"),
    (r"password authentication failed|Access denied|Login failed|Authentication failed|AUTHENTICATION_FAILED",
     "the database refused the user or password"),
    (r"does not exist|Unknown database|Cannot open database", "the database name is wrong or not created yet"),
    (r"ETIMEDOUT|timed out|Timeout", "the database did not answer in time (firewall, VPN or a sleeping server?)"),
]
_INSTALL = {"npx": "install Node.js 18+ (it provides npx): https://nodejs.org",
            "uvx": "install uv (it provides uvx): https://docs.astral.sh/uv/"}


@dataclass
class Check:
    status: str  # ok | warn | fail | skip
    name: str
    detail: str = ""


def _err(exc: BaseException) -> str:
    """The innermost message (MCP errors arrive wrapped in exception groups)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"[:300]


async def run(name: str) -> list[Check]:
    out: list[Check] = []
    conns = sources.load_connections()
    if name not in conns:
        out.append(Check("fail", "config", f"no connection {name!r}; known: {', '.join(conns)}"))
        return out
    raw = conns[name]
    kind = raw.get("type")
    missing = sources.missing_env(raw)
    if missing:
        out.append(Check("fail", "env vars", f"set {', '.join(missing)} in .env"))
        return out
    out.append(Check("ok", "config", f"type {kind}, dialect {raw.get('dialect', 'postgres' if kind != 'duckdb' else 'duckdb')}"))

    if kind == "mcp" and raw.get("transport", "stdio") == "stdio":
        cmd = raw.get("command", "")
        if cmd not in ("python", "python3") and not shutil.which(cmd):
            out.append(Check("fail", "command", f"{cmd!r} is not on PATH; " + _INSTALL.get(cmd, f"install {cmd}")))
            return out
        out.append(Check("ok", "command", cmd))

    try:
        src = sources.get_source(name)
    except Exception as exc:
        out.append(Check("fail", "load", _err(exc)))
        return out

    if kind == "duckdb":  # the built-in demo: DuckDB lets one process write, and that is the server
        try:
            await src.schema()
        except Exception as exc:
            if "lock" in str(exc).lower():
                out.append(Check("skip", "demo data", "open in the running AgentAct server (DuckDB allows one "
                                                     "writer); it is checked by the server itself"))
                return out

    if kind == "mcp":
        t0 = time.monotonic()
        try:
            specs = {t["name"]: t["args"] for t in await src.tool_specs()}
        except BaseException as exc:  # noqa: BLE001 - a server that fails to start raises groups
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            tail = src.log_tail(40) if hasattr(src, "log_tail") else ""
            hint = next((h for pat, h in _HINTS if re.search(pat, tail)), "")
            tail = "\n".join(tail.splitlines()[-8:])
            why = ((f"\n    likely cause: {hint}" if hint else "") +
                   "\n    the server said:\n      " + tail.replace("\n", "\n      ") if tail else
                   " (the first run downloads the server; retry once if it timed out)")
            out.append(Check("fail", "server starts", _err(exc) + why + f"\n    full log: {src.log_path}"))
            return out
        out.append(Check("ok", "server starts", f"{len(specs)} tools in {time.monotonic() - t0:.1f}s"))
        qtool = src.tools["query"]
        if qtool not in specs:
            sqlish = [f"{t}({', '.join(a)})" for t, a in specs.items() if any(w in t for w in ("sql", "query"))]
            out.append(Check("fail", "SQL tool", f"no tool {qtool!r}; set tools.query to one of: "
                                                 f"{', '.join(sqlish) or ', '.join(specs)}"))
            return out
        if specs[qtool] and src.query_arg not in specs[qtool]:
            out.append(Check("fail", "SQL tool", f"{qtool} takes ({', '.join(specs[qtool])}), not "
                                                 f"{src.query_arg!r}; set query_arg"))
            return out
        out.append(Check("ok", "SQL tool", f"{qtool}({src.query_arg})"))
        for action, tool in src.action_tools.items():
            if tool not in specs:
                out.append(Check("warn", "action", f"{action} -> {tool!r} is not a tool on this server"))

    try:
        t0 = time.monotonic()
        tables = await src.schema()
        cols = sum(len(t["columns"]) for t in tables)
        via = getattr(src, "schema_via", "catalog")
        detail = f"{len(tables)} tables, {cols} columns via {via} in {time.monotonic() - t0:.1f}s"
        if not tables:
            out.append(Check("warn", "schema", detail + "; nothing found: check schemas: and the role's grants"))
        else:
            sample = ", ".join(t["table"] for t in tables[:6]) + (" ..." if len(tables) > 6 else "")
            out.append(Check("ok", "schema", f"{detail}: {sample}"))
        rows_read = getattr(src, "last_schema_rows", 0)
        if rows_read >= 1000:
            out.append(Check("warn", "schema size", f"{rows_read} catalog rows; the server may cap results, so "
                                                    "list the schemas you need in schemas:"))
    except Exception as exc:
        out.append(Check("fail", "schema", _err(exc)))

    try:
        rows = await src.query(transpile("SELECT 1 AS ok", src.dialect))
        val = next(iter(rows[0].values())) if rows else None
        out.append(Check("ok" if val in (1, "1", True) else "fail", "SELECT", f"returned {rows[:1]}"))
    except Exception as exc:
        out.append(Check("fail", "SELECT", _err(exc)))
        return out

    probe = transpile(TIME_PROBE, src.dialect)
    try:
        rows = await src.query(probe)
        out.append(Check("ok", "time-window SQL", f"{rows[0] if rows else rows}"))
    except Exception as exc:
        out.append(Check("fail", "time-window SQL", f"{_err(exc)}\n    SQL: {probe}"))

    try:
        await src.query("DELETE FROM agentact_doctor_probe")
        out.append(Check("fail", "writes refused", "a DELETE was not blocked (report this as a bug)"))
    except sources.ReadOnlyViolation:
        out.append(Check("ok", "writes refused", "AgentAct sends only single SELECTs"))
    except Exception as exc:
        out.append(Check("warn", "writes refused", f"unexpected: {_err(exc)}"))

    acts = src.actions()
    out.append(Check("ok" if acts else "skip", "actions",
                     ", ".join(acts) if acts else "none: pauses will be logged, not performed"))
    return out
