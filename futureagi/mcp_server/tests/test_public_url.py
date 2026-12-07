"""MCP clients discover the API and reach consent on the configured web UI."""

from urllib.parse import urlsplit

import httpx
import pytest
from asgiref.sync import sync_to_async

from mcp_server import mcp_app
from mcp_server.oauth_utils import generate_oauth_token
from mcp_server.tests.test_streamable_transport import _post_initialize

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("override", [None, "https://mcp.example.test:8443/"])
async def test_public_mcp_discovery_and_consent(
    settings, monkeypatch, auth_client, override
):
    settings.BASE_URL = "https://api.example.test/"
    settings.FRONTEND_BASE_URL = "https://app.example.test"
    if override is None:
        monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("MCP_SERVER_BASE_URL", override)
    public = (override or settings.BASE_URL).rstrip("/")
    monkeypatch.setattr(mcp_app, "_oauth_app", None)

    config = await sync_to_async(auth_client.get)("/mcp/config/")
    assert config.status_code == 200
    endpoint = config.data["result"]["mcp_url"]
    assert endpoint == f"{public}/mcp"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth)
    ) as transport:
        challenge = await transport.get(endpoint)
    assert challenge.status_code == 401
    metadata = f"{public}/.well-known/oauth-protected-resource/mcp"
    expected_challenge = f'Bearer resource_metadata="{metadata}"'
    assert challenge.headers["WWW-Authenticate"] == expected_challenge

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app())
    ) as oauth:
        resource = await oauth.get(metadata)
        assert resource.status_code == 200
        assert resource.json()["resource"] == endpoint
        [issuer] = resource.json()["authorization_servers"]
        assert issuer.rstrip("/") == public
        server = await oauth.get(f"{public}/.well-known/oauth-authorization-server")
        assert server.status_code == 200
        advertised = server.json()
        assert advertised["issuer"].rstrip("/") == public
        for path, field in (
            ("authorize", "authorization_endpoint"),
            ("register", "registration_endpoint"),
            ("token", "token_endpoint"),
            ("revoke", "revocation_endpoint"),
        ):
            assert advertised[field] == f"{public}/{path}"

        callback = "https://client.example.test/callback"
        registered = await oauth.post(
            advertised["registration_endpoint"],
            json={
                "redirect_uris": [callback],
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": "Discovery test",
            },
        )
        assert registered.status_code == 201
        consent = await oauth.get(
            advertised["authorization_endpoint"],
            params={
                "client_id": registered.json()["client_id"],
                "redirect_uri": callback,
                "response_type": "code",
                "code_challenge": "c" * 43,
                "code_challenge_method": "S256",
                "state": "discovery-test",
            },
        )
    assert consent.status_code == 302
    assert consent.headers["location"].startswith(
        "https://app.example.test/mcp/authorize?request_id="
    )


async def test_oauth_routes_unavailable_for_non_loopback_http(settings, monkeypatch):
    settings.BASE_URL = "http://192.168.1.20:8000"
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    monkeypatch.setattr(mcp_app, "_oauth_app", None)

    app = mcp_app.get_mcp_oauth_app()
    assert mcp_app.get_mcp_oauth_app() is app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=settings.BASE_URL
    ) as oauth:
        for method, path in (
            ("GET", "/.well-known/oauth-protected-resource/mcp"),
            ("GET", "/.well-known/oauth-authorization-server"),
            ("POST", "/register"),
            ("GET", "/authorize"),
            ("POST", "/token"),
            ("POST", "/revoke"),
        ):
            response = await oauth.request(method, path)
            assert response.status_code == 503
            assert response.json()["error"] == "temporarily_unavailable"


async def test_transport_allows_only_configured_public_host_and_origin(
    settings, monkeypatch, user, workspace
):
    settings.BASE_URL = "https://api.example.test:8443"
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    token, _ = generate_oauth_token(
        user.pk, workspace.organization_id, workspace.pk, "transport-test", "context"
    )
    headers = {"Host": urlsplit(settings.BASE_URL).netloc, "Origin": settings.BASE_URL}
    bearer = f"Bearer {token}"
    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        accepted = await _post_initialize(bearer, headers)
        other_host = await _post_initialize(bearer, headers | {"Host": "other.test"})
        other_origin = await _post_initialize(
            bearer, headers | {"Origin": "https://other.test"}
        )
    assert accepted.status_code == 200
    assert other_host.status_code == 421
    assert other_origin.status_code == 403
