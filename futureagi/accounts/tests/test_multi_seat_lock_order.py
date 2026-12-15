"""Regression tests for canonical multi-seat row lock ordering.

Every writer that touches multiple workspace seats for a user in an organization
must acquire row locks in one monotonic order:

    User (pk) -> OrganizationInvite (pk) -> OrganizationMembership (pk)
    -> WorkspaceMembership (pk)

Keeping every writer on the same order prevents deadlock pairs between
concurrent workspace invites, role updates, and seat modifications.
"""

import re
import uuid

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import (
    lock_member_role_rows,
    update_member_role,
)
from accounts.utils import lock_account_membership_and_seats
from accounts.views.workspace_management import WorkspaceInviteAPIView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

CANONICAL_LOCK_RANK = {
    User._meta.db_table: 1,
    "organization_invite": 2,
    OrganizationMembership._meta.db_table: 3,
    WorkspaceMembership._meta.db_table: 4,
}

_FOR_UPDATE_RE = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b", re.IGNORECASE)
_FROM_TABLE_RE = re.compile(r'\bFROM\s+"([^"]+)"', re.IGNORECASE)


def _extract_locked_tables(captured_queries) -> list[tuple[str, str]]:
    """Return ``(table_name, sql)`` for every ``SELECT ... FOR UPDATE`` query."""
    locked: list[tuple[str, str]] = []
    for entry in captured_queries:
        sql = entry["sql"]
        if not _FOR_UPDATE_RE.search(sql):
            continue
        match = _FROM_TABLE_RE.search(sql)
        if match and match.group(1) in CANONICAL_LOCK_RANK:
            locked.append((match.group(1), sql))
    return locked


def _assert_canonical_lock_order(locked_tables: list[tuple[str, str]]) -> None:
    ranks = [CANONICAL_LOCK_RANK[table] for table, _ in locked_tables]
    assert ranks == sorted(ranks), (
        f"Lock order inversion detected: {[(t, CANONICAL_LOCK_RANK[t]) for t, _ in locked_tables]}"
    )


