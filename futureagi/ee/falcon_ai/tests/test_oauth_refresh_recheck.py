"""Regression tests for pre-request recheck before OAuth token refresh and post-deadline save refusal."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.utils import timezone

from ee.falcon_ai.mcp_proxy import AttemptRefused, MCPConnectorProxy
from ee.falcon_ai.oauth_client import _refresh_access_token

pytestmark = pytest.mark.unit


def _expired_oauth_connector() -> SimpleNamespace:
    return SimpleNamespace(
        pk="conn-1",
        name="demo-oauth",
        auth_type="oauth",
        server_url="https://mcp.example.com/sse",
        oauth_access_token="enc-old-access",
        oauth_refresh_token="enc-old-refresh",
        oauth_token_expires_at=timezone.now() - timedelta(minutes=5),
        oauth_client_id="client-1",
        oauth_client_secret="enc-secret",
        oauth_server_metadata={"token_endpoint": "https://auth.example.com/token"},
        last_error="",
    )


@pytest.mark.asyncio
async def test_execute_tool_runs_before_send_before_oauth_token_refresh():
    client = MCPConnectorProxy()
    connector = _expired_oauth_connector()
    before_send = AsyncMock(side_effect=AttemptRefused("Access revoked"))

    with patch("ee.falcon_ai.oauth_client.get_valid_access_token") as mock_refresh:
        result = await client.execute_tool(
            connector, "list_items", {}, before_send=before_send
        )

    assert result["is_error"] is True
    assert "Access revoked" in result["content"]
    before_send.assert_awaited_once()
    mock_refresh.assert_not_called()


def test_execute_tool_sync_runs_before_send_before_oauth_token_refresh():
    client = MCPConnectorProxy()
    connector = _expired_oauth_connector()
    before_send = MagicMock(side_effect=AttemptRefused("Connector disabled"))

    with patch("ee.falcon_ai.oauth_client.get_valid_access_token") as mock_refresh:
        result = client.execute_tool_sync(
            connector, "list_items", {}, before_send=before_send
        )

    assert result["is_error"] is True
    assert "Connector disabled" in result["content"]
    before_send.assert_called_once()
    mock_refresh.assert_not_called()


def test_refresh_access_token_does_not_save_when_before_save_refuses():
    connector = _expired_oauth_connector()

    def _deadline_expired():
        raise AttemptRefused("Call deadline exceeded")

    with (
        patch("ee.falcon_ai.oauth_client._decode_token", return_value="plain-refresh"),
        patch(
            "ee.falcon_ai.oauth_client._encode_token", side_effect=lambda v: f"enc:{v}"
        ),
        patch("ee.falcon_ai.oauth_client.check_connector_call_address"),
        patch(
            "ee.falcon_ai.oauth_client._bounded_request_json",
            return_value={"access_token": "new-tok", "expires_in": 3600},
        ),
        patch("ee.falcon_ai.oauth_client.save_registration") as mock_save,
    ):
        with pytest.raises(AttemptRefused, match="Call deadline exceeded"):
            _refresh_access_token(connector, before_save=_deadline_expired)

    mock_save.assert_not_called()
