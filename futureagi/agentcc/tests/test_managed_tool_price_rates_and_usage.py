"""Tests for ManagedToolPriceRate model, pricing sync command, internal feed,
and managed tool usage/settings APIs (tenant isolation, permissions, pagination)."""

from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccToolCall,
    ManagedToolPriceRate,
)
from agentcc.models.managed_tool_price_rate import (
    DEFAULT_MANAGED_TOOL_MARKUP_BPS,
    apply_markup_micros,
    micros_to_usd,
    usd_to_micros,
)
from agentcc.services import config_push, managed_tool_usage
from agentcc.services.managed_tool_price_rates import (
    load_rates_from_json_source,
    resolve_managed_tool_price_rate,
    seed_default_managed_tool_rates,
)
from agentcc.services.managed_tool_pricing import VERIFIED_MANAGED_TOOL_CARDS
from agentcc.tests.test_managed_credits_key_scope import _key_client
from agentcc.tests.test_mcp_credentials_support_session import _support_client
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import sign_in


def _make_org_and_workspace(suffix: str) -> tuple[Organization, Workspace]:
    org = Organization.objects.create(name=f"Org-{suffix}")
    ws = Workspace.objects.create(name=f"WS-{suffix}", organization=org)
    return org, ws


def _make_member(
    org: Organization, workspace: Workspace, email: str, level: int
) -> User:
    user: User = User.objects.create_user(email=email, password="TestPassword123!")
    user.organization = org
    user.save(update_fields=["organization"])
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, level=level, is_active=True
    )
    return user


def _grant_workspace_access(
    user: User, org: Organization, workspace: Workspace
) -> WorkspaceMembership:
    return WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=user, organization=org
        ),
        is_active=True,
    )


def _authed_client(user: User, org: Organization, workspace: Workspace) -> APIClient:
    # Forced authentication skips the authenticator that binds request.organization.
    assert workspace.organization_id == org.pk
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def test_price_rate_micros_and_zero_markup_math():
    assert DEFAULT_MANAGED_TOOL_MARKUP_BPS == 0
    assert usd_to_micros(Decimal("0.004000")) == 4_000
    assert usd_to_micros(None) == 0
    assert usd_to_micros(Decimal("-1.0")) == 0
    assert micros_to_usd(4_000) == Decimal("0.004000")
    assert apply_markup_micros(4_000, 0) == (4_000, 0)
    assert apply_markup_micros(0, 500) == (0, 0)
    assert apply_markup_micros(10_000, 250) == (10_250, 250)


@pytest.mark.django_db
def test_seed_defaults_and_custom_override_and_force():
    first = seed_default_managed_tool_rates()
    assert first["created"] == len(VERIFIED_MANAGED_TOOL_CARDS)
    assert first["updated"] == 0
    assert first["skipped_custom"] == 0
    assert ManagedToolPriceRate.objects.count() == len(VERIFIED_MANAGED_TOOL_CARDS)
    assert all(r.markup_bps == 0 for r in ManagedToolPriceRate.objects.all())

    exa = ManagedToolPriceRate.objects.get(app_id="exa", tool_name="")
    exa.upstream_usd_per_unit = Decimal("0.012000")
    exa.is_custom_override = True
    exa.save()

    second = seed_default_managed_tool_rates(force=False)
    assert second["skipped_custom"] == 1
    exa.refresh_from_db()
    assert exa.upstream_usd_per_unit == Decimal("0.012000")

    forced = seed_default_managed_tool_rates(force=True)
    assert forced["skipped_custom"] == 0
    exa.refresh_from_db()
    assert exa.upstream_usd_per_unit == Decimal("0.004000")
    assert exa.is_custom_override is False


