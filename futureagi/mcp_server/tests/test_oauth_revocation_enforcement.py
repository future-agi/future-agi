"""End-to-end revocation enforcement across MCP OAuth grants, codes, and tokens.

Exercises the real HTTP/ASGI endpoints (/mcp, /register, /authorize, /token,
/revoke, /mcp/oauth/consent/, /mcp/oauth/approve/, /mcp/oauth/token/, and
/mcp/config/) backed by PostgreSQL models and Django cache.
"""

import asyncio
import base64
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db import connection as db_connection
from django.db.models import QuerySet
from django.utils import timezone
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import TokenError
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server import mcp_app, oauth_provider
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_provider import (
    CODE_PREFIX,
    REFRESH_PREFIX,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    _revoked_access_key,
)
from mcp_server.oauth_revocation import connection_is_usable
from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_oauth_token,
    hash_client_secret,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import sign_in

pytestmark = [pytest.mark.django_db(transaction=True)]

REDIRECT_URI = "https://client.example.com/callback"
PKCE_VERIFIER = "v" * 64
LEGACY_CLIENT_SECRET = "legacy-revocation-secret"


def _pkce_challenge() -> str:
    digest = hashlib.sha256(PKCE_VERIFIER.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _oauth_app(monkeypatch, provider_cls=None):
    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    if provider_cls is not None:
        monkeypatch.setattr(oauth_provider, "FutureAGIOAuthProvider", provider_cls)
    return mcp_app.get_mcp_oauth_app()


def _create_legacy_client(client_id: str | None = None) -> dict[str, str]:
    cid = client_id or f"legacy-{uuid4().hex[:8]}"
    MCPOAuthClient.objects.create(
        client_id=cid,
        name="Legacy Revocation Client",
        client_secret_hash=hash_client_secret(LEGACY_CLIENT_SECRET),
        redirect_uris=[REDIRECT_URI],
    )
    return {"client_id": cid, "client_secret": LEGACY_CLIENT_SECRET}


def _create_workspace_member(organization, email_prefix: str):
    member = User.objects.create_user(
        email=f"{email_prefix}-{uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=email_prefix,
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    member_workspace = Workspace.objects.create(
        name=f"{email_prefix} workspace {uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=member,
    )
    ws_membership = WorkspaceMembership.no_workspace_objects.create(
        workspace=member_workspace,
        user=member,
        role="Workspace Member",
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
        organization_membership=org_membership,
    )
    return member, member_workspace, org_membership, ws_membership


@asynccontextmanager
async def _mcp_bearer_session(monkeypatch, token: str):
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with (
        mcp_app._session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {token}"},
        ) as http_client,
        streamable_http_client(
            "http://localhost/mcp", http_client=http_client
        ) as streams,
    ):
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            yield session


async def _post_mcp_list_tools(token: str) -> httpx.Response:
    prev_app = mcp_app._streamable_app
    prev_manager = mcp_app._session_manager
    mcp_app._streamable_app = None
    mcp_app._session_manager = None
    mcp_app.get_mcp_streamable_app()
    try:
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
                base_url="http://localhost",
            ) as http_client,
        ):
            return await http_client.post(
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {token}",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
    finally:
        mcp_app._streamable_app = prev_app
        mcp_app._session_manager = prev_manager


async def _register_sdk_client(http: httpx.AsyncClient) -> dict:
    response = await http.post(
        "/register",
        json={
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "SDK Revocation Client",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _approve_sdk_code(
    http: httpx.AsyncClient,
    sdk_client: dict,
    dashboard_client: APIClient,
    groups: list[str] | None = None,
) -> str:
    scopes = groups if groups is not None else ["context"]
    auth_resp = await http.get(
        "/authorize",
        params={
            "client_id": sdk_client["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": _pkce_challenge(),
            "code_challenge_method": "S256",
            "scope": " ".join(scopes),
            "state": "sdk-state",
        },
    )
    assert auth_resp.status_code == 302, auth_resp.text
    [request_id] = parse_qs(urlsplit(auth_resp.headers["location"]).query)["request_id"]
    approved = await sync_to_async(dashboard_client.post)(
        "/mcp/oauth/approve/",
        {
            "request_id": request_id,
            "approved": True,
            "selected_groups": scopes,
        },
        format="json",
    )
    assert approved.status_code == 200, approved.content
    redirect_url = approved.json()["result"]["redirect_url"]
    [code] = parse_qs(urlsplit(redirect_url).query)["code"]
    return code


async def _exchange_sdk_code(
    http: httpx.AsyncClient,
    sdk_client: dict,
    code: str,
) -> httpx.Response:
    return await http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": sdk_client["client_id"],
            "client_secret": sdk_client["client_secret"],
            "code_verifier": PKCE_VERIFIER,
        },
    )


async def _refresh_sdk_token(
    http: httpx.AsyncClient,
    sdk_client: dict,
    refresh_token: str,
) -> httpx.Response:
    return await http.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": sdk_client["client_id"],
            "client_secret": sdk_client["client_secret"],
        },
    )


def _approve_legacy_code(
    dashboard_client: APIClient,
    credentials: dict[str, str],
    groups: list[str] | None = None,
) -> str:
    consent = dashboard_client.post(
        "/mcp/oauth/consent/",
        {
            "client_id": credentials["client_id"],
            "redirect_uri": REDIRECT_URI,
            "approved": True,
            "selected_groups": groups if groups is not None else ["context"],
        },
        format="json",
    )
    assert consent.status_code == 200, consent.content
    redirect = urlsplit(consent.data["result"]["redirect_url"])
    [code] = parse_qs(redirect.query)["code"]
    return code


