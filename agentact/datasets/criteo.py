"""Criteo Attribution Modeling for Bidding: real display-ad traffic for AgentAct to watch.

30 days of Criteo live traffic, sub-sampled and anonymized by Criteo. Measured on the
file: 16,468,027 impressions, 675 campaigns, 236,331 orders attributed to Criteo,
446,217 campaign-hours after the rollup. Each source row is one impression;
AgentAct rolls them up into one row per campaign per hour, named the way the ad
semantic layer speaks (spend, impressions, clicks, conversions, revenue).

What the measures mean (Criteo is the ad buyer here):
- spend        sum of `cost`, what Criteo paid for the displays
- impressions  displays shown;  clicks: displays clicked
- conversions  orders attributed to Criteo, each counted once, credited to the campaign
               and hour of its last impression with `attribution` = 1
- revenue      sum of `cpo` (cost per order) over those attributed orders, what the
               advertiser pays Criteo
Criteo transformed `cost` and `cpo` ("not the real price"). AgentAct multiplies both
by the same factor (SCALE) so per-click and per-order figures read in whole units;
ratios such as ROAS, CTR and CVR are unchanged. Criteo sub-sampled the traffic, so rates
(CTR is 36%) are far above real-world rates: compare campaigns with each other, not with
industry benchmarks. Overall: CPA 20.4, CPC 0.81, CPM 293, ROAS 4.1. Timestamps are seconds from the
first impression; the loader places the 30 days so they end in the hour before loading.

License: CC BY-NC-SA 4.0 (non-commercial, share-alike). The data is downloaded from
Hugging Face at load time and never committed here.
"""
from __future__ import annotations

import json

from pathlib import Path

import duckdb

from .download import fetch

NAME = "criteo"
URL = ("https://huggingface.co/datasets/criteo/criteo-attribution-dataset/resolve/main/"
       "criteo_attribution_dataset.tsv.gz")
SIZE = 653_015_824
SHA256 = "94ac7a465564349bc7ba008602211d5990a3c53cc133abc0aadef61ea2391a98"
SCALE = 1000.0
ROLLUP_VERSION = 2  # bump when the rollup changes, so cached rollups are rebuilt
LICENSE = "CC BY-NC-SA 4.0 (non-commercial, share-alike)"
CITATION = ("Diemert, Meynet, Galland, Lefortier. Attribution Modeling Increases Efficiency of Bidding "
            "in Display Advertising. AdKDD & TargetAd Workshop, KDD 2017.")
SOURCE_PAGE = "https://huggingface.co/datasets/criteo/criteo-attribution-dataset"
CHANNEL = "criteo_display"

ROLLUP_SQL = """
CREATE TABLE imp AS
  SELECT "timestamp" AS ts, campaign, click, cost, cpo, conversion, conversion_id, attribution
  FROM read_csv(?, delim = '\t', header = true, types = {{
    'timestamp': 'BIGINT', 'campaign': 'BIGINT', 'click': 'INTEGER', 'cost': 'DOUBLE', 'cpo': 'DOUBLE',
    'conversion': 'INTEGER', 'conversion_id': 'BIGINT', 'attribution': 'INTEGER'}});

-- one row per attributed order, credited to its last attributed impression (an order can
-- follow displays of several campaigns, and `attribution` is set per impression)
CREATE TABLE orders AS
  SELECT conversion_id, arg_max(campaign, ts) AS campaign, max(ts) // 3600 AS h, arg_max(cpo, ts) AS cpo
  FROM imp WHERE conversion = 1 AND attribution = 1 AND conversion_id >= 0
  GROUP BY conversion_id;

CREATE TABLE hourly AS
  WITH i AS (SELECT campaign, ts // 3600 AS h, count(*) AS impressions, CAST(sum(click) AS BIGINT) AS clicks,
                    sum(cost) * {scale} AS spend
             FROM imp GROUP BY 1, 2),
       o AS (SELECT campaign, h, count(*) AS conversions, sum(cpo) * {scale} AS revenue
             FROM orders GROUP BY 1, 2)
  SELECT i.campaign, i.h, i.impressions, i.clicks, i.spend,
         CAST(coalesce(o.conversions, 0) AS BIGINT) AS conversions, coalesce(o.revenue, 0) AS revenue
  FROM i LEFT JOIN o USING (campaign, h);
"""


def raw_file(cache_dir: Path) -> Path:
    return Path(cache_dir) / "criteo" / "criteo_attribution_dataset.tsv.gz"


