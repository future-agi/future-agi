"""CI-selected shared daily quota and subscription-tier MCP transport tests.

These tests exercise the real internal HTTP endpoint and Streamable HTTP ASGI
transport without ``pytest.mark.e2e`` so standard backend CI shards run them.
"""

import time
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from accounts.models.user import OrgApiKey
from mcp_server import mcp_app, rate_limiter
from mcp_server.constants import RATE_LIMITS
from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig

TOOL_CALL_URL = "/mcp/internal/tool-call/"


def _call_tool(client, tool_name: str, params: dict | None = None):
    return client.post(
        TOOL_CALL_URL,
        {"tool_name": tool_name, "params": params or {}},
        format="json",
    )


def _set_subscription(organization, *, plan: str, legacy_tier: str) -> None:
    from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier

    tier, _ = SubscriptionTier.objects.get_or_create(name=legacy_tier, description="")
    OrganizationSubscription.objects.update_or_create(
        organization=organization,
        defaults={"plan": plan, "subscription_tier": tier},
    )


@pytest.fixture
def quota_protocol_client(user, workspace, monkeypatch):
    @asynccontextmanager
    async def connect(key_workspace=None, key_user=None):
        bound = key_workspace or workspace
        credentials = await sync_to_async(OrgApiKey.objects.create)(
            name="MCP quota transport test",
            api_key=f"mcp-quota-{uuid4().hex}",
            secret_key=uuid4().hex,
            organization_id=bound.organization_id,
            workspace=bound,
            user=key_user or user,
            type="mcp",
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
                yield session

    return connect


@pytest.mark.django_db
def test_internal_disabled_tool_preserves_shared_daily_quota(
    auth_client, mcp_connection, other_workspace_member, seed_call_counts, monkeypatch
):
    monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)
    config = mcp_connection.tool_config
    config.enabled_groups = [g for g in config.enabled_groups if g != "datasets"]
    config.save(update_fields=["enabled_groups"])
    minute, day = seed_call_counts(4999)

    denied = _call_tool(auth_client, "list_datasets")
    assert denied.status_code == 403
    assert "disabled" in denied.json()["error"].lower()
    assert cache.get(minute) is None
    assert cache.get(day) == 4999

    member, other = other_workspace_member
    auth_client.force_authenticate(user=member)
    auth_client.set_workspace(other)
    admitted = _call_tool(auth_client, "whoami")
    assert admitted.status_code == 200
    assert admitted.json()["result"]["data"]["id"] == str(member.id)
    assert cache.get(day) == 5000

    limited = _call_tool(auth_client, "whoami")
    assert limited.status_code == 429
    assert "5000 calls/day" in limited.json()["error"]
    assert cache.get(day) == 5000


@pytest.mark.django_db(transaction=True)
async def test_streamable_disabled_tool_preserves_shared_daily_quota(
    quota_protocol_client,
    user,
    workspace,
    other_workspace_member,
    seed_call_counts,
    monkeypatch,
):
    monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)
    async with quota_protocol_client() as client:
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
        minute, day = seed_call_counts(4999)
        denied = await client.call_tool("list_datasets", {})
        assert denied.isError
        assert denied.structuredContent["error"]["code"] == "FORBIDDEN"
        assert "disabled" in denied.content[0].text.lower()
        assert cache.get(minute) is None
        assert cache.get(day) == 4999

    member, other = other_workspace_member
    async with quota_protocol_client(key_workspace=other, key_user=member) as client:
        admitted = await client.call_tool("whoami", {})
        assert not admitted.isError, admitted
        assert admitted.structuredContent["id"] == str(member.id)
        assert cache.get(day) == 5000

        limited = await client.call_tool("whoami", {})
        assert limited.isError
        assert limited.structuredContent["error"]["code"] == "RATE_LIMITED"
        assert cache.get(day) == 5000