def _exchange_legacy_code(
    credentials: dict[str, str],
    code: str,
    remote_addr: str = "198.51.100.11",
):
    return APIClient().post(
        "/mcp/oauth/token/",
        {
            **credentials,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
        format="json",
        REMOTE_ADDR=remote_addr,
    )


def _refresh_legacy_token(
    credentials: dict[str, str],
    refresh_token: str,
    remote_addr: str = "198.51.100.12",
):
    return APIClient().post(
        "/mcp/oauth/token/",
        {
            **credentials,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        format="json",
        REMOTE_ADDR=remote_addr,
    )


def _apply_grant_revocation(
    revocation: str,
    *,
    member: User,
    member_workspace: Workspace,
    org_membership: OrganizationMembership,
    ws_membership: WorkspaceMembership,
    dashboard_client: APIClient,
) -> None:
    if revocation == "deactivate_user":
        member.is_active = False
        member.save(update_fields=["is_active"])
    elif revocation == "revoke_org_membership":
        org_membership.is_active = False
        org_membership.save(update_fields=["is_active"])
    elif revocation == "revoke_workspace_membership":
        ws_membership.is_active = False
        ws_membership.save(update_fields=["is_active"])
    elif revocation == "deactivate_workspace":
        member_workspace.is_active = False
        member_workspace.save(update_fields=["is_active"])
    elif revocation == "disable_connection":
        resp = dashboard_client.put(
            "/mcp/config/",
            {"is_active": False},
            format="json",
        )
        assert resp.status_code == 200, resp.content
    elif revocation == "delete_connection":
        conn = MCPConnection.no_workspace_objects.get(
            user=member,
            workspace=member_workspace,
            deleted=False,
        )
        conn.delete()
    else:
        raise ValueError(f"Unknown revocation case: {revocation}")


async def test_disabling_connection_ends_sdk_and_legacy_bearer_tokens(
    monkeypatch, user, workspace
):
    """PUT /mcp/config/ with is_active=False invalidates already-issued SDK and
    legacy bearer tokens on /mcp immediately."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        sdk_resp = await _exchange_sdk_code(oauth_http, sdk_client, sdk_code)
        assert sdk_resp.status_code == 200, sdk_resp.text
        sdk_access = sdk_resp.json()["access_token"]

    legacy_code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
    legacy_resp = await sync_to_async(_exchange_legacy_code)(legacy_creds, legacy_code)
    assert legacy_resp.status_code == 200, legacy_resp.data
    legacy_access = legacy_resp.data["access_token"]

    for token in (sdk_access, legacy_access):
        async with _mcp_bearer_session(monkeypatch, token) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
        assert "whoami" in names

    disabled = await sync_to_async(dashboard.put)(
        "/mcp/config/",
        {"is_active": False},
        format="json",
    )
    assert disabled.status_code == 200, disabled.content

    for token in (sdk_access, legacy_access):
        refused = await _post_mcp_list_tools(token)
        assert refused.status_code == 401
        assert refused.json()["error"] == "invalid_token"


@pytest.mark.parametrize("delete_mode", ["soft", "hard"])
async def test_deleting_connection_ends_issued_bearer_tokens_even_after_new_connection(
    monkeypatch, user, workspace, delete_mode
):
    """Soft- or hard-deleting MCPConnection immediately invalidates issued SDK
    and legacy bearer tokens, and creating a new connection does not revive them."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        sdk_resp = await _exchange_sdk_code(oauth_http, sdk_client, sdk_code)
        assert sdk_resp.status_code == 200, sdk_resp.text
        sdk_access = sdk_resp.json()["access_token"]

    legacy_code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
    legacy_resp = await sync_to_async(_exchange_legacy_code)(legacy_creds, legacy_code)
    assert legacy_resp.status_code == 200, legacy_resp.data
    legacy_access = legacy_resp.data["access_token"]

    for token in (sdk_access, legacy_access):
        async with _mcp_bearer_session(monkeypatch, token) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
        assert "whoami" in names

    def delete_connection():
        conn = MCPConnection.no_workspace_objects.get(
            user=user,
            workspace=workspace,
            deleted=False,
        )
        if delete_mode == "soft":
            conn.delete()
        else:
            QuerySet(model=MCPConnection).filter(pk=conn.pk).delete()

    await sync_to_async(delete_connection)()

    for token in (sdk_access, legacy_access):
        refused = await _post_mcp_list_tools(token)
        assert refused.status_code == 401
        assert refused.json()["error"] == "invalid_token"

    # Creating a replacement connection via GET /mcp/config/ must not revive old tokens.
    recreated = await sync_to_async(dashboard.get)("/mcp/config/")
    assert recreated.status_code == 200, recreated.content

    for token in (sdk_access, legacy_access):
        still_refused = await _post_mcp_list_tools(token)
        assert still_refused.status_code == 401
        assert still_refused.json()["error"] == "invalid_token"


async def test_org_api_key_cannot_approve_legacy_or_sdk_oauth_grants(
    monkeypatch, user, workspace
):
    """Regression guard for pre-existing RequiresUserSignIn: organization API
    keys are refused at both /mcp/oauth/consent/ and /mcp/oauth/approve/."""
    legacy_creds = await sync_to_async(_create_legacy_client)()
    key = await sync_to_async(OrgApiKey.objects.create)(
        name="Consent attempt key",
        user=user,
        organization=user.organization,
        workspace=workspace,
        type="mcp",
    )
    key_client = APIClient()
    key_client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
    )

    def post_with_key(path, payload):
        try:
            return key_client.post(path, payload, format="json")
        finally:
            clear_workspace_context()

    legacy_consent = await sync_to_async(post_with_key)(
        "/mcp/oauth/consent/",
        {
            "client_id": legacy_creds["client_id"],
            "redirect_uri": REDIRECT_URI,
            "approved": True,
            "selected_groups": ["context"],
        },
    )
    assert legacy_consent.status_code == 403
    assert not await sync_to_async(
        MCPOAuthCode.objects.filter(client__client_id=legacy_creds["client_id"]).exists
    )()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        auth_resp = await oauth_http.get(
            "/authorize",
            params={
                "client_id": sdk_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "code_challenge": _pkce_challenge(),
                "code_challenge_method": "S256",
                "scope": "context",
                "state": "key-state",
            },
        )
        assert auth_resp.status_code == 302
        [request_id] = parse_qs(urlsplit(auth_resp.headers["location"]).query)[
            "request_id"
        ]

    sdk_approve = await sync_to_async(post_with_key)(
        "/mcp/oauth/approve/",
        {"request_id": request_id, "approved": True, "selected_groups": ["context"]},
    )
    assert sdk_approve.status_code == 403


@pytest.mark.parametrize("revoke_key", ["disable", "expire", "delete", "hard_delete"])
async def test_revoking_linked_org_api_key_ends_bearer_access_and_refresh(
    monkeypatch, user, workspace, revoke_key
):
    """When an MCPConnection is linked to an OrgApiKey, disabling, expiring, or
    soft/hard-deleting that key immediately ends /mcp bearer calls and refresh."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        sdk_resp = await _exchange_sdk_code(oauth_http, sdk_client, sdk_code)
        assert sdk_resp.status_code == 200, sdk_resp.text
        tokens = sdk_resp.json()

        def link_key():
            key = OrgApiKey.objects.create(
                name="Linked MCP key",
                user=user,
                organization=user.organization,
                workspace=workspace,
                type="mcp",
            )
            conn = MCPConnection.no_workspace_objects.get(
                user=user, workspace=workspace, deleted=False
            )
            conn.api_key = key
            conn.save(update_fields=["api_key"])
            return key

        key = await sync_to_async(link_key)()

        async with _mcp_bearer_session(monkeypatch, tokens["access_token"]) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
        assert "whoami" in names

        def revoke_linked_key():
            if revoke_key == "disable":
                key.enabled = False
                key.save(update_fields=["enabled"])
            elif revoke_key == "expire":
                key.expires_at = timezone.now() - timedelta(minutes=5)
                key.save(update_fields=["expires_at"])
            elif revoke_key == "delete":
                key.delete()
            else:
                QuerySet(model=OrgApiKey).filter(pk=key.pk).delete()

        await sync_to_async(revoke_linked_key)()

        refused_mcp = await _post_mcp_list_tools(tokens["access_token"])
        assert refused_mcp.status_code == 401
        assert refused_mcp.json()["error"] == "invalid_token"

        refused_refresh = await _refresh_sdk_token(
            oauth_http, sdk_client, tokens["refresh_token"]
        )
        assert refused_refresh.status_code == 400
        assert refused_refresh.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("action", ["disable", "soft_delete", "hard_delete"])
async def test_sdk_refresh_rejected_after_connection_disabled_or_deleted(
    monkeypatch, user, workspace, action
):
    """SDK POST /token refresh refuses renewal once the workspace MCPConnection
    is disabled via /mcp/config/ or deleted."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        issued = await _exchange_sdk_code(oauth_http, sdk_client, code)
        assert issued.status_code == 200, issued.text

        # Positive control: rotation succeeds while the connection is active.
        rotated = await _refresh_sdk_token(
            oauth_http, sdk_client, issued.json()["refresh_token"]
        )
        assert rotated.status_code == 200, rotated.text
        current_refresh = rotated.json()["refresh_token"]

        def mutate_connection():
            if action == "disable":
                resp = dashboard.put(
                    "/mcp/config/",
                    {"is_active": False},
                    format="json",
                )
                assert resp.status_code == 200, resp.content
            else:
                conn = MCPConnection.no_workspace_objects.get(
                    user=user, workspace=workspace, deleted=False
                )
                if action == "soft_delete":
                    conn.delete()
                else:
                    QuerySet(model=MCPConnection).filter(pk=conn.pk).delete()

        await sync_to_async(mutate_connection)()

        refused = await _refresh_sdk_token(oauth_http, sdk_client, current_refresh)
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_grant"
        assert "access_token" not in refused.json()


@pytest.mark.parametrize(
    "revocation",
    [
        "deactivate_user",
        "revoke_org_membership",
        "revoke_workspace_membership",
        "deactivate_workspace",
        "disable_connection",
        "delete_connection",
    ],
)
async def test_outstanding_sdk_code_rejected_after_revocation(
    monkeypatch, organization, revocation
):
    """An approved SDK authorization code cannot mint tokens after user, org,
    workspace, or MCPConnection revocation."""
    member, member_ws, org_mem, ws_mem = await sync_to_async(_create_workspace_member)(
        organization, f"sdk-code-{revocation}"
    )
    dashboard = await sync_to_async(sign_in)(member, workspace=member_ws)
    # Create an active connection before approval so disable/delete target it.
    cfg = await sync_to_async(dashboard.get)("/mcp/config/")
    assert cfg.status_code == 200, cfg.content

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)

        await sync_to_async(_apply_grant_revocation)(
            revocation,
            member=member,
            member_workspace=member_ws,
            org_membership=org_mem,
            ws_membership=ws_mem,
            dashboard_client=dashboard,
        )

        refused = await _exchange_sdk_code(oauth_http, sdk_client, code)
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_grant"
        assert "access_token" not in refused.json()
        assert cache.get(f"{CODE_PREFIX}{code}") is None


