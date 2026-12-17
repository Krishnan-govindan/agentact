"""The semantic layer: what the connected data means, kept as records in Cognee.

Records (dataset `semantics`, human text plus a JSON line, newest version wins):
  SOURCE   {"kind":"source_choice","id":"SRC","connection":"ads_mcp"}
  MAPPING  {"kind":"mapping","id":"MAP-ads_mcp","connection":"ads_mcp","table":"ads.ad_insights",
            "time":"event_hour","entity":"campaign_ref","entity_table":"ads.campaigns",
            "entity_key":"campaign_ref","name_col":"campaign_name","status_col":"status",
            "active_value":"active","channel_col":"platform","objective_col":"objective",
            "measures":{"spend":"cost_usd","impressions":"impr","clicks":"clicks",
                        "conversions":"purchases","revenue":"purchase_value"}}
  METRIC   {"kind":"metric","id":"cpm","expr":"SUM(spend) / NULLIF(SUM(impressions), 0) * 1000",
            "unit":"currency","better":"lower","synonyms":["cost per thousand impressions"]}
  VIEW     {"kind":"view","id":"V-1","metrics":["spend","conversions"],"by":"channel","window_hours":720,
            "flag":{"metric":"cvr","op":"<","threshold":0.02},"compare":"none","chart":"bar"}

Metric expressions use business measures, never physical columns, so one
definition works on every connected database. Orders compile to SQL from
order + metric + mapping; sqlglot translates to the source's dialect.

Words people say ("conversion rate", "by platform", "under 2%") resolve to
metric ids, dimensions and normalized thresholds here, deterministically. A
term that matches nothing stays unresolved: it is never guessed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from .sql_dialects import at, transpile as to_dialect

MEASURES = ["spend", "impressions", "clicks", "conversions", "revenue"]
_MONEY = {"spend", "revenue"}
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}(\.[A-Za-z_][A-Za-z0-9_]{0,62})?$")
_EXPR_OK = re.compile(r"^[\sA-Za-z_().,/*+\-0-9]+$")
_EXPR_WORDS = set(MEASURES) | {"SUM", "NULLIF", "AVG", "COUNT", "MIN", "MAX", "COALESCE"}
_MID = r"^[a-z][a-z0-9_]{0,30}$"
_TERM = re.compile(r"^[A-Za-z0-9 %'&/\-]{1,40}$")
UNITS = ("currency", "percent", "count", "ratio")

# id: (label, expression, undefined_breaches, unit, better, synonyms)
DEFAULT_METRICS = {
    "cpa": ("Cost per acquisition", "SUM(spend) / NULLIF(SUM(conversions), 0)", True, "currency", "lower",
            ["cost per acquisition", "cost per conversion", "cost per purchase", "cost per sale"]),
    "cpm": ("Cost per thousand impressions", "SUM(spend) / NULLIF(SUM(impressions), 0) * 1000", False,
            "currency", "lower", ["cost per mille", "cost per thousand", "cost per thousand impressions"]),
    "cpc": ("Cost per click", "SUM(spend) / NULLIF(SUM(clicks), 0)", False, "currency", "lower",
            ["cost per click"]),
    "ctr": ("Click-through rate", "SUM(clicks) / NULLIF(SUM(impressions), 0)", False, "percent", "higher",
            ["click-through rate", "click through rate", "clickthrough rate"]),
    "cvr": ("Conversion rate", "SUM(conversions) / NULLIF(SUM(clicks), 0)", False, "percent", "higher",
            ["conversion rate", "conv rate", "cr"]),
    "roas": ("Return on ad spend", "SUM(revenue) / NULLIF(SUM(spend), 0)", False, "ratio", "higher",
             ["return on ad spend"]),
    "spend": ("Spend", "SUM(spend)", False, "currency", None, ["cost", "ad spend", "amount spent", "spent"]),
    "conversions": ("Conversions (sales)", "SUM(conversions)", False, "count", "higher",
                    ["conversion", "sales", "purchases", "orders", "conv", "results"]),
    "revenue": ("Revenue (sales value)", "SUM(revenue)", False, "currency", "higher",
                ["sales value", "purchase value", "conversion value", "income"]),
    "clicks": ("Clicks", "SUM(clicks)", False, "count", "higher", ["click"]),
    "impressions": ("Impressions", "SUM(impressions)", False, "count", None, ["impr"]),
}

# Breakdowns a chart can use, and the words people say for them.
DIMENSIONS = {
    "channel": ["channel", "platform", "network", "ad platform", "source", "media"],
    "campaign": ["campaign", "ad campaign"],
    "objective": ["objective", "goal", "campaign type", "funnel stage"],
    "hour": ["hour", "hourly"],
    "day": ["day", "daily", "date", "day by day"],
    "week": ["week", "weekly"],
    "total": ["total", "overall", "all", "none", "everything", "kpi"],
}
TIME_DIMS = ("hour", "day", "week")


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
    unit: Optional[str] = Field(default=None, pattern=r"^(currency|percent|count|ratio)$")
    better: Optional[str] = Field(default=None, pattern=r"^(higher|lower)$")
    synonyms: list[str] = Field(default_factory=list, max_length=12)
    scope: Optional[str] = Field(default=None, pattern=r"^call:CALL-\d{1,4}$")  # set: only that call's charts use it
    effective_from: Optional[str] = None

    @field_validator("expr")
    @classmethod
    def _safe_expr(cls, v):
        if not _EXPR_OK.match(v) or not set(re.findall(r"[A-Za-z_]+", v)) <= _EXPR_WORDS:
            raise ValueError("metric expressions may use only spend, impressions, clicks, conversions, "
                             "revenue, numbers, + - * / and SUM/NULLIF/AVG/COUNT/MIN/MAX/COALESCE")
        return v

    @field_validator("synonyms")
    @classmethod
    def _safe_synonyms(cls, v):
        out = []
        for s in v:
            s = str(s).strip()
            if not _TERM.match(s):
                raise ValueError(f"unsafe synonym {s!r}")
            out.append(s)
        return out


_JSON_LINE = re.compile(r"^JSON:\s*(\{.*\})\s*$", re.M)


def parse(texts: Iterable[str]) -> dict:
    """{'source': str|None, 'mappings': {connection: Mapping}, 'metrics': {id: Metric},
    'scoped_metrics': {"call:CALL-n": {id: Metric}}}; newest wins. Call-scoped metrics never
    enter 'metrics', so the Watcher and other calls cannot see them."""
    out: dict = {"source": None, "source_v": (-1, ""), "mappings": {}, "metrics": {}, "scoped_metrics": {}}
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
                    bucket = out["scoped_metrics"].setdefault(mt.scope, {}) if mt.scope else out["metrics"]
                    prev = bucket.get(mt.id)
                    if prev is None or key > (prev.version, prev.effective_from or ""):
                        bucket[mt.id] = mt
            except Exception:
                continue
    out.pop("source_v")
    return out


def default_metric_records() -> list[str]:
    recs = []
    for mid, (label, expr, und, unit, better, syn) in DEFAULT_METRICS.items():
        m = Metric(id=mid, label=label, expr=expr, undefined_breaches=und, unit=unit, better=better, synonyms=syn)
        recs.append(f"METRIC {mid} · v1 · {label}\nDefinition: {expr}\nUnit: {unit}"
                    + (f"\nAlso called: {', '.join(syn)}" if syn else "")
                    + ("\nWhen the denominator is zero but spend is positive, it counts as over any '>' threshold." if und else "")
                    + f"\nJSON: {m.model_dump_json(exclude_none=True)}")
    return recs


# ---- units, words and thresholds ------------------------------------------------------------

_RATIO = re.compile(r"^SUM\((\w+)\)/NULLIF\(SUM\((\w+)\),0\)(\*\d+(\.\d+)?)?$")
_SINGLE = re.compile(r"^SUM\((\w+)\)$")


def infer_unit(expr: str) -> str:
    """Unit of a metric from its expression: money/count is currency, count/count is percent,
    money/money is a ratio (ROAS), a plain SUM is currency or a count."""
    e = re.sub(r"\s+", "", expr)
    m = _RATIO.match(e)
    if m:
        num, den, mult = m.group(1), m.group(2), m.group(3)
        if num in _MONEY and den not in _MONEY:
            return "currency"
        if num in _MONEY or den in _MONEY or mult:
            return "ratio"
        return "percent"
    m = _SINGLE.match(e)
    if m:
        return "currency" if m.group(1) in _MONEY else "count"
    return "ratio"


def unit_of(m: Metric) -> str:
    return m.unit or infer_unit(m.expr)


def better_of(m: Metric) -> Optional[str]:
    return m.better or (DEFAULT_METRICS[m.id][4] if m.id in DEFAULT_METRICS else None)


def synonyms_of(m: Metric) -> list[str]:
    return list(m.synonyms) + (DEFAULT_METRICS[m.id][5] if m.id in DEFAULT_METRICS else [])


def short_name(m: Metric) -> str:
    """CVR, CPA, ROAS for short ids; the label otherwise."""
    if len(m.id) <= 4:
        return m.id.upper()
    return re.sub(r"\s*\(.*?\)", "", m.label or "").strip() or m.id.replace("_", " ").capitalize()


def measures_in(expr: str) -> set[str]:
    return set(re.findall(r"\b(" + "|".join(MEASURES) + r")\b", expr))


def _norm(s: str) -> str:
    words = re.sub(r"[^a-z0-9%]+", " ", str(s).lower()).split()
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words)


def resolve_metric(term: str, metrics: dict[str, Metric]) -> Optional[str]:
    """The metric id a word or phrase means, or None. Ids and labels win over synonyms. Never guesses."""
    t = _norm(term or "")
    if not t:
        return None
    for mid, m in metrics.items():
        if t in {_norm(mid), _norm(mid.replace("_", " ")), _norm(m.label or "")}:
            return mid
    for mid, m in metrics.items():
        if t in {_norm(s) for s in synonyms_of(m)}:
            return mid
    return None


def resolve_dimension(term: str) -> Optional[str]:
    t = re.sub(r"^(by|per|each|for each|across|over) ", "", _norm(term or ""))
    for dim, words in DIMENSIONS.items():
        if t in {_norm(w) for w in words}:
            return dim
    return None


def threshold_value(unit: str, number: float, said: Optional[str] = None) -> float:
    """A threshold as said ("2%", "$40", "3") in the metric's stored scale. Percent metrics are
    stored as fractions, so "CVR under 2%" is 0.02. A unit that doesn't fit raises ValueError."""
    said = (said or "number").lower()
    number = float(number)
    if said == "percent":
        if unit in ("percent", "ratio"):
            return number / 100
        raise ValueError(f"a percentage doesn't fit a {unit} metric")
    if said == "currency" and unit != "currency":
        raise ValueError(f"a money amount doesn't fit a {unit} metric")
    if unit == "percent" and number > 1:
        return number / 100  # "CTR under 2" on a rate means 2%
    return number


