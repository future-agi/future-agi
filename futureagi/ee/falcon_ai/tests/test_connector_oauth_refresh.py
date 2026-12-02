"""An OAuth connector's expiring token is refreshed and saved before a tool
call, and the call is never sent without the connector's credential."""

import json
import threading
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from ee.falcon_ai import oauth_client, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.oauth_client import _decode_token, _encode_token

MCP_URL = "https://mcp.example.com/mcp"
TOKEN_URL = "https://auth.example.com/token"


class Issuer:
    """A token endpoint that rotates the refresh token on every use and
    refuses a spent one, and an MCP server that answers every call."""

    def __init__(self):
        self.refresh_token = "refresh-1"
        self.issued = 1
        self.token_requests = []
        self.mcp_requests = []

    def __call__(self, request):
        if str(request.url) == TOKEN_URL:
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            if form.get("refresh_token") != [self.refresh_token]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.issued += 1
            self.refresh_token = f"refresh-{self.issued}"
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{self.issued}",
                    "refresh_token": self.refresh_token,
                    "expires_in": 3600,
                },
            )
        self.mcp_requests.append(request)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": [{"type": "text", "text": "done"}]},
            },
        )


@pytest.fixture
def issuer(monkeypatch):
    issuer = Issuer()
    transport = httpx.MockTransport(issuer)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.delenv("DJANGO_ALLOW_ASYNC_UNSAFE", raising=False)
    return issuer


@pytest.fixture
def connector(user, workspace):
    return MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Docs",
        server_url=MCP_URL,
        auth_type="oauth",
        is_verified=True,
        oauth_client_id="client",
        oauth_server_metadata={"token_endpoint": TOKEN_URL},
        oauth_access_token=_encode_token("access-1"),
        oauth_refresh_token=_encode_token("refresh-1"),
        # Inside the 60-second refresh window.
        oauth_token_expires_at=timezone.now() + timedelta(seconds=30),
    )


def _tool(connector):
    return MCPToolWrapper(connector, {"name": "search", "inputSchema": {}})


@pytest.mark.django_db(transaction=True)
class TestChatToolCallWithAnExpiringToken:
    @pytest.mark.asyncio
    async def test_refreshed_token_is_sent_and_saved(
        self, falcon_context, connector, issuer
    ):
        tool = _tool(connector)

        result = await tool.async_execute(tool.input_model(), falcon_context)

        assert not result.is_error
        [call] = issuer.mcp_requests
        assert call.headers["Authorization"] == "Bearer access-2"
        assert json.loads(call.content)["method"] == "tools/call"
        saved = await sync_to_async(MCPConnector.objects.get)(id=connector.id)
        assert _decode_token(saved.oauth_access_token) == "access-2"
        assert _decode_token(saved.oauth_refresh_token) == "refresh-2"
        assert saved.oauth_token_expires_at > timezone.now() + timedelta(minutes=30)

    @pytest.mark.asyncio
    async def test_failed_save_sends_no_tool_request(
        self, falcon_context, connector, issuer, monkeypatch
    ):
        def failing_save(instance, *args, **kwargs):
            raise DatabaseError("write failed")

        monkeypatch.setattr(MCPConnector, "save", failing_save)
        tool = _tool(connector)

        result = await tool.async_execute(tool.input_model(), falcon_context)

        assert result.is_error
        assert outbound.OAUTH_TOKEN_UNAVAILABLE in result.content
        assert len(issuer.token_requests) == 1
        assert issuer.mcp_requests == []

    @pytest.mark.asyncio
    async def test_discovery_sends_the_refreshed_token(self, connector, issuer):
        result = await MCPConnectorProxy().discover_tools(connector)

        assert result["success"]
        [call] = issuer.mcp_requests
        assert call.headers["Authorization"] == "Bearer access-2"
        saved = await sync_to_async(MCPConnector.objects.get)(id=connector.id)
        assert _decode_token(saved.oauth_refresh_token) == "refresh-2"


@pytest.mark.django_db
class TestRefreshOnSyncPaths:
    def test_a_stale_copy_uses_the_new_token_without_refreshing_again(
        self, connector, issuer
    ):
        first = MCPConnector.objects.get(id=connector.id)
        second = MCPConnector.objects.get(id=connector.id)
        proxy = MCPConnectorProxy()

        assert proxy._build_headers(first)["Authorization"] == "Bearer access-2"
        assert proxy._build_headers(second)["Authorization"] == "Bearer access-2"
        assert len(issuer.token_requests) == 1

    def test_refused_refresh_sends_no_tool_request(self, connector, issuer):
        issuer.refresh_token = "revoked"

        result = MCPConnectorProxy().execute_tool_sync(connector, "search", {})

        assert result["is_error"]
        assert outbound.OAUTH_TOKEN_UNAVAILABLE in result["content"]
        assert len(issuer.token_requests) == 1
        assert issuer.mcp_requests == []


@pytest.mark.django_db(transaction=True)
class TestRefreshLockWait:
    def test_a_caller_stops_waiting_for_a_held_row(
        self, connector, issuer, monkeypatch
    ):
        monkeypatch.setattr(oauth_client, "REFRESH_LOCK_WAIT", "200ms")
        locked, release, released = (threading.Event() for _ in range(3))

        def hold_row():
            try:
                with transaction.atomic():
                    MCPConnector.no_workspace_objects.select_for_update().get(
                        pk=connector.pk
                    )
                    locked.set()
                    # Let go after a while even if the caller never gives up.
                    release.wait(3)
                released.set()
            finally:
                connection.close()

        holder = threading.Thread(target=hold_row)
        holder.start()
        try:
            assert locked.wait(10), "The holder did not lock the row"
            result = MCPConnectorProxy().execute_tool_sync(connector, "search", {})
            gave_up_while_held = not released.is_set()
        finally:
            release.set()
            holder.join(10)

        assert gave_up_while_held
        assert result["is_error"]
        assert outbound.OAUTH_TOKEN_UNAVAILABLE in result["content"]
        assert issuer.token_requests == []
        assert issuer.mcp_requests == []

    def test_the_callers_lock_timeout_is_kept(self, connector, issuer):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '7s'")

            MCPConnectorProxy()._build_headers(connector)

            with connection.cursor() as cursor:
                cursor.execute("SHOW lock_timeout")
                assert cursor.fetchone()[0] == "7s"
        assert len(issuer.token_requests) == 1
