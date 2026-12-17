"""Schema through the catalog: one read-only SELECT per dialect, tables named the way queries need."""
import sqlite3

import duckdb
import pytest

from agentact.sources import SourceError, guard_sql
from agentact.sources.catalog import catalog_sql, tables_from_catalog

DIALECTS = ["postgres", "mysql", "tsql", "sqlite", "duckdb", "clickhouse", "snowflake", "oracle", "trino",
            "redshift"]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_catalog_sql_is_one_safe_select(dialect):
    guard_sql(catalog_sql(dialect), "postgres" if dialect == "redshift" else dialect)
    if dialect not in ("sqlite",):
        sql = catalog_sql(dialect, ["ads", "mart"])
        guard_sql(sql, "postgres" if dialect == "redshift" else dialect)
        assert "'ads'" in sql or "'ADS'" in sql


def test_bigquery_and_spanner():
    sql = catalog_sql("bigquery", ["bigquery-public-data.ga4_obfuscated_sample_ecommerce", "proj.ds"])
    guard_sql(sql, "bigquery")
    assert "`bigquery-public-data.ga4_obfuscated_sample_ecommerce`.INFORMATION_SCHEMA.COLUMNS" in sql
    with pytest.raises(SourceError):
        catalog_sql("bigquery")  # BigQuery needs datasets
    guard_sql(catalog_sql("bigquery", kind="spanner"), "bigquery")


@pytest.mark.parametrize("bad", ["x'; DROP TABLE t; --", "a b", "ads)"])
def test_schema_names_are_checked(bad):
    with pytest.raises(SourceError):
        catalog_sql("postgres", [bad])


def test_tables_are_qualified_and_upper_case_keys_read():
    rows = [{"TSCHEMA": "PUBLIC", "TNAME": "ORDERS", "CNAME": "ID", "CTYPE": "NUMBER"},
            {"TSCHEMA": "PUBLIC", "TNAME": "ORDERS", "CNAME": "AMOUNT", "CTYPE": "NUMBER"}]
    assert tables_from_catalog(rows, "snowflake") == [
        {"table": "PUBLIC.ORDERS", "columns": [{"name": "ID", "type": "NUMBER"}, {"name": "AMOUNT", "type": "NUMBER"}]}]


def test_duckdb_adds_the_catalog_only_when_there_are_several():
    one = [{"tcatalog": "shop", "tschema": "main", "tname": "t", "cname": "a", "ctype": "INT"}]
    two = one + [{"tcatalog": "sample_data", "tschema": "nyc", "tname": "taxi", "cname": "fare", "ctype": "DOUBLE"}]
    assert [t["table"] for t in tables_from_catalog(one, "duckdb")] == ["main.t"]
    assert [t["table"] for t in tables_from_catalog(two, "duckdb")] == ["shop.main.t", "sample_data.nyc.taxi"]


def test_bigquery_date_shards_collapse_to_a_wildcard():
    rows = [{"tcatalog": "p", "tschema": "ga4", "tname": f"events_2021010{d}", "cname": "event_name", "ctype": "STRING"}
            for d in (1, 2, 3)] + [{"tcatalog": "p", "tschema": "ga4", "tname": "users", "cname": "id", "ctype": "INT64"}]
    assert [t["table"] for t in tables_from_catalog(rows, "bigquery")] == ["p.ga4.users", "p.ga4.events_*"]


def _schema_rows(cur):
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def test_catalog_sql_runs_on_sqlite_and_duckdb(tmp_path):
    lite = sqlite3.connect(tmp_path / "x.sqlite")
    lite.execute("CREATE TABLE ad_stats (hour TEXT, spend REAL)")
    lite.execute("CREATE VIEW v AS SELECT hour FROM ad_stats")
    t = tables_from_catalog(_schema_rows(lite.execute(catalog_sql("sqlite"))), "sqlite")
    assert t == [{"table": "ad_stats", "columns": [{"name": "hour", "type": "TEXT"}, {"name": "spend", "type": "REAL"}]},
                 {"table": "v", "columns": [{"name": "hour", "type": "TEXT"}]}]

    duck = duckdb.connect(str(tmp_path / "x.duckdb"))
    duck.execute("CREATE SCHEMA ads; CREATE TABLE ads.ad_stats (hour TIMESTAMP, spend DOUBLE)")
    t = tables_from_catalog(_schema_rows(duck.execute(catalog_sql("duckdb"))), "duckdb")
    assert t == [{"table": "ads.ad_stats", "columns": [{"name": "hour", "type": "TIMESTAMP"},
                                                       {"name": "spend", "type": "DOUBLE"}]}]


def test_bigquery_own_project_tables_are_dataset_dot_table():
    rows = [{"tcatalog": "my-proj", "tschema": "agentact", "tname": "ga4_hourly", "cname": "spend", "ctype": "FLOAT64"},
            {"tcatalog": "bigquery-public-data", "tschema": "ga4", "tname": "users", "cname": "id", "ctype": "INT64"}]
    assert [t["table"] for t in tables_from_catalog(rows, "bigquery", "my-proj")] == [
        "agentact.ga4_hourly", "bigquery-public-data.ga4.users"]
