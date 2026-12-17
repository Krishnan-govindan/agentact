"""One tick of the agent team: Watcher -> Investigator -> Guard -> Actor."""
from __future__ import annotations

from . import bus, simulate
from .agents import actor, guard, investigator, watcher


async def tick(use_memory: bool = True, dry_run: bool = False, background_write: bool = False) -> dict:
    simulate.reanchor()
    bus.emit("team", "tick", f"memory {'ON' if use_memory else 'OFF'}{', dry run' if dry_run else ''}")
    w = await watcher.watch(use_memory)
    if not w.breaches:
        bus.emit("team", "quiet", "no breaches")
        return {"breaches": 0}
    d = await investigator.investigate(w.breaches, use_memory, source=w.source, mapping=w.mapping, clock=w.clock)
    verdicts = await guard.check(d, use_memory)
    out = await actor.act(d, verdicts, dry_run=dry_run, use_memory=use_memory, background_write=background_write,
                          source=w.source)
    out.update(breaches=len(w.breaches), kind=d.kind, lessons=[l.id for l in d.lessons_applied])
    return out
