"""SSE (Legacy) connectors work with a synthetic legacy-only HTTP+SSE server
(no Streamable HTTP endpoint, HTTP 405 for POST to the stream URL)."""

import json
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

SERVER_URL = "https://mcp.example.com/sse"
LOOKUP = {"name": "lookup", "inputSchema": {"type": "object"}}
REPLY = "synthetic lookup reply"


def _event(message):
    return f"event: message\ndata: {json.dumps(message)}\n\n".encode()


class _EventStream(httpx.SyncByteStream):
    """The endpoint event, then the replies queued so far; ends when empty."""

    def __init__(self, server):
        self.server = server

    def __iter__(self):
        yield f"event: endpoint\ndata: {self.server.endpoint}\n\n".encode()
        while self.server.outbox:
            yield self.server.outbox.pop(0)


def _result(body):
    if body["method"] == "initialize":
        return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
    if body["method"] == "tools/list":
        return {"tools": [LOOKUP]}
    return {"content": [{"type": "text", "text": REPLY}]}


@pytest.fixture
def legacy_server(monkeypatch):
    server = SimpleNamespace(endpoint="/messages?session_id=s1", outbox=[], requests=[])

    def handler(request):
        server.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/sse":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_EventStream(server),
            )
        if request.method == "POST" and path == "/messages":
            body = json.loads(request.content)
            if "id" in body:
                # An unrelated notification comes first; replies match by id.
                notice = {"jsonrpc": "2.0", "method": "notifications/message"}
                server.outbox.append(_event(notice))
                answer = {"jsonrpc": "2.0", "id": body["id"], "result": _result(body)}
                server.outbox.append(_event(answer))
            return httpx.Response(202, text="Accepted")
        return httpx.Response(405 if path == "/sse" else 404)

    server.handler = handler
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )
    return server


def _connector(transport="sse", auth_type="none", **fields):
    return SimpleNamespace(
        id=None,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport=transport,
        auth_type=auth_type,
        **fields,
    )


@pytest.mark.django_db
def test_discover_tools_saves_the_legacy_servers_tool(
    auth_client, user, workspace, legacy_server
):
    connector = MCPConnector.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="sse",
        auth_type="none",
        created_by=user,
    )

    resp = auth_client.post(
        f"/falcon-ai/mcp-connectors/{connector.id}/discover/", {}, format="json"
    )

    assert resp.status_code == 200, resp.content
    assert resp.json()["discovered_count"] == 1
    row = MCPConnector.no_workspace_objects.get(pk=connector.pk)
    assert row.discovered_tools == [LOOKUP]
    assert row.enabled_tool_names == ["lookup"]
    assert row.is_verified is True


def test_a_chat_tool_call_receives_the_legacy_servers_reply(legacy_server):
    proxy = MCPConnectorProxy()

    result = async_to_sync(proxy.execute_tool)(_connector(), "lookup", {"q": "x"})

    assert result == {"content": REPLY, "is_error": False}
    posts = [r for r in legacy_server.requests if r.url.path == "/messages"]
    calls = [json.loads(r.content) for r in posts]
    assert calls[0]["method"] == "initialize"
    assert calls[-1]["params"] == {"name": "lookup", "arguments": {"q": "x"}}


def test_a_message_endpoint_on_another_origin_gets_no_credential(
    legacy_server, monkeypatch
):
    monkeypatch.setattr(
        "ee.falcon_ai.mcp_proxy.decrypt_token", lambda value: "synthetic-credential"
    )
    legacy_server.endpoint = "https://other.example.net/messages"
    connector = _connector(auth_type="bearer", auth_header_value="ciphertext")

    result = MCPConnectorProxy().execute_tool_sync(connector, "lookup", {})

    assert result["is_error"] is True
    assert any(r.method == "GET" for r in legacy_server.requests)
    assert {r.url.host for r in legacy_server.requests} == {"mcp.example.com"}
    assert all(r.url.path == "/sse" for r in legacy_server.requests)


def test_a_streamable_http_connector_opens_no_event_stream(legacy_server):
    result = MCPConnectorProxy().execute_tool_sync(
        _connector(transport="streamable_http"), "lookup", {}
    )

    assert result["is_error"] is True
    assert all(r.method == "POST" for r in legacy_server.requests)


class _Counted(httpx.SyncByteStream):
    """A streamed body that counts the chunks the client pulls from it."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.pulled = 0

    def __iter__(self):
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk


def _serve_stream(monkeypatch, legacy_server, stream, headers=None):
    """Answer the GET with ``stream``; message POSTs still queue replies."""
    handler = legacy_server.handler
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", 256)

    def handle(request):
        if request.method == "GET":
            legacy_server.requests.append(request)
            sse = {"content-type": "text/event-stream", **(headers or {})}
            return httpx.Response(200, headers=sse, stream=stream)
        return handler(request)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )


def test_message_post_replies_are_not_read(legacy_server, monkeypatch):
    handler = legacy_server.handler
    bodies = []

    def handle(request):
        response = handler(request)
        if request.method != "POST":
            return response
        body = _Counted([b"x" * 16] * 100)
        bodies.append(body)
        headers = {"content-encoding": "gzip"}
        return httpx.Response(response.status_code, headers=headers, stream=body)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )

    result = MCPConnectorProxy().execute_tool_sync(_connector(), "lookup", {})

    assert result == {"content": REPLY, "is_error": False}
    assert bodies and all(body.pulled == 0 for body in bodies)
    legacy = [r for r in legacy_server.requests if r.url.path != "/mcp"]
    assert legacy and all(
        r.headers["accept-encoding"] == "identity" for r in legacy
    )


def test_an_event_stream_past_the_limit_is_refused(legacy_server, monkeypatch):
    first = f"event: endpoint\ndata: {legacy_server.endpoint}\n\n".encode()
    stream = _Counted([first] + [b"data: " + b"x" * 10] * 1000)
    _serve_stream(monkeypatch, legacy_server, stream)

    result = MCPConnectorProxy().execute_tool_sync(_connector(), "lookup", {})

    assert result["is_error"] is True
    assert outbound.RESPONSE_TOO_LARGE in result["content"]
    assert 0 < stream.pulled <= 1 + 256 // 16 + 1


def test_an_encoded_event_stream_is_refused_unread(legacy_server, monkeypatch):
    stream = _Counted([b"unread"])
    _serve_stream(monkeypatch, legacy_server, stream, {"content-encoding": "gzip"})

    result = MCPConnectorProxy().execute_tool_sync(_connector(), "lookup", {})

    assert result["is_error"] is True
    assert outbound.RESPONSE_ENCODED in result["content"]
    assert stream.pulled == 0


def test_event_stream_lines_split_on_every_line_end_across_chunks():
    chunks = [b"a\r", b"\nb\rc", b"\n\n", "é".encode()[:1], "é".encode()[1:]]
    response = httpx.Response(200, stream=_Counted(chunks))

    assert list(outbound.iter_lines(response)) == ["a", "b", "c", "", "é"]
