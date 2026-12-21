"""Unit tests for LiteLLM aiohttp session lifecycle management."""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tfc.utils import litellm_session


class _FakeSession:
    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop or asyncio.get_running_loop()
        self.closed = False
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_session_state():
    litellm_session._MANAGED_LOOPS.clear()
    litellm_session._MANAGED_SESSIONS.clear()
    yield
    litellm_session._MANAGED_LOOPS.clear()
    litellm_session._MANAGED_SESSIONS.clear()


def test_asgi_managed_session_starts_reuses_and_closes_idempotently(monkeypatch):
    created: list[_FakeSession] = []

    def _make_session() -> _FakeSession:
        session = _FakeSession()
        created.append(session)
        return session

    fake_aiohttp = SimpleNamespace(ClientSession=_make_session)
    close_cached = AsyncMock()
    fake_litellm = SimpleNamespace(
        aclient_session=None,
        close_litellm_async_clients=close_cached,
    )
    monkeypatch.setattr(
        litellm_session,
        "_import_aiohttp_and_litellm",
        lambda: (fake_aiohttp, fake_litellm),
    )

    async def _run() -> None:
        first = await litellm_session.start_litellm_async_session()
        second = await litellm_session.start_litellm_async_session()
        assert first is second
        assert len(created) == 1
        assert fake_litellm.aclient_session is first
        assert not first.closed

        await litellm_session.close_litellm_async_session()
        assert first.closed
        assert first.close_calls == 1
        assert fake_litellm.aclient_session is None
        assert close_cached.await_count == 1

        # Second close (e.g. ASGI finally block) must be idempotent.
        await litellm_session.close_litellm_async_session()
        assert first.close_calls == 1
        assert fake_litellm.aclient_session is None

    asyncio.run(_run())


def test_managed_context_preserves_asgi_session_and_closes_ephemeral_session(
    monkeypatch,
):
    created: list[_FakeSession] = []

    def _make_session() -> _FakeSession:
        session = _FakeSession()
        created.append(session)
        return session

    fake_aiohttp = SimpleNamespace(ClientSession=_make_session)
    close_cached = AsyncMock()
    fake_litellm = SimpleNamespace(
        aclient_session=None,
        close_litellm_async_clients=close_cached,
    )
    monkeypatch.setattr(
        litellm_session,
        "_import_aiohttp_and_litellm",
        lambda: (fake_aiohttp, fake_litellm),
    )

    # Unmanaged (ephemeral) event loop: session is scoped and closed on exit.
    async def _ephemeral() -> None:
        async with litellm_session.managed_litellm_async_session() as sess:
            assert sess is created[0]
            assert fake_litellm.aclient_session is sess
            assert not sess.closed
        assert created[0].closed
        assert fake_litellm.aclient_session is None
        assert close_cached.await_count == 1

    asyncio.run(_ephemeral())

    # ASGI-managed loop: session stays open across requests until explicit close.
    async def _managed() -> None:
        shared = await litellm_session.start_litellm_async_session()
        async with litellm_session.managed_litellm_async_session() as sess:
            assert sess is shared
        assert not shared.closed
        assert fake_litellm.aclient_session is shared
        await litellm_session.close_litellm_async_session()
        assert shared.closed

    asyncio.run(_managed())


def test_sync_thread_cleanup_closes_orphan_but_preserves_asgi_managed_session(
    monkeypatch,
):
    orphan_loop = asyncio.new_event_loop()
    try:
        orphan = _FakeSession(loop=orphan_loop)
        close_cached = AsyncMock()
        fake_litellm = SimpleNamespace(
            aclient_session=orphan,
            close_litellm_async_clients=close_cached,
        )
        monkeypatch.setattr(
            litellm_session,
            "_import_aiohttp_and_litellm",
            lambda: (SimpleNamespace(), fake_litellm),
        )

        litellm_session.close_litellm_sync_thread_sessions()
        assert orphan.closed
        assert fake_litellm.aclient_session is None
        assert close_cached.await_count == 1
    finally:
        orphan_loop.close()

    # When an ASGI-managed loop owns the session, sync-thread cleanup must not
    # close or clear it.
    managed_loop = asyncio.new_event_loop()
    try:
        managed_session = _FakeSession(loop=managed_loop)
        litellm_session._MANAGED_LOOPS.add(managed_loop)
        litellm_session._MANAGED_SESSIONS[managed_loop] = managed_session
        close_cached_2 = AsyncMock()
        fake_litellm_2 = SimpleNamespace(
            aclient_session=managed_session,
            close_litellm_async_clients=close_cached_2,
        )
        monkeypatch.setattr(
            litellm_session,
            "_import_aiohttp_and_litellm",
            lambda: (SimpleNamespace(), fake_litellm_2),
        )

        litellm_session.close_litellm_sync_thread_sessions()
        assert not managed_session.closed
        assert fake_litellm_2.aclient_session is managed_session
        assert close_cached_2.await_count == 0
    finally:
        litellm_session._MANAGED_LOOPS.clear()
        litellm_session._MANAGED_SESSIONS.clear()
        managed_loop.close()


def test_asgi_lifespan_hooks_start_and_close_litellm_session(monkeypatch):
    asgi = importlib.import_module("tfc.asgi")

    start_mock = AsyncMock()
    close_litellm_mock = AsyncMock()
    close_agent_fix_mock = AsyncMock()

    monkeypatch.setattr(
        "tfc.utils.litellm_session.start_litellm_async_session", start_mock
    )
    monkeypatch.setattr(
        "tfc.utils.litellm_session.close_litellm_async_session", close_litellm_mock
    )
    monkeypatch.setattr(
        "simulate.services.agent_fix_models.close_async_clients", close_agent_fix_mock
    )

    async def _run() -> None:
        await asgi._startup_async_clients()
        assert start_mock.await_count == 1

        await asgi._shutdown_async_clients()
        assert close_agent_fix_mock.await_count == 1
        assert close_litellm_mock.await_count == 1

    asyncio.run(_run())
