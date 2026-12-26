from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.utils import resolve_org_role
from accounts.views.organization_selection import (
    OrganizationSelectionView,
    SwitchOrganizationView,
    get_current_organization,
)
from accounts.views.signup import _login_payload
from accounts.views.workspace import WorkspaceManagementView
from accounts.views.workspace_management import WorkspaceInviteAPIView
from ai_tools.base import ToolContext
from ai_tools.tools.users.add_workspace_member import (
    AddWorkspaceMemberInput,
    AddWorkspaceMemberTool,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _make_org_and_user(
    prefix: str,
    *,
    role: str = OrganizationRoles.OWNER,
    level: int = Level.OWNER,
    create_membership: bool = True,
):
    org = Organization.objects.create(
        name=f"{prefix}-org", display_name=f"{prefix} Org"
    )
    ws = Workspace.objects.create(
        name=f"{prefix}-ws",
        display_name=f"{prefix} WS",
        organization=org,
        is_default=True,
    )
    user = User.objects.create_user(
        email=f"{prefix}@example.com",
        password="TestPassword123!",
        name=f"{prefix} User",
        organization=org,
        organization_role=role,
        is_active=True,
    )
    mem = None
    if create_membership:
        mem = OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=org,
            role=role,
            level=level,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=mem,
            is_active=True,
        )
    return org, ws, user, mem


# ---------------------------------------------------------------------------
# 1. Organization role label derived from membership level (current, switch,
#    list, and signup new_org owner gate)
# ---------------------------------------------------------------------------


def test_org_selection_and_switch_report_level_derived_role_in_both_directions():
    factory = APIRequestFactory()

    # Direction A: level=ADMIN, stale stored role text="Viewer"
    org_a, _, user_a, _ = _make_org_and_user(
        "lvl-admin", role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.ADMIN
    )
    req = factory.get("/accounts/organizations/current/")
    force_authenticate(req, user=user_a)
    req.organization = org_a
    resp = get_current_organization(req)
    assert resp.status_code == 200
    assert resp.data["result"]["role"] == Level.LEVEL_TO_ORG_STRING[Level.ADMIN]

    req_list = factory.get("/accounts/organizations/")
    force_authenticate(req_list, user=user_a)
    req_list.organization = org_a
    resp_list = OrganizationSelectionView.as_view()(req_list)
    assert resp_list.status_code == 200
    assert (
        resp_list.data["result"]["organizations"][0]["role"]
        == Level.LEVEL_TO_ORG_STRING[Level.ADMIN]
    )

    req_sw = factory.post(
        "/accounts/organizations/switch/",
        {"organization_id": str(org_a.id)},
        format="json",
    )
    force_authenticate(req_sw, user=user_a)
    req_sw.organization = org_a
    resp_sw = SwitchOrganizationView.as_view()(req_sw)
    assert resp_sw.status_code == 200
    assert resp_sw.data["result"]["org_role"] == Level.LEVEL_TO_ORG_STRING[Level.ADMIN]

    # Direction B: level=VIEWER, stale stored role text="Owner"
    org_b, _, user_b, _ = _make_org_and_user(
        "lvl-viewer", role=OrganizationRoles.OWNER, level=Level.VIEWER
    )
    req_b = factory.get("/accounts/organizations/current/")
    force_authenticate(req_b, user=user_b)
    req_b.organization = org_b
    resp_b = get_current_organization(req_b)
    assert resp_b.status_code == 200
    assert resp_b.data["result"]["role"] == Level.LEVEL_TO_ORG_STRING[Level.VIEWER]

    req_sw_b = factory.post(
        "/accounts/organizations/switch/",
        {"organization_id": str(org_b.id)},
        format="json",
    )
    force_authenticate(req_sw_b, user=user_b)
    req_sw_b.organization = org_b
    resp_sw_b = SwitchOrganizationView.as_view()(req_sw_b)
    assert resp_sw_b.status_code == 200
    assert (
        resp_sw_b.data["result"]["org_role"] == Level.LEVEL_TO_ORG_STRING[Level.VIEWER]
    )


