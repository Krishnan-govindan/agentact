"""Slack alert. A stub that logs to the timeline unless SLACK_BOT_TOKEN and SLACK_CHANNEL_ID exist."""
from __future__ import annotations

import httpx

from .. import bus
from ..config import get_settings


def post(text: str, how: str = "") -> dict:
    s = get_settings()
    if not s.slack_on:
        bus.emit("actor", "slack (stub)", f"no Slack bot token; would post: {text}", how=how)
        return {"ok": True, "stub": True}
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    if how:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"How I computed this: {how[:2500]}"}]})
    try:
        r = httpx.post("https://slack.com/api/chat.postMessage",
                       headers={"Authorization": f"Bearer {s.slack_bot_token}"},
                       json={"channel": s.slack_channel_id, "text": text, "blocks": blocks}, timeout=15)
        ok = r.status_code < 300 and r.json().get("ok")
        bus.emit("actor", "slack sent" if ok else "slack FAILED", text)
        return {"ok": bool(ok)}
    except Exception as exc:
        bus.emit("actor", "slack FAILED", type(exc).__name__)
        return {"ok": False}
