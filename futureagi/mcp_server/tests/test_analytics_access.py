"""Who may read the organization's MCP usage through the analytics endpoints."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.permissions import RefusesSupportSession, RefusesWorkspaceBoundKey
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.usage import MCPUsageRecord
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

SUMMARY = "/mcp/analytics/summary/"
TOOLS = "/mcp/analytics/tools/"
TIMELINE = "/mcp/analytics/timeline/"
ANALYTICS_ROUTES = [SUMMARY, TOOLS, TIMELINE]

FIRST_TOOL = "first_workspace_tool"
SECOND_TOOL = "second_workspace_tool"


def _record_usage(user, workspace, *, tool_name, latency_ms, statuses):
    """One active session in ``workspace`` with a call for each status."""
    organization = workspace.organization
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    connection = MCPConnection(
        user=user,
        organization=organization,
        workspace=workspace,
        connection_mode="stdio",
    )
    connection.save()
    session = MCPSession.objects.create(
        connection=connection,
        user=user,
        organization=organization,
        workspace=workspace,
        transport="stdio",
    )
    MCPUsageRecord.objects.bulk_create(
        MCPUsageRecord(
            session=session,
            organization=organization,
            workspace=workspace,
            user=user,
            tool_name=tool_name,
            tool_group="context",
            response_status=response_status,
            latency_ms=latency_ms,
        )
        for response_status in statuses
    )


@pytest.fixture
def usage_in_two_workspaces(user, workspace):
    """Two calls in the default workspace and three in a second one."""
    second_workspace = Workspace.objects.create(
        name="Second Workspace",
        organization=workspace.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    _record_usage(
        user,
        workspace,
        tool_name=FIRST_TOOL,
        latency_ms=100,
        statuses=["success", "success"],
    )
    _record_usage(
        user,
        second_workspace,
        tool_name=SECOND_TOOL,
        latency_ms=200,
        statuses=["success", "success", "error"],
    )
    set_workspace_context(
        workspace=workspace, organization=workspace.organization, user=user
    )
    yield
    clear_workspace_context()


def _make_admin(organization, workspace, *, role=OrganizationRoles.ADMIN):
    level = Level.OWNER if role == OrganizationRoles.OWNER else Level.ADMIN
    return _make_workspace_user(
        organization,
        workspace,
        org_role=role,
        org_level=level,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="mcp-analytics-admin",
    )


def _make_key(organization, workspace, user):
    """A key of ``user`` that acts only in ``workspace``."""
    return OrgApiKey.no_workspace_objects.create(
        name="MCP analytics key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
    )


def _key_client(key):
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(key.organization_id),
    )
    return client


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    body = response.content.decode()
    assert FIRST_TOOL not in body
    assert SECOND_TOOL not in body


def _assert_organization_usage(client):
    """``client`` reads the calls of both workspaces on every route."""
    summary = client.get(SUMMARY)
    assert summary.status_code == status.HTTP_200_OK, summary.data
    result = summary.data["result"]
    assert result["total_calls"] == 5
    assert result["error_count"] == 1
    assert result["error_rate"] == 20.0
    assert result["avg_latency_ms"] == 160.0
    assert result["total_sessions"] == 2
    assert result["active_sessions"] == 2

    tools = client.get(TOOLS)
    assert tools.status_code == status.HTTP_200_OK, tools.data
    calls = {row["tool_name"]: row["call_count"] for row in tools.data["result"]}
    assert calls == {FIRST_TOOL: 2, SECOND_TOOL: 3}

    timeline = client.get(TIMELINE)
    assert timeline.status_code == status.HTTP_200_OK, timeline.data
    # The calls may fall on both sides of an hour, so add up the buckets.
    buckets = timeline.data["result"]
    assert sum(bucket["call_count"] for bucket in buckets) == 5
    assert sum(bucket["error_count"] for bucket in buckets) == 1


@pytest.mark.parametrize("route", ANALYTICS_ROUTES)
@pytest.mark.parametrize(
    ("ws_role", "ws_level"),
    [
        (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        (OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
    ],
    ids=["workspace-member", "workspace-admin"],
)
def test_organization_member_is_refused(
    organization, workspace, usage_in_two_workspaces, route, ws_role, ws_level
):
    member = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=ws_role,
        ws_level=ws_level,
        prefix="mcp-analytics-member",
    )

    response = _jwt_client(member, organization, workspace).get(route)

    _assert_refused(response)


@pytest.mark.parametrize("route", ANALYTICS_ROUTES)
def test_workspace_bound_key_of_an_admin_is_refused(
    organization, workspace, usage_in_two_workspaces, route
):
    # The key acts as an Admin, so only its workspace limit can refuse it.
    admin = _make_admin(organization, workspace)
    key = _make_key(organization, workspace, admin)

    response = _key_client(key).get(route)

    _assert_refused(response)
    assert response.data["detail"] == RefusesWorkspaceBoundKey.message


@pytest.mark.parametrize("route", ANALYTICS_ROUTES)
def test_support_session_for_an_admin_is_refused(
    organization, workspace, usage_in_two_workspaces, route
):
    admin = _make_admin(organization, workspace)
    access = start_sos_session(admin, source="test")["access"]
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    response = client.get(route)

    _assert_refused(response)
    assert response.data["detail"] == RefusesSupportSession.message


@pytest.mark.parametrize("role", [OrganizationRoles.OWNER, OrganizationRoles.ADMIN])
def test_owner_and_admin_read_usage_of_every_workspace(
    organization, workspace, usage_in_two_workspaces, role
):
    admin = _make_admin(organization, workspace, role=role)

    _assert_organization_usage(_jwt_client(admin, organization, workspace))


def test_admin_key_without_a_workspace_reads_usage_of_every_workspace(
    organization, workspace, usage_in_two_workspaces
):
    admin = _make_admin(organization, workspace)
    key = _make_key(organization, workspace, admin)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)

    _assert_organization_usage(_key_client(key))
