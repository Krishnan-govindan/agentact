"""Intake: free text from any channel -> order, constraint, lesson, question or approval.

Reads: standing_orders, lessons, context, incidents, checkpoints (recall at runtime).
Writes: standing_orders, lessons (remember, then improve with the session).
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from .. import bus, memory, orders as od, warehouse as wh
from ..llm import LLMError, chat_json

MAX_TEXT = 2000

SYSTEM = f"""You are Intake for AgentAct, a team of agents that guards ad spend for its owner.
Classify the owner's message and parse it. Reply with JSON only:
{{
 "intent": "new_order" | "constraint" | "lesson" | "question" | "approval" | "simulate_data" | "use_connection" | "define_metric" | "map_column" | "define_view" | "retire" | "other",
 "retire_ids": ["SO-2", ...] | null,
 "view": {{"title": "CPM by channel", "metric": "cpm", "by": "channel|campaign|objective|hour|day", "window_hours": 24, "chart": "bar|line"}} | null,
 "connection": "name" | null,
 "metric_def": {{"id": "cpm", "label": "Cost per thousand impressions", "expr": "SUM(spend) / NULLIF(SUM(impressions), 0) * 1000", "undefined_breaches": false}} | null,
 "mapping": {{"role": "spend|impressions|clicks|conversions|revenue|time|campaign|channel|objective|status|name", "column": "col"}} | null,
 "order": {{"metric": "cpa|cvr|ctr|spend|conversions|clicks", "scope": {{"campaign_id": null, "objective": null, "channel": null}},
            "window_hours": int, "op": ">|>=|<|<=", "threshold": number, "actions": [..], "replaces_id": null}} | null,
 "constraint": {{"applies_to": {{"campaign_id": null, "objective": null, "channel": null}},
                 "require_approval_for": [..], "forbid": [..], "replaces_id": null}} | null,
 "lesson": {{"pattern": "...", "meaning": "one sentence", "forbid": [..], "do": [..], "overrides": ["SO-n", ..]}} | null,
 "approval": {{"action_id": "A-xxxx" | null, "decision": "yes" | "no"}} | null,
 "readback": "one or two plain sentences reading back exactly what you understood"
}}
Rules:
- new_order: a standing rule to watch a metric and act ("if CPA goes above $40 over two hours, pause it").
  To change an existing order, set replaces_id to its id.
- constraint: a limit on what the agents may do ("never touch brand without asking me").
- lesson: a correction or explanation of what a situation means and what to do instead
  ("No. When every campaign drops to zero at once, that's broken tracking; don't pause, open a ticket and call me").
- question: anything asking for information. approval: yes/no on a pending action.
- retire: the owner cancels orders, constraints or lessons: "cancel SO-2", "stop watching SO-2", "forget L-1",
  "delete the CPA order". retire_ids: the ids from the existing records (match a description to its id).
- use_connection: switch data source, e.g. "use the ads database", "connect to ads_mcp", "go back to the demo".
  connection must be one of the available connections listed below.
- define_metric: define or change a metric, e.g. "define CPM as spend per thousand impressions",
  "ROAS is revenue divided by spend". expr may use ONLY spend, impressions, clicks, conversions, revenue,
  numbers, + - * / and SUM, NULLIF (always NULLIF the denominator). id is short lowercase (cpm, roas, cpa).
  undefined_breaches true only for cost-per metrics where zero conversions with spend should count as bad.
- define_view: the owner asks to see/chart/plot a metric, e.g. "show CPM by channel for the last 24 hours as a
  bar chart", "plot CPA by hour for today". metric is a metric id (cpa, cpm, ctr, roas, spend, conversions...).
- map_column: the owner says which column holds something, e.g. "conversions are the purchases column".
- simulate_data: the owner asks for new (fake, sample, random, live, raw) data to arrive: "ingest some data",
  "add fake data", "simulate new data", "make some campaigns underperform", "push data that meets the threshold".
- actions vocabulary (use only these): {", ".join(od.ACTIONS)}.
  "message me on Slack" -> slack_alert; "email me" -> email_alert; "open a ticket" -> ticket_email; "call me" -> phone_call.
- lesson.pattern: known patterns {json.dumps(od.PATTERNS)}. If the owner describes the same situation, even
  with fewer details (e.g. "every campaign drops to zero conversions at once"), use that key exactly.
  Only invent a short snake_case name when no known pattern fits.
- lesson.overrides: ids of the existing orders whose actions this lesson overrides.
- objective values: brand, prospecting, retargeting, awareness. channel values: meta, google, youtube.
- "sales" or "purchases" means the conversions metric; "sales value" means revenue. "drop below" means op "<".
- Never invent numbers the owner did not say. Fill only the object that matches the intent; others null."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


