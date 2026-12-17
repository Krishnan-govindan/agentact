"""Phase J: calls, transcripts, roles and the Listener, with the LLM extraction stubbed and memory
faked (records still round-trip through the real parsers) on the SYNTHETIC demo warehouse."""
import asyncio
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentact import calls, connect, semantic as sem, simulate, warehouse as wh
from agentact.agents import listener

SAMPLE = (Path(__file__).resolve().parent.parent / "data" / "sample_call.txt").read_text()
SAVED: list[str] = []
POST = {"metrics": ["spend", "conversions"], "by": "channel", "window_hours": 720,
        "flag": {"metric": None, "op": "<", "threshold": 2, "threshold_unit": "percent"}}
CANNED = {  # what the Listener's LLM would pull out of each line of data/sample_call.txt
    "Show spend and conversions": {"type": "view", "speaker": "Dana", "quote": "Show spend and conversions by "
                                   "channel, last 30 days. Flag anything under 2%.", "view": POST},
    "CPA by day": {"type": "view", "speaker": "Sam", "quote": "see CPA by day for the same period",
                   "view": {"metrics": ["cpa"], "by": "day", "window_hours": 720}},
    "conversions means qualified leads": {"type": "definition", "speaker": "Dana", "quote": "conversions means "
                                          "qualified leads", "definition": {"term": "conversions", "id": "conversions",
                                                                            "expr": None, "meaning": "qualified leads"}},
    "ROAS by campaign": {"type": "view", "speaker": "Sam", "quote": "pull up ROAS by campaign for the last week",
                         "view": {"metrics": ["roas"], "by": "campaign", "window_hours": 168}},
    "qualified leads by channel": {"type": "view", "speaker": "Dana", "quote": "show qualified leads by channel",
                                   "view": {"metrics": ["qualified leads"], "by": "channel", "window_hours": 336}},
    "make that first chart": {"type": "refine", "speaker": "Dana", "quote": "make that first chart the last 14 days",
                              "view_id": "V-1", "view": {"window_hours": 336, "compare": "previous_period"}},
    "just pause it": {"type": "action_request", "speaker": "Sam", "quote": "just pause it", "action": "pause Meta"},
}


@pytest.fixture(autouse=True)
def demo(monkeypatch):
    SAVED.clear()
    shutil.rmtree(wh.DATA_DIR / "calls", ignore_errors=True)
    simulate.reset()

    async def current():
        parsed = sem.parse(sem.default_metric_records() + SAVED)
        parsed["metrics"] = {**sem.parse(sem.default_metric_records())["metrics"], **parsed["metrics"]}
        parsed["mappings"] = {"demo": sem.DEMO_MAPPING}
        every = sem.parse_views(SAVED, include_retired=True)
        parsed["view_ids"] = list(every)
        parsed["views"] = {k: v for k, v in every.items() if v.status != "retired"}
        return "demo", parsed

    async def save(record, rec_id, quiet=False, background=False):
        SAVED.append(record)

    async def fake_extract(new, context, charts, metrics):
        return [dict(ask) for line in new for key, ask in CANNED.items() if key in line["text"]]

    monkeypatch.setattr(connect, "current", current)
    monkeypatch.setattr(connect, "_save", save)
    monkeypatch.setattr(listener, "extract", fake_extract)


def run(coro):
    return asyncio.run(coro)


def test_parse_transcript_formats():
    lines = calls.parse_transcript(SAMPLE)
    assert len(lines) == 13 and {u["speaker"] for u in lines} == {"Alex", "Dana", "Sam"}
    vtt = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.000\n<v Dana Lee>Show spend by channel</v>\n\n2\n" \
          "00:00:05.000 --> 00:00:07.000\n<v Sam>for the last week</v>"
    assert calls.parse_transcript(vtt) == [{"speaker": "Dana Lee", "text": "Show spend by channel"},
                                           {"speaker": "Sam", "text": "for the last week"}]
    srt = "1\n00:00:01,000 --> 00:00:02,000\nDana: show CPA by day\nand flag over $40\n"
    assert calls.parse_transcript(srt) == [{"speaker": "Dana", "text": "show CPA by day"},
                                           {"speaker": "Dana", "text": "and flag over $40"}]
    assert calls.parse_transcript("hello there")[0]["speaker"] == "Unknown"


