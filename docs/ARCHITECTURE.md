# AgentAct architecture

## 1. The picture

```
 YOU ── voice (ElevenLabs widget / phone) ─┐
     ── Slack (alerts + Approve/Reject) ───┤        ┌──────────── one Cognee graph (meaning + memory) ────────────┐
     ── web UI (timeline, inject, approve) ─┤        │ standing_orders · lessons · incidents · context · checkpoints │
                                           ▼        └──────▲───────────▲────────────▲───────────▲────────────────┘
                                      ┌─────────┐   writes │    reads  │      reads │     reads │ writes incidents
                                      │ Intake  │──────────┘           │            │           │
                                      └─────────┘                ┌─────┴───┐  ┌─────┴──────┐ ┌──┴────┐  ┌───────┐
   timer / POST /tick ──────────────────────────────────────────►│ Watcher │─►│Investigator│►│ Guard │─►│ Actor │
                                                                 └────┬────┘  └─────┬──────┘ └───────┘  └───┬───┘
                                                                      │ SQL         │ SQL + AIsa             │ pause/resume, log,
                                                                      ▼             ▼                        ▼ Slack, call, email
                                                               ┌────────────── Hotdata (numbers) ──────────────┐
                                                               │ campaigns · campaign_hourly · actions_log     │
                                                               └───────────────────────────────────────────────┘
```

## 2. Hotdata tables (database `agentact`, schema `public`)

Declare the keys when you create the database. Each key is a single
surrogate column.

| Table | Key | Columns |
|-------|-----|---------|
| `campaigns` | `campaign_id` | campaign_id, name, channel (meta/google), objective (brand/prospecting/retargeting), status (active/paused), daily_budget, keyword (for the AIsa check), owner |
| `campaign_hourly` | `row_id` (`campaign_id|hour_ts`) | row_id, campaign_id, hour_ts (timestamp, UTC), spend, impressions, clicks, conversions, revenue |
| `actions_log` | `action_id` | action_id, ts, agent, action_type, campaign_id, status (proposed/needs_approval/approved/rejected/done/failed), reason, order_id, lesson_id, incident_id, approved_by, channel |

Writes happen in exactly three functions in `warehouse.py`: `pause_campaign`,
`resume_campaign` and `log_action`. Each is a keyed upsert of a one-row
parquet file. LLM-written SQL can only read.

## 3. Cognee datasets: what each agent remembers

| Dataset | Holds | Written by | Read by |
|---------|-------|------------|---------|
| `context` | Metric definitions and SQL, policies, campaign facts, data cards (SYNTHETIC label) | load-memory | everyone |
| `incidents` | INC-0 seed (a past brand-pause mistake) plus every new incident with diagnosis, actions and outcome | load-memory, Actor | Investigator, Guard, Intake |
| `standing_orders` | Orders and constraints you dictate | Intake | Watcher, Guard, Intake |
| `lessons` | Corrections and lessons you teach | Intake | Investigator, Guard |
| `checkpoints` | The Entire decision excerpt and its ID | P5a | Intake (questions) |
| sessions | Per-channel conversation (`session_id`) | Intake | Intake; `improve` bridges it |

### Memory records (human text plus JSON, so both people and code can use them)

```
STANDING ORDER SO-1 · v1 · effective_from 2026-12-15T21:05:00Z · status active
Said by: owner via voice (session el_abc123)
Words: "If any campaign's CPA goes above $40 over the last two hours, pause it and message me on Slack."
JSON: {"id":"SO-1","kind":"order","metric":"cpa","scope":{"status":"active"},"window_hours":2,
       "op":">","threshold":40,"actions":["pause_campaign","slack_alert"],"approval":"policy"}
```

```
LESSON L-1 · effective_from 2026-12-15T21:20:00Z · learned from incident INC-2
Said by: owner on a phone call (conversation el_def456)
Pattern: conversions = 0 on ALL active campaigns in the same window while clicks stay normal.
Meaning: tracking (pixel / conversion API) is broken, not campaign performance.
Do: do NOT pause. Open a tracking ticket (email) and call the owner.
Overrides: SO-1 pause action while this pattern holds.
JSON: {"id":"L-1","kind":"lesson","pattern":"all_active_zero_conversions_clicks_normal",
       "forbid":["pause_campaign"],"do":["ticket_email","phone_call"]}
```

```
INCIDENT INC-2 · 2026-12-15T21:18:00Z · order SO-1 tripped
Evidence: 4/4 active campaigns, conversions 0 for the last 2h, clicks within 10% of baseline.
Diagnosis: tracking (confidence high), lessons applied: none.
Actions: pause x4 proposed → Guard: needs approval (bulk + brand per INC-0) → owner said no and taught L-1.
Outcome: nothing paused; ticket sent.
```

