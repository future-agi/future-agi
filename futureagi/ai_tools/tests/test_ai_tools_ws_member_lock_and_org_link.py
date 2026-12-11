"""Lock order, org-Admin re-checks, and org-row links for AI user tools."""

import threading
import time
import uuid
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from django.db import connection, transaction

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services import member_role_service
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

THREAD_TIMEOUT_S = 10.0


def _backend_pid(raw_connection: Any) -> int | None:
    info = getattr(raw_connection, "info", None)
    pid = getattr(info, "backend_pid", None)
    if isinstance(pid, int):
        return pid
    getter = getattr(raw_connection, "get_backend_pid", None)
    if callable(getter):
        value = getter()
        if isinstance(value, int):
            return value
    return None


def _run_in_thread(target: Any) -> tuple[threading.Thread, dict[str, Any]]:
    """Run ``target`` on its own DB connection and capture its result or error."""
    outcome: dict[str, Any] = {}

    def runner() -> None:
        try:
            outcome["value"] = target()
        except Exception as exc:  # noqa: BLE001 - surfaced to the test thread
            outcome["error"] = exc
        finally:
            connection.close()

    thread = threading.Thread(target=runner)
    thread.start()
    return thread, outcome


def _param_matches_uuid(param: object, target: UUID) -> bool:
    if isinstance(param, UUID):
        return param == target
    if isinstance(param, str):
        return param.lower() in {str(target).lower(), target.hex.lower()}
    return False


def _make_org_user(
    organization: Any,
    *,
    org_role: str,
    org_level: int,
    prefix: str,
    create_org_membership: bool = True,
) -> tuple[User, OrganizationMembership | None]:
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=prefix,
        organization=organization,
        organization_role=org_role,
        is_active=True,
    )
    if not create_org_membership:
        return user, None
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": org_role,
            "level": org_level,
            "is_active": True,
            "deleted": False,
        },
    )
    return user, org_membership


def _make_ordered_workspace_pair(
    organization: Any, created_by: User
) -> tuple[Workspace, Workspace]:
    """Create two active workspaces returned as ``(ws_low, ws_high)`` by UUID."""
    ws_first = Workspace.objects.create(
        name=f"WS First {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=created_by,
    )
    ws_second = Workspace.objects.create(
        name=f"WS Second {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=created_by,
    )
    if ws_first.id < ws_second.id:
        return ws_first, ws_second
    return ws_second, ws_first


def _make_inverted_pk_seats(
    user: User,
    org_membership: OrganizationMembership,
    ws_low: Workspace,
    ws_high: Workspace,
    *,
    role: str = OrganizationRoles.WORKSPACE_VIEWER,
    level: int = Level.WORKSPACE_VIEWER,
) -> tuple[WorkspaceMembership, WorkspaceMembership]:
    """Create two seats whose PK order is the inverse of workspace UUID order.

    ``ws_low.id < ws_high.id``, while ``seat_in_ws_high.pk < seat_in_ws_low.pk``.
    Returns ``(low_pk_seat, high_pk_seat)`` where ``low_pk_seat`` is in
    ``ws_high`` and ``high_pk_seat`` is in ``ws_low``.
    """
    low_seat_id, high_seat_id = sorted([uuid.uuid4(), uuid.uuid4()])
    low_pk_seat = WorkspaceMembership._base_manager.create(
        id=low_seat_id,
        workspace=ws_high,
        user=user,
        role=role,
        level=level,
        organization_membership=org_membership,
        is_active=True,
    )
    high_pk_seat = WorkspaceMembership._base_manager.create(
        id=high_seat_id,
        workspace=ws_low,
        user=user,
        role=role,
        level=level,
        organization_membership=org_membership,
        is_active=True,
    )
    assert ws_low.id < ws_high.id
    assert low_pk_seat.pk < high_pk_seat.pk
    return low_pk_seat, high_pk_seat


