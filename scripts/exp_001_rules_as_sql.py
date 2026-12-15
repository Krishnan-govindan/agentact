"""Decision experiment 001: should the LLM read rows every tick, or should SQL evaluate the rule?

Run on the tracking_outage scenario (SYNTHETIC data):
  A) give the LLM the last 6 hours of campaign_hourly rows as text and ask the rule question
  B) run the SQL that evaluates the same rule
Prints timing, tokens and answers as JSON; results go into docs/decisions/001-rules-as-sql.md.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openai import OpenAI  # noqa: E402

from agentact import simulate, warehouse as wh  # noqa: E402
from agentact.config import get_settings  # noqa: E402

QUESTION = "Which campaigns have CPA above $40 over the last 2 hours?"
RULE_SQL = """
SELECT c.campaign_id,
       SUM(h.spend) AS spend, SUM(h.conversions) AS conversions,
       SUM(h.spend) / NULLIF(SUM(h.conversions), 0) AS cpa
FROM default.public.campaigns c
JOIN default.public.campaign_hourly h ON h.campaign_id = c.campaign_id
WHERE c.status = 'active'
  AND h.hour_ts >= date_trunc('hour', now()) - INTERVAL '2 hours'
GROUP BY c.campaign_id
HAVING (SUM(h.spend) > 0 AND SUM(h.conversions) = 0)
    OR SUM(h.spend) / NULLIF(SUM(h.conversions), 0) > 40
ORDER BY c.campaign_id
"""


def approach_a(client: OpenAI, model: str, runs: int = 3) -> list[dict]:
    rows = wh.select(
        """SELECT campaign_id, strftime(hour_ts, '%Y-%m-%d %H:00') AS hour_utc, spend, clicks, conversions
           FROM campaign_hourly WHERE hour_ts >= date_trunc('hour', now()) - INTERVAL '6 hours'
           ORDER BY campaign_id, hour_ts"""
    )
    now = wh.now_utc().strftime("%Y-%m-%d %H:%M")
    table = "\n".join(
        f"{r['campaign_id']},{r['hour_utc']},{r['spend']},{r['clicks']},{r['conversions']}" for r in rows
    )
    prompt = (
        f"Current time (UTC): {now}. Hourly ad campaign rows "
        f"(campaign_id,hour_utc,spend,clicks,conversions):\n{table}\n\n{QUESTION}\n"
        'Reply with JSON only: {"campaign_ids": [...], "reasoning": "<one sentence>"}'
    )
    out = []
    for _ in range(runs):
        t0 = time.perf_counter()
        resp = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
        )
        dt = time.perf_counter() - t0
        try:
            ans = json.loads(resp.choices[0].message.content)
        except Exception:
            ans = {"raw": resp.choices[0].message.content}
        out.append({
            "seconds": round(dt, 2),
            "prompt_tokens": resp.usage.prompt_tokens,
            "completion_tokens": resp.usage.completion_tokens,
            "answer": ans,
        })
    return out


def approach_b() -> dict:
    t0 = time.perf_counter()
    rows = wh.select(RULE_SQL)
    dt = time.perf_counter() - t0
    return {
        "seconds": round(dt, 4),
        "tokens": 0,
        "campaign_ids": [r["campaign_id"] for r in rows],
        "rows": [{k: (None if v is None else round(v, 2) if isinstance(v, float) else v)
                  for k, v in r.items()} for r in rows],
    }


def main() -> None:
    s = get_settings()
    simulate.reset()
    simulate.inject("tracking_outage")
    client = OpenAI(api_key=s.openai_key)
    result = {
        "scenario": "tracking_outage (SYNTHETIC)",
        "model": s.model,
        "question": QUESTION,
        "expected_by_metric_definition": "all 4 active campaigns (spend > 0, conversions = 0 => CPA undefined => breach)",
        "A_llm_reads_rows": approach_a(client, s.model),
        "B_sql_rule": approach_b(),
    }
    simulate.reset()
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
