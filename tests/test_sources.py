"""Read-only guard for every dialect, and (if ADS_DB_URL is set) the MCP source end to end."""
import asyncio
import os

import pytest

from agentact.sources import ReadOnlyViolation, get_source, guard_sql

OK = ["SELECT 1", "WITH x AS (SELECT 1 a) SELECT * FROM x", "SELECT a FROM t UNION ALL SELECT b FROM u"]
PG_OK = "select sum(cost_usd)/nullif(sum(purchases),0) from ads.ad_insights where event_hour >= now() - interval '2 hours'"
BAD = ["DELETE FROM t", "DROP TABLE t", "INSERT INTO t VALUES (1)", "UPDATE t SET a = 1",
       "SELECT 1; DROP TABLE t", "SELECT * INTO new_t FROM t", "CREATE TABLE t (a int)", "", "COPY t TO '/tmp/x'"]


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "bigquery"])
def test_guard(dialect):
    for sql in OK + ([PG_OK] if dialect in ("postgres", "duckdb") else []):
        guard_sql(sql, dialect)
    for sql in BAD:
        with pytest.raises(ReadOnlyViolation):
            guard_sql(sql, dialect)


@pytest.mark.skipif(not os.environ.get("ADS_DB_URL"), reason="needs ADS_DB_URL with the sample ads DB")
def test_mcp_source_end_to_end():
    async def go():
        src = get_source("ads_mcp")
        tables = {t["table"] for t in await src.schema()}
        assert "ads.ad_insights" in tables
        rows = await src.query("SELECT count(*) AS n FROM ads.ad_insights")
        assert rows[0]["n"] > 0 and isinstance(rows[0]["n"], (int, float))
        with pytest.raises(ReadOnlyViolation):
            await src.query("DELETE FROM ads.ad_insights")
        assert "pause_campaign" in src.actions()

    asyncio.run(go())
