"""Access control: login token, public demo mode, rate limits. No lifespan, no LLM."""
from fastapi.testclient import TestClient

from agentact import security
from agentact.config import get_settings
from agentact.server import app


def _client(token="", demo=False):
    s = get_settings()
    s.agentact_admin_token, s.agentact_public_demo = token, demo
    security._hits.clear()
    return TestClient(app)


def test_open_without_token():
    c = _client()
    assert c.get("/health").status_code == 200
    assert c.post("/mode", json={}).status_code == 200


def test_token_required_and_cookie_login():
    c = _client("s3cret-token")
    assert c.get("/health").status_code == 200
    assert c.post("/inject", json={"scenario": "cpa_spike"}).status_code == 401
    assert c.post("/load-memory").status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.post("/login", json={"token": "wrong"}).status_code == 401
    r = c.post("/login", json={"token": "s3cret-token"})
    assert r.status_code == 200
    cookie = r.cookies.get(security.SESSION_COOKIE)
    assert cookie and "s3cret" not in cookie  # an HMAC, not the token
    assert c.post("/mode", json={}).status_code == 200


def test_bearer_token():
    c = _client("s3cret-token")
    assert c.post("/mode", json={}, headers={"Authorization": "Bearer s3cret-token"}).status_code == 200
    assert c.post("/mode", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_public_demo_keeps_admin_locked():
    c = _client("s3cret-token", demo=True)
    assert c.post("/mode", json={}).status_code == 200
    assert c.get("/config").status_code == 200
    assert c.post("/load-memory").status_code == 401


def test_rate_limit():
    c = _client()
    codes = [c.post("/say", json={"text": ""}).status_code for _ in range(32)]
    assert 429 in codes


def teardown_module():
    _client()
