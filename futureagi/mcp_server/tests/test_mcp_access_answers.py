"""The HTTP answer /mcp gives once a credential's access is taken away.

A stub stands in for the MCP app, so a request that passes authentication is
answered 200 and only the authentication answer is observed. All users,
workspaces, keys and tokens are synthetic.
"""

import time
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from mcp.shared.auth import OAuthClientInformationFull

from accounts.models.user import OrgApiKey
from mcp_server import mcp_app
from mcp_server.models.connection import MCPConnection
from mcp_server.oauth_provider import (
    CODE_PREFIX,
    CODE_TTL,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
)
from mcp_server.tests._oauth_fixtures import (
    consented_connection_id,
    live_oauth_token,
    remove_from_workspace,
    workspace_member,
)

# The middleware does its database work in worker threads.
pytestmark = pytest.mark.django_db(transaction=True)

CLIENT = OAuthClientInformationFull(
    client_id="access-answers-client",
    redirect_uris=["https://client.example.com/callback"],
)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


async def _reached_mcp(scope, receive, send):
    from starlette.responses import JSONResponse

    await JSONResponse({"reached": "mcp"})(scope, receive, send)


@pytest.fixture(autouse=True)
def _stub_mcp_app(monkeypatch):
    monkeypatch.setattr(mcp_app, "get_mcp_streamable_app", lambda: _reached_mcp)


async def _post_mcp(headers):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
    ) as http_client:
        return await http_client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _turn_off_mcp_access(user, workspace):
    # As the settings toggle does: the user's connection to the workspace off.
    MCPConnection.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        deleted=False,
        defaults={"organization": user.organization, "is_active": False},
    )


async def _issue_access_token(user, workspace):
    """Exchange an approved code, the same provider call the /token route
    makes, so the token is recorded as the provider records it."""
    code = FutureAGIAuthorizationCode(
        code=f"access-answers-{uuid4().hex}",
        scopes=["context"],
        expires_at=time.time() + CODE_TTL,
        client_id=CLIENT.client_id,
        code_challenge="challenge-value",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        connection_id=await sync_to_async(consented_connection_id)(
            user.id, user.organization_id, workspace.id
        ),
    )
    await sync_to_async(cache.set)(
        f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), CODE_TTL
    )
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    issued = await provider.exchange_authorization_code(CLIENT, code)
    return issued.access_token


async def test_turned_off_connection_answers_the_bearer_401(user, workspace):
    token, _ = await sync_to_async(live_oauth_token)(
        user.id, user.organization_id, workspace.id, "test-client", "context"
    )
    assert (await _post_mcp(_bearer(token))).status_code == 200

    await sync_to_async(_turn_off_mcp_access)(user, workspace)
    refused = await _post_mcp(_bearer(token))

    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]


async def test_turned_off_connection_answers_the_api_key_401(user, workspace):
    credentials = await sync_to_async(OrgApiKey.objects.create)(
        name="MCP key, connection turned off",
        api_key=f"mcp-off-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization=user.organization,
        workspace=workspace,
        user=user,
        type="mcp",
    )
    headers = {"X-Api-Key": credentials.api_key, "X-Secret-Key": credentials.secret_key}
    assert (await _post_mcp(headers)).status_code == 200

    await sync_to_async(_turn_off_mcp_access)(user, workspace)
    refused = await _post_mcp(headers)

    assert refused.status_code == 401
    assert refused.json()["error_description"] == "Invalid credentials"
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]


async def test_removed_workspace_member_bearer_answers_403(user, workspace):
    member, own_workspace, ws_membership = await sync_to_async(workspace_member)(
        user.organization
    )
    token, _ = await sync_to_async(live_oauth_token)(
        member.id, member.organization_id, own_workspace.id, "test-client", "context"
    )
    assert (await _post_mcp(_bearer(token))).status_code == 200

    await sync_to_async(remove_from_workspace)(ws_membership)
    refused = await _post_mcp(_bearer(token))

    # The same answer the API-key path gives for a workspace it may not use.
    assert refused.status_code == 403
    assert refused.json() == {
        "error": "access_denied",
        "error_description": "Access denied to this workspace",
    }


async def test_provider_bearer_answers_401_after_cache_loss(user, workspace):
    token = await _issue_access_token(user, workspace)
    assert (await _post_mcp(_bearer(token))).status_code == 200

    await sync_to_async(cache.clear)()
    refused = await _post_mcp(_bearer(token))

    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]


def _deactivate_org_membership(user):
    from accounts.models.organization_membership import OrganizationMembership

    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=user.organization
    ).update(is_active=False)


async def test_removed_organization_member_bearer_answers_401(user, workspace):
    token = await _issue_access_token(user, workspace)
    assert (await _post_mcp(_bearer(token))).status_code == 200

    await sync_to_async(_deactivate_org_membership)(user)
    refused = await _post_mcp(_bearer(token))

    # Refused by the transport, before any tool is listed or called.
    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]


def _move_default_workspace(user, workspace):
    from accounts.models.workspace import Workspace

    new_default = Workspace.objects.create(
        name="New default workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_default=False)
    Workspace.no_workspace_objects.filter(pk=new_default.pk).update(is_default=True)


async def test_bearer_bound_to_the_former_default_workspace_answers_401(
    user, workspace
):
    from mcp_server.models.session import MCPSession
    from mcp_server.models.usage import MCPUsageRecord

    # No workspace claim: the grant is bound to the default at the time.
    token, _ = await sync_to_async(live_oauth_token)(
        user.id, user.organization_id, None, "test-client", "context"
    )
    assert (await _post_mcp(_bearer(token))).status_code == 200

    await sync_to_async(_move_default_workspace)(user, workspace)
    refused = await _post_mcp(_bearer(token))

    assert refused.status_code == 401
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]
    assert not await sync_to_async(MCPSession.objects.filter(user=user).exists)()
    assert not await sync_to_async(MCPUsageRecord.objects.filter(user=user).exists)()


def _delete_connection(user, workspace):
    MCPConnection.no_workspace_objects.get(user=user, workspace=workspace).delete()


async def test_bearer_whose_connection_is_deleted_answers_401(user, workspace):
    token = await _issue_access_token(user, workspace)
    assert (await _post_mcp(_bearer(token))).status_code == 200

    await sync_to_async(_delete_connection)(user, workspace)
    refused = await _post_mcp(_bearer(token))

    assert refused.status_code == 401
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]
    # Refusing the bearer made no connection in place of the deleted one.
    assert not await sync_to_async(
        MCPConnection.no_workspace_objects.filter(user=user).exists
    )()


async def test_bound_key_of_a_removed_workspace_member_answers_403(user, workspace):
    member, own_workspace, ws_membership = await sync_to_async(workspace_member)(
        user.organization
    )
    credentials = await sync_to_async(OrgApiKey.objects.create)(
        name="MCP key bound to the member's workspace",
        api_key=f"mcp-bound-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization=user.organization,
        workspace=own_workspace,
        user=member,
        type="mcp",
    )
    headers = {"X-Api-Key": credentials.api_key, "X-Secret-Key": credentials.secret_key}
    assert (await _post_mcp(headers)).status_code == 200

    await sync_to_async(remove_from_workspace)(ws_membership)
    refused = await _post_mcp(headers)

    # tools/list is refused before discovery, as a tool call would be.
    assert refused.status_code == 403
    assert refused.json()["error"] == "access_denied"
