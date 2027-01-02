import hashlib
import json
import time
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull
from structlog.testing import capture_logs

from accounts.models.user import OrgApiKey
from mcp_server import mcp_app, rate_limiter
from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.oauth_provider import (
    CODE_PREFIX,
    CODE_TTL,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
)
from mcp_server.surface import META_TOOLS
from mcp_server.usage_helpers import FILTERED_NAMES_KEY
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.middleware.workspace_context import get_current_workspace
from tracer.models.dashboard import Dashboard

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def protocol_client(user, workspace, monkeypatch):
    @asynccontextmanager
    async def connect(
        key_workspace=None, expires_at=None, key_user=None, *, with_http=False
    ):
        bound = key_workspace or workspace
        credentials = await sync_to_async(OrgApiKey.objects.create)(
            name="MCP transport test",
            api_key=f"mcp-transport-{uuid4().hex}",
            secret_key=uuid4().hex,
            organization_id=bound.organization_id,
            workspace=bound,
            user=key_user or user,
            type="mcp",
            expires_at=expires_at,
        )
        monkeypatch.setattr(mcp_app, "_streamable_app", None)
        monkeypatch.setattr(mcp_app, "_session_manager", None)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
                base_url="http://localhost",
                headers={
                    "X-Api-Key": credentials.api_key,
                    "X-Secret-Key": credentials.secret_key,
                },
            ) as http_client,
            streamable_http_client(
                "http://localhost/mcp", http_client=http_client
            ) as streams,
        ):
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield (session, http_client) if with_http else session

    return connect


@pytest.fixture
def oauth_protocol_client(user, workspace, monkeypatch):
    """Drive the same transport with an OAuth Bearer token instead of a key.

    The Bearer branch resolves the tenant from the token payload and never has
    an ``OrgApiKey``, so it exercises a different half of the auth rewrite.
    """

    @asynccontextmanager
    async def connect(
        token_user=None, token_workspace=None, expires_in=3600, token=None
    ):
        from mcp_server.oauth_utils import generate_oauth_token

        if token is None:
            principal = token_user or user
            bound = token_workspace if token_workspace is not None else workspace
            token, _ = await sync_to_async(generate_oauth_token)(
                principal.id,
                principal.organization_id,
                bound.id if bound is not None else None,
                "test-client",
                "context datasets",
                expires_in=expires_in,
                session_hash=principal.get_session_auth_hash(),
            )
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

    return connect


async def _post_initialize(authorization, extra_headers=None):
    """POST an initialize request with a raw header, bypassing the MCP client.

    An unauthenticated request never reaches the MCP app, so the SDK client
    cannot be used to observe the 401 and its WWW-Authenticate challenge.
    """
    mcp_app.get_mcp_streamable_app()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **(extra_headers or {}),
    }
    if authorization is not None:
        headers["Authorization"] = authorization
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
    ) as http_client:
        return await http_client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
        )


async def _post_raw_body(body: bytes, authorization):
    """POST a raw body, bypassing JSON serialization, to probe transport-level
    behaviour (body-size limits) independently of JSON-RPC semantics."""
    mcp_app.get_mcp_streamable_app()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if authorization is not None:
        headers["Authorization"] = authorization
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
    ) as http_client:
        return await http_client.post("/mcp", headers=headers, content=body)


def _initialize_payload(client_name_size: int) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "A" * client_name_size, "version": "1.0"},
            },
        }
    ).encode()


async def test_streamable_http_rejects_a_request_body_over_the_configured_limit(
    user, monkeypatch
):
    """A body past DATA_UPLOAD_MAX_MEMORY_SIZE must 413 before touching MCP
    dispatch, same as mcp 1.30's own default — we only move the ceiling."""
    from mcp_server.oauth_utils import generate_oauth_token

    token, _ = await sync_to_async(generate_oauth_token)(
        user.id, user.organization_id, None, "test-client", "context", expires_in=3600
    )
    # A real body past the production 1 GiB ceiling would allocate multiple
    # GiB at peak (the JSON string, then its encoded bytes) just to prove a
    # boundary check -- fragile on a small CI/local worker. Override the
    # ceiling to a few KiB for this test only; the rejection path doesn't
    # care how large the real limit is, only that something over it 413s.
    small_limit = 4096
    monkeypatch.setattr(settings, "DATA_UPLOAD_MAX_MEMORY_SIZE", small_limit)
    oversized = _initialize_payload(small_limit + 1024)

    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    response = await _post_raw_body(oversized, f"Bearer {token}")

    assert response.status_code == 413


async def test_streamable_http_accepts_a_request_body_past_mcps_old_default(
    user, monkeypatch
):
    """mcp 1.30 defaults max_request_body_size to 4 MiB; get_mcp_streamable_app
    overrides it to DATA_UPLOAD_MAX_MEMORY_SIZE so a >4 MiB request (e.g. an
    add_dataset_rows cell carrying inline base64 media) still dispatches
    instead of 413ing, matching what the rest of the ingress path accepts."""
    from mcp_server.oauth_utils import generate_oauth_token

    token, _ = await sync_to_async(generate_oauth_token)(
        user.id, user.organization_id, None, "test-client", "context", expires_in=3600
    )
    payload = _initialize_payload(5 * 1024 * 1024)
    assert len(payload) > 4 * 1024 * 1024  # exceeds mcp's old default cap

    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        response = await _post_raw_body(payload, f"Bearer {token}")

    assert response.status_code == 200
    assert response.json()["id"] == 1


