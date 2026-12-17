# Real data to try AgentAct on

AgentAct ships with SYNTHETIC demo data. These public datasets let you watch, chart
and set standing orders on real numbers instead. Connections are in
[`config/connections.example.yaml`](../config/connections.example.yaml); check any one with
`python -m agentact.cli doctor <name>`.

| Dataset | What it is | How you reach it | What you can ask for |
|---|---|---|---|
| **Criteo attribution** | 30 days of real display-ad traffic: 16.5M impressions, 675 campaigns | `cli load-public criteo` into your databases (Docker does it for you) | the ad metrics: CPA, CPC, CPM, CTR, CVR, ROAS, by campaign or day |
| **NYC taxi trips** | 3 million New York taxi trips, Jul to Sep 2015 | `nyc_taxi` connection, no sign-up | trips, fares, tips, distance, passengers; by neighborhood, payment type, drop-off, hour |
| **UK house prices** | 31 million property sales in England and Wales, 1995 to 2026 | `uk_house_prices` connection, no sign-up | sales and prices; by town, property type, county, district, new build, tenure |
| **Google Analytics 4 sample** | Google Merchandise Store web analytics, Nov 2020 to Jan 2021 (obfuscated) | BigQuery public dataset, `bigquery` connection | conversions and revenue by channel; no ad spend |
| **ClickHouse playground** | 100+ public datasets: Yandex.Metrica web analytics, GitHub events, Stack Overflow and more | `clickhouse_playground` connection, no sign-up | whatever AgentAct maps (an LLM proposes the mapping from the schema) |

All of them are replayed hour by hour as if live (below). Criteo, the taxi trips and the house
prices also come with their mapping, so connecting needs no LLM.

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
it: it starts 14 days into the data (`REPLAY_HISTORY_DAYS` in `.env`), or 30 days before its end
for longer data (`REPLAY_RUNWAY_DAYS`), treats the newest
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
  `load-public` loaded (it finds `dataset_info`); `nyc_taxi` and `uk_house_prices` say
  `replay: on`. Your own live data never replays unless you set `replay: on` on its
  connection; `replay: off` turns it off.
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

## Any business data: the taxi trips and the house prices

AgentAct isn't only for ads. A mapping names the data's own measures (things to add up),
breakdowns (things to group by) and what its entity is called; every measure gets a total and
an average metric, and you can define more from them (*"define tip rate as tips divided by
fare"*). Ad metrics (CPA, ROAS...) only show where spend, clicks and conversions are mapped.

`nyc_taxi` and `uk_house_prices` read ClickHouse's public demo server (nothing to sign up for)
and carry their mapping in their preset:

| | `nyc_taxi` (`nyc_taxi.trips_small`) | `uk_house_prices` (`uk.uk_price_paid`) |
|---|---|---|
| one row is | a trip (`pickup_datetime`) | a sale (`date`, a DATE column) |
| entity | neighborhood (`pickup_ntaname`) | town |
| measures | trips (rows), fare, tips, amount (total paid), distance, passengers | sales (rows), price |
| breakdowns | payment type, drop-off neighborhood | property type, county, district, new build, tenure |
| replay | the last 30 days of Jul–Sep 2015 | the last 30 days before the newest sale |

Try *"use nyc_taxi"*, then *"show average fare and trips by neighborhood for the last day"*,
*"show tips by payment type for the last week, compared with the week before"* or *"alert me if
any neighborhood's average fare goes above $40 over 24 hours"*. On the house prices: *"average
price by property type for the last 30 days"*, *"sales by day"*.

Read them with care: the taxi times are New York local time, read as UTC; the house prices
arrive monthly, so the newest weeks are thin; both are big, and the playground answers in about
a second and a half. The playground also runs each kind of query at most 20 times an hour, so
these presets keep answers for 10 minutes (`cache_seconds`) and move the replay every 200
seconds rather than on every tick (`replay_every_seconds`); asking for the next hour still moves
it at once, but many quick asks can use up the hour's quota (the timeline says so). AgentAct only queries them on ClickHouse's server; it copies neither. Sources:
NYC Taxi and Limousine Commission trip records (NYC Open Data), and HM Land Registry Price Paid
Data (Open Government Licence v3.0: contains HM Land Registry data © Crown copyright and database
right).

Your own data works the same way: say *"use <connection>"* and the LLM proposes a mapping from the
schema (only columns that exist are kept; a DATE time column is detected), or put a `mapping:`
in the connection's preset. Correct it by voice: *"fare is the total_amount column"*, *"measure
riders is passenger_count"*, *"breakdown vendor is the vendor_id column"*.

## ClickHouse playground

`clickhouse_playground` reads the same public server with all its datasets (NYC taxi, UK prices,
Yandex.Metrica). Saying *"use clickhouse_playground"* asks the LLM to pick a table and map it.
