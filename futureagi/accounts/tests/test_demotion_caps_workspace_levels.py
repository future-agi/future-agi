"""Lowering a person's organization level lowers their workspace roles with it.

When an organization level change lowers a person and the request does not send
``workspace_access``, each of the person's workspace roles in that
organization above the new level comes down to it (Viewer -> Workspace Viewer,
Member -> Workspace Member). No row is removed, so the person keeps reading.
A request that sends ``workspace_access``, or a ``ws_level`` for one
workspace, keeps the roles it names.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import update_member_role
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = pytest.mark.django_db


def _person(organization, org_level, rows):
    """A fresh person; ``rows`` is ``[(workspace, level, role-or-None)]``."""
    person = User.objects.create_user(
        email=f"dc-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Demotion Person",
        organization=organization,
        organization_role=Level.to_org_string(org_level),
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=Level.to_org_string(org_level),
        level=org_level,
        is_active=True,
    )
    for workspace, level, role in rows:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=person,
            role=role or Level.to_ws_role(level),
            level=level,
            is_active=True,
            organization_membership=membership,
        )
    return person


def _row(person, workspace):
    return WorkspaceMembership._base_manager.get(user=person, workspace=workspace)


def _change(owner, organization, person, org_level, **extra):
    set_workspace_context(organization=organization, user=owner)
    return update_member_role(
        organization=organization,
        actor=owner,
        target_user_id=person.id,
        org_level=org_level,
        **extra,
    )


@pytest.fixture
def side(organization, user):
    return Workspace.objects.create(
        name=f"Side {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


class TestDemotionCaps:
    def test_member_to_viewer_caps_every_row_without_removing_it(
        self, user, organization, workspace, side
    ):
        person = _person(
            organization,
            Level.MEMBER,
            [
                (workspace, Level.WORKSPACE_MEMBER, None),
                (side, Level.WORKSPACE_ADMIN, None),
            ],
        )

        changes = _change(user, organization, person, Level.VIEWER)

        for ws in (workspace, side):
            row = _row(person, ws)
            assert row.level == Level.WORKSPACE_VIEWER
            assert row.role == Level.to_ws_role(Level.WORKSPACE_VIEWER)
            assert row.is_active and not row.deleted
            assert person.can_read_from_workspace(ws)
            assert not person.can_write_to_workspace(ws)
        assert changes["capped_workspaces"] == 2

    def test_admin_to_member_caps_admin_rows_to_workspace_member(
        self, user, organization, workspace, side
    ):
        person = _person(
            organization,
            Level.ADMIN,
            [
                (workspace, Level.WORKSPACE_ADMIN, None),
                (side, Level.WORKSPACE_ADMIN, None),
            ],
        )

        _change(user, organization, person, Level.MEMBER)

        for ws in (workspace, side):
            row = _row(person, ws)
            assert row.level == Level.WORKSPACE_MEMBER
            assert row.role == Level.to_ws_role(Level.WORKSPACE_MEMBER)
            assert row.is_active

    def test_a_legacy_row_without_a_level_is_capped_by_its_role(
        self, user, organization, workspace
    ):
        person = _person(
            organization, Level.MEMBER, [(workspace, None, "workspace_member")]
        )

        _change(user, organization, person, Level.VIEWER)

        row = _row(person, workspace)
        assert row.level_or_legacy == Level.WORKSPACE_VIEWER
        assert not person.can_write_to_workspace(workspace)

    def test_ws_level_sent_for_one_workspace_wins_there(
        self, user, organization, workspace, side
    ):
        person = _person(
            organization,
            Level.MEMBER,
            [
                (workspace, Level.WORKSPACE_MEMBER, None),
                (side, Level.WORKSPACE_MEMBER, None),
            ],
        )

        _change(
            user,
            organization,
            person,
            Level.VIEWER,
            ws_level=Level.WORKSPACE_MEMBER,
            workspace_id=workspace.id,
        )

        assert _row(person, workspace).level == Level.WORKSPACE_MEMBER
        assert _row(person, side).level == Level.WORKSPACE_VIEWER


class TestUnchanged:
    def test_explicit_workspace_access_is_kept_as_sent(
        self, user, organization, workspace
    ):
        person = _person(
            organization, Level.MEMBER, [(workspace, Level.WORKSPACE_MEMBER, None)]
        )

        changes = _change(
            user,
            organization,
            person,
            Level.VIEWER,
            workspace_access=[
                {"workspace_id": workspace.id, "level": Level.WORKSPACE_MEMBER}
            ],
            workspace_access_provided=True,
        )

        assert _row(person, workspace).level == Level.WORKSPACE_MEMBER
        assert person.can_write_to_workspace(workspace)
        assert "capped_workspaces" not in changes

    def test_rows_already_at_the_new_level_are_untouched(
        self, user, organization, workspace
    ):
        person = _person(
            organization, Level.MEMBER, [(workspace, Level.WORKSPACE_VIEWER, None)]
        )
        before = _row(person, workspace).updated_at

        changes = _change(user, organization, person, Level.VIEWER)

        row = _row(person, workspace)
        assert row.level == Level.WORKSPACE_VIEWER
        assert row.updated_at == before
        assert "capped_workspaces" not in changes

    def test_a_promotion_caps_nothing(self, user, organization, workspace):
        person = _person(
            organization, Level.VIEWER, [(workspace, Level.WORKSPACE_VIEWER, None)]
        )

        changes = _change(user, organization, person, Level.MEMBER)

        assert _row(person, workspace).level == Level.WORKSPACE_VIEWER
        assert "capped_workspaces" not in changes

    def test_rows_in_another_organization_are_untouched(
        self, user, organization, workspace
    ):
        other_org = Organization.objects.create(name="Other Demotion Org")
        other_ws = Workspace.no_workspace_objects.create(
            name="Other Demotion Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        person = _person(
            organization, Level.MEMBER, [(workspace, Level.WORKSPACE_MEMBER, None)]
        )
        other_membership = OrganizationMembership.no_workspace_objects.create(
            user=person,
            organization=other_org,
            role=Level.to_org_string(Level.MEMBER),
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=other_ws,
            user=person,
            role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
            organization_membership=other_membership,
        )

        _change(user, organization, person, Level.VIEWER)

        assert _row(person, workspace).level == Level.WORKSPACE_VIEWER
        assert _row(person, other_ws).level == Level.WORKSPACE_MEMBER
