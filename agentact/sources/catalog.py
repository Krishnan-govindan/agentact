"""Read a database's tables and columns through its own SQL catalog.

Most MCP servers expose a SQL tool but no list_tables/describe_table pair (or have
ones with their own arguments), so AgentAct asks the catalog in one read-only
SELECT: information_schema, ClickHouse system.columns, SQLite sqlite_master,
BigQuery per-dataset INFORMATION_SCHEMA, Oracle all_tab_columns.

Every query aliases its columns tcatalog/tschema/tname/cname/ctype; keys are
lower-cased on the way back because Snowflake and Oracle upper-case aliases.
"""
from __future__ import annotations

import re
from collections import OrderedDict

from . import SourceError

_SAFE = re.compile(r"^[A-Za-z0-9_$\-]+$")
_SHARD = re.compile(r"^(.*_)(\d{8})$")

# Schemas that hold the database's own machinery (or a hosting platform's), never user data.
_SKIP = {
    "postgres": ["pg_catalog", "information_schema", "pg_toast", "auth", "storage", "realtime", "_realtime",
                 "extensions", "graphql", "graphql_public", "vault", "pgsodium", "pgsodium_masks",
                 "supabase_functions", "supabase_migrations", "net", "cron", "pgbouncer", "_analytics",
                 "neon", "tiger", "topology"],
    "mysql": ["mysql", "information_schema", "performance_schema", "sys"],
    "tsql": ["sys", "INFORMATION_SCHEMA", "guest", "db_owner", "db_accessadmin", "db_securityadmin",
             "db_ddladmin", "db_backupoperator", "db_datareader", "db_datawriter", "db_denydatareader",
             "db_denydatawriter"],
    "duckdb": ["information_schema", "pg_catalog"],
    "clickhouse": ["system", "INFORMATION_SCHEMA", "information_schema"],
    "snowflake": ["INFORMATION_SCHEMA"],
    "generic": ["information_schema", "INFORMATION_SCHEMA", "pg_catalog", "sys"],
}
_ORACLE_SYSTEM = ["SYS", "SYSTEM", "XDB", "MDSYS", "CTXSYS", "ORDSYS", "OUTLN", "DBSNMP", "APPQOSSYS",
                  "WMSYS", "GSMADMIN_INTERNAL", "LBACSYS", "OJVMSYS", "DVSYS", "AUDSYS", "ORDDATA"]


def _lit(v: str) -> str:
    if not _SAFE.match(v):
        raise SourceError(f"schema name {v!r} has characters AgentAct does not allow")
    return "'" + v + "'"


def _in(col: str, values: list[str], neg: bool = False) -> str:
    return f"{col} {'NOT IN' if neg else 'IN'} ({', '.join(_lit(v) for v in values)})"


def _split(schemas: list[str]) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    """'s' -> schema; 'c.s' -> catalog + schema; 'c.*' -> whole catalog."""
    plain, pairs, cats = [], [], []
    for s in schemas:
        if "." in s:
            c, _, rest = s.rpartition(".")
            (cats.append(c) if rest == "*" else pairs.append((c, rest)))
        else:
            plain.append(s)
    return plain, pairs, cats


def _info_schema(dialect: str, schemas: list[str], catalog_col: bool) -> str:
    cat = "table_catalog AS tcatalog, " if catalog_col else ""
    sql = (f"SELECT {cat}table_schema AS tschema, table_name AS tname, column_name AS cname, "
           f"data_type AS ctype FROM information_schema.columns")
    if schemas:
        plain, pairs, cats = _split(schemas)
        ors = ([_in("table_schema", plain)] if plain else []) + \
              [f"(table_catalog = {_lit(c)} AND table_schema = {_lit(s)})" for c, s in pairs] + \
              ([_in("table_catalog", cats)] if cats else [])
        where = "(" + " OR ".join(ors) + ")"
    else:
        where = _in("table_schema", _SKIP.get(dialect, _SKIP["generic"]), neg=True)
        if dialect == "postgres":
            where += " AND table_schema NOT LIKE 'pg\\_%'"
        if dialect == "duckdb":
            where += " AND table_catalog NOT IN ('system', 'temp')"
    order = ("table_catalog, " if catalog_col else "") + "table_schema, table_name, ordinal_position"
    return f"{sql} WHERE {where} ORDER BY {order}"


