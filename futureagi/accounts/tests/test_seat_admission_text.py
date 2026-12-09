"""An organization Member acts as a Workspace Admin through a seat only when
the seat holds a Workspace Admin role text and ranks at Workspace Admin.

A seat whose role text is an organization role ("Owner", "Admin") ranks as
Workspace Admin, but it is not a Workspace Admin seat: its holder may not add
members, invite to the workspace or change seats there.
"""

import pytest

from accounts.services.offboarding import workspace_rank
from accounts.tests.test_offboard_actor_rank import (  # noqa: F401
    act_as,
    assert_refused,
    local_only,
    person,
)
from accounts.tests.test_role_change_actor_rank import (
    act_as_workspace_admin,
    assert_unseated,
    rewrite_ws_role,
    seat,
    unseated,
)
from accounts.tests.test_seat_level_clamp import (
    ORG_ROLE_TEXT,
    act_as_org_role_text_seat,
    seat_by_invite,
    set_seat,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import get_effective_workspace_level

pytestmark = pytest.mark.django_db


@ORG_ROLE_TEXT
def test_org_role_text_seat_still_ranks_workspace_admin(
    user, organization, workspace, text
):
    from accounts.services.offboarding import holds_workspace_admin_seat

    act_as_org_role_text_seat(user, organization, workspace, text)
    assert workspace_rank("Member", user, workspace) == Level.WORKSPACE_ADMIN
    assert not holds_workspace_admin_seat(user, workspace)


@ORG_ROLE_TEXT
def test_org_role_text_seat_acts_as_member_in_permission_checks(
    user, organization, workspace, text
):
    act_as_org_role_text_seat(user, organization, workspace, text)
    assert get_effective_workspace_level(user, workspace.pk) == Level.WORKSPACE_MEMBER


@ORG_ROLE_TEXT
def test_member_add_refuses_an_org_role_text_seat(
    auth_client, user, organization, workspace, text
):
    act_as_org_role_text_seat(user, organization, workspace, text)
    target = unseated(organization, Level.MEMBER, f"strict-add-{text.lower()}")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert_refused(response)
    assert_unseated(target, workspace)


@ORG_ROLE_TEXT
def test_workspace_invite_refuses_an_org_role_text_seat(
    auth_client, user, organization, workspace, text
):
    act_as_org_role_text_seat(user, organization, workspace, text)
    target = unseated(organization, Level.MEMBER, f"strict-inv-{text.lower()}")
    response = seat_by_invite(
        auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )
    assert_refused(response)
    assert_unseated(target, workspace)


@ORG_ROLE_TEXT
def test_seat_change_refuses_an_org_role_text_seat(
    auth_client, user, organization, workspace, text
):
    act_as_org_role_text_seat(user, organization, workspace, text)
    target = person(
        organization,
        workspace,
        Level.MEMBER,
        f"strict-chg-{text.lower()}",
        ws_level=Level.WORKSPACE_VIEWER,
    )
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_MEMBER
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


def test_workspace_admin_seat_still_adds_members(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    assert get_effective_workspace_level(user, workspace.pk) == Level.WORKSPACE_ADMIN
    target = unseated(organization, Level.MEMBER, "strict-add-genuine")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == 201, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


def test_legacy_workspace_admin_label_still_adds_members(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.MEMBER)
    set_seat(user, workspace, role="Workspace Admin", level=Level.WORKSPACE_ADMIN)
    assert get_effective_workspace_level(user, workspace.pk) == Level.WORKSPACE_ADMIN
    target = unseated(organization, Level.MEMBER, "strict-add-legacy")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == 201, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER
