"""Connect, map and define, by voice or UI. Everything it learns goes into Cognee (`semantics`).

- use_connection: pick a connection from config/connections.yaml (never define one);
  if there is no mapping for it yet, read its schema and let the LLM propose one.
- map_column: correct the mapping ("conversions are the purchases column").
- define_metric: add or change a metric in business terms ("CPM is spend per
  thousand impressions").
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

from . import bus, memory, semantic as sem, sources
from .llm import LLMError, chat_json

ROLES = {"time": "time", "campaign": "entity", "channel": "channel_col", "objective": "objective_col",
         "status": "status_col", "name": "name_col"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# Semantics are read for every chart, check and tick. Recalling them from Cognee takes about
# 0.5 s and writing one record about 7 s, too slow for a live call. So this process keeps the
# records it recalled plus every record it has written since (one process owns ./.cognee, and
# every semantics write goes through _save), and recalls again after CACHE_TTL or invalidate().
# Records still always go to Cognee: in line, or for call records in the background, one at a
# time, so a chart shows on the call as soon as it is understood.
CACHE_TTL = 300.0
RETRY_DELAY = 2.0  # seconds before the one retry of a background write
_CACHE: dict = {"texts": None, "at": 0.0}
_LOCAL: list[dict] = []  # {"text", "id", "written": monotonic time the write finished, or None}
_REFRESH = asyncio.Lock()
_WRITER: dict = {"queue": None, "task": None, "loop": None}


def invalidate() -> None:
    """Recall semantics from Cognee again on the next read (after load-memory reloads them)."""
    _CACHE.update(texts=None, at=0.0)


async def _texts() -> list[str]:
    if _CACHE["texts"] is None or time.monotonic() - _CACHE["at"] > CACHE_TTL:
        async with _REFRESH:
            if _CACHE["texts"] is None or time.monotonic() - _CACHE["at"] > CACHE_TTL:
                started = time.monotonic()
                items = await memory.recall_items("connection in use, table mappings and metric definitions",
                                                  ["semantics"], top_k=200)
                texts = [i.text for i in items]
                # Never keep an empty answer: a fresh install or a failed recall is asked again next time.
                _CACHE.update(texts=texts or None, at=time.monotonic())
                # Records written before this recall started are in its answer now.
                _LOCAL[:] = [r for r in _LOCAL if not r["written"] or r["written"] >= started]
                return texts + [r["text"] for r in _LOCAL]
    return _CACHE["texts"] + [r["text"] for r in _LOCAL]


def pending_writes() -> int:
    return sum(1 for r in _LOCAL if r["written"] is None)


async def current() -> tuple[str, dict]:
    """(connection in use, parsed semantics): recalled from Cognee at runtime, kept in this
    process between recalls, plus this process's own writes (see _texts)."""
    texts = await _texts()
    parsed = sem.parse(texts)
    metrics = sem.parse(sem.default_metric_records())["metrics"]
    metrics.update(parsed["metrics"])
    parsed["mappings"].setdefault("demo", sem.DEMO_MAPPING)
    mp = parsed["mappings"].get(parsed["source"] or "demo")
    parsed["mapping_in_use"] = mp
    parsed["metrics_all"] = metrics  # every definition, whatever data it fits (for versions)
    parsed["metrics"] = sem.metrics_on(metrics, mp)  # what the connection in use can compute
    every = sem.parse_views(texts, include_retired=True)
    parsed["view_ids"] = list(every)  # new ids never reuse a removed chart's id
    parsed["views"] = {k: v for k, v in every.items() if v.status != "retired"}
    return parsed["source"] or "demo", parsed


async def _save(record: str, rec_id: str, quiet: bool = False, background: bool = False) -> None:
    """Write one semantics record to Cognee. Readers see it at once (it joins the kept records).
    quiet: keep the record text off the timeline (call records hold what people said).
    background: queue the Cognee write instead of waiting about 7 s for it (call records)."""
    entry = {"text": record, "id": rec_id, "written": None}
    _LOCAL.append(entry)
    if background:
        _queue().put_nowait((entry, quiet))
        return
    try:
        await _write(entry, quiet)
    except Exception:
        _LOCAL.remove(entry)
        raise


async def _write(entry: dict, quiet: bool) -> None:
    await memory.remember_text(entry["text"], "semantics", self_improvement=False)
    entry["written"] = time.monotonic()
    bus.emit("intake", "saved to memory", f"{entry['id']} -> semantics", dataset="semantics",
             **({} if quiet else {"record": entry["text"]}))


