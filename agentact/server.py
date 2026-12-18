"""FastAPI app. This process owns Cognee storage (./.cognee) and runs the watcher loop.

Run: .venv/bin/python -m agentact.server   (http://localhost:8080)
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

# Read the platform's PORT/HOST before Cognee is imported: Cognee loads .env with override.
_BOOT_ENV = {k: os.environ.get(k) for k in ("PORT", "HOST")}

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import bus, llm, memory, orders as od, security, seed_memory, simulate, team, warehouse as wh
from .agents import actor, intake
from .config import get_settings

ROOT = Path(__file__).resolve().parent.parent
LOCK_FILE = Path(os.environ.get("AGENTACT_COGNEE_DIR") or ROOT / ".cognee").resolve() / "server.lock"

STATE = {
    "memory": True,
    "auto_watch": True,
    "live_feed": False,
    "panel": {"orders": [], "constraints": [], "lessons": [], "recalled_at": None, "records": []},
    "last_tick": None,
}
_tick_lock = asyncio.Lock()
_listeners: set[asyncio.Queue] = set()


# ---- background loops ------------------------------------------------------------

async def run_tick(reason: str) -> dict:
    if _tick_lock.locked() and reason == "watcher loop":
        return {"skipped": "a tick is already running"}
    async with _tick_lock:
        try:
            out = await team.tick(use_memory=STATE["memory"], dry_run=not STATE["memory"], background_write=True)
        except Exception as exc:
            bus.emit("team", "tick FAILED", f"{type(exc).__name__}: {str(exc)[:200]}")
            out = {"error": str(exc)[:200]}
        STATE["last_tick"] = {"at": _now(), "reason": reason, "result": out}
        asyncio.get_running_loop().create_task(refresh_panel())
        return out


async def watch_loop() -> None:
    interval = max(10, int(get_settings().watch_interval_seconds))
    while True:
        await asyncio.sleep(interval)
        if STATE["live_feed"] and not _tick_lock.locked():
            import random as _r
            await do_ingest(1 if _r.random() < 1 / 3 else 0, reason="live feed")
        elif STATE["auto_watch"] and not _tick_lock.locked():
            await replay_step("watcher loop")  # on replayed data, the next hour arrives first
            await run_tick("watcher loop")


async def replay_step(reason: str) -> tuple[str, dict | None]:
    """On a replayed connection (see replay.py) the next hour of data arrives.
    Returns (connection in use, the replay after the step, or None when it is live)."""
    from . import connect, replay, sources

    name, parsed = await connect.current()
    mp = parsed["mappings"].get(name)
    if name == "demo" or not mp:
        return name, None
    try:
        st = await replay.advance(name, mp, sources.get_source(name), force=reason.startswith("ingest"))
    except Exception as exc:
        bus.emit("system", "replay error", f"{name}: {str(exc)[:200]}")
        return name, None
    if st and st.get("moved"):
        _OVERVIEW.clear()
        # the loop's steps go to the timeline quietly; an ingest someone asked for is "data changed"
        step = "data changed" if reason.startswith("ingest") else "replay"
        if step == "data changed":
            await refresh_panel()
        bus.emit("system", step, replay.describe_step(st), orders=len(STATE["panel"]["orders"]),
                 replay=replay.public(st), source=reason)
    return name, st


async def do_ingest(n_bad: int | None = None, reason: str = "ingest", tick_now: bool = True) -> dict:
    """New data arrives, the UI is told, and the team checks it right away. On the demo that is a
    new hour of synthetic rows; on replayed data, the next replayed hour. Live data arrives by itself."""
    from . import replay

    name, st = await replay_step(reason)
    if name != "demo":
        if st and not st.get("moved"):  # the live feed on a connection that moves its replay slowly
            info = {"new_rows": 0, "replay": replay.public(st),
                    "say": f"{st['short']} moves at most every {replay.every_seconds(name):.0f} s; checking it now."}
        elif st:
            info = {"new_rows": 0, "replay": replay.public(st),
                    "say": f"The next hour of {st['short']} arrived (replayed real data, hour {st['hour']} "
                           f"of {st['hours']}, shown as {st['shown_as']:%H:00} UTC)."}
        else:
            info = {"new_rows": 0, "say": f"{name} is live data: new rows arrive by themselves, so there is "
                                          "nothing to ingest."}
            bus.emit("system", "nothing to ingest", f"{name} is live data; checking it now", source=reason)
        if not tick_now:
            asyncio.get_running_loop().create_task(run_tick(reason))
            return info
        return {**info, "tick": await run_tick(reason)}
    info = simulate.ingest(n_bad)
    await refresh_panel()
    n_orders = len(STATE["panel"]["orders"])
    bus.emit("system", "data changed",
             f"a new hourly reading arrived for {info['new_rows']} campaigns; "
             f"{len(info.get('over_40', []))} active campaign(s) now over $40 CPA"
             + (f" ({', '.join(info['over_40'])})" if info.get("over_40") else ""),
             orders=n_orders, over=info.get("over_40", []), source=reason)
    if not tick_now:  # asked by voice or text: reply first, the team acts right after
        asyncio.get_running_loop().create_task(run_tick(reason))
        return info
    out = await run_tick(reason)
    return {**info, "tick": out}


async def refresh_panel() -> None:
    """The 'from memory' panel: what recall returns right now."""
    try:
        items = await memory.recall_items(
            "standing orders, constraints and lessons", ["standing_orders", "lessons"], top_k=50
        )
        parsed = od.parse_records(i.text for i in items)
        records = [i.text for i in items if "JSON:" in i.text]
        names = _campaign_names()
        try:  # a metric of other data reads as its own name ("average fare"), its noun as the entity's
            from . import connect, semantic as sem

            conn, sp = await connect.current()
            mp, sems = sp["mappings"].get(conn), sp["metrics"]
        except Exception:
            mp, sems = None, {}

        def describe(rec) -> str:
            m = sems.get(rec.metric)
            if m is None or mp is None:
                return od.describe_order(rec, names)
            return od.describe_order(rec, names, sem.short_name(m)[:1].lower() + sem.short_name(m)[1:]
                                     if not sem.short_name(m).isupper() else sem.short_name(m),
                                     sem.unit_of(m), mp.entity_noun)

        def card(rec) -> dict:
            if rec.kind == "order":
                text, warn = describe(rec), od.order_warning(rec)
            elif rec.kind == "lesson":
                text, warn = od.describe_lesson(rec), None
            else:
                text, warn = od.describe_constraint(rec, names), None
            hist = parsed["history"].get(rec.id, [])
            newest = next((h for h in hist if h["version"] == rec.version), {})
            return {"id": rec.id, "kind": rec.kind, "version": rec.version, "text": text, "warning": warn,
                    "said_by": newest.get("said_by", ""), "words": newest.get("words", ""), "when": rec.effective_from,
                    "history": [h for h in hist if h["version"] != rec.version]}

        def order_key(r):
            return (r.kind != "order", r.kind != "constraint", int(r.id.split("-")[1]))

        active = sorted([*parsed["orders"].values(), *parsed["constraints"].values(), *parsed["lessons"].values()],
                        key=order_key)
        STATE["panel"] = {
            "orders": [o.model_dump() for o in parsed["orders"].values()],
            "constraints": [c.model_dump() for c in parsed["constraints"].values()],
            "lessons": [l.model_dump() for l in parsed["lessons"].values()],
            "cards": [card(r) for r in active],
            "cancelled": [card(r) for r in sorted(parsed["retired"].values(), key=order_key)],
            "records": records,
            "recalled_at": _now(),
        }
    except Exception as exc:
        bus.emit("memory", "panel recall failed", str(exc)[:160])


def _campaign_names() -> dict:
    """campaign id -> display name, from the demo warehouse and the live source's last overview."""
    names = {}
    try:
        names.update({r["campaign_id"]: r["name"] for r in wh.select("SELECT campaign_id, name FROM campaigns")})
    except Exception:
        pass
    for _t, rows, _r, _m in _OVERVIEW.values():
        names.update({r["campaign_id"]: r["name"] for r in rows})
    return names


