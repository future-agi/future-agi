"""Permission checks for deleting Observe and Experiment projects."""

import uuid

import pytest
from rest_framework import status
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

PROJECT_URL = "/tracer/project/"


def _client_for(person: User, workspace: Workspace | None = None):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=person)
    if workspace is not None:
        client.set_workspace(workspace)
    return client


def _create_member(
    organization,
    *,
    org_role: str,
    org_level: int,
    workspace: Workspace | None = None,
    ws_role: str | None = None,
    ws_level: int | None = None,
) -> tuple[User, OrganizationMembership]:
    person = User.objects.create_user(
        email=f"project-del-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Project Delete User",
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    if workspace is not None and ws_role is not None and ws_level is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=person,
            workspace=workspace,
            role=ws_role,
            level=ws_level,
            is_active=True,
            organization_membership=org_membership,
        )
    return person, org_membership


def _create_project(
    organization, workspace: Workspace, *, trace_type: str = "observe"
) -> Project:
    return Project.no_workspace_objects.create(
        name=f"Delete Test {trace_type} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
    )


def _delete_project(
    client, project: Project, route: str, *, extra_body: dict | None = None
):
    if route == "bulk":
        body = {
            "project_ids": [str(project.id)],
            "project_type": project.trace_type,
        }
        if extra_body:
            body.update(extra_body)
        return client.delete(PROJECT_URL, body, format="json")

    url = f"{PROJECT_URL}{project.id}/"
    if extra_body:
        return client.delete(url, extra_body, format="json")
    return client.delete(url)


def _assert_deleted(project: Project, *, expected: bool) -> None:
    refreshed = Project.all_objects.get(id=project.id)
    assert refreshed.deleted is expected
    assert (refreshed.deleted_at is not None) is expected


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_workspace_member_cannot_delete_observe_project(organization, workspace, route):
    member, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(member, workspace)

    response = _delete_project(client, project, route)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    _assert_deleted(project, expected=False)


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_workspace_viewer_cannot_delete_observe_project(organization, workspace, route):
    viewer, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(viewer, workspace)

    response = _delete_project(client, project, route)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    _assert_deleted(project, expected=False)


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_workspace_admin_can_delete_observe_project(organization, workspace, route):
    ws_admin, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(ws_admin, workspace)

    response = _delete_project(client, project, route)

    assert response.status_code == status.HTTP_200_OK
    _assert_deleted(project, expected=True)


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_org_admin_can_delete_observe_project(organization, workspace, route):
    org_admin, _ = _create_member(
        organization,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(org_admin, workspace)

    response = _delete_project(client, project, route)

    assert response.status_code == status.HTTP_200_OK
    _assert_deleted(project, expected=True)


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_owner_can_delete_observe_project(auth_client, organization, workspace, route):
    project = _create_project(organization, workspace, trace_type="observe")

    response = _delete_project(auth_client, project, route)

    assert response.status_code == status.HTTP_200_OK
    _assert_deleted(project, expected=True)


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_member_cannot_borrow_admin_role_from_other_workspace(
    user, organization, workspace, route
):
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    member, org_membership = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=other_workspace,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
        organization_membership=org_membership,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(member, workspace)

    response = _delete_project(
        client,
        project,
        route,
        extra_body={"workspace_id": str(other_workspace.id)},
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    _assert_deleted(project, expected=False)


def test_member_cannot_bypass_with_experiment_project_type(organization, workspace):
    member, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(member, workspace)

    response = client.delete(
        PROJECT_URL,
        {"project_ids": [str(project.id)], "project_type": "experiment"},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    _assert_deleted(project, expected=False)


@pytest.mark.parametrize("route", ["bulk", "detail"])
def test_member_can_still_delete_experiment_project(organization, workspace, route):
    member, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    project = _create_project(organization, workspace, trace_type="experiment")
    client = _client_for(member, workspace)

    response = _delete_project(client, project, route)

    assert response.status_code == status.HTTP_200_OK
    _assert_deleted(project, expected=True)


def _requests_without_workspace(monkeypatch, organization):
    """Every later request names ``organization`` and no workspace, as
    authentication binds a session that has no workspace."""
    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)


def test_member_bulk_delete_with_mixed_projects_is_refused(organization, workspace):
    member, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    observe_project = _create_project(organization, workspace, trace_type="observe")
    experiment_project = _create_project(
        organization, workspace, trace_type="experiment"
    )
    client = _client_for(member, workspace)

    response = client.delete(
        PROJECT_URL,
        {
            "project_ids": [str(observe_project.id), str(experiment_project.id)],
            "project_type": "observe",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    _assert_deleted(observe_project, expected=False)
    _assert_deleted(experiment_project, expected=False)


@pytest.mark.parametrize(
    ("org_role", "org_level", "expected_status", "expected_deleted"),
    [
        pytest.param(
            OrganizationRoles.MEMBER,
            Level.MEMBER,
            status.HTTP_403_FORBIDDEN,
            False,
            id="org_member",
        ),
        pytest.param(
            OrganizationRoles.ADMIN,
            Level.ADMIN,
            status.HTTP_200_OK,
            True,
            id="org_admin",
        ),
    ],
)
def test_no_workspace_request(
    organization,
    workspace,
    monkeypatch,
    org_role,
    org_level,
    expected_status,
    expected_deleted,
):
    person, _ = _create_member(
        organization,
        org_role=org_role,
        org_level=org_level,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    _requests_without_workspace(monkeypatch, organization)
    client = _client_for(person)

    response = client.delete(
        PROJECT_URL,
        {"project_ids": [str(project.id)], "project_type": "observe"},
        format="json",
    )

    assert response.status_code == expected_status
    _assert_deleted(project, expected=expected_deleted)


@pytest.mark.parametrize("method", ["patch", "put"])
def test_member_cannot_reclassify_observe_project(organization, workspace, method):
    member, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(member, workspace)
    url = f"{PROJECT_URL}{project.id}/"

    if method == "patch":
        update_response = client.patch(url, {"trace_type": "experiment"}, format="json")
    else:
        update_response = client.put(
            url,
            {
                "name": project.name,
                "model_type": project.model_type,
                "trace_type": "experiment",
            },
            format="json",
        )

    assert update_response.status_code == status.HTTP_403_FORBIDDEN
    assert Project.all_objects.get(id=project.id).trace_type == "observe"

    delete_response = client.delete(url)
    assert delete_response.status_code == status.HTTP_403_FORBIDDEN
    _assert_deleted(project, expected=False)


def test_workspace_admin_can_reclassify_observe_project(organization, workspace):
    ws_admin, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(ws_admin, workspace)

    response = client.patch(
        f"{PROJECT_URL}{project.id}/",
        {"trace_type": "experiment"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert Project.all_objects.get(id=project.id).trace_type == "experiment"


def test_member_can_still_edit_observe_project_name(organization, workspace):
    member, _ = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    project = _create_project(organization, workspace, trace_type="observe")
    client = _client_for(member, workspace)
    new_name = f"Renamed Observe {uuid.uuid4().hex[:8]}"

    response = client.patch(
        f"{PROJECT_URL}{project.id}/",
        {"name": new_name},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    refreshed = Project.all_objects.get(id=project.id)
    assert refreshed.name == new_name
    assert refreshed.trace_type == "observe"
