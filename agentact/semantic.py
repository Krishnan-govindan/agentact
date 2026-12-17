"""The semantic layer: what the connected data means, kept as records in Cognee.

Records (dataset `semantics`, human text plus a JSON line, newest version wins):
  SOURCE   {"kind":"source_choice","id":"SRC","connection":"ads_mcp"}
  MAPPING  {"kind":"mapping","id":"MAP-ads_mcp","connection":"ads_mcp","table":"ads.ad_insights",
            "time":"event_hour","entity":"campaign_ref","entity_table":"ads.campaigns",
            "entity_key":"campaign_ref","name_col":"campaign_name","status_col":"status",
            "active_value":"active","channel_col":"platform","objective_col":"objective",
            "measures":{"spend":"cost_usd","impressions":"impr","clicks":"clicks",
                        "conversions":"purchases","revenue":"purchase_value"}}
  METRIC   {"kind":"metric","id":"cpm","expr":"SUM(spend) / NULLIF(SUM(impressions), 0) * 1000"}

Metric expressions use business measures, never physical columns, so one
definition works on every connected database. Orders compile to SQL from
order + metric + mapping; sqlglot translates to the source's dialect.
"""
from __future__ import annotations

import json
import re
from typing import Iterable, Optional

import sqlglot
from pydantic import BaseModel, Field, field_validator

MEASURES = ["spend", "impressions", "clicks", "conversions", "revenue"]
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}(\.[A-Za-z_][A-Za-z0-9_]{0,62})?$")
_EXPR_OK = re.compile(r"^[\sA-Za-z_().,/*+\-0-9]+$")
_EXPR_WORDS = set(MEASURES) | {"SUM", "NULLIF", "AVG", "COUNT", "MIN", "MAX", "COALESCE"}

DEFAULT_METRICS = {
    "cpa": ("Cost per acquisition", "SUM(spend) / NULLIF(SUM(conversions), 0)", True),
    "cpm": ("Cost per thousand impressions", "SUM(spend) / NULLIF(SUM(impressions), 0) * 1000", False),
    "cpc": ("Cost per click", "SUM(spend) / NULLIF(SUM(clicks), 0)", False),
    "ctr": ("Click-through rate", "SUM(clicks) / NULLIF(SUM(impressions), 0)", False),
    "cvr": ("Conversion rate", "SUM(conversions) / NULLIF(SUM(clicks), 0)", False),
    "roas": ("Return on ad spend", "SUM(revenue) / NULLIF(SUM(spend), 0)", False),
    "spend": ("Spend", "SUM(spend)", False),
    "conversions": ("Conversions (sales)", "SUM(conversions)", False),
    "revenue": ("Revenue (sales value)", "SUM(revenue)", False),
    "clicks": ("Clicks", "SUM(clicks)", False),
    "impressions": ("Impressions", "SUM(impressions)", False),
}


def _ident(v: Optional[str]) -> Optional[str]:
    if v is not None and not _IDENT.match(v):
        raise ValueError(f"unsafe identifier {v!r}")
    return v


class Mapping(BaseModel):
    id: str
    kind: str = "mapping"
    version: int = 1
    connection: str
    table: str
    time: str
    entity: str
    entity_table: Optional[str] = None
    entity_key: Optional[str] = None
    name_col: Optional[str] = None
    status_col: Optional[str] = None
    active_value: str = "active"
    channel_col: Optional[str] = None
    objective_col: Optional[str] = None
    measures: dict[str, str] = Field(default_factory=dict)
    effective_from: Optional[str] = None

    @field_validator("table", "time", "entity", "entity_table", "entity_key", "name_col", "status_col",
                     "channel_col", "objective_col")
    @classmethod
    def _safe(cls, v):
        return _ident(v)

    @field_validator("measures")
    @classmethod
    def _safe_measures(cls, v):
        for k, col in v.items():
            if k not in MEASURES:
                raise ValueError(f"unknown measure {k!r}")
            _ident(col)
        return v

    @field_validator("active_value")
    @classmethod
    def _safe_value(cls, v):
        if not re.match(r"^[A-Za-z0-9_\- ]{1,40}$", v):
            raise ValueError("unsafe active_value")
        return v


