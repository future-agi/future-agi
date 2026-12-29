"""Tests that pending invites are closed on removal/deactivation and cannot restore removed members."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import accept_pending_invites, issue_tokens
from ai_tools.base import ToolContext
from ai_tools.tools.users.deactivate_user import DeactivateUserInput, DeactivateUserTool
from ai_tools.tools.users.remove_user import RemoveUserInput, RemoveUserTool
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.error_codes import get_error_message


def _make_org_with_owner(name, owner_email):
    org = Organization.objects.create(name=name)
    owner = User.objects.create_user(
        email=owner_email,
        password="test-password-123!",
        name=owner_email.split("@")[0],
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=owner,
        is_default=True,
        is_active=True,
    )
    org_mem = OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=owner,
        workspace=ws,
        role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_mem,
        is_active=True,
    )
    return org, ws, owner


def _make_member(org, ws, email, org_role, org_level, ws_level=Level.WORKSPACE_MEMBER):
    user = User.objects.create_user(
        email=email,
        password="test-password-123!",
        name=email.split("@")[0],
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    org_mem = OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        organization_membership=org_mem,
        is_active=True,
    )
    return user, org_mem


def _auth_client(user, org, ws):
    tokens = issue_tokens(user, accept_invites=False)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION="Bearer " + tokens["access"],
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    return client


def _create_pending_invite(
    org, ws, email, inviter, level=Level.MEMBER, ws_level=Level.WORKSPACE_MEMBER
):
    return OrganizationInvite.objects.create(
        organization=org,
        target_email=email,
        level=level,
        workspace_access=[{"workspace_id": str(ws.id), "level": ws_level}],
        invited_by=inviter,
        status=InviteStatus.PENDING,
    )


@pytest.mark.django_db
class TestPendingInvitesClosedOnRemovalAndDeactivation:
    def test_deactivate_user_api_cancels_pending_invites(self):
        org, ws, owner = _make_org_with_owner(
            "DeactAPI Org", "owner-deact@other.example"
        )
        member, _ = _make_member(
            org,
            ws,
            "member-deact@other.example",
            OrganizationRoles.MEMBER,
            Level.MEMBER,
        )
        invite = _create_pending_invite(org, ws, member.email, owner)

        client = _auth_client(owner, org, ws)
        resp = client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(member.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    def test_deactivate_user_tool_cancels_pending_invites(self):
        org, ws, owner = _make_org_with_owner(
            "DeactTool Org", "owner-dtool@other.example"
        )
        member, _ = _make_member(
            org,
            ws,
            "member-dtool@other.example",
            OrganizationRoles.MEMBER,
            Level.MEMBER,
        )
        invite = _create_pending_invite(org, ws, member.email, owner)

        ctx = ToolContext(
            user=owner, organization=org, workspace=ws, support_session=False
        )
        result = DeactivateUserTool().execute(
            DeactivateUserInput(user_id=member.id), ctx
        )
        assert not result.is_error, result.content

        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    def test_remove_user_tool_cancels_pending_invites(self):
        org, ws, owner = _make_org_with_owner(
            "RemTool Org", "owner-rtool@other.example"
        )
        member, _ = _make_member(
            org,
            ws,
            "member-rtool@other.example",
            OrganizationRoles.MEMBER,
            Level.MEMBER,
        )
        invite = _create_pending_invite(org, ws, member.email, owner)

        ctx = ToolContext(
            user=owner, organization=org, workspace=ws, support_session=False
        )
        result = RemoveUserTool().execute(RemoveUserInput(user_id=member.id), ctx)
        assert not result.is_error, result.content

        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    def test_accept_and_auto_accept_refuse_leftover_invite_for_removed_member(self):
        org, ws, owner = _make_org_with_owner(
            "AcceptRefuse Org", "owner-acc@other.example"
        )
        other_org, other_ws, _ = _make_org_with_owner(
            "Other Active Org", "owner-other@other.example"
        )
        # Member belongs to org (their primary org) AND other_org (stays active).
        member, org_mem = _make_member(
            org, ws, "member-acc@other.example", OrganizationRoles.MEMBER, Level.MEMBER
        )
        other_mem = OrganizationMembership.objects.create(
            user=member,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            user=member,
            workspace=other_ws,
            role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
            level=Level.WORKSPACE_MEMBER,
            organization_membership=other_mem,
            is_active=True,
        )
        leftover = _create_pending_invite(org, ws, member.email, owner)

        # Simulate a pre-existing leftover invite after org membership was deactivated.
        OrganizationMembership.no_workspace_objects.filter(pk=org_mem.pk).update(
            is_active=False
        )
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace__organization=org
        ).update(is_active=False)

        with pytest.raises(ValueError, match="removed or deactivated"):
            leftover.accept(member)

        org_mem.refresh_from_db()
        assert org_mem.is_active is False

        # Auto-accept on sign-in must also leave the removed membership inactive.
        accept_pending_invites(member)
        org_mem.refresh_from_db()
        assert org_mem.is_active is False

    def test_resend_refuses_expired_leftover_invite_for_removed_member(self):
        org, ws, owner = _make_org_with_owner(
            "ResendRefuse Org", "owner-res@other.example"
        )
        member, org_mem = _make_member(
            org, ws, "member-res@other.example", OrganizationRoles.MEMBER, Level.MEMBER
        )
        leftover = _create_pending_invite(
            org,
            ws,
            member.email,
            owner,
            level=Level.VIEWER,
            ws_level=Level.WORKSPACE_VIEWER,
        )
        OrganizationInvite.objects.filter(pk=leftover.pk).update(
            created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 2)
        )
        other_org, other_ws, _ = _make_org_with_owner(
            "Other Resend Org", "owner-other-res@other.example"
        )
        other_mem = OrganizationMembership.objects.create(
            user=member,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            user=member,
            workspace=other_ws,
            role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
            level=Level.WORKSPACE_MEMBER,
            organization_membership=other_mem,
            is_active=True,
        )
        # Deactivate org membership while account stays active in other_org.
        OrganizationMembership.no_workspace_objects.filter(pk=org_mem.pk).update(
            is_active=False
        )

        client = _auth_client(owner, org, ws)
        with patch("accounts.utils.email_helper") as mail:
            resp = client.post(
                "/accounts/organization/invite/resend/",
                {"invite_id": str(leftover.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") in str(resp.json())
        mail.assert_not_called()
        leftover.refresh_from_db()
        assert leftover.status == InviteStatus.CANCELLED

    def test_org_admin_reinvite_of_removed_multi_org_member_succeeds_on_resend_and_accept(
        self,
    ):
        org, ws, owner = _make_org_with_owner(
            "Reinvite Org", "owner-reinv@other.example"
        )
        other_org, other_ws, _ = _make_org_with_owner(
            "Other Active Reinv Org", "owner-other-reinv@other.example"
        )
        member, org_mem = _make_member(
            org,
            ws,
            "member-reinv@other.example",
            OrganizationRoles.MEMBER,
            Level.MEMBER,
        )
        other_mem = OrganizationMembership.objects.create(
            user=member,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            user=member,
            workspace=other_ws,
            role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
            level=Level.WORKSPACE_MEMBER,
            organization_membership=other_mem,
            is_active=True,
        )
        # Historical accepted invite + soft-deleted membership from earlier removal.
        OrganizationInvite.objects.create(
            organization=org,
            target_email=member.email,
            level=Level.MEMBER,
            invited_by=owner,
            status=InviteStatus.ACCEPTED,
            accepted_by=member,
        )
        OrganizationMembership.all_objects.filter(pk=org_mem.pk).update(
            is_active=False,
            deleted=True,
            deleted_at=timezone.now() - timedelta(hours=1),
        )

        client = _auth_client(owner, org, ws)
        with patch("accounts.utils.email_helper"):
            inv_resp = client.post(
                "/accounts/organization/invite/",
                {
                    "emails": [member.email],
                    "org_level": Level.MEMBER,
                    "workspace_access": [
                        {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
                    ],
                },
                format="json",
            )
        assert inv_resp.status_code == status.HTTP_200_OK, inv_resp.content

        fresh_invite = OrganizationInvite.objects.get(
            organization=org,
            target_email=member.email,
            status=InviteStatus.PENDING,
        )
        with patch("accounts.utils.email_helper"):
            resend_resp = client.post(
                "/accounts/organization/invite/resend/",
                {"invite_id": str(fresh_invite.id)},
                format="json",
            )
        assert resend_resp.status_code == status.HTTP_200_OK, resend_resp.content

        accept_pending_invites(member)
        org_mem.refresh_from_db()
        assert org_mem.is_active is True
        assert org_mem.deleted is False


def _active_elsewhere_with_waiting_invite(org, ws, owner, email, written_after):
    """An account active in its own organization, invited to ``org``.

    The waiting membership in ``org`` is stamped ``written_after`` past the
    invite's ``created_at``, as the invite's own write leaves it.
    """
    home_org, home_ws, _ = _make_org_with_owner(f"Home {email}", f"home-{email}")
    member, _ = _make_member(
        home_org, home_ws, email, OrganizationRoles.MEMBER, Level.MEMBER
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=member.email,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=owner,
        accepted_by=member,
        status=InviteStatus.PENDING,
    )
    waiting = OrganizationMembership.objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        invited_by=owner,
        is_active=False,
    )
    OrganizationMembership.all_objects.filter(pk=waiting.pk).update(
        updated_at=invite.created_at + written_after
    )
    return member, invite, waiting


@pytest.mark.django_db
class TestInvitesWrittenBeforeTheirMembership:
    """Pending invites whose waiting membership was written just after them."""

    def test_sign_in_accepts_invite_written_just_before_its_membership(self):
        org, ws, owner = _make_org_with_owner("Grace Org", "owner-grace@other.example")
        member, invite, waiting = _active_elsewhere_with_waiting_invite(
            org, ws, owner, "member-grace@other.example", timedelta(milliseconds=200)
        )

        accept_pending_invites(member)

        waiting.refresh_from_db()
        assert waiting.is_active is True
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED

    def test_resend_keeps_invite_written_just_before_its_membership(self):
        org, ws, owner = _make_org_with_owner(
            "Grace Resend Org", "owner-grace-res@other.example"
        )
        member, invite, waiting = _active_elsewhere_with_waiting_invite(
            org, ws, owner, "member-grace-res@other.example", timedelta(seconds=2)
        )

        client = _auth_client(owner, org, ws)
        with patch("accounts.utils.email_helper"):
            resp = client.post(
                "/accounts/organization/invite/resend/",
                {"invite_id": str(invite.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        waiting.refresh_from_db()
        assert waiting.is_active is False

    def test_membership_turned_off_well_after_the_invite_is_not_restored(self):
        org, ws, owner = _make_org_with_owner(
            "Late Removal Org", "owner-late@other.example"
        )
        member, invite, waiting = _active_elsewhere_with_waiting_invite(
            org, ws, owner, "member-late@other.example", timedelta(hours=2)
        )

        with pytest.raises(ValueError, match="removed or deactivated"):
            invite.accept(member)

        waiting.refresh_from_db()
        assert waiting.is_active is False


@pytest.mark.django_db
def test_accept_link_keeps_the_invited_workspace_in_config():
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from accounts.utils import build_invite_accept_link

    org, ws, owner = _make_org_with_owner("Link Org", "owner-link@other.example")
    invitee = User.objects.create_user(
        email="invitee-link@other.example",
        password="test-password-123!",
        name="invitee-link",
        organization=org,
        invited_by=owner,
        is_active=False,
    )
    OrganizationMembership.objects.create(
        user=invitee,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        invited_by=owner,
        is_active=False,
    )
    invite = _create_pending_invite(org, ws, invitee.email, owner)
    token = build_invite_accept_link(invitee).rsplit("/", 1)[-1]
    uid = urlsafe_base64_encode(force_bytes(invitee.pk))

    resp = APIClient().post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
        format="json",
    )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    stored = User.objects.get(pk=invitee.pk)
    assert stored.is_active is True
    assert stored.config["orgWorkspaceMap"][str(org.id)] == str(ws.id)
    assert stored.config["currentOrganizationId"] == str(org.id)
