"""load-memory: forget and reload the shared Cognee datasets.

context          metric definitions, policies, campaign facts (config/metrics.md, one
                 record per section) plus generated SYNTHETIC data cards
incidents        data/incident_seed_INC-0.md
standing_orders  one placeholder line (orders arrive through Intake)
lessons          one placeholder line (lessons arrive through Intake)
checkpoints      data/checkpoint_*.md (the Entire decision excerpt), if present
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import bus, memory, simulate, warehouse as wh

ROOT = Path(__file__).resolve().parent.parent


def context_docs() -> list[str]:
    text = (ROOT / "config" / "metrics.md").read_text()
    sections = re.split(r"\n(?=## )", text)
    docs = [s.strip() for s in sections[1:] if s.strip()]
    return docs + data_cards()


def data_cards() -> list[str]:
    simulate.reanchor()
    h = wh.select(
        "SELECT count(*) n, min(hour_ts) lo, max(hour_ts) hi, count(DISTINCT campaign_id) c FROM campaign_hourly"
    )[0]
    c = wh.select("SELECT count(*) n FROM campaigns")[0]
    cards = [
        f"""DATA CARD · table campaign_hourly · SYNTHETIC demo data
Source: agentact.simulate (seed 42), modeled on Meta/Google Ads hourly exports.
Grain: one row per campaign per hour (UTC). Range: {h['lo']} to {h['hi']} (the synthetic feed stays anchored to the last full hour). Rows: {h['n']} across {h['c']} campaigns.
Conversions = platform-reported conversion events (pixel / conversion API), so a
tracking break shows up as zero conversions while clicks continue.
CPA = spend / conversions over the window; undefined (treated as a breach) when spend > 0 and conversions = 0.
Owner: growth team (demo).""",
        f"""DATA CARD · table campaigns · SYNTHETIC demo data
Source: config/campaigns.yaml (company "TikkaBurrito", synthetic). Rows: {c['n']}.
Columns: campaign_id, name, channel (meta/google), objective (brand/prospecting/retargeting), status (active/paused), daily_budget, keyword, owner.
Only status = 'active' campaigns are in scope for standing orders unless an order says otherwise.""",
        """DATA CARD · table actions_log · written by the agents
Every proposed, approved, rejected, done or failed action, with the order, lesson and incident it cites.
Writes happen only through warehouse.pause_campaign, resume_campaign and log_action.""",
    ]
    return cards


def checkpoint_docs() -> list[str]:
    return [p.read_text() for p in sorted((ROOT / "data").glob("checkpoint_*.md"))]


PLACEHOLDERS = {
    "standing_orders": "STANDING ORDERS dataset initialized. Orders and constraints from the owner are added here by Intake.",
    "lessons": "LESSONS dataset initialized. Lessons and corrections from the owner are added here by Intake.",
}


async def load_all(only: list[str] | None = None) -> dict:
    plan = {
        "context": context_docs(),
        "incidents": [(ROOT / "data" / "incident_seed_INC-0.md").read_text()],
        "standing_orders": [PLACEHOLDERS["standing_orders"]],
        "lessons": [PLACEHOLDERS["lessons"]],
    }
    from . import semantic

    plan["semantics"] = semantic.default_metric_records() + [
        'SOURCE IN USE: connection demo (the built-in SYNTHETIC data)\n'
        'JSON: {"kind": "source_choice", "id": "SRC", "version": 1, "connection": "demo", '
        '"effective_from": "2026-01-01T00:00:00Z"}']
    cps = checkpoint_docs()
    if cps:
        plan["checkpoints"] = cps
    if only:
        plan = {k: v for k, v in plan.items() if k in only}
    timings = {}
    for ds in (only or memory.DATASETS):
        await memory.forget_dataset(ds)
    for ds, docs in plan.items():
        t0 = time.perf_counter()
        bus.emit("memory", "remember", f"{ds}: {len(docs)} record(s)")
        await memory.remember_text(docs, ds, self_improvement=False)
        timings[ds] = round(time.perf_counter() - t0, 1)
    t0 = time.perf_counter()
    try:
        await memory.improve_dataset("context" if not only else only[0])
        timings["improve"] = round(time.perf_counter() - t0, 1)
    except Exception as exc:
        bus.emit("memory", "improve failed", str(exc)[:200])
    return {"datasets": {k: len(v) for k, v in plan.items()}, "seconds": timings}


async def ensure_semantics() -> str:
    """Seed the default metric definitions into Cognee's `semantics` dataset once per memory volume.

    Volumes loaded before the semantics dataset existed had the definitions only in code, so a
    question like "how is clicks defined?" could not recall them. Adds only the missing
    definitions, then writes a marker in the memory directory so it runs once.
    """
    from . import semantic

    marker = memory.COGNEE_DIR / ".semantics_seeded"
    if marker.exists():
        return "already seeded"
    items = await memory.recall_items("metric definitions", ["semantics"], top_k=80)
    have = set(semantic.parse(i.text for i in items)["metrics"])
    missing = [r for r in semantic.default_metric_records() if not set(semantic.parse([r])["metrics"]) <= have]
    if missing:
        await memory.remember_text(missing, "semantics", self_improvement=False)
        bus.emit("memory", "seeded metrics", f"{len(missing)} default metric definition(s) saved to semantics")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    return f"seeded {len(missing)}"