@pytest.mark.parametrize(
    "revocation",
    [
        "deactivate_user",
        "revoke_org_membership",
        "revoke_workspace_membership",
        "deactivate_workspace",
        "disable_connection",
        "delete_connection",
    ],
)
def test_outstanding_legacy_code_rejected_after_revocation(organization, revocation):
    """An approved legacy authorization code cannot mint tokens after user, org,
    workspace, or MCPConnection revocation."""
    member, member_ws, org_mem, ws_mem = _create_workspace_member(
        organization, f"legacy-code-{revocation}"
    )
    dashboard = sign_in(member, workspace=member_ws)
    cfg = dashboard.get("/mcp/config/")
    assert cfg.status_code == 200, cfg.content

    legacy_creds = _create_legacy_client()
    code = _approve_legacy_code(dashboard, legacy_creds)

    _apply_grant_revocation(
        revocation,
        member=member,
        member_workspace=member_ws,
        org_membership=org_mem,
        ws_membership=ws_mem,
        dashboard_client=dashboard,
    )

    refused = _exchange_legacy_code(legacy_creds, code)
    assert refused.status_code == 400
    assert refused.data["error"] == "invalid_grant"
    assert "access_token" not in refused.data
    assert MCPOAuthCode.objects.get(code=code).used is True


