"""Email "ticket" via Resend. A stub that logs to the timeline when keys are missing."""
from __future__ import annotations

import html

import httpx

from .. import bus
from ..config import get_settings


def send(subject: str, body: str) -> dict:
    s = get_settings()
    if not s.email_on:
        bus.emit("actor", "email (stub)", f"RESEND not configured; would send: {subject}")
        return {"ok": True, "stub": True}
    try:
        r = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {s.resend_api_key}"},
            json={"from": s.alert_email_from, "to": [s.alert_email_to], "subject": subject,
                  "html": "<pre>" + html.escape(body) + "</pre>"},
            timeout=15,
        )
        ok = r.status_code < 300
        bus.emit("actor", "email sent" if ok else "email FAILED", f"{subject} (HTTP {r.status_code})")
        return {"ok": ok, "status": r.status_code}
    except Exception as exc:
        bus.emit("actor", "email FAILED", f"{type(exc).__name__}")
        return {"ok": False}
