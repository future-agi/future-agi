"""Concurrency tests for the client-side KB upload ClickHouse semaphores."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from agentic_eval.core.embeddings import embedding_manager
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


def test_embedding_manager_bulk_insert_throttles_concurrent_ch_writes(monkeypatch):
    limit = 2
    sem = threading.BoundedSemaphore(limit)
    monkeypatch.setattr(embedding_manager, "_CH_WRITE_ADMISSION", sem)

    state_lock = threading.Lock()
    active = 0
    peak = 0
    entered = threading.Barrier(limit)

    class _StubVectorDB:
        def create_table(self, _table_name):
            return None

        def bulk_upsert_vectors(self, **_kwargs):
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
                return ["id-1"]
            finally:
                with state_lock:
                    active -= 1

        def close(self):
            return None

    monkeypatch.setattr(embedding_manager, "ClickHouseVectorDB", _StubVectorDB)
    mgr = embedding_manager.EmbeddingManager.__new__(embedding_manager.EmbeddingManager)

    def _run_one(idx: int):
        return mgr.bulk_insert_vectors(
            table_name="syn",
            eval_id="kb-1",
            vectors=[[0.1, 0.2]],
            metadata_list=[{"item_id": f"item-{idx}"}],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run_one, range(6)))

    assert len(results) == 6
    assert peak == limit
    assert active == 0
    assert sem.acquire(blocking=False) is True
    sem.release()


def test_embedding_manager_releases_write_slot_on_error(monkeypatch):
    sem = threading.BoundedSemaphore(1)
    monkeypatch.setattr(embedding_manager, "_CH_WRITE_ADMISSION", sem)

    class _FailingVectorDB:
        def create_table(self, _table_name):
            return None

        def bulk_upsert_vectors(self, **_kwargs):
            raise RuntimeError("ch unavailable")

        def close(self):
            return None

    monkeypatch.setattr(embedding_manager, "ClickHouseVectorDB", _FailingVectorDB)
    mgr = embedding_manager.EmbeddingManager.__new__(embedding_manager.EmbeddingManager)

    with pytest.raises(RuntimeError, match="ch unavailable"):
        mgr.bulk_insert_vectors(
            table_name="syn",
            eval_id="kb-1",
            vectors=[[0.1, 0.2]],
            metadata_list=[{"item_id": "item-1"}],
        )

    assert sem.acquire(blocking=False) is True
    sem.release()