def _wait_for_blocked_pid(
    request_pid_ref: list[int | None],
    request_sql_ref: list[str],
    request_done: threading.Event,
) -> str:
    """Wait until Postgres reports this backend is blocking ``request_pid_ref[0]``."""
    deadline = time.monotonic() + THREAD_TIMEOUT_S
    with connection.cursor() as cursor:
        while time.monotonic() < deadline and not request_done.is_set():
            pid = request_pid_ref[0]
            if pid is not None:
                cursor.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                    [pid],
                )
                row = cursor.fetchone()
                if row and row[0]:
                    return request_sql_ref[0]
            request_done.wait(0.05)
    raise AssertionError("Expected the concurrent tool query to block on row lock")


def test_invite_users_updates_existing_seats_in_pk_order_not_workspace_list_order(
    tool_context: ToolContext,
) -> None:
    """Existing workspace seats are locked and updated in ascending seat PK order,
    even when both the request's ``workspace_ids`` list and workspace UUID order
    place the higher-PK seat first."""
    org = tool_context.organization
    admin, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="pk-order-admin",
    )
    member, member_org_membership = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="pk-order-member",
    )
    assert member_org_membership is not None
    ws_low, ws_high = _make_ordered_workspace_pair(org, admin)
    low_pk_seat, high_pk_seat = _make_inverted_pk_seats(
        member, member_org_membership, ws_low, ws_high
    )
    # Clear the org-row link on existing seats so we also verify invite_users
    # restores organization_membership when writing them.
    WorkspaceMembership._base_manager.filter(
        pk__in=[low_pk_seat.pk, high_pk_seat.pk]
    ).update(organization_membership=None)

    seat_table = connection.ops.quote_name(WorkspaceMembership._meta.db_table)
    seat_lock_sqls: list[str] = []
    updated_seat_pks: list[UUID] = []

    def capture_seat_queries(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        if seat_table in sql and sql.startswith("SELECT") and "FOR UPDATE" in sql:
            seat_lock_sqls.append(sql)
        if sql.startswith(f"UPDATE {seat_table}"):
            bound = params or ()
            for seat_pk in (low_pk_seat.pk, high_pk_seat.pk):
                if any(_param_matches_uuid(value, seat_pk) for value in bound):
                    updated_seat_pks.append(seat_pk)
        return execute(sql, params, many, context)

    actor_ctx = ToolContext(
        user=admin,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )
    with connection.execute_wrapper(capture_seat_queries):
        result = run_tool(
            "invite_users",
            {
                "emails": [member.email],
                "role": "workspace_member",
                "workspace_ids": [str(ws_low.id), str(ws_high.id)],
            },
            actor_ctx,
        )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    expected_order = f'ORDER BY {seat_table}."id" ASC'
    assert any(expected_order in sql for sql in seat_lock_sqls), seat_lock_sqls
    assert updated_seat_pks == [low_pk_seat.pk, high_pk_seat.pk], updated_seat_pks

    invite = OrganizationInvite.objects.get(
        organization=org,
        target_email__iexact=member.email,
        status=InviteStatus.ACCEPTED,
    )
    assert [entry["workspace_id"] for entry in invite.workspace_access] == [
        str(ws_high.id),
        str(ws_low.id),
    ]

    low_pk_seat.refresh_from_db()
    high_pk_seat.refresh_from_db()
    for seat in (low_pk_seat, high_pk_seat):
        assert seat.role == OrganizationRoles.WORKSPACE_MEMBER
        assert seat.level == Level.WORKSPACE_MEMBER
        assert seat.is_active is True
        assert seat.organization_membership_id == member_org_membership.id


@pytest.mark.django_db(transaction=True)
def test_invite_users_self_invite_concurrent_pk_seat_order_no_deadlock(
    tool_context: ToolContext,
) -> None:
    """Deterministic two-thread ordering test: when the acting Admin invites
    themselves across two workspaces with inverted seat PKs, ``invite_users``
    locks and writes the lower-PK seat first and never deadlocks with a
    concurrent PK-ordered seat lock holder."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")

    org = tool_context.organization
    acting_admin, admin_org_membership = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="self-invite-admin",
    )
    assert admin_org_membership is not None
    ws_low, ws_high = _make_ordered_workspace_pair(org, acting_admin)
    low_pk_seat, high_pk_seat = _make_inverted_pk_seats(
        acting_admin, admin_org_membership, ws_low, ws_high
    )

    seat_table = connection.ops.quote_name(WorkspaceMembership._meta.db_table)
    low_locked = threading.Event()
    request_done = threading.Event()
    request_pid_ref: list[int | None] = [None]
    request_sql_ref: list[str] = [""]
    updated_seat_pks: list[UUID] = []

    def record_main_statement(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        request_pid_ref[0] = _backend_pid(context["connection"].connection)
        request_sql_ref[0] = sql
        if sql.startswith(f"UPDATE {seat_table}"):
            bound = params or ()
            for seat_pk in (low_pk_seat.pk, high_pk_seat.pk):
                if any(_param_matches_uuid(value, seat_pk) for value in bound):
                    updated_seat_pks.append(seat_pk)
        return execute(sql, params, many, context)

    def lock_seats_in_pk_order() -> str:
        with transaction.atomic():
            # Take the lower-PK seat first (matching member_role_service PK
            # order), wait until invite_users blocks trying to acquire the same
            # lower-PK seat, then take the higher-PK seat. If invite_users had
            # locked/written the higher-PK seat first (ws_low list order), this
            # second lock would deadlock with 40P01.
            WorkspaceMembership._base_manager.select_for_update().get(pk=low_pk_seat.pk)
            low_locked.set()
            blocked_sql = _wait_for_blocked_pid(
                request_pid_ref, request_sql_ref, request_done
            )
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '3000ms'")
            second = WorkspaceMembership._base_manager.select_for_update().get(
                pk=high_pk_seat.pk
            )
            assert second.pk == high_pk_seat.pk
            return blocked_sql

    actor_ctx = ToolContext(
        user=acting_admin,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )
    worker, outcome = _run_in_thread(lock_seats_in_pk_order)
    try:
        assert low_locked.wait(THREAD_TIMEOUT_S), outcome
        with connection.execute_wrapper(record_main_statement):
            result = run_tool(
                "invite_users",
                {
                    "emails": [acting_admin.email],
                    "role": "workspace_admin",
                    "workspace_ids": [str(ws_low.id), str(ws_high.id)],
                },
                actor_ctx,
            )
    finally:
        request_done.set()
        worker.join(THREAD_TIMEOUT_S)

    assert not worker.is_alive() and "value" in outcome, outcome
    blocked_sql = outcome["value"]
    assert seat_table in blocked_sql and blocked_sql.startswith("SELECT"), blocked_sql
    assert f'ORDER BY {seat_table}."id" ASC' in blocked_sql, blocked_sql
    assert "FOR UPDATE" in blocked_sql, blocked_sql

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert updated_seat_pks == [low_pk_seat.pk, high_pk_seat.pk], updated_seat_pks

    low_pk_seat.refresh_from_db()
    high_pk_seat.refresh_from_db()
    for seat in (low_pk_seat, high_pk_seat):
        assert seat.role == OrganizationRoles.WORKSPACE_ADMIN
        assert seat.level == Level.WORKSPACE_ADMIN
        assert seat.organization_membership_id == admin_org_membership.id


@pytest.mark.django_db(transaction=True)
def test_invite_users_concurrent_with_member_role_update_same_target_no_deadlock(
    tool_context: ToolContext,
) -> None:
    """Real two-thread concurrency between ``InviteUsersTool`` (acting Admin
    inviting themselves) and ``member_role_service.update_member_role`` completes
    without deadlock and preserves org-row links on all workspace seats."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")

    org = tool_context.organization
    owner, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="concurrent-owner",
    )
    acting_admin, admin_org_membership = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="concurrent-admin",
    )
    assert admin_org_membership is not None
    ws_low, ws_high = _make_ordered_workspace_pair(org, owner)
    low_pk_seat, high_pk_seat = _make_inverted_pk_seats(
        acting_admin, admin_org_membership, ws_low, ws_high
    )

    barrier = threading.Barrier(2, timeout=THREAD_TIMEOUT_S)
    actor_ctx = ToolContext(
        user=acting_admin,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )

    def run_role_update() -> dict[str, Any]:
        barrier.wait()
        return member_role_service.update_member_role(
            organization=org,
            actor=owner,
            target_user_id=acting_admin.id,
            org_level=Level.ADMIN,
            workspace_access=[
                {"workspace_id": str(ws_low.id), "level": Level.WORKSPACE_ADMIN},
                {"workspace_id": str(ws_high.id), "level": Level.WORKSPACE_ADMIN},
            ],
            workspace_access_provided=True,
        )

    worker, outcome = _run_in_thread(run_role_update)
    try:
        barrier.wait()
        result = run_tool(
            "invite_users",
            {
                "emails": [acting_admin.email],
                "role": "workspace_admin",
                "workspace_ids": [str(ws_low.id), str(ws_high.id)],
            },
            actor_ctx,
        )
    finally:
        worker.join(THREAD_TIMEOUT_S)

    assert not worker.is_alive() and "value" in outcome, outcome
    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content

    low_pk_seat.refresh_from_db()
    high_pk_seat.refresh_from_db()
    for seat in (low_pk_seat, high_pk_seat):
        assert seat.role == OrganizationRoles.WORKSPACE_ADMIN
        assert seat.level == Level.WORKSPACE_ADMIN
        assert seat.organization_membership_id == admin_org_membership.id


