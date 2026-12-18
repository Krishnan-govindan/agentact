"""Watcher: recall standing orders, compile each to SQL, evaluate, emit breaches.

Code + recall, no LLM. Orders and metric definitions come from Cognee at runtime.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .. import bus, memory, orders as od, warehouse as wh
from ..config import get_settings

# Memory OFF demo baseline (the "automation without memory"). This is the only
# rule in code, it runs only with memory off, and only in --dry-run.
NO_MEMORY_BASELINE_ORDER = od.Order(
    id="SO-BASELINE", metric="cpa", window_hours=2, op=">", threshold=40,
    actions=["pause_campaign", "slack_alert"],
)
NO_MEMORY_BASELINE_METRIC = "SUM(h.spend) / NULLIF(SUM(h.conversions), 0)"

_SQL_CACHE: dict[tuple, str] = {}


@dataclass
class Breach:
    order: od.Order
    campaign_id: str
    name: str
    objective: str
    spend: float
    clicks: int
    conversions: int
    value: float | None
    sql: str


@dataclass
class WatchResult:
    orders: dict = field(default_factory=dict)
    constraints: dict = field(default_factory=dict)
    lessons_seen: dict = field(default_factory=dict)
    breaches: list[Breach] = field(default_factory=list)
    metric_defs: dict = field(default_factory=dict)
    source: object = None          # a connected Source when not on the demo
    source_name: str = "demo"
    mapping: object = None
    clock: object = None           # where "now" is on that source (live, or a replay hour)


def _in_cooldown(order_id: str, campaign_id: str) -> bool:
    mins = int(get_settings().cooldown_minutes)
    rows = wh.select(
        f"""SELECT count(*) AS n FROM actions_log
            WHERE order_id = ? AND campaign_id = ? AND status <> 'dry_run'
              AND ts > now()::TIMESTAMP - INTERVAL '{mins} minutes'
              AND ts > coalesce((SELECT max(ts) FROM actions_log WHERE action_type = 'reset'),
                                TIMESTAMP '1970-01-01')""",
        [order_id, campaign_id],
    )
    return rows[0]["n"] > 0


async def _watch_source(res: WatchResult, semp: dict) -> WatchResult:
    """Orders compiled through the semantic layer (Cognee) and run on the connected source."""
    from .. import replay, semantic as sem, sources

    mp = semp["mappings"].get(res.source_name)
    bus.emit("watcher", "recall semantics", f"connection {res.source_name}; mapping "
             f"{'found' if mp else 'MISSING'}; metrics {sorted(semp['metrics'])}")
    if not mp:
        bus.emit("watcher", "idle", f"no table mapping for {res.source_name}; say 'use {res.source_name}' to map it")
        return res
    try:
        src = sources.get_source(res.source_name)
    except sources.SourceError as exc:
        bus.emit("watcher", "source error", str(exc))
        return res
    res.source, res.mapping = src, mp
    try:
        st = await replay.status(res.source_name, mp, src)
    except Exception as exc:
        bus.emit("watcher", "source error", f"{res.source_name}: {str(exc)[:200]}")
        return res
    res.clock = replay.clock_of(st)
    if st:
        bus.emit("watcher", "replay", replay.describe(st), replay=replay.public(st))
    for order in res.orders.values():
        metric = semp["metrics"].get(order.metric)
        if not metric:
            other = (semp.get("metrics_all") or {}).get(order.metric)
            if other is not None:  # defined, but on measures this data doesn't have (CPA on taxi trips)
                need = ", ".join(sorted(sem.measures_in(other.expr) - set(sem.measure_cols(mp))))
                bus.emit("watcher", "skip order", f"{order.id} watches {order.metric}, which needs {need}; "
                         f"{res.source_name} doesn't have that, so it is not checked here")
            else:
                bus.emit("watcher", "skip order",
                         f"{order.id}: metric '{order.metric}' is not defined; say 'define {order.metric} as ...'")
            continue
        try:
            sql = sem.compile_order(order, metric, mp, src.dialect, res.clock)
            rows = await src.query(sql)
        except Exception as exc:
            bus.emit("watcher", "SQL error", f"{order.id} on {res.source_name}: {str(exc)[:200]}")
            continue
        bus.emit("watcher", "evaluate", f"{order.id} v{order.version} ({order.metric} {order.op} {order.threshold:g} "
                 f"over {order.window_hours}h) on {res.source_name}: {len(rows)} campaign(s) trip", sql=sql)
        for r in rows:
            if _in_cooldown(order.id, r["campaign_id"]):
                bus.emit("watcher", "cooldown", f"{order.id} x {r['campaign_id']} fired recently; skipped")
                continue
            res.breaches.append(Breach(
                order=order, campaign_id=r["campaign_id"], name=r.get("name") or r["campaign_id"],
                objective=r.get("objective") or "", spend=r.get("spend") or 0, clicks=r.get("clicks") or 0,
                conversions=r.get("conversions") or 0, value=r.get("value"), sql=sql))
    if res.breaches:
        bus.emit("watcher", "BREACH", ", ".join(
            f"{b.order.id}:{b.campaign_id} ({'no conversions' if b.value is None else f'{b.order.metric}={b.value}'})"
            for b in res.breaches))
    return res


async def watch(use_memory: bool = True) -> WatchResult:
    res = WatchResult()
    if use_memory:
        items = await memory.recall_items(
            "active standing orders and constraints", ["standing_orders"], top_k=50
        )
        parsed = od.parse_records(i.text for i in items)
        res.orders, res.constraints = parsed["orders"], parsed["constraints"]
        bus.emit("watcher", "recall standing_orders",
                 f"{len(items)} records -> orders {sorted(res.orders) or 'none'}, "
                 f"constraints {sorted(res.constraints) or 'none'}"
                 + (f", dropped {len(parsed['invalid'])} invalid" if parsed["invalid"] else ""))
        if not res.orders:
            bus.emit("watcher", "idle", "no standing orders on file; doing nothing (never guess)")
            return res
        from .. import connect, sources

        res.source_name, semp = await connect.current()
        if res.source_name != "demo":
            return await _watch_source(res, semp)
        ctx = await memory.recall_items(
            "METRIC definitions and SQL for cpa cvr ctr", ["context"], top_k=12
        )
        res.metric_defs = od.metric_definitions(i.text for i in ctx)
        bus.emit("watcher", "recall context", f"metric definitions from memory: {sorted(res.metric_defs) or 'none'}")
    else:
        bus.emit("watcher", "MEMORY OFF", "no recall: no orders, lessons or policies. "
                 "Using the demo baseline 'pause any campaign with CPA > $40' (dry run)")
        res.orders = {NO_MEMORY_BASELINE_ORDER.id: NO_MEMORY_BASELINE_ORDER}
        res.metric_defs = {"cpa": NO_MEMORY_BASELINE_METRIC}

    for order in res.orders.values():
        expr = res.metric_defs.get(order.metric) or od.SIMPLE_METRICS.get(order.metric)
        if not expr:
            bus.emit("watcher", "skip order", f"{order.id}: metric '{order.metric}' has no definition in memory")
            continue
        key = (order.id, order.version, expr)
        sql = _SQL_CACHE.get(key) or od.compile_order(order, expr)
        _SQL_CACHE[key] = sql
        try:
            rows = wh.select(sql)
        except Exception as exc:
            bus.emit("watcher", "SQL error", f"{order.id}: {exc}", sql=sql)
            continue
        bus.emit("watcher", "evaluate", f"{order.id} v{order.version} ({order.metric} {order.op} "
                 f"{order.threshold:g} over {order.window_hours}h): {len(rows)} campaign(s) trip", sql=sql)
        for r in rows:
            if use_memory and _in_cooldown(order.id, r["campaign_id"]):
                bus.emit("watcher", "cooldown", f"{order.id} x {r['campaign_id']} fired recently; skipped")
                continue
            res.breaches.append(Breach(
                order=order, campaign_id=r["campaign_id"], name=r["name"], objective=r["objective"],
                spend=r["spend"], clicks=r["clicks"], conversions=r["conversions"], value=r["value"], sql=sql,
            ))
    if res.breaches:
        bus.emit("watcher", "BREACH", ", ".join(
            f"{b.order.id}:{b.campaign_id} ({'no conversions' if b.value is None else f'{b.order.metric}={b.value}'})"
            for b in res.breaches))
    return res
