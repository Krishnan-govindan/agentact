"""Newest-version rules: plain-English cards, history, cancelling, and the question path."""
import asyncio

from agentact import memory, orders as od
from agentact.agents import intake

SO1_V1 = od.Order(id="SO-1", metric="cpa", window_hours=2, op=">", threshold=40,
                  actions=["pause_campaign", "slack_alert"], effective_from="2026-12-16T01:00:00Z")
SO1_V2 = SO1_V1.model_copy(update={"version": 2, "op": "<", "threshold": 10, "window_hours": 168,
                                   "effective_from": "2026-12-16T02:00:00Z"})
SO2 = od.Order(id="SO-2", metric="conversions", window_hours=2, op="<", threshold=3, actions=[],
               scope={"channel": "youtube"}, effective_from="2026-12-16T03:00:00Z")
T1 = od.render_order(SO1_V1, "CPA above forty, pause", "web", "s")
T2 = od.render_order(SO1_V2, "below ten over seven days", "voice", "s")
T3 = od.render_order(SO2, "alert me if YouTube sales drop below 3", "web", "s")


def test_newest_version_and_history():
    p = od.parse_records([T2, T1, T3])
    assert p["orders"]["SO-1"].version == 2
    assert [h["version"] for h in p["history"]["SO-1"]] == [2, 1]
    assert p["history"]["SO-1"][1]["words"] == "CPA above forty, pause"


def test_plain_english_and_warning():
    assert od.describe_order(SO1_V1) == ("Pause the campaign and send a Slack alert when CPA is above $40 "
                                         "over the last 2 hours · active campaigns")
    assert "7 days" in od.describe_order(SO1_V2)
    assert od.order_warning(SO1_V2) and od.order_warning(SO1_V1) is None
    assert od.describe_order(SO2).startswith("Alert only when sales are below 3")
    l1 = od.Lesson(id="L-1", pattern="all_active_zero_conversions_clicks_normal", forbid=["pause_campaign"],
                   do=["ticket_email", "phone_call"], overrides=["SO-1"])
    assert od.describe_lesson(l1) == ("When every active campaign drops to zero conversions while clicks stay "
                                      "normal: don't pause; email a tracking ticket and call you · overrides SO-1")


def test_filter_current_drops_superseded_and_cancelled():
    kept = od.filter_current([T1, T2, T3, "context without json"])
    assert T2 in kept and T1 not in kept and T3 in kept and "context without json" in kept
    gone = od.retire_record(SO2, "cancel SO-2", "web", "s", "2026-12-16T04:00:00Z")
    assert T3 not in od.filter_current([T3, gone]) and gone not in od.filter_current([T3, gone])


def _fake_items(texts, dataset):
    return [memory.Item(text=t, dataset=dataset) for t in texts]


def test_question_uses_only_the_newest_version(monkeypatch):
    seen = {}

    async def recall(query, datasets, top_k=15, **k):
        return _fake_items([T1, T2, T3], "standing_orders") if "standing_orders" in datasets else []

    def chat(system, user):
        seen["ctx"] = user
        return {"answer": "ok", "sources": []}

    monkeypatch.setattr(memory, "recall_items", recall)
    monkeypatch.setattr(intake, "chat_json", chat)
    asyncio.run(intake.answer("what are you watching for me?"))
    assert "below ten over seven days" in seen["ctx"] and "CPA above forty, pause" not in seen["ctx"]


def test_cancel_by_voice(monkeypatch):
    saved = []

    async def recall(query, datasets, top_k=15, **k):
        return _fake_items([T1, T2, T3], "standing_orders")

    async def store(record, dataset, turn, session_id, rec_id):
        saved.append(record)

    monkeypatch.setattr(memory, "recall_items", recall)
    monkeypatch.setattr(intake, "chat_json", lambda s, u: {"intent": "retire", "retire_ids": ["SO-2"],
                                                           "readback": "Cancel SO-2"})
    monkeypatch.setattr(intake, "_store", store)
    res = asyncio.run(intake.handle("Stop watching SO-2"))
    assert res["intent"] == "retire" and res["ids"] == ["SO-2"]
    p = od.parse_records([T1, T2, T3, *saved])
    assert "SO-2" not in p["orders"] and "SO-2" in p["retired"] and p["retired"]["SO-2"].version == 2


def test_two_quick_orders_get_different_ids(monkeypatch):
    """The second order arrives before the first is in memory: ids must still differ."""
    async def recall(query, datasets, top_k=15, **k):
        return _fake_items([T1], "standing_orders")

    async def store(*a, **k):
        pass

    order = {"intent": "new_order", "readback": "ok", "order": {"metric": "cpa", "window_hours": 2, "op": ">",
             "threshold": 50, "actions": ["slack_alert"], "scope": {}}}
    monkeypatch.setattr(memory, "recall_items", recall)
    monkeypatch.setattr(intake, "chat_json", lambda s, u: order)
    monkeypatch.setattr(intake, "_store", store)
    a = asyncio.run(intake.handle("first order"))["id"]
    b = asyncio.run(intake.handle("second order"))["id"]
    assert a != b and a.startswith("SO-") and b.startswith("SO-")
