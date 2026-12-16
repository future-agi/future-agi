"""Tests for canonical member-role locking and peer-Admin checks across
assistant user tools, ``update_member_role``, and the legacy role route."""

import threading
import uuid

import pytest
from django.db import close_old_connections, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    update_member_role,
)
from ai_tools.base import ToolContext
from ai_tools.tools.users.add_workspace_member import AddWorkspaceMemberTool
from ai_tools.tools.users.invite_users import InviteUsersTool
from ai_tools.tools.users.remove_user import RemoveUserTool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

_TOOLS = {
    "add_workspace_member": AddWorkspaceMemberTool(),
    "invite_users": InviteUsersTool(),
    "remove_user": RemoveUserTool(),
}

pytestmark = pytest.mark.django_db(transaction=True)

LEGACY_ROLE_URL = "/accounts/user/role/update/"


def _make_org_and_workspaces():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"RoleLockOrg-{suffix}")
    ws1 = Workspace.objects.create(name=f"WS1-{suffix}", organization=org)
    ws2 = Workspace.objects.create(name=f"WS2-{suffix}", organization=org)
    return org, ws1, ws2


def _make_member(org, ws, *, org_role, org_level, ws_role, ws_level, add_seat=True):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"user-{suffix}@example.com",
        password="test-password-123!",
        name=f"User {suffix}",
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    if add_seat and ws is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            role=ws_role,
            level=ws_level,
            is_active=True,
        )
    return user


def _run_tool(name, params, *, user, org, ws):
    tool = _TOOLS[name]
    ctx = ToolContext(
        user=user,
        organization=org,
        workspace=ws,
        support_session=False,
    )
    validated = tool.input_model(**params)
    return tool.execute(validated, ctx)


def test_remove_user_tool_refuses_admin_removing_peer_admin():
    org, ws1, _ = _make_org_and_workspaces()
    owner = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    admin_a = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    admin_b = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )

    refused = _run_tool(
        "remove_user",
        {"user_id": str(admin_b.id)},
        user=admin_a,
        org=org,
        ws=ws1,
    )
    assert refused.is_error
    assert refused.error_code == "PERMISSION_DENIED"
    assert OrganizationMembership.no_workspace_objects.get(
        user=admin_b, organization=org
    ).is_active

    allowed = _run_tool(
        "remove_user",
        {"user_id": str(admin_b.id)},
        user=owner,
        org=org,
        ws=ws1,
    )
    assert not allowed.is_error, allowed.content
    assert not OrganizationMembership.no_workspace_objects.get(
        user=admin_b, organization=org
    ).is_active


def test_add_workspace_member_tool_refuses_admin_modifying_peer_admin():
    org, ws1, ws2 = _make_org_and_workspaces()
    owner = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    admin_a = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    admin_b = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )

    refused = _run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws2.id),
            "user_id": str(admin_b.id),
            "role": "workspace_viewer",
        },
        user=admin_a,
        org=org,
        ws=ws1,
    )
    assert refused.is_error
    assert refused.error_code == "PERMISSION_DENIED"
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws2, user=admin_b
    ).exists()

    allowed = _run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws2.id),
            "user_id": str(admin_b.id),
            "role": "workspace_admin",
        },
        user=owner,
        org=org,
        ws=ws1,
    )
    assert not allowed.is_error, allowed.content
    assert WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws2, user=admin_b, is_active=True
    ).exists()


def test_invite_users_tool_refuses_admin_modifying_active_owner():
    org, ws1, ws2 = _make_org_and_workspaces()
    admin_a = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    owner = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )

    result = _run_tool(
        "invite_users",
        {
            "emails": [owner.email],
            "role": "workspace_member",
            "workspace_ids": [str(ws2.id)],
        },
        user=admin_a,
        org=org,
        ws=ws1,
    )
    assert result.is_error or (result.data and result.data.get("errors"))
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws2, user=owner
    ).exists()


