"""OAuth redirect URIs: https, http on a loopback host, or an app scheme from a
fixed list. Checked when a client registers, and again at authorization and
approval so clients and requests stored before the check are refused too.

All clients, URIs and codes here are synthetic.
"""

from urllib.parse import parse_qs, urlsplit

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from mcp.server.auth.provider import (
    AuthorizationParams,
    AuthorizeError,
    RegistrationError,
)
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from accounts.tests._api_key_tenant import user_key_tenant
from mcp_server.oauth_provider import (
    APPROVE_PREFIX,
    APPROVE_TTL,
    CLIENT_PREFIX,
    FutureAGIOAuthProvider,
)
from mcp_server.oauth_utils import (
    ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES,
    hash_client_secret,
    is_allowed_redirect_uri,
)

HTTPS_REDIRECT = "https://client.example.com/callback"
LOOPBACK_REDIRECT = "http://127.0.0.1:33418/callback"
SCRIPT_REDIRECT = "javascript:alert(document.domain)"
CHALLENGE = "c" * 43


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


ALLOWED = [
    HTTPS_REDIRECT,
    "HTTPS://Client.Example.com/callback",
    "https://client.example.com:8443/cb?a=1",
    "https://[2001:db8::1]/callback",
    "http://localhost/callback",
    "http://localhost:3000/callback",
    "HTTP://LOCALHOST:3000/callback",
    LOOPBACK_REDIRECT,
    "http://[::1]:8080/callback",
    "cursor://anysphere.cursor-retrieval/oauth/user-callback",
    "Cursor://callback",
    "vscode://vscode.github-authentication/did-authenticate",
    "vscode-insiders://callback",
    "claude://oauth/callback",
    "windsurf://callback",
]

REFUSED = [
    SCRIPT_REDIRECT,
    "JavaScript:alert(1)",
    "javascript://client.example.com/%0aalert(1)",
    "data:text/html,<p>synthetic</p>",
    "vbscript:msgbox(1)",
    "file:///etc/hosts",
    "blob:https://client.example.com/00000000",
    "about:blank",
    "http://client.example.com/callback",
    "http://localhost.example.com/callback",
    "http://127.0.0.1.example.com/callback",
    "http://10.0.0.5/callback",
    "http://0.0.0.0:3000/callback",
    "client.example.com/callback",
    "//client.example.com/callback",
    "/callback",
    "https://a@b",
    "https://user:pass@client.example.com/callback",
    "http://user@localhost/callback",
    "cursor://user@callback",
    "https://client.example.com/callback#fragment",
    "https://client.example.com/callback#",
    "https:///callback",
    "https:callback",
    " https://client.example.com/callback",
    "https://client.example.com/call back",
    "https://client.example.com/callback\n",
    "https://client.example.com/\tcallback",
    "https://client.example.com/\x00callback",
    "https://client.example.com\\@evil.example.com/",
    "https://client.example.com:99999/callback",
    "https://client.example.com:port/callback",
    "unknown-app://callback",
    "",
    None,
    42,
]


class TestIsAllowedRedirectUri:
    @pytest.mark.parametrize("uri", ALLOWED)
    def test_allowed(self, uri):
        assert is_allowed_redirect_uri(uri) is True

    @pytest.mark.parametrize("uri", REFUSED)
    def test_refused(self, uri):
        assert is_allowed_redirect_uri(uri) is False

    def test_app_scheme_allowlist(self):
        assert ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES == {
            "cursor",
            "vscode",
            "vscode-insiders",
            "claude",
            "windsurf",
        }


def _params(redirect_uri):
    return AuthorizationParams(
        state="synthetic-state",
        scopes=[],
        code_challenge=CHALLENGE,
        redirect_uri=AnyUrl(redirect_uri),
        redirect_uri_provided_explicitly=True,
        resource=None,
    )


