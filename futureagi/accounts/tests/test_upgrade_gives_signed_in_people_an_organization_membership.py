"""A signed-in person with an organization and no membership row gets one.

An active person whose ``organization`` is set and who has no organization
membership row in any state for it gets one active membership: Viewer, or Owner
only when they are the uninvited sole active person of an organization with no
membership row, with ``organization_role`` "Owner". Their active workspace
memberships in that organization with no organization membership are linked to
it. A removed member (inactive row), a pair with only a soft-deleted row, and an
inactive person get nothing. Every created and linked id is listed in the audit
table, which the reverse keeps along with every row it lists.
"""

import importlib
import uuid
from functools import cache

import pytest
from django.db import connections
from django.db.migrations import RunPython, RunSQL
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.tests.production_path import PASSWORD

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("accounts", "0044_service_grant_run_authorization")
STEP = ("accounts", "0045_org_membership_for_signed_in_users")
AUDIT_TABLE = "accounts_org_membership_backfill_0045"
CREATED = "organization_membership"
LINKED = "workspace_membership"
MEMBERSHIP_ROW = ("organization_id", "role", "level", "is_active", "deleted")


def step_module():
    return importlib.import_module(f"accounts.migrations.{STEP[1]}")


@pytest.fixture(autouse=True)
def migration_module():
    """Every test needs this migration; without it each one stops here, before
    any read of the audit table it creates."""
    return step_module()


@cache
def historical_apps():
    return MigrationLoader(None, ignore_no_migrations=True).project_state(STEP).apps


def forward(**options):
    """Run the migration's forward function directly, as the executor would."""
    step = step_module().give_signed_in_people_their_organization_membership
    clear_workspace_context()
    with connections["default"].schema_editor(atomic=False) as editor:
        step(historical_apps(), editor, **options)
    clear_workspace_context()


def walk_back_and_forward(check):
    """Unapply this migration, run ``check``, then migrate every app to its leaf."""
    clear_workspace_context()
    connection = connections["default"]
    try:
        MigrationExecutor(connection).migrate([PREVIOUS])
        clear_workspace_context()
        check()
    finally:
        executor = MigrationExecutor(connection)
        # Back to every leaf: unapplying accounts also unapplies other
        # apps' migrations that depend on it, which a later test needs.
        executor.migrate(executor.loader.graph.leaf_nodes())
        clear_workspace_context()


def audit_rows():
    """Every (kind, id) the audit table lists. The table outlives a test's data,
    so tests compare what a run adds to it."""
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT kind, row_id FROM accounts_org_membership_backfill_0045")
        return {(kind, str(row_id)) for kind, row_id in cursor.fetchall()}


def audit_table_exists():
    connection = connections["default"]
    with connection.cursor() as cursor:
        return AUDIT_TABLE in connection.introspection.table_names(cursor)


def slug(label):
    return label.lower().replace(" ", "-")


def organization(label):
    clear_workspace_context()
    return Organization.objects.create(name=f"{label} Org")


def person(organization, label, role, *, active=True, invited_by=None):
    """An account with ``organization`` set and no membership row, as the AI
    invite and the Appsmith admin create leave it."""
    clear_workspace_context()
    user = User.objects.create_user(
        email=f"{slug(label)}-{uuid.uuid4().hex[:8]}@example.test",
        password=PASSWORD,
        name=f"{label.title()} Person",
        organization=organization,
        organization_role=role,
    )
    changes = {}
    if not active:
        changes["is_active"] = False
    if invited_by is not None:
        changes["invited_by"] = invited_by
    if changes:
        User._base_manager.filter(pk=user.pk).update(**changes)
    assert not OrganizationMembership._base_manager.filter(user=user).exists()
    return user


def membership(user, organization, role, level, **state):
    clear_workspace_context()
    (row,) = OrganizationMembership._base_manager.bulk_create(
        [
            OrganizationMembership(
                user=user, organization=organization, role=role, level=level, **state
            )
        ]
    )
    return row


def team_workspace(organization, created_by):
    clear_workspace_context()
    return Workspace.no_workspace_objects.create(
        name="Team",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=created_by,
    )


