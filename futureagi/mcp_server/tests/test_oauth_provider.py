"""Coverage for FutureAGIOAuthProvider — the OAuth 2.1 provider behind the MCP
token endpoint.

These are characterization tests: they pin what the provider *currently does*,
not what the OAuth 2.1 spec says it ought to. That distinction matters because
the provider implements only part of the flow — the MCP SDK's own handlers sit
in front of it and enforce the rest. Specifically, the SDK (not this module)
verifies the PKCE challenge, validates the redirect URI, authenticates the
client, and narrows requested scopes against the refresh token's scopes
(mcp/server/auth/handlers/token.py). Asserting those here would pin behaviour
this module does not own.

What the provider does own, and what is pinned below:
  * client registration round-trip through the cache
  * authorization-code loading: client binding, expiry, single use
  * code -> token exchange and the metadata it persists
  * refresh-token loading, client binding, and rotation on exchange
  * revocation clearing the cache entry and revoking the paired token

Storage is Django's cache and the refresh-grant rows; the test settings use
LocMemCache and ``memory_grants`` stands in for the rows, so nothing here needs
Redis, a database, or the Docker stack. The rows themselves are covered in
test_oauth_provider_durable_grants.py.
"""

import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from django.core.cache import cache
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull

from mcp_server.constants import TOOL_GROUPS
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    APPROVE_PREFIX,
    CLIENT_PREFIX,
    CODE_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAccessToken,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
)

pytestmark = pytest.mark.usefixtures("memory_grants")

CLIENT_ID = "client-abc"
OTHER_CLIENT_ID = "client-xyz"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _principals_active(monkeypatch):
    # These tests pin the provider's storage behaviour with synthetic ids and
    # no database. Real account, workspace and connection revocation checks are
    # covered against PostgreSQL rows in test_oauth_active_principal.py and
    # test_oauth_revocation_enforcement.py.
    monkeypatch.setattr(
        "mcp_server.oauth_provider._principal_is_active", lambda *args: True
    )
    monkeypatch.setattr(
        "mcp_server.oauth_provider._workspace_and_connection_is_active",
        lambda *args: True,
    )
    monkeypatch.setattr(
        "mcp_server.oauth_provider._grant_connection",
        lambda *args, **kwargs: ("connection-1", "gen-1", None),
    )
    monkeypatch.setattr("mcp_server.oauth_provider.close_old_connections", lambda: None)
    monkeypatch.setattr(
        "mcp_server.models.oauth_revocation.MCPOAuthAccessRevocation.is_revoked",
        classmethod(lambda cls, token: False),
    )
    monkeypatch.setattr(
        "mcp_server.models.oauth_revocation.MCPOAuthAccessRevocation.revoke",
        classmethod(lambda cls, token, expires_at=None: None),
    )


@pytest.fixture
def provider():
    return FutureAGIOAuthProvider(frontend_url="https://app.example.com")


@pytest.fixture
def client_info():
    return OAuthClientInformationFull(
        client_id=CLIENT_ID,
        redirect_uris=["https://app.example.com/callback"],
    )


@pytest.fixture
async def client(provider, client_info):
    await provider.register_client(client_info)
    return client_info


@pytest.fixture
def other_client():
    return OAuthClientInformationFull(
        client_id=OTHER_CLIENT_ID,
        redirect_uris=["https://evil.example.com/callback"],
    )


def _code(code="code-1", client_id=CLIENT_ID, expires_in=600, scopes=None):
    return FutureAGIAuthorizationCode(
        code=code,
        scopes=scopes if scopes is not None else ["read"],
        expires_at=time.time() + expires_in,
        client_id=client_id,
        code_challenge="challenge-value",
        redirect_uri="https://app.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id="user-1",
        organization_id="org-1",
        workspace_id="ws-1",
    )


def _store_code(code_obj):
    cache.set(f"{CODE_PREFIX}{code_obj.code}", code_obj.model_dump(mode="json"), 600)


def _refresh(token="refresh-1", client_id=CLIENT_ID, scopes=None):
    return FutureAGIRefreshToken(
        token=token,
        client_id=client_id,
        scopes=scopes if scopes is not None else ["read", "write"],
        user_id="user-1",
        organization_id="org-1",
        workspace_id="ws-1",
    )


