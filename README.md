# AgentAct

**Say it once; it watches your ad data and acts for you.**

Connect AgentAct to your ads database (Meta, Google and YouTube ads, sales)
through MCP or Postgres. Tell it, by voice or text, what to watch and what
each number means. A team of five agents that share one Cognee memory then
monitors CPA, CPM, CTR, ROAS and sales, alerts you, and pauses what is
burning money, asking first when a policy or a lesson says so. Definitions,
mappings, dashboards, orders and lessons are all memory you can change by
talking to it.

- **Live:** https://agentact-web-production.up.railway.app (synthetic data; memory persists on a Railway volume)
- **Entire decision checkpoint:** `01M9XVH25NZDD8ND3WXPSQC510` ([why rules compile to SQL](docs/decisions/001-rules-as-sql.md))
- **Plan and roadmap:** [docs/V2_PLAN.md](docs/V2_PLAN.md)

## Quick start

**Docker (app, a sample multi-channel ads database, and real ad data in four databases):**

```sh
cp .env.example .env    # set OPENAI_API_KEY, LLM_API_KEY (same key), AGENTACT_ADMIN_TOKEN,
                        #     POSTGRES_PASSWORD, AGENTACT_RO_PASSWORD
docker compose up --build
```

Open http://localhost:8080, sign in with your admin token, click **Connect**
on `ads_mcp` (or say "use ads_mcp"), then say *"If any campaign's CPA goes
above $40 over the last two hours, pause it and email me."* For real data, see
[Play with real data](#play-with-real-data).

**Local (Python 3.12):**

```sh
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt --overrides overrides.txt
cp .env.example .env                       # keys as above
.venv/bin/python -m agentact.cli reset     # built-in SYNTHETIC demo data
.venv/bin/python -m agentact.cli load-memory
.venv/bin/python -m agentact.server        # http://localhost:8080
```

## Connect your data

Connections live in `config/connections.yaml`; copy
[`config/connections.example.yaml`](config/connections.example.yaml). Only an
admin edits this file: an MCP connection starts a process, so voice and
memory can choose a connection but can never define one. Secrets come from
`.env` through `${VAR}`.

```yaml
connections:
  ads_mcp:                       # any MCP server that runs SQL
    type: mcp
    transport: stdio             # or http, with url: and headers:
    command: python
    args: ["-m", "agentact.mcp_servers.ads_sql"]
    env: {ADS_DB_URL: "${ADS_DB_URL}"}
    tools: {query: query, list_tables: list_tables, describe_table: describe_table}
    actions: {pause_campaign: pause_campaign, resume_campaign: resume_campaign}
  ads_postgres:                  # or straight to Postgres (use a read-only role)
    type: postgres
    dsn_env: ADS_DB_URL
```

- **MCP servers:** anything that exposes a SQL tool works, such as the
  official Postgres server's `query`, Supabase's `execute_sql` or a BigQuery
  server. Ad-platform MCP servers that expose pause tools plug into `actions:`.
  [`agentact/mcp_servers/ads_sql.py`](agentact/mcp_servers/ads_sql.py) is a
  small reference server.
- **Mapping:** when you say "use ads_mcp", AgentAct reads the schema and
  proposes which columns mean spend, impressions, clicks, conversions, revenue,
  time, campaign, channel and objective. The mapping is saved in Cognee; fix
  any of it by voice.
- **Any business data:** a mapping can name its own measures, breakdowns and
  entity instead (trips, fares and tips by neighborhood; sales and prices by
  town). Each measure gets a total and an average metric, you define more by
  voice, and the ad metrics appear only where ad measures are mapped.
- **Dialects:** orders and charts are written once and compiled with `sqlglot`
  for each database, with the time functions fixed where sqlglot gets them wrong.
  CI checks that Postgres, MySQL, MariaDB, ClickHouse, DuckDB and SQLite give the
  same answers.

## Play with real data

AgentAct can watch real ad traffic instead of the synthetic demo: 30 days of
display ads from Criteo (16.5M impressions, 675 campaigns), loaded into the
databases you choose and **replayed hour by hour**, so standing orders and
alerts behave as if the data were live.

```sh
cp .env.example .env                           # POSTGRES_PASSWORD, AGENTACT_RO_PASSWORD, your keys
docker compose up --build                      # Postgres, ClickHouse, DuckDB and SQLite
docker compose --profile mysql up --build      # ... plus MySQL and MariaDB
docker compose exec app python -m agentact.cli doctor all
```

The first run downloads Criteo's file once (653 MB) and loads it in about a
minute; AgentAct reads it as `agentact_ro`, a user that can only SELECT. Say
*"use postgres"* (or `clickhouse`, `duckdb`, `sqlite`, `mysql`, `mariadb`),
confirm the proposed mapping, then try:

- *"show spend and CPA by day for the last 14 days"*
- *"if any campaign's CPA goes above 40 over 24 hours, alert me"*
- *"ingest some data"*: the next replayed hour arrives and the agents check it

**Not ads?** `nyc_taxi` (3M New York taxi trips) and `uk_house_prices` (31M UK property
sales) need no Docker and no sign-up: say *"use nyc_taxi"*, then *"show average fare
and trips by neighborhood for the last day"* or *"alert me if any neighborhood's average
fare goes above $40 over 24 hours"*.

The header reads **REPLAYED real data** with the hour it is on. The replay
starts 14 days in, moves one hour per watcher tick and starts over at the end;
nothing in the database changes. Your own databases never replay unless you
set `replay: on`. Read the numbers with care: Criteo transformed the prices
(they are not real currency), sub-sampled the traffic (CTR is 36%) and most
campaigns get an order only every few hours, so use windows of 24 hours or
more. The data is CC BY-NC-SA 4.0 (non-commercial): AgentAct downloads it at
load time and never commits it. Details: [docs/DATASETS.md](docs/DATASETS.md).

**Connect any database.** [`config/connections.example.yaml`](config/connections.example.yaml)
has a read-only preset for each; `python -m agentact.cli doctor <name>` checks
one end to end and says how to fix it.

| Database | Connections | MCP server |
|----------|-------------|------------|
| Postgres, MySQL, MariaDB, SQL Server, SQLite | `postgres`, `mysql`, `mariadb`, `sqlserver`, `sqlite` | Bytebase DBHub |
| ClickHouse | `clickhouse`; public, no sign-up: `nyc_taxi`, `uk_house_prices`, `clickhouse_playground` | ClickHouse's `mcp-clickhouse` |
| DuckDB, MotherDuck | `duckdb`, `motherduck` | MotherDuck's server |
| BigQuery, Snowflake, Spanner | `bigquery`, `snowflake`, `spanner` | Google's MCP Toolbox |
| Supabase, Neon | `supabase`, `neon` | their hosted MCP servers |

Tested end to end through their MCP servers: Postgres, MySQL, MariaDB,
ClickHouse, DuckDB and SQLite. The others compile and parse but need an
account to test; SQL Server needs you to accept Microsoft's license first
(`MSSQL_ACCEPT_EULA=Y`, then `--profile sqlserver`). Google's Toolbox has no
Linux ARM build, so on Apple Silicon run AgentAct outside Docker for BigQuery,
Snowflake and Spanner. Also public: Google's GA4 sample on BigQuery (revenue by
channel, no ad spend).

