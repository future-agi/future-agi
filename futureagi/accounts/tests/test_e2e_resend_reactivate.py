"""
End-to-end tests for:
1. Resend invite from workspace member tab
2. Reactivate deactivated member from org member tab
3. Workspace member list includes pending/expired invites
4. Status filtering for workspace member list
5. Deactivated status filtering for org member list
"""

from datetime import timedelta
from unittest.mock import DEFAULT, call, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.hashers import make_password
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.http import urlsafe_base64_decode
from rest_framework import status

from accounts.admin import CustomUserAdmin
from accounts.invite_tokens import invite_token_generator
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import (
    ACTIVATED_AT_INTRODUCED,
    DEACTIVATION_SOURCE_STAFF,
    User,
)
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invite_grants import InviteGrantRefused
from accounts.services.invite_identity import resolve_invite_account
from accounts.utils import (
    build_invite_accept_link,
    build_invite_links,
    persist_pending_org_invite,
)
from accounts.views import signup as signup_views
from accounts.views.rbac_views import InviteCreateAPIView
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.error_codes import get_error_message

# URL constants
INVITE_URL = "/accounts/organization/invite/"
INVITE_RESEND_URL = "/accounts/organization/invite/resend/"
INVITE_CANCEL_URL = "/accounts/organization/invite/cancel/"
LEGACY_USER_RESEND_URL = "/accounts/user/resend-invite/"
BULK_RESEND_URL = "/accounts/resend-invitation-emails/"
MEMBER_LIST_URL = "/accounts/organization/members/"
MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"
MEMBER_REACTIVATE_URL = "/accounts/organization/members/reactivate/"
DEACTIVATE_URL = "/accounts/user/deactivate/"
DELETE_USERS_URL = "/accounts/delete-users/"
WORKSPACE_INVITE_URL = "/accounts/workspace/invite/"
LOGIN_URL = "/accounts/token/"


def _ws_member_list_url(workspace_id):
    return f"/accounts/workspace/{workspace_id}/members/"


def _make_client(user, workspace):
    c = WorkspaceAwareAPIClient()
    c.force_authenticate(user=user)
    c.set_workspace(workspace)
    return c


def _make_user(
    organization, email, role_str, level, workspace=None, password="pass123"
):
    """Create a user with org membership and optional workspace membership."""
    clear_workspace_context()
    set_workspace_context(organization=organization)

    u = User.objects.create_user(
        email=email,
        password=password,
        name=f"{role_str} User",
        organization=organization,
        organization_role=role_str,
        is_active=True,
    )
    org_mem = OrganizationMembership.no_workspace_objects.get_or_create(
        user=u,
        organization=organization,
        defaults={
            "role": role_str,
            "level": level,
            "is_active": True,
        },
    )[0]
    if workspace:
        ws_level = {
            Level.OWNER: Level.WORKSPACE_ADMIN,
            Level.ADMIN: Level.WORKSPACE_ADMIN,
            Level.MEMBER: Level.WORKSPACE_MEMBER,
            Level.VIEWER: Level.WORKSPACE_VIEWER,
        }.get(level, Level.WORKSPACE_MEMBER)
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=u,
            workspace=workspace,
            defaults={
                "role": Level.to_ws_string(ws_level),
                "level": ws_level,
                "organization_membership": org_mem,
                "is_active": True,
            },
        )
    return u


def _invite_user(client, emails, org_level, workspace_access=None):
    payload = {"emails": emails, "org_level": org_level}
    if workspace_access:
        payload["workspace_access"] = workspace_access
    return client.post(INVITE_URL, payload, format="json")


def _get_results(response):
    return response.data["result"]["results"]


def _get_total(response):
    return response.data["result"]["total"]


# ── Fixtures ──


@pytest.fixture
def org(db):
    return Organization.objects.create(name="Resend Reactivate Org")


