"""Deleting an Observe project is limited to organization Admins and Owners and to
Workspace Admins of the project's workspace; a Member or Viewer gets a 403 and
the project stays. Both delete routes are covered: ``DELETE /tracer/project/<id>/``
and the bulk ``DELETE /tracer/project/`` with ``project_ids``. All data here is
synthetic.
"""

import uuid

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

pytestmark = [pytest.mark.integration, pytest.mark.api]

DENIED = "Organization admin or workspace admin access required."


def _actor(organization, workspace, *, org_level, org_role, ws_level, ws_role):
    actor = User.objects.create_user(
        email=f"actor-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Synthetic Actor",
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=actor,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=actor,
        workspace=workspace,
        role=ws_role,
        level=ws_level,
        is_active=True,
        organization_membership=org_membership,
    )
    return actor


def _member(organization, workspace):
    return _actor(
        organization,
        workspace,
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )


def _viewer(organization, workspace):
    return _actor(
        organization,
        workspace,
        org_level=Level.VIEWER,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        ws_level=Level.WORKSPACE_VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
    )


def _org_admin(organization, workspace):
    return _actor(
        organization,
        workspace,
        org_level=Level.ADMIN,
        org_role=OrganizationRoles.ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
    )


def _workspace_admin(organization, workspace):
    """An organization Member who is Admin of this workspace only."""
    return _actor(
        organization,
        workspace,
        org_level=Level.MEMBER,
        org_role=OrganizationRoles.MEMBER,
        ws_level=Level.WORKSPACE_ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
    )


def _delete_detail(client, project):
    return client.delete(f"/tracer/project/{project.id}/")


def _delete_bulk(client, project):
    return client.delete(
        "/tracer/project/",
        {"project_ids": [str(project.id)], "project_type": "observe"},
        format="json",
    )


ROUTES = pytest.mark.parametrize(
    "delete", [_delete_detail, _delete_bulk], ids=["detail", "bulk"]
)


def _deleted(project):
    return Project.all_objects.get(id=project.id).deleted


class TestObserveProjectDeleteRoles:
    @ROUTES
    @pytest.mark.parametrize("make_actor", [_member, _viewer], ids=["member", "viewer"])
    def test_member_or_viewer_is_refused_and_the_project_stays(
        self, auth_client, organization, workspace, observe_project, delete, make_actor
    ):
        auth_client.force_authenticate(user=make_actor(organization, workspace))

        response = delete(auth_client, observe_project)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        if make_actor is _member:
            assert DENIED in response.content.decode()
        assert _deleted(observe_project) is False

    @ROUTES
    @pytest.mark.parametrize(
        "make_actor",
        [_org_admin, _workspace_admin],
        ids=["org_admin", "workspace_admin"],
    )
    def test_admin_can_delete(
        self, auth_client, organization, workspace, observe_project, delete, make_actor
    ):
        auth_client.force_authenticate(user=make_actor(organization, workspace))

        response = delete(auth_client, observe_project)

        assert response.status_code == status.HTTP_200_OK
        assert _deleted(observe_project) is True

    @ROUTES
    def test_owner_can_delete(self, auth_client, observe_project, delete):
        response = delete(auth_client, observe_project)

        assert response.status_code == status.HTTP_200_OK
        assert _deleted(observe_project) is True

    @ROUTES
    def test_workspace_admin_of_another_workspace_is_refused(
        self, auth_client, organization, workspace, user, observe_project, delete
    ):
        # Admin of a different workspace, and only a Member of this one.
        other = Workspace.no_workspace_objects.create(
            name=f"other-{uuid.uuid4().hex[:8]}",
            organization=organization,
            created_by=user,
        )
        actor = _member(organization, workspace)
        WorkspaceMembership.no_workspace_objects.create(
            user=actor,
            workspace=other,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
            organization_membership=OrganizationMembership.no_workspace_objects.get(
                user=actor, organization=organization
            ),
        )
        auth_client.force_authenticate(user=actor)

        response = delete(auth_client, observe_project)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _deleted(observe_project) is False

    def test_bulk_delete_refuses_the_whole_request_when_one_project_is_not_allowed(
        self, auth_client, organization, workspace, observe_project
    ):
        # In the default workspace's scope there may be a project with no
        # workspace. A Workspace Admin is not an organization Admin, so that
        # project is not theirs to delete, and nothing is deleted.
        second = Project.no_workspace_objects.create(
            name=f"Second {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=None,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        # The save signal fills in the current workspace context; clear it
        # with an update, which sends no signal.
        Project.no_workspace_objects.filter(id=second.id).update(workspace=None)
        auth_client.force_authenticate(user=_workspace_admin(organization, workspace))

        response = auth_client.delete(
            "/tracer/project/",
            {
                "project_ids": [str(observe_project.id), str(second.id)],
                "project_type": "observe",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _deleted(observe_project) is False
        assert _deleted(second) is False


class TestObserveProjectDeleteAcrossOrganizations:
    """A project of another organization is not in scope: the answer is the
    same 404 (detail) or 400 (bulk) as before, for an Owner and for a Member."""

    def _foreign_project(self, user):
        organization = Organization.objects.create(name="Other Organization")
        workspace = Workspace.no_workspace_objects.create(
            name=f"foreign-{uuid.uuid4().hex[:8]}",
            organization=organization,
            created_by=user,
        )
        return Project.no_workspace_objects.create(
            name=f"Foreign {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

    @pytest.mark.parametrize("as_member", [False, True], ids=["owner", "member"])
    def test_detail_delete_of_another_organizations_project_is_404(
        self, auth_client, organization, workspace, user, as_member
    ):
        foreign = self._foreign_project(user)
        if as_member:
            auth_client.force_authenticate(user=_member(organization, workspace))

        response = _delete_detail(auth_client, foreign)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _deleted(foreign) is False

    @pytest.mark.parametrize("as_member", [False, True], ids=["owner", "member"])
    def test_bulk_delete_of_another_organizations_project_is_400(
        self, auth_client, organization, workspace, user, as_member
    ):
        foreign = self._foreign_project(user)
        if as_member:
            auth_client.force_authenticate(user=_member(organization, workspace))

        response = _delete_bulk(auth_client, foreign)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _deleted(foreign) is False
