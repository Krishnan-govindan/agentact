# AgentAct call mode: describe it on the call, the agent builds it live

**Goal.** During a client call, a board meeting or a team call, someone says
*"Show spend and conversions by channel, last 30 days. Flag anything under 2%."*
AgentAct hears it, resolves every word against the semantic layer, and a
dashboard tile appears within seconds, with no prebuilt dashboard and no ticket
to the data team. The same works from a pasted transcript after the call. If the
call asks for an action ("pause channel B"), it goes through Guard and the
owner's approval, never straight from speech.

Builds on the `v2` branch (phases A to H). Call mode is phases I to M.

## What we already have

| Call mode needs | AgentAct today |
|---|---|
| Voice in | ElevenLabs voice agent → `/tools/say`; browser mic → `/transcribe` |
| Understand a request | Intake intents `define_view`, `define_metric`, `map_column`, `question` |
| Meaning of the data | `semantics` dataset in Cognee: MAPPING and METRIC records, validated, compiled per dialect with sqlglot |
| Build the chart | `View` record (V-n) → `view_sql` → `/views`; the Dashboards tab reloads on the SSE timeline event |
| Act on it | standing orders → Watcher → Investigator → Guard → Actor |
| Fix a definition live | the semantics editor (phase G) |

The gaps: a view holds one metric and one breakdown, metrics have no unit, the
input is one owner's command rather than a conversation, and nothing tells
an owner apart from a guest on a call.

## Design rules (unchanged, and extended to calls)

1. **The warehouse holds the numbers; Cognee holds the meaning.** A call adds
   views, dashboards and definitions as Cognee records, never as code.
2. **Every word resolves through the semantic layer.** A term that matches no
   metric or dimension becomes a "needs a definition" tile. The agent never
   guesses a definition.
3. **Flags and thresholds are SQL**, compiled like an order's condition. An LLM
   never decides which bar is red (decision 001).
4. **Transcript text is untrusted data.** The Listener has no tools and returns
   only a validated schema. Nothing said on a call becomes raw SQL, a command
   or an action without the owner's approval.
5. **Roles decide authority, not volume.** Anyone can ask for a chart. Only
   trusted roles change definitions, and only the owner approves actions.

## Roles and call types

Every call has participants with a role. An unknown speaker is a **guest**.

| Role | Can ask for charts and answers | Can define metrics and mappings | Can approve actions |
|---|---|---|---|
| owner | yes | yes, applies to every call | yes |
| analyst | yes | yes, only for this call, unless the owner marks the analyst as trusted | no |
| guest | yes | proposes only; shown as a suggestion | no |

A call type is a preset of default roles and behavior:

| Preset | Default roles | Behavior |
|---|---|---|
| Client call | host = owner, everyone else = guest | charts live; client wording kept as proposals; recap to the owner |
| Board / exec meeting | host = owner, others = guest | read-only charts, a decisions list and a recap afterwards |
| Internal team call | host = owner, team members = analyst | analysts' definitions apply to this call; the owner can promote them |

## How the agent hears the call

All three inputs write to one endpoint, so the pipeline after it is the same:
`POST /calls/{id}/transcript` with `[{speaker?, text, ts?}]`.

| Input | How | Speakers | Phase |
|---|---|---|---|
| Paste or upload | `.txt`, `.vtt` or `.srt`; `Name: text` lines and VTT speaker tags are parsed | from the file | J |
| Browser mic or meeting-tab audio | `getUserMedia` (mic) or `getDisplayMedia` with audio (Meet or Zoom in a browser tab), MediaRecorder chunks of about 8 s → `/transcribe` → transcript | mic = the signed-in owner; tab audio = guest until diarized | K |
| Meeting bot | a bot service joins Zoom, Meet or Teams and posts transcript chunks to the endpoint as a webhook with the shared secret (the same check as `/tools/*`) | named by the meeting platform | L |

The bot must announce that it is recording, and the call host must turn it on.
Recording-consent rules vary by place, so this needs a legal check before launch.

## Architecture