def _make_org_with_two_workspaces():
    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"lock-order-org-{tag}")
    ws_a = Workspace.objects.create(
        name=f"ws-a-{tag}", organization=org, is_active=True
    )
    ws_b = Workspace.objects.create(
        name=f"ws-b-{tag}", organization=org, is_active=True
    )
    owner = User.objects.create_user(
        email=f"owner-{tag}@example.com",
        password="test-password-123",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    member = User.objects.create_user(
        email=f"member-{tag}@example.com",
        password="test-password-123",
        name="Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    owner_mem = OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    member_mem = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    for ws in (ws_a, ws_b):
        WorkspaceMembership.no_workspace_objects.create(
            user=owner,
            workspace=ws,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
            organization_membership=owner_mem,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=ws,
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
            is_active=True,
            organization_membership=member_mem,
        )
    return org, ws_a, ws_b, owner, member


def test_lock_account_membership_and_seats_uses_canonical_pk_order():
    org, ws_a, ws_b, _owner, member = _make_org_with_two_workspaces()
    with CaptureQueriesContext(connection) as ctx, transaction.atomic():
        org_mem, seats = lock_account_membership_and_seats(
            org, member, workspace_ids=[ws_b.id, ws_a.id]
        )

    assert org_mem is not None
    assert [seat.pk for seat in seats] == sorted(seat.pk for seat in seats)

    locked = _extract_locked_tables(ctx.captured_queries)
    tables = [table for table, _ in locked]
    assert tables == [
        User._meta.db_table,
        OrganizationMembership._meta.db_table,
        WorkspaceMembership._meta.db_table,
    ]
    _assert_canonical_lock_order(locked)
    seat_sql = locked[-1][1]
    assert "ORDER BY" in seat_sql.upper()


def test_workspace_invite_locks_in_canonical_order_for_reversed_workspaces():
    org, ws_a, ws_b, owner, member = _make_org_with_two_workspaces()
    reversed_ids = [str(ws_id) for ws_id in sorted([ws_a.id, ws_b.id], reverse=True)]

    factory = APIRequestFactory()
    request = factory.post(
        "/accounts/workspace/invite/",
        {
            "emails": [member.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "workspace_ids": reversed_ids,
        },
        format="json",
    )
    force_authenticate(request, user=owner)
    request.organization = org

    with CaptureQueriesContext(connection) as ctx:
        response = WorkspaceInviteAPIView.as_view()(request)

    assert response.status_code == 200
    locked = _extract_locked_tables(ctx.captured_queries)
    tables = [table for table, _ in locked]
    assert User._meta.db_table in tables
    assert OrganizationMembership._meta.db_table in tables
    assert WorkspaceMembership._meta.db_table in tables
    _assert_canonical_lock_order(locked)


def test_workspace_invite_multi_user_batch_locks_tables_once_in_canonical_order():
    org, ws_a, ws_b, owner, member_a = _make_org_with_two_workspaces()
    tag = uuid.uuid4().hex[:8]
    member_b = User.objects.create_user(
        email=f"member-b-{tag}@example.com",
        password="test-password-123",
        name="Member B",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    member_b_mem = OrganizationMembership.no_workspace_objects.create(
        user=member_b,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    for ws in (ws_a, ws_b):
        WorkspaceMembership.no_workspace_objects.create(
            user=member_b,
            workspace=ws,
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
            is_active=True,
            organization_membership=member_b_mem,
        )

    factory = APIRequestFactory()
    request = factory.post(
        "/accounts/workspace/invite/",
        {
            "emails": [member_b.email, member_a.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "workspace_ids": [str(ws_b.id), str(ws_a.id)],
        },
        format="json",
    )
    force_authenticate(request, user=owner)
    request.organization = org

    with CaptureQueriesContext(connection) as ctx:
        response = WorkspaceInviteAPIView.as_view()(request)

    assert response.status_code == 200
    locked = _extract_locked_tables(ctx.captured_queries)
    tables = [table for table, _ in locked]
    deduped_tables = [
        table for i, table in enumerate(tables) if i == 0 or table != tables[i - 1]
    ]
    assert deduped_tables[:3] == [
        User._meta.db_table,
        OrganizationMembership._meta.db_table,
        WorkspaceMembership._meta.db_table,
    ]
    _assert_canonical_lock_order(locked)


def test_multi_seat_writer_pairs_share_single_canonical_lock_order():
    """Verify every pair of multi-seat writers acquires locks with zero inversions."""
    org, ws_a, ws_b, owner, member = _make_org_with_two_workspaces()
    writer_traces: dict[str, list[tuple[str, str]]] = {}

    with CaptureQueriesContext(connection) as ctx, transaction.atomic():
        lock_account_membership_and_seats(org, member, workspace_ids=[ws_b.id, ws_a.id])
    writer_traces["lock_account_membership_and_seats"] = _extract_locked_tables(
        ctx.captured_queries
    )

    with CaptureQueriesContext(connection) as ctx, transaction.atomic():
        lock_member_role_rows(
            organization=org,
            actor_id=owner.id,
            target_user_id=member.id,
            lock_invites=True,
            lock_seats=True,
        )
    writer_traces["lock_member_role_rows"] = _extract_locked_tables(
        ctx.captured_queries
    )

    with CaptureQueriesContext(connection) as ctx:
        update_member_role(
            actor=owner,
            organization=org,
            target_user_id=member.id,
            org_level=Level.MEMBER,
            workspace_access=[
                {
                    "workspace_id": str(ws_b.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
                {
                    "workspace_id": str(ws_a.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
            ],
            workspace_access_provided=True,
        )
    writer_traces["update_member_role"] = _extract_locked_tables(ctx.captured_queries)

    factory = APIRequestFactory()
    request = factory.post(
        "/accounts/workspace/invite/",
        {
            "emails": [member.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "workspace_ids": [str(ws_b.id), str(ws_a.id)],
        },
        format="json",
    )
    force_authenticate(request, user=owner)
    request.organization = org
    with CaptureQueriesContext(connection) as ctx:
        response = WorkspaceInviteAPIView.as_view()(request)
    assert response.status_code == 200
    writer_traces["workspace_invite"] = _extract_locked_tables(ctx.captured_queries)

    for name, locked in writer_traces.items():
        assert locked, f"{name} emitted no FOR UPDATE lock queries"
        _assert_canonical_lock_order(locked)

    # Check pairwise consistency: for every pair of writers and every pair of
    # shared tables (A, B), both writers lock A and B in the same relative order.
    writer_names = list(writer_traces)
    for idx, left in enumerate(writer_names):
        left_pos = {}
        for pos, (table, _) in enumerate(writer_traces[left]):
            left_pos.setdefault(table, pos)
        for right in writer_names[idx + 1 :]:
            right_pos = {}
            for pos, (table, _) in enumerate(writer_traces[right]):
                right_pos.setdefault(table, pos)
            shared = sorted(set(left_pos) & set(right_pos))
            for i, table_a in enumerate(shared):
                for table_b in shared[i + 1 :]:
                    assert (left_pos[table_a] < left_pos[table_b]) == (
                        right_pos[table_a] < right_pos[table_b]
                    ), (
                        f"Deadlock pair between {left} and {right} on ({table_a}, {table_b})"
                    )
