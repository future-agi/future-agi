"""A JSON-RPC ``error`` from an MCP server is a failure, even with HTTP 200.

Rediscovery that is answered with an error keeps the saved tools and their
selection; a tool call answered with an error is reported as an error. A
genuine empty catalog (``result.tools: []``) is still accepted.

The server is synthetic: a mock transport answering in place of the network.
"""

import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
SAVED_TOOL = {"name": "lookup", "description": "Synthetic lookup tool"}
SERVER_TEXT = "synthetic-server-internal-detail"
RPC_ERROR_MESSAGE = "The MCP server answered with error -32603."


@pytest.fixture
def rpc_server(monkeypatch):
    """Answers every request with HTTP 200. While ``error`` is set the answer
    carries that JSON-RPC error (with the request's own id); otherwise it
    carries ``result``. ``sse`` wraps the answer in an event stream."""
    state = SimpleNamespace(
        error={"code": -32603, "message": SERVER_TEXT},
        result={"tools": []},
        sse=False,
    )

    def handler(request):
        body = json.loads(request.content or b"{}")
        answer = {"jsonrpc": "2.0", "id": body.get("id")}
        if state.error is not None:
            answer["error"] = state.error
        else:
            answer["result"] = state.result
        if state.sse:
            return httpx.Response(
                200,
                content=f"event: message\ndata: {json.dumps(answer)}\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json=answer)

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


def _unsaved_connector():
    return SimpleNamespace(
        id=None,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="none",
    )


def _call_lookup():
    return MCPConnectorProxy().execute_tool_sync(_unsaved_connector(), "lookup", {})


def _saved_connector(user, workspace):
    return MCPConnector.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="none",
        is_verified=True,
        discovered_tools=[SAVED_TOOL],
        enabled_tool_names=["lookup"],
        last_discovery_at=timezone.now() - timedelta(days=1),
        created_by=user,
    )


def _row(connector):
    return MCPConnector.no_workspace_objects.get(pk=connector.pk)


def _discover(auth_client, connector):
    return auth_client.post(f"{LIST_URL}{connector.id}/discover/", {}, format="json")


@pytest.mark.django_db
class TestRediscovery:
    def test_an_rpc_error_keeps_the_saved_tools(
        self, auth_client, user, workspace, rpc_server
    ):
        connector = _saved_connector(user, workspace)
        before = _row(connector).last_discovery_at

        resp = _discover(auth_client, connector)

        assert resp.status_code == 502, resp.content
        assert SERVER_TEXT not in resp.content.decode()
        row = _row(connector)
        assert row.discovered_tools == [SAVED_TOOL]
        assert row.enabled_tool_names == ["lookup"]
        assert row.last_discovery_at == before
        assert row.last_error == RPC_ERROR_MESSAGE

    def test_a_genuine_empty_catalog_is_still_saved(
        self, auth_client, user, workspace, rpc_server
    ):
        rpc_server.error = None
        connector = _saved_connector(user, workspace)

        resp = _discover(auth_client, connector)

        assert resp.status_code == 200, resp.content
        assert resp.json()["discovered_count"] == 0
        row = _row(connector)
        assert row.discovered_tools == []
        assert row.enabled_tool_names == []
        assert row.is_verified is True


class TestAsyncRediscovery:
    def test_an_rpc_error_saves_no_tools(self, rpc_server, monkeypatch):
        # The saves are recorded instead of written; no database is used.
        monkeypatch.setattr(
            "channels.db.close_old_connections", lambda: None, raising=False
        )
        proxy = MCPConnectorProxy()
        saved = []
        monkeypatch.setattr(
            proxy, "_save_discovery", lambda *args: saved.append(args) or True
        )
        monkeypatch.setattr(proxy, "_save_error", lambda *args: True)

        result = async_to_sync(proxy.discover_tools)(_unsaved_connector())

        assert result == {"success": False, "error": RPC_ERROR_MESSAGE}
        assert saved == []


class TestToolCalls:
    def test_a_sync_call_answered_with_an_rpc_error_is_an_error(self, rpc_server):
        result = _call_lookup()

        assert result["is_error"] is True
        assert RPC_ERROR_MESSAGE in result["content"]
        assert SERVER_TEXT not in result["content"]

    def test_an_async_call_answered_with_an_rpc_error_is_an_error(self, rpc_server):
        proxy = MCPConnectorProxy()

        result = async_to_sync(proxy.execute_tool)(_unsaved_connector(), "lookup", {})

        assert result["is_error"] is True
        assert RPC_ERROR_MESSAGE in result["content"]
        assert SERVER_TEXT not in result["content"]

    def test_an_rpc_error_in_an_event_stream_is_an_error(self, rpc_server):
        rpc_server.sse = True

        result = _call_lookup()

        assert result["is_error"] is True
        assert RPC_ERROR_MESSAGE in result["content"]

    def test_an_error_without_a_numeric_code_is_an_error(self, rpc_server):
        rpc_server.error = {"code": SERVER_TEXT, "message": SERVER_TEXT}

        result = _call_lookup()

        assert result["is_error"] is True
        assert "The MCP server answered with an error." in result["content"]
        assert SERVER_TEXT not in result["content"]

    def test_a_tool_error_result_is_still_an_error(self, rpc_server):
        rpc_server.error = None
        rpc_server.result = {
            "content": [{"type": "text", "text": "no match"}],
            "isError": True,
        }

        assert _call_lookup() == {"content": "no match", "is_error": True}

    def test_a_successful_call_is_not_an_error(self, rpc_server):
        rpc_server.error = None
        rpc_server.result = {"content": [{"type": "text", "text": "found"}]}

        assert _call_lookup() == {"content": "found", "is_error": False}


class TestConnectionCheck:
    def test_an_rpc_error_fails_the_check(self, rpc_server):
        result = MCPConnectorProxy().test_connection_sync(_unsaved_connector())

        assert result == {"success": False, "error": RPC_ERROR_MESSAGE}
