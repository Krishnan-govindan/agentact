"""Any business data, not only ads: taxi-like trips (one row per trip) and daily store sales (a
DATE column), mapped with their own measures, breakdowns and entity names.

The same rows go into every database the run can reach (tests/warehouses.py; CI: SQLite,
DuckDB, Postgres, MySQL, MariaDB, ClickHouse). Charts, orders and the entity table must give
the same answers everywhere, live and replayed; one answer is also worked out by hand.
"""
import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from agentact import connect, orders as od, semantic as sem, sources
from agentact.sources import guard_sql
from tests import warehouses
from tests.test_dialects import _norm, _run
from tests.warehouses import same

HOUR = dt.timedelta(hours=1)
NOW = dt.datetime.now(dt.UTC).replace(tzinfo=None, minute=0, second=0, microsecond=0)
TODAY = NOW.date()

ZONES = [("Midtown", "Manhattan"), ("Chelsea", "Manhattan"), ("Harlem", "Manhattan"), ("Astoria", "Queens"),
         ("Flushing", "Queens"), ("Jamaica", "Queens"), ("Williamsburg", "Brooklyn"), ("Bushwick", "Brooklyn"),
         ("Red Hook", "Brooklyn")]
NEW_ZONE_HOURS = 20  # Red Hook started 20 hours ago: nothing to compare it with before that
STORES = [("Downtown", "north"), ("Harbor", "north"), ("Mall", "south"), ("Airport", "south"), ("Pop-up", "south")]
NEW_STORE_DAYS = 10

TRIP_COLS = [("pickup", "ts"), ("zone", "text"), ("borough", "text"), ("payment", "text"), ("fare", "money"),
             ("tip", "money"), ("distance", "money"), ("passengers", "int")]
SALE_COLS = [("day", "date"), ("store", "text"), ("region", "text"), ("amount", "money"), ("units", "int")]


def _trips():
    out = []
    for h in range(24 * 20):
        for i, (zone, borough) in enumerate(ZONES):
            if zone == "Red Hook" and h >= NEW_ZONE_HOURS:
                continue
            for j in range(1 + (h * 7 + i) % 3):
                k = h * 31 + i * 7 + j
                card = k % 3 != 0
                fare = round(5 + k * 13 % 40 + (k % 4) / 4, 2)
                out.append(((NOW - h * HOUR + dt.timedelta(minutes=5 + 17 * j)).strftime("%Y-%m-%d %H:%M:%S"),
                            zone, borough, "card" if card else "cash", fare, round(fare * 0.15, 2) if card else 0,
                            round(0.5 + k * 7 % 90 / 10, 1), 1 + k % 4))
    return out


def _sales():
    out = []
    for d in range(120):
        for i, (store, region) in enumerate(STORES):
            if store == "Pop-up" and d >= NEW_STORE_DAYS:
                continue
            k = d * 5 + i
            out.append(((TODAY - dt.timedelta(days=d)).isoformat(), store, region,
                        round(200 + k * 37 % 500 + (k % 4) / 4, 2), 3 + k * 11 % 40))
    return out


TRIPS_ROWS, SALES_ROWS = _trips(), _sales()
TRIPS = sem.Mapping(
    id="MAP-trips", connection="trips", table="trips", time="pickup", entity="zone", entity_noun="zone",
    measures={"trips": "*", "fare": "fare", "tips": "tip", "distance": "distance", "passengers": "passengers"},
    units={"fare": "currency", "tips": "currency", "distance": "number", "passengers": "count"},
    dimensions={"borough": "borough", "payment": "payment"})
SALES = sem.Mapping(
    id="MAP-sales", connection="sales", table="sales", time="day", time_is_date=True, entity="store",
    entity_noun="store", measures={"sales": "amount", "orders": "*", "units": "units"},
    units={"sales": "currency", "units": "count"}, dimensions={"region": "region"})
DEFAULTS = sem.parse(sem.default_metric_records())["metrics"]


