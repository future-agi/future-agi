"""A demotion never raises a workspace seat.

A seat lowered at v1.59.1 by rewriting only its role text keeps an older,
higher stored level, and acts at the level its role text names. Lowering the
person's organization level caps their seats at the new level; a seat that
already acts below the cap is left as it is.
"""

import uuid

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership, effective_seat_level
from accounts.services.member_role_service import update_member_role
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = pytest.mark.django_db


def _org_admin_with_seat(organization, workspace, *, role):
    person = User.objects.create_user(
        email=f"dcs-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Demotion Seat",
        organization=organization,
        organization_role=Level.to_org_string(Level.ADMIN),
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=Level.to_org_string(Level.ADMIN),
        level=Level.ADMIN,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=person,
        role=role,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
        organization_membership=membership,
    )
    return person


def _demote_to_member(owner, organization, person):
    set_workspace_context(organization=organization, user=owner)
    return update_member_role(
        organization=organization,
        actor=owner,
        target_user_id=person.id,
        org_level=Level.MEMBER,
    )


def _seat(person, workspace):
    return WorkspaceMembership._base_manager.get(user=person, workspace=workspace)


def test_a_seat_lowered_by_role_text_stays_viewer_after_a_demotion(
    user, organization, workspace
):
    person = _org_admin_with_seat(organization, workspace, role="workspace_viewer")

    changes = _demote_to_member(user, organization, person)

    seat = _seat(person, workspace)
    assert seat.role == "workspace_viewer"
    assert effective_seat_level(seat) == Level.WORKSPACE_VIEWER
    assert not person.can_write_to_workspace(workspace)
    assert "capped_workspaces" not in changes


def test_a_workspace_admin_seat_is_capped_to_workspace_member(
    user, organization, workspace
):
    person = _org_admin_with_seat(organization, workspace, role="workspace_admin")

    changes = _demote_to_member(user, organization, person)

    seat = _seat(person, workspace)
    assert seat.level == Level.WORKSPACE_MEMBER
    assert seat.role == Level.to_ws_role(Level.WORKSPACE_MEMBER)
    assert changes["capped_workspaces"] == 1