def test_add_workspace_member_concurrent_demotion_refuses_stale_admin():
    org, ws1, ws2 = _make_org_and_workspaces()
    admin_actor = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    locked_ready = threading.Event()
    worker_result = {}

    def _run_concurrent_add():
        close_old_connections()
        try:
            locked_ready.wait(timeout=5)
            worker_result["res"] = _run_tool(
                "add_workspace_member",
                {
                    "workspace_id": str(ws2.id),
                    "user_id": str(member.id),
                    "role": "workspace_member",
                },
                user=admin_actor,
                org=org,
                ws=ws1,
            )
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_concurrent_add)
    thread.start()

    # Hold the actor's account row lock, let the worker pass pre-checks and
    # block on the shared lock, then demote the actor to Member and commit.
    with transaction.atomic():
        User.objects.select_for_update().get(pk=admin_actor.pk)
        locked_ready.set()
        threading.Event().wait(0.25)
        OrganizationMembership.no_workspace_objects.filter(
            user=admin_actor, organization=org
        ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
        User.objects.filter(pk=admin_actor.pk).update(
            organization_role=OrganizationRoles.MEMBER
        )

    thread.join(timeout=10)
    assert not thread.is_alive()
    res = worker_result["res"]
    assert res.is_error
    assert res.error_code == "PERMISSION_DENIED"
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws2, user=member
    ).exists()


def test_invite_users_concurrent_demotion_refuses_stale_admin():
    org, ws1, ws2 = _make_org_and_workspaces()
    admin_actor = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    locked_ready = threading.Event()
    worker_result = {}

    def _run_concurrent_invite():
        close_old_connections()
        try:
            locked_ready.wait(timeout=5)
            worker_result["res"] = _run_tool(
                "invite_users",
                {
                    "emails": [member.email],
                    "role": "workspace_member",
                    "workspace_ids": [str(ws2.id)],
                },
                user=admin_actor,
                org=org,
                ws=ws1,
            )
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_concurrent_invite)
    thread.start()

    with transaction.atomic():
        OrganizationMembership.no_workspace_objects.select_for_update().get(
            user=admin_actor, organization=org
        )
        locked_ready.set()
        threading.Event().wait(0.25)
        OrganizationMembership.no_workspace_objects.filter(
            user=admin_actor, organization=org
        ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)

    thread.join(timeout=10)
    assert not thread.is_alive()
    res = worker_result["res"]
    assert res.is_error or (res.data and res.data.get("errors"))
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws2, user=member
    ).exists()


