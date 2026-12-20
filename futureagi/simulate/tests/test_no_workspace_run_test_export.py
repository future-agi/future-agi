"""CSV export of a run test for a request that resolved another workspace of the
organization, or no workspace.

A run test exports only for a request of its own workspace or, without a
workspace, for an organization Admin or Owner, as the export of one of its test
executions does. A member gets 404 in any other workspace and without one.
"""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import RunTest
from simulate.views.run_test import CSVExportView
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
        email=f"export-scope-{uuid.uuid4().hex[:8]}@example.invalid",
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


def _export(user, organization, workspace, run_test):
    """GET the run test's CSV export as authentication leaves a request: this
    organization and workspace on the request and in the request context."""
    clear_workspace_context()
    request = APIRequestFactory().get(
        f"/simulate/export/{run_test.id}/", {"type": "runtest"}
    )
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        return CSVExportView.as_view()(request, item_id=run_test.id)
    finally:
        clear_workspace_context()


def test_run_test_export_reads_only_the_requests_workspace(organization, user):
    workspace_a = _workspace(organization, user, "Export A")
    workspace_b = _workspace(organization, user, "Export B")
    run_test = RunTest.objects.create(
        name="Synthetic export run",
        description="Synthetic run in workspace B",
        organization=organization,
        workspace=workspace_b,
    )
    member_of_a = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_a,)
    )
    member_of_b = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (workspace_b,)
    )
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)

    other_workspace = _export(member_of_a, organization, workspace_a, run_test)
    no_workspace = _export(member_of_a, organization, None, run_test)
    own_workspace = _export(member_of_b, organization, workspace_b, run_test)
    admin_without_workspace = _export(admin, organization, None, run_test)

    assert other_workspace.status_code == status.HTTP_404_NOT_FOUND
    assert no_workspace.status_code == status.HTTP_404_NOT_FOUND
    assert own_workspace.status_code == status.HTTP_200_OK
    assert own_workspace["Content-Type"].startswith("text/csv")
    assert admin_without_workspace.status_code == status.HTTP_200_OK
