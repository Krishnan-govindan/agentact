"""The databases the cross-database tests run on.

SQLite and DuckDB always. Postgres, MySQL, MariaDB and ClickHouse when an admin URL for
them is set (CI sets all four; see .github/workflows/ci.yml):

  ADS_DB_URL           postgresql://user:password@host:5432/ads
  MYSQL_TEST_URL       mysql://root:password@host:3306
  MARIADB_TEST_URL     mysql://root:password@host:3307
  CLICKHOUSE_TEST_URL  http://user:password@host:8123

Each test module gets its own throwaway database (a schema in Postgres), loads the same
rows, and drops it afterwards. Every handle has a DB-API-style `execute(sql)` that returns
something with `description` and `fetchall()`, so one `_run` reads them all.
"""
from __future__ import annotations

import os
import sqlite3
from urllib.parse import unquote, urlsplit

import duckdb

# column kinds -> each database's type
TYPES = {
    "duckdb": {"ts": "TIMESTAMP", "date": "DATE", "text": "TEXT", "money": "DECIMAL(12,2)", "int": "INTEGER"},
    "duckdb_tz": {"ts": "TIMESTAMPTZ", "date": "DATE", "text": "TEXT", "money": "DECIMAL(12,2)", "int": "INTEGER"},
    "sqlite": {"ts": "TEXT", "date": "TEXT", "text": "TEXT", "money": "DECIMAL(12,2)", "int": "INTEGER"},
    "postgres": {"ts": "TIMESTAMPTZ", "date": "DATE", "text": "TEXT", "money": "NUMERIC(12,2)", "int": "INTEGER"},
    "mysql": {"ts": "DATETIME", "date": "DATE", "text": "VARCHAR(255)", "money": "DECIMAL(12,2)", "int": "INT"},
    "clickhouse": {"ts": "DateTime('UTC')", "date": "Date", "text": "String", "money": "Decimal(12,2)",
                   "int": "Int64"},
}
ENV = {"postgres": "ADS_DB_URL", "mysql": "MYSQL_TEST_URL", "mariadb": "MARIADB_TEST_URL",
       "clickhouse": "CLICKHOUSE_TEST_URL"}


class _Result:
    def __init__(self, cols, rows):
        self.description = [(c,) for c in cols]
        self._rows = rows

    def fetchall(self):
        return self._rows