async def panel_loop() -> None:
    while True:
        await refresh_panel()
        await asyncio.sleep(20)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---- app -------------------------------------------------------------------------

def _other_server_pid() -> int | None:
    """PID of another live AgentAct server holding ./.cognee, if any."""
    try:
        pid = int(LOCK_FILE.read_text().strip())
        if pid != os.getpid():
            os.kill(pid, 0)
            return pid
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        pass
    return None


def _release_lock() -> None:
    """Remove the lock only if this process owns it."""
    try:
        if LOCK_FILE.read_text().strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except (FileNotFoundError, ValueError):
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    other = _other_server_pid()
    if other:
        raise RuntimeError(f"another AgentAct server (pid {other}) already owns ./.cognee; stop it first")
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.write_text(str(os.getpid()))
    loop = asyncio.get_running_loop()

    def fan_out(ev: dict) -> None:
        for q in list(_listeners):
            loop.call_soon_threadsafe(q.put_nowait, ev)

    bus.subscribe(fan_out)
    bus.emit("system", "server started", "memory ON; watcher loop running; all memory is read from ./.cognee")
    if not security.token():
        bus.emit("system", "WARNING: no login", "AGENTACT_ADMIN_TOKEN is not set, so anyone who can reach this "
                 "server can use it. Fine on localhost; set it before exposing the app.")
    tasks = [loop.create_task(watch_loop()), loop.create_task(panel_loop())]
    try:
        yield
    finally:
        from . import connect

        left = await connect.flush(30)  # call charts still being written to Cognee
        if left:
            bus.emit("system", "memory write FAILED", f"{left} chart record(s) were not written before shutdown")
        for t in tasks:
            t.cancel()
        _release_lock()