class TestSDKProvider:
    @pytest.fixture
    def provider(self):
        return FutureAGIOAuthProvider(frontend_url="https://ui.example.com")

    @pytest.mark.parametrize(
        "bad_uri",
        [
            SCRIPT_REDIRECT,
            "data:text/html,<p>synthetic</p>",
            "http://client.example.com/callback",
            "https://client.example.com/callback#fragment",
        ],
    )
    async def test_registration_with_a_disallowed_uri_is_refused(
        self, provider, bad_uri
    ):
        # model_construct: the SDK may refuse some of these URIs itself before
        # the provider sees them; this pins what the provider does.
        client = OAuthClientInformationFull.model_construct(
            client_id="client-bad", redirect_uris=[HTTPS_REDIRECT, bad_uri]
        )

        with pytest.raises(RegistrationError) as refused:
            await provider.register_client(client)

        assert refused.value.error == "invalid_redirect_uri"
        assert cache.get(f"{CLIENT_PREFIX}client-bad") is None

    async def test_registration_with_allowed_uris_is_stored(self, provider):
        client = OAuthClientInformationFull(
            client_id="client-ok",
            redirect_uris=[HTTPS_REDIRECT, LOOPBACK_REDIRECT, "cursor://callback"],
        )

        await provider.register_client(client)

        loaded = await provider.get_client("client-ok")
        assert loaded is not None
        assert len(loaded.redirect_uris) == 3

    async def test_stored_client_loads_without_a_disallowed_uri(self, provider):
        data = OAuthClientInformationFull(
            client_id="client-old", redirect_uris=[HTTPS_REDIRECT]
        ).model_dump(mode="json")
        data["redirect_uris"].append(SCRIPT_REDIRECT)
        cache.set(f"{CLIENT_PREFIX}client-old", data, 600)

        loaded = await provider.get_client("client-old")

        # The SDK's URL type may refuse the stored entry outright; either way
        # the disallowed URI is not offered to /authorize.
        if loaded is not None:
            assert [str(uri) for uri in loaded.redirect_uris] == [HTTPS_REDIRECT]

    async def test_authorize_refuses_a_disallowed_uri(self, provider):
        client = OAuthClientInformationFull.model_construct(
            client_id="client-old", redirect_uris=["http://client.example.com/cb"]
        )

        with pytest.raises(AuthorizeError):
            await provider.authorize(client, _params("http://client.example.com/cb"))


class TestSDKAuthorizeRoute:
    """A client stored before registration checked redirect URIs still names a
    javascript: URI; /authorize must answer with an error, not a redirect."""

    def _app(self, monkeypatch, settings):
        from mcp_server import mcp_app

        settings.FRONTEND_BASE_URL = "https://ui.example.com"
        monkeypatch.setattr(mcp_app, "_oauth_app", None)
        return mcp_app.get_mcp_oauth_app()

    def _seed_old_client(self):
        data = OAuthClientInformationFull(
            client_id="client-old",
            redirect_uris=[HTTPS_REDIRECT],
            token_endpoint_auth_method="none",
        ).model_dump(mode="json")
        data["redirect_uris"].append(SCRIPT_REDIRECT)
        cache.set(f"{CLIENT_PREFIX}client-old", data, 600)

    async def _authorize(self, app, redirect_uri):
        import httpx

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            return await http.get(
                "/authorize",
                params={
                    "client_id": "client-old",
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "code_challenge": CHALLENGE,
                    "code_challenge_method": "S256",
                    "state": "synthetic-state",
                },
            )

    async def test_stored_javascript_uri_is_refused(self, monkeypatch, settings):
        app = self._app(monkeypatch, settings)
        self._seed_old_client()

        response = await self._authorize(app, SCRIPT_REDIRECT)

        assert response.status_code == 400, response.text
        assert "location" not in response.headers

    async def test_registration_with_javascript_uri_is_refused(
        self, monkeypatch, settings
    ):
        import httpx

        app = self._app(monkeypatch, settings)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await http.post(
                "/register",
                json={
                    "redirect_uris": [SCRIPT_REDIRECT],
                    "token_endpoint_auth_method": "client_secret_post",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "client_name": "Synthetic MCP client",
                },
            )

        assert response.status_code == 400, response.text
        # invalid_redirect_uri from the provider; invalid_client_metadata if
        # the SDK's URL type refuses the URI first.
        assert response.json()["error"] in (
            "invalid_redirect_uri",
            "invalid_client_metadata",
        )
        assert "client_id" not in response.json()

    async def test_registration_with_a_fragment_uri_is_refused(
        self, monkeypatch, settings
    ):
        import httpx

        app = self._app(monkeypatch, settings)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await http.post(
                "/register",
                json={
                    "redirect_uris": [f"{HTTPS_REDIRECT}#fragment"],
                    "token_endpoint_auth_method": "client_secret_post",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "client_name": "Synthetic MCP client",
                },
            )

        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_redirect_uri"

    async def test_stored_https_uri_still_reaches_consent(self, monkeypatch, settings):
        app = self._app(monkeypatch, settings)
        self._seed_old_client()

        response = await self._authorize(app, HTTPS_REDIRECT)

        assert response.status_code == 302, response.text
        assert response.headers["location"].startswith(
            "https://ui.example.com/mcp/authorize?request_id="
        )


