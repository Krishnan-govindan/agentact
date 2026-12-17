"""Connect, map and define, by voice or UI. Everything it learns goes into Cognee (`semantics`).

- use_connection: pick a connection from config/connections.yaml (never define one);
  if there is no mapping for it yet, read its schema and let the LLM propose one.
- map_column: correct the mapping ("conversions are the purchases column").
- define_metric: add or change a metric in business terms ("CPM is spend per
  thousand impressions").
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from . import bus, memory, semantic as sem, sources
from .llm import LLMError, chat_json

ROLES = {"time": "time", "campaign": "entity", "channel": "channel_col", "objective": "objective_col",
         "status": "status_col", "name": "name_col"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


async def current() -> tuple[str, dict]:
    """(connection in use, parsed semantics) recalled from Cognee at runtime."""
    items = await memory.recall_items("connection in use, table mappings and metric definitions",
                                      ["semantics"], top_k=80)
    parsed = sem.parse(i.text for i in items)
    metrics = sem.parse(sem.default_metric_records())["metrics"]
    metrics.update(parsed["metrics"])
    parsed["metrics"] = metrics
    parsed["mappings"].setdefault("demo", sem.DEMO_MAPPING)
    parsed["views"] = sem.parse_views(i.text for i in items)
    return parsed["source"] or "demo", parsed


async def _save(record: str, rec_id: str) -> None:
    await memory.remember_text(record, "semantics", self_improvement=False)
    bus.emit("intake", "saved to memory", f"{rec_id} -> semantics", dataset="semantics", record=record)


async def propose_mapping(name: str) -> sem.Mapping:
    src = sources.get_source(name)
    schema = await src.schema()
    text = "\n".join(f"{t['table']}: " + ", ".join(f"{c['name']} ({c.get('type', '')})" for c in t["columns"])
                     for t in schema)[:6000]
    out = chat_json(
        "You map an ads database to AgentAct's business terms. Given tables and columns, pick the facts "
        "table (one row per campaign per time period) and, if present, the campaigns table. Reply JSON: "
        '{"table": "schema.table", "time": "col", "entity": "campaign id col in facts", '
        '"entity_table": "schema.table or null", "entity_key": "col or null", "name_col": "col or null", '
        '"status_col": "col or null", "active_value": "value meaning running, e.g. active", '
        '"channel_col": "col or null", "objective_col": "col or null", '
        '"measures": {"spend": "col", "impressions": "col", "clicks": "col", "conversions": "col", "revenue": "col"}} '
        "Use only columns that exist; leave out measures you cannot find.",
        f"Connection {name}. Schema:\n{text}")
    out = {k: v for k, v in out.items() if v not in (None, "", "null")}
    out["measures"] = {k: v for k, v in (out.get("measures") or {}).items() if k in sem.MEASURES and v}
    return sem.Mapping(id=f"MAP-{name}", connection=name, effective_from=_now(), **out)


async def use_connection(name: str, words: str = "") -> str:
    names = [c["name"] for c in sources.describe_connections()]
    if name not in names:
        return f"I don't have a connection called {name!r}. Available: {', '.join(names)}."
    _, parsed = await current()
    rec = {"kind": "source_choice", "id": "SRC", "version": 1, "connection": name, "effective_from": _now()}
    await _save(f"SOURCE IN USE: connection {name} (said: \"{words[:200]}\")\nJSON: {json.dumps(rec)}", "SRC")
    if name == "demo":
        return "Switched to the built-in synthetic demo data."
    if name in parsed["mappings"]:
        mp = parsed["mappings"][name]
        return (f"Switched to {name}. I already know its layout: facts in {mp.table}, "
                f"measures {', '.join(mp.measures)}.")
    bus.emit("intake", "reading schema", f"{name}: discovering tables and proposing a mapping")
    try:
        mp = await propose_mapping(name)
    except (LLMError, sources.SourceError, ValueError) as exc:
        return f"Switched to {name}, but I couldn't map its tables yet ({str(exc)[:160]})."
    await _save(sem.render_mapping(mp, "proposed from the schema"), mp.id)
    meas = ", ".join(f"{k} = {v}" for k, v in mp.measures.items())
    return (f"Connected to {name}. I read the schema: facts are in {mp.table} by {mp.time}, campaigns by "
            f"{mp.entity}; {meas}. Say a correction like 'conversions are the purchases column' if any is wrong.")


async def map_column(role: str, column: str, words: str = "") -> str:
    name, parsed = await current()
    mp = parsed["mappings"].get(name)
    if not mp:
        return f"There is no mapping for {name} yet; say 'use {name}' first."
    data = mp.model_dump()
    if role in sem.MEASURES:
        data["measures"] = {**data["measures"], role: column}
    elif role in ROLES:
        data[ROLES[role]] = column
    else:
        return f"I can map {', '.join(sem.MEASURES + list(ROLES))}; not {role!r}."
    data.update(version=mp.version + 1, effective_from=_now())
    new = sem.Mapping.model_validate(data)
    await _save(sem.render_mapping(new, f"corrected by the owner: {role} = {column}"), new.id)
    return f"Got it: on {name}, {role} is now {column}. The next check uses it."


async def define_view(title: str, metric: str, by: str, window_hours: int, chart: str, words: str = "") -> str:
    _, parsed = await current()
    if metric not in parsed["metrics"]:
        return f"I don't know the metric {metric!r} yet; define it first (e.g. 'define {metric} as ...')."
    n = 1 + max([int(k.split("-")[1]) for k in parsed["views"]] or [0])
    v = sem.View(id=f"V-{n}", title=title or f"{metric.upper()} by {by}", metric=metric, by=by,
                 window_hours=window_hours, chart=chart if chart in ("bar", "line") else ("line" if by in ("hour", "day") else "bar"),
                 effective_from=_now())
    await _save(sem.render_view(v, words), v.id)
    return f"Added the chart '{v.title}' ({metric} by {by}, last {window_hours} h). It's on your dashboard now."


async def view_data() -> list[dict]:
    """Every saved view with its data, computed on the connection in use."""
    name, parsed = await current()
    mp = parsed["mappings"].get(name)
    out = []
    if not mp or not parsed["views"]:
        return out
    src = sources.get_source(name)
    for v in sorted(parsed["views"].values(), key=lambda x: int(x.id.split("-")[1])):
        metric = parsed["metrics"].get(v.metric)
        try:
            rows = await src.query(sem.view_sql(v, mp, metric, src.dialect)) if metric else []
            err = None if metric else f"metric {v.metric} is not defined"
        except Exception as exc:
            rows, err = [], str(exc)[:200]
        out.append({**v.model_dump(), "rows": rows, "error": err, "connection": name})
    return out


async def remove_view(view_id: str) -> str:
    _, parsed = await current()
    v = parsed["views"].get(view_id)
    if not v:
        return f"There is no chart {view_id}."
    gone = v.model_copy(update={"version": v.version + 1, "status": "retired", "effective_from": _now()})
    await _save(sem.render_view(gone, "removed from the dashboard"), v.id)
    return f"Removed the chart '{v.title}'."


async def table_columns() -> dict:
    """Columns of the mapped facts table (and campaigns table) on the connection in use, for the editor."""
    name, parsed = await current()
    mp = parsed["mappings"].get(name)
    src = sources.get_source(name)
    schema = await src.schema()
    by = {t["table"]: [c["name"] for c in t["columns"]] for t in schema}

    def cols(table):
        if not table:
            return []
        return by.get(table) or by.get(table.split(".")[-1]) or next(
            (v for k, v in by.items() if k.endswith("." + table)), [])

    return {"connection": name, "facts": cols(mp.table if mp else None),
            "campaigns": cols(mp.entity_table if mp else None), "mapping": mp.model_dump() if mp else None}


async def define_metric(mid: str, expr: str, label: str = "", undefined_breaches: bool = False,
                        words: str = "") -> str:
    _, parsed = await current()
    prev = parsed["metrics"].get(mid)
    mt = sem.Metric(id=mid, expr=expr, label=label or (prev.label if prev else mid.upper()),
                    undefined_breaches=undefined_breaches, version=(prev.version + 1) if prev else 1,
                    effective_from=_now())
    await _save(sem.render_metric(mt, words), f"METRIC {mid}")
    return f"Defined {mid.upper()} as {expr}. Orders on {mid} use this definition from now on."
