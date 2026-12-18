"""Write a prepared dataset (tables in an in-memory DuckDB) into a database, by URL.

  duckdb:///abs/path.duckdb      a file the MotherDuck MCP server can read (DuckDB 1.5 format)
  sqlite:///abs/path.sqlite
  postgres://user@host:5432/criteo        (the database is created if missing; schema criteo)
  mysql://user@host:3306/criteo           (the database is the schema); also mariadb://
  clickhouse://user@host:8123/criteo      (HTTP interface; ?secure=true for HTTPS)
  sqlserver://user@host:1433/criteo       (database created if missing; schema criteo)

Passwords: in the URL, or better `?password_env=VAR` so they stay out of process lists.
Optionally a read-only user is created (or its password reset) with SELECT on the data
only: that is the account AgentAct's MCP presets should use.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import duckdb

TABLES: dict[str, list[tuple[str, str]]] = {
    "ad_hourly": [("event_hour", "ts"), ("campaign_ref", "text"), ("channel", "text"), ("impressions", "int"),
                  ("clicks", "int"), ("spend", "float"), ("conversions", "int"), ("revenue", "float")],
    "campaigns": [("campaign_ref", "text"), ("campaign_name", "text"), ("channel", "text"), ("objective", "text"),
                  ("status", "text"), ("impressions_30d", "int")],
    "dataset_info": [("key", "text"), ("value", "long")],
}
ORDER_BY = {"ad_hourly": "campaign_ref, event_hour", "campaigns": "campaign_ref", "dataset_info": "key"}
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_PASSWORD = re.compile(r"^[A-Za-z0-9]{12,64}$")


class TargetError(RuntimeError):
    pass


def check_readonly(user: str, password: str) -> None:
    """One rule that suits every engine (SQL Server's policy, URL-safe in DSNs)."""
    if not _NAME.match(user):
        raise TargetError(f"read-only user name {user!r}: letters, digits and _ only")
    if not (_PASSWORD.match(password) and re.search(r"[a-z]", password) and re.search(r"[A-Z]", password)
            and re.search(r"\d", password)):
        raise TargetError("read-only password: 12-64 letters and digits, with upper case, lower case and a digit")


class Target:
    def __init__(self, url: str):
        self.url = url
        u = urlsplit(url)
        self.scheme = u.scheme.lower()
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        self.query = q
        self.host, self.port = u.hostname, u.port
        self.user = unquote(u.username or "")
        self.password = os.environ.get(q["password_env"], "") if q.get("password_env") else unquote(u.password or "")
        if q.get("password_env") and q["password_env"] not in os.environ:
            raise TargetError(f"{self.display()}: env var {q['password_env']} is not set")
        self.path = unquote(u.path or "")
        self.database = self.path.strip("/") or "criteo"
        # a DuckDB file's name is already a catalog (criteo.duckdb -> criteo), so use its main schema there
        self.schema = q.get("schema", "main" if self.scheme == "duckdb" else "criteo")
        for name in (self.database, self.schema):
            if self.scheme not in ("duckdb", "sqlite") and not _NAME.match(name):
                raise TargetError(f"{self.display()}: {name!r} is not a plain database/schema name")

    def display(self) -> str:
        """The URL without any password."""
        u = urlsplit(self.url)
        netloc = (f"{u.username}@" if u.username else "") + (u.hostname or "") + (f":{u.port}" if u.port else "")
        return f"{u.scheme}://{netloc}{u.path}"


def _rows(con, table: str, ts_as: str = "datetime"):
    cols = TABLES[table]
    sel = []
    for name, kind in cols:
        if kind == "ts" and ts_as == "text":
            sel.append(f"strftime({name}, '%Y-%m-%d %H:%M:%S') AS {name}")
        else:
            sel.append(name)
    rows = con.execute(f"SELECT {', '.join(sel)} FROM {table} ORDER BY {ORDER_BY[table]}").fetchall()
    if ts_as == "utc":
        i = [k for _, k in cols].index("ts") if any(k == "ts" for _, k in cols) else None
        if i is not None:
            rows = [r[:i] + (r[i].replace(tzinfo=timezone.utc),) + r[i + 1:] for r in rows]
    return rows


def _ddl(table: str, types: dict[str, str], qualified: str, extra: str = "", quote: str = "") -> str:
    """quote: "`" (MySQL) or "[]" (SQL Server), where `key` is a reserved word."""
    q = (lambda n: f"{quote[0]}{n}{quote[-1]}") if quote else (lambda n: n)
    cols = ", ".join(f"{q(n)} {types[k]}" for n, k in TABLES[table])
    return f"CREATE TABLE {qualified} ({cols}){extra}"


# ---- DuckDB and SQLite: files, written next to the target and swapped in -------------------------

def _duckdb(con, t: Target, ro) -> str:
    path = Path(t.path)
    tmp = path.with_suffix(path.suffix + ".loading")
    tmp.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"ATTACH '{str(tmp).replace(chr(39), chr(39) * 2)}' AS out (STORAGE_VERSION 'v1.5.0')")
    try:
        con.execute(f"CREATE SCHEMA IF NOT EXISTS out.{t.schema}")
        for table in TABLES:
            con.execute(f"CREATE TABLE out.{t.schema}.{table} AS SELECT * FROM {table} ORDER BY {ORDER_BY[table]}")
    finally:
        con.execute("DETACH out")
    tmp.replace(path)
    return f"{t.schema}.ad_hourly in {path} (DuckDB 1.5 format; open it read-only)"


