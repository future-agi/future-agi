"""Concurrency tests for the client-side KB upload ClickHouse semaphores."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
from model_hub.utils import kb_indexer


def test_kb_indexer_process_content_throttles_ch_fanout(monkeypatch):
    limit = 2
    monkeypatch.setattr(
        kb_indexer,
        "_KB_CH_FANOUT_SEMAPHORE",
        threading.BoundedSemaphore(limit),
    )
    monkeypatch.setattr(kb_indexer, "close_old_connections", lambda: None)

    state_lock = threading.Lock()
    active = 0
    peak = 0
    both_entered = threading.Barrier(limit)

    class _FakeEmbeddingManager:
        def text_embeddings_available(self):
            return True

        def parallel_process_metadata(
            self, eval_id, metadatas, inputs_formater, table_name
        ):
            nonlocal active, peak
            with state_lock:
                active += 1
                peak = max(peak, active)
            try:
                try:
                    both_entered.wait(timeout=1.0)
                except threading.BrokenBarrierError:
                    pass
                time.sleep(0.03)
                return [m["chunk_id"] for m in metadatas]
            finally:
                with state_lock:
                    active -= 1

    indexer = kb_indexer.KBIndexer.__new__(kb_indexer.KBIndexer)
    indexer.chunks = []
    indexer.embedding_manager = _FakeEmbeddingManager()

    # ~180 distinct 700-char paragraphs -> 4+ batches of 50 chunks (> limit=2).
    text = "\n\n".join(f"Paragraph {i}: " + ("word " * 140) for i in range(180))
    indexer.process_content(
        text=text,
        file_id="file-1",
        kb_id="kb-1",
        organization_id="org-1",
    )

    assert peak == limit
    assert active == 0


def test_kb_indexer_semaphore_released_on_error(monkeypatch):
    sem = threading.BoundedSemaphore(1)
    monkeypatch.setattr(kb_indexer, "_KB_CH_FANOUT_SEMAPHORE", sem)
    monkeypatch.setattr(kb_indexer, "close_old_connections", lambda: None)

    class _FailingEmbeddingManager:
        def text_embeddings_available(self):
            return True

        def parallel_process_metadata(self, **_kwargs):
            raise RuntimeError("boom")

    indexer = kb_indexer.KBIndexer.__new__(kb_indexer.KBIndexer)
    indexer.chunks = []
    indexer.embedding_manager = _FailingEmbeddingManager()

    with pytest.raises(RuntimeError, match="boom"):
        indexer.process_content(
            text="short content",
            file_id="file-err",
            kb_id="kb-err",
            organization_id="org-err",
        )

    assert sem.acquire(blocking=False) is True
    sem.release()


def test_ch_vector_bulk_upsert_throttles_concurrent_writes(monkeypatch):
    limit = 2
    sem = threading.BoundedSemaphore(limit)
    monkeypatch.setattr(ClickHouseVectorDB, "_write_admission", sem)

    state_lock = threading.Lock()
    active = 0
    peak = 0
    entered = threading.Barrier(limit)

    class _StubClient:
        def execute(self, _query, *_args, **_kwargs):
            nonlocal active, peak
            with state_lock:
                active += 1
                peak = max(peak, active)
            try:
                try:
                    entered.wait(timeout=1.0)
                except threading.BrokenBarrierError:
                    pass
                time.sleep(0.03)
                return []
            finally:
                with state_lock:
                    active -= 1

    def _run_one(idx: int) -> list[str]:
        db = ClickHouseVectorDB.__new__(ClickHouseVectorDB)
        db.client = _StubClient()
        return db.bulk_upsert_vectors(
            table_name="syn",
            eval_id="kb-1",
            vectors=[[0.1, 0.2]],
            metadata_list=[{"item_id": f"item-{idx}"}],
            unique_keys=["item_id"],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run_one, range(6)))

    assert len(results) == 6
    assert peak == limit
    assert active == 0
    assert sem.acquire(blocking=False) is True
    sem.release()


def test_ch_vector_upsert_vector_releases_write_slot_on_error(monkeypatch):
    sem = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ClickHouseVectorDB, "_write_admission", sem)

    class _FailingClient:
        def execute(self, _query, *_args, **_kwargs):
            raise RuntimeError("ch unavailable")

    db = ClickHouseVectorDB.__new__(ClickHouseVectorDB)
    db.client = _FailingClient()

    with pytest.raises(RuntimeError, match="ch unavailable"):
        db.upsert_vector(
            table_name="syn",
            eval_id="kb-1",
            vector=[0.1, 0.2],
            metadata={"item_id": "item-1"},
            unique_keys=["item_id"],
        )

    assert sem.acquire(blocking=False) is True
    sem.release()
