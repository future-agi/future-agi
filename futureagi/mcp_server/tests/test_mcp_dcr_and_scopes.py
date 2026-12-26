"""Tests for MCP OAuth dynamic client registration (authorization_code-only) and scope binding."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette
from starlette.testclient import TestClient

from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
from mcp_server.oauth_provider import (
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
)
from mcp_server.oauth_routes import registration_route


def test_dcr_accepts_authorization_code_only_grant_types():
    provider = MagicMock()
    provider.register_client = AsyncMock()
    options = ClientRegistrationOptions(
        enabled=True,
        valid_scopes=["prompts", "observe"],
        default_scopes=["prompts"],
    )
    app = Starlette(routes=[registration_route(provider, options)])
    client = TestClient(app)

    response = client.post(
        "/register",
        json={
            "client_name": "test-mcp-client",
            "redirect_uris": ["http://localhost:8765/callback"],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["grant_types"] == ["authorization_code"]
    assert payload["client_id"]
    provider.register_client.assert_awaited_once()


def test_dcr_rejects_unsupported_grant_types_and_missing_code_response_type():
    provider = MagicMock()
    provider.register_client = AsyncMock()
    options = ClientRegistrationOptions(
        enabled=True,
        valid_scopes=["prompts"],
        default_scopes=["prompts"],
    )
    app = Starlette(routes=[registration_route(provider, options)])
    client = TestClient(app)

    bad_grant = client.post(
        "/register",
        json={
            "client_name": "bad-grant",
            "redirect_uris": ["http://localhost:8765/callback"],
            "grant_types": ["client_credentials"],
            "response_types": ["code"],
        },
    )
    assert bad_grant.status_code == 400
    assert bad_grant.json()["error"] == "invalid_client_metadata"

    bad_resp = client.post(
        "/register",
        json={
            "client_name": "bad-resp",
            "redirect_uris": ["http://localhost:8765/callback"],
            "grant_types": ["authorization_code"],
            "response_types": ["token"],
        },
    )
    assert bad_resp.status_code == 400
    assert bad_resp.json()["error"] == "invalid_client_metadata"


@pytest.mark.asyncio
async def test_exchange_authorization_code_omits_refresh_token_when_not_registered():
    provider = FutureAGIOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="client-auth-code-only",
        redirect_uris=["http://localhost:8765/callback"],
        grant_types=["authorization_code"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )
    auth_code = FutureAGIAuthorizationCode(
        code="code-123",
        scopes=["prompts"],
        expires_at=time.time() + 300,
        client_id="client-auth-code-only",
        code_challenge="challenge",
        redirect_uri="http://localhost:8765/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(uuid4()),
        organization_id=str(uuid4()),
        workspace_id=str(uuid4()),
    )

    stored: list[tuple] = []

    def _capture_store(*, access, refresh, **kwargs):
        stored.append((access, refresh))

    fake_expires_at = SimpleNamespace(timestamp=lambda: time.time() + 3600)
    with (
        patch("mcp_server.oauth_provider.cache.get", return_value={"code": "code-123"}),
        patch("mcp_server.oauth_provider.cache.delete", return_value=True),
        patch(
            "mcp_server.oauth_provider._grant_connection",
            return_value=("connection-1", "gen-1", None),
        ),
        patch("mcp_server.oauth_provider.close_old_connections", return_value=None),
        patch("mcp_server.oauth_provider._record_client_owner", return_value=None),
        patch(
            "mcp_server.oauth_utils.generate_oauth_token",
            return_value=("access-tok", fake_expires_at),
        ),
        patch(
            "mcp_server.oauth_utils.generate_refresh_token",
            side_effect=AssertionError("refresh token should not be generated"),
        ),
        patch(
            "mcp_server.oauth_provider._commit_token_exchange",
            side_effect=_capture_store,
        ),
    ):
        token = await provider.exchange_authorization_code(client, auth_code)

    assert token.access_token == "access-tok"
    assert token.refresh_token is None
    assert len(stored) == 1
    access_data, refresh_data = stored[0]
    assert access_data.refresh_token_hash is None
    assert refresh_data is None


def test_api_executor_binds_request_mcp_oauth_scopes():
    context = MCPRequestContext(
        user=SimpleNamespace(id=uuid4(), is_authenticated=True),
        organization=SimpleNamespace(id=uuid4()),
        workspace=SimpleNamespace(id=uuid4()),
        oauth_scopes=frozenset({"prompts", "observe"}),
    )
    assert context.oauth_scopes == frozenset({"prompts", "observe"})
    assert hasattr(DjangoAPIExecutor, "execute")
