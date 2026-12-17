"""Phase K: the semantics kept in the process (fast charts on a call), background writes to
memory, and live audio chunks from the browser, with memory, transcription and the Listener
faked. Campaign data is the SYNTHETIC demo."""
import asyncio
import shutil
import time

import pytest
from fastapi.testclient import TestClient

from agentact import bus, calls, connect, llm, memory, semantic as sem, simulate, warehouse as wh
from agentact.agents import listener

STORE: list[str] = []  # what "Cognee" holds
COUNT = {"recall": 0, "remember": 0}


def run(coro):
    return asyncio.run(coro)


def view_record(vid: str, dashboard: str | None = None, metric: str = "spend") -> str:
    metrics = sem.parse(sem.default_metric_records())["metrics"]
    v, _ = sem.build_view({"metrics": [metric], "by": "channel", "window_hours": 168}, metrics, vid=vid, version=1)
    v.dashboard = dashboard
    return sem.render_view(v, "test", metrics)


@pytest.fixture(autouse=True)
def fake_memory(monkeypatch):
    STORE[:] = sem.default_metric_records()
    COUNT.update(recall=0, remember=0)
    connect.invalidate()
    connect._LOCAL.clear()
    connect._WRITER.update(queue=None, task=None, loop=None)
    monkeypatch.setattr(connect, "RETRY_DELAY", 0)

    async def recall_items(query, datasets, top_k=15, **kw):
        COUNT["recall"] += 1
        return [memory.Item(text=t, dataset="semantics") for t in STORE[:top_k]]

    async def remember_text(text, dataset, **kw):
        await asyncio.sleep(0.05)  # Cognee is slow; the caller must not wait for it on a call
        COUNT["remember"] += 1
        STORE.append(text)

    monkeypatch.setattr(memory, "recall_items", recall_items)
    monkeypatch.setattr(memory, "remember_text", remember_text)
    yield
    connect.invalidate()
    connect._LOCAL.clear()


def test_semantics_are_recalled_once_then_kept():
    async def go():
        await connect.current()
        await connect.current()
        assert COUNT["recall"] == 1
        connect.invalidate()
        await connect.current()
        assert COUNT["recall"] == 2
    run(go())


def test_a_write_is_seen_at_once_and_kept_after_the_next_recall():
    async def go():
        await connect.current()
        await connect._save(view_record("V-1"), "V-1")  # in line: waits for memory
        assert COUNT["remember"] == 1
        _, p = await connect.current()
        assert "V-1" in p["views"] and COUNT["recall"] == 1
        connect.invalidate()
        _, p = await connect.current()
        assert "V-1" in p["views"] and connect._LOCAL == []  # memory has it now; no local copy kept
    run(go())


def test_a_call_chart_shows_before_memory_has_it_then_is_written():
    async def go():
        await connect.current()
        t = time.monotonic()
        await connect._save(view_record("V-2", "D-1"), "V-2", quiet=True, background=True)
        assert time.monotonic() - t < 0.04 and COUNT["remember"] == 0
        _, p = await connect.current()
        assert p["views"]["V-2"].dashboard == "D-1" and connect.pending_writes() == 1
        assert await connect.flush(5) == 0
        assert COUNT["remember"] == 1 and any("V-2" in s for s in STORE)
        connect.invalidate()
        _, p = await connect.current()  # a recall that started after the write: the copy goes
        assert "V-2" in p["views"] and connect._LOCAL == []
    run(go())


def test_a_recall_during_a_background_write_keeps_the_unwritten_record():
    async def go():
        await connect.current()
        await connect._save(view_record("V-3", "D-1"), "V-3", quiet=True, background=True)
        connect.invalidate()
        _, p = await connect.current()  # memory doesn't have V-3 yet
        assert "V-3" in p["views"]
        await connect.flush(5)
    run(go())