def rollup(cache_dir: Path, source: Path | None = None, progress: bool = True) -> Path:
    """The hourly rollup as parquet (cached). Downloads the source file first if needed."""
    out = Path(cache_dir) / "criteo" / f"criteo_hourly_v{ROLLUP_VERSION}.parquet"
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    src = Path(source) if source else fetch(URL, raw_file(cache_dir), size=SIZE, sha256=SHA256, progress=progress)
    con = duckdb.connect()
    try:
        for stmt in ROLLUP_SQL.format(scale=SCALE).split(";\n"):
            if stmt.strip():
                con.execute(stmt, [str(src)] if "read_csv" in stmt else [])
        # the attributed orders must all land in an hour that has impressions (checked, not assumed)
        lost = con.execute("SELECT count(*) FROM orders o LEFT JOIN hourly h USING (campaign, h) "
                           "WHERE h.campaign IS NULL").fetchone()[0]
        if lost:
            raise RuntimeError(f"criteo rollup: {lost} attributed orders fell outside the impression hours")
        tmp = out.with_suffix(".tmp")
        con.execute(f"COPY (SELECT * FROM hourly ORDER BY h, campaign) TO '{tmp}' (FORMAT parquet)")
        tmp.replace(out)
    finally:
        con.close()
    return out


def facts(con: duckdb.DuckDBPyConnection, rollup_file: Path, end_hour) -> None:
    """Create ad_hourly, campaigns and dataset_info in `con` (an in-memory DuckDB), with the 30
    days placed so the last hour is `end_hour` (a naive UTC datetime on the hour)."""
    con.execute("CREATE OR REPLACE TABLE roll AS SELECT * FROM read_parquet(?)", [str(rollup_file)])
    last = con.execute("SELECT max(h) FROM roll").fetchone()[0]
    con.execute(f"""
        CREATE OR REPLACE TABLE ad_hourly AS
        SELECT CAST(? AS TIMESTAMP) - to_hours(CAST({last} - h AS BIGINT)) AS event_hour,
               'criteo_' || campaign AS campaign_ref, '{CHANNEL}' AS channel,
               CAST(impressions AS BIGINT) AS impressions, CAST(clicks AS BIGINT) AS clicks,
               round(spend, 6) AS spend, CAST(conversions AS BIGINT) AS conversions, round(revenue, 6) AS revenue
        FROM roll ORDER BY event_hour, campaign_ref""", [end_hour])
    con.execute(f"""
        CREATE OR REPLACE TABLE campaigns AS
        SELECT campaign_ref, 'Criteo campaign ' || substr(campaign_ref, 8) AS campaign_name,
               '{CHANNEL}' AS channel, 'conversions' AS objective, 'active' AS status,
               CAST(sum(impressions) AS BIGINT) AS impressions_30d
        FROM ad_hourly GROUP BY campaign_ref ORDER BY campaign_ref""")
    start, end, n = con.execute("SELECT min(event_hour), max(event_hour), count(*) FROM ad_hourly").fetchone()
    info = {
        "dataset": "Criteo Attribution Modeling for Bidding (real display-ad traffic, 30 days)",
        "source": SOURCE_PAGE, "license": LICENSE, "citation": CITATION,
        "grain": "one row per campaign per hour (impressions rolled up by AgentAct)",
        "spend": f"sum of Criteo's transformed display cost x {SCALE:g} (not real currency)",
        "revenue": f"sum of transformed cost-per-order on attributed orders x {SCALE:g}",
        "conversions": "orders attributed to Criteo, counted once, at their last attributed impression",
        "rates": "Criteo sub-sampled the traffic: CTR and CVR are far above real-world rates",
        "windows": ("most campaigns get an attributed order only every few hours, so over 2 hours CPA is "
                    "undefined for most of them (spend, no orders) and counts as over a CPA limit; "
                    "use windows of 24 hours or more, or watch the busiest campaigns"),
        "time": f"re-based by AgentAct: the 30 days end at {end} UTC (the hour before loading)",
        "rows": str(n), "start": str(start), "end": str(end),
        # how AgentAct reads these tables ("use postgres" needs no LLM); table names get this database's schema
        "mapping": json.dumps({
            "table": "ad_hourly", "time": "event_hour", "entity": "campaign_ref", "entity_noun": "campaign",
            "entity_table": "campaigns", "entity_key": "campaign_ref", "name_col": "campaign_name",
            "status_col": "status", "active_value": "active", "channel_col": "channel", "objective_col": "objective",
            "measures": {m: m for m in ("spend", "impressions", "clicks", "conversions", "revenue")}}),
    }
    con.execute("CREATE OR REPLACE TABLE dataset_info (key VARCHAR, value VARCHAR)")
    con.executemany("INSERT INTO dataset_info VALUES (?, ?)", list(info.items()))