def _store_refresh(rt):
    cache.set(f"{REFRESH_PREFIX}{rt.token}", rt.model_dump(mode="json"), 600)


class TestProviderInit:
    def test_frontend_url_trailing_slash_is_stripped(self):
        """Guards the double-slash redirect path the constructor comment calls out."""
        p = FutureAGIOAuthProvider(frontend_url="https://dev.futureagi.com/")
        assert p.frontend_url == "https://dev.futureagi.com"

    def test_frontend_url_without_trailing_slash_is_unchanged(self):
        p = FutureAGIOAuthProvider(frontend_url="https://dev.futureagi.com")
        assert p.frontend_url == "https://dev.futureagi.com"

    def test_falls_back_to_the_configured_frontend_base_url(self, settings):
        """Without an explicit frontend_url the provider uses
        settings.FRONTEND_BASE_URL (resolved once from FRONTEND_URL, else
        APP_BASE_URL), still stripping a trailing slash."""
        settings.FRONTEND_BASE_URL = "https://from-settings.example.com/"
        assert (
            FutureAGIOAuthProvider().frontend_url == "https://from-settings.example.com"
        )


class TestClientRegistration:
    async def test_register_then_get_round_trip(self, provider, client_info):
        await provider.register_client(client_info)
        loaded = await provider.get_client(CLIENT_ID)

        assert loaded is not None
        assert loaded.client_id == CLIENT_ID

    async def test_register_persists_under_the_client_prefix(
        self, provider, client_info
    ):
        await provider.register_client(client_info)
        assert cache.get(f"{CLIENT_PREFIX}{CLIENT_ID}") is not None

    async def test_get_unknown_client_returns_none(self, provider):
        assert await provider.get_client("no-such-client") is None

    async def test_get_client_returns_none_on_corrupt_cache_entry(self, provider):
        """A malformed entry must not propagate a validation error to the caller."""
        cache.set(f"{CLIENT_PREFIX}{CLIENT_ID}", {"not": "a client"}, 600)
        assert await provider.get_client(CLIENT_ID) is None

    async def test_register_without_client_id_raises(self, provider):
        bad = OAuthClientInformationFull(
            client_id="placeholder", redirect_uris=["https://app.example.com/cb"]
        )
        bad.client_id = ""
        with pytest.raises(ValueError):
            await provider.register_client(bad)


# The tool groups v1.68.0 advertised and stored as the scope of every client
# that registered there. Written out so that the next new group is noticed.
V1_68_GROUPS = [
    "context",
    "evaluations",
    "datasets",
    "annotations",
    "optimization",
    "observability",
    "error_feed",
    "experiments",
    "agents",
    "simulation",
    "epoch",
    "prompts",
    "skills",
    "usage",
    "gateway",
    "dashboards",
]


class TestClientRegisteredOnV168:
    """A client keeps its registration over an update, and asks for the scopes
    the server advertises when the person signs in again."""

    def _store(self, scope):
        data = OAuthClientInformationFull(
            client_id=CLIENT_ID,
            redirect_uris=["https://app.example.com/callback"],
            token_endpoint_auth_method="none",
            scope=scope,
        ).model_dump(mode="json")
        cache.set(f"{CLIENT_PREFIX}{CLIENT_ID}", data, 600)
        return data

    async def test_may_ask_for_every_advertised_scope(self, provider):
        stored = self._store(" ".join(V1_68_GROUPS))

        loaded = await provider.get_client(CLIENT_ID)

        assert loaded.validate_scope(" ".join(TOOL_GROUPS)) == list(TOOL_GROUPS)
        # The old list is still accepted, and the stored record is left alone.
        assert loaded.validate_scope(" ".join(V1_68_GROUPS)) == V1_68_GROUPS
        assert cache.get(f"{CLIENT_PREFIX}{CLIENT_ID}") == stored

    @pytest.mark.parametrize("scope", ["context datasets", None])
    async def test_without_observability_is_unchanged(self, provider, scope):
        self._store(scope)

        loaded = await provider.get_client(CLIENT_ID)

        assert loaded.scope == scope

    async def test_signs_in_again_with_the_advertised_scopes(
        self, monkeypatch, settings
    ):
        from mcp_server import mcp_app

        settings.FRONTEND_BASE_URL = "https://app.example.com"
        monkeypatch.setattr(mcp_app, "_oauth_app", None)
        self._store(" ".join(V1_68_GROUPS))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app()),
            base_url="http://testserver",
        ) as http:
            response = await http.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": "https://app.example.com/callback",
                    "response_type": "code",
                    "scope": " ".join(TOOL_GROUPS),
                    "code_challenge": "c" * 43,
                    "code_challenge_method": "S256",
                    "state": "state-1",
                },
            )

        assert response.status_code == 302, response.text
        location = urlsplit(response.headers["location"])
        assert location.path == "/mcp/authorize"
        [request_id] = parse_qs(location.query)["request_id"]
        pending = cache.get(f"{APPROVE_PREFIX}{request_id}")
        assert pending["scopes"] == list(TOOL_GROUPS)


