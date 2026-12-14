"""API-key connectors with disallowed header names are refused before any outbound call."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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
        save_if_target_unchanged=MagicMock(return_value=True),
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

    def _fake_save(conn, changes, **_kwargs):
        for k, v in changes.items():
            setattr(conn, k, v)
        return conn.save_if_target_unchanged(changes)

    with (
        patch.object(proxy, "_post_with_fallback") as post_mock,
        patch("ee.falcon_ai.mcp_proxy.save_connector", side_effect=_fake_save),
    ):
        result = proxy.discover_tools_sync(connector)

    post_mock.assert_not_called()
    assert result["success"] is False
    assert "re-save" in result["error"].lower()
    assert connector.is_verified is False
    assert "re-save" in connector.last_error.lower()
    connector.save_if_target_unchanged.assert_called_once()


def test_discover_tools_async_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("Proxy-Authorization")

    def _fake_save(conn, changes, **_kwargs):
        for k, v in changes.items():
            setattr(conn, k, v)
        return conn.save_if_target_unchanged(changes)

    with (
        patch.object(proxy, "_async_post_with_fallback", new=AsyncMock()) as post_mock,
        patch("ee.falcon_ai.mcp_proxy.save_connector", side_effect=_fake_save),
    ):
        result = asyncio.run(proxy.discover_tools(connector))

    post_mock.assert_not_called()
    assert result["success"] is False
    assert "re-save" in result["error"].lower()
    assert connector.is_verified is False
    assert "re-save" in connector.last_error.lower()
    connector.save_if_target_unchanged.assert_called_once()


def test_test_connection_sync_refuses_without_outbound_call():
    proxy = MCPConnectorProxy()
    connector = _connector("Host")

    with patch.object(proxy, "_post_with_fallback") as post_mock:
        result = proxy.test_connection_sync(connector)

    post_mock.assert_not_called()
    assert result["success"] is False
    assert "re-save" in result["error"].lower()
