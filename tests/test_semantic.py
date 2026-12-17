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


@pytest.mark.parametrize("bad", ["SUM(spend); DROP TABLE t", "pg_sleep(10)", "SUM(spend) -- x", "SUM(spend) /* x */",
                                 "SUM(f.cost_usd)", "SUM('1')", "SUM(spend", "SUM(Spend)", "COUNT(spend) + sum2(x)",
                                 "SUM(spend) / NULLIF(SUM(conversions), 0) OR 1"])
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


# ---- Phase I: units, words, thresholds and richer views ---------------------------------------

METRICS = sem.parse(sem.default_metric_records())["metrics"]
POST = {"metrics": ["spend", "conversions"], "by": "channel", "window_hours": 720,
        "flag": {"metric": None, "op": "<", "threshold": 2, "threshold_unit": "percent"}}


def test_units_from_defaults_and_expressions():
    units = {k: sem.unit_of(m) for k, m in METRICS.items()}
    assert units["cpa"] == "currency" and units["ctr"] == units["cvr"] == "percent"
    assert units["roas"] == "ratio" and units["conversions"] == "count" and units["spend"] == "currency"
    assert sem.infer_unit("SUM(revenue) / NULLIF(SUM(conversions), 0)") == "currency"
    assert sem.infer_unit("SUM(clicks) / NULLIF(SUM(impressions), 0) * 1000") == "ratio"


@pytest.mark.parametrize("term,mid", [("conversion rate", "cvr"), ("CVR", "cvr"), ("sales", "conversions"),
                                      ("sales value", "revenue"), ("Spend", "spend"), ("cost per conversion", "cpa"),
                                      ("click-through rate", "ctr"), ("ROAS", "roas"), ("qualified leads", None),
                                      ("blended CAC", None), ("", None)])
def test_resolve_metric(term, mid):
    assert sem.resolve_metric(term, METRICS) == mid


@pytest.mark.parametrize("term,dim", [("by platform", "channel"), ("channel", "channel"), ("daily", "day"),
                                      ("campaigns", "campaign"), ("overall", "total"), ("region", None)])
def test_resolve_dimension(term, dim):
    assert sem.resolve_dimension(term) == dim


def test_threshold_value():
    assert sem.threshold_value("percent", 2, "percent") == pytest.approx(0.02)
    assert sem.threshold_value("percent", 2, None) == pytest.approx(0.02)  # "CTR under 2" on a rate
    assert sem.threshold_value("percent", 0.5, "percent") == pytest.approx(0.005)
    assert sem.threshold_value("currency", 40, "currency") == 40
    assert sem.threshold_value("ratio", 200, "percent") == pytest.approx(2.0)
    with pytest.raises(ValueError):
        sem.threshold_value("currency", 2, "percent")


def test_the_post_sentence_flags_cvr_not_ctr():
    v, notes = sem.build_view(POST, METRICS, "V-1")
    assert v.metrics == ["spend", "conversions"] and v.by == "channel" and v.window_hours == 720
    assert v.flag.metric == "cvr" and v.flag.op == "<" and v.flag.threshold == pytest.approx(0.02)
    assert v.chart == "bar" and v.status == "active"
    assert any("CVR under 2%" in n and "CTR" in n for n in notes)


def test_named_flag_metric_is_used_as_said():
    v, notes = sem.build_view({**POST, "flag": {"metric": "CTR", "op": "<", "threshold": 1,
                                                "threshold_unit": "percent"}}, METRICS, "V-1")
    assert v.flag.metric == "ctr" and v.flag.threshold == pytest.approx(0.01) and not notes


def test_unknown_metric_becomes_a_placeholder_not_a_guess():
    v, notes = sem.build_view({"metrics": ["spend", "qualified leads"], "by": "campaign"}, METRICS, "V-2")
    assert v.metrics == ["spend"] and v.missing == ["qualified leads"] and v.status == "needs_definition"
    assert any("qualified leads" in n for n in notes)


def test_unknown_dimension_saves_nothing():
    v, notes = sem.build_view({"metrics": ["spend"], "by": "region"}, METRICS, "V-3")
    assert v is None and "region" in notes[0]


def test_refine_keeps_what_was_not_said():
    base, _ = sem.build_view(POST, METRICS, "V-1")
    v, _ = sem.build_view({"window_hours": 1440}, METRICS, "V-1", version=2, base=base)
    assert (v.id, v.version, v.window_hours) == ("V-1", 2, 1440)
    assert v.metrics == base.metrics and v.flag == base.flag and v.title == base.title


def test_v1_view_records_still_parse():
    rec = ('VIEW V-1 · v1 · CPM by channel\nJSON: {"kind":"view","id":"V-1","version":1,"title":"CPM by channel",'
           '"metric":"cpm","by":"channel","window_hours":24,"chart":"bar","status":"active"}')
    v = sem.parse_views([rec])["V-1"]
    assert v.metrics == ["cpm"] and v.flag is None and v.compare == "none"


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "bigquery", "snowflake"])
def test_view_sql_v2(dialect):
    from agentact.sources import guard_sql
    v, _ = sem.build_view({**POST, "compare": "previous_period", "filters": {"channel": "Meta"}}, METRICS, "V-1")
    sql = sem.view_sql(v, MP, METRICS, dialect)
    guard_sql(sql, dialect)
    low = sql.lower()
    assert "cost_usd" in low and "purchases" in low and "flagged" in low and "0.02" in low
    assert "prev" in low and "'meta'" in low
    total, _ = sem.build_view({"metrics": ["spend", "roas"], "by": "total", "window_hours": 168}, METRICS, "V-2")
    assert total.chart == "kpi"
    guard_sql(sem.view_sql(total, MP, METRICS, dialect), dialect)


def test_unsafe_view_values_refused():
    with pytest.raises(Exception):
        sem.View(id="V-1", title="x", metrics=["spend"], window_hours=24, filters={"channel": "x'; drop table t"})
    with pytest.raises(Exception):
        sem.View(id="V-1", title="x", metrics=["Spend; --"], window_hours=24)


def test_refine_adds_and_removes_metrics_instead_of_replacing_them():
    metrics = sem.parse(sem.default_metric_records())["metrics"]
    v, _ = sem.build_view({"metrics": ["spend", "conversions"], "by": "channel", "window_hours": 720}, metrics, vid="V-1")
    v2, _ = sem.build_view({"add_metrics": ["CTR"]}, metrics, vid="V-1", version=2, base=v)
    assert v2.metrics == ["spend", "conversions", "ctr"] and v2.by == "channel" and v2.window_hours == 720
    v3, _ = sem.build_view({"remove_metrics": ["spend"]}, metrics, vid="V-1", version=3, base=v2)
    assert v3.metrics == ["conversions", "ctr"]
    v4, _ = sem.build_view({"add_metrics": ["qualified leads"]}, metrics, vid="V-1", version=4, base=v3)
    assert v4.metrics == ["conversions", "ctr"] and v4.missing == ["qualified leads"] and v4.status == "needs_definition"
    gone, notes = sem.build_view({"remove_metrics": ["conversions", "CTR", "qualified leads"]}, metrics,
                                 vid="V-1", version=5, base=v4)
    assert gone is None and "no metric" in notes[0]
    v5, _ = sem.build_view({"metrics": ["cpa"]}, metrics, vid="V-1", version=5, base=v4)
    assert v5.metrics == ["cpa"] and v5.missing == []  # a full list still replaces