@pytest.mark.django_db
def test_resolve_rate_precedence_and_expiry():
    now = timezone.now()
    ManagedToolPriceRate.objects.create(
        app_id="exa",
        tool_name="",
        unit=ManagedToolPriceRate.Unit.SEARCH,
        upstream_usd_per_unit=Decimal("0.005000"),
        markup_bps=0,
    )
    ManagedToolPriceRate.objects.create(
        app_id="exa",
        tool_name="deep_search",
        unit=ManagedToolPriceRate.Unit.SEARCH,
        upstream_usd_per_unit=Decimal("0.025000"),
        markup_bps=0,
    )
    ManagedToolPriceRate.objects.create(
        app_id="exa",
        tool_name="expired_tool",
        unit=ManagedToolPriceRate.Unit.SEARCH,
        upstream_usd_per_unit=Decimal("0.099000"),
        markup_bps=0,
        price_effective_until=now - timedelta(hours=1),
    )

    override = resolve_managed_tool_price_rate("exa", "deep_search", now=now)
    assert override is not None
    assert override.source == "db_tool_override"
    assert override.billed_micros == 25_000

    fallback = resolve_managed_tool_price_rate("exa", "expired_tool", now=now)
    assert fallback is not None
    assert fallback.source == "db_default"
    assert fallback.billed_micros == 5_000

    builtin = resolve_managed_tool_price_rate("firecrawl", now=now)
    assert builtin is not None
    assert builtin.source == "code_default"
    assert builtin.markup_bps == 0
    assert resolve_managed_tool_price_rate("nonexistent-vendor", now=now) is None