@pytest.mark.django_db(transaction=True)
def test_invite_users_rechecks_org_admin_minimum_under_row_locks(
    tool_context: ToolContext,
) -> None:
    """An inviter concurrently demoted from Admin to Member after passing the
    pre-transaction check is refused once ``invite_users`` locks and re-reads
    the inviter's account and organization membership rows."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")

    org = tool_context.organization
    inviter, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="demoted-inviter",
    )
    target, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="demoted-inviter-target",
    )
    ws_low, _ = _make_ordered_workspace_pair(org, inviter)

    user_table = connection.ops.quote_name(User._meta.db_table)
    demotion_locked = threading.Event()
    request_done = threading.Event()
    request_pid_ref: list[int | None] = [None]
    request_sql_ref: list[str] = [""]

    def record_main_statement(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        request_pid_ref[0] = _backend_pid(context["connection"].connection)
        request_sql_ref[0] = sql
        return execute(sql, params, many, context)

    def demote_inviter() -> str:
        with transaction.atomic():
            User.objects.filter(pk=inviter.pk).update(
                organization_role=OrganizationRoles.MEMBER
            )
            OrganizationMembership._base_manager.filter(
                user=inviter, organization=org
            ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
            demotion_locked.set()
            return _wait_for_blocked_pid(request_pid_ref, request_sql_ref, request_done)

    inviter_ctx = ToolContext(
        user=inviter,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )
    worker, outcome = _run_in_thread(demote_inviter)
    try:
        assert demotion_locked.wait(THREAD_TIMEOUT_S), outcome
        with connection.execute_wrapper(record_main_statement):
            result = run_tool(
                "invite_users",
                {
                    "emails": [target.email],
                    "role": "workspace_member",
                    "workspace_ids": [str(ws_low.id)],
                },
                inviter_ctx,
            )
    finally:
        request_done.set()
        worker.join(THREAD_TIMEOUT_S)

    assert not worker.is_alive() and "value" in outcome, outcome
    blocked_sql = outcome["value"]
    assert user_table in blocked_sql and "FOR NO KEY UPDATE" in blocked_sql, blocked_sql
    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert not OrganizationInvite.objects.filter(
        organization=org, target_email__iexact=target.email
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=ws_low
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_invite_users_owner_demoted_to_admin_cannot_invite_owner_under_lock(
    tool_context: ToolContext,
) -> None:
    """An Owner concurrently demoted to Admin after the pre-transaction rank
    check is refused under lock when inviting at the Owner level."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")

    org = tool_context.organization
    inviter, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="demoted-owner",
    )
    target, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="owner-grant-target",
    )
    ws_low, _ = _make_ordered_workspace_pair(org, inviter)

    demotion_locked = threading.Event()
    request_done = threading.Event()
    request_pid_ref: list[int | None] = [None]
    request_sql_ref: list[str] = [""]

    def record_main_statement(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        request_pid_ref[0] = _backend_pid(context["connection"].connection)
        request_sql_ref[0] = sql
        return execute(sql, params, many, context)

    def demote_owner_to_admin() -> str:
        with transaction.atomic():
            User.objects.filter(pk=inviter.pk).update(
                organization_role=OrganizationRoles.ADMIN
            )
            OrganizationMembership._base_manager.filter(
                user=inviter, organization=org
            ).update(role=OrganizationRoles.ADMIN, level=Level.ADMIN)
            demotion_locked.set()
            return _wait_for_blocked_pid(request_pid_ref, request_sql_ref, request_done)

    inviter_ctx = ToolContext(
        user=inviter,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )
    worker, outcome = _run_in_thread(demote_owner_to_admin)
    try:
        assert demotion_locked.wait(THREAD_TIMEOUT_S), outcome
        with connection.execute_wrapper(record_main_statement):
            result = run_tool(
                "invite_users",
                {
                    "emails": [target.email],
                    "role": "Owner",
                    "workspace_ids": [str(ws_low.id)],
                },
                inviter_ctx,
            )
    finally:
        request_done.set()
        worker.join(THREAD_TIMEOUT_S)

    assert not worker.is_alive() and "value" in outcome, outcome
    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert not OrganizationInvite.objects.filter(
        organization=org, target_email__iexact=target.email
    ).exists()
    target_org_mem = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=org
    )
    assert target_org_mem.level == Level.MEMBER