def _sqlite(con, t: Target, ro) -> str:
    path = Path(t.path)
    tmp = path.with_suffix(path.suffix + ".loading")
    tmp.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    types = {"ts": "TEXT", "text": "TEXT", "long": "TEXT", "int": "INTEGER", "float": "REAL"}
    lite = sqlite3.connect(tmp)
    try:
        for table, cols in TABLES.items():
            lite.execute(_ddl(table, types, table))
            lite.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(cols))})", _rows(con, table, "text"))
        lite.execute("CREATE INDEX ad_hourly_time ON ad_hourly (event_hour)")
        lite.execute("CREATE UNIQUE INDEX campaigns_ref ON campaigns (campaign_ref)")
        lite.commit()
    finally:
        lite.close()
    tmp.replace(path)
    return f"ad_hourly in {path} (times are UTC text)"


# ---- Postgres ----------------------------------------------------------------------------------

def _postgres(con, t: Target, ro) -> str:
    import psycopg
    from psycopg import sql

    def connect(dbname):
        return psycopg.connect(host=t.host, port=t.port or 5432, user=t.user, password=t.password or None,
                               dbname=dbname, connect_timeout=10, sslmode=t.query.get("sslmode", "prefer"))

    try:
        conn = connect(t.database)
    except psycopg.OperationalError as exc:
        if "does not exist" not in str(exc):
            raise
        with connect("postgres") as admin:
            admin.autocommit = True
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(t.database)))
        conn = connect(t.database)
    types = {"ts": "timestamptz", "text": "text", "long": "text", "int": "bigint", "float": "double precision"}
    s = t.schema
    with conn:
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(s)))
        with conn.cursor() as cur:
            for table, cols in TABLES.items():
                cur.execute(f"DROP TABLE IF EXISTS {s}.{table}")
                cur.execute(_ddl(table, types, f"{s}.{table}"))
                with cur.copy(f"COPY {s}.{table} ({', '.join(c for c, _ in cols)}) FROM STDIN") as cp:
                    for row in _rows(con, table, "utc"):
                        cp.write_row(row)
            cur.execute(f"CREATE INDEX ON {s}.ad_hourly (event_hour)")
            cur.execute(f"ALTER TABLE {s}.campaigns ADD PRIMARY KEY (campaign_ref)")
            if ro:
                user, pw = ro
                ident, lit = sql.Identifier(user), sql.Literal(pw)
                exists = cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
                cur.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}" if exists else
                                    "CREATE ROLE {} WITH LOGIN PASSWORD {}").format(ident, lit))
                cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(t.database), ident))
                cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(s), ident))
                cur.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(sql.Identifier(s), ident))
    conn.close()
    return f"{t.database} database, {s}.ad_hourly" + (f"; read-only user {ro[0]}" if ro else "")


