# AgentAct: say it once; it watches your data and acts for you

Read this file first in every session. Build plan: `docs/PLAN.md`. Design:
`docs/ARCHITECTURE.md`. Demo: `docs/DEMO_SCRIPT.md`.

## What we are building

A team of agents that guard ad spend. You give a standing order by voice,
Slack or the web: *"If any campaign's CPA goes above $40 over the last two
hours, pause it and message me."* The agents watch the campaign data in
Hotdata. When the order trips, they investigate, check the guardrails, and act
for you: Slack alert, pause the campaign, phone call, ticket email. They
remember what you taught them. After you say *"when every campaign drops to
zero conversions at once, that's broken tracking, don't pause"*, they handle
the next outage correctly, even after a restart.

- Hackathon: Agentic AI Hackathon 2.0 (Cognee + Entire), Track 3, Multi-Agent
  Teams With Shared Memory.
- **Submissions close at 4:30 PM PST today.** Work through the phases in order.
  Don't start a phase until the previous phase's exit check passes.
- The campaign data is **synthetic** and labeled that way in the data cards
  and the UI. The AIsa market data is real.

## The one design rule

**Hotdata holds the numbers. Cognee holds the meaning and the memory.**

- Campaign rows, metrics and the action log live in Hotdata and are read with
  SQL.
- Standing orders, lessons, past incidents, metric definitions, policies,
  data cards and the Entire checkpoint live in Cognee. Agents get them with
  `cognee.recall` **at runtime**.
- No order, threshold, policy or lesson is ever hard-coded in Python. Without
  Cognee, AgentAct has no orders to watch and no lessons to apply. That is
  the load-bearing proof.
- LLMs handle language and judgment: parsing orders, diagnosing, explaining.
  **Rules are checked with deterministic SQL compiled from the recalled
  orders.** An LLM never eyeballs rows to decide whether a threshold tripped.

## The agents (one Cognee graph, shared)

| Agent | Kind | Reads memory | Writes memory |
|-------|------|--------------|---------------|
| Intake | LLM | orders, lessons, context | `standing_orders`, `lessons` |
| Watcher | code + recall | `standing_orders`, `context` | none |
| Investigator | LLM + SQL + AIsa | `incidents`, `lessons`, `context` | none |
| Guard | LLM, small prompt | orders (constraints), `lessons`, `incidents`, policies | none |
| Actor | code | none | `incidents` (what happened and the outcome) |

## Stack and layout

