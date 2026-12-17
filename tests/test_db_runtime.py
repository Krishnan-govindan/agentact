"""Cognee's databases run in-process with capped threads, and default metrics seed once.

The live check (AGENTACT_LIVE_TESTS=1, needs an OpenAI key) repeats memory reads and
asserts that no worker processes appear and the thread count stays flat: the regression
for "can't start new thread" on Railway.
"""
import asyncio
import multiprocessing as mp
import os
import threading

import pytest

from agentact import memory, seed_memory, semantic


def test_databases_in_process_with_caps():
    from cognee.infrastructure.databases.graph.config import get_graph_config
    from cognee.infrastructure.databases.vector.config import get_vectordb_config

    g, v = get_graph_config(), get_vectordb_config()
    assert g.graph_database_subprocess_enabled is False
    assert v.vector_db_subprocess_enabled is False
    assert g.kuzu_num_threads == memory.DB_THREADS >= 1
    size = g.kuzu_buffer_pool_size
    assert size <= 512 * 1024 * 1024 and size & (size - 1) == 0  # small and a power of two


def test_default_metrics_include_clicks():
    m = semantic.parse(semantic.default_metric_records())["metrics"]
    assert m["clicks"].expr == "SUM(clicks)" and "impressions" in m


def test_seed_semantics_once(monkeypatch, tmp_path):
    saved = []
    existing = semantic.default_metric_records()[:2]

    async def recall(query, datasets, top_k=15, **k):
        return [memory.Item(text=t, dataset="semantics") for t in existing]

    async def remember(text, dataset, **k):
        saved.append((dataset, list(text)))

    monkeypatch.setattr(memory, "COGNEE_DIR", tmp_path)
    monkeypatch.setattr(memory, "recall_items", recall)
    monkeypatch.setattr(memory, "remember_text", remember)
    assert asyncio.run(seed_memory.ensure_semantics()).startswith("seeded")
    assert saved and saved[0][0] == "semantics"
    assert len(saved[0][1]) == len(semantic.default_metric_records()) - 2
    assert (tmp_path / ".semantics_seeded").exists()
    assert asyncio.run(seed_memory.ensure_semantics()) == "already seeded" and len(saved) == 1


@pytest.mark.skipif(not os.environ.get("AGENTACT_LIVE_TESTS"), reason="live: set AGENTACT_LIVE_TESTS=1 (needs an OpenAI key)")
def test_memory_reads_do_not_grow_threads_or_processes():
    async def go():
        await memory.remember_text("METRIC probe · a tiny record for the thread test", "context")
        await memory.recall_items("probe", ["context"], top_k=3)  # warm up
        base = threading.active_count()
        for _ in range(15):
            await memory.recall_items("probe", ["context", "incidents", "standing_orders"], top_k=3)
        return base, threading.active_count(), len(mp.active_children())

    base, after, children = asyncio.run(go())
    assert children == 0, f"{children} database worker processes"
    assert after <= base + 3, f"threads grew from {base} to {after}"
