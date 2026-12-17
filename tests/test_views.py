"""Phase I end to end on the SYNTHETIC demo warehouse: what was said -> view -> SQL -> rows.
Memory writes are faked (no LLM, no Cognee); records round-trip through the real parsers."""
import asyncio

import pytest

from agentact import connect, semantic as sem, simulate

SAVED: list[str] = []
POST = {"metrics": ["spend", "conversions"], "by": "channel", "window_hours": 720,
        "flag": {"metric": None, "op": "<", "threshold": 2, "threshold_unit": "percent"}}


@pytest.fixture(autouse=True)
def demo(monkeypatch):
    SAVED.clear()
    simulate.reset()

    async def current():
        parsed = sem.parse(sem.default_metric_records() + SAVED)
        parsed["mappings"] = {"demo": sem.DEMO_MAPPING}
        every = sem.parse_views(SAVED, include_retired=True)
        parsed["view_ids"] = list(every)
        parsed["views"] = {k: v for k, v in every.items() if v.status != "retired"}
        return "demo", parsed

    async def save(record, rec_id, quiet=False, background=False):
        SAVED.append(record)

    monkeypatch.setattr(connect, "current", current)
    monkeypatch.setattr(connect, "_save", save)


def run(coro):
    return asyncio.run(coro)


def test_the_post_sentence_builds_one_chart_with_a_flag():
    reply = run(connect.define_view(POST, "Show spend and conversions by channel, last 30 days. Flag anything under 2%."))
    assert "Added the chart" in reply and "CVR under 2%" in reply and "No channel has CVR under 2%" in reply
    [v] = run(connect.view_data())
    assert v["metrics"] == ["spend", "conversions"] and v["units"]["cvr"] == "percent"
    assert {r["label"] for r in v["rows"]} == {"meta", "google"} and not v["error"]
    assert all(r["flagged"] == 0 and 0.02 < r["flag_value"] < 0.06 for r in v["rows"])  # demo CVRs are ~3-5%
    assert v["sql"].startswith("WITH cur AS")


def test_a_higher_threshold_flags_meta_and_says_so():
    spec = {**POST, "flag": {**POST["flag"], "threshold": 4}}
    reply = run(connect.define_view(spec, "flag anything under 4%"))
    assert "Flagged now: meta (CVR 3.2%)" in reply
    [v] = run(connect.view_data())
    assert [r["label"] for r in v["rows"] if r["flagged"]] == ["meta"]


def test_refine_changes_the_newest_chart():
    run(connect.define_view(POST, "the post sentence"))
    reply = run(connect.define_view({"window_hours": 168, "compare": "previous_period"}, "make that a week, vs before",
                                    refine=True))
    assert reply.startswith("Updated the chart") and "V-1" in reply
    [v] = run(connect.view_data())
    assert v["version"] == 2 and v["window_hours"] == 168 and "p_spend" in v["rows"][0]
    assert all(r["p_full"] == 1 for r in v["rows"])  # 62 days of demo history cover the week before


def test_no_fake_comparison_when_the_earlier_period_is_missing():
    run(connect.define_view({**POST, "window_hours": 24 * 45, "compare": "previous_period"}, "45 days vs before"))
    [v] = run(connect.view_data())
    assert v["rows"] and all(r["p_full"] == 0 for r in v["rows"])  # the 45 days before reach past the history


def test_placeholder_fills_in_once_the_metric_is_defined():
    reply = run(connect.define_view({"metrics": ["qualified leads"], "by": "channel", "window_hours": 168}, "x"))
    assert "placeholder" in reply
    [v] = run(connect.view_data())
    assert v["status"] == "needs_definition" and v["missing"] == ["qualified leads"] and not v["rows"]
    reply = run(connect.define_metric("qualified_leads", "SUM(conversions)", "Qualified leads", words="x"))
    assert "can show it now" in reply
    [v] = run(connect.view_data())
    assert v["status"] == "active" and v["metrics"] == ["qualified_leads"] and v["rows"]


def test_removed_chart_ids_are_not_reused():
    run(connect.define_view(POST, "a"))
    run(connect.remove_view("V-1"))
    reply = run(connect.define_view({"metrics": ["cpa"], "by": "campaign", "window_hours": 24}, "b"))
    assert "(V-2)" in reply