@pytest.mark.django_db
def test_sync_command_from_json_and_ssrf_refusal(tmp_path: Path):
    feed = tmp_path / "rates.json"
    past = (timezone.now() - timedelta(days=1)).isoformat()
    feed.write_text(
        json.dumps(
            {
                "rates": [
                    {
                        "app_id": "exa",
                        "tool_name": "neural_search",
                        "unit": "search",
                        "upstream_usd_per_unit": "0.009000",
                        "markup_bps": 0,
                        "price_effective_until": past,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    call_command("sync_managed_tool_pricing", "--from-json", str(feed))
    row = ManagedToolPriceRate.objects.get(app_id="exa", tool_name="neural_search")
    assert row.upstream_micros_per_unit == 9_000
    assert row.billed_micros_per_unit == 9_000

    with pytest.raises(ValueError, match="Refused pricing feed host"):
        load_rates_from_json_source("http://169.254.169.254/latest/meta-data/")

    with pytest.raises(ValueError, match="Refused private or link-local"):
        load_rates_from_json_source("http://127.0.0.1:8000/rates.json")

    with pytest.raises(CommandError):
        call_command(
            "sync_managed_tool_pricing",
            "--from-json",
            "http://localhost:8000/rates.json",
        )


@pytest.mark.django_db
@override_settings(AGENTCC_MCP_DJANGO_SECRET="internal-test-secret-xyz")
def test_internal_tool_price_rates_endpoint_auth_and_overrides():
    ManagedToolPriceRate.objects.create(
        app_id="exa",
        tool_name="custom_op",
        unit=ManagedToolPriceRate.Unit.SEARCH,
        upstream_usd_per_unit=Decimal("0.015000"),
        markup_bps=0,
    )
    client = APIClient()

    unauth = client.get("/agentcc/internal/mcp/tool-price-rates/")
    assert unauth.status_code == 401

    wrong = client.get(
        "/agentcc/internal/mcp/tool-price-rates/",
        HTTP_X_AGENTCC_MCP_INTERNAL="wrong-secret",
    )
    assert wrong.status_code == 401

    ok = client.get(
        "/agentcc/internal/mcp/tool-price-rates/",
        HTTP_X_AGENTCC_MCP_INTERNAL="internal-test-secret-xyz",
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["schema"] == "tool-price-card-v1"
    assert body["count"] == len(VERIFIED_MANAGED_TOOL_CARDS) + 1
    override_cards = [
        c
        for c in body["cards"]
        if c["app_id"] == "exa" and c["tool_name"] == "custom_op"
    ]
    assert len(override_cards) == 1
    assert override_cards[0]["billed_micros"] == 15_000
    assert override_cards[0]["markup_bps"] == 0


@pytest.mark.django_db
def test_managed_tool_usage_pagination_booking_and_tenant_isolation(monkeypatch):
    org_a, ws_a = _make_org_and_workspace("usage-a")
    org_b, ws_b = _make_org_and_workspace("usage-b")
    user_a = _make_member(org_a, ws_a, "owner-a@example.com", Level.OWNER)
    user_b = _make_member(org_b, ws_b, "owner-b@example.com", Level.OWNER)

    key_a = AgentccAPIKey.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        name="key-a",
        key_prefix="sk-a",
        key_hash="hash-a-" + uuid.uuid4().hex,
        gateway_key_id="gw-key-a",
    )
    key_b = AgentccAPIKey.no_workspace_objects.create(
        organization=org_b,
        workspace=ws_b,
        name="key-b",
        key_prefix="sk-b",
        key_hash="hash-b-" + uuid.uuid4().hex,
        gateway_key_id="gw-key-b",
    )

    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    AgentccToolCall.objects.create(
        organization=org_a,
        event_id="evt-a-1",
        tool_call_id="tc-a-1",
        api_key_id=key_a.gateway_key_id,
        server_id="exa",
        tool="web_search",
        billing_mode=AgentccToolCall.BillingMode.MANAGED,
        credential_type="managed",
        billed_cost_micros=4_000,
        cost_source="price_card",
        started_at=t0,
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        request_id="req-a-2",
        started_at=t0 + timedelta(seconds=5),
        metadata={
            "tool_settlement_id": "tool:a-2",
            "tool_capability": "scrape_page",
            "tool_vendor": "firecrawl",
            "tool_cost_usd": "0.002000",
            "tool_cost_source": "price_card",
        },
    )
    AgentccToolCall.objects.create(
        organization=org_b,
        event_id="evt-b-secret",
        tool_call_id="tc-b-1",
        api_key_id=key_b.gateway_key_id,
        server_id="exa",
        tool="secret_search",
        billing_mode=AgentccToolCall.BillingMode.MANAGED,
        credential_type="managed",
        billed_cost_micros=9_000,
        cost_source="price_card",
        started_at=t0 + timedelta(seconds=2),
    )

    monkeypatch.setattr(
        managed_tool_usage, "is_booked", lambda keys: {"evt-a-1"} & set(keys)
    )

    client_a = _authed_client(user_a, org_a, ws_a)
    page1 = client_a.get(f"/agentcc/managed-tools/usage/?workspace={ws_a.pk}&limit=1")
    assert page1.status_code == 200
    body1 = page1.json()
    assert len(body1["results"]) == 1
    assert body1["results"][0]["idempotency_key"] == "evt-a-1"
    assert body1["results"][0]["status"] == "booked"
    assert body1["results"][0]["cost_usd"] == "0.004000"
    assert body1["next_cursor"] is not None

    page2 = client_a.get(
        f"/agentcc/managed-tools/usage/?workspace={ws_a.pk}&limit=10&cursor={body1['next_cursor']}"
    )
    assert page2.status_code == 200
    body2 = page2.json()
    assert [r["idempotency_key"] for r in body2["results"]] == ["tool:a-2"]
    assert body2["results"][0]["status"] == "pending"
    assert body2["next_cursor"] is None

    cross = client_a.get(f"/agentcc/managed-tools/usage/?workspace={ws_b.pk}")
    assert cross.status_code == 404

    bad_cursor = client_a.get(
        f"/agentcc/managed-tools/usage/?workspace={ws_a.pk}&cursor=not-valid"
    )
    assert bad_cursor.status_code == 400
    bad_limit = client_a.get(
        f"/agentcc/managed-tools/usage/?workspace={ws_a.pk}&limit=999"
    )
    assert bad_limit.status_code == 400

    client_b = _authed_client(user_b, org_b, ws_b)
    peer_resp = client_b.get(f"/agentcc/managed-tools/usage/?workspace={ws_b.pk}")
    assert peer_resp.status_code == 200
    assert [r["idempotency_key"] for r in peer_resp.json()["results"]] == [
        "evt-b-secret"
    ]

    assert managed_tool_usage.usage_page(None, ws_a).rows == []


@pytest.mark.django_db
def test_managed_tool_settings_permissions_updates_and_isolation():
    org_a, ws_a = _make_org_and_workspace("settings-a")
    org_b, ws_b = _make_org_and_workspace("settings-b")
    admin_a = _make_member(org_a, ws_a, "admin-a@example.com", Level.ADMIN)
    member_a = _make_member(org_a, ws_a, "member-a@example.com", Level.MEMBER)
    _grant_workspace_access(member_a, org_a, ws_a)

    admin_client = _authed_client(admin_a, org_a, ws_a)
    member_client = _authed_client(member_a, org_a, ws_a)

    read_default = member_client.get(
        f"/agentcc/managed-tools/settings/?workspace={ws_a.pk}"
    )
    assert read_default.status_code == 200
    assert read_default.json() == {
        "workspace_id": str(ws_a.pk),
        "org_enabled": True,
        "workspace_override": None,
        "enabled": True,
    }

    denied = member_client.put(
        f"/agentcc/managed-tools/settings/?workspace={ws_a.pk}",
        {"enabled": False},
        format="json",
    )
    assert denied.status_code == 403

    updated = admin_client.put(
        f"/agentcc/managed-tools/settings/?workspace={ws_a.pk}",
        {"enabled": False, "workspace_override": True},
        format="json",
    )
    assert updated.status_code == 200
    assert updated.json() == {
        "workspace_id": str(ws_a.pk),
        "org_enabled": False,
        "workspace_override": True,
        "enabled": True,
    }
    assert (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org_a, is_active=True, deleted=False
        ).count()
        == 1
    )

    cleared = admin_client.put(
        f"/agentcc/managed-tools/settings/?workspace={ws_a.pk}",
        {"workspace_override": None},
        format="json",
    )
    assert cleared.status_code == 200
    assert cleared.json()["workspace_override"] is None
    assert cleared.json()["enabled"] is False

    unknown = admin_client.put(
        f"/agentcc/managed-tools/settings/?workspace={ws_a.pk}",
        {"bogus": True},
        format="json",
    )
    assert unknown.status_code == 400

    cross = admin_client.put(
        f"/agentcc/managed-tools/settings/?workspace={ws_b.pk}",
        {"enabled": True},
        format="json",
    )
    assert cross.status_code == 404


def _active_config(org: Organization) -> AgentccOrgConfig:
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )


def _put_switch(client: APIClient, workspace: Workspace, body: dict, on_commit):
    """PUT the switch and run its on-commit push against a recording gateway."""
    gateway = MagicMock()
    with (
        patch.object(config_push, "get_gateway_client", return_value=gateway),
        on_commit(execute=True),
    ):
        response = client.put(
            f"/agentcc/managed-tools/settings/?workspace={workspace.pk}",
            body,
            format="json",
        )
    return response, gateway


@pytest.mark.django_db
def test_managed_tools_switch_is_stored_under_tools_and_pushed_alone(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_workspace("switch-push")
    admin = _make_member(org, ws, "switch-push@example.com", Level.ADMIN)
    other_sections = {
        "capabilities": {"search": {"pinned": {"note": "stored-only-value"}}},
        "policy": {"zdr_required": True},
    }
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        tool_policy={"deny": ["shell"]},
        tools=other_sections,
    )

    response, gateway = _put_switch(
        _authed_client(admin, org, ws),
        ws,
        {"enabled": False, "workspace_override": True},
        django_capture_on_commit_callbacks,
    )

    assert response.status_code == 200, response.content
    switch = {"enabled": False, "workspaces": {str(ws.pk): True}}
    active = _active_config(org)
    assert active.version == 2
    assert active.tool_policy == {"deny": ["shell"]}
    assert active.tools == {**other_sections, "managed": switch}
    config_push.validate_org_config(active)

    gateway.set_org_config.assert_called_once()
    pushed_org, pushed = gateway.set_org_config.call_args.args
    assert pushed_org == str(org.pk)
    assert pushed["meta"]["version"] == 2
    assert pushed["tools"] == {"managed": switch}
    assert pushed["tool_policy"] == {"deny": ["shell"]}
    assert "stored-only-value" not in json.dumps(pushed)


@pytest.mark.django_db
def test_managed_tools_switch_moves_out_of_tool_policy_on_write(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_workspace("switch-legacy")
    admin = _make_member(org, ws, "switch-legacy@example.com", Level.ADMIN)
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        tool_policy={"managed": {"enabled": False}, "deny": ["shell"]},
    )
    client = _authed_client(admin, org, ws)

    before = client.get(f"/agentcc/managed-tools/settings/?workspace={ws.pk}")
    assert before.json()["org_enabled"] is False

    response, gateway = _put_switch(
        client, ws, {"workspace_override": True}, django_capture_on_commit_callbacks
    )

    assert response.status_code == 200, response.content
    assert response.json() == {
        "workspace_id": str(ws.pk),
        "org_enabled": False,
        "workspace_override": True,
        "enabled": True,
    }
    switch = {"enabled": False, "workspaces": {str(ws.pk): True}}
    active = _active_config(org)
    assert active.tool_policy == {"deny": ["shell"]}
    assert active.tools == {"managed": switch}
    pushed = gateway.set_org_config.call_args.args[1]
    assert pushed["tools"] == {"managed": switch}
    assert pushed["tool_policy"] == {"deny": ["shell"]}


@pytest.mark.django_db
def test_managed_tools_switch_refused_by_the_gateway_contract_changes_nothing(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_workspace("switch-refused")
    admin = _make_member(org, ws, "switch-refused@example.com", Level.ADMIN)
    before = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        mcp={"guardrails": {"custom_patterns": []}},
    )

    response, gateway = _put_switch(
        _authed_client(admin, org, ws),
        ws,
        {"enabled": False},
        django_capture_on_commit_callbacks,
    )

    assert response.status_code == 400
    assert "mcp.guardrails.custom_patterns" in response.json()["message"]
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=org)
    assert [(row.pk, row.is_active) for row in versions] == [(before.pk, True)]
    assert _active_config(org).tools == {}
    gateway.set_org_config.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "tools", "tool_policy"),
    [
        (
            {"tool_policy": {"managed": {"enabled": False}, "deny": ["shell"]}},
            {"managed": {"enabled": False}},
            {"deny": ["shell"]},
        ),
        (
            {
                "tools": {"managed": {"enabled": True}},
                "tool_policy": {"managed": {"enabled": False}},
            },
            {"managed": {"enabled": True}},
            {},
        ),
        ({"tools": {"policy": {"zdr_required": True}}}, None, {}),
    ],
    ids=["legacy-only", "tools-wins", "no-switch"],
)
def test_pushed_payload_carries_only_the_managed_tools_switch(
    stored, tools, tool_policy
):
    org, _ws = _make_org_and_workspace("switch-payload")
    config = AgentccOrgConfig(organization=org, **copy.deepcopy(stored))

    config_push.validate_org_config(config)
    payload = config_push._build_payload(str(org.pk), config)

    assert payload.get("tools") == tools
    assert payload["tool_policy"] == tool_policy
    assert {name: getattr(config, name) for name in stored} == stored


