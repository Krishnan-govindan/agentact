# Real data to try AgentAct on

AgentAct ships with SYNTHETIC demo data. These public datasets let you watch, chart
and set standing orders on real numbers instead. Connections are in
[`config/connections.example.yaml`](../config/connections.example.yaml); check any one with
`python -m agentact.cli doctor <name>`.

| Dataset | What it is | How you reach it | Fits the ad metrics |
|---|---|---|---|
| **Criteo attribution** | 30 days of real display-ad traffic: 16.5M impressions, 675 campaigns | `cli load-public criteo` into your databases (Docker does it for you) | spend, impressions, clicks, conversions, revenue: CPA, CPC, CPM, CTR, CVR, ROAS |
| **Google Analytics 4 sample** | Google Merchandise Store web analytics, Nov 2020 to Jan 2021 (obfuscated) | BigQuery public dataset, `bigquery` connection | conversions and revenue by channel; no ad spend |
| **ClickHouse playground** | NYC taxi trips, UK house prices, Yandex.Metrica web analytics, GitHub events and more | `clickhouse_playground` connection, no sign-up | not ad data: for exploring until metrics can be defined on any table |

## With Docker

`docker compose up --build` starts Postgres and ClickHouse, downloads Criteo's file once (kept
in a volume) and loads it into both and into DuckDB and SQLite files, with a read-only user
`agentact_ro` that the app's connections use. Add `--profile mysql` for MySQL and MariaDB,
`--profile sqlserver` for SQL Server (set `MSSQL_ACCEPT_EULA=Y` in `.env` only after accepting
Microsoft's license; it runs emulated on Apple Silicon), or `--profile all`. Then:

```sh
docker compose exec app python -m agentact.cli doctor all
```

Google's Toolbox (BigQuery, Snowflake, Spanner) ships for linux/amd64 only, so on Apple Silicon
run AgentAct outside Docker for those connections.

## Criteo attribution (the ad dataset)

Source: [criteo/criteo-attribution-dataset](https://huggingface.co/datasets/criteo/criteo-attribution-dataset).
License **CC BY-NC-SA 4.0**: non-commercial use, share-alike, cite
*Diemert, Meynet, Galland, Lefortier, "Attribution Modeling Increases Efficiency of Bidding
in Display Advertising", AdKDD 2017*. AgentAct downloads it at load time (653 MB, checked
against its published sha256) into `data/raw/` and never commits it.

```sh
export AGENTACT_RO_PASSWORD=ChooseOne2026x     # 12+ letters and digits, mixed case
python -m agentact.cli load-public criteo \
  --into duckdb://$PWD/data/public/criteo.duckdb \
  --into sqlite://$PWD/data/public/criteo.sqlite \
  --into "postgres://postgres@localhost:5432/criteo?password_env=PGPASSWORD" \
  --readonly-user agentact_ro
```

Targets: `duckdb://`, `sqlite://`, `postgres://`, `mysql://`, `mariadb://`, `clickhouse://`,
`sqlserver://` (MySQL and SQL Server need `pip install -r requirements-data.txt`). Put
passwords in env vars with `?password_env=VAR`. `--readonly-user` also creates a user that
can only SELECT the data: point AgentAct's connection at that user.

**What you get** (table names: `criteo.ad_hourly` in Postgres, MySQL, MariaDB, ClickHouse and
SQL Server; `main.ad_hourly` in DuckDB; `ad_hourly` in SQLite), one row per campaign per hour:

| Column | Meaning |
|---|---|
| `event_hour` | the hour (UTC). The 30 days are placed so they end in the hour before loading |
| `campaign_ref` | `criteo_<campaign id>`; names, status and channel are in `campaigns` |
| `impressions`, `clicks` | displays shown, displays clicked |
| `spend` | what Criteo paid for the displays |
| `conversions` | orders attributed to Criteo, each counted once, at its last attributed impression |
| `revenue` | cost-per-order earned on those orders |

`dataset_info` holds the source, license, citation and these notes in the database itself,
and tells AgentAct to replay the data (below).

Read the numbers with these in mind:

- **Not real currency.** Criteo transformed the prices; AgentAct scales spend and revenue by
  1000 so they read in whole units. Overall CPA is about 20, CPC 0.81, CPM 293, ROAS 4.1.
- **Rates are inflated.** Criteo sub-sampled the traffic (CTR is 36%). Compare campaigns with
  each other, not with industry benchmarks.
- **Orders are sparse.** Most campaigns get an attributed order only every few hours. Over two
  hours their CPA is undefined (spend, no orders), which counts as over a CPA limit, so
  "CPA above 40 over two hours" trips about 420 of 675 campaigns. Use 24 hours or more:
  over 24 hours, about 110 campaigns have a CPA above 40.

### Replay: old data that behaves live

Criteo's month is history, but standing orders watch "the last two hours". So AgentAct replays
it: it starts 14 days into the data (`REPLAY_HISTORY_DAYS` in `.env`), treats the newest
replayed hour as the last full hour, and brings the next hour on every watcher tick (every
`WATCH_INTERVAL_SECONDS`, 20 by default) and on every *"ingest some data"* (the **Next replayed
hour** button). Orders, charts, the campaigns table and the Investigator all see the data up to
that hour and nothing after it; chart times are shifted to today's clock. At the end of the
data the replay starts over. The UI labels it **REPLAYED real data** with the hour it is on.

- Nothing in the database changes: the replay is in the SQL AgentAct writes. "Now" for a
  replayed connection is worked out in UTC by AgentAct, not taken from the database clock.
- Where it is: `python -m agentact.cli replay postgres` (`--restart` starts it over; safe
  while the server runs). The web endpoint `POST /replay` takes
  `{"action": "next", "hours": 6}` or `{"action": "restart"}`.
- Which connections replay: `replay: auto` (the default) replays only data that
  `load-public` loaded (it finds `dataset_info`). Your own live data never replays unless you
  set `replay: on` on its connection; `replay: off` turns it off.
- "Tick now" re-checks the current hour without moving the replay.

Then, in AgentAct: say *"use postgres"* (or duckdb, sqlite, ...), confirm the proposed mapping,
and try *"show spend and CPA by day for the last 30 days"* or *"if any campaign's ROAS drops
below 1 over 24 hours, alert me"*.

## Google Analytics 4 sample on BigQuery

`bigquery-public-data.ga4_obfuscated_sample_ecommerce.events_*` is real (obfuscated) web
analytics. Set `BIGQUERY_PROJECT` (a free BigQuery sandbox project works; queries are billed
to it and the preset caps each at 10 GiB) and run `cli doctor bigquery` to read its schema.

Its events are nested and timestamped in microseconds, so map a view instead of the raw
tables. Create one in your own project (this also moves the sample's last day to yesterday,
so "the last 30 days" has data):

```sql
CREATE SCHEMA IF NOT EXISTS agentact;
CREATE OR REPLACE VIEW agentact.ga4_hourly AS
SELECT
  TIMESTAMP_ADD(TIMESTAMP_TRUNC(TIMESTAMP_MICROS(event_timestamp), HOUR), INTERVAL
    TIMESTAMP_DIFF(TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY), TIMESTAMP '2021-02-01', HOUR) HOUR) AS event_hour,
  COALESCE(traffic_source.medium, '(none)') AS channel,
  COALESCE(traffic_source.name, '(direct)') AS campaign_ref,
  COUNTIF(event_name = 'session_start') AS sessions,
  COUNTIF(event_name = 'view_item') AS item_views,
  COUNTIF(event_name = 'purchase') AS purchases,
  SUM(IF(event_name = 'purchase', ecommerce.purchase_revenue_in_usd, 0)) AS revenue
FROM `bigquery-public-data.ga4_obfuscated_sample_ecommerce.events_*`
GROUP BY 1, 2, 3;
```

Then set `BIGQUERY_DATASETS=<your-project>.agentact` and map `conversions = purchases`,
`revenue = revenue`, and, if you like, `clicks = item_views` and `impressions = sessions`.
There is no ad spend, so CPA and ROAS charts stay placeholders. (Not yet run end to end
here: it needs a Google Cloud account.)

## ClickHouse playground

`clickhouse_playground` needs nothing: it reads ClickHouse's public read-only demo server.
Its datasets are not ad data, so the ad mapping will not fit them; they are for checking the
connection and, later, for metrics defined on any table.
