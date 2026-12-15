# AgentAct: revised build plan (PLAN_5) for the 4:30 PM deadline

## Context

`PLAN_4.md` (same file as `agentact-starter/docs/PLAN.md`) is a 3.5-hour plan that
assumed a 1:00 PM start. At 1:14 PM nothing is set up: no git repo, the `entire`
CLI is not installed, and no `.env` exists. Entire must be enabled **before the
first coding-agent change** or the submission does not qualify, so setup comes
first. You chose: **scored items first** and **DuckDB first**. Keys you have:
OpenAI, Hotdata, ElevenLabs, Resend (no Slack bot token or AIsa key).

Goal: a qualifying, working submission by about 4:05 PM, with voice and phone
added only if there is time left.

## What I need from you (only you can do these)

1. **Entire (blocker, do now).** Commands are from docs.entire.com (installation,
   quickstart, mirrors-in-cli):
   - Install: `brew install --cask entireio/tap/entire`, check with `entire version`.
   - `entire login`, check with `entire auth status`.
   - GitHub App: on entire.com open repository setup, choose **Configure GitHub
     App**, and give it access to `Krishnan-govindan/agentact`. Mirroring fails without it.
   - `entire repo mirror add "/gh/Krishnan-govindan/agentact"` (pick a cluster if asked).
   - From `~/Desktop/AI/AgentAct`: `entire repo clone "/gh/Krishnan-govindan/agentact"`.
   - `cd agentact && entire enable -y --agent claude-code`, then `entire status`.
2. **Keys:** in the clone, `cp .env.example .env` and fill `OPENAI_API_KEY`,
   `LLM_API_KEY` (same key), `RESEND_API_KEY`, `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO`,
   `ELEVENLABS_API_KEY`. Leave `AGENT_MODEL` blank unless you have a preference.
   **Never paste a key or phone number in chat**: Entire publishes transcripts.
3. **Tell me "enabled".** The build must run in a Claude Code session opened in
   the clone folder, because Entire's hooks only load there. This planning
   session is not tracked. I'll start that session for you, or you open one.
4. **While I build (not blocking):** sign up for Snyk at tinyurl.com/snykhackathon
   with GitHub, enable Snyk Code, then run `npm i -g snyk` and `snyk auth`.

## Step A (me, right after approval, before Entire)

- `git init` in `agentact-starter`, one commit of the kit exactly as it is
  (a template commit is allowed), and create the **public** repo
  `Krishnan-govindan/agentact` with `gh repo create --public --source . --push`.
  The name is free. The repo contains only the kit: no secrets, synthetic data.
- Write this plan to `~/Desktop/AI/AgentAct/PLAN_5.md` so the tracked session can read it.

## Changes to PLAN_4

| # | PLAN_4 says | Change | Why |
|---|-------------|--------|-----|
| 1 | Start 1:00, 3.5 h | New clock below, build starts about 1:35 | 35 minutes already gone |
| 2 | `python3 -m venv` | `uv venv --python 3.12` + `uv pip install` | `python3` here is 3.9.6; Cognee 1.6.13 needs 3.10+ |
| 3 | Build in any session | Build only in a session opened in the Entire clone | Mandatory 4 |
| 4 | Hotdata primary, DuckDB fallback | DuckDB primary (`data/agentact.duckdb`); Hotdata is an optional backend at the end | No account or network in the tick path |
| 5 | `hotdata-langchain[agents]`, `langchain-openai` | Drop both; use the `openai` SDK with JSON-schema output | Fewer deps, faster, fewer Snyk findings |
| 6 | P4 voice/Slack/phone before P5 | Checkpoint-in-Cognee, Snyk and README come before voice/phone | Those are scored (Entire 15%, Security 5%) |
| 7 | Intake: remember + improve, reply in 10 s | Reply with the read-back first, store in a background task, post a "saved to memory" timeline event | `remember` builds the graph with LLM calls and takes tens of seconds |
| 8 | CLI commands during the demo | `reset`, `load-memory`, `inject` also exist as server endpoints; CLI refuses to run while the server holds `.cognee/` | One process owns Cognee storage |
| 9 | `cloudflared` | `ngrok` (already installed) | Only needed for the optional voice tier |
| 10 | Slack Block Kit + buttons | Slack and phone are stubs that log to the timeline unless keys exist; approval is in the web UI | No Slack bot token |
| 11 | AIsa market check | Off; Investigator logs "market check skipped" | No key; cut-list item |
| 12 | No README in kit | Add `README.md` in P5 | Required project summary |
| 13 | `evals/cases.yaml` runner | Not built; the P3 five-step script is the test | Time |

Unchanged: the design rule (numbers in the warehouse, meaning in Cognee),
the five agents, the record formats in `docs/ARCHITECTURE.md`, the P1b decision
experiment, the restart test, the memory-off contrast.

## Build phases (in the tracked session)

Each phase ends with its exit check, a commit prefixed with the phase, and a push.