def test_legacy_role_route_rereads_actor_authority_under_lock():
    org, ws1, _ = _make_org_and_workspaces()
    admin_actor = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    locked_ready = threading.Event()
    worker_result = {}

    def _run_concurrent_role_update():
        close_old_connections()
        try:
            client = APIClient()
            client.force_authenticate(user=admin_actor)
            locked_ready.wait(timeout=5)
            worker_result["response"] = client.post(
                LEGACY_ROLE_URL,
                {"user_id": str(member.id), "new_role": OrganizationRoles.ADMIN},
                format="json",
                HTTP_X_WORKSPACE_ID=str(ws1.id),
            )
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_concurrent_role_update)
    thread.start()

    with transaction.atomic():
        User.objects.select_for_update().get(pk=admin_actor.pk)
        locked_ready.set()
        threading.Event().wait(0.25)
        OrganizationMembership.no_workspace_objects.filter(
            user=admin_actor, organization=org
        ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
        User.objects.filter(pk=admin_actor.pk).update(
            organization_role=OrganizationRoles.MEMBER
        )

    thread.join(timeout=10)
    assert not thread.is_alive()
    response = worker_result["response"]
    assert response.status_code == 403
    assert (
        OrganizationMembership.no_workspace_objects.get(
            user=member, organization=org
        ).level
        == Level.MEMBER
    )


def test_legacy_role_route_org_branch_locks_workspace_seat_and_invite():
    org, ws1, _ = _make_org_and_workspaces()
    owner = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    OrganizationInvite.objects.create(
        organization=org,
        target_email=member.email,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
        invited_by=owner,
        workspace_access=[
            {"workspace_id": str(ws1.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )

    client = APIClient()
    client.force_authenticate(user=owner)

    with CaptureQueriesContext(connection) as ctx:
        response = client.post(
            LEGACY_ROLE_URL,
            {"user_id": str(member.id), "new_role": OrganizationRoles.ADMIN},
            format="json",
            HTTP_X_WORKSPACE_ID=str(ws1.id),
        )

    assert response.status_code == 200, response.data
    sql_upper = [q["sql"].upper() for q in ctx.captured_queries]
    user_table = User._meta.db_table.upper()
    invite_table = OrganizationInvite._meta.db_table.upper()
    org_mem_table = OrganizationMembership._meta.db_table.upper()
    ws_mem_table = WorkspaceMembership._meta.db_table.upper()
    assert any("FOR NO KEY UPDATE" in s and user_table in s for s in sql_upper)
    assert any("FOR UPDATE" in s and invite_table in s for s in sql_upper)
    assert any("FOR UPDATE" in s and org_mem_table in s for s in sql_upper)
    assert any("FOR UPDATE OF" in s and ws_mem_table in s for s in sql_upper)


def test_promotion_locks_workspace_seats_through_join():
    org, ws1, ws2 = _make_org_and_workspaces()
    owner = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    with CaptureQueriesContext(connection) as ctx:
        update_member_role(
            organization=org,
            actor=owner,
            target_user_id=member.id,
            org_level=Level.ADMIN,
            workspace_access=[
                {"workspace_id": ws1.id, "level": Level.WORKSPACE_ADMIN},
                {"workspace_id": ws2.id, "level": Level.WORKSPACE_ADMIN},
            ],
            workspace_access_provided=True,
        )

    sql_upper = [q["sql"].upper() for q in ctx.captured_queries]
    ws_mem_table = WorkspaceMembership._meta.db_table.upper()
    assert any(
        "FOR UPDATE OF" in s and ws_mem_table in s and "JOIN" in s for s in sql_upper
    )
    assert (
        WorkspaceMembership.no_workspace_objects.get(workspace=ws2, user=member).level
        == Level.WORKSPACE_ADMIN
    )


@pytest.mark.parametrize(
    ("mutation", "expected_snippet"),
    [
        ("actor_deactivated", "Only Owner or Admin roles can remove users"),
        ("target_promoted_to_admin", "Only Owners can remove another Admin"),
        ("target_promoted_to_owner", "Only Owners can remove another Owner"),
    ],
)
def test_remove_user_tool_rereads_actor_and_target_ranks_under_lock(
    mutation, expected_snippet
):
    org, ws1, _ = _make_org_and_workspaces()
    admin_actor = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    target = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    locked_ready = threading.Event()
    worker_result = {}

    def _run_concurrent_remove():
        close_old_connections()
        try:
            locked_ready.wait(timeout=5)
            worker_result["res"] = _run_tool(
                "remove_user",
                {"user_id": str(target.id)},
                user=admin_actor,
                org=org,
                ws=ws1,
            )
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_concurrent_remove)
    thread.start()

    # Hold both account row locks in pk order so the worker passes unlocked
    # pre-checks and blocks on lock_member_role_rows without deadlocking,
    # then mutate membership state and commit.
    with transaction.atomic():
        list(
            User.objects.select_for_update()
            .filter(pk__in=[admin_actor.pk, target.pk])
            .order_by("pk")
        )
        locked_ready.set()
        threading.Event().wait(0.25)
        if mutation == "actor_deactivated":
            OrganizationMembership.no_workspace_objects.filter(
                user=admin_actor, organization=org
            ).update(is_active=False)
        elif mutation == "target_promoted_to_admin":
            OrganizationMembership.no_workspace_objects.filter(
                user=target, organization=org
            ).update(role=OrganizationRoles.ADMIN, level=Level.ADMIN)
            User.objects.filter(pk=target.pk).update(
                organization_role=OrganizationRoles.ADMIN
            )
        else:
            OrganizationMembership.no_workspace_objects.filter(
                user=target, organization=org
            ).update(role=OrganizationRoles.OWNER, level=Level.OWNER)
            User.objects.filter(pk=target.pk).update(
                organization_role=OrganizationRoles.OWNER
            )

    thread.join(timeout=10)
    assert not thread.is_alive()
    res = worker_result["res"]
    assert res.is_error
    assert res.error_code == "PERMISSION_DENIED"
    assert expected_snippet in res.content
    assert OrganizationMembership.no_workspace_objects.get(
        user=target, organization=org
    ).is_active


def test_update_member_role_rechecks_org_outrank_when_target_promoted_under_lock():
    org, ws1, _ = _make_org_and_workspaces()
    admin_actor = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    target = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    target_membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=org
    )

    locked_ready = threading.Event()
    worker_error: dict = {}

    def _run_update():
        close_old_connections()
        try:
            locked_ready.wait(timeout=5)
            update_member_role(
                organization=org,
                actor=admin_actor,
                target_user_id=target.id,
                target_membership=target_membership,
                org_level=Level.VIEWER,
            )
        except MemberRoleUpdateError as exc:
            worker_error["exc"] = exc
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_update)
    thread.start()

    with transaction.atomic():
        list(
            User.objects.select_for_update()
            .filter(pk__in=[admin_actor.pk, target.pk])
            .order_by("pk")
        )
        locked_ready.set()
        threading.Event().wait(0.25)
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=org
        ).update(role=OrganizationRoles.ADMIN, level=Level.ADMIN)
        User.objects.filter(pk=target.pk).update(
            organization_role=OrganizationRoles.ADMIN
        )

    thread.join(timeout=10)
    assert not thread.is_alive()
    exc = worker_error["exc"]
    assert exc.error_code == "ROLE_ASSIGN_FORBIDDEN"
    assert exc.status_code == 403
    assert (
        OrganizationMembership.no_workspace_objects.get(
            user=target, organization=org
        ).level
        == Level.ADMIN
    )