def test_finish_login_new_org_uses_membership_level_not_stale_role_text():
    # Direction A: level=OWNER, stale role="Member" -> new_org=True
    org_a, _, user_a, _ = _make_org_and_user(
        "neworg-owner", role=OrganizationRoles.MEMBER, level=Level.OWNER
    )
    org_a.is_new = True
    org_a.save(update_fields=["is_new"])
    with patch(
        "accounts.views.signup.issue_tokens",
        return_value={"access": "a", "refresh": "r"},
    ):
        res_a = _login_payload(user_a)
    assert res_a["new_org"] is True

    # Direction B: level=VIEWER, stale role="Owner" -> new_org=False
    org_b, _, user_b, _ = _make_org_and_user(
        "neworg-viewer", role=OrganizationRoles.OWNER, level=Level.VIEWER
    )
    org_b.is_new = True
    org_b.save(update_fields=["is_new"])
    with patch(
        "accounts.views.signup.issue_tokens",
        return_value={"access": "a", "refresh": "r"},
    ):
        res_b = _login_payload(user_b)
    assert res_b["new_org"] is False


# ---------------------------------------------------------------------------
# 2. Invite accept tombstone ordering by deleted_at, invite level precedence,
#    IntegrityError race recovery, and workspace re-add role reset/re-link
# ---------------------------------------------------------------------------


def test_invite_accept_orders_newest_tombstone_by_deleted_at_and_applies_invite_level():
    org, ws, owner, _ = _make_org_and_user("inv-tomb")
    target = User.objects.create_user(
        email="target-tomb@example.com",
        password="TestPassword123!",
        name="Target Tomb",
        organization=org,
        is_active=True,
    )
    now = timezone.now()
    older_deleted = OrganizationMembership.all_objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=False,
        deleted=True,
        deleted_at=now - timedelta(days=5),
    )
    newer_deleted = OrganizationMembership.all_objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
        deleted_at=now - timedelta(days=1),
    )
    # Bump updated_at on older_deleted so updated_at disagrees with deleted_at
    OrganizationMembership.all_objects.filter(pk=older_deleted.pk).update(
        updated_at=now + timedelta(hours=2)
    )
    OrganizationMembership.all_objects.filter(pk=newer_deleted.pk).update(
        updated_at=now - timedelta(days=2)
    )

    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=target.email,
        level=Level.ADMIN,
        invited_by=owner,
        status=InviteStatus.PENDING,
        workspace_access=[{"workspace_id": str(ws.id), "level": Level.WORKSPACE_ADMIN}],
    )
    invite.accept(target, restore_removed=True)
    revived = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=org
    )
    assert revived.pk == newer_deleted.pk
    assert revived.deleted is False
    assert revived.deleted_at is None
    assert revived.level == Level.ADMIN
    assert revived.role == Level.to_org_string(Level.ADMIN)


def test_invite_accept_invite_level_wins_over_stored_live_level():
    org, ws, owner, _ = _make_org_and_user("inv-lvl-win")
    target = User.objects.create_user(
        email="target-lvl@example.com",
        password="TestPassword123!",
        name="Target Level",
        organization=org,
        is_active=True,
    )
    live = OrganizationMembership.no_workspace_objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=target.email,
        level=Level.ADMIN,
        invited_by=owner,
        status=InviteStatus.PENDING,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )
    invite.accept(target)
    live.refresh_from_db()
    assert live.level == Level.ADMIN
    assert live.role == Level.to_org_string(Level.ADMIN)


