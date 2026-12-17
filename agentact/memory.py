"""The ONLY module that imports cognee.

Cognee holds the meaning and the memory: standing orders, lessons, incidents,
metric definitions, policies, data cards and the Entire checkpoint. Every
agent reads them here, at runtime, through recall.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COGNEE_DIR = Path(os.environ.get("AGENTACT_COGNEE_DIR") or ROOT / ".cognee").resolve()

# Quiet logs and a simpler local setup; set before cognee is imported.
os.environ.setdefault("LOG_LEVEL", "ERROR")

# Keep Cognee's databases small and in this process. By default Cognee runs Kuzu and
# LanceDB in worker subprocesses (two per dataset database, each a full Python process
# with thread pools sized to the host's CPU count) and gives Kuzu a 32 GB buffer pool per
# database. On a container host that reports many CPUs that ran out of threads and grew
# by gigabytes. AgentAct already has one process owning ./.cognee, so the workers buy
# nothing here. AGENTACT_DB_THREADS / AGENTACT_KUZU_BUFFER_MB tune the caps.
DB_THREADS = max(1, int(os.environ.get("AGENTACT_DB_THREADS", "2")))
for _var in ("OMP_NUM_THREADS", "RAYON_NUM_THREADS", "LANCE_CPU_THREADS", "TOKIO_WORKER_THREADS"):
    os.environ.setdefault(_var, str(DB_THREADS))
os.environ.setdefault("TELEMETRY_DISABLED", "1")

import cognee  # noqa: E402
from cognee import SearchType  # noqa: E402

cognee.config.system_root_directory(str(COGNEE_DIR / "system"))
cognee.config.data_root_directory(str(COGNEE_DIR / "data"))
cognee.config.set_graph_database_subprocess_enabled(False)
cognee.config.set_vector_db_subprocess_enabled(False)
cognee.config.set_kuzu_num_threads(DB_THREADS)
_buf_mb = max(64, int(os.environ.get("AGENTACT_KUZU_BUFFER_MB", "256")))
cognee.config.set_kuzu_buffer_pool_size(1 << ((_buf_mb * 1024 * 1024).bit_length() - 1))  # Kuzu wants a power of 2
logging.getLogger("cognee").setLevel(logging.ERROR)


def _llm_key() -> None:
    """Cognee reads LLM_API_KEY; fall back to OPENAI_API_KEY if only that is set."""
    from .config import get_settings

    key = get_settings().openai_key
    if key and not os.environ.get("LLM_API_KEY"):
        os.environ["LLM_API_KEY"] = key
        cognee.config.set_llm_api_key(key)


_llm_key()

DATASETS = ["context", "incidents", "standing_orders", "lessons", "checkpoints", "semantics"]


@dataclass
class Item:
    text: str
    dataset: str | None = None
    score: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)


def _ontology_env() -> None:
    from .config import get_settings

    if os.environ.get("AGENTACT_NO_ONTOLOGY"):
        os.environ.pop("ONTOLOGY_FILE_PATH", None)
        return
    path = get_settings().ontology_file_path
    if path:
        full = (ROOT / path).resolve() if not os.path.isabs(path) else Path(path)
        if full.exists():
            os.environ["ONTOLOGY_FILE_PATH"] = str(full)


async def remember_text(
    text: str | list[str],
    dataset: str,
    *,
    session_id: str | None = None,
    self_improvement: bool = False,
) -> Any:
    """Store one record (one order, lesson, incident or document) in a dataset."""
    _ontology_env()
    try:
        return await cognee.remember(
            text, dataset_name=dataset, session_id=session_id, self_improvement=self_improvement
        )
    except Exception as exc:
        if "ontology" not in str(exc).lower() or not os.environ.get("ONTOLOGY_FILE_PATH"):
            raise
        logging.getLogger(__name__).warning("ontology rejected, continuing without it: %s", exc)
        os.environ.pop("ONTOLOGY_FILE_PATH", None)
        return await cognee.remember(
            text, dataset_name=dataset, session_id=session_id, self_improvement=self_improvement
        )


async def improve_dataset(dataset: str, session_ids: list[str] | None = None) -> Any:
    return await cognee.improve(dataset=dataset, session_ids=session_ids)


async def forget_dataset(dataset: str) -> None:
    try:
        await cognee.forget(dataset=dataset)
    except Exception as exc:  # dataset may not exist yet
        logging.getLogger(__name__).info("forget %s: %s", dataset, exc)


def _to_item(entry: Any, dataset: str | None) -> Item | None:
    text = getattr(entry, "text", None) or getattr(entry, "content", None)
    if not text:
        return None
    return Item(
        text=str(text),
        dataset=getattr(entry, "dataset_name", None) or dataset,
        score=getattr(entry, "score", None),
        meta=dict(getattr(entry, "metadata", {}) or {}),
    )


async def recall_items(
    query: str,
    datasets: list[str],
    top_k: int = 15,
    *,
    exact: bool = True,
) -> list[Item]:
    """Recall raw records (chunks, no LLM) from each dataset.

    Queries each dataset separately, so one missing dataset never hides the others.
    """
    out: list[Item] = []
    for ds in datasets:
        try:
            res = await cognee.recall(
                query,
                query_type=SearchType.CHUNKS if exact else None,
                datasets=[ds],
                top_k=top_k,
                auto_route=False,
            )
        except Exception as exc:
            logging.getLogger(__name__).info("recall %s failed: %s", ds, exc)
            continue
        for entry in res or []:
            item = _to_item(entry, ds)
            if item:
                out.append(item)
    return out


async def ask(query: str, datasets: list[str], session_id: str | None = None) -> str:
    """Graph completion: an LLM answer grounded in the recalled graph."""
    res = await cognee.recall(
        query,
        query_type=SearchType.GRAPH_COMPLETION,
        datasets=datasets,
        session_id=session_id,
        auto_route=False,
    )
    texts = [i.text for i in (_to_item(e, None) for e in res or []) if i]
    return "\n".join(texts)


async def graph_html(dataset: str | None = None) -> str:
    return await cognee.visualize_graph(dataset=dataset)


async def add_feedback(session_id: str, qa_id: str, text: str, score: int) -> Any:
    return await cognee.session.add_feedback(session_id, qa_id, text, score)


def run(coro):
    return asyncio.run(coro)
