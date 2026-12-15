"""Regression tests for pending-invite outrank rules and stale workspace tolerance."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    update_member_role,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db(transaction=True)


def _make_org_member(
    org,
    *,
    role: str,
    level: int,
    is_active: bool = True,
    prefix: str = "u",
):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.invalid",
        password="testpassword123",
        name=prefix,
        organization=org,
        organization_role=role,
        is_active=True,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=is_active,
    )
    return user, membership


def _make_pending_invite(org, inviter, target_user, *, level: int, workspace_access):
    return OrganizationInvite.objects.create(
        organization=org,
        invited_by=inviter,
        target_email=target_user.email,
        level=level,
        workspace_access=workspace_access,
        status=InviteStatus.PENDING,
        expires_at=timezone.now() + timedelta(days=7),
    )


def test_pending_invite_outrank_refuses_sub_admin_and_peer_admin_edits(
    organization, workspace
):
    """Sub-admins cannot change a pending invite's org level or grant >= WS Admin,
    and org Admins cannot edit a peer Admin pending invite."""
    owner, _ = _make_org_member(
        organization, role=OrganizationRoles.OWNER, level=Level.OWNER, prefix="owner"
    )
    admin, _ = _make_org_member(
        organization, role=OrganizationRoles.ADMIN, level=Level.ADMIN, prefix="admin"
    )
    ws_admin, ws_admin_om = _make_org_member(
        organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        prefix="wsadmin",
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=ws_admin,
        workspace=workspace,
        organization_membership=ws_admin_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    other_ws = Workspace.objects.create(
        name=f"Other-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
    )

    # 1. Sub-admin cannot change pending invite org level.
    member_invitee, _ = _make_org_member(
        organization,
        role=OrganizationRoles.VIEWER,
        level=Level.VIEWER,
        is_active=False,
        prefix="inv-viewer",
    )
    _make_pending_invite(
        organization,
        owner,
        member_invitee,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ],
    )
    with pytest.raises(MemberRoleUpdateError) as exc_level:
        update_member_role(
            organization=organization,
            actor=ws_admin,
            target_user_id=member_invitee.id,
            org_level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            workspace_access_provided=True,
        )
    assert exc_level.value.code == "ROLE_ASSIGN_FORBIDDEN"
    assert exc_level.value.status_code == 403

    # 2. Sub-admin cannot assign out-of-scope workspace or Workspace Admin level.
    with pytest.raises(MemberRoleUpdateError) as exc_scope:
        update_member_role(
            organization=organization,
            actor=ws_admin,
            target_user_id=member_invitee.id,
            org_level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(other_ws.id), "level": Level.WORKSPACE_VIEWER}
            ],
            workspace_access_provided=True,
        )
    assert exc_scope.value.code == "WS_ADMIN_REQUIRED"
    assert exc_scope.value.status_code == 403

    with pytest.raises(MemberRoleUpdateError) as exc_ws_admin:
        update_member_role(
            organization=organization,
            actor=ws_admin,
            target_user_id=member_invitee.id,
            org_level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
            ],
            workspace_access_provided=True,
        )
    assert exc_ws_admin.value.code == "WS_ROLE_ASSIGN_FORBIDDEN"
    assert exc_ws_admin.value.status_code == 403

    # 3. Org Admin cannot edit a peer Admin pending invite.
    peer_admin_invitee, _ = _make_org_member(
        organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=False,
        prefix="inv-admin",
    )
    _make_pending_invite(
        organization,
        owner,
        peer_admin_invitee,
        level=Level.ADMIN,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
        ],
    )
    with pytest.raises(MemberRoleUpdateError) as exc_peer:
        update_member_role(
            organization=organization,
            actor=admin,
            target_user_id=peer_admin_invitee.id,
            org_level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            workspace_access_provided=True,
        )
    assert exc_peer.value.code == "ROLE_ASSIGN_FORBIDDEN"
    assert exc_peer.value.status_code == 403


def test_pending_invite_edit_tolerates_stale_workspace_id_and_rejects_foreign_org(
    organization, workspace
):
    """A stale workspace id still stored on a pending invite does not block
    replace or promote, while a foreign-org workspace id is still refused."""
    owner, _ = _make_org_member(
        organization, role=OrganizationRoles.OWNER, level=Level.OWNER, prefix="owner-st"
    )
    invitee, _ = _make_org_member(
        organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        prefix="inv-stale",
    )
    stale_ws_id = str(uuid.uuid4())
    invite = _make_pending_invite(
        organization,
        owner,
        invitee,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": stale_ws_id, "level": Level.WORKSPACE_MEMBER},
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
        ],
    )

    # Replace with stale id carried over succeeds and cleans the stale id.
    update_member_role(
        organization=organization,
        actor=owner,
        target_user_id=invitee.id,
        org_level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": stale_ws_id, "level": Level.WORKSPACE_MEMBER},
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER},
        ],
        workspace_access_provided=True,
    )
    invite.refresh_from_db()
    assert invite.workspace_access == [
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
    ]

    # Foreign-org workspace id is still rejected with WS_NOT_IN_ORG.
    foreign_org = Organization.objects.create(name=f"Foreign-{uuid.uuid4().hex[:6]}")
    foreign_ws = Workspace.objects.create(
        name=f"ForeignWS-{uuid.uuid4().hex[:6]}",
        organization=foreign_org,
        is_default=True,
        is_active=True,
    )
    invite.workspace_access = [
        {"workspace_id": str(foreign_ws.id), "level": Level.WORKSPACE_MEMBER},
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER},
    ]
    invite.save(update_fields=["workspace_access"])

    with pytest.raises(MemberRoleUpdateError) as exc_foreign:
        update_member_role(
            organization=organization,
            actor=owner,
            target_user_id=invitee.id,
            org_level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(foreign_ws.id), "level": Level.WORKSPACE_MEMBER},
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER},
            ],
            workspace_access_provided=True,
        )
    assert exc_foreign.value.code == "WS_NOT_IN_ORG"
