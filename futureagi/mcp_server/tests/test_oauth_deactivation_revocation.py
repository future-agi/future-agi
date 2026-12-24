"""Regression tests for revoking MCP OAuth grants on deactivation, Django refresh expiry/rotation, and CLI command."""

import time
import uuid
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.core.management import CommandError, call_command
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server import oauth_provider
from mcp_server.mcp_app import _authenticate_via_oauth
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.oauth_provider import (
    CODE_PREFIX,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
)
from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_refresh_token,
    hash_client_secret,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

CLIENT = OAuthClientInformationFull(
    client_id="mcp-deact-client",
    redirect_uris=["https://client.example.com/callback"],
    grant_types=["authorization_code", "refresh_token"],
    token_endpoint_auth_method="none",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    cache.clear()
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)
    yield
    cache.clear()


@pytest.fixture
def mcp_user_setup(db):
    org = Organization.objects.create(name=f"MCP Org {uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    user = User.objects.create_user(
        email=f"mcp-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        is_active=True,
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.OWNER.value,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.OWNER.value,
        level=Level.OWNER,
        is_active=True,
    )
    conn = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=org,
        workspace=ws,
        is_active=True,
    )
    return {"org": org, "ws": ws, "user": user, "conn": conn}


def _mint_sdk_tokens(provider, user, org, ws, conn):
    code_str = f"code-{uuid.uuid4().hex}"
    auth_code = FutureAGIAuthorizationCode(
        code=code_str,
        scopes=["read"],
        expires_at=time.time() + 300,
        client_id=CLIENT.client_id,
        code_challenge="challenge",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(org.id),
        workspace_id=str(ws.id),
        session_hash=user.get_session_auth_hash(),
        connection_id=str(conn.id),
        connection_generation=str(conn.oauth_generation),
    )
    cache.set(f"{CODE_PREFIX}{code_str}", auth_code.model_dump(mode="json"), 300)
    return async_to_sync(provider.exchange_authorization_code)(CLIENT, auth_code)


@pytest.mark.django_db
def test_sdk_refresh_token_stays_revoked_after_user_deactivate_and_reactivate(
    mcp_user_setup,
):
    fx = mcp_user_setup
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)

    tokens = _mint_sdk_tokens(provider, fx["user"], fx["org"], fx["ws"], fx["conn"])
    assert tokens.refresh_token is not None

    # Deactivate user, then reactivate user.
    fx["user"].is_active = False
    fx["user"].save(update_fields=["is_active"])
    fx["user"].is_active = True
    fx["user"].save(update_fields=["is_active"])

    # Pre-deactivation refresh token must NOT revive after reactivation.
    loaded = async_to_sync(provider.load_refresh_token)(CLIENT, tokens.refresh_token)
    if loaded is not None:
        with pytest.raises(TokenError):
            async_to_sync(provider.exchange_refresh_token)(CLIENT, loaded, ["read"])
    assert async_to_sync(provider.load_access_token)(tokens.access_token) is None


@pytest.mark.django_db
def test_sdk_refresh_token_stays_revoked_after_membership_deactivate_and_restore(
    mcp_user_setup,
):
    fx = mcp_user_setup
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)

    tokens = _mint_sdk_tokens(provider, fx["user"], fx["org"], fx["ws"], fx["conn"])
    assert tokens.refresh_token is not None

    membership = OrganizationMembership.no_workspace_objects.get(
        user=fx["user"], organization=fx["org"]
    )
    membership.is_active = False
    membership.save(update_fields=["is_active"])
    membership.is_active = True
    membership.save(update_fields=["is_active"])

    loaded = async_to_sync(provider.load_refresh_token)(CLIENT, tokens.refresh_token)
    if loaded is not None:
        with pytest.raises(TokenError):
            async_to_sync(provider.exchange_refresh_token)(CLIENT, loaded, ["read"])