def _queue() -> asyncio.Queue:
    loop = asyncio.get_running_loop()
    if _WRITER["loop"] is not loop:
        _WRITER.update(queue=asyncio.Queue(), loop=loop, task=None)
    if _WRITER["task"] is None or _WRITER["task"].done():
        _WRITER["task"] = loop.create_task(_writer(_WRITER["queue"]))
    return _WRITER["queue"]


async def _writer(q: asyncio.Queue) -> None:
    """Background Cognee writes, one at a time, in order; one retry, then the timeline says so."""
    while True:
        entry, quiet = await q.get()
        try:
            for attempt in (1, 2):
                try:
                    await _write(entry, quiet)
                    break
                except Exception as exc:
                    if attempt == 2:
                        if entry in _LOCAL:
                            _LOCAL.remove(entry)
                        bus.emit("intake", "memory write FAILED",
                                 f"{entry['id']} was not saved to Cognee ({str(exc)[:160]}); say it again")
                    else:
                        await asyncio.sleep(RETRY_DELAY)
        finally:
            q.task_done()


async def flush(timeout: float = 60.0) -> int:
    """Wait for queued background writes (at shutdown). Returns how many were still pending."""
    q = _WRITER["queue"]
    if q is not None and _WRITER["loop"] is asyncio.get_running_loop():
        try:
            await asyncio.wait_for(q.join(), timeout)
        except asyncio.TimeoutError:
            pass
    return pending_writes()


def metrics_for(parsed: dict, dashboard: str | None = None) -> dict:
    """Every metric a chart may use: the global ones, plus its call's own (call-scoped) ones."""
    call = sem.call_of_dashboard(dashboard)
    own = parsed.get("scoped_metrics", {}).get(f"call:{call}", {}) if call else {}
    mp = parsed.get("mapping_in_use") or parsed["mappings"].get(parsed.get("source") or "demo")
    return {**parsed["metrics"], **{k: m for k, m in own.items() if sem.applicable(m, mp)}}


_VIEW_LOCK = asyncio.Lock()  # one chart at a time, so ids never collide (owner and a call at once)


MAPPING_PROMPT = (
    "You map a database to AgentAct's business terms. It may hold ad data or any other business data "
    "(sales, orders, trips, property prices...). From the tables and columns, pick the facts table: one row "
    "per event, or per thing per time period, with a time column. Reply JSON: "
    '{"table": "schema.table", "time": "col", "entity": "col", "entity_noun": "singular word for what entity '
    'holds, e.g. campaign, product, neighborhood, store", '
    '"entity_table": "schema.table or null", "entity_key": "col or null", "name_col": "col or null", '
    '"status_col": "col or null", "active_value": "value meaning active/running, or null", '
    '"channel_col": "col or null", "objective_col": "col or null", '
    '"measures": {"name": "col"}, "units": {"name": "currency|count|number"}, "dimensions": {"name": "col"}} '
    "entity: the column things are grouped and watched by (a campaign id, a product, a neighborhood). "
    "measures: numeric columns worth adding up, named in short lower case business words (fare, tips, "
    "price, quantity); use \"*\" as the column for a count of rows, named after what a row is (trips, "
    "sales, orders). For ad data use exactly spend, impressions, clicks, conversions, revenue. units: "
    "currency for money, count for whole counts, number otherwise. dimensions: up to 8 categorical "
    "columns worth breaking charts down by, named in short lower case words (borough, payment_type, "
    "category); a column on entity_table is written e.col. Use only columns that exist.")


def _known_columns(schema: list[dict]) -> dict[str, dict[str, str]]:
    """table -> {column: type}, under its full name and its last part."""
    out: dict[str, dict[str, str]] = {}
    for t in schema:
        cols = {c["name"]: str(c.get("type") or "") for c in t["columns"]}
        out[t["table"]] = cols
        out.setdefault(t["table"].split(".")[-1], cols)
    return out


def _is_date_type(t: str) -> bool:
    """DATE, Date, Date32 (not DATETIME, DateTime, datetime2 or TIMESTAMP)."""
    t = t.lower().replace("nullable(", "").strip("() ")
    return t.startswith("date") and not t.startswith(("datetime", "datetimeoffset"))