def seat(user, workspace, *, is_active=True):
    """A workspace membership with no organization membership."""
    clear_workspace_context()
    (row,) = WorkspaceMembership._base_manager.bulk_create(
        [
            WorkspaceMembership(
                workspace=workspace,
                user=user,
                role=OrganizationRoles.WORKSPACE_MEMBER,
                level=Level.WORKSPACE_MEMBER,
                is_active=is_active,
            )
        ]
    )
    return row


def memberships_of(user):
    clear_workspace_context()
    rows = OrganizationMembership._base_manager.filter(user=user).order_by("pk")
    return list(rows.values_list(*MEMBERSHIP_ROW))


def link_of(row):
    clear_workspace_context()
    return (
        WorkspaceMembership._base_manager.filter(pk=row.pk)
        .values_list("organization_membership_id", flat=True)
        .get()
    )


def every_row():
    clear_workspace_context()
    return {
        model.__name__: list(model._base_manager.order_by("pk").values())
        for model in (OrganizationMembership, WorkspaceMembership, User)
    }


def team_with_a_member_row(label):
    """An organization whose Admin already has a membership row."""
    team = organization(label)
    admin = person(team, f"{label}-admin", OrganizationRoles.ADMIN)
    membership(admin, team, OrganizationRoles.ADMIN, Level.ADMIN)
    return team, admin


def test_a_person_without_a_row_gets_viewer_and_their_seat_is_linked():
    team, admin = team_with_a_member_row("Viewer")
    member = person(team, "member", OrganizationRoles.MEMBER)
    workspace = team_workspace(team, admin)
    linked_seat = seat(member, workspace)
    other_workspace = team_workspace(organization("Elsewhere"), admin)
    elsewhere_seat = seat(member, other_workspace)
    before = audit_rows()

    forward()

    assert memberships_of(member) == [(team.pk, "Viewer", Level.VIEWER, True, False)]
    created = OrganizationMembership._base_manager.get(user=member)
    assert created.removed_at is None
    assert link_of(linked_seat) == created.pk
    # A seat in another organization's workspace is not this pair's to link.
    assert link_of(elsewhere_seat) is None
    assert audit_rows() - before == {
        (CREATED, str(created.pk)),
        (LINKED, str(linked_seat.pk)),
    }


def test_an_inactive_seat_is_not_linked():
    team, admin = team_with_a_member_row("Inactive Seat")
    member = person(team, "member", OrganizationRoles.MEMBER)
    held_seat = seat(member, team_workspace(team, admin), is_active=False)

    forward()

    assert memberships_of(member) == [(team.pk, "Viewer", Level.VIEWER, True, False)]
    assert link_of(held_seat) is None


def test_a_removed_member_gets_nothing():
    team, admin = team_with_a_member_row("Removed")
    removed = person(team, "removed", OrganizationRoles.MEMBER)
    membership(
        removed,
        team,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        is_active=False,
        removed_at=timezone.now(),
    )
    removed_seat = seat(removed, team_workspace(team, admin))
    before = every_row()
    tracked = audit_rows()

    forward()

    assert every_row() == before
    assert memberships_of(removed) == [
        (team.pk, OrganizationRoles.MEMBER, Level.MEMBER, False, False)
    ]
    assert link_of(removed_seat) is None
    assert audit_rows() == tracked


def test_a_soft_deleted_row_means_nothing_is_created():
    team, admin = team_with_a_member_row("Soft Deleted")
    cancelled = person(team, "cancelled", OrganizationRoles.MEMBER)
    membership(
        cancelled,
        team,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        deleted=True,
        deleted_at=timezone.now(),
    )
    before = every_row()
    tracked = audit_rows()

    forward()

    assert every_row() == before
    assert memberships_of(cancelled) == [
        (team.pk, OrganizationRoles.MEMBER, Level.MEMBER, True, True)
    ]
    assert audit_rows() == tracked


def test_the_sole_owner_of_an_organization_with_no_rows_gets_owner():
    solo = organization("Solo")
    owner = person(solo, "owner", OrganizationRoles.OWNER)

    forward()

    assert memberships_of(owner) == [(solo.pk, "Owner", Level.OWNER, True, False)]


