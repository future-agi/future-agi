"""Workspace-scoped 24h traffic aggregation for gateway provider status reads."""

import datetime
import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.request_log import AgentccRequestLog
from agentcc.views.gateway import AgentccGatewayViewSet
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

PROVIDERS_PATH = "/agentcc/gateways/default/providers/"

pytestmark = pytest.mark.django_db


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"prov-stats-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Provider Stats User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=ws,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _provider(organization, provider_name: str, *, workspace=None):
    clear_workspace_context()
    cred = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=provider_name,
        display_name=provider_name,
        encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-test"}),
        api_format="openai",
        models_list=["gpt-4o"],
        is_active=True,
    )
    if workspace is None and cred.workspace_id is not None:
        AgentccProviderCredential.no_workspace_objects.filter(pk=cred.pk).update(
            workspace=None
        )
        cred.refresh_from_db()
    return cred


def _log(
    organization,
    *,
    workspace,
    provider: str,
    latency_ms: int,
    is_error: bool = False,
    started_at=None,
    deleted: bool = False,
):
    clear_workspace_context()
    row = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id=f"req-{uuid.uuid4().hex[:10]}",
        model="gpt-4o",
        provider=provider,
        latency_ms=latency_ms,
        is_error=is_error,
        status_code=500 if is_error else 200,
        started_at=started_at or timezone.now(),
    )
    updates: dict[str, object] = {}
    if workspace is None and row.workspace_id is not None:
        updates["workspace"] = None
    if deleted:
        updates["deleted"] = True
    if updates:
        AgentccRequestLog.all_objects.filter(pk=row.pk).update(**updates)
        row.refresh_from_db()
    return row


def _get_providers(
    user,
    *,
    organization,
    workspace,
    no_workspace_access: bool = False,
):
    clear_workspace_context()
    request = APIRequestFactory().get(PROVIDERS_PATH)
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        request.no_workspace_access = True
    force_authenticate(request, user=user)
    mock_client = MagicMock()
    mock_client.provider_health.return_value = {"providers": []}
    with patch("agentcc.views.gateway.get_gateway_client", return_value=mock_client):
        response = AgentccGatewayViewSet.as_view({"get": "providers"})(
            request, pk="default"
        )
    assert response.status_code == status.HTTP_200_OK, response.data
    return {item["name"]: item for item in response.data["result"]["providers"]}


