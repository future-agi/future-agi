"""A connector's reply is read only up to a fixed size: a longer one is
refused and the rest of it is not read, on the sync and the async path."""

import gzip
import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

SERVER_URL = "https://mcp.example.com/mcp"
JSON = {"content-type": "application/json"}
SSE = {"content-type": "text/event-stream"}
SESSION = {**JSON, "mcp-session-id": "session-1"}
LIMIT = 256
CHUNK = 16


class Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A streamed reply without a Content-Length that counts the chunks the
    client pulls from it."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.pulled = 0

    def __iter__(self):
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk

    async def __aiter__(self):
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk


def _endless():
    """Far more than the limit, in small chunks."""
    return Body([b"x" * CHUNK] * 1000)


def _found(request_body):
    """A tool result holding the text "found", answering ``request_body``."""
    return {
        "jsonrpc": "2.0",
        "id": request_body.get("id"),
        "result": {"content": [{"type": "text", "text": "found"}]},
    }


def _connector():
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Docs",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="none",
    )


def _call(mode, connector):
    proxy = MCPConnectorProxy()
    if mode == "sync":
        return proxy.execute_tool_sync(connector, "search", {})
    return async_to_sync(proxy.execute_tool)(connector, "search", {})


@pytest.fixture
def server(monkeypatch):
    """Answers each request with ``server.handler(request)`` and keeps the
    request bodies; the response limit is ``LIMIT``."""
    state = SimpleNamespace(handler=None, requests=[])

    def handle(request):
        state.requests.append(json.loads(request.content or b"{}"))
        return state.handler(request)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", LIMIT)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    return state


@pytest.mark.parametrize("mode", ["sync", "async"])
class TestToolReplies:
    def test_reply_past_the_limit_is_refused_and_not_read_on(self, server, mode):
        body = _endless()

        def reply(request):
            return httpx.Response(200, headers=JSON, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result["is_error"]
        assert outbound.RESPONSE_TOO_LARGE in result["content"]
        assert len(server.requests) == 1
        # Stopped at the chunk that went past the limit.
        assert 0 < body.pulled <= LIMIT // CHUNK + 1

    def test_declared_length_past_the_limit_is_refused_unread(self, server, mode):
        body = _endless()

        def reply(request):
            headers = {**JSON, "content-length": str(LIMIT + 1)}
            return httpx.Response(200, headers=headers, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result["is_error"]
        assert outbound.RESPONSE_TOO_LARGE in result["content"]
        assert body.pulled == 0

    def test_compressed_reply_is_counted_after_decoding(self, server, mode):
        packed = gzip.compress(b"x" * (LIMIT * 40))
        assert len(packed) < LIMIT
        body = Body([packed])

        def reply(request):
            headers = {**JSON, "content-encoding": "gzip"}
            return httpx.Response(200, headers=headers, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result["is_error"]
        assert outbound.RESPONSE_TOO_LARGE in result["content"]

    def test_reply_within_the_limit_is_read_across_chunks(self, server, mode):
        data = json.dumps(_found({"id": 1}))
        raw = f"event: message\ndata: {data}\n\n".encode()
        assert len(raw) <= LIMIT
        body = Body(raw[i : i + 7] for i in range(0, len(raw), 7))

        def reply(request):
            return httpx.Response(200, headers=SSE, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result == {"content": "found", "is_error": False}
        assert body.pulled == len(body.chunks)

    def test_error_status_body_is_not_read(self, server, mode):
        body = _endless()

        def reply(request):
            return httpx.Response(404, headers=JSON, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result["is_error"]
        assert "HTTP 404" in result["content"]
        assert body.pulled == 0

    def test_handshake_replies_are_not_read(self, server, mode):
        init_body = _endless()
        notice_body = _endless()

        def reply(request):
            request_body = json.loads(request.content)
            if request_body["method"] == "initialize":
                return httpx.Response(200, headers=SESSION, stream=init_body)
            if request_body["method"] == "notifications/initialized":
                return httpx.Response(202, stream=notice_body)
            if request.headers.get("mcp-session-id") != "session-1":
                return httpx.Response(400)
            return httpx.Response(200, json=_found(request_body))

        server.handler = reply
        result = _call(mode, _connector())

        assert result == {"content": "found", "is_error": False}
        assert [r["method"] for r in server.requests] == [
            "tools/call",
            "initialize",
            "notifications/initialized",
            "tools/call",
        ]
        assert init_body.pulled == 0
        assert notice_body.pulled == 0


def test_connection_check_reports_an_oversized_reply(server):
    def reply(request):
        return httpx.Response(200, headers=JSON, stream=_endless())

    server.handler = reply
    result = MCPConnectorProxy().test_connection_sync(_connector())

    assert result == {"success": False, "error": outbound.RESPONSE_TOO_LARGE}