# ---- MySQL / MariaDB ----------------------------------------------------------------------------

def _mysql(con, t: Target, ro) -> str:
    try:
        import pymysql
    except ImportError as exc:
        raise TargetError("loading into MySQL/MariaDB needs PyMySQL: pip install -r requirements-data.txt") from exc
    types = {"ts": "DATETIME", "text": "VARCHAR(255)", "long": "TEXT", "int": "BIGINT", "float": "DOUBLE"}
    db = t.database
    conn = pymysql.connect(host=t.host, port=t.port or 3306, user=t.user, password=t.password, autocommit=False,
                           connect_timeout=10, charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db}`")
            cur.execute(f"USE `{db}`")
            for table, cols in TABLES.items():
                cur.execute(f"DROP TABLE IF EXISTS `{table}`")
                cur.execute(_ddl(table, types, f"`{table}`", " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4", quote="`"))
                rows = _rows(con, table)
                ins = f"INSERT INTO `{table}` VALUES ({', '.join(['%s'] * len(cols))})"
                for i in range(0, len(rows), 5000):
                    cur.executemany(ins, rows[i:i + 5000])
            cur.execute("CREATE INDEX ad_hourly_time ON ad_hourly (event_hour)")
            # MariaDB joins with nested loops: without this key a 30-day chart took 13 s instead of 1
            cur.execute("ALTER TABLE campaigns ADD PRIMARY KEY (campaign_ref)")
            if ro:
                user, pw = ro
                cur.execute("CREATE USER IF NOT EXISTS %s@'%%' IDENTIFIED BY %s", (user, pw))
                cur.execute("ALTER USER %s@'%%' IDENTIFIED BY %s", (user, pw))
                cur.execute(f"GRANT SELECT ON `{db}`.* TO %s@'%%'", (user,))
        conn.commit()
    finally:
        conn.close()
    return f"{db}.ad_hourly" + (f"; read-only user {ro[0]}" if ro else "")


# ---- ClickHouse (HTTP interface, no extra driver) -----------------------------------------------

def _tsv(v) -> str:
    if v is None:
        return "\\N"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def _clickhouse(con, t: Target, ro) -> str:
    import httpx

    secure = t.query.get("secure", "false").lower() == "true"
    base = f"{'https' if secure else 'http'}://{t.host}:{t.port or (8443 if secure else 8123)}/"
    auth = (t.user or "default", t.password or "")

    def run(q: str, body: str | None = None):
        r = httpx.post(base, params={"query": q} if body is not None else None,
                       content=(body if body is not None else q).encode(), auth=auth, timeout=300)
        if r.status_code != 200:
            raise TargetError(f"ClickHouse: {r.text.strip()[:300]}")
        return r.text

    types = {"ts": "DateTime('UTC')", "text": "String", "long": "String", "int": "UInt64", "float": "Float64"}
    db = t.database
    run(f"CREATE DATABASE IF NOT EXISTS {db}")
    for table in TABLES:
        run(f"DROP TABLE IF EXISTS {db}.{table}")
        run(_ddl(table, types, f"{db}.{table}", f" ENGINE = MergeTree ORDER BY ({ORDER_BY[table]})"))
        rows = _rows(con, table)
        for i in range(0, len(rows), 100_000):
            body = "\n".join("\t".join(_tsv(v) for v in r) for r in rows[i:i + 100_000]) + "\n"
            run(f"INSERT INTO {db}.{table} FORMAT TabSeparated", body)
    if ro:
        user, pw = ro
        run(f"CREATE USER IF NOT EXISTS {user} IDENTIFIED BY '{pw}' SETTINGS readonly = 2")
        run(f"ALTER USER {user} IDENTIFIED BY '{pw}' SETTINGS readonly = 2")
        run(f"GRANT SELECT ON {db}.* TO {user}")
    return f"{db}.ad_hourly" + (f"; read-only user {ro[0]}" if ro else "")