@pytest.fixture
def provider_workspaces(organization, user, workspace):
    ws_a = Workspace.no_workspace_objects.create(
        name="Gateway Summary WS A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Gateway Summary WS B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Gateway Summary Other Org")
    other_org_ws = Workspace.no_workspace_objects.create(
        name="Gateway Summary Other Org WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return workspace, ws_a, ws_b, other_org, other_org_ws


def test_workspace_summary_excludes_other_workspaces_traffic(
    organization, provider_workspaces
):
    default_ws, ws_a, ws_b, other_org, other_org_ws = provider_workspaces
    member_a = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (ws_a,))
    member_b = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (ws_b,))

    _provider(organization, "shared-openai", workspace=None)
    _provider(organization, "ws-a-provider", workspace=ws_a)
    _provider(organization, "ws-b-provider", workspace=ws_b)

    now = timezone.now()
    stale = now - datetime.timedelta(hours=30)

    # Traffic for shared org provider across workspaces, plus deleted/stale/foreign rows
    _log(organization, workspace=ws_a, provider="shared-openai", latency_ms=100)
    _log(
        organization,
        workspace=ws_a,
        provider="shared-openai",
        latency_ms=200,
        is_error=True,
    )
    _log(
        organization,
        workspace=ws_a,
        provider="shared-openai",
        latency_ms=999,
        is_error=True,
        deleted=True,
    )
    _log(
        organization,
        workspace=ws_a,
        provider="shared-openai",
        latency_ms=999,
        is_error=True,
        started_at=stale,
    )
    _log(organization, workspace=ws_b, provider="shared-openai", latency_ms=500)
    _log(organization, workspace=ws_b, provider="shared-openai", latency_ms=700)
    _log(organization, workspace=ws_b, provider="shared-openai", latency_ms=600)
    _log(organization, workspace=default_ws, provider="shared-openai", latency_ms=800)
    _log(organization, workspace=None, provider="shared-openai", latency_ms=900)
    _log(other_org, workspace=other_org_ws, provider="shared-openai", latency_ms=1000)

    # Same provider name receiving traffic from another workspace
    _log(organization, workspace=ws_a, provider="ws-a-provider", latency_ms=120)
    _log(
        organization,
        workspace=ws_b,
        provider="ws-a-provider",
        latency_ms=900,
        is_error=True,
    )
    _log(organization, workspace=ws_b, provider="ws-b-provider", latency_ms=300)
    _log(
        organization,
        workspace=ws_a,
        provider="ws-b-provider",
        latency_ms=400,
        is_error=True,
    )

    stats_a = _get_providers(member_a, organization=organization, workspace=ws_a)
    assert stats_a["shared-openai"]["request_count"] == 2
    assert stats_a["shared-openai"]["avg_latency"] == 150.0
    assert stats_a["shared-openai"]["error_rate"] == 50.0
    assert stats_a["ws-a-provider"]["request_count"] == 1
    assert stats_a["ws-a-provider"]["avg_latency"] == 120.0
    assert stats_a["ws-a-provider"]["error_rate"] == 0.0
    if "ws-b-provider" in stats_a:
        assert stats_a["ws-b-provider"]["request_count"] == 0
        assert stats_a["ws-b-provider"]["avg_latency"] == 0
        assert stats_a["ws-b-provider"]["error_rate"] == 0

    stats_b = _get_providers(member_b, organization=organization, workspace=ws_b)
    assert stats_b["shared-openai"]["request_count"] == 3
    assert stats_b["shared-openai"]["avg_latency"] == 600.0
    assert stats_b["shared-openai"]["error_rate"] == 0.0
    assert stats_b["ws-b-provider"]["request_count"] == 1
    assert stats_b["ws-b-provider"]["avg_latency"] == 300.0
    assert stats_b["ws-b-provider"]["error_rate"] == 0.0
    if "ws-a-provider" in stats_b:
        assert stats_b["ws-a-provider"]["request_count"] == 0
        assert stats_b["ws-a-provider"]["avg_latency"] == 0
        assert stats_b["ws-a-provider"]["error_rate"] == 0


def test_default_workspace_includes_legacy_null_logs_and_excludes_siblings(
    organization, provider_workspaces
):
    default_ws, ws_a, _ws_b, _other_org, _other_org_ws = provider_workspaces
    default_member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (default_ws,)
    )
    member_a = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (ws_a,))

    _provider(organization, "shared-openai", workspace=None)
    _provider(organization, "default-provider", workspace=default_ws)

    _log(organization, workspace=default_ws, provider="shared-openai", latency_ms=100)
    _log(
        organization,
        workspace=None,
        provider="shared-openai",
        latency_ms=300,
        is_error=True,
    )
    _log(organization, workspace=ws_a, provider="shared-openai", latency_ms=900)

    _log(
        organization, workspace=default_ws, provider="default-provider", latency_ms=200
    )
    _log(organization, workspace=None, provider="default-provider", latency_ms=400)
    _log(
        organization,
        workspace=ws_a,
        provider="default-provider",
        latency_ms=950,
        is_error=True,
    )

    default_stats = _get_providers(
        default_member, organization=organization, workspace=default_ws
    )
    assert default_stats["shared-openai"]["request_count"] == 2
    assert default_stats["shared-openai"]["avg_latency"] == 200.0
    assert default_stats["shared-openai"]["error_rate"] == 50.0
    assert default_stats["default-provider"]["request_count"] == 2
    assert default_stats["default-provider"]["avg_latency"] == 300.0
    assert default_stats["default-provider"]["error_rate"] == 0.0

    ws_a_stats = _get_providers(member_a, organization=organization, workspace=ws_a)
    assert ws_a_stats["shared-openai"]["request_count"] == 1
    assert ws_a_stats["shared-openai"]["avg_latency"] == 900.0
    assert ws_a_stats["shared-openai"]["error_rate"] == 0.0