async def test_streamable_http_accepts_a_valid_bearer_token(
    oauth_protocol_client, user, workspace
):
    """A valid Bearer token must initialize, list and call like a key does."""
    async with oauth_protocol_client() as client:
        tools = await client.list_tools()
        assert {tool.name for tool in tools.tools}

        result = await client.call_tool("whoami", {})

    assert result.isError is False
    assert result.structuredContent["id"] == str(user.id)
    assert result.structuredContent["default_workspace_id"] == str(workspace.id)


async def test_streamable_http_rejects_an_expired_bearer_token(user, workspace):
    """An expired token must 401 with the RFC 9728 challenge, not fall back."""
    from mcp_server.oauth_utils import generate_oauth_token

    token, _ = await sync_to_async(generate_oauth_token)(
        user.id,
        user.organization_id,
        workspace.id,
        "test-client",
        "context",
        expires_in=-30,
    )
    response = await _post_initialize(f"Bearer {token}")

    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["WWW-Authenticate"]
    assert response.json()["error"] == "invalid_token"


async def test_streamable_http_rejects_a_malformed_bearer_token():
    response = await _post_initialize("Bearer not-a-real-token")

    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["WWW-Authenticate"]


async def test_streamable_http_requires_credentials():
    response = await _post_initialize(None)

    assert response.status_code == 401
    assert response.json()["error_description"] == "Authentication required"


_REVOCATION_CLIENT = OAuthClientInformationFull(
    client_id="revocation-test-client",
    redirect_uris=["https://client.example.com/callback"],
)


def _oauth_provider():
    return FutureAGIOAuthProvider(frontend_url="https://app.example.com")


async def _issue_access_token(user, workspace):
    """Issue an access token by exchanging an approved authorization code,
    the same provider call the /token route makes."""
    code = FutureAGIAuthorizationCode(
        code=f"revocation-{uuid4().hex}",
        scopes=["context", "datasets"],
        expires_at=time.time() + CODE_TTL,
        client_id=_REVOCATION_CLIENT.client_id,
        code_challenge="challenge-value",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        workspace_id=str(workspace.id),
    )
    await sync_to_async(cache.set)(
        f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), CODE_TTL
    )
    provider = _oauth_provider()
    if await provider.get_client(_REVOCATION_CLIENT.client_id) is None:
        await provider.register_client(_REVOCATION_CLIENT)
    issued = await provider.exchange_authorization_code(_REVOCATION_CLIENT, code)
    return issued.access_token


async def _post_list_tools(authorization):
    """POST a tools/list request with a raw header, so a refused token's 401
    can be observed directly."""
    mcp_app.get_mcp_streamable_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
    ) as http_client:
        return await http_client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": authorization,
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )


async def test_revoked_bearer_token_is_refused_while_another_still_lists_tools(
    oauth_protocol_client, user, workspace
):
    """Of two tokens issued to the same active account, the revoked one gets a
    401 on its next request and the other keeps listing tools."""
    revoked = await _issue_access_token(user, workspace)
    control = await _issue_access_token(user, workspace)
    assert revoked != control

    for token in (revoked, control):
        async with oauth_protocol_client(token=token) as client:
            listing = await client.list_tools()
        assert listing.tools

    # /revoke loads the presented token, then revokes whatever loaded.
    provider = _oauth_provider()
    loaded = await provider.load_access_token(revoked)
    assert loaded is not None
    await provider.revoke_token(loaded)

    async with oauth_protocol_client(token=control) as client:
        refused = await _post_list_tools(f"Bearer {revoked}")
        # Base64 decoding skips stray characters, so this spelling of the
        # revoked token may still decrypt; it must be refused all the same.
        respelled = await _post_list_tools(f"Bearer {revoked}!")
        still_listed = await client.list_tools()

    assert refused.status_code == 401
    assert refused.json()["error"] == "invalid_token"
    assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]
    assert respelled.status_code == 401
    assert still_listed.tools


@pytest.mark.parametrize(
    "enabled",
    [True, False],
    ids=["still-enabled", "disabled-by-rest-auth"],
)
async def test_streamable_http_rejects_an_expired_api_key(user, workspace, enabled):
    """An expired key gets the distinct api_key_expired error, not a generic
    one, including after REST auth has auto-disabled it."""
    from datetime import timedelta

    from django.utils import timezone

    credentials = await sync_to_async(OrgApiKey.objects.create)(
        name="MCP expired key",
        api_key=f"mcp-expired-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization=user.organization,
        workspace=workspace,
        user=user,
        type="mcp",
        enabled=enabled,
        expires_at=timezone.now() - timedelta(minutes=1),
    )

    response = await _post_initialize(
        None,
        extra_headers={
            "X-Api-Key": credentials.api_key,
            "X-Secret-Key": credentials.secret_key,
        },
    )

    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["WWW-Authenticate"]
    body = response.json()
    assert body["error"] == "invalid_token"
    assert body["code"] == "api_key_expired"
    assert body["error_description"] == "API key has expired"


async def test_streamable_http_still_rejects_a_disabled_api_key(user, workspace):
    credentials = await sync_to_async(OrgApiKey.objects.create)(
        name="MCP disabled key",
        api_key=f"mcp-disabled-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization=user.organization,
        workspace=workspace,
        user=user,
        type="mcp",
        enabled=False,
    )

    response = await _post_initialize(
        None,
        extra_headers={
            "X-Api-Key": credentials.api_key,
            "X-Secret-Key": credentials.secret_key,
        },
    )

    assert response.status_code == 401
    assert response.json()["error_description"] == "Invalid credentials"


async def test_streamable_http_accepts_an_api_key_before_its_expiry(
    protocol_client, user, workspace
):
    """A key with a future expiry authenticates exactly like one without."""
    from datetime import timedelta

    from django.utils import timezone

    async with protocol_client(expires_at=timezone.now() + timedelta(days=1)) as client:
        result = await client.call_tool("whoami", {})

    assert result.isError is False


