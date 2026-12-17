"""Access control for the web app and API.

- AGENTACT_ADMIN_TOKEN set: the UI and every endpoint need a login (a signed,
  HttpOnly session cookie) or `Authorization: Bearer <token>`.
- AGENTACT_PUBLIC_DEMO=true: visitors may read and drive the demo (say,
  inject, ingest, tick, approve), but admin actions (reloading memory,
  managing connections) still need the token.
- No token: open, for local development only (the server logs a warning).
Webhook tools (/tools/*) keep their own shared-secret check.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections import defaultdict, deque

from .config import get_settings

SESSION_COOKIE = "agentact_session"
PUBLIC_PATHS = {"/health", "/login", "/logout", "/favicon.ico"}
DEMO_POSTS = {"/say", "/inject", "/reset", "/tick", "/approve", "/ingest", "/mode", "/transcribe"}
ADMIN_PREFIXES = ("/load-memory", "/connections", "/calls")  # calls hold what people said
RATE_LIMITED = {"/say": 30, "/transcribe": 20, "/ingest": 30, "/tools/say": 30}  # per minute per client


def token() -> str:
    return get_settings().agentact_admin_token or ""


def session_value(tok: str) -> str:
    """What the cookie holds: an HMAC of the token, never the token itself."""
    return hmac.new(tok.encode(), b"agentact-session-v1", hashlib.sha256).hexdigest()


def check_token(candidate: str) -> bool:
    tok = token()
    return bool(tok) and hmac.compare_digest(candidate.encode(), tok.encode())


def is_authed(headers, cookies) -> bool:
    tok = token()
    if not tok:
        return True
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and check_token(auth[7:].strip()):
        return True
    cookie = cookies.get(SESSION_COOKIE, "")
    return bool(cookie) and hmac.compare_digest(cookie, session_value(tok))


def decide(method: str, path: str, headers, cookies) -> str:
    """'allow', 'login' (send the browser to /login) or 'deny' (401)."""
    if path in PUBLIC_PATHS or path.startswith("/tools/"):
        return "allow"
    if is_authed(headers, cookies):
        return "allow"
    admin = any(path.startswith(p) for p in ADMIN_PREFIXES)
    if get_settings().agentact_public_demo and not admin and (method == "GET" or path in DEMO_POSTS):
        return "allow"
    return "login" if method == "GET" and path == "/" else "deny"


_hits: dict[tuple[str, str], deque] = defaultdict(deque)


def rate_limited(path: str, client: str) -> bool:
    limit = RATE_LIMITED.get(path)
    if not limit:
        return False
    now = time.monotonic()
    q = _hits[(path, client)]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False
