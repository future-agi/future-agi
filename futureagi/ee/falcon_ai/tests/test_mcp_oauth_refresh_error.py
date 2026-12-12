"""OAuth connectors fail cleanly when token refresh fails instead of sending
unauthenticated requests to the remote MCP server."""

import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from ai_tools.base import ToolContext
from ee.falcon_ai import models, oauth_client, outbound
from ee.falcon_ai.mcp_proxy import OAUTH_SIGN_IN_AGAIN, MCPConnectorProxy
from ee.falcon_ai.mcp_tools import load_mcp_tools
from ee.falcon_ai.models import MCPConnector
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

LIST_URL = "/falcon-ai/mcp-connectors/"
MCP_SERVER_URL = "https://mcp.example.com/mcp"
TOKEN_URL = "https://auth.example.com/token"
METADATA = {
    "issuer": "https://auth.example.com",
    "authorization_endpoint": "https://auth.example.com/authorize",
    "token_endpoint": TOKEN_URL,
}
TOOL_NAME = "lookup"
TOOLS = [
    {
        "name": TOOL_NAME,
        "description": "Look up a record",
        "inputSchema": {"type": "object", "properties": {}},
    }
]
EXPIRED_ACCESS = "synthetic-expired-access"
STORED_REFRESH = "synthetic-stored-refresh"
REFRESHED_ACCESS = "synthetic-refreshed-access"
REFRESHED_REFRESH = "synthetic-refreshed-refresh"
NEWER_ACCESS = "synthetic-newer-access"
NEWER_REFRESH = "synthetic-newer-refresh"


@pytest.fixture
def remote_servers(monkeypatch):
    """Mock transport for both the OAuth token endpoint and the MCP server.

    The mock MCP server intentionally answers 200 even when ``Authorization``
    is absent so any unauthenticated fallback request is exposed immediately.
    """
    state = SimpleNamespace(
        token_mode="invalid_grant",
        require_session=False,
        on_token_request=None,
        token_requests=[],
        mcp_requests=[],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        auth = request.headers.get("authorization")
        if url == TOKEN_URL:
            state.token_requests.append((url, auth))
            if state.on_token_request is not None:
                callback = state.on_token_request
                state.on_token_request = None
                callback()
            if state.token_mode == "invalid_grant":
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_grant",
                        "error_description": "refresh token revoked",
                    },
                )
            if state.token_mode == "server_error":
                return httpx.Response(500, json={"error": "server_error"})
            if state.token_mode == "network_error":
                raise httpx.ConnectError("connection down", request=request)
            if state.token_mode == "empty_token":
                return httpx.Response(200, json={})
            if state.token_mode == "ok":
                return httpx.Response(
                    200,
                    json={
                        "access_token": REFRESHED_ACCESS,
                        "refresh_token": REFRESHED_REFRESH,
                        "expires_in": 3600,
                    },
                )
            return httpx.Response(500)

        body = json.loads(request.content or b"{}")
        method = body.get("method")
        state.mcp_requests.append((url, auth, method))

        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": "session-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if state.require_session and not request.headers.get("mcp-session-id"):
            return httpx.Response(400)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"tools": TOOLS},
                },
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": "ok-result"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    return state


def _oauth_connector(user, workspace, **overrides):
    fields = {
        "organization": workspace.organization,
        "workspace": workspace,
        "name": "OAuth Docs",
        "server_url": MCP_SERVER_URL,
        "transport": "streamable_http",
        "auth_type": "oauth",
        "oauth_server_metadata": METADATA,
        "oauth_client_id": "synthetic-client",
        "oauth_client_secret": oauth_client._encode_token("synthetic-secret"),
        "oauth_access_token": oauth_client._encode_token(EXPIRED_ACCESS),
        "oauth_refresh_token": oauth_client._encode_token(STORED_REFRESH),
        "oauth_token_expires_at": timezone.now() - timedelta(minutes=5),
        "is_active": True,
        "is_verified": True,
        "discovered_tools": TOOLS,
        "enabled_tool_names": [TOOL_NAME],
        "last_error": "",
        "created_by": user,
    }
    fields.update(overrides)
    return MCPConnector.objects.create(**fields)