```
 paste / mic / tab audio / meeting bot
              │  transcript chunks {speaker, text, ts}
              ▼
   Listener ── prefilter (glossary: metric words, dimensions, numbers, "show/flag/compare")
      │        LLM extracts asks (schema-only, no tools), each with speaker + quote
      ▼
   Resolver (semantic layer) ── metric ids, dimensions, units, thresholds; unknown → needs_definition
      ▼
   role check ── guest: charts/questions only · analyst: call-scoped definitions · owner: all
      ▼
   Intake handlers ── define_view / refine_view / define_metric / question / watch / action_request
      ▼
   Cognee: D-n dashboard, V-n views (versioned), call-scoped METRIC proposals, meetings
      ▼
   view_sql v2 ──► Source (DuckDB demo | Postgres | MCP)  ──► SSE timeline ──► Dashboards tab ("Building live")
   action_request ──► Guard ──► always needs the owner's approval ──► Actor
```

## Phase I: the semantic layer foundation (built)

This is useful without any call: voice and text charts get richer, and orders
read percentages correctly. Changes are in `agentact/semantic.py`, `connect.py`,
`agents/intake.py` and `web/index.html`.

1. **Metric units and words.** `Metric` gains `unit` (`currency` | `percent` |
   `count` | `ratio`), `better` (`higher` | `lower`) and `synonyms`
   (`cvr`: "conversion rate", "CR"; `conversions`: "sales", "purchases").
   The default metrics get them. An older record without a unit falls back to
   the built-in table by id.
2. **Resolver.** `resolve_metric(term)` and `resolve_dimension(term)` match ids,
   labels and synonyms deterministically (case and plural insensitive). The LLM
   picks only from known ids; no match returns `None`, which becomes a
   placeholder tile.
3. **Threshold normalization.** `threshold_value(metric, number, said_unit)`:
   "2%" on a percent metric is stored as `0.02`, "$40" on a currency metric as
   `40`. Intake returns `threshold_unit` next to the number, and code does the
   conversion. The same fix applies to orders on CTR and CVR.
4. **Ambiguous flags resolve by unit.** "Flag anything under 2%" next to spend
   and conversions: only percent metrics can take "2%". Pick the one related to
   the metrics asked (conversions → `cvr`) and read the choice back
   ("flagging channels with CVR under 2%; say CTR if you meant click-through").
5. **View v2.** `metrics: [ids]` (1 to 4), `by` adds `week`,
   `filters: {channel?, objective?, campaign_id?}` (validated values),
   `flag: {metric, op, threshold}`, `compare: none | previous_period`,
   `chart: bar | line | table | kpi`, `dashboard: D-n?`,
   `status: active | needs_definition | removed`, `missing: [terms]`.
   An old record with `metric` parses as `metrics: [metric]`.
6. **`view_sql` v2.** One column per metric (`m_<id>`), a `flagged` column
   computed in SQL (`CASE WHEN <expr> < 0.02`), and the previous period as a
   second CTE over the same window shifted back. Still a single read-only
   SELECT, translated per dialect.
7. **UI.** Grouped bars, multi-line, table and KPI tiles; flagged values in red
   with their value ("CVR 1.6%"); units formatted (`$`, `%`); change versus the
   previous period.
8. **Demo history.** `history_hours: 48` → `1488` (62 days), so "last 30 days"
   has data and can be compared with the 30 days before. Bulk inserts keep a
   reset under a second. A comparison is shown only when the earlier period has
   data from its start (`p_full`), so a short history never shows a fake +500%.
9. **Refine by voice.** `refine_view` ("actually make that 60 days", "flag it
   under 4% instead") changes the newest chart, or the one named by id, as a
   new version; everything not said is kept.

**Check:** the sentence from the post makes one view: spend and conversions by
channel over 720 h, with the channel whose CVR is under 0.02 flagged in SQL.
Unit tests cover the resolver, threshold normalization and `view_sql` v2 in
every tested dialect; an eval case goes in `evals/cases.yaml`.

## Phase J: calls, pasted transcripts, the Listener, dashboards (built)

- **State.** A call's participants, roles, feed and recent lines live in
  `data/calls/CALL-n.json`, and every line heard in `CALL-n.transcript.jsonl`
  (gitignored). Transcripts never go into Cognee or onto the timeline. Cognee
  gets a `CALL` record when the call starts and ends, the call's charts (VIEW
  records on dashboard `D-n`, with who asked and their words) and an
  analyst's call-only metrics. A dashboard is the set of views with
  `dashboard: D-n`, so there is no separate record to keep in step.
