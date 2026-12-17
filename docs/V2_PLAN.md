# AgentAct v2: from the hackathon demo to a product anyone can clone

**Goal.** Point AgentAct at your own ad data (Meta, Google, YouTube ads, sales), say
what to watch, and let the agent team monitor it, alert you, and pause what is
burning money, with every definition kept as editable memory in Cognee and
everything doable by voice. Clone the repo, connect, talk.

Built on the `v2` branch; `main` stays as the hackathon submission until it is merged.

## Design (what stays the same)

- **The warehouse holds the numbers; Cognee holds the meaning.** v2 makes the
  "meaning" side much bigger: connections, table/column mappings, metric
  definitions, dashboards and orders are all Cognee records the owner edits by
  voice or text. Nothing about a customer's data is hard-coded.
- **Rules run as SQL compiled from memory**, never as an LLM reading rows
  (decision 001, checkpoint `01M9XVH25NZDD8ND3WXPSQC510`).
- **Five agents, one memory.** Intake learns new intents (connect, define a
  metric, map a column, define a chart); Watcher, Investigator, Guard and Actor
  work on whatever source is connected.

## Architecture

```
 voice / text / UI ─► Intake ─► Cognee: connections · semantics · metrics · views · orders · lessons · incidents
                                   ▲ recall at runtime
 Watcher ─► compile order + semantic metric ─► SQL ─► Source (MCP server | Postgres | DuckDB demo)
 Investigator / Guard (memory) ─► Actor ─► actions via MCP tools (pause_campaign on the ad platform) · email · call
```

- **Sources** (`agentact/sources/`): one interface, `schema()` and `query(sql)`
  (read-only, checked with `sqlglot`), plus optional `actions()`.
  - `duckdb`: the built-in synthetic demo.
  - `mcp`: any MCP server, over stdio or streamable HTTP. You name the tool
    that runs SQL (the official Postgres MCP server's `query`, Supabase's
    `execute_sql`, BigQuery MCP, ...), and the tools that act (`pause_campaign`).
  - `postgres`: direct, for people without an MCP server (a read-only role is recommended).
- **Bundled reference MCP server** (`agentact/mcp_servers/ads_sql.py`): wraps
  any Postgres or DuckDB database holding ad data and exposes `list_tables`,
  `describe_table`, `query` (read-only) and `pause_campaign`. Used for tests
  and as a template; real users swap in their platform's MCP server.
- **Semantic layer in Cognee**: a `semantics` dataset with records like
  `TABLE MAPPING ad_insights: time=date, entity=campaign_id, channel=platform, spend=spend, ...`
  and `METRIC cpm v2: SUM(spend) / NULLIF(SUM(impressions),0) * 1000`. On connect,
  the LLM proposes mappings from the schema, and the owner confirms or edits
  them by voice. The Watcher compiles orders for any metric (CPA, CPM, CTR,
  ROAS, sales) against the mapped table.
- **Views**: "show CPM by channel for the last 7 days as a bar chart" becomes a
  VIEW record in Cognee, and the UI renders it from SQL compiled the same way.

## Security model

1. **Login.** `AGENTACT_ADMIN_TOKEN` gates the UI and every mutating endpoint
   (a session cookie after login; `Authorization: Bearer` for scripts). A
   public read-only demo mode is explicit (`AGENTACT_PUBLIC_DEMO=true`).
2. **Secrets never enter memory.** Connection records in Cognee hold a name and
   an env-var reference (`dsn_env: ADS_DB_URL`), never the credential itself.
3. **Read-only by construction.** All agent SQL is parsed with `sqlglot`, and
   only single SELECT/WITH statements pass. Postgres sessions also run with
   `default_transaction_read_only = on`. Use a read-only database role.
4. **Writes are actions, not SQL.** Pausing goes through named MCP tools or
   the platform API, behind Guard (approval for brand, bulk, or anything a
   lesson flags), and every step is logged in `actions_log`.
5. **Webhooks** need a shared secret (constant-time compare). Input-length
   limits, CORS locked to the app origin, and a rate limit on the LLM endpoints.
6. Pinned dependencies, plus a Snyk scan in CI.

## Phases (each one ships, with a commit and its check)

| # | Builds | Check |
|---|--------|-------|
| A | Login token, protected endpoints, public-demo flag | unauthenticated POST /inject returns 401; the UI login works |
| B | Source interface; MCP source; bundled `ads_sql` MCP server; a multi-channel sample DB (Meta, Google, YouTube) in Postgres | `cli connect` over MCP lists tables and runs a read-only query; writes are refused |
| C | `semantics` dataset; the LLM proposes mappings on connect; voice intents `define_metric`, `map_column` | "define CPM as spend per thousand impressions" changes the SQL the Watcher runs, after a restart |
| D | Watcher, Investigator and Actor on any source; pause via MCP tool | on the Postgres sample over MCP, a CPA order trips and pauses through `pause_campaign` |
| E | UI connect panel (pick MCP/Postgres/demo, test, map) and voice-defined charts | connect, map and chart without editing a file |
| F | Packaging: README quickstart, docker-compose (app + Postgres sample), LICENSE, CI with tests and Snyk | a fresh clone runs with `docker compose up` |

## Next: call mode (phases I to M)

Describe a dashboard on a client call, a board meeting or a team call, and the
agent builds it live from the semantic layer. A pasted transcript, the browser
mic or meeting-tab audio, and a meeting bot all feed one pipeline. Per-call
roles (owner, analyst, guest) decide who can change definitions and who
approves actions. Full plan: [CALL_MODE_PLAN.md](CALL_MODE_PLAN.md).

| # | Builds | Check |
|---|--------|-------|
| I | (built) Semantic layer foundation: metric units and synonyms, resolver, threshold normalization ("2%" → 0.02), View v2 (several metrics, filters, flag, previous period), 35 days of demo history | "Show spend and conversions by channel, last 30 days. Flag anything under 2%" makes one view, with the low-CVR channel flagged in SQL |
| J | Calls, roles and presets; pasted transcripts; Listener agent; D-n dashboards; placeholder tiles (built) | a sample client-call transcript builds D-1; a guest's redefinition stays a proposal |
| K | Live mic and meeting-tab audio, cut at each pause; fast semantics (kept in the process, call charts written in the background) (built) | the tile appears within about 5 s of the chunk closing (measured: about 3–4 s after the sentence ends) |
| L | Meeting-bot webhook with speaker names | roles apply per named speaker |
| M | Promote call definitions, flag → watch, action requests behind approval, `meetings` memory, recap email | after a restart, the last call's dashboard can be recalled; a guest's action waits for the owner |

## Out of scope for now

Our own OAuth apps for Meta, Google and YouTube Ads. Users connect those
through MCP servers they already run (or the platform's own MCP), and
AgentAct calls the tools. Multi-tenant hosting comes later.