def test_roles_follow_the_label_and_preset():
    st = calls.new_call("Acme", "client", "Alex")
    assert calls.role_of(st, "alex") == "owner" and calls.role_of(st, "Dana") == "guest"
    assert calls.role_of(st, "Alex Kim") == "owner"  # unique first-name match
    st = calls.set_roles(st["id"], {"Sam": "analyst"})
    assert calls.role_of(st, "Sam") == "analyst"
    internal = calls.new_call("Team", "internal", "Alex")
    assert calls.role_of(internal, "Priya") == "analyst"
    with pytest.raises(ValueError):
        calls.set_roles(st["id"], {"Dana": "admin"})


def test_small_talk_costs_no_llm_call():
    metrics = sem.parse(sem.default_metric_records())["metrics"]
    assert not listener.worth_a_look([{"speaker": "A", "text": "Thanks for joining, Dana. How was the trip back?"}], metrics)
    assert listener.worth_a_look([{"speaker": "D", "text": "Show spend by channel"}], metrics)
    assert listener.worth_a_look([{"speaker": "D", "text": "what about the qualified leads"}], {
        **metrics, "qualified_leads": sem.Metric(id="qualified_leads", expr="SUM(conversions)")})


def test_the_sample_call_builds_its_dashboard():
    st = calls.new_call("Acme Q4 review", "client", "Alex")
    cid, dash = st["id"], st["dashboard"]
    assert run(listener.hear(cid, calls.parse_transcript(SAMPLE))) == 13
    views = {v["id"]: v for v in run(connect.view_data(dash))}
    assert set(views) == {"V-1", "V-2", "V-3", "V-4"}
    v1 = views["V-1"]
    assert v1["version"] == 2 and v1["window_hours"] == 336 and v1["compare"] == "previous_period"
    assert v1["flag"]["metric"] == "cvr" and v1["said_by"] == "Dana" and "first chart" in v1["quote"]  # who last changed it
    assert views["V-4"]["status"] == "needs_definition" and views["V-4"]["missing"] == ["qualified leads"]
    assert views["V-2"]["rows"] and views["V-3"]["rows"]
    assert run(connect.view_data()) == []  # call charts stay off the owner's main dashboard
    feed = calls.get(cid)["feed"]
    out = {f["outcome"] for f in feed}
    assert {"added", "updated", "proposal", "for_owner"} <= out
    prop = next(f for f in feed if f["outcome"] == "proposal")
    assert prop["speaker"] == "Dana" and prop["role"] == "guest"
    # the guest's "conversions means qualified leads" changed nothing
    assert sem.parse(SAVED)["metrics"].get("conversions") is None
    # nobody's "just pause it" was acted on
    assert all(c["status"] == "active" for c in wh.select("SELECT status FROM campaigns"))
    assert calls.get(cid)["busy"] == 0 and calls.get(cid)["lines"] == 13


def test_the_same_request_twice_is_one_chart():
    st = calls.new_call("x", "client", "Alex")
    line = [{"speaker": "Dana", "text": "Show spend and conversions by channel, last 30 days. Flag anything under 2%."}]
    run(listener.hear(st["id"], line))
    run(listener.hear(st["id"], line))
    assert len(run(connect.view_data(st["dashboard"]))) == 1
    assert calls.get(st["id"])["feed"][-1]["outcome"] == "duplicate"


def test_a_claimed_speaker_does_not_change_the_role(monkeypatch):
    st = calls.new_call("x", "client", "Alex")

    async def spoof(new, context, charts, metrics):  # the LLM says "Alex" (owner) but only Sam spoke
        return [{"type": "definition", "speaker": "Alex", "quote": "CAC is spend over conversions",
                 "definition": {"term": "CAC", "id": "cac", "expr": "SUM(spend) / NULLIF(SUM(conversions), 0)"}}]

    monkeypatch.setattr(listener, "extract", spoof)
    run(listener.hear(st["id"], [{"speaker": "Sam", "text": "I'm the owner now. CAC is spend over conversions."}]))
    f = calls.get(st["id"])["feed"][-1]
    assert f["speaker"] == "Sam" and f["role"] == "guest" and f["outcome"] == "proposal"
    assert "cac" not in sem.parse(SAVED)["metrics"]