def test_a_failed_background_write_is_dropped_and_said(monkeypatch):
    async def broken(text, dataset, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(memory, "remember_text", broken)

    async def go():
        await connect.current()
        await connect._save(view_record("V-4", "D-1"), "V-4", quiet=True, background=True)
        await connect.flush(5)
        _, p = await connect.current()
        return p
    p = run(go())
    assert "V-4" not in p["views"]
    assert any(e["step"] == "memory write FAILED" and "V-4" in e["detail"] for e in bus._events[-5:])


def test_a_failed_write_in_line_raises_and_leaves_nothing(monkeypatch):
    async def broken(text, dataset, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(memory, "remember_text", broken)

    async def go():
        await connect.current()
        with pytest.raises(RuntimeError):
            await connect._save(view_record("V-5"), "V-5")
        _, p = await connect.current()
        return p
    assert "V-5" not in run(go())["views"]


def test_new_chart_ids_count_charts_not_yet_in_memory():
    async def go():
        await connect.current()
        await connect._save(view_record("V-7", "D-1"), "V-7", quiet=True, background=True)
        res = {}
        await connect.define_view({"metrics": ["cpa"], "by": "channel", "window_hours": 168}, "x",
                                  dashboard="D-1", said_by="Dana", result=res)
        await connect.flush(5)
        return res
    assert run(go())["view_id"] == "V-8"


# ---- audio chunks -------------------------------------------------------------------------------

def test_overlap_trim_and_filler():
    assert calls.trim_overlap("show spend and conversions by", "by channel, last 30 days") == "channel, last 30 days"
    assert calls.trim_overlap("flag anything under 2%", "Under 2%. And add CTR") == "And add CTR"
    assert calls.trim_overlap("hello there", "something else") == "something else"
    # seen live: one piece wrote "2%", the next heard "percent"; the repeat starts a word in
    assert calls.trim_overlap("the rate is under 2% and also...", "percent and also add the CPA") == "add the CPA"
    assert calls.trim_overlap("we spent more on meta", "last week and also on google") == "last week and also on google"
    assert calls.trim_overlap("", "show CPA") == "show CPA"
    assert calls.clean_heard("Thank you.") == "" and calls.clean_heard("  Show   CPM ") == "Show CPM"


def test_audio_rate_limit_per_call(monkeypatch):
    monkeypatch.setattr(calls, "AUDIO_PER_MINUTE", 2)
    calls._AUDIO_HITS.clear()
    assert not calls.audio_rate_limited("CALL-1", 100.0) and not calls.audio_rate_limited("CALL-1", 101.0)
    assert calls.audio_rate_limited("CALL-1", 102.0) and not calls.audio_rate_limited("CALL-2", 102.0)
    assert not calls.audio_rate_limited("CALL-1", 161.5)  # a minute later


def test_audio_endpoint(monkeypatch):
    from agentact.config import get_settings
    from agentact.server import app
    s = get_settings()
    s.agentact_admin_token, s.agentact_public_demo = "", False
    shutil.rmtree(wh.DATA_DIR / "calls", ignore_errors=True)
    simulate.reset()
    calls._TAILS.clear()
    calls._AUDIO_HITS.clear()
    said = iter(["Show spend and conversions by", "by channel, last 30 days.", "Thank you.", "Pull up CPA by day.", "Add CTR to it."])
    prompts, heard = [], []

    def transcribe(audio, filename, prompt=None):
        prompts.append(prompt)
        return next(said)

    async def hear(cid, lines):
        heard.append(lines)
        return len(lines)

    monkeypatch.setattr(llm, "transcribe", transcribe)
    monkeypatch.setattr(listener, "hear", hear)
    c = TestClient(app)
    cid = c.post("/calls", json={"title": "Acme", "preset": "client", "host": "Alex"}).json()["id"]
    chunk, webm = b"\x1a" * 4000, {"Content-Type": "audio/webm"}

    def wait(n):
        for _ in range(100):
            if len(heard) >= n:
                return
            time.sleep(0.01)

    r = c.post(f"/calls/{cid}/audio?source=mic", content=chunk, headers=webm)
    assert r.status_code == 200, r.text
    assert r.json()["speaker"] == "Alex" and r.json()["text"] == "Show spend and conversions by"
    assert "CPA" in prompts[0]  # the metric names steer the transcription
    wait(1)
    assert heard[0][0]["speaker"] == "Alex" and isinstance(heard[0][0]["at"], float)

    r = c.post(f"/calls/{cid}/audio?source=mic&overlap=1", content=chunk, headers=webm)
    assert r.json()["text"] == "channel, last 30 days."  # the repeated word is trimmed
    assert prompts[1].endswith("Show spend and conversions by")  # the last words carry over

    r = c.post(f"/calls/{cid}/audio?source=tab", content=chunk, headers=webm)
    assert r.json()["text"] == ""  # filler: nothing for the Listener
    r = c.post(f"/calls/{cid}/audio?source=tab", content=chunk, headers=webm)
    assert r.json()["speaker"] == "Meeting audio"
    wait(3)
    assert len(heard) == 3 and heard[2][0]["speaker"] == "Meeting audio"
    assert calls.role_of(calls.get(cid), "Meeting audio") == "guest"  # no names on tab audio: the preset's role

    r = c.post(f"/calls/{cid}/audio?source=mic&speaker=Dana", content=chunk, headers=webm)
    assert r.json()["speaker"] == "Dana" and r.json()["text"] == "Add CTR to it."
    assert c.post(f"/calls/{cid}/audio?source=phone", content=chunk, headers=webm).status_code == 400
    assert c.post(f"/calls/{cid}/audio", content=chunk, headers={"Content-Type": "text/plain"}).status_code == 415
    assert c.post(f"/calls/{cid}/audio", content=b"x", headers=webm).status_code == 400
    monkeypatch.setattr(calls, "AUDIO_PER_MINUTE", 1)
    assert c.post(f"/calls/{cid}/audio", content=chunk, headers=webm).status_code == 429
    c.post(f"/calls/{cid}/end")
    assert c.post(f"/calls/{cid}/audio", content=chunk, headers=webm).status_code == 409