@pytest.mark.django_db
def test_workspace_member_cannot_read_another_workspace_usage_or_settings(monkeypatch):
    org, ws_a = _make_org_and_workspace("ws-scope")
    ws_b = Workspace.objects.create(name="WS-ws-scope-b", organization=org)
    member = _make_member(org, ws_a, "scoped-member@example.com", Level.MEMBER)
    _grant_workspace_access(member, org, ws_a)

    key_b = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        workspace=ws_b,
        name="key-ws-b",
        key_prefix="sk-wb",
        key_hash="hash-wb-" + uuid.uuid4().hex,
        gateway_key_id="gw-key-ws-b",
    )
    AgentccToolCall.objects.create(
        organization=org,
        event_id="evt-ws-b-only",
        tool_call_id="tc-ws-b-1",
        api_key_id=key_b.gateway_key_id,
        server_id="exa",
        tool="web_search",
        billing_mode=AgentccToolCall.BillingMode.MANAGED,
        credential_type="managed",
        billed_cost_micros=7_000,
        cost_source="price_card",
        started_at=datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(managed_tool_usage, "is_booked", lambda keys: set(keys))

    client = _authed_client(member, org, ws_a)

    own_usage = client.get(f"/agentcc/managed-tools/usage/?workspace={ws_a.pk}")
    assert own_usage.status_code == 200
    assert own_usage.json()["results"] == []
    own_settings = client.get(f"/agentcc/managed-tools/settings/?workspace={ws_a.pk}")
    assert own_settings.status_code == 200
    assert own_settings.json()["workspace_id"] == str(ws_a.pk)

    other_usage = client.get(f"/agentcc/managed-tools/usage/?workspace={ws_b.pk}")
    other_settings = client.get(f"/agentcc/managed-tools/settings/?workspace={ws_b.pk}")
    assert other_usage.status_code == 404
    assert other_settings.status_code == 404
    assert "evt-ws-b-only" not in other_usage.content.decode()
    assert str(ws_b.pk) not in other_settings.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("key_type", "other_workspace_status", "own_write_status"),
    [("user", 403, 403), ("system", 200, 200)],
)
def test_a_workspace_key_reads_and_sets_only_its_own_workspace(
    key_type: str, other_workspace_status: int, own_write_status: int
) -> None:
    """A workspace key can only read its workspace. A system key can update both."""
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    key = make_key(org, owner, key_type=key_type, user=owner)
    other = Workspace.no_workspace_objects.create(
        name="Other workspace", organization=org, created_by=owner, is_active=True
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    def statuses(workspace_id):
        settings_url = f"/agentcc/managed-tools/settings/?workspace={workspace_id}"
        try:
            return [
                client.get(
                    f"/agentcc/managed-tools/usage/?workspace={workspace_id}"
                ).status_code,
                client.get(settings_url).status_code,
                client.put(
                    settings_url, {"workspace_override": False}, format="json"
                ).status_code,
            ]
        finally:
            clear_workspace_context()

    assert statuses(other.pk) == [other_workspace_status] * 3
    assert statuses(key.workspace_id) == [200, 200, own_write_status]


def _assert_settings_write_refused(
    client: APIClient, workspace: Workspace, code: str
) -> None:
    org = workspace.organization
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        tools={"managed": {"enabled": True}},
    )
    versions = AgentccOrgConfig._base_manager.filter(organization=org).order_by("pk")
    before = list(versions.values())
    url = f"/agentcc/managed-tools/settings/?workspace={workspace.pk}"
    assert client.get(url).status_code == 200

    with patch.object(
        managed_tool_usage,
        "apply_settings_change",
        wraps=managed_tool_usage.apply_settings_change,
    ) as save:
        response = client.put(
            url, {"enabled": False, "workspace_override": True}, format="json"
        )

    assert response.status_code == 403, response.content
    assert response.json()["code"] == code
    save.assert_not_called()
    assert list(versions.values()) == before


