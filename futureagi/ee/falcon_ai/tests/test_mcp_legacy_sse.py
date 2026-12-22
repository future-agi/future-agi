"""SSE (Legacy) connectors work with a synthetic legacy-only HTTP+SSE server
(no Streamable HTTP endpoint, HTTP 405 for POST to the stream URL)."""

import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import AttemptRefused, MCPConnectorProxy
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


class _CountingBody(httpx.SyncByteStream):
    """Stream that tracks how many chunks were pulled from it."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.pulled = 0

    def __iter__(self):
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk


def _call_legacy(mode, proxy, connector, *, before_send=None):
    if mode == "sync":
        return proxy.execute_tool_sync(
            connector, "lookup", {"q": "x"}, before_send=before_send
        )
    return async_to_sync(proxy.execute_tool)(
        connector, "lookup", {"q": "x"}, before_send=before_send
    )


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_legacy_sse_invokes_before_send_for_get_init_and_tools_call(monkeypatch, mode):
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        "ee.falcon_ai.mcp_proxy.decrypt_token", lambda value: "synthetic-credential"
    )
    server = SimpleNamespace(endpoint="/messages?session_id=s1", outbox=[], timeline=[])

    def handler(request):
        path = request.url.path
        if request.method == "GET" and path == "/sse":
            assert request.headers["accept-encoding"] == "identity"
            server.timeline.append("GET:/sse")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_EventStream(server),
            )
        if request.method == "POST" and path == "/messages":
            assert request.headers["accept-encoding"] == "identity"
            body = json.loads(request.content)
            server.timeline.append(f"POST:/messages:{body['method']}")
            if "id" in body:
                answer = {"jsonrpc": "2.0", "id": body["id"], "result": _result(body)}
                server.outbox.append(_event(answer))
            return httpx.Response(202, text="Accepted")
        server.timeline.append(f"{request.method}:{path}")
        return httpx.Response(405 if path == "/sse" else 404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )

    if mode == "sync":

        def before_send():
            server.timeline.append("before_send")
    else:

        async def before_send():
            server.timeline.append("before_send")

    connector = _connector(auth_type="bearer", auth_header_value="ciphertext")
    result = _call_legacy(mode, MCPConnectorProxy(), connector, before_send=before_send)

    assert result == {"content": REPLY, "is_error": False}
    assert server.timeline == [
        "before_send",
        "POST:/sse",
        "before_send",
        "POST:/sse",
        "before_send",
        "GET:/sse",
        "before_send",
        "POST:/messages:initialize",
        "before_send",
        "POST:/messages:notifications/initialized",
        "before_send",
        "POST:/messages:tools/call",
    ]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("stop_before", ["get", "initialize", "tools_call"])
def test_legacy_sse_before_send_refusal_aborts_before_send(
    monkeypatch, mode, stop_before
):
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        "ee.falcon_ai.mcp_proxy.decrypt_token", lambda value: "synthetic-credential"
    )
    server = SimpleNamespace(endpoint="/messages?session_id=s1", outbox=[], timeline=[])

    def handler(request):
        path = request.url.path
        if request.method == "GET" and path == "/sse":
            server.timeline.append("GET:/sse")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_EventStream(server),
            )
        if request.method == "POST" and path == "/messages":
            body = json.loads(request.content)
            server.timeline.append(f"POST:/messages:{body['method']}")
            if "id" in body:
                answer = {"jsonrpc": "2.0", "id": body["id"], "result": _result(body)}
                server.outbox.append(_event(answer))
            return httpx.Response(202, text="Accepted")
        server.timeline.append(f"{request.method}:{path}")
        return httpx.Response(405)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )

    # Call counts (with execute_tool's initial check + 405 init fallback):
    # 1: pre-build_headers, 2: 405 init POST, 3: legacy GET,
    # 4: legacy initialize POST, 5: notifications/initialized, 6: tools/call POST
    refuse_on = {"get": 3, "initialize": 4, "tools_call": 6}[stop_before]
    calls = 0

    def _check():
        nonlocal calls
        calls += 1
        if calls >= refuse_on:
            raise AttemptRefused(f"refused before {stop_before}")

    if mode == "sync":
        before_send = _check
    else:

        async def before_send():
            _check()

    connector = _connector(auth_type="bearer", auth_header_value="ciphertext")
    result = _call_legacy(mode, MCPConnectorProxy(), connector, before_send=before_send)

    assert result["is_error"] is True
    assert f"refused before {stop_before}" in result["content"]
    if stop_before == "get":
        assert "GET:/sse" not in server.timeline
        assert not any(e.startswith("POST:/messages:") for e in server.timeline)
    elif stop_before == "initialize":
        assert "GET:/sse" in server.timeline
        assert "POST:/messages:initialize" not in server.timeline
        assert "POST:/messages:tools/call" not in server.timeline
    else:
        assert "POST:/messages:initialize" in server.timeline
        assert "POST:/messages:tools/call" not in server.timeline


def test_legacy_sse_async_cancellation_stops_without_leaking_sends(monkeypatch):
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    get_started = threading.Event()
    release_get = threading.Event()
    message_posts = []

    class _SlowEndpointStream(httpx.SyncByteStream):
        def __iter__(self):
            get_started.set()
            release_get.wait(timeout=2.0)
            yield b"event: endpoint\ndata: /messages?session_id=s1\n\n"

    def handler(request):
        path = request.url.path
        if request.method == "GET" and path == "/sse":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SlowEndpointStream(),
            )
        if request.method == "POST" and path == "/messages":
            message_posts.append(json.loads(request.content))
            return httpx.Response(202, text="Accepted")
        return httpx.Response(405 if path == "/sse" else 404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )

    async def run():
        proxy = MCPConnectorProxy()
        task = asyncio.create_task(
            proxy.execute_tool(_connector(), "lookup", {"q": "x"})
        )
        while not get_started.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release_get.set()
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert message_posts == []


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("kind", "headers", "chunks", "expected_msg", "max_pulled"),
    [
        (
            "encoded_stream",
            {"content-type": "text/event-stream", "content-encoding": "gzip"},
            [b"unread"],
            outbound.RESPONSE_ENCODED,
            0,
        ),
        (
            "declared_too_large_stream",
            {"content-type": "text/event-stream", "content-length": "257"},
            [b"unread"],
            outbound.RESPONSE_TOO_LARGE,
            0,
        ),
        (
            "infinite_line_stream",
            {"content-type": "text/event-stream"},
            [b"data: " + b"x" * 10] + [b"x" * 16] * 1000,
            outbound.RESPONSE_TOO_LARGE,
            256 // 16 + 1,
        ),
        (
            "many_events_too_large_stream",
            {"content-type": "text/event-stream"},
            [b"event: endpoint\ndata: /messages?session_id=s1\n\n"]
            + [b"event: message\ndata: {}\n\n"] * 50,
            outbound.RESPONSE_TOO_LARGE,
            256 // 25 + 2,
        ),
    ],
)
def test_legacy_sse_refuses_encoded_or_oversized_sse_stream(
    monkeypatch, mode, kind, headers, chunks, expected_msg, max_pulled
):
    limit = 256
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", limit)
    body = _CountingBody(chunks)
    message_posts = []

    def handler(request):
        path = request.url.path
        assert request.headers["accept-encoding"] == "identity"
        if request.method == "GET" and path == "/sse":
            return httpx.Response(200, headers=headers, stream=body)
        if request.method == "POST" and path == "/messages":
            message_posts.append(json.loads(request.content))
            return httpx.Response(202, text="Accepted")
        return httpx.Response(405 if path == "/sse" else 404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )

    result = _call_legacy(mode, MCPConnectorProxy(), _connector())

    assert result["is_error"] is True
    assert expected_msg in result["content"]
    if max_pulled == 0:
        assert body.pulled == 0
    else:
        assert 0 < body.pulled <= max_pulled
    if kind != "many_events_too_large_stream":
        assert message_posts == []


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "stage", ["initialize", "notifications/initialized", "tools/call"]
)
@pytest.mark.parametrize(
    ("kind", "reply_headers", "chunks", "expected_msg", "max_pulled"),
    [
        (
            "encoded_post",
            {"content-encoding": "gzip"},
            [b"unread"],
            outbound.RESPONSE_ENCODED,
            0,
        ),
        (
            "declared_too_large_post",
            {"content-length": "257"},
            [b"unread"],
            outbound.RESPONSE_TOO_LARGE,
            0,
        ),
        (
            "stream_too_large_post",
            {},
            [b"x" * 16] * 1000,
            outbound.RESPONSE_TOO_LARGE,
            256 // 16 + 1,
        ),
    ],
)
def test_legacy_sse_refuses_encoded_or_oversized_post_reply(
    monkeypatch, mode, stage, kind, reply_headers, chunks, expected_msg, max_pulled
):
    limit = 256
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", limit)
    server = SimpleNamespace(endpoint="/messages?session_id=s1", outbox=[])
    bad_body = _CountingBody(chunks)

    def handler(request):
        path = request.url.path
        assert request.headers["accept-encoding"] == "identity"
        if request.method == "GET" and path == "/sse":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_EventStream(server),
            )
        if request.method == "POST" and path == "/messages":
            body = json.loads(request.content)
            if body.get("method") == stage:
                return httpx.Response(202, headers=reply_headers, stream=bad_body)
            if "id" in body:
                answer = {"jsonrpc": "2.0", "id": body["id"], "result": _result(body)}
                server.outbox.append(_event(answer))
            return httpx.Response(202, text="Accepted")
        return httpx.Response(405 if path == "/sse" else 404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )

    result = _call_legacy(mode, MCPConnectorProxy(), _connector())

    assert result["is_error"] is True
    assert expected_msg in result["content"]
    if max_pulled == 0:
        assert bad_body.pulled == 0
    else:
        assert 0 < bad_body.pulled <= max_pulled


def test_iter_bounded_sse_lines_scans_long_unterminated_line_linearly(monkeypatch):
    import ee.falcon_ai.mcp_proxy as mcp_proxy_mod

    class _CountingBytearray(bytearray):
        scanned = 0

        def find(self, sub, start=0, end=None):
            stop = len(self) if end is None else min(end, len(self))
            idx = (
                super().find(sub, start, stop)
                if end is not None
                else super().find(sub, start)
            )
            _CountingBytearray.scanned += (
                idx - start + 1 if idx != -1 else max(0, stop - start)
            )
            return idx

    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", 64 * 1024)
    monkeypatch.setattr(mcp_proxy_mod, "bytearray", _CountingBytearray, raising=False)
    chunks = [b"data: "] + [b"abcd"] * 2000
    total_bytes = sum(len(c) for c in chunks)

    class _Stream:
        headers = {"content-type": "text/event-stream"}

        def iter_bytes(self):
            return iter(chunks)

    lines = list(MCPConnectorProxy()._iter_bounded_sse_lines(_Stream(), deadline=1e12))

    assert lines == ["data: " + "abcd" * 2000]
    assert _CountingBytearray.scanned <= 2 * total_bytes


def test_iter_bounded_sse_lines_handles_split_crlf_and_trailing_cr(monkeypatch):
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", 4096)

    class _Stream:
        headers = {"content-type": "text/event-stream"}

        def iter_bytes(self):
            return iter(
                [
                    b"event: message\r",
                    b"\ndata: one\r",
                    b"",
                    b"data: two\r\n",
                    b"tail\r",
                ]
            )

    lines = list(MCPConnectorProxy()._iter_bounded_sse_lines(_Stream(), deadline=1e12))

    assert lines == ["event: message", "data: one", "data: two", "tail"]


def test_legacy_sse_async_before_send_respects_exchange_deadline(monkeypatch):
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        "ee.falcon_ai.mcp_proxy.decrypt_token", lambda value: "synthetic-credential"
    )
    gate = threading.Event()

    def handler(request):
        return httpx.Response(405)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )

    calls = 0

    async def slow_before_send():
        nonlocal calls
        calls += 1
        if calls == 3:
            while not gate.is_set():
                await asyncio.sleep(0.01)

    proxy = MCPConnectorProxy()
    monkeypatch.setattr(proxy, "TIMEOUT", 0.1)
    try:
        with pytest.raises(httpx.TimeoutException):
            asyncio.run(
                proxy._async_post_with_fallback(
                    _connector(auth_type="bearer", auth_header_value="ciphertext"),
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
                    {},
                    before_send=slow_before_send,
                )
            )
    finally:
        gate.set()


def test_iter_bounded_sse_lines_rejects_line_exceeding_line_cap(monkeypatch):
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", 4096)
    proxy = MCPConnectorProxy()
    monkeypatch.setattr(proxy, "MAX_SSE_LINE_BYTES", 32)

    class _Stream:
        headers = {"content-type": "text/event-stream"}

        def __init__(self, chunks):
            self._chunks = chunks

        def iter_bytes(self):
            return iter(self._chunks)

    with pytest.raises(outbound.ResponseTooLarge):
        list(
            proxy._iter_bounded_sse_lines(
                _Stream([b"data: " + b"x" * 40]), deadline=1e12
            )
        )

    with pytest.raises(outbound.ResponseTooLarge):
        list(
            proxy._iter_bounded_sse_lines(
                _Stream([b"data: " + b"x" * 40 + b"\n"]), deadline=1e12
            )
        )


def test_legacy_sse_allows_explicit_default_port_and_rejects_other_ports(
    legacy_server,
):
    proxy = MCPConnectorProxy()

    legacy_server.endpoint = "https://mcp.example.com:443/messages?session_id=s1"
    result = async_to_sync(proxy.execute_tool)(_connector(), "lookup", {"q": "x"})
    assert result == {"content": REPLY, "is_error": False}

    legacy_server.endpoint = "https://mcp.example.com:8443/messages?session_id=s1"
    rejected = async_to_sync(proxy.execute_tool)(_connector(), "lookup", {"q": "x"})
    assert rejected["is_error"] is True


def test_legacy_sse_tool_call_allows_large_reply_over_256kib(
    legacy_server, monkeypatch
):
    large_reply = "x" * 300_000
    monkeypatch.setattr(f"{__name__}.REPLY", large_reply)
    proxy = MCPConnectorProxy()

    result = async_to_sync(proxy.execute_tool)(_connector(), "lookup", {"q": "x"})

    assert result == {"content": large_reply, "is_error": False}
