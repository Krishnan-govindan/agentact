"""Data sources: where the numbers live.

One interface for every backend: `schema()` lists tables and columns, `query(sql)`
runs ONE read-only SELECT, `act(name, args)` calls a named action (e.g.
pause_campaign) if the source offers it.

Connections are defined by the admin in config/connections.yaml (never by
voice or memory, because an MCP connection starts a process). Memory in Cognee
only says which connection is in use and what its tables mean.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Protocol

import sqlglot
import yaml
from sqlglot import exp

ROOT = Path(__file__).resolve().parent.parent.parent
CONNECTIONS_FILE = ROOT / "config" / "connections.yaml"
EXAMPLE_FILE = ROOT / "config" / "connections.example.yaml"
MAX_ROWS = 500


class SourceError(RuntimeError):
    pass


class ReadOnlyViolation(SourceError):
    pass


def guard_sql(sql: str, dialect: str) -> str:
    """Allow exactly one SELECT (incl. WITH/UNION). Reject writes, DDL, multiple statements."""
    sql = (sql or "").strip().rstrip(";")
    if not sql or len(sql) > 20000:
        raise ReadOnlyViolation("empty or too long")
    try:
        stmts = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except Exception as exc:
        raise ReadOnlyViolation(f"could not parse SQL: {exc}") from exc
    if len(stmts) != 1:
        raise ReadOnlyViolation("exactly one statement is allowed")
    tree = stmts[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.With)):
        raise ReadOnlyViolation(f"only SELECT is allowed, got {type(tree).__name__}")
    banned = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command,
              exp.Merge, exp.TruncateTable, exp.Into)
    for node in tree.walk():
        if isinstance(node, banned):
            raise ReadOnlyViolation(f"{type(node).__name__} is not allowed")
    return sql


def normalize_rows(rows: list[dict]) -> list[dict]:
    """Decimals -> float, timestamps -> ISO strings, bytes -> text (psycopg returns bytes on a
    SQL_ASCII database), so every source returns plain JSON values."""
    import datetime as _dt
    from decimal import Decimal

    def conv(v):
        if isinstance(v, Decimal):
            return float(v)
        if isinstance(v, (bytes, bytearray, memoryview)):
            return bytes(v).decode("utf-8", "replace")
        if isinstance(v, (_dt.datetime, _dt.date)):
            return v.isoformat()
        return v

    return [{k: conv(v) for k, v in r.items()} for r in rows]


class Source(Protocol):
    name: str
    dialect: str

    async def schema(self) -> list[dict]: ...
    async def query(self, sql: str) -> list[dict]: ...
    async def act(self, action: str, args: dict) -> dict: ...
    def actions(self) -> list[str]: ...


_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _interpolate(value: Any) -> Any:
    """${VAR} -> environment value, ${VAR:-default} -> value or default; secrets stay in .env."""
    if isinstance(value, str):
        return _VAR.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    return value


def missing_env(cfg: dict) -> list[str]:
    """Env vars a connection needs that are not set (a ${VAR:-default} is never missing)."""
    need: list[str] = []

    def walk(v):
        if isinstance(v, str):
            need.extend(m.group(1) for m in _VAR.finditer(v) if m.group(2) is None)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)

    walk({k: v for k, v in cfg.items() if k != "description"})
    if cfg.get("dsn_env"):
        need.append(cfg["dsn_env"])
    return [v for v in dict.fromkeys(need) if not os.environ.get(v)]


def load_connections() -> dict[str, dict]:
    path = CONNECTIONS_FILE if CONNECTIONS_FILE.exists() else EXAMPLE_FILE
    data = yaml.safe_load(path.read_text()) or {}
    conns = data.get("connections") or {}
    if "demo" not in conns:
        conns["demo"] = {"type": "duckdb", "description": "built-in SYNTHETIC demo data"}
    return conns


def describe_connections() -> list[dict]:
    """Safe to show in the UI: names, types, descriptions and which env vars are still
    missing (names only); no commands, no secrets."""
    out = []
    for n, c in load_connections().items():
        missing = missing_env(c)
        out.append({"name": n, "type": c.get("type"), "description": c.get("description", ""),
                    "ready": not missing, "missing": missing})
    return out


def get_source(name: str) -> Source:
    conns = load_connections()
    if name not in conns:
        raise SourceError(f"unknown connection {name!r}; define it in config/connections.yaml")
    missing = missing_env(conns[name])
    if missing:
        raise SourceError(f"connection {name!r} needs {', '.join(missing)} set in .env")
    cfg = _interpolate(conns[name])
    kind = cfg.get("type")
    if kind == "duckdb":
        from .duck import DuckDBSource
        return DuckDBSource(name)
    if kind == "postgres":
        from .postgres import PostgresSource
        return PostgresSource(name, cfg)
    if kind == "mcp":
        from .mcp_source import MCPSource
        return MCPSource(name, cfg)
    raise SourceError(f"connection {name!r} has unknown type {kind!r}")
