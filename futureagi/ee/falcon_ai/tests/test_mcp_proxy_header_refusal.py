"""API-key connectors with disallowed header names are refused before any outbound call."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from structlog.testing import capture_logs

from ee.falcon_ai.mcp_proxy import AttemptRefused, MCPConnectorProxy


def _connector(header_name: str, *, auth_type: str = "api_key"):
    return SimpleNamespace(
        id="conn-1",
        name="legacy-connector",
        server_url="https://mcp.example.com/mcp",
        transport="streamable_http",
        auth_type=auth_type,
        auth_header_name=header_name,
        auth_header_value="encrypted-value",
        last_error="",
        is_verified=True,
    )


@pytest.mark.parametrize(
    "header_name",
    [
        "Host",
        "Metadata-Flavor",
        "Proxy-Authorization",
        "X-Forwarded-For",
        "",
        "Bad Header",
    ],
)
def test_build_headers_refuses_disallowed_api_key_header(header_name):
    proxy = MCPConnectorProxy()
    connector = _connector(header_name)

    with capture_logs() as logs, pytest.raises(AttemptRefused) as exc:
        proxy._build_headers(connector)

    assert "re-save" in str(exc.value).lower()
    assert any(entry["event"] == "mcp_connector_header_refused" for entry in logs)


def test_build_headers_allows_valid_api_key_header():
    proxy = MCPConnectorProxy()
    connector = _connector("X-API-Key")

    with patch("ee.falcon_ai.mcp_proxy.decrypt_token", return_value="secret-val"):
        headers = proxy._build_headers(connector)

    assert headers["X-API-Key"] == "secret-val"


def test_execute_tool_sync_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("Host")

    with patch.object(proxy, "_post_with_fallback") as post_mock:
        result = proxy.execute_tool_sync(connector, "ping", {})

    post_mock.assert_not_called()
    assert result["is_error"] is True
    assert "re-save" in result["content"].lower()


def test_execute_tool_async_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("X-Forwarded-For")

    with patch.object(proxy, "_async_post_with_fallback", new=AsyncMock()) as post_mock:
        result = asyncio.run(proxy.execute_tool(connector, "ping", {}))

    post_mock.assert_not_called()
    assert result["is_error"] is True
    assert "re-save" in result["content"].lower()


def test_discover_tools_sync_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("Metadata-Flavor")

    with (
        patch.object(proxy, "_post_with_fallback") as post_mock,
        patch("ee.falcon_ai.mcp_proxy.save_connector", return_value=True) as save_mock,
    ):
        result = proxy.discover_tools_sync(connector)

    post_mock.assert_not_called()
    assert result["success"] is False
    assert "re-save" in result["error"].lower()
    save_mock.assert_called_once()
    saved_connector, changes = save_mock.call_args.args
    assert saved_connector is connector
    assert changes["is_verified"] is False
    assert "re-save" in changes["last_error"].lower()
    assert save_mock.call_args.kwargs == {"discard_stale": True}


# The refusal is saved through database_sync_to_async, whose thread checks
# the connection before the (patched) save runs.
@pytest.mark.django_db
def test_discover_tools_async_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("Proxy-Authorization")

    with (
        patch.object(proxy, "_async_post_with_fallback", new=AsyncMock()) as post_mock,
        patch("ee.falcon_ai.mcp_proxy.save_connector", return_value=True) as save_mock,
    ):
        result = asyncio.run(proxy.discover_tools(connector))

    post_mock.assert_not_called()
    assert result["success"] is False
    assert "re-save" in result["error"].lower()
    save_mock.assert_called_once()
    saved_connector, changes = save_mock.call_args.args
    assert saved_connector is connector
    assert changes["is_verified"] is False
    assert "re-save" in changes["last_error"].lower()
    assert save_mock.call_args.kwargs == {"discard_stale": True}


def test_test_connection_sync_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("Host")

    with patch.object(proxy, "_post_with_fallback") as post_mock:
        result = proxy.test_connection_sync(connector)

    post_mock.assert_not_called()
    assert result["success"] is False
    assert "re-save" in result["error"].lower()