@pytest.fixture
def owner(db, org):
    clear_workspace_context()
    set_workspace_context(organization=org)
    u = User.objects.create_user(
        email="owner@resend.com",
        password="pass123",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=u,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    return u


@pytest.fixture
def default_ws(db, org, owner):
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=owner,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    return ws


@pytest.fixture
def second_ws(db, org, owner):
    return Workspace.objects.create(
        name="Second",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )


@pytest.fixture
def third_ws(db, org, owner):
    return Workspace.objects.create(
        name="Third",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )


@pytest.fixture
def owner_client(owner, default_ws):
    c = _make_client(owner, default_ws)
    yield c
    c.stop_workspace_injection()


# =====================================================================
# Feature 1: Workspace member list includes pending/expired invites
# =====================================================================


@pytest.mark.django_db
class TestWorkspaceMemberListInvites:
    """Workspace member list should show pending/expired invites for that workspace."""

    def test_pending_invite_appears_in_workspace_member_list(
        self, owner_client, org, default_ws, second_ws
    ):
        """An invite with workspace_access for second_ws appears in its member list."""
        resp = _invite_user(
            owner_client,
            ["invited@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )
        assert resp.status_code == status.HTTP_200_OK

        # Check workspace member list for second_ws
        resp = owner_client.get(_ws_member_list_url(second_ws.id))
        assert resp.status_code == status.HTTP_200_OK
        results = _get_results(resp)

        invited_row = next((r for r in results if r["email"] == "invited@ws.com"), None)
        assert invited_row is not None
        assert invited_row["status"] == "Pending"
        assert invited_row["type"] == "invite"

    def test_pending_invite_does_not_appear_in_other_workspace(
        self, owner_client, org, default_ws, second_ws, third_ws
    ):
        """An invite for second_ws should NOT appear in third_ws member list."""
        _invite_user(
            owner_client,
            ["invited2@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        resp = owner_client.get(_ws_member_list_url(third_ws.id))
        assert resp.status_code == status.HTTP_200_OK
        results = _get_results(resp)

        invited_row = next(
            (r for r in results if r["email"] == "invited2@ws.com"), None
        )
        assert invited_row is None

    def test_admin_invite_appears_in_all_workspace_member_lists(
        self, owner_client, org, default_ws, second_ws
    ):
        """An Admin-level invite auto-accesses all workspaces, so it appears everywhere."""
        _invite_user(owner_client, ["admin_invite@ws.com"], Level.ADMIN)

        # Should appear in default_ws
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        admin_row = next(
            (r for r in results if r["email"] == "admin_invite@ws.com"), None
        )
        assert admin_row is not None
        assert admin_row["status"] == "Pending"

        # Should also appear in second_ws
        resp = owner_client.get(_ws_member_list_url(second_ws.id))
        results = _get_results(resp)
        admin_row = next(
            (r for r in results if r["email"] == "admin_invite@ws.com"), None
        )
        assert admin_row is not None
        assert admin_row["status"] == "Pending"

    def test_expired_invite_appears_in_workspace_member_list(
        self, owner_client, org, default_ws, second_ws
    ):
        """Expired invites also appear in workspace member list."""
        _invite_user(
            owner_client,
            ["expired@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        # Backdate created_at to make it expired (invite expiry is based on created_at)
        invite = OrganizationInvite.objects.get(
            organization=org, target_email="expired@ws.com"
        )
        invite.created_at = timezone.now() - timedelta(days=30)
        invite.save(update_fields=["created_at"])

        resp = owner_client.get(_ws_member_list_url(second_ws.id))
        results = _get_results(resp)

        expired_row = next((r for r in results if r["email"] == "expired@ws.com"), None)
        assert expired_row is not None
        assert expired_row["status"] == "Expired"

    def test_workspace_member_list_status_filter(
        self, owner_client, org, default_ws, second_ws
    ):
        """Status filter works on workspace member list."""
        # Add an active member
        member = _make_user(org, "active@ws.com", "Member", Level.MEMBER, second_ws)

        # Add a pending invite
        _invite_user(
            owner_client,
            ["pending@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        # Filter by Pending only
        resp = owner_client.get(
            _ws_member_list_url(second_ws.id), {"filter_status": "Pending"}
        )
        assert resp.status_code == status.HTTP_200_OK
        results = _get_results(resp)
        assert all(r["status"] == "Pending" for r in results)

        # Filter by Active only
        resp = owner_client.get(
            _ws_member_list_url(second_ws.id), {"filter_status": "Active"}
        )
        results = _get_results(resp)
        assert all(r["status"] == "Active" for r in results)

    def test_invite_deduplicates_with_active_member(
        self, owner_client, org, default_ws, second_ws
    ):
        """If a user has both an active membership and a pending invite,
        only the invite row appears (no duplicate)."""
        # Create an invite (which dual-writes an inactive membership)
        _invite_user(
            owner_client,
            ["dedup@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        resp = owner_client.get(_ws_member_list_url(second_ws.id))
        results = _get_results(resp)
        dedup_rows = [r for r in results if r["email"] == "dedup@ws.com"]
        assert len(dedup_rows) == 1
        assert dedup_rows[0]["type"] == "invite"

    def test_ws_invite_row_has_correct_ws_role(
        self, owner_client, org, default_ws, second_ws
    ):
        """Invite row in workspace member list shows the correct workspace role."""
        _invite_user(
            owner_client,
            ["wsrole@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_ADMIN}
            ],
        )

        resp = owner_client.get(_ws_member_list_url(second_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "wsrole@ws.com"), None)
        assert row is not None
        assert row["ws_level"] == Level.WORKSPACE_ADMIN
        assert row["ws_role"] == "Workspace Admin"


# =====================================================================
# Feature 1b: Resend invite from workspace member tab
# =====================================================================


@pytest.mark.django_db
class TestResendInviteFromWorkspaceTab:
    """Resend invite should work using invite data from workspace member tab."""

    def test_resend_invite_for_workspace_member(
        self, owner_client, org, default_ws, second_ws
    ):
        """Can resend invite that appears in workspace member list."""
        _invite_user(
            owner_client,
            ["resend_ws@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        invite = OrganizationInvite.objects.get(
            organization=org, target_email="resend_ws@ws.com"
        )
        original_created_at = invite.created_at

        # Resend (refresh_expiration resets created_at to now)
        resp = owner_client.post(
            INVITE_RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        invite.refresh_from_db()
        assert invite.created_at >= original_created_at

    def test_resend_expired_invite_from_workspace(
        self, owner_client, org, default_ws, second_ws
    ):
        """Can resend an expired invite that appears in workspace member list."""
        _invite_user(
            owner_client,
            ["expired_resend@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        invite = OrganizationInvite.objects.get(
            organization=org, target_email="expired_resend@ws.com"
        )
        # Backdate created_at to make it expired
        invite.created_at = timezone.now() - timedelta(days=30)
        invite.save(update_fields=["created_at"])
        assert invite.effective_status == "Expired"

        # Resend should refresh expiration (resets created_at to now)
        resp = owner_client.post(
            INVITE_RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        invite.refresh_from_db()
        assert invite.effective_status == "Pending"

    def test_resend_expired_invite_from_legacy_user_endpoint(
        self, owner_client, org, default_ws, second_ws
    ):
        """The members-screen legacy resend (#2437) must refresh the same
        OrganizationInvite expiry InviteResendAPIView does, not just re-send
        the email — otherwise the invite still reads as expired everywhere
        that checks OrganizationInvite.is_expired."""
        _invite_user(
            owner_client,
            ["legacy_resend@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        invite = OrganizationInvite.objects.get(
            organization=org, target_email="legacy_resend@ws.com"
        )
        invite.created_at = timezone.now() - timedelta(days=30)
        invite.save(update_fields=["created_at"])
        assert invite.effective_status == "Expired"

        invited_user = User.objects.get(email="legacy_resend@ws.com")

        resp = owner_client.post(
            LEGACY_USER_RESEND_URL,
            {"user_id": str(invited_user.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

        invite.refresh_from_db()
        assert invite.effective_status == "Pending"

    def test_resend_from_legacy_endpoint_does_not_reopen_accepted_invite(
        self, owner_client, org, default_ws, second_ws
    ):
        """An already-accepted invite must not be silently reopened by a
        resend from the legacy endpoint; it gets the usual answer, but the
        password stays as it was and no link is sent."""
        _invite_user(
            owner_client,
            ["already_accepted@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        invite = OrganizationInvite.objects.get(
            organization=org, target_email="already_accepted@ws.com"
        )
        invite.status = InviteStatus.ACCEPTED
        invite.created_at = timezone.now() - timedelta(days=30)
        invite.save(update_fields=["status", "created_at"])

        invited_user = User.objects.get(email="already_accepted@ws.com")
        password_hash = invited_user.password

        resp = owner_client.post(
            LEGACY_USER_RESEND_URL,
            {"user_id": str(invited_user.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        invited_user.refresh_from_db()
        assert invited_user.password == password_hash

        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.effective_status == "Accepted"

    def test_resend_expired_invite_from_bulk_endpoint(
        self, owner_client, org, default_ws, second_ws
    ):
        """The bulk resend-invitation-emails endpoint (#2437) has the exact
        same gap as the legacy per-user one and must be fixed the same way."""
        _invite_user(
            owner_client,
            ["bulk_resend@ws.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(second_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        invite = OrganizationInvite.objects.get(
            organization=org, target_email="bulk_resend@ws.com"
        )
        invite.created_at = timezone.now() - timedelta(days=30)
        invite.save(update_fields=["created_at"])
        assert invite.effective_status == "Expired"

        invited_user = User.objects.get(email="bulk_resend@ws.com")

        resp = owner_client.post(
            BULK_RESEND_URL,
            {"user_ids": [str(invited_user.id)]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

        invite.refresh_from_db()
        assert invite.effective_status == "Pending"


# =====================================================================
# Feature 1c: The bulk resend follows the resend rule for each invite
# =====================================================================

BULK_RESENT = "Invitation email has been resent."


def _waiting_invitee(organization, inviter, email, level):
    """An account still waiting on its first activation, with a pending
    invite at ``level`` sent two days ago."""
    invitee = User.objects.create_user(
        email=email,
        password="pass123",
        name="Invitee",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
        invited_by=inviter,
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=email,
        level=level,
        invited_by=inviter,
        status=InviteStatus.PENDING,
    )
    invite.created_at = timezone.now() - timedelta(days=2)
    invite.save(update_fields=["created_at"])
    return invitee, invite


@pytest.fixture
def org_admin_client(org, default_ws):
    admin = _make_user(org, "admin@resend-rule.com", "Admin", Level.ADMIN, default_ws)
    c = _make_client(admin, default_ws)
    yield c
    c.stop_workspace_injection()


@pytest.mark.django_db
class TestBulkResendFollowsTheResendRule:
    """The bulk resend applies the rule the single-invite resend applies, to
    each invite: an org Admin resends invites up to Admin, not one offering
    Owner."""

    def test_admin_is_refused_an_owner_invite(self, org_admin_client, org, owner):
        invitee, invite = _waiting_invitee(
            org, owner, "owner_offer@rule.com", Level.OWNER
        )
        created_at = invite.created_at

        with patch("accounts.views.signup.email_helper") as mail:
            resp = org_admin_client.post(
                BULK_RESEND_URL, {"user_ids": [str(invitee.id)]}, format="json"
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json() == [
            {"user_id": str(invitee.id), "error": InviteGrantRefused.message}
        ]
        mail.assert_not_called()
        invite.refresh_from_db()
        assert invite.created_at == created_at

    def test_each_invite_is_checked_on_its_own(self, org_admin_client, org, owner):
        owner_offer, owner_invite = _waiting_invitee(
            org, owner, "owner_offer@rule.com", Level.OWNER
        )
        member_offer, member_invite = _waiting_invitee(
            org, owner, "member_offer@rule.com", Level.MEMBER
        )
        owner_created_at = owner_invite.created_at
        member_created_at = member_invite.created_at

        with patch("accounts.views.signup.email_helper") as mail:
            resp = org_admin_client.post(
                BULK_RESEND_URL,
                {"user_ids": [str(owner_offer.id), str(member_offer.id)]},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json() == [
            {"user_id": str(owner_offer.id), "error": InviteGrantRefused.message},
            {"user_id": str(member_offer.id), "message": BULK_RESENT},
        ]
        mail.assert_called_once()
        assert mail.call_args.args[3] == [member_offer.email]
        owner_invite.refresh_from_db()
        member_invite.refresh_from_db()
        assert owner_invite.created_at == owner_created_at
        assert member_invite.created_at > member_created_at

    def test_owner_still_resends_an_owner_invite(self, owner_client, org, owner):
        invitee, invite = _waiting_invitee(
            org, owner, "owner_offer@rule.com", Level.OWNER
        )
        created_at = invite.created_at

        with patch("accounts.views.signup.email_helper") as mail:
            resp = owner_client.post(
                BULK_RESEND_URL, {"user_ids": [str(invitee.id)]}, format="json"
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json() == [{"user_id": str(invitee.id), "message": BULK_RESENT}]
        mail.assert_called_once()
        invite.refresh_from_db()
        assert invite.created_at > created_at


# =====================================================================
# Feature 2: Reactivate deactivated member from org member tab
# =====================================================================


@pytest.mark.django_db
class TestMemberReactivation:
    """Reactivation of deactivated members from the org member tab."""

    def test_reactivate_deactivated_member(self, owner_client, org, default_ws):
        """Owner can reactivate a deactivated member."""
        member = _make_user(
            org, "deactivated@test.com", "Member", Level.MEMBER, default_ws
        )

        # Remove the member (deactivates)
        resp = owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        # Verify deactivated
        org_mem = OrganizationMembership.all_objects.get(user=member, organization=org)
        assert org_mem.is_active is False

        # Reactivate
        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        # Verify reactivated
        org_mem.refresh_from_db()
        assert org_mem.is_active is True

    def test_reactivate_restores_org_membership_only(
        self, owner_client, org, default_ws, second_ws
    ):
        """Reactivation restores org membership; workspace memberships stay deactivated
        (admin must re-add workspace access manually)."""
        member = _make_user(
            org, "ws_restore@test.com", "Member", Level.MEMBER, default_ws
        )

        # Also add to second workspace
        org_mem = OrganizationMembership.all_objects.get(user=member, organization=org)
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=member,
            workspace=second_ws,
            defaults={
                "role": "Workspace Member",
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": org_mem,
                "is_active": True,
            },
        )

        # Deactivate org + all workspace memberships via the real remove endpoint
        # so removal timestamps match for removal-scoped reactivation.
        resp = owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        # Verify all workspace memberships deactivated
        ws_mems = WorkspaceMembership.all_objects.filter(
            user=member, workspace__organization=org
        )
        assert ws_mems.count() == 2
        assert all(not m.is_active for m in ws_mems)

        # Reactivate
        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        # Org membership is restored
        org_mem.refresh_from_db()
        assert org_mem.is_active is True

        # Workspace memberships are restored along with org membership
        ws_mems = WorkspaceMembership.all_objects.filter(
            user=member, workspace__organization=org
        )
        assert ws_mems.count() == 2
        assert all(m.is_active for m in ws_mems)

    def test_reactivated_member_appears_as_active_in_member_list(
        self, owner_client, org, default_ws
    ):
        """Reactivated member shows Active status in org member list."""
        member = _make_user(
            org, "list_check@test.com", "Member", Level.MEMBER, default_ws
        )

        # Deactivate
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Check deactivated status in member list
        resp = owner_client.get(MEMBER_LIST_URL)
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "list_check@test.com"), None)
        assert row is not None
        assert row["status"] == "Deactivated"

        # Reactivate
        owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Check active status
        resp = owner_client.get(MEMBER_LIST_URL)
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "list_check@test.com"), None)
        assert row is not None
        assert row["status"] == "Active"

    def test_reactivated_member_appears_in_workspace_after_reactivation(
        self, owner_client, org, default_ws
    ):
        """Reactivated member appears in workspace member list because
        reactivation restores both org and workspace memberships."""
        member = _make_user(org, "ws_list@test.com", "Member", Level.MEMBER, default_ws)

        # Deactivate
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Should not appear in workspace member list
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "ws_list@test.com"), None)
        assert row is None

        # Reactivate (restores org + workspace memberships)
        owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Should appear in workspace member list (ws membership restored)
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "ws_list@test.com"), None)
        assert row is not None
        assert row["status"] == "Active"

    def test_cannot_reactivate_yourself(self, owner_client, owner, org, default_ws):
        """Cannot reactivate yourself."""
        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(owner.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_cannot_reactivate_already_active_member(
        self, owner_client, org, default_ws
    ):
        """Cannot reactivate a member who is already active."""
        member = _make_user(
            org, "already_active@test.com", "Member", Level.MEMBER, default_ws
        )

        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
        )
        # Should fail — no deactivated membership found
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_cannot_reactivate_nonexistent_user(self, owner_client, org, default_ws):
        """Cannot reactivate a nonexistent user."""
        import uuid

        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(uuid.uuid4())}, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# =====================================================================
# Feature 2b: Reactivation permission checks
# =====================================================================


@pytest.mark.django_db
class TestReactivationPermissions:
    """Only Admin+ can reactivate members."""

    def test_admin_can_reactivate_member(self, owner_client, org, default_ws):
        """Admin can reactivate a deactivated member below their level."""
        admin = _make_user(org, "admin@perm.com", "Admin", Level.ADMIN, default_ws)
        member = _make_user(org, "member@perm.com", "Member", Level.MEMBER, default_ws)

        # Owner deactivates
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Admin reactivates
        admin_client = _make_client(admin, default_ws)
        try:
            resp = admin_client.post(
                MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
            )
            assert resp.status_code == status.HTTP_200_OK

            org_mem = OrganizationMembership.all_objects.get(
                user=member, organization=org
            )
            assert org_mem.is_active is True
        finally:
            admin_client.stop_workspace_injection()

    def test_member_cannot_reactivate(self, owner_client, org, default_ws):
        """Member role cannot reactivate other members."""
        member_actor = _make_user(
            org, "member_actor@perm.com", "Member", Level.MEMBER, default_ws
        )
        target = _make_user(org, "target@perm.com", "Viewer", Level.VIEWER, default_ws)

        # Owner deactivates
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        # Member tries to reactivate
        member_client = _make_client(member_actor, default_ws)
        try:
            resp = member_client.post(
                MEMBER_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            member_client.stop_workspace_injection()

    def test_viewer_cannot_reactivate(self, owner_client, org, default_ws):
        """Viewer role cannot reactivate members."""
        viewer = _make_user(org, "viewer@perm.com", "Viewer", Level.VIEWER, default_ws)
        target = _make_user(org, "target2@perm.com", "Viewer", Level.VIEWER, default_ws)

        # Owner deactivates target
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        # Viewer tries to reactivate
        viewer_client = _make_client(viewer, default_ws)
        try:
            resp = viewer_client.post(
                MEMBER_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            viewer_client.stop_workspace_injection()


# =====================================================================
# Feature 2c: Deactivated status filtering in org member list
# =====================================================================


@pytest.mark.django_db
class TestDeactivatedStatusFilter:
    """Deactivated members can be filtered in org member list."""

    def test_deactivated_filter_returns_only_deactivated(
        self, owner_client, org, default_ws
    ):
        """Filtering by Deactivated returns only deactivated members."""
        active_member = _make_user(
            org, "active_filter@test.com", "Member", Level.MEMBER, default_ws
        )
        deactivated_member = _make_user(
            org, "deactivated_filter@test.com", "Member", Level.MEMBER, default_ws
        )

        # Deactivate one
        owner_client.delete(
            MEMBER_REMOVE_URL,
            {"user_id": str(deactivated_member.id)},
            format="json",
        )

        # Filter by Deactivated
        resp = owner_client.get(MEMBER_LIST_URL, {"filter_status": "Deactivated"})
        assert resp.status_code == status.HTTP_200_OK
        results = _get_results(resp)

        assert all(r["status"] == "Deactivated" for r in results)
        emails = [r["email"] for r in results]
        assert "deactivated_filter@test.com" in emails
        assert "active_filter@test.com" not in emails

    def test_active_filter_excludes_deactivated(self, owner_client, org, default_ws):
        """Filtering by Active excludes deactivated members."""
        _make_user(org, "active_only@test.com", "Member", Level.MEMBER, default_ws)
        deactivated = _make_user(
            org, "deactivated_only@test.com", "Member", Level.MEMBER, default_ws
        )

        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(deactivated.id)}, format="json"
        )

        resp = owner_client.get(MEMBER_LIST_URL, {"filter_status": "Active"})
        results = _get_results(resp)

        assert all(r["status"] == "Active" for r in results)
        emails = [r["email"] for r in results]
        assert "deactivated_only@test.com" not in emails

    def test_no_filter_returns_all_statuses(self, owner_client, org, default_ws):
        """No filter returns Active + Deactivated + Pending."""
        _make_user(org, "all_active@test.com", "Member", Level.MEMBER, default_ws)
        deactivated = _make_user(
            org, "all_deactivated@test.com", "Member", Level.MEMBER, default_ws
        )
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(deactivated.id)}, format="json"
        )
        _invite_user(owner_client, ["all_pending@test.com"], Level.MEMBER)

        resp = owner_client.get(MEMBER_LIST_URL)
        results = _get_results(resp)
        statuses = {r["status"] for r in results}
        # Should have at least Active (owner + member) and Deactivated and Pending
        assert "Active" in statuses
        assert "Deactivated" in statuses
        assert "Pending" in statuses


# =====================================================================
# Full lifecycle: Invite → Remove → Reactivate
# =====================================================================


@pytest.mark.django_db
class TestFullLifecycle:
    """Full member lifecycle: invite → accept → remove → reactivate."""

    def _activate_invited_user(self, user, organization):
        """Simulate invite acceptance."""
        user.is_active = True
        user.save(update_fields=["is_active"])
        OrganizationMembership.all_objects.filter(
            user=user, organization=organization
        ).update(is_active=True)
        WorkspaceMembership.all_objects.filter(
            user=user, workspace__organization=organization
        ).update(is_active=True)

    def test_invite_accept_remove_reactivate_lifecycle(
        self, owner_client, org, default_ws
    ):
        """Full lifecycle: invite → accept → remove → reactivate using default ws."""
        # Step 1: Invite (to default workspace)
        resp = _invite_user(
            owner_client,
            ["lifecycle@test.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(default_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )
        assert resp.status_code == status.HTTP_200_OK

        # Step 2: Verify pending in workspace member list
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "lifecycle@test.com"), None)
        assert row is not None
        assert row["status"] == "Pending"

        # Step 3: Simulate acceptance
        invited_user = User.objects.get(email="lifecycle@test.com")
        self._activate_invited_user(invited_user, org)

        # Set invite status to Accepted to simulate acceptance cleanup
        OrganizationInvite.objects.filter(
            organization=org, target_email="lifecycle@test.com"
        ).update(status=InviteStatus.ACCEPTED)

        # Step 4: Verify active in workspace member list
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "lifecycle@test.com"), None)
        assert row is not None
        assert row["status"] == "Active"

        # Step 5: Remove member
        resp = owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(invited_user.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        # Step 6: Verify deactivated in org member list
        resp = owner_client.get(MEMBER_LIST_URL)
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "lifecycle@test.com"), None)
        assert row is not None
        assert row["status"] == "Deactivated"

        # Should not appear in workspace member list anymore
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "lifecycle@test.com"), None)
        assert row is None

        # Step 7: Reactivate
        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(invited_user.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK

        # Step 8: Verify active again in org member list
        resp = owner_client.get(MEMBER_LIST_URL)
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "lifecycle@test.com"), None)
        assert row is not None
        assert row["status"] == "Active"

        # Workspace membership is restored by reactivation
        resp = owner_client.get(_ws_member_list_url(default_ws.id))
        results = _get_results(resp)
        row = next((r for r in results if r["email"] == "lifecycle@test.com"), None)
        assert row is not None
        assert row["status"] == "Active"

    def test_deactivate_and_reactivate_preserves_role(
        self, owner_client, org, default_ws
    ):
        """Reactivation preserves the member's original role."""
        member = _make_user(
            org, "preserve_role@test.com", "Admin", Level.ADMIN, default_ws
        )

        # Deactivate
        owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Reactivate
        owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(member.id)}, format="json"
        )

        # Verify role preserved
        org_mem = OrganizationMembership.all_objects.get(user=member, organization=org)
        assert org_mem.level == Level.ADMIN
        assert org_mem.is_active is True


# ── Invite Acceptance activates memberships ──


@pytest.mark.django_db
class TestInviteAcceptanceActivatesMemberships:
    """Regression tests: accepting an invite must activate org & workspace
    memberships so the user does NOT see 'You've been removed'."""

    def test_accept_invite_activates_org_membership(
        self, owner_client, org, default_ws, owner
    ):
        """After invite + accept, the org membership must be is_active=True."""
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        # Invite a brand-new user
        resp = _invite_user(
            owner_client,
            ["newguy@test.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(default_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )
        assert resp.status_code == status.HTTP_200_OK

        # Verify the dual-write created an INACTIVE org membership
        user = User.objects.get(email="newguy@test.com")
        org_mem = OrganizationMembership.all_objects.get(user=user, organization=org)
        assert org_mem.is_active is False, "Dual-write should set is_active=False"

        # Simulate accepting the invite via the URL endpoint (POST sets password + activates)
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)

        from rest_framework.test import APIClient

        anon_client = APIClient()
        resp = anon_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

        # Org membership must now be active
        org_mem.refresh_from_db()
        assert org_mem.is_active is True, (
            "accept_invitation_mail must activate org membership"
        )

    def test_accept_invite_activates_workspace_membership(
        self, owner_client, org, default_ws, owner
    ):
        """After invite + accept, workspace memberships must be is_active=True."""
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        _invite_user(
            owner_client,
            ["wsguy@test.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(default_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        user = User.objects.get(email="wsguy@test.com")
        ws_mem = WorkspaceMembership.no_workspace_objects.get(
            user=user, workspace=default_ws
        )
        assert ws_mem.is_active is False

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)

        from rest_framework.test import APIClient

        anon_client = APIClient()
        resp = anon_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

        ws_mem.refresh_from_db()
        assert ws_mem.is_active is True, (
            "accept_invitation_mail must activate workspace membership"
        )

    def test_accepted_user_has_active_membership_for_login(
        self, owner_client, org, default_ws, owner
    ):
        """After acceptance, the login query for active membership must succeed
        (this is what prevented the 'org removed' screen)."""
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        _invite_user(
            owner_client,
            ["logintest@test.com"],
            Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(default_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

        user = User.objects.get(email="logintest@test.com")
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)

        from rest_framework.test import APIClient

        anon_client = APIClient()
        anon_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )

        # This is the exact query the login view uses
        active_mem = OrganizationMembership.no_workspace_objects.filter(
            user=user, is_active=True
        ).first()
        assert active_mem is not None, (
            "Login must find an active org membership after invite acceptance"
        )


# ── Deactivated accounts stay inactive ──

NEW_PASSWORD = "Fresh-Pass-4821!"
ACCEPT_BODY = {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD}
NOT_A_LINK = "definitely-not-valid"


def _invite_token(account):
    from django.contrib.auth.tokens import default_token_generator

    return default_token_generator.make_token(account)


def _accept_url(account, token):
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uid = urlsafe_base64_encode(force_bytes(account.pk))
    return f"/accounts/accept-invitation/{uid}/{token}/"


def _anonymous():
    from rest_framework.test import APIClient

    return APIClient()


def _observed(response):
    return response.status_code, response.json()


def _member_access(workspace):
    return [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]


def _pending_invite(organization, inviter, workspace, email, created_at=None):
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=email,
        level=Level.MEMBER,
        workspace_access=_member_access(workspace),
        invited_by=inviter,
        status=InviteStatus.PENDING,
    )
    if created_at is not None:
        invite.created_at = created_at
        invite.save(update_fields=["created_at"])
    return invite


def _assert_invite_address_refused(response):
    message = get_error_message("CANNOT_INVITE_ADDRESS")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {
        "status": False,
        "type": "validation_error",
        "code": "CANNOT_INVITE_ADDRESS",
        "detail": message,
        "message": message,
        "error": message,
        "result": message,
    }


@pytest.mark.django_db
class TestResendAccountIdentity:
    @pytest.fixture
    def pending_account(self, org, owner):
        def create(email):
            return User.objects.create(
                email=email, organization=org, invited_by=owner, is_active=False
            )

        return create

    def assert_delivery(self, client, invite, account):
        with (
            patch("accounts.utils.email_helper") as mail,
            patch(
                "accounts.utils.build_invite_accept_link",
                wraps=build_invite_accept_link,
            ) as build_link,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = client.post(
                INVITE_RESEND_URL, {"invite_id": str(invite.pk)}, format="json"
            )
            build_link.assert_called_once()
            # The link is bound to the offer when the offer names the
            # account's own spelling; another spelling gets the plain link.
            if invite.target_email == account.email:
                assert build_link.call_args.args == (account,)
                assert build_link.call_args.kwargs["offer"] == invite
            else:
                assert build_link.call_args == call(account)
            mail.assert_not_called()

        assert response.status_code == status.HTTP_200_OK
        self.assert_recipient(mail, account)

    @staticmethod
    def assert_recipient(mail, account):
        mail.assert_called_once()
        _, template, context, recipients = mail.call_args.args
        assert template == "invite_user.html"
        assert recipients == [account.email]
        _, uid, token = context["invite_link"].rsplit("/", 2)
        assert urlsafe_base64_decode(uid).decode() == str(account.pk)
        assert invite_token_generator.check_token(account, token)

    def test_each_exact_spelling_gets_its_own_link(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        first = pending_account("Reader@example.com")
        second = pending_account("reader@example.com")
        for account in (first, second):
            invite = _pending_invite(org, owner, default_ws, account.email)
            self.assert_delivery(owner_client, invite, account)

    def test_repeat_invite_updates_and_delivers_to_the_exact_account(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        mixed = pending_account("Reader@example.com")
        lower = pending_account("reader@example.com")
        selected = _pending_invite(org, owner, default_ws, mixed.email)
        other = _pending_invite(org, owner, default_ws, lower.email)

        with (
            patch("accounts.utils.email_helper") as mail,
            patch("tfc.ee_gating.is_oss", return_value=True),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(owner_client, [mixed.email], Level.VIEWER)
            mail.assert_not_called()

        assert response.status_code == status.HTTP_200_OK, response.content
        self.assert_recipient(mail, mixed)
        assert response.json()["result"]["invites"] == [
            {
                "email": mixed.email.lower(),
                "invite_link": mail.call_args.args[2]["invite_link"],
            }
        ]
        selected.refresh_from_db()
        other.refresh_from_db()
        assert selected.level == Level.VIEWER
        assert other.level == Level.MEMBER
        assert other.workspace_access == _member_access(default_ws)

        token = mail.call_args.args[2]["invite_link"].rsplit("/", 1)[1]
        accepted = _anonymous().post(
            _accept_url(mixed, token), ACCEPT_BODY, format="json"
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        selected.refresh_from_db()
        other.refresh_from_db()
        assert selected.status == InviteStatus.ACCEPTED
        assert selected.accepted_by_id == mixed.pk
        assert (other.status, other.accepted_by_id) == (InviteStatus.PENDING, None)
        membership = OrganizationMembership.all_objects.get(
            user=mixed, organization=org
        )
        assert membership.is_active and membership.level == Level.VIEWER
        assert not WorkspaceMembership._base_manager.filter(user=mixed).exists()
        assert not _has_active_membership(lower, org)

    def test_sign_in_accepts_only_the_accounts_offer(
        self, pending_account, org, owner, default_ws
    ):
        member = _make_user(org, "reader@example.com", "Viewer", Level.VIEWER)
        sibling = pending_account("Reader@example.com")
        selected = OrganizationInvite.objects.create(
            organization=org, target_email=member.email, level=Level.VIEWER
        )
        other = _pending_invite(org, owner, default_ws, sibling.email)

        response = _sign_in(member)

        assert response.status_code == status.HTTP_200_OK, response.content
        selected.refresh_from_db()
        other.refresh_from_db()
        assert selected.accepted_by_id == member.pk
        assert (other.status, other.accepted_by_id) == (InviteStatus.PENDING, None)
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )
        assert membership.level == Level.VIEWER
        assert not WorkspaceMembership._base_manager.filter(user=member).exists()

    def test_deleting_recipient_closes_offer_before_a_sibling_signs_in(
        self, pending_account, owner_client, org, default_ws
    ):
        member = _make_user(org, "reader@example.com", "Viewer", Level.VIEWER)
        recipient = pending_account("Reader@example.com")
        created = _invite_user(
            owner_client, [recipient.email], Level.ADMIN, _member_access(default_ws)
        )
        assert created.status_code == status.HTTP_200_OK, created.content
        offer = OrganizationInvite.objects.get(
            organization=org, target_email=recipient.email, status=InviteStatus.PENDING
        )
        recipient.delete()

        response = _sign_in(member)

        assert response.status_code == status.HTTP_200_OK, response.content
        offer.refresh_from_db()
        assert offer.status == InviteStatus.CANCELLED
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )
        assert membership.level == Level.VIEWER
        assert not WorkspaceMembership._base_manager.filter(user=member).exists()

    def test_deleting_recipient_closes_an_offer_without_a_bound_account(
        self, pending_account, org, owner, default_ws
    ):
        member = _make_user(org, "reader@example.com", "Viewer", Level.VIEWER)
        recipient = pending_account("Reader@example.com")
        offer = _pending_invite(org, owner, default_ws, recipient.email)
        assert offer.accepted_by_id is None
        recipient.delete()

        response = _sign_in(member)

        assert response.status_code == status.HTTP_200_OK, response.content
        offer.refresh_from_db()
        assert offer.status == InviteStatus.CANCELLED
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )
        assert membership.level == Level.VIEWER
        assert not WorkspaceMembership._base_manager.filter(user=member).exists()

    def test_member_lists_link_each_offer_to_its_named_account(
        self, pending_account, owner_client, owner, org, default_ws
    ):
        expected = {}
        for email, level in [
            ("Reader@example.com", Level.ADMIN),
            ("reader@example.com", Level.VIEWER),
        ]:
            account = pending_account(email)
            offer = OrganizationInvite.objects.create(
                organization=org,
                invited_by=owner,
                target_email=email,
                level=level,
                workspace_access=_member_access(default_ws),
            )
            expected[str(offer.pk)] = account

        with patch("tfc.ee_gating.is_oss", return_value=True):
            for url in (MEMBER_LIST_URL, _ws_member_list_url(default_ws.pk)):
                response = owner_client.get(url)
                assert response.status_code == status.HTTP_200_OK, response.content
                rows = {
                    r["id"]: r for r in _get_results(response) if r["type"] == "invite"
                }
                for pk, account in expected.items():
                    row = rows[pk]
                    assert row["email"] == account.email
                    _, uid, token = row["invite_link"].rsplit("/", 2)
                    assert urlsafe_base64_decode(uid).decode() == str(account.pk)
                    assert invite_token_generator.check_token(account, token)

    def test_shareable_link_is_valid_only_for_the_offer_as_issued(
        self, owner_client, org
    ):
        email = "reader@example.com"
        with patch("tfc.ee_gating.is_oss", return_value=True):
            response = _invite_user(owner_client, [email], Level.VIEWER)
        assert response.status_code == status.HTTP_200_OK, response.content
        link = response.json()["result"]["invites"][0]["invite_link"]
        account = User.objects.get(email=email)
        token = link.rsplit("/", 1)[1]
        url = _accept_url(account, token)
        client = _anonymous()
        assert client.get(url).status_code == status.HTTP_200_OK
        OrganizationInvite.objects.filter(organization=org, target_email=email).update(
            level=Level.ADMIN
        )
        refused = client.post(url, ACCEPT_BODY, format="json")
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        account.refresh_from_db()
        assert not account.is_active

    def test_cloud_email_link_applies_the_current_terms_after_a_role_edit(
        self, owner_client, org, default_ws
    ):
        email = "reader@example.com"
        with (
            patch("accounts.utils.email_helper") as mail,
            patch("tfc.ee_gating.is_oss", return_value=False),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(owner_client, [email], Level.VIEWER)
        assert response.status_code == status.HTTP_200_OK, response.content
        assert "invites" not in response.json()["result"]
        account = User.objects.get(email=email)
        self.assert_recipient(mail, account)
        token = mail.call_args.args[2]["invite_link"].rsplit("/", 1)[1]
        assert token.startswith("mail-")

        # An authorized edit to the pending offer changes what the link grants.
        OrganizationInvite.objects.filter(organization=org, target_email=email).update(
            level=Level.MEMBER, workspace_access=_member_access(default_ws)
        )
        url = _accept_url(account, token)
        client = _anonymous()
        assert client.get(url).status_code == status.HTTP_200_OK
        accepted = client.post(url, ACCEPT_BODY, format="json")

        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        membership = OrganizationMembership.all_objects.get(
            user=account, organization=org
        )
        assert membership.is_active and membership.level == Level.MEMBER
        assert WorkspaceMembership._base_manager.filter(
            user=account, workspace=default_ws, is_active=True
        ).exists()

    def test_activation_link_is_shared_only_by_the_home_organization(
        self, pending_account, org, owner, default_ws, inviting_org_client
    ):
        account = pending_account("reader@example.com")
        home = _pending_invite(org, owner, default_ws, account.email)
        client, organization, workspace = inviting_org_client
        with (
            patch("accounts.utils.email_helper") as mail,
            patch("tfc.ee_gating.is_oss", return_value=True),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(
                client, [account.email], Level.MEMBER, _member_access(workspace)
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"] == {"invited": [account.email]}
        self.assert_recipient(mail, account)
        assert mail.call_args.args[2]["invite_link"] not in response.content.decode()
        home.refresh_from_db()
        assert home.status == InviteStatus.PENDING
        assert not _has_active_membership(account, organization)

    def test_exact_mixed_case_account_can_accept_its_first_offer(
        self, pending_account, owner_client, org, default_ws
    ):
        account = pending_account("Reader@example.com")
        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
            CaptureQueriesContext(connection) as queries,
        ):
            response = _invite_user(
                owner_client, [account.email], Level.MEMBER, _member_access(default_ws)
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        statements = [entry["sql"] for entry in queries]
        account_lock = next(
            i
            for i, sql in enumerate(statements)
            if f'FROM "{User._meta.db_table}"' in sql and "FOR NO KEY UPDATE" in sql
        )
        offer_write = next(
            i
            for i, sql in enumerate(statements)
            if sql.startswith(f'INSERT INTO "{OrganizationInvite._meta.db_table}"')
        )
        assert account_lock < offer_write
        self.assert_recipient(mail, account)
        assert not _has_active_membership(account, org)
        token = mail.call_args.args[2]["invite_link"].rsplit("/", 1)[1]
        accepted = _anonymous().post(
            _accept_url(account, token), ACCEPT_BODY, format="json"
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        offer = OrganizationInvite.objects.get(
            organization=org, target_email=account.email
        )
        assert offer.accepted_by_id == account.pk
        assert _has_active_membership(account, org)

    def test_exact_mixed_case_member_receives_workspace_access(
        self, owner_client, org, default_ws
    ):
        member = _make_user(org, "Reader@example.com", "Viewer", Level.VIEWER)
        response = _invite_user(
            owner_client, [member.email], Level.VIEWER, _member_access(default_ws)
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["already_members"] == [member.email.lower()]
        assert WorkspaceMembership._base_manager.filter(
            user=member, workspace=default_ws, is_active=True
        ).exists()

    @pytest.mark.parametrize("pending", [False, True])
    def test_delivery_match_does_not_grant_an_active_member_access(
        self, pending, owner_client, org, owner, default_ws
    ):
        member = _make_user(org, "Reader@example.com", "Viewer", Level.VIEWER)
        if pending:
            offer = _pending_invite(org, owner, default_ws, member.email)
        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(
                owner_client,
                ["READER@example.com"],
                Level.ADMIN,
                _member_access(default_ws),
            )

        _assert_invite_address_refused(response)
        mail.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )
        assert membership.level == Level.VIEWER
        assert not WorkspaceMembership.all_objects.filter(user=member).exists()
        if pending:
            offer.refresh_from_db()
            assert offer.status == InviteStatus.PENDING
            assert offer.level == Level.MEMBER
        else:
            assert not OrganizationInvite.objects.filter(organization=org).exists()

    def test_self_check_uses_the_recipient_account(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        sibling = pending_account("Owner@resend.com")
        offer = _pending_invite(org, owner, default_ws, sibling.email)
        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            exact = _invite_user(owner_client, [sibling.email], Level.VIEWER)
            ambiguous = _invite_user(owner_client, ["OWNER@resend.com"], Level.ADMIN)
            own = _invite_user(owner_client, [owner.email], Level.ADMIN)

        assert exact.status_code == status.HTTP_200_OK, exact.content
        self.assert_recipient(mail, sibling)
        _assert_invite_address_refused(ambiguous)
        assert own.status_code == status.HTTP_400_BAD_REQUEST
        assert own.json()["message"] == get_error_message("CANNOT_INVITE_SELF")
        offer.refresh_from_db()
        assert offer.level == Level.VIEWER

    @pytest.mark.parametrize(
        ("actor_level", "offer_level"),
        [(Level.ADMIN, Level.OWNER), (Level.VIEWER, Level.VIEWER)],
    )
    def test_repeat_create_requires_authority_over_the_existing_offer(
        self, actor_level, offer_level, pending_account, org, owner, default_ws
    ):
        account = pending_account("Reader@example.com")
        actor = _make_user(
            org, "manager@example.com", Level.to_org_string(actor_level), actor_level
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=actor,
            workspace=default_ws,
            organization_membership=OrganizationMembership.all_objects.get(user=actor),
            level=Level.WORKSPACE_ADMIN,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            is_active=True,
        )
        offer = OrganizationInvite.objects.create(
            organization=org,
            target_email=account.email,
            level=offer_level,
            invited_by=owner,
        )
        client = _make_client(actor, default_ws)
        fresh = "another@example.com"
        try:
            with (
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(
                    client,
                    [fresh, account.email.upper()],
                    Level.VIEWER,
                    _member_access(default_ws),
                )
        finally:
            client.stop_workspace_injection()
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mail.assert_not_called()
        offer.refresh_from_db()
        assert offer.invited_by == owner
        assert offer.level == offer_level
        assert offer.workspace_access == []
        assert not User.objects.filter(email=fresh).exists()

    @pytest.mark.django_db(transaction=True)
    def test_deactivation_after_recipient_resolution_precedes_membership_writes(
        self, owner_client, org, default_ws
    ):
        member = _make_user(org, "reader@example.com", "Viewer", Level.VIEWER)
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )

        def resolve(address, *, for_update=False, **kwargs):
            account = resolve_invite_account(address, for_update=for_update, **kwargs)
            if not for_update:
                assert account == member
                member.deactivate_account(org.pk)
                OrganizationMembership.all_objects.filter(pk=membership.pk).update(
                    is_active=False
                )
            return account

        with (
            patch(
                "accounts.views.rbac_views.resolve_invite_account", side_effect=resolve
            ),
            patch.object(
                InviteCreateAPIView, "_dual_write_legacy", autospec=True
            ) as legacy_writer,
            patch("accounts.utils.email_helper") as mail,
        ):
            response = _invite_user(
                owner_client, [member.email], Level.MEMBER, _member_access(default_ws)
            )
        _assert_invite_address_refused(response)
        # The locked check refuses before any legacy membership write starts.
        legacy_writer.assert_not_called()
        mail.assert_not_called()
        member.refresh_from_db()
        membership.refresh_from_db()
        assert member.is_deactivated
        assert not membership.is_active
        assert membership.level == Level.VIEWER
        assert not WorkspaceMembership._base_manager.filter(user=member).exists()
        assert not OrganizationInvite.objects.filter(target_email=member.email).exists()

    def test_workspace_admin_checks_only_the_selected_offer(
        self, pending_account, org, owner, default_ws, second_ws
    ):
        admin = _make_user(org, "manager@example.com", "Viewer", Level.VIEWER)
        WorkspaceMembership.no_workspace_objects.create(
            user=admin,
            workspace=default_ws,
            organization_membership=OrganizationMembership.all_objects.get(user=admin),
            level=Level.WORKSPACE_ADMIN,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            is_active=True,
        )
        managed = pending_account("Reader@example.com")
        other = pending_account("reader@example.com")
        selected = _pending_invite(org, owner, default_ws, managed.email)
        sibling = _pending_invite(org, owner, second_ws, other.email)
        OrganizationInvite.objects.filter(pk__in=[selected.pk, sibling.pk]).update(
            level=Level.VIEWER
        )
        client = _make_client(admin, default_ws)
        try:
            with (
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                exact = _invite_user(client, [managed.email], Level.VIEWER)
                ambiguous = _invite_user(client, ["READER@example.com"], Level.VIEWER)
                forbidden = _invite_user(client, [other.email], Level.VIEWER)
        finally:
            client.stop_workspace_injection()

        assert exact.status_code == status.HTTP_200_OK, exact.content
        self.assert_recipient(mail, managed)
        _assert_invite_address_refused(ambiguous)
        assert forbidden.status_code == status.HTTP_403_FORBIDDEN
        selected.refresh_from_db()
        sibling.refresh_from_db()
        assert selected.workspace_access == []
        assert selected.invited_by == admin
        assert sibling.workspace_access == _member_access(second_ws)
        assert sibling.invited_by == owner

    @staticmethod
    def _bound_offer(org, owner, default_ws, account):
        OrganizationMembership.all_objects.create(
            user=account,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        offer = _pending_invite(org, owner, default_ws, account.email)
        OrganizationInvite.objects.filter(pk=offer.pk).update(accepted_by=account)
        return offer

    @staticmethod
    def _assert_untouched(org, offer, account):
        offer.refresh_from_db()
        assert (offer.status, offer.accepted_by_id) == (
            InviteStatus.PENDING,
            account.pk,
        )
        assert OrganizationMembership.all_objects.filter(
            user=account, organization=org, deleted=False
        ).exists()

    def test_resend_refuses_an_offer_bound_to_another_account(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        bound = pending_account("Reader@example.com")
        pending_account("reader@example.com")
        invite = _pending_invite(org, owner, default_ws, "reader@example.com")
        OrganizationInvite.objects.filter(pk=invite.pk).update(accepted_by=bound)
        created_at = OrganizationInvite.objects.get(pk=invite.pk).created_at
        with (
            patch("accounts.utils.build_invite_accept_link") as build_link,
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = owner_client.post(
                INVITE_RESEND_URL,
                {"invite_id": str(invite.pk), "org_level": Level.VIEWER},
                format="json",
            )

        _assert_invite_address_refused(response)
        build_link.assert_not_called()
        mail.assert_not_called()
        invite.refresh_from_db()
        assert invite.created_at == created_at
        assert invite.level == Level.MEMBER
        assert invite.accepted_by_id == bound.pk

    def test_remove_cancels_only_the_removed_accounts_offer(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        first = pending_account("Reader@example.com")
        second = pending_account("reader@example.com")
        own = self._bound_offer(org, owner, default_ws, first)
        sibling = self._bound_offer(org, owner, default_ws, second)

        response = owner_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(first.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        own.refresh_from_db()
        assert own.status == InviteStatus.CANCELLED
        assert not OrganizationMembership.all_objects.filter(
            user=first, organization=org, deleted=False
        ).exists()
        self._assert_untouched(org, sibling, second)

    def test_reactivate_cancels_only_the_reactivated_accounts_offer(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        former = _make_user(org, "Reader@example.com", "Member", Level.MEMBER)
        sibling_account = pending_account("reader@example.com")
        _deactivate_by_org(owner_client, former)
        own = _pending_invite(org, owner, default_ws, former.email)
        OrganizationInvite.objects.filter(pk=own.pk).update(accepted_by=former)
        sibling = self._bound_offer(org, owner, default_ws, sibling_account)

        response = _reactivate(owner_client, former)

        assert response.status_code == status.HTTP_200_OK, response.content
        former.refresh_from_db()
        assert former.is_active is True
        own.refresh_from_db()
        assert own.status == InviteStatus.CANCELLED
        self._assert_untouched(org, sibling, sibling_account)

    def test_cancel_acts_only_on_the_targeted_accounts_offer(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        first = pending_account("Reader@example.com")
        second = pending_account("reader@example.com")
        own = self._bound_offer(org, owner, default_ws, first)
        sibling = self._bound_offer(org, owner, default_ws, second)

        response = owner_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(own.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        own.refresh_from_db()
        assert own.status == InviteStatus.CANCELLED
        assert not OrganizationMembership.all_objects.filter(
            user=first, organization=org, deleted=False
        ).exists()
        self._assert_untouched(org, sibling, second)

    def _workspace_admin(self, org, default_ws):
        admin = _make_user(org, "manager@example.com", "Viewer", Level.VIEWER)
        WorkspaceMembership.no_workspace_objects.create(
            user=admin,
            workspace=default_ws,
            organization_membership=OrganizationMembership.all_objects.get(user=admin),
            level=Level.WORKSPACE_ADMIN,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            is_active=True,
        )
        return admin

    def test_sibling_offer_does_not_make_a_removed_account_wait(
        self, pending_account, org, owner, default_ws
    ):
        admin = self._workspace_admin(org, default_ws)
        removed = _make_user(org, "Reader@example.com", "Member", Level.MEMBER)
        OrganizationMembership.all_objects.filter(
            user=removed, organization=org
        ).update(is_active=False)
        sibling = pending_account("reader@example.com")
        offer = _pending_invite(org, owner, default_ws, sibling.email)
        OrganizationInvite.objects.filter(pk=offer.pk).update(
            level=Level.VIEWER, accepted_by=sibling
        )
        client = _make_client(admin, default_ws)
        try:
            with (
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(client, [removed.email], Level.VIEWER)
        finally:
            client.stop_workspace_injection()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") in str(response.json())
        mail.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user=removed, organization=org
        )
        assert membership.is_active is False
        offer.refresh_from_db()
        assert (offer.status, offer.accepted_by_id) == (
            InviteStatus.PENDING,
            sibling.pk,
        )

    def test_sibling_offer_does_not_make_a_never_active_account_wait(
        self, pending_account, org, owner, default_ws
    ):
        admin = self._workspace_admin(org, default_ws)
        waiting = pending_account("Reader@example.com")
        sibling = pending_account("reader@example.com")
        OrganizationMembership.all_objects.create(
            user=waiting,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        offer = _pending_invite(org, owner, default_ws, sibling.email)
        OrganizationInvite.objects.filter(pk=offer.pk).update(
            level=Level.VIEWER, accepted_by=sibling
        )
        client = _make_client(admin, default_ws)
        try:
            with (
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(client, [waiting.email], Level.VIEWER)
        finally:
            client.stop_workspace_injection()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") in str(response.json())
        mail.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user=waiting, organization=org
        )
        assert membership.is_active is False
        assert not OrganizationInvite.objects.filter(accepted_by=waiting).exists()
        offer.refresh_from_db()
        assert (offer.status, offer.accepted_by_id) == (
            InviteStatus.PENDING,
            sibling.pk,
        )

    def test_removal_between_membership_read_and_recheck_is_refused(
        self, org, default_ws
    ):
        from accounts.views import rbac_views

        admin = self._workspace_admin(org, default_ws)
        member = _make_user(org, "member-race@example.com", "Member", Level.MEMBER)
        real_lock = rbac_views.lock_account_and_membership

        def removed_before_recheck(organization, account):
            # An org Admin's removal lands after the active-member read and
            # before the account lock that re-checks it.
            OrganizationMembership.all_objects.filter(
                user=member, organization=organization
            ).update(is_active=False)
            return real_lock(organization, account)

        client = _make_client(admin, default_ws)
        try:
            with (
                patch(
                    "accounts.views.rbac_views.lock_account_and_membership",
                    side_effect=removed_before_recheck,
                ),
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(
                    client, [member.email], Level.VIEWER, _member_access(default_ws)
                )
        finally:
            client.stop_workspace_injection()

        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert member.email not in result["invited"]
        assert member.email not in result.get("already_members", [])
        mail.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )
        assert membership.is_active is False
        assert not WorkspaceMembership._base_manager.filter(
            user=member, workspace=default_ws, is_active=True
        ).exists()

    def test_own_offer_keeps_a_waiting_account_invitable_below_admin(
        self, pending_account, org, owner, default_ws
    ):
        admin = self._workspace_admin(org, default_ws)
        waiting = pending_account("Reader@example.com")
        sibling = pending_account("reader@example.com")
        OrganizationMembership.all_objects.create(
            user=waiting,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        own = _pending_invite(org, owner, default_ws, waiting.email)
        other = _pending_invite(org, owner, default_ws, sibling.email)
        OrganizationInvite.objects.filter(pk=own.pk).update(
            level=Level.VIEWER, accepted_by=waiting
        )
        OrganizationInvite.objects.filter(pk=other.pk).update(
            level=Level.VIEWER, accepted_by=sibling
        )
        client = _make_client(admin, default_ws)
        try:
            with (
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(client, [waiting.email], Level.VIEWER)
        finally:
            client.stop_workspace_injection()

        assert response.status_code == status.HTTP_200_OK, response.content
        self.assert_recipient(mail, waiting)
        own.refresh_from_db()
        assert own.invited_by == admin

    def test_batches_write_in_offer_order_and_answer_in_request_order(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        readers = [pending_account(name + "@example.com") for name in ("Amy", "zed")]
        offers = [
            _pending_invite(org, owner, default_ws, reader.email.lower())
            for reader in readers
        ]
        saved = []
        save = OrganizationInvite.save

        def record_save(offer, *args, **kwargs):
            saved.append(offer.pk)
            return save(offer, *args, **kwargs)

        amy, zed = (reader.email for reader in readers)
        # The answer names each submitted address, lowercased.
        batches = [
            ([zed.upper(), amy.lower(), amy], [zed.lower(), amy.lower()]),
            ([amy, zed], [amy.lower(), zed.lower()]),
        ]
        with patch.object(OrganizationInvite, "save", record_save):
            for addresses, expected in batches:
                saved.clear()
                with (
                    patch("accounts.utils.email_helper") as mail,
                    TestCase.captureOnCommitCallbacks(execute=True),
                ):
                    response = _invite_user(owner_client, addresses, Level.VIEWER)
                assert response.status_code == status.HTTP_200_OK, response.content
                assert response.json()["result"]["invited"] == expected
                # Each offer is saved once for its fields and once for its
                # renewed validity period, in the order of the offers.
                assert saved == [pk for offer in offers for pk in (offer.pk, offer.pk)]
                assert mail.call_count == len(expected)

    def test_batch_reports_and_delivers_the_successful_offer(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        accounts = [pending_account(name + "@example.com") for name in ("amy", "zed")]
        offers = [_pending_invite(org, owner, default_ws, a.email) for a in accounts]
        save = OrganizationInvite.save

        def save_offer(offer, *args, **kwargs):
            if offer.pk == offers[1].pk:
                raise RuntimeError("Offer update unavailable")
            return save(offer, *args, **kwargs)

        with (
            patch.object(OrganizationInvite, "save", save_offer),
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(
                owner_client, [a.email for a in accounts], Level.VIEWER
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["invited"] == [accounts[0].email]
        self.assert_recipient(mail, accounts[0])
        for offer in offers:
            offer.refresh_from_db()
        assert offers[0].level == Level.VIEWER
        assert offers[0].workspace_access == []
        assert offers[1].level == Level.MEMBER
        assert offers[1].workspace_access == _member_access(default_ws)

    def test_offer_unauthorized_after_preflight_rolls_back_the_whole_batch(
        self, pending_account, org, owner, default_ws
    ):
        admin = _make_user(org, "manager@example.com", "Admin", Level.ADMIN)
        accounts = [pending_account(name + "@example.com") for name in ("amy", "zed")]
        offers = [_pending_invite(org, owner, default_ws, a.email) for a in accounts]
        original = InviteCreateAPIView._invite_one
        memberships = OrganizationMembership.all_objects.count()

        def change_second_offer(view, *args):
            if args[4] == accounts[1].email:
                OrganizationInvite.objects.filter(pk=offers[1].pk).update(
                    level=Level.OWNER
                )
            return original(view, *args)

        client = _make_client(admin, default_ws)
        try:
            with (
                patch.object(InviteCreateAPIView, "_invite_one", change_second_offer),
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(
                    client,
                    [a.email for a in accounts],
                    Level.VIEWER,
                    _member_access(default_ws),
                )
        finally:
            client.stop_workspace_injection()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mail.assert_not_called()
        # The refused batch is undone as a whole: the change made during the
        # batch goes with it, and the first offer keeps its original level.
        for offer in offers:
            offer.refresh_from_db()
            assert offer.level == Level.MEMBER
            assert offer.invited_by == owner
            assert offer.workspace_access == _member_access(default_ws)
        assert OrganizationMembership.all_objects.count() == memberships

    def test_internationalized_invite_uses_the_sign_in_and_recovery_address(
        self, owner_client
    ):
        address = "Reader@Bücher.example"
        email = address.lower()
        client = _anonymous()
        for level in (Level.MEMBER, Level.VIEWER):
            with (
                patch("accounts.utils.email_helper") as mail,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                response = _invite_user(owner_client, [address], level)
            assert response.status_code == status.HTTP_200_OK, response.content
            assert response.json()["result"]["invited"] == [email]
            account = User.objects.get(email=email)
            self.assert_recipient(mail, account)
            assert OrganizationInvite.objects.get(target_email=email).level == level
        assert User.objects.filter(email__iexact=address).count() == 1
        offers = OrganizationInvite.objects.filter(target_email__iexact=email)
        assert offers.count() == 1

        # Only the spelling that was submitted first is recognised on a repeat.
        other_spelling = address.upper()
        with (
            patch("accounts.utils.email_helper") as other_mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            near_match = _invite_user(owner_client, [other_spelling], Level.ADMIN)
        _assert_invite_address_refused(near_match)
        other_mail.assert_not_called()
        assert OrganizationInvite.objects.get(target_email=email).level == Level.VIEWER

        token = mail.call_args.args[2]["invite_link"].rsplit("/", 1)[1]
        accepted = client.post(_accept_url(account, token), ACCEPT_BODY, format="json")
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        logout = client.post(
            "/accounts/logout/",
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {accepted.data['access']}",
        )
        assert logout.status_code == status.HTTP_200_OK, logout.content
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            login = client.post(
                LOGIN_URL, {"email": address, "password": NEW_PASSWORD}, format="json"
            )
        assert login.status_code == status.HTTP_200_OK, login.content
        identity = signup_views.decrypt_message(login.data["access"])
        assert identity["user_id"] == str(account.pk)
        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.views.signup.track_mixpanel_event"),
            patch("accounts.services.password_reset.email_helper") as reset_mail,
        ):
            reset = client.post(
                "/accounts/password-reset-initiate/", {"email": address}, format="json"
            )
        assert reset.status_code == status.HTTP_200_OK, reset.content
        reset_mail.assert_called_once()
        assert reset_mail.call_args.args[3] == [email]

    @pytest.mark.parametrize("existing", [False, True])
    def test_signup_reserves_the_canonical_address_of_an_invite(
        self, existing, pending_account, owner_client, org
    ):
        address = "Reader@example.com" if existing else "Reader@Bücher.example"
        if existing:
            pending_account(address)
        response = _invite_user(owner_client, [address], Level.MEMBER)
        assert response.status_code == status.HTTP_200_OK, response.content
        with patch("accounts.views.signup.is_oss", return_value=True):
            signup = _anonymous().post(
                "/accounts/signup/",
                {
                    "email": address.lower(),
                    "full_name": "Reader",
                    "company_name": "",
                    "password": NEW_PASSWORD,
                    "allow_email": True,
                    "recaptcha_response": "",
                },
                format="json",
            )
        assert signup.status_code == status.HTTP_403_FORBIDDEN, signup.content
        assert signup.json()["result"]["error_code"] == "SIGNUP_CLOSED"
        with (
            patch("accounts.views.signup.is_oss", return_value=True),
            # The values are checked for every address, so say that any
            # domain is accepted: example.com is not a work address.
            patch.dict(
                "os.environ",
                {"OSS_ALLOW_PUBLIC_SIGNUP": "true", "ALLOW_ANY_EMAIL": "true"},
            ),
        ):
            open_signup = _anonymous().post(
                "/accounts/signup/",
                {
                    "email": address.lower(),
                    "full_name": "Reader",
                    "company_name": "",
                    "password": NEW_PASSWORD,
                    "allow_email": True,
                    "recaptcha_response": "",
                },
                format="json",
            )
        assert open_signup.status_code == status.HTTP_200_OK, open_signup.content
        assert (
            open_signup.json()["result"]["message"]
            == "User Created Successfully, Please Check your email to proceed"
        )
        account = User.objects.get(email__iexact=address)
        assert not account.is_active
        assert not _has_active_membership(account, org)
        offer = OrganizationInvite.objects.get(organization=org)
        assert offer.status == InviteStatus.PENDING

    def test_batch_refuses_two_new_spellings_of_an_internationalized_address(
        self, owner_client, org
    ):
        addresses = ["Reader@Bücher.example", "READER@Bücher.example"]
        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(owner_client, addresses, Level.MEMBER)
        _assert_invite_address_refused(response)
        assert not User.objects.filter(email__iexact=addresses[0]).exists()
        assert not OrganizationInvite.objects.filter(organization=org).exists()
        mail.assert_not_called()

    @pytest.mark.parametrize("ambiguous", [False, True])
    def test_existing_offer_resolves_again_after_an_initial_miss(
        self, ambiguous, pending_account, owner_client, org, owner, default_ws
    ):
        address = "READER@example.com"
        account = pending_account("Reader@example.com")
        if ambiguous:
            pending_account(address.lower())
        offer = _pending_invite(org, owner, default_ws, address.lower())
        with (
            patch(
                "accounts.views.rbac_views.resolve_invite_account",
                wraps=resolve_invite_account,
                side_effect=[None, DEFAULT],
            ),
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(owner_client, [address], Level.VIEWER)

        offer.refresh_from_db()
        if ambiguous:
            _assert_invite_address_refused(response)
            mail.assert_not_called()
            assert offer.level == Level.MEMBER
        else:
            assert response.status_code == status.HTTP_200_OK, response.content
            assert response.json()["result"]["invited"] == [address.lower()]
            self.assert_recipient(mail, account)
            assert offer.level == Level.VIEWER
            assert User.objects.filter(email__iexact=address).count() == 1

    def test_repeat_invite_updates_the_only_offer_for_a_unique_ascii_match(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        account = pending_account("Reader@example.com")
        offer = _pending_invite(org, owner, default_ws, "reader@example.com")
        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(owner_client, ["READER@example.com"], Level.VIEWER)

        assert response.status_code == status.HTTP_200_OK, response.content
        self.assert_recipient(mail, account)
        offer.refresh_from_db()
        assert offer.level == Level.VIEWER
        assert OrganizationInvite.objects.filter(organization=org).count() == 1

    def test_repeat_invite_refuses_a_third_spelling_without_writes_or_mail(
        self, pending_account, owner_client, org, owner, default_ws
    ):
        address = "READER@example.com"
        accounts = [pending_account(e) for e in ("Reader@example.com", address.lower())]
        invites = [_pending_invite(org, owner, default_ws, a.email) for a in accounts]
        with (
            patch("accounts.utils.email_helper") as mail,
            patch("accounts.utils.build_invite_accept_link") as build_link,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = _invite_user(owner_client, [address], Level.VIEWER)

        _assert_invite_address_refused(response)
        build_link.assert_not_called()
        mail.assert_not_called()
        assert not User.objects.filter(email=address).exists()
        assert not OrganizationInvite.objects.filter(target_email=address).exists()
        for invite in invites:
            invite.refresh_from_db()
            assert invite.level == Level.MEMBER
            assert invite.workspace_access == _member_access(default_ws)

    @pytest.mark.parametrize(
        ("stored", "address"),
        [
            ("Reader@example.com", "READER@example.com"),
            ("René@example.com", "René@example.com"),
        ],
        ids=["unique-ascii-fallback", "exact-unicode"],
    )
    def test_resend_delivers_to_the_resolved_mailbox(
        self, stored, address, pending_account, owner_client, org, owner, default_ws
    ):
        account = pending_account(stored)
        invite = _pending_invite(org, owner, default_ws, address)
        self.assert_delivery(owner_client, invite, account)

    @pytest.mark.parametrize(
        ("stored", "address", "event"),
        [
            (
                ("Reader@example.com", "reader@example.com"),
                "READER@example.com",
                "invite_address_ambiguous",
            ),
            (
                ("René@example.com",),
                "rené@example.com",
                "invite_address_requires_exact_match",
            ),
        ],
        ids=["ambiguous-ascii", "nonexact-unicode"],
    )
    def test_refused_resend_preserves_invite_and_sends_nothing(
        self,
        stored,
        address,
        event,
        pending_account,
        owner_client,
        org,
        owner,
        default_ws,
    ):
        accounts = [pending_account(email) for email in stored]
        invite = _pending_invite(org, owner, default_ws, address)
        created_at = invite.created_at
        with (
            patch("accounts.services.invite_identity.logger") as logger,
            patch("accounts.utils.build_invite_accept_link") as build_link,
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            response = owner_client.post(
                INVITE_RESEND_URL,
                {"invite_id": str(invite.pk), "org_level": Level.VIEWER},
                format="json",
            )

        _assert_invite_address_refused(response)
        if len(accounts) > 1:
            ids = sorted(str(account.pk) for account in accounts)
            logger.info.assert_called_once_with(event, user_ids=ids)
        else:
            logger.info.assert_called_once_with(event, user_id=None)
        build_link.assert_not_called()
        mail.assert_not_called()
        invite.refresh_from_db()
        assert invite.created_at == created_at
        assert invite.level == Level.MEMBER


def _has_active_membership(account, organization):
    return (
        OrganizationMembership.all_objects.filter(
            user=account, organization=organization, is_active=True
        ).exists()
        or WorkspaceMembership.all_objects.filter(
            user=account, workspace__organization=organization, is_active=True
        ).exists()
    )


def _deactivate_by_org(client, account):
    """Turn an account off through the organization's deactivate endpoint,
    which records the organization as the one that did it."""
    resp = client.post(DEACTIVATE_URL, {"user_id": str(account.id)}, format="json")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    account.refresh_from_db()


def _reactivate(client, account):
    return client.post(
        MEMBER_REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )


def _turn_off_in_admin(account):
    """Untick "active" on the account's Django admin change page. The change
    form saves a copy loaded from the row."""
    loaded = User.objects.get(pk=account.pk)
    loaded.is_active = False
    CustomUserAdmin(User, AdminSite()).save_model(
        RequestFactory().post(f"/admin/accounts/user/{account.pk}/change/"),
        loaded,
        None,
        True,
    )
    account.refresh_from_db()


@pytest.fixture(params=["save", "row_update"])
def deactivate(request):
    """Turn an account off with a plain ``save()``, or with a direct row update
    that skips ``save()``. Either way no organization is recorded as having
    done it. Its memberships in the org go inactive too."""

    def _deactivate(account, organization):
        OrganizationMembership.all_objects.filter(
            user=account, organization=organization
        ).update(is_active=False)
        WorkspaceMembership.all_objects.filter(
            user=account, workspace__organization=organization
        ).update(is_active=False)
        if request.param == "save":
            account.is_active = False
            account.save(update_fields=["is_active"])
        else:
            User.objects.filter(pk=account.pk).update(is_active=False)
        account.refresh_from_db()
        assert account.is_deactivated
        assert account.deactivation_source is None

    return _deactivate


@pytest.fixture
def former_member(owner_client, org, default_ws):
    """A member who joined through an invite and accepted it."""
    email = "former_member@test.com"
    resp = _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
    assert resp.status_code == status.HTTP_200_OK
    member = User.objects.get(email=email)
    assert member.activated_at is None

    resp = _anonymous().post(
        _accept_url(member, _invite_token(member)), ACCEPT_BODY, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    member.refresh_from_db()
    assert member.is_active is True
    assert member.activated_at is not None
    return member


@pytest.mark.django_db
class TestDeactivatedAccountStaysInactive:
    """Invite links never turn a deactivated account back on, and they are
    answered exactly like an invalid link."""

    def test_valid_links_get_the_invalid_link_answer(
        self, former_member, deactivate, owner, org, default_ws
    ):
        # One link issued while the account was active, one issued after it
        # was turned off, with an invite pending for its address.
        link_before = _invite_token(former_member)
        deactivate(former_member, org)
        _pending_invite(org, owner, default_ws, former_member.email)
        link_after = _invite_token(former_member)
        password = former_member.password
        tokens = AuthToken.objects.filter(user=former_member).count()
        client = _anonymous()
        invalid = _accept_url(former_member, NOT_A_LINK)
        invalid_get = _observed(client.get(invalid))
        invalid_post = _observed(client.post(invalid, ACCEPT_BODY, format="json"))
        assert invalid_get[0] == status.HTTP_400_BAD_REQUEST

        for token in (link_before, link_after):
            url = _accept_url(former_member, token)
            assert _observed(client.get(url)) == invalid_get
            posted = client.post(url, ACCEPT_BODY, format="json")
            assert _observed(posted) == invalid_post

        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.password == password
        assert AuthToken.objects.filter(user=former_member).count() == tokens
        assert not _has_active_membership(former_member, org)
        assert OrganizationInvite.objects.filter(
            organization=org,
            target_email=former_member.email,
            status=InviteStatus.PENDING,
        ).exists()

    def test_expired_invite_does_not_activate_a_deactivated_account(
        self, former_member, deactivate, owner, org, default_ws
    ):
        deactivate(former_member, org)
        _pending_invite(
            org,
            owner,
            default_ws,
            former_member.email,
            created_at=timezone.now() - timedelta(days=30),
        )
        tokens = AuthToken.objects.filter(user=former_member).count()

        resp = _anonymous().post(
            _accept_url(former_member, _invite_token(former_member)),
            ACCEPT_BODY,
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert AuthToken.objects.filter(user=former_member).count() == tokens
        assert not _has_active_membership(former_member, org)

    def test_deactivation_during_an_accept_is_seen_before_any_write(
        self, owner_client, org, default_ws
    ):
        email = "accept_in_flight@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        invitee = User.objects.get(email=email)
        password = invitee.password
        client = _anonymous()
        invalid_post = _observed(
            client.post(_accept_url(invitee, NOT_A_LINK), ACCEPT_BODY, format="json")
        )

        def turned_off_meanwhile(*args, **kwargs):
            # Another request activated the account and turned it off again
            # after the first checks, before the locked re-read.
            User.objects.filter(pk=invitee.pk).update(activated_at=timezone.now())

        with patch(
            "accounts.views.signup.validate_password",
            side_effect=turned_off_meanwhile,
        ):
            observed = _observed(
                client.post(
                    _accept_url(invitee, _invite_token(invitee)),
                    ACCEPT_BODY,
                    format="json",
                )
            )

        assert observed == invalid_post
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert invitee.password == password
        assert not AuthToken.objects.filter(user=invitee).exists()
        assert not _has_active_membership(invitee, org)

    def test_link_spent_by_a_concurrent_accept_is_refused(
        self, owner_client, org, default_ws
    ):
        email = "accept_twice@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        invitee = User.objects.get(email=email)

        def accepted_meanwhile(*args, **kwargs):
            # Another accept of the same link set a password first.
            User.objects.filter(pk=invitee.pk).update(
                password=make_password("Other-Pass-7710!")
            )

        with patch(
            "accounts.views.signup.validate_password",
            side_effect=accepted_meanwhile,
        ):
            resp = _anonymous().post(
                _accept_url(invitee, _invite_token(invitee)),
                ACCEPT_BODY,
                format="json",
            )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert not AuthToken.objects.filter(user=invitee).exists()

    def test_reinvite_is_refused_and_creates_no_invite_or_link(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        access = _member_access(default_ws)

        with patch("accounts.utils.email_helper") as mail:
            with TestCase.captureOnCommitCallbacks(execute=True):
                reinvite = _invite_user(
                    owner_client, [former_member.email], Level.MEMBER, access
                )
            mail.assert_not_called()
            with TestCase.captureOnCommitCallbacks(execute=True):
                fresh = _invite_user(
                    owner_client, ["never_invited@test.com"], Level.MEMBER, access
                )
            mail.assert_called_once()

        # The answer is the plain one for an address that cannot be invited.
        assert reinvite.status_code == status.HTTP_400_BAD_REQUEST, reinvite.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(reinvite.json())
        assert fresh.status_code == status.HTTP_200_OK
        assert fresh.data["result"]["invited"] == ["never_invited@test.com"]

        assert not OrganizationInvite.objects.filter(
            organization=org,
            target_email=former_member.email,
            status=InviteStatus.PENDING,
        ).exists()
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert not _has_active_membership(former_member, org)

    # The three reactivate tests below turn the account off through the org's
    # deactivate endpoint, so the org is recorded as the one that did it and
    # may turn it back on. An account turned off without a recorded org (the
    # ``deactivate`` fixture) is no longer brought back by Reactivate, unless
    # ACCOUNT_REACTIVATE_UNSOURCED is on; see
    # TestReactivateOnlyByTheDeactivatingOrganization and
    # TestReactivateAnAccountWithNoRecordedSource.
    def test_reactivate_still_brings_the_account_back_after_a_refused_reinvite(
        self, former_member, owner_client, org, default_ws
    ):
        _deactivate_by_org(owner_client, former_member)
        assert former_member.is_deactivated
        reinvite = _invite_user(
            owner_client,
            [former_member.email],
            Level.MEMBER,
            _member_access(default_ws),
        )
        assert reinvite.status_code == status.HTTP_400_BAD_REQUEST, reinvite.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(reinvite.json())

        resp = _reactivate(owner_client, former_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert former_member.deactivation_source is None

    def test_reactivate_cancels_an_invite_left_pending(
        self, former_member, owner, owner_client, org, default_ws
    ):
        # An invite left pending from before the account was turned off.
        _deactivate_by_org(owner_client, former_member)
        invite = _pending_invite(org, owner, default_ws, former_member.email)

        resp = _reactivate(owner_client, former_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert _has_active_membership(former_member, org)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        assert not OrganizationInvite.objects.filter(
            organization=org,
            target_email=former_member.email,
            status=InviteStatus.PENDING,
        ).exists()

    def test_reactivate_still_works_after_that_invite_is_cancelled(
        self, former_member, owner, owner_client, org, default_ws
    ):
        _deactivate_by_org(owner_client, former_member)
        invite = _pending_invite(org, owner, default_ws, former_member.email)

        resp = owner_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        # The membership Reactivate restores is kept.
        assert OrganizationMembership.all_objects.filter(
            user=former_member, organization=org, deleted=False
        ).exists()

        resp = owner_client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(former_member.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert _has_active_membership(former_member, org)

    def test_no_invite_link_is_built_for_a_deactivated_account(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        _invite_user(
            owner_client,
            ["link_invitee@test.com"],
            Level.MEMBER,
            _member_access(default_ws),
        )

        former = _pending_invite(
            org, former_member.invited_by, default_ws, former_member.email
        )
        fresh = OrganizationInvite.objects.get(target_email="link_invitee@test.com")
        with patch("tfc.ee_gating.is_oss", return_value=True):
            links = build_invite_links([former, fresh])

        assert set(links) == {fresh.pk}

    def test_deactivated_resend_is_refused_without_changing_the_invite(
        self, former_member, deactivate, owner, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        invite = _pending_invite(org, owner, default_ws, former_member.email)
        created_at = invite.created_at
        with (
            patch("accounts.utils.email_helper") as mail,
            patch("accounts.utils.build_invite_accept_link") as build_link,
            patch("accounts.utils.logger") as logger,
            patch("accounts.views.rbac_views.log_audit") as audit,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resp = owner_client.post(
                INVITE_RESEND_URL,
                {"invite_id": str(invite.id), "org_level": Level.VIEWER},
                format="json",
            )

        _assert_invite_address_refused(resp)
        logger.info.assert_called_once_with(
            "invite_email_skipped_deactivated_account", user_id=str(former_member.pk)
        )
        audit.assert_not_called()
        build_link.assert_not_called()
        mail.assert_not_called()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.MEMBER
        assert invite.created_at == created_at
        former_member.refresh_from_db()
        assert former_member.is_active is False

    def test_bulk_resend_sends_no_link(
        self, former_member, deactivate, owner_client, org
    ):
        deactivate(former_member, org)

        with patch("accounts.views.signup.email_helper") as mail:
            resp = owner_client.post(
                BULK_RESEND_URL, {"user_ids": [str(former_member.id)]}, format="json"
            )

        assert resp.status_code == status.HTTP_200_OK
        assert "Invitation email has been resent." in str(resp.json())
        mail.assert_not_called()

    def test_legacy_resend_keeps_the_password_and_sends_no_link(
        self, former_member, deactivate, owner_client, org
    ):
        deactivate(former_member, org)
        password = former_member.password

        with patch("accounts.views.workspace_management.email_helper") as mail:
            resp = owner_client.post(
                LEGACY_USER_RESEND_URL,
                {"user_id": str(former_member.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert "Invitation email sent successfully" in str(resp.json())
        mail.assert_not_called()
        former_member.refresh_from_db()
        assert former_member.password == password
        assert former_member.is_active is False


@pytest.mark.django_db
class TestFirstActivationStillWorks:
    """An invitee who has never been active still activates through the link."""

    def test_new_invitee_is_activated_and_stamped(self, owner_client, org, default_ws):
        email = "first_time@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        invitee = User.objects.get(email=email)
        assert invitee.is_active is False
        assert invitee.activated_at is None
        client = _anonymous()
        url = _accept_url(invitee, _invite_token(invitee))

        assert client.get(url).status_code == status.HTTP_200_OK
        resp = client.post(url, ACCEPT_BODY, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["access"]
        invitee.refresh_from_db()
        assert invitee.is_active is True
        assert invitee.activated_at is not None
        assert _has_active_membership(invitee, org)

    def test_the_session_from_an_accepted_invite_signs_in(
        self, owner_client, org, default_ws
    ):
        from accounts.authentication import decode_token

        email = "first_time_session@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        invitee = User.objects.get(email=email)

        resp = _anonymous().post(
            _accept_url(invitee, _invite_token(invitee)), ACCEPT_BODY, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        signed_in, _token, _scope = decode_token(resp.json()["access"])
        assert signed_in.pk == invitee.pk

    def test_new_invitee_with_an_expired_invite_is_refused(
        self, owner_client, org, default_ws
    ):
        email = "first_time_late@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        OrganizationInvite.objects.filter(organization=org, target_email=email).update(
            created_at=timezone.now() - timedelta(days=30)
        )
        invitee = User.objects.get(email=email)
        password = invitee.password
        tokens = AuthToken.objects.filter(user=invitee).count()

        resp = _anonymous().post(
            _accept_url(invitee, _invite_token(invitee)), ACCEPT_BODY, format="json"
        )

        # The invalid link answer: nothing activated and no tokens issued.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert resp.json()["message"] == "Invitation link is invalid or has expired."
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert invitee.activated_at is None
        assert invitee.password == password
        assert AuthToken.objects.filter(user=invitee).count() == tokens
        assert not _has_active_membership(invitee, org)
        # The invite is left as it was: pending, and still naming its invitee.
        invite = OrganizationInvite.objects.get(organization=org, target_email=email)
        assert invite.status == InviteStatus.PENDING
        assert invite.accepted_by_id == invitee.pk

    def test_invite_cancelled_before_the_accept_lock_grants_nothing(
        self, owner_client, org, default_ws
    ):
        email = "first_time_cancelled@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        invitee = User.objects.get(email=email)
        # The invite left the account's membership row in place, turned off.
        assert OrganizationMembership.all_objects.filter(
            user=invitee, organization=org, is_active=False
        ).exists()
        assert not _has_active_membership(invitee, org)
        password = invitee.password
        tokens = AuthToken.objects.filter(user=invitee).count()
        real_accept = OrganizationInvite.accept

        def cancel_then_accept(invite, user):
            # The view found the invite pending; a cancel commits before
            # accept() takes the invite's lock.
            OrganizationInvite.objects.filter(pk=invite.pk).update(
                status=InviteStatus.CANCELLED
            )
            return real_accept(invite, user)

        with patch.object(OrganizationInvite, "accept", cancel_then_accept):
            resp = _anonymous().post(
                _accept_url(invitee, _invite_token(invitee)), ACCEPT_BODY, format="json"
            )

        # The invalid link answer. The view's transaction is rolled back, the
        # status update above with it, so the account and its memberships are
        # what this checks: nothing activated and no tokens issued.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert resp.json()["message"] == "Invitation link is invalid or has expired."
        invite = OrganizationInvite.objects.get(organization=org, target_email=email)
        assert invite.accepted_by_id == invitee.pk
        assert invite.status == InviteStatus.PENDING
        assert not _has_active_membership(invitee, org)
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert invitee.password == password
        assert AuthToken.objects.filter(user=invitee).count() == tokens

    def test_invite_cancelled_during_the_password_check_grants_nothing(
        self, owner_client, org, default_ws
    ):
        email = "first_time_cancelled_early@test.com"
        _invite_user(owner_client, [email], Level.MEMBER, _member_access(default_ws))
        invitee = User.objects.get(email=email)
        password = invitee.password

        def cancel_before_lock(*args, **kwargs):
            # The view checks the password against the account the link names;
            # a cancel commits while that check runs, before the locked re-read.
            OrganizationInvite.objects.filter(
                organization=org, target_email=email
            ).update(status=InviteStatus.CANCELLED)

        with patch(
            "accounts.views.signup.validate_password", side_effect=cancel_before_lock
        ) as checked:
            resp = _anonymous().post(
                _accept_url(invitee, _invite_token(invitee)), ACCEPT_BODY, format="json"
            )

        checked.assert_called_once()
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert (
            resp.json()["message"] == "This invitation has been cancelled or expired."
        )
        invite = OrganizationInvite.objects.get(organization=org, target_email=email)
        assert invite.accepted_by_id == invitee.pk
        assert invite.status == InviteStatus.CANCELLED
        assert not _has_active_membership(invitee, org)
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert invitee.password == password

    def test_unstamped_invitee_without_history_still_accepts(
        self, owner, org, default_ws
    ):
        # Invited, never active: no stamp, no sign-in, no accepted invite.
        invitee = User.objects.create_user(
            email="never_active@test.com",
            password="pass123",
            name="Never Active",
            organization=org,
            invited_by=owner,
            is_active=False,
        )
        _pending_invite(org, owner, default_ws, invitee.email)
        assert invitee.activated_at is None
        assert invitee.ever_activated is False
        client = _anonymous()
        url = _accept_url(invitee, _invite_token(invitee))

        assert client.get(url).status_code == status.HTTP_200_OK
        resp = client.post(url, ACCEPT_BODY, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invitee.refresh_from_db()
        assert invitee.is_active is True
        assert invitee.activated_at is not None
        assert _has_active_membership(invitee, org)

    def test_new_account_for_the_address_of_a_deleted_one_still_activates(
        self, former_member, owner_client, org, default_ws
    ):
        # The deleted account accepted an invite. That invite is kept and names
        # only the address, which a new account then reuses.
        email = former_member.email
        old_id = str(former_member.id)
        accepted = OrganizationInvite.objects.get(
            target_email__iexact=email, status=InviteStatus.ACCEPTED
        )
        assert accepted.accepted_by_id == former_member.id
        resp = owner_client.delete(
            DELETE_USERS_URL, {"user_ids": [old_id]}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json() == [
            {"user_id": old_id, "message": "User deleted successfully."}
        ]
        assert not User.objects.filter(pk=old_id).exists()
        # The invite stays, and no longer names the deleted account.
        accepted.refresh_from_db()
        assert accepted.status == InviteStatus.ACCEPTED
        assert accepted.accepted_by_id is None

        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resp = _invite_user(
                owner_client, [email], Level.MEMBER, _member_access(default_ws)
            )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["result"]["invited"] == [email]
        mail.assert_called_once()

        invitee = User.objects.get(email=email)
        assert str(invitee.id) != old_id
        assert invitee.is_active is False
        assert invitee.activated_at is None
        assert invitee.is_deactivated is False
        pending = OrganizationInvite.objects.get(
            target_email=email, status=InviteStatus.PENDING
        )
        with patch("tfc.ee_gating.is_oss", return_value=True):
            links = build_invite_links([pending])
        assert set(links) == {pending.pk}

        client = _anonymous()
        url = _accept_url(invitee, _invite_token(invitee))
        assert client.get(url).status_code == status.HTTP_200_OK
        resp = client.post(url, ACCEPT_BODY, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invitee.refresh_from_db()
        assert invitee.is_active is True
        assert invitee.activated_at is not None
        assert _has_active_membership(invitee, org)


def _sign_in(account, password="pass123"):
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        return _anonymous().post(
            LOGIN_URL, {"email": account.email, "password": password}, format="json"
        )


@pytest.mark.django_db
class TestAcceptedInviteRecordsTheAccount:
    """Every path that marks an invite accepted records the account that
    accepted it, and that record alone keeps a deactivated account off."""

    def test_the_invite_link_records_the_account(self, former_member, org):
        invite = OrganizationInvite.objects.get(
            organization=org, target_email=former_member.email
        )

        assert invite.status == InviteStatus.ACCEPTED
        assert invite.accepted_by_id == former_member.id

    def test_explicit_existing_user_accept_records_the_account(self, org, default_ws):
        # Signing in leaves a pending invite to another organization untouched;
        # accepting via /accounts/organization/invite/accept/ marks it accepted
        # and records the account.
        from accounts.invite_tokens import make_existing_user_invite_token

        member = _make_user(
            org, "signin_accept@test.com", "Member", Level.MEMBER, default_ws
        )
        invite = OrganizationInvite.objects.create(
            organization=Organization.objects.create(name="Signin Accept Org"),
            target_email=member.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )

        resp = _sign_in(member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING

        token = make_existing_user_invite_token(member, invite)
        authed = _anonymous()
        authed.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.json()['access']}")
        accept_resp = authed.post(
            "/accounts/organization/invite/accept/", {"token": token}, format="json"
        )
        assert accept_resp.status_code == status.HTTP_200_OK, accept_resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.accepted_by_id == member.id

    def test_signing_in_records_the_account_on_an_expired_invite(
        self, owner, org, default_ws
    ):
        # Signing in skips an expired invite, then marks the ones to the
        # organization it signs in to as accepted in a single row update.
        member = _make_user(
            org, "signin_expired@test.com", "Member", Level.MEMBER, default_ws
        )
        invite = _pending_invite(
            org, owner, default_ws, member.email, timezone.now() - timedelta(days=30)
        )
        assert invite.is_expired

        resp = _sign_in(member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.accepted_by_id == member.id

    def test_inviting_back_a_removed_member_records_the_account(
        self, owner_client, org, default_ws
    ):
        # An active account whose membership here was turned off is let back
        # in at once, and its invite is marked accepted for it.
        email = "returning_member@test.com"
        member = _make_user(org, email, "Member", Level.MEMBER, default_ws)
        OrganizationMembership.all_objects.filter(user=member, organization=org).update(
            is_active=False
        )

        with patch("accounts.utils.email_helper"):
            resp = _invite_user(
                owner_client, [email], Level.MEMBER, _member_access(default_ws)
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["result"]["invited"] == [email]
        invite = OrganizationInvite.objects.get(organization=org, target_email=email)
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.accepted_by_id == member.id
        assert _has_active_membership(member, org)

    def test_a_deactivated_account_with_only_that_record_stays_off(
        self, former_member, deactivate, owner, org, default_ws
    ):
        # Created since the stamp, so an accepted invite counts only through
        # ``accepted_by``. With no stamp and no sign-in left, that record
        # alone marks the account as once active.
        deactivate(former_member, org)
        User.objects.filter(pk=former_member.pk).update(
            activated_at=None, created_at=ACTIVATED_AT_INTRODUCED
        )
        AuthToken._base_manager.filter(
            user_id=former_member.pk, auth_type=AuthTokenType.REFRESH.value
        ).update(auth_type=AuthTokenType.ACCESS.value)
        former_member.refresh_from_db()
        assert former_member.activated_at is None
        assert former_member.is_deactivated
        assert User.objects.filter(
            User.ever_activated_q(), pk=former_member.pk
        ).exists()

        _pending_invite(org, owner, default_ws, former_member.email)
        password = former_member.password
        client = _anonymous()
        invalid = _accept_url(former_member, NOT_A_LINK)
        invalid_post = _observed(client.post(invalid, ACCEPT_BODY, format="json"))
        url = _accept_url(former_member, _invite_token(former_member))

        assert _observed(client.post(url, ACCEPT_BODY, format="json")) == invalid_post
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.password == password
        assert not _has_active_membership(former_member, org)


def _pre_stamp_account(organization, inviter, workspace, email):
    """A member created and last active before ``activated_at`` existed, then
    turned off: inactive, invited, no stamp and no recorded organization.
    Callers add the history that shows it was active."""
    account = _make_user(organization, email, "Member", Level.MEMBER, workspace)
    OrganizationMembership.all_objects.filter(
        user=account, organization=organization
    ).update(is_active=False)
    WorkspaceMembership.all_objects.filter(
        user=account, workspace__organization=organization
    ).update(is_active=False)
    User.objects.filter(pk=account.pk).update(
        is_active=False,
        activated_at=None,
        invited_by=inviter,
        created_at=ACTIVATED_AT_INTRODUCED - timedelta(days=30),
    )
    account.refresh_from_db()
    assert account.ever_activated is False
    return account


@pytest.fixture(params=["accepted_invite", "refresh_token"])
def pre_stamp_member(request, owner, org, default_ws):
    """An account turned off before ``activated_at`` existed, known to have
    been active only from one piece of history: an accepted invite for its
    address, or a refresh token."""
    account = _pre_stamp_account(org, owner, default_ws, "pre_stamp@test.com")
    if request.param == "accepted_invite":
        OrganizationInvite.objects.create(
            organization=org,
            target_email=account.email.upper(),
            level=Level.MEMBER,
            workspace_access=_member_access(default_ws),
            invited_by=owner,
            status=InviteStatus.ACCEPTED,
        )
    else:
        AuthToken.objects.create(
            user=account,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=False,
            last_used_at=timezone.now(),
        )
    account.refresh_from_db()
    assert account.activated_at is None
    assert account.is_deactivated
    return account


@pytest.mark.django_db
class TestPreStampDeactivatedAccountStaysInactive:
    """An account turned off before ``activated_at`` existed is protected
    without any backfill: its history marks it as once active."""

    def test_invite_link_gets_the_invalid_link_answer(
        self, pre_stamp_member, owner, org, default_ws
    ):
        _pending_invite(org, owner, default_ws, pre_stamp_member.email)
        password = pre_stamp_member.password
        tokens = AuthToken.objects.filter(user=pre_stamp_member).count()
        client = _anonymous()
        invalid = _accept_url(pre_stamp_member, NOT_A_LINK)
        invalid_get = _observed(client.get(invalid))
        invalid_post = _observed(client.post(invalid, ACCEPT_BODY, format="json"))
        url = _accept_url(pre_stamp_member, _invite_token(pre_stamp_member))

        assert _observed(client.get(url)) == invalid_get
        assert _observed(client.post(url, ACCEPT_BODY, format="json")) == invalid_post

        pre_stamp_member.refresh_from_db()
        assert pre_stamp_member.is_active is False
        assert pre_stamp_member.activated_at is None
        assert pre_stamp_member.password == password
        assert AuthToken.objects.filter(user=pre_stamp_member).count() == tokens
        assert not _has_active_membership(pre_stamp_member, org)

    def test_no_invite_link_is_built(self, pre_stamp_member, owner, org, default_ws):
        invitee = User.objects.create_user(
            email="pre_stamp_invitee@test.com",
            password="pass123",
            name="Invitee",
            organization=org,
            invited_by=owner,
            is_active=False,
        )

        former = _pending_invite(org, owner, default_ws, pre_stamp_member.email)
        fresh = _pending_invite(org, owner, default_ws, invitee.email)
        with patch("tfc.ee_gating.is_oss", return_value=True):
            links = build_invite_links([former, fresh])

        assert set(links) == {fresh.pk}

    def test_reactivate_does_not_turn_it_back_on(
        self, pre_stamp_member, owner_client, org
    ):
        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=False):
            resp = _reactivate(owner_client, pre_stamp_member)

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        pre_stamp_member.refresh_from_db()
        assert pre_stamp_member.is_active is False
        assert not _has_active_membership(pre_stamp_member, org)


@pytest.fixture
def second_org_owner_client(db, former_member):
    """An owner of a second organization in which ``former_member`` has a
    membership that is already inactive."""
    second_org = Organization.objects.create(name="Second Reactivate Org")
    second_owner = _make_user(
        second_org, "second_owner@resend.com", "Owner", Level.OWNER
    )
    second_ws = Workspace.objects.create(
        name="Second Default",
        organization=second_org,
        is_default=True,
        is_active=True,
        created_by=second_owner,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=second_owner,
        workspace=second_ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=former_member,
        organization=second_org,
        defaults={"role": "Member", "level": Level.MEMBER, "is_active": False},
    )
    client = _make_client(second_owner, second_ws)
    yield client, second_org
    client.stop_workspace_injection()


@pytest.mark.django_db
class TestReactivateOnlyByTheDeactivatingOrganization:
    """Reactivate turns an account that is off as a whole back on only for the
    organization that turned it off."""

    def test_the_deactivating_org_turns_it_back_on(
        self, former_member, owner_client, org
    ):
        _deactivate_by_org(owner_client, former_member)
        assert former_member.is_active is False
        assert former_member.deactivation_source == str(org.id)

        resp = _reactivate(owner_client, former_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert former_member.deactivation_source is None
        assert _has_active_membership(former_member, org)

    def test_another_org_cannot_turn_it_back_on(
        self, former_member, second_org_owner_client, owner_client, org
    ):
        second_client, second_org = second_org_owner_client
        _deactivate_by_org(owner_client, former_member)
        assert former_member.deactivation_source == str(org.id)
        still_active = _make_user(
            second_org, "second_active@resend.com", "Member", Level.MEMBER
        )
        no_deactivated_membership = _observed(_reactivate(second_client, still_active))

        refused = _observed(_reactivate(second_client, former_member))

        assert refused == no_deactivated_membership
        assert refused[0] == status.HTTP_400_BAD_REQUEST
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.deactivation_source == str(org.id)
        assert not _has_active_membership(former_member, second_org)
        # No invite was pending there, so its membership row is kept.
        assert _has_current_membership(former_member, second_org)

        # The org that turned it off still can.
        resp = _reactivate(owner_client, former_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert former_member.deactivation_source is None
        assert _has_active_membership(former_member, org)
        assert not _has_active_membership(former_member, second_org)

    @pytest.mark.parametrize("source", [None, DEACTIVATION_SOURCE_STAFF])
    def test_an_account_off_without_this_org_as_source_stays_off(
        self, source, former_member, deactivate, owner, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        User.objects.filter(pk=former_member.pk).update(deactivation_source=source)
        invite = _pending_invite(org, owner, default_ws, former_member.email)
        still_active = _make_user(
            org, "org_active@resend.com", "Member", Level.MEMBER, default_ws
        )
        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=False):
            no_deactivated_membership = _observed(
                _reactivate(owner_client, still_active)
            )

            refused = _observed(_reactivate(owner_client, former_member))

        assert refused == no_deactivated_membership
        assert refused[0] == status.HTTP_400_BAD_REQUEST
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.deactivation_source == source
        assert not _has_active_membership(former_member, org)
        # Its membership in its own organization is kept.
        assert _has_current_membership(former_member, org)
        # The invite it can no longer accept is cancelled.
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    @pytest.mark.parametrize("source", [None, DEACTIVATION_SOURCE_STAFF])
    def test_cancelling_an_invite_keeps_the_own_org_membership(
        self, source, former_member, deactivate, owner, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        User.objects.filter(pk=former_member.pk).update(deactivation_source=source)
        invite = _pending_invite(org, owner, default_ws, former_member.email)

        resp = owner_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert not _has_active_membership(former_member, org)
        assert OrganizationMembership.all_objects.filter(
            user=former_member, organization=org, deleted=False
        ).exists()
        # Its workspace memberships there are kept too, for Reactivate.
        assert WorkspaceMembership._base_manager.filter(
            user=former_member, workspace__organization=org, deleted=False
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            user=former_member, workspace__organization=org, deleted=True
        ).exists()

    def test_deactivating_an_account_already_off_does_not_claim_it(
        self, former_member, deactivate, owner_client, org
    ):
        deactivate(former_member, org)
        # Not the last owner, so the deactivate endpoint goes ahead.
        User.objects.filter(pk=former_member.pk).update(
            organization_role=OrganizationRoles.MEMBER
        )

        _deactivate_by_org(owner_client, former_member)

        assert former_member.deactivation_source is None
        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=False):
            resp = _reactivate(owner_client, former_member)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.deactivation_source is None

    def test_a_member_who_is_not_an_owner_is_recorded_and_brought_back(
        self, owner_client, org, default_ws
    ):
        member = _make_user(
            org, "plain_member@example.com", "Member", Level.MEMBER, default_ws
        )
        assert member.organization_role != OrganizationRoles.OWNER

        _deactivate_by_org(owner_client, member)

        assert member.is_active is False
        assert member.deactivation_source == str(org.id)
        assert not _has_active_membership(member, org)

        resp = _reactivate(owner_client, member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        member.refresh_from_db()
        assert member.is_active is True
        assert member.deactivation_source is None
        assert _has_active_membership(member, org)


@pytest.fixture
def inviting_org_client(db, former_member):
    """An owner of another organization, in which ``former_member`` has no
    membership yet."""
    inviting_org = Organization.objects.create(name="Inviting Org")
    inviting_owner = _make_user(
        inviting_org, "inviting_owner@example.com", "Owner", Level.OWNER
    )
    inviting_ws = Workspace.objects.create(
        name="Inviting Default",
        organization=inviting_org,
        is_default=True,
        is_active=True,
        created_by=inviting_owner,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=inviting_owner,
        workspace=inviting_ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    client = _make_client(inviting_owner, inviting_ws)
    yield client, inviting_org, inviting_ws
    client.stop_workspace_injection()


def _has_current_membership(account, organization):
    """Whether the account has a membership here that is not soft-deleted."""
    return (
        OrganizationMembership.all_objects.filter(
            user=account, organization=organization, deleted=False
        ).exists()
        or WorkspaceMembership.all_objects.filter(
            user=account, workspace__organization=organization, deleted=False
        ).exists()
    )


def _membership_states(account, organization):
    """The account's org and workspace membership rows here, with their
    active and deleted fields."""
    fields = ("id", "is_active", "deleted", "deleted_at")
    return (
        set(
            OrganizationMembership._base_manager.filter(
                user=account, organization=organization
            ).values_list(*fields)
        ),
        set(
            WorkspaceMembership._base_manager.filter(
                user=account, workspace__organization=organization
            ).values_list(*fields)
        ),
    )


@pytest.mark.django_db
class TestWaitingMembershipOfADeactivatedAccount:
    """A membership still waiting on an invite when another organization
    turned the account off is dropped with that invite, so it is never
    restored as if the user had been a member."""

    def _invite_then_turn_off(self, inviting, former_member, owner_client, org):
        client, inviting_org, inviting_ws = inviting
        resp = _invite_user(
            client, [former_member.email], Level.MEMBER, _member_access(inviting_ws)
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        waiting = OrganizationMembership.all_objects.get(
            user=former_member, organization=inviting_org, deleted=False
        )
        assert waiting.is_active is False
        invite = OrganizationInvite.objects.get(
            organization=inviting_org,
            target_email=former_member.email,
            status=InviteStatus.PENDING,
        )

        _deactivate_by_org(owner_client, former_member)
        assert former_member.is_active is False
        assert former_member.deactivation_source == str(org.id)
        return invite

    def _turn_back_on_then_refused_here(
        self, inviting, former_member, owner_client, org
    ):
        client, inviting_org, _ = inviting
        resp = _reactivate(owner_client, former_member)
        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert _has_active_membership(former_member, org)

        refused = _reactivate(client, former_member)

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        assert not _has_active_membership(former_member, inviting_org)
        assert not _has_current_membership(former_member, inviting_org)

    def test_cancelling_the_invite_drops_the_waiting_membership(
        self, inviting_org_client, former_member, owner_client, org
    ):
        client, inviting_org, _ = inviting_org_client
        invite = self._invite_then_turn_off(
            inviting_org_client, former_member, owner_client, org
        )

        resp = client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        assert not _has_current_membership(former_member, inviting_org)
        self._turn_back_on_then_refused_here(
            inviting_org_client, former_member, owner_client, org
        )

    def test_cancelling_the_invite_drops_an_active_leftover_workspace_row(
        self, inviting_org_client, former_member, owner_client, org
    ):
        client, inviting_org, inviting_ws = inviting_org_client
        invite = self._invite_then_turn_off(
            inviting_org_client, former_member, owner_client, org
        )
        # A workspace row here that another path left active.
        updated = WorkspaceMembership._base_manager.filter(
            user=former_member, workspace=inviting_ws, deleted=False
        ).update(is_active=True)
        assert updated == 1
        memberships_elsewhere = _membership_states(former_member, org)
        assert memberships_elsewhere[0] and memberships_elsewhere[1]

        resp = client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        row = WorkspaceMembership._base_manager.get(
            user=former_member, workspace=inviting_ws
        )
        assert row.is_active is False
        assert row.deleted is True
        assert row.deleted_at is not None
        assert not _has_current_membership(former_member, inviting_org)
        assert _membership_states(former_member, org) == memberships_elsewhere

    def test_a_refused_reactivate_drops_an_active_leftover_workspace_row(
        self, inviting_org_client, former_member, owner_client, org, default_ws
    ):
        client, inviting_org, inviting_ws = inviting_org_client
        self._invite_then_turn_off(
            inviting_org_client, former_member, owner_client, org
        )
        # A workspace row here that another path left active.
        updated = WorkspaceMembership._base_manager.filter(
            user=former_member, workspace=inviting_ws, deleted=False
        ).update(is_active=True)
        assert updated == 1
        memberships_elsewhere = _membership_states(former_member, org)

        refused = _reactivate(client, former_member)

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        row = WorkspaceMembership._base_manager.get(
            user=former_member, workspace=inviting_ws
        )
        assert row.is_active is False
        assert row.deleted is True
        assert row.deleted_at is not None
        assert not _has_current_membership(former_member, inviting_org)
        assert _membership_states(former_member, org) == memberships_elsewhere

        # Turned back on by the organization that turned it off, the account
        # still cannot list the users of the organization that invited it,
        # and that organization's user list does not show it.
        resp = _reactivate(owner_client, former_member)
        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        users_url = f"/model-hub/organizations/{inviting_org.id}/users/"
        member_client = _make_client(former_member, default_ws)
        try:
            listing = member_client.get(users_url)
        finally:
            member_client.stop_workspace_injection()
        assert listing.status_code == status.HTTP_404_NOT_FOUND

        admin_listing = client.get(users_url)
        assert admin_listing.status_code == status.HTTP_200_OK, admin_listing.content
        payload = admin_listing.json()
        listed = payload.get("results", payload)
        assert str(former_member.id) not in {str(entry["id"]) for entry in listed}

    def test_a_refused_reactivate_drops_the_waiting_membership(
        self, inviting_org_client, former_member, owner_client, org
    ):
        client, inviting_org, _ = inviting_org_client
        invite = self._invite_then_turn_off(
            inviting_org_client, former_member, owner_client, org
        )

        refused = _reactivate(client, former_member)

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.deactivation_source == str(org.id)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        assert not _has_current_membership(former_member, inviting_org)
        self._turn_back_on_then_refused_here(
            inviting_org_client, former_member, owner_client, org
        )


def _other_org_membership(account, name, is_active):
    other_org = Organization.objects.create(name=name)
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=account,
        organization=other_org,
        defaults={"role": "Member", "level": Level.MEMBER, "is_active": is_active},
    )
    return other_org


@pytest.mark.django_db
class TestReactivateAnAccountWithNoRecordedSource:
    """An account turned off before deactivation sources were recorded comes
    back through Reactivate only with ACCOUNT_REACTIVATE_UNSOURCED on, and
    only for the organization holding its only membership. One turned off by
    staff never does."""

    def _assert_refused(self, owner_client, org, default_ws, account):
        still_active = _make_user(
            org, "unsourced_active@example.com", "Member", Level.MEMBER, default_ws
        )
        no_deactivated_membership = _observed(_reactivate(owner_client, still_active))

        refused = _observed(_reactivate(owner_client, account))

        assert refused == no_deactivated_membership
        assert refused[0] == status.HTTP_400_BAD_REQUEST
        account.refresh_from_db()
        assert account.is_active is False
        assert not _has_active_membership(account, org)
        # Its membership in its own organization is kept.
        assert _has_current_membership(account, org)

    def test_refused_with_the_setting_off(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        deactivate(former_member, org)

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=False):
            self._assert_refused(owner_client, org, default_ws, former_member)

        assert former_member.deactivation_source is None

    def test_refused_with_the_setting_at_its_default(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        # No override: the setting is off unless the environment turns it on.
        deactivate(former_member, org)

        self._assert_refused(owner_client, org, default_ws, former_member)

        assert former_member.deactivation_source is None

    @pytest.mark.parametrize("unsourced_on", [False, True])
    def test_an_invitee_never_active_is_not_turned_on(
        self, unsourced_on, owner, owner_client, org, default_ws
    ):
        # Invited and never active: no stamp, no sign-in, no invite pending,
        # and an inactive membership here that is kept.
        invitee = User.objects.create_user(
            email="never_active_member@test.com",
            password="pass123",
            name="Never Active",
            organization=org,
            invited_by=owner,
            is_active=False,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=invitee,
            organization=org,
            defaults={"role": "Member", "level": Level.MEMBER, "is_active": False},
        )
        OrganizationMembership.all_objects.filter(
            user=invitee, organization=org
        ).update(is_active=False)
        invitee.refresh_from_db()
        assert invitee.ever_activated is False
        assert invitee.deactivation_source is None

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=unsourced_on):
            self._assert_refused(owner_client, org, default_ws, invitee)

        assert invitee.activated_at is None

    def test_turned_back_on_by_its_only_organization(
        self, former_member, deactivate, owner, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        invite = _pending_invite(org, owner, default_ws, former_member.email)

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=True):
            resp = _reactivate(owner_client, former_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert former_member.deactivation_source is None
        assert _has_active_membership(former_member, org)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    def test_an_account_off_before_activation_stamps_is_turned_back_on(
        self, pre_stamp_member, owner_client, org
    ):
        assert pre_stamp_member.deactivation_source is None

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=True):
            resp = _reactivate(owner_client, pre_stamp_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        pre_stamp_member.refresh_from_db()
        assert pre_stamp_member.is_active is True
        assert pre_stamp_member.activated_at is not None
        assert _has_active_membership(pre_stamp_member, org)

    def test_refused_with_a_deactivated_membership_in_another_organization(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        other_org = _other_org_membership(
            former_member, "Unsourced Inactive Org", is_active=False
        )
        deactivate(former_member, org)

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=True):
            self._assert_refused(owner_client, org, default_ws, former_member)

        assert former_member.deactivation_source is None
        assert _has_current_membership(former_member, other_org)

    def test_refused_with_an_active_membership_in_another_organization(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        other_org = _other_org_membership(
            former_member, "Unsourced Active Org", is_active=True
        )
        deactivate(former_member, org)

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=True):
            self._assert_refused(owner_client, org, default_ws, former_member)

        assert former_member.deactivation_source is None
        assert OrganizationMembership.all_objects.filter(
            user=former_member, organization=other_org, is_active=True
        ).exists()

    def test_refused_when_the_account_belongs_to_another_organization(
        self, former_member, deactivate, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        home_org = Organization.objects.create(name="Unsourced Home Org")
        User.objects.filter(pk=former_member.pk).update(organization=home_org)

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=True):
            self._assert_refused(owner_client, org, default_ws, former_member)

        assert former_member.deactivation_source is None

    @pytest.mark.parametrize("unsourced_on", [False, True])
    def test_account_turned_off_in_the_admin_is_refused_by_its_only_organization(
        self, unsourced_on, former_member, owner_client, org, default_ws
    ):
        _turn_off_in_admin(former_member)
        assert former_member.is_active is False
        assert former_member.deactivation_source == DEACTIVATION_SOURCE_STAFF
        # Not the last owner, so the deactivate endpoint goes ahead. Set after
        # the admin save, which writes the whole row.
        User.objects.filter(pk=former_member.pk).update(
            organization_role=OrganizationRoles.MEMBER
        )
        # The organization then turns the member off too: the memberships go
        # inactive and the recorded source stays.
        _deactivate_by_org(owner_client, former_member)
        assert former_member.deactivation_source == DEACTIVATION_SOURCE_STAFF
        assert not _has_active_membership(former_member, org)
        other_memberships = OrganizationMembership.all_objects.filter(
            user=former_member, deleted=False
        ).exclude(organization=org)
        assert not other_memberships.exists()

        with override_settings(ACCOUNT_REACTIVATE_UNSOURCED=unsourced_on):
            self._assert_refused(owner_client, org, default_ws, former_member)

        assert former_member.deactivation_source == DEACTIVATION_SOURCE_STAFF


def _workspace_invite(client, email, workspace):
    return client.post(
        WORKSPACE_INVITE_URL,
        {
            "emails": [email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "workspace_ids": [str(workspace.id)],
            "select_all": False,
        },
        format="json",
    )


@pytest.mark.django_db
class TestWorkspaceInviteOfADeactivatedAccount:
    """The workspace invite gives a deactivated account no membership, so
    Reactivate still finds the one it turns back on."""

    def test_refused_and_reactivate_still_brings_it_back(
        self, former_member, owner_client, org, default_ws
    ):
        still_active = _make_user(
            org, "ws_invite_active@example.com", "Member", Level.MEMBER, default_ws
        )
        _deactivate_by_org(owner_client, former_member)
        assert former_member.deactivation_source == str(org.id)

        allowed = _workspace_invite(owner_client, still_active.email, default_ws)
        refused = _workspace_invite(owner_client, former_member.email, default_ws)

        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(refused.json())
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.deactivation_source == str(org.id)
        assert not _has_active_membership(former_member, org)

        resp = _reactivate(owner_client, former_member)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert former_member.deactivation_source is None
        assert _has_active_membership(former_member, org)


@pytest.mark.django_db
class TestInvitingAnAccountTurnedOffElsewhere:
    """Another organization inviting an account turned off elsewhere gets the
    same uniform invited response as an unknown address, and nothing is
    created or sent for that account."""

    def test_refused_with_nothing_created_or_sent(
        self, inviting_org_client, former_member, owner_client, org
    ):
        client, inviting_org, inviting_ws = inviting_org_client
        _deactivate_by_org(owner_client, former_member)
        assert former_member.deactivation_source == str(org.id)
        access = _member_access(inviting_ws)

        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resp = _invite_user(client, [former_member.email], Level.MEMBER, access)

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["result"] == {"invited": [former_member.email]}
        mail.assert_not_called()
        assert not OrganizationInvite.objects.filter(
            organization=inviting_org, target_email__iexact=former_member.email
        ).exists()
        assert not _has_current_membership(former_member, inviting_org)
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert former_member.deactivation_source == str(org.id)

    def test_a_batch_with_that_address_creates_nothing(
        self, inviting_org_client, former_member, owner_client
    ):
        client, inviting_org, inviting_ws = inviting_org_client
        _deactivate_by_org(owner_client, former_member)
        fresh = "batch_fresh@example.com"
        emails = [fresh, former_member.email]

        with (
            patch("accounts.utils.email_helper") as mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resp = _invite_user(
                client, emails, Level.MEMBER, _member_access(inviting_ws)
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert set(resp.data["result"]["invited"]) == set(emails)
        assert mail.call_count == 1
        assert User.objects.filter(email=fresh).exists()
        assert OrganizationInvite.objects.filter(
            organization=inviting_org, target_email=fresh, status=InviteStatus.PENDING
        ).exists()
        assert not OrganizationInvite.objects.filter(
            organization=inviting_org, target_email__iexact=former_member.email
        ).exists()

    def test_a_normal_address_is_still_invited(
        self, inviting_org_client, former_member, owner_client
    ):
        client, inviting_org, inviting_ws = inviting_org_client
        _deactivate_by_org(owner_client, former_member)
        fresh = "elsewhere_fresh@example.com"

        resp = _invite_user(client, [fresh], Level.MEMBER, _member_access(inviting_ws))

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.data["result"]["invited"] == [fresh]
        assert OrganizationInvite.objects.filter(
            organization=inviting_org, target_email=fresh, status=InviteStatus.PENDING
        ).exists()


def _within_a_minute_of_now(moment):
    return abs(timezone.now() - moment) < timedelta(minutes=1)


@pytest.mark.django_db
class TestReinviteRefreshesPendingExpiry:
    """Inviting an address that still has a pending invite gives the new email
    a full validity period."""

    def test_invite_endpoint_refreshes_a_pending_invite(
        self, owner_client, owner, org, default_ws
    ):
        email = "reinvite_pending@example.com"
        invite = _pending_invite(
            org, owner, default_ws, email, timezone.now() - timedelta(days=30)
        )
        assert invite.is_expired is True

        resp = _invite_user(
            owner_client, [email], Level.MEMBER, _member_access(default_ws)
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        invite.refresh_from_db()
        assert _within_a_minute_of_now(invite.created_at)
        assert invite.is_expired is False
        assert (
            OrganizationInvite.objects.filter(
                organization=org, target_email=email, status=InviteStatus.PENDING
            ).count()
            == 1
        )

    def test_persist_pending_org_invite_refreshes_on_second_call(
        self, org, owner, default_ws
    ):
        email = "persist_twice@example.com"
        first = persist_pending_org_invite(
            org, email, "Member", "Workspace Member", [default_ws], owner
        )
        first.created_at = timezone.now() - timedelta(days=30)
        first.save(update_fields=["created_at"])

        second = persist_pending_org_invite(
            org, email, "Member", "Workspace Member", [default_ws], owner
        )

        assert second.pk == first.pk
        second.refresh_from_db()
        assert _within_a_minute_of_now(second.created_at)
        assert second.is_expired is False

    def test_first_invite_is_fresh_and_other_email_is_unaffected(
        self, owner_client, owner, org, default_ws
    ):
        other = "reinvite_other@example.com"
        fresh = "reinvite_first@example.com"
        old = timezone.now() - timedelta(days=30)
        other_invite = _pending_invite(org, owner, default_ws, other, old)

        resp = _invite_user(
            owner_client, [fresh], Level.MEMBER, _member_access(default_ws)
        )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        created = OrganizationInvite.objects.get(
            organization=org, target_email=fresh, status=InviteStatus.PENDING
        )
        assert _within_a_minute_of_now(created.created_at)
        other_invite.refresh_from_db()
        assert abs(other_invite.created_at - old) < timedelta(seconds=1)
        assert other_invite.is_expired is True


# ── Bulk resend sends a link only to an account waiting on its invite ──

BULK_RESENT_MESSAGE = "Invitation email has been resent."


def _bulk_resend(client, accounts):
    with patch("accounts.views.signup.email_helper") as mail:
        resp = client.post(
            BULK_RESEND_URL,
            {"user_ids": [str(account.id) for account in accounts]},
            format="json",
        )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return resp.json(), mail


def _resent_answer(accounts):
    return [
        {"user_id": str(account.id), "message": BULK_RESENT_MESSAGE}
        for account in accounts
    ]


def _invitee(client, workspace, email):
    """An account invited through the org invite and still waiting on it."""
    resp = _invite_user(client, [email], Level.MEMBER, _member_access(workspace))
    assert resp.status_code == status.HTTP_200_OK, resp.content
    invitee = User.objects.get(email=email)
    assert invitee.is_active is False
    assert invitee.is_deactivated is False
    return invitee


def _withdraw_invites(organization, account):
    OrganizationInvite.objects.filter(
        organization=organization, target_email__iexact=account.email
    ).update(status=InviteStatus.CANCELLED)


@pytest.mark.django_db
class TestBulkResendReachesOnlyWaitingInvitees:
    """The bulk resend follows the per-member resend rule: only an account
    still waiting on a pending invite is sent a link. A deactivated or active
    account, or one without a pending invite, is sent nothing and gets the
    same answer."""

    def test_waiting_invitee_is_sent_a_working_link(
        self, owner_client, org, default_ws
    ):
        invitee = _invitee(owner_client, default_ws, "bulk_waiting@example.com")

        body, mail = _bulk_resend(owner_client, [invitee])

        assert body == _resent_answer([invitee])
        mail.assert_called_once()
        _subject, template, context, recipients = mail.call_args.args
        assert template == "member_invite.html"
        assert recipients == [invitee.email]
        link = f"/accounts/accept-invitation/{context['uid']}/{context['token']}/"
        assert _anonymous().get(link).status_code == status.HTTP_200_OK

    def test_active_member_with_a_pending_invite_is_sent_nothing(
        self, former_member, owner, owner_client, org, default_ws
    ):
        # The member accepted an invite earlier. Another one, since expired,
        # is still pending for the address.
        invite = _pending_invite(
            org,
            owner,
            default_ws,
            former_member.email,
            created_at=timezone.now() - timedelta(days=30),
        )
        password = former_member.password

        body, mail = _bulk_resend(owner_client, [former_member])

        assert body == _resent_answer([former_member])
        mail.assert_not_called()
        former_member.refresh_from_db()
        assert former_member.is_active is True
        assert former_member.password == password
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.effective_status == "Expired"

    def test_invitee_without_a_pending_invite_is_sent_nothing(
        self, owner_client, org, default_ws
    ):
        invitee = _invitee(owner_client, default_ws, "bulk_withdrawn@example.com")
        _withdraw_invites(org, invitee)

        body, mail = _bulk_resend(owner_client, [invitee])

        assert body == _resent_answer([invitee])
        mail.assert_not_called()
        invitee.refresh_from_db()
        assert invitee.is_active is False

    def test_a_mixed_batch_gets_one_answer_and_mails_only_the_invitee(
        self, former_member, deactivate, owner, owner_client, org, default_ws
    ):
        deactivate(former_member, org)
        active = _make_user(
            org, "bulk_active@example.com", "Member", Level.MEMBER, default_ws
        )
        # A pending invite for each, so each is held back by its own state.
        for account in (former_member, active):
            _pending_invite(org, owner, default_ws, account.email)
        withdrawn = _invitee(owner_client, default_ws, "bulk_gone@example.com")
        _withdraw_invites(org, withdrawn)
        waiting = _invitee(owner_client, default_ws, "bulk_next@example.com")
        batch = [former_member, active, withdrawn, waiting]

        body, mail = _bulk_resend(owner_client, batch)

        assert body == _resent_answer(batch)
        mail.assert_called_once()
        assert mail.call_args.args[3] == [waiting.email]
        former_member.refresh_from_db()
        assert former_member.is_active is False
        assert not _has_active_membership(former_member, org)


@pytest.mark.django_db
class TestInviteLinkCannotSetAnActiveAccountsPassword:
    """An invite link never sets an active account's password, even with a
    pending invite for its address and a correctly minted token. GET and POST
    get the invalid link answer and the password stays as it was."""

    def test_active_account_link_is_refused(self, owner, org, default_ws):
        active = _make_user(
            org, "active_link@example.com", "Member", Level.MEMBER, default_ws
        )
        _pending_invite(org, owner, default_ws, active.email)
        password = active.password
        url = _accept_url(active, invite_token_generator.make_token(active))
        client = _anonymous()

        refused = client.get(url)
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert client.get(_accept_url(active, NOT_A_LINK)).json() == refused.json()

        response = client.post(url, ACCEPT_BODY, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == refused.json()

        active.refresh_from_db()
        assert active.is_active is True
        assert active.password == password
        assert not active.check_password(NEW_PASSWORD)
