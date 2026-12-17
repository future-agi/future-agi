"""Uniform pending-invite answers and org-scoped account locks for invite_users."""

import threading
import uuid

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.tests.conftest import run_tool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_outside_account(tool_context, variant):
    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Foreign Invite Org {suffix}")
    if variant == "foreign-uppercase":
        email = f"Foreign-{suffix}@example.com"
    else:
        email = f"foreign-{suffix}@example.com"

    is_active = variant != "foreign-inactive"
    org = None if variant == "no-org-active" else other_org
    account = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="Outside User",
        organization=org,
        is_active=is_active,
    )
    if variant == "no-org-active":
        User.objects.filter(pk=account.pk).update(organization=None)
        account.refresh_from_db()
    elif variant == "foreign-deactivated":
        account.is_active = False
        account.save()
        assert account.is_deactivated
    elif variant == "foreign-inactive-seat-here":
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=account,
            organization=tool_context.organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": False,
            },
        )
    return account, org


def _normalize_result(data, old_email, new_email):
    return {
        "results": [
            {**row, "email": new_email if row["email"] == old_email else row["email"]}
            for row in data["results"]
        ],
        "errors": [
            {**row, "email": new_email if row["email"] == old_email else row["email"]}
            for row in data["errors"]
        ],
    }


@pytest.mark.parametrize(
    "variant",
    [
        "foreign-active",
        "foreign-inactive",
        "foreign-deactivated",
        "no-org-active",
        "foreign-uppercase",
        "foreign-inactive-seat-here",
    ],
)
def test_foreign_org_account_and_unknown_address_get_the_same_pending_answer(
    tool_context, variant
):
    foreign_user, expected_home = _make_outside_account(tool_context, variant)
    foreign_email = foreign_user.email.lower()
    unknown_email = f"unknown-{uuid.uuid4().hex[:8]}@example.com"
    warmup_email = f"warmup-{uuid.uuid4().hex[:8]}@example.com"
    before_active = foreign_user.is_active

    # Warm tool and ORM caches so both measured runs pay the same cost.
    run_tool("invite_users", {"emails": [warmup_email]}, tool_context)

    foreign_params = {"emails": [foreign_email]}
    unknown_params = {"emails": [unknown_email]}
    with CaptureQueriesContext(connection) as foreign_queries:
        foreign_result = run_tool("invite_users", foreign_params, tool_context)
    with CaptureQueriesContext(connection) as unknown_queries:
        unknown_result = run_tool("invite_users", unknown_params, tool_context)

    assert not foreign_result.is_error, foreign_result.content
    assert not unknown_result.is_error, unknown_result.content
    assert foreign_result.data["errors"] == []
    assert unknown_result.data["errors"] == []
    got = _normalize_result(foreign_result.data, foreign_email, unknown_email)
    expected = _normalize_result(unknown_result.data, unknown_email, unknown_email)
    assert got == expected
    normalized_content = foreign_result.content.replace(foreign_email, unknown_email)
    assert normalized_content == unknown_result.content
    assert [row["status"] for row in foreign_result.data["results"]] == ["pending"]

    assert not User.objects.filter(email__iexact=unknown_email).exists()
    foreign_user.refresh_from_db()
    expected_home_id = expected_home.id if expected_home is not None else None
    assert foreign_user.organization_id == expected_home_id
    assert foreign_user.is_active is before_active
    assert not OrganizationMembership.all_objects.filter(
        user=foreign_user,
        organization=tool_context.organization,
        is_active=True,
        deleted=False,
    ).exists()

    foreign_invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=foreign_email
    )
    unknown_invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=unknown_email
    )
    assert (foreign_invite.status, foreign_invite.accepted_by_id) == (
        InviteStatus.PENDING,
        None,
    )
    assert (unknown_invite.status, unknown_invite.accepted_by_id) == (
        InviteStatus.PENDING,
        None,
    )
    assert foreign_invite.level == unknown_invite.level
    assert foreign_invite.workspace_access == unknown_invite.workspace_access

    foreign_count = len(foreign_queries.captured_queries)
    unknown_count = len(unknown_queries.captured_queries)
    assert foreign_count == unknown_count
    account_table = f'"{User._meta.db_table}"'
    membership_table = f'"{OrganizationMembership._meta.db_table}"'
    lock_queries = [
        q["sql"]
        for q in foreign_queries.captured_queries
        if f"FROM {account_table}" in q["sql"] and "FOR NO KEY UPDATE" in q["sql"]
    ]
    assert len(lock_queries) == 1, lock_queries
    assert f"FOR NO KEY UPDATE OF {account_table}" in lock_queries[0]
    assert f'{account_table}."organization_id"' in lock_queries[0]
    assert membership_table in lock_queries[0]


