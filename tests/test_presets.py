"""The connection presets are complete, and a connection says which env vars it still needs."""
import pytest
import sqlglot

from agentact import sources
from agentact.sources import SourceError

PRESETS = sources.load_connections()  # no config/connections.yaml in a clean checkout: the example file
MCP = {n: c for n, c in PRESETS.items() if c.get("type") == "mcp"}


def test_every_family_has_a_preset():
    assert {"clickhouse_playground", "postgres", "mysql", "mariadb", "sqlserver", "sqlite", "duckdb",
            "motherduck", "clickhouse", "bigquery", "snowflake", "spanner", "supabase", "neon"} <= set(MCP)


@pytest.mark.parametrize("name", sorted(MCP))
def test_mcp_preset_is_complete(name):
    c = MCP[name]
    assert c.get("description")
    assert c.get("command") if c.get("transport", "stdio") == "stdio" else c.get("url", "").startswith("https://")
    assert c.get("dialect") and c["dialect"].lower() in {d.lower() for d in sqlglot.dialects.DIALECTS}
    assert (c.get("tools") or {}).get("query") and c.get("query_arg")
    assert "@" in " ".join(map(str, c.get("args", []))) or c.get("transport") == "http" or c["command"] == "python", \
        "pin the server's version so a release cannot change its tools under us"


def test_missing_env_and_defaults(monkeypatch):
    monkeypatch.delenv("X_URL", raising=False)
    monkeypatch.delenv("X_PORT", raising=False)
    cfg = {"type": "mcp", "env": {"A": "${X_URL}", "B": "${X_PORT:-8123}"}, "description": "${NOT_CHECKED}"}
    assert sources.missing_env(cfg) == ["X_URL"]
    assert sources._interpolate(cfg["env"]) == {"A": "", "B": "8123"}
    monkeypatch.setenv("X_URL", "postgres://h/db")
    monkeypatch.setenv("X_PORT", "9000")
    assert sources.missing_env(cfg) == []
    assert sources._interpolate(cfg["env"]) == {"A": "postgres://h/db", "B": "9000"}
    assert sources.missing_env({"type": "postgres", "dsn_env": "X_UNSET_DSN"}) == ["X_UNSET_DSN"]


def test_unready_connection_says_what_to_set(monkeypatch):
    monkeypatch.delenv("MYSQL_URL", raising=False)
    with pytest.raises(SourceError, match="MYSQL_URL"):
        sources.get_source("mysql")
    listed = {c["name"]: c for c in sources.describe_connections()}
    assert listed["mysql"]["ready"] is False and listed["mysql"]["missing"] == ["MYSQL_URL"]
    assert listed["demo"]["ready"] and listed["clickhouse_playground"]["ready"]  # no sign-up needed
    assert all("command" not in c and "env" not in c for c in listed.values())  # nothing secret leaves


def test_bigquery_datasets_default_and_split(monkeypatch):
    monkeypatch.setenv("BIGQUERY_PROJECT", "my-proj")
    monkeypatch.delenv("BIGQUERY_DATASETS", raising=False)
    src = sources.get_source("bigquery")
    assert src.schemas == ["bigquery-public-data.ga4_obfuscated_sample_ecommerce"]
    monkeypatch.setenv("BIGQUERY_DATASETS", "p.a, p.b")
    assert sources.get_source("bigquery").schemas == ["p.a", "p.b"]
