# AgentAct demo: 3 minutes, plus the submission summary

**One-liner:** *Say it once. AgentAct watches your data, acts on your behalf,
and remembers what you taught it.*

## Before going on stage

- Run `python -m agentact.cli reset` and `python -m agentact.cli load-memory`.
  After that, orders and lessons hold only placeholders, and INC-0 is in
  memory.
- Have these ready: the server running, the tunnel up, the widget loaded, the
  Slack channel open, your phone on the table with the ringer on, and
  `entire checkpoint explain <decision-id>` ready in a terminal.

## The run

| Time | You do / say | Judges see | Criterion |
|------|--------------|------------|-----------|
| 0:00 | "Ad budgets burn while nobody's watching, and dumb automation makes it worse: it pauses everything when tracking breaks." | The problem | Impact |
| 0:15 | **Voice:** "If any campaign's CPA goes above $40 over the last two hours, pause it and message me on Slack." | Intake reads the rule back. SO-1 appears in the "from memory" panel. | Cognee depth |
| 0:35 | Click **Inject: CPA spike** | Timeline: Watcher trips SO-1 on Meta prospecting → Investigator: one campaign only, clicks normal, AIsa says market CPC is flat, so "it's us, not the market" → Guard: allowed → Actor pauses it and posts to Slack with "how I computed this" | Multi-agent, actions |
| 1:05 | **Reset**, then **Inject: tracking outage** | All 4 campaigns show no conversions. Proposal: pause 4 → Guard: **needs approval**, because of the bulk policy and brand (it cites INC-0 from last month). **Your phone rings.** | Memory changes the action |
| 1:25 | On the call: "No. When every campaign drops to zero at the same time, that's broken tracking. Don't pause; open a ticket and call me." | Lesson L-1 is saved. Nothing gets paused. | Memory that learns |
| 1:45 | **Restart the server** in front of them. **Reset**, then **inject the outage again.** | Investigator cites L-1 → no pause → a tracking-ticket email and a short call: "Looks like tracking again, the same pattern you taught me at 1:25." | Mandatory 3 |
| 2:10 | Flip **Memory off**, then inject again (dry run) | "Would pause all 4 campaigns, including brand." | Load-bearing |
| 2:25 | **Graph** tab | L-1 → overrides → SO-1 → campaigns; INC-0 → brand | Visible memory, ontology |
| 2:35 | Voice: "Why don't you let the AI read the data every tick?" Then in the terminal: `entire checkpoint explain <id>` | It answers from the checkpoint and names its ID. You tell the story: what we tried, the real numbers, and the decision. | Entire 15% + stretch |
| 2:55 | "Snyk-clean. Next: real Meta and Google connectors, then inventory and pipeline guards on the same engine." | Close | Security, impact |

**Fallbacks:**

- If the phone fails, approve and teach from the web UI or the browser widget.
- If voice fails, type the same text.
- Never wait on stage.

## Project summary (for the submission form)

- **Name:** AgentAct. Say it once; it watches your data and acts for you.
- **Track:** 3, Multi-Agent Teams With Shared Memory.
- **Problem:** Ad spend leaks between dashboard checks. Rule-based automation
  can't tell a bad campaign from broken tracking, so it either misses
  problems or pauses everything. People re-explain the same context after
  every incident.
- **Agents:** Intake, Watcher, Investigator, Guard and Actor share one Cognee
  graph.
- **Data:** synthetic campaign metrics in Hotdata (clearly labeled) and live
  AIsa keyword CPC for market checks.
- **Cognee datasets:** context (metrics, policies, data cards), incidents
  (seeded with INC-0), standing_orders, lessons, checkpoints, plus sessions.
- **Runtime memory:** every tick recalls the standing orders. Every breach
  recalls incidents, lessons and policies. Lessons are written with
  `remember` + `improve`, and they change the next action after a restart.
  With memory off, the team pauses everything.
- **Actions:** pause and resume campaigns, Slack alerts with approval, an
  ElevenLabs phone call, and a ticket email via Resend.
- **Entire:** decision checkpoint `<id>`, "rules compile to SQL; the LLM
  parses and diagnoses" (docs/decisions/001). It is loaded into Cognee, so the
  app explains its own build.
- **Bonus:** memory that learns, multi-agent shared memory, agent actions,
  visible memory and graph, ontology, the app explains its own development,
  and Snyk.
