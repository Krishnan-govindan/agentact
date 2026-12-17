"""The SQL the semantic layer writes runs, and gives the same answers, on every database we can run here.

Identical data goes into SQLite and DuckDB (and Postgres when ADS_DB_URL is set, as in CI);
every order, investigation, overview and chart query compiles for each dialect, runs,
and must match DuckDB's answer. Dialects we cannot run here (SQL Server, Oracle, MySQL,
BigQuery, Snowflake, ClickHouse) must at least parse back in their own dialect.
"""
import datetime as dt
import os
import sqlite3
from decimal import Decimal

import duckdb
import pytest
import sqlglot

from agentact import orders as od, semantic as sem
from agentact.sources import guard_sql
from agentact.sql_dialects import transpile

METRICS = sem.parse(sem.default_metric_records())["metrics"]
MP = sem.Mapping(id="MAP-t", connection="t", table="ad_insights", time="event_hour", entity="campaign_ref",
                 entity_table="campaigns", entity_key="campaign_ref", name_col="campaign_name",
                 status_col="status", channel_col="platform", objective_col="objective",
                 measures={"spend": "cost_usd", "impressions": "impr", "clicks": "clicks",
                           "conversions": "purchases", "revenue": "purchase_value"})
CAMPAIGNS = [("c_meta", "Meta prospecting", "active", "meta", "sales"),
             ("c_google", "Google generic", "active", "google", "sales"),
             ("c_yt", "YouTube brand", "paused", "youtube", "awareness")]
HOURS = 24 * 45


def _rows():
    now = dt.datetime.now(dt.UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    out = []
    for h in range(HOURS):
        for i, (ref, *_rest) in enumerate(CAMPAIGNS):
            k = h * 3 + i
            clicks = 10 + k * 7 % 17
            purchases = 0 if k % 5 == 0 else k % 4
            out.append(((now - dt.timedelta(hours=h, minutes=-20)).strftime("%Y-%m-%d %H:%M:%S"), ref,
                        round(10 + k * 13 % 29 + (k % 7) / 4, 2), 900 + k * 37 % 500, clicks, purchases,
                        round(purchases * 25.5, 2)))
    return out


def _queries():
    q = {}
    for name, metric, op, threshold, window, scope in [
            ("order_cpa", "cpa", ">", 15, 2, {"channel": "google"}), ("order_ctr", "ctr", "<", 0.5, 24, {}),
            ("order_cvr", "cvr", ">", 0.01, 72, {}), ("order_roas", "roas", "<", 100, 6, {})]:
        o = od.Order(id="SO-1", metric=metric, window_hours=window, op=op, threshold=threshold, actions=[],
                     scope=scope)
        q[name] = lambda d, o=o, m=metric: sem.compile_order(o, METRICS[m], MP, d)
    q["facts"] = lambda d: sem.facts_sql(MP, 2, d)
    q["overview"] = lambda d: sem.overview_sql(MP, METRICS["ctr"], 24, d)
    specs = {"post": {"metrics": ["spend", "conversions"], "by": "channel", "window_hours": 720,
                      "compare": "previous_period",
                      "flag": {"metric": None, "op": "<", "threshold": 2, "threshold_unit": "percent"}},
             "by_hour": {"metrics": ["spend", "ctr"], "by": "hour", "window_hours": 48},
             "by_day": {"metrics": ["cpa", "roas"], "by": "day", "window_hours": 720, "compare": "previous_period"},
             "by_week": {"metrics": ["spend", "cvr"], "by": "week", "window_hours": 1000},
             "by_campaign": {"metrics": ["cpm", "cpc"], "by": "campaign", "window_hours": 168,
                             "filters": {"channel": "meta"}},
             "total": {"metrics": ["spend", "roas"], "by": "total", "window_hours": 168}}
    for name, spec in specs.items():
        v, notes = sem.build_view(spec, METRICS, "V-1")
        assert v is not None, notes
        q["view_" + name] = lambda d, v=v: sem.view_sql(v, MP, METRICS, d)
    return q


QUERIES = _queries()


def _norm(rows):
    def n(v):
        if isinstance(v, (dt.datetime, dt.date)):
            v = v.astimezone(dt.UTC).replace(tzinfo=None) if getattr(v, "tzinfo", None) else v
            return v.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(v, bytes):  # psycopg on a SQL_ASCII database
            return v.decode()
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, (Decimal, float)):
            return round(float(v), 4)
        return v
    return sorted((tuple((k.lower(), n(v)) for k, v in r.items()) for r in rows), key=repr)