class TestLoadAuthorizationCode:
    async def test_valid_code_loads(self, provider, client):
        _store_code(_code())
        loaded = await provider.load_authorization_code(client, "code-1")

        assert loaded is not None
        assert loaded.user_id == "user-1"
        assert loaded.organization_id == "org-1"

    async def test_unknown_code_returns_none(self, provider, client):
        assert await provider.load_authorization_code(client, "nope") is None

    async def test_code_issued_to_another_client_is_rejected(
        self, provider, other_client
    ):
        """Code substitution guard: the code is bound to its issuing client."""
        _store_code(_code(client_id=CLIENT_ID))
        assert await provider.load_authorization_code(other_client, "code-1") is None

    async def test_expired_code_is_rejected(self, provider, client):
        _store_code(_code(expires_in=-1))
        assert await provider.load_authorization_code(client, "code-1") is None

    async def test_corrupt_code_entry_returns_none(self, provider, client):
        cache.set(f"{CODE_PREFIX}code-1", {"garbage": True}, 600)
        assert await provider.load_authorization_code(client, "code-1") is None


class TestExchangeAuthorizationCode:
    async def test_returns_access_and_refresh_tokens(self, provider, client):
        code = _code()
        _store_code(code)

        token = await provider.exchange_authorization_code(client, code)

        assert token.access_token
        assert token.refresh_token
        assert token.token_type == "Bearer"
        assert token.expires_in == 3600

    async def test_authorization_code_is_single_use(self, provider, client):
        """The code is deleted on exchange, so a replay finds nothing."""
        code = _code()
        _store_code(code)

        await provider.exchange_authorization_code(client, code)

        assert cache.get(f"{CODE_PREFIX}{code.code}") is None
        assert await provider.load_authorization_code(client, code.code) is None

    async def test_access_and_refresh_metadata_are_persisted(self, provider, client):
        code = _code()
        _store_code(code)

        token = await provider.exchange_authorization_code(client, code)

        access = cache.get(f"{ACCESS_PREFIX}{token.access_token}")
        refresh = cache.get(f"{REFRESH_PREFIX}{token.refresh_token}")
        assert access is not None and refresh is not None
        assert access["user_id"] == "user-1"
        assert access["organization_id"] == "org-1"
        assert refresh["client_id"] == CLIENT_ID

    async def test_scopes_are_returned_space_delimited(self, provider, client):
        code = _code(scopes=["read", "write"])
        _store_code(code)

        token = await provider.exchange_authorization_code(client, code)
        assert token.scope == "read write"

    async def test_scope_is_none_when_the_code_carried_no_scopes(
        self, provider, client
    ):
        code = _code(scopes=[])
        _store_code(code)

        token = await provider.exchange_authorization_code(client, code)
        assert token.scope is None

    async def test_user_context_propagates_into_the_access_token(
        self, provider, client
    ):
        code = _code()
        _store_code(code)

        token = await provider.exchange_authorization_code(client, code)
        loaded = await provider.load_access_token(token.access_token)

        assert loaded is not None
        assert loaded.user_id == "user-1"
        assert loaded.organization_id == "org-1"
        assert loaded.workspace_id == "ws-1"