def _row(connector):
    return MCPConnector.no_workspace_objects.get(pk=connector.pk)


def _run_chat_tool(user, workspace, *, use_async):
    organization = user.organization
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        tools = load_mcp_tools(organization, workspace)
        tool = next(t for t in tools if t.name == f"mcp_oauth_docs_{TOOL_NAME}")
        params = tool.input_model.model_validate({})
        context = ToolContext(user=user, organization=organization, workspace=workspace)
        if use_async:
            return async_to_sync(tool.async_execute)(params, context)
        return tool.execute(params, context)
    finally:
        clear_workspace_context()


@pytest.mark.django_db
class TestConnectorEndpointsOnFailingRefresh:
    @pytest.mark.parametrize(
        "token_mode",
        ["invalid_grant", "server_error", "network_error", "empty_token"],
    )
    def test_discover_endpoint_answers_sign_in_again_without_calling_mcp(
        self, auth_client, user, workspace, remote_servers, token_mode
    ):
        connector = _oauth_connector(user, workspace)
        remote_servers.token_mode = token_mode

        resp = auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

        assert resp.status_code == 502, resp.content
        payload = resp.json()
        assert payload["status"] is False
        assert payload["error"] == OAUTH_SIGN_IN_AGAIN
        assert payload["message"] == OAUTH_SIGN_IN_AGAIN
        assert "sign in again" in payload["error"].lower()
        assert "refresh token revoked" not in resp.content.decode()
        assert "connection down" not in resp.content.decode()
        assert len(remote_servers.token_requests) == 1
        assert remote_servers.mcp_requests == []

        row = _row(connector)
        assert row.is_verified is False
        assert row.last_error == OAUTH_SIGN_IN_AGAIN

        detail = auth_client.get(f"{LIST_URL}{connector.id}/")
        assert detail.status_code == 200, detail.content
        detail_data = detail.json()["result"]
        assert detail_data["is_verified"] is False
        assert detail_data["last_error"] == OAUTH_SIGN_IN_AGAIN

    @pytest.mark.parametrize(
        "token_mode",
        ["invalid_grant", "server_error", "network_error", "empty_token"],
    )
    def test_test_endpoint_answers_sign_in_again_without_calling_mcp(
        self, auth_client, user, workspace, remote_servers, token_mode
    ):
        connector = _oauth_connector(user, workspace)
        remote_servers.token_mode = token_mode

        resp = auth_client.post(f"{LIST_URL}{connector.id}/test/", {}, format="json")

        assert resp.status_code == 502, resp.content
        payload = resp.json()
        assert payload["status"] is False
        assert payload["error"] == OAUTH_SIGN_IN_AGAIN
        assert "sign in again" in payload["error"].lower()
        assert len(remote_servers.token_requests) == 1
        assert remote_servers.mcp_requests == []

    @pytest.mark.parametrize(
        "overrides",
        [
            {"oauth_refresh_token": ""},
            {"oauth_access_token": "", "oauth_refresh_token": ""},
        ],
        ids=["missing-refresh-token", "missing-access-token"],
    )
    def test_endpoints_answer_sign_in_again_when_tokens_are_missing(
        self, auth_client, user, workspace, remote_servers, overrides
    ):
        connector = _oauth_connector(user, workspace, **overrides)

        test_resp = auth_client.post(
            f"{LIST_URL}{connector.id}/test/", {}, format="json"
        )
        discover_resp = auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

        assert test_resp.status_code == 502, test_resp.content
        assert test_resp.json()["error"] == OAUTH_SIGN_IN_AGAIN
        assert discover_resp.status_code == 502, discover_resp.content
        assert discover_resp.json()["error"] == OAUTH_SIGN_IN_AGAIN
        assert remote_servers.token_requests == []
        assert remote_servers.mcp_requests == []

    def test_discover_endpoint_succeeds_with_bearer_header_after_refresh(
        self, auth_client, user, workspace, remote_servers
    ):
        connector = _oauth_connector(user, workspace)
        remote_servers.token_mode = "ok"

        resp = auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

        assert resp.status_code == 200, resp.content
        assert resp.json()["status"] is True
        assert resp.json()["discovered_count"] == 1
        assert len(remote_servers.token_requests) == 1
        assert remote_servers.mcp_requests == [
            (MCP_SERVER_URL, f"Bearer {REFRESHED_ACCESS}", "tools/list")
        ]
        row = _row(connector)
        assert row.is_verified is True
        assert row.last_error == ""
        assert oauth_client._decode_token(row.oauth_access_token) == REFRESHED_ACCESS


