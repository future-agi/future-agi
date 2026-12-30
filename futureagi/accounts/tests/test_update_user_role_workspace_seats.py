"""Role changes through ``POST /accounts/update-user/`` and workspace seats.

A member who leaves Admin or Owner keeps each workspace seat of that
organization at no more than the new role's workspace level, and the change is
recorded in the organization's audit log.
"""

import pytest
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import is_workspace_admin

pytestmark = pytest.mark.django_db

UPDATE_USER_URL = "/accounts/update-user/"


def _organization(name):
    """An organization with a default workspace and a second one."""
    org = Organization.objects.create(name=name)
    workspaces = [
        Workspace.objects.create(
            name=f"{name}-{label}",
            organization=org,
            is_default=label == "default",
            is_active=True,
        )
        for label in ("default", "second")
    ]
    return org, workspaces


def _account(org, email, level):
    return User.objects.create_user(
        email=email,
        password="testpass123",
        name=email.split("@")[0],
        organization=org,
        organization_role=Level.to_org_string(level),
    )


def _join(account, org, level, seats=(), *, is_active=True):
    """Give ``account`` a membership row in ``org`` and ``seats``, a list of
    (workspace, level) pairs."""
    membership = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=org,
        role=Level.to_org_string(level),
        level=level,
        is_active=is_active,
    )
    for workspace, seat_level in seats:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=account,
            organization_membership=membership,
            role=Level.to_ws_role(seat_level),
            level=seat_level,
            is_active=is_active,
        )


def _member(org, name, level, seats=()):
    account = _account(org, f"{name}@futureagi.com", level)
    _join(account, org, level, seats)
    return account


def _admin_seats(workspaces):
    return [(workspace, Level.WORKSPACE_ADMIN) for workspace in workspaces]


def _seat(account, workspace):
    return WorkspaceMembership.no_workspace_objects.get(
        user=account, workspace=workspace
    )


def _seat_levels(account, workspaces):
    return [_seat(account, workspace).level for workspace in workspaces]


def _org_level(account, org):
    membership = OrganizationMembership.no_workspace_objects.get(
        user=account, organization=org
    )
    return membership.level


def _role_audit_rows(org, account):
    rows = AuditLog.no_workspace_objects.filter(
        organization=org,
        action=AuditAction.MEMBER_ROLE_UPDATED,
        target_id=account.id,
    )
    return list(rows)


def _post(client, actor, target, **fields):
    client.force_authenticate(user=actor)
    payload = {"user_id": str(target.id), **fields}
    return client.post(UPDATE_USER_URL, payload, format="json")


def _update(client, actor, target, **fields):
    response = _post(client, actor, target, **fields)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json() == {
        "status": True,
        "result": "User updated successfully.",
    }


def _set_role(client, actor, target, role):
    _update(client, actor, target, organization_role=role)


@pytest.mark.parametrize("old_level", [Level.ADMIN, Level.OWNER])
@pytest.mark.parametrize(
    ("new_role", "new_level", "seat_level"),
    [
        (OrganizationRoles.MEMBER, Level.MEMBER, Level.WORKSPACE_MEMBER),
        (OrganizationRoles.OPERATOR, Level.OPERATOR, Level.WORKSPACE_OPERATOR),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER, Level.WORKSPACE_VIEWER),
        (OrganizationRoles.WORKSPACE_ADMIN, Level.MEMBER, Level.WORKSPACE_MEMBER),
    ],
)
def test_leaving_admin_or_owner_lowers_every_workspace_seat(
    api_client, old_level, new_role, new_level, seat_level
):
    org, workspaces = _organization("demote-org")
    owner = _member(org, "owner", Level.OWNER, _admin_seats(workspaces))
    target = _member(org, "target", old_level, _admin_seats(workspaces))

    _set_role(api_client, owner, target, new_role)

    assert _org_level(target, org) == new_level
    target = User.objects.get(pk=target.pk)
    can_write = new_level >= Level.MEMBER
    for workspace in workspaces:
        seat = _seat(target, workspace)
        assert seat.level == seat_level
        assert seat.role == Level.to_ws_role(seat_level)
        assert seat.is_active is True
        assert is_workspace_admin(target, workspace) is False
        assert target.can_write_to_workspace(workspace) is can_write
        # The acting Owner's seats are locked with the target's and kept.
        assert _seat(owner, workspace).level == Level.WORKSPACE_ADMIN

    (entry,) = _role_audit_rows(org, target)
    assert entry.scope == AuditScope.ORGANIZATION
    assert entry.actor_id == owner.id
    assert entry.changes == {
        "org_level": {"old": old_level, "new": new_level},
        "lowered_workspaces": len(workspaces),
    }


