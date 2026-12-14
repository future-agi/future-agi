"""Header bytes that are not UTF-8 on the Streamable HTTP transport.

ASGI hands header values over as raw bytes. Bytes in a header authentication
never reads must not fail the request, and an auth header that does not decode
gets the usual JSON 401 instead of an error.
"""

from uuid import uuid4

import httpx
import pytest

from accounts.models.user import OrgApiKey
from mcp_server import mcp_app

pytestmark = pytest.mark.django_db(transaction=True)

# Every header authentication reads.
_AUTH_HEADERS = (b"x-api-key", b"x-secret-key", b"authorization", b"x-workspace-id")

_INVALID_CREDENTIALS = {
    "error": "invalid_token",
    "error_description": "Invalid credentials",
}


def _with_raw_headers(raw_headers):
    """The auth app, with ``raw_headers`` appended to each request's scope.

    The bytes reach the scope exactly as written here, whatever the HTTP client
    does with header values. Appended headers come last, so they win over a
    header of the same name.
    """

    async def app(scope, receive, send):
        scope = {**scope, "headers": [*scope["headers"], *raw_headers]}
        await mcp_app.mcp_streamable_with_auth(scope, receive, send)

    return app


async def _post_initialize(headers, raw_headers=()):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_with_raw_headers(raw_headers)),
        base_url="http://localhost",
    ) as http_client:
        return await http_client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
        )


@pytest.fixture
def key_headers(user, workspace):
    """Headers carrying a valid MCP key pair bound to the user's workspace."""
    credentials = OrgApiKey.objects.create(
        name="MCP header bytes test",
        api_key=f"mcp-header-bytes-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization_id=workspace.organization_id,
        workspace=workspace,
        user=user,
        type="mcp",
    )
    return {"X-Api-Key": credentials.api_key, "X-Secret-Key": credentials.secret_key}


async def test_unrelated_header_bytes_leave_a_valid_request_working(
    key_headers, monkeypatch
):
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        response = await _post_initialize(
            key_headers,
            raw_headers=[
                (b"x-client-name", b"M\xfcller"),
                (b"referer", b"https://client.example.test/caf\xe9"),
            ],
        )

    assert response.status_code == 200
    assert response.json()["id"] == 1


async def test_a_malformed_auth_header_gets_the_json_401(key_headers, monkeypatch):
    """Each auth header that is not UTF-8 is refused the same way, even next to
    a valid key pair: a malformed Authorization header does not fall back to
    the key pair, and a malformed workspace header is not skipped."""
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    bodies = set()
    async with mcp_app._session_manager.run():
        control = await _post_initialize(key_headers)
        assert control.status_code == 200
        challenge = (await _post_initialize({})).headers["WWW-Authenticate"]
        assert challenge.startswith("Bearer")

        for name in _AUTH_HEADERS:
            response = await _post_initialize(
                key_headers, raw_headers=[(name, b"\xff")]
            )
            assert response.status_code == 401, name
            assert response.json() == _INVALID_CREDENTIALS, name
            assert response.headers["WWW-Authenticate"] == challenge, name
            bodies.add(response.content)

    assert len(bodies) == 1, bodies
