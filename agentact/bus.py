"""In-process event timeline (agent, step, detail, ts) for the UI and the CLI.

Events are also appended to data/timeline.jsonl so the server shows history
after a restart.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
LOG = Path(os.environ.get("AGENTACT_DATA_DIR") or ROOT / "data").resolve() / "timeline.jsonl"
_LOCK = threading.Lock()
_events: list[dict] = []
_subscribers: list[Callable[[dict], None]] = []
_echo = False


def echo(on: bool = True) -> None:
    """Print events as they happen (CLI)."""
    global _echo
    _echo = on


def subscribe(fn: Callable[[dict], None]) -> None:
    _subscribers.append(fn)


def emit(agent: str, step: str, detail: str = "", **data: Any) -> dict:
    ev = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "agent": agent,
        "step": step,
        "detail": detail,
        "data": data,
    }
    with _LOCK:
        _events.append(ev)
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(json.dumps(ev, default=str) + "\n")
    if _echo:
        print(f"[{ev['ts'][11:19]}] {agent:12} {step:22} {detail}")
        for k in ("sql",):
            if data.get(k):
                print("    " + str(data[k]).strip().replace("\n", "\n    "))
    for fn in list(_subscribers):
        try:
            fn(ev)
        except Exception:
            pass
    return ev


def history(limit: int = 300) -> list[dict]:
    if not LOG.exists():
        return []
    lines = LOG.read_text().splitlines()[-limit:]
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out