def _seed_approval(redirect_uri, request_id="synthetic-request"):
    cache.set(
        f"{APPROVE_PREFIX}{request_id}",
        {
            "client_id": "client-old",
            "client_name": "Synthetic client",
            "scopes": [],
            "code_challenge": CHALLENGE,
            "redirect_uri": redirect_uri,
            "redirect_uri_provided_explicitly": True,
            "resource": None,
            "state": "synthetic-state",
        },
        APPROVE_TTL,
    )
    return request_id


@pytest.mark.django_db
class TestApproveView:
    @pytest.mark.parametrize("approved", [True, False])
    def test_stored_javascript_uri_is_refused(self, auth_client, approved):
        request_id = _seed_approval(SCRIPT_REDIRECT)

        response = auth_client.post(
            "/mcp/oauth/approve/",
            {"request_id": request_id, "approved": approved},
            format="json",
        )

        assert response.status_code == 400
        assert "javascript" not in response.content.decode().lower()
        assert "redirect_url" not in response.content.decode()

    def test_approve_info_refuses_a_stored_javascript_uri(self, auth_client):
        request_id = _seed_approval(SCRIPT_REDIRECT)

        response = auth_client.get(
            "/mcp/oauth/approve-info/", {"request_id": request_id}
        )

        assert response.status_code == 400

    @pytest.mark.parametrize("redirect_uri", [HTTPS_REDIRECT, LOOPBACK_REDIRECT])
    def test_allowed_uri_works_end_to_end(self, auth_client, redirect_uri):
        provider = FutureAGIOAuthProvider(frontend_url="https://ui.example.com")
        async_to_sync(provider.register_client)(
            OAuthClientInformationFull(
                client_id="client-new", redirect_uris=[redirect_uri]
            )
        )
        client = async_to_sync(provider.get_client)("client-new")
        consent_url = async_to_sync(provider.authorize)(client, _params(redirect_uri))
        [request_id] = parse_qs(urlsplit(consent_url).query)["request_id"]

        info = auth_client.get("/mcp/oauth/approve-info/", {"request_id": request_id})
        assert info.status_code == 200
        response = auth_client.post(
            "/mcp/oauth/approve/",
            {"request_id": request_id, "approved": True},
            format="json",
        )

        assert response.status_code == 200, response.content
        redirect_url = response.json()["result"]["redirect_url"]
        assert redirect_url.startswith(f"{redirect_uri}?")
        query = parse_qs(urlsplit(redirect_url).query)
        assert query["code"][0]
        assert query["state"] == ["synthetic-state"]

    def test_approval_binds_the_code_to_the_connection_it_turns_on(
        self, auth_client, user, workspace
    ):
        from mcp_server.models.connection import MCPConnection
        from mcp_server.oauth_provider import CODE_PREFIX

        request_id = _seed_approval(HTTPS_REDIRECT)

        response = auth_client.post(
            "/mcp/oauth/approve/",
            {"request_id": request_id, "approved": True},
            format="json",
        )

        assert response.status_code == 200, response.content
        redirect_url = response.json()["result"]["redirect_url"]
        [code] = parse_qs(urlsplit(redirect_url).query)["code"]
        connection = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace
        )
        assert connection.is_active is True
        assert cache.get(f"{CODE_PREFIX}{code}")["connection_id"] == str(connection.id)

    def test_approve_with_an_org_api_key_is_refused_and_keeps_the_request(self):
        key, _ = user_key_tenant(key_type="user", active=True)
        request_id = _seed_approval(HTTPS_REDIRECT)
        approval = cache.get(f"{APPROVE_PREFIX}{request_id}")

        response = _post_with_key(
            key, "/mcp/oauth/approve/", {"request_id": request_id, "approved": True}
        )

        assert response.status_code == 403, response.content
        assert response.json()["code"] == "api_key_consent_refused"
        assert "redirect_url" not in response.content.decode()
        # The request is still there for the person to approve when signed in.
        assert cache.get(f"{APPROVE_PREFIX}{request_id}") == approval