@pytest.mark.parametrize(
    ("mutation", "requested_ws_level", "expected_code"),
    [
        ("ws_admin_demoted", Level.WORKSPACE_VIEWER, "WS_ADMIN_REQUIRED"),
        ("org_admin_demoted", Level.WORKSPACE_ADMIN, "WS_ROLE_ASSIGN_FORBIDDEN"),
    ],
)
def test_update_member_role_rechecks_workspace_write_permission_under_lock(
    mutation, requested_ws_level, expected_code
):
    org, ws1, _ = _make_org_and_workspaces()
    if mutation == "ws_admin_demoted":
        actor = _make_member(
            org,
            ws1,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
        )
    else:
        actor = _make_member(
            org,
            ws1,
            org_role=OrganizationRoles.ADMIN,
            org_level=Level.ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
        )
    target = _make_member(
        org,
        ws1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    target_membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=org
    )

    locked_ready = threading.Event()
    worker_error: dict = {}

    def _run_update():
        close_old_connections()
        try:
            locked_ready.wait(timeout=5)
            update_member_role(
                organization=org,
                actor=actor,
                target_user_id=target.id,
                target_membership=target_membership,
                ws_level=requested_ws_level,
                workspace_id=ws1.id,
            )
        except MemberRoleUpdateError as exc:
            worker_error["exc"] = exc
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run_update)
    thread.start()

    with transaction.atomic():
        list(
            User.objects.select_for_update()
            .filter(pk__in=[actor.pk, target.pk])
            .order_by("pk")
        )
        locked_ready.set()
        threading.Event().wait(0.25)
        if mutation == "ws_admin_demoted":
            WorkspaceMembership.no_workspace_objects.filter(
                user=actor, workspace=ws1
            ).update(
                role=OrganizationRoles.WORKSPACE_MEMBER,
                level=Level.WORKSPACE_MEMBER,
            )
        else:
            OrganizationMembership.no_workspace_objects.filter(
                user=actor, organization=org
            ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
            User.objects.filter(pk=actor.pk).update(
                organization_role=OrganizationRoles.MEMBER
            )

    thread.join(timeout=10)
    assert not thread.is_alive()
    exc = worker_error["exc"]
    assert exc.error_code == expected_code
    assert exc.status_code == 403
    assert (
        WorkspaceMembership.no_workspace_objects.get(user=target, workspace=ws1).level
        == Level.WORKSPACE_MEMBER
    )
