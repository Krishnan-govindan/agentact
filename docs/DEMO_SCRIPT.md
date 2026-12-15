# AgentAct demo: 3 minutes, plus the submission summary

**One-liner:** *Say it once. AgentAct watches your data, acts on your behalf,
and remembers what you taught it.*

This is the script for the build as shipped: DuckDB warehouse, the web UI with
the browser mic, approvals in the UI, and Slack and phone as timeline stubs
unless their keys are in `.env` (email is real once `RESEND_API_KEY`,
`ALERT_EMAIL_FROM` and `ALERT_EMAIL_TO` are set).

## Before going on stage

```sh
.venv/bin/python -m agentact.cli reset          # server stopped
.venv/bin/python -m agentact.cli load-memory    # about 1 minute
.venv/bin/python -m agentact.server             # open http://localhost:8080 in Chrome
```

After that, orders and lessons hold only placeholders, and INC-0 plus the
checkpoint are in memory. (With the server already running, click **Reset** and
call `POST /load-memory` instead.) Have `entire checkpoint explain
01M9XVH25NZDD8ND3WXPSQC510` ready in a second terminal.

## The run

| Time | You do / say | Judges see | Criterion |
|------|--------------|------------|-----------|
| 0:00 | "Ad budgets burn while nobody's watching, and dumb automation makes it worse: it pauses everything when tracking breaks." | The problem | Impact |
| 0:15 | **Mic** (or type): "If any campaign's CPA goes above $40 over the last two hours, pause it and message me on Slack." | Intake reads the rule back; "saved to memory SO-1" on the timeline; SO-1 appears in the "from memory" panel | Cognee depth |
| 0:35 | Click **Inject: CPA spike** | Watcher trips SO-1 on Meta prospecting (SQL shown) → Investigator: one campaign, clicks normal, "it's us, not tracking" → Guard: allowed → Actor pauses it and alerts | Multi-agent, actions |
| 1:00 | **Reset**, then **Inject: tracking outage** | All 4 campaigns show "no conv". Proposal: pause 4 → Guard: **needs approval** (P-1 bulk; INC-0 brand). Approval cards appear; the phone-call stub shows the question | Memory changes the action |
| 1:20 | Say: "No. When every campaign drops to zero conversions at the same time, that's broken tracking, not performance. Don't pause anything; open a tracking ticket and call me." | L-1 is read back, the 4 pending pauses are rejected citing L-1, "saved to memory L-1" | Memory that learns |
| 1:45 | **Stop the server (Ctrl-C) and start it again** in front of them. Reload the page, **Reset**, **Inject: tracking outage** | Investigator recalls L-1 and applies it → Guard blocks the pauses → ticket email + call: "Looks like tracking again, the same pattern you taught me in L-1." Nothing paused | Mandatory 3 |
| 2:10 | Flip **Memory OFF**, then **Inject: tracking outage** | "MEMORY OFF: no recall" → DRY RUN "would pause 4 campaigns, including brand" | Load-bearing |
| 2:25 | **Graph** tab (lessons, then incidents) | The Cognee graph; nodes matched in the OWL ontology | Visible memory, ontology |
| 2:35 | Flip Memory ON. Say: "Why don't you let the AI read the data every tick, and which checkpoint shows that decision?" Then in the terminal: `entire checkpoint explain 01M9XVH25NZDD8ND3WXPSQC510` | It answers from the `checkpoints` dataset and names the ID. You tell the story: LLM right 3/3 but ~800 tokens and 1.7 s per tick; SQL 0.034 s, 0 tokens, exact numbers | Entire 15% + stretch |
| 2:55 | "Next: real Meta and Google connectors, then inventory and pipeline guards on the same engine." | Close | Impact |

**Timing notes:** a tick with a breach takes about 10 seconds (recall, diagnosis
and guard LLM calls). Saving an order or lesson to memory takes 10 to 20
seconds after the read-back; wait for "saved to memory" before restarting.

**Fallbacks:**

- If the mic fails, type the same text.
- If a tick seems stuck, click **Tick now**.
- The CLI runs the same team when the server is stopped (`cli tick`, `cli say`).

## Project summary (for the submission form)

- **Name:** AgentAct. Say it once; it watches your data and acts for you.
- **Track:** 3, Multi-Agent Teams With Shared Memory.
- **Problem:** Ad spend leaks between dashboard checks. Rule-based automation
  can't tell a bad campaign from broken tracking, so it either misses
  problems or pauses everything. People re-explain the same context after
  every incident.
- **Agents:** Intake, Watcher, Investigator, Guard and Actor share one Cognee
  graph.
- **Data:** synthetic campaign metrics (clearly labeled) in DuckDB; the
  numbers stay in the warehouse and are read with SQL.
- **Cognee datasets:** context (metrics, policies, data cards), incidents
  (seeded with INC-0), standing_orders, lessons, checkpoints, plus sessions.
- **Runtime memory:** every tick recalls the standing orders and metric
  definitions. Every breach recalls incidents, lessons and policies. Lessons are
  written with `remember` + `improve`, and they change the next action after a
  restart. With memory off, the team would pause everything, brand included.
- **Actions:** pause and resume campaigns, approvals in the web UI, a tracking
  ticket email via Resend, Slack alerts and an ElevenLabs phone call (stubs
  until their keys are set).
- **Entire:** decision checkpoint `01M9XVH25NZDD8ND3WXPSQC510`, "rules compile
  to SQL; the LLM parses and diagnoses" (docs/decisions/001-rules-as-sql.md).
  It is loaded into Cognee, so the app explains its own build.
- **Bonus:** memory that learns, multi-agent shared memory, agent actions,
  visible memory and graph, ontology, and the app explains its own
  development.