def _queries(mp, clock):
    metrics = sem.metrics_on(DEFAULTS, mp)
    q = {}
    specs, orders = ({
        "zone": {"metrics": ["average fare", "trips"], "by": "zone", "window_hours": 24},
        "hourly": {"metrics": ["trips", "tips"], "by": "hour", "window_hours": 48},
        "payment_prev": {"metrics": ["tips", "avg_tips"], "by": "payment", "window_hours": 72,
                         "compare": "previous_period"},
        "zone_prev": {"metrics": ["fare"], "by": "zone", "window_hours": 24, "compare": "previous_period"},
        "borough_flag": {"metrics": ["fare", "avg_distance"], "by": "borough", "window_hours": 168,
                         "flag": {"metric": "average fare", "op": ">", "threshold": 25, "threshold_unit": "currency"}},
        "queens_daily": {"metrics": ["passengers"], "by": "day", "window_hours": 336, "filters": {"borough": "Queens"}},
        "weekly": {"metrics": ["distance", "trips"], "by": "week", "window_hours": 480},
        "card_total": {"metrics": ["fare", "tips", "trips"], "by": "total", "window_hours": 24,
                       "filters": {"payment": "card"}},
    }, [("avg_fare", ">", 24, 24), ("trips", "<", 8, 2), ("avg_tips", "<", 2.4, 6)]) if mp is TRIPS else ({
        "daily": {"metrics": ["sales", "orders"], "by": "day", "window_hours": 720},
        "weekly": {"metrics": ["units"], "by": "week", "window_hours": 24 * 84},
        "region_prev": {"metrics": ["sales", "average sales"], "by": "region", "window_hours": 720,
                        "compare": "previous_period"},
        "store": {"metrics": ["sales", "units"], "by": "store", "window_hours": 168},
        "south_total": {"metrics": ["sales"], "by": "total", "window_hours": 720, "filters": {"region": "south"}},
    }, [("sales", ">", 2000, 168), ("avg_units", "<", 20, 72)])
    for name, spec in specs.items():
        v, notes = sem.build_view(spec, metrics, "V-1", mp=mp)
        assert v is not None and not notes, (name, notes)
        q["view_" + name] = lambda d, v=v: sem.view_sql(v, mp, metrics, d, clock)
    for metric, op, thr, w in orders:
        o = od.Order(id="SO-1", metric=metric, window_hours=w, op=op, threshold=thr, actions=["slack_alert"])
        q[f"order_{metric}"] = lambda d, o=o, m=metric: sem.compile_order(o, metrics[m], mp, d, clock)
    first = metrics[next(iter(mp.measures))]
    q["table"] = lambda d: sem.overview_sql(mp, first, 24 * (7 if mp is SALES else 1), d, clock, biggest_first=True)
    avg = metrics["avg_fare" if mp is TRIPS else "avg_sales"]
    busiest = next(iter(mp.measures))
    q["table_busiest"] = lambda d: sem.overview_sql(mp, avg, 24, d, clock, biggest_first=busiest)
    return q


REPLAY = sem.Clock(now=NOW - 72 * HOUR, shift_hours=72)  # 72 hours "haven't arrived"; the cursor reads as NOW - 1h
QUERIES = {f"{mp.connection}_{clock_name}_{k}": f
           for mp in (TRIPS, SALES) for clock_name, clock in (("live", sem.LIVE), ("replay", REPLAY))
           for k, f in _queries(mp, clock).items()}


@pytest.fixture(scope="module")
def dbs(tmp_path_factory):
    out = warehouses.open_all("any_data_test", tmp_path_factory.mktemp("any"))
    try:
        for db in out.values():
            db.create("trips", TRIP_COLS, TRIPS_ROWS)
            db.create("sales", SALE_COLS, SALES_ROWS)
        yield out
    finally:
        warehouses.close_all(out)


@pytest.mark.parametrize("query", list(QUERIES))
def test_same_answers_on_every_database(dbs, query):
    truth = _norm(_run(dbs["duckdb"], QUERIES[query]("duckdb")))
    assert truth, f"{query} returned nothing on DuckDB; the fixture data should show something"
    for name, db in dbs.items():
        if name != "duckdb":
            sql = QUERIES[query](db.dialect)
            guard_sql(sql, db.dialect)
            got = _norm(_run(db, sql))
            assert same(got, truth), f"{name} differs on {query}:\n{sql}\n{got[:3]}\nvs\n{truth[:3]}"


@pytest.mark.parametrize("dialect", ["tsql", "oracle", "bigquery", "snowflake", "trino"])
def test_compiles_for_databases_we_cannot_run_here(dialect):
    import sqlglot

    for name, make in QUERIES.items():
        sql = make(dialect)
        guard_sql(sql, dialect)
        sqlglot.parse_one(sql, read=dialect)