class TestLoadRefreshToken:
    async def test_valid_refresh_token_loads(self, provider, client):
        _store_refresh(_refresh())
        loaded = await provider.load_refresh_token(client, "refresh-1")

        assert loaded is not None
        assert loaded.user_id == "user-1"

    async def test_unknown_refresh_token_returns_none(self, provider, client):
        assert await provider.load_refresh_token(client, "nope") is None

    async def test_refresh_token_issued_to_another_client_is_rejected(
        self, provider, other_client
    ):
        _store_refresh(_refresh(client_id=CLIENT_ID))
        assert await provider.load_refresh_token(other_client, "refresh-1") is None

    async def test_corrupt_refresh_entry_returns_none(self, provider, client):
        cache.set(f"{REFRESH_PREFIX}refresh-1", {"garbage": True}, 600)
        assert await provider.load_refresh_token(client, "refresh-1") is None


class TestExchangeRefreshToken:
    async def test_rotation_does_not_restore_an_expired_client(self, provider, client):
        rt = _refresh()
        _store_refresh(rt)
        cache.delete(f"{CLIENT_PREFIX}{CLIENT_ID}")

        with pytest.raises(TokenError) as refused:
            await provider.exchange_refresh_token(client, rt, ["read"])

        assert refused.value.error == "invalid_grant"
        assert await provider.get_client(CLIENT_ID) is None

    async def test_old_refresh_token_is_rotated_out(self, provider, client):
        rt = _refresh()
        _store_refresh(rt)

        token = await provider.exchange_refresh_token(client, rt, ["read"])

        assert cache.get(f"{REFRESH_PREFIX}{rt.token}") is None
        # The old token still loads from its spent record (so /revoke can end
        # its grant), but it can no longer be exchanged.
        spent = await provider.load_refresh_token(client, rt.token)
        assert spent is not None and spent.spent
        with pytest.raises(TokenError) as refused:
            await provider.exchange_refresh_token(client, spent, ["read"])
        assert refused.value.error == "invalid_grant"
        assert token.refresh_token != rt.token

    async def test_new_refresh_token_is_usable(self, provider, client):
        rt = _refresh()
        _store_refresh(rt)

        token = await provider.exchange_refresh_token(client, rt, ["read"])
        loaded = await provider.load_refresh_token(client, token.refresh_token)

        assert loaded is not None
        assert loaded.user_id == "user-1"

    async def test_requested_scopes_are_used_when_supplied(self, provider, client):
        rt = _refresh(scopes=["read", "write"])
        _store_refresh(rt)

        token = await provider.exchange_refresh_token(client, rt, ["read"])
        assert token.scope == "read"

    async def test_falls_back_to_the_refresh_tokens_scopes_when_none_requested(
        self, provider, client
    ):
        """An empty request inherits the grant's scopes rather than dropping them.

        Narrowing is enforced upstream by the SDK's token handler, which rejects
        any requested scope absent from the refresh token before reaching here.
        """
        rt = _refresh(scopes=["read", "write"])
        _store_refresh(rt)

        token = await provider.exchange_refresh_token(client, rt, [])
        assert token.scope == "read write"

    async def test_new_access_token_metadata_is_persisted(self, provider, client):
        rt = _refresh()
        _store_refresh(rt)

        token = await provider.exchange_refresh_token(client, rt, ["read"])

        access = cache.get(f"{ACCESS_PREFIX}{token.access_token}")
        assert access is not None
        assert access["user_id"] == "user-1"
        assert access["client_id"] == CLIENT_ID


