"""A SYNTHETIC multi-channel ads database (Meta, Google, YouTube) in Postgres.

Deliberately uses different names from the built-in demo (event_hour, cost_usd,
impr, purchases, campaign_ref) so the semantic layer, not code, maps them.
One campaign underperforms in the last two hours so there is something to catch.

  ADS_DB_URL=postgresql://... python -m agentact.cli sample-db
"""
from __future__ import annotations

import os
import random
from datetime import datetime, timedelta, timezone

import psycopg

CAMPAIGNS = [
    # ref, platform, name, objective, daily budget, clicks/h, cpc, cvr, impressions per click, AOV
    ("meta_prospecting_us", "meta", "Meta - Prospecting US", "prospecting", 3000, 220, 0.75, 0.025, 60, 70),
    ("meta_retargeting", "meta", "Meta - Retargeting", "retargeting", 1500, 90, 0.95, 0.05, 40, 80),
    ("google_brand", "google", "Google - Brand Search", "brand", 1800, 120, 0.60, 0.06, 12, 75),
    ("google_generic", "google", "Google - Generic Search", "prospecting", 2600, 150, 1.10, 0.035, 25, 70),
    ("youtube_awareness", "youtube", "YouTube - Awareness", "awareness", 2200, 60, 1.40, 0.012, 300, 60),
    ("youtube_demo_video", "youtube", "YouTube - Product Demo", "prospecting", 1400, 80, 0.90, 0.02, 120, 65),
]
DDL = """
CREATE SCHEMA IF NOT EXISTS ads;
DROP TABLE IF EXISTS ads.campaign_changes, ads.ad_insights, ads.campaigns;
CREATE TABLE ads.campaigns (campaign_ref text PRIMARY KEY, platform text, campaign_name text,
  objective text, status text, daily_budget numeric(12,2));
CREATE TABLE ads.ad_insights (event_hour timestamptz, platform text, campaign_ref text,
  cost_usd numeric(12,2), impr integer, clicks integer, purchases integer, purchase_value numeric(12,2),
  PRIMARY KEY (event_hour, campaign_ref));
CREATE TABLE ads.campaign_changes (changed_at timestamptz DEFAULT now(), campaign_ref text, action text, reason text);
"""


def build(dsn: str, hours: int = 72, bad: str = "google_generic", seed: int = 7) -> dict:
    rnd = random.Random(seed)
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    rows = []
    for ref, platform, _n, _o, _b, cph, cpc, cvr, ipc, aov in CAMPAIGNS:
        for i in range(hours - 1, -1, -1):
            ts = end - timedelta(hours=i)
            u = lambda: rnd.uniform(0.93, 1.07)  # noqa: E731
            clicks = round(cph * u())
            cost = round(clicks * cpc * u(), 2)
            purchases = round(clicks * cvr * u())
            if ref == bad and i < 2:
                purchases = round(purchases * 0.15)
            rows.append((ts, platform, ref, cost, round(clicks * ipc * u()), clicks, purchases,
                         round(purchases * aov * u(), 2)))
    with psycopg.connect(dsn) as conn:
        conn.execute(DDL)
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO ads.campaigns VALUES (%s,%s,%s,%s,'active',%s)",
                            [(c[0], c[1], c[2], c[3], c[4]) for c in CAMPAIGNS])
            cur.executemany("INSERT INTO ads.ad_insights VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", rows)
        conn.commit()
    return {"campaigns": len(CAMPAIGNS), "rows": len(rows), "underperforming": bad, "ends": end.isoformat()}


if __name__ == "__main__":
    print(build(os.environ["ADS_DB_URL"]))