def test_invite_accept_handles_concurrent_create_integrity_error():
    org, ws, owner, _ = _make_org_and_user("inv-race")
    target = User.objects.create_user(
        email="target-race@example.com",
        password="TestPassword123!",
        name="Target Race",
        organization=org,
        is_active=True,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=target.email,
        level=Level.MEMBER,
        invited_by=owner,
        status=InviteStatus.PENDING,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )
    # Seed a live row beforehand and make the first lookup miss so create()
    # hits the real PostgreSQL unique constraint IntegrityError and recovers.
    seeded = OrganizationMembership.objects.create(
        user=target,
        organization=org,
        level=Level.VIEWER,
        role=Level.to_org_string(Level.VIEWER),
        invited_by=owner,
        is_active=True,
        deleted=False,
    )
    orig_sfu = OrganizationMembership.all_objects.select_for_update
    calls = {"n": 0}

    def _miss_once(*args, **kwargs):
        calls["n"] += 1
        qs = orig_sfu(*args, **kwargs)
        if calls["n"] == 1:
            return qs.none()
        return qs

    with patch.object(
        OrganizationMembership.all_objects, "select_for_update", side_effect=_miss_once
    ):
        invite.accept(target)

    seeded.refresh_from_db()
    assert seeded.deleted is False
    assert seeded.level == Level.MEMBER
    assert seeded.role == Level.to_org_string(Level.MEMBER)


def test_readd_removed_member_to_other_workspace_resets_role_and_relinks_org_membership():
    org, ws1, owner, _ = _make_org_and_user("readd-other")
    ws2 = Workspace.objects.create(
        name="readd-other-ws2",
        display_name="Other WS",
        organization=org,
        is_default=False,
    )
    target = User.objects.create_user(
        email="readd-target@example.com",
        password="TestPassword123!",
        name="Readd Target",
        organization=org,
        is_active=True,
    )
    old_org_mem = OrganizationMembership.all_objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
        deleted_at=timezone.now() - timedelta(days=2),
    )
    current_org_mem = OrganizationMembership.no_workspace_objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    tombstone = WorkspaceMembership.no_workspace_objects.create(
        workspace=ws2,
        user=target,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=old_org_mem,
        is_active=False,
        deleted=True,
        deleted_at=timezone.now() - timedelta(days=1),
    )

    tool = AddWorkspaceMemberTool()
    ctx = ToolContext(
        user=owner, organization=org, workspace=ws1, support_session=False
    )
    result = tool.execute(
        AddWorkspaceMemberInput(
            workspace_id=ws2.id,
            user_id=target.id,
            role="workspace_viewer",
        ),
        ctx,
    )
    assert result.is_error is False
    tombstone.refresh_from_db()
    assert tombstone.deleted is False
    assert tombstone.is_active is True
    assert tombstone.role == OrganizationRoles.WORKSPACE_VIEWER
    assert tombstone.level == Level.WORKSPACE_VIEWER
    assert tombstone.organization_membership_id == current_org_mem.id


# ---------------------------------------------------------------------------
# 3. Workspace member add: new-seat and re-add branches with organization roles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("org_role_input", "expected_ws_role", "expected_ws_level"),
    [
        (
            OrganizationRoles.OWNER,
            OrganizationRoles.WORKSPACE_ADMIN,
            Level.WORKSPACE_ADMIN,
        ),
        (
            OrganizationRoles.ADMIN,
            OrganizationRoles.WORKSPACE_ADMIN,
            Level.WORKSPACE_ADMIN,
        ),
        (
            OrganizationRoles.MEMBER,
            OrganizationRoles.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
        ),
        (
            OrganizationRoles.MEMBER_VIEW_ONLY,
            OrganizationRoles.WORKSPACE_VIEWER,
            Level.WORKSPACE_VIEWER,
        ),
    ],
)
def test_workspace_member_add_new_seat_and_readd_with_org_roles(
    org_role_input, expected_ws_role, expected_ws_level
):
    org, ws, owner, _ = _make_org_and_user(f"wsadd-{org_role_input.lower()}")
    ws2 = Workspace.objects.create(
        name=f"wsadd2-{org_role_input.lower()}",
        display_name="WS 2",
        organization=org,
        is_default=False,
    )
    target = User.objects.create_user(
        email=f"wsadd-t-{org_role_input.lower()}@example.com",
        password="TestPassword123!",
        name="Target",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )

    tool = AddWorkspaceMemberTool()
    ctx = ToolContext(user=owner, organization=org, workspace=ws, support_session=False)

    # New-seat branch
    res_new = tool.execute(
        AddWorkspaceMemberInput(
            workspace_id=ws2.id, user_id=target.id, role=org_role_input
        ),
        ctx,
    )
    assert res_new.is_error is False
    seat = WorkspaceMembership._base_manager.get(workspace=ws2, user=target)
    assert seat.deleted is False
    assert seat.role == expected_ws_role
    assert seat.level == expected_ws_level

    # Soft-delete seat, then re-add branch
    seat.deleted = True
    seat.is_active = False
    seat.deleted_at = timezone.now()
    seat.role = OrganizationRoles.WORKSPACE_VIEWER
    seat.level = Level.WORKSPACE_VIEWER
    seat.save()

    res_readd = tool.execute(
        AddWorkspaceMemberInput(
            workspace_id=ws2.id, user_id=target.id, role=org_role_input
        ),
        ctx,
    )
    assert res_readd.is_error is False
    seat.refresh_from_db()
    assert seat.deleted is False
    assert seat.is_active is True
    assert seat.role == expected_ws_role
    assert seat.level == expected_ws_level


