"""Regression tests enforcing revoked MCP sessions across stdio and Streamable HTTP."""

from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.utils import timezone
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from mcp_server import mcp_app
from mcp_server.api_executor import executor as mcp_executor
from mcp_server.exceptions import SessionRevokedError
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.rate_limiter import check_rate_limit
from mcp_server.usage_helpers import get_or_create_connection, get_or_create_session
from model_hub.models.develop_dataset import Dataset


def _http_session_count(user):
    return MCPSession.objects.filter(user=user, transport="streamable_http").count()


def _usage_count(session):
    return MCPUsageRecord.objects.filter(session=session).count()


@pytest.fixture
def streamable_oauth_client(user, workspace, monkeypatch):
    """Connect a Streamable HTTP MCP client using an OAuth bearer token."""

    @asynccontextmanager
    async def connect(scope="context datasets", extra_headers=None):
        from mcp_server.oauth_utils import generate_oauth_token

        token, _ = await sync_to_async(generate_oauth_token)(
            user.id,
            user.organization_id,
            workspace.id,
            "revoke-test-client",
            scope,
            session_hash=user.get_session_auth_hash(),
        )
        headers = {"Authorization": f"Bearer {token}", **(extra_headers or {})}
        monkeypatch.setattr(mcp_app, "_streamable_app", None)
        monkeypatch.setattr(mcp_app, "_session_manager", None)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
                base_url="http://localhost",
                headers=headers,
            ) as http_client,
            streamable_http_client(
                "http://localhost/mcp", http_client=http_client
            ) as streams,
        ):
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session

    return connect


@pytest.mark.django_db
def test_stdio_revoked_session_is_refused_without_side_effects_or_quota_charge(
    auth_client, seed_call_counts
):
    first = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "create_dataset",
            "params": {"new_dataset_name": "before-revoke"},
        },
        format="json",
    )
    assert first.status_code == 200
    session_id = first.data["session_id"]
    assert Dataset.no_workspace_objects.filter(name="before-revoke").exists()

    revoked = auth_client.delete(f"/mcp/sessions/{session_id}/")
    assert revoked.status_code == 200
    assert revoked.data["result"]["message"] == "Session revoked"

    session = MCPSession.objects.get(id=session_id)
    assert session.status == "revoked"
    assert session.tool_call_count == 1
    before_activity = session.last_activity_at
    before_ended = session.ended_at
    before_session_count = MCPSession.objects.count()
    minute_key, day_key = seed_call_counts(4999)

    with (
        patch.object(
            mcp_executor, "execute_sync", wraps=mcp_executor.execute_sync
        ) as exec_spy,
        patch(
            "mcp_server.views.transport.check_rate_limit", wraps=check_rate_limit
        ) as rate_spy,
    ):
        second = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "create_dataset",
                "params": {"new_dataset_name": "after-revoke"},
                "session_id": session_id,
            },
            format="json",
        )

    assert second.status_code == 403
    assert second.data["status"] is False
    assert second.data["code"] == "session_revoked"
    exec_spy.assert_not_called()
    rate_spy.assert_not_called()
    assert cache.get(day_key) == 4999
    assert cache.get(minute_key) is None
    assert not Dataset.no_workspace_objects.filter(name="after-revoke").exists()
    assert MCPSession.objects.count() == before_session_count

    session.refresh_from_db()
    assert session.status == "revoked"
    assert session.tool_call_count == 1
    assert session.error_count == 0
    assert session.last_activity_at == before_activity
    assert session.ended_at == before_ended
    assert MCPUsageRecord.objects.filter(session=session).count() == 1


