"""Replay to now: old data, played back hour by hour, gives the same answers on every database.

Historical data (it ends a year and a half ago, so the live clock sees nothing) goes into
SQLite, DuckDB and Postgres (when ADS_DB_URL is set). With a replay clock every order,
investigation, overview and chart query must:
- see exactly the hours up to the replay cursor, never a row after it,
- agree across databases, including sessions whose time zone isn't UTC,
- show chart times shifted so the cursor's hour reads as the last full hour.
"""
import asyncio
import datetime as dt
import os
import sqlite3
from types import SimpleNamespace

import duckdb
import pytest

from agentact import orders as od, replay, semantic as sem
from agentact.sources import guard_sql
from agentact.sql_dialects import transpile
from tests.test_dialects import CAMPAIGNS, METRICS, MP, _norm, _run

HOUR = dt.timedelta(hours=1)
LAST = dt.datetime(2025, 3, 31, 23)  # the newest hour of the "historical" data
HOURS = 24 * 20
INFO = [("dataset", "Test ads (synthetic, 20 days)"), ("license", "CC0")]


def _rows():
    out = []
    for h in range(HOURS):
        for i, (ref, *_rest) in enumerate(CAMPAIGNS):
            k = h * 3 + i
            purchases = 0 if k % 5 == 0 else k % 4
            out.append((LAST - h * HOUR + dt.timedelta(minutes=20), ref, round(10 + k * 13 % 29 + (k % 7) / 4, 2),
                        900 + k * 37 % 500, 10 + k * 7 % 17, purchases, round(purchases * 25.5, 2)))
    return out


ROWS = _rows()


def _queries(clock):
    q = {}
    for name, metric, op, threshold, window in [("order_cpa", "cpa", ">", 15, 2), ("order_ctr", "ctr", "<", 0.5, 24),
                                                ("order_roas", "roas", "<", 100, 6)]:
        o = od.Order(id="SO-1", metric=metric, window_hours=window, op=op, threshold=threshold, actions=[])
        q[name] = lambda d, o=o, m=metric: sem.compile_order(o, METRICS[m], MP, d, clock)
    q["facts"] = lambda d: sem.facts_sql(MP, 2, d, clock)
    q["overview"] = lambda d: sem.overview_sql(MP, METRICS["cpa"], 2, d, clock)
    specs = {"by_hour": {"metrics": ["spend", "ctr"], "by": "hour", "window_hours": 48},
             "by_day": {"metrics": ["cpa", "roas"], "by": "day", "window_hours": 24 * 7},
             "by_week": {"metrics": ["spend"], "by": "week", "window_hours": 24 * 14},
             "post": {"metrics": ["spend", "conversions"], "by": "channel", "window_hours": 72,
                      "compare": "previous_period"},
             "total": {"metrics": ["spend", "roas"], "by": "total", "window_hours": 24}}
    for name, spec in specs.items():
        v, notes = sem.build_view(spec, METRICS, "V-1")
        assert v is not None, notes
        q["view_" + name] = lambda d, v=v: sem.view_sql(v, MP, METRICS, d, clock)
    return q


CURSOR = LAST - 100 * HOUR  # replaying: 100 hours of data have not "arrived" yet
REAL = dt.datetime(2026, 12, 17, 15)  # the real hour the test pretends it is
CLOCK = sem.Clock(now=CURSOR + HOUR, shift_hours=int((REAL - HOUR - CURSOR) / HOUR))
QUERIES = _queries(CLOCK)
TZ_PROOF = ["order_cpa", "order_ctr", "order_roas", "facts", "overview", "view_by_hour", "view_post", "view_total"]


def _load(con, ts_type: str, fmt):
    con.execute("CREATE TABLE campaigns (campaign_ref TEXT, campaign_name TEXT, status TEXT, platform TEXT, "
                "objective TEXT)")
    con.execute(f"CREATE TABLE ad_insights (event_hour {ts_type}, campaign_ref TEXT, cost_usd DECIMAL(12,2), "
                "impr INTEGER, clicks INTEGER, purchases INTEGER, purchase_value DECIMAL(12,2))")
    con.execute("CREATE TABLE dataset_info (key TEXT, value TEXT)")
    con.executemany("INSERT INTO campaigns VALUES (?, ?, ?, ?, ?)", CAMPAIGNS)
    con.executemany("INSERT INTO ad_insights VALUES (?, ?, ?, ?, ?, ?, ?)", [(fmt(r[0]), *r[1:]) for r in ROWS])
    con.executemany("INSERT INTO dataset_info VALUES (?, ?)", INFO)


