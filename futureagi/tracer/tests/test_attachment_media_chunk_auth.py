"""Tests for bounded re-authorization cadence in RevocableBody."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

from tracer.services.attachments.contract import AttachmentError
from tracer.views import attachment_media


def _make_blob(size: int):
    return SimpleNamespace(identity="blob-id", byte_length=size)


def test_multichunk_stream_skips_redundant_per_chunk_rechecks(monkeypatch):
    size = attachment_media.CHUNK_BYTES * 4
    payload = b"a" * size
    blob = _make_blob(size)
    check = Mock(return_value=(None, blob, None))
    body = io.BytesIO(payload)
    store = SimpleNamespace(open_range=Mock(return_value=body))

    monkeypatch.setattr(attachment_media.time, "monotonic", lambda: 100.0)
    stream = attachment_media.RevocableBody(check, store, blob, 0, size - 1)
    chunks = list(stream)

    assert len(chunks) == 4
    assert b"".join(chunks) == payload
    assert body.closed
    assert check.call_count == 2


def test_multichunk_stream_rechecks_and_stops_when_revoked_after_interval(monkeypatch):
    size = attachment_media.CHUNK_BYTES * 3
    payload = b"b" * size
    blob = _make_blob(size)
    check = Mock(
        side_effect=[
            (None, blob, None),
            (None, blob, None),
            AttachmentError("not_found", 404),
        ]
    )
    body = io.BytesIO(payload)
    store = SimpleNamespace(open_range=Mock(return_value=body))

    now = [100.0]
    monkeypatch.setattr(attachment_media.time, "monotonic", lambda: now[0])
    stream = attachment_media.RevocableBody(check, store, blob, 0, size - 1)

    first = next(stream)
    assert len(first) == attachment_media.CHUNK_BYTES
    assert check.call_count == 2

    now[0] = 102.0
    second = next(stream)
    assert len(second) == attachment_media.CHUNK_BYTES
    assert check.call_count == 2

    now[0] = 105.0
    remaining = list(stream)
    assert remaining == []
    assert body.closed
    assert check.call_count == 3


def test_multichunk_stream_rechecks_when_read_crosses_interval(monkeypatch):
    size = attachment_media.CHUNK_BYTES * 2
    payload = b"c" * size
    blob = _make_blob(size)
    check = Mock(
        side_effect=[
            (None, blob, None),
            (None, blob, None),
            AttachmentError("not_found", 404),
        ]
    )
    now = [100.0]

    class AdvancingBody:
        def __init__(self, data: bytes):
            self._bio = io.BytesIO(data)
            self.closed = False
            self.reads = 0

        def read(self, n: int) -> bytes:
            self.reads += 1
            if self.reads == 2:
                now[0] = 105.5
            return self._bio.read(n)

        def close(self) -> None:
            self.closed = True
            self._bio.close()

    body = AdvancingBody(payload)
    store = SimpleNamespace(open_range=Mock(return_value=body))
    monkeypatch.setattr(attachment_media.time, "monotonic", lambda: now[0])
    stream = attachment_media.RevocableBody(check, store, blob, 0, size - 1)

    first = next(stream)
    assert len(first) == attachment_media.CHUNK_BYTES
    assert check.call_count == 2

    now[0] = 104.0
    assert list(stream) == []
    assert body.closed
    assert check.call_count == 3
