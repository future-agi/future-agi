"""Unit and integration tests for LiteLLM async client lifecycle cleanup."""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tfc.utils import litellm_session


class _FakeAsyncClient:
    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop
        self.closed = False
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_managed_loops():
    litellm_session._MANAGED_LOOPS.clear()
    yield
    litellm_session._MANAGED_LOOPS.clear()


def test_asgi_shutdown_closes_litellm_cached_clients_without_touching_aclient_session(
    monkeypatch,
):
    close_cached = AsyncMock()
    sentinel = object()
    fake_litellm = SimpleNamespace(
        aclient_session=sentinel,
        close_litellm_async_clients=close_cached,
    )
    monkeypatch.setattr(litellm_session, "_import_litellm", lambda: fake_litellm)

    async def _run() -> None:
        litellm_session.register_litellm_asgi_loop()
        assert fake_litellm.aclient_session is sentinel

        await litellm_session.close_litellm_async_clients()
        assert close_cached.await_count == 1
        assert fake_litellm.aclient_session is sentinel

    asyncio.run(_run())


def test_managed_context_closes_only_current_ephemeral_loop_clients(monkeypatch):
    other_loop = asyncio.new_event_loop()
    try:
        other_client = _FakeAsyncClient(loop=other_loop)
        current_clients: list[_FakeAsyncClient] = []
        cache_dict: dict[str, _FakeAsyncClient] = {
            f"client-{id(other_loop)}": other_client,
        }
        ttl_dict: dict[str, float] = {f"client-{id(other_loop)}": 999999.0}
        sentinel = object()
        fake_litellm = SimpleNamespace(
            aclient_session=sentinel,
            in_memory_llm_clients_cache=SimpleNamespace(
                cache_dict=cache_dict,
                ttl_dict=ttl_dict,
            ),
            close_litellm_async_clients=AsyncMock(),
        )
        monkeypatch.setattr(litellm_session, "_import_litellm", lambda: fake_litellm)

        async def _ephemeral() -> None:
            loop = asyncio.get_running_loop()
            client = _FakeAsyncClient(loop=loop)
            current_clients.append(client)
            key = f"client-{id(loop)}"
            cache_dict[key] = client
            ttl_dict[key] = 999999.0

            async with litellm_session.managed_litellm_async_session():
                assert fake_litellm.aclient_session is sentinel
                assert not client.closed

            assert client.closed
            assert client.close_calls == 1
            assert key not in cache_dict
            assert key not in ttl_dict
            # Another loop's cached client must remain untouched.
            assert not other_client.closed
            assert f"client-{id(other_loop)}" in cache_dict
            assert fake_litellm.aclient_session is sentinel
            assert fake_litellm.close_litellm_async_clients.await_count == 0

        asyncio.run(_ephemeral())
    finally:
        other_loop.close()


def test_managed_context_on_asgi_loop_defers_close_until_shutdown(monkeypatch):
    close_cached = AsyncMock()
    cache_dict: dict[str, _FakeAsyncClient] = {}
    fake_litellm = SimpleNamespace(
        aclient_session=None,
        in_memory_llm_clients_cache=SimpleNamespace(cache_dict=cache_dict),
        close_litellm_async_clients=close_cached,
    )
    monkeypatch.setattr(litellm_session, "_import_litellm", lambda: fake_litellm)

    async def _managed() -> None:
        loop = asyncio.get_running_loop()
        litellm_session.register_litellm_asgi_loop()
        client = _FakeAsyncClient(loop=loop)
        cache_dict[f"client-{id(loop)}"] = client

        async with litellm_session.managed_litellm_async_session():
            pass

        assert not client.closed
        assert close_cached.await_count == 0

        await litellm_session.close_litellm_async_clients()
        assert close_cached.await_count == 1

    asyncio.run(_managed())


def test_asgi_lifespan_hooks_register_and_close_litellm_clients(monkeypatch):
    asgi = importlib.import_module("tfc.asgi")

    register_calls: list[bool] = []
    close_litellm_mock = AsyncMock()
    close_agent_fix_mock = AsyncMock()

    monkeypatch.setattr(
        "tfc.utils.litellm_session.register_litellm_asgi_loop",
        lambda: register_calls.append(True),
    )
    monkeypatch.setattr(
        "tfc.utils.litellm_session.close_litellm_async_clients", close_litellm_mock
    )
    monkeypatch.setattr(
        "simulate.services.agent_fix_models.close_async_clients", close_agent_fix_mock
    )

    async def _run() -> None:
        await asgi._startup_async_clients()
        assert register_calls == [True]

        await asgi._shutdown_async_clients()
        assert close_agent_fix_mock.await_count == 1
        assert close_litellm_mock.await_count == 1

    asyncio.run(_run())


def test_real_litellm_acompletion_succeeds_with_managed_session_and_asgi_loop():
    """Exercise real litellm + openai against a local stub HTTP endpoint.

    Catches any regression that assigns an incompatible client (such as
    ``aiohttp.ClientSession``) to ``litellm.aclient_session``.
    """
    litellm = pytest.importorskip("litellm")

    payload = json.dumps(
        {
            "id": "chatcmpl-stub-1",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-4o-mini",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "OK pong"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "total_tokens": 3,
            },
        }
    ).encode("utf-8")

    class _StubOpenAIHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubOpenAIHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    api_base = f"http://127.0.0.1:{port}"
    try:

        async def _ephemeral_call() -> str:
            async with litellm_session.managed_litellm_async_session():
                resp = await litellm.acompletion(
                    model="openai/gpt-4o-mini",
                    api_base=api_base,
                    api_key="test-key",
                    messages=[{"role": "user", "content": "ping"}],
                )
                return resp.choices[0].message.content

        assert asyncio.run(_ephemeral_call()) == "OK pong"

        async def _asgi_call() -> str:
            litellm_session.register_litellm_asgi_loop()
            try:
                async with litellm_session.managed_litellm_async_session():
                    resp = await litellm.acompletion(
                        model="openai/gpt-4o-mini",
                        api_base=api_base,
                        api_key="test-key",
                        messages=[{"role": "user", "content": "ping"}],
                    )
                    return resp.choices[0].message.content
            finally:
                await litellm_session.close_litellm_async_clients()

        assert asyncio.run(_asgi_call()) == "OK pong"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
