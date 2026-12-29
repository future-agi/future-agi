"""Tests that replaying a rotated MCP OAuth refresh token revokes the whole grant family."""

import pytest
from django.core.cache import cache
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    REFRESH_PREFIX,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    grant_is_revoked,
)

pytestmark = pytest.mark.usefixtures("memory_grants")


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _principals_active(monkeypatch):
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


def _client(client_id: str = "replay-client") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        client_secret="test-secret",
        redirect_uris=[AnyUrl("http://localhost:8080/callback")],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="read write",
    )


def _seed_refresh(token: str, *, grant_id: str, client_id: str = "replay-client"):
    rt = FutureAGIRefreshToken(
        token=token,
        client_id=client_id,
        scopes=["read"],
        user_id="user-1",
        organization_id="org-1",
        workspace_id="ws-1",
        grant_id=grant_id,
    )
    cache.set(f"{REFRESH_PREFIX}{token}", rt.model_dump(mode="json"), 3600)
    return rt


@pytest.mark.asyncio
class TestMCPOAuthRefreshReplayRevokesGrantFamily:
    async def test_replaying_spent_refresh_token_revokes_entire_grant_family(self):
        provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
        client = _client()
        await provider.register_client(client)
        rt1 = _seed_refresh("rt-family-a-1", grant_id="grant-family-a")
        rt_other = _seed_refresh("rt-family-b-1", grant_id="grant-family-b")

        rotated = await provider.exchange_refresh_token(client, rt1, ["read"])
        assert rotated.refresh_token is not None
        assert rotated.access_token is not None
        assert cache.get(f"{ACCESS_PREFIX}{rotated.access_token}") is not None

        # Replaying the already-rotated refresh token must fail AND revoke
        # the entire grant family (both the new refresh token and access token).
        spent = await provider.load_refresh_token(client, rt1.token)
        assert spent is not None and spent.spent is True
        with pytest.raises(TokenError) as exc_info:
            await provider.exchange_refresh_token(client, spent, ["read"])
        assert exc_info.value.error == "invalid_grant"

        assert grant_is_revoked("grant-family-a") is True
        assert await provider.load_refresh_token(client, rotated.refresh_token) is None
        assert await provider.load_access_token(rotated.access_token) is None

        # An unrelated grant family stays active.
        assert grant_is_revoked("grant-family-b") is False
        assert await provider.load_refresh_token(client, rt_other.token) is not None