@pytest.mark.django_db
@pytest.mark.parametrize("level", [Level.OWNER, Level.ADMIN])
@pytest.mark.parametrize(
    ("kind", "bound", "code"),
    [
        ("user", True, "permission_denied"),
        ("mcp", True, "permission_denied"),
        ("mcp", False, "mcp_key_route_refused"),
    ],
)
def test_restricted_keys_cannot_change_managed_tool_settings(
    level: int, kind: str, bound: bool, code: str
) -> None:
    org, ws = _make_org_and_workspace("settings-key")
    admin = add_user(org, level=level)
    client = _key_client(admin, ws, kind=kind, bound=bound)
    _assert_settings_write_refused(client, ws, code)


@pytest.mark.django_db
@pytest.mark.parametrize("level", [Level.MEMBER, Level.VIEWER])
def test_managed_tool_settings_require_an_org_admin_even_with_a_writable_seat(
    level: int,
) -> None:
    org, ws = _make_org_and_workspace("settings-role")
    user = add_user(org, level=level)
    _grant_workspace_access(user, org, ws)
    client = sign_in(user, workspace=ws)
    _assert_settings_write_refused(client, ws, "permission_denied")


@pytest.mark.django_db
@pytest.mark.parametrize("level", [Level.OWNER, Level.MEMBER])
def test_support_can_read_but_cannot_change_managed_tool_settings(level: int) -> None:
    org, ws = _make_org_and_workspace("settings-support")
    user = add_user(org, level=level)
    _grant_workspace_access(user, org, ws)
    client = _support_client(user, ws)
    _assert_settings_write_refused(client, ws, "support_session")