class Metric(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
    kind: str = "metric"
    version: int = 1
    label: str = ""
    expr: str
    undefined_breaches: bool = False  # e.g. CPA with spend but no conversions counts as over
    effective_from: Optional[str] = None

    @field_validator("expr")
    @classmethod
    def _safe_expr(cls, v):
        if not _EXPR_OK.match(v) or not set(re.findall(r"[A-Za-z_]+", v)) <= _EXPR_WORDS:
            raise ValueError("metric expressions may use only spend, impressions, clicks, conversions, "
                             "revenue, numbers, + - * / and SUM/NULLIF/AVG/COUNT/MIN/MAX/COALESCE")
        return v


_JSON_LINE = re.compile(r"^JSON:\s*(\{.*\})\s*$", re.M)


def parse(texts: Iterable[str]) -> dict:
    """{'source': str|None, 'mappings': {connection: Mapping}, 'metrics': {id: Metric}}; newest wins."""
    out: dict = {"source": None, "source_v": (-1, ""), "mappings": {}, "metrics": {}}
    for text in texts:
        for m in _JSON_LINE.finditer(text or ""):
            try:
                raw = json.loads(m.group(1))
            except json.JSONDecodeError:
                continue
            key = (int(raw.get("version", 1)), raw.get("effective_from") or "")
            try:
                if raw.get("kind") == "source_choice":
                    if key > out["source_v"]:
                        out["source"], out["source_v"] = str(raw.get("connection")), key
                elif raw.get("kind") == "mapping":
                    mp = Mapping.model_validate(raw)
                    prev = out["mappings"].get(mp.connection)
                    if prev is None or key > (prev.version, prev.effective_from or ""):
                        out["mappings"][mp.connection] = mp
                elif raw.get("kind") == "metric":
                    mt = Metric.model_validate(raw)
                    prev = out["metrics"].get(mt.id)
                    if prev is None or key > (prev.version, prev.effective_from or ""):
                        out["metrics"][mt.id] = mt
            except Exception:
                continue
    out.pop("source_v")
    return out


def default_metric_records() -> list[str]:
    recs = []
    for mid, (label, expr, und) in DEFAULT_METRICS.items():
        m = Metric(id=mid, label=label, expr=expr, undefined_breaches=und)
        recs.append(f"METRIC {mid} · v1 · {label}\nDefinition: {expr}"
                    + ("\nWhen the denominator is zero but spend is positive, it counts as over any '>' threshold." if und else "")
                    + f"\nJSON: {m.model_dump_json(exclude_none=True)}")
    return recs


def render_mapping(mp: Mapping, how: str) -> str:
    meas = ", ".join(f"{k} = {v}" for k, v in mp.measures.items())
    return (f"TABLE MAPPING for connection {mp.connection} · v{mp.version} · {how}\n"
            f"Facts table {mp.table}: time column {mp.time}, campaign column {mp.entity}; measures: {meas}.\n"
            + (f"Campaigns table {mp.entity_table} (key {mp.entity_key}, name {mp.name_col}, status {mp.status_col}"
               f" = '{mp.active_value}' when running, channel {mp.channel_col}, objective {mp.objective_col}).\n"
               if mp.entity_table else "")
            + f"JSON: {mp.model_dump_json(exclude_none=True)}")


def render_metric(mt: Metric, words: str) -> str:
    return (f"METRIC {mt.id} · v{mt.version} · {mt.label or mt.id}\nDefinition: {mt.expr}\n"
            f'Said by: owner ("{words}")\nJSON: {mt.model_dump_json(exclude_none=True)}')


def _expr_sql(expr: str, mp: Mapping) -> str:
    def col(m):
        name = m.group(0)
        if name in MEASURES:
            if name not in mp.measures:
                raise ValueError(f"measure {name!r} is not mapped for {mp.connection}")
            return f"f.{mp.measures[name]}"
        return name

    return re.sub(r"\b[a-z_]+\b", col, expr)


def _dims(mp: Mapping) -> tuple[str, str, list[str]]:
    """(FROM/JOIN clause, active filter, select dims)."""
    if mp.entity_table:
        frm = f"{mp.table} f JOIN {mp.entity_table} e ON e.{mp.entity_key} = f.{mp.entity}"
        active = f"e.{mp.status_col} = '{mp.active_value}'" if mp.status_col else "1 = 1"
        dims = [f"f.{mp.entity} AS campaign_id",
                f"{'e.' + mp.name_col if mp.name_col else 'f.' + mp.entity} AS name",
                f"{'e.' + mp.objective_col if mp.objective_col else 'NULL'} AS objective",
                f"{'e.' + mp.channel_col if mp.channel_col else 'NULL'} AS channel"]
    else:
        frm, active = f"{mp.table} f", "1 = 1"
        dims = [f"f.{mp.entity} AS campaign_id", f"f.{mp.entity} AS name", "NULL AS objective",
                f"{'f.' + mp.channel_col if mp.channel_col else 'NULL'} AS channel"]
    return frm, active, dims


def compile_order(order, metric: Metric, mp: Mapping, dialect: str) -> str:
    """Deterministic SQL: rows for active campaigns that trip the order's rule in its window."""
    frm, active, dims = _dims(mp)
    value = _expr_sql(metric.expr, mp)
    where = [active, f"f.{mp.time} >= date_trunc('hour', now()) - INTERVAL '{int(order.window_hours)} hours'"]
    scope = order.scope
    if scope.campaign_id:
        where.append(f"f.{mp.entity} = '{scope.campaign_id}'")
    if scope.objective and mp.objective_col and mp.entity_table:
        where.append(f"e.{mp.objective_col} = '{scope.objective}'")
    if scope.channel and mp.channel_col:
        where.append(f"{'e' if mp.entity_table else 'f'}.{mp.channel_col} = '{scope.channel}'")
    cond = f"({value}) {order.op} {float(order.threshold)}"
    if metric.undefined_breaches and order.op in (">", ">="):
        den = re.search(r"NULLIF\(\s*SUM\(\s*([a-z_]+)\s*\)", metric.expr)
        if den:
            cond = f"({cond} OR (SUM(f.{mp.measures['spend']}) > 0 AND {_expr_sql(f'SUM({den.group(1)})', mp)} = 0))"
    meas = [f"SUM(f.{mp.measures[m]}) AS {m}" for m in MEASURES if m in mp.measures]
    group = ", ".join(str(i + 1) for i in range(len(dims)))
    sql = (f"SELECT {', '.join(dims)}, {', '.join(meas)}, ROUND(CAST({value} AS NUMERIC), 2) AS value\n"
           f"FROM {frm}\nWHERE {' AND '.join(where)}\nGROUP BY {group}\nHAVING {cond}\nORDER BY 1")
    return sqlglot.transpile(sql, read="postgres", write=dialect)[0] if dialect != "postgres" else sql


def facts_sql(mp: Mapping, window: int, dialect: str) -> str:
    """Per active campaign: window spend/clicks/conversions and clicks vs the prior 24 h."""
    frm, active, dims = _dims(mp)
    sp, cl, cv = (f"f.{mp.measures.get(k, k)}" for k in ("spend", "clicks", "conversions"))
    t = f"f.{mp.time}"
    now = "date_trunc('hour', now())"
    sql = (f"SELECT {dims[0]}, {dims[2]},\n"
           f"  SUM(CASE WHEN {t} >= {now} - INTERVAL '{window} hours' THEN {sp} ELSE 0 END) AS spend,\n"
           f"  SUM(CASE WHEN {t} >= {now} - INTERVAL '{window} hours' THEN {cl} ELSE 0 END) AS clicks,\n"
           f"  SUM(CASE WHEN {t} >= {now} - INTERVAL '{window} hours' THEN {cv} ELSE 0 END) AS conv,\n"
           f"  SUM(CASE WHEN {t} < {now} - INTERVAL '{window} hours' AND {t} >= {now} - INTERVAL '{window + 24} hours'"
           f" THEN {cl} ELSE 0 END) * {window} / 24.0 AS base_clicks\n"
           f"FROM {frm}\nWHERE {active} AND {t} >= {now} - INTERVAL '{window + 24} hours'\nGROUP BY 1, 2")
    return sqlglot.transpile(sql, read="postgres", write=dialect)[0] if dialect != "postgres" else sql


# ---- built-in mapping for the SYNTHETIC demo, so views and the semantic path work there too ----
DEMO_MAPPING = Mapping(
    id="MAP-demo", connection="demo", table="campaign_hourly", time="hour_ts", entity="campaign_id",
    entity_table="campaigns", entity_key="campaign_id", name_col="name", status_col="status",
    channel_col="channel", objective_col="objective",
    measures={"spend": "spend", "impressions": "impressions", "clicks": "clicks",
              "conversions": "conversions", "revenue": "revenue"})


class View(BaseModel):
    """A chart the owner asked for by voice, kept in Cognee."""
    id: str = Field(pattern=r"^V-\d{1,4}$")
    kind: str = "view"
    version: int = 1
    title: str = Field(max_length=120)
    metric: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
    by: str = Field(pattern=r"^(channel|campaign|objective|hour|day)$")
    window_hours: int = Field(ge=1, le=24 * 90)
    chart: str = Field(default="bar", pattern=r"^(bar|line)$")
    status: str = "active"
    effective_from: Optional[str] = None


def parse_views(texts: Iterable[str]) -> dict[str, View]:
    out: dict[str, View] = {}
    for text in texts:
        for m in _JSON_LINE.finditer(text or ""):
            try:
                raw = json.loads(m.group(1))
                if raw.get("kind") != "view":
                    continue
                v = View.model_validate(raw)
            except Exception:
                continue
            prev = out.get(v.id)
            if prev is None or (v.version, v.effective_from or "") > (prev.version, prev.effective_from or ""):
                out[v.id] = v
    return {k: v for k, v in out.items() if v.status == "active"}


def render_view(v: View, words: str) -> str:
    return (f"VIEW {v.id} · v{v.version} · {v.title}\nShows {v.metric} by {v.by} over the last {v.window_hours} h "
            f"as a {v.chart} chart.\nSaid by: owner (\"{words[:200]}\")\nJSON: {v.model_dump_json(exclude_none=True)}")


def _t(sql: str, dialect: str) -> str:
    return sqlglot.transpile(sql, read="postgres", write=dialect)[0] if dialect != "postgres" else sql


def overview_sql(mp: Mapping, metric: Metric, window: int, dialect: str) -> str:
    """Every campaign with its status, window totals and the metric value (for the campaigns table)."""
    frm, _active, dims = _dims(mp)
    status = f"e.{mp.status_col}" if (mp.entity_table and mp.status_col) else "'active'"
    meas = [f"SUM(f.{mp.measures[m]}) AS {m}" for m in MEASURES if m in mp.measures]
    sql = (f"SELECT {', '.join(dims)}, {status} AS status, {', '.join(meas)}, "
           f"ROUND(CAST({_expr_sql(metric.expr, mp)} AS NUMERIC), 2) AS value\nFROM {frm}\n"
           f"WHERE f.{mp.time} >= date_trunc('hour', now()) - INTERVAL '{int(window)} hours'\n"
           f"GROUP BY 1, 2, 3, 4, 5\nORDER BY 1")
    return _t(sql, dialect)


def view_sql(v: View, mp: Mapping, metric: Metric, dialect: str) -> str:
    frm, active, _dims_ = _dims(mp)
    label = {"campaign": (f"e.{mp.name_col}" if mp.entity_table and mp.name_col else f"f.{mp.entity}"),
             "channel": (f"{'e' if mp.entity_table else 'f'}.{mp.channel_col}" if mp.channel_col else "'all'"),
             "objective": (f"e.{mp.objective_col}" if mp.entity_table and mp.objective_col else "'all'"),
             "hour": f"date_trunc('hour', f.{mp.time})",
             "day": f"date_trunc('day', f.{mp.time})"}[v.by]
    sql = (f"SELECT {label} AS label, ROUND(CAST({_expr_sql(metric.expr, mp)} AS NUMERIC), 2) AS value\n"
           f"FROM {frm}\nWHERE f.{mp.time} >= date_trunc('hour', now()) - INTERVAL '{int(v.window_hours)} hours'\n"
           f"GROUP BY 1\nORDER BY 1")
    return _t(sql, dialect)