def test_average_fare_by_borough_worked_out_by_hand(dbs):
    since = NOW - 168 * HOUR
    got = {}
    for t, _zone, borough, _pay, fare, *_ in TRIPS_ROWS:
        if dt.datetime.strptime(t, "%Y-%m-%d %H:%M:%S") >= since:
            got.setdefault(borough, []).append(fare)
    want = {b: round(sum(f) / len(f), 2) for b, f in got.items()}
    for name, db in dbs.items():
        rows = {r["label"]: r for r in map(lambda r: {k.lower(): v for k, v in r.items()},
                                          _run(db, QUERIES["trips_live_view_borough_flag"](db.dialect)))}
        assert {b: round(float(r["flag_value"]), 2) for b, r in rows.items()}.keys() == want.keys(), name
        for b, r in rows.items():
            assert abs(float(r["flag_value"]) - want[b]) <= 0.0100001, (name, b)
            assert int(r["flagged"]) == int(want[b] > 25), (name, b)


def test_a_date_column_counts_whole_days(dbs):
    """7 days of a DATE column is 7 days of sales (each day counts from its midnight)."""
    for name, db in dbs.items():
        rows = _run(db, QUERIES["sales_live_view_store"](db.dialect))
        units = {r["label"] if "label" in r else r["LABEL"]: r for r in rows}
        want = sum(u for d, s, _r, _a, u in SALES_ROWS
                   if s == "Downtown" and dt.date.fromisoformat(d) >= (NOW - 168 * HOUR).date()
                   and dt.datetime.fromisoformat(d) >= NOW - 168 * HOUR)
        assert int(float({k.lower(): v for k, v in units["Downtown"].items()}["m_units"])) == want, name


def test_new_things_have_nothing_to_compare_with(dbs):
    for name, db in dbs.items():
        rows = {r["label"]: r for r in map(lambda r: {k.lower(): v for k, v in r.items()},
                                          _run(db, QUERIES["trips_live_view_zone_prev"](db.dialect)))}
        assert rows["Red Hook"]["p_fare"] is None and int(rows["Red Hook"]["p_full"]) == 0, name
        assert rows["Midtown"]["p_fare"] is not None, name


def test_replay_hides_what_has_not_arrived(dbs):
    rows = _norm(_run(dbs["duckdb"], QUERIES["trips_replay_view_hourly"]("duckdb")))
    labels = [dict(r)["label"] for r in rows]
    assert len(labels) == 48 and max(labels) == (NOW - HOUR).strftime("%Y-%m-%d %H:%M:%S")


# ---- the semantic layer's own rules -------------------------------------------------------------

def test_each_mapping_gets_its_own_metrics_and_no_ad_ones():
    m = sem.metrics_on(DEFAULTS, TRIPS)
    assert {"trips", "fare", "avg_fare", "tips", "avg_tips", "distance", "passengers", "avg_passengers"} <= set(m)
    assert not {"cpa", "ctr", "roas", "spend"} & set(m), "ad metrics need ad measures"
    assert sem.unit_of(m["fare"]) == "currency" and sem.unit_of(m["trips"]) == "count"
    assert sem.unit_of(m["avg_passengers"]) == "number" and sem.unit_of(m["distance"]) == "number"
    assert sem.short_name(m["tips"]) == "Tips" and sem.short_name(DEFAULTS["cpa"]) == "CPA"
    assert sem.resolve_metric("average fare", m) == "avg_fare" and sem.resolve_metric("number of trips", m) == "trips"
    ads = sem.metrics_on(DEFAULTS, sem.DEMO_MAPPING)
    assert "cpa" in ads and "rows" not in ads and "avg_spend" not in ads


def test_breakdowns_by_their_own_names():
    assert sem.resolve_dimension("by zone", TRIPS) == "campaign"  # the entity
    assert sem.resolve_dimension("zones", TRIPS) == "campaign"
    assert sem.resolve_dimension("borough", TRIPS) == "borough"
    assert sem.resolve_dimension("by payment", TRIPS) == "payment"
    assert sem.resolve_dimension("daily", TRIPS) == "day"
    v, notes = sem.build_view({"metrics": ["trips"], "by": "channel"}, sem.metrics_on(DEFAULTS, TRIPS), "V-1", mp=TRIPS)
    assert v is None and "zone, borough, payment" in notes[0]
    v, notes = sem.build_view({"metrics": ["trips"], "filters": {"weather": "rain"}}, sem.metrics_on(DEFAULTS, TRIPS),
                              "V-1", mp=TRIPS)
    assert v.by == "total" and "can't filter by 'weather'" in notes[0]
    v, _ = sem.build_view({"metrics": ["average fare"], "by": "zone", "filters": {"borough": "Queens"}},
                          sem.metrics_on(DEFAULTS, TRIPS), "V-1", mp=TRIPS)
    assert v.title == "Average fare by zone" and v.filters.dims == {"borough": "Queens"}
    assert sem.describe_view(v, sem.metrics_on(DEFAULTS, TRIPS), "zone") == \
        "average fare by zone over the last 1 day, only borough Queens"


