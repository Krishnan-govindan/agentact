"""Replay to now: a public, historical dataset played back hour by hour as if it were live.

Public data is old and read-only, so nothing in the database changes. A replayed connection
has a cursor: the newest hour of data that has "arrived". Every query on it (orders, charts,
the campaigns table, the Investigator's facts) treats the hour after the cursor as now, works
that out here in UTC rather than from the database clock, and leaves out every row after the
cursor. Chart times move forward so the cursor's hour reads as the last full hour.

The cursor moves one hour forward on each watcher-loop tick and on each "ingest some data";
"Tick now" re-checks the current hour without moving it. It starts `replay_history_days` into
the data (so charts have history from the first minute), or `replay_runway_days` before its end
when that is later (years of data start near their end), and at the end of the data starts
over from there. It is kept in data/replay/<connection>.json, so a server restart carries on.

Which connections replay (`replay:` in config/connections.yaml):
  auto (default)  only a dataset AgentAct loaded itself: `cli load-public` writes a
                  dataset_info table next to the facts. Your own live data never replays.
  on              always (any historical data)
  off             never
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import semantic as sem
from .config import get_settings
from .sources import ROOT, _interpolate, load_connections
from .sql_dialects import transpile

STATE_DIR = Path(os.environ.get("AGENTACT_DATA_DIR") or ROOT / "data").resolve() / "replay"
HOUR = timedelta(hours=1)
_RANGE_TTL = 600  # seconds; the data's first/last hour only change when it is reloaded
_RANGES: dict[str, tuple[float, tuple, Optional[dict]]] = {}
_MOVE = asyncio.Lock()  # the watcher loop and the replay button never move the cursor at once


def mode(name: str) -> str:
    if name == "demo":
        return "off"
    raw = _interpolate((load_connections().get(name) or {}).get("replay", "auto"))
    if isinstance(raw, bool):  # YAML reads a bare on/off as a boolean
        return "on" if raw else "off"
    v = str(raw).strip().lower()
    v = {"true": "on", "yes": "on", "false": "off", "no": "off"}.get(v, v)
    return v if v in ("on", "off", "auto") else "auto"


def every_seconds(name: str) -> float:
    """`replay_every_seconds` on a connection: the watcher loop moves its replay at most this often
    (a server with a query quota). Asked-for steps (ingest, the button) always move it."""
    try:
        return float(_interpolate((load_connections().get(name) or {}).get("replay_every_seconds", 0)) or 0)
    except (TypeError, ValueError):
        return 0.0


def _hour(v) -> Optional[datetime]:
    """A time value as any database returns it, as a naive UTC datetime on the hour."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        dt = datetime(v.year, v.month, v.day)
    else:
        s = str(v).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            try:
                dt = datetime.fromtimestamp(float(s), tz=timezone.utc)  # epoch seconds
            except ValueError:
                return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(minute=0, second=0, microsecond=0)


def _real_hour() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)


def _lower(row: dict) -> dict:
    return {str(k).lower(): v for k, v in row.items()}


async def _dataset_info(mp: sem.Mapping, src) -> dict:
    """The key/value card `cli load-public` writes next to the facts; {} when there is none."""
    schema = mp.table.rsplit(".", 1)[0] + "." if "." in mp.table else ""
    try:
        rows = await src.query(transpile(f"SELECT * FROM {schema}dataset_info", src.dialect))
    except Exception:
        return {}
    out = {}
    for r in map(_lower, rows):
        if r.get("key"):
            out[str(r["key"])] = str(r.get("value") or "")
    return out


async def _range(name: str, mp: sem.Mapping, src) -> Optional[dict]:
    key = (mp.table, mp.time)
    hit = _RANGES.get(name)
    if hit and hit[1] == key and time.monotonic() - hit[0] < _RANGE_TTL:
        return hit[2]
    rows = await src.query(transpile(
        f"SELECT MIN({mp.time}) AS first_hour, MAX({mp.time}) AS last_hour FROM {mp.table}", src.dialect))
    r = _lower(rows[0]) if rows else {}
    first, last = _hour(r.get("first_hour")), _hour(r.get("last_hour"))
    out = {"first": first, "last": last, "info": await _dataset_info(mp, src)} if first and last else None
    _RANGES[name] = (time.monotonic(), key, out)
    return out


def _path(name: str) -> Path:
    return STATE_DIR / (re.sub(r"[^A-Za-z0-9_\-]", "_", name) + ".json")


def _load(name: str) -> dict:
    try:
        return json.loads(_path(name).read_text())
    except (OSError, ValueError):
        return {}