@pytest.mark.requires_ee
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("plan", "legacy_tier", "daily_limit"),
    [
        ("enterprise", "free", 100_000),
        ("enterprise", "custom", 100_000),
        ("free", "basic", 10_000),
        ("free", "free", 5_000),
    ],
    ids=["enterprise-legacy-free", "enterprise-legacy-custom", "basic-10k", "free-5k"],
)
def test_internal_daily_limit_distinguishes_enterprise_from_lower_tiers(
    auth_client, organization, seed_call_counts, user, plan, legacy_tier, daily_limit
):
    _set_subscription(organization, plan=plan, legacy_tier=legacy_tier)
    _, day = seed_call_counts(daily_limit - 1)

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        admitted = _call_tool(auth_client, "whoami")
        assert admitted.status_code == 200
        assert admitted.json()["result"]["data"]["id"] == str(user.id)
        assert cache.get(day) == daily_limit

        limited = _call_tool(auth_client, "whoami")
        assert limited.status_code == 429
        assert f"{daily_limit} calls/day" in limited.json()["error"]
        assert cache.get(day) == daily_limit


@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("plan", "legacy_tier", "daily_limit"),
    [
        ("enterprise", "free", 100_000),
        ("enterprise", "custom", 100_000),
        ("free", "basic", 10_000),
        ("free", "free", 5_000),
    ],
    ids=["enterprise-legacy-free", "enterprise-legacy-custom", "basic-10k", "free-5k"],
)
async def test_streamable_daily_limit_distinguishes_enterprise_from_lower_tiers(
    quota_protocol_client,
    organization,
    seed_call_counts,
    user,
    plan,
    legacy_tier,
    daily_limit,
):
    await sync_to_async(_set_subscription)(
        organization, plan=plan, legacy_tier=legacy_tier
    )
    _, day = seed_call_counts(daily_limit - 1)

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        async with quota_protocol_client() as client:
            admitted = await client.call_tool("whoami", {})
            assert not admitted.isError, admitted
            assert admitted.structuredContent["id"] == str(user.id)
            assert cache.get(day) == daily_limit

            limited = await client.call_tool("whoami", {})
            assert limited.isError
            assert limited.structuredContent["error"]["code"] == "RATE_LIMITED"
            assert (
                f"{daily_limit} calls/day"
                in limited.structuredContent["error"]["message"]
            )
            assert cache.get(day) == daily_limit


@pytest.mark.django_db
def test_self_hosted_internal_transport_allows_calls_beyond_free_caps(
    auth_client, seed_call_counts, user
):
    assert rate_limiter._plan_rate_limit_applies() is False
    minute_key, day_key = seed_call_counts(RATE_LIMITS["free"]["per_day"])
    now = time.time()
    cache.set(
        minute_key,
        [now - i * 0.1 for i in range(RATE_LIMITS["free"]["per_minute"])],
        timeout=120,
    )

    for _ in range(2):
        response = _call_tool(auth_client, "whoami")
        assert response.status_code == 200
        assert response.json()["result"]["data"]["id"] == str(user.id)
    assert cache.get(day_key) == RATE_LIMITS["free"]["per_day"]


@pytest.mark.django_db(transaction=True)
async def test_self_hosted_streamable_transport_allows_calls_beyond_free_caps(
    quota_protocol_client, seed_call_counts, user
):
    assert rate_limiter._plan_rate_limit_applies() is False
    minute_key, day_key = seed_call_counts(RATE_LIMITS["free"]["per_day"])
    now = time.time()
    cache.set(
        minute_key,
        [now - i * 0.1 for i in range(RATE_LIMITS["free"]["per_minute"])],
        timeout=120,
    )

    async with quota_protocol_client() as client:
        for _ in range(2):
            result = await client.call_tool("whoami", {})
            assert not result.isError, result
            assert result.structuredContent["id"] == str(user.id)
    assert cache.get(day_key) == RATE_LIMITS["free"]["per_day"]


@pytest.mark.requires_ee
@pytest.mark.django_db
def test_cloud_internal_transport_enforces_free_minute_and_day_caps(
    auth_client, seed_call_counts
):
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        minute_key, _ = seed_call_counts(0)
        now = time.time()
        cache.set(
            minute_key,
            [now - i * 0.1 for i in range(RATE_LIMITS["free"]["per_minute"])],
            timeout=120,
        )
        minute_limited = _call_tool(auth_client, "whoami")
        assert minute_limited.status_code == 429
        assert "200 calls/minute" in minute_limited.json()["error"]

        seed_call_counts(RATE_LIMITS["free"]["per_day"])
        day_limited = _call_tool(auth_client, "whoami")
        assert day_limited.status_code == 429
        assert "5000 calls/day" in day_limited.json()["error"]
