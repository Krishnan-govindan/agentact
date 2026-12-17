"""The public-dataset loader on a tiny file shaped like Criteo's (CI never downloads the real one).

The rows exercise what the real file taught us: an order can follow displays of several
campaigns, `attribution` is set per impression, and CSV sniffing must not turn counts into floats.
"""
import asyncio
import gzip
import hashlib
import http.server
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from agentact import datasets, orders as od, semantic as sem
from agentact.datasets import criteo, targets
from agentact.datasets.download import DownloadError, fetch

HEADER = ("timestamp\tuid\tcampaign\tconversion\tconversion_timestamp\tconversion_id\tattribution\tclick\t"
          "click_pos\tclick_nb\tcost\tcpo\ttime_since_last_click\t" + "\t".join(f"cat{i}" for i in range(1, 10)))
#          ts     campaign conv conv_id attr click  cost      cpo
IMPRESSIONS = [
    (0,     7, 0, -1,  0, 1, 0.0010, 0.20),   # hour 0, campaign 7
    (100,   7, 1, 501, 1, 1, 0.0020, 0.30),   # order 501, attributed impression in campaign 7, hour 0
    (200,   9, 0, -1,  0, 0, 0.0005, 0.10),   # hour 0, campaign 9
    (3700,  9, 1, 501, 0, 0, 0.0005, 0.10),   # order 501 also followed a campaign 9 display, not attributed
    (3800,  9, 1, 502, 1, 1, 0.0030, 0.50),   # order 502, attributed, campaign 9, hour 1
    (3900,  9, 1, 502, 1, 0, 0.0010, 0.40),   # order 502's last attributed impression (hour 1): cpo 0.40
    (7300,  7, 1, 503, 0, 1, 0.0010, 0.60),   # order 503 never attributed: not counted
    (7400,  7, 0, -1,  0, 0, 0.0010, 0.60),   # hour 2
]


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    path = tmp_path_factory.mktemp("criteo") / "mini.tsv.gz"
    with gzip.open(path, "wt") as f:
        f.write(HEADER + "\n")
        for ts, camp, conv, cid, attr, click, cost, cpo in IMPRESSIONS:
            f.write("\t".join(map(str, [ts, 1, camp, conv, ts + 50 if conv else -1, cid, attr, click, 0, 1,
                                        cost, cpo, 0] + [1] * 9)) + "\n")
    return path


def test_rollup(source, tmp_path):
    con = duckdb.connect()
    con.execute(f"SELECT * FROM read_parquet('{criteo.rollup(tmp_path, source=source)}')")
    got = {(r[0], r[1]): r[2:] for r in con.fetchall()}
    k = criteo.SCALE
    assert got[(7, 0)] == (2, 2, pytest.approx(0.003 * k), 1, pytest.approx(0.30 * k))   # order 501 in campaign 7
    assert got[(9, 0)] == (1, 0, pytest.approx(0.0005 * k), 0, 0)
    assert got[(9, 1)] == (3, 1, pytest.approx(0.0045 * k), 1, pytest.approx(0.40 * k))  # 502 once, last cpo
    assert got[(7, 2)] == (2, 1, pytest.approx(0.002 * k), 0, 0)                          # 503 not attributed
    assert sum(v[3] for v in got.values()) == 2
    types = {r[0]: r[1] for r in con.execute(
        f"DESCRIBE SELECT * FROM read_parquet('{criteo.rollup(tmp_path, source=source)}')").fetchall()}
    assert types["clicks"] == types["conversions"] == types["impressions"] == "BIGINT"


def _mapping(prefix):
    return sem.Mapping(id="MAP-c", connection="c", table=f"{prefix}ad_hourly", time="event_hour",
                       entity="campaign_ref", entity_table=f"{prefix}campaigns", entity_key="campaign_ref",
                       name_col="campaign_name", status_col="status", channel_col="channel",
                       objective_col="objective",
                       measures={m: m for m in ("spend", "impressions", "clicks", "conversions", "revenue")})


