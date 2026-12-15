# AgentAct build plan: about 3.5 hours, solo, Claude Code + Entire

Clock times assume you start at about **1:00 PM PST**. The deadline is **4:30 PM**.
Each phase ends with an **exit check**. If a phase runs over its time box, use
the cut list at the bottom. Don't push through.

| # | Phase | Time box | Clock | What it gives you |
|---|-------|----------|-------|-------------------|
| 0 | Repo, Entire, keys, Cognee smoke test | 15 min | 1:00–1:15 | Mandatory 4 started, first checkpoint |
| 1 | Synthetic campaign data in Hotdata, plus the decision experiment | 30 min | 1:15–1:45 | Data, **decision checkpoint** |
| 2 | Memory seed and the Intake agent (orders and lessons) | 30 min | 1:45–2:15 | Mandatory 1, voice-ready commands |
| 3 | Watcher, Investigator, Guard, Actor, restart test | 45 min | 2:15–3:00 | Mandatory 2, 3, 5 and multi-agent |
| 4 | UI timeline, voice, Slack approval, phone call, email | 40 min | 3:00–3:40 | Actions, visible memory |
| 5 | Checkpoint into Cognee, Snyk, README | 20 min | 3:40–4:00 | Stretch goal, security |
| 6 | Rehearse twice, push, submit | 20 min | 4:00–4:20 | Submission |

**Must-have path:** finish phases 0–3, plus the UI timeline from phase 4. Voice,
phone and email go on top of that.

**Do these by hand while Claude Code works:**

- During P1: create the Slack app (`chat:write`, Interactivity on), install it,
  and invite the bot to a channel.
- During P2: in ElevenLabs, buy or import a phone number and draft the agent.
- During P3: sign up for Snyk and install `cloudflared`.

---

## Phase 0: setup (you, 15 min)

If you already did this for the earlier plan, keep the repo, delete the old
kit files, and unzip this kit on top.

```sh
entire login && entire repo mirror add && entire repo clone gh/<owner>/<repo> && cd <repo>
entire enable          # choose Claude Code. Do this BEFORE any agent change.
python3 -m venv .venv && source .venv/bin/activate
pip install cognee "hotdata-langchain[agents]" langchain-openai fastapi uvicorn httpx pyarrow pydantic-settings python-dotenv slack_sdk pyyaml duckdb
cp .env.example .env   # fill in the keys
```

**P0**
> Read CLAUDE.md. Write requirements.txt pinned to the installed versions of our
> direct dependencies. Create agentact/config.py (pydantic-settings over .env)
> and agentact/memory.py. memory.py is the only module that imports cognee. It
> sets Cognee's system and data roots to ./.cognee (look up the config call) and
> exposes async helpers remember_text, recall_items(query, datasets, top_k) and
> improve_dataset. Add cli.py with `smoke-load`, which loads config/metrics.md
> into dataset `smoke`, and `smoke-ask "<q>"`. Run smoke-load, then run smoke-ask
> "How is CPA defined and when is it undefined?" in a NEW process. Commit
> "P0: cognee smoke test".

**Exit check:** the new process answers from `config/metrics.md`. Then run
`entire checkpoint list`, `git push`, and open the checkpoint on Entire.

---

## Phase 1: data and the decision (30 min)

**P1a: synthetic campaign data in Hotdata (20 min)**
> Build agentact/simulate.py and agentact/warehouse.py per docs/ARCHITECTURE.md
> "Hotdata tables". Use config/campaigns.yaml for the campaigns, baselines and
> seed. `cli seed` creates the Hotdata managed database `agentact` with the keys
> in ARCHITECTURE.md (keys only at creation), generates 48 hours of hourly rows
> ending at the current hour (deterministic seed, mild noise, every baseline CPA
> under $40), upserts all tables, saves HOTDATA_DATABASE_ID to .env, and prints
> per-campaign CPA for the last 2 hours from SQL. `cli inject cpa_spike` rewrites
> the last 2 hours of the Meta prospecting campaign: clicks stay normal,
> conversions drop about 60%. `cli inject tracking_outage` sets the last 2 hours
> of conversions to 0 on every ACTIVE campaign while clicks stay normal.
> `cli reset` restores the baseline and sets every campaign back to active.
> warehouse.py exposes select(sql) (read-only guard), pause_campaign,
> resume_campaign and log_action (keyed upserts of one-row parquet). Add a
> DuckDB fallback over data/parquet/. Run seed, inject cpa_spike, the CPA
> query, then reset, and show me the numbers. Commit "P1a: synthetic campaign
> data in Hotdata".

