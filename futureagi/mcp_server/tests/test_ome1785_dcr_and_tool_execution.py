"""Regression tests for OME-1785 (C1390): MCP OAuth DCR & tool execution."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from django.core.cache import cache
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from rest_framework.response import Response

from mcp_server import mcp_app
from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
from mcp_server.generated_registry import registry
from mcp_server.oauth_provider import (
    CLIENT_PREFIX,
    CODE_PREFIX,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
)


@pytest.fixture
def oauth_app(monkeypatch):
    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    monkeypatch.setattr(mcp_app, "mcp_public_base_url", lambda: "http://localhost:8000")
    cache.clear()
    app = mcp_app.get_mcp_oauth_app()
    yield app
    cache.clear()


@pytest.mark.asyncio
async def test_dcr_accepts_authorization_code_only_grant_type(oauth_app):
    payload = {
        "client_name": "qa-c9-1390",
        "redirect_uris": ["http://localhost:9999/callback"],
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app), base_url="http://localhost:8000"
    ) as client:
        response = await client.post("/register", json=payload)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["client_id"]
    assert body.get("client_secret") is None
    assert body["grant_types"] == ["authorization_code"]
    assert body["token_endpoint_auth_method"] == "none"

    stored = cache.get(f"{CLIENT_PREFIX}{body['client_id']}")
    assert stored is not None
    assert stored["grant_types"] == ["authorization_code"]


@pytest.mark.asyncio
async def test_dcr_accepts_both_grants_and_default_grants(oauth_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app), base_url="http://localhost:8000"
    ) as client:
        both = await client.post(
            "/register",
            json={
                "client_name": "both-grants",
                "redirect_uris": ["http://localhost:9999/callback"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        default = await client.post(
            "/register",
            json={
                "client_name": "default-grants",
                "redirect_uris": ["http://localhost:9999/callback"],
            },
        )

    assert both.status_code == 201, both.text
    assert both.json()["grant_types"] == ["authorization_code", "refresh_token"]
    assert both.json()["client_secret"]

    assert default.status_code == 201, default.text
    assert default.json()["grant_types"] == ["authorization_code", "refresh_token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grant_types",
    [
        [],
        ["refresh_token"],
        ["client_credentials"],
        ["authorization_code", "client_credentials"],
    ],
)
async def test_dcr_rejects_invalid_grant_types(oauth_app, grant_types):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app), base_url="http://localhost:8000"
    ) as client:
        response = await client.post(
            "/register",
            json={
                "client_name": "bad-grants",
                "redirect_uris": ["http://localhost:9999/callback"],
                "grant_types": grant_types,
                "response_types": ["code"],
            },
        )

    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "invalid_client_metadata"


@pytest.mark.asyncio
async def test_dcr_malformed_json_returns_400_invalid_client_metadata(oauth_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=oauth_app), base_url="http://localhost:8000"
    ) as client:
        response = await client.post(
            "/register",
            content=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_client_metadata"


@pytest.mark.asyncio
async def test_exchange_authorization_code_for_auth_code_only_client():
    cache.clear()
    provider = FutureAGIOAuthProvider(frontend_url="http://localhost:3000")
    client_id = str(uuid4())
    client_info = OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl("http://localhost:9999/callback")],
        grant_types=["authorization_code"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )
    await provider.register_client(client_info)

    code_value = "test-code-auth-only"
    auth_code = FutureAGIAuthorizationCode(
        code=code_value,
        scopes=["context"],
        expires_at=9999999999.0,
        client_id=client_id,
        code_challenge="challenge",
        redirect_uri=AnyUrl("http://localhost:9999/callback"),
        redirect_uri_provided_explicitly=True,
        user_id=str(uuid4()),
        organization_id=str(uuid4()),
        workspace_id=str(uuid4()),
    )
    cache.set(f"{CODE_PREFIX}{code_value}", auth_code.model_dump(mode="json"), 600)

    token = await provider.exchange_authorization_code(client_info, auth_code)
    assert token.access_token
    assert token.token_type == "Bearer"
    assert token.refresh_token is None
    cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "granted_tool_groups",
    [
        frozenset({"context", "datasets"}),
        None,
    ],
)
async def test_mcp_tool_execution_binds_granted_tool_groups_without_internal_error(
    granted_tool_groups,
):
    """OME-1785: MCPRequestContext.granted_tool_groups must drive request.mcp_oauth_scopes
    instead of crashing with AttributeError('oauth_scopes') -> INTERNAL_ERROR."""
    org = SimpleNamespace(id=uuid4(), pk=uuid4())
    workspace = SimpleNamespace(id=uuid4(), pk=uuid4(), organization_id=org.pk)
    user = SimpleNamespace(id=uuid4(), pk=uuid4(), is_authenticated=True, is_active=True)

    context = MCPRequestContext(
        user=user,
        organization=org,
        workspace=workspace,
        granted_tool_groups=granted_tool_groups,
    )
    assert context.oauth_scopes == granted_tool_groups

    tool = registry.get("whoami")
    assert tool is not None

    captured_requests = []

    def fake_view(request, *args, **kwargs):
        captured_requests.append(request)
        return Response({"id": str(user.id), "email": "qa@example.com"}, status=200)

    fake_match = SimpleNamespace(func=fake_view, args=(), kwargs={})
    exec_instance = DjangoAPIExecutor()

    def fake_set_workspace_context(req, _u):
        req.organization = org
        req.workspace = workspace

    with (
        patch("mcp_server.api_executor.resolve", return_value=fake_match),
        patch.object(exec_instance, "_require_tenant_access"),
        patch.object(exec_instance, "_require_authenticated_tenant"),
        patch(
            "mcp_server.api_executor.APIKeyAuthentication._set_workspace_context",
            side_effect=fake_set_workspace_context,
        ),
    ):
        result = exec_instance.execute_sync(tool, {}, context)

    assert result == {"id": str(user.id), "email": "qa@example.com"}
    assert len(captured_requests) == 1
    assert captured_requests[0].mcp_oauth_scopes == granted_tool_groups


@pytest.mark.asyncio
async def test_call_generated_tool_returns_valid_result_not_internal_error():
    """End-to-end call_generated_tool path returns isError=False and valid JSON payload."""
    org = SimpleNamespace(id=uuid4(), pk=uuid4())
    workspace = SimpleNamespace(id=uuid4(), pk=uuid4(), organization_id=org.pk)
    user = SimpleNamespace(id=uuid4(), pk=uuid4(), is_authenticated=True, is_active=True)
    context = MCPRequestContext(
        user=user,
        organization=org,
        workspace=workspace,
        granted_tool_groups=frozenset({"context"}),
    )

    fake_connection = MagicMock()
    fake_session = MagicMock()
    tool = registry.get("whoami")
    assert tool is not None

    def fake_view(request, *args, **kwargs):
        return Response({"id": str(user.id), "ok": True}, status=200)

    fake_match = SimpleNamespace(func=fake_view, args=(), kwargs={})

    def fake_set_workspace_context(req, _u):
        req.organization = org
        req.workspace = workspace

    with (
        patch.object(mcp_app, "_current_context", return_value=context),
        patch.object(
            mcp_app,
            "_enabled_tools_for_context",
            return_value=(fake_connection, {tool.name}),
        ),
        patch("mcp_server.rate_limiter.get_rate_limit_tier", return_value="default"),
        patch("mcp_server.rate_limiter.check_rate_limit"),
        patch(
            "mcp_server.usage_helpers.get_or_create_session",
            return_value=fake_session,
        ),
        patch("mcp_server.usage_helpers.record_usage"),
        patch("mcp_server.usage_helpers.update_session_counters"),
        patch("mcp_server.api_executor.resolve", return_value=fake_match),
        patch.object(mcp_app.executor, "_require_tenant_access"),
        patch.object(mcp_app.executor, "_require_authenticated_tenant"),
        patch(
            "mcp_server.api_executor.APIKeyAuthentication._set_workspace_context",
            side_effect=fake_set_workspace_context,
        ),
    ):
        call_result = await mcp_app.call_generated_tool("whoami", {})

    assert call_result.isError is False
    assert call_result.structuredContent == {"id": str(user.id), "ok": True}