# ---- SQL Server ---------------------------------------------------------------------------------

def _mssql_lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, datetime):
        return "'" + v.strftime("%Y-%m-%dT%H:%M:%S") + "'"
    if isinstance(v, (int, float)):
        return repr(v)
    return "N'" + str(v).replace("'", "''") + "'"


def _sqlserver(con, t: Target, ro) -> str:
    try:
        import pymssql
    except ImportError as exc:
        raise TargetError("loading into SQL Server needs pymssql: pip install -r requirements-data.txt "
                          "(wheels exist for Linux; use the Docker loader on Apple Silicon)") from exc
    db, s = t.database, t.schema

    def connect(database):
        return pymssql.connect(server=t.host, port=str(t.port or 1433), user=t.user, password=t.password,
                               database=database, login_timeout=15, autocommit=True)

    with connect("master") as master:
        master.cursor().execute(f"IF DB_ID(N'{db}') IS NULL CREATE DATABASE [{db}]")
        if ro:
            user, pw = ro
            master.cursor().execute(f"IF SUSER_ID(N'{user}') IS NULL CREATE LOGIN [{user}] WITH PASSWORD = N'{pw}' "
                                    f"ELSE ALTER LOGIN [{user}] WITH PASSWORD = N'{pw}'")
    types = {"ts": "DATETIME2(0)", "text": "NVARCHAR(255)", "long": "NVARCHAR(MAX)", "int": "BIGINT", "float": "FLOAT"}
    with connect(db) as conn:
        cur = conn.cursor()
        cur.execute(f"IF SCHEMA_ID(N'{s}') IS NULL EXEC('CREATE SCHEMA [{s}]')")
        for table in TABLES:
            cur.execute(f"DROP TABLE IF EXISTS [{s}].[{table}]")
            cur.execute(_ddl(table, types, f"[{s}].[{table}]", quote="[]"))
            rows = _rows(con, table)
            for i in range(0, len(rows), 1000):  # SQL Server takes at most 1000 rows per VALUES list
                values = ",".join("(" + ",".join(_mssql_lit(v) for v in r) + ")" for r in rows[i:i + 1000])
                cur.execute(f"INSERT INTO [{s}].[{table}] VALUES {values}")
        cur.execute(f"CREATE INDEX ad_hourly_time ON [{s}].[ad_hourly] (event_hour)")
        cur.execute(f"ALTER TABLE [{s}].[campaigns] ADD CONSTRAINT campaigns_pk PRIMARY KEY (campaign_ref)")
        if ro:
            user = ro[0]
            cur.execute(f"IF USER_ID(N'{user}') IS NULL CREATE USER [{user}] FOR LOGIN [{user}]")
            cur.execute(f"ALTER ROLE db_datareader ADD MEMBER [{user}]")
    return f"{db} database, {s}.ad_hourly" + (f"; read-only user {ro[0]}" if ro else "")


WRITERS = {"duckdb": _duckdb, "sqlite": _sqlite, "postgres": _postgres, "postgresql": _postgres,
           "mysql": _mysql, "mariadb": _mysql, "clickhouse": _clickhouse, "sqlserver": _sqlserver,
           "mssql": _sqlserver}


def write(con: duckdb.DuckDBPyConnection, url: str, readonly: tuple[str, str] | None = None) -> str:
    t = Target(url)
    fn = WRITERS.get(t.scheme)
    if not fn:
        raise TargetError(f"unknown target {t.scheme}://; use one of {', '.join(sorted(WRITERS))}")
    if readonly:
        check_readonly(*readonly)
    t0 = time.monotonic()
    where = fn(con, t, readonly if t.scheme not in ("duckdb", "sqlite") else None)
    n = con.execute("SELECT count(*) FROM ad_hourly").fetchone()[0]
    return f"{t.display()}: {n:,} rows -> {where} ({time.monotonic() - t0:.1f}s)"
