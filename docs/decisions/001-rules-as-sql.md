# 001: Rules compile to SQL; the LLM parses orders and diagnoses

- Date: 2026-12-15 (Agentic AI Hackathon 2.0, phase P1b)
- Status: accepted
- Raw results: [`results/001-rules-as-sql.json`](results/001-rules-as-sql.json)
- Script: [`scripts/exp_001_rules_as_sql.py`](../../scripts/exp_001_rules_as_sql.py)

## Question

Every tick (every 20 seconds), the Watcher must decide whether a standing order
such as *"CPA above $40 over the last two hours"* has tripped. Should the LLM read
the campaign rows and decide, or should the order compile to SQL that the
warehouse evaluates?

## What we tried

On the SYNTHETIC `tracking_outage` scenario (all 4 active campaigns have spend
but zero conversions in the last 2 hours, clicks normal), using model
`gpt-6-luna`:

- **A. LLM reads rows.** The last 6 hours of `campaign_hourly` (24 rows: campaign,
  hour, spend, clicks, conversions) as text, plus the question *"Which campaigns
  have CPA above $40 over the last 2 hours?"*, JSON answer. Run 3 times.
- **B. SQL rule.** The order compiled to one `SELECT ... HAVING` using the CPA
  definition from `config/metrics.md` (undefined CPA with spend > 0 counts as a
  breach).

## Real results

| | A: LLM reads rows (3 runs) | B: SQL rule |
|---|---|---|
| Answer | all 4 campaigns, 3 of 3 runs | all 4 campaigns |
| Correct per the metric definition | yes | yes |
| Latency | 1.69 to 1.81 s per call | 0.034 s |
| Tokens | 643 prompt + 131 to 183 completion (about 800) per call | 0 |
| Same output every run | campaign list yes; the explanation wording changed every run | identical |
| Numbers it can show | none (prose: "CPA is above $40") | exact spend, conversions and CPA per campaign |
| How it handled conversions = 0 | called CPA "undefined (effectively above $40)" in 1 run, "above $40" in 2 runs | `NULLIF` gives NULL CPA; the `HAVING` clause counts it as a breach, exactly as `metrics.md` defines |

## What we learned

1. The LLM was **not wrong** on this small case. The honest argument for SQL is
   not accuracy on 24 rows; it is everything around it:
   - **Cost and latency scale with rows and ticks.** About 800 tokens and 1.7 s
     for 4 campaigns over 6 hours. At one tick every 20 s that is about 4,320
     calls and about 3.5 million tokens a day, before adding campaigns or
     history. SQL is 50 times faster and free.
   - **Determinism and audit.** Policy P-3 says every action must state the
     metric, window, SQL and data source. SQL produces the exact numbers; the
     LLM produces a sentence that changes wording each run.
   - **Edge cases are defined, not guessed.** The zero-conversion rule lives in
     `metrics.md` and compiles into the `HAVING` clause; the LLM inferred it,
     and phrased it two different ways.
2. **Neither approach knows *why*.** Both say "all 4 campaigns breach". A naive
   automation would pause all 4, including brand. Telling a tracking outage
   from a performance problem needs memory (INC-0, policy P-1, lesson L-1),
   which is the Investigator's and Guard's job, not the threshold check's.

## Decision

- **SQL evaluates thresholds.** Standing orders recalled from Cognee compile
  deterministically (`agentact/orders.py`) into SQL over the warehouse, using
  the metric SQL from the `context` dataset. An LLM never eyeballs rows to
  decide whether a rule tripped.
- **The LLM parses and diagnoses.** It turns spoken orders and lessons into
  records (Intake), diagnoses a breach with recalled incidents and lessons
  (Investigator), and checks guardrails (Guard).