Python 3.12 (`uv venv --python 3.12 .venv`): `cognee`, `openai` (SDK with
JSON-schema output), `fastapi`, `uvicorn`, `httpx`, `pyarrow`,
`pydantic-settings`, `python-dotenv`, `pyyaml`, `duckdb`. Pinned in
`requirements.txt`. **DuckDB is the primary warehouse**
(`data/agentact.duckdb`); Hotdata is an optional backend added only if time
remains. No langchain or hotdata dependencies. Slack and phone are stubs that
log to the timeline unless their keys exist. AIsa is off ("market check
skipped"). See `docs/PLAN.md` (PLAN_5).

```
agentact/
  config.py        settings from .env
  memory.py        the ONLY module that imports cognee
  warehouse.py     DuckDB reads (read-only guard), plus the only allowed writes (pause/resume, log action)
  simulate.py      synthetic campaign data: seed, inject cpa_spike or tracking_outage, reset
  aisa.py          seo.get_keyword_metrics market check (quote first, cache per day)
  orders.py        Order and Lesson schemas; compile an order into SQL
  agents/intake.py, watcher.py, investigator.py, guard.py, actor.py
  bus.py           in-process event timeline (agent, step, detail, ts) for the UI
  channels/slack.py, phone.py (ElevenLabs outbound), email.py (Resend)
  server.py        FastAPI app
  cli.py           python -m agentact.cli <command>
web/index.html     one-page UI
config/            campaigns.yaml, metrics.md, agentact.owl
data/              committed seed memory: past incident INC-0
docs/decisions/    decision records (the Entire story)
evals/cases.yaml
```

## Working rules

1. **Commit small and often.** One working step per commit, so each gets its
   own Entire checkpoint. Prefix each message with its phase, e.g.
   `P3: watcher compiles orders to SQL`.
2. **Never commit secrets or personal numbers.** `.env`, `.cognee/` and
   `data/raw/` are gitignored. Phone numbers and emails go only in `.env`.
   The repo and its checkpoints are public.
3. **Writes are narrow.** The agents' SQL tool is read-only
   (`management_tools=False`, single `SELECT`/`WITH` only). The only writes
   are `warehouse.pause_campaign`, `warehouse.resume_campaign` and
   `warehouse.log_action`, using a keyed upsert of a one-row parquet file.
4. **Risky actions need approval.** Guard requires approval for a brand
   campaign, for any action touching 2 or more campaigns, and for anything a
   policy or lesson in memory flags. Approval can come through a Slack
   button, the web UI, or voice on the phone call.
5. **AIsa costs money.** Quote first (`X-AISA-Cost-Mode: quote`), cache per
   keyword per day, and cap spend with `AISA_MAX_TOTAL_USD`.
6. **One process owns Cognee storage** (`./.cognee/`). The watcher loop runs
   inside the FastAPI process, not as a second process.
7. **Bulk memory loads** use `remember(..., self_improvement=False)` followed
   by one `improve()`. A single order or lesson uses `remember` and then
   `improve(dataset=..., session_ids=[...])`.
8. **Never invent numbers.** Wrap every outside call. When something fails,
   the timeline shows it and nothing is acted on blindly.
9. **When unsure of an API, look it up:**
   - Cognee: `https://docs.cognee.ai/.well-known/search?q=<query>`
   - AIsa: `https://aisa.one/docs/.well-known/search?q=<query>`
   - ElevenLabs: `https://elevenlabs.io/docs/...` (pages have `.md` versions)
   - Hotdata: the `hotdata-langchain` README on PyPI

## Verified API facts (checked Dec 15, 2026; re-check if a call fails)

**Hotdata** (`hotdata-langchain` 0.17.0; env `HOTDATA_API_KEY`)

- Create the database:
  `hl.create_managed_database(client, name="agentact", schema="public", tables=[...], keys={table: [col]})`.
  Keys can only be set at creation.
- Load or update rows:
  `tools["hotdata_load_managed_table"].invoke({"database_id", "table", "file": "x.parquet", "mode": "upsert"|"update"|"replace", "key": [...]})`.
  Parquet only. Never repeat a failed `append`.
- Agent tools:
  `hl.make_hotdata_tools(client, database_id=DB, management_tools=False, handle_errors=True, max_rows=50)`.
- Direct SQL: `hl.execute_sql_json(client, sql, database_id=DB)`.
- Write table names as `default.public.<table>`. Date formats use strftime
  codes.

**Cognee** (set `LLM_PROVIDER=openai` and `LLM_API_KEY` in `.env`)

- `await cognee.remember(data, dataset_name=..., session_id=None, self_improvement=True)`
- `await cognee.recall(query_text, query_type=None, datasets=[...], top_k=15, session_id=None)`
  returns Pydantic items with `.text`, `.dataset_name`, `.score` and
  `.metadata`. Read them as attributes. A name that doesn't exist raises
  `DatasetNotFoundError`. For speed and exact text, use a chunk or
  context-only search type (check the name in the docs).
- `await cognee.improve(dataset=..., session_ids=[...])`
- Feedback: `cognee.session.add_feedback(session_id, qa_id, feedback_text, feedback_score)`,
  then `improve`.
- Ontology: set the `ONTOLOGY_FILE_PATH` env var. Graph HTML:
  `from cognee import visualize_graph`.

**AIsa** (`Authorization: Bearer $AISA_API_KEY`)

- `POST https://api.aisa.one/v1/tasks/seo.get_keyword_metrics` with body
  `{"input": {"keyword": "...", "country": "US"}}`.
- `result` contains `search_volume`, `cpc` (USD), `competition` (0 to 1),
  `difficulty`, `intents` and `trend[]`. US results also include `by_source[]`.
- Costs $0.0046 per successful call. Send `Idempotency-Key`. Add the header
  `X-AISA-Cost-Mode: quote` to get a quote without paying.

**ElevenLabs** (header `xi-api-key`)

- Outbound call: `POST https://api.elevenlabs.io/v1/convai/twilio/outbound-call`
  with body `{agent_id, agent_phone_number_id, to_number, conversation_initiation_client_data: {dynamic_variables: {...}, conversation_config_override: {agent: {first_message: "..."}}}}`.
  It returns `success`, `message`, `conversation_id` and `callSid`.
- Overrides only work if they are enabled in the agent's security settings.
- Webhook (server) tools call our endpoints. Every request carries
  `X-AgentAct-Secret`.

**Slack**: `chat_postMessage` with Block Kit. The Approve and Reject buttons
need Interactivity turned on, a Request URL of `<tunnel>/slack/interactions`,
and signing-secret verification.

**Resend**: `POST https://api.resend.com/emails` with
`Authorization: Bearer $RESEND_API_KEY` and body `{from, to, subject, html}`.

## Definition of done (mandatory checks)

1. Two or more sources in Cognee: `context` (data cards, metrics, policies),
   `incidents` (INC-0 seed), plus `standing_orders` and `lessons`.
2. Every tick, investigation and question calls `recall` at runtime.
3. Fresh start: a lesson taught before the restart changes the action after
   it.
4. `entire enable` ran before the first agent change, checkpoints are pushed,
   and there is a decision record in `docs/decisions/`.
5. Load-bearing: with memory off, the agents pause everything on a tracking
   outage. With memory on, they open a ticket and call instead.
