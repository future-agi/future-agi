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
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg import errors as psycopg_errors
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services import member_role_service
from accounts.services.member_rank import (
    actor_level_from_locked_row,
    locked_target_level,
    outranks_level,
    outranks_target,
)
from accounts.services.token_service import accept_pending_invites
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
WORKSPACE_INVITE_URL = "/accounts/workspace/invite/"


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

    # The invite rewrite must honor the actor's revoke scope, exactly like the
    # active-membership revoke: a workspace-admin org-member dropping a workspace
    # they don't administer must NOT have it stripped from the pending invite
    # (it would otherwise vanish on accept — an out-of-scope revocation).

    def test_scoped_actor_preserves_out_of_scope_workspace_on_invite(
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

        # Desired set omits B; the actor doesn't administer B, so B must survive
        # on both the active membership and the invite.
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
        # Active membership: B preserved (outside the actor's revoke scope).
        active = self._ws_member_ids(target, organization)
        assert second_workspace.id in active
        # Invite: B preserved too, so accept() won't silently drop it.
        invite.refresh_from_db()
        invite_ws_ids = {entry["workspace_id"] for entry in invite.workspace_access}
        assert str(workspace.id) in invite_ws_ids
        assert str(second_workspace.id) in invite_ws_ids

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
    table. ``User.lock_row`` takes FOR NO KEY UPDATE; the membership rows
    are taken FOR UPDATE or FOR NO KEY UPDATE, depending on the path."""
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
        membership_locks = _own_row_locks(
            queries, OrganizationMembership, "FOR NO KEY UPDATE"
        )
        writes = _row_writes(queries, OrganizationMembership)
        assert account_locks, sql
        assert invite_locks, sql
        assert membership_locks, sql
        # The membership rows are taken FOR NO KEY UPDATE, never FOR UPDATE.
        assert not _own_row_locks(queries, OrganizationMembership, "FOR UPDATE"), sql
        assert writes, sql
        assert pk_order in sql[invite_locks[0]], sql
        assert account_locks[0] < invite_locks[0] < membership_locks[0] < writes[0], sql


# ===================================================================
# Invite accept and the role update take the rows in the same order
# ===================================================================

THREAD_TIMEOUT_S = 30
# How long a paused writer waits for the test to release it: well over every
# wait the test makes while the writer is paused, so the writer goes on only
# when the test releases it, or, far over time, with ``_Release.timed_out``.
PAUSE_TIMEOUT_S = 4 * THREAD_TIMEOUT_S


class _Release(threading.Event):
    """The test's release of a paused writer, which waits on it in
    ``hold``. ``timed_out`` is set when the writer stopped waiting and went
    on before the test released it: a check that something finished while
    the writer was paused reads it to show the writer was still paused."""

    def __init__(self):
        super().__init__()
        self.timed_out = False

    def hold(self):
        if not self.wait(PAUSE_TIMEOUT_S):
            self.timed_out = True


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


def _row_is_locked_elsewhere(model, pk):
    """Whether ``model``'s row ``pk`` exists and another session holds a lock
    on it: a ``SKIP LOCKED`` read of it, in a short transaction on this
    connection, finds nothing."""
    if not model._base_manager.filter(pk=pk).exists():
        return False
    with transaction.atomic():
        found = list(
            model._base_manager.select_for_update(skip_locked=True)
            .filter(pk=pk)
            .values_list("pk", flat=True)
        )
    return found == []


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
            release.hold()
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
        release = _Release()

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
        membership_locks = _own_row_locks(
            queries, OrganizationMembership, "FOR NO KEY UPDATE"
        )
        assert account_locks, sql
        assert membership_locks, sql
        assert not _own_row_locks(queries, OrganizationMembership, "FOR UPDATE"), sql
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
            release.hold()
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
        release = _Release()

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
        # invite it had locked, which was still pending.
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
# Rank and workspace scope read again under the row locks
# ===================================================================


@pytest.mark.integration
@pytest.mark.api
class TestMemberRank:
    """The rank rules shared by the member-changing paths."""

    def test_an_owner_outranks_another_owner(self):
        assert outranks_level(Level.OWNER, Level.OWNER)

    def test_an_admin_does_not_outrank_another_admin(self):
        assert not outranks_level(Level.ADMIN, Level.ADMIN)

    def test_an_admin_outranks_a_member(self):
        assert outranks_level(Level.ADMIN, Level.MEMBER)

    def test_a_target_with_no_row_is_read_from_its_legacy_role(self):
        owner = User(organization_role="Owner")
        member = User(organization_role="Member")

        assert locked_target_level(owner, None) == Level.OWNER
        assert not outranks_target(Level.ADMIN, owner, None)
        assert outranks_target(Level.ADMIN, member, None)

    def test_a_target_row_is_read_before_the_legacy_role(self):
        account = User(organization_role="Owner")
        row = OrganizationMembership(level=Level.MEMBER, role="Member")

        assert locked_target_level(account, row) == Level.MEMBER
        assert outranks_target(Level.ADMIN, account, row)

    def test_an_active_actor_row_reads_its_level(self):
        row = OrganizationMembership(
            level=None, role="Admin", is_active=True, deleted=False
        )

        assert actor_level_from_locked_row(row) == Level.ADMIN

    @pytest.mark.parametrize(
        ("is_active", "deleted"), [(False, False), (True, True), (False, True)]
    )
    def test_an_actor_row_turned_off_or_removed_reads_zero(self, is_active, deleted):
        row = OrganizationMembership(
            level=Level.OWNER, role="Owner", is_active=is_active, deleted=deleted
        )

        assert actor_level_from_locked_row(row) == 0

    def test_an_actor_with_no_row_reads_zero(self):
        assert actor_level_from_locked_row(None) == 0


def _rows_change_after_the_check(*changes):
    """Patch the last check ``update_member_role`` makes before its
    transaction so that, just after it passes, each ``(rows, fields)`` pair
    in ``changes`` is written with ``rows.update(**fields)``: what the update
    sees when other changes commit in between."""
    real = member_role_service._check_sub_admin_level_change

    def _check(**kwargs):
        real(**kwargs)
        for rows, fields in changes:
            rows.update(**fields)

    return patch(
        "accounts.services.member_role_service._check_sub_admin_level_change",
        side_effect=_check,
    )


def _committed_before_the_actor_reread(rows, fields, threads):
    """Patch the read ``update_member_role`` makes of the actor's workspace
    rows after its row locks so that, just before that read, ``rows`` take
    ``fields`` on another connection, which commits: what the update sees
    when a change to the actor's rows commits while it holds its locks. The
    other connection does not wait on the update, which locks none of the
    actor's workspace rows; if it did wait, the patch fails. Its thread is
    appended to ``threads`` for the caller to join once the update is
    over."""
    real = member_role_service._reread_actor_scope

    def _reread(*args, **kwargs):
        writing, outcome = _run_in_thread(lambda: rows.update(**fields))
        threads.append(writing)
        writing.join(THREAD_TIMEOUT_S)
        assert not writing.is_alive(), "the change waited on a lock the update holds"
        assert "error" not in outcome, outcome.get("error")
        return real(*args, **kwargs)

    return patch(
        "accounts.services.member_role_service._reread_actor_scope",
        side_effect=_reread,
    )


def _committed_before_the_seat_lock(rows, fields, threads):
    """Patch the statement ``update_member_role`` makes below org Admin to
    lock the target's workspace rows so that, just before it runs and after
    the rows a revoke may take were picked, ``rows`` take ``fields`` on
    another connection, which commits: what the update sees when a change to
    the target's rows commits between that pick and the lock. The other
    connection writes rows the update has not locked yet; if it waited on
    the update, the patch fails. Its thread is appended to ``threads`` for
    the caller to join once the update is over."""
    real = member_role_service._lock_target_seats

    def _lock(*args, **kwargs):
        writing, outcome = _run_in_thread(lambda: rows.update(**fields))
        threads.append(writing)
        writing.join(THREAD_TIMEOUT_S)
        assert not writing.is_alive(), "the change waited on a lock the update holds"
        assert "error" not in outcome, outcome.get("error")
        return real(*args, **kwargs)

    return patch(
        "accounts.services.member_role_service._lock_target_seats",
        side_effect=_lock,
    )


def _written_before_the_actor_reread(write, threads):
    """As ``_committed_before_the_actor_reread``, with ``write``, a callable
    run on another connection, in place of one update: just before the read
    ``update_member_role`` makes of the actor's workspace rows after its row
    locks, ``write`` runs there and commits. If it waits on a lock the update
    holds, the patch fails. Its thread is appended to ``threads`` for the
    caller to join once the update is over."""
    real = member_role_service._reread_actor_scope

    def _reread(*args, **kwargs):
        writing, outcome = _run_in_thread(write)
        threads.append(writing)
        writing.join(THREAD_TIMEOUT_S)
        assert not writing.is_alive(), "the change waited on a lock the update holds"
        assert "error" not in outcome, outcome.get("error")
        return real(*args, **kwargs)

    return patch(
        "accounts.services.member_role_service._reread_actor_scope",
        side_effect=_reread,
    )


def _org_rows(account, organization):
    return OrganizationMembership._base_manager.filter(
        user=account, organization=organization
    )


def _ws_rows(account, workspace):
    return WorkspaceMembership._base_manager.filter(user=account, workspace=workspace)


# Every row-level lock clause PostgreSQL has.
_ROW_LOCK_CLAUSES = ("FOR UPDATE", "FOR NO KEY UPDATE", "FOR SHARE", "FOR KEY SHARE")


def _locks_before_the_first_write(queries, model, clause):
    """``_own_row_locks`` of the statements captured before the first write."""
    writes = _writes_after(queries, -1)
    first_write = writes[0] if writes else len(queries.captured_queries)
    return [i for i in _own_row_locks(queries, model, clause) if i < first_write]


def _assert_no_write_after_the_account_lock(queries):
    sql = [query["sql"] for query in queries.captured_queries]
    account_locks = _own_row_locks(queries, User, "FOR NO KEY UPDATE")
    assert account_locks, sql
    # The changes made before the transaction are the only writes.
    assert not _writes_after(queries, account_locks[0]), sql


@pytest.mark.integration
@pytest.mark.api
class TestMemberRoleRankUnderLocks:
    """Under the row locks the actor must still outrank the target, at the
    level read from the actor's locked row. Below org Admin the target's
    workspace rows the update writes or may revoke are locked, and no
    others, and the actor's are read again after the locks, not locked: the
    workspace scope comes from that read, the cap below Workspace Admin and
    the peer Workspace Admin rule from the target's locked rows. A change
    that lands after the checks made before the transaction refuses the
    update before any write."""

    @pytest.fixture
    def second_workspace(self, organization, user):
        return Workspace.objects.create(
            name="WS Rank Second",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    @pytest.fixture
    def org_admin(self, organization):
        return _make_user(
            organization, "rank-orgadmin@futureagi.com", "Admin", Level.ADMIN
        )

    @pytest.fixture
    def sub_admin(self, organization, workspace):
        """Org Member who is Workspace Admin of ``workspace``."""
        actor = _make_user(
            organization, "rank-wsadmin@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(actor, workspace, organization, Level.WORKSPACE_ADMIN)
        return actor

    @pytest.fixture
    def viewer(self, organization, workspace):
        """Org Viewer with a Workspace Viewer row in ``workspace``."""
        target = _make_user(
            organization, "rank-viewer@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        return target

    def _update(self, organization, actor, target, path, workspace):
        """The ``ws_level`` pair, or the target's org level sent unchanged
        with ``workspace_access``, each setting Workspace Member in
        ``workspace``."""
        if path == "ws_level":
            return member_role_service.update_member_role(
                organization=organization,
                actor=actor,
                target_user_id=target.id,
                ws_level=Level.WORKSPACE_MEMBER,
                workspace_id=workspace.id,
            )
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

    @pytest.mark.parametrize("start_level", [Level.ADMIN, Level.MEMBER])
    def test_target_raised_to_the_only_owner_is_refused_on_rank_first(
        self, user, organization, org_admin, start_level
    ):
        # After the checks the target becomes the organization's only Owner:
        # the fixture Owner is lowered to Admin and there is no legacy Owner.
        # The last-owner check would refuse the demotion too; the rank check
        # runs first.
        target = _make_user(
            organization,
            "rank-raised@futureagi.com",
            Level.to_org_string(start_level),
            start_level,
        )
        raised = _rows_change_after_the_check(
            (
                _org_rows(target, organization),
                {"level": Level.OWNER, "role": Level.to_org_string(Level.OWNER)},
            ),
            (
                _org_rows(user, organization),
                {"level": Level.ADMIN, "role": Level.to_org_string(Level.ADMIN)},
            ),
        )

        with raised, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                member_role_service.update_member_role(
                    organization=organization,
                    actor=org_admin,
                    target_user_id=target.id,
                    org_level=Level.MEMBER,
                )

        assert refused.value.code == "ROLE_ASSIGN_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        _assert_no_write_after_the_account_lock(queries)
        target_row = _org_rows(target, organization).get()
        assert (target_row.level, target_row.role) == (Level.OWNER, "Owner")

    def test_actor_lowered_below_admin_after_the_check_is_scoped(
        self, organization, workspace, second_workspace, org_admin, viewer
    ):
        # The check before the transaction saw an org Admin and applied no
        # workspace scope. Under the locks the actor is a Member who
        # administers no workspace, so the entry is refused.
        before = sorted(
            (str(row.workspace_id), row.level, row.is_active)
            for row in WorkspaceMembership._base_manager.filter(user=viewer)
        )
        lowered = _membership_changes_after_the_check(
            org_admin,
            organization,
            level=Level.MEMBER,
            role=Level.to_org_string(Level.MEMBER),
        )

        with lowered, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._update(
                    organization,
                    org_admin,
                    viewer,
                    "workspace_access",
                    second_workspace,
                )

        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        sql = [query["sql"] for query in queries.captured_queries]
        assert _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE"), sql
        _assert_no_write_after_the_account_lock(queries)
        after = sorted(
            (str(row.workspace_id), row.level, row.is_active)
            for row in WorkspaceMembership._base_manager.filter(user=viewer)
        )
        assert after == before
        assert not _ws_rows(viewer, second_workspace).exists()
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

    @pytest.mark.parametrize("path", ["ws_level", "workspace_access"])
    def test_actor_workspace_admin_row_lowered_after_the_check_is_refused(
        self, organization, workspace, sub_admin, viewer, path
    ):
        lowered = _rows_change_after_the_check(
            (
                _ws_rows(sub_admin, workspace),
                {
                    "level": Level.WORKSPACE_MEMBER,
                    "role": Level.to_ws_string(Level.WORKSPACE_MEMBER),
                },
            ),
        )

        with lowered, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._update(organization, sub_admin, viewer, path, workspace)

        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        _assert_no_write_after_the_account_lock(queries)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("when", ["before_the_transaction", "after_the_locks"])
    @pytest.mark.parametrize("path", ["ws_level", "workspace_access"])
    def test_actor_seat_lowered_and_committed_before_the_reread_is_refused(
        self, organization, workspace, sub_admin, viewer, when, path
    ):
        # The actor's Workspace Admin row is lowered, and committed, after
        # the check made before the transaction passed: before the
        # transaction starts, or on another connection once the update holds
        # its row locks and just before it reads the actor's rows again. That
        # read is a new query, so it sees the change.
        rows = _ws_rows(sub_admin, workspace)
        fields = {
            "level": Level.WORKSPACE_MEMBER,
            "role": Level.to_ws_string(Level.WORKSPACE_MEMBER),
        }
        writers = []
        if when == "before_the_transaction":
            lowered = _rows_change_after_the_check((rows, fields))
        else:
            lowered = _committed_before_the_actor_reread(rows, fields, writers)

        try:
            with lowered as patched, CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    self._update(organization, sub_admin, viewer, path, workspace)
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        assert refused.value.code == "WS_ADMIN_REQUIRED"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        _assert_no_write_after_the_account_lock(queries)
        assert rows.get().level == Level.WORKSPACE_MEMBER
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("path", ["ws_level", "workspace_access"])
    def test_actor_row_turned_off_and_committed_before_the_locks_is_refused(
        self, organization, workspace, org_admin, viewer, path
    ):
        # The actor's own org row is turned off, and committed (the test runs
        # outside a test transaction, so the write commits at once), after
        # the check made before the transaction passed with the actor at org
        # Admin. Under the locks the actor has no active row: it acts at
        # level 0, outranks nobody, and is refused before any write.
        actor_rows = _org_rows(org_admin, organization)
        turned_off = _rows_change_after_the_check((actor_rows, {"is_active": False}))

        with turned_off as patched, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._update(organization, org_admin, viewer, path, workspace)

        assert patched.called
        assert refused.value.code == "ROLE_ASSIGN_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        _assert_no_write_after_the_account_lock(queries)
        assert actor_rows.get().is_active is False
        assert actor_rows.get().level == Level.ADMIN
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        viewer_row = _org_rows(viewer, organization).get()
        assert (viewer_row.level, viewer_row.is_active) == (Level.VIEWER, True)

    @pytest.mark.parametrize("path", ["ws_level", "workspace_access"])
    def test_target_made_workspace_admin_after_the_check_is_refused(
        self, organization, workspace, sub_admin, viewer, path
    ):
        raised = _rows_change_after_the_check(
            (
                _ws_rows(viewer, workspace),
                {
                    "level": Level.WORKSPACE_ADMIN,
                    "role": Level.to_ws_string(Level.WORKSPACE_ADMIN),
                },
            ),
        )

        with raised, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._update(organization, sub_admin, viewer, path, workspace)

        assert refused.value.code == "WS_ROLE_MODIFY_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        _assert_no_write_after_the_account_lock(queries)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_ADMIN
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

    @pytest.mark.parametrize("path", ["ws_level", "workspace_access"])
    def test_target_row_moved_to_another_user_after_the_check_is_refused(
        self, organization, workspace, sub_admin, viewer, path
    ):
        # The membership row checked before the transaction now belongs to
        # another account: it is matched under the lock by its user and
        # organization as well as its pk.
        other = User.objects.create_user(
            email="rank-moved@futureagi.com",
            password="pass123",
            name="Moved",
            organization=organization,
            organization_role="Viewer",
        )
        moved = _rows_change_after_the_check(
            (_org_rows(viewer, organization), {"user": other}),
        )

        with moved, CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._update(organization, sub_admin, viewer, path, workspace)

        assert refused.value.code == "MEMBER_NOT_IN_ORG"
        _assert_no_write_after_the_account_lock(queries)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(other, organization).get().level == Level.VIEWER

    def test_sub_admin_drops_an_invite_entry_it_administers_with_no_row(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers both workspaces; the target has a row only
        # in ``workspace``, and the pending invite lists both. The workspace
        # the invite alone lists is one the request can touch, so the
        # actor's row there is read and the entry is dropped as before.
        _add_ws_membership(
            sub_admin, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=viewer.email,
            level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_VIEWER,
                },
            ],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        self._update(organization, sub_admin, viewer, "workspace_access", workspace)

        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER
        assert not _ws_rows(viewer, second_workspace).exists()

    def test_sub_admin_update_takes_the_locks_in_order(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The target also has a row in ``second_workspace``, which the actor
        # does not administer: the update neither writes nor revokes it, so
        # its workspace lock leaves it out.
        other_seat = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=viewer.email,
            level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
            ],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        with CaptureQueriesContext(connection) as queries:
            changes = self._update(
                organization, sub_admin, viewer, "workspace_access", workspace
            )

        assert changes["org_level"] == {"old": Level.VIEWER, "new": Level.VIEWER}
        sql = [query["sql"] for query in queries.captured_queries]
        writes = _writes_after(queries, -1)
        assert writes, sql
        first_write = writes[0]
        account_locks = _locks_before_the_first_write(
            queries, User, "FOR NO KEY UPDATE"
        )
        invite_locks = _locks_before_the_first_write(
            queries, OrganizationInvite, "FOR UPDATE"
        )
        membership_locks = _locks_before_the_first_write(
            queries, OrganizationMembership, "FOR NO KEY UPDATE"
        )
        ws_locks = _locks_before_the_first_write(
            queries, WorkspaceMembership, "FOR UPDATE"
        )
        # One statement each for the accounts, the membership rows and the
        # target's workspace rows. (The writes that follow take their own
        # locks, update_or_create among them.)
        assert len(account_locks) == 1, sql
        assert len(membership_locks) == 1, sql
        # The membership rows are taken FOR NO KEY UPDATE, never FOR UPDATE.
        assert not _own_row_locks(queries, OrganizationMembership, "FOR UPDATE"), sql
        assert len(ws_locks) == 1, sql
        assert invite_locks, sql
        assert (
            account_locks[0]
            < invite_locks[0]
            < membership_locks[0]
            < ws_locks[0]
            < first_write
        ), sql
        for position in (account_locks[0], membership_locks[0]):
            assert str(sub_admin.pk) in sql[position], sql[position]
        assert str(viewer.pk) in sql[account_locks[0]], sql[account_locks[0]]
        # The workspace lock takes the target's rows only, and of those only
        # the one in the named workspace. It names that row by its workspace
        # (so a row inserted there before the lock is taken too), not by pk.
        assert str(viewer.pk) in sql[ws_locks[0]], sql[ws_locks[0]]
        assert str(sub_admin.pk) not in sql[ws_locks[0]], sql[ws_locks[0]]
        assert str(workspace.id) in sql[ws_locks[0]], sql[ws_locks[0]]
        assert str(second_workspace.id) not in sql[ws_locks[0]], sql[ws_locks[0]]
        assert str(other_seat.pk) not in sql[ws_locks[0]], sql[ws_locks[0]]
        ws_table = f'"{WorkspaceMembership._meta.db_table}"'
        pk_order = f'ORDER BY {ws_table}."{WorkspaceMembership._meta.pk.column}" ASC'
        assert pk_order in sql[ws_locks[0]], sql[ws_locks[0]]
        # No statement locks a workspace row of the actor.
        actor_ws_reads = [
            i
            for i, statement in enumerate(sql)
            if statement.startswith(f"SELECT {ws_table}.")
            and str(sub_admin.pk) in statement
        ]
        assert not [
            i
            for i in actor_ws_reads
            if any(clause in sql[i] for clause in _ROW_LOCK_CLAUSES)
        ], sql
        # The actor's rows are read again after the workspace lock and before
        # the first write, in the workspaces the request can touch, the named
        # one among them: once for the scope, and once more by the revoke's
        # final check.
        rereads = [i for i in actor_ws_reads if ws_locks[0] < i < first_write]
        assert len(rereads) == 2, sql
        assert str(workspace.id) in sql[rereads[0]], sql[rereads[0]]
        assert not any("FOR SHARE" in statement for statement in sql), sql
        # The row outside the actor's workspaces is left as it was.
        other_seat.refresh_from_db()
        assert (other_seat.is_active, other_seat.deleted) == (True, False)

    @pytest.mark.django_db(transaction=True)
    def test_single_workspace_edit_locks_only_that_workspace_row(
        self, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The target has a row in ``workspace`` and in ``second_workspace``.
        # A single workspace edit in ``workspace`` locks the target's row
        # there and no other: its one workspace lock statement names only
        # ``workspace``, and while the update holds its locks another
        # session finds the row in ``workspace`` locked and the row in
        # ``second_workspace`` free.
        named_seat = _ws_rows(viewer, workspace).get()
        other_seat = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        real = member_role_service._reread_actor_scope
        probes = {}
        threads = []

        def _locked_elsewhere(seat):
            return lambda: _row_is_locked_elsewhere(WorkspaceMembership, seat.pk)

        def _probe_then_reread(*args, **kwargs):
            # Runs after the workspace lock, inside the update's transaction.
            for name, seat in (("named", named_seat), ("other", other_seat)):
                probing, outcome = _run_in_thread(_locked_elsewhere(seat))
                threads.append(probing)
                probing.join(THREAD_TIMEOUT_S)
                probes[name] = outcome
            return real(*args, **kwargs)

        try:
            with (
                patch(
                    "accounts.services.member_role_service._reread_actor_scope",
                    side_effect=_probe_then_reread,
                ) as patched,
                CaptureQueriesContext(connection) as queries,
            ):
                changes = self._update(
                    organization, sub_admin, viewer, "ws_level", workspace
                )
        finally:
            for probing in threads:
                probing.join(THREAD_TIMEOUT_S)

        assert patched.called
        assert not any(probing.is_alive() for probing in threads)
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        sql = [query["sql"] for query in queries.captured_queries]
        # Nothing is written before the workspace level, and its
        # update_or_create takes a lock of its own, so the up-front lock is
        # the one before the actor's rows are read again.
        ws_table = f'"{WorkspaceMembership._meta.db_table}"'
        seat_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert seat_locks, sql
        rereads = [
            i
            for i, statement in enumerate(sql)
            if i > seat_locks[0]
            and statement.startswith(f"SELECT {ws_table}.")
            and str(sub_admin.pk) in statement
        ]
        assert rereads, sql
        upfront = [i for i in seat_locks if i < rereads[0]]
        assert len(upfront) == 1, sql
        lock = sql[upfront[0]]
        assert str(viewer.pk) in lock, lock
        assert str(workspace.id) in lock, lock
        # No seat lock of the update, up front or by a write, names the
        # target's row in ``second_workspace``.
        for i in seat_locks:
            assert str(second_workspace.id) not in sql[i], sql[i]
            assert str(other_seat.pk) not in sql[i], sql[i]
        assert probes["named"] == {"value": True}, probes
        assert probes["other"] == {"value": False}, probes
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER
        other_seat.refresh_from_db()
        assert other_seat.level == Level.WORKSPACE_VIEWER
        assert (other_seat.is_active, other_seat.deleted) == (True, False)

    def test_sub_admin_revoke_locks_only_the_rows_it_may_revoke(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers ``workspace`` and ``second_workspace``; the
        # target has a row in both and in ``third``, which the actor does not
        # administer. The edit names ``workspace`` only, so it revokes the
        # target's row in ``second_workspace`` and leaves the one in
        # ``third``. Its one workspace lock statement takes the row in the
        # named workspace, by workspace, and the row it revokes, by pk, and
        # not the row in ``third``, which it neither writes nor checks.
        third = _another_workspace(organization, user, "WS Rank Third")
        _add_ws_membership(
            sub_admin, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        revoked_seat = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        kept_seat = _add_ws_membership(
            viewer, third, organization, Level.WORKSPACE_VIEWER
        )

        with CaptureQueriesContext(connection) as queries:
            changes = self._update(
                organization, sub_admin, viewer, "workspace_access", workspace
            )

        assert changes["revoked_workspaces"] == 1
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _locks_before_the_first_write(
            queries, WorkspaceMembership, "FOR UPDATE"
        )
        assert len(ws_locks) == 1, sql
        lock = sql[ws_locks[0]]
        assert str(viewer.pk) in lock, lock
        assert str(workspace.id) in lock, lock
        assert str(revoked_seat.pk) in lock, lock
        assert str(third.id) not in lock, lock
        assert str(kept_seat.pk) not in lock, lock
        revoked_seat.refresh_from_db()
        assert (revoked_seat.is_active, revoked_seat.deleted) == (False, True)
        kept_seat.refresh_from_db()
        assert (kept_seat.is_active, kept_seat.deleted) == (True, False)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER

    def test_org_admin_update_locks_its_row_and_no_workspace_rows(
        self, organization, workspace, org_admin, viewer
    ):
        with CaptureQueriesContext(connection) as queries:
            self._update(organization, org_admin, viewer, "workspace_access", workspace)

        sql = [query["sql"] for query in queries.captured_queries]
        account_locks = _own_row_locks(queries, User, "FOR NO KEY UPDATE")
        membership_locks = _own_row_locks(
            queries, OrganizationMembership, "FOR NO KEY UPDATE"
        )
        assert account_locks, sql
        assert membership_locks, sql
        assert not _own_row_locks(queries, OrganizationMembership, "FOR UPDATE"), sql
        assert str(org_admin.pk) in sql[account_locks[0]], sql[account_locks[0]]
        assert str(org_admin.pk) in sql[membership_locks[0]], sql[membership_locks[0]]
        # At org Admin and above the workspace rows are not locked up front;
        # the writes lock the rows they write.
        assert not _locks_before_the_first_write(
            queries, WorkspaceMembership, "FOR UPDATE"
        ), sql

    @pytest.mark.django_db(transaction=True)
    def test_picked_seat_raised_to_workspace_admin_before_the_lock_is_refused(
        self, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers both workspaces; the edit names ``workspace``
        # only, so it picks the target's row in ``second_workspace`` to
        # revoke. Between that pick and the lock the row is raised to
        # Workspace Admin on another connection, which commits. The row is
        # read again under the lock and the peer check on the rows the revoke
        # takes refuses it, in ``_recheck_workspace_scope``, before any write.
        # The refusal and its rollback already held at the previous commit,
        # where the check ran after the update had written the target's org
        # membership row and the named row; that it now comes before any
        # write is new.
        _add_ws_membership(
            sub_admin, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        picked = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        writers = []
        raised = _committed_before_the_seat_lock(
            _ws_rows(viewer, second_workspace),
            {
                "level": Level.WORKSPACE_ADMIN,
                "role": Level.to_ws_string(Level.WORKSPACE_ADMIN),
            },
            writers,
        )

        try:
            with raised as patched, CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    self._update(
                        organization, sub_admin, viewer, "workspace_access", workspace
                    )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        assert refused.value.code == "WS_ROLE_MODIFY_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        _assert_no_write_after_the_account_lock(queries)
        # The row was picked and locked by pk.
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        assert str(picked.pk) in sql[ws_locks[0]], sql[ws_locks[0]]
        # Nothing the update wrote is kept; the raise on the other connection
        # is.
        picked.refresh_from_db()
        assert picked.level == Level.WORKSPACE_ADMIN
        assert (picked.is_active, picked.deleted) == (True, False)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    def test_picked_seat_turned_off_before_the_lock_is_not_revoked(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers ``workspace``, ``second_workspace`` and
        # ``third``; the edit names ``workspace`` only, so it picks the
        # target's rows in the other two to revoke. Between that pick and the
        # lock the row in ``second_workspace`` is turned off on another
        # connection, which commits. Read again under the lock, it is not
        # revoked; the row in ``third`` is, and the update goes through.
        # This already held at the previous commit; it is pinned here as the
        # last-workspace check now counts from the seat read after the lock
        # (the named row it writes keeps the target in a workspace).
        third = _another_workspace(organization, user, "WS Rank Turned Off")
        for ws in (second_workspace, third):
            _add_ws_membership(sub_admin, ws, organization, Level.WORKSPACE_ADMIN)
        turned_off = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        revoked = _add_ws_membership(
            viewer, third, organization, Level.WORKSPACE_VIEWER
        )
        writers = []
        turning_off = _committed_before_the_seat_lock(
            _ws_rows(viewer, second_workspace), {"is_active": False}, writers
        )

        try:
            with turning_off as patched, CaptureQueriesContext(connection) as queries:
                changes = self._update(
                    organization, sub_admin, viewer, "workspace_access", workspace
                )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        # Both rows were picked and locked by pk; only the one still on is
        # revoked.
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        for seat in (turned_off, revoked):
            assert str(seat.pk) in sql[ws_locks[0]], sql[ws_locks[0]]
        assert changes["revoked_workspaces"] == 1
        turned_off.refresh_from_db()
        assert (turned_off.is_active, turned_off.deleted) == (False, False)
        revoked.refresh_from_db()
        assert (revoked.is_active, revoked.deleted) == (False, True)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("via", ["service", "route"])
    def test_seat_turned_on_before_the_lock_is_a_retryable_409(
        self, user, organization, workspace, second_workspace, sub_admin, viewer, via
    ):
        # The actor administers ``workspace``, ``second_workspace`` and
        # ``third``. The target has a row in ``workspace`` (the one the edit
        # names), an active row in ``second_workspace`` and a removed row in
        # ``third``, so the update picks only the row in ``second_workspace``
        # to revoke. Between that pick and the lock the row in ``third`` is
        # turned back on on another connection, which commits. The update
        # picks again after the lock, finds that row, which it did not lock,
        # and refuses with the retryable 409 before any write. Sent again, the
        # same request picks and locks both rows and revokes them.
        third = _another_workspace(organization, user, "WS Rank Turned On")
        for ws in (second_workspace, third):
            _add_ws_membership(sub_admin, ws, organization, Level.WORKSPACE_ADMIN)
        picked = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        turned_on = _add_ws_membership(
            viewer, third, organization, Level.WORKSPACE_VIEWER
        )
        _ws_rows(viewer, third).update(
            is_active=False, deleted=True, deleted_at=timezone.now()
        )
        client = _make_client(sub_admin, workspace)

        def send():
            if via == "service":
                return self._update(
                    organization, sub_admin, viewer, "workspace_access", workspace
                )
            return client.post(
                ORG_ROLE_URL,
                {
                    "user_id": str(viewer.id),
                    "org_level": Level.VIEWER,
                    "workspace_access": [
                        {
                            "workspace_id": str(workspace.id),
                            "level": Level.WORKSPACE_MEMBER,
                        }
                    ],
                },
                format="json",
            )

        writers = []
        turning_on = _committed_before_the_seat_lock(
            _ws_rows(viewer, third),
            {"is_active": True, "deleted": False, "deleted_at": None},
            writers,
        )

        try:
            with turning_on as patched, CaptureQueriesContext(connection) as queries:
                if via == "service":
                    with pytest.raises(
                        member_role_service.MemberRoleUpdateError
                    ) as refused:
                        send()
                else:
                    resp = send()
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        if via == "service":
            assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
            assert refused.value.status_code == status.HTTP_409_CONFLICT
            assert refused.value.retryable is True
            _assert_no_write_after_the_account_lock(queries)
        else:
            assert resp.status_code == status.HTTP_409_CONFLICT, resp.json()
            body = resp.json()
            assert body["code"] == member_role_service.ROLE_UPDATE_CONFLICT_RETRY, body
            assert body["message"] == get_error_message("ROLE_UPDATE_CONFLICT_RETRY")
            assert resp["Retry-After"] == str(
                member_role_service.ROLE_UPDATE_RETRY_AFTER_S
            )
        # Nothing the update would write is written; the turn-on made on the
        # other connection is kept.
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        picked.refresh_from_db()
        assert (picked.is_active, picked.deleted) == (True, False)
        turned_on.refresh_from_db()
        assert (turned_on.is_active, turned_on.deleted) == (True, False)
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

        # The same request, sent again, picks and locks both rows and
        # revokes them. The named workspace is set, so it is kept.
        if via == "service":
            changes = send()
        else:
            resp = send()
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            changes = resp.json()["result"]["changes"]
        assert changes["revoked_workspaces"] == 2
        for seat in (picked, turned_on):
            seat.refresh_from_db()
            assert (seat.is_active, seat.deleted) == (False, True)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER

    @pytest.mark.django_db(transaction=True)
    def test_seat_turned_on_between_the_seat_reads_is_a_retryable_409(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers ``workspace``, ``second_workspace`` and
        # ``third``. The target has active rows in ``workspace`` and
        # ``second_workspace`` and a removed row in ``third``. The edit sends
        # ``workspace_access=[]`` with no ``ws_level``, so it picks and locks
        # both active rows to revoke. After the seat read that follows the
        # lock, and just before the actor's rows are read again, the row in
        # ``third`` is turned back on on another connection, which commits.
        # The seat read made after the scope read then differs from the first
        # one, so the update answers with the retryable conflict before any
        # write instead of deciding from two reads of different moments. At
        # an earlier commit a later plain read counted that row as kept and
        # the revoke went through.
        third = _another_workspace(organization, user, "WS Rank Kept Snapshot")
        for ws in (second_workspace, third):
            _add_ws_membership(sub_admin, ws, organization, Level.WORKSPACE_ADMIN)
        seats = [
            _ws_rows(viewer, workspace).get(),
            _add_ws_membership(
                viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
            ),
        ]
        turned_on = _add_ws_membership(
            viewer, third, organization, Level.WORKSPACE_VIEWER
        )
        _ws_rows(viewer, third).update(
            is_active=False, deleted=True, deleted_at=timezone.now()
        )
        writers = []
        turning_on = _committed_before_the_actor_reread(
            _ws_rows(viewer, third),
            {"is_active": True, "deleted": False, "deleted_at": None},
            writers,
        )

        try:
            with turning_on as patched, CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    member_role_service.update_member_role(
                        organization=organization,
                        actor=sub_admin,
                        target_user_id=viewer.id,
                        org_level=Level.VIEWER,
                        workspace_access=[],
                        workspace_access_provided=True,
                    )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert refused.value.status_code == status.HTTP_409_CONFLICT
        assert refused.value.retryable is True
        _assert_no_write_after_the_account_lock(queries)
        # Both active rows were picked and locked by pk; the row in ``third``,
        # removed at the pick, was not.
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        for seat in seats:
            assert str(seat.pk) in sql[ws_locks[0]], sql[ws_locks[0]]
        assert str(turned_on.pk) not in sql[ws_locks[0]], sql[ws_locks[0]]
        # Nothing the update wrote is kept, and the turn-on made on the other
        # connection is.
        for seat in seats:
            seat.refresh_from_db()
            assert (seat.is_active, seat.deleted) == (True, False)
            assert seat.level == Level.WORKSPACE_VIEWER
        turned_on.refresh_from_db()
        assert (turned_on.is_active, turned_on.deleted) == (True, False)
        org_row = _org_rows(viewer, organization).get()
        assert (org_row.level, org_row.is_active) == (Level.VIEWER, True)

    @pytest.mark.django_db(transaction=True)
    def test_seat_and_scope_granted_between_the_seat_reads_is_a_retryable_409(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers ``workspace`` only and has a removed
        # Workspace Admin row in ``second_workspace``, where the target has a
        # removed Workspace Admin row too; the target's pending invite lists
        # both workspaces. The edit names ``workspace``, so the first pick
        # finds nothing to revoke and the seat read after the lock finds no
        # row outside ``workspace``. Between that seat read and the actor's
        # scope read, both rows in ``second_workspace`` are restored on
        # another connection, which commits. The scope read sees the actor's
        # restored row, so ``second_workspace`` (which the invite lists) is
        # in scope, while the seat read has no target row there: the two
        # reads do not describe one moment. The seat read made again after
        # the scope read finds the target's row, and the update is refused
        # with the retryable 409 before any write; the invite still lists
        # ``second_workspace``. Sent again, the same request picks and locks
        # the target's row there, now a peer Workspace Admin, and the peer
        # check refuses it before any write.
        _add_ws_membership(
            sub_admin, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        peer_seat = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        both_rows = WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user__in=[sub_admin, viewer]
        )
        both_rows.update(is_active=False, deleted=True, deleted_at=timezone.now())
        listed = [
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_VIEWER}
            for ws in (workspace, second_workspace)
        ]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=viewer.email,
            level=Level.VIEWER,
            workspace_access=listed,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        writers = []
        restoring = _committed_before_the_actor_reread(
            both_rows,
            {
                "level": Level.WORKSPACE_ADMIN,
                "role": Level.to_ws_string(Level.WORKSPACE_ADMIN),
                "is_active": True,
                "deleted": False,
                "deleted_at": None,
            },
            writers,
        )

        def assert_nothing_changed():
            # Nothing the update would write is written; the restore made on
            # the other connection is kept.
            peer_seat.refresh_from_db()
            assert (peer_seat.is_active, peer_seat.deleted) == (True, False)
            assert peer_seat.level == Level.WORKSPACE_ADMIN
            assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
            assert _org_rows(viewer, organization).get().level == Level.VIEWER
            invite.refresh_from_db()
            assert invite.level == Level.VIEWER
            assert invite.workspace_access == listed

        try:
            with restoring as patched, CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    self._update(
                        organization, sub_admin, viewer, "workspace_access", workspace
                    )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert refused.value.status_code == status.HTTP_409_CONFLICT
        assert refused.value.retryable is True
        _assert_no_write_after_the_account_lock(queries)
        # The target's row in ``second_workspace`` was removed at the pick,
        # so the seat lock left it out.
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        assert str(peer_seat.pk) not in sql[ws_locks[0]], sql[ws_locks[0]]
        assert_nothing_changed()

        # The same request, sent again, picks and locks the target's row in
        # ``second_workspace``, and the peer check on the rows the revoke
        # takes refuses it before any write.
        with CaptureQueriesContext(connection) as queries:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._update(
                    organization, sub_admin, viewer, "workspace_access", workspace
                )

        assert refused.value.code == "WS_ROLE_MODIFY_FORBIDDEN"
        assert refused.value.status_code == status.HTTP_403_FORBIDDEN
        assert refused.value.retryable is False
        _assert_no_write_after_the_account_lock(queries)
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        assert str(peer_seat.pk) in sql[ws_locks[0]], sql[ws_locks[0]]
        assert_nothing_changed()

    @pytest.mark.django_db(transaction=True)
    def test_scope_granted_then_seats_removed_between_the_reads_is_a_409(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The target's row in ``second_workspace`` is removed the way the
        # workspace member remove route removes one (``deleted`` set,
        # ``is_active`` left on), and so is the actor's; the target's pending
        # invite lists both workspaces. After the seat read that follows the
        # lock, another connection restores both rows at Workspace Admin just
        # before the actor's scope is read, so that read puts
        # ``second_workspace`` in scope. Then, before the seat read made
        # again, both rows are removed once more. Both seat reads leave the
        # target's row out, so they agree, but the scope read made again no
        # longer has ``second_workspace``: the reads do not describe one
        # moment, and the update answers with the retryable 409 before any
        # write instead of dropping ``second_workspace`` from the invite.
        actor_row = _add_ws_membership(
            sub_admin, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        target_row = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_ADMIN
        )
        both_rows = WorkspaceMembership._base_manager.filter(
            pk__in=[actor_row.pk, target_row.pk]
        )
        both_rows.update(deleted=True, deleted_at=timezone.now())
        listed = [
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_VIEWER}
            for ws in (workspace, second_workspace)
        ]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=viewer.email,
            level=Level.VIEWER,
            workspace_access=listed,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        writers = []

        def on_another_connection(fields):
            writing, outcome = _run_in_thread(lambda: both_rows.update(**fields))
            writers.append(writing)
            writing.join(THREAD_TIMEOUT_S)
            assert not writing.is_alive(), "the change waited on a lock"
            assert "error" not in outcome, outcome.get("error")

        real_scope = member_role_service._reread_actor_scope
        real_seats = member_role_service._target_seats_outside
        scope_calls = []
        seat_calls = []

        def scope_read(*args, **kwargs):
            scope_calls.append(1)
            if len(scope_calls) == 1:
                on_another_connection({"deleted": False, "deleted_at": None})
            return real_scope(*args, **kwargs)

        def seat_read(*args, **kwargs):
            seat_calls.append(1)
            if len(scope_calls) == 1 and len(seat_calls) == 3:
                on_another_connection({"deleted": True, "deleted_at": timezone.now()})
            return real_seats(*args, **kwargs)

        try:
            with patch(
                "accounts.services.member_role_service._reread_actor_scope",
                side_effect=scope_read,
            ), patch(
                "accounts.services.member_role_service._target_seats_outside",
                side_effect=seat_read,
            ), CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    self._update(
                        organization, sub_admin, viewer, "workspace_access", workspace
                    )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        # Pick, seat read after the lock, seat read made again; then the
        # scope read made again.
        assert len(seat_calls) == 3
        assert len(scope_calls) == 2
        assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert refused.value.status_code == status.HTTP_409_CONFLICT
        assert refused.value.retryable is True
        _assert_no_write_after_the_account_lock(queries)
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        assert invite.workspace_access == listed
        target_row.refresh_from_db()
        assert (target_row.is_active, target_row.deleted) == (True, True)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    def test_seat_restored_and_seat_added_between_the_seat_reads_is_a_retryable_409(
        self, user, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers ``workspace``, ``second_workspace`` and
        # ``third``. The target has a row in ``workspace`` (the one the edit
        # names), a removed row in ``second_workspace`` and none in
        # ``third``, so the first pick finds nothing to revoke and the seat
        # read after the lock finds no row outside ``workspace``. Between
        # that seat read and the actor's scope read, another connection
        # restores the target's row in ``second_workspace`` and adds one in
        # ``third``, in one transaction, which commits. The seat read made
        # again after the scope read finds both rows, which the update did
        # not lock, and the update is refused with the retryable 409 before
        # any write. Sent again, the same request picks, locks and revokes
        # both rows; the named workspace is set, so it is kept.
        third = _another_workspace(organization, user, "WS Rank Restored Added")
        for ws in (second_workspace, third):
            _add_ws_membership(sub_admin, ws, organization, Level.WORKSPACE_ADMIN)
        restored = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        _ws_rows(viewer, second_workspace).update(
            is_active=False, deleted=True, deleted_at=timezone.now()
        )
        target_org_row = _org_rows(viewer, organization).get()

        def restore_and_add():
            with transaction.atomic():
                _ws_rows(viewer, second_workspace).update(
                    is_active=True, deleted=False, deleted_at=None
                )
                WorkspaceMembership._base_manager.create(
                    workspace_id=third.id,
                    user_id=viewer.pk,
                    organization_membership_id=target_org_row.pk,
                    role=Level.to_ws_string(Level.WORKSPACE_VIEWER),
                    level=Level.WORKSPACE_VIEWER,
                    is_active=True,
                )

        writers = []
        writing = _written_before_the_actor_reread(restore_and_add, writers)

        try:
            with writing as patched, CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    self._update(
                        organization, sub_admin, viewer, "workspace_access", workspace
                    )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert refused.value.status_code == status.HTTP_409_CONFLICT
        assert refused.value.retryable is True
        _assert_no_write_after_the_account_lock(queries)
        # The row in ``second_workspace`` was removed at the pick, so the
        # seat lock left it out.
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        assert str(restored.pk) not in sql[ws_locks[0]], sql[ws_locks[0]]
        # Nothing the update would write is written; the restore and the
        # insert made on the other connection are kept.
        added = _ws_rows(viewer, third).get()
        for seat in (restored, added):
            seat.refresh_from_db()
            assert (seat.is_active, seat.deleted) == (True, False)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

        # The same request, sent again, picks, locks and revokes both rows.
        # The named workspace is set, so it is kept.
        changes = self._update(
            organization, sub_admin, viewer, "workspace_access", workspace
        )
        assert changes["revoked_workspaces"] == 2
        for seat in (restored, added):
            seat.refresh_from_db()
            assert (seat.is_active, seat.deleted) == (False, True)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER

    @pytest.mark.django_db
    def test_removed_row_outside_the_scope_is_not_counted_as_kept(
        self, user, organization, workspace, sub_admin, viewer
    ):
        # The target's only other row is in a workspace the actor does not
        # administer, and it was removed the way the workspace member remove
        # route removes a row: ``deleted`` is set and ``is_active`` is left
        # on. Revoking the target's last real row must still be refused.
        outside = _another_workspace(organization, user, "WS Rank Removed Row")
        removed = _add_ws_membership(
            viewer, outside, organization, Level.WORKSPACE_VIEWER
        )
        _ws_rows(viewer, outside).update(deleted=True, deleted_at=timezone.now())
        seat = _ws_rows(viewer, workspace).get()

        with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
            member_role_service.update_member_role(
                organization=organization,
                actor=sub_admin,
                target_user_id=viewer.id,
                org_level=Level.VIEWER,
                workspace_access=[],
                workspace_access_provided=True,
            )

        assert refused.value.code == "CANNOT_REMOVE_LAST_WS"
        seat.refresh_from_db()
        assert (seat.is_active, seat.deleted) == (True, False)
        removed.refresh_from_db()
        assert (removed.is_active, removed.deleted) == (True, True)

    @pytest.mark.django_db(transaction=True)
    def test_actor_made_workspace_admin_after_the_pick_is_a_retryable_409(
        self, organization, workspace, second_workspace, sub_admin, viewer
    ):
        # The actor administers ``workspace`` and is a Workspace Member of
        # ``second_workspace``, where the target has an active row the edit
        # does not name. The first pick leaves that row out, as the actor
        # does not administer its workspace. Between that pick and the lock
        # the actor is made Workspace Admin of ``second_workspace`` on
        # another connection, which commits. After the lock the seat read
        # finds the row and the scope read puts its workspace in scope, so
        # the pick check finds a row it did not lock and refuses with the
        # retryable 409 before any write. Sent again, the same request picks,
        # locks and revokes it. This already held at the previous commit.
        actor_seat = _add_ws_membership(
            sub_admin, second_workspace, organization, Level.WORKSPACE_MEMBER
        )
        unnamed = _add_ws_membership(
            viewer, second_workspace, organization, Level.WORKSPACE_VIEWER
        )
        writers = []
        made_admin = _committed_before_the_seat_lock(
            _ws_rows(sub_admin, second_workspace),
            {
                "level": Level.WORKSPACE_ADMIN,
                "role": Level.to_ws_string(Level.WORKSPACE_ADMIN),
            },
            writers,
        )

        try:
            with made_admin as patched, CaptureQueriesContext(connection) as queries:
                with pytest.raises(
                    member_role_service.MemberRoleUpdateError
                ) as refused:
                    self._update(
                        organization, sub_admin, viewer, "workspace_access", workspace
                    )
        finally:
            for writer in writers:
                writer.join(THREAD_TIMEOUT_S)

        assert not any(writer.is_alive() for writer in writers)
        assert patched.called
        assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert refused.value.status_code == status.HTTP_409_CONFLICT
        assert refused.value.retryable is True
        _assert_no_write_after_the_account_lock(queries)
        # The row was not picked, so the seat lock left it out.
        sql = [query["sql"] for query in queries.captured_queries]
        ws_locks = _own_row_locks(queries, WorkspaceMembership, "FOR UPDATE")
        assert ws_locks, sql
        assert str(unnamed.pk) not in sql[ws_locks[0]], sql[ws_locks[0]]
        # Nothing the update would write is written; the raise made on the
        # other connection is kept.
        actor_seat.refresh_from_db()
        assert actor_seat.level == Level.WORKSPACE_ADMIN
        unnamed.refresh_from_db()
        assert (unnamed.is_active, unnamed.deleted) == (True, False)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_VIEWER
        assert _org_rows(viewer, organization).get().level == Level.VIEWER

        # The same request, sent again, picks, locks and revokes the row. The
        # named workspace is set, so it is kept.
        changes = self._update(
            organization, sub_admin, viewer, "workspace_access", workspace
        )
        assert changes["revoked_workspaces"] == 1
        unnamed.refresh_from_db()
        assert (unnamed.is_active, unnamed.deleted) == (False, True)
        assert _ws_rows(viewer, workspace).get().level == Level.WORKSPACE_MEMBER


def _org_row_save_pauses_before(account, locked, release):
    """Pause the first ``OrganizationMembership.save`` of a row of
    ``account``, before it writes. Every other save runs through."""
    real = OrganizationMembership.save

    def hold_then_save(self, *args, **kwargs):
        if str(self.user_id) == str(account.pk) and not locked.is_set():
            locked.set()
            release.hold()
        return real(self, *args, **kwargs)

    return patch.object(OrganizationMembership, "save", hold_then_save)


def _seat_insert_pauses_after(account, written, locked, release):
    """Pause just after the first insert of a ``WorkspaceMembership`` row of
    ``account``: the writer has inserted it and not gone on. ``written``
    records the workspace of the row it paused on. Every other save runs
    through, updates of ``account``'s rows among them."""
    real = WorkspaceMembership.save

    def save_and_hold(self, *args, **kwargs):
        inserting = self._state.adding
        real(self, *args, **kwargs)
        if inserting and str(self.user_id) == str(account.pk) and not locked.is_set():
            written.append(self.workspace_id)
            locked.set()
            release.hold()

    return patch.object(WorkspaceMembership, "save", save_and_hold)


def _seat_write_pauses_before(account, locked, release):
    """Pause the first ``WorkspaceMembership.save`` of a row of ``account``,
    insert or update, before it writes. Every other save runs through."""
    real = WorkspaceMembership.save

    def hold_then_save(self, *args, **kwargs):
        if str(self.user_id) == str(account.pk) and not locked.is_set():
            locked.set()
            release.hold()
        return real(self, *args, **kwargs)

    return patch.object(WorkspaceMembership, "save", hold_then_save)


def _seat_write_pauses_after_the_one_in(account, workspace, saves, locked, release):
    """Pause just after the first ``WorkspaceMembership.save`` of
    ``account``'s row in ``workspace``: the writer then holds that row's lock.
    ``saves`` records, in order, the user, the workspace and whether it was
    an insert, for every save up to and including that one. Every other save
    runs through, the role update's among them."""
    real = WorkspaceMembership.save

    def save_and_hold(self, *args, **kwargs):
        inserting = self._state.adding
        real(self, *args, **kwargs)
        if locked.is_set():
            return
        saves.append((str(self.user_id), str(self.workspace_id), inserting))
        is_account = str(self.user_id) == str(account.pk)
        if is_account and str(self.workspace_id) == str(workspace.id):
            locked.set()
            release.hold()

    return patch.object(WorkspaceMembership, "save", save_and_hold)


def _another_workspace(organization, created_by, name):
    return Workspace.objects.create(
        name=name,
        organization=organization,
        is_active=True,
        created_by=created_by,
    )


def _set_workspace_member(organization, actor, target, workspace):
    """The role update the race tests run on their own connection: the
    target set to Workspace Member in ``workspace`` by ``actor``."""

    def run():
        # The view sets the request's organization before the service runs.
        set_workspace_context(organization=organization)
        return member_role_service.update_member_role(
            organization=organization,
            actor=User.objects.get(pk=actor.pk),
            target_user_id=target.id,
            ws_level=Level.WORKSPACE_MEMBER,
            workspace_id=workspace.id,
        )

    return run


def _assert_seat_added(account, workspace, organization):
    """``account``'s row in ``workspace`` was inserted by the request at
    Workspace Member, on and pointing at ``account``'s org membership."""
    row = _ws_rows(account, workspace).get()
    assert (row.is_active, row.deleted) == (True, False)
    assert row.role == OrganizationRoles.WORKSPACE_MEMBER.value
    org_row = _org_rows(account, organization).get()
    assert row.organization_membership_id == org_row.pk


@pytest.mark.integration
@pytest.mark.api
class TestActorReinviteRaceWithRoleUpdate:
    """A request that writes workspace rows of the actor of a role update
    below org Admin, and in some shapes of its target, in its transaction,
    run alongside that update in the shapes below. The update locks none of
    the actor's workspace rows (it reads them again after its locks) and
    takes the membership rows FOR NO KEY UPDATE. That lock is what lets the
    request's foreign key checks, run at its commit, go past the update's
    membership locks in the shapes where the update waits on the request.
    In each shape here both sides finish and neither fails. Other writers
    and orders are not covered."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("target_in_other", [False, True])
    def test_role_update_does_not_wait_for_the_actor_reinvite(
        self, user, organization, target_in_other
    ):
        # The assistant's invite tool, re-inviting an existing account, saves
        # its workspace rows one by one in one transaction.
        from ai_tools.base import ToolContext
        from ai_tools.tools.users.invite_users import InviteUsersTool

        suffix = uuid.uuid4().hex[:8]
        # The invite's workspace query has no order, so it may write the
        # actor's rows in either workspace first; the pause below is on the
        # row in ``named`` whichever comes first.
        named = _another_workspace(organization, user, f"WS Reinvite Named {suffix}")
        other = _another_workspace(organization, user, f"WS Reinvite Other {suffix}")
        inviter = _make_user(
            organization, f"rr-inviter-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        actor = _make_user(
            organization, f"rr-actor-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        actor_org_row = _org_rows(actor, organization).get()
        # The actor is Workspace Admin of both. Its row in ``named``, which
        # the invite holds when it pauses, has the higher pk: an update that
        # locked the actor's row in ``named`` would wait on the invite. One
        # that locked both in pk order would take the row in ``other`` first
        # and then wait on the invite for the row in ``named``: with the
        # invite writing ``named`` first, the invite would then wait on it for
        # the row in ``other``; with ``other`` first, the update would wait on
        # the invite at once. Either way it would not finish in the pause.
        low_pk, high_pk = sorted([uuid.uuid4(), uuid.uuid4()])
        for ws, pk in ((named, high_pk), (other, low_pk)):
            WorkspaceMembership.no_workspace_objects.create(
                id=pk,
                workspace=ws,
                user=actor,
                role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
                level=Level.WORKSPACE_ADMIN,
                organization_membership=actor_org_row,
                is_active=True,
            )
        # The target has a row in ``named``, and with ``target_in_other`` one
        # in ``other`` too. The single workspace edit locks only the target's
        # row in ``named`` and reads only the actor's row there: the target's
        # row in ``other`` adds no lock and no read.
        target = _make_user(
            organization, f"rr-target-{suffix}@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, named, organization, Level.WORKSPACE_VIEWER)
        if target_in_other:
            _add_ws_membership(target, other, organization, Level.WORKSPACE_VIEWER)
        saves = []
        locked = threading.Event()
        release = _Release()

        def reinvite_actor():
            context = ToolContext(
                user=User.objects.get(pk=inviter.pk),
                organization=organization,
                workspace=named,
            )
            return InviteUsersTool().run(
                {
                    "emails": [actor.email],
                    "role": OrganizationRoles.WORKSPACE_ADMIN.value,
                    "workspace_ids": [str(named.id), str(other.id)],
                },
                context,
            )

        def role_update():
            # The view sets the request's organization before the service runs.
            set_workspace_context(organization=organization)
            return member_role_service.update_member_role(
                organization=organization,
                actor=User.objects.get(pk=actor.pk),
                target_user_id=target.id,
                ws_level=Level.WORKSPACE_MEMBER,
                workspace_id=named.id,
            )

        updating = None
        held_while_paused = None
        finished_while_paused = False
        still_paused = False
        with _seat_write_pauses_after_the_one_in(actor, named, saves, locked, release):
            inviting, invite_outcome = _run_in_thread(reinvite_actor)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), invite_outcome
                held_while_paused = _row_is_locked_elsewhere(
                    WorkspaceMembership, high_pk
                )
                updating, update_outcome = _run_in_thread(role_update)
                # The invite is still paused, holding the actor's row in
                # ``named``: the update takes no lock it holds, so it commits
                # first.
                updating.join(THREAD_TIMEOUT_S)
                finished_while_paused = not updating.is_alive()
                # Only the test releases the invite, so it was paused all along.
                still_paused = inviting.is_alive() and not release.timed_out
            finally:
                release.set()
                inviting.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        # The invite held the actor's row in ``named`` when the update ran,
        # having saved only the actor's rows, in either workspace order.
        assert saves[-1] == (str(actor.pk), str(named.id), False), saves
        assert {user_id for user_id, _, _ in saves} == {str(actor.pk)}, saves
        assert {ws_id for _, ws_id, _ in saves} <= {str(named.id), str(other.id)}
        assert held_while_paused, "the invite did not hold the actor's row"
        assert still_paused, "the invite went on before the test released it"
        assert finished_while_paused, update_outcome
        assert not inviting.is_alive(), "the invite did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else. The tool
        # reports a failure per address in ``errors`` instead of raising.
        assert "error" not in invite_outcome, invite_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        result = invite_outcome["value"]
        assert not result.is_error, result.content
        assert result.data["errors"] == [], result.data
        assert [row["status"] for row in result.data["results"]] == ["existing"]
        changes = update_outcome["value"]
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        # The update committed first and set the target's level; the invite
        # then committed and left the actor Workspace Admin of both.
        for ws in (named, other):
            actor_row = _ws_rows(actor, ws).get()
            assert (actor_row.is_active, actor_row.deleted) == (True, False)
            assert actor_row.level == Level.WORKSPACE_ADMIN
            assert actor_row.role == OrganizationRoles.WORKSPACE_ADMIN.value
        target_row = _ws_rows(target, named).get()
        assert (target_row.is_active, target_row.deleted) == (True, False)
        assert target_row.level == Level.WORKSPACE_MEMBER
        if target_in_other:
            assert _ws_rows(target, other).get().level == Level.WORKSPACE_VIEWER
        else:
            assert not _ws_rows(target, other).exists()
        assert _org_rows(target, organization).get().level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    def test_role_update_and_workspace_batch_invite_both_finish(
        self, user, organization, workspace
    ):
        # One workspace invite request re-invites the actor and a pending
        # target into ``workspace``, where both already have a row. In its
        # one transaction it updates the actor's existing row there, then
        # turns the target's org membership on. The role update locks the
        # target's org membership: had it also waited for the actor's
        # existing row, each would hold what the other waits for. (A row the
        # request inserts is covered by the tests below.)
        suffix = uuid.uuid4().hex[:8]
        inviter = _make_user(
            organization, f"wb-inviter-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        actor = _make_user(
            organization, f"wb-actor-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        actor_seat = _add_ws_membership(
            actor, workspace, organization, Level.WORKSPACE_ADMIN
        )
        # Invited at Viewer, not accepted yet: the org membership is there,
        # turned off, with a Workspace Viewer row in ``workspace``.
        target = _make_user(
            organization, f"wb-target-{suffix}@futureagi.com", "Viewer", Level.VIEWER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        _org_rows(target, organization).update(is_active=False)
        invite = _offer_invite(user, organization, workspace, target, Level.VIEWER)
        inviter_client = _make_client(inviter, workspace)
        locked = threading.Event()
        release = _Release()

        def batch_reinvite():
            return inviter_client.post(
                WORKSPACE_INVITE_URL,
                {
                    "emails": [actor.email, target.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER.value,
                    "workspace_ids": [str(workspace.id)],
                    "select_all": False,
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
                ws_level=Level.WORKSPACE_MEMBER,
                workspace_id=workspace.id,
            )

        updating = None
        held_while_paused = None
        finished_while_paused = False
        still_paused = False
        # The request pauses after it wrote the actor's row and before it
        # saves the target's org membership.
        with _org_row_save_pauses_before(target, locked, release):
            inviting, invite_outcome = _run_in_thread(batch_reinvite)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), invite_outcome
                held_while_paused = _row_is_locked_elsewhere(
                    WorkspaceMembership, actor_seat.pk
                )
                updating, update_outcome = _run_in_thread(role_update)
                updating.join(THREAD_TIMEOUT_S)
                finished_while_paused = not updating.is_alive()
                # Only the test releases the request, so it was paused all along.
                still_paused = inviting.is_alive() and not release.timed_out
            finally:
                release.set()
                inviting.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        assert held_while_paused, "the request did not hold the actor's row"
        assert still_paused, "the request went on before the test released it"
        assert finished_while_paused, update_outcome
        assert not inviting.is_alive(), "the request did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else. A deadlock
        # at the request's commit is raised as the view's transaction
        # closes, outside its try, so it shows in invite_outcome as an
        # error; any other error comes back as a 400.
        assert "error" not in invite_outcome, invite_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        response = invite_outcome["value"]
        assert response.status_code == status.HTTP_200_OK, response.data
        results = response.data["result"]["results"]
        assert [row["email"] for row in results] == [actor.email, target.email]
        assert [row["status"] for row in results] == ["updated", "updated"]
        changes = update_outcome["value"]
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        # The role update committed first and set the target's level; the
        # request then turned the target's org membership on. It writes no
        # level on an existing row, so the actor's level is unchanged.
        target_org_row = _org_rows(target, organization).get()
        assert (target_org_row.is_active, target_org_row.deleted) == (True, False)
        assert target_org_row.invited_by_id == inviter.id
        assert target_org_row.level == Level.VIEWER
        target_seat = _ws_rows(target, workspace).get()
        assert (target_seat.is_active, target_seat.deleted) == (True, False)
        assert target_seat.level == Level.WORKSPACE_MEMBER
        actor_seat.refresh_from_db()
        assert (actor_seat.is_active, actor_seat.deleted) == (True, False)
        assert actor_seat.level == Level.WORKSPACE_ADMIN
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    def test_role_update_and_invite_inserting_the_actor_row_both_finish(
        self, user, organization, workspace
    ):
        # One workspace invite request adds the actor, then an active target,
        # to ``workspace`` and ``second``. It saves each account's rows in
        # the same workspace order, all of the actor's first, so by the time
        # it writes the target's row in ``workspace`` it has inserted the
        # actor's row in ``second``, pointing at the actor's org membership.
        # It pauses just after it updates the target's row in ``workspace``,
        # holding that row. The role update, run in the pause, takes the
        # membership rows, the actor's among them, and waits on the target's
        # row. Once the request goes on, it commits, and its foreign key
        # checks, deferred to the commit, take FOR KEY SHARE on the actor's
        # org membership while the update still holds it. Under plain FOR
        # UPDATE that check would wait on the update, which waits on the
        # request for the target's row: a deadlock. FOR NO KEY UPDATE lets
        # it pass, and the update then finishes. The request also inserts the
        # target's row in ``second``, before or after the pause by the loop's
        # order, and the check on the target's org membership stands as the
        # actor's does; the next test isolates the actor's.
        suffix = uuid.uuid4().hex[:8]
        second = _another_workspace(organization, user, f"WS Insert Actor {suffix}")
        inviter = _make_user(
            organization, f"wi-inviter-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        actor = _make_user(
            organization, f"wi-actor-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        actor_org_row = _org_rows(actor, organization).get()
        actor_seat = _add_ws_membership(
            actor, workspace, organization, Level.WORKSPACE_ADMIN
        )
        # Active, with a Workspace Viewer row in ``workspace`` only.
        target = _make_user(
            organization, f"wi-target-{suffix}@futureagi.com", "Viewer", Level.VIEWER
        )
        target_seat = _add_ws_membership(
            target, workspace, organization, Level.WORKSPACE_VIEWER
        )
        inviter_client = _make_client(inviter, workspace)
        saves = []
        locked = threading.Event()
        release = _Release()

        def batch_invite():
            return inviter_client.post(
                WORKSPACE_INVITE_URL,
                {
                    "emails": [actor.email, target.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER.value,
                    "workspace_ids": [str(workspace.id), str(second.id)],
                    "select_all": False,
                },
                format="json",
            )

        updating = None
        held_while_paused = None
        waited_while_paused = False
        update_held_actor_row = None
        with _seat_write_pauses_after_the_one_in(
            target, workspace, saves, locked, release
        ):
            inviting, invite_outcome = _run_in_thread(batch_invite)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), invite_outcome
                held_while_paused = _row_is_locked_elsewhere(
                    WorkspaceMembership, target_seat.pk
                )
                updating, update_outcome = _run_in_thread(
                    _set_workspace_member(organization, actor, target, workspace)
                )
                # No join here: the update waits until the request goes on.
                waited_while_paused = _wait_for_a_lock_waiter() and updating.is_alive()
                update_held_actor_row = _row_is_locked_elsewhere(
                    OrganizationMembership, actor_org_row.pk
                )
            finally:
                release.set()
                inviting.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        # The request paused just after it updated the target's row in
        # ``workspace``, having inserted the actor's row in ``second``.
        assert (str(actor.pk), str(second.id), True) in saves, saves
        assert saves[-1] == (str(target.pk), str(workspace.id), False), saves
        assert held_while_paused, "the request did not hold the target's row"
        assert waited_while_paused, "the update did not wait on the request"
        assert update_held_actor_row, "the update did not hold the actor's row"
        assert not inviting.is_alive(), "the request did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else. A deadlock
        # at the request's commit is raised as the view's transaction
        # closes, outside its try, so it shows in invite_outcome as an
        # error; any other error comes back as a 400.
        assert "error" not in invite_outcome, invite_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        response = invite_outcome["value"]
        assert response.status_code == status.HTTP_200_OK, response.data
        results = response.data["result"]["results"]
        assert [row["email"] for row in results] == [actor.email, target.email]
        changes = update_outcome["value"]
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        # The request committed first and added both to ``second``; the
        # update then set the target's level in ``workspace``.
        target_org_row = _org_rows(target, organization).get()
        assert (target_org_row.is_active, target_org_row.deleted) == (True, False)
        assert target_org_row.level == Level.VIEWER
        target_seat.refresh_from_db()
        assert (target_seat.is_active, target_seat.deleted) == (True, False)
        assert target_seat.level == Level.WORKSPACE_MEMBER
        actor_seat.refresh_from_db()
        assert (actor_seat.is_active, actor_seat.deleted) == (True, False)
        assert actor_seat.level == Level.WORKSPACE_ADMIN
        _assert_seat_added(actor, second, organization)
        _assert_seat_added(target, second, organization)

    @pytest.mark.django_db(transaction=True)
    def test_role_update_waits_on_the_target_row_then_both_finish(
        self, user, organization, workspace
    ):
        # One workspace invite request adds an active target, then the
        # actor, to ``workspace`` and ``second``. The target already has a
        # row in both, so the request only updates the target's rows and
        # inserts none: the one row it inserts is the actor's in ``second``,
        # and the only foreign key check at its commit against a membership
        # row the update holds is the one on the actor's. The request
        # updates both of the target's rows, then pauses before it writes
        # any row of the actor. The role update takes the account and
        # membership rows, the actor's among them, and waits on the target's
        # row in ``workspace``, the only workspace row it locks. Once the
        # request goes on, it inserts the actor's row in ``second``, pointing
        # at the actor's org membership, and commits; its foreign key checks,
        # deferred to the commit, take FOR KEY SHARE on the actor's org
        # membership while the update still holds it. Under plain FOR UPDATE
        # that would wait on the update, which waits on the request: a
        # deadlock. FOR NO KEY UPDATE lets it pass, and the update then
        # finishes.
        suffix = uuid.uuid4().hex[:8]
        second = _another_workspace(organization, user, f"WS Hold Target {suffix}")
        inviter = _make_user(
            organization, f"wt-inviter-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        actor = _make_user(
            organization, f"wt-actor-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        actor_org_row = _org_rows(actor, organization).get()
        actor_seat = _add_ws_membership(
            actor, workspace, organization, Level.WORKSPACE_ADMIN
        )
        target = _make_user(
            organization, f"wt-target-{suffix}@futureagi.com", "Viewer", Level.VIEWER
        )
        target_seat = _add_ws_membership(
            target, workspace, organization, Level.WORKSPACE_VIEWER
        )
        target_second_seat = _add_ws_membership(
            target, second, organization, Level.WORKSPACE_VIEWER
        )
        inviter_client = _make_client(inviter, workspace)
        locked = threading.Event()
        release = _Release()

        def batch_invite():
            return inviter_client.post(
                WORKSPACE_INVITE_URL,
                {
                    "emails": [target.email, actor.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER.value,
                    "workspace_ids": [str(workspace.id), str(second.id)],
                    "select_all": False,
                },
                format="json",
            )

        updating = None
        held_while_paused = None
        waited_while_paused = False
        update_held_actor_row = None
        with _seat_write_pauses_before(actor, locked, release):
            inviting, invite_outcome = _run_in_thread(batch_invite)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), invite_outcome
                held_while_paused = _row_is_locked_elsewhere(
                    WorkspaceMembership, target_seat.pk
                )
                updating, update_outcome = _run_in_thread(
                    _set_workspace_member(organization, actor, target, workspace)
                )
                # No join here: the update waits until the request goes on.
                waited_while_paused = _wait_for_a_lock_waiter() and updating.is_alive()
                update_held_actor_row = _row_is_locked_elsewhere(
                    OrganizationMembership, actor_org_row.pk
                )
            finally:
                release.set()
                inviting.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        assert held_while_paused, "the request did not hold the target's row"
        assert waited_while_paused, "the update did not wait on the request"
        assert update_held_actor_row, "the update did not hold the actor's row"
        assert not inviting.is_alive(), "the request did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else.
        assert "error" not in invite_outcome, invite_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        response = invite_outcome["value"]
        assert response.status_code == status.HTTP_200_OK, response.data
        results = response.data["result"]["results"]
        assert [row["email"] for row in results] == [target.email, actor.email]
        changes = update_outcome["value"]
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        # The request committed first; the update then set the target's
        # level in ``workspace``.
        target_seat.refresh_from_db()
        assert (target_seat.is_active, target_seat.deleted) == (True, False)
        assert target_seat.level == Level.WORKSPACE_MEMBER
        assert _org_rows(target, organization).get().level == Level.VIEWER
        # The request wrote only the role on the target's existing row in
        # ``second``, and the update left that row alone.
        second_seat = _ws_rows(target, second).get()
        assert second_seat.pk == target_second_seat.pk
        assert (second_seat.is_active, second_seat.deleted) == (True, False)
        assert second_seat.role == OrganizationRoles.WORKSPACE_MEMBER.value
        assert second_seat.level == Level.WORKSPACE_VIEWER
        actor_seat.refresh_from_db()
        assert (actor_seat.is_active, actor_seat.deleted) == (True, False)
        assert actor_seat.level == Level.WORKSPACE_ADMIN
        _assert_seat_added(actor, second, organization)

    @pytest.mark.django_db(transaction=True)
    def test_role_update_and_workspace_create_adding_both_finish(
        self, user, organization, workspace
    ):
        # An org Admin creates a workspace and adds the actor, then the
        # target, to it in one transaction: each row inserted points at that
        # account's org membership. The request pauses between the two
        # inserts, and the role update runs in the pause. This only checks
        # that both finish: the request only inserts, so it holds no row the
        # update waits on, and its foreign key checks run at its commit,
        # after the update has committed. It would pass with the membership
        # rows taken plain FOR UPDATE too.
        suffix = uuid.uuid4().hex[:8]
        creator = _make_user(
            organization, f"wc-creator-{suffix}@futureagi.com", "Admin", Level.ADMIN
        )
        actor = _make_user(
            organization, f"wc-actor-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        actor_seat = _add_ws_membership(
            actor, workspace, organization, Level.WORKSPACE_ADMIN
        )
        target = _make_user(
            organization, f"wc-target-{suffix}@futureagi.com", "Viewer", Level.VIEWER
        )
        target_seat = _add_ws_membership(
            target, workspace, organization, Level.WORKSPACE_VIEWER
        )
        creator_client = _make_client(creator, workspace)
        written = []
        locked = threading.Event()
        release = _Release()

        def create_workspace():
            return creator_client.post(
                "/accounts/workspaces/",
                {
                    "name": f"WS Created {suffix}",
                    "emails": [actor.email, target.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER.value,
                },
                format="json",
            )

        updating = None
        finished_while_paused = False
        still_paused = False
        with _seat_insert_pauses_after(actor, written, locked, release):
            creating, create_outcome = _run_in_thread(create_workspace)
            try:
                assert locked.wait(THREAD_TIMEOUT_S), create_outcome
                updating, update_outcome = _run_in_thread(
                    _set_workspace_member(organization, actor, target, workspace)
                )
                updating.join(THREAD_TIMEOUT_S)
                finished_while_paused = not updating.is_alive()
                # Only the test releases the request, so it was paused all along.
                still_paused = creating.is_alive() and not release.timed_out
            finally:
                release.set()
                creating.join(THREAD_TIMEOUT_S)
                if updating is not None:
                    updating.join(THREAD_TIMEOUT_S)

        assert still_paused, "the request went on before the test released it"
        assert finished_while_paused, update_outcome
        assert not creating.is_alive(), "the request did not finish"
        assert not updating.is_alive(), "the role update did not finish"
        # Neither side failed, with a deadlock or anything else. The view
        # turns any error into a 400, so its status shows one on its side.
        assert "error" not in create_outcome, create_outcome.get("error")
        assert "error" not in update_outcome, update_outcome.get("error")
        response = create_outcome["value"]
        assert response.status_code == status.HTTP_201_CREATED, response.data
        result = response.data["result"]
        assert result["added_users"] == [actor.email, target.email], result
        created = Workspace._base_manager.get(pk=result["workspace"]["id"])
        # The request paused just after it inserted the actor's row in the
        # new workspace.
        assert written == [created.id], written
        changes = update_outcome["value"]
        assert changes["ws_level"] == {
            "old": Level.WORKSPACE_VIEWER,
            "new": Level.WORKSPACE_MEMBER,
        }
        target_seat.refresh_from_db()
        assert (target_seat.is_active, target_seat.deleted) == (True, False)
        assert target_seat.level == Level.WORKSPACE_MEMBER
        actor_seat.refresh_from_db()
        assert actor_seat.level == Level.WORKSPACE_ADMIN
        _assert_seat_added(actor, created, organization)
        _assert_seat_added(target, created, organization)


@pytest.mark.integration
@pytest.mark.api
class TestUpdateUserRoleToolRank:
    """The assistant's role tool goes through ``update_member_role``, so the
    rank rule applies to it with the actor's level read from the actor's
    membership row: an Owner through the legacy role only, with no row,
    is refused."""

    def test_legacy_owner_with_no_row_cannot_set_a_workspace_level(
        self, organization, workspace
    ):
        from ai_tools.base import ToolContext
        from ai_tools.tools.users.update_user_role import UpdateUserRoleTool

        legacy_owner = User.objects.create_user(
            email="rank-legacy-owner@futureagi.com",
            password="pass123",
            name="Legacy Owner",
            organization=organization,
            organization_role="Owner",
        )
        # A Workspace Admin seat in ``workspace``, so the workspace scope
        # check made before the transaction passes and the rank check is
        # what refuses.
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=legacy_owner,
            role=Level.to_ws_string(Level.WORKSPACE_ADMIN),
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )
        target = _make_user(
            organization, "rank-tool-target@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_VIEWER)
        assert not _org_rows(legacy_owner, organization).exists()
        context = ToolContext(
            user=legacy_owner, organization=organization, workspace=workspace
        )

        result = UpdateUserRoleTool().run(
            {
                "user_id": str(target.id),
                "new_role": "workspace_member",
                "level": "workspace",
                "workspace_id": str(workspace.id),
            },
            context,
        )

        assert result.is_error, result.content
        assert result.error_code == "PERMISSION_DENIED", result.content
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in result.content
        assert _ws_rows(target, workspace).get().level == Level.WORKSPACE_VIEWER


# ===================================================================
# A deadlock the role update loses comes back as a retryable refusal
# ===================================================================


def _operational_error_from(cause):
    """A Django ``OperationalError`` raised from the driver error ``cause``,
    as Django raises one."""
    error = OperationalError(str(cause))
    error.__cause__ = cause
    return error


class _Psycopg2Deadlock(Exception):
    """A driver error that carries the deadlock SQLSTATE only as psycopg2's
    ``pgcode``."""

    pgcode = "40P01"


def _seat_writes_then_raise(error):
    """Patch the step of ``update_member_role`` that writes the target's
    workspace rows so that it writes them, after the target's org membership
    row was written, and then raises ``error``: a statement late in the
    transaction failing after earlier writes. The patch records its
    calls."""
    real = member_role_service._apply_workspace_access

    def _write_then_raise(**kwargs):
        real(**kwargs)
        raise error

    return patch(
        "accounts.services.member_role_service._apply_workspace_access",
        side_effect=_write_then_raise,
    )


def _invite_rewrite_saves_then_raise(error, saves):
    """Patch ``OrganizationInvite.save`` so that the role update's rewrite of
    the pending invite, its last write, after the account's legacy role was
    updated, saves the invite and then raises ``error``. Each save is
    appended to ``saves``."""
    real = OrganizationInvite.save

    def save_then_raise(self, *args, **kwargs):
        real(self, *args, **kwargs)
        saves.append(self.pk)
        raise error

    return patch.object(OrganizationInvite, "save", save_then_raise)


def _ws_level_writes_then_raise(error):
    """Patch the step of ``update_member_role`` that writes the single
    workspace level (``ws_level`` + ``workspace_id``) so that it writes the
    target's row and then raises ``error``. The patch records its calls."""
    real = member_role_service._apply_ws_level_change

    def _write_then_raise(**kwargs):
        real(**kwargs)
        raise error

    return patch(
        "accounts.services.member_role_service._apply_ws_level_change",
        side_effect=_write_then_raise,
    )


def _member_state(target, organization, invite):
    """Everything an org level change of ``target`` writes: the org
    membership row, every workspace row, the account's legacy role and the
    pending invite."""
    org_row = (
        _org_rows(target, organization)
        .values_list("level", "role", "is_active", "deleted")
        .get()
    )
    seats = WorkspaceMembership._base_manager.filter(user=target).values_list(
        "workspace_id", "level", "role", "is_active", "deleted"
    )
    account_role = (
        User.objects.filter(pk=target.pk)
        .values_list("organization_role", flat=True)
        .get()
    )
    invite_row = (
        OrganizationInvite.objects.filter(pk=invite.pk)
        .values_list("status", "level", "workspace_access")
        .get()
    )
    return org_row, sorted(seats), account_role, invite_row


def _assert_wrote_before_the_error(queries, models=None):
    """The update wrote rows of each of ``models`` (by default the target's
    org membership row and workspace rows) under its locks before the
    patched step raised."""
    sql = [query["sql"] for query in queries.captured_queries]
    account_locks = _own_row_locks(queries, User, "FOR NO KEY UPDATE")
    assert account_locks, sql
    after_the_locks = set(_writes_after(queries, account_locks[0]))
    for model in models or (OrganizationMembership, WorkspaceMembership):
        assert after_the_locks & set(_row_writes(queries, model)), (model, sql)


@pytest.mark.integration
@pytest.mark.api
class TestMemberRoleDeadlockRetry:
    """A deadlock the role update loses (SQLSTATE 40P01) rolls its whole
    transaction back and comes back as a retryable refusal: 409 with
    ``ROLE_UPDATE_CONFLICT_RETRY`` and Retry-After on the REST route. Any
    other database error is raised unchanged, and so is a deadlock inside a
    caller's transaction. The error is forced by a patch after the update
    has written rows. The tests run outside a test transaction, so the
    update's atomic block is the outermost one, as in a request."""

    def _target_with_an_invite(self, user, organization, workspace):
        """A Member with Workspace Member rows in ``workspace`` and a second
        workspace, and a pending invite at Member."""
        suffix = uuid.uuid4().hex[:8]
        second = _another_workspace(organization, user, f"WS Deadlock {suffix}")
        target = _make_user(
            organization, f"dl-target-{suffix}@futureagi.com", "Member", Level.MEMBER
        )
        _add_ws_membership(target, workspace, organization, Level.WORKSPACE_MEMBER)
        _add_ws_membership(target, second, organization, Level.WORKSPACE_MEMBER)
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
        return target, invite

    def _demote(self, organization, actor, target, workspace):
        """The owner sets ``target`` to Viewer with Workspace Viewer access
        to ``workspace`` only, through the service."""
        set_workspace_context(organization=organization)
        return member_role_service.update_member_role(
            organization=organization,
            actor=actor,
            target_user_id=target.id,
            org_level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
            ],
            workspace_access_provided=True,
        )

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "cause",
        [
            psycopg_errors.DeadlockDetected("deadlock detected"),
            _Psycopg2Deadlock("deadlock detected"),
        ],
        ids=["psycopg", "pgcode"],
    )
    def test_deadlock_is_a_409_with_retry_after_and_writes_nothing(
        self, auth_client, user, organization, workspace, cause
    ):
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)

        with (
            _seat_writes_then_raise(_operational_error_from(cause)) as patched,
            CaptureQueriesContext(connection) as queries,
        ):
            resp = auth_client.post(
                ORG_ROLE_URL,
                {
                    "user_id": str(target.id),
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

        assert patched.called
        _assert_wrote_before_the_error(queries)
        assert resp.status_code == status.HTTP_409_CONFLICT, resp.json()
        body = resp.json()
        assert body["code"] == member_role_service.ROLE_UPDATE_CONFLICT_RETRY, body
        assert body["message"] == get_error_message("ROLE_UPDATE_CONFLICT_RETRY")
        assert resp["Retry-After"] == str(member_role_service.ROLE_UPDATE_RETRY_AFTER_S)
        # The whole transaction rolled back: nothing it wrote is kept.
        assert _member_state(target, organization, invite) == before
        # The same request, sent again, goes through.
        resp = auth_client.post(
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
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert _org_rows(target, organization).get().level == Level.VIEWER

    @pytest.mark.django_db(transaction=True)
    def test_deadlock_from_the_service_is_a_retryable_refusal(
        self, user, organization, workspace
    ):
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)
        cause = psycopg_errors.DeadlockDetected("deadlock detected")

        with _seat_writes_then_raise(_operational_error_from(cause)) as patched:
            with pytest.raises(member_role_service.MemberRoleUpdateError) as refused:
                self._demote(organization, user, target, workspace)

        assert patched.called
        assert refused.value.code == member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert refused.value.status_code == status.HTTP_409_CONFLICT
        assert refused.value.retryable is True
        assert refused.value.__cause__.__cause__ is cause
        assert _member_state(target, organization, invite) == before

    @pytest.mark.django_db(transaction=True)
    def test_other_database_error_is_raised_unchanged(
        self, user, organization, workspace
    ):
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)
        error = _operational_error_from(
            psycopg_errors.QueryCanceled("canceling statement due to timeout")
        )

        with _seat_writes_then_raise(error) as patched:
            with pytest.raises(OperationalError) as raised:
                self._demote(organization, user, target, workspace)

        assert patched.called
        assert raised.value is error
        assert _member_state(target, organization, invite) == before

    @pytest.mark.django_db(transaction=True)
    def test_other_database_error_on_the_route_is_not_a_retryable_409(
        self, auth_client, user, organization, workspace
    ):
        # The route lets it through to the API's database error handling
        # (a 503), not the role update's retryable refusal.
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)
        error = _operational_error_from(
            psycopg_errors.QueryCanceled("canceling statement due to timeout")
        )

        with _seat_writes_then_raise(error) as patched:
            resp = auth_client.post(
                ORG_ROLE_URL,
                {
                    "user_id": str(target.id),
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

        assert patched.called
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.json()
        assert resp.json()["code"] != member_role_service.ROLE_UPDATE_CONFLICT_RETRY
        assert "Retry-After" not in resp
        assert _member_state(target, organization, invite) == before

    @pytest.mark.django_db(transaction=True)
    def test_deadlock_inside_a_callers_transaction_is_raised_unchanged(
        self, user, organization, workspace
    ):
        # Inside a caller's transaction the update's block is a savepoint,
        # and the caller's transaction boundary handles the error.
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)
        error = _operational_error_from(
            psycopg_errors.DeadlockDetected("deadlock detected")
        )

        with _seat_writes_then_raise(error) as patched:
            with pytest.raises(OperationalError) as raised, transaction.atomic():
                self._demote(organization, user, target, workspace)

        assert patched.called
        assert raised.value is error
        assert _member_state(target, organization, invite) == before

    @pytest.mark.django_db(transaction=True)
    def test_deadlock_after_the_invite_rewrite_writes_nothing(
        self, auth_client, user, organization, workspace
    ):
        # The deadlock is raised after the update's last write, the pending
        # invite's rewrite, which comes after the account's legacy role: the
        # invite and the account's role were both written, and neither is
        # kept.
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)
        error = _operational_error_from(
            psycopg_errors.DeadlockDetected("deadlock detected")
        )
        saves = []

        with (
            _invite_rewrite_saves_then_raise(error, saves),
            CaptureQueriesContext(connection) as queries,
        ):
            resp = auth_client.post(
                ORG_ROLE_URL,
                {
                    "user_id": str(target.id),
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

        assert saves == [invite.pk], saves
        _assert_wrote_before_the_error(
            queries,
            (OrganizationMembership, WorkspaceMembership, User, OrganizationInvite),
        )
        assert resp.status_code == status.HTTP_409_CONFLICT, resp.json()
        body = resp.json()
        assert body["code"] == member_role_service.ROLE_UPDATE_CONFLICT_RETRY, body
        assert resp["Retry-After"] == str(member_role_service.ROLE_UPDATE_RETRY_AFTER_S)
        # The invite and the account's legacy role are as they were.
        assert _member_state(target, organization, invite) == before

    @pytest.mark.django_db(transaction=True)
    def test_deadlock_on_a_single_workspace_edit_writes_nothing(
        self, auth_client, user, organization, workspace
    ):
        target, invite = self._target_with_an_invite(user, organization, workspace)
        before = _member_state(target, organization, invite)
        error = _operational_error_from(
            psycopg_errors.DeadlockDetected("deadlock detected")
        )

        with (
            _ws_level_writes_then_raise(error) as patched,
            CaptureQueriesContext(connection) as queries,
        ):
            resp = auth_client.post(
                ORG_ROLE_URL,
                {
                    "user_id": str(target.id),
                    "ws_level": Level.WORKSPACE_VIEWER,
                    "workspace_id": str(workspace.id),
                },
                format="json",
            )

        assert patched.called
        _assert_wrote_before_the_error(queries, (WorkspaceMembership,))
        assert resp.status_code == status.HTTP_409_CONFLICT, resp.json()
        body = resp.json()
        assert body["code"] == member_role_service.ROLE_UPDATE_CONFLICT_RETRY, body
        assert resp["Retry-After"] == str(member_role_service.ROLE_UPDATE_RETRY_AFTER_S)
        # The target's row in ``workspace`` is still Workspace Member.
        assert _member_state(target, organization, invite) == before
        seat = _ws_rows(target, workspace).get()
        assert (seat.level, seat.is_active) == (Level.WORKSPACE_MEMBER, True)
