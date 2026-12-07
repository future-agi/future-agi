"""
E2E tests for role updates and member removal in the Django RBAC system.

Covers:
- Org-level role updates (Owner, Admin, Member, Viewer actors)
- Workspace-level role updates
- Org member removal (permission matrix)
- Post-removal state verification
- Workspace member removal

"""

import threading
import time
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.tokens import default_token_generator
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services import member_role_service
from accounts.services.token_service import accept_pending_invites
from accounts.utils import generate_password
from accounts.views.rbac_views import InviteCreateAPIView
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tfc.permissions.utils import get_effective_workspace_level
from tfc.utils.error_codes import get_error_message

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _owner_membership(user, organization):
    """Ensure the owner user has an OrganizationMembership."""
    OrganizationMembership.objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": "Owner",
            "level": Level.OWNER,
            "is_active": True,
        },
    )


# Track WorkspaceAwareAPIClient instances created by _make_client so the
# autouse fixture below can tear down their injected APIView.initial patch
# after each test. Without this cleanup, the patch leaks into every
# subsequent test in the pytest process.
_created_clients: list = []


@pytest.fixture(autouse=True)
def _teardown_workspace_injection():
    yield
    while _created_clients:
        client = _created_clients.pop()
        try:
            client.stop_workspace_injection()
        except Exception:
            pass


def _make_user(organization, email, role_str, level, password="pass123"):
    """Create a user with the given org role and membership."""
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
    """Create an authenticated API client for the given user.

    The client is registered with ``_created_clients`` so the autouse
    teardown fixture can stop its injected ``APIView.initial`` patch after
    the test completes (otherwise the patch leaks process-wide and
    contaminates subsequent tests).
    """
    from conftest import WorkspaceAwareAPIClient

    c = WorkspaceAwareAPIClient()
    c.force_authenticate(user=user)
    c.set_workspace(workspace)
    _created_clients.append(c)
    return c


def _add_ws_membership(user, workspace, organization, ws_level):
    """Add a workspace membership for the user."""
    org_mem = OrganizationMembership.objects.get(
        user=user,
        organization=organization,
        is_active=True,
    )
    ws_mem, _ = WorkspaceMembership.objects.get_or_create(
        workspace=workspace,
        user=user,
        defaults={
            "role": Level.to_ws_string(ws_level),
            "level": ws_level,
            "organization_membership": org_mem,
            "is_active": True,
        },
    )
    if ws_mem.level != ws_level:
        ws_mem.level = ws_level
        ws_mem.role = Level.to_ws_string(ws_level)
        ws_mem.save(update_fields=["level", "role"])
    return ws_mem


# ---------------------------------------------------------------------------
# Helper URLs
# ---------------------------------------------------------------------------

ORG_ROLE_URL = "/accounts/organization/members/role/"
ORG_REMOVE_URL = "/accounts/organization/members/remove/"
ORG_REACTIVATE_URL = "/accounts/organization/members/reactivate/"
INVITE_URL = "/accounts/organization/invite/"
INVITE_CANCEL_URL = "/accounts/organization/invite/cancel/"
INVITE_RESEND_URL = "/accounts/organization/invite/resend/"
LEGACY_ROLE_URL = "/accounts/user/role/update/"


def _ws_role_url(workspace_id):
    return f"/accounts/workspace/{workspace_id}/members/role/"


def _ws_remove_url(workspace_id):
    return f"/accounts/workspace/{workspace_id}/members/remove/"


def _ws_member_delete_url(workspace_id, member_id):
    return f"/accounts/workspaces/{workspace_id}/members/{member_id}/"


# ===================================================================
# TestOwnerRoleUpdates
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestOwnerRoleUpdates:
    """Owner changing org roles -- ALL should ALLOW."""

    def _update_role(self, auth_client, target_user, new_level):
        return auth_client.post(
            ORG_ROLE_URL,
            {"user_id": str(target_user.id), "org_level": new_level},
            format="json",
        )

    def _assert_org_level(self, target_user, organization, expected_level):
        membership = OrganizationMembership.objects.get(
            user=target_user, organization=organization
        )
        assert membership.level == expected_level

    # -- Admin target --

    def test_owner_changes_admin_to_owner(self, auth_client, organization, workspace):
        target = _make_user(organization, "admin1@futureagi.com", "Admin", Level.ADMIN)
        resp = self._update_role(auth_client, target, Level.OWNER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.OWNER)

    def test_owner_changes_admin_to_member(self, auth_client, organization, workspace):
        target = _make_user(organization, "admin2@futureagi.com", "Admin", Level.ADMIN)
        resp = self._update_role(auth_client, target, Level.MEMBER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.MEMBER)

    def test_owner_changes_admin_to_viewer(self, auth_client, organization, workspace):
        target = _make_user(organization, "admin3@futureagi.com", "Admin", Level.ADMIN)
        resp = self._update_role(auth_client, target, Level.VIEWER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.VIEWER)

    # -- Member target --

    def test_owner_changes_member_to_admin(self, auth_client, organization, workspace):
        target = _make_user(organization, "mem1@futureagi.com", "Member", Level.MEMBER)
        resp = self._update_role(auth_client, target, Level.ADMIN)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.ADMIN)

    def test_owner_changes_member_to_owner(self, auth_client, organization, workspace):
        target = _make_user(organization, "mem2@futureagi.com", "Member", Level.MEMBER)
        resp = self._update_role(auth_client, target, Level.OWNER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.OWNER)

    def test_owner_changes_member_to_viewer(self, auth_client, organization, workspace):
        target = _make_user(organization, "mem3@futureagi.com", "Member", Level.MEMBER)
        resp = self._update_role(auth_client, target, Level.VIEWER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.VIEWER)

    # -- Viewer target --

    def test_owner_changes_viewer_to_member(self, auth_client, organization, workspace):
        target = _make_user(organization, "view1@futureagi.com", "Viewer", Level.VIEWER)
        resp = self._update_role(auth_client, target, Level.MEMBER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.MEMBER)

    def test_owner_changes_viewer_to_admin(self, auth_client, organization, workspace):
        target = _make_user(organization, "view2@futureagi.com", "Viewer", Level.VIEWER)
        resp = self._update_role(auth_client, target, Level.ADMIN)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.ADMIN)

    def test_owner_changes_viewer_to_owner(self, auth_client, organization, workspace):
        target = _make_user(organization, "view3@futureagi.com", "Viewer", Level.VIEWER)
        resp = self._update_role(auth_client, target, Level.OWNER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.OWNER)

    # -- Owner target --

    def test_owner_changes_owner_to_admin(self, auth_client, organization, workspace):
        target = _make_user(organization, "own1@futureagi.com", "Owner", Level.OWNER)
        resp = self._update_role(auth_client, target, Level.ADMIN)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.ADMIN)

    def test_owner_changes_owner_to_member(self, auth_client, organization, workspace):
        target = _make_user(organization, "own2@futureagi.com", "Owner", Level.OWNER)
        resp = self._update_role(auth_client, target, Level.MEMBER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.MEMBER)

    def test_owner_changes_owner_to_viewer(self, auth_client, organization, workspace):
        target = _make_user(organization, "own3@futureagi.com", "Owner", Level.OWNER)
        resp = self._update_role(auth_client, target, Level.VIEWER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.VIEWER)


# ===================================================================
# TestAdminRoleUpdates
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestAdminRoleUpdates:
    """Admin changing org roles -- mix of ALLOW and DENY."""

    @pytest.fixture
    def admin_user(self, organization, workspace):
        u = _make_user(organization, "actor-admin@futureagi.com", "Admin", Level.ADMIN)
        return u

    @pytest.fixture
    def admin_client(self, admin_user, workspace):
        return _make_client(admin_user, workspace)

    def _update_role(self, client, target_user, new_level):
        return client.post(
            ORG_ROLE_URL,
            {"user_id": str(target_user.id), "org_level": new_level},
            format="json",
        )

    def _assert_org_level(self, target_user, organization, expected_level):
        membership = OrganizationMembership.objects.get(
            user=target_user, organization=organization
        )
        assert membership.level == expected_level

    # ALLOW: Admin manages Member (8 > 3) and target stays below admin

    def test_admin_changes_member_to_viewer(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "m2v@futureagi.com", "Member", Level.MEMBER)
        resp = self._update_role(admin_client, target, Level.VIEWER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.VIEWER)

    def test_admin_changes_viewer_to_member(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "v2m@futureagi.com", "Viewer", Level.VIEWER)
        resp = self._update_role(admin_client, target, Level.MEMBER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.MEMBER)

    # ALLOW: Admin may assign their own level to lower-level members.

    def test_admin_can_promote_member_to_admin(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "m2a@futureagi.com", "Member", Level.MEMBER)
        resp = self._update_role(admin_client, target, Level.ADMIN)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.ADMIN)

    def test_admin_can_promote_viewer_to_admin(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "v2a@futureagi.com", "Viewer", Level.VIEWER)
        resp = self._update_role(admin_client, target, Level.ADMIN)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_org_level(target, organization, Level.ADMIN)

    # DENY: escalation -- can't promote above own level

    def test_admin_cannot_promote_member_to_owner(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "m2o@futureagi.com", "Member", Level.MEMBER)
        resp = self._update_role(admin_client, target, Level.OWNER)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()

    def test_admin_cannot_promote_viewer_to_owner(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "v2o@futureagi.com", "Viewer", Level.VIEWER)
        resp = self._update_role(admin_client, target, Level.OWNER)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()

    # DENY: can't manage higher level (Owner)

    def test_admin_cannot_change_owner_role(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "o2any@futureagi.com", "Owner", Level.OWNER)
        resp = self._update_role(admin_client, target, Level.MEMBER)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()

    # DENY: can't manage same level (Admin)

    def test_admin_cannot_change_admin_role(
        self, admin_client, organization, workspace
    ):
        target = _make_user(organization, "a2any@futureagi.com", "Admin", Level.ADMIN)
        resp = self._update_role(admin_client, target, Level.MEMBER)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()

    # DENY: the role a pending invite grants on accept counts as the rank

    @pytest.mark.parametrize("invited_level", [Level.OWNER, Level.ADMIN])
    def test_admin_cannot_change_a_pending_invitee_at_or_above_own_level(
        self, admin_client, user, organization, workspace, invited_level
    ):
        target = _make_user(
            organization, "pending-rank@futureagi.com", "Viewer", Level.VIEWER
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            status=InviteStatus.PENDING,
            level=invited_level,
            invited_by=user,
        )

        resp = self._update_role(admin_client, target, Level.MEMBER)

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.level == invited_level
        self._assert_org_level(target, organization, Level.VIEWER)


