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
    metric: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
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


_MODELS = {"order": ("Order", "orders"), "constraint": ("Constraint", "constraints"), "lesson": ("Lesson", "lessons")}
_WORDS = re.compile(r'^Words:\s*"(.*)"\s*$', re.M)
_SAID = re.compile(r"^Said by:\s*(.+)$", re.M)


def _vkey(rec) -> tuple:
    return (rec.version, rec.effective_from or "")


def parse_records(texts: Iterable[str]) -> dict[str, dict]:
    """Parse JSON lines from recalled records; the newest version of each id wins.

    Returns {"orders", "constraints", "lessons"}: newest version per id that is
    active; {"retired"}: ids whose newest version is retired (cancelled);
    {"history"}: id -> every version seen, newest first, with the spoken words;
    {"invalid"}: JSON lines that did not validate. Records without JSON are ignored.
    """
    out = {"orders": {}, "constraints": {}, "lessons": {}, "retired": {}, "history": {}, "invalid": []}
    newest: dict[str, tuple] = {}
    for text in texts:
        for m in _JSON_LINE.finditer(text or ""):
            try:
                raw = json.loads(m.group(1))
                cls_name, key = _MODELS[raw.get("kind")]
                rec = globals()[cls_name].model_validate(raw)
            except (json.JSONDecodeError, KeyError, ValidationError, TypeError) as exc:
                out["invalid"].append(f"{m.group(1)[:80]} ({type(exc).__name__})")
                continue
            words = _WORDS.search(text or "")
            said = _SAID.search(text or "")
            hist = out["history"].setdefault(rec.id, {})
            hist[_vkey(rec)] = {"version": rec.version, "when": rec.effective_from, "status": rec.status,
                                "words": words.group(1) if words else "", "said_by": said.group(1) if said else ""}
            if rec.id not in newest or _vkey(rec) > _vkey(newest[rec.id][0]):
                newest[rec.id] = (rec, key)
    for rid, (rec, key) in newest.items():
        (out[key] if rec.status == "active" else out["retired"])[rid] = rec
    out["history"] = {rid: [v for _, v in sorted(h.items(), key=lambda kv: kv[0], reverse=True)]
                      for rid, h in out["history"].items()}
    return out


def filter_current(texts: Iterable[str]) -> list[str]:
    """Drop superseded versions (and cancelled records) so answers use only what is in force.

    Any record whose JSON line has an id and version is kept only if it is the newest
    version of that (kind, id) and is not retired. Records without such a line pass through.
    """
    texts = list(texts)
    best: dict[tuple, tuple] = {}
    meta: list = []
    for t in texts:
        m = _JSON_LINE.search(t or "")
        raw = None
        if m:
            try:
                raw = json.loads(m.group(1))
            except json.JSONDecodeError:
                raw = None
        if isinstance(raw, dict) and raw.get("id") and raw.get("kind"):
            k = (raw["kind"], raw["id"])
            v = (int(raw.get("version", 1)), raw.get("effective_from") or "")
            meta.append((t, k, v, raw.get("status", "active")))
            if k not in best or v > best[k][0]:
                best[k] = (v, raw.get("status", "active"))
        else:
            meta.append((t, None, None, None))
    keep = []
    for t, k, v, status in meta:
        if k is None or (best[k][0] == v and status not in ("retired", "inactive")):
            keep.append(t)
    return keep


def retire_record(rec, words: str, channel: str, session_id: str, when: str) -> str:
    """A new version of an order, constraint or lesson with status retired (cancelled)."""
    gone = rec.model_copy(update={"version": rec.version + 1, "status": "retired", "effective_from": when})
    label = {"order": "STANDING ORDER", "constraint": "CONSTRAINT", "lesson": "LESSON"}[rec.kind]
    return (f"{label} {rec.id} · v{gone.version} · effective_from {when} · status retired (cancelled)\n"
            f"Said by: owner via {channel} (session {session_id})\n"
            f'Words: "{words}"\n'
            f"JSON: {gone.model_dump_json(exclude_none=True)}")


# ---- plain-English descriptions for the UI ------------------------------------

_MONEY = {"cpa", "cpc", "cpm", "spend", "revenue"}
_PCT = {"ctr", "cvr"}
_METRIC_LABEL = {"cpa": "CPA", "cpc": "CPC", "cpm": "CPM", "ctr": "CTR", "cvr": "conversion rate",
                 "roas": "ROAS", "spend": "spend", "conversions": "sales", "revenue": "revenue", "clicks": "clicks"}
