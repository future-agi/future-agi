"""Each MCP connector keeps its own remote session, even when several
connectors point at the same server URL."""

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ai_tools.base import ToolContext
from conftest import WorkspaceAwareAPIClient
from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import load_mcp_tools
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.oauth_client import _encode_token
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
MARKER = "marker-kept-in-first-session"
NOTHING_STORED = "nothing stored in this session"

TOOLS = [
    {
        "name": "remember",
        "description": "Keep a value in this session",
        "inputSchema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    },
    {
        "name": "recall",
        "description": "Read the value kept in this session",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class StatefulMCPServer:
    """In-memory MCP server that keeps one value per session.

    Requests without a session are answered with 400 so the client runs the
    initialize handshake. Requests for a session the server does not know
    (or every session, while ``reject_sessions`` is set) are answered with
    404. ``recall`` returns a tool error when the session holds no value.
    """

    def __init__(self):
        self.sessions = {}
        self.issued = []
        self.calls = []
        self.reject_sessions = False

    def handle(self, request):
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        session_id = request.headers.get("mcp-session-id")
        tool = (body.get("params") or {}).get("name")
        self.calls.append((session_id, method, tool))

        if method == "initialize":
            session_id = f"session-{len(self.issued) + 1}"
            self.issued.append(session_id)
            self.sessions[session_id] = {}
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": session_id},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if session_id is None:
            return httpx.Response(400)
        if self.reject_sessions or session_id not in self.sessions:
            return httpx.Response(404)

        store = self.sessions[session_id]
        if method == "tools/list":
            return self._reply(body, {"tools": TOOLS})
        if method == "tools/call" and tool == "remember":
            store["value"] = body["params"]["arguments"]["value"]
            return self._reply(body, self._text("stored"))
        if method == "tools/call" and tool == "recall":
            if "value" not in store:
                return self._reply(body, self._text(NOTHING_STORED, is_error=True))
            return self._reply(body, self._text(store["value"]))
        return httpx.Response(400)

    @staticmethod
    def _text(text, is_error=False):
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    @staticmethod
    def _reply(body, result):
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        )


@pytest.fixture
def mcp_server(monkeypatch):
    """One process-level session cache (one worker) and a mock MCP server."""
    server = StatefulMCPServer()
    transport = httpx.MockTransport(server.handle)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    return server


def _chat(user, workspace, tool_name, **args):
    """Run a connector tool the way a Falcon chat does for this workspace."""
    organization = user.organization
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        tools = load_mcp_tools(organization, workspace)
        tool = next(t for t in tools if t.name == f"mcp_notes_{tool_name}")
        params = tool.input_model.model_validate(args)
        context = ToolContext(user=user, organization=organization, workspace=workspace)
        return async_to_sync(tool.async_execute)(params, context)
    finally:
        clear_workspace_context()


@pytest.mark.django_db(transaction=True)
class TestConnectorsSharingOneURL:
    def _second_workspace(self, user):
        from accounts.models.workspace import Workspace

        return Workspace.objects.create(
            name="Second Notes WS",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

    def _connector(self, user, workspace):
        return MCPConnector.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Notes",
            server_url=SERVER_URL,
            created_by=user,
        )

    def test_discovery_and_chat_use_a_session_per_connector(
        self, auth_client, user, workspace, mcp_server
    ):
        second_ws = self._second_workspace(user)
        first = self._connector(user, workspace)
        second = self._connector(user, second_ws)
        second_client = WorkspaceAwareAPIClient()
        second_client.force_authenticate(user=user)
        second_client.set_workspace(second_ws)

        resp = auth_client.post(f"{LIST_URL}{first.id}/discover/", {}, format="json")
        assert resp.status_code == 200
        stored = _chat(user, workspace, "remember", value=MARKER)
        assert not stored.is_error
        first_read = _chat(user, workspace, "recall")
        assert not first_read.is_error
        assert first_read.content == MARKER
        assert mcp_server.issued == ["session-1"]

        second_start = len(mcp_server.calls)
        resp = second_client.post(f"{LIST_URL}{second.id}/discover/", {}, format="json")
        assert resp.status_code == 200
        assert mcp_server.issued == ["session-1", "session-2"]

        second_read = _chat(user, second_ws, "recall")
        assert second_read.is_error
        assert NOTHING_STORED in second_read.content
        assert MARKER not in second_read.content

        resp = second_client.post(f"{LIST_URL}{first.id}/discover/", {}, format="json")
        assert resp.status_code == 404

        assert all(
            session_id != "session-1"
            for session_id, _, _ in mcp_server.calls[second_start:]
        )

        again = _chat(user, workspace, "recall")
        assert not again.is_error
        assert again.content == MARKER


class TestSessionCacheKey:
    def _connector(self, **overrides):
        values = {
            "id": uuid.uuid4(),
            "name": "Notes",
            "server_url": SERVER_URL,
            "transport": "streamable_http",
            "auth_type": "none",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_sync_calls_keep_a_session_per_connector(self, mcp_server):
        proxy = MCPConnectorProxy()
        first = self._connector()
        second = self._connector()

        proxy.execute_tool_sync(first, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(first, "recall", {})["content"] == MARKER

        assert proxy.test_connection_sync(second)["success"]
        result = proxy.execute_tool_sync(second, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert MARKER not in result["content"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(first)[0] == "session-1"
        assert proxy._get_cached_session(second)[0] == "session-2"

    def test_connector_without_an_id_is_not_cached(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector(id=None)

        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})

        assert MCPConnectorProxy._session_cache == {}
        assert proxy._get_cached_session(connector) == (None, None)

    @pytest.mark.parametrize(
        "field,value",
        [
            ("auth_header_value", "second-value"),
            ("auth_header_name", "X-Other-Key"),
            ("auth_type", "api_key"),
        ],
    )
    def test_changed_auth_fields_open_a_new_session(self, mcp_server, field, value):
        proxy = MCPConnectorProxy()
        connector = self._connector(
            auth_type="bearer",
            auth_header_name="X-API-Key",
            auth_header_value="first-value",
        )
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

        setattr(connector, field, value)
        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 1

    def test_reauthorized_oauth_connector_opens_a_new_session(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector(
            auth_type="oauth",
            oauth_access_token=_encode_token("first-access-token"),
            oauth_token_expires_at=None,
        )
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

        connector.oauth_access_token = _encode_token("second-access-token")
        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"

    def test_cache_key_does_not_hold_the_credential(self):
        connector = self._connector(
            auth_type="bearer", auth_header_value="plain-credential"
        )

        key = MCPConnectorProxy._session_cache_key(connector)

        assert all("plain-credential" not in part for part in key)
        assert key == MCPConnectorProxy._session_cache_key(connector)

    def test_unknown_session_is_reopened_sync(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector()
        assert proxy.test_connection_sync(connector)["success"]
        mcp_server.sessions.pop("session-1")

        result = proxy.execute_tool_sync(connector, "remember", {"value": MARKER})

        assert not result["is_error"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

    def test_unknown_session_is_reopened_async(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector()
        assert proxy.test_connection_sync(connector)["success"]
        mcp_server.sessions.pop("session-1")

        result = async_to_sync(proxy.execute_tool)(
            connector, "remember", {"value": MARKER}
        )

        assert not result["is_error"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"

    def test_rejected_session_is_reopened_only_once(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector()
        assert proxy.test_connection_sync(connector)["success"]
        mcp_server.reject_sessions = True

        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert "404" in result["content"]
        assert mcp_server.issued == ["session-1", "session-2"]
        initializes = [c for c in mcp_server.calls if c[1] == "initialize"]
        assert len(initializes) == 2
        assert proxy._get_cached_session(connector) == (None, None)