# ===================================================================
# TestMemberViewerRoleUpdates
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestMemberViewerRoleUpdates:
    """Member and Viewer actors -- ALL DENY (403)."""

    def test_member_cannot_update_any_role(self, organization, workspace):
        actor = _make_user(
            organization, "actor-mem@futureagi.com", "Member", Level.MEMBER
        )
        target = _make_user(
            organization, "target-v@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(actor, workspace)
        resp = client.post(
            ORG_ROLE_URL,
            {"user_id": str(target.id), "org_level": Level.MEMBER},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    def test_member_cannot_update_viewer_to_admin(self, organization, workspace):
        actor = _make_user(
            organization, "actor-mem2@futureagi.com", "Member", Level.MEMBER
        )
        target = _make_user(
            organization, "target-v2@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(actor, workspace)
        resp = client.post(
            ORG_ROLE_URL,
            {"user_id": str(target.id), "org_level": Level.ADMIN},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    def test_viewer_cannot_update_any_role(self, organization, workspace):
        actor = _make_user(
            organization, "actor-view@futureagi.com", "Viewer", Level.VIEWER
        )
        target = _make_user(
            organization, "target-m@futureagi.com", "Member", Level.MEMBER
        )
        client = _make_client(actor, workspace)
        resp = client.post(
            ORG_ROLE_URL,
            {"user_id": str(target.id), "org_level": Level.VIEWER},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    def test_viewer_cannot_update_viewer_to_owner(self, organization, workspace):
        actor = _make_user(
            organization, "actor-view2@futureagi.com", "Viewer", Level.VIEWER
        )
        target = _make_user(
            organization, "target-v3@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(actor, workspace)
        resp = client.post(
            ORG_ROLE_URL,
            {"user_id": str(target.id), "org_level": Level.OWNER},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()


# ===================================================================
# TestWorkspaceRoleUpdates
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceRoleUpdates:
    """Workspace-level role updates."""

    def _update_ws_role(self, client, workspace, target_user, new_level):
        return client.post(
            _ws_role_url(workspace.id),
            {"user_id": str(target_user.id), "ws_level": new_level},
            format="json",
        )

    def _assert_ws_level(self, target_user, workspace, expected_level):
        membership = WorkspaceMembership.objects.get(
            user=target_user, workspace=workspace
        )
        assert membership.level == expected_level

    # ALLOW: Org Owner changes WS roles

    def test_org_owner_changes_ws_member_to_ws_admin(
        self, auth_client, organization, workspace
    ):
        target = _make_user(organization, "wsm1@futureagi.com", "Member", Level.MEMBER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        resp = self._update_ws_role(
            auth_client, workspace, target, Level.WORKSPACE_ADMIN
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_ws_level(target, workspace, Level.WORKSPACE_ADMIN)

    def test_org_owner_changes_ws_viewer_to_ws_member(
        self, auth_client, organization, workspace
    ):
        target = _make_user(organization, "wsv1@futureagi.com", "Viewer", Level.VIEWER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        resp = self._update_ws_role(
            auth_client, workspace, target, Level.WORKSPACE_MEMBER
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_ws_level(target, workspace, Level.WORKSPACE_MEMBER)

    # ALLOW: Org Admin changes WS roles

    def test_org_admin_changes_ws_viewer_to_ws_member(self, organization, workspace):
        admin = _make_user(organization, "wsadmin1@futureagi.com", "Admin", Level.ADMIN)
        target = _make_user(organization, "wsv2@futureagi.com", "Viewer", Level.VIEWER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        client = _make_client(admin, workspace)
        resp = self._update_ws_role(client, workspace, target, Level.WORKSPACE_MEMBER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_ws_level(target, workspace, Level.WORKSPACE_MEMBER)
        client.stop_workspace_injection()

    def test_org_admin_changes_ws_member_to_ws_viewer(self, organization, workspace):
        admin = _make_user(organization, "wsadmin2@futureagi.com", "Admin", Level.ADMIN)
        target = _make_user(organization, "wsm2@futureagi.com", "Member", Level.MEMBER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        client = _make_client(admin, workspace)
        resp = self._update_ws_role(client, workspace, target, Level.WORKSPACE_VIEWER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_ws_level(target, workspace, Level.WORKSPACE_VIEWER)
        client.stop_workspace_injection()

    # ALLOW: WS Admin (non-org-admin) changes WS roles

    def test_ws_admin_changes_ws_member_to_ws_viewer(self, organization, workspace):
        ws_admin = _make_user(
            organization, "wsonly-admin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(ws_admin, workspace, organization, Level.WORKSPACE_ADMIN)
        target = _make_user(organization, "wsm3@futureagi.com", "Member", Level.MEMBER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        client = _make_client(ws_admin, workspace)
        resp = self._update_ws_role(client, workspace, target, Level.WORKSPACE_VIEWER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_ws_level(target, workspace, Level.WORKSPACE_VIEWER)
        client.stop_workspace_injection()

    def test_ws_admin_changes_ws_viewer_to_ws_member(self, organization, workspace):
        ws_admin = _make_user(
            organization, "wsonly-admin2@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(ws_admin, workspace, organization, Level.WORKSPACE_ADMIN)
        target = _make_user(organization, "wsv3@futureagi.com", "Viewer", Level.VIEWER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        client = _make_client(ws_admin, workspace)
        resp = self._update_ws_role(client, workspace, target, Level.WORKSPACE_MEMBER)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        self._assert_ws_level(target, workspace, Level.WORKSPACE_MEMBER)
        client.stop_workspace_injection()

    # DENY: WS Member cannot change roles

    def test_ws_member_cannot_change_roles(self, organization, workspace):
        ws_member = _make_user(
            organization, "wsmem-actor@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(ws_member, workspace, organization, Level.WORKSPACE_MEMBER)
        target = _make_user(organization, "wsv4@futureagi.com", "Viewer", Level.VIEWER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        client = _make_client(ws_member, workspace)
        resp = self._update_ws_role(client, workspace, target, Level.WORKSPACE_MEMBER)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    # DENY: WS Viewer cannot change roles

    def test_ws_viewer_cannot_change_roles(self, organization, workspace):
        ws_viewer = _make_user(
            organization, "wsview-actor@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(ws_viewer, workspace, organization, Level.WORKSPACE_VIEWER)
        target = _make_user(organization, "wsm4@futureagi.com", "Member", Level.MEMBER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        client = _make_client(ws_viewer, workspace)
        resp = self._update_ws_role(client, workspace, target, Level.WORKSPACE_ADMIN)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    # DENY: Cannot change Org Admin's WS role (auto-access)

    def test_cannot_change_org_admin_ws_role(
        self, auth_client, organization, workspace
    ):
        admin = _make_user(
            organization, "orgadmin-ws@futureagi.com", "Admin", Level.ADMIN
        )
        resp = self._update_ws_role(
            auth_client, workspace, admin, Level.WORKSPACE_VIEWER
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()


# ===================================================================
# TestOrgMemberRemoval
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestOrgMemberRemoval:
    """Org member removal permission matrix."""

    def _remove(self, client, target_user):
        return client.delete(
            ORG_REMOVE_URL,
            {"user_id": str(target_user.id)},
            format="json",
        )

    # ALLOW: Owner removes any role

    def test_owner_removes_owner(self, auth_client, organization, workspace):
        """Owner removes another Owner (second owner exists)."""
        target = _make_user(organization, "own-rm@futureagi.com", "Owner", Level.OWNER)
        resp = self._remove(auth_client, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    def test_owner_removes_admin(self, auth_client, organization, workspace):
        target = _make_user(organization, "adm-rm@futureagi.com", "Admin", Level.ADMIN)
        resp = self._remove(auth_client, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    def test_owner_removes_member(self, auth_client, organization, workspace):
        target = _make_user(
            organization, "mem-rm@futureagi.com", "Member", Level.MEMBER
        )
        resp = self._remove(auth_client, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    def test_owner_removes_viewer(self, auth_client, organization, workspace):
        target = _make_user(
            organization, "view-rm@futureagi.com", "Viewer", Level.VIEWER
        )
        resp = self._remove(auth_client, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    # ALLOW: Admin removes lower roles

    def test_admin_removes_member(self, organization, workspace):
        admin = _make_user(
            organization, "adm-actor-rm@futureagi.com", "Admin", Level.ADMIN
        )
        target = _make_user(
            organization, "mem-rm2@futureagi.com", "Member", Level.MEMBER
        )
        client = _make_client(admin, workspace)
        resp = self._remove(client, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        client.stop_workspace_injection()

    def test_admin_removes_viewer(self, organization, workspace):
        admin = _make_user(
            organization, "adm-actor-rm2@futureagi.com", "Admin", Level.ADMIN
        )
        target = _make_user(
            organization, "view-rm2@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(admin, workspace)
        resp = self._remove(client, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        client.stop_workspace_injection()

    # DENY: Admin cannot remove same or higher level

    def test_admin_cannot_remove_admin(self, organization, workspace):
        admin_actor = _make_user(
            organization, "adm-a-rm@futureagi.com", "Admin", Level.ADMIN
        )
        admin_target = _make_user(
            organization, "adm-t-rm@futureagi.com", "Admin", Level.ADMIN
        )
        client = _make_client(admin_actor, workspace)
        resp = self._remove(client, admin_target)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    def test_admin_cannot_remove_owner(self, organization, workspace):
        admin = _make_user(
            organization, "adm-rm-own@futureagi.com", "Admin", Level.ADMIN
        )
        owner_target = _make_user(
            organization, "own-rm-tgt@futureagi.com", "Owner", Level.OWNER
        )
        client = _make_client(admin, workspace)
        resp = self._remove(client, owner_target)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    # DENY: Member / Viewer cannot remove anyone

    def test_member_cannot_remove_anyone(self, organization, workspace):
        member = _make_user(
            organization, "mem-actor-rm@futureagi.com", "Member", Level.MEMBER
        )
        target = _make_user(
            organization, "view-rm-tgt@futureagi.com", "Viewer", Level.VIEWER
        )
        client = _make_client(member, workspace)
        resp = self._remove(client, target)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    def test_viewer_cannot_remove_anyone(self, organization, workspace):
        viewer = _make_user(
            organization, "view-actor-rm@futureagi.com", "Viewer", Level.VIEWER
        )
        target = _make_user(
            organization, "mem-rm-tgt@futureagi.com", "Member", Level.MEMBER
        )
        client = _make_client(viewer, workspace)
        resp = self._remove(client, target)
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        client.stop_workspace_injection()

    # Edge: last owner guard

    def test_cannot_remove_last_owner(self, auth_client, user):
        """Cannot remove the sole owner."""
        resp = auth_client.delete(
            ORG_REMOVE_URL,
            {"user_id": str(user.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()

    # Edge: non-existent user

    def test_remove_nonexistent_user(self, auth_client):
        resp = auth_client.delete(
            ORG_REMOVE_URL,
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()


# ===================================================================
# TestPostRemovalState
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestPostRemovalState:
    """Verify state after org member removal."""

    @pytest.fixture
    def member_user(self, organization, workspace, user):
        target = _make_user(
            organization, "post-rm@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        return target

    def _remove(self, auth_client, target):
        resp = auth_client.delete(
            ORG_REMOVE_URL,
            {"user_id": str(target.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        return resp

    def test_org_membership_deactivated(self, auth_client, member_user, organization):
        self._remove(auth_client, member_user)
        org_mem = OrganizationMembership.objects.get(
            user=member_user,
            organization=organization,
        )
        assert org_mem.is_active is False

    def test_ws_memberships_cascade_deactivated(
        self, auth_client, member_user, organization, workspace
    ):
        self._remove(auth_client, member_user)
        ws_mems = WorkspaceMembership.objects.filter(
            user=member_user,
            workspace__organization=organization,
        )
        for ws_mem in ws_mems:
            assert ws_mem.is_active is False

    def test_removed_user_can_login_requires_org_setup(
        self, auth_client, member_user, api_client
    ):
        self._remove(auth_client, member_user)
        resp = api_client.post(
            "/accounts/token/",
            {"email": member_user.email, "password": "pass123"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json().get("requires_org_setup") is True

    def test_removed_user_can_create_new_org(
        self, auth_client, member_user, api_client
    ):
        self._remove(auth_client, member_user)
        login = api_client.post(
            "/accounts/token/",
            {"email": member_user.email, "password": "pass123"},
            format="json",
        )
        token = login.json()["access"]
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        resp = api_client.post(
            "/accounts/organizations/create/",
            {"organization_name": "Post Removal Org"},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.json()

    def test_member_list_shows_deactivated_status(
        self, auth_client, member_user, organization
    ):
        self._remove(auth_client, member_user)
        resp = auth_client.get("/accounts/organization/members/")
        assert resp.status_code == status.HTTP_200_OK
        results = resp.json().get("result", {}).get("results", [])
        entry = next(
            (r for r in results if r.get("email") == member_user.email),
            None,
        )
        assert entry is not None
        assert entry["status"] == "Deactivated"

    def test_reinvite_restores_membership(
        self, auth_client, member_user, organization, workspace
    ):
        self._remove(auth_client, member_user)
        resp = auth_client.post(
            "/accounts/organization/invite/",
            {
                "emails": [member_user.email],
                "org_level": Level.MEMBER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    }
                ],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        org_mem = OrganizationMembership.objects.get(
            user=member_user,
            organization=organization,
        )
        assert org_mem.is_active is True

    def test_user_organization_membership_deactivated_after_removal(
        self, auth_client, member_user, organization
    ):
        self._remove(auth_client, member_user)
        assert not OrganizationMembership.objects.filter(
            user=member_user, organization=organization, is_active=True
        ).exists()


# ===================================================================
# TestWorkspaceMemberRemoval
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceMemberRemoval:
    """Workspace member removal tests."""

    def _ws_remove(self, client, workspace, target_user):
        return client.delete(
            _ws_remove_url(workspace.id),
            {"user_id": str(target_user.id)},
            format="json",
        )

    # ALLOW: Org Owner removes WS member (target has >1 workspace)

    def test_org_owner_removes_ws_member(
        self, auth_client, organization, workspace, user
    ):
        # Target must have a second workspace so removal from the first is allowed
        ws2 = Workspace.objects.create(
            name="WS RM1 Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        target = _make_user(organization, "wsrm1@futureagi.com", "Member", Level.MEMBER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(target, ws2, organization, Level.WORKSPACE_MEMBER)
        resp = self._ws_remove(auth_client, workspace, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    # ALLOW: WS Admin removes WS Member (target has >1 workspace)

    def test_ws_admin_removes_ws_member(self, organization, workspace, user):
        ws2 = Workspace.objects.create(
            name="WS RM2 Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        ws_admin = _make_user(
            organization, "ws-adm-rm@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(ws_admin, workspace, organization, Level.WORKSPACE_ADMIN)
        target = _make_user(organization, "wsrm2@futureagi.com", "Member", Level.MEMBER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(target, ws2, organization, Level.WORKSPACE_MEMBER)
        client = _make_client(ws_admin, workspace)
        resp = self._ws_remove(client, workspace, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        client.stop_workspace_injection()

    # ALLOW: WS Admin removes WS Viewer (target has >1 workspace)

    def test_ws_admin_removes_ws_viewer(self, organization, workspace, user):
        ws2 = Workspace.objects.create(
            name="WS RM3 Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        ws_admin = _make_user(
            organization, "ws-adm-rm2@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(ws_admin, workspace, organization, Level.WORKSPACE_ADMIN)
        target = _make_user(organization, "wsrm3@futureagi.com", "Viewer", Level.VIEWER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(target, ws2, organization, Level.WORKSPACE_VIEWER)
        client = _make_client(ws_admin, workspace)
        resp = self._ws_remove(client, workspace, target)
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        client.stop_workspace_injection()

    # DENY: Cannot remove member from their ONLY workspace

    def test_cannot_remove_from_last_workspace(
        self, auth_client, organization, workspace
    ):
        target = _make_user(
            organization, "wsrm-last@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        resp = self._ws_remove(auth_client, workspace, target)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert "only workspace" in resp.json()["result"].lower()

    # DENY: Cannot remove Org Admin from WS (auto-access)

    def test_cannot_remove_org_admin_from_ws(
        self, auth_client, organization, workspace
    ):
        admin = _make_user(
            organization, "orgadm-wsrm@futureagi.com", "Admin", Level.ADMIN
        )
        resp = self._ws_remove(auth_client, workspace, admin)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()

    # DENY: Cannot remove self from WS

    def test_cannot_remove_self_from_ws(self, auth_client, user, workspace):
        resp = self._ws_remove(auth_client, workspace, user)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()


# ===================================================================
# TestOrgRoleUpdateWorkspaceAccess
# ===================================================================
#
# Org-level role update endpoint takes a ``workspace_access`` list that
# describes the *complete* desired set of workspaces for the target user.
# Anything not in the list must be revoked — otherwise a downgrade leaves
# stale memberships behind and the user retains access they shouldn't.
#
# Reported repro: a Viewer with access to ws1+ws2 got a role update with
# ``workspace_access=[ws1]`` and a 200 response, but ws2 access stuck around
# because the revoke step never happened. These tests pin the contract.


@pytest.mark.integration
@pytest.mark.api
class TestOrgRoleUpdateWorkspaceAccess:
    """Workspace revocation semantics on ``MemberRoleUpdateAPIView``."""

    @pytest.fixture
    def second_workspace(self, organization, user):
        return Workspace.objects.create(
            name="WS Access Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    def _update_role(self, client, payload):
        return client.post(ORG_ROLE_URL, payload, format="json")

    def _ws_member_ids(self, target_user, organization, only_active=True):
        qs = WorkspaceMembership.all_objects.filter(
            user=target_user,
            workspace__organization=organization,
        )
        if only_active:
            qs = qs.filter(is_active=True, deleted=False)
        return set(qs.values_list("workspace_id", flat=True))

    # The headline bug: workspace_access list excludes ws2 → ws2 must be revoked.

    def test_role_update_revokes_workspaces_not_in_access_list(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-revoke@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        assert workspace.id in active
        assert second_workspace.id not in active

        # Granted workspace is at the new level.
        ws1_mem = WorkspaceMembership.all_objects.get(
            user=target, workspace=workspace, is_active=True
        )
        assert ws1_mem.level == Level.WORKSPACE_VIEWER

        # Revoked workspace is soft-deleted, not hard-deleted (audit trail intact).
        ws2_mem = WorkspaceMembership.all_objects.get(
            user=target, workspace=second_workspace
        )
        assert ws2_mem.is_active is False
        assert ws2_mem.deleted is True

    # Empty workspace_access list → revoke everything.

    def test_empty_workspace_access_revokes_all_explicit_memberships(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-empty@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        assert active == set()

    # Omitting the key entirely must NOT mass-revoke — only the targeted
    # workspace gets touched. This is the "old behavior must still work" case.

    def test_omitting_workspace_access_does_not_revoke_other_memberships(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-omit@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        # Use only the single-workspace path: ws_level + workspace_id, no
        # workspace_access key, no org_level.
        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_VIEWER,
                "workspace_id": str(workspace.id),
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        # Both workspaces still active. Only the level of the targeted
        # workspace changed; ws2 untouched.
        assert workspace.id in active
        assert second_workspace.id in active
        ws1_mem = WorkspaceMembership.all_objects.get(user=target, workspace=workspace)
        assert ws1_mem.level == Level.WORKSPACE_VIEWER

    # Downgrade from Admin (auto-access in every workspace) to Member with a
    # narrowed workspace_access list — implicit memberships in the omitted
    # workspaces must be revoked.

    def test_demote_admin_to_member_revokes_implicit_workspaces(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-demote@futureagi.com", "Admin", Level.ADMIN
        )
        # Admins get explicit memberships in every workspace via the
        # promotion path; simulate that state.
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_ADMIN
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.MEMBER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
                ],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        assert workspace.id in active
        assert second_workspace.id not in active
        ws1_mem = WorkspaceMembership.all_objects.get(
            user=target, workspace=workspace, is_active=True
        )
        assert ws1_mem.level == Level.WORKSPACE_MEMBER

    # Demotion from Admin with the workspace_access key omitted keeps every
    # workspace but lowers the admin seats to the new role's default.

    def test_demote_admin_without_workspace_access_lowers_admin_seats(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-demote-omit@futureagi.com", "Admin", Level.ADMIN
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_ADMIN
        )

        resp = self._update_role(
            auth_client,
            {"user_id": str(target.id), "org_level": Level.VIEWER},
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_member_ids(target, organization) == {
            workspace.id,
            second_workspace.id,
        }
        for ws in (workspace, second_workspace):
            seat = WorkspaceMembership._base_manager.get(user=target, workspace=ws)
            assert seat.level == Level.WORKSPACE_VIEWER
            assert seat.role == Level.to_ws_role(Level.WORKSPACE_VIEWER)

    def test_demote_admin_with_ws_level_sets_that_workspace_and_lowers_others(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-demote-one@futureagi.com", "Admin", Level.ADMIN
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_ADMIN
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.MEMBER,
                "ws_level": Level.WORKSPACE_ADMIN,
                "workspace_id": str(workspace.id),
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        kept = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert kept.level == Level.WORKSPACE_ADMIN
        other = WorkspaceMembership._base_manager.get(
            user=target, workspace=second_workspace
        )
        assert other.level == Level.WORKSPACE_MEMBER
        assert other.is_active is True

    def test_demote_pending_admin_without_workspace_access_lowers_invite_access(
        self, auth_client, user, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-demote-invited@futureagi.com", "Admin", Level.ADMIN
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            status=InviteStatus.PENDING,
            level=Level.ADMIN,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_ADMIN,
                },
            ],
            invited_by=user,
        )

        resp = self._update_role(
            auth_client,
            {"user_id": str(target.id), "org_level": Level.MEMBER},
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.MEMBER
        assert [entry["level"] for entry in invite.workspace_access] == [
            Level.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
        ]
        pending_seat = WorkspaceMembership._base_manager.get(
            user=target, workspace=workspace
        )
        assert pending_seat.is_active is False
        assert pending_seat.level == Level.WORKSPACE_MEMBER

        invite.accept(target)

        for ws in (workspace, second_workspace):
            seat = WorkspaceMembership._base_manager.get(user=target, workspace=ws)
            assert seat.level == Level.WORKSPACE_MEMBER

    def test_pending_invitee_ws_level_change_carries_to_invite_accept(
        self, auth_client, user, organization, workspace
    ):
        target = _make_user(
            organization, "wsacc-pending-ws@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            status=InviteStatus.PENDING,
            level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
            ],
            invited_by=user,
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_VIEWER,
                "workspace_id": str(workspace.id),
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        invite.accept(target)
        seat = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert seat.level == Level.WORKSPACE_VIEWER

    # When the request targets one workspace via ws_level/workspace_id AND
    # lists a *different* workspace in workspace_access, Block 1's revoke step
    # would naively kill the ws_level target, only for Block 2 to resurrect it
    # on the same transaction. The fix treats the ws_level target as part of
    # the desired set so both end up active (no spurious revoke + resurrect).
    # Callers who genuinely want to drop a workspace must leave it out of both
    # fields.

    def test_ws_level_target_outside_workspace_access_is_preserved(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-overlap@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                # Block 2 targets ``workspace`` …
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
                # … but only ``second_workspace`` is listed in workspace_access.
                "workspace_access": [
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        # Both stay active: the ws_level target is implicitly part of the
        # desired set, so the revoke step skips it.
        assert workspace.id in active
        assert second_workspace.id in active
        # Revoke counter should not report a kill on the ws_level target.
        assert resp.json()["result"]["changes"].get("revoked_workspaces", 0) == 0

    # End-to-end: after a role update that revokes a workspace, that workspace
    # must not appear in the user's ``workspaces[]`` array in the org member
    # list response. This is the exact symptom that triggered the bug report.

    def test_revoked_workspace_disappears_from_member_list(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-list@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        update = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
        )
        assert update.status_code == status.HTTP_200_OK, update.json()

        listing = auth_client.get(
            "/accounts/organization/members/?page=1&limit=20",
            format="json",
        )
        assert listing.status_code == status.HTTP_200_OK, listing.json()
        results = listing.json()["result"]["results"]
        entry = next((r for r in results if r["email"] == target.email), None)
        assert entry is not None
        ws_ids = {ws["workspace_id"] for ws in entry.get("workspaces", [])}
        assert str(workspace.id) in ws_ids
        assert str(second_workspace.id) not in ws_ids

    # Invalid input: workspace_access must not reference a workspace from a
    # different organization. Without this guard, the endpoint would silently
    # create a WorkspaceMembership row pointing at a foreign workspace — a
    # privilege-boundary violation. Should be rejected at the boundary, not
    # absorbed into a wrong-write.

    def test_workspace_access_with_foreign_org_workspace_is_rejected(
        self, auth_client, organization, workspace
    ):
        # A workspace in a different organization.
        other_org = Organization.objects.create(name="Other Test Org")
        other_org_creator = _make_user(
            other_org, "wsacc-otherorg-owner@futureagi.com", "Owner", Level.OWNER
        )
        foreign_workspace = Workspace.objects.create(
            name="Foreign Workspace",
            organization=other_org,
            is_active=True,
            created_by=other_org_creator,
        )

        target = _make_user(
            organization, "wsacc-foreign@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(foreign_workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                ],
            },
        )

        # The boundary must refuse this and not write a row.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert not WorkspaceMembership.all_objects.filter(
            user=target, workspace=foreign_workspace
        ).exists()
        # And the actor's own workspace must be untouched — partial commit
        # would be the worst possible failure mode.
        active = self._ws_member_ids(target, organization)
        assert workspace.id in active

    # Idempotency: replaying the same role-update payload must produce the
    # same final state and no spurious revocations on the second call. This
    # pins the "exclude already-soft-deleted rows" guard in the revoke filter
    # — without it, the second call would re-tick deleted_at and pollute the
    # audit log.

    def test_role_update_is_idempotent_on_replay(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsacc-idem@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        payload = {
            "user_id": str(target.id),
            "org_level": Level.VIEWER,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
            ],
        }

        first = self._update_role(auth_client, payload)
        assert first.status_code == status.HTTP_200_OK, first.json()
        assert first.json()["result"]["changes"].get("revoked_workspaces") == 1, (
            first.json()
        )

        # Replay the exact same payload.
        second = self._update_role(auth_client, payload)
        assert second.status_code == status.HTTP_200_OK, second.json()

        # Final state is unchanged.
        active = self._ws_member_ids(target, organization)
        assert workspace.id in active
        assert second_workspace.id not in active

        # No spurious revoke on the replay — second_workspace was already
        # revoked, so the revoke filter must skip it.
        assert second.json()["result"]["changes"].get("revoked_workspaces", 0) == 0, (
            second.json()
        )

    # Authz scope: the org-wide revoke is new in this PR and must not let an org
    # member who is merely a workspace admin strip a user out of workspaces they
    # don't administer. A workspace admin can only revoke within their own
    # workspace; org-level revokes belong to org admins/owners.

    def test_workspace_admin_member_cannot_revoke_outside_their_scope(
        self, organization, workspace, second_workspace
    ):
        # Actor: org MEMBER, workspace admin in ``workspace`` only.
        actor = _make_user(
            organization, "wsacc-actor-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        actor_client = _make_client(actor, workspace)

        # Target: org VIEWER (manageable by the member actor) in both workspaces.
        target = _make_user(
            organization, "wsacc-target-scope@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        # workspace_access omits second_workspace — a naive org-wide revoke would
        # strip the target out of it, but the actor doesn't administer it.
        resp = self._update_role(
            actor_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        # second_workspace is outside the actor's admin scope → preserved.
        assert workspace.id in active
        assert second_workspace.id in active
        assert resp.json()["result"]["changes"].get("revoked_workspaces", 0) == 0

    # Positive side of the same rule: within the workspace the actor administers,
    # the revoke is allowed.

    def test_workspace_admin_member_can_revoke_within_their_scope(
        self, organization, workspace, second_workspace
    ):
        actor = _make_user(
            organization, "wsacc-actor-wsadmin2@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        actor_client = _make_client(actor, workspace)

        target = _make_user(
            organization, "wsacc-target-scope2@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        # Empty list → revoke everything, but scoped to the actor's workspace.
        resp = self._update_role(
            actor_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = self._ws_member_ids(target, organization)
        # The actor's own workspace is revoked; the one they don't manage stays.
        assert workspace.id not in active
        assert second_workspace.id in active
        assert resp.json()["result"]["changes"].get("revoked_workspaces", 0) == 1

    # Authz: the direct ws_level + workspace_id path must org-validate the
    # workspace too. Without it an org admin/owner could write a membership into
    # a workspace outside their org by posting a foreign workspace UUID here —
    # the same privilege boundary workspace_access already enforces.

    def test_ws_level_with_foreign_org_workspace_is_rejected(
        self, auth_client, organization, workspace
    ):
        other_org = Organization.objects.create(name="Other Test Org Direct")
        other_owner = _make_user(
            other_org, "wslvl-otherorg-owner@futureagi.com", "Owner", Level.OWNER
        )
        foreign_workspace = Workspace.objects.create(
            name="Foreign Workspace Direct",
            organization=other_org,
            is_active=True,
            created_by=other_owner,
        )

        target = _make_user(
            organization, "wslvl-foreign@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_VIEWER,
                "workspace_id": str(foreign_workspace.id),
            },
        )

        # Rejected at the boundary; no cross-org row written.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace=foreign_workspace
        ).exists()
        # The actor's own (in-org) workspace is untouched — no partial commit.
        assert workspace.id in self._ws_member_ids(target, organization)

    # A cross-workspace edit must not 500. The request context is the default
    # workspace (A) but the edit targets second_workspace (B). The workspace-
    # scoped manager hid B's existing membership, so update_or_create tried to
    # INSERT a duplicate (workspace, user) and raised IntegrityError. An
    # unscoped manager finds the row and updates it.

    def test_cross_workspace_context_ws_level_edit_updates_not_500(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsctx-cross@futureagi.com", "Member", Level.MEMBER
        )
        # Membership lives in B; auth_client's context is the default workspace A.
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_VIEWER,
                "workspace_id": str(second_workspace.id),
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        # Existing B row updated in place — not duplicated.
        rows = WorkspaceMembership._base_manager.filter(
            user=target, workspace=second_workspace
        )
        assert rows.count() == 1
        assert rows.first().level == Level.WORKSPACE_VIEWER

    # Revocation must stick on the invite path too. A member with a pending
    # invite that still lists the revoked workspace would have it re-granted by
    # OrganizationInvite.accept(); the role update must rewrite the invite's
    # workspace_access to the new authoritative set.

    def test_role_update_rewrites_pending_invite_workspace_access(
        self, auth_client, user, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsinvite-revoke@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        # A stale pending invite still granting BOTH workspaces on accept.
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
            ],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        resp = self._update_role(
            auth_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        invite_ws_ids = {entry["workspace_id"] for entry in invite.workspace_access}
        # The revoked workspace is gone from the invite, so accept() can't
        # resurrect it; the kept workspace remains.
        assert str(workspace.id) in invite_ws_ids
        assert str(second_workspace.id) not in invite_ws_ids
        # Level offer is updated to the new org level too.
        assert invite.level == Level.VIEWER

    # Promote-to-admin must rewrite a pending invite to grant *every* workspace
    # on accept, mirroring _promote_to_workspace_admin_everywhere on the active
    # path — otherwise an accepted admin invite would under-grant.

    def test_promote_to_admin_grants_all_workspaces_on_pending_invite(
        self, auth_client, user, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "wsinvite-admin@futureagi.com", "Member", Level.MEMBER
        )
        # Stale invite listing only one workspace.
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        resp = self._update_role(
            auth_client,
            {"user_id": str(target.id), "org_level": Level.ADMIN},
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        invite_ws_ids = {entry["workspace_id"] for entry in invite.workspace_access}
        # Every org workspace is granted at admin level.
        assert invite_ws_ids == {str(workspace.id), str(second_workspace.id)}
        assert all(
            entry["level"] == Level.WORKSPACE_ADMIN for entry in invite.workspace_access
        )
        assert invite.level == Level.ADMIN

    # A workspace-admin org-member may change a pending invite only when they
    # administer every workspace it lists. An invite that also lists a
    # workspace they don't administer is left as it is, together with the
    # target's seats, so nothing outside their scope is dropped.

    def test_scoped_actor_cannot_rewrite_invite_listing_unmanaged_workspace(
        self, organization, workspace, second_workspace
    ):
        # Actor: org MEMBER, workspace admin in ``workspace`` (A) only.
        actor = _make_user(
            organization, "wsinvite-actor-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        actor_client = _make_client(actor, workspace)

        # Target: org VIEWER (manageable by the member actor), active in A and B.
        target = _make_user(
            organization, "wsinvite-target-scope@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        # Pending invite currently grants BOTH workspaces.
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
            ],
            invited_by=actor,
            status=InviteStatus.PENDING,
        )

        original_access = list(invite.workspace_access)

        # Desired set omits B; the actor doesn't administer B, so the invite
        # is not theirs to change.
        resp = self._update_role(
            actor_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        # Active memberships: both kept at their levels.
        active = self._ws_member_ids(target, organization)
        assert {workspace.id, second_workspace.id} <= active
        seat = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert seat.level == Level.WORKSPACE_MEMBER
        # Invite: unchanged, so accept() grants what it listed before.
        invite.refresh_from_db()
        assert invite.workspace_access == original_access
        assert invite.invited_by_id == actor.id

    # The same refusal when the actor raises the target in a workspace they
    # administer, and the pending invite, sent by someone else, also lists a
    # workspace they do not administer: the whole request is refused and
    # nothing is written, the invite (inviter included) and the seats alike.

    def test_sub_admin_edit_refused_when_invite_lists_unmanaged_workspace(
        self, user, organization, workspace, second_workspace
    ):
        # Actor: org Member, Workspace Admin in ``workspace`` (A) only.
        actor = _make_user(
            organization,
            "wsinvite-subadmin-actor@futureagi.com",
            "Member",
            Level.MEMBER,
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        actor_client = _make_client(actor, workspace)

        # Target: org Viewer, a Workspace Viewer in A and B.
        target = _make_user(
            organization,
            "wsinvite-subadmin-target@futureagi.com",
            "Viewer",
            Level.VIEWER,
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        # The pending invite, sent by the org Owner, at the target's org level,
        # lists A and B.
        invite_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
            {
                "workspace_id": str(second_workspace.id),
                "level": Level.WORKSPACE_VIEWER,
            },
        ]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.VIEWER,
            workspace_access=invite_access,
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        # The org level stays as it is; A, which the actor administers, goes
        # from Workspace Viewer to Workspace Member.
        resp = self._update_role(
            actor_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
                ],
            },
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(resp.json())

        # The invite: level, workspaces and inviter as they were.
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.VIEWER
        assert invite.workspace_access == invite_access
        assert invite.invited_by_id == user.id
        # The target's org level and both seats as they were.
        membership = OrganizationMembership.all_objects.get(
            user=target, organization=organization
        )
        assert membership.level == Level.VIEWER
        for ws in (workspace, second_workspace):
            seat = WorkspaceMembership._base_manager.get(user=target, workspace=ws)
            assert seat.is_active is True
            assert seat.deleted is False
            assert seat.level == Level.WORKSPACE_VIEWER

    # Changing the org level is limited to org Admins and above, as on the
    # workspace role endpoint. A workspace admin who is only an org Member may
    # send the target's current org level unchanged (the tests above), but not
    # a different one: the effective workspace level is max(org level,
    # workspace level), so a new org level would also change the target's
    # level in workspaces the actor does not administer.

    def _org_viewer_in_two_workspaces(
        self, organization, workspace, second_workspace, email
    ):
        target = _make_user(organization, email, "Viewer", Level.VIEWER)
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        return target

    def test_org_admin_can_change_org_level_viewer_to_member(
        self, organization, workspace, second_workspace
    ):
        org_admin = _make_user(
            organization, "orglvl-actor-orgadmin@futureagi.com", "Admin", Level.ADMIN
        )
        org_admin_client = _make_client(org_admin, workspace)

        target = self._org_viewer_in_two_workspaces(
            organization,
            workspace,
            second_workspace,
            "orglvl-target-viewer2@futureagi.com",
        )

        resp = self._update_role(
            org_admin_client,
            {"user_id": str(target.id), "org_level": Level.MEMBER},
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        membership = OrganizationMembership.objects.get(
            user=target, organization=organization
        )
        assert membership.level == Level.MEMBER
        assert resp.json()["result"]["changes"]["org_level"] == {
            "old": Level.VIEWER,
            "new": Level.MEMBER,
        }

    def _workspace_admin_org_member(self, organization, workspace, email):
        actor = _make_user(organization, email, "Member", Level.MEMBER)
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    def test_workspace_admin_member_cannot_change_org_level_with_workspace_payload(
        self, organization, workspace, second_workspace
    ):
        ws_admin = self._workspace_admin_org_member(
            organization, workspace, "orglvl-actor-wsadmin2@futureagi.com"
        )
        ws_admin_client = _make_client(ws_admin, workspace)
        target = self._org_viewer_in_two_workspaces(
            organization,
            workspace,
            second_workspace,
            "orglvl-target-viewer3@futureagi.com",
        )

        resp = self._update_role(
            ws_admin_client,
            {
                "user_id": str(target.id),
                "org_level": Level.MEMBER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            },
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(resp.json())

        # Nothing written: org level, account role and both workspace rows
        # are as before.
        membership = OrganizationMembership.objects.get(
            user=target, organization=organization
        )
        assert membership.level == Level.VIEWER
        target.refresh_from_db()
        assert target.organization_role == "Viewer"
        for ws in (workspace, second_workspace):
            ws_mem = WorkspaceMembership.all_objects.get(user=target, workspace=ws)
            assert ws_mem.is_active is True
            assert ws_mem.level == Level.WORKSPACE_VIEWER

    # A user who has not accepted yet gets the invite's level on accept, and
    # the role update rewrites that invite. Sending the membership's current
    # level must not let an actor below org Admin change the invite's level.

    def test_workspace_admin_member_cannot_change_pending_invite_level(
        self, user, organization, workspace
    ):
        ws_admin = self._workspace_admin_org_member(
            organization, workspace, "orglvl-actor-wsadmin3@futureagi.com"
        )
        ws_admin_client = _make_client(ws_admin, workspace)

        # Target: invited, not accepted yet. Membership row at Viewer, the
        # pending invite offers Member.
        target = _make_user(
            organization, "orglvl-target-pending@futureagi.com", "Viewer", Level.VIEWER
        )
        OrganizationMembership.objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        invite_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.MEMBER,
            workspace_access=invite_access,
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        resp = self._update_role(
            ws_admin_client,
            {"user_id": str(target.id), "org_level": Level.VIEWER},
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(resp.json())

        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.MEMBER
        assert invite.workspace_access == invite_access
        membership = OrganizationMembership.all_objects.get(
            user=target, organization=organization
        )
        assert membership.level == Level.VIEWER
        assert membership.is_active is False


# ===================================================================
# TestWorkspaceAdminScope
# ===================================================================
#
# Below org Admin, an actor may only grant, change, overwrite, remove or
# restore workspace access in the workspaces they administer. Org Admins and
# Owners keep authority over every workspace and over the org membership.


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceAdminScope:
    """Workspace Admin authority on the org-level member endpoints."""

    @pytest.fixture
    def second_workspace(self, organization, user):
        return Workspace.objects.create(
            name="WS Scope Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    @pytest.fixture
    def ws_admin_client(self, organization, workspace):
        """Org Member who is Workspace Admin of ``workspace`` only."""
        actor = _make_user(
            organization, "scope-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return _make_client(actor, workspace)

    @pytest.fixture
    def third_workspace(self, organization, user):
        return Workspace.objects.create(
            name="WS Scope Third",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    @pytest.fixture
    def two_ws_admin_client(self, organization, workspace, second_workspace):
        """Org Member who is Workspace Admin of ``workspace`` and
        ``second_workspace``. Requests carry ``workspace`` (the default one),
        so the actor's other workspace is outside the request's workspace."""
        actor = _make_user(
            organization, "scope-wsadmin-two@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(actor, second_workspace, organization, Level.WORKSPACE_ADMIN)
        return _make_client(actor, workspace)

    @pytest.fixture
    def org_admin_client(self, organization, workspace):
        admin = _make_user(
            organization, "scope-orgadmin@futureagi.com", "Admin", Level.ADMIN
        )
        return _make_client(admin, workspace)

    @pytest.fixture
    def target(self, organization):
        return _make_user(
            organization, "scope-target@futureagi.com", "Viewer", Level.VIEWER
        )

    def _ws_row(self, target_user, workspace):
        return WorkspaceMembership._base_manager.get(
            user=target_user, workspace=workspace
        )

    def _org_row(self, target_user, organization):
        return OrganizationMembership._base_manager.get(
            user=target_user, organization=organization
        )

    def _pending_invite(self, inviter, organization, email, workspaces):
        return OrganizationInvite.objects.create(
            organization=organization,
            target_email=email,
            level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
                for ws in workspaces
            ],
            invited_by=inviter,
            status=InviteStatus.PENDING,
        )

    # members/role: workspace_access

    @pytest.mark.parametrize(
        "ws_level", [Level.WORKSPACE_VIEWER, Level.WORKSPACE_ADMIN]
    )
    def test_ws_admin_cannot_grant_access_in_unmanaged_workspace(
        self,
        ws_admin_client,
        organization,
        workspace,
        second_workspace,
        target,
        ws_level,
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    },
                    {"workspace_id": str(second_workspace.id), "level": ws_level},
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ADMIN_REQUIRED") in str(resp.json())
        # Refused as a whole: no row in the other workspace, and the managed
        # workspace entry was not applied either.
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace=second_workspace
        ).exists()
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_ws_admin_cannot_change_access_in_unmanaged_workspace(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert self._ws_row(target, second_workspace).level == Level.WORKSPACE_VIEWER
        assert self._ws_row(target, workspace).is_active is True

    def test_ws_admin_refusal_leaves_pending_invite_unchanged(
        self, ws_admin_client, user, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        invite = self._pending_invite(user, organization, target.email, [workspace])

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_ADMIN,
                    }
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]
        assert invite.level == Level.VIEWER

    def test_ws_admin_cannot_grant_workspace_admin_in_managed_workspace(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(resp.json())
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_ws_admin_can_still_set_access_in_managed_workspace(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_MEMBER
        # The workspace the actor does not administer is left as it was.
        second_row = self._ws_row(target, second_workspace)
        assert second_row.is_active is True
        assert second_row.level == Level.WORKSPACE_VIEWER

    def test_org_admin_can_grant_access_in_any_workspace(
        self, org_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = org_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_ADMIN,
                    },
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        second_row = self._ws_row(target, second_workspace)
        assert second_row.is_active is True
        assert second_row.level == Level.WORKSPACE_ADMIN

    # InviteCreate on a pending invite

    @pytest.mark.parametrize("include_managed", [True, False])
    def test_ws_admin_cannot_overwrite_pending_invite_with_unmanaged_workspace(
        self,
        ws_admin_client,
        user,
        organization,
        workspace,
        second_workspace,
        include_managed,
    ):
        email = "scope-pending@example.com"
        invite = self._pending_invite(
            user, organization, email, [workspace, second_workspace]
        )
        before = list(invite.workspace_access)
        workspace_access = (
            [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}]
            if include_managed
            else []
        )

        resp = ws_admin_client.post(
            INVITE_URL,
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": workspace_access,
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("INVITE_WS_ACCESS_FORBIDDEN") in str(resp.json())
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.workspace_access == before
        assert invite.level == Level.VIEWER
        assert invite.invited_by_id == user.id
        # Nothing else was written for the address either.
        assert not User.objects.filter(email=email).exists()

    def test_ws_admin_cannot_replace_invite_to_unmanaged_workspace_only(
        self, ws_admin_client, user, organization, workspace, second_workspace
    ):
        # The pending invite grants only a workspace the actor does not
        # administer; re-inviting into the actor's own workspace would drop it.
        email = "scope-pending-other@example.com"
        invite = self._pending_invite(user, organization, email, [second_workspace])

        resp = ws_admin_client.post(
            INVITE_URL,
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.workspace_access == [
            {"workspace_id": str(second_workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]

    def test_ws_admin_can_update_pending_invite_in_managed_workspace(
        self, ws_admin_client, user, organization, workspace
    ):
        email = "scope-pending-own@example.com"
        invite = self._pending_invite(user, organization, email, [workspace])

        resp = ws_admin_client.post(
            INVITE_URL,
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]

    def test_org_admin_can_overwrite_pending_invite(
        self, org_admin_client, user, organization, workspace, second_workspace
    ):
        email = "scope-pending-admin@example.com"
        invite = self._pending_invite(
            user, organization, email, [workspace, second_workspace]
        )

        resp = org_admin_client.post(
            INVITE_URL,
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]

    # members/remove and members/reactivate

    def test_ws_admin_remove_turns_off_only_managed_workspace(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False
        assert self._ws_row(target, second_workspace).is_active is True
        assert self._org_row(target, organization).is_active is True

    def test_ws_admin_cannot_remove_member_outside_managed_workspaces(
        self, ws_admin_client, organization, second_workspace, target
    ):
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_ADMIN
        )

        resp = ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert self._ws_row(target, second_workspace).is_active is True
        assert self._org_row(target, organization).is_active is True

    def test_ws_admin_cannot_remove_member_from_their_last_workspace(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.json())
        assert self._ws_row(target, workspace).is_active is True
        assert self._org_row(target, organization).is_active is True

    def test_org_admin_remove_still_removes_from_organization(
        self, org_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = org_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._org_row(target, organization).is_active is False

    def test_ws_admin_cannot_reactivate_member_removed_from_organization(
        self,
        auth_client,
        ws_admin_client,
        organization,
        workspace,
        second_workspace,
        target,
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        removed = auth_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )
        assert removed.status_code == status.HTTP_200_OK, removed.json()
        before = {
            row.workspace_id: row.is_active
            for row in WorkspaceMembership._base_manager.filter(user=target)
        }

        resp = ws_admin_client.post(
            ORG_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert self._org_row(target, organization).is_active is False
        after = {
            row.workspace_id: row.is_active
            for row in WorkspaceMembership._base_manager.filter(user=target)
        }
        assert after == before

    def test_ws_admin_reactivate_restores_only_managed_workspace(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)

        resp = ws_admin_client.post(
            ORG_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is True
        assert self._ws_row(target, second_workspace).is_active is False
        assert self._org_row(target, organization).is_active is True

    def test_ws_admin_remove_then_reactivate_round_trip(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        removed = ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )
        assert removed.status_code == status.HTTP_200_OK, removed.json()
        assert self._org_row(target, organization).is_active is True
        assert self._ws_row(target, workspace).is_active is False
        resp = ws_admin_client.post(
            ORG_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is True
        assert self._ws_row(target, second_workspace).is_active is True

    def test_org_admin_reactivate_still_restores_organization(
        self, auth_client, org_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        removed = auth_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )
        assert removed.status_code == status.HTTP_200_OK, removed.json()

        resp = org_admin_client.post(
            ORG_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._org_row(target, organization).is_active is True
        assert self._ws_row(target, workspace).is_active is True

    # members/role: a single workspace level (ws_level + workspace_id)

    def test_ws_admin_cannot_set_workspace_admin_level(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_ADMIN,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(resp.json())
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_VIEWER

    @pytest.mark.parametrize("row_active", [True, False])
    def test_ws_admin_cannot_change_peer_workspace_admin_row(
        self,
        ws_admin_client,
        organization,
        workspace,
        second_workspace,
        target,
        row_active,
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        WorkspaceMembership._base_manager.filter(
            user=target, workspace=workspace
        ).update(is_active=row_active)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_VIEWER,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(resp.json())
        row = self._ws_row(target, workspace)
        assert row.level == Level.WORKSPACE_ADMIN
        assert row.is_active is row_active

    def test_ws_admin_cannot_set_level_in_unmanaged_workspace(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(second_workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace=second_workspace
        ).exists()

    def test_ws_admin_can_set_level_below_admin_in_managed_workspace(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_MEMBER

    # members/role: organization level

    @pytest.mark.parametrize("with_access", [True, False])
    def test_ws_admin_cannot_promote_viewer_to_member(
        self, ws_admin_client, organization, workspace, target, with_access
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        payload = {"user_id": str(target.id), "org_level": Level.MEMBER}
        if with_access:
            payload["workspace_access"] = [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ]

        resp = ws_admin_client.post(ORG_ROLE_URL, payload, format="json")

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(resp.json())
        org_row = self._org_row(target, organization)
        assert org_row.level == Level.VIEWER
        assert org_row.role == "Viewer"
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_ws_admin_cannot_change_level_offered_by_pending_invite(
        self, ws_admin_client, user, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        invite = self._pending_invite(user, organization, target.email, [workspace])
        invite.level = Level.MEMBER
        invite.save(update_fields=["level"])

        # The org level repeats the membership's, but the invite offers Member.
        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {"user_id": str(target.id), "org_level": Level.VIEWER},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.MEMBER

    # Legacy /accounts/user/role/update/

    def test_legacy_role_update_ws_admin_cannot_grant_workspace_admin(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            LEGACY_ROLE_URL,
            {
                "user_id": str(target.id),
                "new_role": OrganizationRoles.WORKSPACE_ADMIN,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(resp.json())
        row = self._ws_row(target, workspace)
        assert row.level == Level.WORKSPACE_VIEWER

    def test_legacy_role_update_ws_admin_cannot_change_org_level(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            LEGACY_ROLE_URL,
            {
                "user_id": str(target.id),
                "new_role": OrganizationRoles.MEMBER,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert self._org_row(target, organization).level == Level.VIEWER
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_legacy_role_update_ws_admin_can_set_member_level(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            LEGACY_ROLE_URL,
            {
                "user_id": str(target.id),
                "new_role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_MEMBER

    # members/role: the scoped revoke keeps one workspace

    def test_ws_admin_revoke_cannot_take_last_workspace(
        self, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.json())
        row = self._ws_row(target, workspace)
        assert row.is_active is True
        assert row.deleted is False

    def test_two_workspace_admin_revoke_cannot_take_every_workspace(
        self, two_ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = two_ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert self._ws_row(target, workspace).is_active is True
        assert self._ws_row(target, second_workspace).is_active is True

    def test_org_admin_revoke_may_still_take_every_workspace(
        self, org_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = org_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False

    # Reactivate leaves a Workspace Admin row off

    def test_ws_admin_reactivate_leaves_workspace_admin_row_off(
        self, two_ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)

        resp = two_ws_admin_client.post(
            ORG_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False
        assert self._ws_row(target, second_workspace).is_active is True

    def test_ws_admin_reactivate_with_only_workspace_admin_row_is_refused(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        WorkspaceMembership._base_manager.filter(
            user=target, workspace=workspace
        ).update(is_active=False)

        resp = ws_admin_client.post(
            ORG_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert self._ws_row(target, workspace).is_active is False

    # An actor who administers two workspaces, one outside the request's

    def test_two_workspace_admin_can_grant_in_their_other_workspace(
        self, two_ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = two_ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    },
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        second_row = self._ws_row(target, second_workspace)
        assert second_row.is_active is True
        assert second_row.level == Level.WORKSPACE_MEMBER

    def test_two_workspace_admin_remove_turns_off_both_workspaces(
        self,
        two_ws_admin_client,
        organization,
        workspace,
        second_workspace,
        third_workspace,
        target,
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        _add_ws_membership(
            target, third_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = two_ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False
        assert self._ws_row(target, second_workspace).is_active is False
        assert self._ws_row(target, third_workspace).is_active is True
        assert self._org_row(target, organization).is_active is True

    # Refusals for a member who is not active in the organization

    def test_ws_admin_cannot_remove_member_removed_from_organization(
        self, auth_client, ws_admin_client, organization, workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        removed = auth_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )
        assert removed.status_code == status.HTTP_200_OK, removed.json()
        before = self._ws_row(target, workspace)

        resp = ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        org_row = self._org_row(target, organization)
        assert org_row.is_active is False
        assert org_row.deleted is False
        after = self._ws_row(target, workspace)
        assert (after.is_active, after.deleted) == (before.is_active, before.deleted)

    @pytest.mark.parametrize("url", [ORG_REMOVE_URL, ORG_REACTIVATE_URL])
    def test_ws_admin_cannot_remove_or_reactivate_pending_invitee(
        self, ws_admin_client, user, organization, workspace, target, url
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).update(is_active=False)
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)
        invite = self._pending_invite(user, organization, target.email, [workspace])

        if url == ORG_REMOVE_URL:
            resp = ws_admin_client.delete(
                url, {"user_id": str(target.id)}, format="json"
            )
        else:
            resp = ws_admin_client.post(url, {"user_id": str(target.id)}, format="json")

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        org_row = self._org_row(target, organization)
        assert (org_row.is_active, org_row.deleted) == (False, False)
        ws_row = self._ws_row(target, workspace)
        assert (ws_row.is_active, ws_row.deleted) == (False, False)

    # Another Workspace Admin's row, on every route

    def test_ws_admin_cannot_demote_peer_through_workspace_access(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(resp.json())
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_ADMIN

    def test_two_workspace_admin_cannot_revoke_peer_in_their_other_workspace(
        self, two_ws_admin_client, organization, workspace, second_workspace, target
    ):
        # The peer row is in the actor's second workspace, not the request's.
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_ADMIN
        )

        resp = two_ws_admin_client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        second_row = self._ws_row(target, second_workspace)
        assert (second_row.is_active, second_row.deleted) == (True, False)
        assert second_row.level == Level.WORKSPACE_ADMIN

    def test_ws_admin_remove_does_not_turn_off_peer_workspace_admin(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.delete(
            ORG_REMOVE_URL, {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(resp.json())
        assert self._ws_row(target, workspace).is_active is True

    # InviteCancel and InviteResend

    @pytest.mark.parametrize(
        "invite_level, other_workspace", [(Level.VIEWER, True), (Level.MEMBER, False)]
    )
    def test_ws_admin_cannot_cancel_invite_outside_their_scope(
        self,
        ws_admin_client,
        user,
        organization,
        workspace,
        second_workspace,
        invite_level,
        other_workspace,
    ):
        workspaces = [workspace, second_workspace] if other_workspace else [workspace]
        invite = self._pending_invite(
            user, organization, "scope-cancel@example.com", workspaces
        )
        invite.level = invite_level
        invite.save(update_fields=["level"])

        resp = ws_admin_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("INVITE_CANCEL_WS_FORBIDDEN") in str(resp.json())
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING

    @pytest.mark.parametrize(
        "invite_level, other_workspace", [(Level.VIEWER, True), (Level.MEMBER, False)]
    )
    def test_ws_admin_cannot_resend_invite_outside_their_scope(
        self,
        ws_admin_client,
        user,
        organization,
        workspace,
        second_workspace,
        invite_level,
        other_workspace,
    ):
        workspaces = [workspace, second_workspace] if other_workspace else [workspace]
        invite = self._pending_invite(
            user, organization, "scope-resend@example.com", workspaces
        )
        invite.level = invite_level
        invite.save(update_fields=["level"])

        resp = ws_admin_client.post(
            INVITE_RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("INVITE_RESEND_WS_FORBIDDEN") in str(resp.json())
        invite.refresh_from_db()
        assert invite.level == invite_level

    def test_two_workspace_admin_can_cancel_invite_to_their_workspaces(
        self, two_ws_admin_client, user, organization, workspace, second_workspace
    ):
        invite = self._pending_invite(
            user,
            organization,
            "scope-cancel-own@example.com",
            [workspace, second_workspace],
        )

        resp = two_ws_admin_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    def test_managed_workspaces_stay_inside_the_organization(
        self, user, organization, workspace
    ):
        from accounts.services.member_role_service import _revocable_workspace_ids

        actor = _make_user(
            organization, "scope-two-orgs@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        # The same account also administers a workspace of another organization.
        other_org = Organization.objects.create(name="Scope Other Org")
        other_org_row = OrganizationMembership.objects.create(
            user=actor,
            organization=other_org,
            role="Member",
            level=Level.MEMBER,
            is_active=True,
        )
        other_org_workspace = Workspace.objects.create(
            name="Scope Other Org Workspace",
            organization=other_org,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=other_org_workspace,
            user=actor,
            role=Level.to_ws_string(Level.WORKSPACE_ADMIN),
            level=Level.WORKSPACE_ADMIN,
            organization_membership=other_org_row,
            is_active=True,
        )

        managed = _revocable_workspace_ids(organization, actor)

        assert managed == {workspace.id}

    # Remove and Reactivate read the org membership under the lock

    @pytest.mark.parametrize("url", [ORG_REMOVE_URL, ORG_REACTIVATE_URL])
    def test_org_removal_landing_first_is_not_undone(
        self, ws_admin_client, organization, workspace, second_workspace, target, url
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        if url == ORG_REACTIVATE_URL:
            WorkspaceMembership._base_manager.filter(
                user=target, workspace=workspace
            ).update(is_active=False)
        before = {
            row.workspace_id: row.is_active
            for row in WorkspaceMembership._base_manager.filter(user=target)
        }

        with CaptureQueriesContext(connection) as queries:
            with _org_removal_lands_first(target, organization):
                if url == ORG_REMOVE_URL:
                    resp = ws_admin_client.delete(
                        url, {"user_id": str(target.id)}, format="json"
                    )
                else:
                    resp = ws_admin_client.post(
                        url, {"user_id": str(target.id)}, format="json"
                    )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert self._org_row(target, organization).is_active is False
        after = {
            row.workspace_id: row.is_active
            for row in WorkspaceMembership._base_manager.filter(user=target)
        }
        assert after == before
        # The read order alone is not enough: the org membership must also
        # be read through row locks, the account row first, or a removal
        # that commits a moment later is still missed.
        sql = [query["sql"] for query in queries.captured_queries]
        account_locks = _row_locks(queries, User)
        membership_locks = _row_locks(queries, OrganizationMembership)
        assert account_locks, sql
        assert membership_locks, sql
        assert account_locks[0] < membership_locks[0], sql

    # Workspace-scoped remove

    def test_ws_admin_cannot_remove_peer_through_workspace_remove(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_ADMIN)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.delete(
            _ws_remove_url(workspace.id), {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(resp.json())
        row = self._ws_row(target, workspace)
        assert (row.is_active, row.deleted) == (True, False)
        assert row.level == Level.WORKSPACE_ADMIN
        assert self._ws_row(target, second_workspace).is_active is True

    def test_ws_admin_can_still_remove_plain_member_through_workspace_remove(
        self, ws_admin_client, organization, workspace, second_workspace, target
    ):
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _add_ws_membership(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = ws_admin_client.delete(
            _ws_remove_url(workspace.id), {"user_id": str(target.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user=target, workspace=workspace, is_active=True
        ).exists()
        assert self._ws_row(target, second_workspace).is_active is True

    # InviteResend: the level a pending invite offers

    def _backdate(self, invite, days):
        OrganizationInvite.objects.filter(id=invite.id).update(
            created_at=timezone.now() - timedelta(days=days)
        )
        invite.refresh_from_db()
        return invite.created_at

    def test_ws_admin_cannot_raise_invite_level_on_resend(
        self, ws_admin_client, user, organization, workspace
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-raise@example.com", [workspace]
        )
        created_at = self._backdate(invite, 2)

        resp = ws_admin_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.id), "org_level": Level.MEMBER},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        from accounts.services.invite_grants import InviteGrantRefused

        assert InviteGrantRefused.message in str(resp.json())
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        assert invite.created_at == created_at
        assert invite.invited_by_id == user.id
        assert invite.status == InviteStatus.PENDING

    @pytest.mark.parametrize("send_level", [True, False])
    def test_ws_admin_can_resend_at_the_same_level(
        self, ws_admin_client, user, organization, workspace, send_level
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-same@example.com", [workspace]
        )
        created_at = self._backdate(invite, 2)
        payload = {"invite_id": str(invite.id)}
        if send_level:
            payload["org_level"] = Level.VIEWER

        resp = ws_admin_client.post(INVITE_RESEND_URL, payload, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        assert invite.created_at > created_at
        assert invite.invited_by_id == user.id

    def test_ws_admin_cannot_revive_expired_invite_on_resend(
        self, ws_admin_client, user, organization, workspace
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-expired@example.com", [workspace]
        )
        created_at = self._backdate(invite, 30)
        assert invite.is_expired

        resp = ws_admin_client.post(
            INVITE_RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.created_at == created_at
        assert invite.is_expired

    def test_org_admin_can_change_invite_level_on_resend(
        self, org_admin_client, user, organization, workspace
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-admin@example.com", [workspace]
        )

        resp = org_admin_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.id), "org_level": Level.MEMBER},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.MEMBER

    @pytest.mark.parametrize("send_level", [True, False])
    def test_org_admin_can_resend_invite_at_their_own_level(
        self, org_admin_client, user, organization, workspace, send_level
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-peer@example.com", [workspace]
        )
        invite.level = Level.ADMIN
        invite.save(update_fields=["level"])
        created_at = self._backdate(invite, 2)
        payload = {"invite_id": str(invite.id)}
        if send_level:
            payload["org_level"] = Level.ADMIN

        resp = org_admin_client.post(INVITE_RESEND_URL, payload, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.ADMIN
        assert invite.created_at > created_at

    @pytest.mark.parametrize(
        "invite_level, org_level",
        [(Level.ADMIN, Level.MEMBER), (Level.OWNER, None)],
        ids=["lowers-admin-invite", "owner-invite"],
    )
    def test_org_admin_cannot_resend_invite_they_do_not_outrank(
        self, org_admin_client, user, organization, workspace, invite_level, org_level
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-above@example.com", [workspace]
        )
        invite.level = invite_level
        invite.save(update_fields=["level"])
        created_at = self._backdate(invite, 2)
        payload = {"invite_id": str(invite.id)}
        if org_level is not None:
            payload["org_level"] = org_level

        resp = org_admin_client.post(INVITE_RESEND_URL, payload, format="json")

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.level == invite_level
        assert invite.created_at == created_at

    def test_org_admin_can_raise_member_invite_to_admin_on_resend(
        self, org_admin_client, user, organization, workspace
    ):
        invite = self._pending_invite(
            user, organization, "scope-resend-raise-admin@example.com", [workspace]
        )
        invite.level = Level.MEMBER
        invite.save(update_fields=["level"])
        created_at = self._backdate(invite, 2)

        resp = org_admin_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.id), "org_level": Level.ADMIN},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.ADMIN
        assert invite.created_at > created_at

    @pytest.mark.parametrize("org_level", [Level.ADMIN, Level.OWNER])
    def test_ws_admin_cannot_set_a_different_level_on_resend(
        self, ws_admin_client, user, organization, workspace, org_level
    ):
        # Nothing is below Viewer, so any other level is a change upward.
        invite = self._pending_invite(
            user, organization, "scope-resend-other@example.com", [workspace]
        )
        created_at = self._backdate(invite, 2)

        resp = ws_admin_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.id), "org_level": org_level},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        assert invite.created_at == created_at
        assert invite.invited_by_id == user.id

    # InviteCancel: only an invite the actor could have sent

    @pytest.mark.parametrize(
        "invite_level, ws_level, other_workspace",
        [
            (Level.MEMBER, Level.WORKSPACE_MEMBER, False),
            (Level.VIEWER, Level.WORKSPACE_MEMBER, True),
            (Level.VIEWER, Level.WORKSPACE_ADMIN, False),
        ],
        ids=["member-invite", "unmanaged-workspace", "workspace-admin-offer"],
    )
    def test_ws_admin_cannot_cancel_invite_they_could_not_send(
        self,
        ws_admin_client,
        organization,
        workspace,
        second_workspace,
        invite_level,
        ws_level,
        other_workspace,
    ):
        sender = _make_user(
            organization, "scope-cancel-sender@futureagi.com", "Admin", Level.ADMIN
        )
        workspaces = [workspace, second_workspace] if other_workspace else [workspace]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email="scope-cancel-sent@example.com",
            level=invite_level,
            workspace_access=[
                {"workspace_id": str(ws.id), "level": ws_level} for ws in workspaces
            ],
            invited_by=sender,
            status=InviteStatus.PENDING,
        )
        before = list(invite.workspace_access)

        resp = ws_admin_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == invite_level
        assert invite.workspace_access == before
        assert invite.invited_by_id == sender.id

    def test_ws_admin_can_cancel_viewer_invite_inside_their_workspace(
        self, ws_admin_client, user, organization, workspace
    ):
        invite = self._pending_invite(
            user, organization, "scope-cancel-viewer@example.com", [workspace]
        )

        resp = ws_admin_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    def _invite_at_level(self, user, organization, workspaces, invite_level):
        invite = self._pending_invite(
            user, organization, "scope-cancel-level@example.com", workspaces
        )
        invite.level = invite_level
        invite.save(update_fields=["level"])
        return invite

    @pytest.mark.parametrize("invite_level", [Level.VIEWER, Level.MEMBER])
    def test_org_admin_can_cancel_lower_level_invite(
        self,
        org_admin_client,
        user,
        organization,
        workspace,
        second_workspace,
        invite_level,
    ):
        invite = self._invite_at_level(
            user, organization, [workspace, second_workspace], invite_level
        )

        resp = org_admin_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    @pytest.mark.parametrize("invite_level", [Level.ADMIN, Level.OWNER])
    def test_org_admin_cannot_cancel_invite_at_or_above_their_level(
        self, org_admin_client, user, organization, workspace, invite_level
    ):
        invite = self._invite_at_level(user, organization, [workspace], invite_level)

        resp = org_admin_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == invite_level

    @pytest.mark.parametrize("invite_level", [Level.ADMIN, Level.OWNER])
    def test_owner_can_cancel_admin_and_owner_invites(
        self, auth_client, user, organization, workspace, invite_level
    ):
        invite = self._invite_at_level(user, organization, [workspace], invite_level)

        resp = auth_client.delete(
            INVITE_CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

    # DELETE /accounts/workspaces/<id>/members/<member_id>/

    def _ws_row_with_role(self, account, workspace, organization, ws_level):
        """A workspace row whose role holds the stored value, which this
        route compares rather than the level."""
        _add_ws_membership(account, workspace, organization, ws_level)
        WorkspaceMembership._base_manager.filter(
            user=account, workspace=workspace
        ).update(role=Level.to_ws_role(ws_level))
        return self._ws_row(account, workspace)

    @pytest.fixture
    def role_ws_admin(self, organization, workspace):
        """Org Member who is Workspace Admin of ``workspace`` only."""
        actor = _make_user(
            organization, "scope-role-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        self._ws_row_with_role(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    @pytest.fixture
    def role_ws_admin_client(self, role_ws_admin, workspace):
        return _make_client(role_ws_admin, workspace)

    def test_ws_admin_cannot_remove_peer_through_workspace_member_delete(
        self, role_ws_admin_client, organization, workspace, second_workspace, target
    ):
        self._ws_row_with_role(target, workspace, organization, Level.WORKSPACE_ADMIN)
        self._ws_row_with_role(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = role_ws_admin_client.delete(
            _ws_member_delete_url(workspace.id, target.id)
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(resp.json())
        row = self._ws_row(target, workspace)
        assert (row.is_active, row.deleted) == (True, False)
        assert row.level == Level.WORKSPACE_ADMIN

    def test_ws_admin_cannot_remove_org_admin_through_workspace_member_delete(
        self, role_ws_admin_client, organization, workspace, second_workspace
    ):
        org_admin = _make_user(
            organization, "scope-delete-orgadmin@futureagi.com", "Admin", Level.ADMIN
        )
        self._ws_row_with_role(
            org_admin, workspace, organization, Level.WORKSPACE_MEMBER
        )
        self._ws_row_with_role(
            org_admin, second_workspace, organization, Level.WORKSPACE_MEMBER
        )

        resp = role_ws_admin_client.delete(
            _ws_member_delete_url(workspace.id, org_admin.id)
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("CANNOT_REMOVE_ORG_ADMIN_FROM_WS") in str(resp.json())
        assert self._ws_row(org_admin, workspace).is_active is True

    def test_ws_admin_cannot_remove_last_workspace_through_workspace_member_delete(
        self, role_ws_admin_client, organization, workspace, target
    ):
        self._ws_row_with_role(target, workspace, organization, Level.WORKSPACE_VIEWER)

        resp = role_ws_admin_client.delete(
            _ws_member_delete_url(workspace.id, target.id)
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.json())
        assert self._ws_row(target, workspace).is_active is True

    def test_ws_admin_can_remove_plain_member_through_workspace_member_delete(
        self, role_ws_admin_client, organization, workspace, second_workspace, target
    ):
        self._ws_row_with_role(target, workspace, organization, Level.WORKSPACE_VIEWER)
        self._ws_row_with_role(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = role_ws_admin_client.delete(
            _ws_member_delete_url(workspace.id, target.id)
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False
        assert self._ws_row(target, second_workspace).is_active is True

    @pytest.mark.parametrize(
        "ws_level", [Level.WORKSPACE_MEMBER, Level.WORKSPACE_ADMIN]
    )
    def test_org_admin_can_still_remove_through_workspace_member_delete(
        self, role_ws_admin, org_admin_client, organization, workspace, target, ws_level
    ):
        # The target's only workspace; for a Workspace Admin target,
        # role_ws_admin is the other admin there.
        self._ws_row_with_role(target, workspace, organization, ws_level)

        resp = org_admin_client.delete(_ws_member_delete_url(workspace.id, target.id))

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False

    def test_ws_admin_cannot_remove_themselves_through_workspace_member_delete(
        self,
        role_ws_admin,
        role_ws_admin_client,
        organization,
        workspace,
        second_workspace,
    ):
        # A second workspace, so the last-workspace rule is not what refuses.
        self._ws_row_with_role(
            role_ws_admin, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        resp = role_ws_admin_client.delete(
            _ws_member_delete_url(workspace.id, role_ws_admin.id)
        )

        # Their own row here is a Workspace Admin row, and only an org Admin
        # or Owner turns one off.
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(resp.json())
        row = self._ws_row(role_ws_admin, workspace)
        assert (row.is_active, row.deleted) == (True, False)
        assert row.level == Level.WORKSPACE_ADMIN

    def test_ws_member_delete_counts_workspaces_after_taking_the_locks(
        self, role_ws_admin_client, organization, workspace, second_workspace, target
    ):
        self._ws_row_with_role(target, workspace, organization, Level.WORKSPACE_VIEWER)
        self._ws_row_with_role(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        with CaptureQueriesContext(connection) as queries:
            with _workspace_removal_lands_first(target, second_workspace):
                resp = role_ws_admin_client.delete(
                    _ws_member_delete_url(workspace.id, target.id)
                )

        # The removal from the other workspace landed first, so this one
        # would take the member's last workspace.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
        assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.json())
        assert self._ws_row(target, workspace).is_active is True
        assert self._ws_row(target, second_workspace).is_active is False
        sql = [query["sql"] for query in queries.captured_queries]
        assert _row_locks(queries, User), sql
        assert _row_locks(queries, OrganizationMembership), sql

    def test_ws_member_delete_locks_before_the_write(
        self, role_ws_admin_client, organization, workspace, second_workspace, target
    ):
        self._ws_row_with_role(target, workspace, organization, Level.WORKSPACE_VIEWER)
        self._ws_row_with_role(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        with CaptureQueriesContext(connection) as queries:
            resp = role_ws_admin_client.delete(
                _ws_member_delete_url(workspace.id, target.id)
            )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert self._ws_row(target, workspace).is_active is False
        assert self._ws_row(target, second_workspace).is_active is True
        sql = [query["sql"] for query in queries.captured_queries]
        account_locks = _row_locks(queries, User)
        row_locks = _row_locks(queries, WorkspaceMembership)
        writes = _row_writes(queries, WorkspaceMembership)
        assert account_locks, sql
        assert row_locks, sql
        assert writes, sql
        assert account_locks[0] < row_locks[0] < writes[0], sql

    def test_ws_member_delete_locks_the_workspace_admin_rows_with_the_member(
        self, role_ws_admin_client, organization, workspace, second_workspace, target
    ):
        """The member's row and the workspace's Workspace Admin rows are locked
        in one statement, in id order, before the last-admin count: two
        removals of different admins then wait on each other, and neither
        holds a row the other needs first."""
        self._ws_row_with_role(target, workspace, organization, Level.WORKSPACE_VIEWER)
        self._ws_row_with_role(
            target, second_workspace, organization, Level.WORKSPACE_VIEWER
        )

        with CaptureQueriesContext(connection) as queries:
            resp = role_ws_admin_client.delete(
                _ws_member_delete_url(workspace.id, target.id)
            )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        table = f'"{WorkspaceMembership._meta.db_table}"'
        row_locks = [
            query["sql"]
            for query in queries.captured_queries
            if table in query["sql"] and "FOR UPDATE" in query["sql"]
        ]
        admin_locks = [
            sql_text
            for sql_text in row_locks
            if OrganizationRoles.WORKSPACE_ADMIN.value in sql_text
            and "ORDER BY" in sql_text
        ]
        assert admin_locks, row_locks


def _row_locks(queries, model):
    """Positions of the captured statements that lock rows of ``model``'s
    table. ``User.lock_row`` takes FOR NO KEY UPDATE, the membership rows
    are taken FOR UPDATE."""
    table = f'"{model._meta.db_table}"'
    return [
        i
        for i, query in enumerate(queries.captured_queries)
        if table in query["sql"]
        and ("FOR UPDATE" in query["sql"] or "FOR NO KEY UPDATE" in query["sql"])
    ]


def _row_writes(queries, model):
    """Positions of the captured UPDATE statements on ``model``'s table."""
    prefix = f'UPDATE "{model._meta.db_table}"'
    return [
        i
        for i, query in enumerate(queries.captured_queries)
        if query["sql"].startswith(prefix)
    ]


def _workspace_removal_lands_first(target, workspace):
    """Patch the lock helper the workspace member delete takes so that, just
    before the locks, ``target``'s row in ``workspace`` is turned off: what
    that route sees when another removal of the target commits first."""
    from accounts.utils import lock_account_and_membership as real

    def _lock(org, target_user):
        WorkspaceMembership._base_manager.filter(
            user=target, workspace=workspace
        ).update(is_active=False)
        return real(org, target_user)

    return patch(
        "accounts.views.workspace.lock_account_and_membership",
        side_effect=_lock,
    )


def _org_removal_lands_first(target, organization):
    """Patch the lock helper the scoped remove and reactivate take so that,
    just before the locks, ``target``'s org membership is turned off: what
    they see when an org Admin's removal of the target commits first."""
    from accounts.utils import lock_account_and_membership as real

    def _lock(org, target_user):
        OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).update(is_active=False)
        return real(org, target_user)

    return patch(
        "accounts.views.rbac_views.lock_account_and_membership",
        side_effect=_lock,
    )


# ===================================================================
# Workspace levels below org Admin on the org member role route
# ===================================================================


def _deny_custom_roles(monkeypatch):
    """Deny the custom roles entitlement, leaving other features as they are."""
    import tfc.ee_gating as ee_gating

    allowed_check = ee_gating.check_ee_feature
    custom_roles = ee_gating.EEFeature.CUSTOM_ROLES.value

    def check_ee_feature(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) == custom_roles:
            raise ee_gating.FeatureUnavailable(feature)
        return allowed_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", check_ee_feature)


@pytest.fixture(params=["on", "off"])
def custom_roles_mode(request, monkeypatch):
    """Run with the custom roles entitlement allowed ("on", the default for
    accounts tests) and denied ("off").

    ``update_member_role`` does not read the entitlement itself (only the
    view does), so the service tests run the same code in both modes; the
    "off" run shows the limits below org Admin hold without relying on it."""
    if request.param == "off":
        _deny_custom_roles(monkeypatch)
    return request.param


@pytest.mark.integration
@pytest.mark.api
class TestMemberRoleSubAdminLimits:
    """Below org Admin, every workspace level the org member role route writes
    (the ws_level pair and each workspace_access entry, on the membership or
    a pending invite) must be below Workspace Admin, in a workspace the actor
    administers, whether the custom roles entitlement is on or off. Org Admin
    and above are not limited."""

    @pytest.fixture
    def second_workspace(self, organization, user):
        return Workspace.objects.create(
            name="WS Sub Admin Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    def _ws_admin_org_member(self, organization, workspace, email):
        actor = _make_user(organization, email, "Member", Level.MEMBER)
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    def _org_viewer_ws_viewer(self, organization, workspace, email):
        user = _make_user(organization, email, "Viewer", Level.VIEWER)
        _add_ws_membership(user, workspace, organization, Level.WORKSPACE_VIEWER)
        return user

    def _ws_rows(self, target, organization):
        return sorted(
            (str(m.workspace_id), m.level, m.is_active)
            for m in WorkspaceMembership._base_manager.filter(
                user=target, workspace__organization=organization
            )
        )

    def _post_ws_level(self, client, target, workspace, ws_level):
        return client.post(
            ORG_ROLE_URL,
            {
                "user_id": str(target.id),
                "ws_level": ws_level,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    def _set_ws_level(self, organization, actor, target, workspace, ws_level):
        return member_role_service.update_member_role(
            organization=organization,
            actor=actor,
            target_user_id=target.id,
            ws_level=ws_level,
            workspace_id=workspace.id,
        )

    def _set_workspace_access(self, organization, actor, target, entries):
        # The target's current org level, sent unchanged, as the workspace
        # access edit does.
        return member_role_service.update_member_role(
            organization=organization,
            actor=actor,
            target_user_id=target.id,
            org_level=Level.VIEWER,
            workspace_access=entries,
            workspace_access_provided=True,
        )

    def _org_level(self, target, organization):
        return OrganizationMembership.all_objects.get(
            user=target, organization=organization
        ).level

    def test_route_closed_over_http_with_custom_roles_off(
        self, organization, workspace, monkeypatch
    ):
        # Route-closed check only: with the entitlement off the view refuses
        # the request before the service runs, so this does not exercise the
        # limits below org Admin. The service tests below cover that mode.
        _deny_custom_roles(monkeypatch)
        actor = self._ws_admin_org_member(
            organization, workspace, "sublim-closed-actor@x.com"
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, "sublim-closed-target@x.com"
        )
        before = self._ws_rows(target, organization)

        resp = self._post_ws_level(
            _make_client(actor, workspace), target, workspace, Level.WORKSPACE_ADMIN
        )

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED, resp.json()
        assert self._ws_rows(target, organization) == before

    def test_ws_viewer_actor_cannot_set_ws_level(
        self, organization, workspace, custom_roles_mode
    ):
        # Actor's own level in the workspace is Workspace Viewer.
        actor = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-own-actor-{custom_roles_mode}@x.com"
        )
        assert (
            get_effective_workspace_level(
                actor, workspace.id, organization=organization
            )
            == Level.WORKSPACE_VIEWER
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-own-target-{custom_roles_mode}@x.com"
        )
        before = self._ws_rows(target, organization)

        with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
            self._set_ws_level(
                organization, actor, target, workspace, Level.WORKSPACE_MEMBER
            )

        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        assert self._ws_rows(target, organization) == before

    def test_ws_member_actor_cannot_grant_their_own_level(
        self, organization, workspace, custom_roles_mode
    ):
        # A Workspace Member seat is not enough: the actor must administer
        # the workspace, even to grant a level equal to their own.
        actor = _make_user(
            organization,
            f"sublim-wsmember-actor-{custom_roles_mode}@x.com",
            "Member",
            Level.MEMBER,
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_MEMBER)
        target = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-wsmember-target-{custom_roles_mode}@x.com"
        )
        before = self._ws_rows(target, organization)

        with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
            self._set_ws_level(
                organization, actor, target, workspace, Level.WORKSPACE_MEMBER
            )

        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        assert self._ws_rows(target, organization) == before

    def test_access_entry_for_workspace_held_below_admin_is_refused(
        self, organization, workspace, second_workspace, custom_roles_mode
    ):
        # The actor administers ``workspace`` but only holds a Workspace
        # Member seat in ``second_workspace``; an entry for the latter is
        # refused even at Workspace Viewer, and nothing is written.
        actor = self._ws_admin_org_member(
            organization, workspace, f"sublim-held-actor-{custom_roles_mode}@x.com"
        )
        _add_ws_membership(
            actor, second_workspace, organization, Level.WORKSPACE_MEMBER
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-held-target-{custom_roles_mode}@x.com"
        )
        before = self._ws_rows(target, organization)

        with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
            self._set_workspace_access(
                organization,
                actor,
                target,
                [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                ],
            )

        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        assert self._ws_rows(target, organization) == before
        assert self._org_level(target, organization) == Level.VIEWER

    def test_access_entry_for_unadministered_workspace_is_refused(
        self, organization, workspace, second_workspace, custom_roles_mode
    ):
        # The actor has no seat in second_workspace. The entry has no level;
        # the workspace scope check refuses it before any level is looked at.
        actor = self._ws_admin_org_member(
            organization, workspace, f"sublim-acc2-actor-{custom_roles_mode}@x.com"
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-acc2-target-{custom_roles_mode}@x.com"
        )
        before = self._ws_rows(target, organization)

        with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
            self._set_workspace_access(
                organization,
                actor,
                target,
                [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                    {"workspace_id": str(second_workspace.id)},
                ],
            )

        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        assert self._ws_rows(target, organization) == before
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace=second_workspace
        ).exists()

    def test_ws_admin_member_cannot_grant_ws_admin_on_pending_invite(
        self, user, organization, workspace, custom_roles_mode
    ):
        actor = self._ws_admin_org_member(
            organization, workspace, f"sublim-inv-actor-{custom_roles_mode}@x.com"
        )
        # Target: invited, not accepted yet.
        target = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-inv-target-{custom_roles_mode}@x.com"
        )
        OrganizationMembership.objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        invite_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.VIEWER,
            workspace_access=invite_access,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        before = self._ws_rows(target, organization)

        with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
            self._set_workspace_access(
                organization,
                actor,
                target,
                [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}],
            )

        assert refused.value.code == "WS_ROLE_ASSIGN_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.VIEWER
        assert invite.workspace_access == invite_access
        assert self._ws_rows(target, organization) == before

    def test_ws_admin_member_can_grant_below_ws_admin_over_http(
        self, organization, workspace
    ):
        actor = self._ws_admin_org_member(
            organization, workspace, "sublim-ok-http-actor@x.com"
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, "sublim-ok-http-target@x.com"
        )

        resp = self._post_ws_level(
            _make_client(actor, workspace), target, workspace, Level.WORKSPACE_MEMBER
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert resp.json()["result"]["changes"]["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        ws_mem = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert ws_mem.level == Level.WORKSPACE_MEMBER

    def test_org_admin_can_grant_ws_admin_over_http(self, organization, workspace):
        org_admin = _make_user(
            organization, "sublim-admin-http-actor@x.com", "Admin", Level.ADMIN
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, "sublim-admin-http-target@x.com"
        )

        resp = self._post_ws_level(
            _make_client(org_admin, workspace),
            target,
            workspace,
            Level.WORKSPACE_ADMIN,
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        ws_mem = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert ws_mem.level == Level.WORKSPACE_ADMIN

    def test_org_admin_can_grant_ws_admin(
        self, organization, workspace, custom_roles_mode
    ):
        org_admin = _make_user(
            organization,
            f"sublim-admin-actor-{custom_roles_mode}@x.com",
            "Admin",
            Level.ADMIN,
        )
        target = self._org_viewer_ws_viewer(
            organization, workspace, f"sublim-admin-target-{custom_roles_mode}@x.com"
        )

        changes = self._set_ws_level(
            organization, org_admin, target, workspace, Level.WORKSPACE_ADMIN
        )

        assert changes["ws_level"]["new"] == Level.WORKSPACE_ADMIN
        ws_mem = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert ws_mem.level == Level.WORKSPACE_ADMIN


# ===================================================================
# Org level checked again under the row locks
# ===================================================================


def _own_row_locks(queries, model, clause):
    """Positions of the captured statements that select rows of ``model``'s
    table itself with the lock ``clause``. Unlike ``_row_locks``, a lock on
    another table whose subquery reads this one is left out."""
    prefix = f'SELECT "{model._meta.db_table}".'
    return [
        i
        for i, query in enumerate(queries.captured_queries)
        if query["sql"].startswith(prefix) and clause in query["sql"]
    ]


def _promotion_lands_after_the_check(target, organization):
    """Patch the level check ``update_member_role`` makes before its
    transaction so that, just after it passes, ``target``'s org membership is
    raised to Admin: what the update sees when an org Admin's promotion of
    the target commits in between."""
    from accounts.services.member_role_service import (
        _check_sub_admin_level_change as real,
    )

    def _check(**kwargs):
        real(**kwargs)
        OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).update(level=Level.ADMIN, role=Level.to_org_string(Level.ADMIN))

    return patch(
        "accounts.services.member_role_service._check_sub_admin_level_change",
        side_effect=_check,
    )


def _invite_level_lands_after_the_check(invite, level):
    """Patch the level check ``update_member_role`` makes before its
    transaction so that, just after it passes, ``invite`` offers ``level``:
    what the update sees when an org Admin's change to the invite commits in
    between."""
    from accounts.services.member_role_service import (
        _check_sub_admin_level_change as real,
    )

    def _check(**kwargs):
        real(**kwargs)
        OrganizationInvite.objects.filter(pk=invite.pk).update(level=level)

    return patch(
        "accounts.services.member_role_service._check_sub_admin_level_change",
        side_effect=_check,
    )


def _invite_lands_after_the_locks(created, **invite_fields):
    """Patch the level check ``_apply_org_level_change`` makes after taking
    its row locks so that, just before it, a pending invite is created from
    ``invite_fields`` and appended to ``created``: what the update sees when
    an invite for the target commits after the locks were taken."""
    from tfc.permissions.utils import can_invite_at_level as real

    def _check(actor_level, target_level):
        if not created:
            created.append(OrganizationInvite.objects.create(**invite_fields))
        return real(actor_level, target_level)

    return patch(
        "accounts.services.member_role_service.can_invite_at_level",
        side_effect=_check,
    )


@pytest.mark.integration
@pytest.mark.api
class TestMemberRoleSubAdminRecheck:
    """Below org Admin, the org level the route writes back and the pending
    invites it rewrites are read again under row locks: a role change or an
    invite level that lands after the first check refuses the update, and an
    invite created after the locks keeps what its creator wrote."""

    @pytest.fixture
    def actor(self, organization, workspace):
        """Org Member who is Workspace Admin of ``workspace``."""
        actor = _make_user(
            organization, "recheck-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    @pytest.fixture
    def target(self, organization, workspace):
        """Org Viewer with a Workspace Viewer row in ``workspace``."""
        target = _make_user(
            organization, "recheck-target@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        return target

    def _org_row(self, target, organization):
        return OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )

    def _ws_row(self, target, workspace):
        return WorkspaceMembership._base_manager.get(user=target, workspace=workspace)

    def _invite_for(self, inviter, organization, workspace, target, level):
        return OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=level,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
            ],
            invited_by=inviter,
            status=InviteStatus.PENDING,
        )

    def _set_org_level(self, organization, actor, target, org_level, **kwargs):
        return member_role_service.update_member_role(
            organization=organization,
            actor=actor,
            target_user_id=target.id,
            org_level=org_level,
            **kwargs,
        )

    def test_promotion_landing_after_the_check_is_not_overwritten(
        self, organization, workspace, actor, target
    ):
        with _promotion_lands_after_the_check(target, organization):
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._set_org_level(organization, actor, target, Level.VIEWER)

        assert refused.value.code == "ROLE_ASSIGN_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        org_row = self._org_row(target, organization)
        assert org_row.level == Level.ADMIN
        assert org_row.role == Level.to_org_string(Level.ADMIN)
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_invite_level_landing_after_the_check_is_not_overwritten(
        self, user, organization, workspace, actor, target
    ):
        invite = self._invite_for(user, organization, workspace, target, Level.VIEWER)

        with _invite_level_lands_after_the_check(invite, Level.MEMBER):
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._set_org_level(organization, actor, target, Level.VIEWER)

        assert refused.value.code == "ROLE_ASSIGN_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.MEMBER
        assert self._org_row(target, organization).level == Level.VIEWER

    def test_invite_created_after_the_locks_is_not_rewritten(
        self, user, organization, workspace, actor, target
    ):
        invite_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        created = []

        with _invite_lands_after_the_locks(
            created,
            organization=organization,
            target_email=target.email,
            level=Level.MEMBER,
            workspace_access=invite_access,
            invited_by=user,
            status=InviteStatus.PENDING,
        ):
            changes = self._set_org_level(
                organization,
                actor,
                target,
                Level.VIEWER,
                workspace_access=[
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
                workspace_access_provided=True,
            )

        assert len(created) == 1
        assert changes["org_level"] == {"old": Level.VIEWER, "new": Level.VIEWER}
        assert self._ws_row(target, workspace).level == Level.WORKSPACE_MEMBER
        invite = created[0]
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.MEMBER
        assert invite.workspace_access == invite_access

    def test_sub_admin_update_locks_the_invites_before_the_membership(
        self, user, organization, workspace, actor, target
    ):
        self._invite_for(user, organization, workspace, target, Level.VIEWER)

        with CaptureQueriesContext(connection) as queries:
            changes = self._set_org_level(organization, actor, target, Level.VIEWER)

        assert changes["org_level"] == {"old": Level.VIEWER, "new": Level.VIEWER}
        sql = [query["sql"] for query in queries.captured_queries]
        invite_table = f'"{OrganizationInvite._meta.db_table}"'
        pk_order = f'ORDER BY {invite_table}."{OrganizationInvite._meta.pk.column}" ASC'
        account_locks = _own_row_locks(queries, User, "FOR NO KEY UPDATE")
        invite_locks = _own_row_locks(queries, OrganizationInvite, "FOR UPDATE")
        membership_locks = _own_row_locks(queries, OrganizationMembership, "FOR UPDATE")
        writes = _row_writes(queries, OrganizationMembership)
        assert account_locks, sql
        assert invite_locks, sql
        assert membership_locks, sql
        assert writes, sql
        assert pk_order in sql[invite_locks[0]], sql
        assert account_locks[0] < invite_locks[0] < membership_locks[0] < writes[0], sql


# ===================================================================
# Invite accept and the role update take the rows in the same order
# ===================================================================

THREAD_TIMEOUT_S = 30


def _run_in_thread(target):
    """Run ``target`` on its own DB connection and return its outcome."""
    outcome = {}

    def runner():
        try:
            outcome["value"] = target()
        except Exception as exc:  # noqa: BLE001 - surfaced to the test thread
            outcome["error"] = exc
        finally:
            connection.close()

    thread = threading.Thread(target=runner)
    thread.start()
    return thread, outcome


def _wait_for_a_lock_waiter():
    """Poll until another session is blocked on a row lock."""
    deadline = time.monotonic() + THREAD_TIMEOUT_S
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return True
            time.sleep(0.05)
    return False


def _accept_pauses_after_the_membership_write(locked, release):
    """Pause ``OrganizationInvite.accept`` at its first workspace lookup: after
    it has written the org membership row and before it saves the invite. A
    role update started there finds the rows accept holds at that point, so
    the test shows the lock order rather than a pause inside it."""
    manager = Workspace._base_manager
    real = manager.get

    def get_and_hold(*args, **kwargs):
        row = real(*args, **kwargs)
        if not locked.is_set():
            locked.set()
            release.wait(THREAD_TIMEOUT_S)
        return row

    return patch.object(manager, "get", get_and_hold)


def _invitee(organization, email):
    """An org Viewer invited but not accepted yet: the org membership row is
    there, turned off."""
    target = _make_user(organization, email, "Viewer", Level.VIEWER)
    OrganizationMembership._base_manager.filter(
        user=target, organization=organization
    ).update(is_active=False)
    return target


def _offer_invite(inviter, organization, workspace, target, level):
    """A pending invite for ``target`` at ``level``, with Workspace Viewer
    access to ``workspace``."""
    return OrganizationInvite.objects.create(
        organization=organization,
        target_email=target.email,
        level=level,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ],
        invited_by=inviter,
        status=InviteStatus.PENDING,
    )


@pytest.mark.integration
@pytest.mark.api
class TestInviteAcceptRaceWithRoleUpdate:
    """A sign-in that accepts a pending invite and a role update by a
    Workspace Admin below org Admin both lock the account row first, so the
    update waits for the accept to commit instead of deadlocking with it."""

    @pytest.mark.django_db(transaction=True)
    def test_role_update_waits_for_the_sign_in_accept(
        self, user, organization, workspace
    ):
        suffix = uuid.uuid4().hex[:8]
        actor = _make_user(
            organization, f"race-actor-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        target = _invitee(organization, f"race-target-{suffix}@futureagi.com")
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
        locked = threading.Event()
        release = threading.Event()

        def sign_in_accept():
            # Signing in accepts every pending invite of the account.
            return accept_pending_invites(User.objects.get(pk=target.pk))

        def role_update():
            # The view sets the request's organization before the service runs.
            set_workspace_context(organization=organization)
            # The target's org level, sent unchanged, with a workspace level
            # other than the invite's.
            return member_role_service.update_member_role(
                organization=organization,
                actor=User.objects.get(pk=actor.pk),
                target_user_id=target.id,
                org_level=Level.VIEWER,
                workspace_access=access,
                workspace_access_provided=True,
            )

        updating = None
        with _accept_pauses_after_the_membership_write(locked, release):
            accepting, accept_outcome = _run_in_thread(sign_in_accept)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), accept_outcome
                updating, update_outcome = _run_in_thread(role_update)
                blocked = _wait_for_a_lock_waiter()
                updating.join(0.5)
                waited = updating.is_alive()
            finally:
                release.set()
                accepting.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        assert blocked, "the role update never waited on the accept's account lock"
        assert waited, update_outcome
        assert not accepting.is_alive(), "the accept did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else.
        assert "error" not in accept_outcome, accept_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        changes = update_outcome["value"]
        assert changes["org_level"] == {"old": Level.VIEWER, "new": Level.VIEWER}
        # The accept committed first and applied the invite; the role update,
        # which waited, found no pending invite left to rewrite.
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        assert invite.accepted_by_id == target.id
        org_row = OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )
        assert (org_row.is_active, org_row.deleted) == (True, False)
        assert org_row.level == invite.level == Level.VIEWER
        assert org_row.role == Level.to_org_string(Level.VIEWER)
        # The role update ran after it, so its workspace level is the one kept.
        ws_row = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert (ws_row.is_active, ws_row.deleted) == (True, False)
        assert ws_row.level == Level.WORKSPACE_MEMBER


@pytest.mark.integration
@pytest.mark.api
class TestInviteAcceptLockOrder:
    """``OrganizationInvite.accept`` locks the account row, then its own
    invite row, before it writes the org membership, and applies the invite
    as it reads it under that lock."""

    def test_accept_locks_the_account_then_the_invite_before_the_membership(
        self, user, organization, workspace
    ):
        target = _invitee(organization, "accept-order@futureagi.com")
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)

        with CaptureQueriesContext(connection) as queries:
            invite.accept(target)

        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        sql = [query["sql"] for query in queries.captured_queries]
        account_locks = _own_row_locks(queries, User, "FOR NO KEY UPDATE")
        invite_locks = _own_row_locks(queries, OrganizationInvite, "FOR UPDATE")
        writes = _row_writes(queries, OrganizationMembership)
        assert account_locks, sql
        assert invite_locks, sql
        assert writes, sql
        assert account_locks[0] < invite_locks[0] < writes[0], sql

    def test_accept_applies_the_invite_level_read_under_the_lock(
        self, user, organization, workspace
    ):
        target = _invitee(organization, "accept-reread@futureagi.com")
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        # A change to the invite commits after this object was loaded.
        OrganizationInvite.objects.filter(pk=invite.pk).update(level=Level.MEMBER)
        assert invite.level == Level.VIEWER

        invite.accept(target)

        org_row = OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )
        assert org_row.is_active is True
        assert org_row.level == Level.MEMBER
        assert org_row.role == Level.to_org_string(Level.MEMBER)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.level == Level.MEMBER


def _past_validity():
    return timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 1)


def _membership_rows(target):
    """Every org and workspace membership row of ``target``, with its state."""
    org_rows = OrganizationMembership._base_manager.filter(user=target)
    ws_rows = WorkspaceMembership._base_manager.filter(user=target)
    fields = ("pk", "is_active", "deleted")
    return (
        sorted(org_rows.values_list(*fields)),
        sorted(ws_rows.values_list(*fields)),
    )


def _has_an_active_row(target):
    org_rows, ws_rows = _membership_rows(target)
    return any(is_active for _, is_active, _ in org_rows + ws_rows)


@pytest.mark.integration
@pytest.mark.api
class TestInviteAcceptRereadsStatusAndAge:
    """``OrganizationInvite.accept`` decides on the invite's status and age as
    it reads them under the lock, not as the caller loaded them."""

    def test_invite_expired_in_the_row_is_refused(self, user, organization, workspace):
        target = _invitee(organization, "accept-expired@futureagi.com")
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        # The row is past its validity; this object still holds the fresh age.
        OrganizationInvite.objects.filter(pk=invite.pk).update(
            created_at=_past_validity()
        )
        assert invite.is_expired is False
        rows_before = _membership_rows(target)
        assert not _has_an_active_row(target)

        with pytest.raises(ValueError, match="expired"):
            invite.accept(target)

        stored = OrganizationInvite.objects.get(pk=invite.pk)
        assert stored.status == InviteStatus.PENDING
        assert stored.accepted_by_id is None
        # No row turned on, and none written.
        assert _membership_rows(target) == rows_before
        assert not _has_an_active_row(target)

    def test_invite_resent_after_it_was_loaded_is_accepted(
        self, user, organization, workspace
    ):
        target = _invitee(organization, "accept-resent@futureagi.com")
        created = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        OrganizationInvite.objects.filter(pk=created.pk).update(
            created_at=_past_validity()
        )
        invite = OrganizationInvite.objects.get(pk=created.pk)
        # A resend restarts the row's validity after this object was loaded.
        OrganizationInvite.objects.filter(pk=invite.pk).update(
            created_at=timezone.now()
        )
        assert invite.is_expired is True

        invite.accept(target)

        stored = OrganizationInvite.objects.get(pk=invite.pk)
        assert stored.status == InviteStatus.ACCEPTED
        assert stored.accepted_by_id == target.id
        org_row = OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )
        assert (org_row.is_active, org_row.deleted) == (True, False)
        ws_row = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert (ws_row.is_active, ws_row.deleted) == (True, False)

    def test_invite_cancelled_after_it_was_loaded_is_refused(
        self, user, organization, workspace
    ):
        target = _invitee(organization, "accept-cancelled@futureagi.com")
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        # A cancel commits after this object was loaded.
        OrganizationInvite.objects.filter(pk=invite.pk).update(
            status=InviteStatus.CANCELLED
        )
        assert invite.status == InviteStatus.PENDING
        rows_before = _membership_rows(target)
        assert not _has_an_active_row(target)

        with pytest.raises(ValueError, match="no longer pending"):
            invite.accept(target)

        stored = OrganizationInvite.objects.get(pk=invite.pk)
        assert stored.status == InviteStatus.CANCELLED
        assert stored.accepted_by_id is None
        assert _membership_rows(target) == rows_before
        assert not _has_an_active_row(target)


# ===================================================================
# Membership removed or turned off after the checks, any actor
# ===================================================================


def _membership_changes_after_the_check(target, organization, **fields):
    """Patch the last check ``update_member_role`` makes before its
    transaction (it runs for every actor) so that, just after it passes,
    ``target``'s org membership takes ``fields``: what the update sees when a
    removal or deactivation of the target commits in between."""
    real = member_role_service._check_sub_admin_level_change

    def _check(**kwargs):
        real(**kwargs)
        OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).update(**fields)

    return patch(
        "accounts.services.member_role_service._check_sub_admin_level_change",
        side_effect=_check,
    )


def _writes_after(queries, position):
    """Positions after ``position`` of the captured statements that write."""
    return [
        i
        for i, query in enumerate(queries.captured_queries)
        if i > position and query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
    ]


@pytest.mark.integration
@pytest.mark.api
class TestMemberRoleRemovalRecheck:
    """For every actor, the target's org membership is read again under its
    row lock: one removed, or turned off with no pending invite, after the
    checks made before the transaction refuses the update before any write."""

    @pytest.fixture(params=["ws_admin_member", "org_admin"])
    def actor(self, request, organization, workspace):
        if request.param == "org_admin":
            return _make_user(
                organization, "rmcheck-admin@futureagi.com", "Admin", Level.ADMIN
            )
        actor = _make_user(
            organization, "rmcheck-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    @pytest.fixture
    def target(self, organization, workspace):
        """Org Viewer with a Workspace Viewer row in ``workspace``, no invite."""
        target = _make_user(
            organization, "rmcheck-target@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        return target

    def _set_org_level(self, organization, workspace, actor, target):
        # The target's org level, sent unchanged, with a workspace level the
        # update would write.
        return member_role_service.update_member_role(
            organization=organization,
            actor=actor,
            target_user_id=target.id,
            org_level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            workspace_access_provided=True,
        )

    def _assert_refused_before_any_write(self, queries):
        sql = [query["sql"] for query in queries.captured_queries]
        account_locks = _own_row_locks(queries, User, "FOR NO KEY UPDATE")
        membership_locks = _own_row_locks(queries, OrganizationMembership, "FOR UPDATE")
        assert account_locks, sql
        assert membership_locks, sql
        assert account_locks[0] < membership_locks[0], sql
        # The change made before the transaction is the only write.
        assert not _writes_after(queries, account_locks[0]), sql

    def _assert_levels_unchanged(self, target, organization, workspace):
        org_row = OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )
        assert org_row.level == Level.VIEWER
        assert org_row.role == "Viewer"
        ws_row = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert (ws_row.level, ws_row.is_active) == (Level.WORKSPACE_VIEWER, True)
        return org_row

    def test_membership_removed_after_the_check_is_refused(
        self, organization, workspace, actor, target
    ):
        removed = _membership_changes_after_the_check(
            target, organization, deleted=True, deleted_at=timezone.now()
        )

        with removed, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._set_org_level(organization, workspace, actor, target)

        assert refused.value.code == "MEMBER_NOT_IN_ORG"
        assert refused.value.status_code == status.HTTP_400_BAD_REQUEST
        self._assert_refused_before_any_write(queries)
        org_row = self._assert_levels_unchanged(target, organization, workspace)
        assert org_row.deleted is True

    def test_membership_turned_off_after_the_check_is_refused(
        self, organization, workspace, actor, target
    ):
        turned_off = _membership_changes_after_the_check(
            target, organization, is_active=False
        )

        with turned_off, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._set_org_level(organization, workspace, actor, target)

        assert refused.value.code == "MEMBER_DEACTIVATED_ROLE_UPDATE"
        assert refused.value.status_code == status.HTTP_400_BAD_REQUEST
        self._assert_refused_before_any_write(queries)
        org_row = self._assert_levels_unchanged(target, organization, workspace)
        assert (org_row.is_active, org_row.deleted) == (False, False)
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email__iexact=target.email
        ).exists()


# ===================================================================
# A re-invite and an org Admin's role update take the rows in one order
# ===================================================================


def _invite_pauses_before_the_membership_write(locked, release):
    """Pause the invite endpoint after its invite upsert and before its
    legacy membership write, the first time it gets there: the invite row is
    written and locked, the membership row is not touched yet."""
    real = InviteCreateAPIView._dual_write_legacy

    def hold_then_write(self, *args, **kwargs):
        if not locked.is_set():
            locked.set()
            release.wait(THREAD_TIMEOUT_S)
        return real(self, *args, **kwargs)

    return patch.object(InviteCreateAPIView, "_dual_write_legacy", hold_then_write)


@pytest.mark.integration
@pytest.mark.api
class TestReinviteRaceWithAdminRoleUpdate:
    """A re-invite writes the pending invite, then the org membership. An
    org Admin's role update locks the target's pending invites before the
    membership, so it waits for the re-invite to commit instead of
    deadlocking with it."""

    @pytest.mark.django_db(transaction=True)
    def test_admin_role_update_waits_for_the_reinvite(
        self, user, organization, workspace
    ):
        suffix = uuid.uuid4().hex[:8]
        inviter = _make_user(
            organization, f"reinvite-by-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        actor = _make_user(
            organization, f"reinvite-role-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        # Invited at Viewer, not accepted yet: the re-invite upserts that
        # pending invite, then writes the membership row.
        email = f"reinvite-target-{suffix}@futureagi.com"
        target = _invitee(organization, email)
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        inviter_client = _make_client(inviter, workspace)
        access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
        locked = threading.Event()
        release = threading.Event()

        def reinvite():
            # The same org level, and the invite's workspace access.
            return inviter_client.post(
                INVITE_URL,
                {
                    "emails": [email],
                    "org_level": Level.VIEWER,
                    "workspace_access": [
                        {
                            "workspace_id": str(workspace.id),
                            "level": Level.WORKSPACE_VIEWER,
                        }
                    ],
                },
                format="json",
            )

        def role_update():
            # The view sets the request's organization before the service runs.
            set_workspace_context(organization=organization)
            return member_role_service.update_member_role(
                organization=organization,
                actor=User.objects.get(pk=actor.pk),
                target_user_id=target.id,
                org_level=Level.MEMBER,
                workspace_access=access,
                workspace_access_provided=True,
            )

        updating = None
        with _invite_pauses_before_the_membership_write(locked, release):
            inviting, invite_outcome = _run_in_thread(reinvite)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), invite_outcome
                updating, update_outcome = _run_in_thread(role_update)
                blocked = _wait_for_a_lock_waiter()
                updating.join(0.5)
                waited = updating.is_alive()
            finally:
                release.set()
                inviting.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        assert blocked, "the role update never waited on the re-invite's lock"
        assert waited, update_outcome
        assert not inviting.is_alive(), "the re-invite did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else. The endpoint
        # logs an error per address and leaves it out of "invited", so a
        # deadlock on its side shows up there, not as an exception.
        assert "error" not in invite_outcome, invite_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        response = invite_outcome["value"]
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["invited"] == [email]
        changes = update_outcome["value"]
        assert changes["org_level"] == {"old": Level.VIEWER, "new": Level.MEMBER}
        # The re-invite committed first: the same invite, still pending, and
        # the membership written at Viewer, still waiting on the accept. The
        # role update then set the membership to Member and rewrote the
        # invite it had locked, which was still pending. The invite and the
        # membership row both keep the re-invite's inviter.
        assert (
            OrganizationInvite.objects.filter(
                organization=organization, target_email__iexact=email
            ).count()
            == 1
        )
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.invited_by_id == inviter.id
        assert invite.level == Level.MEMBER
        assert invite.workspace_access == access
        org_row = OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )
        assert (org_row.is_active, org_row.deleted) == (False, False)
        assert org_row.invited_by_id == inviter.id
        assert org_row.level == Level.MEMBER
        assert org_row.role == Level.to_org_string(Level.MEMBER)
        ws_row = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert ws_row.deleted is False
        assert ws_row.level == Level.WORKSPACE_MEMBER


# ===================================================================
# TestOrgRoleUpdateWorkspaceGrantScope
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestOrgRoleUpdateWorkspaceGrantScope:
    """Workspace grants on ``MemberRoleUpdateAPIView`` by an actor below org
    Admin: only in workspaces they administer, and only below their own
    level there."""

    @pytest.fixture
    def second_workspace(self, organization, user):
        return Workspace.objects.create(
            name="Grant Scope Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    @pytest.fixture
    def ws_admin(self, organization, workspace):
        """Org Member who is workspace admin of ``workspace`` only."""
        actor = _make_user(
            organization, "scope-actor@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    @pytest.fixture
    def ws_admin_client(self, ws_admin, workspace):
        return _make_client(ws_admin, workspace)

    def _update_role(self, client, payload):
        return client.post(ORG_ROLE_URL, payload, format="json")

    def _seat(self, target, workspace):
        return WorkspaceMembership._base_manager.filter(
            user=target, workspace=workspace
        ).first()

    def _refused_by_service(self, resp, code):
        """Refused by ``update_member_role`` with the error ``code``: the
        workspace checks made before the transaction answer with their own
        codes, the pending invite checks under the locks with
        ``ROLE_ASSIGN_FORBIDDEN``."""
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        assert get_error_message(code) in str(resp.json())

    def _pending_target(self, organization, email, inviter, invite_level, entries):
        """An org Viewer awaiting an invite accept: inactive org row, inactive
        seats at the entry levels, and a pending invite listing ``entries``
        (``[(workspace, level)]``)."""
        target = _make_user(organization, email, "Viewer", Level.VIEWER)
        for ws, level in entries:
            _add_ws_membership(target, ws, organization, level)
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            status=InviteStatus.PENDING,
            level=invite_level,
            workspace_access=[
                {"workspace_id": str(ws.id), "level": level} for ws, level in entries
            ],
            invited_by=inviter,
        )
        return target, invite

    def test_ws_admin_cannot_add_unmanaged_workspace_to_pending_invite(
        self, ws_admin, ws_admin_client, organization, workspace, second_workspace
    ):
        # An invite the actor could otherwise change: theirs, below their
        # level, listing only the workspace they administer.
        target, invite = self._pending_target(
            organization,
            "scope-pending-1@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        original_access = list(invite.workspace_access)

        resp = self._update_role(
            ws_admin_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_ADMIN,
                    },
                ],
            },
        )

        self._refused_by_service(resp, "WS_ADMIN_REQUIRED")
        invite.refresh_from_db()
        assert invite.workspace_access == original_access
        assert self._seat(target, second_workspace) is None
        assert self._seat(target, workspace).is_active is False

    def test_ws_admin_cannot_set_level_in_unmanaged_workspace_directly(
        self, ws_admin, ws_admin_client, organization, workspace, second_workspace
    ):
        target = _make_user(
            organization, "scope-target-2@futureagi.com", "Viewer", Level.VIEWER
        )

        # Over the endpoint the body workspace_id is also what the permission
        # check reads.
        resp = self._update_role(
            ws_admin_client,
            {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_VIEWER,
                "workspace_id": str(second_workspace.id),
            },
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()

        # The service refuses it on its own as well.
        set_workspace_context(workspace=workspace, organization=organization)
        with pytest.raises(member_role_service.MemberRoleUpdateError) as exc_info:
            member_role_service.update_member_role(
                organization=organization,
                actor=ws_admin,
                target_user_id=target.id,
                ws_level=Level.WORKSPACE_VIEWER,
                workspace_id=second_workspace.id,
            )
        assert exc_info.value.code == "WS_ADMIN_REQUIRED"
        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        assert self._seat(target, second_workspace) is None

    @pytest.mark.parametrize(
        "current_level, new_level, refusal",
        [
            (Level.WORKSPACE_VIEWER, Level.WORKSPACE_MEMBER, None),
            (
                Level.WORKSPACE_MEMBER,
                Level.WORKSPACE_ADMIN,
                "WS_ROLE_ASSIGN_FORBIDDEN",
            ),
            (
                Level.WORKSPACE_ADMIN,
                Level.WORKSPACE_VIEWER,
                "WS_ROLE_MODIFY_FORBIDDEN",
            ),
        ],
    )
    @pytest.mark.parametrize("form", ["workspace_access", "ws_level"])
    def test_ws_admin_level_rule_in_managed_workspace(
        self,
        ws_admin_client,
        organization,
        workspace,
        form,
        current_level,
        new_level,
        refusal,
    ):
        target = _make_user(
            organization, "scope-target-3@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, current_level)
        if form == "workspace_access":
            payload = {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": new_level}
                ],
            }
        else:
            payload = {
                "user_id": str(target.id),
                "ws_level": new_level,
                "workspace_id": str(workspace.id),
            }

        resp = self._update_role(ws_admin_client, payload)

        if refusal is None:
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            assert self._seat(target, workspace).level == new_level
        else:
            self._refused_by_service(resp, refusal)
            assert self._seat(target, workspace).level == current_level

    @pytest.mark.parametrize("form", ["workspace_access", "ws_level"])
    def test_org_admin_edit_of_ws_admin_invite_keeps_original_inviter(
        self, ws_admin, organization, workspace, second_workspace, form
    ):
        admin = _make_user(
            organization, "scope-org-admin-2@futureagi.com", "Admin", Level.ADMIN
        )
        # An invite a workspace admin sent, below their own level.
        target, invite = self._pending_target(
            organization,
            "scope-pending-2@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        if form == "workspace_access":
            payload = {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_ADMIN,
                    }
                ],
            }
            expected_access = [
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_ADMIN,
                }
            ]
        else:
            payload = {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            }
            expected_access = [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ]

        resp = self._update_role(_make_client(admin, workspace), payload)

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.workspace_access == expected_access
        # The invite now grants what the Admin chose; the workspace admin who
        # sent it is still named as the inviter.
        assert invite.invited_by_id == ws_admin.id

    def test_ws_admin_cannot_edit_admin_invite_listing_unmanaged_workspace(
        self, user, ws_admin_client, organization, workspace, second_workspace
    ):
        target, invite = self._pending_target(
            organization,
            "scope-pending-3@futureagi.com",
            user,
            Level.VIEWER,
            [
                (workspace, Level.WORKSPACE_VIEWER),
                (second_workspace, Level.WORKSPACE_VIEWER),
            ],
        )
        original_access = list(invite.workspace_access)

        # The requested entry alone is one the actor may set.
        resp = self._update_role(
            ws_admin_client,
            {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
                ],
            },
        )

        self._refused_by_service(resp, "ROLE_ASSIGN_FORBIDDEN")
        invite.refresh_from_db()
        assert invite.workspace_access == original_access
        assert invite.invited_by_id == user.id
        assert self._seat(target, workspace).level == Level.WORKSPACE_VIEWER

    @pytest.mark.parametrize(
        "invite_level, entry_level",
        [
            # A workspace admin entry, the actor's own level there.
            (Level.VIEWER, Level.WORKSPACE_ADMIN),
            # The actor's own org level.
            (Level.MEMBER, Level.WORKSPACE_VIEWER),
        ],
    )
    def test_ws_admin_cannot_edit_admin_invite_at_or_above_own_level(
        self,
        user,
        ws_admin_client,
        organization,
        workspace,
        invite_level,
        entry_level,
    ):
        target, invite = self._pending_target(
            organization,
            "scope-pending-4@futureagi.com",
            user,
            invite_level,
            [(workspace, entry_level)],
        )
        original_access = list(invite.workspace_access)

        # An org level change only; no workspace entry is requested.
        resp = self._update_role(
            ws_admin_client,
            {"user_id": str(target.id), "org_level": Level.VIEWER},
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.level == invite_level
        assert invite.workspace_access == original_access
        assert invite.invited_by_id == user.id

    @pytest.mark.parametrize("form", ["workspace_access", "ws_level"])
    def test_ws_admin_edit_of_admin_invite_keeps_original_inviter(
        self, user, ws_admin_client, organization, workspace, form
    ):
        target, invite = self._pending_target(
            organization,
            "scope-pending-5@futureagi.com",
            user,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        if form == "workspace_access":
            payload = {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
                ],
            }
        else:
            payload = {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            }

        resp = self._update_role(ws_admin_client, payload)

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]
        assert invite.invited_by_id == user.id

    @pytest.mark.parametrize("form", ["workspace_access", "ws_level"])
    def test_ws_admin_edit_of_org_admin_invite_stays_within_actor_rank(
        self, ws_admin, ws_admin_client, organization, workspace, form
    ):
        org_admin = _make_user(
            organization, "scope-org-admin-3@futureagi.com", "Admin", Level.ADMIN
        )
        target, invite = self._pending_target(
            organization,
            "scope-pending-6@futureagi.com",
            org_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        if form == "workspace_access":
            payload = {
                "user_id": str(target.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
                ],
            }
        else:
            payload = {
                "user_id": str(target.id),
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            }

        resp = self._update_role(ws_admin_client, payload)

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        actor_org_level = OrganizationMembership.objects.get(
            user=ws_admin, organization=organization
        ).level
        actor_ws_level = self._seat(ws_admin, workspace).level
        # Every entry, and the invite's org level, is below the actor's rank.
        assert invite.level < actor_org_level
        assert invite.workspace_access
        for entry in invite.workspace_access:
            assert entry["workspace_id"] == str(workspace.id)
            assert entry["level"] < actor_ws_level
        assert invite.invited_by_id == org_admin.id


# ===================================================================
# TestPendingInviteRaise
# ===================================================================


def _never_activated_invitee(organization, email, inviter, invite_level, entries):
    """An account invited to ``organization`` that has never signed in, as the
    invite routes create it: a generated (usable) password, an inactive
    account, an inactive org row and seats, and a pending invite from
    ``inviter`` listing ``entries`` (``[(workspace, level)]``)."""
    set_workspace_context(organization=organization)
    invitee = User.objects.create_user(
        email=email,
        password=generate_password(),
        name="Invitee",
        organization=organization,
        organization_role=Level.to_org_string(invite_level),
        invited_by=inviter,
        is_active=False,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=invitee,
        organization=organization,
        role=Level.to_org_string(invite_level),
        level=invite_level,
        invited_by=inviter,
        is_active=False,
    )
    for ws, level in entries:
        WorkspaceMembership._base_manager.create(
            workspace=ws,
            user=invitee,
            role=Level.to_ws_role(level),
            level=level,
            organization_membership=org_row,
            is_active=False,
        )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=invitee.email,
        status=InviteStatus.PENDING,
        level=invite_level,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": level} for ws, level in entries
        ],
        invited_by=inviter,
    )
    return invitee, invite


@pytest.mark.integration
@pytest.mark.api
class TestPendingInviteRaise:
    """An Owner's change to a pending invite on the members role endpoint and
    on the legacy role endpoint: the invite names the Owner, accept grants what
    the Owner chose, and a raise makes earlier accept links unusable."""

    @pytest.fixture
    def second_workspace(self, organization, user):
        return Workspace.objects.create(
            name="Raise Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    @pytest.fixture
    def ws_admin(self, organization, workspace):
        """Org Member who is workspace admin of ``workspace``."""
        actor = _make_user(
            organization, "raise-ws-admin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    def _change(self, client, route, invitee, workspace, *, org_level=None, ws=None):
        """Change ``invitee``'s org level or their level in ``workspace``
        through the members role endpoint or the legacy role endpoint."""
        if route == "members_role":
            payload = {"user_id": str(invitee.id)}
            if org_level is not None:
                payload["org_level"] = org_level
            else:
                payload["ws_level"] = ws
                payload["workspace_id"] = str(workspace.id)
            return client.post(ORG_ROLE_URL, payload, format="json")
        new_role = (
            Level.to_org_string(org_level)
            if org_level is not None
            else Level.to_ws_role(ws)
        )
        return client.post(
            LEGACY_ROLE_URL,
            {
                "user_id": str(invitee.id),
                "new_role": new_role,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    @pytest.mark.parametrize("route", ["members_role", "legacy_role_update"])
    @pytest.mark.parametrize("kind", ["org", "workspace"])
    def test_raise_refuses_an_accept_link_minted_before_it(
        self, auth_client, ws_admin, organization, workspace, route, kind
    ):
        invitee, invite = _never_activated_invitee(
            organization,
            "raise-link@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        assert invitee.has_usable_password()
        token = default_token_generator.make_token(invitee)
        assert default_token_generator.check_token(invitee, token)

        if kind == "org":
            resp = self._change(
                auth_client, route, invitee, workspace, org_level=Level.MEMBER
            )
        else:
            resp = self._change(
                auth_client, route, invitee, workspace, ws=Level.WORKSPACE_MEMBER
            )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invitee = User.objects.get(pk=invitee.pk)
        assert not invitee.is_active
        assert not invitee.has_usable_password()
        assert not default_token_generator.check_token(invitee, token)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING

    @pytest.mark.parametrize("route", ["members_role", "legacy_role_update"])
    def test_change_that_does_not_raise_keeps_the_accept_link(
        self, auth_client, ws_admin, organization, workspace, route
    ):
        invitee, _ = _never_activated_invitee(
            organization,
            "lower-link@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_MEMBER)],
        )
        token = default_token_generator.make_token(invitee)

        resp = self._change(
            auth_client, route, invitee, workspace, ws=Level.WORKSPACE_VIEWER
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invitee = User.objects.get(pk=invitee.pk)
        assert default_token_generator.check_token(invitee, token)

    @pytest.mark.parametrize("form", ["workspace_access", "ws_level"])
    def test_owner_seat_grant_to_a_pending_invitee_survives_accept(
        self,
        user,
        auth_client,
        ws_admin,
        organization,
        workspace,
        second_workspace,
        form,
    ):
        invitee, invite = _never_activated_invitee(
            organization,
            "raise-seats@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        if form == "workspace_access":
            payload = {
                "user_id": str(invitee.id),
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                    {
                        "workspace_id": str(second_workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    },
                ],
            }
        else:
            payload = {
                "user_id": str(invitee.id),
                "ws_level": Level.WORKSPACE_MEMBER,
                "workspace_id": str(second_workspace.id),
            }

        resp = auth_client.post(ORG_ROLE_URL, payload, format="json")

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.invited_by_id == ws_admin.id
        assert {
            "workspace_id": str(second_workspace.id),
            "level": Level.WORKSPACE_MEMBER,
        } in invite.workspace_access

        invite.accept(invitee)

        for ws, level in (
            (workspace, Level.WORKSPACE_VIEWER),
            (second_workspace, Level.WORKSPACE_MEMBER),
        ):
            seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=ws)
            assert seat.is_active is True
            assert seat.deleted is False
            assert seat.level == level
        assert OrganizationMembership.no_workspace_objects.get(
            user=invitee, organization=organization
        ).is_active

    def test_owner_raise_of_an_admin_invite_to_owner_accepts_as_owner(
        self, user, auth_client, organization, workspace
    ):
        org_admin = _make_user(
            organization, "raise-org-admin@futureagi.com", "Admin", Level.ADMIN
        )
        invitee, invite = _never_activated_invitee(
            organization,
            "raise-to-owner@futureagi.com",
            org_admin,
            Level.ADMIN,
            [(workspace, Level.WORKSPACE_ADMIN)],
        )

        resp = auth_client.post(
            ORG_ROLE_URL,
            {"user_id": str(invitee.id), "org_level": Level.OWNER},
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.invited_by_id == org_admin.id
        assert invite.level == Level.OWNER

        invite.accept(invitee)

        org_row = OrganizationMembership.no_workspace_objects.get(
            user=invitee, organization=organization
        )
        assert org_row.is_active is True
        assert org_row.level == Level.OWNER
        assert org_row.role == Level.to_org_string(Level.OWNER)

    @pytest.mark.parametrize("route", ["members_role", "legacy_role_update"])
    def test_owner_promotion_of_a_workspace_admin_invite_holds_after_accept(
        self, user, auth_client, ws_admin, organization, workspace, route
    ):
        invitee, invite = _never_activated_invitee(
            organization,
            "promote-then-accept@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        assert invite.invited_by_id == ws_admin.id

        resp = self._change(
            auth_client, route, invitee, workspace, org_level=Level.ADMIN
        )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.invited_by_id == ws_admin.id
        assert invite.level == Level.ADMIN

        invite.accept(invitee)

        org_row = OrganizationMembership.no_workspace_objects.get(
            user=invitee, organization=organization
        )
        assert org_row.is_active is True
        assert org_row.level == Level.ADMIN
        seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=workspace)
        assert seat.is_active is True
        assert seat.level == Level.WORKSPACE_ADMIN

    @pytest.mark.parametrize("route", ["members_role", "legacy_role_update"])
    def test_org_admin_workspace_edit_leaves_an_owner_invite(
        self, user, auth_client, organization, workspace, route
    ):
        org_admin = _make_user(
            organization, "raise-rank-admin@futureagi.com", "Admin", Level.ADMIN
        )
        _add_ws_membership(org_admin, workspace, organization, Level.WORKSPACE_ADMIN)
        resp = auth_client.post(
            "/accounts/organization/invite/",
            {
                "emails": ["owner-invite@futureagi.com"],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_VIEWER,
                    }
                ],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email="owner-invite@futureagi.com",
            status=InviteStatus.PENDING,
        )
        # The Owner's resend sets the invite to Owner while the org row still
        # reads Viewer.
        resp = auth_client.post(
            "/accounts/organization/invite/resend/",
            {"invite_id": str(invite.pk), "org_level": Level.OWNER},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.OWNER
        access_before = invite.workspace_access
        # Minted after the resend, which reset links sent before its raise.
        invitee = User.objects.get(email="owner-invite@futureagi.com")
        org_row = OrganizationMembership._base_manager.get(
            user=invitee, organization=organization
        )
        assert org_row.level == Level.VIEWER
        token = default_token_generator.make_token(invitee)

        resp = self._change(
            _make_client(org_admin, workspace),
            route,
            invitee,
            workspace,
            ws=Level.WORKSPACE_MEMBER,
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.json()
        invite.refresh_from_db()
        assert invite.level == Level.OWNER
        assert invite.invited_by_id == user.id
        assert invite.workspace_access == access_before
        seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=workspace)
        assert seat.level == Level.WORKSPACE_VIEWER
        assert default_token_generator.check_token(
            User.objects.get(pk=invitee.pk), token
        )

    def test_accept_names_the_inviter_read_under_its_lock(
        self, user, ws_admin, organization, workspace
    ):
        invitee, invite = _never_activated_invitee(
            organization,
            "accept-inviter@futureagi.com",
            ws_admin,
            Level.VIEWER,
            [(workspace, Level.WORKSPACE_VIEWER)],
        )
        # A re-invite after ``invite`` was loaded names another inviter.
        OrganizationInvite.objects.filter(pk=invite.pk).update(invited_by=user)
        assert invite.invited_by_id == ws_admin.id

        invite.accept(invitee)

        org_row = OrganizationMembership.no_workspace_objects.get(
            user=invitee, organization=organization
        )
        assert org_row.invited_by_id == user.id
        seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=workspace)
        assert seat.invited_by_id == user.id