_OP = {">": "above", ">=": "at or above", "<": "below", "<=": "at or below"}
_ACTION = {"pause_campaign": "pause the campaign", "resume_campaign": "resume the campaign",
           "slack_alert": "send a Slack alert", "email_alert": "email you", "ticket_email": "email a tracking ticket",
           "phone_call": "call you"}
_FORBID = {"pause_campaign": "don't pause", "resume_campaign": "don't resume", "slack_alert": "no Slack alert",
           "email_alert": "no email", "ticket_email": "no ticket", "phone_call": "no call"}
HUMAN_PATTERNS = {
    "all_active_zero_conversions_clicks_normal": "every active campaign drops to zero conversions while clicks stay normal",
    "single_campaign_cpa_spike": "one campaign's CPA spikes while the rest stay normal",
}


def fmt_value(metric: str, v: float) -> str:
    if metric in _MONEY:
        return f"${v:,.2f}".replace(".00", "")
    if metric in _PCT:
        return f"{v * 100:.1f}%" if v < 1 else f"{v:g}%"
    if metric == "roas":
        return f"{v:g}x"
    return f"{v:g}"


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _scope(scope, names: dict, noun: str = "campaign") -> str:
    if scope.campaign_id:
        return names.get(scope.campaign_id, scope.campaign_id)
    bits = []
    if scope.objective:
        bits.append(f"{scope.objective} {noun}s")
    if scope.channel:
        bits.append(f"on {scope.channel.capitalize() if scope.channel != 'youtube' else 'YouTube'}")
    return " ".join(bits) if bits else (f"active {noun}s" if noun == "campaign" else f"every {noun}")


def describe_order(o: "Order", names: dict | None = None, label: str | None = None, unit: str | None = None,
                   noun: str = "campaign") -> str:
    """label/unit/noun: for a metric of other data (from the semantic layer), e.g. 'average fare',
    currency, neighborhood."""
    acts = [_ACTION.get(a, a.replace("_", " ")) for a in o.actions]
    do = (_join(acts)[0].upper() + _join(acts)[1:]) if acts else "Alert only"
    w = o.window_hours
    span = (f"{w // 24} day{'s' if w // 24 != 1 else ''}" if w >= 24 and w % 24 == 0
            else f"{w} hour{'s' if w != 1 else ''}")
    verb = "are" if o.metric in ("conversions", "clicks") else "is"
    if o.metric in _METRIC_LABEL or not label:
        what, value = _METRIC_LABEL.get(o.metric, o.metric), fmt_value(o.metric, o.threshold)
    else:
        from .semantic import fmt_value as fmt_unit

        what, value = label, fmt_unit(unit or "number", o.threshold)
    return (f"{do} when {what} {verb} {_OP[o.op]} {value} "
            f"over the last {span} · {_scope(o.scope, names or {}, noun)}")


def order_warning(o: "Order") -> str | None:
    if o.metric in ("cpa", "cpc", "cpm") and o.op in ("<", "<=") and "pause_campaign" in o.actions:
        return (f"Pauses cheap campaigns ({_METRIC_LABEL[o.metric]} below {fmt_value(o.metric, o.threshold)}): "
                "did you mean above?")
    return None


def describe_lesson(l: "Lesson") -> str:
    when = HUMAN_PATTERNS.get(l.pattern, l.pattern.replace("_", " "))
    parts = []
    if l.forbid:
        parts.append(", ".join(_FORBID.get(a, "don't " + a.replace("_", " ")) for a in l.forbid))
    if l.do:
        parts.append(_join([_ACTION.get(a, a.replace("_", " ")) for a in l.do]))
    tail = f" · overrides {', '.join(l.overrides)}" if l.overrides else ""
    return f"When {when}: {'; '.join(parts) or 'note it'}{tail}"


def describe_constraint(c: "Constraint", names: dict | None = None) -> str:
    who = _scope(c.applies_to, names or {})
    parts = [f"ask before you {_ACTION.get(a, a).replace('the campaign', '')}".strip() for a in c.require_approval_for]
    parts += [f"never {_ACTION.get(a, a)}" for a in c.forbid]
    return f"For {who}: {_join(parts) if parts else 'no limits'}"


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