@pytest.mark.django_db
def test_django_refresh_token_has_expiry_and_rotates_and_revokes_on_deactivate(
    mcp_user_setup,
):
    fx = mcp_user_setup
    refresh_token = generate_refresh_token(
        user_id=fx["user"].id,
        org_id=fx["org"].id,
        client_id="django-client",
        scope=["read"],
        session_hash=fx["user"].get_session_auth_hash(),
        connection_id=fx["conn"].id,
        connection_generation=str(fx["conn"].oauth_generation),
    )
    payload = decrypt_oauth_token(refresh_token)
    assert payload is not None
    assert "expires_at" in payload

    # Expired Django refresh token must be rejected by decrypt_oauth_token.
    expired_token = generate_refresh_token(
        user_id=fx["user"].id,
        org_id=fx["org"].id,
        client_id="django-client",
        scope=["read"],
        session_hash=fx["user"].get_session_auth_hash(),
        expires_in=-10,
    )
    assert decrypt_oauth_token(expired_token) is None

    MCPOAuthClient.objects.create(
        client_id="django-client",
        name="Django Test Client",
        client_secret_hash=hash_client_secret("django-secret"),
        redirect_uris=["https://client.example.com/callback"],
        is_active=True,
    )

    # Store refresh token on connection and exercise rotation.
    fx["conn"].oauth_refresh_token_encrypted = refresh_token
    fx["conn"].save(update_fields=["oauth_refresh_token_encrypted"])

    client = APIClient()
    resp = client.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "django-client",
            "client_secret": "django-secret",
        },
        format="json",
    )
    assert resp.status_code == 200
    body = resp.json()
    rotated = body.get("refresh_token")
    assert rotated and rotated != refresh_token

    # Replaying old refresh token must fail.
    replay = client.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "django-client",
            "client_secret": "django-secret",
        },
        format="json",
    )
    assert replay.status_code == 400

    # Deactivate and reactivate user: rotated token must also be cleared & refused.
    fx["user"].is_active = False
    fx["user"].save(update_fields=["is_active"])
    fx["user"].is_active = True
    fx["user"].save(update_fields=["is_active"])

    fx["conn"].refresh_from_db()
    assert fx["conn"].oauth_refresh_token_encrypted is None
    after_reactivate = client.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": rotated,
            "client_id": "django-client",
            "client_secret": "django-secret",
        },
        format="json",
    )
    assert after_reactivate.status_code == 400


@pytest.mark.django_db
def test_management_command_revokes_mcp_oauth_grants(mcp_user_setup):
    fx = mcp_user_setup
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)
    tokens = _mint_sdk_tokens(provider, fx["user"], fx["org"], fx["ws"], fx["conn"])
    fx["conn"].oauth_refresh_token_encrypted = "dummy-encrypted-refresh"
    fx["conn"].save(update_fields=["oauth_refresh_token_encrypted"])

    call_command("revoke_mcp_oauth_grants", user_id=str(fx["user"].id))

    fx["conn"].refresh_from_db()
    assert fx["conn"].oauth_refresh_token_encrypted is None
    assert (
        async_to_sync(provider.load_refresh_token)(CLIENT, tokens.refresh_token) is None
    )
    assert async_to_sync(provider.load_access_token)(tokens.access_token) is None


@pytest.mark.django_db
def test_pre_deactivation_sdk_code_without_connection_rejected_after_reactivate(
    mcp_user_setup,
):
    fx = mcp_user_setup
    MCPConnection.no_workspace_objects.filter(user=fx["user"]).delete()
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)

    code_str = f"code-{uuid.uuid4().hex}"
    auth_code = FutureAGIAuthorizationCode(
        code=code_str,
        scopes=["read"],
        expires_at=time.time() + 300,
        client_id=CLIENT.client_id,
        code_challenge="challenge",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(fx["user"].id),
        organization_id=str(fx["org"].id),
        workspace_id=str(fx["ws"].id),
        session_hash=fx["user"].get_session_auth_hash(),
        issued_at=time.time() - 5,
    )
    cache.set(f"{CODE_PREFIX}{code_str}", auth_code.model_dump(mode="json"), 300)

    fx["user"].is_active = False
    fx["user"].save(update_fields=["is_active"])
    fx["user"].is_active = True
    fx["user"].save(update_fields=["is_active"])

    with pytest.raises(TokenError):
        async_to_sync(provider.exchange_authorization_code)(CLIENT, auth_code)


@pytest.mark.django_db
def test_unbound_bearer_token_stays_revoked_after_deactivate_and_reactivate(
    mcp_user_setup,
):
    from mcp_server.mcp_app import _authenticate_via_oauth
    from mcp_server.oauth_provider import access_token_is_revoked
    from mcp_server.oauth_utils import generate_oauth_token

    fx = mcp_user_setup
    before_token, _ = generate_oauth_token(
        user_id=fx["user"].id,
        org_id=fx["org"].id,
        workspace_id=fx["ws"].id,
        client_id="unbound-client",
        scope=["read"],
        session_hash=fx["user"].get_session_auth_hash(),
    )

    fx["user"].is_active = False
    fx["user"].save(update_fields=["is_active"])
    fx["user"].is_active = True
    fx["user"].save(update_fields=["is_active"])

    assert access_token_is_revoked(before_token) is True
    assert _authenticate_via_oauth(before_token) is None

    # A token issued strictly after deactivation is accepted once reactivated.
    time.sleep(0.02)
    after_token, _ = generate_oauth_token(
        user_id=fx["user"].id,
        org_id=fx["org"].id,
        workspace_id=fx["ws"].id,
        client_id="unbound-client",
        scope=["read"],
        session_hash=fx["user"].get_session_auth_hash(),
    )
    assert access_token_is_revoked(after_token) is False
    assert _authenticate_via_oauth(after_token) is not None