## Talk to it

| You say | What happens |
|---------|--------------|
| "use ads_mcp" | switches the source, reads the schema, proposes and saves a mapping |
| "use nyc_taxi", then "show average fare and trips by neighborhood for the last day" | any business data: its own measures (fare, trips) and breakdowns (neighborhood, payment type) |
| "breakdown vendor is the vendor_id column" / "measure riders is passenger_count" | adds to the mapping of data that isn't ads |
| "conversions are the purchases column" | corrects the mapping (a new version in Cognee) |
| "define ROAS as revenue divided by spend" | adds or changes a metric, in business terms |
| "If any campaign's CPA goes above $40 over the last two hours, pause it and email me" | standing order SO-n |
| "alert me if sales drop below 3 in two hours on YouTube" | an order on `conversions <`, scoped to a channel |
| "show CPM by channel for the last 24 hours" | a chart on the Dashboards tab (a VIEW record) |
| "show spend and conversions by channel, last 30 days; flag anything under 2%" | one chart; "2%" resolves to CVR < 0.02 through the semantic layer and the flag is computed in SQL; an unknown metric becomes a placeholder until you define it |
| "actually make that 60 days and compare with the period before" | a new version of the same chart |
| "No. When every campaign drops to zero conversions at once, that's broken tracking; don't pause, open a ticket and call me" | lesson L-n; changes the next action, even after a restart |
| "What are you watching for me?" / "Why don't you let the AI read the data every tick?" | answers from memory and names its sources |
| "ingest some data" (demo) | a new synthetic hour arrives, then the agents check it |

Use the big mic (an ElevenLabs voice agent, with a recording fallback) or type.

## Calls: describe it on the call, the agent builds it live

Open the **Calls** tab, start a call (client call, board meeting or internal
call) and paste or upload what was said (`Name: words` lines, `.vtt` or `.srt`;
try [`data/sample_call.txt`](data/sample_call.txt)). The Listener agent picks
out the requests, resolves them through the semantic layer and builds the
call's dashboard chart by chart, showing who asked for each. Roles come from the
speaker label: anyone can ask for a chart; an analyst's metric definitions apply
to that call only; a guest's are kept as proposals; nothing is paused or changed
from a call. Transcripts stay in `data/calls/` on the server, never in memory.