class TestLoadAccessToken:
    async def test_expired_cached_access_token_is_rejected_and_evicted(self, provider):
        stale = FutureAGIAccessToken(
            token="c3RhbGUtdG9rZW4=",
            client_id=CLIENT_ID,
            scopes=["read"],
            expires_at=int(time.time()) - 10,
            user_id="user-1",
            organization_id="org-1",
        )
        cache.set(
            f"{ACCESS_PREFIX}c3RhbGUtdG9rZW4=", stale.model_dump(mode="json"), 600
        )

        assert await provider.load_access_token("c3RhbGUtdG9rZW4=") is None
        assert cache.get(f"{ACCESS_PREFIX}c3RhbGUtdG9rZW4=") is None

    async def test_unknown_and_undecryptable_token_returns_none(self, provider):
        assert await provider.load_access_token("not-a-real-token") is None


class TestRevokeToken:
    async def test_revoking_an_access_token_clears_its_cache_entry(self, provider):
        access = FutureAGIAccessToken(
            token="access-1",
            client_id=CLIENT_ID,
            scopes=["read"],
            expires_at=int(time.time()) + 600,
            user_id="user-1",
            organization_id="org-1",
        )
        cache.set(f"{ACCESS_PREFIX}access-1", access.model_dump(mode="json"), 600)

        await provider.revoke_token(access)

        assert cache.get(f"{ACCESS_PREFIX}access-1") is None

    async def test_revoked_access_token_does_not_load_from_its_own_contents(
        self, provider, client
    ):
        """An issued token still decrypts after revocation, so deleting its
        cache entry alone would let the decrypt fallback load it again."""
        revoked_code = _code(code="code-1")
        kept_code = _code(code="code-2")
        _store_code(revoked_code)
        _store_code(kept_code)
        revoked = await provider.exchange_authorization_code(client, revoked_code)
        kept = await provider.exchange_authorization_code(client, kept_code)

        loaded = await provider.load_access_token(revoked.access_token)
        assert loaded is not None
        await provider.revoke_token(loaded)

        assert await provider.load_access_token(revoked.access_token) is None
        assert await provider.load_access_token(kept.access_token) is not None

    async def test_revoking_a_refresh_token_makes_it_unloadable(self, provider, client):
        rt = _refresh()
        _store_refresh(rt)

        await provider.revoke_token(rt)

        assert cache.get(f"{REFRESH_PREFIX}{rt.token}") is None
        assert await provider.load_refresh_token(client, rt.token) is None

    async def test_revoking_a_refresh_token_also_revokes_its_access_token(
        self, provider, client
    ):
        revoked_code = _code(code="code-1")
        kept_code = _code(code="code-2")
        _store_code(revoked_code)
        _store_code(kept_code)
        revoked = await provider.exchange_authorization_code(client, revoked_code)
        kept = await provider.exchange_authorization_code(client, kept_code)

        refresh = await provider.load_refresh_token(client, revoked.refresh_token)
        assert refresh is not None
        await provider.revoke_token(refresh)

        assert await provider.load_access_token(revoked.access_token) is None
        assert await provider.load_refresh_token(client, revoked.refresh_token) is None
        assert await provider.load_access_token(kept.access_token) is not None

    async def test_revoking_an_access_token_also_revokes_its_refresh_token(
        self, provider, client
    ):
        revoked_code = _code(code="code-1")
        kept_code = _code(code="code-2")
        _store_code(revoked_code)
        _store_code(kept_code)
        revoked = await provider.exchange_authorization_code(client, revoked_code)
        kept = await provider.exchange_authorization_code(client, kept_code)

        access = await provider.load_access_token(revoked.access_token)
        assert access is not None
        await provider.revoke_token(access)

        assert await provider.load_refresh_token(client, revoked.refresh_token) is None
        kept_refresh = await provider.load_refresh_token(client, kept.refresh_token)
        assert kept_refresh is not None

    @pytest.mark.parametrize("revoke", ["access", "refresh"])
    async def test_a_rotated_pair_is_revoked_together(self, provider, client, revoke):
        rt = _refresh()
        _store_refresh(rt)
        rotated = await provider.exchange_refresh_token(client, rt, ["read"])

        if revoke == "access":
            token = await provider.load_access_token(rotated.access_token)
        else:
            token = await provider.load_refresh_token(client, rotated.refresh_token)
        assert token is not None
        await provider.revoke_token(token)

        assert await provider.load_access_token(rotated.access_token) is None
        assert await provider.load_refresh_token(client, rotated.refresh_token) is None