class DB:
    """One database loaded for a test module. `dialect` is what the semantic layer compiles to."""
    name: str
    dialect: str
    types: str
    quote = '"'

    def execute(self, sql):
        raise NotImplementedError

    def _insert(self, table: str, rows: list[tuple]) -> None:
        raise NotImplementedError

    def create(self, table: str, cols: list[tuple[str, str]], rows: list[tuple]) -> None:
        """cols: (name, kind); `ts` values are 'YYYY-MM-DD HH:MM:SS' text in UTC, `date` 'YYYY-MM-DD'."""
        t = TYPES[self.types]
        q = self.quote
        self.execute(f"CREATE TABLE {table} ({', '.join(f'{q}{n}{q} {t[k]}' for n, k in cols)})"
                     + self._engine())
        ts = [i for i, (_n, k) in enumerate(cols) if k == "ts"]
        self._insert(table, [tuple(self._ts(v) if i in ts else v for i, v in enumerate(r)) for r in rows])

    def _engine(self) -> str:
        return ""

    def _ts(self, v: str):
        return v

    def time_zone(self, tz: str | None) -> None:
        """Read in another session time zone (None: back to UTC)."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class Duck(DB):
    dialect = "duckdb"

    def __init__(self, name="duckdb", tz_column=False):
        self.name, self.types = name, "duckdb_tz" if tz_column else "duckdb"
        self.con = duckdb.connect()
        self.time_zone(None)

    def execute(self, sql):
        return self.con.execute(sql)

    def _ts(self, v):
        return v + "+00" if self.types == "duckdb_tz" else v

    def _insert(self, table, rows):
        self.con.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(rows[0]))})", rows)

    def time_zone(self, tz):
        self.con.execute(f"SET TimeZone = '{tz or 'UTC'}'")


class Lite(DB):
    name = dialect = types = "sqlite"

    def __init__(self, path):
        self.con = sqlite3.connect(path)

    def execute(self, sql):
        return self.con.execute(sql)

    def _insert(self, table, rows):
        self.con.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(rows[0]))})", rows)


class Postgres(DB):
    name = dialect = types = "postgres"

    def __init__(self, url, schema=None):
        """schema None: just connect (to read what something else loaded)."""
        import psycopg

        self.con, self.schema = psycopg.connect(url, autocommit=True), schema
        if schema:
            self.con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            self.con.execute(f"CREATE SCHEMA {schema}")
            self.con.execute(f"SET search_path TO {schema}")
        self.time_zone(None)

    def execute(self, sql):
        return self.con.execute(sql)

    def _insert(self, table, rows):
        with self.con.cursor() as cur:
            cur.executemany(f"INSERT INTO {table} VALUES ({', '.join(['%s'] * len(rows[0]))})", rows)

    def time_zone(self, tz):
        self.con.execute(f"SET TIME ZONE '{tz or 'UTC'}'")

    def close(self):
        if self.schema:
            self.con.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.con.close()


class MySQL(DB):
    """MySQL or MariaDB (both compile as the mysql dialect)."""
    dialect = types = "mysql"
    quote = "`"

    def __init__(self, url, database, name="mysql", fresh=True):
        """fresh: start from an empty database; otherwise read what is there. Dropped on close."""
        import pymysql

        u = urlsplit(url)
        self.name, self.database = name, database
        self.con = pymysql.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or "root"),
                                   password=unquote(u.password or ""), autocommit=True, charset="utf8mb4")
        if fresh:
            self.execute(f"DROP DATABASE IF EXISTS `{database}`")
            self.execute(f"CREATE DATABASE `{database}`")
        self.con.select_db(database)
        self.time_zone(None)

    def execute(self, sql):
        cur = self.con.cursor()
        cur.execute(sql)  # no args: PyMySQL leaves % alone (DATE_FORMAT needs it)
        return cur

    def _insert(self, table, rows):
        with self.con.cursor() as cur:
            cur.executemany(f"INSERT INTO {table} VALUES ({', '.join(['%s'] * len(rows[0]))})", rows)

    def time_zone(self, tz):
        # named zones need MySQL's tz tables, which CI images don't load; an offset is enough here
        offset = {None: "+00:00", "America/Los_Angeles": "-08:00"}.get(tz, tz)
        self.execute(f"SET time_zone = '{offset}'")

    def close(self):
        self.execute(f"DROP DATABASE IF EXISTS `{self.database}`")
        self.con.close()


class ClickHouse(DB):
    name = dialect = types = "clickhouse"
    quote = "`"

    def __init__(self, url, database, fresh=True):
        """fresh: start from an empty database; otherwise read what is there. Dropped on close."""
        import httpx

        u = urlsplit(url)
        self.http = httpx.Client(base_url=f"{u.scheme}://{u.hostname}:{u.port or 8123}",
                                 auth=(unquote(u.username or "default"), unquote(u.password or "")), timeout=60)
        self.database = None
        self.settings = {"output_format_json_quote_64bit_integers": 0, "output_format_json_quote_decimals": 0,
                         "default_format": "JSONCompact"}
        if fresh:
            self.execute(f"DROP DATABASE IF EXISTS {database}")
            self.execute(f"CREATE DATABASE {database}")
        self.database = database

    def _post(self, sql: str, params: dict, body: str | None = None):
        r = self.http.post("/", params=params, content=(body if body is not None else sql).encode())
        if r.status_code != 200:
            raise RuntimeError(f"ClickHouse: {r.text.strip()[:500]}\n{sql}")
        return r

    def execute(self, sql):
        params = {**self.settings, **({"database": self.database} if self.database else {})}
        r = self._post(sql, params)
        if not r.text.strip():
            return _Result([], [])
        out = r.json()
        return _Result([m["name"] for m in out["meta"]], [tuple(row) for row in out["data"]])

    def _engine(self):
        return " ENGINE = MergeTree ORDER BY tuple()"

    def _insert(self, table, rows):
        def cell(v):
            return "\\N" if v is None else str(v).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")

        body = "".join("\t".join(cell(v) for v in r) + "\n" for r in rows)
        self._post(f"INSERT INTO {table} FORMAT TabSeparated",
                   {"database": self.database, "query": f"INSERT INTO {table} FORMAT TabSeparated"}, body)

    def time_zone(self, tz):
        if tz:
            self.settings["session_timezone"] = tz
        else:
            self.settings.pop("session_timezone", None)

    def close(self):
        db, self.database = self.database, None
        self.execute(f"DROP DATABASE IF EXISTS {db}")
        self.http.close()


def open_all(tag: str, tmp_dir, tz_column_duckdb: bool = False) -> dict[str, DB]:
    """Every database this run can reach, each with a fresh database named after `tag`."""
    out: dict[str, DB] = {"duckdb": Duck(), "sqlite": Lite(tmp_dir / f"{tag}.sqlite")}
    if tz_column_duckdb:
        out["duckdb_tz"] = Duck("duckdb_tz", tz_column=True)
    if os.environ.get(ENV["postgres"], "").startswith("postgres"):
        out["postgres"] = Postgres(os.environ[ENV["postgres"]], f"agentact_{tag}")
    for name in ("mysql", "mariadb"):
        if os.environ.get(ENV[name]):
            out[name] = MySQL(os.environ[ENV[name]], f"agentact_{tag}", name)
    if os.environ.get(ENV["clickhouse"]):
        out["clickhouse"] = ClickHouse(os.environ[ENV["clickhouse"]], f"agentact_{tag}")
    return out


def load_targets(database: str) -> list[tuple[str, callable, str]]:
    """For the loader test: (target URL for `cli load-public`, a reader, table prefix) for each
    server database this run can reach. Readers drop the database when closed (not Postgres)."""
    out = []
    pg = os.environ.get(ENV["postgres"], "")
    if pg.startswith("postgres"):
        url = pg.rsplit("/", 1)[0] + "/" + database
        out.append((url, lambda url=url: Postgres(url), "criteo."))
    for name in ("mysql", "mariadb"):
        url = os.environ.get(ENV[name])
        if url:
            target = f"{name}://" + url.split("://", 1)[1].rstrip("/") + "/" + database
            out.append((target, lambda url=url, name=name: MySQL(url, database, name, fresh=False), ""))
    url = os.environ.get(ENV["clickhouse"])
    if url:
        target = "clickhouse://" + url.split("://", 1)[1].rstrip("/") + "/" + database
        out.append((target, lambda url=url: ClickHouse(url, database, fresh=False), ""))
    return out


def close_all(dbs: dict[str, DB]) -> None:
    for db in dbs.values():
        try:
            db.close()
        except Exception:
            pass


def same(a: list, b: list) -> bool:
    """Normalized row lists agree. A rounded value may differ by one unit in its last place:
    ROUND at an exact tie (x.xx5) goes half-even on some databases and half-up on others."""
    if len(a) != len(b):
        return False
    for ra, rb in zip(a, b):
        if len(ra) != len(rb):
            return False
        for (ka, va), (kb, vb) in zip(ra, rb):
            if ka != kb:
                return False
            if isinstance(va, float) and isinstance(vb, float):
                d = abs(va - vb)
                if not (d < 1e-9 or abs(d - 0.01) < 1e-9 or abs(d - 0.0001) < 1e-9):
                    return False
            elif va != vb:
                return False
    return True