async def test_removing_workspace_membership_only_ends_tool_discovery_and_renewal(
    monkeypatch, user, workspace
):
    """Revoking only a member's WorkspaceMembership (while keeping their
    OrganizationMembership and user active) stops /mcp tool discovery, SDK
    refresh, and legacy refresh immediately."""
    member, member_ws, org_mem, ws_mem = await sync_to_async(_create_workspace_member)(
        user.organization, "ws-only-revoked"
    )
    dashboard = await sync_to_async(sign_in)(member, workspace=member_ws)
    legacy_creds = await sync_to_async(_create_legacy_client)()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        sdk_resp = await _exchange_sdk_code(oauth_http, sdk_client, sdk_code)
        assert sdk_resp.status_code == 200, sdk_resp.text
        sdk_tokens = sdk_resp.json()

        legacy_code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
        legacy_resp = await sync_to_async(_exchange_legacy_code)(
            legacy_creds, legacy_code
        )
        assert legacy_resp.status_code == 200, legacy_resp.data
        legacy_tokens = legacy_resp.data

        for token in (sdk_tokens["access_token"], legacy_tokens["access_token"]):
            async with _mcp_bearer_session(monkeypatch, token) as session:
                names = {tool.name for tool in (await session.list_tools()).tools}
            assert "whoami" in names

        # Revoke ONLY workspace access; keep org membership and user active.
        def revoke_workspace_only():
            ws_mem.is_active = False
            ws_mem.save(update_fields=["is_active"])
            assert org_mem.is_active is True
            assert member.is_active is True

        await sync_to_async(revoke_workspace_only)()

        for token in (sdk_tokens["access_token"], legacy_tokens["access_token"]):
            refused_mcp = await _post_mcp_list_tools(token)
            assert refused_mcp.status_code == 401
            assert refused_mcp.json()["error"] == "invalid_token"

        refused_sdk_refresh = await _refresh_sdk_token(
            oauth_http, sdk_client, sdk_tokens["refresh_token"]
        )
        assert refused_sdk_refresh.status_code == 400
        assert refused_sdk_refresh.json()["error"] == "invalid_grant"

    refused_legacy_refresh = await sync_to_async(_refresh_legacy_token)(
        legacy_creds, legacy_tokens["refresh_token"]
    )
    assert refused_legacy_refresh.status_code == 400
    assert refused_legacy_refresh.data["error"] == "invalid_grant"


async def test_concurrent_sdk_refresh_rotations_yield_at_most_one_token_pair(
    monkeypatch, user, workspace
):
    """Two simultaneous POST /token refresh requests for the same SDK refresh
    token must allow at most one rotation to succeed."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    both_loaded = asyncio.Barrier(2)

    class BothLoadRefreshFirstProvider(FutureAGIOAuthProvider):
        async def load_refresh_token(self, client, refresh_token):
            loaded = await super().load_refresh_token(client, refresh_token)
            await asyncio.wait_for(both_loaded.wait(), timeout=10)
            return loaded

    app = _oauth_app(monkeypatch, BothLoadRefreshFirstProvider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        issued = await _exchange_sdk_code(oauth_http, sdk_client, code)
        assert issued.status_code == 200, issued.text
        refresh_token = issued.json()["refresh_token"]

        responses = await asyncio.gather(
            _refresh_sdk_token(oauth_http, sdk_client, refresh_token),
            _refresh_sdk_token(oauth_http, sdk_client, refresh_token),
        )

    statuses = sorted(resp.status_code for resp in responses)
    assert statuses == [200, 400], [resp.text for resp in responses]
    loser = next(resp for resp in responses if resp.status_code == 400)
    assert loser.json()["error"] == "invalid_grant"
    assert "access_token" not in loser.json()
    assert "refresh_token" not in loser.json()


async def test_sdk_refresh_fails_when_refresh_token_revoked_in_flight(
    monkeypatch, user, workspace
):
    """If a refresh token is revoked after load_refresh_token and before
    exchange_refresh_token consumes it, rotation refuses with invalid_grant."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        issued = await _exchange_sdk_code(oauth_http, sdk_client, code)
        assert issued.status_code == 200, issued.text
        refresh_token = issued.json()["refresh_token"]

        provider = FutureAGIOAuthProvider()
        client_obj = await provider.get_client(sdk_client["client_id"])
        assert client_obj is not None
        loaded = await provider.load_refresh_token(client_obj, refresh_token)
        assert loaded is not None

        revoked = await oauth_http.post(
            "/revoke",
            data={
                "token": refresh_token,
                "client_id": sdk_client["client_id"],
                "client_secret": sdk_client["client_secret"],
            },
        )
        assert revoked.status_code == 200, revoked.text

        with pytest.raises(TokenError) as refused:
            await provider.exchange_refresh_token(client_obj, loaded, ["context"])
        assert refused.value.error == "invalid_grant"


