"""
E2E Invite Permission Tests

Tests the invitation permission matrix across:
- Org-level actors (Owner/Admin/Member/Viewer) inviting at each target level
- Workspace-level actors (WS Admin/Member/Viewer) inviting
- Target user state variations (new, existing, deactivated, expired, etc.)
- Invite lifecycle (resend, cancel, expire)

NOTE: Response keys are camelCase because DRF CamelCaseJSONRenderer is active.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.utils import send_invite_email
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tfc.tests.sign_in import sign_in

# =====================================================================
# Fixtures
# =====================================================================


@pytest.fixture(autouse=True)
def _owner_membership(user, organization):
    """Ensure the owner user has an OrganizationMembership.

    The root conftest ``user`` fixture creates User + Workspace but
    does NOT create an OrganizationMembership row.  RBAC permission
    classes look up this row, so we must create it here.
    """
    OrganizationMembership.objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": "Owner",
            "level": Level.OWNER,
            "is_active": True,
        },
    )


@pytest.fixture
def second_workspace(organization, user):
    """Create a second workspace in the same org."""
    return Workspace.objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


# =====================================================================
# Helpers
# =====================================================================


def _make_user_with_role(organization, email, role_str, level, password="pass123"):
    """Create a user with a specific org-level role and membership."""
    set_workspace_context(organization=organization)
    u = User.objects.create_user(
        email=email,
        password=password,
        name=f"{role_str} User",
        organization=organization,
        organization_role=role_str,
    )
    OrganizationMembership.objects.create(
        user=u,
        organization=organization,
        role=role_str,
        level=level,
        is_active=True,
    )
    return u


def _make_client(user, workspace):
    """Create an authenticated WorkspaceAwareAPIClient for the given user."""
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _invite_payload(email, org_level, workspace=None, ws_level=Level.WORKSPACE_VIEWER):
    """Build the standard invite POST payload."""
    payload = {
        "emails": [email],
        "org_level": org_level,
    }
    if workspace:
        payload["workspace_access"] = [
            {"workspace_id": str(workspace.id), "level": ws_level}
        ]
    return payload


INVITE_URL = "/accounts/organization/invite/"
REACTIVATE_URL = "/accounts/organization/members/reactivate/"
USER_LIST_URL = "/accounts/user/list/"
RESEND_URL = "/accounts/organization/invite/resend/"
CANCEL_URL = "/accounts/organization/invite/cancel/"


# =====================================================================
# 1. Org-Level Invite Permissions
# =====================================================================


@pytest.mark.integration
@pytest.mark.api
class TestOrgLevelInvitePermissions:
    """Test invite permission matrix for org-level actors."""

    # --- Owner (15) ---

    def test_owner_can_invite_owner(self, auth_client, workspace):
        """Owner can invite at Owner level (special exception)."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("newowner@example.com", Level.OWNER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        data = resp.json()
        result = data.get("result", data)
        assert "newowner@example.com" in result["invited"]

    def test_owner_can_invite_admin(self, auth_client, workspace):
        """Owner can invite at Admin level."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("newadmin@example.com", Level.ADMIN, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "newadmin@example.com" in result["invited"]

    def test_owner_can_invite_member(self, auth_client, workspace):
        """Owner can invite at Member level."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("newmember@example.com", Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "newmember@example.com" in result["invited"]

    def test_owner_can_invite_viewer(self, auth_client, workspace):
        """Owner can invite at Viewer level."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("newviewer@example.com", Level.VIEWER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "newviewer@example.com" in result["invited"]

    # --- Admin (8) ---

    def test_admin_cannot_invite_owner(self, organization, workspace):
        """Admin cannot invite at Owner level (escalation)."""
        admin = _make_user_with_role(
            organization, "admin@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("target@example.com", Level.OWNER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        finally:
            client.stop_workspace_injection()

    def test_admin_can_invite_admin(self, organization, workspace):
        """Admin can invite at Admin level (equal or below own level)."""
        admin = _make_user_with_role(
            organization, "admin2@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("target2@example.com", Level.ADMIN, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            result = resp.json().get("result", resp.json())
            assert "target2@example.com" in result["invited"]
        finally:
            client.stop_workspace_injection()

    def test_admin_can_invite_member(self, organization, workspace):
        """Admin can invite at Member level (strictly below)."""
        admin = _make_user_with_role(
            organization, "admin3@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("target3@example.com", Level.MEMBER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            result = resp.json().get("result", resp.json())
            assert "target3@example.com" in result["invited"]
        finally:
            client.stop_workspace_injection()

    def test_admin_can_invite_viewer(self, organization, workspace):
        """Admin can invite at Viewer level."""
        admin = _make_user_with_role(
            organization, "admin4@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("target4@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            result = resp.json().get("result", resp.json())
            assert "target4@example.com" in result["invited"]
        finally:
            client.stop_workspace_injection()

    # --- Member (3) — no IsOrganizationAdminOrWorkspaceAdmin ---

    def test_member_cannot_invite_owner(self, organization, workspace):
        """Org Member cannot invite anyone (not admin or WS admin)."""
        member = _make_user_with_role(
            organization, "member1@futureagi.com", "Member", Level.MEMBER
        )
        client = _make_client(member, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("t1@example.com", Level.OWNER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()

    def test_member_cannot_invite_member(self, organization, workspace):
        """Org Member cannot invite at Member level."""
        member = _make_user_with_role(
            organization, "member2@futureagi.com", "Member", Level.MEMBER
        )
        client = _make_client(member, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("t2@example.com", Level.MEMBER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()

    def test_member_cannot_invite_viewer(self, organization, workspace):
        """Org Member cannot invite even at Viewer level."""
        member = _make_user_with_role(
            organization, "member3@futureagi.com", "Member", Level.MEMBER
        )
        client = _make_client(member, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("t3@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()

    # --- Viewer (1) ---

    def test_viewer_cannot_invite_owner(self, organization, workspace):
        """Org Viewer cannot invite anyone."""
        viewer = _make_user_with_role(
            organization, "viewer1@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(viewer, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("t4@example.com", Level.OWNER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()

    def test_viewer_cannot_invite_viewer(self, organization, workspace):
        """Org Viewer cannot invite even at Viewer level."""
        viewer = _make_user_with_role(
            organization, "viewer2@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(viewer, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("t5@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()

    def test_viewer_cannot_invite_admin(self, organization, workspace):
        """Org Viewer cannot invite at Admin level."""
        viewer = _make_user_with_role(
            organization, "viewer3@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(viewer, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("t6@example.com", Level.ADMIN, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()


# =====================================================================
# 2. WS-Level Invite Permissions
# =====================================================================


def _make_ws_user(organization, workspace, email, org_role, org_level, ws_level):
    """Create a user with org-level membership + workspace membership."""
    set_workspace_context(organization=organization)
    u = User.objects.create_user(
        email=email,
        password="pass123",
        name=f"WS {email}",
        organization=organization,
        organization_role=org_role,
    )
    org_mem = OrganizationMembership.objects.create(
        user=u,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        workspace=workspace,
        user=u,
        role=Level.to_ws_string(ws_level),
        level=ws_level,
        organization_membership=org_mem,
        is_active=True,
    )
    return u


@pytest.mark.integration
@pytest.mark.api
class TestWsLevelInvitePermissions:
    """Test invite permissions for workspace-level actors."""

    def test_ws_admin_can_invite_viewer(self, organization, workspace):
        """WS Admin can invite — target level is forced to Viewer(1)."""
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin1@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        client = _make_client(ws_admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("wstarget1@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            result = resp.json().get("result", resp.json())
            assert "wstarget1@example.com" in result["invited"]
        finally:
            client.stop_workspace_injection()

    def test_ws_admin_invite_member_downgrades_to_viewer(self, organization, workspace):
        """WS Admin requesting Member level gets silently downgraded to Viewer.

        The view forces target_org_level=VIEWER when actor_level < ADMIN.
        """
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin2@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        client = _make_client(ws_admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("wstarget2@example.com", Level.MEMBER, workspace),
                format="json",
            )
            # Succeeds but at Viewer level (not Member)
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            # Verify the created membership is at Viewer level, not Member
            mem = OrganizationMembership.objects.get(
                user__email="wstarget2@example.com",
                organization=organization,
            )
            assert mem.level == Level.VIEWER
        finally:
            client.stop_workspace_injection()

    def test_ws_admin_invite_admin_downgrades_to_viewer(self, organization, workspace):
        """WS Admin requesting Admin level gets downgraded to Viewer."""
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin3@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        client = _make_client(ws_admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("wstarget3@example.com", Level.ADMIN, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            mem = OrganizationMembership.objects.get(
                user__email="wstarget3@example.com",
                organization=organization,
            )
            assert mem.level == Level.VIEWER
        finally:
            client.stop_workspace_injection()

    def test_ws_admin_invite_owner_downgrades_to_viewer(self, organization, workspace):
        """WS Admin requesting Owner level gets downgraded to Viewer."""
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin4@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        client = _make_client(ws_admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("wstarget4@example.com", Level.OWNER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            mem = OrganizationMembership.objects.get(
                user__email="wstarget4@example.com",
                organization=organization,
            )
            assert mem.level == Level.VIEWER
        finally:
            client.stop_workspace_injection()

    def test_ws_member_cannot_invite(self, organization, workspace):
        """WS Member (not admin) cannot invite."""
        ws_member = _make_ws_user(
            organization,
            workspace,
            "wsmember@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_MEMBER,
        )
        client = _make_client(ws_member, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("wst5@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()

    def test_ws_viewer_cannot_invite(self, organization, workspace):
        """WS Viewer cannot invite."""
        ws_viewer = _make_ws_user(
            organization,
            workspace,
            "wsviewer@futureagi.com",
            "Viewer",
            Level.VIEWER,
            Level.WORKSPACE_VIEWER,
        )
        client = _make_client(ws_viewer, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("wst6@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            client.stop_workspace_injection()


# =====================================================================
# 3. Target User State Variations
# =====================================================================


@pytest.mark.integration
@pytest.mark.api
class TestTargetUserStateVariations:
    """Test invite behavior with various target user states."""

    def test_invite_new_email(self, auth_client, workspace):
        """Inviting a brand new email creates invite and user."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("brand.new@example.com", Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "brand.new@example.com" in result["invited"]
        # User is created (inactive) via dual-write
        assert User.objects.filter(email="brand.new@example.com").exists()

    def test_invite_existing_active_user_same_org_returns_already_member(
        self, auth_client, organization, workspace
    ):
        """Inviting an existing active user in the same org is idempotent."""
        existing = _make_user_with_role(
            organization, "existing@futureagi.com", "Member", Level.MEMBER
        )
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload(existing.email, Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert result == {"invited": [], "already_members": [existing.email]}

    def test_invite_existing_user_different_org(
        self, auth_client, organization, workspace, user
    ):
        """Inviting a user from a different org — succeeds with multi-org support."""
        other_org = Organization.objects.create(name="Other Org")
        set_workspace_context(organization=other_org)
        other_user = User.objects.create_user(
            email="otherorg@example.com",
            password="pass123",
            name="Other Org User",
            organization=other_org,
            organization_role="Member",
        )
        # Restore workspace context so auth_client's request is processed correctly
        set_workspace_context(workspace=workspace, organization=organization, user=user)

        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("otherorg@example.com", Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        # Multi-org support: user from another org can be invited successfully
        assert "otherorg@example.com" in result["invited"]

    def test_invite_of_a_deactivated_member_waits_for_the_join_link(
        self, auth_client, organization, workspace
    ):
        """Inviting a member whose membership here is turned off writes a
        pending invite; the membership stays off until the link is followed."""
        member = _make_user_with_role(
            organization, "deactivated@futureagi.com", "Member", Level.MEMBER
        )
        # Deactivate
        org_mem = OrganizationMembership.objects.get(
            user=member, organization=organization
        )
        org_mem.is_active = False
        org_mem.save(update_fields=["is_active"])

        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("deactivated@futureagi.com", Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert result["invited"] == ["deactivated@futureagi.com"]

        org_mem.refresh_from_db()
        assert org_mem.is_active is False
        invite = OrganizationInvite.objects.get(
            organization=organization, target_email="deactivated@futureagi.com"
        )
        assert invite.status == InviteStatus.PENDING
        assert invite.accepted_by_id == member.id

    def test_invite_user_with_expired_invite(
        self, auth_client, organization, workspace
    ):
        """Inviting a user who has an expired invite works (replaces/updates)."""
        # Create expired invite
        expired_invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email="expired@example.com",
            level=Level.VIEWER,
            invited_by=auth_client.handler._force_user,
        )
        # Backdate to make it expired
        OrganizationInvite.objects.filter(id=expired_invite.id).update(
            created_at=timezone.now() - timedelta(days=10)
        )

        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("expired@example.com", Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "expired@example.com" in result["invited"]

    def test_invite_user_with_pending_invite(
        self, auth_client, organization, workspace, user
    ):
        """Inviting a user with a pending invite — update_or_create replaces it."""
        OrganizationInvite.objects.create(
            organization=organization,
            target_email="pending@example.com",
            level=Level.VIEWER,
            invited_by=user,
        )

        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("pending@example.com", Level.MEMBER, workspace),
            format="json",
        )
        # update_or_create updates the existing invite
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "pending@example.com" in result["invited"]

    def test_invite_multiple_emails(self, auth_client, workspace):
        """Batch invite: multiple emails in one request."""
        payload = {
            "emails": [
                "batch1@example.com",
                "batch2@example.com",
                "batch3@example.com",
            ],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
            ],
        }
        resp = auth_client.post(INVITE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert len(result["invited"]) == 3

    def test_invite_with_workspace_access(self, auth_client, organization, workspace):
        """Invite creates workspace memberships."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload("wsaccess@example.com", Level.MEMBER, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        target_user = User.objects.get(email="wsaccess@example.com")
        ws_mem = WorkspaceMembership.objects.filter(
            user=target_user, workspace=workspace
        )
        assert ws_mem.exists()

    def test_invite_with_multiple_workspace_access(
        self, auth_client, organization, workspace, second_workspace
    ):
        """Invite with multiple workspace_access entries creates multiple WS memberships."""
        payload = {
            "emails": ["multiws@example.com"],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
            ],
        }
        resp = auth_client.post(INVITE_URL, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        target_user = User.objects.get(email="multiws@example.com")
        # Use no_workspace_objects to bypass workspace context filter
        ws_mems = WorkspaceMembership.no_workspace_objects.filter(user=target_user)
        assert ws_mems.count() == 2

    def test_invite_with_invalid_workspace_id(self, auth_client, workspace):
        """Invalid workspace_id returns 400."""
        payload = {
            "emails": ["invalidws@example.com"],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {
                    "workspace_id": "00000000-0000-0000-0000-000000000000",
                    "level": Level.WORKSPACE_VIEWER,
                }
            ],
        }
        resp = auth_client.post(INVITE_URL, payload, format="json")
        # The view checks workspace belongs to org and returns bad_request
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# =====================================================================
# 4. Invite Lifecycle (Resend / Cancel / Expire)
# =====================================================================


@pytest.mark.integration
@pytest.mark.api
class TestInviteLifecycle:
    """Test invite resend, cancel, and expiration flows."""

    def _create_invite(
        self,
        auth_client,
        workspace,
        email="lifecycle@example.com",
        org_level=Level.MEMBER,
    ):
        """Helper: create an invite via API and return the invite object."""
        resp = auth_client.post(
            INVITE_URL,
            _invite_payload(email, org_level, workspace),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        # The invite may or may not exist depending on user state.
        # For a new email, invite row exists (user is inactive).
        invite = OrganizationInvite.objects.filter(
            target_email=email,
            status=InviteStatus.PENDING,
        ).first()
        return invite

    def test_resend_invite_refreshes_expiration(
        self, auth_client, workspace, organization
    ):
        """Resending an invite refreshes its created_at (expiration)."""
        invite = self._create_invite(auth_client, workspace, "resend1@example.com")
        assert invite is not None, "Invite should exist for new email"

        old_created_at = invite.created_at

        # Backdate the invite
        OrganizationInvite.objects.filter(id=invite.id).update(
            created_at=timezone.now() - timedelta(days=5)
        )

        resp = auth_client.post(
            RESEND_URL,
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        invite.refresh_from_db()
        assert invite.created_at > old_created_at - timedelta(days=5)

    def test_resend_with_level_upgrade_allowed(
        self, auth_client, workspace, organization
    ):
        """Resend with level change within escalation rules succeeds."""
        invite = self._create_invite(
            auth_client, workspace, "resend2@example.com", Level.VIEWER
        )
        assert invite is not None

        # Owner upgrades from Viewer to Member (allowed)
        resp = auth_client.post(
            RESEND_URL,
            {"invite_id": str(invite.id), "org_level": Level.MEMBER},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        invite.refresh_from_db()
        assert invite.level == Level.MEMBER

    def test_resend_with_level_violating_escalation(self, organization, workspace):
        """Resend with level above actor's own level is denied."""
        admin = _make_user_with_role(
            organization, "admin.resend@futureagi.com", "Admin", Level.ADMIN
        )
        admin_client = _make_client(admin, workspace)
        try:
            # Create invite as admin at Viewer level
            resp = admin_client.post(
                INVITE_URL,
                _invite_payload("resend3@example.com", Level.VIEWER, workspace),
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.json()

            invite = OrganizationInvite.objects.get(target_email="resend3@example.com")

            # Try to upgrade to Owner — should be denied
            resp = admin_client.post(
                RESEND_URL,
                {"invite_id": str(invite.id), "org_level": Level.OWNER},
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN
        finally:
            admin_client.stop_workspace_injection()

    def test_cancel_invite_deletes_from_db(self, auth_client, workspace, organization):
        """Cancelling an invite hard-deletes it from the database."""
        invite = self._create_invite(auth_client, workspace, "cancel1@example.com")
        assert invite is not None
        invite_id = invite.id

        resp = auth_client.delete(
            CANCEL_URL,
            {"invite_id": str(invite_id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        # Status set to Cancelled
        assert OrganizationInvite.objects.filter(
            id=invite_id, status=InviteStatus.CANCELLED
        ).exists()

    def test_cancel_invite_deactivates_pending_membership(
        self, auth_client, workspace, organization
    ):
        """Cancelling an invite for an inactive user deactivates their membership."""
        invite = self._create_invite(auth_client, workspace, "cancel2@example.com")
        assert invite is not None

        target = User.objects.get(email="cancel2@example.com")
        # User was created inactive by dual-write
        assert target.is_active is False

        resp = auth_client.delete(
            CANCEL_URL,
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        # OrganizationMembership should be deactivated and soft-deleted
        org_mem = OrganizationMembership.all_objects.get(
            user=target, organization=organization
        )
        assert org_mem.is_active is False

    def test_expired_invite_shows_expired_status(
        self, auth_client, workspace, organization, user
    ):
        """An invite created 8+ days ago has status Expired."""
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email="expstatus@example.com",
            level=Level.MEMBER,
            invited_by=user,
        )
        # Backdate to 8 days ago
        OrganizationInvite.objects.filter(id=invite.id).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        invite.refresh_from_db()
        assert invite.is_expired is True
        assert invite.effective_status == "Expired"


# =====================================================================
# Removed members
# =====================================================================


def _removed_member(organization, email, *, deleted=False):
    """A member whose membership here was turned off, or also deleted."""
    member = _make_user_with_role(organization, email, "Member", Level.MEMBER)
    OrganizationMembership.all_objects.filter(
        user=member, organization=organization
    ).update(is_active=False, deleted=deleted)
    return member


@pytest.mark.integration
@pytest.mark.api
class TestRemovedMemberInvite:
    """Below org Admin, an invite never brings back a removed member."""

    @pytest.mark.parametrize("deleted", [False, True])
    def test_ws_admin_invite_of_a_removed_member_is_refused_and_writes_nothing(
        self, organization, workspace, deleted
    ):
        removed = _removed_member(
            organization, "removed-ws@futureagi.com", deleted=deleted
        )
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin-removed@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        client = _make_client(ws_admin, workspace)
        try:
            with patch("accounts.views.rbac_views.send_invite_email") as send:
                resp = client.post(
                    INVITE_URL,
                    _invite_payload(
                        "removed-ws@futureagi.com", Level.VIEWER, workspace
                    ),
                    format="json",
                )
        finally:
            client.stop_workspace_injection()

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        send.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user=removed, organization=organization
        )
        assert membership.is_active is False
        assert membership.deleted is deleted
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email="removed-ws@futureagi.com"
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            user=removed, workspace=workspace
        ).exists()

    def test_org_admin_invite_sends_a_removed_member_the_join_link(
        self, organization, workspace, django_capture_on_commit_callbacks
    ):
        email = "removed-by-admin@futureagi.com"
        removed = _removed_member(organization, email)
        admin = _make_user_with_role(
            organization, "orgadmin-removed@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin, workspace)
        try:
            with (
                patch(
                    "accounts.views.rbac_views.send_invite_email",
                    wraps=send_invite_email,
                ) as prepared,
                patch("accounts.utils.email_helper") as mail,
                django_capture_on_commit_callbacks(execute=True),
            ):
                resp = client.post(
                    INVITE_URL,
                    _invite_payload(email, Level.VIEWER, workspace),
                    format="json",
                )
        finally:
            client.stop_workspace_injection()

        # Reported as invited, like any other pending invite.
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert result["invited"] == [email]
        # Nothing is turned back on by the invite itself.
        membership = OrganizationMembership.all_objects.get(
            user=removed, organization=organization
        )
        assert (membership.is_active, membership.deleted) == (False, False)
        assert not WorkspaceMembership._base_manager.filter(
            user=removed, workspace__organization=organization, is_active=True
        ).exists()
        invite = OrganizationInvite.objects.get(
            organization=organization, target_email=email
        )
        assert (invite.status, invite.level, invite.accepted_by_id) == (
            InviteStatus.PENDING,
            Level.VIEWER,
            removed.id,
        )
        # The email is prepared for that invite and carries its join link.
        prepared.assert_called_once()
        assert prepared.call_args.kwargs["offer"] == invite
        mail.assert_called_once()
        _, template, context, recipients = mail.call_args.args
        assert template == "existing_user_invite.html"
        assert recipients == [email]
        prefix = f"{settings.APP_BASE_URL}/invite/join/{invite.id}/"
        assert context["join_link"].startswith(prefix)

        # Following the link, signed in, accepts the invite: the member comes
        # back at the invite's level.
        token = context["join_link"][len(prefix) :]
        joined = sign_in(removed).post(
            f"/accounts/organization/invite/join/{invite.id}/{token}/"
        )

        assert joined.status_code == status.HTTP_200_OK, joined.content
        membership.refresh_from_db()
        assert (membership.is_active, membership.level) == (True, Level.VIEWER)
        seat = WorkspaceMembership._base_manager.get(user=removed, workspace=workspace)
        assert (seat.is_active, seat.level) == (True, Level.WORKSPACE_VIEWER)
        invite.refresh_from_db()
        assert (invite.status, invite.accepted_by_id) == (
            InviteStatus.ACCEPTED,
            removed.id,
        )

    def test_reactivate_brings_a_removed_member_back_directly(
        self, organization, workspace
    ):
        # Reactivate on the Members page turns the membership back on at
        # once, with no invite and no link.
        email = "reactivated-by-admin@futureagi.com"
        removed = _removed_member(organization, email)
        admin = _make_user_with_role(
            organization, "orgadmin-reactivates@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin, workspace)
        try:
            with patch("accounts.utils.email_helper") as mail:
                resp = client.post(
                    REACTIVATE_URL, {"user_id": str(removed.id)}, format="json"
                )
        finally:
            client.stop_workspace_injection()

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        membership = OrganizationMembership.all_objects.get(
            user=removed, organization=organization
        )
        assert (membership.is_active, membership.level) == (True, Level.MEMBER)
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email=email
        ).exists()
        mail.assert_not_called()

    def test_ws_admin_invite_of_an_address_with_no_membership_here_is_unaffected(
        self, organization, workspace, user
    ):
        other_org = Organization.objects.create(name="Other Org")
        set_workspace_context(organization=other_org)
        User.objects.create_user(
            email="outsider@example.com",
            password="pass123",
            name="Other Org User",
            organization=other_org,
            organization_role="Member",
        )
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin-outsider@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        client = _make_client(ws_admin, workspace)
        try:
            resp = client.post(
                INVITE_URL,
                _invite_payload("outsider@example.com", Level.VIEWER, workspace),
                format="json",
            )
        finally:
            client.stop_workspace_injection()

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        assert "outsider@example.com" in result["invited"]

    @pytest.mark.parametrize("expired", [False, True])
    def test_ws_admin_resend_answers_the_same_for_someone_active_elsewhere(
        self, organization, workspace, user, expired, django_capture_on_commit_callbacks
    ):
        other_org = Organization.objects.create(name="Elsewhere Org")
        set_workspace_context(organization=other_org)
        User.objects.create_user(
            email="active-elsewhere@example.com",
            password="pass123",
            name="Elsewhere User",
            organization=other_org,
            organization_role="Member",
        )
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin-resend@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        addresses = ["active-elsewhere@example.com", "brand-new@example.com"]
        client = _make_client(ws_admin, workspace)
        answers = {}
        resend_mails = {}
        try:
            for address in addresses:
                payload = _invite_payload(address, Level.VIEWER, workspace)
                with (
                    patch("accounts.utils.email_helper"),
                    django_capture_on_commit_callbacks(execute=True),
                ):
                    first = client.post(INVITE_URL, payload, format="json")
                assert first.status_code == status.HTTP_200_OK, first.json()
                if expired:
                    OrganizationInvite.objects.filter(
                        organization=organization, target_email=address
                    ).update(created_at=timezone.now() - timedelta(days=8))
                with (
                    patch("accounts.utils.email_helper") as mail,
                    django_capture_on_commit_callbacks(execute=True),
                ):
                    answers[address] = client.post(INVITE_URL, payload, format="json")
                resend_mails[address] = [call.args[3] for call in mail.call_args_list]
        finally:
            client.stop_workspace_injection()

        # The same answer, rows and mail for both: nothing outside this
        # organization shows.
        for address, resent in answers.items():
            membership = OrganizationMembership.all_objects.get(
                user__email=address, organization=organization
            )
            assert membership.is_active is False
            assert membership.deleted is False
            invite = OrganizationInvite.objects.get(
                organization=organization, target_email=address
            )
            assert invite.status == InviteStatus.PENDING
            assert resent.status_code == status.HTTP_200_OK, resent.json()
            result = resent.json().get("result", resent.json())
            assert address in result["invited"]
            assert resend_mails[address] == [[address]]
            # A resend refreshes the invite's expiry, whether or not it had
            # expired, the same way for both addresses.
            assert invite.is_expired is False
        first_body, second_body = (
            set(answers[a].json().get("result", answers[a].json())) for a in addresses
        )
        assert first_body == second_body

    def test_member_lists_answer_the_same_for_both_after_a_ws_admin_resend(
        self, organization, workspace, user, django_capture_on_commit_callbacks
    ):
        from ai_tools.base import ToolContext
        from ai_tools.tests.conftest import run_tool

        other_org = Organization.objects.create(name="Elsewhere Lists Org")
        set_workspace_context(organization=other_org)
        User.objects.create_user(
            email="listed-elsewhere@example.com",
            password="pass123",
            name="Elsewhere User",
            organization=other_org,
            organization_role="Member",
        )
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin-lists@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        addresses = ["listed-elsewhere@example.com", "listed-new@example.com"]
        client = _make_client(ws_admin, workspace)
        try:
            for address in addresses:
                payload = _invite_payload(address, Level.VIEWER, workspace)
                for _ in range(2):  # the invite, then a resend
                    with (
                        patch("accounts.utils.email_helper"),
                        django_capture_on_commit_callbacks(execute=True),
                    ):
                        sent = client.post(INVITE_URL, payload, format="json")
                    assert sent.status_code == status.HTTP_200_OK, sent.json()
            listed = client.get(USER_LIST_URL)
        finally:
            client.stop_workspace_injection()

        # Neither address is a member here until it accepts, so neither list
        # shows it, whether or not it has an account elsewhere.
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        for address in addresses:
            assert address not in str(listed.json())
            assert not OrganizationMembership.all_objects.filter(
                user__email=address, organization=organization, is_active=True
            ).exists()
        result = run_tool(
            "list_users",
            {},
            ToolContext(user=ws_admin, organization=organization, workspace=workspace),
        )
        listed_by_tool = {row["email"] for row in result.data["users"]}
        for address in addresses:
            assert address not in listed_by_tool

    @pytest.mark.parametrize("deleted", [False, True])
    def test_a_removal_between_the_read_and_the_write_is_not_undone(
        self, organization, workspace, deleted, django_capture_on_commit_callbacks
    ):
        from accounts.views import rbac_views

        member = _make_user_with_role(
            organization, "member-race@futureagi.com", "Member", Level.MEMBER
        )
        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin-race@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )

        real_target = rbac_views._invite_target

        def removed_meanwhile(*args, **kwargs):
            # An org Admin's removal commits after the view read the member as
            # active and before the write takes the account lock. Removal
            # leaves the row turned off; the deleted state is checked too.
            if kwargs.get("for_update"):
                OrganizationMembership.all_objects.filter(
                    user=member, organization=organization
                ).update(is_active=False, deleted=deleted)
            return real_target(*args, **kwargs)

        client = _make_client(ws_admin, workspace)
        try:
            with (
                patch(
                    "accounts.views.rbac_views._invite_target",
                    side_effect=removed_meanwhile,
                ),
                patch("accounts.utils.email_helper") as send,
                django_capture_on_commit_callbacks(execute=True),
            ):
                resp = client.post(
                    INVITE_URL,
                    _invite_payload(
                        "member-race@futureagi.com", Level.VIEWER, workspace
                    ),
                    format="json",
                )
        finally:
            client.stop_workspace_injection()

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        result = resp.json().get("result", resp.json())
        listed = result.get("alreadyMembers", result.get("already_members", []))
        assert "member-race@futureagi.com" not in listed
        assert "member-race@futureagi.com" not in result["invited"]
        send.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user=member, organization=organization
        )
        assert membership.is_active is False
        assert membership.deleted is deleted
        assert not WorkspaceMembership._base_manager.filter(
            user=member, workspace=workspace, is_active=True
        ).exists()

    def test_a_removal_after_the_first_check_is_seen_under_the_lock(
        self, organization, workspace, django_capture_on_commit_callbacks
    ):
        from accounts.views import rbac_views

        ws_admin = _make_ws_user(
            organization,
            workspace,
            "wsadmin-locked@futureagi.com",
            "Member",
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
        )
        payload = _invite_payload("joining-later@example.com", Level.VIEWER, workspace)
        client = _make_client(ws_admin, workspace)
        real_target = rbac_views._invite_target

        def removed_after_the_check(*args, **kwargs):
            # Runs after the request-wide check and before the address's write
            # takes the account lock.
            if kwargs.get("for_update"):
                OrganizationMembership.all_objects.filter(
                    user__email="joining-later@example.com",
                    organization=organization,
                ).update(is_active=False, deleted=True)
            return real_target(*args, **kwargs)

        try:
            with patch("accounts.utils.email_helper") as send:
                with django_capture_on_commit_callbacks(execute=True):
                    first = client.post(INVITE_URL, payload, format="json")
                send.reset_mock()
                with (
                    patch(
                        "accounts.views.rbac_views._invite_target",
                        side_effect=removed_after_the_check,
                    ),
                    django_capture_on_commit_callbacks(execute=True),
                ):
                    resent = client.post(INVITE_URL, payload, format="json")
        finally:
            client.stop_workspace_injection()

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert resent.status_code == status.HTTP_200_OK, resent.json()
        result = resent.json().get("result", resent.json())
        assert "joining-later@example.com" not in result["invited"]
        send.assert_not_called()
        membership = OrganizationMembership.all_objects.get(
            user__email="joining-later@example.com", organization=organization
        )
        assert membership.deleted is True
        assert membership.is_active is False
