"""Reactivating a member restores only the seats the actor may grant.

An organization Admin or Owner restores every workspace seat. Anyone else
reaches this route as a Workspace Admin, and restores a seat only in a
workspace it administers and only below its own rank there. A default seat is
added only when the person had no seat to restore, at a level the actor may
grant.
"""

import pytest
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_offboard_actor_rank import (  # noqa: F401
    act_as,
    local_only,
    person,
)
from accounts.tests.test_role_change_actor_rank import act_as_workspace_admin, seat
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

REACTIVATE_URL = "/accounts/organization/members/reactivate/"


def another_workspace(organization, user, name):
    return Workspace.objects.create(
        name=name, organization=organization, created_by=user
    )


def give_seat(member, organization, workspace, level):
    membership = OrganizationMembership._base_manager.get(
        user=member, organization=organization
    )
    return WorkspaceMembership._base_manager.create(
        user=member,
        workspace=workspace,
        organization_membership=membership,
        role=Level.to_ws_role(level),
        level=level,
    )


def deactivate(member, organization):
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).update(is_active=False)
    WorkspaceMembership._base_manager.filter(
        user=member, workspace__organization=organization
    ).update(is_active=False)


def reactivate(client, member):
    return client.post(REACTIVATE_URL, {"user_id": str(member.pk)}, format="json")


def is_active(member, workspace):
    return seat(member, workspace).is_active


def test_workspace_admin_leaves_a_seat_in_another_workspace_inactive(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(
        organization,
        workspace,
        Level.VIEWER,
        "react-other",
        ws_level=Level.WORKSPACE_VIEWER,
    )
    other = another_workspace(organization, user, "React other")
    give_seat(target, organization, other, Level.WORKSPACE_VIEWER)
    deactivate(target, organization)

    response = reactivate(auth_client, target)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert is_active(target, workspace)
    assert not is_active(target, other)


def test_workspace_admin_leaves_a_peer_admin_seat_inactive(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(
        organization,
        workspace,
        Level.VIEWER,
        "react-peer",
        ws_level=Level.WORKSPACE_ADMIN,
    )
    deactivate(target, organization)

    response = reactivate(auth_client, target)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert not is_active(target, workspace)


def test_admin_of_another_workspace_adds_no_default_seat(
    auth_client, user, organization, workspace
):
    other = another_workspace(organization, user, "React admin elsewhere")
    act_as(user, organization, Level.MEMBER)
    WorkspaceMembership._base_manager.filter(user=user, workspace=workspace).update(
        level=Level.WORKSPACE_VIEWER, role="workspace_viewer"
    )
    give_seat(user, organization, other, Level.WORKSPACE_ADMIN)
    auth_client.set_workspace(other)
    target = person(
        organization, workspace, Level.VIEWER, "react-noseat", ws_level=None
    )
    WorkspaceMembership._base_manager.filter(user=target).delete()
    deactivate(target, organization)

    response = reactivate(auth_client, target)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=workspace, is_active=True
    ).exists()


def test_owner_restores_every_seat(auth_client, user, organization, workspace):
    act_as(user, organization, Level.OWNER)
    target = person(
        organization,
        workspace,
        Level.MEMBER,
        "react-owner",
        ws_level=Level.WORKSPACE_ADMIN,
    )
    other = another_workspace(organization, user, "React owner other")
    give_seat(target, organization, other, Level.WORKSPACE_MEMBER)
    deactivate(target, organization)

    response = reactivate(auth_client, target)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert is_active(target, workspace)
    assert is_active(target, other)


def test_default_workspace_admin_still_adds_the_default_seat(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(
        organization, workspace, Level.VIEWER, "react-default", ws_level=None
    )
    WorkspaceMembership._base_manager.filter(user=target).delete()
    deactivate(target, organization)

    response = reactivate(auth_client, target)

    assert response.status_code == status.HTTP_200_OK, response.data
    row = seat(target, workspace)
    assert row.is_active
    assert row.level == Level.WORKSPACE_VIEWER