async def test_bearer_transport_fails_closed_when_org_access_is_revoked(
    oauth_protocol_client, user, workspace
):
    """The Bearer path carries no OrgApiKey and resolves the tenant from the
    token claim, so once the user's membership of that organization is
    revoked the same token must be refused at authentication with a 401,
    before any tool runs or any fallback tenant is resolved."""
    from accounts.models.organization_membership import OrganizationMembership
    from mcp_server.oauth_utils import generate_oauth_token
    from model_hub.models.develop_dataset import Dataset

    membership = await sync_to_async(
        lambda: OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=user.organization
        ).first()
    )()
    assert membership is not None, "expected an organization membership to revoke"

    token, _ = await sync_to_async(generate_oauth_token)(
        user.id,
        user.organization_id,
        workspace.id,
        "test-client",
        "context datasets",
        expires_in=3600,
    )

    async with oauth_protocol_client(token=token) as client:
        before = await client.call_tool(
            "create_dataset", {"new_dataset_name": "oauth before revoke"}
        )
        assert before.isError is False, before

    membership.is_active = False
    await sync_to_async(membership.save)(update_fields=["is_active"])

    # The refusal happens in the auth middleware, before the MCP app or any
    # session is reached, so raw requests observe the 401 and its challenge.
    after = await _post_raw_body(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "create_dataset",
                    "arguments": {"new_dataset_name": "oauth after revoke"},
                },
            }
        ).encode(),
        f"Bearer {token}",
    )
    listed = await _post_raw_body(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_datasets", "arguments": {}},
            }
        ).encode(),
        f"Bearer {token}",
    )

    for refused in (after, listed):
        assert refused.status_code == 401
        assert refused.json()["error"] == "invalid_token"
        assert "oauth-protected-resource" in refused.headers["WWW-Authenticate"]
    assert not await sync_to_async(
        Dataset.no_workspace_objects.filter(name="oauth after revoke").exists
    )()


async def test_streamable_http_lists_and_executes_generated_tools(
    protocol_client, user, workspace, monkeypatch
):
    # A plan with every feature; the listing without one is tested on its own.
    monkeypatch.setattr(
        "mcp_server.usage_helpers.check_ee_feature", lambda *_, **__: None
    )
    async with protocol_client(with_http=True) as (client, http_client):
        tools = await client.list_tools()
        available = await sync_to_async(
            lambda: [
                tool
                for tool in mcp_app.registry.list_all()
                if tool.is_available() and tool.is_switched_on()
            ]
        )()
        assert {tool.name for tool in tools.tools} == META_TOOLS | {
            tool.name for tool in available if tool.tier == "core"
        }
        # Every other tool is one URL away, except the ones hidden with a reason.
        answer = await http_client.post(
            "/mcp?toolsets=all",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"accept": "application/json, text/event-stream"},
        )
        listed = {tool["name"]: tool for tool in answer.json()["result"]["tools"]}
        assert set(listed) == {tool.name for tool in available if tool.tier != "hidden"}
        for name in (
            "add_dataset_prompt",
            "update_dataset_prompt",
            "create_environment_build",
        ):
            assert listed[name]["annotations"]["openWorldHint"] is True
        assert (
            listed["list_agents"]["inputSchema"]["properties"]["limit"]["maximum"]
            == 100
        )
        result = await client.call_tool("whoami", {})
        assert result.isError is False
        assert result.structuredContent["id"] == str(user.id)
        assert result.structuredContent["default_workspace_id"] == str(workspace.id)


async def test_streamable_http_replaces_an_idle_session(
    protocol_client, auth_client, user
):
    from datetime import timedelta

    from django.utils import timezone

    from mcp_server.models.session import MCPSession

    now = timezone.now()
    async with protocol_client() as client:
        for instant in (now - timedelta(minutes=31), now):
            with patch.object(timezone, "now", return_value=instant):
                result = await client.call_tool("whoami", {})
            assert not result.isError, result

    older, newer = [
        session
        async for session in MCPSession.objects.filter(user=user).order_by("started_at")
    ]
    assert older.status == "disconnected"
    assert older.ended_at is not None

    get = sync_to_async(auth_client.get)
    summary = await get("/mcp/analytics/summary/", {"days": 7})
    assert summary.status_code == 200
    assert summary.data["result"]["total_sessions"] == 2
    assert summary.data["result"]["active_sessions"] == 1
    listed = await get("/mcp/sessions/", {"status": "active"})
    assert listed.status_code == 200
    assert [row["id"] for row in listed.data["result"]] == [str(newer.id)]


async def test_protocol_rejects_oversized_pages_before_api_dispatch(protocol_client):
    async with protocol_client() as client:
        with patch("mcp_server.api_executor.resolve") as resolve:
            result = await client.call_tool("list_agents", {"limit": 101})
        assert result.isError is True
        assert "100" in result.content[0].text
        resolve.assert_not_called()
        accepted = await client.call_tool("list_agents", {"limit": 100})
        assert accepted.isError is False