@pytest.mark.parametrize("bad", [
    {"measures": {"value": "fare"}}, {"measures": {"rows": "fare"}}, {"measures": {"Fare": "fare"}},
    {"measures": {"fare": "fare; drop table x"}}, {"dimensions": {"hour": "pickup"}},
    {"dimensions": {"zone_type": "e.kind"}}, {"units": {"fare": "dollars"}}, {"entity_noun": "Zone!"}])
def test_unsafe_mappings_refused(bad):
    with pytest.raises(Exception):
        sem.Mapping.model_validate({**TRIPS.model_dump(), **bad})


def test_vocabulary_tells_the_llm_what_this_data_has():
    text = sem.vocabulary(TRIPS, sem.metrics_on(DEFAULTS, TRIPS))
    assert "trips (one per row)" in text and "fare (fare)" in text and "borough" in text and "zone" in text
    assert "avg_fare (Average fare)" in text


# ---- connecting: presets, the dataset's own mapping, the LLM's proposal (columns checked) ---------

SCHEMA = [{"table": "public.trips", "columns": [{"name": c, "type": {"ts": "timestamp", "date": "date"}.get(k, "text")}
                                                 for c, k in TRIP_COLS]},
          {"table": "public.sales", "columns": [{"name": c, "type": {"date": "Date"}.get(k, "numeric")}
                                                for c, k in SALE_COLS]},
          {"table": "public.dataset_info", "columns": [{"name": "key", "type": "text"}, {"name": "value", "type": "text"}]}]


class _Src:
    name, dialect = "x", "postgres"

    def __init__(self, info=None):
        self.info = info or []

    async def schema(self):
        return SCHEMA

    async def query(self, sql):
        return [{"key": k, "value": v} for k, v in self.info]


def test_a_preset_mapping_needs_no_llm(monkeypatch):
    preset = {"table": "public.trips", "time": "pickup", "entity": "zone", "entity_noun": "zone",
              "measures": {"trips": "*", "fare": "fare", "ghost": "no_such_column"},
              "dimensions": {"borough": "borough"}}
    monkeypatch.setattr(sources, "load_connections", lambda: {"x": {"type": "mcp", "mapping": preset}})
    monkeypatch.setattr(sources, "get_source", lambda name: _Src())
    monkeypatch.setattr(connect, "chat_json", lambda *a: pytest.fail("no LLM for a preset"))
    mp, how = asyncio.run(connect.propose_mapping("x"))
    assert mp.measures == {"trips": "*", "fare": "fare"} and "ghost" in how and not mp.time_is_date


def test_a_loaded_dataset_brings_its_mapping(monkeypatch):
    import json

    info = [("dataset", "Test"), ("mapping", json.dumps({"table": "sales", "time": "day", "entity": "store",
                                                         "measures": {"sales": "amount", "orders": "*"}}))]
    monkeypatch.setattr(sources, "load_connections", lambda: {"x": {"type": "mcp"}})
    monkeypatch.setattr(sources, "get_source", lambda name: _Src(info))
    monkeypatch.setattr(connect, "chat_json", lambda *a: pytest.fail("no LLM for a loaded dataset"))
    mp, how = asyncio.run(connect.propose_mapping("x"))
    assert mp.table == "public.sales" and mp.time_is_date and "came with the dataset" in how