@pytest.fixture(scope="module")
def dbs(tmp_path_factory):
    plain = lambda t: t.strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
    out = {}
    duck = duckdb.connect()
    duck.execute("SET TimeZone = 'UTC'")
    _load(duck, "TIMESTAMP", plain)
    out["duckdb"] = duck
    lite = sqlite3.connect(tmp_path_factory.mktemp("replay") / "t.sqlite")
    _load(lite, "TEXT", plain)
    out["sqlite"] = lite
    # a time-zone column read in a session that isn't UTC: the replay window must not move
    duck_la = duckdb.connect()
    duck_la.execute("SET TimeZone = 'America/Los_Angeles'")
    _load(duck_la, "TIMESTAMPTZ", lambda t: plain(t) + "+00")
    out["duckdb_la"] = duck_la
    pg = None
    if os.environ.get("ADS_DB_URL", "").startswith("postgres"):
        import psycopg

        pg = psycopg.connect(os.environ["ADS_DB_URL"], autocommit=True)
        pg.execute("DROP SCHEMA IF EXISTS agentact_replay_test CASCADE")
        pg.execute("CREATE SCHEMA agentact_replay_test")
        pg.execute("SET search_path TO agentact_replay_test")
        pg.execute("SET TIME ZONE 'UTC'")
        pg.execute("CREATE TABLE campaigns (campaign_ref TEXT, campaign_name TEXT, status TEXT, platform TEXT, "
                   "objective TEXT)")
        pg.execute("CREATE TABLE ad_insights (event_hour TIMESTAMPTZ, campaign_ref TEXT, cost_usd NUMERIC(12,2), "
                   "impr INTEGER, clicks INTEGER, purchases INTEGER, purchase_value NUMERIC(12,2))")
        pg.execute("CREATE TABLE dataset_info (key TEXT, value TEXT)")
        with pg.cursor() as cur:
            cur.executemany("INSERT INTO campaigns VALUES (%s, %s, %s, %s, %s)", CAMPAIGNS)
            cur.executemany("INSERT INTO ad_insights VALUES (%s::timestamp AT TIME ZONE 'UTC', %s, %s, %s, %s, %s, %s)",
                            ROWS)
            cur.executemany("INSERT INTO dataset_info VALUES (%s, %s)", INFO)
        out["postgres"] = pg
    yield out
    if pg is not None:
        pg.execute("DROP SCHEMA agentact_replay_test CASCADE")
        pg.close()


def _dialect(name: str) -> str:
    return name.split("_")[0]


@pytest.mark.parametrize("query", list(QUERIES))
def test_replay_answers_agree_on_every_database(dbs, query):
    truth = _norm(_run(dbs["duckdb"], QUERIES[query]("duckdb")))
    assert truth, f"{query} returned nothing on DuckDB; the replay should see data"
    for name in ("sqlite", "postgres"):
        if name in dbs:
            sql = QUERIES[query](name)
            guard_sql(sql, name)
            assert _norm(_run(dbs[name], sql)) == truth, f"{name} differs on {query}:\n{sql}"


@pytest.mark.parametrize("query", TZ_PROOF)
def test_replay_window_ignores_the_session_time_zone(dbs, query):
    truth = _norm(_run(dbs["duckdb"], QUERIES[query]("duckdb")))
    assert _norm(_run(dbs["duckdb_la"], QUERIES[query]("duckdb"))) == truth
    if "postgres" in dbs:
        pg = dbs["postgres"]
        pg.execute("SET TIME ZONE 'America/Los_Angeles'")
        try:
            assert _norm(_run(pg, QUERIES[query]("postgres"))) == truth, query
        finally:
            pg.execute("SET TIME ZONE 'UTC'")


def test_the_order_sees_exactly_the_last_two_replayed_hours(dbs):
    """CPA over 2 hours = the cursor's hour and the one before, computed here by hand."""
    want = {}
    for t, ref, spend, _impr, _clicks, conv, _rev in ROWS:
        if CURSOR - HOUR <= t.replace(minute=0) <= CURSOR:
            s, c = want.get(ref, (0, 0))
            want[ref] = (s + spend, c + conv)
    active = {c[0] for c in CAMPAIGNS if c[2] == "active"}
    expect = {ref: round(s / c, 2) if c else None for ref, (s, c) in want.items()
              if ref in active and (c == 0 or s / c > 15)}
    for name in dbs:
        got = {r["campaign_id"]: r["value"] for r in _run(dbs[name], QUERIES["order_cpa"](_dialect(name)))}
        assert {k: (round(float(v), 2) if v is not None else None) for k, v in got.items()} == expect, name


def test_no_row_after_the_cursor_and_times_read_as_now(dbs):
    for name in ("duckdb", "sqlite"):
        rows = _norm(_run(dbs[name], QUERIES["view_by_hour"](_dialect(name))))
        labels = [dict(r)["label"] for r in rows]
        assert len(labels) == 48, name
        assert max(labels) == (REAL - HOUR).strftime("%Y-%m-%d %H:%M:%S"), name  # the cursor's hour, shifted
        assert min(labels) == (REAL - 48 * HOUR).strftime("%Y-%m-%d %H:%M:%S"), name


