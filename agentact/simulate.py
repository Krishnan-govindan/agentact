"""SYNTHETIC campaign data: seed 48 hours, inject an incident, reset.

All numbers here are synthetic and labeled that way in data cards and the UI.
Rows end at the last complete hour, so the metric window
`hour_ts >= date_trunc('hour', now()) - INTERVAL '2 hours'` covers two full hours.
"""
from __future__ import annotations

import random
from datetime import timedelta
from pathlib import Path

import yaml

from . import warehouse as wh

ROOT = Path(__file__).resolve().parent.parent
CAMPAIGNS_YAML = ROOT / "config" / "campaigns.yaml"
AOV = 60.0  # synthetic average order value, for revenue


def load_config() -> dict:
    return yaml.safe_load(CAMPAIGNS_YAML.read_text())


def _current_hour():
    return wh.now_utc().replace(minute=0, second=0, microsecond=0)


def _generate(cfg: dict, seed: int) -> list[dict]:
    rnd = random.Random(seed)
    n = cfg["noise_pct"]
    hours = cfg["history_hours"]
    end = _current_hour() - timedelta(hours=1)
    rows = []
    for c in cfg["campaigns"]:
        b = c["baseline"]
        for i in range(hours - 1, -1, -1):
            ts = end - timedelta(hours=i)
            u = lambda: rnd.uniform(1 - n, 1 + n)  # noqa: E731
            clicks = round(b["clicks_per_hour"] * u())
            spend = round(clicks * b["cpc"] * u(), 2)
            conv = round(clicks * b["cvr"] * u())
            rows.append({
                "row_id": f"{c['campaign_id']}|{ts.isoformat()}",
                "campaign_id": c["campaign_id"],
                "hour_ts": ts,
                "spend": spend,
                "impressions": round(clicks / 0.02),
                "clicks": clicks,
                "conversions": conv,
                "revenue": round(conv * AOV, 2),
            })
    return rows


def _max_2h_cpa(rows: list[dict]) -> dict[str, float]:
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["campaign_id"], []).append(r)
    worst = {}
    for cid, rs in by.items():
        rs.sort(key=lambda r: r["hour_ts"])
        w = 0.0
        for a, b in zip(rs, rs[1:]):
            conv = a["conversions"] + b["conversions"]
            cpa = (a["spend"] + b["spend"]) / conv if conv else float("inf")
            w = max(w, cpa)
        worst[cid] = w
    return worst


def reset() -> dict:
    """Restore the baseline: 48 h of rows ending at the last full hour, all campaigns active."""
    cfg = load_config()
    seed = cfg["seed"]
    while True:
        rows = _generate(cfg, seed)
        worst = _max_2h_cpa(rows)
        if all(v < 36 for v in worst.values()):
            break
        seed += 1
    camps = [
        {
            "campaign_id": c["campaign_id"], "name": c["name"], "channel": c["channel"],
            "objective": c["objective"], "status": "active",
            "daily_budget": float(c["daily_budget"]), "keyword": c["keyword"],
            "owner": "growth team (demo)",
        }
        for c in cfg["campaigns"]
    ]
    wh._replace_rows("campaigns", camps)
    wh._replace_rows("campaign_hourly", rows)
    wh.log_action(agent="system", action_type="reset", status="done",
                  reason=f"baseline restored (seed {seed})")
    return {"seed": seed, "rows": len(rows), "worst_baseline_2h_cpa": worst}


def reanchor() -> int:
    """Synthetic feed: keep the newest row at the last full hour as the clock moves.

    Shifts every row forward by the hours elapsed, so "the last 2 hours" keeps
    meaning the same rows (including an injected incident). Returns hours shifted.
    """
    m = wh.select("SELECT max(hour_ts) AS m FROM campaign_hourly")[0]["m"]
    if m is None:
        return 0
    delta = int(((_current_hour() - timedelta(hours=1)) - m).total_seconds() // 3600)
    if delta <= 0:
        return 0
    rows = wh.select("SELECT * FROM campaign_hourly")
    for r in rows:
        r["hour_ts"] = r["hour_ts"] + timedelta(hours=delta)
        r["row_id"] = f"{r['campaign_id']}|{r['hour_ts'].isoformat()}"
    wh._replace_rows("campaign_hourly", rows)
    return delta


def inject(scenario: str) -> dict:
    cfg = load_config()
    reanchor()
    sc = cfg["scenarios"].get(scenario)
    if not sc:
        raise ValueError(f"unknown scenario {scenario!r}; use cpa_spike or tracking_outage")
    last = int(sc["last_hours"])
    if scenario == "cpa_spike":
        targets = [sc["campaign_id"]]
    else:
        targets = [r["campaign_id"] for r in wh.select(
            "SELECT campaign_id FROM campaigns WHERE status = 'active' ORDER BY campaign_id")]
    if not targets:
        return {"scenario": scenario, "changed_rows": 0}
    ph = ",".join("?" * len(targets))
    rows = wh.select(
        f"""SELECT * FROM campaign_hourly WHERE campaign_id IN ({ph})
            AND hour_ts >= (SELECT max(hour_ts) FROM campaign_hourly) - INTERVAL '{last - 1} hours'""",
        targets,
    )
    for r in rows:
        if scenario == "cpa_spike":
            r["conversions"] = round(r["conversions"] * float(sc["conversions_multiplier"]))
        else:
            r["conversions"] = int(sc["conversions"])
        r["revenue"] = round(r["conversions"] * AOV, 2)
    ids = [r["row_id"] for r in rows]
    wh._replace_rows("campaign_hourly", rows,
                     where=f"row_id IN ({','.join('?' * len(ids))})", params=ids)
    wh.log_action(agent="system", action_type=f"inject_{scenario}", status="done",
                  reason=f"{len(rows)} rows changed on {', '.join(targets)}")
    return {"scenario": scenario, "campaigns": targets, "changed_rows": len(rows)}


CPA_2H_SQL = """
SELECT c.campaign_id, c.name, c.status,
       ROUND(SUM(h.spend), 2) AS spend, SUM(h.clicks) AS clicks, SUM(h.conversions) AS conversions,
       ROUND(SUM(h.spend) / NULLIF(SUM(h.conversions), 0), 2) AS cpa
FROM default.public.campaigns c
JOIN default.public.campaign_hourly h ON h.campaign_id = c.campaign_id
WHERE h.hour_ts >= date_trunc('hour', now()) - INTERVAL '2 hours'
GROUP BY ALL ORDER BY c.campaign_id
"""


def cpa_last_2h() -> list[dict]:
    reanchor()
    return wh.select(CPA_2H_SQL)