def test_admin_without_workspace_scopes_workspace_and_org_providers(
    organization, provider_workspaces
):
    default_ws, ws_a, ws_b, other_org, other_org_ws = provider_workspaces
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

    _provider(organization, "shared-openai", workspace=None)
    _provider(organization, "ws-a-provider", workspace=ws_a)
    _provider(organization, "default-provider", workspace=default_ws)

    # Org-level provider receives weighted traffic across workspaces.
    _log(organization, workspace=ws_a, provider="shared-openai", latency_ms=100)
    _log(organization, workspace=ws_b, provider="shared-openai", latency_ms=200)
    _log(organization, workspace=ws_b, provider="shared-openai", latency_ms=200)
    _log(
        organization,
        workspace=None,
        provider="shared-openai",
        latency_ms=300,
        is_error=True,
    )
    _log(other_org, workspace=other_org_ws, provider="shared-openai", latency_ms=1000)

    # Workspace A provider counts only ws_a traffic even for an org admin.
    _log(organization, workspace=ws_a, provider="ws-a-provider", latency_ms=150)
    _log(
        organization,
        workspace=ws_b,
        provider="ws-a-provider",
        latency_ms=900,
        is_error=True,
    )
    _log(
        organization,
        workspace=None,
        provider="ws-a-provider",
        latency_ms=900,
        is_error=True,
    )

    # Default-workspace provider counts default_ws + legacy null-workspace traffic only.
    _log(
        organization, workspace=default_ws, provider="default-provider", latency_ms=100
    )
    _log(organization, workspace=None, provider="default-provider", latency_ms=300)
    _log(
        organization,
        workspace=ws_b,
        provider="default-provider",
        latency_ms=900,
        is_error=True,
    )

    stats = _get_providers(admin, organization=organization, workspace=None)
    assert stats["shared-openai"]["request_count"] == 4
    assert stats["shared-openai"]["avg_latency"] == 200.0
    assert stats["shared-openai"]["error_rate"] == 25.0

    assert stats["ws-a-provider"]["request_count"] == 1
    assert stats["ws-a-provider"]["avg_latency"] == 150.0
    assert stats["ws-a-provider"]["error_rate"] == 0.0

    assert stats["default-provider"]["request_count"] == 2
    assert stats["default-provider"]["avg_latency"] == 200.0
    assert stats["default-provider"]["error_rate"] == 0.0


def test_member_without_workspace_and_no_workspace_access_read_zero_traffic(
    organization, provider_workspaces
):
    _default_ws, ws_a, _ws_b, _other_org, _other_org_ws = provider_workspaces
    member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

    _provider(organization, "shared-openai", workspace=None)
    _log(
        organization,
        workspace=ws_a,
        provider="shared-openai",
        latency_ms=250,
        is_error=True,
    )

    member_stats = _get_providers(member, organization=organization, workspace=None)
    for row in member_stats.values():
        assert row["request_count"] == 0
        assert row["avg_latency"] == 0
        assert row["error_rate"] == 0

    blocked_admin_stats = _get_providers(
        admin,
        organization=organization,
        workspace=None,
        no_workspace_access=True,
    )
    for row in blocked_admin_stats.values():
        assert row["request_count"] == 0
        assert row["avg_latency"] == 0
        assert row["error_rate"] == 0


def test_foreign_org_workspace_on_request_reads_zero_traffic(
    organization, provider_workspaces
):
    _default_ws, ws_a, _ws_b, _other_org, other_org_ws = provider_workspaces
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

    _provider(organization, "shared-openai", workspace=None)
    _log(
        organization,
        workspace=ws_a,
        provider="shared-openai",
        latency_ms=250,
        is_error=True,
    )

    stats = _get_providers(admin, organization=organization, workspace=other_org_ws)
    assert stats["shared-openai"]["request_count"] == 0
    assert stats["shared-openai"]["avg_latency"] == 0
    assert stats["shared-openai"]["error_rate"] == 0