@pytest.mark.django_db
@pytest.mark.parametrize("level", [Level.OWNER, Level.ADMIN])
@pytest.mark.parametrize("credential", ["session", "system"])
def test_credit_admin_can_change_managed_tool_settings(
    level: int, credential: str
) -> None:
    org, ws = _make_org_and_workspace("settings-admin")
    admin = add_user(org, level=level)
    if credential == "session":
        client = sign_in(admin, workspace=ws)
    else:
        client = _key_client(None, ws, kind="system")

    response = client.put(
        f"/agentcc/managed-tools/settings/?workspace={ws.pk}",
        {"enabled": False, "workspace_override": True},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert _active_config(org).tools["managed"] == {
        "enabled": False,
        "workspaces": {str(ws.pk): True},
    }


@pytest.mark.django_db
def test_managed_tool_usage_filters_by_from_time_query_param(monkeypatch):
    org, ws = _make_org_and_workspace("usage-from-time")
    user = _make_member(org, ws, "owner-time@example.com", Level.OWNER)
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        name="key-time",
        key_prefix="sk-t",
        key_hash="hash-time-" + uuid.uuid4().hex,
        gateway_key_id="gw-key-time",
    )

    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    for idx, offset in enumerate((0, 60, 120)):
        AgentccToolCall.objects.create(
            organization=org,
            event_id=f"evt-time-{idx}",
            tool_call_id=f"tc-time-{idx}",
            api_key_id=key.gateway_key_id,
            server_id="exa",
            tool="web_search",
            billing_mode=AgentccToolCall.BillingMode.MANAGED,
            credential_type="managed",
            billed_cost_micros=4_000,
            cost_source="price_card",
            started_at=t0 + timedelta(seconds=offset),
        )
    monkeypatch.setattr(managed_tool_usage, "is_booked", lambda keys: set())

    client = _authed_client(user, org, ws)
    # Generated OpenAPI clients send `from_time` (serializer source="from").
    resp = client.get(
        f"/agentcc/managed-tools/usage/?workspace={ws.pk}"
        "&from_time=2026-12-17T10:00:30Z&to=2026-12-17T10:01:30Z"
    )
    assert resp.status_code == 200
    assert [r["idempotency_key"] for r in resp.json()["results"]] == ["evt-time-1"]

    bad_from = client.get(
        f"/agentcc/managed-tools/usage/?workspace={ws.pk}&from_time=not-a-timestamp"
    )
    assert bad_from.status_code == 400


