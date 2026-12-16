"""Actor: run allowed actions, ask for approval, log every step, write the incident.

Reads no memory. Writes `incidents` (what happened and the outcome).
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

from .. import bus, memory, warehouse as wh
from ..channels import email, phone, slack
from .guard import CHANGES, Verdict
from .investigator import Diagnosis


def _next_incident_id() -> str:
    rows = wh.select("SELECT DISTINCT incident_id FROM actions_log WHERE incident_id LIKE 'INC-%'")
    n = max([int(re.sub(r"\D", "", r["incident_id"]) or 0) for r in rows] or [0])
    return f"INC-{n + 1}"


def _how(d: Diagnosis) -> str:
    b = d.breaches[0]
    o = b.order
    return (f"{o.id}: {o.metric} {o.op} {o.threshold:g} over the last {o.window_hours}h, active campaigns, "
            f"computed by SQL on campaign_hourly (SYNTHETIC data card).")


def _execute(a: dict, d: Diagnosis, inc: str, how: str) -> tuple[bool, str]:
    t = a["type"]
    names = ", ".join(a.get("campaigns") or [])
    if t == "pause_campaign":
        ok = wh.pause_campaign(a["campaign_id"])
        bus.emit("actor", "paused" if ok else "pause FAILED", a["campaign_id"])
        return ok, "paused"
    if t == "resume_campaign":
        ok = wh.resume_campaign(a["campaign_id"])
        return ok, "resumed"
    if t == "slack_alert":
        r = slack.post(f"AgentAct {inc}: {a['order_id']} tripped on {names}. {d.summary}", how)
        return r["ok"], "slack alert"
    if t == "email_alert":
        r = email.send(f"AgentAct {inc}: {a['order_id']} tripped", f"{d.summary}\n\n{how}")
        return r["ok"], "email alert"
    if t == "ticket_email":
        body = (f"Tracking ticket {inc}\n\nAffected campaigns: {names}\nEvidence:\n- " + "\n- ".join(d.evidence)
                + f"\n\nDiagnosis: {d.kind} ({d.confidence}). {d.summary}\nLessons applied: "
                + ", ".join(l.id for l in d.lessons_applied) + f"\n\n{how}\nNothing was paused.")
        r = email.send(f"[AgentAct] Tracking ticket {inc}: conversions at zero on {len(a.get('campaigns') or [])} campaigns", body)
        return r["ok"], "tracking ticket email"
    if t == "phone_call":
        lessons = ", ".join(l.id for l in d.lessons_applied)
        r = phone.call(d.summary, inc, first_message=(
            f"Hi, it's AgentAct. Looks like tracking again: conversions are at zero on {len(a.get('campaigns') or [])} "
            f"campaigns while clicks look normal, the same pattern you taught me in {lessons or 'a lesson'}. "
            "I paused nothing and opened a ticket."))
        return r["ok"], "phone call"
    return False, "unknown action"


async def _execute_on_source(source, a: dict, inc: str) -> tuple[bool, str]:
    res = await source.act(a["type"], {"campaign_id": a["campaign_id"], "reason": f"AgentAct {inc}"})
    ok = bool(res.get("ok"))
    bus.emit("actor", ("paused" if a["type"] == "pause_campaign" else "resumed") if ok else f"{a['type']} FAILED",
             f"{a['campaign_id']} on {source.name}" + ("" if ok else f": {res.get('error', res)}"))
    return ok, f"{a['type']} via {source.name}"


async def act(d: Diagnosis, verdicts: list[Verdict], dry_run: bool = False, use_memory: bool = True,
              background_write: bool = False, source=None) -> dict:
    inc = _next_incident_id()
    how = _how(d)
    lesson_ids = ",".join(l.id for l in d.lessons_applied) or None
    out = {"incident_id": inc, "done": [], "pending": [], "blocked": [], "would": []}
    for v in verdicts:
        a = v.action
        label = f"{a['type']}:{a.get('campaign_id') or 'all'}"
        common = dict(agent="actor", action_type=a["type"], campaign_id=a.get("campaign_id"),
                      order_id=a["order_id"], lesson_id=a.get("lesson_id") or a.get("forbidden_by") or lesson_ids,
                      incident_id=inc, reason="; ".join(v.reasons),
                      detail={"how": how, "connection": source.name if source is not None else "demo"})
        if dry_run:
            if v.decision != "block":
                wh.log_action(status="dry_run", **common)
                out["would"].append(label)
            continue
        if v.decision == "block":
            wh.log_action(status="blocked", **common)
            out["blocked"].append(label)
        elif v.decision == "needs_approval":
            aid = wh.log_action(status="needs_approval", **common)
            out["pending"].append(f"{label} ({aid})")
        else:
            if source is not None and a["type"] in CHANGES:
                ok, what = await _execute_on_source(source, a, inc)
            else:
                ok, what = _execute(a, d, inc, how)
            wh.log_action(status="done" if ok else "failed", channel=what, **common)
            (out["done"] if ok else out["blocked"]).append(label)

    if dry_run:
        pauses = [v.action for v in verdicts if v.action["type"] == "pause_campaign" and v.decision != "block"]
        brand = [a["campaign_id"] for a in pauses if a.get("objective") == "brand"]
        bus.emit("actor", "DRY RUN", f"would pause {len(pauses)} campaign(s)"
                 + (f", including brand ({', '.join(brand)})" if brand else "")
                 + f"; all actions: {', '.join(out['would'])}")
        return out
    if out["pending"]:
        bus.emit("actor", "approval requested", f"{len(out['pending'])} action(s) wait for the owner: "
                 f"{', '.join(out['pending'])}. Approve or reject in the web UI or with `cli approve`.")
        slack.post(f"AgentAct {inc}: approval needed for {len(out['pending'])} action(s). {d.summary}", how)
        if len(out["pending"]) >= 2:
            phone.call(d.summary, inc, first_message=(
                f"Hi, it's AgentAct. {d.summary} I want to pause {len(out['pending'])} campaigns. Should I?"))
    if use_memory:
        record = _incident_record(inc, d, verdicts, out)
        job = _write_incident(record, inc)
        if background_write:
            asyncio.get_running_loop().create_task(job)
        else:
            await job
    bus.emit("actor", "summary", f"{inc}: done {out['done'] or 'nothing'}; pending {out['pending'] or 'none'}; "
             f"blocked {out['blocked'] or 'none'}")
    return out


def _incident_record(inc: str, d: Diagnosis, verdicts: list[Verdict], out: dict) -> str:
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    orders = sorted({b.order.id for b in d.breaches})
    acts = "; ".join(f"{v.action['type']}:{v.action.get('campaign_id') or 'all'} -> {v.decision} "
                     f"({', '.join(v.reasons)})" for v in verdicts)
    outcome = (f"done: {', '.join(out['done']) or 'nothing'}; waiting for approval: {', '.join(out['pending']) or 'none'}; "
               f"blocked: {', '.join(out['blocked']) or 'none'}.")
    return (f"INCIDENT {inc} · {ts} · order {', '.join(orders)} tripped\n"
            f"Evidence: {' | '.join(d.evidence)}\n"
            f"Diagnosis: {d.kind} (confidence {d.confidence}); lessons applied: "
            f"{', '.join(l.id for l in d.lessons_applied) or 'none'}; similar: {', '.join(d.similar_incidents) or 'none'}.\n"
            f"Summary: {d.summary}\n"
            f"Actions: {acts}\n"
            f"Outcome: {outcome}")


async def _write_incident(record: str, inc: str) -> None:
    try:
        await memory.remember_text(record, "incidents", self_improvement=False)
        bus.emit("actor", "incident saved", f"{inc} -> incidents", record=record)
    except Exception as exc:
        bus.emit("actor", "incident write FAILED", f"{inc}: {str(exc)[:160]}")


async def approve(action_id: str, yes: bool, by: str = "owner") -> dict:
    """Approve or reject one pending action, or 'all' pending since the last reset."""
    pending = wh.select(
        """SELECT * FROM actions_log WHERE status = 'needs_approval' AND ts > coalesce(
             (SELECT max(ts) FROM actions_log WHERE action_type = 'reset'), TIMESTAMP '1970-01-01')
           ORDER BY ts""")
    if action_id and action_id != "all":
        pending = [p for p in pending if p["action_id"] == action_id]
    if not pending:
        return {"say": "There is nothing waiting for approval.", "changed": []}
    changed = []
    for p in pending:
        if yes:
            ok = True
            conn = "demo"
            try:
                conn = (json.loads(p.get("detail") or "{}") or {}).get("connection", "demo")
            except (TypeError, ValueError):
                pass
            if conn != "demo" and p["action_type"] in CHANGES:
                from .. import sources

                ok, _ = await _execute_on_source(sources.get_source(conn),
                                                 {"type": p["action_type"], "campaign_id": p["campaign_id"]},
                                                 p.get("incident_id") or "")
            elif p["action_type"] == "pause_campaign":
                ok = wh.pause_campaign(p["campaign_id"])
            elif p["action_type"] == "resume_campaign":
                ok = wh.resume_campaign(p["campaign_id"])
            wh.log_action(action_id=p["action_id"], status="done" if ok else "failed", approved_by=by)
        else:
            wh.log_action(action_id=p["action_id"], status="rejected", approved_by=by)
        changed.append(f"{p['action_type']}:{p['campaign_id']}")
    verb = "Approved and done" if yes else "Rejected"
    bus.emit("actor", "approved" if yes else "rejected", f"{verb} by {by}: {', '.join(changed)}")
    return {"say": f"{verb}: {', '.join(changed)}.", "changed": changed}
