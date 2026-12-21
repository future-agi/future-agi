"""Concurrency tests for the client-side KB upload ClickHouse semaphore."""

from __future__ import annotations

import threading
import time

import pytest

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