def fmt_value(unit: str, v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    v = float(v)
    if unit == "currency":
        return f"${v:,.2f}".replace(".00", "")
    if unit == "percent":
        return f"{v * 100:.1f}%".replace(".0%", "%")
    if unit == "ratio":
        return f"{v:.2f}x"
    return f"{v:,.0f}"


def render_mapping(mp: Mapping, how: str) -> str:
    meas = ", ".join(f"{k} = {v}" for k, v in mp.measures.items())
    return (f"TABLE MAPPING for connection {mp.connection} · v{mp.version} · {how}\n"
            f"Facts table {mp.table}: time column {mp.time}, campaign column {mp.entity}; measures: {meas}.\n"
            + (f"Campaigns table {mp.entity_table} (key {mp.entity_key}, name {mp.name_col}, status {mp.status_col}"
               f" = '{mp.active_value}' when running, channel {mp.channel_col}, objective {mp.objective_col}).\n"
               if mp.entity_table else "")
            + f"JSON: {mp.model_dump_json(exclude_none=True)}")


def render_metric(mt: Metric, words: str, said_by: str = "owner") -> str:
    scope = f"\nOnly for {mt.scope.split(':', 1)[1]} (not used by the Watcher or other calls)" if mt.scope else ""
    return (f"METRIC {mt.id} · v{mt.version} · {mt.label or mt.id}\nDefinition: {mt.expr}{scope}\n"
            f'Said by: {said_by} ("{words[:200]}")\nJSON: {mt.model_dump_json(exclude_none=True)}')


@dataclass(frozen=True)
class Clock:
    """Where "now" is for one query.

    Live (the default): the database's own clock, `date_trunc('hour', now())`.
    Replay (replay.py): `now` is a fixed hour in the data's own time, worked out in Python in
    UTC. Rows at or after it are hidden (they haven't "arrived" yet), and chart times move
    forward by `shift_hours` so the newest replayed hour reads as the last full hour.
    """
    now: Optional[datetime] = None
    shift_hours: int = 0

    @property
    def replay(self) -> bool:
        return self.now is not None

    def since(self, hours: int) -> str:
        """SQL for "now minus N hours", the start of a window."""
        if self.now is None:
            return f"date_trunc('hour', now()) - INTERVAL '{int(hours)} hours'"
        return at(self.now - timedelta(hours=int(hours)))

    def arrived(self, col: str) -> list[str]:
        """Conditions that keep a replay's not-yet-arrived rows out (none when live)."""
        return [f"{col} < {at(self.now)}"] if self.now is not None else []

    def shown(self, col: str) -> str:
        """A time column as charts show it."""
        return f"({col} + INTERVAL '{int(self.shift_hours)} hours')" if self.shift_hours else col


LIVE = Clock()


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


def compile_order(order, metric: Metric, mp: Mapping, dialect: str, clock: Clock = LIVE) -> str:
    """Deterministic SQL: rows for active campaigns that trip the order's rule in its window."""
    frm, active, dims = _dims(mp)
    value = _expr_sql(metric.expr, mp)
    where = [active, f"f.{mp.time} >= {clock.since(order.window_hours)}", *clock.arrived(f"f.{mp.time}")]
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
    return to_dialect(sql, dialect)


def facts_sql(mp: Mapping, window: int, dialect: str, clock: Clock = LIVE) -> str:
    """Per active campaign: window spend/clicks/conversions and clicks vs the prior 24 h."""
    frm, active, dims = _dims(mp)
    sp, cl, cv = (f"f.{mp.measures.get(k, k)}" for k in ("spend", "clicks", "conversions"))
    t = f"f.{mp.time}"
    w, base = clock.since(window), clock.since(window + 24)
    where = " AND ".join([active, f"{t} >= {base}", *clock.arrived(t)])
    sql = (f"SELECT {dims[0]}, {dims[2]},\n"
           f"  SUM(CASE WHEN {t} >= {w} THEN {sp} ELSE 0 END) AS spend,\n"
           f"  SUM(CASE WHEN {t} >= {w} THEN {cl} ELSE 0 END) AS clicks,\n"
           f"  SUM(CASE WHEN {t} >= {w} THEN {cv} ELSE 0 END) AS conv,\n"
           f"  SUM(CASE WHEN {t} < {w} AND {t} >= {base}"
           f" THEN {cl} ELSE 0 END) * {window} / 24.0 AS base_clicks\n"
           f"FROM {frm}\nWHERE {where}\nGROUP BY 1, 2")
    return to_dialect(sql, dialect)


# ---- built-in mapping for the SYNTHETIC demo, so views and the semantic path work there too ----
DEMO_MAPPING = Mapping(
    id="MAP-demo", connection="demo", table="campaign_hourly", time="hour_ts", entity="campaign_id",
    entity_table="campaigns", entity_key="campaign_id", name_col="name", status_col="status",
    channel_col="channel", objective_col="objective",
    measures={"spend": "spend", "impressions": "impressions", "clicks": "clicks",
              "conversions": "conversions", "revenue": "revenue"})


_FILTER_VALUE = re.compile(r"^[A-Za-z0-9_\- ]{1,64}$")


class Flag(BaseModel):
    """Highlight the rows where a metric crosses a threshold (checked in SQL, never by an LLM)."""
    metric: str = Field(pattern=_MID)
    op: Literal[">", ">=", "<", "<="]
    threshold: float


class Filters(BaseModel):
    channel: Optional[str] = None
    objective: Optional[str] = None
    campaign_id: Optional[str] = None

    @field_validator("channel", "objective", "campaign_id")
    @classmethod
    def _safe(cls, v):
        if v is not None and not _FILTER_VALUE.match(v):
            raise ValueError("unsafe filter value")
        return v


class View(BaseModel):
    """A chart the owner asked for by voice, text or on a call, kept in Cognee.

    v1 records had one `metric`; they parse as `metrics: [metric]`.
    """
    id: str = Field(pattern=r"^V-\d{1,4}$")
    kind: str = "view"
    version: int = 1
    title: str = Field(max_length=120)
    metrics: list[str] = Field(default_factory=list, max_length=4)
    metric: Optional[str] = Field(default=None, pattern=_MID)  # first metric, kept for v1 readers
    by: str = Field(default="channel", pattern=r"^(channel|campaign|objective|hour|day|week|total)$")
    window_hours: int = Field(ge=1, le=24 * 90)
    chart: str = Field(default="bar", pattern=r"^(bar|line|table|kpi)$")
    filters: Filters = Field(default_factory=Filters)
    flag: Optional[Flag] = None
    compare: Literal["none", "previous_period"] = "none"
    dashboard: Optional[str] = Field(default=None, pattern=r"^D-\d{1,4}$")
    status: Literal["active", "needs_definition", "retired"] = "active"
    missing: list[str] = Field(default_factory=list, max_length=6)  # words said that match no metric yet
    said_by: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9 .'\-]{1,60}$")  # who asked, on a call
    quote: Optional[str] = Field(default=None, max_length=300)  # their words
    effective_from: Optional[str] = None

    @model_validator(mode="after")
    def _check(self):
        if not self.metrics and self.metric:
            self.metrics = [self.metric]
        for m in self.metrics:
            if not re.match(_MID, m):
                raise ValueError(f"bad metric id {m!r}")
        self.metric = self.metrics[0] if self.metrics else None
        for t in self.missing:
            if not _TERM.match(t):
                raise ValueError(f"unsafe term {t!r}")
        if not self.metrics and not self.missing and self.status != "retired":
            raise ValueError("a chart needs at least one metric")
        return self


def parse_views(texts: Iterable[str], include_retired: bool = False) -> dict[str, View]:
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
    return out if include_retired else {k: v for k, v in out.items() if v.status in ("active", "needs_definition")}


def _span(hours: int) -> str:
    if hours % 24 == 0:
        d = hours // 24
        return f"{d} day{'s' if d != 1 else ''}"
    return f"{hours} hour{'s' if hours != 1 else ''}"


_OPWORD = {"<": "under", "<=": "at or under", ">": "over", ">=": "at or over"}


def describe_flag(f: Flag, metrics: Optional[dict] = None) -> str:
    m = (metrics or {}).get(f.metric)
    name, unit = (short_name(m), unit_of(m)) if m else (f.metric.upper(), "ratio")
    return f"{name} {_OPWORD[f.op]} {fmt_value(unit, f.threshold)}"


def describe_view(v: View, metrics: Optional[dict] = None) -> str:
    """Plain words: 'spend and conversions by channel over the last 30 days, flagging CVR under 2%'."""
    def spoken(n: str) -> str:
        return n if n.isupper() else n[:1].lower() + n[1:]

    names = [spoken(short_name(metrics[m])) if metrics and m in metrics else m for m in v.metrics]
    names += [f"'{t}'" for t in v.missing]
    what = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    by = "" if v.by == "total" else f" by {v.by}"
    out = f"{what}{by} over the last {_span(v.window_hours)}"
    filt = [f"{k.replace('_id', '')} {val}" for k, val in v.filters.model_dump(exclude_none=True).items()]
    if filt:
        out += f", only {', '.join(filt)}"
    if v.flag:
        out += f", flagging {describe_flag(v.flag, metrics)}"
    if v.compare == "previous_period":
        out += ", compared with the period before"
    return out


def render_view(v: View, words: str, metrics: Optional[dict] = None) -> str:
    state = "" if v.status == "active" else f"\nStatus: {v.status}" + (
        f" (no definition yet for: {', '.join(v.missing)})" if v.missing else "")
    return (f"VIEW {v.id} · v{v.version} · {v.title}\nShows {describe_view(v, metrics)} as a {v.chart} chart."
            f"{state}\nSaid by: {v.said_by or 'owner'} (\"{words[:200]}\")"
            + (f"\nOn dashboard {v.dashboard}" if v.dashboard else "")
            + f"\nJSON: {v.model_dump_json(exclude_none=True)}")


# ---- from what was said to a view ------------------------------------------------------------

def resolve_flag(flag: dict, view_metrics: list[str], metrics: dict[str, Metric]) -> tuple[Optional[Flag], str]:
    """Turn {"metric": word|None, "op", "threshold", "threshold_unit"} into a Flag.

    A named metric is used when its unit fits the threshold. Otherwise the metric is
    inferred from the unit ("2%" can only be a percent metric): a metric already on the
    chart first, then the one sharing the most measures with the chart's metrics
    (spend and conversions → CVR, not CTR). The note says what was assumed, or asks.
    """
    op = flag.get("op")
    if op not in _OPWORD or flag.get("threshold") is None:
        return None, "I didn't catch the flag's threshold, so nothing is flagged."
    number, said = float(flag["threshold"]), flag.get("threshold_unit")
    word = str(flag.get("metric") or "").strip()
    named = resolve_metric(word, metrics) if word else None

    def fits(mid: str) -> bool:
        try:
            threshold_value(unit_of(metrics[mid]), number, said)
            return True
        except ValueError:
            return False

    def make(mid: str, note: str = "") -> tuple[Flag, str]:
        return Flag(metric=mid, op=op, threshold=threshold_value(unit_of(metrics[mid]), number, said)), note

    if named and fits(named):
        return make(named)
    if word and not named:
        return None, f"I don't have a definition for '{word}', so nothing is flagged yet."
    said_unit = (said or "number").lower()
    want = {"percent": ("percent",), "currency": ("currency",)}.get(said_unit)
    if want is None:  # a bare number: it can only mean the chart's one metric
        if len(view_metrics) == 1 and fits(view_metrics[0]):
            return make(view_metrics[0])
        return None, "Which metric should the flag check? Say, for example, 'flag CPA over $40'."
    cands = [mid for mid in metrics if unit_of(metrics[mid]) in want]
    on_chart = [m for m in view_metrics if m in cands]
    if len(on_chart) == 1:
        return make(on_chart[0])
    pool = on_chart or cands
    shown = set().union(*(measures_in(metrics[m].expr) for m in view_metrics if m in metrics)) if view_metrics else set()
    scored = sorted(((len(measures_in(metrics[m].expr) & shown), m) for m in pool), reverse=True)
    if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        pick = scored[0][1]
        others = [short_name(metrics[m]) for _, m in scored[1:]]
        thr = fmt_value(unit_of(metrics[pick]), threshold_value(unit_of(metrics[pick]), number, said))
        note = f"I read that as {short_name(metrics[pick])} {_OPWORD[op]} {thr}"
        note += f"; say {' or '.join(others)} if you meant that instead." if others else "."
        return make(pick, note)
    names = " or ".join(short_name(metrics[m]) for m in pool) or "a metric"
    return None, f"Which metric should be flagged: {names}? Nothing is flagged yet."


def default_chart(by: str, n_metrics: int = 1) -> str:
    if by in TIME_DIMS:
        return "line"
    if by == "total":
        return "kpi"
    return "bar"


def _fit_chart(chart: Optional[str], by: str) -> str:
    if chart == "line" and by not in TIME_DIMS:
        return "bar"
    if chart == "kpi" and by != "total":
        return "table"
    if chart == "bar" and by == "total":
        return "kpi"
    return chart if chart in ("bar", "line", "table", "kpi") else default_chart(by)


def auto_title(metric_ids: list[str], missing: list[str], by: str, metrics: dict) -> str:
    names = [short_name(metrics[m]) if m in metrics else m for m in metric_ids] + missing
    title = " & ".join(names[:3]) or "Chart"
    title = title[:1].upper() + title[1:]
    return (title + ("" if by == "total" else f" by {by}"))[:120]


def build_view(spec: dict, metrics: dict[str, Metric], vid: str, version: int = 1,
               base: Optional[View] = None) -> tuple[Optional[View], list[str]]:
    """What was said (Intake's view spec) → a validated View, plus notes to read back.

    Refining (base given) keeps every field the spec leaves out. Returns (None, [reason])
    when nothing sensible can be saved.
    """
    notes: list[str] = []
    data = base.model_dump() if base else {"by": "channel", "window_hours": 24, "metrics": [], "missing": []}
    terms = spec.get("metrics")
    if terms is None and spec.get("metric"):
        terms = [spec["metric"]]
    adds, drops = list(spec.get("add_metrics") or []), list(spec.get("remove_metrics") or [])
    if (adds or drops) and not terms:  # "add CTR to it" keeps what the chart already shows
        gone = {resolve_metric(str(t), metrics) or str(t).strip().lower() for t in drops}
        terms = [t for t in [*data.get("metrics", []), *data.get("missing", [])]
                 if t not in gone and t.lower() not in gone] + adds
        if not terms:
            return None, ["That would leave the chart with no metric. Nothing was saved."]
    if terms:
        found, missing = [], []
        for term in [str(t).strip() for t in terms if str(t).strip()][:6]:
            mid = resolve_metric(term, metrics)
            if mid and mid not in found:
                found.append(mid)
            elif not mid:
                clean = re.sub(r"[^A-Za-z0-9 %'&/\-]", "", term)[:40].strip()
                if clean and clean not in missing:
                    missing.append(clean)
        data["metrics"], data["missing"] = found[:4], missing
        if len(found) > 4:
            notes.append("A chart shows at most 4 metrics; I kept the first 4.")
    if spec.get("by"):
        dim = resolve_dimension(str(spec["by"]))
        if not dim:
            return None, [f"I can break charts down by channel, campaign, objective, hour, day or week, or show "
                          f"a total; not '{str(spec['by'])[:40]}'. Nothing was saved."]
        data["by"] = dim
    if spec.get("window_hours"):
        data["window_hours"] = max(1, min(24 * 90, int(spec["window_hours"])))
    if spec.get("filters"):
        f = {k: str(v).strip().lower() if k == "channel" else str(v).strip()
             for k, v in dict(spec["filters"]).items() if v not in (None, "", "null") and k in Filters.model_fields}
        data["filters"] = {**(data.get("filters") or {}), **f}
    if "compare" in spec and spec["compare"] is not None:
        data["compare"] = "previous_period" if str(spec["compare"]).lower() in ("previous_period", "previous", "true",
                                                                                 "yes", "prior") else "none"
    if data.get("compare") == "previous_period" and data["by"] in TIME_DIMS:
        data["compare"] = "none"
        notes.append("A time chart already shows the trend, so there's no separate comparison.")
    if spec.get("flag"):
        fl, note = resolve_flag(dict(spec["flag"]), data["metrics"], metrics)
        data["flag"] = fl.model_dump() if fl else None
        if note:
            notes.append(note)
    if not data["metrics"] and not data["missing"]:
        return None, ["Which metric should the chart show? Nothing was saved."]
    data["chart"] = _fit_chart(spec.get("chart") or (data.get("chart") if base and not spec.get("by") else None),
                               data["by"])
    changed_shape = bool(terms) or bool(spec.get("by"))
    title = str(spec.get("title") or "").strip()[:120]
    data["title"] = title or (base.title if base and not changed_shape else
                              auto_title(data["metrics"], data["missing"], data["by"], metrics))
    data["status"] = "needs_definition" if data["missing"] else "active"
    data.update(id=vid, version=version, kind="view", metric=None)
    if data["missing"]:
        notes.append(f"I don't have a definition for {', '.join(repr(t) for t in data['missing'])} yet, so the chart "
                     "shows a placeholder. Define it from spend, impressions, clicks, conversions or revenue "
                     "(for example 'define X as ...') and it fills in.")
    try:
        return View.model_validate(data), notes
    except ValidationError as exc:
        return None, [f"I couldn't make that chart ({exc.errors()[0].get('msg', 'invalid')}). Nothing was saved."]


def _t(sql: str, dialect: str) -> str:
    return to_dialect(sql, dialect)


def overview_sql(mp: Mapping, metric: Metric, window: int, dialect: str, clock: Clock = LIVE) -> str:
    """Every campaign with its status, window totals and the metric value (for the campaigns table)."""
    frm, _active, dims = _dims(mp)
    status = f"e.{mp.status_col}" if (mp.entity_table and mp.status_col) else "'active'"
    meas = [f"SUM(f.{mp.measures[m]}) AS {m}" for m in MEASURES if m in mp.measures]
    where = " AND ".join([f"f.{mp.time} >= {clock.since(window)}", *clock.arrived(f"f.{mp.time}")])
    sql = (f"SELECT {', '.join(dims)}, {status} AS status, {', '.join(meas)}, "
           f"ROUND(CAST({_expr_sql(metric.expr, mp)} AS NUMERIC), 2) AS value\nFROM {frm}\n"
           f"WHERE {where}\n"
           f"GROUP BY 1, 2, 3, 4, 5\nORDER BY 1")
    return _t(sql, dialect)


def _label_sql(by: str, mp: Mapping, clock: Clock = LIVE) -> str:
    ent = "e" if mp.entity_table else "f"
    if by in TIME_DIMS:
        return f"date_trunc('{by}', {clock.shown('f.' + mp.time)})"
    return {"campaign": (f"e.{mp.name_col}" if mp.entity_table and mp.name_col else f"f.{mp.entity}"),
            "channel": (f"{ent}.{mp.channel_col}" if mp.channel_col else "'all'"),
            "objective": (f"e.{mp.objective_col}" if mp.entity_table and mp.objective_col else "'all'"),
            "total": "'Total'"}[by]


def _filters_sql(fl: Filters, mp: Mapping) -> list[str]:
    ent = "e" if mp.entity_table else "f"
    out = []
    if fl.channel:
        if not mp.channel_col:
            raise ValueError(f"{mp.connection} has no channel column mapped, so I can't filter by channel")
        out.append(f"LOWER({ent}.{mp.channel_col}) = '{fl.channel.lower()}'")
    if fl.objective:
        if not (mp.objective_col and mp.entity_table):
            raise ValueError(f"{mp.connection} has no objective column mapped")
        out.append(f"LOWER(e.{mp.objective_col}) = '{fl.objective.lower()}'")
    if fl.campaign_id:
        out.append(f"f.{mp.entity} = '{fl.campaign_id}'")
    return out


def view_sql(v: View, mp: Mapping, metrics: dict[str, Metric], dialect: str, clock: Clock = LIVE) -> str:
    """One read-only SELECT: a label column, one m_<id> column per metric, the flag metric's
    value and a 0/1 `flagged` computed in SQL, and p_<id> columns for the previous period."""
    ids = [m for m in v.metrics if m in metrics]
    if not ids:
        raise ValueError("none of this chart's metrics are defined yet")
    frm, _active, _ = _dims(mp)
    flag = v.flag if v.flag and v.flag.metric in metrics else None
    label = _label_sql(v.by, mp, clock)
    cols = [f"{_expr_sql(metrics[m].expr, mp)} AS m_{m}" for m in ids]
    if flag:
        cols.append(f"{_expr_sql(metrics[flag.metric].expr, mp)} AS flag_value")
    filt = _filters_sql(v.filters, mp)
    t, w = f"f.{mp.time}", int(v.window_hours)

    def period(start: int, end: int) -> str:
        where = [f"{t} >= {clock.since(start)}"]
        if end:
            where.append(f"{t} < {clock.since(end)}")
        else:
            where += clock.arrived(t)
        group = "" if v.by == "total" else "\nGROUP BY 1"
        # how far back the previous period's data reaches, and a marker that it has a row at all:
        # ClickHouse fills an unmatched LEFT JOIN with 0s rather than NULLs (join_use_nulls=0, which a
        # read-only session can't change), and a 0 would show as a fake -100%
        extra = f", MIN({t}) AS p_first, 1 AS p_hit" if end else ""
        return (f"SELECT {label} AS label, {', '.join(cols)}{extra}\nFROM {frm}\n"
                f"WHERE {' AND '.join(where + filt)}{group}")

    def rnd(expr: str, mid: str) -> str:
        return f"ROUND(CAST({expr} AS NUMERIC), {4 if unit_of(metrics[mid]) == 'percent' else 2})"

    compare = v.compare == "previous_period" and v.by not in TIME_DIMS
    out = ["cur.label"] + [f"{rnd('cur.m_' + m, m)} AS m_{m}" for m in ids]
    if flag:
        out += [f"{rnd('cur.flag_value', flag.metric)} AS flag_value",
                f"CASE WHEN cur.flag_value {flag.op} {float(flag.threshold)!r} THEN 1 ELSE 0 END AS flagged"]
    if compare:
        out += [f"CASE WHEN prev.p_hit = 1 THEN {rnd('prev.m_' + m, m)} END AS p_{m}" for m in ids]
        # 1 only when the previous period has data from (nearly) its start: a partial period
        # would turn "the 30 days before" into 5 days and show a fake +500%.
        tol = max(24, w // 10)
        out.append(f"CASE WHEN prev.p_hit = 1 AND prev.p_first <= {clock.since(2 * w - tol)} THEN 1 ELSE 0 END"
                   " AS p_full")
    order = "1" if v.by in TIME_DIMS else f"m_{ids[0]} DESC"
    sql = (f"WITH cur AS (\n{period(w, 0)}\n)" + (f", prev AS (\n{period(2 * w, w)}\n)" if compare else "")
           + f"\nSELECT {', '.join(out)}\nFROM cur" + (" LEFT JOIN prev ON prev.label = cur.label" if compare else "")
           + f"\nORDER BY {order}")
    return _t(sql, dialect)


def view_key(v: View) -> tuple:
    """What a chart shows, for spotting the same request said twice on a call."""
    return (tuple(v.metrics), tuple(t.lower() for t in v.missing), v.by, v.window_hours,
            tuple(sorted(v.filters.model_dump(exclude_none=True).items())),
            (v.flag.metric, v.flag.op, round(v.flag.threshold, 6)) if v.flag else None, v.compare)


def dashboard_of_call(call_id: str) -> str:
    """CALL-3 builds dashboard D-3."""
    return "D-" + call_id.split("-", 1)[1]


def call_of_dashboard(dashboard: Optional[str]) -> Optional[str]:
    return ("CALL-" + dashboard.split("-", 1)[1]) if dashboard else None