def test_workspace_member_add_refuses_seating_or_restoring_above_caller_level():
    org, ws, _, _ = _make_org_and_user("wsadd-cap")
    ws2 = Workspace.objects.create(
        name="wsadd-cap-ws2", display_name="WS2", organization=org, is_default=False
    )
    admin = User.objects.create_user(
        email="wsadd-admin@example.com",
        password="TestPassword123!",
        name="Admin",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    member = User.objects.create_user(
        email="wsadd-member@example.com",
        password="TestPassword123!",
        name="Member",
        organization=org,
        is_active=True,
    )
    mem_om = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    peer_admin = User.objects.create_user(
        email="wsadd-peer@example.com",
        password="TestPassword123!",
        name="Peer Admin",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=peer_admin,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )

    tool = AddWorkspaceMemberTool()
    ctx = ToolContext(user=admin, organization=org, workspace=ws, support_session=False)

    # Admin cannot grant Owner on new-seat
    res_above = tool.execute(
        AddWorkspaceMemberInput(
            workspace_id=ws2.id, user_id=member.id, role=OrganizationRoles.OWNER
        ),
        ctx,
    )
    assert res_above.is_error is True
    assert res_above.error_code == "PERMISSION_DENIED"

    # Admin cannot restore a removed seat with Owner role
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws2,
        user=member,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=mem_om,
        is_active=False,
        deleted=True,
        deleted_at=timezone.now(),
    )
    res_readd_above = tool.execute(
        AddWorkspaceMemberInput(
            workspace_id=ws2.id, user_id=member.id, role=OrganizationRoles.OWNER
        ),
        ctx,
    )
    assert res_readd_above.is_error is True
    assert res_readd_above.error_code == "PERMISSION_DENIED"

    # Admin cannot manage a peer Admin
    res_peer = tool.execute(
        AddWorkspaceMemberInput(
            workspace_id=ws2.id, user_id=peer_admin.id, role=OrganizationRoles.MEMBER
        ),
        ctx,
    )
    assert res_peer.is_error is True
    assert res_peer.error_code == "PERMISSION_DENIED"


# ---------------------------------------------------------------------------
# 4. Workspace create follow-ups: lock found users across orgs, repeated &
#    case-variant addresses, legacy admin with no membership row gets 403
# ---------------------------------------------------------------------------