@pytest.mark.django_db(transaction=True)
def test_invite_users_deactivated_inviter_refused_under_lock(
    tool_context: ToolContext,
) -> None:
    """An inviter concurrently deactivated before lock acquisition is refused
    with no invite or workspace membership written."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")

    org = tool_context.organization
    inviter, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="deactivated-inviter",
    )
    target, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="deactivated-inviter-target",
    )
    ws_low, _ = _make_ordered_workspace_pair(org, inviter)

    deactivation_locked = threading.Event()
    request_done = threading.Event()
    request_pid_ref: list[int | None] = [None]
    request_sql_ref: list[str] = [""]

    def record_main_statement(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        request_pid_ref[0] = _backend_pid(context["connection"].connection)
        request_sql_ref[0] = sql
        return execute(sql, params, many, context)

    def deactivate_inviter() -> str:
        with transaction.atomic():
            User.objects.filter(pk=inviter.pk).update(is_active=False)
            deactivation_locked.set()
            return _wait_for_blocked_pid(request_pid_ref, request_sql_ref, request_done)

    inviter_ctx = ToolContext(
        user=inviter,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )
    worker, outcome = _run_in_thread(deactivate_inviter)
    try:
        assert deactivation_locked.wait(THREAD_TIMEOUT_S), outcome
        with connection.execute_wrapper(record_main_statement):
            result = run_tool(
                "invite_users",
                {
                    "emails": [target.email],
                    "role": "workspace_member",
                    "workspace_ids": [str(ws_low.id)],
                },
                inviter_ctx,
            )
    finally:
        request_done.set()
        worker.join(THREAD_TIMEOUT_S)

    assert not worker.is_alive() and "value" in outcome, outcome
    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert not OrganizationInvite.objects.filter(
        organization=org, target_email__iexact=target.email
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=ws_low
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_add_workspace_member_rechecks_org_admin_minimum_under_row_locks(
    tool_context: ToolContext,
) -> None:
    """An actor concurrently demoted from Admin to Member after the pre-check
    is refused under row locks by ``add_workspace_member`` with no seat written."""
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")

    org = tool_context.organization
    actor, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="demoted-add-actor",
    )
    target, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="demoted-add-target",
    )
    ws_low, _ = _make_ordered_workspace_pair(org, actor)

    user_table = connection.ops.quote_name(User._meta.db_table)
    demotion_locked = threading.Event()
    request_done = threading.Event()
    request_pid_ref: list[int | None] = [None]
    request_sql_ref: list[str] = [""]

    def record_main_statement(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        request_pid_ref[0] = _backend_pid(context["connection"].connection)
        request_sql_ref[0] = sql
        return execute(sql, params, many, context)

    def demote_actor() -> str:
        with transaction.atomic():
            User.objects.filter(pk=actor.pk).update(
                organization_role=OrganizationRoles.MEMBER
            )
            OrganizationMembership._base_manager.filter(
                user=actor, organization=org
            ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
            demotion_locked.set()
            return _wait_for_blocked_pid(request_pid_ref, request_sql_ref, request_done)

    actor_ctx = ToolContext(
        user=actor,
        organization=org,
        workspace=ws_low,
        support_session=False,
    )
    worker, outcome = _run_in_thread(demote_actor)
    try:
        assert demotion_locked.wait(THREAD_TIMEOUT_S), outcome
        with connection.execute_wrapper(record_main_statement):
            result = run_tool(
                "add_workspace_member",
                {
                    "workspace_id": str(ws_low.id),
                    "user_id": str(target.id),
                    "role": "workspace_member",
                },
                actor_ctx,
            )
    finally:
        request_done.set()
        worker.join(THREAD_TIMEOUT_S)

    assert not worker.is_alive() and "value" in outcome, outcome
    blocked_sql = outcome["value"]
    assert user_table in blocked_sql and "FOR NO KEY UPDATE" in blocked_sql, blocked_sql
    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=ws_low
    ).exists()


def test_add_workspace_member_sets_organization_membership_across_all_write_paths(
    tool_context: ToolContext,
) -> None:
    """``add_workspace_member`` populates ``organization_membership`` on fresh
    insert, soft-deleted re-add, update of a seat missing the FK, and for a
    legacy organization member without an ``OrganizationMembership`` row yet."""
    org = tool_context.organization
    admin, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="org-link-admin",
    )
    ws_insert, ws_readd = _make_ordered_workspace_pair(org, admin)
    ws_update, ws_legacy = _make_ordered_workspace_pair(org, admin)
    actor_ctx = ToolContext(
        user=admin,
        organization=org,
        workspace=ws_insert,
        support_session=False,
    )

    member, member_org_mem = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="org-link-member",
    )
    assert member_org_mem is not None

    # 1. Fresh insert sets organization_membership.
    res_insert = run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws_insert.id),
            "user_id": str(member.id),
            "role": "workspace_admin",
        },
        actor_ctx,
    )
    assert not res_insert.is_error, res_insert.content
    assert res_insert.data["action"] == "added"
    inserted_seat = WorkspaceMembership._base_manager.get(
        workspace=ws_insert, user=member
    )
    assert inserted_seat.organization_membership_id == member_org_mem.id
    assert member_org_mem.workspace_memberships.filter(pk=inserted_seat.pk).exists()

    # 2. Soft-deleted seat with NULL FK is revived with organization_membership set.
    deleted_seat = WorkspaceMembership._base_manager.create(
        workspace=ws_readd,
        user=member,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=None,
        is_active=False,
        deleted=True,
    )
    res_readd = run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws_readd.id),
            "user_id": str(member.id),
            "role": "workspace_member",
        },
        actor_ctx,
    )
    assert not res_readd.is_error, res_readd.content
    assert res_readd.data["action"] == "re-added"
    deleted_seat.refresh_from_db()
    assert deleted_seat.deleted is False
    assert deleted_seat.deleted_at is None
    assert deleted_seat.is_active is True
    assert deleted_seat.organization_membership_id == member_org_mem.id

    # 3. Existing active seat with NULL FK is backfilled on update.
    unlinked_seat = WorkspaceMembership._base_manager.create(
        workspace=ws_update,
        user=member,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=None,
        is_active=True,
    )
    res_update = run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws_update.id),
            "user_id": str(member.id),
            "role": "workspace_admin",
        },
        actor_ctx,
    )
    assert not res_update.is_error, res_update.content
    unlinked_seat.refresh_from_db()
    assert unlinked_seat.role == OrganizationRoles.WORKSPACE_ADMIN
    assert unlinked_seat.organization_membership_id == member_org_mem.id

    # 4. Truly legacy member (no OrganizationMembership row yet) gets an
    # OrganizationMembership at their legacy level (not downgraded to Viewer)
    # and the inserted seat links to it.
    legacy_user, legacy_org_mem = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="org-link-legacy",
        create_org_membership=False,
    )
    assert legacy_org_mem is None
    res_legacy = run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws_legacy.id),
            "user_id": str(legacy_user.id),
            "role": "workspace_member",
        },
        actor_ctx,
    )
    assert not res_legacy.is_error, res_legacy.content
    created_org_mem = OrganizationMembership.no_workspace_objects.get(
        user=legacy_user, organization=org
    )
    assert created_org_mem.role == OrganizationRoles.MEMBER
    assert created_org_mem.level == Level.MEMBER
    assert created_org_mem.is_active is True
    legacy_seat = WorkspaceMembership._base_manager.get(
        workspace=ws_legacy, user=legacy_user
    )
    assert legacy_seat.organization_membership_id == created_org_mem.id


@pytest.mark.parametrize("tool_name", ["add_workspace_member", "invite_users"])
def test_role_update_recheck_sees_workspace_admin_row_inserted_by_ai_tools(
    tool_context: ToolContext,
    tool_name: str,
) -> None:
    """A Workspace Admin seat inserted by ``add_workspace_member`` or
    ``invite_users`` after ``update_member_role``'s pre-lock scan carries the
    ``organization_membership`` link and is seen by the role-update re-check."""
    org = tool_context.organization
    org_admin, _ = _make_org_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix=f"recheck-org-admin-{tool_name}",
    )
    ws_admin_actor, actor_org_mem = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix=f"recheck-ws-admin-{tool_name}",
    )
    target, target_org_mem = _make_org_user(
        org,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix=f"recheck-target-{tool_name}",
    )
    assert actor_org_mem is not None
    assert target_org_mem is not None

    ws_1, ws_2 = _make_ordered_workspace_pair(org, org_admin)
    for ws in (ws_1, ws_2):
        WorkspaceMembership._base_manager.create(
            workspace=ws,
            user=ws_admin_actor,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=actor_org_mem,
            is_active=True,
        )
    WorkspaceMembership._base_manager.create(
        workspace=ws_1,
        user=target,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=target_org_mem,
        is_active=True,
    )

    org_admin_ctx = ToolContext(
        user=org_admin,
        organization=org,
        workspace=ws_2,
        support_session=False,
    )
    real_check = member_role_service._check_sub_admin_level_change

    def check_then_grant_workspace_admin(**kwargs: Any) -> None:
        real_check(**kwargs)
        if tool_name == "add_workspace_member":
            tool_res = run_tool(
                "add_workspace_member",
                {
                    "workspace_id": str(ws_2.id),
                    "user_id": str(target.id),
                    "role": "workspace_admin",
                },
                org_admin_ctx,
            )
        else:
            tool_res = run_tool(
                "invite_users",
                {
                    "emails": [target.email],
                    "role": "workspace_admin",
                    "workspace_ids": [str(ws_2.id)],
                },
                org_admin_ctx,
            )
        assert not tool_res.is_error, tool_res.content

    with (
        patch.object(
            member_role_service,
            "_check_sub_admin_level_change",
            side_effect=check_then_grant_workspace_admin,
        ),
        pytest.raises(member_role_service.MemberRoleUpdateError) as exc_info,
    ):
        member_role_service.update_member_role(
            organization=org,
            actor=ws_admin_actor,
            target_user_id=target.id,
            org_level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(ws_1.id), "level": Level.WORKSPACE_MEMBER},
                {"workspace_id": str(ws_2.id), "level": Level.WORKSPACE_MEMBER},
            ],
            workspace_access_provided=True,
        )

    assert exc_info.value.code == "WS_ROLE_MODIFY_FORBIDDEN"
    assert exc_info.value.status_code == 403

    ws_2_seat = WorkspaceMembership._base_manager.get(workspace=ws_2, user=target)
    assert ws_2_seat.role == OrganizationRoles.WORKSPACE_ADMIN
    assert ws_2_seat.level == Level.WORKSPACE_ADMIN
    assert ws_2_seat.is_active is True
    assert ws_2_seat.deleted is False
    assert ws_2_seat.organization_membership_id == target_org_mem.id
    assert target_org_mem.workspace_memberships.filter(
        workspace=ws_2,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
        deleted=False,
    ).exists()

    ws_1_seat = WorkspaceMembership._base_manager.get(workspace=ws_1, user=target)
    assert ws_1_seat.level == Level.WORKSPACE_VIEWER
