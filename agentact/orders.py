"""Order, Constraint and Lesson schemas; parse records recalled from Cognee;
compile an order into deterministic SQL.

No order, threshold, policy or lesson lives here: they come from memory at
runtime. This module only knows the record *format* and how to turn a parsed
order plus a metric definition (also from memory) into SQL.
"""
from __future__ import annotations

import json
import re
from typing import Iterable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError, field_validator

ACTIONS = ["pause_campaign", "resume_campaign", "slack_alert", "email_alert", "ticket_email", "phone_call"]
PATTERNS = {
    "all_active_zero_conversions_clicks_normal":
        "conversions = 0 on ALL active campaigns in the same window while clicks stay normal",
    "single_campaign_cpa_spike":
        "exactly one campaign breaches while the others stay normal",
}
_SAFE = re.compile(r"^[a-z0-9_\-]{1,64}$")


class Scope(BaseModel):
    status: Literal["active"] = "active"
    campaign_id: Optional[str] = None
    objective: Optional[str] = None
    channel: Optional[str] = None

    @field_validator("campaign_id", "objective", "channel")
    @classmethod
    def _safe(cls, v):
        if v is not None and not _SAFE.match(v):
            raise ValueError("unsafe scope value")
        return v


class Order(BaseModel):
    id: str = Field(pattern=r"^SO-(\d{1,4}|BASELINE)$")
    kind: Literal["order"] = "order"
    version: int = 1
    metric: Literal["cpa", "cvr", "ctr", "spend", "conversions", "clicks"]
    scope: Scope = Scope()
    window_hours: int = Field(ge=1, le=168)
    op: Literal[">", ">=", "<", "<="]
    threshold: float
    actions: list[str]
    approval: str = "policy"
    status: Literal["active", "retired"] = "active"
    effective_from: Optional[str] = None


class Constraint(BaseModel):
    id: str = Field(pattern=r"^C-\d{1,4}$")
    kind: Literal["constraint"] = "constraint"
    version: int = 1
    applies_to: Scope = Scope()
    require_approval_for: list[str] = []
    forbid: list[str] = []
    status: Literal["active", "retired"] = "active"
    effective_from: Optional[str] = None


class Lesson(BaseModel):
    id: str = Field(pattern=r"^L-\d{1,4}$")
    kind: Literal["lesson"] = "lesson"
    version: int = 1
    pattern: str
    forbid: list[str] = []
    do: list[str] = []
    overrides: list[str] = []
    learned_from: Optional[str] = None
    status: Literal["active", "retired"] = "active"
    effective_from: Optional[str] = None


_JSON_LINE = re.compile(r"^JSON:\s*(\{.*\})\s*$", re.M)


def parse_records(texts: Iterable[str]) -> dict[str, dict]:
    """Parse JSON lines from recalled records. Keeps the newest version per id.

    Returns {"orders": {id: Order}, "constraints": {...}, "lessons": {...},
    "invalid": [str]}. Records without a valid JSON line are dropped.
    """
    out = {"orders": {}, "constraints": {}, "lessons": {}, "invalid": []}
    models = {"order": (Order, "orders"), "constraint": (Constraint, "constraints"), "lesson": (Lesson, "lessons")}
    for text in texts:
        for m in _JSON_LINE.finditer(text or ""):
            try:
                raw = json.loads(m.group(1))
                model, key = models[raw.get("kind")]
                rec = model.model_validate(raw)
            except (json.JSONDecodeError, KeyError, ValidationError, TypeError) as exc:
                out["invalid"].append(f"{m.group(1)[:80]} ({type(exc).__name__})")
                continue
            prev = out[key].get(rec.id)
            if prev is None or (rec.version, rec.effective_from or "") > (prev.version, prev.effective_from or ""):
                out[key][rec.id] = rec
    for key in ("orders", "constraints", "lessons"):
        out[key] = {k: v for k, v in out[key].items() if v.status == "active"}
    return out


def next_id(prefix: str, existing: Iterable[str]) -> str:
    n = 0
    for e in existing:
        m = re.match(rf"^{prefix}-(\d+)$", e)
        if m:
            n = max(n, int(m.group(1)))
    return f"{prefix}-{n + 1}"


# ---- metric definitions come from the `context` dataset ------------------------