def checked_mapping(name: str, out: dict, schema: list[dict], how: str = "") -> tuple[sem.Mapping, list[str]]:
    """A proposed mapping, kept to the columns that really exist (an LLM can invent one).
    Returns the mapping and notes on what was left out."""
    tables, notes = _known_columns(schema), []
    out = {k: v for k, v in dict(out).items() if v not in (None, "", "null")}
    facts = tables.get(out.get("table", ""))
    if facts is None:
        raise ValueError(f"the proposed facts table {out.get('table')!r} isn't in {name}'s schema")
    ent = tables.get(out.get("entity_table", "")) if out.get("entity_table") else None
    if out.get("entity_table") and ent is None:
        notes.append(f"left out the table {out['entity_table']} (not found)")
        for k in ("entity_table", "entity_key", "name_col", "status_col", "objective_col"):
            out.pop(k, None)
    for k in ("time", "entity"):
        if out.get(k) not in facts:
            raise ValueError(f"the proposed {k} column {out.get(k)!r} isn't in {out['table']}")
    for k in ("entity_key", "name_col", "status_col", "objective_col"):
        if out.get(k) and (ent is None or out[k] not in ent):
            notes.append(f"left out {k} {out.pop(k)!r} (not a column)")
    if out.get("channel_col") and out["channel_col"] not in (ent or {}) and out["channel_col"] not in facts:
        notes.append(f"left out channel {out.pop('channel_col')!r} (not a column)")
    meas = {}
    for k, col in dict(out.get("measures") or {}).items():
        k = str(k).strip().lower().replace(" ", "_")
        if col == "*" or col in facts:
            meas[k] = col
        else:
            notes.append(f"left out the measure {k} ({col!r} is not a column)")
    dims = {}
    for k, col in dict(out.get("dimensions") or {}).items():
        k, col = str(k).strip().lower().replace(" ", "_"), str(col)
        here = ent if col.startswith("e.") else facts
        if here is not None and col.split(".")[-1] in here and k not in sem.TIME_DIMS:
            dims[k] = col
        else:
            notes.append(f"left out the breakdown {k} ({col!r} is not a column)")
    out["measures"], out["dimensions"] = meas, dict(list(dims.items())[:8])
    out["units"] = {k: u for k, u in dict(out.get("units") or {}).items() if k in meas and u in sem.MEASURE_UNITS}
    out["time_is_date"] = _is_date_type(facts.get(out["time"], ""))
    if not out.get("entity_noun"):
        out["entity_noun"] = "campaign"
    out["entity_noun"] = str(out["entity_noun"]).strip().lower()[:30]
    out.pop("id", None), out.pop("connection", None), out.pop("version", None)
    return sem.Mapping(id=f"MAP-{name}", connection=name, effective_from=_now(), **out), notes


async def propose_mapping(name: str) -> tuple[sem.Mapping, str]:
    """(mapping, how it was found): the connection's preset mapping, the one a dataset loaded by
    `cli load-public` carries, or else the LLM's proposal from the schema."""
    src = sources.get_source(name)
    schema = await src.schema()
    preset = (sources.load_connections().get(name) or {}).get("mapping")
    if isinstance(preset, dict):
        mp, notes = checked_mapping(name, preset, schema)
        return mp, "the connection's preset mapping" + (f" ({'; '.join(notes)})" if notes else "")
    for t in schema:
        if t["table"].split(".")[-1] == "dataset_info":
            found = await _dataset_mapping(src, t["table"])
            if found:
                mp, notes = checked_mapping(name, found, schema)
                return mp, "the mapping that came with the dataset" + (f" ({'; '.join(notes)})" if notes else "")
    text = "\n".join(f"{t['table']}: " + ", ".join(f"{c['name']} ({c.get('type', '')})" for c in t["columns"])
                     for t in schema)[:6000]
    out = chat_json(MAPPING_PROMPT, f"Connection {name}. Schema:\n{text}")
    mp, notes = checked_mapping(name, out, schema)
    return mp, "proposed from the schema" + (f" ({'; '.join(notes)})" if notes else "")


async def _dataset_mapping(src, info_table: str) -> dict | None:
    """The mapping `cli load-public` stores in dataset_info ({schema} becomes this database's schema)."""
    from .sql_dialects import transpile

    try:
        rows = await src.query(transpile(f"SELECT * FROM {info_table}", src.dialect))
    except Exception:
        return None
    for r in rows:
        r = {str(k).lower(): v for k, v in r.items()}
        if r.get("key") == "mapping" and r.get("value"):
            try:
                raw = json.loads(str(r["value"]))
            except ValueError:
                return None
            prefix = info_table.rsplit(".", 1)[0] + "." if "." in info_table else ""
            for k in ("table", "entity_table"):
                if raw.get(k):
                    raw[k] = prefix + raw[k]
            return raw
    return None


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
        mp, how = await propose_mapping(name)
    except (LLMError, sources.SourceError, ValueError) as exc:
        return f"Switched to {name}, but I couldn't map its tables yet ({str(exc)[:160]})."
    await _save(sem.render_mapping(mp, how), mp.id)
    return (f"Connected to {name} ({how}). " + describe_mapping(mp)
            + f" Say a correction like '{'conversions are the purchases column' if sem.is_ads(mp) else 'fare is the total_amount column'}'"
            " if any is wrong.")