def test_the_llm_proposal_keeps_only_real_columns(monkeypatch):
    proposal = {"table": "public.trips", "time": "pickup", "entity": "zone", "entity_noun": "Zone",
                "measures": {"Fare": "fare", "trips": "*", "speed": "mph"}, "units": {"fare": "currency"},
                "dimensions": {"borough": "borough", "weather": "rain"}}
    monkeypatch.setattr(sources, "load_connections", lambda: {"x": {"type": "mcp"}})
    monkeypatch.setattr(sources, "get_source", lambda name: _Src())
    monkeypatch.setattr(connect, "chat_json", lambda *a: proposal)
    mp, how = asyncio.run(connect.propose_mapping("x"))
    assert mp.measures == {"fare": "fare", "trips": "*"} and mp.dimensions == {"borough": "borough"}
    assert mp.entity_noun == "zone" and mp.units == {"fare": "currency"}
    assert "speed" in how and "weather" in how
    proposal["time"] = "dropoff"
    with pytest.raises(ValueError):
        asyncio.run(connect.propose_mapping("x"))


@pytest.fixture
def on_trips(monkeypatch):
    saved = []

    async def current():
        parsed = sem.parse(sem.default_metric_records() + saved)
        parsed["mappings"] = {**parsed["mappings"], "demo": sem.DEMO_MAPPING}
        parsed["mappings"].setdefault("trips", TRIPS)
        parsed["source"], parsed["views"], parsed["view_ids"] = "trips", {}, []
        mp = parsed["mappings"]["trips"]
        parsed["mapping_in_use"], parsed["metrics_all"] = mp, dict(parsed["metrics"])
        parsed["metrics"] = sem.metrics_on(parsed["metrics"], mp)
        return "trips", parsed

    async def save(record, rec_id, quiet=False, background=False):
        saved.append(record)

    monkeypatch.setattr(connect, "current", current)
    monkeypatch.setattr(connect, "_save", save)
    monkeypatch.setattr(sources, "get_source", lambda name: _Src())
    return saved


def test_define_metrics_from_this_datas_measures(on_trips):
    reply = asyncio.run(connect.define_metric("tip_rate", "SUM(tips) / NULLIF(SUM(fare), 0)", "Tip rate"))
    assert "Tip rate" in reply and "(ratio)" in reply and on_trips
    with pytest.raises(ValueError, match="spend is not a measure on trips"):
        asyncio.run(connect.define_metric("cpa2", "SUM(spend) / NULLIF(SUM(trips), 0)"))


def test_map_new_measures_and_breakdowns(on_trips):
    assert "measure" in asyncio.run(connect.map_column("vendor", "payment"))  # which kind? asked, not saved
    assert not on_trips
    asyncio.run(connect.map_column("dimension:paid_by", "payment"))
    asyncio.run(connect.map_column("measure:riders", "passengers"))
    mp = sem.parse(on_trips)["mappings"]["trips"]
    assert mp.dimensions["paid_by"] == "payment" and mp.measures["riders"] == "passengers" and mp.version == 3
    assert "no column" in asyncio.run(connect.map_column("measure:x", "nope"))


def test_the_entity_table_shows_this_datas_own_columns(dbs, monkeypatch):
    from fastapi.testclient import TestClient

    from agentact import replay, security, server
    from agentact.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "agentact_admin_token", "")
    monkeypatch.setattr(s, "agentact_public_demo", False)
    security._hits.clear()

    class Src:
        name, dialect = "trips", "duckdb"

        async def query(self, sql):  # as every real source does: decimals to floats, times to text
            return sources.normalize_rows(_run(dbs["duckdb"], guard_sql(sql, "duckdb")))

    async def current():
        parsed = sem.parse(sem.default_metric_records())
        parsed["mappings"] = {"trips": TRIPS, "demo": sem.DEMO_MAPPING}
        parsed["views"], parsed["source"], parsed["mapping_in_use"] = {}, "trips", TRIPS
        parsed["metrics"] = sem.metrics_on(parsed["metrics"], TRIPS)
        return "trips", parsed

    monkeypatch.setattr(connect, "current", current)
    monkeypatch.setattr(sources, "get_source", lambda name: Src())
    monkeypatch.setattr(replay, "load_connections", lambda: {"trips": {"type": "mcp", "replay": "off"}})
    server._OVERVIEW.clear()
    state = TestClient(server.app).get("/state").json()
    server._OVERVIEW.clear()
    t = state["table"]
    assert t["noun"] == "zone" and t["metric"]["id"] == "avg_fare" and t["measures"][:2] == ["trips", "fare"]
    trips = [c["values"]["trips"] for c in state["campaigns"]]
    assert trips == sorted(trips, reverse=True) and len(trips) == len(ZONES)  # the busiest first
    top = state["campaigns"][0]
    assert abs(top["value"] - top["values"]["fare"] / top["values"]["trips"]) < 0.01  # average fare