| Phase | Clock | Builds | Exit check |
|-------|-------|--------|-----------|
| P0 | 1:35–1:50 | Copy PLAN_5 over `docs/PLAN.md`, update `CLAUDE.md` stack lines; `requirements.txt` (pinned); `agentact/config.py`, `agentact/memory.py` (only module importing cognee; roots in `./.cognee`), `cli.py smoke-load / smoke-ask` | New process answers the CPA question from `config/metrics.md`; `entire checkpoint list` shows the checkpoint; pushed |
| P1a | 1:50–2:02 | `simulate.py` (seed 48 h from `config/campaigns.yaml`, `inject cpa_spike / tracking_outage`, `reset`), `warehouse.py` on DuckDB: read-only `select`, `pause_campaign`, `resume_campaign`, `log_action`; strips the `default.public.` prefix | Seed, inject, CPA query, reset print sane numbers; every baseline CPA under $36 |
| P1b | 2:02–2:10 | Decision experiment: LLM reads rows vs SQL rule on a tracking outage; `docs/decisions/001-rules-as-sql.md` with the real results | **Note this checkpoint ID** |
| P2 | 2:10–2:35 | `cli load-memory` (`context`, `incidents`, placeholders for `standing_orders`, `lessons`); `orders.py` schemas; `agents/intake.py` | New process: "What are you watching for me?" lists SO-1 from memory |
| P3 | 2:35–3:15 | `agents/watcher.py`, `investigator.py`, `guard.py`, `actor.py`, `bus.py`, `channels/` (email real via Resend; Slack and phone stubs); `tick [--no-memory] [--dry-run]`, `approve` | PLAN_4 P3 steps 1–5: step 4 cites L-1 and pauses nothing after a restart; step 5 shows the naive pause |
| P4 | 3:15–3:40 | `server.py` (FastAPI, watcher loop inside it) and `web/index.html`: campaigns table, "from memory" panel, agent timeline, inject/reset, Approve/Reject, Memory on/off, Graph tab | Full demo flow works in the browser, including a server restart |
| P5 | 3:40–4:05 | `data/checkpoint_<id>.md` from `entire checkpoint explain`, `checkpoints` dataset; Snyk scan and fixes; `README.md` | App names the decision checkpoint ID when asked why rules compile to SQL |
| P6 | 4:05–4:25 | Rehearse `docs/DEMO_SCRIPT.md` twice; read `entire checkpoint explain <id> --full` before the last push; submit | Repo, summary, checkpoint ID submitted |

**Optional tier, only if an exit check lands 15+ minutes early (in this order):**
ElevenLabs browser widget via ngrok, outbound phone call (needs a phone number
on your ElevenLabs account), Hotdata backend, Slack alert.

**Never cut:** restart test, memory-off contrast, decision checkpoint, push.

## Technical notes for the build

- Cognee calls (verified in docs.cognee.ai today): `remember(data, dataset_name=...)`,
  `recall(query_text=..., query_type=SearchType..., datasets=[...], top_k=...)`,
  `improve(dataset=..., session_ids=[...])`. The Watcher uses a chunk-type
  search (no LLM) so a tick stays fast.
- One `remember` call per order, lesson or incident, so one record is one chunk.
  The Watcher parses the `JSON:` line with pydantic and drops anything invalid.
- Cognee loads `.env` from the project root at import, so `config.py` and
  Cognee read the same file.
- `ONTOLOGY_FILE_PATH=./config/agentact.owl`; if cognify rejects it, unset and log.
- The memory-off fallback rule lives in one clearly named demo constant; the
  README says it is the no-memory baseline.

## Verified on this Mac at 1:20 PM (installed package, not docs)

Step A is done: https://github.com/Krishnan-govindan/agentact holds the kit as one
template commit. The uv cache is warm, so the install below takes seconds.

- **First command in the clone, before any commit** (keeps the Gmail address
  out of the public history):
  `git config user.email "210210392+Krishnan-govindan@users.noreply.github.com"`
- Environment: `uv venv --python 3.12 .venv`, then
  `uv pip install cognee==1.6.13 openai==3.69.1 fastapi==0.168.1 uvicorn==0.57.0 httpx==0.29.0 pydantic-settings==2.16.4 python-dotenv==1.2.4 pyyaml==6.0.5 duckdb==2.0.1 pyarrow==26.0.1`
- `cognee.remember(data, dataset_name="main_dataset", *, session_id=None, run_in_background=False, self_improvement=True, ...)`
- `cognee.recall(query_text, query_type=None, *, datasets=None, top_k=15, only_context=False, session_id=None, ...)`
  returns a list of typed entries. `from cognee import SearchType`;
  `SearchType.CHUNKS` and `SearchType.CHUNKS_LEXICAL` need no LLM;
  `SearchType.GRAPH_COMPLETION` writes an answer.
- `cognee.improve(dataset="main_dataset", *, session_ids=None, run_in_background=False, ...)`
- `cognee.forget(*, dataset=None, everything=False, ...)`
- `cognee.visualize_graph(destination_file_path=None, ..., dataset="main_dataset")` returns HTML.
- `cognee.config.system_root_directory(path)` and `cognee.config.data_root_directory(path)`.
- `cognee.session.add_feedback`, `get_session`, `distill_session` exist.

## Verification

1. `python -m agentact.cli smoke-load`, then in a new process `smoke-ask` (mandatory 1–3 basics).
2. P3 five-step script from PLAN_4, each step in a separate process.
3. Browser: speak or type SO-1, inject spike, inject outage, teach L-1, wait for
   "saved to memory", restart the server, inject outage again, flip Memory off.
4. `entire checkpoint list`, `entire checkpoint explain <decision-id>`, `entire status`, `git push`.
5. `snyk test` and `snyk code test` come back clean, or the fixes are committed.
