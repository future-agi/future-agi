"""Regression tests for invite cancel locking, case-twin accept cleanup,
reactivate level preservation, and locked-invite role updates."""

import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import OrganizationRoles, Workspace, WorkspaceMembership
from accounts.services import member_role_service
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)


def _owner_client(organization, workspace):
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    org_m = OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership._base_manager.create(
        user=owner,
        workspace=workspace,
        organization_membership=org_m,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    client = APIClient()
    client.force_authenticate(user=owner)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client, owner


def test_invite_cancel_returns_409_when_accepted_concurrently(organization, workspace):
    """Cancel re-checks PENDING under lock and returns 409 without soft-deleting accepted rows."""
    client, owner = _owner_client(organization, workspace)
    invitee = User.objects.create_user(
        email=f"race-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Race Invitee",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=invitee.email,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=owner,
        status=InviteStatus.PENDING,
    )

    from accounts.views import rbac_views

    orig_check = rbac_views.check_pending_invite_grant

    def accept_mid_flight(*args, **kwargs):
        res = orig_check(*args, **kwargs)
        # Simulate concurrent acceptance committing before cancel acquires its lock.
        invite.accept(invitee)
        return res

    with patch.object(
        rbac_views, "check_pending_invite_grant", side_effect=accept_mid_flight
    ):
        resp = client.delete(
            "/accounts/organization/invite/cancel/",
            {"invite_id": str(invite.id)},
            format="json",
        )

    assert resp.status_code == 409, resp.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    membership = OrganizationMembership.all_objects.get(
        user=invitee, organization=organization
    )
    assert membership.is_active is True
    assert membership.deleted is False


def test_invite_accept_cancels_case_twin_with_audit_and_cleans_waiting_rows(
    organization, workspace
):
    """Accepting an invite cancels a pending case-twin, cleans waiting rows, and logs audit."""
    _client, owner = _owner_client(organization, workspace)
    other_ws = Workspace.objects.create(
        name=f"Other WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_active=True,
        created_by=owner,
    )
    tag = uuid.uuid4().hex[:8]
    invitee = User.objects.create_user(
        email=f"twin-{tag}@futureagi.com",
        password="testpassword123",
        name="Twin User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    primary = OrganizationInvite.objects.create(
        organization=organization,
        target_email=f"twin-{tag}@futureagi.com",
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=owner,
        status=InviteStatus.PENDING,
    )
    twin = OrganizationInvite.objects.create(
        organization=organization,
        target_email=f"Twin-{tag}@futureagi.com",
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(other_ws.id), "level": Level.WORKSPACE_VIEWER}
        ],
        invited_by=owner,
        status=InviteStatus.PENDING,
    )
    waiting_org = OrganizationMembership.all_objects.create(
        user=invitee,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    waiting_ws = WorkspaceMembership._base_manager.create(
        user=invitee,
        workspace=other_ws,
        organization_membership=waiting_org,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        is_active=False,
    )

    primary.accept(invitee, restore_removed=True)

    twin.refresh_from_db()
    assert twin.status == InviteStatus.CANCELLED
    waiting_ws.refresh_from_db()
    assert waiting_ws.deleted is True
    assert AuditLog.objects.filter(
        organization=organization,
        action="invite.cancelled",
        target_id=twin.id,
    ).exists()


def test_reactivate_does_not_restore_elevated_level_of_cancelled_invite(
    organization, workspace
):
    """Cancelling an elevated invite for a deactivated member and reactivating restores Member."""
    client, owner = _owner_client(organization, workspace)
    member = User.objects.create_user(
        email=f"elev-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Former Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )
    User.objects.filter(pk=member.pk).update(
        last_login=timezone.now(),
        deactivation_source=str(organization.id),
    )
    member.refresh_from_db()
    # Elevated level left on waiting row by an Admin-level invite
    OrganizationMembership.all_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=False,
        deleted=False,
    )
    admin_invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=member.email,
        level=Level.ADMIN,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
        ],
        invited_by=owner,
        status=InviteStatus.PENDING,
    )

    cancel_resp = client.delete(
        "/accounts/organization/invite/cancel/",
        {"invite_id": str(admin_invite.id)},
        format="json",
    )
    assert cancel_resp.status_code == 200, cancel_resp.content

    reactivate_resp = client.post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(member.id)},
        format="json",
    )
    assert reactivate_resp.status_code == 200, reactivate_resp.content

    membership = OrganizationMembership.all_objects.get(
        user=member, organization=organization, deleted=False
    )
    assert membership.is_active is True
    assert membership.level == Level.MEMBER


def test_role_update_leaves_invite_created_after_lock_untouched(
    organization, workspace
):
    """An invite created after lock_member_role_rows is not rewritten by UserRoleUpdate."""
    client, owner = _owner_client(organization, workspace)
    target = User.objects.create_user(
        email=f"lockinv-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Target User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    org_m = OrganizationMembership.no_workspace_objects.create(
        user=target,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership._base_manager.create(
        user=target,
        workspace=workspace,
        organization_membership=org_m,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    late_invite_holder = {}
    orig_lock = member_role_service.lock_member_role_rows

    def lock_and_insert_late_invite(*args, **kwargs):
        locked = orig_lock(*args, **kwargs)
        late_invite_holder["invite"] = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.ADMIN,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
            ],
            invited_by=owner,
            status=InviteStatus.PENDING,
        )
        return locked

    with patch(
        "accounts.views.workspace_management.lock_member_role_rows",
        side_effect=lock_and_insert_late_invite,
    ):
        resp = client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(target.id),
                "new_role": OrganizationRoles.MEMBER_VIEW_ONLY,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    assert resp.status_code == 200, resp.content
    late_invite = late_invite_holder["invite"]
    late_invite.refresh_from_db()
    # The invite created after the lock must remain untouched.
    assert late_invite.level == Level.ADMIN
    assert late_invite.workspace_access == [
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
    ]
