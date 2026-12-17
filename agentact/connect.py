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
    every = sem.parse_views((i.text for i in items), include_retired=True)
    parsed["view_ids"] = list(every)  # new ids never reuse a removed chart's id
    parsed["views"] = {k: v for k, v in every.items() if v.status != "retired"}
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
    conns = {c["name"]: c for c in sources.describe_connections()}
    if name not in conns:
        return f"I don't have a connection called {name!r}. Available: {', '.join(conns)}."
    if conns[name]["missing"]:
        return (f"{name} isn't set up yet: add {', '.join(conns[name]['missing'])} to .env and restart. "
                f"Check it with: python -m agentact.cli doctor {name}")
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


def _latest_view(parsed: dict) -> sem.View | None:
    views = list(parsed["views"].values())
    return max(views, key=lambda v: (v.effective_from or "", int(v.id.split("-")[1]))) if views else None


async def define_view(spec: dict, words: str = "", view_id: str | None = None, refine: bool = False) -> str:
    """Add a chart (or change one: refine=True, the named view or else the newest) from what was said.

    Every word resolves through the semantic layer (semantic.build_view); unknown metric
    words become a placeholder, never a guess. The reply reads back what was understood and,
    when the chart has a flag, which rows are flagged right now.
    """
    name, parsed = await current()
    metrics = parsed["metrics"]
    base = None
    if refine:
        base = parsed["views"].get(str(view_id or "").upper()) if view_id else _latest_view(parsed)
        if not base:
            return f"There is no chart {view_id} to change." if view_id else "There is no chart to change yet."
    n = 1 + max([int(k.split("-")[1]) for k in parsed.get("view_ids") or parsed["views"]] or [0])
    v, notes = sem.build_view(dict(spec or {}), metrics, vid=base.id if base else f"V-{n}",
                              version=(base.version + 1) if base else 1, base=base)
    if v is None:
        return " ".join(notes)
    v.effective_from = _now()
    await _save(sem.render_view(v, words, metrics), v.id)
    reply = (f"{'Updated' if base else 'Added'} the chart '{v.title}' ({v.id}): "
             f"{sem.describe_view(v, metrics)}.")
    if notes:
        reply += " " + " ".join(notes)
    if v.flag and v.metrics:
        try:
            mp = parsed["mappings"].get(name)
            data = await _view_payload(v, parsed, name, mp, sources.get_source(name))
            hit = [r for r in data["rows"] if r.get("flagged")]
            unit, fname = sem.unit_of(metrics[v.flag.metric]), sem.short_name(metrics[v.flag.metric])
            if hit:
                reply += " Flagged now: " + ", ".join(
                    f"{r['label']} ({fname} {sem.fmt_value(unit, r.get('flag_value'))})" for r in hit[:5]) + "."
            elif data["rows"]:
                what = "row" if v.by in sem.TIME_DIMS or v.by == "total" else v.by
                reply += f" No {what} has {sem.describe_flag(v.flag, metrics)} right now."
        except Exception as exc:  # the chart is saved either way; the dashboard shows any error
            bus.emit("intake", "flag check skipped", str(exc)[:160])
    return reply


async def _view_payload(v: sem.View, parsed: dict, name: str, mp, src, clock: sem.Clock | None = None) -> dict:
    """A view with its rows, units and SQL. Placeholder terms are re-resolved, so a chart
    waiting for a definition fills in as soon as that metric exists. On a replayed
    connection the rows stop at the replay hour and time labels read as real time."""
    from . import replay

    metrics = parsed["metrics"]
    ids, missing = list(v.metrics), []
    for t in v.missing:
        mid = sem.resolve_metric(t, metrics)
        if mid and mid not in ids:
            ids.append(mid)
        elif not mid:
            missing.append(t)
    ids = [m for m in ids if m in metrics][:4]
    rows, err, sql = [], None, None
    if not mp:
        err = f"no table mapping for {name} yet"
    elif ids:
        try:
            clock = clock or await replay.clock(name, mp, src)
            sql = sem.view_sql(v.model_copy(update={"metrics": ids}), mp, metrics, src.dialect, clock)
            rows = await src.query(sql)
        except Exception as exc:
            err = str(exc)[:200]
    shown = ids + ([v.flag.metric] if v.flag and v.flag.metric in metrics and v.flag.metric not in ids else [])
    return {**v.model_dump(), "metrics": ids, "missing": missing,
            "status": "needs_definition" if missing else "active",
            "units": {m: sem.unit_of(metrics[m]) for m in shown},
            "names": {m: sem.short_name(metrics[m]) for m in shown},
            "better": {m: sem.better_of(metrics[m]) for m in shown},
            "flag_text": sem.describe_flag(v.flag, metrics) if v.flag and v.flag.metric in metrics else None,
            "rows": rows, "error": err, "connection": name, "sql": sql,
            "replayed": bool(clock and clock.replay)}


async def view_data() -> list[dict]:
    """Every saved view with its data, computed on the connection in use."""
    name, parsed = await current()
    mp = parsed["mappings"].get(name)
    if not parsed["views"]:
        return []
    from . import replay

    src = sources.get_source(name)
    clock = await replay.clock(name, mp, src) if mp else sem.LIVE
    return [await _view_payload(v, parsed, name, mp, src, clock)
            for v in sorted(parsed["views"].values(), key=lambda x: int(x.id.split("-")[1]))]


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
                        words: str = "", unit: str | None = None, synonyms: list[str] | None = None) -> str:
    _, parsed = await current()
    prev = parsed["metrics"].get(mid)
    same = prev is not None and prev.expr.replace(" ", "") == expr.replace(" ", "")
    unit = unit or (prev.unit if same else None) or sem.infer_unit(expr)
    syn = list(dict.fromkeys([*(prev.synonyms if prev else []), *[s.strip() for s in synonyms or [] if s.strip()]]))[:12]
    mt = sem.Metric(id=mid, expr=expr, label=label or (prev.label if prev else mid.replace("_", " ").capitalize()),
                    undefined_breaches=undefined_breaches, unit=unit, better=prev.better if prev else None,
                    synonyms=syn, version=(prev.version + 1) if prev else 1, effective_from=_now())
    await _save(sem.render_metric(mt, words), f"METRIC {mid}")
    reply = f"Defined {sem.short_name(mt)} as {expr} ({unit}). Orders and charts on {mid} use this definition from now on."
    filled = [v for v in parsed["views"].values()
              if any(sem.resolve_metric(t, {mid: mt}) for t in v.missing)]
    if filled:
        reply += f" The chart{'s' if len(filled) > 1 else ''} {', '.join(repr(v.title) for v in filled)} can show it now."
    return reply