def test_foreign_org_user_accepts_pending_invite_and_joins(tool_context):
    other_org = Organization.objects.create(
        name=f"Foreign Accept Org {uuid.uuid4().hex[:8]}"
    )
    foreign_user = User.objects.create_user(
        email=f"Accept-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Foreign Accept User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=foreign_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )

    params = {"emails": [foreign_user.email.lower()], "role": "Admin"}
    result = run_tool("invite_users", params, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [row["status"] for row in result.data["results"]] == ["pending"]
    assert not OrganizationMembership.all_objects.filter(
        user=foreign_user, organization=tool_context.organization, deleted=False
    ).exists()

    pending = OrganizationInvite.pending_for(foreign_user).get(
        organization=tool_context.organization
    )
    pending.accept(foreign_user)

    membership = OrganizationMembership.no_workspace_objects.get(
        user=foreign_user, organization=tool_context.organization
    )
    assert (membership.role, membership.level, membership.is_active) == (
        "Admin",
        Level.ADMIN,
        True,
    )
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=foreign_user, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level, seat.is_active) == (
        "workspace_admin",
        Level.WORKSPACE_ADMIN,
        True,
    )
    foreign_user.refresh_from_db()
    assert foreign_user.organization_id == other_org.id


@pytest.mark.django_db(transaction=True)
def test_invite_does_not_lock_another_organizations_account_row(tool_context):
    other_org = Organization.objects.create(
        name=f"Locked Foreign Org {uuid.uuid4().hex[:8]}"
    )
    foreign_user = User.objects.create_user(
        email=f"locked-foreign-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Locked Foreign User",
        organization=other_org,
        is_active=True,
    )
    locked = threading.Event()
    release = threading.Event()
    holder_errors: list[Exception] = []

    def hold_foreign_row():
        try:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=foreign_user.pk)
                locked.set()
                release.wait(timeout=10)
        except Exception as exc:
            holder_errors.append(exc)
            locked.set()
        finally:
            connection.close()

    holder = threading.Thread(target=hold_foreign_row)
    holder.start()
    try:
        assert locked.wait(timeout=10), holder_errors
        assert not holder_errors, holder_errors
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '1500ms'")
        try:
            params = {"emails": [foreign_user.email]}
            result = run_tool("invite_users", params, tool_context)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = DEFAULT")
    finally:
        release.set()
        holder.join(timeout=10)

    assert not holder.is_alive()
    assert not holder_errors, holder_errors
    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [row["status"] for row in result.data["results"]] == ["pending"]
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=foreign_user.email
    )
    assert (invite.status, invite.accepted_by_id) == (InviteStatus.PENDING, None)


def test_foreign_org_case_twin_does_not_make_own_org_account_ambiguous(tool_context):
    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Case Twin Org {suffix}")
    own_user = User.objects.create_user(
        email=f"twin-{suffix}@example.com",
        password="testpassword123",
        name="Own Twin",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    foreign_user = User.objects.create_user(
        email=f"Twin-{suffix}@example.com",
        password="testpassword123",
        name="Foreign Twin",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )

    params = {"emails": [own_user.email]}
    result = run_tool("invite_users", params, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [row["status"] for row in result.data["results"]] == ["pending"]
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization,
        target_email=own_user.email,
        status=InviteStatus.PENDING,
    )
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=own_user, organization=tool_context.organization, is_active=True
    ).exists()
    invite.accept(own_user)
    assert OrganizationMembership.no_workspace_objects.filter(
        user=own_user, organization=tool_context.organization, is_active=True
    ).exists()
    assert not OrganizationMembership.all_objects.filter(
        user=foreign_user, organization=tool_context.organization, deleted=False
    ).exists()
