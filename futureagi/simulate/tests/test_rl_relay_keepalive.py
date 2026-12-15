"""Regression tests for Point 6 (TH-15383): SSE keepalive comments in rl_sessions._chunks."""

from __future__ import annotations

import asyncio
import time

from simulate.services import rl_sessions


class _SlowUpstream:
    def __init__(self, payloads: list[bytes], delay_seconds: float) -> None:
        self._payloads = payloads
        self._delay_seconds = delay_seconds
        self.closed = False

    def iter_content(self, chunk_size=None):
        for payload in self._payloads:
            time.sleep(self._delay_seconds)
            yield payload

    def close(self) -> None:
        self.closed = True


def test_chunks_emits_sse_keepalive_without_polluting_on_done():
    upstream = _SlowUpstream([b"data: {\"finished\": true}\n\n"], delay_seconds=0.14)
    recorded: list[bytes] = []

    async def _collect():
        return [
            chunk
            async for chunk in rl_sessions._chunks(
                upstream,
                event_stream=True,
                on_done=recorded.append,
                keepalive_seconds=0.05,
            )
        ]

    chunks = asyncio.run(_collect())
    assert upstream.closed is True
    keepalives = [c for c in chunks if c == b": keepalive\n\n"]
    payloads = [c for c in chunks if c != b": keepalive\n\n"]
    assert len(keepalives) >= 2
    assert payloads == [b"data: {\"finished\": true}\n\n"]
    assert recorded == [b"data: {\"finished\": true}\n\n"]


def test_chunks_does_not_emit_keepalive_for_non_event_stream():
    upstream = _SlowUpstream([b'{"ok": true}'], delay_seconds=0.12)
    recorded: list[bytes] = []

    async def _collect():
        return [
            chunk
            async for chunk in rl_sessions._chunks(
                upstream,
                event_stream=False,
                on_done=recorded.append,
                keepalive_seconds=0.04,
            )
        ]

    chunks = asyncio.run(_collect())
    assert upstream.closed is True
    assert chunks == [b'{"ok": true}']
    assert recorded == [b'{"ok": true}']


def test_chunks_does_not_emit_keepalive_mid_sse_event():
    class _SplitUpstream:
        def __init__(self) -> None:
            self.closed = False

        def iter_content(self, chunk_size=None):
            yield b"event: chunk\nda"
            time.sleep(0.14)
            yield b'ta: {"x":1}\n\n'

        def close(self) -> None:
            self.closed = True

    upstream = _SplitUpstream()
    recorded: list[bytes] = []

    async def _collect():
        return [
            chunk
            async for chunk in rl_sessions._chunks(
                upstream,
                event_stream=True,
                on_done=recorded.append,
                keepalive_seconds=0.05,
            )
        ]

    chunks = asyncio.run(_collect())
    assert upstream.closed is True
    assert b": keepalive\n\n" not in chunks
    assert b"".join(chunks) == b'event: chunk\ndata: {"x":1}\n\n'
    assert recorded == [b'event: chunk\ndata: {"x":1}\n\n']