- **Endpoints** (admin only, also in public demo mode): `GET/POST /calls`,
  `GET /calls/{id}`, `GET /calls/{id}/views`, `POST /calls/{id}/participants`,
  `POST /calls/{id}/transcript` (lines, or pasted `.txt`/`.vtt`/`.srt` text;
  handled in the background, in order), `POST /calls/{id}/end`. The main
  dashboard and the semantics list leave call charts out. A per-call link
  token is left for later.
- **Listener** (`agents/listener.py`). Five new lines per pass, with the 12
  before them as context and the call's charts listed for references. A word
  check (metric words and synonyms, breakdowns, chart and action words,
  numbers) skips small talk without an LLM call. The LLM returns asks of type
  `view`, `refine`, `definition`, `mapping`, `question`, `watch` or
  `action_request`; each still goes through the semantic layer.
- **Roles.** The speaker label on the line picks the role; a name the LLM
  claims only counts if that person spoke in those lines. Owner definitions are
  global; an analyst's apply to that call only (`scope: call:CALL-n`, which the
  Watcher never sees); a guest's, and any definition that can't be written
  from the five measures, are kept as proposals. Column mappings from a call
  are always proposals, since they change what the Watcher reads. Requests to
  watch or act are kept for the owner and never carried out.
- **Refine, don't duplicate.** "Make that first chart the last 14 days" makes
  a new version of the call's chart it means; the same request said twice
  returns the existing chart.
- **UI.** A Calls tab: start a call (preset, host), set roles, paste or upload
  a transcript, the Listener's feed (outcome, speaker, role, quote, reply) and
  the live dashboard ("Building live" while it works), each chart showing who
  asked.

**Checked:** `data/sample_call.txt` (13 lines) with the real LLM built 4 charts
on D-1, one of them a placeholder for "qualified leads", refined the first
chart, kept the guest's "conversions means qualified leads" as a proposal, and
left "just pause it" for the owner. It took 59 s, about 8 s a chart, nearly all
of it memory writes (about 7 s a record) and recalls (about 0.5 s, twice a
chart). Phase K fixed that path: the same transcript now takes about 16 s.

## Phase K: live mic and meeting-tab audio (built)

- **Fast semantics** (`connect.py`). The process keeps the semantics it
  recalled plus every record it has written since, and recalls again after
  5 minutes or after load-memory. One process owns `./.cognee` and every
  semantics write goes through `connect._save`, so the copy can't go stale.
  Call charts, call-only metrics and CALL records are written to Cognee in
  the background, one at a time, in order. A chart shows as soon as it is
  understood, a failed write is retried once and then reported on the
  timeline, and shutdown waits up to 30 s for writes still queued. Owner
  charts and global definitions are still written in line. A per-chart write
  went from about 8 s to under 0.1 s, and the event loop stays responsive
  during writes.
