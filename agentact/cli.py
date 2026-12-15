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


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="agentact")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("smoke-load").set_defaults(fn=cmd_smoke_load)
    s = sub.add_parser("smoke-ask")
    s.add_argument("question")
    s.set_defaults(fn=cmd_smoke_ask)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
