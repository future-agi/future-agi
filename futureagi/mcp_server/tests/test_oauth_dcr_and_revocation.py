"""Tests for MCP OAuth authorization_code-only DCR, revocation without client_secret, and oauth_scopes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core.cache import cache
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette
from starlette.testclient import TestClient

from mcp_server.api_executor import MCPRequestContext
from mcp_server.oauth_provider import (
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
)
from mcp_server.oauth_routes import registration_route, revocation_route


def _build_test_app(provider=None):
    provider = provider or FutureAGIOAuthProvider()
    options = ClientRegistrationOptions(
        enabled=True,
        valid_scopes=["prompts", "datasets", "evaluations"],
        default_scopes=["prompts", "datasets"],
    )
    return Starlette(
        routes=[
            registration_route(provider, options),
            revocation_route(provider),
        ]
    )


def test_dcr_accepts_authorization_code_only_client():
    provider = FutureAGIOAuthProvider()
    registered = []

    async def _fake_register(client_info):
        registered.append(client_info)

    with patch.object(provider, "register_client", side_effect=_fake_register):
        client = TestClient(_build_test_app(provider))
        resp = client.post(
            "/register",
            json={
                "client_name": "Auth-Code Only MCP Client",
                "redirect_uris": ["http://127.0.0.1:43210/callback"],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )

    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["grant_types"] == ["authorization_code"]
    assert payload["token_endpoint_auth_method"] == "none"
    assert payload.get("client_secret") is None
    assert len(registered) == 1


def test_dcr_accepts_authorization_code_with_refresh_token_and_rejects_invalid_grants():
    provider = FutureAGIOAuthProvider()

    async def _fake_register(client_info):
        return None

    with patch.object(provider, "register_client", side_effect=_fake_register):
        client = TestClient(_build_test_app(provider))

        ok = client.post(
            "/register",
            json={
                "client_name": "Standard MCP Client",
                "redirect_uris": ["http://127.0.0.1:43210/callback"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        assert ok.status_code == 201, ok.text

        bad = client.post(
            "/register",
            json={
                "client_name": "Invalid Grant Client",
                "redirect_uris": ["http://127.0.0.1:43210/callback"],
                "grant_types": ["client_credentials"],
                "response_types": ["code"],
            },
        )
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid_client_metadata"


@pytest.mark.asyncio
async def test_exchange_authorization_code_omits_refresh_token_when_not_requested():
    provider = FutureAGIOAuthProvider()
    client_info = OAuthClientInformationFull(
        client_id="client-auth-code-only",
        client_secret=None,
        redirect_uris=["http://127.0.0.1:43210/callback"],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code"],
        response_types=["code"],
        scope="prompts",
    )
    auth_code = FutureAGIAuthorizationCode(
        code="code-123",
        scopes=["prompts"],
        expires_at=int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        client_id=client_info.client_id,
        code_challenge="challenge",
        redirect_uri="http://127.0.0.1:43210/callback",
        redirect_uri_provided_explicitly=True,
        user_id="user-1",
        organization_id="org-1",
        workspace_id="ws-1",
    )

    expires_at = datetime.now(UTC) + timedelta(hours=1)
    with (
        patch(
            "mcp_server.oauth_provider._grant_connection",
            return_value=("connection-1", "gen-1", None),
        ),
        patch("mcp_server.oauth_provider.close_old_connections", return_value=None),
        patch("mcp_server.oauth_provider._record_client_owner", return_value=None),
        patch("mcp_server.oauth_provider._resolve_locmem_backend", return_value=None),
        patch.object(cache, "get", return_value={"code": "code-123"}),
        patch.object(cache, "delete", return_value=True),
        patch.object(cache, "touch", return_value=True),
        patch.object(cache, "set", return_value=True),
        patch(
            "mcp_server.oauth_utils.generate_oauth_token",
            return_value=("access-tok-xyz", expires_at),
        ),
    ):
        token = await provider.exchange_authorization_code(client_info, auth_code)

    assert token.access_token == "access-tok-xyz"
    assert token.refresh_token is None


def test_revocation_route_accepts_public_client_without_client_secret():
    provider = FutureAGIOAuthProvider()
    public_client = OAuthClientInformationFull(
        client_id="public-client-1",
        client_secret=None,
        redirect_uris=["http://127.0.0.1:43210/callback"],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code"],
        response_types=["code"],
    )
    with (
        patch.object(provider, "get_client", new=AsyncMock(return_value=public_client)),
        patch.object(provider, "load_access_token", new=AsyncMock(return_value=None)),
        patch.object(
            provider, "load_refresh_token_to_revoke", new=AsyncMock(return_value=None)
        ),
    ):
        client = TestClient(_build_test_app(provider))
        resp = client.post(
            "/revoke",
            data={
                "client_id": "public-client-1",
                "token": "some-access-token",
            },
        )

    assert resp.status_code == 200, resp.text


def test_mcp_request_context_carries_oauth_scopes():
    ctx = MCPRequestContext(
        user=MagicMock(),
        organization=MagicMock(),
        workspace=MagicMock(),
        oauth_scopes=frozenset({"prompts", "datasets"}),
    )
    assert ctx.oauth_scopes == frozenset({"prompts", "datasets"})


def test_oauth_metadata_advertises_none_and_matches_register_endpoint():
    from mcp.server.auth.routes import create_auth_routes
    from mcp.server.auth.settings import RevocationOptions
    from pydantic import AnyHttpUrl

    from mcp_server.oauth_routes import authorization_server_metadata_route

    provider = FutureAGIOAuthProvider()
    options = ClientRegistrationOptions(
        enabled=True,
        valid_scopes=["prompts", "datasets", "evaluations"],
        default_scopes=["prompts", "datasets"],
    )
    routes = create_auth_routes(
        provider=provider,
        issuer_url=AnyHttpUrl("https://mcp.example.test"),
        client_registration_options=options,
        revocation_options=RevocationOptions(enabled=True),
    )
    routes = [
        registration_route(provider, options)
        if r.path == "/register"
        else revocation_route(provider)
        if r.path == "/revoke"
        else authorization_server_metadata_route(r)
        if r.path == "/.well-known/oauth-authorization-server"
        else r
        for r in routes
    ]
    app = Starlette(routes=routes)
    client = TestClient(app)

    meta_resp = client.get("/.well-known/oauth-authorization-server")
    assert meta_resp.status_code == 200, meta_resp.text
    meta = meta_resp.json()

    token_methods = meta.get("token_endpoint_auth_methods_supported", [])
    revoke_methods = meta.get("revocation_endpoint_auth_methods_supported", [])
    assert set(token_methods) == {"client_secret_post", "client_secret_basic", "none"}
    assert set(revoke_methods) == {"client_secret_post", "client_secret_basic", "none"}
    assert "private_key_jwt" not in token_methods
    assert "private_key_jwt" not in revoke_methods

    async def _fake_register(client_info):
        return None

    with patch.object(provider, "register_client", side_effect=_fake_register):
        for method in token_methods:
            reg = client.post(
                "/register",
                json={
                    "client_name": f"Client ({method})",
                    "redirect_uris": ["http://127.0.0.1:43210/callback"],
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": method,
                },
            )
            assert reg.status_code == 201, f"method={method} failed: {reg.text}"
            assert reg.json()["token_endpoint_auth_method"] == method

        # Every method omitted from authorization-server metadata (including
        # private_key_jwt, which MCP's OAuthClientMetadata accepts syntactically)
        # must be rejected at /register so clients cannot register a method that
        # token exchange later rejects with 401.
        for unadvertised in ("private_key_jwt", "client_secret_jwt", "unknown_method"):
            assert unadvertised not in token_methods
            rejected = client.post(
                "/register",
                json={
                    "client_name": f"Unsupported Client ({unadvertised})",
                    "redirect_uris": ["http://127.0.0.1:43210/callback"],
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": unadvertised,
                },
            )
            assert rejected.status_code == 400, (
                f"unadvertised method={unadvertised} unexpectedly succeeded: "
                f"{rejected.status_code} {rejected.text}"
            )
            assert rejected.json()["error"] == "invalid_client_metadata"