async def test_streamable_http_keeps_env_values_out_of_usage_records(
    protocol_client, user
):
    database_url = "postgres://u:p@h/db"
    async with protocol_client() as client:
        connected = await client.call_tool(
            "connect_agent",
            {
                "kind": "archive",
                "archive_artifact_id": str(uuid4()),
                "name": "Support",
                "env_values": {"DATABASE_URL": database_url, "MODE": "x"},
            },
        )
        invalid = await client.call_tool(
            "connect_agent",
            {"kind": "archive", "name": "Support", "env_values": database_url},
        )

    assert invalid.isError is True
    assert database_url not in invalid.content[0].text
    records = await sync_to_async(
        lambda: list(
            MCPUsageRecord.objects.filter(
                session__user=user, tool_name="connect_agent"
            ).order_by("called_at")
        )
    )()
    assert len(records) == 2
    assert records[0].request_params["env_values"] == {
        "DATABASE_URL": "[Filtered]",
        "MODE": "[Filtered]",
    }
    assert records[1].request_params["env_values"] == "[Filtered]"
    for record in records:
        stored = json.dumps(record.request_params) + record.error_message
        assert database_url not in stored
        assert '"x"' not in stored
    assert database_url not in connected.content[0].text


async def test_streamable_http_keeps_a_search_phrase_out_of_usage_records(
    protocol_client, user
):
    phrase = "synthetic-protocol-search-phrase"
    async with protocol_client() as client:
        await client.call_tool(
            "list_skills", {"content_search": phrase, "page_size": 5}
        )

    records = await sync_to_async(
        lambda: list(MCPUsageRecord.objects.filter(session__user=user))
    )()
    (record,) = [row for row in records if row.tool_name == "list_skills"]
    assert record.request_params == {
        "content_search": "[Filtered]",
        "page_size": 5,
    }
    assert phrase not in record.error_message