def test_live_clock_sees_nothing_in_old_data(dbs):
    o = od.Order(id="SO-1", metric="spend", window_hours=168, op=">", threshold=0, actions=[])
    assert _run(dbs["duckdb"], sem.compile_order(o, METRICS["spend"], MP, "duckdb")) == []


@pytest.mark.parametrize("dialect,literal", [
    ("postgres", "'2026-11-20 13:00:00+00'"), ("duckdb", "'2026-11-20 13:00:00+00'"),
    ("sqlite", "'2026-11-20 13:00:00'"), ("mysql", "'2026-11-20 13:00:00'"),
    ("clickhouse", "'2026-11-20 13:00:00'"), ("tsql", "'2026-11-20T13:00:00'"),
    ("bigquery", "'2026-11-20 13:00:00+00:00'"), ("snowflake", "'2026-11-20 13:00:00+00:00'"),
    ("oracle", "TO_TIMESTAMP('2026-11-20 13:00:00', 'YYYY-MM-DD HH24:MI:SS')")])
def test_fixed_instant_per_dialect(dialect, literal):
    sql = transpile("SELECT 1 FROM t WHERE x >= agentact_at('2026-11-20 13:00:00')", dialect)
    assert literal in sql and "agentact_at" not in sql.lower(), sql


@pytest.mark.parametrize("bad", ["agentact_at('now()')", "agentact_at('2026-11-20 13:00:00'' OR 1=1 --')",
                                 "agentact_at(x)", "agentact_at('2026-11-20', '1')"])
def test_fixed_instant_takes_only_a_time(bad):
    with pytest.raises(Exception):
        transpile(f"SELECT 1 FROM t WHERE x >= {bad}", "postgres")


@pytest.mark.parametrize("dialect", ["tsql", "oracle", "mysql", "bigquery", "snowflake", "clickhouse"])
def test_replay_compiles_for_databases_we_cannot_run_here(dialect):
    import sqlglot

    for name, make in QUERIES.items():
        sql = make(dialect)
        guard_sql(sql, dialect)
        sqlglot.parse_one(sql, read=dialect)
        assert "agentact_at" not in sql.lower(), name


# ---- the cursor ------------------------------------------------------------------------------

class _Src:
    name, dialect = "t", "duckdb"

    def __init__(self, con):
        self.con, self.calls = con, 0

    async def query(self, sql):
        self.calls += 1
        return _run(self.con, guard_sql(sql, self.dialect))


@pytest.fixture
def cursor_env(monkeypatch, tmp_path):
    conns = {"t": {"type": "mcp"}}
    monkeypatch.setattr(replay, "load_connections", lambda: conns)
    monkeypatch.setattr(replay, "STATE_DIR", tmp_path)
    monkeypatch.setattr(replay, "get_settings", lambda: SimpleNamespace(replay_history_days=7))
    replay._RANGES.clear()
    yield conns
    replay._RANGES.clear()


def test_auto_replays_a_loaded_dataset_and_carries_on_after_a_restart(dbs, cursor_env):
    src = _Src(dbs["duckdb"])
    st = asyncio.run(replay.status("t", MP, src))
    first = (LAST - (HOURS - 1) * HOUR)
    assert st["first"] == first and st["last"] == LAST
    assert st["cursor"] == first + 7 * 24 * HOUR == st["start"]
    assert st["short"] == "Test ads" and st["hour"] == 7 * 24 + 1 and st["hours"] == HOURS
    nxt = asyncio.run(replay.advance("t", MP, src))
    assert nxt["cursor"] == st["cursor"] + HOUR and not nxt["looped"]
    replay._RANGES.clear()  # a restart: only the saved cursor remains
    assert asyncio.run(replay.status("t", MP, src))["cursor"] == st["cursor"] + HOUR
    clock = replay.clock_of(nxt)
    assert clock.now == nxt["cursor"] + HOUR
    assert nxt["cursor"] + clock.shift_hours * HOUR == nxt["shown_as"]


def test_the_replay_starts_over_at_the_end(dbs, cursor_env):
    src = _Src(dbs["duckdb"])
    st = asyncio.run(replay.status("t", MP, src))
    left = int((LAST - st["cursor"]) / HOUR)
    st = asyncio.run(replay.advance("t", MP, src, hours=left))
    assert st["cursor"] == LAST and not st["looped"]
    st = asyncio.run(replay.advance("t", MP, src))
    assert st["looped"] and st["cursor"] == st["start"] and st["loops"] == 1
    assert replay.restart("t") and not replay.restart("t")