app = FastAPI(title="AgentAct", lifespan=lifespan)


@app.middleware("http")
async def access_control(request: Request, call_next):
    path = request.url.path
    client = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    if request.method == "POST" and security.rate_limited(path, client):
        return JSONResponse({"detail": "too many requests; try again in a minute"}, status_code=429)
    verdict = security.decide(request.method, path, request.headers, request.cookies)
    if verdict == "login":
        return RedirectResponse("/login", status_code=303)
    if verdict == "deny":
        return JSONResponse({"detail": "login required"}, status_code=401)
    return await call_next(request)


LOGIN_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>AgentAct · sign in</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;font:15px/1.5 -apple-system,sans-serif;color:#eef0ff;
background:radial-gradient(900px 500px at 20% 0%,rgba(139,92,246,.4),transparent 60%),linear-gradient(180deg,#1a1446,#0b1026)}
form{background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.12);border-radius:16px;padding:28px;width:min(360px,90vw)}
h1{margin:0 0 6px;font-size:22px}p{margin:0 0 16px;color:#a5abc9;font-size:13px}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid rgba(255,255,255,.15);background:rgba(0,0,0,.3);color:#fff;font:inherit}
button{margin-top:12px;width:100%;padding:12px;border:0;border-radius:10px;font:inherit;font-weight:700;color:#fff;cursor:pointer;
background:linear-gradient(135deg,#8b5cf6,#ec4899)}#err{color:#fda4af;font-size:13px;min-height:18px;margin-top:8px}</style></head>
<body><form id="f"><h1>AgentAct</h1><p>Enter the admin token set in AGENTACT_ADMIN_TOKEN.</p>
<input id="t" type="password" autocomplete="current-password" placeholder="Admin token" required>
<button>Sign in</button><div id="err"></div></form>
<script>document.getElementById("f").onsubmit=async e=>{e.preventDefault();
const r=await fetch("/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({token:document.getElementById("t").value})});
if(r.ok)location.href="/";else document.getElementById("err").textContent=r.status===429?"Too many tries; wait a minute.":"That token is not right.";};</script>
</body></html>"""


class LoginIn(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return HTMLResponse(LOGIN_HTML)


@app.post("/login")
async def login(body: LoginIn, request: Request):
    if not security.token():
        return {"ok": True, "note": "no admin token configured"}
    if not security.check_token(body.token):
        await asyncio.sleep(0.5)  # slow down guessing
        raise HTTPException(401, "bad token")
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp = JSONResponse({"ok": True})
    resp.set_cookie(security.SESSION_COOKIE, security.session_value(security.token()), httponly=True,
                    samesite="strict", secure=secure, max_age=12 * 3600)
    return resp


@app.post("/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(security.SESSION_COOKIE)
    return resp


async def _ingest_for_intake() -> dict:
    return await do_ingest(None, reason="ingest (asked)", tick_now=False)


intake.INGEST_HOOK = _ingest_for_intake


class SayIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    session_id: str = Field(default="web-owner", max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


class InjectIn(BaseModel):
    scenario: str = Field(pattern=r"^(cpa_spike|tracking_outage)$")


class ApproveIn(BaseModel):
    action_id: str = Field(pattern=r"^(A-[0-9a-f]{8}|all)$")
    decision: str = Field(pattern=r"^(yes|no)$")


class ModeIn(BaseModel):
    memory: bool | None = None
    auto_watch: bool | None = None
    live_feed: bool | None = None


@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse(ROOT / "web" / "index.html")


@app.get("/config")
async def config():
    """Public, non-secret UI config (the ElevenLabs agent id is public in any embed)."""
    return {"elevenlabs_agent_id": get_settings().elevenlabs_agent_id or None}


@app.get("/health")
async def health():
    return {"ok": True, "memory": STATE["memory"], "tick_running": _tick_lock.locked()}


@app.post("/say")
async def say(body: SayIn):
    res = await intake.handle(body.text, session_id=body.session_id, channel="web", background=True)
    return {"reply": res["reply"], "intent": res.get("intent"), "id": res.get("id")}


_AUDIO_EXT = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4", "audio/mpeg": "mp3",
              "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/aac": "m4a",
              "audio/x-m4a": "m4a"}


@app.post("/transcribe")
async def transcribe_audio(request: Request):
    """The web mic records audio in the browser; this turns it into text for /say."""
    ctype = (request.headers.get("content-type") or "audio/webm").split(";")[0].strip().lower()
    ext = _AUDIO_EXT.get(ctype)
    if not ext:
        raise HTTPException(415, f"unsupported audio type {ctype}")
    data = await request.body()
    if len(data) < 200:
        raise HTTPException(400, "no audio")
    if len(data) > 8_000_000:
        raise HTTPException(413, "audio too long (about 1 minute max)")
    try:
        text = await asyncio.to_thread(llm.transcribe, data, f"speech.{ext}")
    except llm.LLMError as exc:
        raise HTTPException(502, f"transcription failed: {exc}")
    return {"text": text[:2000]}


@app.post("/inject")
async def inject(body: InjectIn):
    info = simulate.inject(body.scenario)
    bus.emit("system", "inject", f"{body.scenario}: {info.get('changed_rows')} rows on {', '.join(info.get('campaigns', []))} (SYNTHETIC)")
    asyncio.get_running_loop().create_task(run_tick(f"inject {body.scenario}"))
    return info


@app.post("/reset")
async def reset():
    info = simulate.reset()
    bus.emit("system", "reset", f"baseline restored, all campaigns active ({info['rows']} SYNTHETIC rows)")
    return {"rows": info["rows"]}


@app.post("/tick")
async def tick():
    return await run_tick("manual")


@app.post("/approve")
async def approve(body: ApproveIn):
    return await actor.approve(body.action_id, body.decision == "yes", by="owner via web")


@app.post("/mode")
async def mode(body: ModeIn):
    if body.memory is not None:
        STATE["memory"] = body.memory
        bus.emit("system", "memory " + ("ON" if body.memory else "OFF"),
                 "agents recall orders, lessons and policies" if body.memory
                 else "no recall at all; ticks are dry runs of the naive baseline rule")
    if body.auto_watch is not None:
        STATE["auto_watch"] = body.auto_watch
    if body.live_feed is not None:
        STATE["live_feed"] = body.live_feed
        bus.emit("system", "live feed " + ("ON" if body.live_feed else "OFF"),
                 "a new synthetic hour arrives every watcher cycle" if body.live_feed else "data stays put")
    return {"memory": STATE["memory"], "auto_watch": STATE["auto_watch"], "live_feed": STATE["live_feed"]}


@app.post("/ingest")
async def ingest():
    return await do_ingest(None, reason="ingest")


@app.post("/load-memory")
async def load_memory(only: str | None = None):
    names = [x for x in (only or "").split(",") if x in memory.DATASETS] or None

    async def job():
        out = await seed_memory.load_all(names)
        from . import connect

        connect.invalidate()  # semantics were reloaded: recall them again
        bus.emit("memory", "load-memory done", json.dumps(out["seconds"]))
        await refresh_panel()

    asyncio.get_running_loop().create_task(job())
    return {"started": True}


class ReplayIn(BaseModel):
    action: str = Field(pattern=r"^(next|restart)$")
    hours: int = Field(default=1, ge=1, le=168)


@app.post("/replay")
async def replay_control(body: ReplayIn):
    """Replayed data: jump ahead (the team checks right away) or start over."""
    from . import connect, replay, sources

    name, parsed = await connect.current()
    mp = parsed["mappings"].get(name)
    if name == "demo" or not mp:
        raise HTTPException(400, f"{name} is not replayed data")
    src = sources.get_source(name)
    if body.action == "restart":
        replay.restart(name)
        st = await replay.status(name, mp, src)
        if not st:
            raise HTTPException(400, f"{name} is live data, not a replay")
        _OVERVIEW.clear()
        bus.emit("system", "replay", f"the replay of {st['short']} started over: " + replay.describe(st),
                 replay=replay.public(st), source="restart")
        return {"replay": replay.public(st)}
    st = await replay.advance(name, mp, src, body.hours)
    if not st:
        raise HTTPException(400, f"{name} is live data, not a replay")
    _OVERVIEW.clear()
    bus.emit("system", "data changed", f"skipped ahead {body.hours} hour(s): " + replay.describe_step(st),
             orders=len(STATE["panel"]["orders"]), replay=replay.public(st), source="replay")
    asyncio.get_running_loop().create_task(run_tick("replay"))
    return {"replay": replay.public(st)}


class UseIn(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,64}$")


@app.get("/connections")
async def connections():
    from . import connect, sources

    name, parsed = await connect.current()
    mp = parsed["mappings"].get(name)
    return {"connections": sources.describe_connections(), "in_use": name,
            "mapping": mp.model_dump() if mp else None}


@app.post("/connections/use")
async def connections_use(body: UseIn):
    from . import connect

    reply = await connect.use_connection(body.name, f"(web) use {body.name}")
    _OVERVIEW.clear()
    asyncio.get_running_loop().create_task(refresh_panel())
    return {"reply": reply}


@app.get("/semantics")
async def semantics():
    from . import connect

    name, parsed = await connect.current()
    from . import semantic as sem

    return {"in_use": name,
            "metrics": [{**m.model_dump(), "unit": sem.unit_of(m)} for m in parsed["metrics"].values()],
            "views": [v.model_dump() for v in parsed["views"].values() if not v.dashboard]}  # call charts: /calls


class MetricIn(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
    expr: str = Field(min_length=3, max_length=300)
    label: str = Field(default="", max_length=80)
    undefined_breaches: bool = False
    unit: str | None = Field(default=None, pattern=r"^(currency|percent|count|ratio)$")


class MapIn(BaseModel):
    # a role (time, campaign, status, name, channel, objective), a measure or a breakdown: "measure:fare"
    role: str = Field(pattern=r"^((measure|dimension):)?[a-z][a-z0-9_]{0,30}$")
    column: str = Field(pattern=r"^(\*|(e\.)?[A-Za-z_][A-Za-z0-9_]{0,62})$")


class ViewIdIn(BaseModel):
    id: str = Field(pattern=r"^V-\d{1,4}$")


def _reply(fn):
    async def run(*a, **k):
        try:
            return {"reply": await fn(*a, **k)}
        except Exception as exc:  # validation errors come back as plain text; nothing unsafe is saved
            raise HTTPException(400, str(exc)[:300])
    return run


@app.post("/semantics/metric")
async def semantics_metric(body: MetricIn):
    from . import connect

    return await _reply(connect.define_metric)(body.id, body.expr, body.label, body.undefined_breaches, "(web editor)",
                                               unit=body.unit)


@app.post("/semantics/map")
async def semantics_map(body: MapIn):
    from . import connect

    out = await _reply(connect.map_column)(body.role, body.column, "(web editor)")
    _OVERVIEW.clear()
    return out


@app.post("/semantics/view/remove")
async def semantics_view_remove(body: ViewIdIn):
    from . import connect

    return await _reply(connect.remove_view)(body.id)


@app.get("/schema")
async def schema():
    from . import connect

    try:
        return await connect.table_columns()
    except Exception as exc:
        raise HTTPException(502, f"could not read the schema: {str(exc)[:200]}")


@app.get("/views")
async def views():
    from . import connect

    return {"views": await connect.view_data()}


# ---- calls: describe it on the call, the agent builds it live (admin only; see security.py) ----

_NAME_RE = r"^[A-Za-z0-9 .'\-]{1,60}$"


class CallIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    preset: str = Field(default="client", pattern=r"^(client|board|internal)$")
    host: str = Field(default="Owner", pattern=_NAME_RE)


class RolesIn(BaseModel):
    participants: dict[str, str] = Field(max_length=50)


class LineIn(BaseModel):
    speaker: str = Field(default="Unknown", max_length=60)
    text: str = Field(min_length=1, max_length=2000)


class TranscriptIn(BaseModel):
    text: str | None = Field(default=None, max_length=100_000)  # pasted or uploaded .txt/.vtt/.srt
    lines: list[LineIn] | None = Field(default=None, max_length=500)


def _call_or_404(cid: str) -> dict:
    from . import calls

    state = calls.get(cid)
    if state is None:
        raise HTTPException(404, "no such call")
    return state


@app.get("/calls")
async def calls_list():
    from . import calls

    return {"calls": calls.list_calls(), "presets": {k: v["label"] for k, v in calls.PRESETS.items()}}


@app.post("/calls")
async def calls_new(body: CallIn):
    from . import calls, connect
    from .agents import listener

    state = calls.new_call(body.title, body.preset, body.host)
    rec = {"kind": "call", "id": state["id"], "version": 1, "title": state["title"], "preset": state["preset"],
           "dashboard": state["dashboard"], "status": "live", "effective_from": state["created"]}
    record = (f"CALL {state['id']} · {calls.PRESETS[state['preset']]['label']} · {state['title']}\n"
              f"Host: {state['host']} (owner). Its charts are on dashboard {state['dashboard']}.\nJSON: {json.dumps(rec)}")
    await connect._save(record, state["id"], quiet=True, background=True)
    bus.emit("listener", "call started", f"{state['id']} ({state['preset']}) -> dashboard {state['dashboard']}",
             call=state["id"])
    return listener.summary(state)


@app.get("/calls/{cid}")
async def calls_get(cid: str):
    from .agents import listener

    return listener.summary(_call_or_404(cid))


@app.get("/calls/{cid}/views")
async def calls_views(cid: str):
    from . import connect

    state = _call_or_404(cid)
    return {"views": await connect.view_data(state["dashboard"])}


@app.post("/calls/{cid}/participants")
async def calls_roles(cid: str, body: RolesIn):
    from . import calls
    from .agents import listener

    _call_or_404(cid)
    try:
        return listener.summary(calls.set_roles(cid, body.participants))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/calls/{cid}/transcript")
async def calls_transcript(cid: str, body: TranscriptIn):
    """Lines (live) or a pasted transcript; handled in the background, in order. Returns at once."""
    from . import calls
    from .agents import listener

    state = _call_or_404(cid)
    if state["status"] != "live":
        raise HTTPException(409, "this call has ended")
    lines = [ln.model_dump() for ln in body.lines or []] + calls.parse_transcript(body.text or "")
    if not lines:
        raise HTTPException(400, "no transcript lines")

    async def job():
        try:
            await listener.hear(cid, lines)
        except Exception as exc:
            bus.emit("listener", "failed", f"{cid}: {type(exc).__name__}: {str(exc)[:160]}", call=cid)

    asyncio.get_running_loop().create_task(job())
    return {"accepted": len(lines), "speakers": sorted({ln["speaker"] for ln in lines})}


@app.post("/calls/{cid}/audio")
async def calls_audio(cid: str, request: Request, source: str = "mic", speaker: str | None = None,
                      overlap: int = 0):
    """Live audio: one short chunk from the browser (the mic, or the meeting tab's sound).
    Transcribed now and returned; the Listener handles the words in the background, in order.
    source=mic is the person named in `speaker` (default the host); source=tab has no names,
    so it gets the preset's role for everyone else. overlap=1: this chunk starts a moment
    before the previous one ended, so the repeated words are trimmed."""
    import time

    from . import calls, connect, semantic as sem
    from .agents import listener

    state = _call_or_404(cid)
    if state["status"] != "live":
        raise HTTPException(409, "this call has ended")
    if source not in calls.AUDIO_SOURCES:
        raise HTTPException(400, f"source must be one of {', '.join(calls.AUDIO_SOURCES)}")
    ctype = (request.headers.get("content-type") or "audio/webm").split(";")[0].strip().lower()
    ext = _AUDIO_EXT.get(ctype)
    if not ext:
        raise HTTPException(415, f"unsupported audio type {ctype}")
    data = await request.body()
    if len(data) < 200:
        raise HTTPException(400, "no audio")
    if len(data) > 3_000_000:
        raise HTTPException(413, "chunk too long (send about 15 s at most)")
    at = time.time()
    if calls.audio_rate_limited(cid, at):
        raise HTTPException(429, f"more than {calls.AUDIO_PER_MINUTE} chunks a minute on this call")
    name = calls.clean_name(speaker) if speaker else (calls.AUDIO_SOURCES[source] or state["host"])
    _, parsed = await connect.current()
    terms = ", ".join(dict.fromkeys(t for m in connect.metrics_for(parsed, state["dashboard"]).values()
                                    for t in (sem.short_name(m), m.label) if t))[:400]  # "CPA" as said, and its label
    tail = calls.heard_tail(cid, source)
    prompt = f"A meeting about ad performance. Terms: {terms}." + (f" {tail}" if tail else "")
    try:
        text = await asyncio.to_thread(llm.transcribe, data, f"chunk.{ext}", prompt)
    except llm.LLMError as exc:
        bus.emit("listener", "transcription failed", f"{cid}: {str(exc)[:160]}", call=cid)
        raise HTTPException(502, f"transcription failed: {exc}")
    took = round(time.time() - at, 2)
    text = calls.clean_heard(text)
    if text and overlap:
        text = calls.trim_overlap(tail, text)
    calls.set_tail(cid, source, text)
    if text:
        async def job():
            try:
                await listener.hear(cid, [{"speaker": name, "text": text, "at": at}])
            except Exception as exc:
                bus.emit("listener", "failed", f"{cid}: {type(exc).__name__}: {str(exc)[:160]}", call=cid)

        asyncio.get_running_loop().create_task(job())
    return {"text": text, "speaker": name, "source": source, "transcribe_s": took}


@app.post("/calls/{cid}/end")
async def calls_end(cid: str):
    from . import calls, connect
    from .agents import listener

    _call_or_404(cid)
    state = calls.end(cid)
    asks = [f for f in state.get("feed", []) if f.get("outcome")]
    rec = {"kind": "call", "id": cid, "version": 2, "title": state["title"], "preset": state["preset"],
           "dashboard": state["dashboard"], "status": "ended", "effective_from": state["ended"]}
    record = (f"CALL {cid} · ended · {state['title']}\n{len(asks)} request(s) handled; charts on {state['dashboard']}; "
              f"{sum(1 for a in asks if a.get('outcome') == 'proposal')} proposal(s) and "
              f"{sum(1 for a in asks if a.get('outcome') == 'for_owner')} request(s) left for the owner.\n"
              f"JSON: {json.dumps(rec)}")
    await connect._save(record, cid, quiet=True, background=True)
    bus.emit("listener", "call ended", f"{cid}: {len(asks)} request(s) handled", call=cid)
    return listener.summary(state)


_OVERVIEW: dict = {}


def _table_metric(parsed: dict, mp) -> str | None:
    """The metric the table of entities shows on non-ad data: the first standing order's, else the
    average of the first measured column (average fare, average price), else the first measure."""
    for o in STATE["panel"].get("orders") or []:
        if o.get("metric") in parsed["metrics"]:
            return o["metric"]
    for m, col in mp.measures.items():
        if col != "*" and f"avg_{m}" in parsed["metrics"]:
            return f"avg_{m}"
    return next((m for m in mp.measures if m in parsed["metrics"]), None)


async def _campaigns() -> tuple[str, list[dict], dict | None, dict | None]:
    """Rows for the table of campaigns (or of any entity) on the connection in use (demo: the
    synthetic warehouse), its replay (None when live), and, on non-ad data, what the table shows.
    Cached 15 s, and dropped whenever a replayed hour arrives."""
    import time as _time

    from . import connect, replay, semantic as sem, sources

    name, parsed = await connect.current()
    if name == "demo":
        return name, simulate.cpa_last_2h(), None, None
    hit = _OVERVIEW.get(name)
    if hit and _time.monotonic() - hit[0] < 15:
        return name, hit[1], hit[2], hit[3]
    mp = parsed["mappings"].get(name)
    if not mp:
        return name, [], None, None
    src = sources.get_source(name)
    st = await replay.status(name, mp, src)
    if not (sem.is_ads(mp) and "cpa" in parsed["metrics"]):
        mid = _table_metric(parsed, mp)
        if not mid:
            return name, [], replay.public(st), None
        metric, window = parsed["metrics"][mid], 24
        shown = list(mp.measures)[:4]
        rows = await src.query(sem.overview_sql(mp, metric, window, src.dialect, replay.clock_of(st),
                                                biggest_first=shown[0]))  # the busiest first
        out = [{"campaign_id": r["campaign_id"], "name": r.get("name") or r["campaign_id"], "status": r.get("status"),
                "values": {m: r.get(m) for m in shown}, "value": r.get("value")} for r in rows]
        table = {"noun": mp.entity_noun, "window_hours": window, "measures": shown,
                 "units": {m: ("count" if mp.measures[m] == "*" else mp.units.get(m, "number")) for m in shown},
                 "metric": {"id": mid, "name": sem.short_name(metric), "unit": sem.unit_of(metric)}}
        _OVERVIEW[name] = (_time.monotonic(), out, replay.public(st), table)
        return name, out, replay.public(st), table
    rows = await src.query(sem.overview_sql(mp, parsed["metrics"]["cpa"], 2, src.dialect, replay.clock_of(st)))
    out = [{"campaign_id": r["campaign_id"], "name": r.get("name") or r["campaign_id"], "status": r.get("status"),
            "objective": r.get("objective"), "channel": r.get("channel"), "spend": round(r.get("spend") or 0, 2),
            "clicks": r.get("clicks") or 0, "conversions": r.get("conversions") or 0,
            "cpa": r.get("value")} for r in rows]
    _OVERVIEW[name] = (_time.monotonic(), out, replay.public(st), None)
    return name, out, replay.public(st), None


@app.get("/state")
async def state():
    try:
        source_name, camps, replayed, table = await _campaigns()
    except Exception as exc:
        bus.emit("system", "source error", str(exc)[:200])
        source_name, camps, replayed, table = "error", [], None, None
    pending = wh.select(
        """SELECT action_id, action_type, campaign_id, reason, incident_id, ts FROM actions_log
           WHERE status = 'needs_approval' AND ts > coalesce(
             (SELECT max(ts) FROM actions_log WHERE action_type = 'reset'), TIMESTAMP '1970-01-01')
           ORDER BY ts""")
    recent = wh.select(
        """SELECT action_id, ts, agent, action_type, campaign_id, status, order_id, lesson_id, incident_id, reason
           FROM actions_log WHERE agent <> 'system' ORDER BY ts DESC LIMIT 12""")
    if source_name == "demo":
        objectives = {r["campaign_id"]: r["objective"] for r in wh.select("SELECT campaign_id, objective FROM campaigns")}
        for c in camps:
            c["objective"] = objectives.get(c["campaign_id"])
    return json.loads(json.dumps({
        "campaigns": camps, "source": source_name, "replay": replayed, "table": table, "pending": pending, "recent": recent, "panel": STATE["panel"],
        "memory": STATE["memory"], "auto_watch": STATE["auto_watch"], "live_feed": STATE["live_feed"],
        "tick_running": _tick_lock.locked(), "last_tick": STATE["last_tick"],
        "settings": {"email": get_settings().email_on, "slack": get_settings().slack_on,
                     "phone": get_settings().phone_on, "aisa": get_settings().aisa_on},
    }, default=str))


@app.get("/timeline")
async def timeline(request: Request):
    q: asyncio.Queue = asyncio.Queue()
    _listeners.add(q)

    async def gen():
        try:
            for ev in bus.history(150):
                yield f"data: {json.dumps(ev, default=str)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            _listeners.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/graph", response_class=HTMLResponse)
async def graph(dataset: str = "lessons"):
    if dataset not in memory.DATASETS:
        raise HTTPException(400, "unknown dataset")
    try:
        html = await memory.graph_html(dataset)
    except Exception as exc:
        return HTMLResponse(f"<p>Graph unavailable for {dataset}: {type(exc).__name__}</p>")
    return HTMLResponse(html)


# ---- ElevenLabs webhook tools (optional voice tier) --------------------------------

def _check_secret(secret: str | None) -> None:
    expected = get_settings().agentact_webhook_secret
    if not expected:
        raise HTTPException(503, "webhook tools disabled (no AGENTACT_WEBHOOK_SECRET)")
    if not secret or not hmac.compare_digest(secret, expected):
        raise HTTPException(401, "bad secret")


@app.post("/tools/say")
async def tools_say(body: SayIn, x_agentact_secret: str | None = Header(default=None)):
    _check_secret(x_agentact_secret)
    res = await asyncio.wait_for(
        intake.handle(body.text, session_id=body.session_id, channel="voice", background=True), timeout=25)
    return {"say": res["reply"]}


@app.post("/tools/approve")
async def tools_approve(body: ApproveIn, x_agentact_secret: str | None = Header(default=None)):
    _check_secret(x_agentact_secret)
    return {"say": (await actor.approve(body.action_id, body.decision == "yes", by="owner via phone"))["say"]}


def main() -> None:
    import uvicorn

    import threading
    import time

    host = _BOOT_ENV["HOST"] or "127.0.0.1"  # the Dockerfile sets HOST=0.0.0.0
    port = int(_BOOT_ENV["PORT"] or get_settings().port)  # Railway injects PORT
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))

    def watchdog() -> None:
        # Cognee leaves threads that keep the process alive after Ctrl-C; once uvicorn
        # has been told to stop, give shutdown 3 s and then exit for real.
        while not server.should_exit:
            time.sleep(0.3)
        time.sleep(3)
        _release_lock()
        os._exit(0)

    threading.Thread(target=watchdog, daemon=True).start()
    server.run()
    _release_lock()
    os._exit(0)


if __name__ == "__main__":
    main()