def describe_mapping(mp: sem.Mapping) -> str:
    noun = mp.entity_noun
    meas = ", ".join(f"{k} = {'one per row' if v == '*' else v}" for k, v in mp.measures.items())
    dims = ", ".join(sem.words_of(d) for d in sem.dim_cols(mp))
    return (f"Facts are in {mp.table} by {mp.time}; each {noun} is {mp.entity}. Measures: {meas or 'none'}."
            + (f" Breakdowns: {dims}." if dims else ""))


async def map_column(role: str, column: str, words: str = "") -> str:
    """Map one thing to a column: a role (time, campaign, status, name, channel, objective), a
    measure (any name; "*" counts rows) or a breakdown. "measure:x" / "dimension:x" say which
    for a new name; a name already in the mapping keeps its kind; the ad measures are measures."""
    name, parsed = await current()
    mp = parsed["mappings"].get(name)
    if not mp:
        return f"There is no mapping for {name} yet; say 'use {name}' first."
    data = mp.model_dump()
    role = str(role).strip().lower()
    kind, _, rid = role.partition(":") if ":" in role else ("", "", role)
    rid = rid.strip().replace(" ", "_")
    try:  # the column must exist (a measure may also be "*": one per row)
        tables = _known_columns(await sources.get_source(name).schema())
    except Exception:
        tables = {}
    here = tables.get(mp.entity_table or "") if column.startswith("e.") else tables.get(mp.table)
    if tables and column != "*" and (here is None or column.split(".")[-1] not in here):
        where = mp.entity_table if column.startswith("e.") else mp.table
        return f"There is no column {column!r} in {where}, so nothing changed."
    if not kind and rid in ROLES:
        data[ROLES[rid]] = column
    elif kind == "measure" or (not kind and (rid in mp.measures or rid in sem.MEASURES)):
        data["measures"] = {**data["measures"], rid: column}
        data["dimensions"] = {k: v for k, v in data["dimensions"].items() if k != rid}
    elif kind == "dimension" or (not kind and rid in mp.dimensions):
        data["dimensions"] = {**data["dimensions"], rid: column}
        data["measures"] = {k: v for k, v in data["measures"].items() if k != rid}
    else:
        return (f"Is {rid!r} a measure (something to add up) or a breakdown (something to group by)? "
                f"Say 'measure {rid} is {column}' or 'breakdown {rid} is {column}'.")
    data.update(version=mp.version + 1, effective_from=_now())
    new = sem.Mapping.model_validate(data)
    await _save(sem.render_mapping(new, f"corrected by the owner: {role} = {column}"), new.id)
    return f"Got it: on {name}, {role} is now {column}. The next check uses it."


def _latest_view(parsed: dict, dashboard: str | None = None) -> sem.View | None:
    views = [v for v in parsed["views"].values() if v.dashboard == dashboard]
    return max(views, key=lambda v: (v.effective_from or "", int(v.id.split("-")[1]))) if views else None


async def define_view(spec: dict, words: str = "", view_id: str | None = None, refine: bool = False,
                      dashboard: str | None = None, said_by: str | None = None, quote: str | None = None,
                      result: dict | None = None) -> str:
    """Add a chart (or change one: refine=True, the named view or else the newest) from what was said.

    Every word resolves through the semantic layer (semantic.build_view); unknown metric
    words become a placeholder, never a guess. The reply reads back what was understood and,
    when the chart has a flag, which rows are flagged right now. On a call (dashboard D-n),
    the chart records who asked and their words, refines the call's newest chart, and the
    same request said twice is not added twice. `result`, if given, gets the view id and outcome.
    """
    async with _VIEW_LOCK:
        return await _define_view(spec, words, view_id, refine, dashboard, said_by, quote,
                                  result if result is not None else {})