async def test_streamable_http_keeps_skill_text_out_of_usage_records(
    protocol_client, user
):
    marker = "Quote the customer request back before answering."
    text = (
        "---\nname: transport-skill\n"
        "description: Use when a workspace needs reusable instructions for reviewing a request.\n"
        f"---\n\n{marker}\n"
    )
    files = [{"path": "SKILL.md", "content": text}]
    async with protocol_client() as client:
        preview = await client.call_tool(
            "publish_skill", {"files": files, "dry_run": True}
        )
        published = await client.call_tool("publish_skill", {"files": files})

    assert not preview.isError, preview
    assert preview.structuredContent["action"] == "create"
    assert not published.isError, published
    records = await sync_to_async(
        lambda: list(
            MCPUsageRecord.objects.filter(
                session__user=user, tool_name="publish_skill"
            ).order_by("called_at")
        )
    )()
    assert len(records) == 2
    for record in records:
        assert record.request_params["files"] == [
            {
                "path": "SKILL.md",
                "size_bytes": len(text.encode()),
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
        ]
        assert marker not in json.dumps(record.request_params) + record.error_message
    assert records[0].request_params["dry_run"] is True


async def test_streamable_http_redacts_unknown_keys_of_publish_calls(
    protocol_client, user
):
    marker = "Quote the customer request back before answering."
    document = [{"path": "SKILL.md", "content": marker}]
    async with protocol_client() as client:
        # The SDK does not validate these, so the executor sees them first.
        with_files = await client.call_tool(
            "publish_skill",
            {"files": document, "documents": document, "dry_run": True},
        )
        without_files = await client.call_tool(
            "publish_skill", {"bundle": {"SKILL.md": marker}, "note": "n"}
        )

    assert without_files.isError is True
    assert with_files.isError is True
    records = await sync_to_async(
        lambda: list(
            MCPUsageRecord.objects.filter(
                session__user=user, tool_name="publish_skill"
            ).order_by("called_at")
        )
    )()
    assert len(records) == 2
    assert "documents" not in records[0].request_params
    assert records[0].request_params[FILTERED_NAMES_KEY] == 1
    assert records[0].request_params["dry_run"] is True
    assert records[1].request_params == {FILTERED_NAMES_KEY: 1, "note": "n"}
    for record in records:
        assert marker not in json.dumps(record.request_params) + record.error_message


async def test_streamable_http_stores_and_logs_no_unknown_publish_argument_name(
    protocol_client, user
):
    # A 32-hex key, as an organization API key is, starting with a letter: no
    # secret pattern knows its shape.
    key_like = "f" + uuid4().hex[1:]
    with capture_logs() as logs:
        async with protocol_client() as client:
            result = await client.call_tool(
                "publish_skill",
                {"files": [{"path": "SKILL.md", "content": "x"}], key_like: 1},
            )

    assert result.isError is True
    record = await sync_to_async(
        lambda: MCPUsageRecord.objects.get(
            session__user=user, tool_name="publish_skill"
        )
    )()
    assert record.request_params[FILTERED_NAMES_KEY] == 1
    assert key_like not in json.dumps(record.request_params) + record.error_message
    assert key_like not in repr(logs)


async def test_streamable_http_stores_generic_text_for_server_errors(
    protocol_client, user
):
    detail = "database exploded: PRIVATE-DETAIL"
    with patch.object(mcp_app.executor, "execute", side_effect=RuntimeError(detail)):
        async with protocol_client() as client:
            result = await client.call_tool("whoami", {})

    assert result.isError is True
    record = await sync_to_async(MCPUsageRecord.objects.get)(
        session__user=user, tool_name="whoami"
    )
    assert record.error_message == "Tool execution failed"
    assert "PRIVATE-DETAIL" not in record.error_message


async def test_whoami_names_the_workspace_the_credential_publishes_to(
    protocol_client, oauth_protocol_client, user, workspace
):
    """The first-skill playbook compares whoami with the ids it was copied with.

    A key or token bound to a non-default workspace must report that workspace,
    not the user's default, or the comparison could pass for the wrong one.
    """
    from accounts.models.workspace import Workspace

    elsewhere = await sync_to_async(Workspace.objects.create)(
        name="Playbook workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    assert elsewhere.id != workspace.id
    for connect, bound in (
        (protocol_client, {"key_workspace": elsewhere}),
        (oauth_protocol_client, {"token_workspace": elsewhere}),
    ):
        async with connect(**bound) as client:
            result = await client.call_tool("whoami", {})
        assert not result.isError, result
        assert result.structuredContent["organization"]["id"] == str(
            user.organization.id
        )
        assert result.structuredContent["default_workspace_id"] == str(elsewhere.id)
        assert result.structuredContent["default_workspace_id"] != str(workspace.id)


async def test_streamable_http_hands_the_api_key_to_the_executor(
    protocol_client, user, workspace
):
    """The credential that authenticated the request must reach the executor so
    Django resolves the tenant from the key, exactly as the REST API does."""
    seen = []
    original = mcp_app.executor.execute_sync

    def capture(tool, arguments, context):
        seen.append(context)
        return original(tool, arguments, context)

    with patch.object(mcp_app.executor, "execute_sync", side_effect=capture):
        async with protocol_client() as client:
            result = await client.call_tool("whoami", {})

    assert result.isError is False
    (context,) = seen
    assert context.api_key is not None
    assert context.api_key.type == "mcp"
    assert context.api_key.workspace_id == workspace.id
    assert context.organization.id == user.organization.id
    assert context.workspace.id == workspace.id


async def test_streamable_http_denies_tools_once_the_key_workspace_is_deactivated(
    protocol_client, user, workspace
):
    """A key scoped to a workspace that gets deactivated must fail with 403
    instead of silently executing in the organization's default workspace."""
    from accounts.models.workspace import Workspace
    from model_hub.models.develop_dataset import Dataset

    other = await sync_to_async(Workspace.objects.create)(
        name="Key workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    async with protocol_client(key_workspace=other, with_http=True) as (client, http):
        before = await client.call_tool(
            "create_dataset", {"new_dataset_name": "keyed before deactivation"}
        )
        assert before.isError is False, before
        created = await sync_to_async(Dataset.no_workspace_objects.get)(
            name="keyed before deactivation"
        )
        assert created.workspace_id == other.id

        other.is_active = False
        await sync_to_async(other.save)(update_fields=["is_active"])

        create = {
            "name": "create_dataset",
            "arguments": {"new_dataset_name": "keyed after deactivation"},
        }
        for method, params in (("tools/list", {}), ("tools/call", create)):
            response = await http.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
            assert response.status_code == 403
            assert response.json()["error"] == "access_denied"

    assert not await sync_to_async(
        Dataset.no_workspace_objects.filter(name="keyed after deactivation").exists
    )()
    assert not await sync_to_async(
        Dataset.no_workspace_objects.filter(workspace=workspace).exists
    )()


async def test_protocol_creates_updates_and_reads_prompt(
    protocol_client, user, workspace
):
    async with protocol_client() as client:
        name = f"mcp-prompt-{uuid4().hex}"
        created = await client.call_tool(
            "create_prompt_template", {"name": name, "description": None}
        )
        assert not created.isError, created
        template_id = created.structuredContent["id"]
        updated = await client.call_tool(
            "update_prompt_template",
            {
                "id": template_id,
                "description": "updated through MCP",
                "prompt_folder": None,
            },
        )
        assert not updated.isError, updated
        template = await sync_to_async(PromptTemplate.no_workspace_objects.get)(
            pk=template_id
        )
        assert template.name == name
        assert template.description == "updated through MCP"
        assert template.organization_id == user.organization_id
        assert template.workspace_id == workspace.id
        assert template.prompt_folder_id is None
        read = await client.call_tool("get_prompt_template", {"id": template_id})
        assert not read.isError, read
        assert read.structuredContent["name"] == name


async def test_protocol_passes_workbench_execution_arguments(
    protocol_client, user, workspace
):
    async with protocol_client() as client:
        template = await sync_to_async(PromptTemplate.objects.create)(
            name=f"mcp-run-{uuid4().hex}",
            organization=user.organization,
            workspace=workspace,
            created_by=user,
        )
        version = await sync_to_async(PromptVersion.objects.create)(
            original_template=template,
            template_version="v1",
            is_draft=False,
            prompt_config_snapshot={
                "messages": [{"role": "user", "content": "hello"}],
                "configuration": {"model": "test-model"},
            },
        )
        # Only background scheduling is replaced. Auth, schema validation,
        # request mapping, permissions, the Django view and its writes all run.
        with patch("model_hub.views.prompt_template.submit_with_retry") as submit:
            result = await client.call_tool(
                "run_prompt",
                {
                    "id": str(template.id),
                    "version": "v1",
                    "is_run": "prompt",
                    "variable_names": {"name": ["Ada"]},
                },
            )
        assert not result.isError, result
        assert result.structuredContent["template_id"] == str(template.id)
        assert submit.call_count == 1
        assert submit.call_args.args[5:7] == ("v1", "prompt")
        await sync_to_async(version.refresh_from_db)()
        assert version.variable_names == {"name": ["Ada"]}


async def test_view_modules_load_before_the_request_workspace_is_bound(
    protocol_client, monkeypatch
):
    # A cold worker whose first request is an MCP call must not import the
    # URLconf with a tenant's workspace in scope; class-level querysets in the
    # view modules would otherwise be pinned to that tenant for every caller.
    seen = []
    real_loader = mcp_app.ensure_urlconf_loaded

    def spying_loader():
        seen.append(get_current_workspace())
        real_loader()

    monkeypatch.setattr(mcp_app, "ensure_urlconf_loaded", spying_loader)
    async with protocol_client() as client:
        listing = await client.list_tools()
    assert listing.tools
    assert seen and set(seen) == {None}


async def test_protocol_builds_and_reads_a_dashboard(protocol_client, user, workspace):
    async with protocol_client() as client:
        name = f"mcp-dashboard-{uuid4().hex}"
        created = await client.call_tool(
            "create_dashboard", {"name": name, "description": "Built over MCP"}
        )
        assert not created.isError, created
        dashboard_id = created.structuredContent["id"]
        dashboard = await sync_to_async(Dashboard.objects.get)(pk=dashboard_id)
        assert dashboard.workspace_id == workspace.id
        assert dashboard.created_by_id == user.id

        query_config = {
            "time_range": {"preset": "7D"},
            "metrics": [
                {"name": "latency", "type": "system_metric", "aggregation": "p95"}
            ],
        }
        widget = await client.call_tool(
            "create_dashboard_widget",
            {
                "dashboard_pk": dashboard_id,
                "name": "p95 latency",
                "query_config": query_config,
                "chart_config": {"chart_type": "line"},
            },
        )
        assert not widget.isError, widget
        widget_id = widget.structuredContent["id"]
        assert widget.structuredContent["query_config"] == query_config

        renamed = await client.call_tool(
            "update_dashboard_widget",
            {"dashboard_pk": dashboard_id, "id": widget_id, "width": 6},
        )
        assert not renamed.isError, renamed
        assert renamed.structuredContent["width"] == 6

        detail = await client.call_tool("get_dashboard", {"id": dashboard_id})
        assert not detail.isError, detail
        assert detail.structuredContent["name"] == name
        assert [w["id"] for w in detail.structuredContent["widgets"]] == [widget_id]

        widgets = await client.call_tool(
            "list_dashboard_widgets", {"dashboard_pk": dashboard_id}
        )
        assert not widgets.isError, widgets
        assert [w["id"] for w in widgets.structuredContent["results"]] == [widget_id]

        listing = await client.call_tool("list_dashboards", {})
        assert not listing.isError, listing
        assert dashboard_id in {d["id"] for d in listing.structuredContent["result"]}


@pytest.mark.requires_ee
async def test_protocol_daily_limit_uses_enterprise_plan(
    protocol_client, subscription_plan, seed_call_counts, user
):
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        if subscription_plan == "enterprise":
            _, day = seed_call_counts(99_999)
            async with protocol_client() as client:
                admitted = await client.call_tool("whoami", {})
                assert not admitted.isError, admitted
                assert admitted.structuredContent["id"] == str(user.id)
                assert cache.get(day) == 100_000

                limited = await client.call_tool("whoami", {})
                assert limited.isError
                assert limited.structuredContent["error"]["code"] == "RATE_LIMITED"
                assert (
                    "100000 calls/day" in limited.structuredContent["error"]["message"]
                )
                assert cache.get(day) == 100_000
        else:
            _, day = seed_call_counts(5000)
            async with protocol_client() as client:
                result = await client.call_tool("whoami", {})

            assert result.isError
            assert result.structuredContent["error"]["code"] == "RATE_LIMITED"
            assert cache.get(day) == 5000


async def test_protocol_applies_tool_group_changes(
    protocol_client,
    user,
    workspace,
    other_workspace_member,
    seed_call_counts,
    monkeypatch,
):
    monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)
    async with protocol_client() as client:
        first = await client.call_tool("list_datasets", {})
        assert not first.isError, first

        def disable_datasets():
            connection = MCPConnection.no_workspace_objects.get(
                user=user, workspace=workspace, deleted=False
            )
            config = MCPToolGroupConfig.no_workspace_objects.get(connection=connection)
            config.enabled_groups = [
                group for group in config.enabled_groups if group != "datasets"
            ]
            config.save(update_fields=["enabled_groups"])

        await sync_to_async(disable_datasets)()
        listing = await client.list_tools()
        assert "list_datasets" not in {tool.name for tool in listing.tools}
        minute, day = seed_call_counts(4999)
        denied = await client.call_tool("list_datasets", {})
        assert denied.isError
        assert "disabled" in denied.content[0].text.lower()
        assert denied.structuredContent["error"]["code"] == "FORBIDDEN"
        assert cache.get(minute) is None
        assert cache.get(day) == 4999

    member, other = other_workspace_member
    async with protocol_client(key_workspace=other, key_user=member) as client:
        admitted = await client.call_tool("whoami", {})
        assert not admitted.isError, admitted
        assert admitted.structuredContent["id"] == str(member.id)
        assert cache.get(day) == 5000
        limited = await client.call_tool("whoami", {})
        assert limited.isError
        assert limited.structuredContent["error"]["code"] == "RATE_LIMITED"
        assert cache.get(day) == 5000


async def test_protocol_dataset_columns_and_evaluation_setup(
    protocol_client, user, workspace
):
    from model_hub.models.choices import StatusType
    from model_hub.models.develop_dataset import Column, Dataset
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

    async with protocol_client() as client:
        created = await client.call_tool(
            "create_dataset", {"new_dataset_name": "MCP dataset workflow"}
        )
        assert not created.isError, created
        dataset = await sync_to_async(Dataset.no_workspace_objects.get)(
            name="MCP dataset workflow", workspace=workspace
        )
        dataset_id = str(dataset.id)
        added = await client.call_tool(
            "create_dataset_column",
            {
                "dataset_id": dataset_id,
                "new_column_name": "question",
                "column_type": "text",
            },
        )
        assert not added.isError, added
        column = await sync_to_async(Column.objects.get)(
            dataset=dataset, name="question"
        )
        renamed = await client.call_tool(
            "rename_dataset_column",
            {
                "dataset_id": dataset_id,
                "column_id": str(column.id),
                "new_column_name": "input",
            },
        )
        assert not renamed.isError, renamed
        rows = await client.call_tool(
            "add_dataset_rows",
            {
                "dataset_id": dataset_id,
                "rows": [{"cells": [{"column_name": "input", "value": "Hello"}]}],
            },
        )
        assert not rows.isError, rows
        template = await sync_to_async(EvalTemplate.objects.create)(
            name="mcp_word_count",
            organization=user.organization,
            workspace=workspace,
            owner="user",
            visible_ui=True,
            config={"required_keys": ["text"], "output": "Pass/Fail", "config": {}},
        )
        invalid = await client.call_tool(
            "configure_dataset_evaluation",
            {
                "dataset_id": dataset_id,
                "name": "missing_mapping",
                "template_id": str(template.id),
                "config": {"mapping": {}},
                "run": False,
            },
        )
        assert invalid.isError
        assert "mapping" in invalid.content[0].text.lower()
        attached = await client.call_tool(
            "configure_dataset_evaluation",
            {
                "dataset_id": dataset_id,
                "name": "word_count",
                "template_id": str(template.id),
                "config": {"mapping": {"text": "input"}},
                "run": False,
            },
        )
        assert not attached.isError, attached
        listing = await client.call_tool(
            "list_dataset_evaluations", {"dataset_id": dataset_id, "eval_type": "user"}
        )
        assert not listing.isError, listing
        metric = await sync_to_async(UserEvalMetric.objects.get)(
            dataset=dataset, name="word_count"
        )
        assert str(metric.id) in {
            item["id"] for item in listing.structuredContent["evals"]
        }
        queued = await client.call_tool(
            "run_dataset_evals",
            {"dataset_id": dataset_id, "user_eval_ids": [str(metric.id)]},
        )
        assert not queued.isError, queued
        await sync_to_async(metric.refresh_from_db)()
        assert metric.status == StatusType.NOT_STARTED.value
        assert await sync_to_async(
            Column.objects.filter(dataset=dataset, source_id=str(metric.id)).exists
        )()


async def test_protocol_dataset_prompt_setup_and_row_selection(
    protocol_client, user, workspace
):
    from model_hub.models.develop_dataset import Column, Dataset, Row
    from model_hub.models.run_prompt import RunPrompter

    dataset = await sync_to_async(Dataset.objects.create)(
        name="MCP prompt dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )
    row_a = await sync_to_async(Row.objects.create)(dataset=dataset, order=0)
    row_b = await sync_to_async(Row.objects.create)(dataset=dataset, order=1)
    async with protocol_client() as client:
        config = {
            "model": "gpt-4o-mini",
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Say hello"}]}
            ],
            "output_format": "string",
            "run_prompt_config": {"temperature": None},
        }
        with patch(
            "model_hub.tasks.run_prompt.process_prompts_single.apply_async"
        ) as initial:
            result = await client.call_tool(
                "add_dataset_prompt",
                {
                    "dataset_id": str(dataset.id),
                    "name": "answer",
                    "config": config,
                },
            )
        assert not result.isError, result
        initial.assert_called_once()
        prompt = await sync_to_async(RunPrompter.objects.get)(
            dataset=dataset, name="answer"
        )
        column = await sync_to_async(Column.objects.get)(dataset=dataset, name="answer")
        with patch("model_hub.tasks.run_prompt.process_prompts_single.apply_async"):
            updated = await client.call_tool(
                "update_dataset_prompt",
                {
                    "dataset_id": str(dataset.id),
                    "column_id": str(column.id),
                    "name": "response",
                    "config": config,
                    "scope": "all",
                },
            )
        assert not updated.isError, updated
        # The run that the update started is over.
        await sync_to_async(RunPrompter.objects.filter(id=prompt.id).update)(
            status="Completed"
        )
        with patch(
            "model_hub.views.run_prompt.run_all_prompts_task.apply_async"
        ) as submit:
            selected = await client.call_tool(
                "run_dataset_prompts",
                {
                    "run_prompt_ids": [str(prompt.id)],
                    "row_ids": [str(row_a.id)],
                    "selected_all_rows": True,
                },
            )
        assert not selected.isError, selected
        assert submit.call_count == 1
        await sync_to_async(prompt.refresh_from_db)()
        assert [str(value) for value in prompt.queued_row_ids] == [str(row_b.id)]
        stats = await client.call_tool(
            "get_dataset_prompt_stats", {"dataset_id": str(dataset.id)}
        )
        assert not stats.isError, stats
        assert str(prompt.id) in str(stats.structuredContent)


async def test_protocol_reads_requested_prompt_version(
    protocol_client, user, workspace
):
    template = await sync_to_async(PromptTemplate.objects.create)(
        name="MCP version polling",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )
    for label, output, default in [("v1", "first", True), ("v2", "second", False)]:
        await sync_to_async(PromptVersion.objects.create)(
            original_template=template,
            template_version=label,
            output=[output],
            is_default=default,
            prompt_config_snapshot={},
        )
    async with protocol_client() as client:
        result = await client.call_tool(
            "get_prompt_run", {"id": str(template.id), "template_version": "v2"}
        )
        assert not result.isError, result
        data = result.structuredContent
        assert data["executions_result"]["template_version"] == "v2"
        assert data["executions_result"]["output"] == ["second"]
        missing = await client.call_tool(
            "get_prompt_run", {"id": str(template.id), "template_version": "missing"}
        )
        assert missing.isError
        assert missing.structuredContent["error"]["code"] == "HTTP_404"


async def test_protocol_agent_version_and_environment_run_reads(
    protocol_client, user, workspace, settings
):
    from simulate.models import AgentDefinition, RunTest, TestExecution

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    prompt = "Answer in one sentence."
    async with protocol_client() as client:
        created = await client.call_tool(
            "create_agent",
            {
                "agent_name": "MCP support agent",
                "agent_type": "text",
                "commit_message": "Initial",
            },
        )
        assert not created.isError, created
        agent_id = created.structuredContent["agent"]["id"]
        updated = await client.call_tool(
            "update_agent",
            {"agent_id": agent_id, "description": "Updated configuration"},
        )
        assert not updated.isError, updated
        agent = await sync_to_async(AgentDefinition.objects.get)(pk=agent_id)
        assert agent.description == "Updated configuration"

        changed = await client.call_tool(
            "change_agent_version",
            {"agent_id": agent_id, "kind": "manual", "prompt": prompt},
        )
        assert not changed.isError, changed
        assert changed.structuredContent["created"] is True
        assert changed.structuredContent["version"]["description"] == prompt
        version_id = changed.structuredContent["version"]["id"]
        again = await client.call_tool(
            "change_agent_version",
            {"agent_id": agent_id, "kind": "manual", "prompt": prompt},
        )
        assert not again.isError, again
        assert again.structuredContent["up_to_date"] is True
        assert again.structuredContent["version"]["id"] == version_id

        read = await client.call_tool(
            "get_agent_version", {"agent_id": agent_id, "version_id": version_id}
        )
        assert not read.isError, read
        assert read.structuredContent["description"] == prompt
        listing = await client.call_tool("list_agent_versions", {"agent_id": agent_id})
        assert not listing.isError, listing
        assert version_id in str(listing.structuredContent)
        preflight = await client.call_tool(
            "get_build_preflight", {"agent_id": agent_id, "version_id": version_id}
        )
        assert not preflight.isError, preflight
        assert preflight.structuredContent["version_id"] == version_id

        # An environment run is a test execution under a run test; seed one and
        # read it through the run tools. No paid LLM or provider call is made.
        agent = await sync_to_async(AgentDefinition.objects.get)(pk=agent_id)
        test = await sync_to_async(RunTest.objects.create)(
            name="Environment run",
            agent_definition=agent,
            organization=user.organization,
            workspace=workspace,
        )
        execution = await sync_to_async(TestExecution.objects.create)(
            run_test=test,
            total_scenarios=1,
            status="pending",
            execution_metadata={"harness_job_id": str(uuid4())},
        )
        run = await client.call_tool(
            "list_run_calls", {"test_execution_id": str(execution.id)}
        )
        assert not run.isError, run
        assert run.structuredContent["execution"]["status"] == "pending"
        runs = await client.call_tool(
            "list_environment_runs", {"run_test_id": str(test.id)}
        )
        assert not runs.isError, runs
        assert str(execution.id) in str(runs.structuredContent)


async def test_protocol_online_eval_pause_edit_resume(protocol_client, user, workspace):
    from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
    from tracer.models.project import Project

    project = await sync_to_async(Project.objects.create)(
        name="MCP eval project",
        organization=user.organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    task = await sync_to_async(EvalTask.objects.create)(
        project=project,
        name="MCP eval task",
        filters={},
        sampling_rate=100,
        spans_limit=100,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.RUNNING,
    )
    args = {"eval_task_id": str(task.id)}
    async with protocol_client() as client:
        with patch("tracer.views.eval_task.signal_pause_eval_task_workflow") as signal:
            paused = await client.call_tool("pause_eval_task", args)
        assert not paused.isError, paused
        signal.assert_called_once()
        with patch("tracer.views.eval_task.start_eval_task_workflow_sync") as start:
            updated = await client.call_tool(
                "update_eval_task",
                {**args, "edit_type": "edit_rerun", "name": "Updated through MCP"},
            )
        assert not updated.isError, updated
        start.assert_called_once()
        await sync_to_async(task.refresh_from_db)()
        assert task.name == "Updated through MCP"
        assert task.status == EvalTaskStatus.PENDING
        await sync_to_async(EvalTask.objects.filter(pk=task.id).update)(
            status=EvalTaskStatus.PAUSED
        )
        with patch("tracer.views.eval_task.start_eval_task_workflow_sync") as resume:
            resumed = await client.call_tool("resume_eval_task", args)
        assert not resumed.isError, resumed
        resume.assert_called_once()


async def test_streamable_http_deactivated_connection_blocks_and_restores(
    protocol_client, user, workspace
):
    async with protocol_client() as client:
        listed = await client.list_tools()
        assert "list_datasets" in {tool.name for tool in listed.tools}

        active_result = await client.call_tool("list_datasets", {})
        assert not active_result.isError, active_result

        connection = await sync_to_async(MCPConnection.no_workspace_objects.get)(
            user=user, workspace=workspace, deleted=False
        )
        connection.is_active = False
        await sync_to_async(connection.save)(update_fields=["is_active"])

        inactive_listed = await client.list_tools()
        assert inactive_listed.tools == []

        with patch("mcp_server.mcp_app.executor.execute") as execute_mock:
            inactive_result = await client.call_tool("list_datasets", {})

        assert inactive_result.isError is True
        assert inactive_result.structuredContent["error"]["code"] == "FORBIDDEN"
        execute_mock.assert_not_called()

        connection.is_active = True
        await sync_to_async(connection.save)(update_fields=["is_active"])

        restored_listed = await client.list_tools()
        assert "list_datasets" in {tool.name for tool in restored_listed.tools}

        restored_result = await client.call_tool("list_datasets", {})
        assert not restored_result.isError, restored_result