async def _memory_records() -> tuple[dict, list[memory.Item]]:
    items = await memory.recall_items(
        "standing orders, constraints and lessons from the owner", ["standing_orders", "lessons"], top_k=50
    )
    return od.parse_records(i.text for i in items), items


def _pending_actions() -> list[dict]:
    return wh.select(
        """SELECT action_id, action_type, campaign_id, incident_id, order_id FROM actions_log
           WHERE status = 'needs_approval' AND ts > coalesce(
             (SELECT max(ts) FROM actions_log WHERE action_type = 'reset'), TIMESTAMP '1970-01-01')
           ORDER BY ts"""
    )


def _latest_incident() -> str | None:
    rows = wh.select(
        "SELECT incident_id FROM actions_log WHERE incident_id IS NOT NULL ORDER BY ts DESC LIMIT 1"
    )
    return rows[0]["incident_id"] if rows else None


async def _store(record: str, dataset: str, turn: str, session_id: str, rec_id: str) -> None:
    """remember the record (permanent), add the turn to the session, then improve."""
    try:
        await memory.remember_text(record, dataset, self_improvement=False)
        bus.emit("intake", "saved to memory", f"{rec_id} -> {dataset}", dataset=dataset, record=record)
    except Exception as exc:
        bus.emit("intake", "memory write FAILED", f"{rec_id}: {str(exc)[:200]}")
        return
    sid = f"{session_id}-{dataset}"  # Cognee binds a session to one dataset
    try:
        await memory.remember_text(turn, dataset, session_id=sid, self_improvement=False)
        await memory.improve_dataset(dataset, session_ids=[sid])
        bus.emit("intake", "improve", f"{dataset} improved with session {sid}")
    except Exception as exc:
        bus.emit("intake", "improve skipped", f"{type(exc).__name__}: {str(exc)[:160]}")


