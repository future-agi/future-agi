"""Password resets and changes end existing MCP OAuth access and refresh grants."""

import time

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from rest_framework.test import APIClient

from mcp_server import oauth_provider
from mcp_server.mcp_app import _authenticate_via_oauth
from mcp_server.models import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_provider import (
    CODE_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
)
from mcp_server.oauth_utils import (
    generate_authorization_code,
    generate_refresh_token,
    hash_client_secret,
)
from mcp_server.views.oauth import LEGACY_CODE_SESSION_PREFIX

pytestmark = [pytest.mark.django_db]

CLIENT = OAuthClientInformationFull(
    client_id="pw-reset-sdk-client",
    redirect_uris=["https://app.example.com/callback"],
    grant_types=["authorization_code", "refresh_token"],
    response_types=["code"],
)


@pytest.fixture(autouse=True)
def _clear_cache_and_keep_conn(monkeypatch):
    cache.clear()
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)
    yield
    cache.clear()


def test_sdk_refresh_and_access_token_stop_working_after_password_reset(
    user, organization, workspace
):
    user.set_password("before-reset-pass")
    user.save(update_fields=["password"])

    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)

    # Approve via _auto_approve-equivalent auth code carrying the current session hash.
    code_kwargs = {
        "code": "sdk-code-1",
        "scopes": ["read"],
        "expires_at": time.time() + 300,
        "client_id": CLIENT.client_id,
        "code_challenge": "challenge",
        "redirect_uri": "https://app.example.com/callback",
        "redirect_uri_provided_explicitly": True,
        "user_id": str(user.id),
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
    }
    if "session_hash" in FutureAGIAuthorizationCode.model_fields:
        code_kwargs["session_hash"] = user.get_session_auth_hash()
    auth_code = FutureAGIAuthorizationCode(**code_kwargs)
    cache.set(f"{CODE_PREFIX}{auth_code.code}", auth_code.model_dump(mode="json"), 300)

    token_pair = async_to_sync(provider.exchange_authorization_code)(CLIENT, auth_code)
    assert _authenticate_via_oauth(token_pair.access_token) is not None

    # Before password reset: refresh succeeds.
    rt_before = async_to_sync(provider.load_refresh_token)(
        CLIENT, token_pair.refresh_token
    )
    assert rt_before is not None
    rotated = async_to_sync(provider.exchange_refresh_token)(
        CLIENT, rt_before, ["read"]
    )
    assert _authenticate_via_oauth(rotated.access_token) is not None

    # Password reset rotates get_session_auth_hash().
    user.set_password("after-reset-pass")
    user.save(update_fields=["password"])

    # Access token issued before reset stops authenticating.
    assert _authenticate_via_oauth(rotated.access_token) is None

    # SDK refresh issued before reset is refused.
    rt_after = async_to_sync(provider.load_refresh_token)(CLIENT, rotated.refresh_token)
    assert rt_after is not None
    with pytest.raises(TokenError) as exc_info:
        async_to_sync(provider.exchange_refresh_token)(CLIENT, rt_after, ["read"])
    assert exc_info.value.error == "invalid_grant"


def test_legacy_refresh_and_access_token_stop_working_after_password_reset(
    user, organization, workspace
):
    user.set_password("before-legacy-pass")
    user.save(update_fields=["password"])

    client_secret = "legacy-secret-value"
    oauth_client = MCPOAuthClient.objects.create(
        client_id="legacy-pw-reset-client",
        name="Legacy PW Reset Client",
        client_secret_hash=hash_client_secret(client_secret),
        redirect_uris=["https://app.example.com/callback"],
        is_active=True,
    )
    code_str = generate_authorization_code()
    MCPOAuthCode.objects.create(
        code=code_str,
        client=oauth_client,
        user=user,
        organization=organization,
        workspace=workspace,
        redirect_uri="https://app.example.com/callback",
        scope=["traces"],
    )
    cache.set(
        f"{LEGACY_CODE_SESSION_PREFIX}{code_str}",
        user.get_session_auth_hash(),
        600,
    )

    api = APIClient()
    exchange = api.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "authorization_code",
            "code": code_str,
            "client_id": oauth_client.client_id,
            "client_secret": client_secret,
            "redirect_uri": "https://app.example.com/callback",
        },
        format="json",
    )
    assert exchange.status_code == 200, exchange.data
    refresh_token = exchange.data["refresh_token"]
    access_token = exchange.data["access_token"]
    assert _authenticate_via_oauth(access_token) is not None

    # Before password reset: legacy refresh succeeds.
    ok_refresh = api.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": oauth_client.client_id,
            "client_secret": client_secret,
        },
        format="json",
    )
    assert ok_refresh.status_code == 200, ok_refresh.data
    refresh_token = ok_refresh.data["refresh_token"]
    refreshed_access = ok_refresh.data["access_token"]
    assert _authenticate_via_oauth(refreshed_access) is not None

    # Password reset invalidates both the access token and the legacy refresh grant.
    user.set_password("after-legacy-pass")
    user.save(update_fields=["password"])

    assert _authenticate_via_oauth(refreshed_access) is None

    refused = api.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": oauth_client.client_id,
            "client_secret": client_secret,
        },
        format="json",
    )
    assert refused.status_code == 400
    assert refused.data["error"] == "invalid_grant"
    assert MCPConnection.no_workspace_objects.filter(
        user=user, oauth_refresh_token_encrypted=refresh_token
    ).exists()


