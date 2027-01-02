"""A connector's reply is read only up to a fixed size: a longer one is
refused and the rest of it is not read, on the sync and the async path."""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from ee.falcon_ai import oauth_client, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

SERVER_URL = "https://mcp.example.com/mcp"
JSON = {"content-type": "application/json"}
SSE = {"content-type": "text/event-stream"}
SESSION = {**JSON, "mcp-session-id": "session-1"}
LIMIT = 256
CHUNK = 16

AUTH_ORIGIN = "https://auth.example.com"
METADATA_PATH = "/.well-known/oauth-authorization-server"
MOVED_METADATA_PATH = "/oauth/metadata"
METADATA = {
    "issuer": AUTH_ORIGIN,
    "authorization_endpoint": f"{AUTH_ORIGIN}/authorize",
    "token_endpoint": f"{AUTH_ORIGIN}/token",
    "registration_endpoint": f"{AUTH_ORIGIN}/register",
}
STATE = "synthetic-state"

# Replies that are refused: the headers marking each one, the message refusing
# it, and the most chunks the client may pull from its body before it stops.
REFUSED = {
    "past_the_limit": ({}, outbound.RESPONSE_TOO_LARGE, LIMIT // CHUNK + 1),
    "declared_past_the_limit": (
        {"content-length": str(LIMIT + 1)},
        outbound.RESPONSE_TOO_LARGE,
        0,
    ),
    "encoded": ({"content-encoding": "gzip"}, outbound.RESPONSE_ENCODED, 0),
}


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
    JSON request bodies; the response limit is ``LIMIT``."""
    state = SimpleNamespace(handler=None, requests=[])

    def handle(request):
        if request.headers.get("content-type", "").startswith("application/json"):
            state.requests.append(json.loads(request.content))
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
        bodies = []

        def reply(request):
            request_body = json.loads(request.content)
            data = json.dumps(_found(request_body))
            raw = f"event: message\ndata: {data}\n\n".encode()
            assert len(raw) <= LIMIT
            body = Body(raw[i : i + 7] for i in range(0, len(raw), 7))
            bodies.append(body)
            headers = {**SSE, "content-encoding": "Identity"}
            return httpx.Response(200, headers=headers, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result == {"content": "found", "is_error": False}
        assert len(bodies) == 1
        assert bodies[0].pulled == len(bodies[0].chunks)

    def test_error_status_body_is_not_read(self, server, mode):
        body = _endless()

        def reply(request):
            return httpx.Response(404, headers=JSON, stream=body)

        server.handler = reply
        result = _call(mode, _connector())

        assert result["is_error"]
        assert result["content"] == "MCP tool call failed"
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

    def test_disallowed_accept_encoding_header_is_refused_before_sending(
        self, server, mode
    ):
        connector = _connector()
        connector.auth_type = "api_key"
        connector.auth_header_name = "aCcEpT-EnCoDiNg"
        connector.auth_header_value = "synthetic"
        result = _call(mode, connector)

        assert result["is_error"] is True
        assert "re-save" in result["content"].lower()
        assert server.requests == []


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


class OAuthServer:
    """The connector's server and its authorization server.

    The connector's server answers the status probe with 401 and serves its
    OAuth metadata after one redirect. ``refuse`` names the reply ("metadata",
    "register" or "token") that is sent as ``REFUSED[kind]`` instead. The
    bodies of the probe, the redirect and the refused reply are counted.
    """

    def __init__(self, refuse=None, kind="past_the_limit"):
        self.refuse = refuse
        self.kind = kind
        self.probe_body = _endless()
        self.redirect_body = _endless()
        self.refused_body = _endless()
        self.paths = []
        self.encodings = set()

    def __call__(self, request):
        path = request.url.path
        self.paths.append(path)
        self.encodings.add(request.headers.get("accept-encoding"))
        if path == "/mcp":
            return httpx.Response(401, stream=self.probe_body)
        if path == METADATA_PATH:
            return httpx.Response(
                302,
                headers={"location": MOVED_METADATA_PATH},
                stream=self.redirect_body,
            )
        if path == MOVED_METADATA_PATH:
            step, reply = "metadata", METADATA
        elif path == "/register":
            step, reply = "register", {"client_id": "synthetic-client"}
        elif path == "/token":
            step, reply = "token", {"access_token": "synthetic-access"}
        else:
            return httpx.Response(404)
        if step == self.refuse:
            headers = {**JSON, **REFUSED[self.kind][0]}
            return httpx.Response(200, headers=headers, stream=self.refused_body)
        return httpx.Response(200, json=reply)


def _saved_connector(user, workspace, **fields):
    return MCPConnector.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="Docs",
        server_url=SERVER_URL,
        created_by=user,
        **fields,
    )


def _authenticate(auth_client, connector):
    return auth_client.post(
        f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
        {},
        format="json",
    )


@pytest.mark.django_db
def test_authenticate_reads_oauth_replies_but_no_redirect_body(
    server,
    auth_client,
    user,
    workspace,
):
    assert len(json.dumps(METADATA)) <= LIMIT
    connector = _saved_connector(user, workspace)
    oauth = OAuthServer()
    server.handler = oauth

    response = _authenticate(auth_client, connector)

    assert response.status_code == 200, response.content
    url = response.json()["authorization_url"]
    assert url.startswith(f"{AUTH_ORIGIN}/authorize?")
    assert oauth.paths == ["/mcp", METADATA_PATH, MOVED_METADATA_PATH, "/register"]
    assert oauth.encodings == {"identity"}
    assert oauth.probe_body.pulled == oauth.redirect_body.pulled == 0
    connector.refresh_from_db()
    assert {
        k: v
        for k, v in connector.oauth_server_metadata.items()
        if k != "_registered_redirect_uri"
    } == METADATA
    assert connector.oauth_client_id == "synthetic-client"


@pytest.mark.django_db
@pytest.mark.parametrize("kind", sorted(REFUSED))
@pytest.mark.parametrize("step", ["metadata", "register"])
def test_authenticate_refuses_an_oversized_or_encoded_oauth_reply(
    server,
    auth_client,
    user,
    workspace,
    step,
    kind,
):
    connector = _saved_connector(user, workspace)
    before = (
        connector.oauth_server_metadata,
        connector.oauth_client_id,
        connector.oauth_client_secret,
        connector.oauth_code_verifier,
        connector.oauth_state,
    )
    oauth = OAuthServer(refuse=step, kind=kind)
    server.handler = oauth

    response = _authenticate(auth_client, connector)

    _, message, most_pulled = REFUSED[kind]
    assert response.status_code == 502, response.content
    assert message in response.content.decode()
    assert "authorization_url" not in response.json()
    assert oauth.refused_body.pulled <= most_pulled
    assert oauth.redirect_body.pulled == 0
    connector.refresh_from_db()
    assert (
        connector.oauth_server_metadata,
        connector.oauth_client_id,
        connector.oauth_client_secret,
        connector.oauth_code_verifier,
        connector.oauth_state,
    ) == before


@pytest.mark.django_db
@pytest.mark.parametrize("kind", sorted(REFUSED))
def test_oauth_callback_refuses_an_oversized_or_encoded_token_reply(
    server,
    auth_client,
    user,
    workspace,
    kind,
):
    connector = _saved_connector(
        user,
        workspace,
        auth_type="oauth",
        oauth_server_metadata=METADATA,
        oauth_client_id="synthetic-client",
        oauth_code_verifier="synthetic-verifier",
        oauth_state=STATE,
    )
    oauth = OAuthServer(refuse="token", kind=kind)
    server.handler = oauth

    from ee.falcon_ai.views_connectors import (
        bind_oauth_browser,
        oauth_browser_cookie_name,
    )

    auth_client.cookies[oauth_browser_cookie_name()] = bind_oauth_browser(
        connector.id, STATE
    )
    response = auth_client.get(
        f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/",
        {"code": "synthetic-code", "state": STATE},
    )

    _, message, most_pulled = REFUSED[kind]
    assert response.status_code == 502
    assert oauth.paths == ["/token"]
    assert oauth.encodings == {"identity"}
    assert oauth.refused_body.pulled <= most_pulled
    connector.refresh_from_db()
    assert connector.last_error == message
    assert connector.oauth_access_token == ""
    assert connector.oauth_state == STATE


@pytest.mark.django_db
@pytest.mark.parametrize("kind", sorted(REFUSED))
def test_token_refresh_refuses_an_oversized_or_encoded_reply(
    server,
    user,
    workspace,
    kind,
):
    stored_access = oauth_client._encode_token("synthetic-stored-access")
    connector = _saved_connector(
        user,
        workspace,
        auth_type="oauth",
        oauth_server_metadata=METADATA,
        oauth_client_id="synthetic-client",
        oauth_access_token=stored_access,
        oauth_refresh_token=oauth_client._encode_token("synthetic-refresh"),
        oauth_token_expires_at=timezone.now() - timedelta(minutes=5),
    )
    oauth = OAuthServer(refuse="token", kind=kind)
    server.handler = oauth

    with pytest.raises(RuntimeError) as refused:
        oauth_client.get_valid_access_token(connector)

    _, message, most_pulled = REFUSED[kind]
    assert message in str(refused.value)
    assert oauth.paths == ["/token"]
    assert oauth.encodings == {"identity"}
    assert oauth.refused_body.pulled <= most_pulled
    connector.refresh_from_db()
    assert connector.oauth_access_token == stored_access


@pytest.mark.django_db
def test_authenticate_metadata_404_fallback_leaves_error_body_unread(
    server,
    auth_client,
    user,
    workspace,
):
    connector = _saved_connector(user, workspace)
    error_body = _endless()
    probe_body = _endless()
    paths = []

    def handler(request):
        path = request.url.path
        paths.append(path)
        if path == "/mcp":
            return httpx.Response(401, stream=probe_body)
        if path == METADATA_PATH:
            return httpx.Response(404, stream=error_body)
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=METADATA)
        if path == "/register":
            return httpx.Response(200, json={"client_id": "synthetic-client"})
        return httpx.Response(404)

    server.handler = handler
    response = _authenticate(auth_client, connector)

    assert response.status_code == 200, response.content
    assert response.json()["authorization_url"].startswith(f"{AUTH_ORIGIN}/authorize?")
    assert METADATA_PATH in paths
    assert "/.well-known/openid-configuration" in paths
    assert error_body.pulled == 0
    assert probe_body.pulled == 0


@pytest.mark.django_db
@pytest.mark.parametrize("error_status", [401, 503])
def test_oauth_callback_token_error_status_leaves_body_unread(
    server,
    auth_client,
    user,
    workspace,
    error_status,
):
    connector = _saved_connector(
        user,
        workspace,
        auth_type="oauth",
        oauth_server_metadata=METADATA,
        oauth_client_id="synthetic-client",
        oauth_code_verifier="synthetic-verifier",
        oauth_state=STATE,
    )
    error_body = _endless()

    def handler(request):
        if request.url.path == "/token":
            return httpx.Response(error_status, stream=error_body)
        return httpx.Response(404)

    server.handler = handler
    response = auth_client.get(
        f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/",
        {"code": "synthetic-code", "state": STATE},
    )

    assert response.status_code in (400, 502), response.content
    assert error_body.pulled == 0
    connector.refresh_from_db()
    assert connector.oauth_access_token == ""