@pytest.mark.django_db(transaction=True)
class TestChatToolAndAsyncCallsOnFailingRefresh:
    @pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
    @pytest.mark.parametrize(
        "token_mode", ["invalid_grant", "server_error", "network_error"]
    )
    def test_chat_tool_call_answers_sign_in_again_without_calling_mcp(
        self, user, workspace, remote_servers, use_async, token_mode
    ):
        _oauth_connector(user, workspace)
        remote_servers.token_mode = token_mode

        result = _run_chat_tool(user, workspace, use_async=use_async)

        assert result.is_error is True
        assert OAUTH_SIGN_IN_AGAIN in result.content
        assert "sign in again" in result.content.lower()
        assert "refresh token revoked" not in result.content
        assert "connection down" not in result.content
        assert len(remote_servers.token_requests) == 1
        assert remote_servers.mcp_requests == []

    def test_cached_session_is_not_reused_when_token_refresh_fails(
        self, user, workspace, remote_servers
    ):
        connector = _oauth_connector(
            user,
            workspace,
            oauth_token_expires_at=timezone.now() + timedelta(hours=1),
        )
        remote_servers.require_session = True

        first = _run_chat_tool(user, workspace, use_async=False)

        assert first.is_error is False
        assert first.content == "ok-result"
        assert MCPConnectorProxy()._get_cached_session(connector) == (
            "session-1",
            MCP_SERVER_URL,
        )

        MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
            oauth_token_expires_at=timezone.now() - timedelta(minutes=5)
        )
        remote_servers.mcp_requests.clear()
        remote_servers.token_requests.clear()
        remote_servers.token_mode = "invalid_grant"

        second = _run_chat_tool(user, workspace, use_async=True)

        assert second.is_error is True
        assert OAUTH_SIGN_IN_AGAIN in second.content
        assert len(remote_servers.token_requests) == 1
        assert remote_servers.mcp_requests == []

    def test_async_discover_tools_answers_sign_in_again_without_calling_mcp(
        self, user, workspace, remote_servers
    ):
        connector = _oauth_connector(user, workspace)
        remote_servers.token_mode = "invalid_grant"

        result = async_to_sync(MCPConnectorProxy().discover_tools)(connector)

        assert result == {"success": False, "error": OAUTH_SIGN_IN_AGAIN}
        assert len(remote_servers.token_requests) == 1
        assert remote_servers.mcp_requests == []
        row = _row(connector)
        assert row.is_verified is False
        assert row.last_error == OAUTH_SIGN_IN_AGAIN

    def test_connector_changed_still_wins_over_reauth_error(
        self, auth_client, user, workspace, remote_servers
    ):
        connector = _oauth_connector(user, workspace)
        remote_servers.token_mode = "ok"

        def newer_sign_in():
            MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
                oauth_access_token=oauth_client._encode_token(NEWER_ACCESS),
                oauth_refresh_token=oauth_client._encode_token(NEWER_REFRESH),
                oauth_token_expires_at=timezone.now() + timedelta(hours=1),
            )

        remote_servers.on_token_request = newer_sign_in

        resp = auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

        assert resp.status_code == 502, resp.content
        assert resp.json()["error"] == models.CONNECTOR_CHANGED
        assert remote_servers.mcp_requests == []
        row = _row(connector)
        assert row.is_verified is True
        assert row.last_error == ""
        assert oauth_client._decode_token(row.oauth_access_token) == NEWER_ACCESS
