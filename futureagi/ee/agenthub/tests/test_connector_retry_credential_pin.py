"""Tests for credential-fingerprint pinning on connector tool retry attempts."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import check_connector_tool_attempt


def _make_connector(*, server_url: str, transport: str, api_key: str, tool_name: str):
    return SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        server_url=server_url,
        transport=transport,
        auth_type="api_key",
        auth_header_name="Authorization",
        auth_header_value=f"Bearer {api_key}",
        auth_config={"api_key": api_key},
        oauth_access_token="",
        oauth_refresh_token="",
        oauth_token_endpoint="",
        oauth_client_id="",
        oauth_client_secret="",
        custom_headers={},
        is_active=True,
        is_verified=True,
        cached_tools=[{"name": tool_name, "enabled": True}],
        tool_policy=None,
    )


def test_check_connector_tool_attempt_refuses_rotated_credential_on_same_url():
    """Rotating a connector credential on the same URL causes retry recheck to refuse."""
    tool_name = "search_docs"
    initial = _make_connector(
        server_url="https://mcp.example.com/sse",
        transport="sse",
        api_key="key-v1-initial",
        tool_name=tool_name,
    )
    rotated = _make_connector(
        server_url="https://mcp.example.com/sse",
        transport="sse",
        api_key="key-v2-rotated",
        tool_name=tool_name,
    )
    rotated.id = initial.id
    rotated.organization_id = initial.organization_id

    expected_target = (
        initial.server_url,
        initial.transport,
        MCPConnectorProxy._credential_fingerprint(initial),
    )

    qs = MagicMock()
    qs.filter.return_value = qs

    with (
        patch(
            "ee.falcon_ai.models.MCPConnector.objects.select_related", return_value=qs
        ),
        patch(
            "ee.falcon_ai.mcp_tools._enabled_tool_schemas",
            return_value=[{"name": tool_name}],
        ),
        patch("ee.falcon_ai.mcp_tools._caller_has_connector_access", return_value=True),
    ):
        qs.get.return_value = initial
        assert (
            check_connector_tool_attempt(
                connector_id=initial.id,
                tool_name=tool_name,
                caller=SimpleNamespace(pk=uuid4()),
                organization_id=initial.organization_id,
                expected_target=expected_target,
            )
            is None
        )

        qs.get.return_value = rotated
        refusal = check_connector_tool_attempt(
            connector_id=initial.id,
            tool_name=tool_name,
            caller=SimpleNamespace(pk=uuid4()),
            organization_id=initial.organization_id,
            expected_target=expected_target,
        )
        assert refusal == f"Tool '{tool_name}' is no longer available"