@pytest.mark.django_db
def test_stdio_omitting_session_id_after_revocation_starts_a_new_session(auth_client):
    first = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": "whoami", "params": {}},
        format="json",
    )
    assert first.status_code == 200
    revoked_id = first.data["session_id"]

    assert auth_client.delete(f"/mcp/sessions/{revoked_id}/").status_code == 200

    # Revoking a session invalidates that session ID, not the credential.
    fresh = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "create_dataset",
            "params": {"new_dataset_name": "fresh-session-ds"},
        },
        format="json",
    )
    assert fresh.status_code == 200
    fresh_id = fresh.data["session_id"]
    assert fresh_id != revoked_id
    assert Dataset.no_workspace_objects.filter(name="fresh-session-ds").exists()

    # Naming the revoked session ID is still refused even after a new session starts.
    reused = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": "whoami", "params": {}, "session_id": revoked_id},
        format="json",
    )
    assert reused.status_code == 403
    assert reused.data["code"] == "session_revoked"

    revoked_session = MCPSession.objects.get(id=revoked_id)
    assert revoked_session.status == "revoked"
    assert revoked_session.tool_call_count == 1
    fresh_session = MCPSession.objects.get(id=fresh_id)
    assert fresh_session.status == "active"
    assert fresh_session.tool_call_count == 1


@pytest.mark.django_db
def test_stdio_concurrent_revocation_before_session_lookup_still_refuses(auth_client):
    first = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": "whoami", "params": {}},
        format="json",
    )
    assert first.status_code == 200
    session_id = first.data["session_id"]

    def revoke_during_rate_limit(org_id, tier):
        check_rate_limit(org_id, tier)
        MCPSession.objects.filter(id=session_id).update(
            status="revoked", ended_at=timezone.now()
        )

    with (
        patch(
            "mcp_server.views.transport.check_rate_limit",
            side_effect=revoke_during_rate_limit,
        ),
        patch.object(
            mcp_executor, "execute_sync", wraps=mcp_executor.execute_sync
        ) as exec_spy,
    ):
        second = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "create_dataset",
                "params": {"new_dataset_name": "race-after-revoke"},
                "session_id": session_id,
            },
            format="json",
        )

    assert second.status_code == 403
    assert second.data["code"] == "session_revoked"
    exec_spy.assert_not_called()
    assert not Dataset.no_workspace_objects.filter(name="race-after-revoke").exists()
    session = MCPSession.objects.get(id=session_id)
    assert session.tool_call_count == 1
    assert MCPUsageRecord.objects.filter(session=session).count() == 1


@pytest.mark.django_db(transaction=True)
async def test_streamable_http_revoked_session_is_refused_without_silent_replacement(
    streamable_oauth_client, auth_client, user, workspace
):
    async with streamable_oauth_client() as client:
        first = await client.call_tool(
            "create_dataset", {"new_dataset_name": "http-before-revoke"}
        )
        assert first.isError is False, first
        assert await sync_to_async(
            Dataset.no_workspace_objects.filter(name="http-before-revoke").exists
        )()

        http_session = await sync_to_async(
            lambda: MCPSession.objects.get(user=user, transport="streamable_http")
        )()
        assert http_session.status == "active"
        assert http_session.tool_call_count == 1

        revoked = await sync_to_async(auth_client.delete)(
            f"/mcp/sessions/{http_session.id}/"
        )
        assert revoked.status_code == 200

        await sync_to_async(http_session.refresh_from_db)()
        before_activity = http_session.last_activity_at
        before_ended = http_session.ended_at

        with (
            patch.object(
                mcp_app.executor, "execute", wraps=mcp_app.executor.execute
            ) as exec_spy,
            patch(
                "mcp_server.rate_limiter.check_rate_limit", wraps=check_rate_limit
            ) as rate_spy,
        ):
            second = await client.call_tool(
                "create_dataset", {"new_dataset_name": "http-after-revoke"}
            )

        assert second.isError is True
        assert second.structuredContent["error"]["code"] == "SESSION_REVOKED"
        exec_spy.assert_not_called()
        rate_spy.assert_not_called()
        assert not await sync_to_async(
            Dataset.no_workspace_objects.filter(name="http-after-revoke").exists
        )()
        assert await sync_to_async(_http_session_count)(user) == 1
        await sync_to_async(http_session.refresh_from_db)()
        assert http_session.status == "revoked"
        assert http_session.tool_call_count == 1
        assert http_session.error_count == 0
        assert http_session.last_activity_at == before_activity
        assert http_session.ended_at == before_ended
        assert await sync_to_async(_usage_count)(http_session) == 1

        # After the stateless reuse window expires, the credential can start a
        # fresh HTTP session, while naming the revoked session ID stays refused.
        after_window = before_ended + timedelta(minutes=31)
        with patch.object(timezone, "now", return_value=after_window):
            recovered = await client.call_tool("whoami", {})
        assert recovered.isError is False, recovered
        assert await sync_to_async(_http_session_count)(user) == 2

    connection = await sync_to_async(get_or_create_connection)(
        user, user.organization, workspace
    )
    with pytest.raises(SessionRevokedError):
        await sync_to_async(get_or_create_session)(
            connection, session_id=http_session.id, transport="streamable_http"
        )