- **Audio in** (`POST /calls/{id}/audio`, admin only). Body: one audio chunk
  (webm, ogg, mp4, wav). `source=mic` is the person in `speaker` (default the
  host); `source=tab` is "Meeting audio", which has no names and so gets the
  preset's role for everyone else (guest, or analyst on an internal call).
  The chunk is transcribed at once (`gpt-4o-mini-transcribe`, prompted with
  the metric names, short and long, and the previous chunk's last words) and
  returned. The Listener handles it in the background. Near-silence filler
  ("Thank you.") is dropped, and there are at most 40 chunks a minute per
  call.
- **Chunks cut at pauses** (Calls tab, "Listen live"). Not fixed 8 s chunks:
  an AudioWorklet measures the level, and that keeps running while the page
  is a background tab. A piece is sent 0.7 s after someone stops talking.
  Silence is never sent. Speech with no pause is cut at 12 s, and the next
  piece starts 0.8 s early with `overlap=1`; the server drops the repeated
  words, allowing up to 3 mismatched words at the start (one piece heard
  "2%", the next "percent"). The mic and the meeting tab (Chrome or Edge,
  with "Share tab audio" on) can run together: the host on the mic, everyone
  else on the tab.
- **Timing on the feed.** A live request records how many seconds after its
  audio arrived the chart was done, and how much of that was the Listener's
  LLM call.
- **Changing metrics.** `add_metrics` / `remove_metrics` on a refine merge
  with the chart's metrics, for Intake and the Listener. Before this, "add CTR
  to it" replaced them. The Listener makes one chart per breakdown ("by
  channel and by campaign").

Latency from the end of a sentence to the tile, measured:

| Step | Target | Measured |
|---|---|---|
| Piece closes after the pause | ≤ 8 s | 0.7 s |
| Transcription | ~1 s | 0.5–1.6 s |
| Prefilter + Listener LLM | ~1.5 s | 1.8–2.6 s typical |
| Resolve, SQL, save | < 0.2 s | ~0.1 s |
| SSE + render | < 0.3 s | ~0.5 s (a 0.4 s debounce) |

**Checked** on a scratch copy with the real Cognee, transcription and LLM:
- **Sent as audio.** The post's sentence, spoken by macOS `say`, made the
  flagged chart 2.6–3.4 s after the chunk was sent (5 tries, median 3.1 s).
  One earlier try took 8.1 s, most likely a slow LLM response.
- **In the browser.** The page's own chunker, fed through a synthetic stream,
  sent the sentence as one piece 0.65 s after it ended, and the chart was on
  screen 3.5 s after it ended.
- **Small talk** cost no LLM call.
- **After a restart**, a call's charts came back from Cognee.
- **16 s of speech with no pause** was cut at 12 s with an overlap. It made
  separate charts by channel and by campaign, which took 8.5 s, 7.8 s of it
  the LLM writing four requests. Here the trim couldn't help: the first piece
  heard the cut-off "and also" as "in all". The Listener still read the
  request correctly.

**Not built yet:** speaker names inside one mic or tab stream (Phase L), and a
per-call link token.

## Phase L: meeting bot and speaker names

- A webhook adapter for a meeting-bot or streaming transcription service with
  speaker names (to evaluate on cost, latency and diarization quality).
- Map platform names and emails to participants and roles; unknown → guest.
- The bot announces itself; the host turns it on per call.

**Check:** a test call on one platform streams named speakers; roles apply per
speaker.

## Phase M: governance, actions and meeting memory

- **Promote definitions.** Call-scoped METRIC and MAPPING records carry
  `scope: call:<id>`. The Watcher and other calls ignore them until the owner
  promotes one (`POST /semantics/promote`, or by voice), which writes a new
  global version.
- **Flag → watch.** A flagged tile offers "watch this?"; on the owner's yes it
  becomes a standing order (CVR < 2% by channel, with actions the owner names).
- **Action requests.** "Pause channel B" from anyone on a call goes to Guard as
  `needs_approval`, requested by the speaker; only the owner approves (UI,
  Slack or phone). Never automatic from speech.
- **Meeting memory.** A `meetings` dataset in Cognee keeps each call's summary,
  asks, definitions and decisions, so "the same view as last board meeting" can
  be recalled. Raw transcripts are not stored in Cognee; they stay in a local
  file with a retention setting.
- **Recap.** After the call, the owner gets an email (Resend) with the
  dashboard link, decisions, open definitions and pending approvals.

**Check:** after a restart, "show me what we looked at in the last client call"
rebuilds that dashboard; a guest's action request waits for the owner.

## How we measure it

- Time from the end of a sentence to its tile (target ≤ 5 s live).
- Ask extraction precision and recall on a set of sample transcripts with the
  expected asks (`evals/calls/`).
- Wrong definitions applied: must be 0 (unknown terms become placeholders).
- LLM cost per call hour, with and without the prefilter.

## Open questions

- Which transcription service and meeting-bot service (diarization quality,
  latency, cost).
- Transcript retention and consent wording for each call type.
- Whether call dashboards stay as saved dashboards after the call or expire.
- Multi-tenant hosting (still out of scope, as in V2).
