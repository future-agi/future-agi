"""A tool call over Streamable HTTP takes the event-stream reply that carries
its own request id; notifications and other ids before it are skipped, and a
stream without that reply is a failure, not an empty success.

The server is synthetic: a mock transport answering in place of the network.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

SERVER_URL = "https://mcp.example.com/mcp"
FOUND = {"content": "found", "is_error": False}
NOTIFICATION = {
    "jsonrpc": "2.0",
    "method": "notifications/message",
    "params": {"level": "info", "data": "looking up"},
}


def _event(message):
    return f"event: message\ndata: {json.dumps(message)}\n\n"


@pytest.fixture
def stream_server(monkeypatch):
    """Answers each POST with an event stream: ``before(id)`` events, then
    (while ``reply`` is set) the successful ``lookup`` reply for the
    request's own id."""
    state = SimpleNamespace(before=lambda request_id: [], reply=True)

    def handler(request):
        request_id = json.loads(request.content or b"{}").get("id")
        messages = list(state.before(request_id))
        if state.reply:
            result = {"content": [{"type": "text", "text": "found"}]}
            messages.append({"jsonrpc": "2.0", "id": request_id, "result": result})
        return httpx.Response(
            200,
            content="".join(_event(m) for m in messages),
            headers={"content-type": "text/event-stream"},
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )
    return state


def _connector():
    return SimpleNamespace(
        id=None,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="none",
    )


def _sync_call():
    return MCPConnectorProxy().execute_tool_sync(_connector(), "lookup", {})


def _async_call():
    proxy = MCPConnectorProxy()
    return async_to_sync(proxy.execute_tool)(_connector(), "lookup", {})


@pytest.mark.parametrize("call", [_sync_call, _async_call], ids=["sync", "async"])
class TestReplyMatching:
    def test_the_reply_alone_is_found(self, stream_server, call):
        assert call() == FOUND

    def test_a_notification_before_the_reply_is_skipped(self, stream_server, call):
        stream_server.before = lambda request_id: [NOTIFICATION]

        assert call() == FOUND

    def test_a_reply_for_another_id_is_skipped(self, stream_server, call):
        stream_server.before = lambda request_id: [
            {"jsonrpc": "2.0", "id": f"other-{request_id}", "result": {}},
            {"jsonrpc": "2.0", "id": request_id, "method": "ping"},
        ]

        assert call() == FOUND

    def test_a_stream_without_the_reply_is_a_failure(self, stream_server, call):
        stream_server.reply = False
        stream_server.before = lambda request_id: [
            NOTIFICATION,
            {"jsonrpc": "2.0", "id": f"other-{request_id}", "result": {}},
        ]

        result = call()

        assert result["is_error"] is True
        assert "The MCP server's answer could not be read." in result["content"]