**P1b: decision experiment, which becomes the Entire demo story (10 min, strict)**
> Timeboxed experiment. Inject tracking_outage. Approach A: give the LLM the
> last 6 hours of campaign_hourly rows as text and ask "Which campaigns have CPA
> above $40 over the last 2 hours?" Time it and count tokens. Approach B: run the
> SQL that evaluates the same rule. Compare correctness, latency and cost, and
> note how A handles conversions = 0. Write docs/decisions/001-rules-as-sql.md
> with what we tried, the real results of both, what we learned, and the
> decision: the LLM parses orders and diagnoses, and SQL evaluates thresholds.
> Then run reset and commit "P1b: decision: rules compile to SQL".

Write down whatever really happened. **Note this checkpoint ID.** It is your
decision checkpoint.

---

## Phase 2: memory seed and the Intake agent (30 min)

**P2**
> Add `cli load-memory`. It forgets and reloads these datasets with
> self_improvement=False, then runs improve once:
> `context` = config/metrics.md, plus generated data cards for each table
> (ARCHITECTURE.md template, with real row counts and time range, labeled
> SYNTHETIC);
> `incidents` = data/incident_seed_INC-0.md;
> `standing_orders` and `lessons` = one placeholder line each, so the names resolve.
> ONTOLOGY_FILE_PATH=./config/agentact.owl is set; if cognify rejects it, log
> that and continue.
> Then build agents/intake.py (LLM, OpenAI AGENT_MODEL). Input: free text from
> any channel, plus session_id and channel. It classifies the text as one of
> new_order, constraint, lesson, question or approval. For orders, constraints
> and lessons it writes the record formats in ARCHITECTURE.md "Memory records"
> (human text plus a JSON block), reads the parsed rule back for confirmation,
> stores it with remember into standing_orders or lessons, then runs improve.
> For questions it calls recall over every dataset and answers, naming its
> sources. CLI: `say "<text>"`. Test it in separate processes:
> 1) say "If any campaign's CPA goes above $40 over the last two hours, pause it and message me on Slack."
> 2) NEW process: say "What are you watching for me?"
> Then commit "P2: memory seed and intake agent".

**Exit check:** step 2 lists SO-1 from memory, after a restart.

---

## Phase 3: the agent team (45 min)

**P3**
> Build the watch-and-act loop per ARCHITECTURE.md "Tick flow".
> watcher.py: recall active standing orders and constraints from
> standing_orders, keep the newest version of each ID, compile each to SQL with
> orders.py (deterministic, using the metric SQL recalled from context; cache by
> order id and version), and evaluate. When a rule trips, it emits a Breach,
> deduplicated per order and campaign with a 30-minute cooldown read from
> actions_log.
> investigator.py: recall incidents, lessons and context for the breach, run
> diagnostic SQL (how many active campaigns are affected; are clicks normal
> while conversions are zero?), run the AIsa market check for the campaign's
> keyword (cached; skip it when AISA is off), and return a Diagnosis
> {kind: performance|tracking|market|unknown, evidence[], lessons_applied[],
> similar_incidents[], proposed_actions[]}.
> guard.py: recall constraints, policies, lessons and INC-0, then return
> allow / needs_approval / block for each proposed action, with reasons.
> actor.py: execute the allowed actions (pause or resume through warehouse,
> slack alert, email, phone call; channels can be stubs for now that log to the
> bus), ask for approval when needed, log_action each step, and write an
> incident record to the `incidents` dataset.
> bus.py records every step for the UI. `memory=False` mode skips every recall
> (no orders, no lessons, no policies), and for the demo it runs with the
> fallback order "pause any campaign whose CPA is over $40" so the naive
> behavior is visible. Use `--dry-run` there so nothing is really paused.
> CLI: `tick [--no-memory] [--dry-run]` and `approve <action_id> yes|no`.
> Then run in SEPARATE processes:
> 1) inject cpa_spike; tick  → pauses Meta prospecting, alert logged
> 2) reset; inject tracking_outage; tick  → proposes pausing 4 campaigns, Guard requires approval (bulk action, plus brand per INC-0)
> 3) say "No. When every campaign drops to zero conversions at the same time, that's broken tracking, not performance. Don't pause anything; open a tracking ticket and call me."
> 4) NEW process: reset; inject tracking_outage; tick  → no pause; ticket email and call actions, citing lesson L-1
> 5) tick --no-memory --dry-run on the same outage  → would pause everything
> Show me the timeline of each step, then commit "P3: agent team with shared memory".

