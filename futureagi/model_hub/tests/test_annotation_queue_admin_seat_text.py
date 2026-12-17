"""Who manages an annotation queue through a workspace seat.

Org admins and owners manage every queue in their organization. Through a
workspace seat alone, only a Workspace Admin seat does: one that holds a
Workspace Admin role text and ranks at Workspace Admin.
"""

import uuid
from types import SimpleNamespace

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.annotation_queues import user_has_annotation_queue_admin_access
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _org_member_with_seat(organization, workspace, *, role, level):
    member = User.objects.create_user(
        email=f"queue-seat-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Queue Seat",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": role,
            "level": level,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return member


def _queue(organization, workspace):
    return SimpleNamespace(organization=organization, workspace=workspace)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role",
    [OrganizationRoles.WORKSPACE_ADMIN.value, "Workspace Admin"],
)
def test_workspace_admin_seat_manages_the_queue(organization, workspace, role):
    member = _org_member_with_seat(
        organization, workspace, role=role, level=Level.WORKSPACE_ADMIN
    )

    assert user_has_annotation_queue_admin_access(
        _queue(organization, workspace), member
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role",
    [OrganizationRoles.ADMIN.value, OrganizationRoles.OWNER.value],
)
def test_seat_with_organization_role_text_does_not_manage_the_queue(
    organization, workspace, role
):
    member = _org_member_with_seat(
        organization, workspace, role=role, level=Level.WORKSPACE_ADMIN
    )

    assert not user_has_annotation_queue_admin_access(
        _queue(organization, workspace), member
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role",
    [
        OrganizationRoles.WORKSPACE_MEMBER.value,
        OrganizationRoles.WORKSPACE_VIEWER.value,
    ],
)
def test_seat_lowered_by_role_text_does_not_manage_the_queue(
    organization, workspace, role
):
    member = _org_member_with_seat(
        organization, workspace, role=role, level=Level.WORKSPACE_ADMIN
    )

    assert not user_has_annotation_queue_admin_access(
        _queue(organization, workspace), member
    )