@pytest.fixture(scope="module")
def dbs(tmp_path_factory):
    rows = _rows()
    duck = duckdb.connect()
    duck.execute("SET TimeZone = 'UTC'")
    lite = sqlite3.connect(tmp_path_factory.mktemp("lite") / "t.sqlite")
    for con, ts in ((duck, "TIMESTAMP"), (lite, "TEXT")):
        con.execute("CREATE TABLE campaigns (campaign_ref TEXT, campaign_name TEXT, status TEXT, platform TEXT, "
                    "objective TEXT)")
        con.execute(f"CREATE TABLE ad_insights (event_hour {ts}, campaign_ref TEXT, cost_usd DECIMAL(12,2), "
                    "impr INTEGER, clicks INTEGER, purchases INTEGER, purchase_value DECIMAL(12,2))")
        con.executemany("INSERT INTO campaigns VALUES (?, ?, ?, ?, ?)", CAMPAIGNS)
        con.executemany("INSERT INTO ad_insights VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    out = {"duckdb": duck, "sqlite": lite}
    pg = None
    if os.environ.get("ADS_DB_URL", "").startswith("postgres"):
        import psycopg

        pg = psycopg.connect(os.environ["ADS_DB_URL"], autocommit=True)
        pg.execute("SET TIME ZONE 'UTC'")
        pg.execute("DROP SCHEMA IF EXISTS agentact_dialect_test CASCADE")
        pg.execute("CREATE SCHEMA agentact_dialect_test")
        pg.execute("SET search_path TO agentact_dialect_test")
        pg.execute("CREATE TABLE campaigns (campaign_ref TEXT, campaign_name TEXT, status TEXT, platform TEXT, "
                   "objective TEXT)")
        pg.execute("CREATE TABLE ad_insights (event_hour TIMESTAMPTZ, campaign_ref TEXT, cost_usd NUMERIC(12,2), "
                   "impr INTEGER, clicks INTEGER, purchases INTEGER, purchase_value NUMERIC(12,2))")
        with pg.cursor() as cur:
            cur.executemany("INSERT INTO campaigns VALUES (%s, %s, %s, %s, %s)", CAMPAIGNS)
            cur.executemany("INSERT INTO ad_insights VALUES (%s::timestamp AT TIME ZONE 'UTC', %s, %s, %s, %s, %s, %s)",
                            rows)
        out["postgres"] = pg
    yield out
    if pg is not None:
        pg.execute("DROP SCHEMA agentact_dialect_test CASCADE")
        pg.close()


def _run(con, sql):
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


@pytest.mark.parametrize("query", list(QUERIES))
def test_same_answers_on_every_database(dbs, query):
    truth = _norm(_run(dbs["duckdb"], QUERIES[query]("duckdb")))
    assert truth, f"{query} returned no rows on DuckDB; the fixture data should trip it"
    for name in ("sqlite", "postgres"):
        if name in dbs:
            sql = QUERIES[query](name)
            guard_sql(sql, name)
            assert _norm(_run(dbs[name], sql)) == truth, f"{name} differs on {query}:\n{sql}"


@pytest.mark.parametrize("dialect", ["tsql", "oracle", "mysql", "bigquery", "snowflake", "clickhouse", "trino"])
def test_compiles_for_databases_we_cannot_run_here(dialect):
    for name, make in QUERIES.items():
        sql = make(dialect)
        guard_sql(sql, dialect)
        sqlglot.parse_one(sql, read=dialect)
        low = sql.lower()
        assert "timestamp_trunc" not in low or dialect == "bigquery", f"{name}: no TIMESTAMP_TRUNC in {dialect}"
        if dialect == "tsql":
            assert "interval" not in low, f"{name}: SQL Server has no INTERVAL:\n{sql}"
        if dialect == "oracle":
            assert "hours" not in low, f"{name}: Oracle wants HOUR / NUMTODSINTERVAL:\n{sql}"


def test_ctr_is_a_fraction_not_zero(dbs):
    rows = _run(dbs["sqlite"], QUERIES["order_ctr"]("sqlite"))
    assert rows and all(0 < r["value"] < 0.1 for r in rows), rows