def test_owner_demoting_themselves_lowers_their_seats(api_client):
    org, workspaces = _organization("self-demote-org")
    _member(org, "other-owner", Level.OWNER)
    owner = _member(org, "owner", Level.OWNER, _admin_seats(workspaces))

    _set_role(api_client, owner, owner, OrganizationRoles.MEMBER)

    assert _org_level(owner, org) == Level.MEMBER
    assert set(_seat_levels(owner, workspaces)) == {Level.WORKSPACE_MEMBER}


def test_owner_to_admin_keeps_workspace_admin_seats(api_client):
    org, workspaces = _organization("owner-to-admin-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _member(org, "target", Level.OWNER, _admin_seats(workspaces))

    _set_role(api_client, owner, target, OrganizationRoles.ADMIN)

    assert _org_level(target, org) == Level.ADMIN
    assert set(_seat_levels(target, workspaces)) == {Level.WORKSPACE_ADMIN}
    (entry,) = _role_audit_rows(org, target)
    assert entry.changes == {"org_level": {"old": Level.OWNER, "new": Level.ADMIN}}


def test_seats_at_or_below_the_new_level_are_kept(api_client):
    org, workspaces = _organization("mixed-seats-org")
    owner = _member(org, "owner", Level.OWNER)
    seats = [
        (workspaces[0], Level.WORKSPACE_ADMIN),
        (workspaces[1], Level.WORKSPACE_VIEWER),
    ]
    target = _member(org, "target", Level.ADMIN, seats)

    _set_role(api_client, owner, target, OrganizationRoles.MEMBER)

    assert _seat_levels(target, workspaces) == [
        Level.WORKSPACE_MEMBER,
        Level.WORKSPACE_VIEWER,
    ]
    (entry,) = _role_audit_rows(org, target)
    assert entry.changes["lowered_workspaces"] == 1


def test_inactive_and_role_only_seats_are_lowered_too(api_client):
    org, workspaces = _organization("stored-seats-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _member(org, "target", Level.ADMIN, _admin_seats(workspaces))
    # One seat is ranked by its role text alone, the other is switched off.
    seats = WorkspaceMembership.no_workspace_objects.filter(user=target)
    seats.filter(workspace=workspaces[0]).update(level=None)
    seats.filter(workspace=workspaces[1]).update(is_active=False)

    _set_role(api_client, owner, target, OrganizationRoles.MEMBER_VIEW_ONLY)

    role_only, inactive = (_seat(target, workspace) for workspace in workspaces)
    for seat in (role_only, inactive):
        assert seat.level == Level.WORKSPACE_VIEWER
        assert seat.role == OrganizationRoles.WORKSPACE_VIEWER
    assert role_only.is_active is True
    assert inactive.is_active is False


def test_account_without_a_membership_row_has_its_seats_lowered(api_client):
    org, (workspace, _) = _organization("legacy-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _account(org, "legacy@futureagi.com", Level.ADMIN)
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=target,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    _set_role(api_client, owner, target, OrganizationRoles.MEMBER_VIEW_ONLY)

    target = User.objects.get(pk=target.pk)
    assert target.organization_role == OrganizationRoles.MEMBER_VIEW_ONLY
    assert _seat(target, workspace).level == Level.WORKSPACE_VIEWER
    assert target.can_write_to_workspace(workspace) is False
    (entry,) = _role_audit_rows(org, target)
    assert entry.changes == {
        "org_level": {"old": Level.ADMIN, "new": Level.VIEWER},
        "lowered_workspaces": 1,
    }


def test_seats_in_another_organization_are_kept(api_client):
    org, workspaces = _organization("home-org")
    other_org, other_workspaces = _organization("other-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _member(org, "target", Level.ADMIN, _admin_seats(workspaces))
    _join(target, other_org, Level.ADMIN, _admin_seats(other_workspaces))

    _set_role(api_client, owner, target, OrganizationRoles.MEMBER_VIEW_ONLY)

    assert set(_seat_levels(target, workspaces)) == {Level.WORKSPACE_VIEWER}
    assert _org_level(target, other_org) == Level.ADMIN
    for workspace in other_workspaces:
        seat = _seat(target, workspace)
        assert seat.level == Level.WORKSPACE_ADMIN
        assert seat.role == OrganizationRoles.WORKSPACE_ADMIN
    assert _role_audit_rows(other_org, target) == []


@pytest.mark.parametrize(
    ("new_role", "new_level"),
    [
        (OrganizationRoles.ADMIN, Level.ADMIN),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
    ],
)
def test_role_change_from_member_keeps_granted_seats(api_client, new_role, new_level):
    """A Workspace Admin seat granted to an org Member is a separate grant."""
    org, workspaces = _organization("member-org")
    owner = _member(org, "owner", Level.OWNER)
    seats = [
        (workspaces[0], Level.WORKSPACE_ADMIN),
        (workspaces[1], Level.WORKSPACE_MEMBER),
    ]
    target = _member(org, "target", Level.MEMBER, seats)

    _set_role(api_client, owner, target, new_role)

    assert _org_level(target, org) == new_level
    assert _seat_levels(target, workspaces) == [
        Level.WORKSPACE_ADMIN,
        Level.WORKSPACE_MEMBER,
    ]
    (entry,) = _role_audit_rows(org, target)
    assert entry.changes == {"org_level": {"old": Level.MEMBER, "new": new_level}}


def test_name_and_role_change_together(api_client):
    org, workspaces = _organization("name-and-role-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _member(org, "target", Level.ADMIN, _admin_seats(workspaces))

    fields = {"name": "New Name", "organization_role": OrganizationRoles.MEMBER}
    _update(api_client, owner, target, **fields)

    target.refresh_from_db()
    assert target.name == "New Name"
    assert target.organization_role == OrganizationRoles.MEMBER
    assert set(_seat_levels(target, workspaces)) == {Level.WORKSPACE_MEMBER}


def test_name_change_keeps_role_and_seats(api_client):
    org, workspaces = _organization("name-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _member(org, "target", Level.ADMIN, _admin_seats(workspaces))

    _update(api_client, owner, target, name="New Name")

    target.refresh_from_db()
    assert target.name == "New Name"
    assert target.organization_role == OrganizationRoles.ADMIN
    assert _org_level(target, org) == Level.ADMIN
    assert set(_seat_levels(target, workspaces)) == {Level.WORKSPACE_ADMIN}
    assert _role_audit_rows(org, target) == []


def test_deactivated_member_keeps_membership_and_seats(api_client):
    org, workspaces = _organization("deactivated-org")
    owner = _member(org, "owner", Level.OWNER)
    target = _account(org, "target@futureagi.com", Level.ADMIN)
    _join(target, org, Level.ADMIN, _admin_seats(workspaces), is_active=False)

    _set_role(api_client, owner, target, OrganizationRoles.MEMBER)

    assert _org_level(target, org) == Level.ADMIN
    for workspace in workspaces:
        seat = _seat(target, workspace)
        assert seat.level == Level.WORKSPACE_ADMIN
        assert seat.is_active is False
    assert _role_audit_rows(org, target) == []


@pytest.mark.parametrize(
    ("level", "message"),
    [
        (Level.OWNER, "Cannot demote the last owner."),
        (Level.ADMIN, "Only owners can change roles in organization"),
    ],
)
def test_refused_role_change_keeps_seats(api_client, level, message):
    org, workspaces = _organization("refused-org")
    actor = _member(org, "actor", level, _admin_seats(workspaces))

    response = _post(
        api_client, actor, actor, organization_role=OrganizationRoles.MEMBER
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["message"] == message
    assert _org_level(actor, org) == level
    assert set(_seat_levels(actor, workspaces)) == {Level.WORKSPACE_ADMIN}
    assert _role_audit_rows(org, actor) == []
