"""Investigator: recall incidents, lessons and context; run diagnostic SQL; diagnose.

Pattern checks are deterministic SQL facts. The LLM writes the diagnosis and
picks similar incidents from what memory returned.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import bus, memory, orders as od, warehouse as wh
from ..config import get_settings
from ..llm import LLMError, chat_json
from .watcher import Breach


@dataclass
class Diagnosis:
    kind: str = "unknown"  # performance | tracking | market | unknown
    confidence: str = "low"
    summary: str = ""
    evidence: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    lessons_applied: list[od.Lesson] = field(default_factory=list)
    similar_incidents: list[str] = field(default_factory=list)
    proposed_actions: list[dict] = field(default_factory=list)
    breaches: list[Breach] = field(default_factory=list)
    facts: dict = field(default_factory=dict)


def _facts(window: int) -> dict:
    rows = wh.select(
        f"""WITH w AS (
              SELECT campaign_id, SUM(spend) spend, SUM(clicks) clicks, SUM(conversions) conv
              FROM campaign_hourly WHERE hour_ts >= date_trunc('hour', now()) - INTERVAL '{window} hours'
              GROUP BY campaign_id),
            b AS (
              SELECT campaign_id, SUM(clicks) * {window} / 24.0 AS base_clicks
              FROM campaign_hourly
              WHERE hour_ts < date_trunc('hour', now()) - INTERVAL '{window} hours'
                AND hour_ts >= date_trunc('hour', now()) - INTERVAL '{window + 24} hours'
              GROUP BY campaign_id)
            SELECT c.campaign_id, c.objective, w.spend, w.clicks, w.conv,
                   ROUND(w.clicks / NULLIF(b.base_clicks, 0), 2) AS clicks_ratio
            FROM campaigns c JOIN w USING (campaign_id) LEFT JOIN b USING (campaign_id)
            WHERE c.status = 'active' ORDER BY c.campaign_id"""
    )
    return {"window_hours": window, "active": rows}


def _clicks_range(context_texts: list[str]) -> tuple[float, float] | None:
    for t in context_texts:
        if "clicks_vs_baseline" in t:
            m = re.search(r"between\s+(\d+(?:\.\d+)?)\s+and\s+(\d+(?:\.\d+)?)", t)
            if m:
                return float(m.group(1)), float(m.group(2))
    return None


async def _source_facts(source, mapping, window: int, clock=None) -> dict:
    from .. import semantic as sem

    rows = await source.query(sem.facts_sql(mapping, window, source.dialect, clock or sem.LIVE))
    active = [{"campaign_id": r["campaign_id"], "objective": r.get("objective"), "spend": r.get("spend") or 0,
               "clicks": r.get("clicks") or 0, "conv": r.get("conv") or 0,
               "clicks_ratio": round((r.get("clicks") or 0) / r["base_clicks"], 2) if r.get("base_clicks") else None}
              for r in rows]
    return {"window_hours": window, "active": active}


async def investigate(breaches: list[Breach], use_memory: bool = True,
                      lessons: dict | None = None, source=None, mapping=None, clock=None) -> Diagnosis:
    d = Diagnosis(breaches=breaches)
    window = max(b.order.window_hours for b in breaches)
    from .. import semantic as sem

    breaching = sorted({b.campaign_id for b in breaches})
    if source is not None and mapping is not None and not sem.is_ads(mapping):
        # not ad data: the ad checks (all conversions gone = tracking, one campaign's CPA spike) don't apply
        facts = {"window_hours": window, "active": []}
        d.facts = facts
        active, zero = [], []
        d.evidence.append(f"{len(breaching)} {mapping.entity_noun}(s) trip ({', '.join(breaching[:20])}); "
                          "this isn't ad data, so the ad checks (tracking outage, single-campaign spike) don't apply")
        bus.emit("investigator", "evidence", d.evidence[-1])
    else:
        facts = await _source_facts(source, mapping, window, clock) if source is not None else _facts(window)
        d.facts = facts
        active = facts["active"]
        zero = [r for r in active if (r["conv"] or 0) == 0 and (r["spend"] or 0) > 0]
        d.evidence.append(f"{len(breaching)}/{len(active)} active campaigns breach "
                          f"({', '.join(breaching)}); {len(zero)}/{len(active)} have 0 conversions in {window}h")
        bus.emit("investigator", "diagnostic SQL", d.evidence[-1],
                 sql="active campaigns: window clicks/conversions vs prior-24h clicks baseline")

    lesson_texts: list[str] = []
    incident_texts: list[str] = []
    rng = None
    if use_memory:
        q = f"campaigns {', '.join(breaching)} breach; conversions zero; clicks normal; tracking or performance"
        inc = await memory.recall_items(q, ["incidents"], top_k=5)
        les = await memory.recall_items(q, ["lessons"], top_k=10)
        ctx = await memory.recall_items("clicks_vs_baseline normal range; campaign facts tracking", ["context"], top_k=6)
        incident_texts = [i.text for i in inc]
        lesson_texts = [i.text for i in les]
        rng = _clicks_range([i.text for i in ctx])
        parsed = od.parse_records(lesson_texts)
        lessons = parsed["lessons"]
        bus.emit("investigator", "recall", f"incidents {len(inc)}, lessons {sorted(lessons) or 'none'}, "
                 f"context {len(ctx)} (clicks normal range {rng or 'unknown'})")
    else:
        lessons = {}
        bus.emit("investigator", "MEMORY OFF", "no incidents, no lessons, no context")

    if rng:
        ratios = [r["clicks_ratio"] for r in active if r["campaign_id"] in breaching and r["clicks_ratio"] is not None]
        clicks_normal = bool(ratios) and all(rng[0] <= x <= rng[1] for x in ratios)
        d.evidence.append(f"clicks vs baseline {ratios} -> {'normal' if clicks_normal else 'NOT normal'} "
                          f"(range {rng[0]}-{rng[1]} from memory)")
    else:
        clicks_normal = False
        if use_memory:
            d.evidence.append("clicks baseline range not found in memory; clicks normality unknown")
    if active and len(zero) == len(active) and clicks_normal:
        d.patterns.append("all_active_zero_conversions_clicks_normal")
    if len(breaching) == 1 and len(active) > 1 and clicks_normal and not zero:
        d.patterns.append("single_campaign_cpa_spike")
    if d.patterns:
        bus.emit("investigator", "pattern", ", ".join(d.patterns))

    d.lessons_applied = [l for l in lessons.values() if l.pattern in d.patterns]

    if len(breaching) == 1 and "single_campaign_cpa_spike" in d.patterns:
        if get_settings().aisa_on:
            bus.emit("investigator", "market check", "AIsa enabled but not wired in this build; skipped")
        else:
            bus.emit("investigator", "market check skipped", "AIsa is off (no key); cannot compare market CPC")

    # Diagnosis wording: LLM with memory; naive without memory.
    fallback_kind = ("tracking" if "all_active_zero_conversions_clicks_normal" in d.patterns
                     else "performance" if "single_campaign_cpa_spike" in d.patterns else "unknown")
    if use_memory:
        try:
            out = chat_json(
                "You are the Investigator in AgentAct. Diagnose an ad-campaign breach from the evidence and "
                "the records recalled from memory. Use only what is given; never invent numbers. "
                "lessons_applied: the ids of recalled lessons whose situation matches this evidence (a lesson "
                "matches when its pattern describes what the evidence shows, even if worded differently). "
                'Reply JSON: {"kind": "performance|tracking|market|unknown", "confidence": "low|medium|high", '
                '"lessons_applied": ["L-n", ...], '
                '"summary": "two sentences, cite lesson/incident ids", "similar_incidents": ["INC-n", ...]}',
                "Evidence:\n- " + "\n- ".join(d.evidence)
                + f"\nDeterministic patterns: {d.patterns or 'none'}"
                + f"\nLessons whose pattern key matches exactly: {[l.id for l in d.lessons_applied] or 'none'}"
                + "\n\nRecalled lessons:\n" + ("\n---\n".join(lesson_texts) or "none")
                + "\n\nRecalled incidents:\n" + ("\n---\n".join(incident_texts) or "none"),
            )
            d.kind = out.get("kind", fallback_kind)
            d.confidence = out.get("confidence", "medium")
            d.summary = out.get("summary", "")
            d.similar_incidents = [s for s in out.get("similar_incidents", []) if re.match(r"^INC-\d+$", str(s))]
            judged = [lessons[i] for i in out.get("lessons_applied", []) if i in lessons]
            for l in judged:
                if l not in d.lessons_applied:
                    d.lessons_applied.append(l)
                    bus.emit("investigator", "lesson matched", f"{l.id} (pattern '{l.pattern}') judged to match the evidence")
        except LLMError as exc:
            bus.emit("investigator", "LLM failed", f"{exc}; using deterministic diagnosis")
            d.kind, d.confidence = fallback_kind, "medium"
            d.summary = f"Deterministic patterns: {d.patterns or 'none'}."
    else:
        d.kind, d.confidence = "unknown", "low"
        d.summary = "No memory: the rule tripped, so the rule's actions are proposed as-is."

    d.proposed_actions = _propose(breaches, d.lessons_applied)
    bus.emit("investigator", "diagnosis", f"{d.kind} ({d.confidence}). {d.summary}",
             lessons_applied=[l.id for l in d.lessons_applied], similar=d.similar_incidents,
             proposed=[f"{a['type']}:{a.get('campaign_id') or 'all'}" for a in d.proposed_actions])
    return d


def _propose(breaches: list[Breach], lessons: list[od.Lesson]) -> list[dict]:
    forbid = {a: l.id for l in lessons for a in l.forbid}
    acts: list[dict] = []
    seen = set()
    for b in breaches:
        for a in b.order.actions:
            per_campaign = a in ("pause_campaign", "resume_campaign")
            key = (a, b.campaign_id if per_campaign else None, b.order.id)
            if key in seen:
                continue
            seen.add(key)
            act = {"type": a, "campaign_id": b.campaign_id if per_campaign else None,
                   "order_id": b.order.id, "objective": b.objective if per_campaign else None,
                   "campaigns": [x.campaign_id for x in breaches if x.order.id == b.order.id]}
            if a in forbid:
                act["forbidden_by"] = forbid[a]
            acts.append(act)
    for l in lessons:
        for a in l.do:
            acts.append({"type": a, "campaign_id": None, "order_id": breaches[0].order.id,
                         "lesson_id": l.id, "campaigns": sorted({b.campaign_id for b in breaches})})
    return acts
