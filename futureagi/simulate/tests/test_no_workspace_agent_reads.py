"""Agent definition reads from a request that resolved an organization but no
workspace.

Without a workspace, a member lists no agent definitions and gets 404 for an
agent's detail, runs and versions. Organization Admins and Owners read the
agents of every workspace. A request with a workspace reads that workspace's
agents.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import AgentDefinition
from simulate.models.agent_setup import AgentVersionSetup
from simulate.views.agent_definition import (
    AgentDefinitionDetailView,
    AgentDefinitionOperationsViewSet,
    AgentDefinitionView,
    AgentRunsView,
)
from simulate.views.agent_setup import StoredAgentView
from simulate.views.agent_version import (
    AgentVersionCallExecutionView,
    AgentVersionDetailView,
    AgentVersionEvalSummaryView,
    AgentVersionListView,
)
from simulate.views.agent_versions import AgentVersionValuesView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Synthetic {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with access to ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"agent-scope-{uuid.uuid4().hex[:8]}@example.invalid",
        password="Synthetic-scope-password-1",
        name="Synthetic Scope User",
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


def _get(view, user, organization, workspace, **view_kwargs):
    """GET ``view`` as authentication leaves a request: this organization and
    workspace on the request and in the request context."""
    clear_workspace_context()
    request = APIRequestFactory().get("/simulate/agent-definitions/")
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        return view(request, **view_kwargs)
    finally:
        clear_workspace_context()


def _agent(organization, workspace, label):
    return AgentDefinition.objects.create(
        agent_name=f"Synthetic agent {label}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description=f"Synthetic agent in workspace {label}",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


def _ids(response):
    return {str(row["id"]) for row in response.data["results"]}


def _reads(user, organization, workspace, agent):
    """Every agent read covered here, for ``agent`` where one is named."""
    return SimpleNamespace(
        listed=_get(AgentDefinitionView.as_view(), user, organization, workspace),
        operations=_get(
            AgentDefinitionOperationsViewSet.as_view({"get": "list"}),
            user,
            organization,
            workspace,
        ),
        detail=_get(
            AgentDefinitionDetailView.as_view(),
            user,
            organization,
            workspace,
            agent_id=agent.id,
        ),
        runs=_get(
            AgentRunsView.as_view(),
            user,
            organization,
            workspace,
            agent_id=agent.id,
        ),
        versions=_get(
            AgentVersionListView.as_view(),
            user,
            organization,
            workspace,
            agent_id=agent.id,
        ),
    )


@pytest.fixture
def scope(organization, user):
    """Two workspaces of one organization, an agent in each, and three users
    of the organization."""
    workspace_a = _workspace(organization, user, "Agent A")
    workspace_b = _workspace(organization, user, "Agent B")
    return SimpleNamespace(
        org=organization,
        b=workspace_b,
        agent_a=_agent(organization, workspace_a, "a"),
        agent_b=_agent(organization, workspace_b, "b"),
        member=_org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER),
        member_of_b=_org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (workspace_b,),
        ),
        admin=_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN),
    )


def test_member_without_workspace_reads_no_agent(scope):
    reads = _reads(scope.member, scope.org, None, scope.agent_a)

    assert reads.listed.status_code == status.HTTP_200_OK
    assert reads.listed.data["count"] == 0
    assert reads.listed.data["results"] == []
    assert reads.operations.status_code == status.HTTP_200_OK
    assert reads.operations.data["results"] == []
    assert reads.detail.status_code == status.HTTP_404_NOT_FOUND
    assert reads.runs.status_code == status.HTTP_404_NOT_FOUND
    assert reads.versions.status_code == status.HTTP_404_NOT_FOUND


def test_admin_without_workspace_reads_agents_of_every_workspace(scope):
    both = {str(scope.agent_a.id), str(scope.agent_b.id)}

    reads = _reads(scope.admin, scope.org, None, scope.agent_a)

    assert reads.listed.status_code == status.HTTP_200_OK
    assert _ids(reads.listed) == both
    assert reads.operations.status_code == status.HTTP_200_OK
    assert _ids(reads.operations) == both
    assert reads.detail.status_code == status.HTTP_200_OK
    assert str(reads.detail.data["id"]) == str(scope.agent_a.id)
    assert reads.runs.status_code == status.HTTP_200_OK
    assert reads.runs.data["results"] == []
    assert reads.versions.status_code == status.HTTP_200_OK


def test_member_with_workspace_reads_only_that_workspace(scope):
    member = scope.member_of_b

    own = _reads(member, scope.org, scope.b, scope.agent_b)
    other = _reads(member, scope.org, scope.b, scope.agent_a)

    assert own.listed.status_code == status.HTTP_200_OK
    assert _ids(own.listed) == {str(scope.agent_b.id)}
    assert own.operations.status_code == status.HTTP_200_OK
    assert _ids(own.operations) == {str(scope.agent_b.id)}
    assert own.detail.status_code == status.HTTP_200_OK
    assert own.runs.status_code == status.HTTP_200_OK
    assert own.versions.status_code == status.HTTP_200_OK
    assert other.detail.status_code == status.HTTP_404_NOT_FOUND
    assert other.runs.status_code == status.HTTP_404_NOT_FOUND
    assert other.versions.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize(
    "view_class",
    [
        AgentVersionDetailView,
        AgentVersionEvalSummaryView,
        AgentVersionCallExecutionView,
        StoredAgentView,
        AgentVersionValuesView,
    ],
)
def test_version_reads_with_and_without_a_workspace(scope, view_class):
    version = scope.agent_b.create_version("Initial settings", "First version")
    if view_class is StoredAgentView:
        AgentVersionSetup.objects.create(
            agent_version=version,
            status=AgentVersionSetup.Status.STORED,
            agent_type="chat",
            agent_kind="source",
            name=scope.agent_b.agent_name,
        )
    target = {"agent_id": scope.agent_b.pk, "version_id": version.pk}
    view = view_class.as_view()

    member = _get(view, scope.member_of_b, scope.org, None, **target)
    admin = _get(view, scope.admin, scope.org, None, **target)
    in_workspace = _get(view, scope.member_of_b, scope.org, scope.b, **target)

    assert member.status_code == status.HTTP_404_NOT_FOUND
    assert admin.status_code == status.HTTP_200_OK
    assert in_workspace.status_code == status.HTTP_200_OK