def test_workspace_create_repeated_and_case_variant_emails_and_cross_org_lock():
    org, ws, owner, _ = _make_org_and_user("wscreate-case")
    other_org = Organization.objects.create(name="other-org-lock")
    other_user = User.objects.create_user(
        email="other-org-user@example.com",
        password="TestPassword123!",
        name="Other Org User",
        organization=other_org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=other_user,
        organization=other_org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    teammate = User.objects.create_user(
        email="alice-case@example.com",
        password="TestPassword123!",
        name="Alice",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=teammate,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    locked_ids: list[object] = []
    orig_sfu = User.objects.select_for_update

    def _spy_sfu(*args, **kwargs):
        qs = orig_sfu(*args, **kwargs)

        class _Proxy:
            def __getattr__(self, name):
                return getattr(qs, name)

            def filter(self, *fargs, **fkwargs):
                filtered = qs.filter(*fargs, **fkwargs)
                if fargs and not fkwargs:
                    locked_ids.extend(filtered.values_list("pk", flat=True))
                return filtered

        return _Proxy()

    factory = APIRequestFactory()
    req = factory.post(
        "/accounts/workspaces/",
        {
            "name": "case-variant-ws",
            "emails": [
                "Alice-Case@Example.com",
                "alice-case@example.com",
                "OTHER-ORG-USER@EXAMPLE.COM",
            ],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
        },
        format="json",
    )
    force_authenticate(req, user=owner)
    req.organization = org
    req.workspace = ws

    with (
        patch("accounts.views.workspace.enforce_workspace_plan_limit"),
        patch.object(User.objects, "select_for_update", side_effect=_spy_sfu),
    ):
        resp = WorkspaceManagementView.as_view()(req)

    assert resp.status_code == 201
    assert other_user.pk in locked_ids
    assert teammate.pk in locked_ids
    # Teammate seated cleanly without error; other-org user reported in failed_users
    created_ws = Workspace.objects.get(name="case-variant-ws", organization=org)
    assert WorkspaceMembership._base_manager.filter(
        workspace=created_ws, user=teammate, deleted=False
    ).exists()
    assert any(
        f["email"] == "other-org-user@example.com"
        for f in resp.data["result"]["failed_users"]
    )


def test_workspace_create_legacy_admin_without_membership_row_gets_403():
    org, ws, legacy_admin, _ = _make_org_and_user(
        "wscreate-legacy",
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        create_membership=False,
    )
    factory = APIRequestFactory()
    req = factory.post(
        "/accounts/workspaces/",
        {"name": "legacy-forbidden-ws"},
        format="json",
    )
    force_authenticate(req, user=legacy_admin)
    req.organization = org
    req.workspace = ws
    resp = WorkspaceManagementView.as_view()(req)
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# 5. Batch invite hardening: post-commit mail failure visibility &
#    resolve_org_role refusing removed admin's soft-deleted row
# ---------------------------------------------------------------------------


def test_resolve_org_role_refuses_removed_admin_with_soft_deleted_membership():
    org, _, removed_admin, _ = _make_org_and_user(
        "removed-adm",
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        create_membership=False,
    )
    OrganizationMembership.all_objects.create(
        user=removed_admin,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=False,
        deleted=True,
        deleted_at=timezone.now() - timedelta(hours=1),
    )
    assert resolve_org_role(removed_admin, org) is None


def test_batch_invite_reports_post_commit_mail_failure_per_address():
    org, ws, owner, _ = _make_org_and_user("batch-mail-fail")
    factory = APIRequestFactory()
    req = factory.post(
        "/accounts/workspaces/invite/",
        {
            "emails": ["new-invitee-fail@example.com"],
            "role": OrganizationRoles.MEMBER,
            "workspace_ids": [str(ws.id)],
        },
        format="json",
    )
    force_authenticate(req, user=owner)
    req.organization = org
    req.workspace = ws

    with patch(
        "accounts.views.workspace_management.email_helper",
        side_effect=RuntimeError("SMTP unavailable"),
    ):
        resp = WorkspaceInviteAPIView.as_view()(req)

    assert resp.status_code == 200
    results = resp.data["result"]["results"]
    assert len(results) == 1
    assert results[0]["email"] == "new-invitee-fail@example.com"
    assert results[0]["status"] == "invite_saved_email_not_sent"
    assert OrganizationInvite.objects.filter(
        organization=org, target_email="new-invitee-fail@example.com"
    ).exists()
