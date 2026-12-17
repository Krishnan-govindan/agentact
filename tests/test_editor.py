"""Semantics editor endpoints: validation and safety, with memory writes faked (no LLM, no Cognee)."""
import pytest
from fastapi.testclient import TestClient

from agentact import connect, semantic as sem
from agentact.config import get_settings
from agentact.server import app

SAVED: list[str] = []


@pytest.fixture(autouse=True)
def fake_memory(monkeypatch):
    s = get_settings()
    s.agentact_admin_token, s.agentact_public_demo = "", False
    SAVED.clear()

    async def current():
        parsed = sem.parse(sem.default_metric_records())
        parsed["mappings"] = {"demo": sem.DEMO_MAPPING}
        parsed["views"] = {}
        parsed["source"] = "demo"
        return "demo", parsed

    async def save(record, rec_id, quiet=False, background=False):
        SAVED.append(record)

    monkeypatch.setattr(connect, "current", current)
    monkeypatch.setattr(connect, "_save", save)
    from agentact import security
    security._hits.clear()


def test_define_metric_saves_a_versioned_record():
    c = TestClient(app)
    r = c.post("/semantics/metric", json={"id": "cpm", "expr": "SUM(spend) / NULLIF(SUM(impressions), 0) * 1000",
                                          "label": "CPM"})
    assert r.status_code == 200, r.text
    assert SAVED and '"id":"cpm"' in SAVED[-1] and '"version":2' in SAVED[-1]


@pytest.mark.parametrize("expr", ["SUM(cost_usd)", "SUM(spend); DROP TABLE x", "pg_sleep(5)"])
def test_unsafe_metric_refused(expr):
    r = TestClient(app).post("/semantics/metric", json={"id": "bad", "expr": expr})
    assert r.status_code == 400 and not SAVED


def test_bad_ids_and_columns_refused():
    c = TestClient(app)
    assert c.post("/semantics/metric", json={"id": "Bad Id", "expr": "SUM(spend)"}).status_code == 422
    assert c.post("/semantics/map", json={"role": "spend", "column": "x; drop table y"}).status_code == 422
    assert c.post("/semantics/map", json={"role": "Pass word", "column": "x"}).status_code == 422
    assert c.post("/semantics/map", json={"role": "measure:fare", "column": "x y"}).status_code == 422
    n = len(SAVED)  # a new name: is it a measure or a breakdown? Asked, nothing saved
    assert "measure" in c.post("/semantics/map", json={"role": "password", "column": "spend"}).json()["reply"]
    assert "no column" in c.post("/semantics/map", json={"role": "spend", "column": "nope"}).json()["reply"]
    assert len(SAVED) == n
    assert c.post("/semantics/view/remove", json={"id": "../etc"}).status_code == 422


def test_map_column_creates_new_mapping_version():
    r = TestClient(app).post("/semantics/map", json={"role": "conversions", "column": "conversions"})
    assert r.status_code == 200 and '"version":2' in SAVED[-1]
