"""Tests for per-attempt MCP rechecks, answer-save row locks, and run source IDs."""

from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import BaseModel

from ai_tools.base import ToolContext
from ee.falcon_ai.mcp_proxy import AttemptRefused, MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper


class _DummyParams(BaseModel):
    query: str = "hello"


class _FakeConnector:
    pk = "00000000-0000-0000-0000-000000000001"
    id = pk
    name = "demo_mcp"
    url = "https://mcp.example.com"
    server_url = "https://mcp.example.com"
    auth_type = "none"
    headers = {}
    oauth_token = None
    oauth_token_expires_at = None
    oauth_refresh_token = None
    discovered_tools = [{"name": "search", "annotations": {"readOnlyHint": True}}]


def test_mcp_proxy_before_send_stops_fallback_and_retry_sync():
    proxy = MCPConnectorProxy()
    connector = _FakeConnector()
    calls = {"before_send": 0, "post": 0}

    def before_send():
        calls["before_send"] += 1
        if calls["before_send"] >= 2:
            raise AttemptRefused("Connector access revoked mid-retry.")

    def fake_post(url, payload, headers, timeout=None):
        calls["post"] += 1
        req = httpx.Request("POST", url)
        resp = httpx.Response(503, request=req)
        raise httpx.HTTPStatusError("unavailable", request=req, response=resp)

    with (
        patch.object(proxy, "_build_headers", return_value={}),
        patch.object(
            proxy,
            "_get_endpoint_urls",
            return_value=["https://mcp.example.com/a", "https://mcp.example.com/b"],
        ),
        patch.object(proxy, "_post_jsonrpc", side_effect=fake_post),
    ):
        result = proxy.execute_tool_sync(
            connector, "search", {"query": "x"}, before_send=before_send
        )

    assert result["is_error"] is True
    assert "revoked" in result["content"]
    assert calls["before_send"] == 2
    assert calls["post"] == 1


@pytest.mark.asyncio
async def test_mcp_proxy_before_send_stops_fallback_async():
    proxy = MCPConnectorProxy()
    connector = _FakeConnector()
    calls = {"before_send": 0, "post": 0}

    async def before_send():
        calls["before_send"] += 1
        if calls["before_send"] >= 2:
            raise AttemptRefused("Connector revoked before fallback.")

    async def fake_post(url, payload, headers, timeout=None):
        calls["post"] += 1
        req = httpx.Request("POST", url)
        resp = httpx.Response(502, request=req)
        raise httpx.HTTPStatusError("bad gateway", request=req, response=resp)

    with (
        patch.object(proxy, "_build_headers", return_value={}),
        patch.object(
            proxy,
            "_get_endpoint_urls",
            return_value=["https://mcp.example.com/a", "https://mcp.example.com/b"],
        ),
        patch.object(proxy, "_async_post_jsonrpc", side_effect=fake_post),
    ):
        result = await proxy.execute_tool(
            connector, "search", {"query": "x"}, before_send=before_send
        )

    assert result["is_error"] is True
    assert "revoked" in result["content"]
    assert calls["before_send"] == 2
    assert calls["post"] == 1


def test_mcp_tool_wrapper_check_attempt_raises_attempt_refused_when_unavailable():
    connector = _FakeConnector()
    wrapper = MCPToolWrapper(
        connector,
        {"name": "search", "description": "Search", "inputSchema": {"type": "object"}},
    )
    context = ToolContext(
        user=MagicMock(), organization=MagicMock(), workspace=MagicMock()
    )

    with patch("ee.falcon_ai.mcp_tools.connector_for_execution", return_value=None):
        with pytest.raises(AttemptRefused):
            wrapper._check_attempt(context)


def test_mcp_tool_wrapper_sync_passes_before_send_to_proxy():
    connector = _FakeConnector()
    wrapper = MCPToolWrapper(
        connector,
        {"name": "search", "description": "Search", "inputSchema": {"type": "object"}},
    )
    context = ToolContext(
        user=MagicMock(), organization=MagicMock(), workspace=MagicMock()
    )
    seen = {}

    def fake_exec_sync(conn, tool_name, raw_params, before_send=None):
        seen["before_send"] = before_send
        assert before_send is not None
        before_send()
        return {"content": "ok", "is_error": False}

    with (
        patch("ee.falcon_ai.mcp_tools.connector_for_execution", return_value=connector),
        patch(
            "ee.falcon_ai.mcp_tools._caller_connector_permissions",
            return_value=(True, True),
        ),
        patch.object(
            MCPConnectorProxy, "execute_tool_sync", side_effect=fake_exec_sync
        ),
    ):
        result = wrapper._call_mcp_sync(_DummyParams(query="abc"), context)

    assert result == {"content": "ok", "is_error": False}
    assert callable(seen["before_send"])