def _save(name: str, state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _path(name).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, _path(name))


def _start(first: datetime, last: datetime) -> datetime:
    """Where a replay begins: `replay_history_days` in (halfway through shorter data), or
    `replay_runway_days` before the end when that is later."""
    span = int((last - first) / HOUR)
    settings = get_settings()
    history = max(0, int(settings.replay_history_days)) * 24
    runway = max(1, int(getattr(settings, "replay_runway_days", 30))) * 24
    return max(first + HOUR * min(history, span // 2), last - HOUR * runway)


async def status(name: str, mp: Optional[sem.Mapping], src) -> Optional[dict]:
    """The replay of a connection right now, or None when it is live."""
    m = mode(name)
    if m == "off" or mp is None or src is None:
        return None
    rng = await _range(name, mp, src)
    if not rng or (m == "auto" and not rng["info"].get("dataset")):
        return None
    first, last = rng["first"], rng["last"]
    start = _start(first, last)
    saved = _load(name)
    cursor = _hour(saved.get("cursor"))
    if saved.get("table") != mp.table or cursor is None or not first <= cursor <= last:
        cursor, saved = start, {"table": mp.table, "cursor": start.isoformat(), "loops": 0,
                                "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _save(name, saved)
    real = _real_hour()
    dataset = (rng["info"].get("dataset") or (load_connections().get(name) or {}).get("description")
               or f"{name} ({mp.table})")
    return {"connection": name, "mode": m, "dataset": dataset, "short": dataset.split(" (")[0],
            "license": rng["info"].get("license"), "cursor": cursor, "first": first, "last": last,
            "start": start, "loops": int(saved.get("loops") or 0),
            "shift": int((real - cursor - HOUR) / HOUR), "shown_as": real - HOUR,
            "hour": int((cursor - first) / HOUR) + 1, "hours": int((last - first) / HOUR) + 1}


def clock_of(st: Optional[dict]) -> sem.Clock:
    return sem.Clock(now=st["cursor"] + HOUR, shift_hours=st["shift"]) if st else sem.LIVE


async def clock(name: str, mp: Optional[sem.Mapping], src) -> sem.Clock:
    return clock_of(await status(name, mp, src))


async def advance(name: str, mp: Optional[sem.Mapping], src, hours: int = 1,
                  force: bool = True) -> Optional[dict]:
    """The next hour arrives. At the end of the data the replay starts over. None when live.
    force=False (the watcher loop) waits for the connection's replay_every_seconds: the answer
    then says moved=False."""
    async with _MOVE:
        st = await status(name, mp, src)
        if not st:
            return None
        every, last = every_seconds(name), _load(name).get("updated")
        if not force and every and last:
            try:
                waited = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                waited = every
            if waited < every:
                return {**st, "looped": False, "moved": False}
        cursor = st["cursor"] + HOUR * max(1, int(hours))
        looped = cursor > st["last"]
        if looped:
            cursor = st["start"]
        saved = _load(name)
        saved.update(table=mp.table, cursor=cursor.isoformat(), loops=st["loops"] + int(looped),
                     updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        _save(name, saved)
        return {**await status(name, mp, src), "looped": looped, "moved": True}


def restart(name: str) -> bool:
    """Back to the start on the next query. True if there was a replay to restart."""
    try:
        _path(name).unlink()
        return True
    except FileNotFoundError:
        return False


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def describe(st: dict) -> str:
    """'Criteo ... replayed: data from 2026-12-01 13:00 UTC shown as the last full hour (hour 337 of 720)'."""
    return (f"{st['short']}, replayed: data from {_ts(st['cursor'])} shown as {_ts(st['shown_as'])}, "
            f"the last full hour (hour {st['hour']} of {st['hours']})")


def describe_step(st: dict) -> str:
    if st.get("looped"):
        return (f"the replay of {st['short']} reached the end of the data and started over: "
                f"hour {st['hour']} of {st['hours']} (data from {_ts(st['cursor'])}) is now the last full hour")
    return (f"the next replayed hour of {st['short']} arrived: data from {_ts(st['cursor'])}, "
            f"shown as {_ts(st['shown_as'])} (hour {st['hour']} of {st['hours']})")


def public(st: Optional[dict]) -> Optional[dict]:
    """JSON for the UI."""
    if not st:
        return None
    out = {k: (v.isoformat() + "Z" if isinstance(v, datetime) else v) for k, v in st.items()}
    out["text"] = describe(st)
    return out
