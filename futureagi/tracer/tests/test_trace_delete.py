"""Who may delete traces from the Observe UI: the workspace role decides."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.views.trace_delete import TRACE_DELETE_ROLE_MESSAGE

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

_REFUSED = (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
_WS_ADMIN = (OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN)
_WS_MEMBER = (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)
_WS_VIEWER = (OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)
_WS_NONE = (None, None)


def _person(
    organization,
    workspace: Workspace | None = None,
    ws_role: str | None = None,
    ws_level: int | None = None,
    *,
    org_level: int = Level.VIEWER,
    org_active: bool = True,
    ws_active: bool = True,
) -> User:
    org_role = Level.LEVEL_TO_ORG_STRING[org_level]
    person = User.objects.create_user(
        email=f"trace-del-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Trace Delete User",
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=org_active,
    )
    if ws_role is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=person,
            workspace=workspace,
            role=ws_role,
            level=ws_level,
            is_active=ws_active,
            organization_membership=org_membership,
        )
    return person


def _delete(person: User, workspace: Workspace, project: Project):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=person)
    client.set_workspace(workspace)
    trace_id = str(uuid.uuid4())
    try:
        with patch(
            "tracer.views.trace_delete.delete_traces", return_value=([trace_id], [])
        ) as deleted:
            response = client.post(
                f"/tracer/project/{project.id}/traces/delete/",
                {"trace_ids": [trace_id], "confirm_count": 1},
                format="json",
            )
    finally:
        client.stop_workspace_injection()
    return response, deleted


def _project(organization, workspace: Workspace | None) -> Project:
    project = Project(
        name=f"Trace Delete {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    # Keep a null workspace: save() otherwise fills in the context workspace.
    project.disable_auto_workspace_assignment = True
    project.save()
    assert project.workspace_id == (workspace.id if workspace else None)
    return project


@pytest.fixture
def other_workspace(organization, user) -> Workspace:
    return Workspace.objects.create(
        name=f"Other {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.mark.parametrize(
    "org_level", [Level.VIEWER, Level.OPERATOR, Level.MEMBER], ids=str
)
@pytest.mark.parametrize(
    "ws,allowed",
    [(_WS_ADMIN, True), (_WS_MEMBER, True), (_WS_VIEWER, False), (_WS_NONE, False)],
    ids=["ws_admin", "ws_member", "ws_viewer", "ws_none"],
)
def test_workspace_role_decides_for_project_in_workspace(
    organization, workspace, observe_project, org_level, ws, allowed
):
    person = _person(organization, workspace, *ws, org_level=org_level)

    response, deleted = _delete(person, workspace, observe_project)

    if allowed:
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["deleted_count"] == 1
        deleted.assert_called_once()
    else:
        assert response.status_code in _REFUSED, response.content
        if ws is _WS_VIEWER:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert TRACE_DELETE_ROLE_MESSAGE in response.content.decode()
        deleted.assert_not_called()


@pytest.mark.parametrize("request_in_project_workspace", [False, True])
def test_member_of_another_workspace_cannot_delete_traces(
    organization, workspace, other_workspace, request_in_project_workspace
):
    # Workspace Member of the default workspace; the project is in another one.
    person = _person(organization, workspace, *_WS_MEMBER)
    project = _project(organization, other_workspace)
    request_workspace = other_workspace if request_in_project_workspace else workspace

    response, deleted = _delete(person, request_workspace, project)

    assert response.status_code in _REFUSED, response.content
    deleted.assert_not_called()


@pytest.mark.parametrize("org_level", [Level.OWNER, Level.ADMIN])
def test_org_owner_or_admin_without_workspace_membership_can_delete_traces(
    organization, other_workspace, org_level
):
    person = _person(organization, org_level=org_level)
    project = _project(organization, other_workspace)

    response, deleted = _delete(person, other_workspace, project)

    assert response.status_code == status.HTTP_200_OK, response.content
    deleted.assert_called_once()


@pytest.mark.parametrize(
    "org_active,ws_active", [(False, True), (True, False)], ids=["org", "workspace"]
)
def test_inactive_membership_cannot_delete_traces(
    organization, workspace, observe_project, org_active, ws_active
):
    person = _person(
        organization,
        workspace,
        *_WS_MEMBER,
        org_active=org_active,
        ws_active=ws_active,
    )

    response, deleted = _delete(person, workspace, observe_project)

    assert response.status_code in _REFUSED, response.content
    deleted.assert_not_called()


@pytest.mark.parametrize(
    "org_level,allowed",
    [
        (Level.VIEWER, False),
        (Level.OPERATOR, True),
        (Level.MEMBER, True),
        (Level.ADMIN, True),
    ],
)
def test_project_without_workspace_follows_org_role(
    organization, workspace, org_level, allowed
):
    # A project with no workspace is in scope of the default workspace.
    person = _person(organization, org_level=org_level)
    project = _project(organization, None)

    response, deleted = _delete(person, workspace, project)

    if allowed:
        assert response.status_code == status.HTTP_200_OK, response.content
        deleted.assert_called_once()
    else:
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert TRACE_DELETE_ROLE_MESSAGE in response.content.decode()
        deleted.assert_not_called()


def test_project_in_another_organization_is_not_found(user, workspace):
    other_org = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:8]}")
    other_ws = Workspace.objects.create(
        name="Other Org Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    project = _project(other_org, other_ws)

    response, deleted = _delete(user, workspace, project)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    deleted.assert_not_called()