async def handle(text: str, session_id: str = "cli", channel: str = "cli", background: bool = False) -> dict:
    text = (text or "").strip()[:MAX_TEXT]
    if not text:
        return {"intent": "other", "reply": "I didn't catch anything."}
    bus.emit("intake", "heard", f"({channel}) {text}")

    parsed, items = await _memory_records()
    existing = {**parsed["orders"], **parsed["constraints"], **parsed["lessons"]}
    bus.emit("intake", "recall", f"standing_orders + lessons: {len(items)} records, active ids {sorted(existing) or 'none'}")
    pending = _pending_actions()

    from .. import sources as _sources

    conn_names = ", ".join(c["name"] for c in _sources.describe_connections())
    ctx = f"Available connections: {conn_names}\nExisting records from memory:\n" + (
        "\n".join(f"- {r.id}: {r.model_dump_json(exclude_none=True)}" for r in existing.values()) or "- none"
    )
    if pending:
        ctx += "\nPending approvals: " + ", ".join(f"{p['action_id']} {p['action_type']} {p['campaign_id']}" for p in pending)
    try:
        out = chat_json(SYSTEM, f"{ctx}\n\nOwner said ({channel}): {text}")
    except LLMError as exc:
        bus.emit("intake", "LLM failed", str(exc)[:200])
        return {"intent": "error", "reply": "I couldn't parse that right now; nothing was saved."}

    intent = out.get("intent", "other")
    readback = out.get("readback") or ""
    bus.emit("intake", "classified", f"{intent}: {readback}")

    if intent == "simulate_data":
        return await _simulate_data(parsed)
    if intent == "retire":
        return await _retire(out.get("retire_ids") or [], parsed, text, channel, session_id)
    if intent in ("use_connection", "define_metric", "map_column", "define_view"):
        from .. import connect

        try:
            if intent == "use_connection":
                reply = await connect.use_connection(str(out.get("connection") or ""), text)
            elif intent == "define_metric":
                md = out.get("metric_def") or {}
                reply = await connect.define_metric(str(md.get("id", "")).lower(), str(md.get("expr", "")),
                                                    str(md.get("label", "")), bool(md.get("undefined_breaches")), text)
            elif intent == "define_view":
                vd = out.get("view") or {}
                reply = await connect.define_view(str(vd.get("title", ""))[:120], str(vd.get("metric", "")).lower(),
                                                  str(vd.get("by", "channel")), int(vd.get("window_hours") or 24),
                                                  str(vd.get("chart", "bar")), text)
            else:
                mpd = out.get("mapping") or {}
                reply = await connect.map_column(str(mpd.get("role", "")), str(mpd.get("column", "")), text)
        except Exception as exc:  # validation errors read back plainly; nothing unsafe is saved
            reply = f"I couldn't apply that: {str(exc)[:200]}"
        bus.emit("intake", "answered", reply)
        return {"intent": intent, "reply": reply}
    if intent == "question":
        return await answer(text, session_id)
    if intent == "approval":
        from . import actor

        a = out.get("approval") or {}
        res = await actor.approve(a.get("action_id") or "all", a.get("decision") == "yes", by=f"owner via {channel}")
        return {"intent": intent, "reply": res["say"]}
    if intent not in ("new_order", "constraint", "lesson"):
        return {"intent": intent, "reply": readback or "Noted, but that isn't an order, lesson or question."}

    now = _now()
    try:
        if intent == "new_order":
            o = dict(out.get("order") or {})
            rid = o.pop("replaces_id", None)
            prev = parsed["orders"].get(rid) if rid else None
            o.update(id=rid if prev else _new_id("SO", list(parsed["orders"]) + _all_ids(items, "SO")),
                     version=(prev.version + 1) if prev else 1, effective_from=now, kind="order")
            o["scope"] = {k: v for k, v in (o.get("scope") or {}).items() if v} | {"status": "active"}
            o["actions"] = [x for x in o.get("actions", []) if x in od.ACTIONS]
            rec = od.Order.model_validate(o)
            record, dataset = od.render_order(rec, text, channel, session_id), "standing_orders"
        elif intent == "constraint":
            c = dict(out.get("constraint") or {})
            rid = c.pop("replaces_id", None)
            prev = parsed["constraints"].get(rid) if rid else None
            c.update(id=rid if prev else _new_id("C", list(parsed["constraints"]) + _all_ids(items, "C")),
                     version=(prev.version + 1) if prev else 1, effective_from=now, kind="constraint")
            c["applies_to"] = {k: v for k, v in (c.get("applies_to") or {}).items() if v} | {"status": "active"}
            rec = od.Constraint.model_validate(c)
            record, dataset = od.render_constraint(rec, text, channel, session_id), "standing_orders"
        else:
            lz = dict(out.get("lesson") or {})
            meaning = lz.pop("meaning", "")
            lz.update(id=_new_id("L", list(parsed["lessons"]) + _all_ids(items, "L")), version=1,
                      effective_from=now, kind="lesson", learned_from=_latest_incident())
            lz["forbid"] = [x for x in lz.get("forbid", []) if x in od.ACTIONS]
            lz["do"] = [x for x in lz.get("do", []) if x in od.ACTIONS]
            rec = od.Lesson.model_validate(lz)
            record, dataset = od.render_lesson(rec, text, channel, session_id, meaning), "lessons"
    except Exception as exc:
        bus.emit("intake", "parse rejected", f"{type(exc).__name__}: {str(exc)[:200]}")
        return {"intent": intent, "reply": "I understood it as " + readback + " but couldn't turn it into a valid rule; nothing was saved."}

    bus.emit("intake", "record", f"{rec.id} ({dataset})", record=record)

    if intent == "lesson" and pending:
        for p in pending:
            wh.log_action(action_id=p["action_id"], status="rejected", lesson_id=rec.id,
                          approved_by=f"owner via {channel}", reason=f"owner taught {rec.id} instead")
        bus.emit("intake", "rejected pending", f"{len(pending)} pending action(s) rejected; cite {rec.id}")

    turn = f"Owner ({channel}): {text}\nAgentAct: {readback} Saved as {rec.id}."
    job = _store(record, dataset, turn, session_id, rec.id)
    if background:
        asyncio.get_running_loop().create_task(job)
        saved = f"Saving it to memory as {rec.id} now."
    else:
        await job
        saved = f"Saved to memory as {rec.id}."
    reply = f"{readback} {saved}"
    return {"intent": intent, "reply": reply, "id": rec.id, "record": record}


# Ids handed out by this process. Records are saved to memory in the background, so a
# second order said before the first one lands must not get the same id.
_ALLOCATED: set[str] = set()


def _new_id(prefix: str, existing: list[str]) -> str:
    rid = od.next_id(prefix, list(existing) + [i for i in _ALLOCATED if i.startswith(prefix + "-")])
    _ALLOCATED.add(rid)
    return rid


def _all_ids(items: list[memory.Item], prefix: str) -> list[str]:
    import re

    ids: list[str] = []
    for i in items:
        ids += re.findall(rf"\b({prefix}-\d+)\b", i.text)
    return ids