@pytest.mark.django_db(transaction=True)
async def test_streamable_http_explicit_revoked_header_refused_with_active_sibling(
    streamable_oauth_client, user, workspace
):
    connection = await sync_to_async(get_or_create_connection)(
        user, user.organization, workspace
    )
    now = timezone.now()
    revoked_session = await sync_to_async(MCPSession.objects.create)(
        connection=connection,
        user=user,
        organization=user.organization,
        workspace=workspace,
        transport="streamable_http",
        status="revoked",
        ended_at=now - timedelta(minutes=5),
    )
    active_session = await sync_to_async(MCPSession.objects.create)(
        connection=connection,
        user=user,
        organization=user.organization,
        workspace=workspace,
        transport="streamable_http",
        status="active",
    )

    # Explicit Mcp-Session-Id naming the revoked session is refused even though
    # a newer active session exists on the same connection.
    async with streamable_oauth_client(
        extra_headers={"Mcp-Session-Id": str(revoked_session.id)}
    ) as client:
        with patch.object(
            mcp_app.executor, "execute", wraps=mcp_app.executor.execute
        ) as exec_spy:
            refused = await client.call_tool("whoami", {})

    assert refused.isError is True
    assert refused.structuredContent["error"]["code"] == "SESSION_REVOKED"
    exec_spy.assert_not_called()
    await sync_to_async(revoked_session.refresh_from_db)()
    await sync_to_async(active_session.refresh_from_db)()
    assert revoked_session.tool_call_count == 0
    assert active_session.tool_call_count == 0

    # A non-UUID Mcp-Session-Id header never crashes and reuses the active session.
    async with streamable_oauth_client(
        extra_headers={"Mcp-Session-Id": "not-a-uuid"}
    ) as client:
        ok = await client.call_tool("whoami", {})
    assert ok.isError is False, ok
    await sync_to_async(active_session.refresh_from_db)()
    assert active_session.tool_call_count == 1


@pytest.mark.django_db
def test_revoked_session_scope_isolation_and_cross_transport_refusal(
    auth_client, user, workspace, other_workspace_member
):
    other_user, other_ws = other_workspace_member
    other_conn = MCPConnection.no_workspace_objects.create(
        user=other_user,
        organization=user.organization,
        workspace=other_ws,
        connection_mode="stdio",
    )
    MCPToolGroupConfig.no_workspace_objects.create(connection=other_conn)
    other_revoked = MCPSession.objects.create(
        connection=other_conn,
        user=other_user,
        organization=user.organization,
        workspace=other_ws,
        transport="stdio",
        status="revoked",
        ended_at=timezone.now(),
    )

    # Another connection's revoked session ID does not disclose session_revoked.
    resp = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": "whoami", "params": {}, "session_id": str(other_revoked.id)},
        format="json",
    )
    assert resp.status_code == 200
    assert resp.data["session_id"] != str(other_revoked.id)
    other_revoked.refresh_from_db()
    assert other_revoked.status == "revoked"
    assert other_revoked.tool_call_count == 0

    # Explicitly naming a revoked HTTP session on the same connection via stdio
    # is also refused rather than silently replaced.
    own_conn = get_or_create_connection(user, user.organization, workspace)
    own_revoked_http = MCPSession.objects.create(
        connection=own_conn,
        user=user,
        organization=user.organization,
        workspace=workspace,
        transport="streamable_http",
        status="revoked",
        ended_at=timezone.now(),
    )
    with pytest.raises(SessionRevokedError):
        get_or_create_session(own_conn, str(own_revoked_http.id), transport="stdio")
