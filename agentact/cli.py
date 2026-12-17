"""python -m agentact.cli <command>

Each command runs in its own process, so every memory read is a fresh recall
from ./.cognee (that is the restart test).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _need_key() -> None:
    from .config import get_settings

    if not get_settings().openai_key:
        sys.exit("OPENAI_API_KEY / LLM_API_KEY is empty in .env. Fill it in and rerun.")


def cmd_smoke_load(_a) -> None:
    _need_key()
    from . import memory

    text = (ROOT / "config" / "metrics.md").read_text()

    async def go():
        await memory.forget_dataset("smoke")
        await memory.remember_text(text, "smoke", self_improvement=False)

    memory.run(go())
    print("loaded config/metrics.md into dataset 'smoke'")


def cmd_smoke_ask(a) -> None:
    _need_key()
    from . import memory

    async def go():
        chunks = await memory.recall_items(a.question, ["smoke"], top_k=3)
        answer = await memory.ask(a.question, ["smoke"])
        return chunks, answer

    chunks, answer = memory.run(go())
    print("RECALLED CHUNKS (no LLM):")
    for c in chunks:
        print(f"  [{c.dataset}] {c.text[:160].replace(chr(10), ' ')}...")
    print("\nANSWER (graph completion):\n" + answer)


def _print_cpa() -> None:
    from . import simulate

    print(f"{'campaign':18} {'status':7} {'spend':>8} {'clicks':>6} {'conv':>5} {'CPA 2h':>8}")
    for r in simulate.cpa_last_2h():
        cpa = f"${r['cpa']:.2f}" if r["cpa"] is not None else "no conv"
        print(f"{r['campaign_id']:18} {r['status']:7} {r['spend']:>8} {r['clicks']:>6} {r['conversions']:>5} {cpa:>8}")


def cmd_reset(_a) -> None:
    from . import simulate

    info = simulate.reset()
    worst = {k: round(v, 2) for k, v in info["worst_baseline_2h_cpa"].items()}
    print(f"reset: seed {info['seed']}, {info['rows']} rows (SYNTHETIC). worst baseline 2h CPA: {worst}")
    _print_cpa()


def cmd_inject(a) -> None:
    from . import simulate

    print(simulate.inject(a.scenario))
    _print_cpa()


def cmd_cpa(_a) -> None:
    _print_cpa()


def cmd_load_memory(a) -> None:
    _need_key()
    from . import bus, memory, seed_memory

    bus.echo()
    only = [x for x in (a.only or "").split(",") if x] or None
    print(memory.run(seed_memory.load_all(only)))


def cmd_say(a) -> None:
    _need_key()
    from . import bus, memory
    from .agents import intake

    bus.echo()
    res = memory.run(intake.handle(a.text, session_id=a.session, channel="cli"))
    print("\nAGENTACT: " + res["reply"])


def cmd_tick(a) -> None:
    from . import bus, memory, team

    if not a.no_memory:
        _need_key()
    bus.echo()
    out = memory.run(team.tick(use_memory=not a.no_memory, dry_run=a.dry_run))
    print("\nRESULT:", out)
    _print_cpa()


def cmd_approve(a) -> None:
    from . import bus
    from .agents import actor

    bus.echo()
    from . import memory

    print(memory.run(actor.approve(a.action_id, a.decision == "yes", by="owner via cli"))["say"])


def cmd_sample_db(_a) -> None:
    import os

    from . import sample_ads

    dsn = os.environ.get("ADS_DB_URL")
    if not dsn:
        sys.exit("Set ADS_DB_URL (a Postgres URL) first.")
    print(sample_ads.build(dsn))


def _load_env() -> None:
    """Connections read ${VAR}s from the environment; the server gets .env through Cognee, the CLI here."""
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)


def cmd_connections(_a) -> None:
    from . import sources

    _load_env()

    for c in sources.describe_connections():
        state = "ready" if c["ready"] else "needs " + ", ".join(c["missing"])
        print(f"{c['name']:22} {c['type']:7} {state:40} {c['description']}")


def cmd_load_public(a) -> None:
    import os
    from datetime import datetime

    from . import datasets

    _load_env()
    ro = None
    if a.readonly_user:
        pw = os.environ.get(a.readonly_password_env, "")
        if not pw:
            sys.exit(f"Set {a.readonly_password_env} (12+ letters and digits, mixed case) for the read-only user.")
        ro = (a.readonly_user, pw)
    end = datetime.fromisoformat(a.end) if a.end else None
    try:
        for line in datasets.load(a.dataset, a.into, cache_dir=Path(a.cache_dir), source=a.source, end=end,
                                  readonly=ro):
            print(line)
    except Exception as exc:  # one clear line, not a traceback: the usual causes are URLs and passwords
        sys.exit(f"load-public failed: {type(exc).__name__}: {exc}")


def cmd_doctor(a) -> None:
    import asyncio

    from . import doctor, sources

    _load_env()
    names = [c["name"] for c in sources.describe_connections() if c["ready"]] if a.name == "all" else [a.name]
    mark = {"ok": "✓", "warn": "!", "fail": "✗", "skip": "-"}
    failed = False
    for name in names:
        print(f"\n{name}")
        for c in asyncio.run(doctor.run(name)):
            print(f"  {mark[c.status]} {c.name:16} {c.detail}")
            failed |= c.status == "fail"
    if failed:
        sys.exit(1)


def cmd_replay(a) -> None:
    """Where a replayed connection is, or start it over. Safe while the server runs: the server
    reads the replay state on every query."""
    from . import replay

    _load_env()
    if a.restart:
        had = replay.restart(a.name)
        print(f"{a.name}: replay starts over on the next check" if had else
              f"{a.name}: no replay state yet (it starts on the first check of a replayed connection)")
        return
    state = replay._load(a.name)
    print(f"{a.name}: replay mode {replay.mode(a.name)}")
    if state:
        print(f"  newest replayed hour: {state.get('cursor')} UTC (data time), table {state.get('table')}, "
              f"started over {state.get('loops', 0)} time(s)")
    else:
        print("  no replay state yet")


def cmd_connect_test(a) -> None:
    import asyncio

    from . import sources

    async def go():
        src = sources.get_source(a.name)
        sch = await src.schema()
        print(f"{a.name}: {len(sch)} table(s)")
        for t in sch:
            print(f"  {t['table']}: " + ", ".join(c['name'] for c in t['columns']))
        if a.sql:
            rows = await src.query(a.sql)
            print(f"query -> {len(rows)} row(s)"); [print("  ", r) for r in rows[:5]]
        try:
            await src.query("DELETE FROM x")
            print("WRITE NOT BLOCKED (bug)")
        except sources.ReadOnlyViolation as exc:
            print(f"write refused as expected: {exc}")
        print("actions:", src.actions())

    asyncio.run(go())


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="agentact")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("smoke-load").set_defaults(fn=cmd_smoke_load)
    s = sub.add_parser("smoke-ask")
    s.add_argument("question")
    s.set_defaults(fn=cmd_smoke_ask)

    sub.add_parser("reset", help="restore baseline data (also seeds)").set_defaults(fn=cmd_reset)
    sub.add_parser("seed", help="same as reset").set_defaults(fn=cmd_reset)
    s = sub.add_parser("inject")
    s.add_argument("scenario", choices=["cpa_spike", "tracking_outage"])
    s.set_defaults(fn=cmd_inject)
    sub.add_parser("cpa", help="per-campaign CPA, last 2 hours").set_defaults(fn=cmd_cpa)

    s = sub.add_parser("load-memory", help="forget and reload context, incidents, orders, lessons, checkpoints")
    s.add_argument("--only", help="comma-separated datasets, e.g. checkpoints")
    s.set_defaults(fn=cmd_load_memory)

    s = sub.add_parser("say", help="talk to Intake: an order, constraint, lesson, question or approval")
    s.add_argument("text")
    s.add_argument("--session", default="cli-owner")
    s.set_defaults(fn=cmd_say)

    s = sub.add_parser("tick", help="run the agent team once")
    s.add_argument("--no-memory", action="store_true", help="skip every recall (naive baseline)")
    s.add_argument("--dry-run", action="store_true", help="change nothing")
    s.set_defaults(fn=cmd_tick)
    s = sub.add_parser("approve")
    s.add_argument("action_id", help="A-xxxxxxxx or all")
    s.add_argument("decision", choices=["yes", "no"])
    s.set_defaults(fn=cmd_approve)

    sub.add_parser("sample-db", help="load the SYNTHETIC multi-channel ads DB into $ADS_DB_URL").set_defaults(fn=cmd_sample_db)
    sub.add_parser("connections", help="list connections from config/connections.yaml").set_defaults(fn=cmd_connections)
    s = sub.add_parser("load-public", help="load a public dataset (criteo) into one or more databases")
    s.add_argument("dataset", choices=["criteo"])
    s.add_argument("--into", action="append", required=True, metavar="URL",
                   help="duckdb:///abs.duckdb, sqlite:///abs.sqlite, postgres://, mysql://, mariadb://, "
                        "clickhouse://, sqlserver:// (repeat for several; ?password_env=VAR for passwords)")
    s.add_argument("--readonly-user", help="also create this read-only user (SELECT on the data only)")
    s.add_argument("--readonly-password-env", default="AGENTACT_RO_PASSWORD",
                   help="env var holding the read-only user's password")
    s.add_argument("--cache-dir", default=str(ROOT / "data" / "raw"), help="where the download is kept")
    s.add_argument("--source", help="an already downloaded criteo_attribution_dataset.tsv.gz")
    s.add_argument("--end", help="UTC hour the 30 days end at (default: the hour before now)")
    s.set_defaults(fn=cmd_load_public)
    s = sub.add_parser("doctor", help="check a connection end to end (or 'all' ready ones) and say how to fix it")
    s.add_argument("name")
    s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("replay", help="show where a replayed connection is, or --restart it")
    s.add_argument("name")
    s.add_argument("--restart", action="store_true")
    s.set_defaults(fn=cmd_replay)
    s = sub.add_parser("connect-test", help="list tables, run a query, prove writes are refused")
    s.add_argument("name")
    s.add_argument("--sql", default=None)
    s.set_defaults(fn=cmd_connect_test)

    args = p.parse_args(argv)
    if args.cmd not in ("cpa", "sample-db", "connections", "connect-test", "doctor", "load-public",
                        "replay") and _server_running():
        sys.exit("The AgentAct server is running and owns ./.cognee. Use the web UI or its endpoints "
                 "(/say, /inject, /reset, /tick, /load-memory), or stop the server first.")
    args.fn(args)


def _server_running() -> bool:
    import os

    lock = Path(os.environ.get("AGENTACT_COGNEE_DIR") or ROOT / ".cognee").resolve() / "server.lock"
    if not lock.exists():
        return False
    try:
        os.kill(int(lock.read_text().strip()), 0)
        return True
    except (ValueError, ProcessLookupError, PermissionError):
        return False


if __name__ == "__main__":
    main()
