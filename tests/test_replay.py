"""Replay to now: old data, played back hour by hour, gives the same answers on every database.

Historical data (it ends a year and a half ago, so the live clock sees nothing) goes into
SQLite and DuckDB, and Postgres, MySQL, MariaDB and ClickHouse when their URLs are set
(tests/warehouses.py; CI sets them all). With a replay clock every order,
investigation, overview and chart query must:
- see exactly the hours up to the replay cursor, never a row after it,
- agree across databases, including sessions whose time zone isn't UTC,
- show chart times shifted so the cursor's hour reads as the last full hour.
"""
import asyncio
import datetime as dt
from types import SimpleNamespace

import duckdb
import pytest

from agentact import orders as od, replay, semantic as sem
from agentact.sources import guard_sql
from agentact.sql_dialects import transpile
from tests import warehouses
from tests.test_dialects import CAMPAIGN_COLS, CAMPAIGNS, INSIGHT_COLS, METRICS, MP, _norm, _run
from tests.warehouses import same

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


@pytest.fixture(scope="module")
def dbs(tmp_path_factory):
    rows = [(r[0].strftime("%Y-%m-%d %H:%M:%S"), *r[1:]) for r in ROWS]
    # duckdb_tz: a time-zone column, read below in a session that isn't UTC
    out = warehouses.open_all("replay_test", tmp_path_factory.mktemp("replay"), tz_column_duckdb=True)
    try:
        for db in out.values():
            db.create("campaigns", CAMPAIGN_COLS, CAMPAIGNS)
            db.create("ad_insights", INSIGHT_COLS, rows)
            db.create("dataset_info", [("key", "text"), ("value", "text")], INFO)
        yield out
    finally:
        warehouses.close_all(out)


@pytest.mark.parametrize("query", list(QUERIES))
def test_replay_answers_agree_on_every_database(dbs, query):
    truth = _norm(_run(dbs["duckdb"], QUERIES[query]("duckdb")))
    assert truth, f"{query} returned nothing on DuckDB; the replay should see data"
    for name, db in dbs.items():
        if name != "duckdb":
            sql = QUERIES[query](db.dialect)
            guard_sql(sql, db.dialect)
            got = _norm(_run(db, sql))
            assert same(got, truth), f"{name} differs on {query}:\n{sql}\n{got[:3]}\nvs\n{truth[:3]}"


@pytest.mark.parametrize("query", TZ_PROOF)
def test_replay_window_ignores_the_session_time_zone(dbs, query):
    truth = _norm(_run(dbs["duckdb"], QUERIES[query]("duckdb")))
    for name, db in dbs.items():
        if name in ("duckdb", "sqlite"):  # SQLite has no session time zone
            continue
        db.time_zone("America/Los_Angeles")
        try:
            assert same(_norm(_run(db, QUERIES[query](db.dialect))), truth), f"{name} on {query}"
        finally:
            db.time_zone(None)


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
    for name, db in dbs.items():
        got = {r["campaign_id"]: r["value"] for r in _run(db, QUERIES["order_cpa"](db.dialect))}
        got = {k: (round(float(v), 2) if v is not None else None) for k, v in got.items()}
        assert got.keys() == expect.keys(), name
        for k, v in got.items():  # ROUND at an exact tie may go either way
            assert (v is None and expect[k] is None) or abs(v - expect[k]) <= 0.0100001, (name, k, v, expect[k])


def test_no_row_after_the_cursor_and_times_read_as_now(dbs):
    for name, db in dbs.items():
        rows = _norm(_run(db, QUERIES["view_by_hour"](db.dialect)))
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
    monkeypatch.setattr(replay, "get_settings", lambda: SimpleNamespace(replay_history_days=7, replay_runway_days=30))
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


def test_a_long_history_starts_near_its_end(monkeypatch):
    monkeypatch.setattr(replay, "get_settings", lambda: SimpleNamespace(replay_history_days=14, replay_runway_days=30))
    first, last = dt.datetime(1995, 1, 1), dt.datetime(2026, 10, 30)
    assert replay._start(first, last) == last - 30 * 24 * HOUR
    first = last - 92 * 24 * HOUR  # 3 months: 30 days of runway, two months of history
    assert replay._start(first, last) == last - 30 * 24 * HOUR
    first = last - 31 * 24 * HOUR  # Criteo's month: 14 days in
    assert replay._start(first, last) == first + 14 * 24 * HOUR


def test_a_slow_connection_moves_only_when_asked_or_due(dbs, cursor_env):
    """replay_every_seconds (a server with a query quota): the watcher loop waits, asking doesn't."""
    cursor_env["t"]["replay_every_seconds"] = 3600
    src = _Src(dbs["duckdb"])
    first = asyncio.run(replay.advance("t", MP, src))  # asked: moves
    assert first["moved"]
    again = asyncio.run(replay.advance("t", MP, src, force=False))  # the loop, too soon
    assert not again["moved"] and again["cursor"] == first["cursor"]
    assert asyncio.run(replay.advance("t", MP, src))["cursor"] == first["cursor"] + HOUR
    cursor_env["t"]["replay_every_seconds"] = 0
    assert asyncio.run(replay.advance("t", MP, src, force=False))["moved"]


def test_a_quota_server_answers_the_same_query_from_memory(monkeypatch):
    from agentact.sources import mcp_source

    calls = []

    async def call(self, tool, args):
        calls.append(args)
        return [{"n": len(calls)}]

    monkeypatch.setattr(mcp_source.MCPSource, "_call", call)
    mcp_source._CACHE.clear()
    src = mcp_source.MCPSource("q", {"dialect": "duckdb", "tools": {"query": "run"}, "cache_seconds": 60})
    assert asyncio.run(src.query("SELECT 1 AS n")) == [{"n": 1}]
    assert asyncio.run(src.query("SELECT 1 AS n")) == [{"n": 1}] and len(calls) == 1
    assert asyncio.run(src.query("SELECT 2 AS n")) == [{"n": 2}]
    plain = mcp_source.MCPSource("p", {"dialect": "duckdb", "tools": {"query": "run"}})
    asyncio.run(plain.query("SELECT 1 AS n")), asyncio.run(plain.query("SELECT 1 AS n"))
    assert len(calls) == 4
    mcp_source._CACHE.clear()