async def _define_view(spec, words, view_id, refine, dashboard, said_by, quote, result) -> str:
    name, parsed = await current()
    metrics = metrics_for(parsed, dashboard)
    base = None
    if refine:
        base = parsed["views"].get(str(view_id or "").upper()) if view_id else _latest_view(parsed, dashboard)
        if base and base.dashboard != dashboard:
            base = None  # a call changes only its own charts; the owner's main dashboard only its own
        if not base:
            result["outcome"] = "no_chart"
            return f"There is no chart {view_id} to change here." if view_id else "There is no chart to change yet."
    n = 1 + max([int(k.split("-")[1]) for k in parsed.get("view_ids") or parsed["views"]] or [0])
    mp = parsed["mappings"].get(name)
    noun = mp.entity_noun if mp else "campaign"
    v, notes = sem.build_view(dict(spec or {}), metrics, vid=base.id if base else f"V-{n}",
                              version=(base.version + 1) if base else 1, base=base, mp=mp)
    if v is None:
        result["outcome"] = "refused"
        return " ".join(notes)
    if dashboard and not base:
        same = [o for o in parsed["views"].values() if o.dashboard == dashboard and sem.view_key(o) == sem.view_key(v)]
        if same:
            result.update(outcome="duplicate", view_id=same[0].id)
            return f"That chart is already on the dashboard as {same[0].id} ('{same[0].title}')."
    v.dashboard = dashboard or (base.dashboard if base else None)
    if said_by:
        v.said_by, v.quote = said_by[:60], (quote or words)[:300]
    v.effective_from = _now()
    await _save(sem.render_view(v, words, metrics, noun), v.id, quiet=bool(v.dashboard), background=bool(v.dashboard))
    result.update(outcome="updated" if base else "added", view_id=v.id)
    reply = (f"{'Updated' if base else 'Added'} the chart '{v.title}' ({v.id}): "
             f"{sem.describe_view(v, metrics, noun)}.")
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

    metrics = metrics_for(parsed, v.dashboard)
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


async def view_data(dashboard: str | None = None) -> list[dict]:
    """The saved views of one dashboard (None: the owner's main one) with their data,
    computed on the connection in use."""
    name, parsed = await current()
    mp = parsed["mappings"].get(name)
    views = [v for v in parsed["views"].values() if v.dashboard == dashboard]
    if not views:
        return []
    from . import replay

    src = sources.get_source(name)
    clock = await replay.clock(name, mp, src) if mp else sem.LIVE
    return [await _view_payload(v, parsed, name, mp, src, clock)
            for v in sorted(views, key=lambda x: int(x.id.split("-")[1]))]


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
                        words: str = "", unit: str | None = None, synonyms: list[str] | None = None,
                        scope: str | None = None, said_by: str = "owner") -> str:
    """Add or change a metric. scope "call:CALL-n": only that call's charts use it (an analyst on
    a call); the Watcher, standing orders and other calls keep the global definition."""
    name, parsed = await current()
    mp = parsed.get("mapping_in_use") or parsed["mappings"].get(name)
    expr = sem.safe_expr(expr)
    unmapped = sem.measures_in(expr) - set(sem.measure_cols(mp)) if mp else set()
    if unmapped:
        raise ValueError(f"{', '.join(sorted(unmapped))} {'is' if len(unmapped) == 1 else 'are'} not a measure on "
                         f"{name}; its measures are {', '.join(sem.measure_cols(mp))}")
    prev = (parsed.get("scoped_metrics", {}).get(scope, {}) if scope else
            parsed.get("metrics_all", parsed["metrics"])).get(mid)
    same = prev is not None and prev.expr.replace(" ", "") == expr.replace(" ", "")
    unit = unit or (prev.unit if same else None) or sem.infer_unit(expr, mp.units if mp else None)
    syn = list(dict.fromkeys([*(prev.synonyms if prev else []), *[s.strip() for s in synonyms or [] if s.strip()]]))[:12]
    mt = sem.Metric(id=mid, expr=expr, label=label or (prev.label if prev else mid.replace("_", " ").capitalize()),
                    undefined_breaches=undefined_breaches, unit=unit, better=prev.better if prev else None,
                    synonyms=syn, scope=scope, version=(prev.version + 1) if prev else 1, effective_from=_now())
    await _save(sem.render_metric(mt, words, said_by), f"METRIC {mid}", quiet=bool(scope), background=bool(scope))
    if scope:
        reply = (f"Defined {sem.short_name(mt)} as {expr} ({unit}) for {scope.split(':', 1)[1]} only. "
                 "The owner's standing orders and other calls keep the global definition.")
    else:
        reply = f"Defined {sem.short_name(mt)} as {expr} ({unit}). Orders and charts on {mid} use this definition from now on."
    call_dash = sem.dashboard_of_call(scope.split(":", 1)[1]) if scope else None
    filled = [v for v in parsed["views"].values()
              if (not scope or v.dashboard == call_dash) and any(sem.resolve_metric(t, {mid: mt}) for t in v.missing)]
    if filled:
        reply += f" The chart{'s' if len(filled) > 1 else ''} {', '.join(repr(v.title) for v in filled)} can show it now."
    return reply
