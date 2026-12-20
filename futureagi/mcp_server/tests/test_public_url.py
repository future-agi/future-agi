"""MCP clients discover the API and reach consent on the configured web UI."""

from urllib.parse import urlsplit

import httpx
import pytest
from asgiref.sync import sync_to_async

from mcp_server import mcp_app
from mcp_server.oauth_utils import generate_oauth_token
from mcp_server.public_url import mcp_public_url
from mcp_server.tests.test_streamable_transport import _post_initialize

pytestmark = pytest.mark.django_db(transaction=True)

# One distinct HTTPS address per source, so a source the precedence skips is
# provably ignored by every surface.
MCP_ENV_URL = "https://mcp-env.example.test:8443"
MCP_HOST_URL = "https://mcp-host.example.test"
API_PUBLIC_URL = "https://api-public.example.test"
API_BASE_URL = "https://api-base.example.test"
FOREIGN_HOST = "attacker.example.test"
LOOPBACK_WITH_PORT = ("localhost:8000", "127.0.0.1:8000")


@pytest.mark.parametrize("override", [None, "https://mcp.example.test:8443/"])
async def test_public_mcp_discovery_and_consent(
    settings, monkeypatch, auth_client, override
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "https://api.example.test/"
    settings.FRONTEND_BASE_URL = "https://app.example.test"
    if override is None:
        monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("MCP_SERVER_BASE_URL", override)
    public = (override or settings.FI_API_PUBLIC_URL).rstrip("/")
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
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "http://192.168.1.20:8000"
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    monkeypatch.setattr(mcp_app, "_oauth_app", None)

    app = mcp_app.get_mcp_oauth_app()
    assert mcp_app.get_mcp_oauth_app() is app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=settings.FI_API_PUBLIC_URL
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


@pytest.mark.parametrize(
    "api_public_url, oauth_status, challenge",
    [
        ("/api", 503, "Bearer"),
        ("", 503, "Bearer"),
        (
            "https://api.example.test",
            200,
            'Bearer resource_metadata="https://api.example.test'
            '/.well-known/oauth-protected-resource/mcp"',
        ),
    ],
    ids=["single-origin", "blank", "absolute"],
)
async def test_oauth_needs_an_absolute_public_url(
    settings, monkeypatch, api_public_url, oauth_status, challenge
):
    """A relative or empty public URL leaves MCP OAuth unconfigured (503, and a
    challenge with no resource metadata); an absolute one still serves."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = api_public_url
    settings.MCP_SERVER_HOST = None
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    for cached in ("_oauth_app", "_streamable_app", "_session_manager"):
        monkeypatch.setattr(mcp_app, cached, None)
    assert mcp_public_url() == api_public_url

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app()),
        base_url="http://localhost",
    ) as oauth:
        for path in (
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
        ):
            response = await oauth.get(path)
            assert response.status_code == oauth_status, path
            if oauth_status == 503:
                assert response.json()["error"] == "temporarily_unavailable"

    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        unauthenticated = await _post_initialize(None, {"Host": "localhost"})
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["WWW-Authenticate"] == challenge


async def test_transport_allows_only_configured_public_host_and_origin(
    settings, monkeypatch, user, workspace
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "https://api.example.test:8443"
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    token, _ = generate_oauth_token(
        user.pk,
        workspace.organization_id,
        workspace.pk,
        "transport-test",
        "context",
        session_hash=user.get_session_auth_hash(),
    )
    public = settings.FI_API_PUBLIC_URL
    headers = {"Host": urlsplit(public).netloc, "Origin": public}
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


@pytest.mark.parametrize(
    "mcp_env, mcp_host, cloud, expected",
    [
        (MCP_ENV_URL, MCP_HOST_URL, "", MCP_ENV_URL),
        (None, MCP_HOST_URL, "", MCP_HOST_URL),
        (None, None, "", API_PUBLIC_URL),
        (None, None, "US", API_BASE_URL),
    ],
    ids=["mcp-server-base-url", "mcp-server-host", "self-hosted-api", "cloud-api"],
)
async def test_settings_discovery_and_transport_share_one_public_url(
    settings,
    monkeypatch,
    auth_client,
    user,
    workspace,
    mcp_env,
    mcp_host,
    cloud,
    expected,
):
    """Each precedence level reaches the Settings URL, OAuth discovery and the
    transport's host allowlist alike; a foreign Host is refused at every level."""
    settings.CLOUD_DEPLOYMENT = cloud
    settings.BASE_URL = API_BASE_URL
    settings.FI_API_PUBLIC_URL = API_PUBLIC_URL
    settings.MCP_SERVER_HOST = mcp_host
    if mcp_env is None:
        monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("MCP_SERVER_BASE_URL", mcp_env)
    for cached in ("_oauth_app", "_streamable_app", "_session_manager"):
        monkeypatch.setattr(mcp_app, cached, None)
    assert mcp_public_url() == expected
    endpoint = f"{expected}/mcp"
    metadata = f"{expected}/.well-known/oauth-protected-resource/mcp"

    config = await sync_to_async(auth_client.get)("/mcp/config/")
    assert config.status_code == 200
    assert config.data["result"]["mcp_url"] == endpoint

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app())
    ) as oauth:
        resource = await oauth.get(metadata)
        server = await oauth.get(f"{expected}/.well-known/oauth-authorization-server")
    assert resource.status_code == 200
    assert resource.json()["resource"] == endpoint
    [issuer] = resource.json()["authorization_servers"]
    assert issuer.rstrip("/") == expected
    assert server.status_code == 200
    assert server.json()["issuer"].rstrip("/") == expected

    public_host = urlsplit(expected).netloc
    sources = (MCP_ENV_URL, MCP_HOST_URL, API_PUBLIC_URL, API_BASE_URL)
    refused_hosts = {urlsplit(url).netloc for url in sources if url != expected}
    token, _ = generate_oauth_token(
        user.pk,
        workspace.organization_id,
        workspace.pk,
        "precedence-test",
        "context",
        session_hash=user.get_session_auth_hash(),
    )
    bearer = f"Bearer {token}"
    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        challenge = await _post_initialize(None, {"Host": public_host})
        accepted = await _post_initialize(
            bearer, {"Host": public_host, "Origin": expected}
        )
        refused = {
            host: (await _post_initialize(bearer, {"Host": host})).status_code
            for host in refused_hosts
        }
        # Local clients keep working on any loopback port.
        loopback = {
            host: (await _post_initialize(bearer, {"Host": host})).status_code
            for host in LOOPBACK_WITH_PORT
        }
        # A foreign Host is refused even alongside the allowed Origin.
        foreign = await _post_initialize(
            bearer, {"Host": FOREIGN_HOST, "Origin": expected}
        )
    assert challenge.status_code == 401
    expected_challenge = f'Bearer resource_metadata="{metadata}"'
    assert challenge.headers["WWW-Authenticate"] == expected_challenge
    assert accepted.status_code == 200
    assert refused == dict.fromkeys(refused_hosts, 421)
    assert loopback == dict.fromkeys(LOOPBACK_WITH_PORT, 200)
    assert foreign.status_code == 421
