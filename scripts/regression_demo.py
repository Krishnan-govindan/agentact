"""End-to-end regression of the hackathon demo (built-in SYNTHETIC data).

Every step runs as a NEW process (so step 6 is the restart test), in an
isolated memory store and data dir, with outside channels off. Exits 1 on the
first failed check. Needs OPENAI_API_KEY/LLM_API_KEY. Takes about 5 minutes.

  .venv/bin/python scripts/regression_demo.py [workdir]
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORK = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="agentact-qa-"))
ENV = {**os.environ, "AGENTACT_COGNEE_DIR": str(WORK / "cognee"), "AGENTACT_DATA_DIR": str(WORK / "data"),
       "AGENTACT_DISABLE_CHANNELS": "true"}
PY = sys.executable
SO1 = "If any campaign's CPA goes above $40 over the last two hours, pause it and message me on Slack."
L1 = ("No. When every campaign drops to zero conversions at the same time, that's broken tracking, not "
      "performance. Don't pause anything; open a tracking ticket and call me.")
results: list[tuple[str, bool, str]] = []


def cli(*args: str, timeout: int = 600) -> str:
    t0 = time.time()
    p = subprocess.run([PY, "-m", "agentact.cli", *args], cwd=ROOT, env=ENV, capture_output=True, text=True,
                       timeout=timeout)
    out = p.stdout + p.stderr
    if p.returncode != 0:
        raise SystemExit(f"cli {' '.join(args)} failed ({p.returncode}):\n{out[-2000:]}")
    print(f"  · cli {args[0]} {' '.join(a[:40] for a in args[1:])} ({time.time() - t0:.0f}s)")
    return out


def q(sql: str) -> list[dict]:
    code = ("import json,sys; from agentact import warehouse as w; "
            f"print(json.dumps(w.select({sql!r}), default=str))")
    p = subprocess.run([PY, "-c", code], cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=60)
    return json.loads(p.stdout.strip().splitlines()[-1])


SINCE_RESET = "ts > (SELECT max(ts) FROM actions_log WHERE action_type = 'reset')"


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))
    if not ok:
        summary()
        raise SystemExit(1)


def statuses() -> dict:
    return {r["campaign_id"]: r["status"] for r in q("SELECT campaign_id, status FROM campaigns")}


def summary() -> None:
    passed = sum(ok for _, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed · workdir {WORK}")


def main() -> None:
    print(f"workdir {WORK}")
    cli("reset")
    out = cli("load-memory")
    check("1 memory loads (context, incidents, orders, lessons, semantics, checkpoints)",
          "'semantics'" in out and "'incidents'" in out)

    out = cli("say", SO1)
    check("2 SO-1 is parsed and saved", "SO-1" in out and "saved to memory" in out)

    cli("inject", "cpa_spike")
    cli("tick")
    st = statuses()
    check("3 spike pauses only Meta prospecting", st["c_prospect_meta"] == "paused"
          and all(v == "active" for k, v in st.items() if k != "c_prospect_meta"), str(st))

    cli("reset"); cli("inject", "tracking_outage"); cli("tick")
    pend = q(f"SELECT action_type, campaign_id, reason FROM actions_log WHERE status = 'needs_approval' AND {SINCE_RESET}")
    check("4 outage: 4 pauses need approval, citing P-1 and INC-0",
          len(pend) == 4 and all("P-1" in p["reason"] for p in pend)
          and any("INC-0" in p["reason"] for p in pend) and all(v == "active" for v in statuses().values()),
          f"{len(pend)} pending")

    out = cli("say", L1)
    check("5 lesson L-1 saved and pending pauses rejected", "L-1" in out and "rejected pending" in out)

    cli("reset"); cli("inject", "tracking_outage")
    out = cli("tick")  # a new process: the restart test
    done = q(f"SELECT action_type, status, lesson_id FROM actions_log WHERE agent = 'actor' AND {SINCE_RESET}")
    kinds = {(d["action_type"], d["status"]) for d in done}
    check("6 after restart: L-1 applied, nothing paused, ticket + call",
          all(v == "active" for v in statuses().values()) and ("ticket_email", "done") in kinds
          and ("phone_call", "done") in kinds and any((d["lesson_id"] or "").startswith("L-1") for d in done),
          str(sorted(kinds)))

    out = cli("tick", "--no-memory", "--dry-run")
    check("7 memory off: would pause all 4 including brand", "would pause 4 campaign(s), including brand" in out)

    out = cli("say", "Why don't you let the AI read the data every tick, and which checkpoint shows that decision?")
    check("8 the app names the decision checkpoint", "01M9XVH25NZDD8ND3WXPSQC510" in out)
    summary()


if __name__ == "__main__":
    try:
        main()
    finally:
        if len(sys.argv) <= 1:
            shutil.rmtree(WORK, ignore_errors=True)