**Exit check:** step 4 cites L-1 and does not pause anything. Step 5 shows the
naive pause. These two results cover mandatory 2, 3 and 5.

---

## Phase 4: surfaces and actions (40 min)

1. Run `cloudflared tunnel --url http://localhost:8080` and put the URL in
   `PUBLIC_BASE_URL`.
2. Paste **P4**:
> Build server.py (FastAPI) and web/index.html (one file, plain JS). Start the
> watcher loop as a background task every WATCH_INTERVAL_SECONDS, plus a
> POST /tick for the demo. Endpoints: POST /say {text, session_id},
> POST /inject {scenario}, POST /reset, POST /approve {action_id, decision},
> GET /timeline (server-sent events from bus), GET /state (campaigns with
> status and last-2h CPA, orders and lessons as recalled from memory, recent
> actions), GET /memory/{incident_id}, GET /graph (cognee.visualize_graph
> HTML), GET /health.
> The UI has: a campaigns table (status, CPA last 2h, red when over threshold);
> an "Orders and lessons, from memory" panel; a live agent timeline with one
> colored lane per agent; inject and reset buttons; a Memory on/off switch;
> Approve and Reject buttons on pending actions; a Graph tab; and the
> ElevenLabs widget (ELEVENLABS_AGENT_ID).
> ElevenLabs webhook tools: POST /tools/say {text} and POST /tools/approve
> {action_id, decision}. Both require X-AgentAct-Secret. Return
> {"say": "..."} within 10 s.
> Channels:
> slack.py posts Block Kit with a "How I computed this" context block and
> Approve and Reject buttons. POST /slack/interactions verifies the signing
> secret and routes to approve.
> phone.py places an ElevenLabs outbound call to ALERT_TO_NUMBER, with dynamic
> variables {incident_summary, action_id} and a first_message override.
> email.py sends a Resend email as the "tracking ticket".
> Read every secret from .env. Validate input lengths. Commit
> "P4: UI, voice, Slack approval, phone, email".
3. In ElevenLabs, create one agent named "AgentAct" with two webhook tools,
   `say_to_agentact` and `approve_action`, pointing at the tunnel and sending
   the secret header. System prompt: *"You are AgentAct, the user's ad-spend
   guardian. Pass any instruction, correction or question to say_to_agentact
   and read back `say`. On an outbound call, explain {{incident_summary}} and
   ask whether to proceed. Then call approve_action with {{action_id}} and
   their decision, or pass their correction to say_to_agentact. Never state a
   number that didn't come from a tool."* Enable the first-message override
   and attach the phone number. **I can set this up for you through your
   ElevenLabs connection once the tunnel URL exists.**

**Exit check:** you speak SO-1 in the browser widget, inject a spike, and see
the pause and the Slack alert. On the tracking outage, your phone rings, and
the correction you give on the call is saved as L-1.

---

## Phase 5: stretch and security (20 min)

**P5a**
> Run `entire checkpoint explain <decision-id>`. Create
> data/checkpoint_<decision-id>.md: the first line is the ID, then the relevant
> excerpt and a 3-line summary of docs/decisions/001-rules-as-sql.md. Add a
> `checkpoints` dataset to load-memory and to Intake's question recall. In a
> new process, ask: say "Why don't you let the AI read the data every tick, and
> which checkpoint shows that decision?" Commit "P5a: checkpoint in memory".

Read the excerpt before you commit it, because it will be public.

**P5b: Snyk.** Connect the Snyk MCP server to Claude Code, then paste:
> "Scan for security vulnerabilities in my code and third-party libraries using
> Snyk, and use the context returned by Snyk to fix them." Commit "P5b: Snyk fixes".

**P5c: README.** Cover the problem, the track (3), the sources and datasets, how
memory is used at runtime, the agents, the Entire decision checkpoint ID, the
bonus criteria, how to run it, and a "synthetic data" notice.

---

## Phase 6: ship (20 min)

1. Rehearse `docs/DEMO_SCRIPT.md` twice, starting from `cli reset` and
   `cli load-memory`.
2. Run `git push` and `entire status`.
3. Submit the repo, the summary, the decision checkpoint ID, and the live URL
   or local demo.

---

## Cut list (drop from the top first)

1. Linear ticket (keep the email "ticket")
2. AIsa market check (log "skipped")
3. Slack buttons (approve from the web UI or by voice instead)
4. Phone call (move the correction to the browser voice widget)
5. Ontology
6. Cognee MCP server bonus. If you build it, send **all** memory calls through it.

**Never cut:** the restart test, the memory-off contrast, the decision
checkpoint, or the push.
