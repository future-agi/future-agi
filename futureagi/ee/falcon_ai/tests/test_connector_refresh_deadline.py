"""A hanging OAuth token endpoint must not stall the event loop, and the
refresh must give up at one total deadline."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from ee.falcon_ai import mcp_proxy, oauth_client
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy


@pytest.fixture
def connector():
    return SimpleNamespace(
        name="crm",
        auth_type="oauth",
        server_url="https://mcp.example.com",
        transport="http",
        access_token="old-access",
        refresh_token="old-refresh",
    )


@pytest.fixture
def hanging_refresh(monkeypatch):
    """A token refresh that blocks until released, leaving tokens untouched."""
    release = threading.Event()

    def hang(connector, before_save=None):
        release.wait(timeout=10)
        return "late-token"

    monkeypatch.setattr(oauth_client, "get_valid_access_token", hang)
    monkeypatch.setattr(MCPConnectorProxy, "TOKEN_REFRESH_DEADLINE", 0.2)
    yield release
    release.set()


class TestRefreshDeadline:
    async def test_hanging_refresh_does_not_block_the_event_loop(
        self, connector, hanging_refresh
    ):
        started = time.monotonic()
        ticks = [started]
        finished_at = []

        async def ticker():
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks.append(time.monotonic())

        async def call():
            result = await MCPConnectorProxy().execute_tool(connector, "lookup", {})
            finished_at.append(time.monotonic())
            return result

        result, _ = await asyncio.gather(call(), ticker())

        gaps = [
            later - earlier for earlier, later in zip(ticks, ticks[1:], strict=False)
        ]
        assert len(ticks) == 6
        # A blocked loop would stall the first tick for the whole 0.2s deadline.
        assert max(gaps) < 0.15
        # The ticker finished while the refresh was still pending.
        assert ticks[-1] < finished_at[0]
        assert result["is_error"] is True

    async def test_execute_tool_fails_cleanly_at_the_deadline(
        self, connector, hanging_refresh
    ):
        started = time.monotonic()
        result = await MCPConnectorProxy().execute_tool(connector, "lookup", {})

        assert time.monotonic() - started < 5
        assert result["is_error"] is True
        assert mcp_proxy.TOKEN_REFRESH_TIMEOUT in result["content"]
        assert connector.access_token == "old-access"
        assert connector.refresh_token == "old-refresh"

    async def test_discover_tools_fails_cleanly_at_the_deadline(
        self, connector, hanging_refresh
    ):
        result = await MCPConnectorProxy().discover_tools(connector)

        assert result == {"success": False, "error": mcp_proxy.TOKEN_REFRESH_TIMEOUT}
        assert connector.access_token == "old-access"

    async def test_async_build_headers_raises_at_the_deadline(
        self, connector, hanging_refresh
    ):
        with pytest.raises(mcp_proxy.TokenRefreshTimeout):
            await MCPConnectorProxy()._async_build_headers(connector)

    async def test_a_prompt_refresh_still_returns_headers(self, connector, monkeypatch):
        monkeypatch.setattr(
            oauth_client,
            "get_valid_access_token",
            lambda conn, before_save=None: "fresh-token",
        )

        headers = await MCPConnectorProxy()._async_build_headers(connector)

        assert headers["Authorization"] == "Bearer fresh-token"
