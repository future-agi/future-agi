"""A connector's reply is read only up to a fixed size: a longer one is
refused and the rest of it is not read, on the sync and the async path."""

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import oauth_client, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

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

    def mock_client(*, allow_private, **kwargs):
        return httpx.Client(transport=transport, **kwargs)

    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", LIMIT)
    monkeypatch.setattr(outbound, "pinned_client", mock_client)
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

    @pytest.mark.parametrize("encoding", ["gzip", "zstd", "gzip, gzip", "unknown"])
    def test_encoded_reply_is_refused_before_reading(self, server, mode, encoding):
        body = Body([b"unread"])

        def reply(request):
            headers = {**JSON, "content-encoding": encoding}
            return httpx.Response(200, headers=headers, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert body.pulled == 0
        assert result["is_error"]
        assert outbound.RESPONSE_ENCODED in result["content"]

    def test_reply_within_the_limit_is_read_across_chunks(self, server, mode):
        data = json.dumps(_found({"id": 1}))
        raw = f"event: message\ndata: {data}\n\n".encode()
        assert len(raw) <= LIMIT
        body = Body(raw[i : i + 7] for i in range(0, len(raw), 7))

        def reply(request):
            headers = {**SSE, "content-encoding": "Identity"}
            return httpx.Response(200, headers=headers, stream=body)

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
            assert request.headers["accept-encoding"] == "identity"
            request_body = json.loads(request.content)
            if request_body["method"] == "initialize":
                return httpx.Response(200, headers=SESSION, stream=init_body)
            if request_body["method"] == "notifications/initialized":
                return httpx.Response(202, stream=notice_body)
            if request.headers.get("mcp-session-id") != "session-1":
                return httpx.Response(400)
            return httpx.Response(200, json=_found(request_body))

        server.handler = reply
        connector = _connector()
        # Even a saved custom header cannot change the negotiated encoding.
        connector.auth_type = "api_key"
        connector.auth_header_name = "aCcEpT-EnCoDiNg"
        connector.auth_header_value = "synthetic"
        result = _call(mode, connector)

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


@pytest.mark.django_db
def test_authenticate_detects_oauth_without_reading_any_body(
    server,
    auth_client,
    user,
    workspace,
    monkeypatch,
):
    connector = MCPConnector.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="Docs",
        server_url=SERVER_URL,
        created_by=user,
    )
    redirect_body, challenge_body = _endless(), _endless()
    responses = []

    def reply(request):
        assert request.method == "GET"
        assert request.headers["accept"] == "text/event-stream"
        if request.url.path == "/mcp":
            response = httpx.Response(
                302,
                headers={"location": "/events"},
                stream=redirect_body,
            )
        else:
            assert request.url.path == "/events"
            response = httpx.Response(401, stream=challenge_body)
        responses.append(response)
        return response

    server.handler = reply
    monkeypatch.setattr(
        oauth_client,
        "build_authorization_url",
        lambda *_: "https://auth.example.test/authorize",
    )
    result = auth_client.post(
        f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
        {},
        format="json",
    )

    assert result.status_code == 200, result.content
    assert result.json()["auth_type"] == "oauth"
    assert len(responses) == 2
    assert redirect_body.pulled == challenge_body.pulled == 0
    assert all(response.is_closed for response in responses)


def test_status_probe_stops_at_the_redirect_limit(server):
    bodies = []

    def reply(request):
        body = Body([b"unread"])
        bodies.append(body)
        return httpx.Response(307, headers={"location": "/again"}, stream=body)

    server.handler = reply
    with pytest.raises(httpx.TooManyRedirects):
        outbound.status_of(SERVER_URL, timeout=10)

    assert len(bodies) == outbound.MAX_REDIRECTS + 1
    assert all(body.pulled == 0 for body in bodies)
