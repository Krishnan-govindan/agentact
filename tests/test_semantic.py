"""Semantic layer: records parse, unsafe input is refused, orders compile for several dialects."""
import pytest

from agentact import orders as od, semantic as sem

MP = sem.Mapping(id="MAP-x", connection="x", table="ads.ad_insights", time="event_hour", entity="campaign_ref",
                 entity_table="ads.campaigns", entity_key="campaign_ref", name_col="campaign_name",
                 status_col="status", channel_col="platform", objective_col="objective",
                 measures={"spend": "cost_usd", "impressions": "impr", "clicks": "clicks",
                           "conversions": "purchases", "revenue": "purchase_value"})


def test_default_metrics_parse():
    m = sem.parse(sem.default_metric_records())["metrics"]
    assert {"cpa", "cpm", "roas", "ctr", "conversions"} <= set(m)
    assert m["cpa"].undefined_breaches and not m["cpm"].undefined_breaches


def test_newest_version_wins():
    recs = sem.default_metric_records() + [sem.render_metric(
        sem.Metric(id="cpm", expr="SUM(spend) / NULLIF(SUM(impressions), 0) * 1000", version=2, label="new"), "x")]
    assert sem.parse(recs)["metrics"]["cpm"].label == "new"


@pytest.mark.parametrize("bad", ["SUM(cost_usd)", "SUM(spend); DROP TABLE t", "pg_sleep(10)", "SUM(spend) -- x"])
def test_unsafe_metric_refused(bad):
    with pytest.raises(Exception):
        sem.Metric(id="bad", expr=bad)


def test_unsafe_mapping_refused():
    with pytest.raises(Exception):
        sem.Mapping(id="m", connection="x", table="t; drop table x", time="t", entity="e")


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "bigquery", "snowflake"])
def test_compile_order(dialect):
    o = od.Order(id="SO-1", metric="cpa", window_hours=2, op=">", threshold=40, actions=["pause_campaign"],
                 scope={"channel": "google"})
    sql = sem.compile_order(o, sem.parse(sem.default_metric_records())["metrics"]["cpa"], MP, dialect)
    assert "cost_usd" in sql and "purchases" in sql and "google" in sql
    from agentact.sources import guard_sql
    guard_sql(sql, dialect)