@pytest.mark.django_db
def test_user_and_membership_deactivation_succeed_when_cache_is_down(
    mcp_user_setup, monkeypatch
):
    from mcp_server import oauth_revocation

    fx = mcp_user_setup
    conn = fx["conn"]
    initial_gen = conn.oauth_generation
    conn.oauth_token_encrypted = "enc-access"
    conn.oauth_refresh_token_encrypted = "enc-refresh"
    conn.save(update_fields=["oauth_token_encrypted", "oauth_refresh_token_encrypted"])

    def _boom(*args, **kwargs):
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr(oauth_revocation.cache, "get", _boom)
    monkeypatch.setattr(oauth_revocation.cache, "set", _boom)
    monkeypatch.setattr(oauth_provider.cache, "get", _boom)
    monkeypatch.setattr(oauth_provider.cache, "delete", _boom)

    # User deactivation must succeed and commit DB revocation despite cache outage.
    fx["user"].is_active = False
    fx["user"].save(update_fields=["is_active"])

    fx["user"].refresh_from_db()
    assert fx["user"].is_active is False
    conn.refresh_from_db()
    assert conn.oauth_generation == initial_gen + 1
    assert conn.oauth_disabled_at is not None
    assert conn.oauth_token_encrypted is None
    assert conn.oauth_refresh_token_encrypted is None
    assert oauth_revocation.get_connection_generation(conn.pk) == str(
        conn.oauth_generation
    )

    # Membership deactivation must also succeed cleanly when cache is down.
    fx["user"].is_active = True
    fx["user"].save(update_fields=["is_active"])
    membership = OrganizationMembership.no_workspace_objects.get(
        user=fx["user"], organization=fx["org"]
    )
    membership.is_active = False
    membership.save(update_fields=["is_active"])

    membership.refresh_from_db()
    assert membership.is_active is False
    conn.refresh_from_db()
    assert conn.oauth_generation == initial_gen + 2


@pytest.fixture
def sign_ins_of_an_organization(mcp_user_setup):
    """A provider and the tokens of two people, one with a connection that is
    tied to an API key."""
    fx = mcp_user_setup
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)
    keyed = User.objects.create_user(
        email=f"mcp-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        is_active=True,
        organization=fx["org"],
    )
    OrganizationMembership.no_workspace_objects.create(
        user=keyed,
        organization=fx["org"],
        role=OrganizationRoles.ADMIN.value,
        level=Level.ADMIN,
        is_active=True,
    )
    conn = MCPConnection.no_workspace_objects.create(
        user=keyed,
        organization=fx["org"],
        workspace=fx["ws"],
        api_key=OrgApiKey.no_workspace_objects.create(
            organization=fx["org"], workspace=fx["ws"], user=keyed, type="user"
        ),
        is_active=True,
    )
    tokens = [
        _mint_sdk_tokens(provider, fx["user"], fx["org"], fx["ws"], fx["conn"]),
        _mint_sdk_tokens(provider, keyed, fx["org"], fx["ws"], conn),
    ]
    return str(fx["org"].id), provider, tokens


@pytest.mark.django_db
@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("refused"),
        httpx.Response(503, json={"error": {"code": "stored_content_left"}}),
    ],
    ids=["at-once", "late"],
)
def test_a_refused_erase_leaves_the_sign_ins_of_the_organization(
    sign_ins_of_an_organization, django_capture_on_commit_callbacks, answer
):
    org_id, provider, tokens = sign_ins_of_an_organization
    with (
        patch("httpx.Client.request", side_effect=[answer, httpx.Response(200)]),
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(CommandError, match="The organization is still there"),
    ):
        call_command("hard_erase_organization", organization_id=org_id)

    for issued in tokens:
        assert _authenticate_via_oauth(issued.access_token) is not None
        refresh = async_to_sync(provider.load_refresh_token)(
            CLIENT, issued.refresh_token
        )
        renewed = async_to_sync(provider.exchange_refresh_token)(
            CLIENT, refresh, ["read"]
        )
        assert _authenticate_via_oauth(renewed.access_token) is not None


@pytest.mark.django_db
def test_an_erase_ends_the_sign_ins_of_the_organization(
    sign_ins_of_an_organization, django_capture_on_commit_callbacks
):
    org_id, provider, tokens = sign_ins_of_an_organization
    removed = {"org_id": org_id, "files": 0, "responses": 0}
    with (
        patch("httpx.Client.request", return_value=httpx.Response(200, json=removed)),
        django_capture_on_commit_callbacks(execute=True),
    ):
        call_command("hard_erase_organization", organization_id=org_id)
        # The rows alone refuse them, before the cache follows.
        for issued in tokens:
            assert _authenticate_via_oauth(issued.access_token) is None
            refresh = async_to_sync(provider.load_refresh_token)(
                CLIENT, issued.refresh_token
            )
            with pytest.raises(TokenError):
                async_to_sync(provider.exchange_refresh_token)(
                    CLIENT, refresh, ["read"]
                )
    for issued in tokens:
        access = async_to_sync(provider.load_access_token)(issued.access_token)
        assert access is None
        refresh = async_to_sync(provider.load_refresh_token)(
            CLIENT, issued.refresh_token
        )
        assert refresh is None
