"""The presets against the real MCP servers: they start, read the schema, and every query the
semantic layer writes returns the same answer through the server as in-process.

Opt in with AGENTACT_LIVE_MCP=1 (needs npx and uvx, downloads pinned servers on first run,
and reads the public ClickHouse playground over the internet).
"""
import asyncio
import os
import shutil
import sqlite3

import duckdb
import pytest

from agentact import doctor, sources
from agentact.sources.mcp_source import MCPSource
from tests.test_dialects import CAMPAIGNS, QUERIES, _norm, _rows, _run

pytestmark = pytest.mark.skipif(os.environ.get("AGENTACT_LIVE_MCP") != "1" or not shutil.which("npx")
                                or not shutil.which("uvx"), reason="set AGENTACT_LIVE_MCP=1 (needs npx, uvx)")

SCHEMA = ["CREATE TABLE campaigns (campaign_ref TEXT, campaign_name TEXT, status TEXT, platform TEXT, objective TEXT)",
          "CREATE TABLE ad_insights (event_hour {ts}, campaign_ref TEXT, cost_usd DECIMAL(12,2), impr INTEGER, "
          "clicks INTEGER, purchases INTEGER, purchase_value DECIMAL(12,2))"]


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    d = tmp_path_factory.mktemp("live")
    rows = _rows()
    lite = sqlite3.connect(d / "ads.sqlite")
    for s in SCHEMA:
        lite.execute(s.format(ts="TEXT"))
    lite.executemany("INSERT INTO campaigns VALUES (?, ?, ?, ?, ?)", CAMPAIGNS)
    lite.executemany("INSERT INTO ad_insights VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    lite.commit()
    con = duckdb.connect()
    con.execute(f"ATTACH '{d / 'ads.duckdb'}' AS a (STORAGE_VERSION 'v1.5.0')")  # the server pins DuckDB 1.5
    con.execute("USE a")
    for s in SCHEMA:
        con.execute(s.format(ts="TIMESTAMP"))
    con.executemany("INSERT INTO campaigns VALUES (?, ?, ?, ?, ?)", CAMPAIGNS)
    con.executemany("INSERT INTO ad_insights VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    con.execute("USE memory")
    con.execute("DETACH a")
    con.close()
    return {"sqlite": d / "ads.sqlite", "duckdb": d / "ads.duckdb", "lite": lite}


def _check(src, truth_con, dialect):
    async def go():
        tables = {t["table"].split(".")[-1] for t in await src.schema()}
        assert {"ad_insights", "campaigns"} <= tables
        for name, make in QUERIES.items():
            truth = _norm(_run(truth_con, make(dialect)))
            got = _norm(await src.query(make(dialect)))
            assert got == truth, f"{src.name}: {name} differs"
    asyncio.run(go())


def test_dbhub_sqlite_preset(files, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(files["sqlite"]))
    _check(sources.get_source("sqlite"), files["lite"], "sqlite")


def test_motherduck_duckdb_preset(files, monkeypatch):
    monkeypatch.setenv("DUCKDB_PATH", str(files["duckdb"]))
    truth = duckdb.connect(str(files["duckdb"]), read_only=True)
    truth.execute("SET TimeZone = 'UTC'")
    _check(sources.get_source("duckdb"), truth, "duckdb")


def test_google_toolbox_sqlite(files):
    src = MCPSource("toolbox_sqlite", {"type": "mcp", "command": "npx", "dialect": "sqlite", "timeout": 120,
                                       "args": ["-y", "@toolbox-sdk/server@1.20.0", "--prebuilt", "sqlite", "--stdio"],
                                       "env": {"SQLITE_DATABASE": str(files["sqlite"])},
                                       "tools": {"query": "execute_sql"}, "query_arg": "sql"})
    _check(src, files["lite"], "sqlite")


@pytest.mark.skipif(not os.environ.get("ADS_DB_URL", "").startswith("postgres"), reason="needs ADS_DB_URL")
def test_dbhub_postgres_preset(monkeypatch):
    monkeypatch.setenv("POSTGRES_URL", os.environ["ADS_DB_URL"].replace("postgresql://", "postgres://"))
    checks = asyncio.run(doctor.run("postgres"))
    assert not [c for c in checks if c.status == "fail"], checks


def test_clickhouse_playground_doctor():
    checks = asyncio.run(doctor.run("clickhouse_playground"))
    assert not [c for c in checks if c.status == "fail"], checks
    assert any(c.name == "schema" and "nyc_taxi.trips" in c.detail for c in checks)