**Listen live:** on a live call, "Listen to my mic" (you, or whoever you pick)
and "Listen to the meeting tab" (Chrome or Edge, with "Share tab audio" on) send
what is said at each pause, and the chart appears about 3–4 s after the
sentence ends. Each request in the feed shows how many seconds that took.
Meeting bots with speaker names are next
([docs/CALL_MODE_PLAN.md](docs/CALL_MODE_PLAN.md)).

## How it works

**The warehouse holds the numbers; Cognee holds the meaning and the memory.**
Thresholds are checked by deterministic SQL compiled from recalled orders,
metrics and mappings; an LLM never eyeballs rows to decide whether a rule
tripped.

| Agent | Does | Memory |
|-------|------|--------|
| Intake | parses orders, lessons, metrics, mappings, charts, connection choices; answers questions | writes `standing_orders`, `lessons`, `semantics` |
| Watcher | recalls orders and semantics, compiles SQL for the connected source, runs it | reads |
| Investigator | diagnostic SQL (one campaign or all? clicks normal?), matches lessons, diagnoses | reads `incidents`, `lessons`, `context` |
| Guard | allow / needs approval / block, from policies, incidents, constraints and lessons | reads |
| Actor | pauses through the source's action (MCP tool), emails, calls, logs, writes the incident | writes `incidents` |

Cognee datasets: `context` (metric policies, data cards), `incidents`,
`standing_orders`, `lessons`, `semantics` (connection, mappings, metrics,
views) and `checkpoints` (the Entire decision). With **Memory off**, the team
has no orders, lessons or policies and falls back to a clearly named naive
rule (`NO_MEMORY_BASELINE_ORDER`), always as a dry run: on a tracking outage
it would pause everything, brand included. With memory, it doesn't.

## Security

- **Login:** `AGENTACT_ADMIN_TOKEN` gates the UI and API, using a signed
  HttpOnly SameSite=Strict cookie or `Authorization: Bearer`.
  `AGENTACT_PUBLIC_DEMO=true` lets visitors drive the demo, while reloading
  memory and managing connections stay admin-only. LLM endpoints are rate-limited.
- **Read-only SQL:** every query is parsed with `sqlglot` per dialect and
  allowed only as a single SELECT. Postgres also runs in READ ONLY
  transactions with a timeout. The only writes are named actions (pause and
  resume), behind Guard and logged.
- **Safe definitions:** metric expressions and mappings are validated
  (whitelisted identifiers), so nothing said by voice becomes raw SQL or a
  command. Secrets stay in `.env`, never in memory or the repo.
- **Webhooks:** they need a shared secret, compared in constant time.
- **Dependencies:** pinned and scanned with Snyk (see below).

### Snyk scan (2026-12-15)

`snyk test` on the project venv found 17 issues before the fixes and 16 after
(2 critical, 6 high, 18 medium, 1 low, by vulnerable path). Fixed: `gunicorn`
23.0.0 → 27.0.0 via `overrides.txt` (Cognee pins `<24` but never imports it).
The rest have no patched release; each sits in a transitive dependency of
Cognee or LiteLLM that AgentAct's inputs don't reach (LiteLLM's proxy server
is never run; YAML is only `safe_load`ed from our own config). Snyk Code
(SAST) did not run: the organization had it disabled.

## Tests

```sh
uv pip install --python .venv/bin/python -r requirements-dev.txt --overrides overrides.txt
ADS_DB_URL=postgresql://... .venv/bin/python -m agentact.cli sample-db   # optional: enables the MCP test
.venv/bin/python -m pytest -q
```

CI (`.github/workflows/ci.yml`) runs the same suite with Postgres, MySQL,
MariaDB and ClickHouse services: the cross-database tests load the same rows
into each, plus SQLite and DuckDB, and every order, chart and replay query must
give the same answer. Point them at your own servers with `ADS_DB_URL`,
`MYSQL_TEST_URL`, `MARIADB_TEST_URL` and `CLICKHOUSE_TEST_URL`
([tests/warehouses.py](tests/warehouses.py)). `AGENTACT_LIVE_MCP=1` also runs
the real MCP servers (needs Node 22 and `uv`).

## Hackathon submission (Agentic AI Hackathon 2.0, Cognee + Entire)

- **Track 3:** Multi-Agent Teams With Shared Memory.
- **The demo** (built-in SYNTHETIC data): say SO-1, inject a CPA spike, and
  one campaign is paused. Then inject a tracking outage: the 4 pauses need
  approval. Teach L-1 and restart the server; the same outage now ends in a
  ticket and a call, with nothing paused. Memory off would pause all 4. See
  [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md).
- **Entire:** decision checkpoint `01M9XVH25NZDD8ND3WXPSQC510`. An LLM reading
  rows was right 3 of 3 times but cost about 800 tokens and 1.7 s per tick;
  SQL took 0.034 s and 0 tokens. The excerpt is in Cognee, so the app explains
  its own build.

## License

MIT, see [LICENSE](LICENSE).