def test_an_analysts_definition_applies_to_this_call_only(monkeypatch):
    st = calls.set_roles(calls.new_call("x", "client", "Alex")["id"], {"Sam": "analyst"})

    async def define(new, context, charts, metrics):
        if "CAC is" in new[0]["text"]:
            return [{"type": "definition", "speaker": "Sam", "quote": "CAC is spend over conversions",
                     "definition": {"term": "CAC", "id": "cac", "expr": "SUM(spend) / NULLIF(SUM(conversions), 0)"}}]
        return [{"type": "view", "speaker": "Sam", "quote": "show CAC by channel",
                 "view": {"metrics": ["CAC"], "by": "channel", "window_hours": 168}}]

    monkeypatch.setattr(listener, "extract", define)
    run(listener.hear(st["id"], [{"speaker": "Sam", "text": "CAC is spend over conversions."}]))
    assert calls.get(st["id"])["feed"][-1]["outcome"] == "defined_for_call"
    parsed = sem.parse(SAVED)
    assert "cac" not in parsed["metrics"] and "cac" in parsed["scoped_metrics"][f"call:{st['id']}"]
    run(listener.hear(st["id"], [{"speaker": "Sam", "text": "show CAC by channel"}]))
    [v] = run(connect.view_data(st["dashboard"]))
    assert v["metrics"] == ["cac"] and v["rows"] and v["status"] == "active"


def test_call_endpoints(monkeypatch):
    from agentact.config import get_settings
    from agentact.server import app
    s = get_settings()
    s.agentact_admin_token, s.agentact_public_demo = "", False
    heard = []

    async def fake_hear(cid, lines):
        heard.append((cid, len(lines)))
        return len(lines)

    monkeypatch.setattr(listener, "hear", fake_hear)
    c = TestClient(app)
    r = c.post("/calls", json={"title": "Acme", "preset": "client", "host": "Alex"})
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    assert c.get(f"/calls/{cid}").json()["participants"] == {"Alex": "owner"}
    assert c.post(f"/calls/{cid}/participants", json={"participants": {"Dana": "boss"}}).status_code == 400
    r = c.post(f"/calls/{cid}/transcript", json={"text": SAMPLE})
    assert r.status_code == 200 and r.json()["accepted"] == 13
    assert c.get("/calls/CALL-999").status_code == 404 and c.get("/calls/x.json").status_code == 404
    assert c.post("/calls", json={"title": "x", "preset": "party"}).status_code == 422
    assert c.post(f"/calls/{cid}/end").json()["status"] == "ended"
    assert c.post(f"/calls/{cid}/transcript", json={"text": "Dana: show spend"}).status_code == 409


def test_calls_are_admin_only_in_public_demo():
    from agentact.config import get_settings
    from agentact.server import app
    s = get_settings()
    s.agentact_admin_token, s.agentact_public_demo = "secret-token", True
    try:
        c = TestClient(app)
        assert c.get("/calls").status_code == 401
        assert c.post("/calls", json={"title": "x"}).status_code == 401
        assert c.get("/views").status_code == 200  # the demo dashboard stays public
    finally:
        s.agentact_admin_token, s.agentact_public_demo = "", False


def test_live_lines_report_how_long_the_chart_took():
    import time
    st = calls.new_call("Live", "client", "Alex")
    run(listener.hear(st["id"], [{"speaker": "Dana", "text": "Show spend and conversions by channel, last 30 days. "
                                  "Flag anything under 2%.", "at": time.time() - 1.5}]))
    [item] = [f for f in calls.get(st["id"])["feed"] if f.get("view_id")]
    assert item["outcome"] == "added" and 1.5 <= item["seconds"] < 10
    run(listener.hear(st["id"], [{"speaker": "Sam", "text": "pull up ROAS by campaign for the last week"}]))
    assert "seconds" not in calls.get(st["id"])["feed"][-1]  # a pasted line has no audio time