def test_unbound_sdk_refresh_token_is_refused(user, organization, workspace):
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)
    refresh = FutureAGIRefreshToken(
        token="unbound-sdk-refresh",
        client_id=CLIENT.client_id,
        scopes=["read"],
        user_id=str(user.id),
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
        session_hash=None,
    )
    cache.set(f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 300)
    loaded = async_to_sync(provider.load_refresh_token)(CLIENT, refresh.token)
    assert loaded is not None
    with pytest.raises(TokenError) as exc_info:
        async_to_sync(provider.exchange_refresh_token)(CLIENT, loaded, ["read"])
    assert exc_info.value.error == "invalid_grant"


def test_unbound_legacy_refresh_token_is_refused(user, organization, workspace):
    client_secret = "unbound-legacy-secret"
    oauth_client = MCPOAuthClient.objects.create(
        client_id="unbound-legacy-client",
        name="Unbound Legacy Client",
        client_secret_hash=hash_client_secret(client_secret),
        redirect_uris=["https://app.example.com/callback"],
        is_active=True,
    )
    refresh_token = generate_refresh_token(
        user_id=user.id,
        org_id=organization.id,
        client_id=oauth_client.client_id,
        scope=["traces"],
        session_hash=None,
    )
    MCPConnection.no_workspace_objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        is_active=True,
        oauth_refresh_token_encrypted=refresh_token,
    )
    api = APIClient()
    response = api.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": oauth_client.client_id,
            "client_secret": client_secret,
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.data["error"] == "invalid_grant"


def test_pre_reset_sdk_authorization_code_is_refused_after_password_reset(
    user, organization, workspace
):
    user.set_password("before-code-reset")
    user.save(update_fields=["password"])
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)
    auth_code = FutureAGIAuthorizationCode(
        code="pre-reset-sdk-code",
        scopes=["read"],
        expires_at=time.time() + 300,
        client_id=CLIENT.client_id,
        code_challenge="challenge",
        redirect_uri="https://app.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
        session_hash=user.get_session_auth_hash(),
    )
    cache.set(f"{CODE_PREFIX}{auth_code.code}", auth_code.model_dump(mode="json"), 300)

    user.set_password("after-code-reset")
    user.save(update_fields=["password"])

    with pytest.raises(TokenError) as exc_info:
        async_to_sync(provider.exchange_authorization_code)(CLIENT, auth_code)
    assert exc_info.value.error == "invalid_grant"


def test_pre_reset_legacy_authorization_code_is_refused_after_password_reset(
    user, organization, workspace
):
    user.set_password("before-legacy-code-reset")
    user.save(update_fields=["password"])
    client_secret = "pre-reset-legacy-code-secret"
    oauth_client = MCPOAuthClient.objects.create(
        client_id="pre-reset-legacy-code-client",
        name="Pre Reset Legacy Code Client",
        client_secret_hash=hash_client_secret(client_secret),
        redirect_uris=["https://app.example.com/callback"],
        is_active=True,
    )
    code_str = generate_authorization_code()
    MCPOAuthCode.objects.create(
        code=code_str,
        client=oauth_client,
        user=user,
        organization=organization,
        workspace=workspace,
        redirect_uri="https://app.example.com/callback",
        scope=["traces"],
    )
    cache.set(
        f"{LEGACY_CODE_SESSION_PREFIX}{code_str}",
        user.get_session_auth_hash(),
        600,
    )

    user.set_password("after-legacy-code-reset")
    user.save(update_fields=["password"])

    api = APIClient()
    response = api.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "authorization_code",
            "code": code_str,
            "client_id": oauth_client.client_id,
            "client_secret": client_secret,
            "redirect_uri": "https://app.example.com/callback",
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.data["error"] == "invalid_grant"
