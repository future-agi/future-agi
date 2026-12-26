"""An expired OAuth connector token is refreshed from a Falcon chat tool call.

The chat path is async. The refresh makes a blocking HTTP call and saves the
connector, neither of which may run on the event loop. All servers, clients
and tokens here are synthetic.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.db import connections
from django.utils import timezone

from ee.falcon_ai import oauth_client, outbound
from ee.falcon_ai.credentials import AUTH_REQUIRED, FalconCredentialError
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

SERVER_URL = "https://mcp.example.com/mcp"
TOKEN_URL = "https://auth.example.com/token"


@pytest.fixture
def remote(monkeypatch):
    """A token endpoint and an MCP server that record what they receive."""
    state = {"token_requests": [], "mcp_authorization": []}

    def handler(request):
        url = str(request.url)
        if url == TOKEN_URL:
            state["token_requests"].append(request.content.decode())
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 3600,
                },
            )
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": "session-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        state["mcp_authorization"].append(request.headers.get("authorization"))
        result_body = (
            {"tools": []}
            if method == "tools/list"
            else {"content": [{"type": "text", "text": "ok"}]}
        )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": result_body,
            },
        )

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


@pytest.fixture
def expired_connector(user, workspace):
    return MCPConnector.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Expiring",
        server_url=SERVER_URL,
        auth_type="oauth",
        oauth_client_id="synthetic-client",
        oauth_server_metadata={
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": TOKEN_URL,
        },
        oauth_access_token=oauth_client._encode_token("old-access"),
        oauth_refresh_token=oauth_client._encode_token("old-refresh"),
        oauth_token_expires_at=timezone.now() - timedelta(minutes=5),
        created_by=user,
    )


@pytest.mark.django_db(transaction=True)
def test_expired_token_is_refreshed_saved_and_used_by_the_next_call(
    remote, expired_connector
):
    proxy = MCPConnectorProxy()

    first = async_to_sync(proxy.execute_tool)(expired_connector, "recall", {})

    assert not first["is_error"], first
    assert len(remote["token_requests"]) == 1
    assert "grant_type=refresh_token" in remote["token_requests"][0]
    assert remote["mcp_authorization"][-1] == "Bearer new-access"

    stored = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    assert oauth_client._decode_token(stored.oauth_access_token) == "new-access"
    assert oauth_client._decode_token(stored.oauth_refresh_token) == "new-refresh"
    assert stored.oauth_token_expires_at > timezone.now() + timedelta(minutes=30)

    # The next call, from the stored connector, uses the new token with no
    # second refresh.
    again = async_to_sync(proxy.execute_tool)(stored, "recall", {})

    assert not again["is_error"], again
    assert len(remote["token_requests"]) == 1
    assert remote["mcp_authorization"][-1] == "Bearer new-access"


@pytest.mark.django_db(transaction=True)
def test_stale_connector_uses_already_refreshed_token_without_post(
    remote, expired_connector
):
    # Another worker completed the refresh after this connector was loaded.
    expires_at = timezone.now() + timedelta(hours=1)
    access_token = oauth_client._encode_token("other-access")
    refresh_token = oauth_client._encode_token("other-refresh")
    MCPConnector.no_workspace_objects.filter(pk=expired_connector.pk).update(
        oauth_access_token=access_token,
        oauth_refresh_token=refresh_token,
        oauth_token_expires_at=expires_at,
    )

    result = async_to_sync(MCPConnectorProxy().execute_tool)(
        expired_connector, "recall", {}
    )

    assert not result["is_error"], result
    assert remote["token_requests"] == []
    assert remote["mcp_authorization"][-1] == "Bearer other-access"
    assert expired_connector.oauth_access_token == access_token
    assert expired_connector.oauth_refresh_token == refresh_token
    assert expired_connector.oauth_token_expires_at == expires_at


@pytest.mark.django_db(transaction=True)
def test_concurrent_refreshes_of_one_connector_make_one_token_request(
    monkeypatch, expired_connector
):
    """Two workers hold separately loaded copies of the same expired connector.
    The token server rejects a refresh token it has already seen, so a second
    token request would fail the second caller. Refreshes are serialised: one
    request, and both callers end up with the new access token."""
    token_requests = []

    def handler(request):
        body = request.content.decode()
        token_requests.append(body)
        # Hold the first refresh open so the other caller reaches the lock.
        time.sleep(0.3)
        if "refresh_token=old-refresh" not in body or len(token_requests) > 1:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": 3600,
            },
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    first = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    second = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    assert first is not second
    barrier = threading.Barrier(2)

    def refresh(connector):
        try:
            barrier.wait(timeout=10)
            return oauth_client.get_valid_access_token(connector)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(refresh, [first, second]))

    assert results == ["new-access", "new-access"]
    assert len(token_requests) == 1
    assert "grant_type=refresh_token" in token_requests[0]
    for connector in (first, second):
        assert oauth_client._decode_token(connector.oauth_access_token) == "new-access"
        assert (
            oauth_client._decode_token(connector.oauth_refresh_token) == "new-refresh"
        )
    stored = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    assert oauth_client._decode_token(stored.oauth_access_token) == "new-access"
    assert oauth_client._decode_token(stored.oauth_refresh_token) == "new-refresh"


@pytest.mark.django_db(transaction=True)
def test_discovery_refreshes_an_expired_token_too(remote, expired_connector):
    result = async_to_sync(MCPConnectorProxy().discover_tools)(expired_connector)

    assert len(remote["token_requests"]) == 1
    assert remote["mcp_authorization"][-1] == "Bearer new-access"
    stored = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    assert oauth_client._decode_token(stored.oauth_access_token) == "new-access"
    assert result["success"], result


@pytest.mark.django_db(transaction=True)
def test_connector_repointed_after_load_sends_nothing(remote, expired_connector):
    """The caller loaded the connector, then it was pointed at another
    server. The locked reload must not hand the caller a token (old or
    freshly refreshed) to send to the server it still has in memory."""
    MCPConnector.no_workspace_objects.filter(pk=expired_connector.pk).update(
        server_url="https://other-mcp.example.com/mcp"
    )

    with pytest.raises(FalconCredentialError):
        oauth_client.get_valid_access_token(expired_connector)

    assert remote["token_requests"] == []
    assert expired_connector.oauth_access_token == ""
    stored = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    assert oauth_client._decode_token(stored.oauth_access_token) == "old-access"

    result = async_to_sync(MCPConnectorProxy().execute_tool)(
        _stale_copy(expired_connector.pk, SERVER_URL), "recall", {}
    )

    assert result["is_error"]
    assert result["content"] == AUTH_REQUIRED
    assert result["code"] == AUTH_REQUIRED
    assert remote["token_requests"] == []
    assert remote["mcp_authorization"] == []


@pytest.mark.django_db(transaction=True)
def test_refresh_losing_to_a_newer_sign_in_sends_no_headerless_call(
    remote, monkeypatch, expired_connector
):
    """A newer sign-in replaces the refresh token while the refresh request
    runs. The refresh saves nothing and the tool call answers that the
    connector changed: no MCP request goes out, with or without a token."""
    real_request_json = oauth_client._bounded_request_json

    def request_json_then_sign_in_again(*args, **kwargs):
        answer = real_request_json(*args, **kwargs)
        MCPConnector.no_workspace_objects.filter(pk=expired_connector.pk).update(
            oauth_access_token=oauth_client._encode_token("signed-in-access"),
            oauth_refresh_token=oauth_client._encode_token("signed-in-refresh"),
        )
        return answer

    monkeypatch.setattr(
        oauth_client, "_bounded_request_json", request_json_then_sign_in_again
    )

    result = async_to_sync(MCPConnectorProxy().execute_tool)(
        expired_connector, "recall", {}
    )

    assert result["is_error"]
    assert result["content"] == AUTH_REQUIRED
    assert result["code"] == AUTH_REQUIRED
    assert len(remote["token_requests"]) == 1
    assert remote["mcp_authorization"] == []
    assert expired_connector.oauth_access_token == ""
    stored = MCPConnector.no_workspace_objects.get(pk=expired_connector.pk)
    assert oauth_client._decode_token(stored.oauth_access_token) == "signed-in-access"
    assert oauth_client._decode_token(stored.oauth_refresh_token) == "signed-in-refresh"


def _stale_copy(pk, server_url):
    """The connector as a caller loaded it before the repoint."""
    connector = MCPConnector.no_workspace_objects.get(pk=pk)
    connector.server_url = server_url
    return connector


@pytest.mark.django_db(transaction=True)
def test_connector_signed_out_after_load_sends_nothing(remote, expired_connector):
    """The stored tokens were cleared after the caller loaded the connector:
    the call answers that the connector changed instead of going out
    without an Authorization header."""
    MCPConnector.no_workspace_objects.filter(pk=expired_connector.pk).update(
        oauth_access_token="", oauth_refresh_token=""
    )

    result = async_to_sync(MCPConnectorProxy().execute_tool)(
        expired_connector, "recall", {}
    )

    assert result["is_error"]
    assert result["content"] == AUTH_REQUIRED
    assert result["code"] == AUTH_REQUIRED
    assert remote["token_requests"] == []
    assert remote["mcp_authorization"] == []
    assert expired_connector.oauth_access_token == ""