# Set by the server so a spoken/typed request runs exactly what POST /ingest runs
# (ingest, "data changed" event, tick). Without a server (CLI) the fallback below is used.
INGEST_HOOK = None


async def _simulate_data(parsed: dict) -> dict:
    from .. import simulate

    if INGEST_HOOK is not None:
        info = await INGEST_HOOK()
    else:
        from .. import team

        info = simulate.ingest()
        bus.emit("system", "data changed", f"a new hourly reading arrived for {info['new_rows']} campaigns",
                 orders=len(parsed["orders"]), over=info.get("over_40", []), source="intake")
        await team.tick()
    rows = {r["campaign_id"]: r for r in simulate.cpa_last_2h()}
    over = info.get("over_40", [])
    parts = []
    for cid in over:
        r = rows.get(cid, {})
        cpa = r.get("cpa")
        parts.append(f"{r.get('name', cid)} (CPA {'no conversions' if cpa is None else f'${cpa:.2f}'})")
    if parts:
        reply = (f"Ingested a new hour of synthetic data: {', '.join(parts)} "
                 f"{'is' if len(parts) == 1 else 'are'} over $40.")
    else:
        reply = "Ingested a new hour of synthetic data; every active campaign is within $40 CPA."
    if parsed["orders"]:
        reply += " Checking your standing orders now."
    else:
        reply += (" No standing orders yet: say one, e.g. 'If CPA goes above $40 over two hours, "
                  "pause it and alert me.'")
    bus.emit("intake", "answered", reply)
    return {"intent": "simulate_data", "reply": reply}


async def _retire(ids: list, parsed: dict, text: str, channel: str, session_id: str) -> dict:
    current = {**parsed["orders"], **parsed["constraints"], **parsed["lessons"]}
    done, missing = [], []
    for rid in [str(i).upper() for i in ids][:10]:
        rec = current.get(rid)
        if not rec:
            missing.append(rid)
            continue
        record = od.retire_record(rec, text, channel, session_id, _now())
        dataset = "lessons" if rec.kind == "lesson" else "standing_orders"
        turn = f"Owner ({channel}): {text}\nAgentAct: cancelled {rid}."
        await _store(record, dataset, turn, session_id, rid)
        done.append(rid)
    if done:
        reply = f"Cancelled {', '.join(done)}. I've stopped checking {'it' if len(done) == 1 else 'them'}; the history stays in memory."
    else:
        reply = "I couldn't find an active order or lesson to cancel."
    if missing:
        reply += f" Not found or already cancelled: {', '.join(missing)}."
    bus.emit("intake", "answered", reply)
    return {"intent": "retire", "reply": reply, "ids": done}


async def answer(question: str, session_id: str = "cli") -> dict:
    """Recall over every dataset and answer, naming the sources.

    Orders, constraints, lessons and semantics are recalled in full and filtered to the
    newest version of each id (superseded and cancelled versions are left out), the same
    rule the Watcher and the memory panel use.
    """
    versioned = ["standing_orders", "lessons", "semantics"]
    items = await memory.recall_items(question, [d for d in memory.DATASETS if d not in versioned], top_k=6)
    full = await memory.recall_items("standing orders, constraints, lessons, metrics and mappings", versioned, top_k=60)
    keep = set(od.filter_current(i.text for i in full))
    items += [i for i in full if i.text in keep and "JSON:" in i.text]
    bus.emit("intake", "recall", f"all datasets: {len(items)} records "
             f"({', '.join(sorted({i.dataset or '?' for i in items}))})")
    if not items:
        return {"intent": "question", "reply": "I have nothing in memory about that yet."}
    ctx = "\n\n".join(f"[dataset: {i.dataset}]\n{i.text}" for i in items)
    try:
        out = chat_json(
            "You are AgentAct answering the owner's question from its memory. Use ONLY the records given. "
            "Name the record ids (SO-n, L-n, INC-n, P-n, checkpoint ids) and datasets you used. "
            "Answer in at most 3 short sentences. If the records don't answer it, say so. Never invent numbers. "
            'Reply JSON: {"answer": "...", "sources": ["dataset:id", ...]}',
            f"Records from memory:\n{ctx}\n\nQuestion: {question}",
        )
    except LLMError as exc:
        bus.emit("intake", "LLM failed", str(exc)[:200])
        return {"intent": "question", "reply": "I found records but couldn't phrase an answer right now."}
    src = ", ".join(out.get("sources") or [])
    reply = (out.get("answer") or "").strip() + (f" (sources: {src})" if src else "")
    bus.emit("intake", "answered", reply)
    return {"intent": "question", "reply": reply}