def test_live_data_never_replays_unless_asked(dbs, cursor_env):
    plain = duckdb.connect()
    plain.execute("CREATE TABLE ad_insights AS SELECT * FROM (VALUES (TIMESTAMP '2025-01-01 10:00:00')) v(event_hour)")
    src = _Src(plain)
    assert asyncio.run(replay.status("t", MP, src)) is None  # auto, and no dataset_info
    cursor_env["t"]["replay"] = True  # YAML `replay: on`
    replay._RANGES.clear()
    assert asyncio.run(replay.status("t", MP, src))["cursor"] == dt.datetime(2025, 1, 1, 10)
    cursor_env["t"]["replay"] = "off"
    assert asyncio.run(replay.status("t", MP, _Src(dbs["duckdb"]))) is None
    assert replay.mode("demo") == "off"


def test_the_data_range_is_read_once_not_on_every_query(dbs, cursor_env):
    src = _Src(dbs["duckdb"])
    asyncio.run(replay.status("t", MP, src))
    n = src.calls
    for _ in range(5):
        asyncio.run(replay.clock("t", MP, src))
    assert src.calls == n


@pytest.mark.parametrize("value,want", [
    ("2026-11-20T13:00:00.000Z", dt.datetime(2026, 11, 20, 13)), ("2026-11-20 13:45:10", dt.datetime(2026, 11, 20, 13)),
    ("2026-11-20 05:00:00-08:00", dt.datetime(2026, 11, 20, 13)), ("2026-11-20 13:00:00+00", dt.datetime(2026, 11, 20, 13)),
    (dt.datetime(2026, 11, 20, 14, tzinfo=dt.timezone(dt.timedelta(hours=1))), dt.datetime(2026, 11, 20, 13)),
    ("1763643600", dt.datetime(2025, 11, 20, 13)), ("", None), (None, None), ("soon", None)])
def test_times_from_any_database(value, want):
    assert replay._hour(value) == want


# ---- the server: ingest, the replay control and /state -----------------------------------------

@pytest.fixture
def replay_server(dbs, cursor_env, monkeypatch):
    from fastapi.testclient import TestClient

    from agentact import connect, security, server, sources
    from agentact.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "agentact_admin_token", "")
    monkeypatch.setattr(s, "agentact_public_demo", False)
    security._hits.clear()
    use = {"name": "t"}

    async def current():
        parsed = sem.parse(sem.default_metric_records())
        parsed["mappings"] = {"t": MP, "demo": sem.DEMO_MAPPING}
        parsed["views"], parsed["source"] = {}, use["name"]
        return use["name"], parsed

    ticks = []

    async def run_tick(reason):
        ticks.append(reason)
        return {"breaches": 0}

    src = _Src(dbs["duckdb"])
    monkeypatch.setattr(connect, "current", current)
    monkeypatch.setattr(sources, "get_source", lambda name: src)
    monkeypatch.setattr(server, "run_tick", run_tick)
    server._OVERVIEW.clear()
    yield TestClient(server.app), use, ticks
    server._OVERVIEW.clear()


def test_ingest_brings_the_next_replayed_hour(replay_server):
    from agentact import bus

    c, _use, ticks = replay_server
    first = c.get("/state").json()["replay"]
    assert first["hour"] == 7 * 24 + 1 and "replayed" in first["text"]
    r = c.post("/ingest").json()
    assert r["replay"]["hour"] == first["hour"] + 1 and "replayed real data" in r["say"] and ticks == ["ingest"]
    ev = [e for e in bus.history(20) if e["agent"] == "system"][-1]
    assert ev["step"] == "data changed" and "next replayed hour" in ev["detail"]
    state = c.get("/state").json()
    assert state["replay"]["hour"] == first["hour"] + 1 and state["campaigns"], state


def test_replay_control_skips_ahead_and_starts_over(replay_server):
    c, _use, ticks = replay_server
    start = c.get("/state").json()["replay"]
    assert c.post("/replay", json={"action": "next", "hours": 5}).json()["replay"]["hour"] == start["hour"] + 5
    assert ticks == ["replay"]
    assert c.post("/replay", json={"action": "restart"}).json()["replay"]["hour"] == start["hour"]
    assert c.post("/replay", json={"action": "next", "hours": 1000}).status_code == 422


def test_the_watcher_loop_step_is_quiet_and_live_data_does_not_move(replay_server):
    from agentact import bus, server

    c, use, _ticks = replay_server
    name, st = asyncio.run(server.replay_step("watcher loop"))
    assert name == "t" and st["hour"] == 7 * 24 + 2
    assert [e for e in bus.history(20) if e["agent"] == "system"][-1]["step"] == "replay"  # no toast every tick
    use["name"] = "demo"
    assert asyncio.run(server.replay_step("watcher loop")) == ("demo", None)
    assert c.post("/replay", json={"action": "next"}).status_code == 400
