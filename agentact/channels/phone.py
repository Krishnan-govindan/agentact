"""Outbound phone call via ElevenLabs. A stub that logs unless all phone settings exist."""
from __future__ import annotations

import httpx

from .. import bus
from ..config import get_settings


def call(summary: str, action_id: str = "", first_message: str = "") -> dict:
    s = get_settings()
    if not s.phone_on:
        bus.emit("actor", "phone call (stub)", f"ElevenLabs phone not configured; would call the owner: {first_message or summary}")
        return {"ok": True, "stub": True}
    body = {
        "agent_id": s.elevenlabs_agent_id,
        "agent_phone_number_id": s.elevenlabs_phone_number_id,
        "to_number": s.alert_to_number,
        "conversation_initiation_client_data": {
            "dynamic_variables": {"incident_summary": summary[:900], "action_id": action_id},
            "conversation_config_override": {"agent": {"first_message": (first_message or summary)[:400]}},
        },
    }
    try:
        r = httpx.post("https://api.elevenlabs.io/v1/convai/twilio/outbound-call",
                       headers={"xi-api-key": s.elevenlabs_api_key}, json=body, timeout=20)
        ok = r.status_code < 300 and r.json().get("success", False)
        bus.emit("actor", "phone call placed" if ok else "phone call FAILED", f"HTTP {r.status_code}")
        return {"ok": bool(ok)}
    except Exception as exc:
        bus.emit("actor", "phone call FAILED", type(exc).__name__)
        return {"ok": False}
