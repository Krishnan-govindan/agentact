"""Guard: check each proposed action against what memory says.

Verdicts come from recalled records: policies in `context` (P-1 bulk), past
incidents (INC-0: brand needs asking), constraints in `standing_orders`, and
lessons that forbid an action. A small LLM prompt words the explanation; it
can never loosen a verdict.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import bus, memory, orders as od
from ..llm import LLMError, chat_json
from .investigator import Diagnosis

CHANGES = {"pause_campaign", "resume_campaign"}


@dataclass
class Verdict:
    action: dict
    decision: str  # allow | needs_approval | block
    reasons: list[str] = field(default_factory=list)


def _ask_first_rules(incident_texts: list[str]) -> list[dict]:
    """Incidents that say 'never pause X without asking' -> who they apply to."""
    rules = []
    for t in incident_texts:
        if not re.search(r"without\s+asking", t, re.I):
            continue
        inc = re.search(r"INCIDENT\s+(INC-\d+)", t)
        applies = re.search(r"Applies to:([^\n]+)", t)
        if not (inc and applies):
            continue
        rules.append({
            "id": inc.group(1),
            "campaigns": set(re.findall(r"\b(c_[a-z0-9_]+)\b", applies.group(1))),
            "objectives": set(re.findall(r"objective\s*=\s*(\w+)", applies.group(1))),
        })
    return rules


def _matches(scope: od.Scope, action: dict) -> bool:
    if scope.campaign_id and scope.campaign_id != action.get("campaign_id"):
        return False
    if scope.objective and scope.objective != action.get("objective"):
        return False
    return True


async def check(d: Diagnosis, use_memory: bool = True, constraints: dict | None = None) -> list[Verdict]:
    verdicts = [Verdict(a, "allow") for a in d.proposed_actions]
    if not use_memory:
        for v in verdicts:
            v.reasons.append("no policies or lessons in memory")
        bus.emit("guard", "MEMORY OFF", f"no policies recalled: allowing all {len(verdicts)} action(s)")
        return verdicts

    pol = await memory.recall_items("POLICY bulk actions approvals", ["context"], top_k=8)
    inc = await memory.recall_items("never pause brand campaign without asking", ["incidents"], top_k=5)
    so = await memory.recall_items("constraints approvals", ["standing_orders"], top_k=30)
    constraints = od.parse_records(i.text for i in so)["constraints"]
    has_p1 = any("POLICY P-1" in i.text for i in pol)
    ask_first = _ask_first_rules([i.text for i in inc])
    bus.emit("guard", "recall", f"policies {'P-1 ' if has_p1 else ''}({len(pol)} context records), "
             f"incident rules {[r['id'] for r in ask_first] or 'none'}, constraints {sorted(constraints) or 'none'}")

    changed = sorted({v.action["campaign_id"] for v in verdicts if v.action["type"] in CHANGES})
    for v in verdicts:
        a = v.action
        if a.get("forbidden_by"):
            v.decision = "block"
            v.reasons.append(f"{a['forbidden_by']} forbids {a['type']} for this pattern")
            continue
        if a["type"] in CHANGES:
            if has_p1 and len(changed) >= 2:
                v.decision = "needs_approval"
                v.reasons.append(f"P-1: bulk action on {len(changed)} campaigns")
            for r in ask_first:
                if a["campaign_id"] in r["campaigns"] or (a.get("objective") in r["objectives"]):
                    v.decision = "needs_approval"
                    v.reasons.append(f"{r['id']}: never pause {a['campaign_id']} ({a.get('objective')}) without asking")
        for c in constraints.values():
            if _matches(c.applies_to, a):
                if a["type"] in c.forbid:
                    v.decision = "block"
                    v.reasons.append(f"{c.id} forbids {a['type']}")
                elif a["type"] in c.require_approval_for and v.decision == "allow":
                    v.decision = "needs_approval"
                    v.reasons.append(f"{c.id} requires approval for {a['type']}")
        if a.get("lesson_id") and v.decision == "allow":
            v.reasons.append(f"{a['lesson_id']} asks for {a['type']}")
        if not v.reasons:
            v.reasons.append(f"{a['order_id']} action; no policy, lesson or incident objects")

    try:
        out = chat_json(
            "You are the Guard in AgentAct. In one sentence, explain these verdicts to the owner, citing the "
            'policy, incident, lesson or order ids given. Reply JSON: {"explanation": "..."}',
            "\n".join(f"{v.action['type']} {v.action.get('campaign_id') or ''}: {v.decision} ({'; '.join(v.reasons)})"
                      for v in verdicts),
        )
        expl = out.get("explanation", "")
    except LLMError:
        expl = ""
    counts = {k: sum(v.decision == k for v in verdicts) for k in ("allow", "needs_approval", "block")}
    bus.emit("guard", "verdicts", f"allow {counts['allow']}, needs approval {counts['needs_approval']}, "
             f"block {counts['block']}. {expl}",
             verdicts=[{"action": f"{v.action['type']}:{v.action.get('campaign_id') or 'all'}",
                        "decision": v.decision, "reasons": v.reasons} for v in verdicts])
    return verdicts