@pytest.mark.parametrize("revoke_action", ["disable_via_config", "soft_delete"])
def test_in_flight_legacy_refresh_aborts_when_revocation_commits(
    user, workspace, revoke_action
):
    """A legacy refresh already past its initial connection read must fail with
    invalid_grant and leave stored tokens unchanged if revocation commits before
    the refresh persists."""
    dashboard = sign_in(user, workspace=workspace)
    legacy_creds = _create_legacy_client()
    code = _approve_legacy_code(dashboard, legacy_creds)
    issued = _exchange_legacy_code(legacy_creds, code, remote_addr="198.51.100.30")
    assert issued.status_code == 200, issued.data
    refresh_token = issued.data["refresh_token"]

    reached_mint = threading.Event()
    revocation_committed = threading.Event()

    def pause_before_commit(*args, **kwargs):
        reached_mint.set()
        assert revocation_committed.wait(timeout=10), "revocation thread did not commit"
        return generate_oauth_token(*args, **kwargs)

    def run_refresh():
        try:
            return _refresh_legacy_token(
                legacy_creds, refresh_token, remote_addr="198.51.100.31"
            )
        finally:
            db_connection.close()

    def run_revoke():
        try:
            assert reached_mint.wait(timeout=10), "refresh thread did not reach mint"
            if revoke_action == "disable_via_config":
                resp = sign_in(user, workspace=workspace).put(
                    "/mcp/config/",
                    {"is_active": False},
                    format="json",
                )
                assert resp.status_code == 200, resp.content
            else:
                conn = MCPConnection.no_workspace_objects.get(
                    user=user, workspace=workspace, deleted=False
                )
                conn.delete()
        finally:
            revocation_committed.set()
            db_connection.close()

    with (
        patch(
            "mcp_server.views.oauth.generate_oauth_token",
            side_effect=pause_before_commit,
        ),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        refresh_future = pool.submit(run_refresh)
        revoke_future = pool.submit(run_revoke)
        refresh_response = refresh_future.result(timeout=15)
        revoke_future.result(timeout=15)

    assert refresh_response.status_code == 400, refresh_response.data
    assert refresh_response.data["error"] == "invalid_grant"
    assert "access_token" not in refresh_response.data

    persisted = QuerySet(model=MCPConnection).get(user=user, workspace=workspace)
    assert persisted.oauth_token_encrypted is None
    assert persisted.oauth_token_expires_at is None
    assert persisted.oauth_refresh_token_encrypted is None
    if revoke_action == "disable_via_config":
        assert persisted.is_active is False
    else:
        assert persisted.deleted is True


@pytest.mark.parametrize("revoke_via", ["access", "refresh"])
@pytest.mark.parametrize("cache_loss", ["evict_marker", "flush_all"])
async def test_losing_revocation_marker_or_cache_flush_keeps_revoked_bearer_dead(
    monkeypatch, user, workspace, revoke_via, cache_loss
):
    """Evicting REVOKED_ACCESS_PREFIX or flushing the entire cache must never
    resurrect an unexpired revoked SDK bearer token."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        issued = await _exchange_sdk_code(oauth_http, sdk_client, code)
        assert issued.status_code == 200, issued.text
        access_token = issued.json()["access_token"]
        refresh_token = issued.json()["refresh_token"]

        # Positive control: token authenticates and lists tools before revocation.
        async with _mcp_bearer_session(monkeypatch, access_token) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
        assert "whoami" in names

        revoked = await oauth_http.post(
            "/revoke",
            data={
                "token": access_token if revoke_via == "access" else refresh_token,
                "client_id": sdk_client["client_id"],
                "client_secret": sdk_client["client_secret"],
            },
        )
        assert revoked.status_code == 200, revoked.text

    # Simulate losing the revocation marker or the whole cache while token is unexpired.
    if cache_loss == "evict_marker":
        cache.delete(_revoked_access_key(access_token))
    else:
        cache.clear()

    assert decrypt_oauth_token(access_token) is not None

    provider = FutureAGIOAuthProvider()
    assert await provider.load_access_token(access_token) is None

    for candidate in (access_token, f"{access_token}!"):
        refused = await _post_mcp_list_tools(candidate)
        assert refused.status_code == 401
        assert refused.json()["error"] == "invalid_token"


async def test_disabling_and_reenabling_connection_ends_earlier_sdk_and_legacy_grants(
    monkeypatch, user, workspace
):
    """Turning an MCPConnection off and back on ends earlier SDK and legacy
    access and refresh grants; only grants issued after re-enabling work."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        sdk_resp = await _exchange_sdk_code(oauth_http, sdk_client, sdk_code)
        assert sdk_resp.status_code == 200, sdk_resp.text
        sdk_tokens = sdk_resp.json()

        legacy_code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
        legacy_resp = await sync_to_async(_exchange_legacy_code)(
            legacy_creds, legacy_code, remote_addr="198.51.100.40"
        )
        assert legacy_resp.status_code == 200, legacy_resp.data
        legacy_tokens = legacy_resp.data

        for token in (sdk_tokens["access_token"], legacy_tokens["access_token"]):
            async with _mcp_bearer_session(monkeypatch, token) as session:
                names = {tool.name for tool in (await session.list_tools()).tools}
            assert "whoami" in names

        disabled = await sync_to_async(dashboard.put)(
            "/mcp/config/", {"is_active": False}, format="json"
        )
        assert disabled.status_code == 200, disabled.content
        reenabled = await sync_to_async(dashboard.put)(
            "/mcp/config/", {"is_active": True}, format="json"
        )
        assert reenabled.status_code == 200, reenabled.content

        refused_sdk_refresh = await _refresh_sdk_token(
            oauth_http, sdk_client, sdk_tokens["refresh_token"]
        )
        assert refused_sdk_refresh.status_code == 400
        assert refused_sdk_refresh.json()["error"] == "invalid_grant"
        assert "access_token" not in refused_sdk_refresh.json()

        refused_legacy_refresh = await sync_to_async(_refresh_legacy_token)(
            legacy_creds, legacy_tokens["refresh_token"], remote_addr="198.51.100.41"
        )
        assert refused_legacy_refresh.status_code == 400
        assert refused_legacy_refresh.data["error"] == "invalid_grant"
        assert "access_token" not in refused_legacy_refresh.data

        for token in (sdk_tokens["access_token"], legacy_tokens["access_token"]):
            refused_mcp = await _post_mcp_list_tools(token)
            assert refused_mcp.status_code == 401
            assert refused_mcp.json()["error"] == "invalid_token"

        # A fresh authorization after re-enabling issues working grants.
        fresh_sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        fresh_sdk_resp = await _exchange_sdk_code(
            oauth_http, sdk_client, fresh_sdk_code
        )
        assert fresh_sdk_resp.status_code == 200, fresh_sdk_resp.text
        fresh_sdk = fresh_sdk_resp.json()
        rotated_sdk = await _refresh_sdk_token(
            oauth_http, sdk_client, fresh_sdk["refresh_token"]
        )
        assert rotated_sdk.status_code == 200, rotated_sdk.text

    fresh_legacy_code = await sync_to_async(_approve_legacy_code)(
        dashboard, legacy_creds
    )
    fresh_legacy_resp = await sync_to_async(_exchange_legacy_code)(
        legacy_creds, fresh_legacy_code, remote_addr="198.51.100.42"
    )
    assert fresh_legacy_resp.status_code == 200, fresh_legacy_resp.data
    fresh_legacy_refresh = await sync_to_async(_refresh_legacy_token)(
        legacy_creds,
        fresh_legacy_resp.data["refresh_token"],
        remote_addr="198.51.100.43",
    )
    assert fresh_legacy_refresh.status_code == 200, fresh_legacy_refresh.data


async def test_pre_deploy_unbound_sdk_refresh_token_rejected_after_recreate(
    monkeypatch, user, workspace
):
    """A pre-deploy SDK refresh token with connection_id=None gets invalid_grant
    even after the connection is deleted and recreated via GET /mcp/config/."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    initial = await sync_to_async(dashboard.get)("/mcp/config/")
    assert initial.status_code == 200, initial.content

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        unbound_token = f"pre-deploy-refresh-{uuid4().hex}"
        record = FutureAGIRefreshToken(
            token=unbound_token,
            client_id=sdk_client["client_id"],
            scopes=["context"],
            user_id=str(user.id),
            organization_id=str(user.organization_id),
            workspace_id=str(workspace.id),
            connection_id=None,
            connection_generation=None,
        )
        cache.set(
            f"{REFRESH_PREFIX}{unbound_token}",
            record.model_dump(mode="json"),
            600,
        )

        def delete_connection():
            conn = MCPConnection.no_workspace_objects.get(
                user=user, workspace=workspace, deleted=False
            )
            conn.delete()

        await sync_to_async(delete_connection)()
        recreated = await sync_to_async(dashboard.get)("/mcp/config/")
        assert recreated.status_code == 200, recreated.content

        refused = await _refresh_sdk_token(oauth_http, sdk_client, unbound_token)
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_grant"
        assert "access_token" not in refused.json()


async def test_hard_deleting_api_key_linked_before_grant_ends_sdk_and_legacy_grants(
    monkeypatch, user, workspace
):
    """Hard-deleting an OrgApiKey that was linked to an MCPConnection when grants
    were issued (triggering ON DELETE SET NULL) invalidates both SDK and legacy
    bearer access and token refresh."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()
    cfg = await sync_to_async(dashboard.get)("/mcp/config/")
    assert cfg.status_code == 200, cfg.content

    def attach_key():
        key = OrgApiKey.objects.create(
            name="Pre-grant linked MCP key",
            user=user,
            organization=user.organization,
            workspace=workspace,
            type="mcp",
        )
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        conn.api_key = key
        conn.save(update_fields=["api_key"])
        return key

    key = await sync_to_async(attach_key)()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        sdk_code = await _approve_sdk_code(oauth_http, sdk_client, dashboard)
        sdk_resp = await _exchange_sdk_code(oauth_http, sdk_client, sdk_code)
        assert sdk_resp.status_code == 200, sdk_resp.text
        sdk_tokens = sdk_resp.json()

        legacy_code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
        legacy_resp = await sync_to_async(_exchange_legacy_code)(
            legacy_creds, legacy_code, remote_addr="198.51.100.50"
        )
        assert legacy_resp.status_code == 200, legacy_resp.data
        legacy_tokens = legacy_resp.data

        for token in (sdk_tokens["access_token"], legacy_tokens["access_token"]):
            async with _mcp_bearer_session(monkeypatch, token) as session:
                names = {tool.name for tool in (await session.list_tools()).tools}
            assert "whoami" in names

        def hard_delete_key():
            QuerySet(model=OrgApiKey).filter(pk=key.pk).delete()
            conn = MCPConnection.no_workspace_objects.get(
                user=user, workspace=workspace, deleted=False
            )
            assert conn.api_key_id is None

        await sync_to_async(hard_delete_key)()

        for token in (sdk_tokens["access_token"], legacy_tokens["access_token"]):
            refused_mcp = await _post_mcp_list_tools(token)
            assert refused_mcp.status_code == 401
            assert refused_mcp.json()["error"] == "invalid_token"

        refused_sdk = await _refresh_sdk_token(
            oauth_http, sdk_client, sdk_tokens["refresh_token"]
        )
        assert refused_sdk.status_code == 400
        assert refused_sdk.json()["error"] == "invalid_grant"

    refused_legacy = await sync_to_async(_refresh_legacy_token)(
        legacy_creds, legacy_tokens["refresh_token"], remote_addr="198.51.100.51"
    )
    assert refused_legacy.status_code == 400
    assert refused_legacy.data["error"] == "invalid_grant"


async def test_non_ascii_token_comparison_returns_401_not_500(
    monkeypatch, user, workspace
):
    """Non-ASCII database token values compare as UTF-8 bytes and yield 401
    instead of raising TypeError from hmac.compare_digest."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()
    code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
    issued = await sync_to_async(_exchange_legacy_code)(
        legacy_creds, code, remote_addr="198.51.100.60"
    )
    assert issued.status_code == 200, issued.data
    access_token = issued.data["access_token"]

    def store_non_ascii_token():
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        conn.oauth_token_encrypted = "revoked-token-\u00e9"
        conn.save(update_fields=["oauth_token_encrypted"])
        return conn.pk

    conn_id = await sync_to_async(store_non_ascii_token)()

    refused = await _post_mcp_list_tools(access_token)
    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"

    usable = await sync_to_async(connection_is_usable)(
        user,
        user.organization,
        workspace,
        connection_id=conn_id,
        require_row=True,
        expected_db_token="candidate-\u00e9",
    )
    assert usable is False


async def test_legacy_refresh_rejected_when_connection_has_no_workspace(
    monkeypatch, user, workspace
):
    """A legacy MCPConnection whose workspace is None is refused by both /mcp
    and POST /mcp/oauth/token/ refresh instead of minting an unusable token."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()
    code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
    issued = await sync_to_async(_exchange_legacy_code)(
        legacy_creds, code, remote_addr="198.51.100.70"
    )
    assert issued.status_code == 200, issued.data
    access_token = issued.data["access_token"]
    refresh_token = issued.data["refresh_token"]

    def clear_workspace():
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        conn.workspace = None
        conn.save(update_fields=["workspace"])

    await sync_to_async(clear_workspace)()

    refused_mcp = await _post_mcp_list_tools(access_token)
    assert refused_mcp.status_code == 401
    assert refused_mcp.json()["error"] == "invalid_token"

    refused_refresh = await sync_to_async(_refresh_legacy_token)(
        legacy_creds, refresh_token, remote_addr="198.51.100.71"
    )
    assert refused_refresh.status_code == 400
    assert refused_refresh.data["error"] == "invalid_grant"
    assert "access_token" not in refused_refresh.data


async def test_approve_and_consent_reject_disabled_connection(
    monkeypatch, user, workspace
):
    """Both /mcp/oauth/approve/ (SDK) and /mcp/oauth/consent/ (legacy) turn away
    approval when the workspace MCPConnection is disabled."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()
    cfg = await sync_to_async(dashboard.get)("/mcp/config/")
    assert cfg.status_code == 200, cfg.content
    disabled = await sync_to_async(dashboard.put)(
        "/mcp/config/", {"is_active": False}, format="json"
    )
    assert disabled.status_code == 200, disabled.content

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    ) as oauth_http:
        sdk_client = await _register_sdk_client(oauth_http)
        auth_resp = await oauth_http.get(
            "/authorize",
            params={
                "client_id": sdk_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "code_challenge": _pkce_challenge(),
                "code_challenge_method": "S256",
                "scope": "context",
                "state": "disabled-state",
            },
        )
        assert auth_resp.status_code == 302
        [request_id] = parse_qs(urlsplit(auth_resp.headers["location"]).query)[
            "request_id"
        ]

    sdk_approve = await sync_to_async(dashboard.post)(
        "/mcp/oauth/approve/",
        {"request_id": request_id, "approved": True, "selected_groups": ["context"]},
        format="json",
    )
    assert sdk_approve.status_code == 403
    assert "redirect_url" not in sdk_approve.json()

    legacy_consent = await sync_to_async(dashboard.post)(
        "/mcp/oauth/consent/",
        {
            "client_id": legacy_creds["client_id"],
            "redirect_uri": REDIRECT_URI,
            "approved": True,
            "selected_groups": ["context"],
        },
        format="json",
    )
    assert legacy_consent.status_code == 403
    assert not await sync_to_async(
        MCPOAuthCode.objects.filter(client__client_id=legacy_creds["client_id"]).exists
    )()


async def test_legacy_refresh_succeeds_and_supersedes_previous_bearer_token(
    monkeypatch, user, workspace
):
    """Legacy POST /mcp/oauth/token/ refresh succeeds while active, issues a
    working bearer token for /mcp, and supersedes the previous legacy token."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    legacy_creds = await sync_to_async(_create_legacy_client)()
    code = await sync_to_async(_approve_legacy_code)(dashboard, legacy_creds)
    issued = await sync_to_async(_exchange_legacy_code)(
        legacy_creds, code, remote_addr="198.51.100.80"
    )
    assert issued.status_code == 200, issued.data
    original_access = issued.data["access_token"]
    refresh_token = issued.data["refresh_token"]

    async with _mcp_bearer_session(monkeypatch, original_access) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
    assert "whoami" in names

    refreshed = await sync_to_async(_refresh_legacy_token)(
        legacy_creds, refresh_token, remote_addr="198.51.100.81"
    )
    assert refreshed.status_code == 200, refreshed.data
    new_access = refreshed.data["access_token"]
    assert new_access != original_access
    assert refreshed.data["token_type"] == "Bearer"
    assert refreshed.data["scope"] == "context"

    async with _mcp_bearer_session(monkeypatch, new_access) as session:
        refreshed_names = {tool.name for tool in (await session.list_tools()).tools}
    assert "whoami" in refreshed_names

    superseded = await _post_mcp_list_tools(original_access)
    assert superseded.status_code == 401
    assert superseded.json()["error"] == "invalid_token"


async def test_disabling_and_reenabling_connection_clears_stored_legacy_access_token(
    monkeypatch, user, workspace
):
    """Disabling an MCPConnection clears its stored access token and expiry so
    re-enabling never lets a db-backed token without generation claims work again."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    cfg = await sync_to_async(dashboard.get)("/mcp/config/")
    assert cfg.status_code == 200, cfg.content

    stored_access, expires_at = generate_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=str(workspace.id),
        client_id="legacy-client",
        scope="context",
        session_hash=user.get_session_auth_hash(),
        db_backed=True,
    )

    def seed_stored_tokens():
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        conn.oauth_token_encrypted = stored_access
        conn.oauth_token_expires_at = expires_at
        conn.oauth_refresh_token_encrypted = "stored-refresh-token"
        conn.save(
            update_fields=[
                "oauth_token_encrypted",
                "oauth_token_expires_at",
                "oauth_refresh_token_encrypted",
            ]
        )

    await sync_to_async(seed_stored_tokens)()

    async with _mcp_bearer_session(monkeypatch, stored_access) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
    assert "whoami" in names

    disabled = await sync_to_async(dashboard.put)(
        "/mcp/config/", {"is_active": False}, format="json"
    )
    assert disabled.status_code == 200, disabled.content

    def assert_tokens_cleared():
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        assert conn.oauth_token_encrypted is None
        assert conn.oauth_token_expires_at is None
        assert conn.oauth_refresh_token_encrypted is None

    await sync_to_async(assert_tokens_cleared)()

    reenabled = await sync_to_async(dashboard.put)(
        "/mcp/config/", {"is_active": True}, format="json"
    )
    assert reenabled.status_code == 200, reenabled.content

    refused = await _post_mcp_list_tools(stored_access)
    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"


async def test_hard_deleting_linked_api_key_clears_stored_legacy_access_token(
    monkeypatch, user, workspace
):
    """Hard-deleting an OrgApiKey linked to an MCPConnection clears its stored
    access token and expiry so db-backed tokens without generation claims fail."""
    dashboard = await sync_to_async(sign_in)(user, workspace=workspace)
    cfg = await sync_to_async(dashboard.get)("/mcp/config/")
    assert cfg.status_code == 200, cfg.content

    stored_access, expires_at = generate_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=str(workspace.id),
        client_id="legacy-client",
        scope="context",
        session_hash=user.get_session_auth_hash(),
        db_backed=True,
    )

    def link_key_and_seed_tokens():
        key = OrgApiKey.objects.create(
            name="Hard-delete stored-token key",
            user=user,
            organization=user.organization,
            workspace=workspace,
            type="mcp",
        )
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        conn.api_key = key
        conn.oauth_token_encrypted = stored_access
        conn.oauth_token_expires_at = expires_at
        conn.oauth_refresh_token_encrypted = "stored-refresh-token"
        conn.save(
            update_fields=[
                "api_key",
                "oauth_token_encrypted",
                "oauth_token_expires_at",
                "oauth_refresh_token_encrypted",
            ]
        )
        return key

    key = await sync_to_async(link_key_and_seed_tokens)()

    async with _mcp_bearer_session(monkeypatch, stored_access) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
    assert "whoami" in names

    def hard_delete_key_and_assert_cleared():
        QuerySet(model=OrgApiKey).filter(pk=key.pk).delete()
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        assert conn.api_key_id is None
        assert conn.oauth_token_encrypted is None
        assert conn.oauth_token_expires_at is None
        assert conn.oauth_refresh_token_encrypted is None

    await sync_to_async(hard_delete_key_and_assert_cleared)()

    refused = await _post_mcp_list_tools(stored_access)
    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"


async def test_no_workspace_code_does_not_bind_to_other_org_no_workspace_connection(
    user, workspace
):
    """An authorization code issued without a workspace for org A cannot bind to
    a workspace-less MCPConnection row belonging to org B."""
    import time

    from mcp.shared.auth import OAuthClientInformationFull

    from accounts.models.organization import Organization
    from mcp_server.oauth_provider import FutureAGIAuthorizationCode

    def seed_orgs_and_foreign_connection():
        org_a = user.organization
        # Deactivate org A's workspaces so no workspace resolves in org A.
        Workspace.no_workspace_objects.filter(organization=org_a).update(
            is_active=False
        )
        org_b = Organization.objects.create(
            name=f"Org B {uuid4().hex[:8]}",
        )
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=org_b,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
        )
        foreign_conn = MCPConnection.no_workspace_objects.create(
            user=user,
            organization=org_b,
            workspace=None,
            is_active=True,
        )
        return org_a, org_b, foreign_conn

    org_a, org_b, foreign_conn = await sync_to_async(seed_orgs_and_foreign_connection)()
    provider = FutureAGIOAuthProvider()
    client_id = f"client-{uuid4().hex[:8]}"
    client = OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[REDIRECT_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )
    await provider.register_client(client)
    code_str = f"code-{uuid4().hex}"
    now = time.time()
    auth_code = FutureAGIAuthorizationCode(
        code=code_str,
        scopes=["context"],
        expires_at=now + 300,
        client_id=client_id,
        code_challenge=_pkce_challenge(),
        redirect_uri=REDIRECT_URI,
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(org_a.id),
        workspace_id=None,
        issued_at=now,
    )
    await sync_to_async(cache.set)(
        f"{CODE_PREFIX}{code_str}", {"ok": True}, timeout=300
    )

    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_authorization_code(client, auth_code)

    assert exc_info.value.error == "invalid_grant"
    assert await sync_to_async(cache.get)(f"{CODE_PREFIX}{code_str}") is None
    assert await sync_to_async(
        lambda: MCPConnection.no_workspace_objects.filter(
            pk=foreign_conn.pk, organization=org_b, workspace__isnull=True
        ).exists()
    )()
