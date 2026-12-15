CHECKPOINT 01M9XVH25NZDD8ND3WXPSQC510 · Entire decision checkpoint · commit e5920b4 "P1b: decision: rules compile to SQL"
Recorded by Entire on 2026-12-15 22:00 UTC while the AgentAct team was built with Claude Code.
Files: docs/decisions/001-rules-as-sql.md, docs/decisions/results/001-rules-as-sql.json, scripts/exp_001_rules_as_sql.py

Question: why doesn't AgentAct let the AI (an LLM) read the campaign data every tick?

Excerpt from the checkpoint transcript (entire checkpoint explain 01M9XVH25NZDD8ND3WXPSQC510):
- "Now P1b, the decision experiment: on a tracking outage, an LLM reads the rows vs. a SQL rule, with real timing and token counts."
- "Real result: the LLM got all 4 right in 3 of 3 runs, but each run took about 1.7 s and about 800 tokens. The SQL took 0.03 s and no tokens."

Summary of decision record 001 (rules compile to SQL):
1. Tried: on the synthetic tracking outage, gpt-6-luna read 24 rows 3 times (all 4 campaigns flagged each time, 1.69-1.81 s, about 800 tokens per call, different wording every run) versus one SQL rule (0.034 s, 0 tokens, exact spend/conversions/CPA).
2. Learned: the LLM was not wrong on a small case, but per-tick cost (about 3.5 million tokens a day at one tick every 20 s), latency, non-determinism and the audit rule P-3 favor SQL; and neither approach can tell broken tracking from bad performance without memory.
3. Decision: standing orders recalled from Cognee compile to deterministic SQL that evaluates thresholds; the LLM only parses orders and lessons and diagnoses breaches using recalled incidents and lessons.
