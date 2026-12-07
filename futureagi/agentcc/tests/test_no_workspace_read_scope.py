"""Reads from a request that resolved an organization but no workspace.

A member with an active organization membership and no workspace membership
(for example an organization-bound sign-in) authenticates with
``request.workspace = None``. Workspace-tied rows must not be read across
every workspace of the organization in that case. Organization Admins and
Owners keep reading every workspace, as before.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccCustomPropertySchema, AgentccRequestLog
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.session import AgentccSession
from agentcc.views.analytics import AgentccAnalyticsViewSet
from agentcc.views.org_config import AgentccOrgConfigViewSet
from agentcc.views.request_log import AgentccRequestLogViewSet
from agentcc.views.session import AgentccSessionViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

REQUEST_LOGS = "/agentcc/request-logs/"
METADATA_VALUES = "/agentcc/request-logs/metadata-values/"


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="scope",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


_MEMBERSHIP_LEVEL = object()


def _get(
    viewset,
    action,
    path,
    user,
    *,
    organization,
    workspace,
    organization_level=_MEMBERSHIP_LEVEL,
    **view_kwargs,
):
    """Call ``viewset`` as authentication left it: this organization and workspace.

    ``organization_level`` defaults to what authentication records: the user's
    membership level in ``organization``, or None with no organization.
    """
    if organization_level is _MEMBERSHIP_LEVEL:
        organization_level = (
            user.get_membership_level(organization) if organization else None
        )
    clear_workspace_context()
    request = APIRequestFactory().get(path)
    request.organization = organization
    request.workspace = workspace
    request.organization_level = organization_level
    force_authenticate(request, user=user)
    return viewset.as_view({"get": action})(request, **view_kwargs)


@pytest.fixture
def two_workspaces(organization, user):
    workspace_a = Workspace.objects.create(
        name="Scope Workspace A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.objects.create(
        name="Scope Workspace B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return workspace_a, workspace_b


@pytest.fixture
def logs_in_two_workspaces(organization, two_workspaces):
    workspace_a, workspace_b = two_workspaces
    now = timezone.now()
    log_a = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_a,
        request_id="scope-a",
        model="gpt-4",
        provider="openai",
        status_code=200,
        started_at=now,
        request_body={"messages": [{"role": "user", "content": "from A"}]},
        metadata={"application": "app-a", "service": "svc-a", "team": "a"},
    )
    log_b = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_b,
        request_id="scope-b",
        model="gpt-4",
        provider="openai",
        status_code=200,
        started_at=now,
        request_body={"messages": [{"role": "user", "content": "from B"}]},
        metadata={"application": "app-b", "service": "svc-b", "team": "b"},
    )
    other_org = Organization.objects.create(name="Scope Other Org")
    AgentccRequestLog.no_workspace_objects.create(
        organization=other_org,
        workspace=None,
        request_id="scope-other-org",
        started_at=now,
        metadata={"application": "app-other"},
    )
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=organization, name="team"
    )
    return log_a, log_b


@pytest.fixture
def member_without_workspace(organization):
    return _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)


@pytest.fixture
def member_of_a(organization, two_workspaces):
    workspace_a, _ = two_workspaces
    return _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_a,)
    )


@pytest.fixture
def admin_without_workspace(organization):
    return _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)


def _request_ids(response):
    return {row["request_id"] for row in response.data["results"]}


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogsWithoutWorkspace:
    def test_scoped_member_without_workspace_reads_no_request_logs(
        self, organization, member_without_workspace, logs_in_two_workspaces
    ):
        # The real authentication step: an organization-bound read by a member
        # with no workspace membership resolves the organization and no
        # workspace, and is let through.
        auth_request = Request(APIRequestFactory().get(REQUEST_LOGS))
        auth_request.auth_scope = SimpleNamespace(org_id=organization.id)
        APIKeyAuthentication()._set_workspace_context(
            auth_request, member_without_workspace
        )
        assert auth_request.workspace is None
        assert auth_request.organization == organization

        response = _get(
            AgentccRequestLogViewSet,
            "list",
            REQUEST_LOGS,
            member_without_workspace,
            organization=auth_request.organization,
            workspace=auth_request.workspace,
            organization_level=auth_request.organization_level,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 0
        assert _request_ids(response) == set()

    def test_member_without_workspace_gets_no_metadata_values(
        self, organization, member_without_workspace, logs_in_two_workspaces
    ):
        response = _get(
            AgentccRequestLogViewSet,
            "metadata_values",
            METADATA_VALUES,
            member_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == {
            "application": [],
            "service": [],
            "tags": [],
        }

    def test_member_without_workspace_cannot_open_a_request_log(
        self, organization, member_without_workspace, logs_in_two_workspaces
    ):
        log_a, _ = logs_in_two_workspaces

        response = _get(
            AgentccRequestLogViewSet,
            "retrieve",
            f"{REQUEST_LOGS}{log_a.id}/",
            member_without_workspace,
            organization=organization,
            workspace=None,
            pk=str(log_a.id),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_member_without_workspace_gets_empty_analytics(
        self, organization, member_without_workspace, logs_in_two_workspaces
    ):
        response = _get(
            AgentccAnalyticsViewSet,
            "overview",
            "/agentcc/analytics/overview/",
            member_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["total_requests"]["value"] == 0

    def test_member_of_workspace_a_reads_only_a(
        self, organization, two_workspaces, member_of_a, logs_in_two_workspaces
    ):
        workspace_a, _ = two_workspaces

        logs = _get(
            AgentccRequestLogViewSet,
            "list",
            REQUEST_LOGS,
            member_of_a,
            organization=organization,
            workspace=workspace_a,
        )
        values = _get(
            AgentccRequestLogViewSet,
            "metadata_values",
            METADATA_VALUES,
            member_of_a,
            organization=organization,
            workspace=workspace_a,
        )

        assert logs.status_code == status.HTTP_200_OK
        assert _request_ids(logs) == {"scope-a"}
        assert values.status_code == status.HTTP_200_OK
        assert values.data["result"] == {
            "application": ["app-a"],
            "service": ["svc-a"],
            "tags": ["team:a"],
        }

    def test_admin_without_workspace_still_reads_the_whole_organization(
        self, organization, admin_without_workspace, logs_in_two_workspaces
    ):
        logs = _get(
            AgentccRequestLogViewSet,
            "list",
            REQUEST_LOGS,
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )
        values = _get(
            AgentccRequestLogViewSet,
            "metadata_values",
            METADATA_VALUES,
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert logs.status_code == status.HTTP_200_OK
        assert _request_ids(logs) == {"scope-a", "scope-b"}
        assert values.status_code == status.HTTP_200_OK
        assert values.data["result"]["application"] == ["app-a", "app-b"]


@pytest.fixture
def sessions_in_two_workspaces(organization, two_workspaces):
    workspace_a, workspace_b = two_workspaces
    AgentccSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_a,
        session_id="scope-session-a",
    )
    AgentccSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_b,
        session_id="scope-session-b",
    )


def _session_ids(response):
    return {row["session_id"] for row in response.data["results"]}


@pytest.mark.integration
@pytest.mark.api
class TestSharedMixinWithoutWorkspace:
    """The shared viewset mixin closes the same gap for another viewset."""

    def test_member_without_workspace_lists_no_sessions(
        self, organization, member_without_workspace, sessions_in_two_workspaces
    ):
        response = _get(
            AgentccSessionViewSet,
            "list",
            "/agentcc/sessions/",
            member_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 0
        assert _session_ids(response) == set()

    def test_admin_without_workspace_lists_every_session(
        self, organization, admin_without_workspace, sessions_in_two_workspaces
    ):
        response = _get(
            AgentccSessionViewSet,
            "list",
            "/agentcc/sessions/",
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert _session_ids(response) == {"scope-session-a", "scope-session-b"}

    def test_admin_level_without_full_membership_lists_no_sessions(
        self, organization, member_without_workspace, sessions_in_two_workspaces
    ):
        # The recorded level says Admin, but the membership does not grant
        # every workspace: without a workspace the list stays empty.
        response = _get(
            AgentccSessionViewSet,
            "list",
            "/agentcc/sessions/",
            member_without_workspace,
            organization=organization,
            workspace=None,
            organization_level=Level.ADMIN,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 0
        assert _session_ids(response) == set()

    def test_member_without_workspace_lists_no_config_versions(
        self, organization, two_workspaces, member_without_workspace
    ):
        # Gateway config versions are organization settings. A member below
        # Admin with no workspace lists none of them; the ``active`` action
        # serves the active config to every member.
        workspace_a, _ = two_workspaces
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            workspace=workspace_a,
            version=1,
            is_active=True,
        )

        response = _get(
            AgentccOrgConfigViewSet,
            "list",
            "/agentcc/org-configs/",
            member_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"] == []

    def test_admin_without_workspace_lists_config_versions(
        self, organization, two_workspaces, admin_without_workspace
    ):
        workspace_a, _ = two_workspaces
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            workspace=workspace_a,
            version=1,
            is_active=True,
        )

        response = _get(
            AgentccOrgConfigViewSet,
            "list",
            "/agentcc/org-configs/",
            admin_without_workspace,
            organization=organization,
            workspace=None,
        )

        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.data["result"]] == [str(config.id)]

    def test_admin_level_without_full_membership_lists_config_versions(
        self, organization, two_workspaces, member_without_workspace
    ):
        # Config versions are organization settings: with an Admin level
        # recorded, the list does not also need a membership that grants
        # every workspace.
        workspace_a, _ = two_workspaces
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            workspace=workspace_a,
            version=1,
            is_active=True,
        )

        response = _get(
            AgentccOrgConfigViewSet,
            "list",
            "/agentcc/org-configs/",
            member_without_workspace,
            organization=organization,
            workspace=None,
            organization_level=Level.ADMIN,
        )

        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.data["result"]] == [str(config.id)]