def catalog_sql(dialect: str, schemas: list[str] | None = None, kind: str | None = None) -> str:
    """One read-only SELECT listing (catalog,) schema, table, column and type.

    kind overrides the catalog family when it differs from the SQL dialect
    (Spanner speaks the BigQuery dialect but has its own catalog).
    """
    schemas = list(schemas or [])
    kind = (kind or dialect).lower()
    if kind in ("postgres", "redshift", "mysql", "tsql", "trino", "presto", "athena", "generic"):
        fam = "postgres" if kind == "redshift" else kind
        return _info_schema(fam, schemas, catalog_col=False)
    if kind in ("duckdb", "snowflake", "databricks"):
        return _info_schema(kind, schemas, catalog_col=kind == "duckdb")
    if kind == "sqlite":
        return ("SELECT m.name AS tname, p.name AS cname, p.type AS ctype FROM sqlite_master AS m "
                "JOIN pragma_table_info(m.name) AS p WHERE m.type IN ('table', 'view') "
                "AND m.name NOT LIKE 'sqlite_%' ORDER BY m.name, p.cid")
    if kind == "clickhouse":
        where = _in("database", schemas) if schemas else _in("database", _SKIP["clickhouse"], neg=True)
        return (f"SELECT database AS tschema, table AS tname, name AS cname, type AS ctype FROM system.columns "
                f"WHERE {where} ORDER BY database, table, position")
    if kind == "bigquery":
        if not schemas:
            raise SourceError("BigQuery needs the datasets to read: set schemas: [project.dataset, ...] "
                              "on the connection")
        parts = []
        for s in schemas:
            for piece in s.split("."):
                _lit(piece)
            parts.append(f"SELECT table_catalog AS tcatalog, table_schema AS tschema, table_name AS tname, "
                         f"column_name AS cname, data_type AS ctype, ordinal_position AS pos "
                         f"FROM `{s}`.INFORMATION_SCHEMA.COLUMNS")
        return "SELECT * FROM (" + " UNION ALL ".join(parts) + ") ORDER BY tcatalog, tschema, tname, pos"
    if kind == "spanner":
        where = _in("table_schema", schemas) if schemas else "table_schema = ''"
        return (f"SELECT table_schema AS tschema, table_name AS tname, column_name AS cname, "
                f"spanner_type AS ctype FROM information_schema.columns WHERE {where} "
                f"ORDER BY table_schema, table_name, ordinal_position")
    if kind == "oracle":
        where = (_in("owner", [s.upper() for s in schemas]) if schemas
                 else "owner = SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')")
        return (f"SELECT owner AS tschema, table_name AS tname, column_name AS cname, data_type AS ctype "
                f"FROM all_tab_columns WHERE {where} AND {_in('owner', _ORACLE_SYSTEM, neg=True)} "
                f"ORDER BY owner, table_name, column_id")
    return _info_schema("generic", schemas, catalog_col=False)


def tables_from_catalog(rows: list[dict], dialect: str, default_catalog: str | None = None) -> list[dict]:
    """[{table, columns: [{name, type}]}] from catalog rows.

    Table names are qualified the way queries must write them: schema.table, plus the
    catalog for BigQuery (project.dataset.table, except in the connection's own
    default_catalog project) and when a DuckDB/MotherDuck connection spans several
    databases. BigQuery date shards (events_20210101, ...) collapse into one wildcard
    table (events_*), which BigQuery can query directly.
    """
    rows = [{str(k).lower(): v for k, v in r.items()} for r in rows]
    catalogs = {r.get("tcatalog") for r in rows if r.get("tcatalog")}
    with_catalog = dialect == "bigquery" or len(catalogs) > 1
    tables: "OrderedDict[str, list]" = OrderedDict()
    for r in rows:
        cat = r.get("tcatalog") if with_catalog and r.get("tcatalog") != default_catalog else None
        parts = [cat, r.get("tschema"), r.get("tname")]
        name = ".".join(str(p) for p in parts if p not in (None, ""))
        if not r.get("tname") or not r.get("cname"):
            continue
        tables.setdefault(name, []).append({"name": str(r["cname"]), "type": str(r.get("ctype") or "")})
    if dialect == "bigquery":
        shards: dict[str, list[str]] = {}
        for name in tables:
            m = _SHARD.match(name)
            if m:
                shards.setdefault(m.group(1), []).append(name)
        for prefix, names in shards.items():
            if len(names) > 1:
                cols = tables[sorted(names)[-1]]  # newest shard's columns
                for n in names:
                    del tables[n]
                tables[prefix + "*"] = cols
    return [{"table": t, "columns": c} for t, c in tables.items()]