### Data card template (the `context` dataset)

```
DATA CARD · table campaign_hourly · SYNTHETIC demo data
Source: agentact.simulate (seed 42), modeled on Meta/Google Ads hourly exports.
Grain: one row per campaign per hour (UTC). Range: <from> to <to>. Rows: <n>.
Conversions = platform-reported conversion events (pixel / conversion API), so a
tracking break shows up as zero conversions while clicks continue.
CPA = spend / conversions over the window; undefined (treated as a breach) when spend > 0 and conversions = 0.
Owner: growth team (demo).
```

## 4. Tick flow (the agent team)

1. **Watcher:** `recall("active standing orders and constraints", datasets=[standing_orders])`.
   It keeps the newest version of each ID and compiles each order into SQL with
   `orders.py`. The metric SQL comes from `context`. Compiled SQL is cached by
   order ID and version. The Watcher runs the SQL and emits a Breach for each
   campaign that trips, unless that order and campaign are inside the
   30-minute cooldown in `actions_log`.
2. **Investigator:** recalls `incidents`, `lessons` and `context` for the
   breach, then runs diagnostic SQL:
   - How many active campaigns are breaching?
   - Are clicks normal?
   - Are conversions at zero?

   For a single-campaign spike it also runs the AIsa market check: today's
   real CPC for the campaign keyword, compared with our CPC. It returns a
   Diagnosis with evidence, the lessons it applied, similar incidents, and the
   actions it proposes.
3. **Guard:** recalls constraints, policies, lessons and INC-0. For each
   proposed action it returns `allow`, `needs_approval` or `block`, with
   reasons. The policies come from memory (`config/metrics.md`):
   - brand campaigns need approval
   - any action on 2 or more campaigns needs approval
   - a lesson can forbid an action
4. **Actor:** runs the allowed actions. It sends approval requests through
   Slack buttons, the web UI or a phone call. It logs every step to
   `actions_log` and writes an incident record to `incidents`.
5. **Bus:** every step appears on the UI timeline with its agent, what it
   recalled, the SQL it ran, and the decision.

**Memory off** (demo only): no recall at all. The team has no orders, lessons or
policies, so it falls back to the naive rule "pause anything over $40" in
`--dry-run` mode. This shows what an automation without memory would do.

## 5. Teach flow (self-improvement)

When you say a correction on any channel, Intake does the following:

1. Classifies it as a `lesson`.
2. Writes the L-n record.
3. Reads it back to you.
4. Saves it with `remember(dataset_name="lessons")` followed by
   `improve(dataset="lessons", session_ids=[sid])`.

It also writes the matching action as `rejected` with `lesson_id`, so the
history shows why. A thumbs-down on any timeline step calls
`cognee.session.add_feedback`, and the next `improve` picks it up.

## 6. Failure handling

| Failure | Behavior |
|---------|----------|
| Recall returns no orders | The Watcher logs "no standing orders on file" and does nothing. It never guesses. |
| Hotdata down | Reads come from the DuckDB copy and the timeline shows a warning. Writes are queued and retried. |
| SQL error | One retry using the engine message. After that, the investigation is marked "unknown" and nothing is acted on. |
| AIsa fails or is over budget | The market check is skipped and noted. |
| Slack, phone or email fails | The next channel is tried (Slack → email). The approval stays pending. |
| Cooldown | An order and campaign pair fires at most once every 30 minutes. |
| Bad secret or signature | 401, and nothing runs. |

## 7. Security (Snyk is 5% of the score)

- Secrets and phone numbers live only in `.env`.
- Read-only SQL for every LLM-facing tool.
- Exactly three narrow write functions.
- Webhook secret and Slack signature checks.
- Input length limits.
- Pinned dependencies.
- A Snyk scan with fixes before you submit.

## 8. Long-term path

1. **Real connectors:** Meta Marketing API, Google Ads, GA4, Shopify. The
   same orders run on real spend.
2. **More scenarios on the same engine:**
   - inventory below its reorder point → a supplier order
   - a data pipeline goes stale → page the owner
   - AI share of voice drops (AIsa) → a content brief
3. **Multi-tenant:** prefix datasets per workspace, with a session per user.
4. **Evals:** every lesson becomes a regression case
   (`evals/cases.yaml`), and the false-alarm rate is tracked weekly.
5. **Meetings:** a Recall.ai bot in Slack huddles that takes standing orders
   spoken in the meeting.