def _post_with_key(key, path, data):
    """POST with an organization API key pair, through the real authenticator."""
    from rest_framework.test import APIClient

    return APIClient().post(
        path,
        data,
        format="json",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )


def _legacy_client(redirect_uris):
    from mcp_server.models.oauth_client import MCPOAuthClient

    return MCPOAuthClient.objects.create(
        client_id="legacy-client",
        client_secret_hash=hash_client_secret("synthetic-secret"),
        name="Legacy synthetic client",
        redirect_uris=redirect_uris,
    )


@pytest.mark.django_db
class TestLegacyAuthorizeAndConsent:
    """/mcp/oauth/authorize/ and /mcp/oauth/consent/ with a client row stored
    before registration checked redirect URIs."""

    def test_authorize_refuses_a_stored_javascript_uri(self, auth_client):
        _legacy_client([SCRIPT_REDIRECT])

        response = auth_client.get(
            "/mcp/oauth/authorize/",
            {
                "client_id": "legacy-client",
                "redirect_uri": SCRIPT_REDIRECT,
                "response_type": "code",
            },
        )

        assert response.status_code == 400
        assert response.json() == {"status": False, "error": "Invalid redirect_uri"}

    @pytest.mark.parametrize("approved", [True, False])
    def test_consent_refuses_a_stored_javascript_uri(self, auth_client, approved):
        from mcp_server.models.oauth_code import MCPOAuthCode

        _legacy_client([SCRIPT_REDIRECT])

        response = auth_client.post(
            "/mcp/oauth/consent/",
            {
                "client_id": "legacy-client",
                "redirect_uri": SCRIPT_REDIRECT,
                "state": "synthetic-state",
                "approved": approved,
            },
            format="json",
        )

        assert response.status_code == 400
        assert response.json() == {"status": False, "error": "Invalid redirect_uri"}
        assert not MCPOAuthCode.objects.filter(
            client__client_id="legacy-client"
        ).exists()

    @pytest.mark.parametrize("redirect_uri", [HTTPS_REDIRECT, LOOPBACK_REDIRECT])
    def test_allowed_uri_is_answered_temporarily_unavailable(
        self, auth_client, redirect_uri
    ):
        """Legacy consent is turned off: an allowed redirect URI gets the
        temporarily_unavailable error and no code is issued."""
        from mcp_server.models.oauth_code import MCPOAuthCode

        _legacy_client([redirect_uri])

        info = auth_client.get(
            "/mcp/oauth/authorize/",
            {
                "client_id": "legacy-client",
                "redirect_uri": redirect_uri,
                "response_type": "code",
            },
        )
        assert info.status_code == 200
        response = auth_client.post(
            "/mcp/oauth/consent/",
            {
                "client_id": "legacy-client",
                "redirect_uri": redirect_uri,
                "state": "synthetic-state",
                "approved": True,
                "selected_groups": [],
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        redirect_url = response.json()["result"]["redirect_url"]
        assert redirect_url.startswith(f"{redirect_uri}?")
        query = parse_qs(urlsplit(redirect_url).query)
        assert query == {
            "error": ["temporarily_unavailable"],
            "state": ["synthetic-state"],
        }
        assert not MCPOAuthCode.objects.filter(
            client__client_id="legacy-client"
        ).exists()

    def test_consent_with_an_org_api_key_is_refused(self):
        from mcp_server.models.oauth_code import MCPOAuthCode

        key, _ = user_key_tenant(key_type="user", active=True)
        _legacy_client([HTTPS_REDIRECT])

        response = _post_with_key(
            key,
            "/mcp/oauth/consent/",
            {
                "client_id": "legacy-client",
                "redirect_uri": HTTPS_REDIRECT,
                "state": "synthetic-state",
                "approved": True,
                "selected_groups": [],
            },
        )

        assert response.status_code == 403, response.content
        assert response.json()["code"] == "api_key_consent_refused"
        assert not MCPOAuthCode.objects.filter(
            client__client_id="legacy-client"
        ).exists()
