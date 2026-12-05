"""A workspace membership only ever stores a role the platform reads.

``WorkspaceMembership.role`` is a ``CharField`` whose choices are not checked on
save, so the write paths check it through ``require_workspace_role``.
"""

import pytest

from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import (
    WORKSPACE_ROLE_VALUES,
    UnknownWorkspaceRole,
    create_workspace_membership,
    require_workspace_role,
    workspace_role_and_level,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

UNKNOWN_ROLES = [
    "",
    "superuser",
    "workspace_owner",
    "Workspace Owner",
    "OWNER",
    "workspace_admin ",
    None,
    8,
    ["workspace_admin"],
    {"role": "Owner"},
]


def test_the_accepted_roles_are_the_ones_the_platform_reads():
    assert WORKSPACE_ROLE_VALUES == set(Level.STRING_TO_LEVEL)
    assert {role.value for role in OrganizationRoles} <= WORKSPACE_ROLE_VALUES


@pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
def test_each_known_role_is_accepted(role):
    assert require_workspace_role(role) == role


@pytest.mark.parametrize("role", list(OrganizationRoles))
def test_the_role_constants_are_accepted(role):
    assert require_workspace_role(role) == role


@pytest.mark.parametrize("role", UNKNOWN_ROLES)
def test_anything_else_is_refused(role):
    with pytest.raises(UnknownWorkspaceRole, match="Unknown workspace role"):
        require_workspace_role(role)


@pytest.mark.parametrize(
    ("role", "stored"),
    [
        ("Owner", ("workspace_admin", Level.WORKSPACE_ADMIN)),
        ("Admin", ("workspace_admin", Level.WORKSPACE_ADMIN)),
        ("Member", ("workspace_member", Level.WORKSPACE_MEMBER)),
        ("Viewer", ("workspace_viewer", Level.WORKSPACE_VIEWER)),
        (OrganizationRoles.OWNER, ("workspace_admin", Level.WORKSPACE_ADMIN)),
        ("workspace_admin", ("workspace_admin", Level.WORKSPACE_ADMIN)),
        ("workspace_viewer", ("workspace_viewer", Level.WORKSPACE_VIEWER)),
        ("Workspace Member", ("Workspace Member", Level.WORKSPACE_MEMBER)),
    ],
)
def test_a_membership_stores_a_workspace_role_and_its_level(role, stored):
    assert workspace_role_and_level(role) == stored


@pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
def test_no_stored_level_is_above_workspace_admin(role):
    stored_role, level = workspace_role_and_level(role)

    assert stored_role in WORKSPACE_ROLE_VALUES
    assert type(stored_role) is str
    assert level <= Level.WORKSPACE_ADMIN


@pytest.mark.parametrize("role", UNKNOWN_ROLES)
def test_the_stored_role_refuses_anything_else(role):
    with pytest.raises(UnknownWorkspaceRole):
        workspace_role_and_level(role)


def _other_workspace(user, organization):
    return Workspace.objects.create(
        name="Role checks", organization=organization, created_by=user
    )


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["superuser", "Workspace Owner", None])
def test_the_create_service_writes_nothing_for_an_unknown_role(
    user, organization, role
):
    other = _other_workspace(user, organization)

    with pytest.raises(UnknownWorkspaceRole):
        create_workspace_membership(workspace=other, user=user, role=role)

    assert not WorkspaceMembership._base_manager.filter(workspace=other).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
def test_the_create_service_stores_each_known_role(user, organization, role):
    other = _other_workspace(user, organization)

    membership = create_workspace_membership(workspace=other, user=user, role=role)

    membership.refresh_from_db()
    assert membership.role == role