def test_an_owner_string_in_an_organization_with_rows_gets_viewer():
    team, _ = team_with_a_member_row("Owner String")
    claimed = person(team, "claimed-owner", OrganizationRoles.OWNER)

    forward()

    assert memberships_of(claimed) == [(team.pk, "Viewer", Level.VIEWER, True, False)]


def test_two_owner_strings_in_an_organization_with_no_rows_both_get_viewer():
    pair = organization("Two Owners")
    first = person(pair, "first-owner", OrganizationRoles.OWNER)
    second = person(pair, "second-owner", OrganizationRoles.OWNER)

    forward()

    for owner_string in (first, second):
        assert memberships_of(owner_string) == [
            (pair.pk, "Viewer", Level.VIEWER, True, False)
        ]


def test_an_invited_sole_owner_string_gets_viewer():
    inviter = person(organization("Inviter"), "inviter", OrganizationRoles.OWNER)
    invited_org = organization("Invited")
    invited = person(
        invited_org, "invited", OrganizationRoles.OWNER, invited_by=inviter
    )

    forward()

    assert memberships_of(invited) == [
        (invited_org.pk, "Viewer", Level.VIEWER, True, False)
    ]


def test_an_inactive_person_gets_nothing():
    team, _ = team_with_a_member_row("Inactive")
    gone = person(team, "gone", OrganizationRoles.MEMBER, active=False)
    solo = organization("Inactive Solo")
    gone_owner = person(solo, "gone-owner", OrganizationRoles.OWNER, active=False)
    tracked = audit_rows()

    forward()

    assert memberships_of(gone) == []
    assert memberships_of(gone_owner) == []
    assert audit_rows() == tracked


def test_the_output_gives_counts_and_names_nobody(capsys):
    team, admin = team_with_a_member_row("Counted")
    member = person(team, "counted", OrganizationRoles.MEMBER)
    seat(member, team_workspace(team, admin))
    capsys.readouterr()

    forward()

    output = capsys.readouterr().out
    assert "1 signed-in people given an organization membership" in output
    created = OrganizationMembership._base_manager.get(user=member)
    for named in (member.pk, member.email, member.name, team.pk, team.name, created.pk):
        assert str(named) not in output, named


def test_a_second_run_creates_nothing():
    team, admin = team_with_a_member_row("Twice")
    member = person(team, "member", OrganizationRoles.MEMBER)
    seat(member, team_workspace(team, admin))
    forward()
    before = every_row()
    tracked = audit_rows()

    forward()

    assert every_row() == before
    assert audit_rows() == tracked


def test_a_run_stopped_after_one_batch_is_finished_by_the_next_run():
    team, _ = team_with_a_member_row("Batched")
    people = [person(team, f"member-{n}", OrganizationRoles.MEMBER) for n in (1, 2)]

    # Batches run over every active person with an organization, here the Admin
    # and the two members, so one-person batches need three to reach both.
    forward(batch_size=1, batches=1)
    served = [user for user in people if memberships_of(user)]
    assert len(served) <= 1

    forward(batch_size=1)

    for user in people:
        assert memberships_of(user) == [(team.pk, "Viewer", Level.VIEWER, True, False)]


def test_the_reverse_keeps_every_created_row_link_and_the_audit_table():
    operations = step_module().Migration.operations
    assert [type(operation) for operation in operations] == [RunSQL, RunPython]
    assert operations[0].reverse_sql == RunSQL.noop
    assert operations[1].reverse_code is RunPython.noop

    team, admin = team_with_a_member_row("Reverse")
    member = person(team, "member", OrganizationRoles.MEMBER)
    linked_seat = seat(member, team_workspace(team, admin))
    tracked = audit_rows()
    forward()
    created = OrganizationMembership._base_manager.get(user=member)
    listed = {(CREATED, str(created.pk)), (LINKED, str(linked_seat.pk))}
    assert audit_rows() - tracked == listed
    before = every_row()

    def kept():
        assert every_row() == before
        assert link_of(linked_seat) == created.pk
        assert audit_table_exists()
        assert audit_rows() - tracked == listed

    walk_back_and_forward(kept)

    # Back at the leaf, the forward finds the pair served and adds nothing.
    assert every_row() == before
    assert audit_rows() - tracked == listed