def test_load_into_files_and_query(source, tmp_path):
    """Load into DuckDB and SQLite files and every server database the run can reach
    (Postgres, MySQL, MariaDB, ClickHouse in CI); the same order finds the same campaigns."""
    from tests import warehouses

    end = datetime(2026, 12, 17, 18)
    servers = warehouses.load_targets("criteo_test")
    urls = [f"duckdb://{tmp_path}/c.duckdb", f"sqlite://{tmp_path}/c.sqlite"] + [u for u, _r, _p in servers]
    lines = datasets.load("criteo", urls, cache_dir=tmp_path / "cache", source=source, end=end)
    assert len(lines) == len(urls) and all("4 rows" in line for line in lines), lines

    duck = duckdb.connect(str(tmp_path / "c.duckdb"), read_only=True)
    assert duck.execute("SELECT max(event_hour), min(event_hour) FROM main.ad_hourly").fetchone() == (
        end, datetime(2026, 12, 17, 16))
    assert duck.execute("SELECT count(*), sum(conversions) FROM main.campaigns JOIN main.ad_hourly USING "
                        "(campaign_ref)").fetchone() == (4, 2)
    info = dict(duck.execute("SELECT key, value FROM main.dataset_info").fetchall())
    assert "CC BY-NC-SA" in info["license"] and info["end"] == "2026-12-17 18:00:00"
    lite = sqlite3.connect(tmp_path / "c.sqlite")
    assert lite.execute("SELECT max(event_hour), typeof(clicks) FROM ad_hourly").fetchone() == (
        "2026-12-17 18:00:00", "integer")

    # the order, as of the hour after the data ends (a replay clock: no database clock involved)
    metrics = sem.parse(sem.default_metric_records())["metrics"]
    o = od.Order(id="SO-1", metric="cpa", window_hours=48, op=">", threshold=1, actions=[], scope={})
    clock = sem.Clock(now=end + timedelta(hours=1))

    def found(con, prefix, dialect):
        cur = con.execute(sem.compile_order(o, metrics["cpa"], _mapping(prefix), dialect, clock))
        cols = [d[0] for d in cur.description]
        return sorted((r[cols.index("campaign_id")], round(float(r[cols.index("value")]), 2)) for r in cur.fetchall())

    want = found(duck, "main.", "duckdb")
    assert [x[0] for x in want] == ["criteo_7", "criteo_9"]
    assert found(lite, "", "sqlite") == want
    duck.close()
    for url, reader, prefix in servers:
        db = reader()
        try:
            assert found(db, prefix, db.dialect) == want, url.split("@")[-1]
        finally:
            db.close()


def test_target_urls(monkeypatch):
    monkeypatch.setenv("TEST_PW", "s3cret")
    t = targets.Target("postgres://admin@db:5432/criteo?password_env=TEST_PW&sslmode=disable")
    assert (t.user, t.password, t.database, t.schema, t.host, t.port) == ("admin", "s3cret", "criteo", "criteo",
                                                                         "db", 5432)
    assert targets.Target("mysql://root:pw@h/x").display() == "mysql://root@h/x"  # no password shown
    assert targets.Target("duckdb:///tmp/a.duckdb").schema == "main"
    with pytest.raises(targets.TargetError):
        targets.Target("postgres://u@h/db?password_env=NOT_SET_ANYWHERE")
    with pytest.raises(targets.TargetError):
        targets.Target("postgres://u@h/bad;name")
    with pytest.raises(targets.TargetError):
        datasets.load("criteo", ["oracle://u@h/x"], source=Path("/nonexistent"))


@pytest.mark.parametrize("pw,ok", [("ReadOnly2026demo", True), ("short1A", False), ("alllowercase2026", False),
                                   ("Has'Quote2026x", False), ("NoDigitsHereAtAll", False)])
def test_readonly_password_rules(pw, ok):
    if ok:
        targets.check_readonly("agentact_ro", pw)
    else:
        with pytest.raises(targets.TargetError):
            targets.check_readonly("agentact_ro", pw)


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    (root / "f.bin").write_bytes(b"x" * 300_000)
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(root), **k)  # noqa: E731
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/f.bin"
    httpd.shutdown()


def test_download_checks_size_and_sha(server, tmp_path):
    good = hashlib.sha256(b"x" * 300_000).hexdigest()
    dest = fetch(server, tmp_path / "out" / "f.bin", size=300_000, sha256=good, progress=False)
    assert dest.read_bytes() == b"x" * 300_000
    assert fetch("http://127.0.0.1:9/unused", dest, size=300_000, sha256=good, progress=False) == dest  # cached
    with pytest.raises(DownloadError):
        fetch(server, tmp_path / "bad" / "f.bin", size=300_000, sha256="0" * 64, progress=False)
    assert not (tmp_path / "bad" / "f.bin").exists()