_METRIC_BLOCK = re.compile(r"METRIC\s+(\w+)\s*·\s*v(\d+)([\s\S]*?)(?=\n#+ |\Z)")
_ALLOWED_EXPR = re.compile(r"^[\sA-Za-z_().,/*+\-0-9]+$")
_IDENTS = {"SUM", "NULLIF", "h", "spend", "clicks", "conversions", "impressions", "revenue"}


def metric_definitions(texts: Iterable[str]) -> dict[str, str]:
    """{metric: SQL expression} parsed from recalled `context` records."""
    defs: dict[str, str] = {}
    for text in texts:
        for m in _METRIC_BLOCK.finditer(text or ""):
            name, body = m.group(1).lower(), m.group(3)
            sql = re.search(r"SQL:\s*`([^`]+)`", body)
            expr = sql.group(1) if sql else None
            if not expr:
                eq = re.search(r"=\s*(SUM\([^\n]+?\))\.?\s*$", body, re.M)
                expr = eq.group(1) if eq else None
            if expr and _valid_expr(expr):
                defs[name] = _qualify(expr)
    return defs


def _valid_expr(expr: str) -> bool:
    if not _ALLOWED_EXPR.match(expr):
        return False
    words = set(re.findall(r"[A-Za-z_]+", expr))
    return words <= _IDENTS


def _qualify(expr: str) -> str:
    return re.sub(r"(?<![.\w])(spend|clicks|conversions|impressions|revenue)\b", r"h.\1", expr)


SIMPLE_METRICS = {"spend": "SUM(h.spend)", "conversions": "SUM(h.conversions)", "clicks": "SUM(h.clicks)"}


def compile_order(order: Order, metric_expr: str) -> str:
    """Deterministic SQL for one order. Undefined CPA (spend > 0, no conversions)
    counts as exceeding a '>' threshold, as the metric definition says."""
    where = ["c.status = 'active'"]
    for col in ("campaign_id", "objective", "channel"):
        val = getattr(order.scope, col)
        if val:
            where.append(f"c.{col} = '{val}'")
    cond = f"({metric_expr}) {order.op} {float(order.threshold)}"
    if order.metric == "cpa" and order.op in (">", ">="):
        cond = f"({cond} OR (SUM(h.spend) > 0 AND SUM(h.conversions) = 0))"
    return f"""SELECT c.campaign_id, c.name, c.objective,
       ROUND(SUM(h.spend), 2) AS spend, SUM(h.clicks) AS clicks, SUM(h.conversions) AS conversions,
       ROUND({metric_expr}, 2) AS value
FROM default.public.campaigns c
JOIN default.public.campaign_hourly h ON h.campaign_id = c.campaign_id
WHERE {' AND '.join(where)}
  AND h.hour_ts >= date_trunc('hour', now()) - INTERVAL '{int(order.window_hours)} hours'
GROUP BY c.campaign_id, c.name, c.objective
HAVING {cond}
ORDER BY c.campaign_id"""


# ---- record text (human text plus a JSON line) ---------------------------------

def render_order(o: Order, words: str, channel: str, session_id: str) -> str:
    return (
        f"STANDING ORDER {o.id} · v{o.version} · effective_from {o.effective_from} · status {o.status}\n"
        f"Said by: owner via {channel} (session {session_id})\n"
        f'Words: "{words}"\n'
        f"JSON: {o.model_dump_json(exclude_none=True)}"
    )


def render_constraint(c: Constraint, words: str, channel: str, session_id: str) -> str:
    return (
        f"CONSTRAINT {c.id} · v{c.version} · effective_from {c.effective_from} · status {c.status}\n"
        f"Said by: owner via {channel} (session {session_id})\n"
        f'Words: "{words}"\n'
        f"JSON: {c.model_dump_json(exclude_none=True)}"
    )


def render_lesson(l: Lesson, words: str, channel: str, session_id: str, meaning: str) -> str:
    return (
        f"LESSON {l.id} · v{l.version} · effective_from {l.effective_from}"
        f"{' · learned from incident ' + l.learned_from if l.learned_from else ''}\n"
        f"Said by: owner via {channel} (session {session_id})\n"
        f'Words: "{words}"\n'
        f"Pattern: {PATTERNS.get(l.pattern, l.pattern)}.\n"
        f"Meaning: {meaning}\n"
        f"Do: {', '.join(l.do) or 'nothing extra'}; do NOT: {', '.join(l.forbid) or 'nothing'}.\n"
        f"Overrides: {', '.join(l.overrides) or 'none'} while this pattern holds.\n"
        f"JSON: {l.model_dump_json(exclude_none=True)}"
    )