@pytest.mark.django_db
def test_seed_defaults_preserves_every_catalog_unit_including_diffbot_credit():
    from django.core.exceptions import ValidationError as DjangoValidationError

    from agentcc.services.managed_tool_pricing import (
        VERIFIED_MANAGED_TOOL_CARDS,
        sync_managed_tool_rates,
    )

    seed_default_managed_tool_rates()
    by_app = {
        row.app_id: row.unit
        for row in ManagedToolPriceRate.objects.filter(tool_name="")
    }
    for card in VERIFIED_MANAGED_TOOL_CARDS:
        assert by_app[card.app_id] == card.unit
    assert by_app["diffbot"] == ManagedToolPriceRate.Unit.CREDIT

    with pytest.raises(DjangoValidationError):
        sync_managed_tool_rates(
            [
                {
                    "app_id": "unknown-unit-app",
                    "tool_name": "",
                    "unit": "bogus_unit",
                    "upstream_usd_per_unit": Decimal("0.001000"),
                    "markup_bps": 0,
                }
            ]
        )


@pytest.mark.django_db
def test_resolved_rate_enforces_max_usd_per_call_in_settlement():
    from agentcc.services.managed_tool_pricing import resolve_managed_tool_rate

    ManagedToolPriceRate.objects.update_or_create(
        app_id="exa",
        tool_name="deep_search",
        defaults={
            "unit": ManagedToolPriceRate.Unit.SEARCH,
            "upstream_usd_per_unit": Decimal("0.010000"),
            "markup_bps": 1000,
            "max_usd_per_call": Decimal("0.015000"),
            "is_active": True,
        },
    )

    resolved = resolve_managed_tool_rate("exa", "deep_search")
    assert resolved is not None
    assert resolved.source == "db_tool_override"
    assert resolved.max_usd_per_call == "0.015000"
    assert resolved.max_micros_per_call == 15_000

    # Two units uncapped would be 20_000 upstream micros; ceiling caps upstream to 15_000.
    costs = resolved.compute_call_costs(units=2)
    assert costs["upstream_cost_micros"] == 15_000
    assert costs["billed_cost_micros"] == 16_500
    assert costs["markup_micros"] == 1_500

    # Single unit (10_000) stays below the 15_000 ceiling.
    single = resolved.compute_call_costs(units=1)
    assert single["upstream_cost_micros"] == 10_000
    assert single["billed_cost_micros"] == 11_000

    # End-to-end Django settlement backstop respects max_usd_per_call when units=2.
    from types import SimpleNamespace
    from unittest.mock import patch

    from ee.usage.services import tool_credit_settlement

    org, ws = _make_org_and_workspace("settlement-cap")
    with (
        patch.object(
            tool_credit_settlement,
            "consume_scoped_credits",
            return_value={
                "applied_micros": 16_500,
                "remainder_micros": 0,
                "idempotent_replay": False,
            },
        ) as mock_consume,
        patch.object(
            tool_credit_settlement.managed_credits,
            "settle_spend",
            return_value=(SimpleNamespace(pk="entry-cap-1"), True),
        ) as mock_settle,
    ):
        settled = tool_credit_settlement.settle_managed_tool_call(
            org,
            event_id="evt-cap-units-2",
            app_id="exa",
            tool_name="deep_search",
            credential_type="managed_vendor",
            succeeded=True,
            units=2,
            workspace_id=str(ws.pk),
        )
    assert settled.upstream_cost_micros == 15_000
    assert settled.billed_cost_micros == 16_500
    assert settled.markup_micros == 1_500
    assert settled.charged_micros == 16_500
    mock_consume.assert_called_once()
    assert mock_consume.call_args.kwargs["amount_micros"] == 16_500
    assert mock_settle.call_count <= 1
