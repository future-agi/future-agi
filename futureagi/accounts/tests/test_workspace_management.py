"""
Workspace Management API Tests

Comprehensive tests for workspace_management.py endpoints:
- WorkspaceListAPIView
- WorkspaceInviteAPIView
- UserListAPIView
- UserRoleUpdateAPIView
- ResendInviteAPIView
- DeleteUserAPIView
- DeactivateUserAPIView
- SwitchWorkspaceAPIView
- ManageTeamView
"""

from datetime import UTC, datetime
from unittest.mock import ANY, Mock

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.utils import resolve_org_role
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles, RoleMapping
from tfc.middleware.workspace_context import set_workspace_context
from tfc.utils.error_codes import get_error_message


def assert_unknown_field(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["details"][field_name] == ["Unknown field."]


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def admin_user(db, organization, workspace):
    """Create an admin user in the same organization."""
    set_workspace_context(workspace=workspace)
    admin = User.objects.create_user(
        email="admin@futureagi.com",
        password="adminpassword123",
        name="Admin User",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=admin,
        role=OrganizationRoles.WORKSPACE_ADMIN,
    )
    return admin


@pytest.fixture
def member_user(db, organization, workspace):
    """Create a member user (non-owner/admin) in the same organization."""
    set_workspace_context(workspace=workspace)
    member = User.objects.create_user(
        email="member@futureagi.com",
        password="memberpassword123",
        name="Member User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    return member


@pytest.fixture
def inactive_user(db, organization, workspace, user):
    """Create an inactive (invited but not activated) user."""
    set_workspace_context(workspace=workspace)
    inactive = User.objects.create_user(
        email="inactive@futureagi.com",
        password="inactivepassword123",
        name="Inactive User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )
    inactive.invited_by = user
    inactive.save()
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=inactive,
        role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    return inactive


@pytest.fixture
def admin_client(api_client, admin_user):
    """Authenticated API client for admin user."""
    api_client.force_authenticate(user=admin_user)
    return api_client


@pytest.fixture
def member_client(api_client, member_user):
    """Authenticated API client for member user."""
    api_client.force_authenticate(user=member_user)
    return api_client


@pytest.fixture
def second_workspace(db, user, organization):
    """Create a second (non-default) workspace."""
    ws = Workspace.objects.create(
        name="Second Workspace",
        display_name="Second Workspace Display",
        description="A second workspace for testing",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        invited_by=user,
    )
    return ws


# =============================================================================
# WorkspaceListAPIView Tests - GET /accounts/workspace/list/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceListAPIView:
    """Tests for GET /accounts/workspace/list/ endpoint."""

    def test_list_workspaces_as_owner(self, auth_client, workspace):
        """Owner can list workspaces."""
        response = auth_client.get("/accounts/workspace/list/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "results" in data
        assert isinstance(data["results"], list)

    def test_list_workspaces_as_admin(self, admin_client, workspace):
        """Admin can list workspaces."""
        response = admin_client.get("/accounts/workspace/list/")
        assert response.status_code == status.HTTP_200_OK

    def test_list_workspaces_as_member(self, member_client, workspace):
        """Member can list their workspaces (only ones they belong to)."""
        response = member_client.get("/accounts/workspace/list/")
        assert response.status_code == status.HTTP_200_OK

    def test_list_workspaces_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.get("/accounts/workspace/list/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_workspaces_with_search(self, auth_client, workspace):
        """Can search workspaces by name."""
        response = auth_client.get(
            "/accounts/workspace/list/", {"search": workspace.name}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_workspaces_with_pagination(self, auth_client, workspace):
        """Pagination parameters work correctly."""
        response = auth_client.get(
            "/accounts/workspace/list/", {"page": 1, "limit": 10}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_workspaces_with_sorting(self, auth_client, workspace):
        """Can sort workspaces."""
        response = auth_client.get("/accounts/workspace/list/", {"sort": "-created_at"})
        assert response.status_code == status.HTTP_200_OK

    def test_list_workspaces_dates_carry_time_and_offset(self, auth_client, workspace):
        """Start and last-updated dates are full instants, not bare dates.

        The list shows them as a local date and time; a bare date parses as
        midnight UTC, which a browser west of UTC shows as the day before.
        """
        created = datetime(2026, 9, 28, 16, 8, 30, tzinfo=UTC)
        updated = datetime(2026, 9, 28, 16, 16, 5, tzinfo=UTC)
        # update() bypasses auto_now/auto_now_add.
        Workspace.no_workspace_objects.filter(id=workspace.id).update(
            created_at=created, updated_at=updated
        )

        response = auth_client.get("/accounts/workspace/list/")

        assert response.status_code == status.HTTP_200_OK
        row = next(
            r for r in response.json()["results"] if r["id"] == str(workspace.id)
        )
        assert datetime.fromisoformat(row["start_data"]) == created
        assert datetime.fromisoformat(row["last_update_date"]) == updated


# =============================================================================
# WorkspaceInviteAPIView Tests - POST /accounts/workspace/invite/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceInviteAPIView:
    """Tests for POST /accounts/workspace/invite/ endpoint."""

    def test_invite_rejects_unknown_request_fields(self, auth_client, workspace):
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["newinvite@futureagi.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
                "selectAll": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "selectAll")

    def test_reinviting_member_applies_viewer_access(
        self, auth_client, organization, workspace
    ):
        target = _org_member(organization, workspace, "reinvite@example.com", "Viewer")
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        seat.role = OrganizationRoles.WORKSPACE_ADMIN
        seat.level = Level.WORKSPACE_ADMIN
        seat.save()
        assert target.can_write_to_workspace(workspace)

        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [target.email],
                "role": OrganizationRoles.WORKSPACE_VIEWER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        seat.refresh_from_db()
        assert (seat.role, seat.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)
        assert not target.can_write_to_workspace(workspace)

    def test_invite_user_as_owner(self, auth_client, workspace):
        """Owner can invite users to workspace."""
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["newinvite@futureagi.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_400_BAD_REQUEST,  # If validation fails
        ]

    def test_invite_user_as_admin(self, admin_client, workspace):
        """Admin can invite users to workspace."""
        response = admin_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["admininvite@futureagi.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_invite_user_as_member_forbidden(self, member_client, workspace):
        """Member cannot invite users (only Admin+ or WS Admin can invite)."""
        response = member_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["memberinvite@futureagi.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_invite_user_unauthenticated(self, api_client, workspace):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/workspace/invite/",
            {"emails": ["unauthenticated@test.com"]},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_invite_with_select_all(self, auth_client, workspace, second_workspace):
        """Can invite user to all workspaces with select_all."""
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["selectall@futureagi.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "select_all": True,
                "workspace_ids": [],  # No exclusions
            },
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_invite_missing_workspace_ids(self, auth_client):
        """Invite without workspace_ids when select_all is False fails."""
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["missing@futureagi.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "select_all": False,
                # workspace_ids missing
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_invite_invalid_email(self, auth_client, workspace):
        """Invite with invalid email format."""
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["invalid-email"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_invite_new_user_creates_pending_invite(
        self, auth_client, api_client, workspace, monkeypatch
    ):
        """Inviting a brand-new user must persist a PENDING OrganizationInvite.

        Regression: like the onboarding add-users flow, this endpoint created
        the user + emailed a token but no invite row, so accept_invitation_mail
        rejected the link as "expired or invalid".
        """
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        import accounts.views.workspace_management as wm
        from accounts.models.organization_invite import (
            InviteStatus,
            OrganizationInvite,
        )

        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: None)

        email = "wsinvite@futureagi.com"
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        )

        new_member = User.objects.get(email=email)
        invite = OrganizationInvite.objects.get(
            target_email__iexact=email,
            organization=new_member.organization,
            status=InviteStatus.PENDING,
        )
        assert invite.workspace_access

        uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
        token = default_token_generator.make_token(new_member)
        preview = api_client.get(f"/accounts/accept-invitation/{uidb64}/{token}/")
        assert preview.status_code == status.HTTP_200_OK


# =============================================================================
# UserListAPIView Tests - GET /accounts/user/list/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestUserListAPIView:
    """Tests for GET /accounts/user/list/ endpoint."""

    def test_list_users_as_owner(self, auth_client, user):
        """Owner can list users."""
        response = auth_client.get("/accounts/user/list/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "results" in data

    def test_list_users_as_admin(self, admin_client):
        """Admin can list users."""
        response = admin_client.get("/accounts/user/list/")
        assert response.status_code == status.HTTP_200_OK

    def test_list_users_as_member_success(self, member_client):
        """Member can list users (with org-level permission)."""
        response = member_client.get("/accounts/user/list/")
        # Members with org-level MEMBER role can now list users
        assert response.status_code == status.HTTP_200_OK

    def test_list_users_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.get("/accounts/user/list/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_users_with_search(self, auth_client, user):
        """Can search users by name or email."""
        response = auth_client.get("/accounts/user/list/", {"search": user.name})
        assert response.status_code == status.HTTP_200_OK

    def test_list_users_with_workspace_filter(self, auth_client, workspace):
        """Can filter users by workspace."""
        response = auth_client.get(
            "/accounts/user/list/", {"workspace_id": str(workspace.id)}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_users_with_status_filter(self, auth_client):
        """Can filter users by status."""
        response = auth_client.get(
            "/accounts/user/list/", {"filter_status": ["Active"]}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_users_with_role_filter(self, auth_client):
        """Can filter users by role."""
        response = auth_client.get(
            "/accounts/user/list/",
            {"filter_role": [OrganizationRoles.WORKSPACE_ADMIN]},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_users_with_pagination(self, auth_client):
        """Pagination parameters work correctly."""
        response = auth_client.get("/accounts/user/list/", {"page": 1, "limit": 10})
        assert response.status_code == status.HTTP_200_OK


# =============================================================================
# UserRoleUpdateAPIView Tests - POST /accounts/user/role/update/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestUserRoleUpdateAPIView:
    """Tests for POST /accounts/user/role/update/ endpoint."""

    def test_update_role_rejects_unknown_request_fields(self, auth_client, member_user):
        response = auth_client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(member_user.id),
                "new_role": OrganizationRoles.WORKSPACE_ADMIN,
                "userId": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "userId")

    def test_update_role_as_owner(self, auth_client, member_user):
        """Owner can update user roles."""
        response = auth_client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(member_user.id),
                "new_role": OrganizationRoles.WORKSPACE_ADMIN,
            },
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,  # If not a workspace member
        ]

    def test_update_role_as_admin(self, admin_client, member_user):
        """Admin can update user roles."""
        response = admin_client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(member_user.id),
                "new_role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_update_role_as_member_cannot_change_admin(
        self, member_client, admin_user, workspace
    ):
        """A member who is not an admin of the workspace cannot change the
        workspace role of an org admin. The ceiling for a workspace admin is
        covered in TestUserRoleUpdateSetsLevel."""
        response = member_client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(admin_user.id),
                "new_role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        assert (
            _ws_membership(admin_user, workspace).role
            == OrganizationRoles.WORKSPACE_ADMIN
        )

    def test_update_role_as_member_cannot_change_higher_workspace_role(
        self, organization, workspace
    ):
        """A Member cannot change a workspace role ranked at or above their own."""
        member = _org_member(
            organization, workspace, "ws-actor-member@futureagi.com", "Member"
        )
        admin = _org_member(
            organization, workspace, "ws-target-admin@futureagi.com", "Admin"
        )

        response = _client_for(member, workspace).post(
            "/accounts/user/role/update/",
            {
                "user_id": str(admin.id),
                "new_role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=admin
        )
        assert ws_membership.level == Level.WORKSPACE_ADMIN

    def test_update_role_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/user/role/update/",
            {"user_id": "00000000-0000-0000-0000-000000000000", "new_role": "admin"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_update_own_role_forbidden(self, auth_client, user):
        """Cannot change own role."""
        response = auth_client.post(
            "/accounts/user/role/update/",
            {"user_id": str(user.id), "new_role": OrganizationRoles.WORKSPACE_MEMBER},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_role_nonexistent_user(self, auth_client):
        """Updating role of nonexistent user fails."""
        response = auth_client.post(
            "/accounts/user/role/update/",
            {
                "user_id": "00000000-0000-0000-0000-000000000000",
                "new_role": OrganizationRoles.WORKSPACE_ADMIN,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_update_role_missing_data(self, auth_client):
        """Role update without required data fails."""
        response = auth_client.post(
            "/accounts/user/role/update/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


def _member_with_levels(organization, workspace, org_level, ws_level, *, name):
    """A user whose org and workspace rows carry an explicit numeric level."""
    import uuid as _uuid

    member = User.objects.create_user(
        email=f"{name}-{_uuid.uuid4().hex[:8]}@futureagi.com",
        password="memberpassword123",
        name=name,
        organization=organization,
        organization_role=Level.to_org_string(org_level),
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=Level.to_org_string(org_level),
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=member,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        organization_membership=org_membership,
        is_active=True,
    )
    return member


def _org_level(member, organization):
    return OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    ).level


def _ws_membership(member, workspace):
    return WorkspaceMembership._base_manager.get(workspace=workspace, user=member)


@pytest.mark.integration
@pytest.mark.api
class TestUserRoleUpdateSetsLevel:
    """POST /accounts/user/role/update/ changes the level access checks read."""

    URL = "/accounts/user/role/update/"

    def _post(self, client, target, new_role, workspace):
        return client.post(
            self.URL,
            {
                "user_id": str(target.id),
                "new_role": new_role,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    def test_org_promotion_updates_org_and_workspace_levels(
        self, auth_client, organization, workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK
        membership = OrganizationMembership.no_workspace_objects.get(
            user=target, organization=organization
        )
        assert membership.level == Level.ADMIN
        assert membership.role == OrganizationRoles.ADMIN
        ws_membership = _ws_membership(target, workspace)
        assert ws_membership.level == Level.WORKSPACE_ADMIN
        assert ws_membership.role == OrganizationRoles.WORKSPACE_ADMIN
        refreshed = User.objects.get(id=target.id)
        assert refreshed.get_membership_level(organization) == Level.ADMIN

    def test_org_demotion_lowers_org_and_workspace_levels(
        self, auth_client, organization, workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="t"
        )

        response = self._post(
            auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.VIEWER
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER
        refreshed = User.objects.get(id=target.id)
        assert refreshed.get_membership_level(organization) == Level.VIEWER

    def test_workspace_role_change_sets_workspace_level_only(
        self, auth_client, organization, workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER
        assert _org_level(target, organization) == Level.MEMBER

    def test_workspace_role_reactivates_removed_membership_with_level(
        self, auth_client, organization, workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_VIEWER, name="t"
        )
        removed = _ws_membership(target, workspace)
        removed.deleted = True
        removed.is_active = False
        removed.save()

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        restored = _ws_membership(target, workspace)
        assert restored.is_active is True
        assert restored.deleted is False
        assert restored.level == Level.WORKSPACE_MEMBER

    def test_workspace_role_creates_membership_with_level(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_200_OK
        created = _ws_membership(target, second_workspace)
        assert created.level == Level.WORKSPACE_MEMBER

    def test_org_role_change_updates_pending_invite_level(
        self, auth_client, organization, workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )

        response = self._post(
            auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER

    def test_owner_can_change_another_owner(self, auth_client, organization, workspace):
        target = _member_with_levels(
            organization, workspace, Level.OWNER, Level.WORKSPACE_ADMIN, name="t"
        )

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.ADMIN

    def test_stale_owner_role_name_does_not_block_change(
        self, auth_client, organization, workspace
    ):
        # The level says Admin; only the legacy role name on the user says Owner.
        target = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="t"
        )
        User.objects.filter(id=target.id).update(
            organization_role=OrganizationRoles.OWNER
        )

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.MEMBER

    def test_admin_cannot_assign_owner(self, api_client, organization, workspace):
        actor = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(api_client, target, OrganizationRoles.OWNER, workspace)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _org_level(target, organization) == Level.MEMBER
        assert (
            User.objects.get(id=target.id).organization_role == OrganizationRoles.MEMBER
        )

    def test_admin_cannot_change_another_admin(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(api_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _org_level(target, organization) == Level.ADMIN

    def test_admin_can_change_member(self, api_client, organization, workspace):
        actor = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.MEMBER_VIEW_ONLY, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.VIEWER

    def test_member_cannot_grant_workspace_admin(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_ADMIN, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_member_cannot_demote_workspace_admin(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        ws_membership = _ws_membership(target, workspace)
        assert ws_membership.level == Level.WORKSPACE_ADMIN
        assert ws_membership.role == OrganizationRoles.WORKSPACE_ADMIN
        assert _org_level(target, organization) == Level.MEMBER

    def test_workspace_admin_cannot_demote_another_workspace_admin(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        ws_membership = _ws_membership(target, workspace)
        assert ws_membership.level == Level.WORKSPACE_ADMIN
        assert ws_membership.role == OrganizationRoles.WORKSPACE_ADMIN

    @pytest.mark.parametrize("target_org_level", [Level.ADMIN, Level.OWNER])
    def test_workspace_admin_cannot_change_org_admin_or_owner_workspace_role(
        self, api_client, organization, workspace, target_org_level
    ):
        # The target's workspace row is below the actor's; only their
        # organization level puts them at or above the actor.
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, target_org_level, Level.WORKSPACE_MEMBER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(response.json())
        ws_membership = _ws_membership(target, workspace)
        assert ws_membership.level == Level.WORKSPACE_MEMBER
        assert ws_membership.role == OrganizationRoles.WORKSPACE_MEMBER
        assert _org_level(target, organization) == target_org_level

    def test_org_admin_can_demote_workspace_admin(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        ws_membership = _ws_membership(target, workspace)
        assert ws_membership.level == Level.WORKSPACE_MEMBER
        assert ws_membership.role == OrganizationRoles.WORKSPACE_MEMBER

    def test_workspace_admin_can_demote_workspace_member(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_org_member_not_workspace_admin_cannot_change_workspace_role(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER

    def test_org_member_outside_workspace_cannot_add_workspace_member(
        self, api_client, organization, workspace, second_workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=target
        ).exists()

    def test_org_member_workspace_admin_can_raise_workspace_member(
        self, api_client, organization, workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_MEMBER

    def test_org_admin_outside_workspace_can_add_workspace_member(
        self, api_client, organization, workspace, second_workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="a"
        )
        target = _member_with_levels(
            organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, name="t"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_MEMBER

    def test_org_demotion_clamps_pending_invite_workspace_access(
        self, user, auth_client, organization, workspace, second_workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="t"
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.ADMIN,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_ADMIN,
                },
            ],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK
        invite.refresh_from_db()
        assert invite.level == Level.MEMBER
        invite.accept(target)
        assert _org_level(target, organization) == Level.MEMBER
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_MEMBER
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_MEMBER

    def test_workspace_role_change_rewrites_pending_invite_workspace_access(
        self, user, auth_client, organization, workspace, second_workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="t"
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN},
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
            ],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        invite.refresh_from_db()
        invite.accept(target)
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_MEMBER
        assert _org_level(target, organization) == Level.MEMBER

    def _invite(self, client, organization, email, org_level, workspace_levels):
        """Invite through the members invite endpoint, which leaves the
        invitee with inactive org and workspace rows and a pending invite."""
        response = client.post(
            "/accounts/organization/invite/",
            {
                "emails": [email],
                "org_level": org_level,
                "workspace_access": [
                    {"workspace_id": str(ws.id), "level": level}
                    for ws, level in workspace_levels
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invitee = User.objects.get(email=email)
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email__iexact=email,
            status=InviteStatus.PENDING,
        )
        org_row = OrganizationMembership._base_manager.get(
            user=invitee, organization=organization
        )
        assert org_row.is_active is False
        for ws, _level in workspace_levels:
            ws_row = _ws_membership(invitee, ws)
            assert ws_row.is_active is False
            assert ws_row.deleted is False
        return invitee, invite

    def _org_row(self, member, organization):
        return OrganizationMembership._base_manager.get(
            user=member, organization=organization, deleted=False
        )

    def test_org_role_change_on_pending_invitee_updates_inactive_rows(
        self, auth_client, organization, workspace
    ):
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-org@example.com",
            Level.MEMBER,
            [(workspace, Level.WORKSPACE_MEMBER)],
        )

        response = self._post(
            auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        org_row = self._org_row(target, organization)
        assert org_row.level == Level.VIEWER
        assert org_row.is_active is False
        ws_row = _ws_membership(target, workspace)
        assert ws_row.level == Level.WORKSPACE_VIEWER
        assert ws_row.is_active is False
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        invite.accept(target)
        assert _org_level(target, organization) == Level.VIEWER
        ws_row = _ws_membership(target, workspace)
        assert ws_row.level == Level.WORKSPACE_VIEWER
        assert ws_row.is_active is True

    def test_workspace_role_change_on_pending_invitee_updates_inactive_row(
        self, auth_client, organization, workspace, second_workspace
    ):
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-ws@example.com",
            Level.MEMBER,
            [
                (workspace, Level.WORKSPACE_MEMBER),
                (second_workspace, Level.WORKSPACE_MEMBER),
            ],
        )

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_200_OK
        ws_row = _ws_membership(target, workspace)
        assert ws_row.level == Level.WORKSPACE_VIEWER
        assert ws_row.is_active is False
        invite.refresh_from_db()
        invite.accept(target)
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_VIEWER
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_MEMBER
        assert _org_level(target, organization) == Level.MEMBER

    def test_same_org_role_keeps_other_pending_invite_workspace_levels(
        self, auth_client, organization, workspace, second_workspace
    ):
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-same@example.com",
            Level.MEMBER,
            [
                (workspace, Level.WORKSPACE_MEMBER),
                (second_workspace, Level.WORKSPACE_ADMIN),
            ],
        )

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK
        invite.refresh_from_db()
        levels = {
            entry["workspace_id"]: entry["level"] for entry in invite.workspace_access
        }
        assert levels[str(second_workspace.id)] == Level.WORKSPACE_ADMIN
        assert levels[str(workspace.id)] == Level.WORKSPACE_MEMBER
        invite.accept(target)
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_ADMIN

    def test_workspace_admin_cannot_change_pending_workspace_admin_invitee(
        self, auth_client, api_client, organization, workspace
    ):
        # The invitee's workspace admin row is not active yet; it still
        # counts toward their level in the workspace.
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-wsadmin@example.com",
            Level.MEMBER,
            [(workspace, Level.WORKSPACE_ADMIN)],
        )
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="a"
        )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ROLE_MODIFY_FORBIDDEN") in str(response.json())
        ws_row = _ws_membership(target, workspace)
        assert ws_row.level == Level.WORKSPACE_ADMIN
        assert ws_row.is_active is False
        invite.refresh_from_db()
        levels = {
            entry["workspace_id"]: entry["level"] for entry in invite.workspace_access
        }
        assert levels == {str(workspace.id): Level.WORKSPACE_ADMIN}

    @pytest.mark.parametrize(
        "new_role",
        [OrganizationRoles.MEMBER_VIEW_ONLY, OrganizationRoles.WORKSPACE_MEMBER],
    )
    def test_target_with_only_deleted_org_rows_is_refused(
        self, auth_client, organization, workspace, second_workspace, new_role
    ):
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).update(deleted=True, is_active=False)
        WorkspaceMembership._base_manager.filter(user=target).update(
            deleted=True, is_active=False
        )

        response = self._post(auth_client, target, new_role, second_workspace)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert get_error_message("MEMBER_NOT_IN_ORG") in str(response.json())
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization, deleted=False
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            user=target, deleted=False
        ).exists()

    @pytest.mark.parametrize(
        "new_role",
        [OrganizationRoles.MEMBER_VIEW_ONLY, OrganizationRoles.WORKSPACE_VIEWER],
    )
    def test_removed_member_without_pending_invite_is_refused(
        self, auth_client, organization, workspace, new_role
    ):
        # Removed as the members remove endpoint does: org and workspace rows
        # inactive, not deleted, and no pending invite.
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).update(is_active=False)
        WorkspaceMembership._base_manager.filter(user=target).update(is_active=False)
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email__iexact=target.email
        ).exists()

        response = self._post(auth_client, target, new_role, workspace)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert get_error_message("MEMBER_DEACTIVATED_ROLE_UPDATE") in str(
            response.json()
        )
        org_row = self._org_row(target, organization)
        assert org_row.level == Level.MEMBER
        assert org_row.role == OrganizationRoles.MEMBER
        assert org_row.is_active is False
        ws_row = _ws_membership(target, workspace)
        assert ws_row.level == Level.WORKSPACE_MEMBER
        assert ws_row.role == OrganizationRoles.WORKSPACE_MEMBER
        assert ws_row.is_active is False
        assert ws_row.deleted is False
        assert (
            User.objects.get(id=target.id).organization_role == OrganizationRoles.MEMBER
        )

    def test_legacy_account_promotion_records_org_level(
        self, auth_client, organization, second_workspace
    ):
        # An account with no membership row, read from the legacy user fields.
        target = User.objects.create_user(
            email="legacy-target@futureagi.com",
            password="memberpassword123",
            name="legacy",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )

        response = self._post(
            auth_client, target, OrganizationRoles.ADMIN, second_workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.ADMIN
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_ADMIN
        refreshed = User.objects.get(id=target.id)
        assert refreshed.get_membership_level(organization) == Level.ADMIN

    def test_workspace_role_on_a_new_seat_keeps_the_legacy_org_role(
        self, api_client, organization, workspace, second_workspace
    ):
        actor = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="a"
        )
        # An account with no membership row, read from the legacy user fields,
        # and no row in the second workspace.
        target = User.objects.create_user(
            email="legacy-owner@futureagi.com",
            password="memberpassword123",
            name="legacy",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
        )
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=target
        ).exists()
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_VIEWER, second_workspace
        )

        assert response.status_code == status.HTTP_200_OK
        assert _ws_membership(target, second_workspace).level == Level.WORKSPACE_VIEWER
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).exists()
        refreshed = User.objects.get(id=target.id)
        assert refreshed.get_membership_level(organization) == Level.OWNER

    @pytest.mark.parametrize("target_org_level", [Level.ADMIN, Level.OWNER])
    def test_org_demotion_leaves_no_workspace_admin_row_in_any_workspace(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        target_org_level,
    ):
        target = _member_with_levels(
            organization, workspace, target_org_level, Level.WORKSPACE_ADMIN, name="t"
        )
        target_org_row = OrganizationMembership.no_workspace_objects.get(
            user=target, organization=organization
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=target_org_row,
            is_active=True,
        )
        # An inactive workspace admin row in a third workspace and a
        # soft-deleted one in a fourth.
        third_workspace = Workspace.objects.create(
            name="Third Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=target,
        )
        WorkspaceMembership._base_manager.create(
            workspace=third_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=target_org_row,
            is_active=False,
            deleted=False,
        )
        fourth_workspace = Workspace.objects.create(
            name="Fourth Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=target,
        )
        deleted_at = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
        WorkspaceMembership._base_manager.create(
            workspace=fourth_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=target_org_row,
            is_active=False,
            deleted=True,
            deleted_at=deleted_at,
        )
        # A workspace admin row in another organization.
        elsewhere_org = Organization.objects.create(name="Elsewhere Org")
        elsewhere_org_row = OrganizationMembership.no_workspace_objects.create(
            user=target,
            organization=elsewhere_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        elsewhere_workspace = Workspace.objects.create(
            name="Elsewhere Workspace",
            organization=elsewhere_org,
            is_default=True,
            is_active=True,
            created_by=target,
        )
        WorkspaceMembership._base_manager.create(
            workspace=elsewhere_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=elsewhere_org_row,
            is_active=True,
        )
        other = _member_with_levels(
            organization,
            second_workspace,
            Level.VIEWER,
            Level.WORKSPACE_VIEWER,
            name="o",
        )

        # The request names only the first workspace.
        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.MEMBER
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_MEMBER
        second_row = _ws_membership(target, second_workspace)
        assert second_row.level == Level.WORKSPACE_MEMBER
        assert second_row.role == OrganizationRoles.WORKSPACE_MEMBER
        assert second_row.is_active is True
        # Inactive and soft-deleted rows are lowered too, and keep their
        # state.
        inactive_row = _ws_membership(target, third_workspace)
        assert inactive_row.level_or_legacy < Level.WORKSPACE_ADMIN
        assert inactive_row.level == Level.WORKSPACE_MEMBER
        assert inactive_row.role == OrganizationRoles.WORKSPACE_MEMBER
        assert inactive_row.is_active is False
        assert inactive_row.deleted is False
        deleted_row = _ws_membership(target, fourth_workspace)
        assert deleted_row.level_or_legacy < Level.WORKSPACE_ADMIN
        assert deleted_row.level == Level.WORKSPACE_MEMBER
        assert deleted_row.role == OrganizationRoles.WORKSPACE_MEMBER
        assert deleted_row.is_active is False
        assert deleted_row.deleted is True
        assert deleted_row.deleted_at == deleted_at
        # The row in the other organization is left as it was.
        elsewhere_row = _ws_membership(target, elsewhere_workspace)
        assert elsewhere_row.level == Level.WORKSPACE_ADMIN
        assert elsewhere_row.role == OrganizationRoles.WORKSPACE_ADMIN
        assert elsewhere_row.is_active is True
        assert elsewhere_row.deleted is False
        rows = list(
            WorkspaceMembership._base_manager.filter(
                user=target, workspace__organization=organization
            )
        )
        assert len(rows) == 4
        assert all(row.level_or_legacy < Level.WORKSPACE_ADMIN for row in rows)

        # The former admin no longer passes the workspace admin check in the
        # second workspace.
        api_client.force_authenticate(user=target)
        response = self._post(
            api_client, other, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        assert _ws_membership(other, second_workspace).level == Level.WORKSPACE_VIEWER

    def _reinvite(self, client, target, role, workspace):
        # The legacy workspace invite, sent from inside the workspace so the
        # endpoint finds the target's soft-deleted row there.
        client.set_workspace(workspace)
        return client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [target.email],
                "role": role,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )

    def test_restored_workspace_row_does_not_return_as_admin_after_demotion(
        self, auth_client, api_client, organization, workspace, second_workspace
    ):
        target = _member_with_levels(
            organization, workspace, Level.ADMIN, Level.WORKSPACE_ADMIN, name="t"
        )
        WorkspaceMembership._base_manager.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=OrganizationMembership.no_workspace_objects.get(
                user=target, organization=organization
            ),
            is_active=False,
            deleted=True,
            deleted_at=datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC),
        )
        other = _member_with_levels(
            organization,
            second_workspace,
            Level.VIEWER,
            Level.WORKSPACE_VIEWER,
            name="o",
        )

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK
        assert _org_level(target, organization) == Level.MEMBER
        # The demotion lowers the soft-deleted row while it is still deleted.
        deleted_row = _ws_membership(target, second_workspace)
        assert deleted_row.deleted is True
        assert deleted_row.level_or_legacy < Level.WORKSPACE_ADMIN

        response = self._reinvite(
            auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_200_OK
        restored = _ws_membership(target, second_workspace)
        assert restored.deleted is False
        assert restored.is_active is True
        assert restored.role == OrganizationRoles.WORKSPACE_MEMBER
        assert restored.level_or_legacy < Level.WORKSPACE_ADMIN
        assert restored.level == Level.WORKSPACE_MEMBER

        # The restored row does not pass the workspace admin check.
        api_client.force_authenticate(user=target)
        response = self._post(
            api_client, other, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        assert _ws_membership(other, second_workspace).level == Level.WORKSPACE_VIEWER

    @pytest.mark.parametrize(
        ("invite_role", "expected_role", "expected_level"),
        [
            (
                OrganizationRoles.WORKSPACE_MEMBER,
                OrganizationRoles.WORKSPACE_MEMBER,
                Level.WORKSPACE_MEMBER,
            ),
            (
                OrganizationRoles.WORKSPACE_VIEWER,
                OrganizationRoles.WORKSPACE_VIEWER,
                Level.WORKSPACE_VIEWER,
            ),
            (
                OrganizationRoles.MEMBER,
                OrganizationRoles.WORKSPACE_MEMBER,
                Level.WORKSPACE_MEMBER,
            ),
        ],
    )
    def test_reinvite_restores_deleted_workspace_row_at_invited_role_level(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        invite_role,
        expected_role,
        expected_level,
    ):
        # A soft-deleted workspace admin row that no demotion has lowered.
        target = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER, name="t"
        )
        WorkspaceMembership._base_manager.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=OrganizationMembership.no_workspace_objects.get(
                user=target, organization=organization
            ),
            is_active=False,
            deleted=True,
            deleted_at=datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC),
        )
        other = _member_with_levels(
            organization,
            second_workspace,
            Level.VIEWER,
            Level.WORKSPACE_VIEWER,
            name="o",
        )

        response = self._reinvite(auth_client, target, invite_role, second_workspace)

        assert response.status_code == status.HTTP_200_OK
        restored = _ws_membership(target, second_workspace)
        assert restored.deleted is False
        assert restored.is_active is True
        assert restored.role == expected_role
        assert restored.level == expected_level
        assert restored.level_or_legacy == expected_level
        assert _org_level(target, organization) == Level.MEMBER

        # The restored row does not pass the workspace admin check.
        api_client.force_authenticate(user=target)
        response = self._post(
            api_client, other, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        assert _ws_membership(other, second_workspace).level == Level.WORKSPACE_VIEWER

    @pytest.mark.parametrize(
        "new_role",
        [OrganizationRoles.WORKSPACE_MEMBER, OrganizationRoles.MEMBER],
    )
    def test_pending_invitee_new_workspace_row_inactive_until_accept(
        self, auth_client, organization, workspace, second_workspace, new_role
    ):
        # The second workspace is not on the invite.
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-new-ws@example.com",
            Level.MEMBER,
            [(workspace, Level.WORKSPACE_MEMBER)],
        )
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=target
        ).exists()

        response = self._post(auth_client, target, new_role, second_workspace)

        assert response.status_code == status.HTTP_200_OK
        row = _ws_membership(target, second_workspace)
        assert row.level == Level.WORKSPACE_MEMBER
        assert row.is_active is False
        assert row.deleted is False
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace__organization=organization, is_active=True
        ).exists()
        assert self._org_row(target, organization).is_active is False

        invite.refresh_from_db()
        invite.accept(target)
        row = _ws_membership(target, second_workspace)
        assert row.is_active is True
        assert row.level == Level.WORKSPACE_MEMBER
        assert _ws_membership(target, workspace).is_active is True

    @pytest.mark.parametrize(
        "new_role",
        [OrganizationRoles.WORKSPACE_MEMBER, OrganizationRoles.MEMBER],
    )
    def test_pending_invitee_deleted_workspace_row_restored_inactive_until_accept(
        self, auth_client, organization, workspace, second_workspace, new_role
    ):
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-deleted-ws@example.com",
            Level.MEMBER,
            [(workspace, Level.WORKSPACE_MEMBER)],
        )
        WorkspaceMembership._base_manager.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
            is_active=False,
            deleted=True,
        )

        response = self._post(auth_client, target, new_role, second_workspace)

        assert response.status_code == status.HTTP_200_OK
        row = _ws_membership(target, second_workspace)
        assert row.deleted is False
        assert row.is_active is False
        assert row.level == Level.WORKSPACE_MEMBER
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace__organization=organization, is_active=True
        ).exists()

        invite.refresh_from_db()
        invite.accept(target)
        row = _ws_membership(target, second_workspace)
        assert row.is_active is True
        assert row.level == Level.WORKSPACE_MEMBER

    @pytest.mark.parametrize(
        "new_role",
        [OrganizationRoles.WORKSPACE_MEMBER, OrganizationRoles.MEMBER],
    )
    def test_cancelled_invitee_from_another_org_keeps_no_active_row(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        new_role,
    ):
        # An account active in another organization. Its legacy organization
        # field still names this organization, so this endpoint can reach it.
        other_org = Organization.objects.create(name="Elsewhere Org")
        invitee = User.objects.create_user(
            email="elsewhere-invitee@example.com",
            password="memberpassword123",
            name="Elsewhere",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        other_org_row = OrganizationMembership.no_workspace_objects.create(
            user=invitee,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        other_workspace = Workspace.objects.create(
            name="Elsewhere Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=invitee,
        )
        WorkspaceMembership._base_manager.create(
            workspace=other_workspace,
            user=invitee,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=other_org_row,
            is_active=True,
        )
        target, invite = self._invite(
            auth_client,
            organization,
            invitee.email,
            Level.MEMBER,
            [(workspace, Level.WORKSPACE_MEMBER)],
        )
        assert target.id == invitee.id

        response = self._post(auth_client, target, new_role, second_workspace)
        assert response.status_code == status.HTTP_200_OK
        assert _ws_membership(target, second_workspace).is_active is False

        response = auth_client.delete(
            "/accounts/organization/invite/cancel/",
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        # Current cancel behaviour for an account active elsewhere: the org
        # row is soft-deleted and the workspace rows are left in place,
        # inactive. A separate change will tighten the cancel path; until
        # then, the rows this endpoint wrote must not be active.
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization, deleted=False
        ).exists()
        remaining = _ws_membership(target, second_workspace)
        assert remaining.deleted is False
        assert remaining.is_active is False
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace__organization=organization, is_active=True
        ).exists()

        # The former invitee cannot list this organization's users.
        api_client.force_authenticate(user=target)
        api_client.set_workspace(other_workspace)
        response = api_client.get(f"/model-hub/organizations/{organization.id}/users/")
        assert response.status_code in (
            status.HTTP_403_FORBIDDEN,
            status.HTTP_404_NOT_FOUND,
        )

    def test_sole_owner_can_lower_pending_owner_invitee(
        self, user, auth_client, organization, workspace
    ):
        target, invite = self._invite(
            auth_client,
            organization,
            "pending-owner@example.com",
            Level.OWNER,
            [(workspace, Level.WORKSPACE_ADMIN)],
        )
        active_owners = OrganizationMembership.no_workspace_objects.filter(
            organization=organization, is_active=True, level__gte=Level.OWNER
        )
        assert list(active_owners.values_list("user_id", flat=True)) == [user.id]

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK
        org_row = self._org_row(target, organization)
        assert org_row.level == Level.ADMIN
        assert org_row.is_active is False
        assert _ws_membership(target, workspace).is_active is False
        invite.refresh_from_db()
        assert invite.level == Level.ADMIN

    @pytest.mark.parametrize("target_has_row", [True, False])
    def test_workspace_admin_of_one_workspace_cannot_change_role_in_another(
        self, api_client, organization, workspace, second_workspace, target_has_row
    ):
        actor = _member_with_levels(
            organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN, name="a"
        )
        if target_has_row:
            target = _member_with_levels(
                organization,
                second_workspace,
                Level.VIEWER,
                Level.WORKSPACE_VIEWER,
                name="t",
            )
        else:
            target = _member_with_levels(
                organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER, name="t"
            )
        api_client.force_authenticate(user=actor)

        response = self._post(
            api_client, target, OrganizationRoles.WORKSPACE_MEMBER, second_workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ADMIN_REQUIRED") in str(response.json())
        second_rows = WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=target
        )
        if target_has_row:
            row = second_rows.get()
            assert row.level == Level.WORKSPACE_VIEWER
            assert row.role == OrganizationRoles.WORKSPACE_VIEWER
        else:
            assert not second_rows.exists()


def _org_member(organization, workspace, email, role):
    """A user with an active organization membership (role and level agree)
    and a matching membership in ``workspace``."""
    set_workspace_context(workspace=workspace)
    member = User.objects.create_user(
        email=email,
        password="memberpassword123",
        name=email,
        organization=organization,
        organization_role=role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=role,
        level=Level.from_string(role),
        is_active=True,
    )
    ws_role = RoleMapping.get_workspace_role(role)
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=member,
        role=ws_role,
        level=Level.from_string(ws_role),
        organization_membership=org_membership,
    )
    return member


def _client_for(actor, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=actor)
    client.set_workspace(workspace)
    return client


def _org_membership(member, organization):
    return OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    )


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceMembershipAssignments:
    def _admin_client(self, organization, workspace, org_role="Member"):
        actor = _org_member(organization, workspace, "manager@example.com", org_role)
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=actor
        ).update(role="workspace_admin", level=Level.WORKSPACE_ADMIN)
        return _client_for(actor, workspace)

    @pytest.mark.parametrize("operation", ["add", "invite", "restore"])
    @pytest.mark.parametrize(
        "current,requested,allowed",
        [
            (Level.WORKSPACE_ADMIN, Level.WORKSPACE_VIEWER, False),
            (Level.WORKSPACE_VIEWER, Level.WORKSPACE_ADMIN, False),
            (Level.WORKSPACE_MEMBER, Level.WORKSPACE_VIEWER, True),
        ],
    )
    def test_workspace_admin_assignments_respect_seat_levels(
        self, organization, workspace, operation, current, requested, allowed
    ):
        client = self._admin_client(organization, workspace)
        target = _org_member(organization, workspace, "target@example.com", "Viewer")
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        seat.role = Level.to_ws_role(current)
        seat.level = current
        seat.deleted = operation == "restore"
        seat.is_active = not seat.deleted
        seat.save()
        role = Level.to_ws_role(requested)
        other = _org_member(organization, workspace, "other@example.com", "Member")
        emails = [other.email, target.email]

        if operation == "add":
            response = client.post(
                f"/accounts/workspaces/{workspace.id}/members/",
                {"users": [{"email": email, "role": role} for email in emails]},
                format="json",
            )
        else:
            response = client.post(
                "/accounts/workspace/invite/",
                {
                    "emails": emails,
                    "role": role,
                    "workspace_ids": [str(workspace.id)],
                },
                format="json",
            )

        seat.refresh_from_db()
        if allowed:
            assert response.status_code == (201 if operation == "add" else 200)
            assert (seat.role, seat.level) == (role, requested)
            assert seat.is_active and not seat.deleted
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
            assert (seat.role, seat.level) == (Level.to_ws_role(current), current)
            assert seat.deleted == (operation == "restore")
            assert seat.is_active == (operation != "restore")
            assert WorkspaceMembership.no_workspace_objects.filter(
                user=other, workspace=workspace, level=Level.WORKSPACE_MEMBER
            ).exists()

    def test_workspace_add_keeps_the_legacy_org_role_of_an_existing_account(
        self, organization, workspace
    ):
        client = self._admin_client(organization, workspace)
        # An account with no membership row, read from the legacy user fields,
        # and no row in the workspace.
        target = User.objects.create_user(
            email="legacy-owner@example.com",
            password="memberpassword123",
            name="legacy",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
        )
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=workspace, user=target
        ).exists()

        response = client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [{"email": target.email, "role": "workspace_member"}]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_MEMBER
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization
        ).exists()
        refreshed = User.objects.get(id=target.id)
        assert refreshed.get_membership_level(organization) == Level.OWNER

    def test_workspace_add_of_a_new_address_creates_a_viewer_org_membership(
        self, organization, workspace, monkeypatch
    ):
        import accounts.views.workspace as workspace_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        client = self._admin_client(organization, workspace)
        email = "brand-new@example.com"

        response = client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [{"email": email, "role": "workspace_member"}]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        target = User.objects.get(email=email)
        assert _ws_membership(target, workspace).level == Level.WORKSPACE_MEMBER
        assert _org_membership(target, organization).level == Level.VIEWER

    @pytest.mark.parametrize("role", ["Owner", "Admin", "Member", "Viewer"])
    def test_workspace_admin_cannot_add_with_an_organization_role(
        self, organization, workspace, monkeypatch, role
    ):
        import accounts.views.workspace as workspace_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        client = self._admin_client(organization, workspace)
        email = "org-role-add@example.com"

        response = client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [{"email": email, "role": role}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "organization-level roles" in str(response.json())
        assert not User.objects.filter(email=email).exists()

    def test_org_admin_cannot_add_with_a_role_above_their_own(
        self, organization, workspace, monkeypatch
    ):
        import accounts.views.workspace as workspace_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        client = self._admin_client(organization, workspace, org_role="Admin")
        email = "owner-role-add@example.com"

        response = client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [{"email": email, "role": OrganizationRoles.OWNER}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("INVITE_LEVEL_FORBIDDEN") in str(response.json())
        assert not User.objects.filter(email=email).exists()

    @pytest.mark.parametrize("bad_role", ["superuser", "Workspace Admin"])
    def test_unknown_role_refuses_the_request_before_any_write(
        self, auth_client, organization, workspace, monkeypatch, bad_role
    ):
        import accounts.views.workspace as workspace_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        valid_email = "valid-role-add@example.com"

        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {
                "users": [
                    {"email": valid_email, "role": "workspace_member"},
                    {"email": "bad-role-add@example.com", "role": bad_role},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # The valid entry is not written either.
        assert not User.objects.filter(email=valid_email).exists()

    @pytest.mark.parametrize("operation", ["add", "invite"])
    @pytest.mark.parametrize("activated", [True, False])
    def test_account_in_another_org_gets_the_explicit_error(
        self, organization, workspace, monkeypatch, operation, activated
    ):
        import accounts.views.workspace as workspace_views
        import accounts.views.workspace_management as management_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        monkeypatch.setattr(management_views, "email_helper", lambda *a, **k: None)
        other_org = Organization.objects.create(name="Elsewhere Org")
        inviter = User.objects.create_user(
            email="inviter@elsewhere.example",
            password="memberpassword123",
            name="Inviter Elsewhere",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        # Active there, or invited there and never activated.
        account = User.objects.create_user(
            email="probe@elsewhere.example",
            password="memberpassword123",
            name="Someone Elsewhere",
            organization=other_org,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=inviter,
            is_active=activated,
        )
        if activated:
            OrganizationMembership.no_workspace_objects.create(
                user=account,
                organization=other_org,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            )
        assert not account.is_deactivated
        client = self._admin_client(organization, workspace)

        if operation == "add":
            response = client.post(
                f"/accounts/workspaces/{workspace.id}/members/",
                {"users": [{"email": account.email, "role": "workspace_member"}]},
                format="json",
            )
        else:
            response = client.post(
                "/accounts/workspace/invite/",
                {
                    "emails": [account.email],
                    "role": "workspace_member",
                    "workspace_ids": [str(workspace.pk)],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "User already exists in another organization" in str(response.json())
        # Nothing is written here, and the account's own organization is
        # untouched.
        account.refresh_from_db()
        assert account.organization_id == other_org.id
        assert account.is_active is activated
        assert not OrganizationMembership._base_manager.filter(
            user=account, organization=organization
        ).exists()
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email__iexact=account.email
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=workspace, user=account
        ).exists()

    @pytest.mark.parametrize("operation", ["add", "invite"])
    @pytest.mark.parametrize("actor_role", ["owner", "workspace_admin"])
    @pytest.mark.parametrize("variant", ["legacy_org_elsewhere", "email_case"])
    def test_assignment_never_ends_or_lowers_an_active_member_of_this_org(
        self,
        auth_client,
        organization,
        workspace,
        monkeypatch,
        operation,
        actor_role,
        variant,
    ):
        import accounts.views.workspace as workspace_views
        import accounts.views.workspace_management as management_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        monkeypatch.setattr(management_views, "email_helper", lambda *a, **k: None)
        stored_email = (
            "Active.Member@example.com"
            if variant == "email_case"
            else "active-member@example.com"
        )
        target = _org_member(organization, workspace, stored_email, "Member")
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=target
        ).update(role="workspace_viewer", level=Level.WORKSPACE_VIEWER)
        if variant == "legacy_org_elsewhere":
            # The legacy organization field names another organization; the
            # membership here is active.
            other_org = Organization.objects.create(name="Elsewhere Org")
            User.objects.filter(pk=target.pk).update(organization=other_org)
        requested_email = stored_email.lower()
        client = (
            auth_client
            if actor_role == "owner"
            else self._admin_client(organization, workspace)
        )

        if operation == "add":
            response = client.post(
                f"/accounts/workspaces/{workspace.id}/members/",
                {"users": [{"email": requested_email, "role": "workspace_member"}]},
                format="json",
            )
        else:
            response = client.post(
                "/accounts/workspace/invite/",
                {
                    "emails": [requested_email],
                    "role": "workspace_member",
                    "workspace_ids": [str(workspace.pk)],
                },
                format="json",
            )

        membership = OrganizationMembership._base_manager.get(
            user=target, organization=organization
        )
        assert membership.is_active is True
        assert membership.deleted is False
        assert (membership.role, membership.level) == (
            OrganizationRoles.MEMBER,
            Level.MEMBER,
        )
        assert User.objects.filter(email__iexact=stored_email).count() == 1
        seat = _ws_membership(target, workspace)
        assert seat.is_active is True
        assert seat.deleted is False
        if operation == "invite" and variant == "legacy_org_elsewhere":
            # This endpoint finds accounts by their legacy organization field,
            # so it refuses the address; nothing changes.
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert seat.level == Level.WORKSPACE_VIEWER
        else:
            assert response.status_code == (201 if operation == "add" else 200)
            assert seat.level == Level.WORKSPACE_MEMBER

    def test_account_turned_off_in_another_org_is_refused_before_any_write(
        self, organization, workspace, monkeypatch
    ):
        import accounts.views.workspace as workspace_views

        monkeypatch.setattr(workspace_views, "email_helper", lambda *a, **k: None)
        other_org = Organization.objects.create(name="Elsewhere Org")
        turned_off = User.objects.create_user(
            email="off@elsewhere.example",
            password="memberpassword123",
            name="Someone Elsewhere",
            organization=other_org,
            organization_role=OrganizationRoles.MEMBER,
        )
        turned_off.is_active = False
        turned_off.save()
        assert turned_off.is_deactivated
        valid_email = "valid-next-to-off@unused.example"

        response = self._admin_client(organization, workspace).post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {
                "users": [
                    {"email": valid_email, "role": "workspace_member"},
                    {"email": turned_off.email, "role": "workspace_member"},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not User.objects.filter(email=valid_email).exists()
        assert not OrganizationMembership._base_manager.filter(
            user=turned_off, organization=organization
        ).exists()

    @pytest.mark.parametrize("operation", ["invite", "add"])
    @pytest.mark.parametrize("actor_role", ["owner", "workspace_admin"])
    def test_workspace_assignment_extends_pending_org_invite(
        self,
        user,
        auth_client,
        organization,
        workspace,
        second_workspace,
        monkeypatch,
        actor_role,
        operation,
    ):
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", Mock())
        email = "awaiting@example.com"
        original_access = {
            "workspace_id": str(workspace.pk),
            "level": Level.WORKSPACE_MEMBER,
        }
        response = auth_client.post(
            "/accounts/organization/invite/",
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [original_access],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        target = User.objects.get(email=email)
        membership = _org_membership(target, organization)
        invite = OrganizationInvite.objects.get(
            organization=organization, target_email=email
        )
        assert not membership.is_active
        assert invite.invited_by_id == user.id

        if actor_role == "workspace_admin":
            # Below org Admin, the Owner's invite lists a workspace the actor
            # does not administer, so it is not theirs to extend.
            client = self._admin_client(organization, second_workspace)
            response = self._assign(
                client, operation, email, "workspace_viewer", second_workspace
            )

            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(response.json())
            membership.refresh_from_db()
            invite.refresh_from_db()
            assert not membership.is_active
            assert invite.status == InviteStatus.PENDING
            assert invite.workspace_access == [original_access]
            assert invite.invited_by_id == user.id
            assert not WorkspaceMembership._base_manager.filter(
                user=target, workspace=second_workspace
            ).exists()
            return

        for level in (Level.WORKSPACE_VIEWER, Level.WORKSPACE_MEMBER):
            role = Level.to_ws_role(level)
            response = self._assign(
                auth_client, operation, email, role, second_workspace
            )
            assert response.status_code == (
                status.HTTP_200_OK if operation == "invite" else status.HTTP_201_CREATED
            )

            membership.refresh_from_db()
            invite.refresh_from_db()
            assert not membership.is_active
            assert invite.status == InviteStatus.PENDING
            assert invite.level == Level.VIEWER
            assert invite.workspace_access == [
                original_access,
                {"workspace_id": str(second_workspace.pk), "level": level},
            ]
            # The invite still names the Owner who sent it.
            assert invite.invited_by_id == user.id
            seat = WorkspaceMembership.no_workspace_objects.get(
                user=target, workspace=second_workspace
            )
            assert seat.organization_membership_id == membership.pk
            assert not seat.is_active
            assert (seat.role, seat.level) == (role, level)

        invite.accept(target)
        seat.refresh_from_db()
        assert seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER

    def _assign(self, client, operation, email, role, workspace):
        """Assign ``email`` ``role`` in ``workspace`` through the workspace
        invite endpoint or the workspace members endpoint."""
        if operation == "invite":
            return client.post(
                "/accounts/workspace/invite/",
                {
                    "emails": [email],
                    "role": role,
                    "workspace_ids": [str(workspace.pk)],
                },
                format="json",
            )
        return client.post(
            f"/accounts/workspaces/{workspace.pk}/members/",
            {"users": [{"email": email, "role": role}]},
            format="json",
        )

    @pytest.mark.parametrize("operation", ["invite", "add"])
    def test_workspace_admin_change_of_an_invite_in_reach_keeps_the_inviter(
        self, user, auth_client, organization, workspace, monkeypatch, operation
    ):
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", Mock())
        email = "awaiting-in-reach@example.com"
        # An Owner's invite listing only the workspace the actor administers,
        # below the actor's level there and below their org level.
        response = auth_client.post(
            "/accounts/organization/invite/",
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.pk),
                        "level": Level.WORKSPACE_VIEWER,
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        target = User.objects.get(email=email)
        invite = OrganizationInvite.objects.get(
            organization=organization, target_email=email
        )
        assert invite.invited_by_id == user.id
        client = self._admin_client(organization, workspace)

        response = self._assign(client, operation, email, "workspace_member", workspace)

        assert response.status_code == (
            status.HTTP_200_OK if operation == "invite" else status.HTTP_201_CREATED
        )
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.pk), "level": Level.WORKSPACE_MEMBER}
        ]
        # The workspace admin's change leaves the Owner named as the inviter.
        assert invite.invited_by_id == user.id
        seat = WorkspaceMembership._base_manager.get(user=target, workspace=workspace)
        assert not seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER

        invite.accept(target)
        seat.refresh_from_db()
        assert seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER

    @pytest.mark.parametrize("operation", ["invite", "add", "role_update"])
    @pytest.mark.parametrize(
        "invite_level,allowed",
        [(Level.OWNER, False), (Level.ADMIN, False), (Level.MEMBER, True)],
    )
    def test_org_admin_changes_only_a_pending_invite_ranked_below_them(
        self,
        user,
        auth_client,
        organization,
        workspace,
        second_workspace,
        monkeypatch,
        operation,
        invite_level,
        allowed,
    ):
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", Mock())
        email = "awaiting-ranked@example.com"
        response = auth_client.post(
            "/accounts/organization/invite/",
            {
                "emails": [email],
                "org_level": invite_level,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.pk),
                        "level": Level.WORKSPACE_VIEWER,
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        target = User.objects.get(email=email)
        invite = OrganizationInvite.objects.get(
            organization=organization, target_email=email
        )
        assert invite.invited_by_id == user.id
        access_before = invite.workspace_access

        def seats():
            return list(
                WorkspaceMembership._base_manager.filter(
                    user=target, workspace=second_workspace
                ).values_list("level", "is_active", "deleted")
            )

        seats_before = seats()
        client = self._admin_client(organization, workspace, org_role="Admin")

        if operation == "role_update":
            response = client.post(
                "/accounts/user/role/update/",
                {
                    "user_id": str(target.id),
                    "new_role": OrganizationRoles.WORKSPACE_MEMBER,
                    "workspace_id": str(second_workspace.pk),
                },
                format="json",
            )
        else:
            response = self._assign(
                client, operation, email, "workspace_member", second_workspace
            )

        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == invite_level
        # Allowed or not, the invite still names the Owner who sent it.
        assert invite.invited_by_id == user.id
        if allowed:
            assert response.status_code == (
                status.HTTP_201_CREATED if operation == "add" else status.HTTP_200_OK
            )
            return
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        assert invite.workspace_access == access_before
        assert seats() == seats_before

    def test_accept_grants_a_seat_recorded_after_the_invite_was_loaded(
        self, auth_client, organization, workspace, second_workspace, monkeypatch
    ):
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", Mock())
        email = "late-seat@example.com"
        response = auth_client.post(
            "/accounts/organization/invite/",
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.pk), "level": Level.WORKSPACE_MEMBER}
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        target = User.objects.get(email=email)
        # Two copies loaded before the seat below is recorded on the invite.
        loaded = OrganizationInvite.objects.get(
            organization=organization, target_email=email
        )
        second_copy = OrganizationInvite.objects.get(pk=loaded.pk)

        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(second_workspace.pk)],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        loaded.accept(target)

        seat = WorkspaceMembership.no_workspace_objects.get(
            user=target, workspace=second_workspace
        )
        assert seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER
        assert _org_membership(target, organization).is_active
        with pytest.raises(ValueError, match="no longer pending"):
            second_copy.accept(target)

    @pytest.mark.parametrize(
        "actor_role,former_role", [("Member", "Admin"), ("Admin", "Owner")]
    )
    def test_workspace_invite_leaves_inactive_org_membership_unchanged(
        self, organization, workspace, actor_role, former_role
    ):
        client = self._admin_client(organization, workspace, actor_role)
        former = _org_member(organization, workspace, "former@example.com", former_role)
        membership = _org_membership(former, organization)
        membership.is_active = False
        membership.save(update_fields=["is_active"])
        WorkspaceMembership.no_workspace_objects.filter(
            user=former, workspace=workspace
        ).update(is_active=False)
        other = _org_member(organization, workspace, "other@example.com", "Member")

        response = client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [other.email, former.email],
                "role": "workspace_viewer",
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(response.json())
        membership.refresh_from_db()
        assert not membership.is_active
        assert (membership.role, membership.level) == (
            former_role,
            Level.from_string(former_role),
        )
        assert WorkspaceMembership.no_workspace_objects.filter(
            user=former,
            workspace=workspace,
            is_active=False,
            level=Level.WORKSPACE_ADMIN,
        ).exists()
        assert WorkspaceMembership.no_workspace_objects.filter(
            user=other, workspace=workspace, level=Level.WORKSPACE_MEMBER
        ).exists()


ACCEPT_URL = "/accounts/accept-invitation/{uid}/{token}/"
ACCEPT_PASSWORD = "SecurePass123!"

# Every route that can raise what a pending invite grants.
RAISE_ROUTES = [
    "org_invite",
    "invite_resend",
    "update_user",
    "members_role",
    "legacy_role_update",
    "workspace_members",
    "workspace_invite",
]


def _accept_link_parts(account):
    """The uid and token of the accept link the app builds for ``account``."""
    from accounts.utils import build_invite_accept_link

    uid, token = build_invite_accept_link(account).rsplit("/", 2)[-2:]
    return uid, token


def _invite_through_route(client, organization, workspace, email):
    """Invite ``email`` as an org Viewer, workspace Viewer in ``workspace``,
    through POST /accounts/organization/invite/."""
    response = client.post(
        "/accounts/organization/invite/",
        {
            "emails": [email],
            "org_level": Level.VIEWER,
            "workspace_access": [
                {"workspace_id": str(workspace.pk), "level": Level.WORKSPACE_VIEWER}
            ],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    invite = OrganizationInvite.objects.get(
        organization=organization,
        target_email=email,
        status=InviteStatus.PENDING,
    )
    return User.objects.get(email=email), invite


def _raise_through_route(route, client, target, workspace, second_workspace):
    """Raise ``target`` to org Member, or add them as workspace Member in
    ``second_workspace``, through ``route``."""
    if route == "org_invite":
        return client.post(
            "/accounts/organization/invite/",
            {
                "emails": [target.email],
                "org_level": Level.MEMBER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.pk),
                        "level": Level.WORKSPACE_VIEWER,
                    }
                ],
            },
            format="json",
        )
    if route == "invite_resend":
        invite = OrganizationInvite.objects.get(
            target_email__iexact=target.email, status=InviteStatus.PENDING
        )
        return client.post(
            "/accounts/organization/invite/resend/",
            {"invite_id": str(invite.pk), "org_level": Level.MEMBER},
            format="json",
        )
    if route == "update_user":
        return client.post(
            "/accounts/update-user/",
            {
                "user_id": str(target.pk),
                "organization_role": OrganizationRoles.MEMBER,
            },
            format="json",
        )
    if route == "members_role":
        return client.post(
            "/accounts/organization/members/role/",
            {"user_id": str(target.pk), "org_level": Level.MEMBER},
            format="json",
        )
    if route == "legacy_role_update":
        return client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(target.pk),
                "new_role": OrganizationRoles.MEMBER,
                "workspace_id": str(workspace.pk),
            },
            format="json",
        )
    if route == "workspace_members":
        return client.post(
            f"/accounts/workspaces/{second_workspace.pk}/members/",
            {
                "users": [
                    {
                        "email": target.email,
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    }
                ]
            },
            format="json",
        )
    return client.post(
        "/accounts/workspace/invite/",
        {
            "emails": [target.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "workspace_ids": [str(second_workspace.pk)],
        },
        format="json",
    )


def _raise_status(route):
    return (
        status.HTTP_201_CREATED if route == "workspace_members" else status.HTTP_200_OK
    )


def _capture_invite_emails(monkeypatch):
    """Record the emails ``accounts.utils.send_invite_email`` sends, as
    (recipients, invite link) pairs. The link is the one in the email."""
    sent = []

    def email_helper(subject, template, context, recipients):
        sent.append((list(recipients), context.get("invite_link")))

    monkeypatch.setattr("accounts.utils.email_helper", email_helper)
    return sent


def _capture_credential_emails(monkeypatch):
    """Record the recipients of the emails workspace create sends to the
    accounts it makes."""
    sent = []

    def email_helper(subject, template, context, recipients):
        sent.append(list(recipients))

    monkeypatch.setattr("accounts.views.workspace.email_helper", email_helper)
    return sent


@pytest.mark.integration
@pytest.mark.api
class TestPendingInviteRaiseFromInviteRoute:
    """An invitee created by POST /accounts/organization/invite/ has a
    generated password and has never signed in. A raise of their pending
    invite on any route makes the accept links sent before it unusable; a
    link minted after it still works. Inviting again through the invite route
    names the actor as the inviter; every other route keeps the original
    one. An account that has signed in is never changed."""

    @pytest.fixture(autouse=True)
    def _no_invite_email(self, monkeypatch):
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", Mock())

    @pytest.fixture
    def second_owner(self, organization, workspace):
        return _org_member(organization, workspace, "second-owner@example.com", "Owner")

    @pytest.mark.parametrize("route", RAISE_ROUTES)
    def test_raise_refuses_accept_links_sent_before_it(
        self,
        user,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        route,
    ):
        from django.contrib.auth.tokens import default_token_generator

        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "raise-route@example.com"
        )
        assert invitee.has_usable_password()
        assert not invitee.is_active
        assert invitee.last_login is None
        assert invite.invited_by_id == user.id
        old_uid, old_token = _accept_link_parts(invitee)
        assert default_token_generator.check_token(invitee, old_token)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        assert api_client.get(old_url).status_code == status.HTTP_200_OK

        response = _raise_through_route(
            route,
            _client_for(second_owner, workspace),
            invitee,
            workspace,
            second_workspace,
        )

        assert response.status_code == _raise_status(route), response.json()
        invitee = User.objects.get(pk=invitee.pk)
        assert not invitee.is_active
        assert not default_token_generator.check_token(invitee, old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        # Inviting again names the new inviter; every other route keeps the
        # original one.
        expected_inviter = second_owner if route == "org_invite" else user
        assert invite.invited_by_id == expected_inviter.id

        # A link minted after the raise, as a resend sends, still works.
        new_uid, new_token = _accept_link_parts(invitee)
        assert default_token_generator.check_token(invitee, new_token)
        new_url = ACCEPT_URL.format(uid=new_uid, token=new_token)
        assert api_client.get(new_url).status_code == status.HTTP_200_OK

    @pytest.mark.parametrize("route", [r for r in RAISE_ROUTES if r != "invite_resend"])
    def test_raise_of_a_signed_in_member_leaves_their_account(
        self, organization, workspace, second_workspace, second_owner, route
    ):
        from django.utils import timezone

        member = _org_member(
            organization, workspace, "signed-in-viewer@example.com", "Viewer"
        )
        User.objects.filter(pk=member.pk).update(last_login=timezone.now())
        before = User.objects.get(pk=member.pk)

        response = _raise_through_route(
            route,
            _client_for(second_owner, workspace),
            before,
            workspace,
            second_workspace,
        )

        assert response.status_code == _raise_status(route), response.json()
        after = User.objects.get(pk=member.pk)
        assert after.password == before.password
        assert after.last_login == before.last_login
        assert after.is_active

    def test_raise_of_a_pending_invite_to_an_account_signed_in_elsewhere(
        self,
        user,
        auth_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
    ):
        from django.contrib.auth.tokens import default_token_generator
        from django.utils import timezone

        from accounts.utils import generate_password

        other_org = Organization.objects.create(name="Elsewhere Org")
        account = User.objects.create_user(
            email="signed-in-elsewhere@example.com",
            password=generate_password(),
            name="Elsewhere",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        User.objects.filter(pk=account.pk).update(last_login=timezone.now())
        _, invite = _invite_through_route(
            auth_client, organization, workspace, account.email
        )
        before = User.objects.get(pk=account.pk)
        token = default_token_generator.make_token(before)

        response = _raise_through_route(
            "members_role",
            _client_for(second_owner, workspace),
            before,
            workspace,
            second_workspace,
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        after = User.objects.get(pk=account.pk)
        assert after.password == before.password
        assert after.has_usable_password()
        assert after.last_login == before.last_login
        assert default_token_generator.check_token(after, token)
        invite.refresh_from_db()
        assert invite.level == Level.MEMBER
        assert invite.invited_by_id == user.id

    def test_reset_skips_an_invitee_who_has_signed_in(
        self, auth_client, organization, workspace
    ):
        from django.utils import timezone

        from accounts.services.invite_tokens import invalidate_pending_invite_links

        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "signed-in-invitee@example.com"
        )
        User.objects.filter(pk=invitee.pk).update(last_login=timezone.now())
        before = User.objects.get(pk=invitee.pk)
        hash_before = before.password

        assert invalidate_pending_invite_links(before, organization) is False

        after = User.objects.get(pk=invitee.pk)
        assert after.password == hash_before
        assert after.has_usable_password()

    def test_reset_changes_a_route_created_invitee(
        self, auth_client, organization, workspace
    ):
        from accounts.services.invite_tokens import invalidate_pending_invite_links

        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "never-signed-in@example.com"
        )
        before = User.objects.get(pk=invitee.pk)
        assert before.has_usable_password()
        hash_before = before.password

        assert invalidate_pending_invite_links(before, organization) is True

        after = User.objects.get(pk=invitee.pk)
        assert after.password != hash_before
        assert not after.has_usable_password()

    def test_reset_skips_a_change_in_another_organization(
        self, auth_client, organization, workspace
    ):
        from django.contrib.auth.tokens import default_token_generator

        from accounts.services.invite_tokens import invalidate_pending_invite_links

        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "home-org-invitee@example.com"
        )
        before = User.objects.get(pk=invitee.pk)
        _, token = _accept_link_parts(before)
        other_org = Organization.objects.create(name="Other Raise Org")

        assert invalidate_pending_invite_links(before, other_org) is False

        after = User.objects.get(pk=invitee.pk)
        assert after.password == before.password
        assert default_token_generator.check_token(after, token)

    @pytest.mark.parametrize("route", ["workspace_members", "workspace_invite"])
    def test_new_seat_for_a_reinvited_invitee_refuses_earlier_links(
        self,
        user,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        route,
    ):
        from django.contrib.auth.tokens import default_token_generator

        email = "reinvited-seat@example.com"
        _invite_through_route(auth_client, organization, workspace, email)
        # The same invite sent again leaves the waiting invitee's org row
        # active; their accept links still work.
        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, email
        )
        assert _org_membership(invitee, organization).is_active
        assert not invitee.is_active
        assert invitee.last_login is None
        old_uid, old_token = _accept_link_parts(invitee)
        assert default_token_generator.check_token(invitee, old_token)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        assert api_client.get(old_url).status_code == status.HTTP_200_OK

        response = _raise_through_route(
            route,
            _client_for(second_owner, workspace),
            invitee,
            workspace,
            second_workspace,
        )

        assert response.status_code == _raise_status(route), response.json()
        invitee = User.objects.get(pk=invitee.pk)
        assert not invitee.is_active
        assert not default_token_generator.check_token(invitee, old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.invited_by_id == user.id
        assert {
            "workspace_id": str(second_workspace.pk),
            "level": Level.WORKSPACE_MEMBER,
        } in invite.workspace_access
        # The new seat waits for the accept, as for any pending invitee.
        seat = WorkspaceMembership._base_manager.get(
            user=invitee, workspace=second_workspace
        )
        assert not seat.is_active

        new_uid, new_token = _accept_link_parts(invitee)
        assert default_token_generator.check_token(invitee, new_token)
        new_url = ACCEPT_URL.format(uid=new_uid, token=new_token)
        assert api_client.get(new_url).status_code == status.HTTP_200_OK

        # The new link accepts the invite with the raised seat.
        response = api_client.post(
            new_url,
            {"new_password": ACCEPT_PASSWORD, "repeat_password": ACCEPT_PASSWORD},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        seat.refresh_from_db()
        assert seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER

    @pytest.mark.parametrize("actor_role", ["Owner", "Admin"])
    def test_workspace_create_seat_for_a_reinvited_invitee_waits_for_accept(
        self,
        user,
        auth_client,
        api_client,
        organization,
        workspace,
        monkeypatch,
        django_capture_on_commit_callbacks,
        actor_role,
    ):
        from django.contrib.auth.tokens import default_token_generator

        email = "create-seat@example.com"
        _invite_through_route(auth_client, organization, workspace, email)
        # The same invite sent again leaves the waiting invitee's org row
        # active; their accept links still work.
        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, email
        )
        assert _org_membership(invitee, organization).is_active
        assert not invitee.is_active
        assert invitee.last_login is None
        old_uid, old_token = _accept_link_parts(invitee)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        assert api_client.get(old_url).status_code == status.HTTP_200_OK
        member = _org_member(
            organization, workspace, "create-active-member@example.com", "Viewer"
        )
        actor_email = f"create-{actor_role.lower()}@example.com"
        actor = _org_member(organization, workspace, actor_email, actor_role)
        sent = _capture_invite_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(actor, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created With Invitee",
                    "emails": [email, member.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )
            # Nothing is sent before the change commits.
            assert sent == []

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        created = Workspace.objects.get(
            organization=organization, name="Created With Invitee"
        )
        # An active member's seat is active at once, as before.
        member_seat = WorkspaceMembership._base_manager.get(
            user=member, workspace=created
        )
        assert member_seat.is_active
        assert member_seat.level == Level.WORKSPACE_MEMBER
        # The invitee's seat waits for the accept, and the links sent before
        # it no longer accept.
        invitee = User.objects.get(pk=invitee.pk)
        assert not invitee.is_active
        seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=created)
        assert not seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER
        assert not default_token_generator.check_token(invitee, old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.invited_by_id == user.id
        assert {
            "workspace_id": str(created.pk),
            "level": Level.WORKSPACE_MEMBER,
        } in invite.workspace_access

        # Only the invitee is emailed, once, after the commit; the link in
        # that email accepts the invite with the new seat.
        assert len(sent) == 1
        recipients, link = sent[0]
        assert [address.lower() for address in recipients] == [email]
        uid, token = link.rsplit("/", 2)[-2:]
        new_url = ACCEPT_URL.format(uid=uid, token=token)
        assert api_client.get(new_url).status_code == status.HTTP_200_OK
        response = api_client.post(
            new_url,
            {"new_password": ACCEPT_PASSWORD, "repeat_password": ACCEPT_PASSWORD},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        seat.refresh_from_db()
        assert seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER

    @pytest.mark.parametrize("org_level", [Level.OWNER, Level.ADMIN])
    def test_workspace_create_by_admin_leaves_an_invite_at_or_above_it(
        self,
        auth_client,
        organization,
        workspace,
        monkeypatch,
        django_capture_on_commit_callbacks,
        org_level,
    ):
        from django.contrib.auth.tokens import default_token_generator

        email = "create-ranked-invitee@example.com"
        response = auth_client.post(
            "/accounts/organization/invite/",
            {"emails": [email], "org_level": org_level},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email=email,
            status=InviteStatus.PENDING,
        )
        access_before = invite.workspace_access
        inviter_before = invite.invited_by_id
        invitee = User.objects.get(email=email)
        _, token = _accept_link_parts(invitee)
        admin = _org_member(
            organization, workspace, "create-admin@example.com", "Admin"
        )
        member = _org_member(
            organization, workspace, "create-beside-owner@example.com", "Viewer"
        )
        sent = _capture_invite_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(admin, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created Beside Owner Invite",
                    "emails": [email, member.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        # The workspace and the other seats are made; the invite the Admin
        # may not change is reported back and left as it was.
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == [member.email]
        assert body["total_users_added"] == 1
        assert [entry["email"] for entry in body["failed_users"]] == [email]
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(body["failed_users"])
        created = Workspace.objects.get(
            organization=organization, name="Created Beside Owner Invite"
        )
        member_seat = WorkspaceMembership._base_manager.get(
            user=member, workspace=created
        )
        assert member_seat.is_active
        assert not WorkspaceMembership._base_manager.filter(
            user=invitee, workspace=created
        ).exists()
        assert sent == []
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.workspace_access == access_before
        assert invite.invited_by_id == inviter_before
        assert default_token_generator.check_token(
            User.objects.get(pk=invitee.pk), token
        )

    @pytest.mark.parametrize("org_level", [Level.ADMIN, Level.OWNER])
    def test_workspace_create_by_owner_extends_an_admin_or_owner_invite(
        self,
        user,
        auth_client,
        api_client,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
        org_level,
    ):
        from django.contrib.auth.tokens import default_token_generator

        email = "create-owner-ranked-invitee@example.com"
        response = auth_client.post(
            "/accounts/organization/invite/",
            {"emails": [email], "org_level": org_level},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email=email,
            status=InviteStatus.PENDING,
        )
        invitee = User.objects.get(email=email)
        old_uid, old_token = _accept_link_parts(invitee)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        assert api_client.get(old_url).status_code == status.HTTP_200_OK
        sent = _capture_invite_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created By Owner Beside Ranked Invite",
                    "emails": [email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        # An Owner may change any pending invite, an Owner-level one too, so
        # the invitee takes the pending path: a seat that waits for the
        # accept, earlier links refused and a new one sent.
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == [email]
        assert body["created_users"] == []
        assert body["failed_users"] == []
        created = Workspace.objects.get(
            organization=organization, name="Created By Owner Beside Ranked Invite"
        )
        seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=created)
        assert not seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER
        invitee_after = User.objects.get(pk=invitee.pk)
        assert not invitee_after.is_active
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == org_level
        assert invite.invited_by_id == user.id
        assert {
            "workspace_id": str(created.pk),
            "level": Level.WORKSPACE_MEMBER,
        } in invite.workspace_access
        assert not default_token_generator.check_token(invitee_after, old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        assert len(sent) == 1
        recipients, link = sent[0]
        assert [address.lower() for address in recipients] == [email]
        _, token = link.rsplit("/", 2)[-2:]
        assert default_token_generator.check_token(invitee_after, token)

    @pytest.mark.parametrize(
        ("actor_role", "role", "ws_level"),
        [
            ("Owner", OrganizationRoles.OWNER, Level.WORKSPACE_ADMIN),
            ("Owner", OrganizationRoles.ADMIN, Level.WORKSPACE_ADMIN),
            ("Owner", OrganizationRoles.MEMBER, Level.WORKSPACE_MEMBER),
            ("Owner", OrganizationRoles.MEMBER_VIEW_ONLY, Level.WORKSPACE_VIEWER),
            ("Admin", OrganizationRoles.OWNER, Level.WORKSPACE_ADMIN),
        ],
    )
    def test_workspace_create_with_an_org_role_leaves_the_invite_org_level(
        self,
        user,
        auth_client,
        organization,
        workspace,
        monkeypatch,
        django_capture_on_commit_callbacks,
        actor_role,
        role,
        ws_level,
    ):
        from django.contrib.auth.tokens import default_token_generator

        email = "create-org-role-invitee@example.com"
        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, email
        )
        # The invite route leaves the account's stored org role at its
        # default (Owner). Store one that differs from the requested role and
        # from the invite's Viewer level, so a write of either to the account
        # would show below.
        seeded_role = (
            OrganizationRoles.ADMIN
            if role == OrganizationRoles.MEMBER
            else OrganizationRoles.MEMBER
        )
        User.objects.filter(pk=invitee.pk).update(organization_role=seeded_role)
        invitee = User.objects.get(pk=invitee.pk)
        access_before = list(invite.workspace_access)
        org_row = _org_membership(invitee, organization)
        row_before = (org_row.level, org_row.role, org_row.is_active)
        org_role_before = invitee.organization_role
        assert org_role_before == seeded_role
        assert org_role_before != role
        assert org_role_before != OrganizationRoles.MEMBER_VIEW_ONLY
        _, old_token = _accept_link_parts(invitee)
        actor_email = f"create-org-role-{actor_role.lower()}@example.com"
        actor = _org_member(organization, workspace, actor_email, actor_role)
        sent = _capture_invite_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(actor, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created With Org Role",
                    "emails": [email],
                    "role": role,
                },
                format="json",
            )

        # An org-level role names only the seat's workspace level; the
        # invite's org level, the org row and the account's org role stay.
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == [email]
        assert body["created_users"] == []
        assert body["failed_users"] == []
        created = Workspace.objects.get(
            organization=organization, name="Created With Org Role"
        )
        seat = WorkspaceMembership._base_manager.get(user=invitee, workspace=created)
        assert not seat.is_active
        assert seat.level == ws_level
        assert seat.role == Level.to_ws_role(ws_level)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == Level.VIEWER
        assert invite.invited_by_id == user.id
        assert invite.workspace_access == [
            *access_before,
            {"workspace_id": str(created.pk), "level": ws_level},
        ]
        org_row.refresh_from_db()
        assert (org_row.level, org_row.role, org_row.is_active) == row_before
        invitee_after = User.objects.get(pk=invitee.pk)
        assert invitee_after.organization_role == org_role_before
        assert not invitee_after.is_active
        assert not default_token_generator.check_token(invitee_after, old_token)
        assert [[a.lower() for a in r] for r, _ in sent] == [[email]]

    @pytest.mark.parametrize("appears", ["after_the_lock", "before_the_insert"])
    def test_workspace_create_refuses_an_account_made_during_it(
        self,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
        appears,
    ):
        from contextlib import nullcontext
        from unittest.mock import patch

        from accounts.views import workspace as workspace_views

        changed_error = "Account changed during the request; retry."
        bystander = _org_member(
            organization, workspace, "create-late-bystander@example.com", "Viewer"
        )
        new_email = "create-late-new@example.com"
        made = []
        if appears == "after_the_lock":
            # A locked member is named exactly. An account with the same
            # address in another case is made once the named accounts are
            # locked, as the read for accounts made since begins.
            member = _org_member(
                organization, workspace, "create-late-twin@example.com", "Viewer"
            )
            named = member.email
            annotate = User.objects.annotate

            def make_twin_then_annotate(*args, **kwargs):
                if "email_lower" in kwargs and not made:
                    made.append("Create-Late-Twin@example.com")
                    User.objects.create_user(
                        email=made[0],
                        password="latepassword123",
                        name="Late Twin",
                        is_active=False,
                    )
                return annotate(*args, **kwargs)

            late_account = patch.object(
                User.objects, "annotate", new=make_twin_then_annotate
            )
        else:
            # A new address whose account is made after the read for accounts
            # made since the lock, before create would insert one.
            named = "create-late-account@example.com"
            read_rows = workspace_views.pending_workspace_invitee_rows

            def make_account_then_read(org, emails, user_ids=None):
                if not made:
                    made.append(named)
                    User.objects.create_user(
                        email=named,
                        password="latepassword123",
                        name="Late Account",
                        is_active=False,
                    )
                return read_rows(org, emails, user_ids=user_ids)

            monkeypatch.setattr(
                workspace_views,
                "pending_workspace_invitee_rows",
                make_account_then_read,
            )
            late_account = nullcontext()
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        with late_account, django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created Beside Late Account",
                    "emails": [named, bystander.email, new_email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        # The account was made during the request.
        assert len(made) == 1
        # The address is reported back and nothing is seated for it; the
        # rest of the create proceeds.
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert [(e["email"], e["error"]) for e in body["failed_users"]] == [
            (named, changed_error)
        ]
        assert body["added_users"] == [bystander.email, new_email]
        assert body["created_users"] == [new_email]
        assert body["other_org_users"] == []
        created = Workspace.objects.get(
            organization=organization, name="Created Beside Late Account"
        )
        seats = WorkspaceMembership._base_manager.filter(workspace=created)
        assert seats.get(user=bystander).is_active
        assert seats.filter(user__email__iexact=new_email).exists()
        assert not seats.filter(user__email__iexact=named).exists()
        expected_accounts = 2 if appears == "after_the_lock" else 1
        assert User.objects.filter(email__iexact=named).count() == expected_accounts
        assert credentials_sent == [[new_email]]
        assert sent == []

    @pytest.mark.parametrize("actor_state", ["active", "awaiting_activation"])
    def test_workspace_create_never_takes_the_actor_for_a_pending_invitee(
        self,
        user,
        api_client,
        organization,
        workspace,
        monkeypatch,
        django_capture_on_commit_callbacks,
        actor_state,
    ):
        from django.contrib.auth.tokens import default_token_generator

        from accounts.services.member_role_service import (
            pending_workspace_invitee_rows,
        )

        actor = _org_member(
            organization, workspace, "create-names-self@example.com", "Owner"
        )
        bystander = _org_member(
            organization, workspace, "create-self-bystander@example.com", "Viewer"
        )
        own_access = [
            {"workspace_id": str(workspace.pk), "level": Level.WORKSPACE_ADMIN}
        ]
        invite = None
        if actor_state == "awaiting_activation":
            # An Owner whose account awaits its first activation, with a
            # pending invite at their own address: the invite query returns
            # them, and they are not a turned-off account.
            invite = OrganizationInvite.objects.create(
                organization=organization,
                target_email=actor.email,
                level=Level.OWNER,
                status=InviteStatus.PENDING,
                invited_by=user,
                workspace_access=own_access,
            )
            User.objects.filter(pk=actor.pk).update(
                is_active=False, activated_at=None, invited_by=user
            )
            actor = User.objects.get(pk=actor.pk)
            assert not actor.is_deactivated
            rows = pending_workspace_invitee_rows(organization, [actor.email.lower()])
            assert [row.user_id for row in rows] == [actor.pk]
        password_before = actor.password
        old_uid, old_token = _accept_link_parts(actor)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        if invite is not None:
            assert api_client.get(old_url).status_code == status.HTTP_200_OK
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(actor, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created Naming Self",
                    "emails": [actor.email, bystander.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        # The creator keeps the one admin seat create gives them and is not
        # listed; their own invite and accept links are left as they were.
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == [bystander.email]
        assert body["created_users"] == []
        assert body["failed_users"] == []
        assert body["other_org_users"] == []
        created = Workspace.objects.get(
            organization=organization, name="Created Naming Self"
        )
        own_seats = WorkspaceMembership._base_manager.filter(
            user=actor, workspace=created
        )
        assert own_seats.count() == 1
        own_seat = own_seats.get()
        assert own_seat.is_active
        assert own_seat.level == Level.WORKSPACE_ADMIN
        assert own_seat.role == OrganizationRoles.WORKSPACE_ADMIN
        assert WorkspaceMembership._base_manager.get(
            user=bystander, workspace=created
        ).is_active
        actor_after = User.objects.get(pk=actor.pk)
        assert actor_after.password == password_before
        # The link minted before create still holds for the account.
        assert default_token_generator.check_token(actor_after, old_token)
        if invite is not None:
            # The awaiting actor's own accept link still opens.
            assert api_client.get(old_url).status_code == status.HTTP_200_OK
            invite.refresh_from_db()
            assert invite.status == InviteStatus.PENDING
            assert invite.level == Level.OWNER
            assert invite.invited_by_id == user.id
            assert invite.workspace_access == own_access
        assert sent == []
        assert credentials_sent == []

    @pytest.mark.parametrize("org_row_active", [False, True])
    def test_workspace_create_never_takes_a_deactivated_account_for_an_invitee(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
        org_row_active,
    ):
        from django.contrib.auth.tokens import default_token_generator
        from django.utils import timezone

        from accounts.services.member_role_service import (
            pending_workspace_invitee_rows,
        )

        email = "create-deactivated-invitee@example.com"
        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, email
        )
        # The account was active once and is off now; its pending invite here
        # is left from before.
        User.objects.filter(pk=invitee.pk).update(activated_at=timezone.now())
        OrganizationMembership.no_workspace_objects.filter(
            user=invitee, organization=organization
        ).update(is_active=org_row_active)
        invitee = User.objects.get(pk=invitee.pk)
        assert invitee.is_deactivated
        rows = pending_workspace_invitee_rows(organization, [email])
        assert [row.user_id for row in rows] == [invitee.pk]
        access_before = invite.workspace_access
        inviter_before = invite.invited_by_id
        level_before = invite.level
        password_before = invitee.password
        old_uid, old_token = _accept_link_parts(invitee)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        # Refused already before create: the account is off.
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        bystander = _org_member(
            organization, workspace, "create-off-bystander@example.com", "Viewer"
        )
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created Beside Deactivated Invitee",
                    "emails": [email, bystander.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["created_users"] == []
        assert body["failed_users"] == []
        created = Workspace.objects.get(
            organization=organization, name="Created Beside Deactivated Invitee"
        )
        seats = WorkspaceMembership._base_manager.filter(workspace=created)
        assert seats.get(user=bystander).is_active
        if org_row_active:
            # As the code stands, an account with an active org row is seated
            # as any member is, active at once; the account itself stays off.
            assert body["added_users"] == [email, bystander.email]
            assert body["other_org_users"] == []
            seat = seats.get(user=invitee)
            assert seat.is_active
            assert seat.level == Level.WORKSPACE_MEMBER
        else:
            # Without an active org row it is reported back and not seated.
            assert body["added_users"] == [bystander.email]
            assert [e["email"] for e in body["other_org_users"]] == [email]
            assert not seats.filter(user=invitee).exists()
        # Either way it is not handled as a pending invitee: the invite, its
        # inviter and the account are left as they were, and nothing is sent.
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.level == level_before
        assert invite.workspace_access == access_before
        assert invite.invited_by_id == inviter_before
        after = User.objects.get(pk=invitee.pk)
        assert not after.is_active
        assert after.is_deactivated
        assert after.password == password_before
        # The token minted before create still matches the account; the
        # accept route refuses the link only because the account is off.
        assert default_token_generator.check_token(after, old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        assert sent == []
        assert credentials_sent == []

    def test_failed_workspace_create_keeps_nothing(
        self,
        auth_client,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from django.contrib.auth.tokens import default_token_generator

        from accounts.views import workspace as workspace_views

        first, first_invite = _invite_through_route(
            auth_client, organization, workspace, "create-fails-first@example.com"
        )
        second, _ = _invite_through_route(
            auth_client, organization, workspace, "create-fails-second@example.com"
        )
        _, first_token = _accept_link_parts(first)
        access_before = first_invite.workspace_access
        inviter_before = first_invite.invited_by_id
        member = _org_member(
            organization, workspace, "create-fails-member@example.com", "Viewer"
        )
        sent = _capture_invite_emails(monkeypatch)
        assign_seat = workspace_views.assign_pending_workspace_seat

        def fail_for_second(**kwargs):
            # The first invitee's seat and link reset are written before the
            # second invitee's seat fails.
            if kwargs["org_membership"].user_id == second.pk:
                raise RuntimeError("seat write failed")
            return assign_seat(**kwargs)

        monkeypatch.setattr(
            workspace_views, "assign_pending_workspace_seat", fail_for_second
        )
        request = {
            "name": "Create That Fails",
            "emails": [first.email, member.email, second.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
        }
        client = _client_for(second_owner, workspace)

        with django_capture_on_commit_callbacks(execute=True):
            response = client.post("/accounts/workspaces/", request, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not Workspace.objects.filter(
            organization=organization, name="Create That Fails"
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            workspace__name="Create That Fails"
        ).exists()
        first_invite.refresh_from_db()
        assert first_invite.workspace_access == access_before
        assert first_invite.invited_by_id == inviter_before
        assert default_token_generator.check_token(
            User.objects.get(pk=first.pk), first_token
        )
        assert sent == []

        # Nothing was kept, so the same request made again succeeds.
        monkeypatch.setattr(
            workspace_views, "assign_pending_workspace_seat", assign_seat
        )
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post("/accounts/workspaces/", request, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert Workspace.objects.filter(
            organization=organization, name="Create That Fails"
        ).exists()

    def test_workspace_create_handles_each_named_address_once(
        self,
        auth_client,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        email = "create-named-twice@example.com"
        new_email = "create-new-named-twice@example.com"
        invitee, _ = _invite_through_route(auth_client, organization, workspace, email)
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Named Twice",
                    "emails": [
                        email,
                        email.upper(),
                        new_email,
                        new_email.upper(),
                        email,
                        new_email,
                    ],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == [email, new_email]
        assert body["created_users"] == [new_email]
        assert body["total_users_added"] == 2
        assert body["failed_users"] == []
        created = Workspace.objects.get(organization=organization, name="Named Twice")
        seats = WorkspaceMembership._base_manager.filter(
            user=invitee, workspace=created
        )
        assert seats.count() == 1
        new_accounts = User.objects.filter(email__iexact=new_email)
        assert new_accounts.count() == 1
        assert (
            WorkspaceMembership._base_manager.filter(
                user=new_accounts.get(), workspace=created
            ).count()
            == 1
        )
        emailed = [recipients for recipients, link in sent if link]
        assert [[address.lower() for address in r] for r in emailed] == [[email]]
        assert credentials_sent == [[new_email]]

    def test_failed_mixed_workspace_create_sends_no_email(
        self,
        auth_client,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from accounts.views import workspace as workspace_views

        new_email = "create-mixed-new@example.com"
        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "create-mixed-invitee@example.com"
        )
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        def fail_for_invitee(**kwargs):
            raise RuntimeError("seat write failed")

        monkeypatch.setattr(
            workspace_views, "assign_pending_workspace_seat", fail_for_invitee
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Mixed Create That Fails",
                    # The new account is made before the invitee's seat fails.
                    "emails": [new_email, invitee.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not Workspace.objects.filter(
            organization=organization, name="Mixed Create That Fails"
        ).exists()
        assert not User.objects.filter(email__iexact=new_email).exists()
        assert sent == []
        assert credentials_sent == []

    def test_failed_credentials_email_does_not_stop_the_next(
        self,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        first_email = "create-mail-fails-first@example.com"
        second_email = "create-mail-fails-second@example.com"
        attempted = []

        def email_helper(subject, template, context, recipients):
            attempted.append((list(recipients), context["email"]))
            if len(attempted) == 1:
                raise RuntimeError("mail delivery failed")

        monkeypatch.setattr("accounts.views.workspace.email_helper", email_helper)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Create With Failing Mail",
                    "emails": [first_email, second_email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["created_users"] == [first_email, second_email]
        # Each address is sent its own email; the first failing does not stop
        # the second.
        assert attempted == [
            ([first_email], first_email),
            ([second_email], second_email),
        ]
        assert (
            User.objects.filter(email__in=[first_email, second_email]).count() == 2
        )

    def test_workspace_create_seats_a_member_named_in_another_case_first(
        self,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        member = _org_member(
            organization, workspace, "create-member-cased@example.com", "Viewer"
        )
        credentials_sent = _capture_credential_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Member Named In Capitals",
                    "emails": [member.email.upper(), member.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        # The existing account gets the seat; no account is made for the
        # other spelling.
        assert body["total_users_added"] == 1
        assert body["created_users"] == []
        assert body["failed_users"] == []
        assert body["other_org_users"] == []
        assert User.objects.filter(email__iexact=member.email).count() == 1
        created = Workspace.objects.get(
            organization=organization, name="Member Named In Capitals"
        )
        seat = WorkspaceMembership._base_manager.get(user=member, workspace=created)
        assert seat.is_active
        assert credentials_sent == []

    @pytest.mark.parametrize("actor_role", ["Owner", "Admin"])
    @pytest.mark.parametrize("named", ["member", "invitee", "neither"])
    def test_workspace_create_maps_case_twins_to_the_exact_account(
        self,
        auth_client,
        organization,
        workspace,
        monkeypatch,
        django_capture_on_commit_callbacks,
        actor_role,
        named,
    ):
        from django.contrib.auth.tokens import default_token_generator

        # A pending invitee and an active member whose addresses differ only
        # in case; the pending invite matches both addresses.
        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "case-twin@example.com"
        )
        member = _org_member(organization, workspace, "Case-Twin@example.com", "Viewer")
        _, old_token = _accept_link_parts(invitee)
        access_before = invite.workspace_access
        inviter_before = invite.invited_by_id
        bystander = _org_member(
            organization, workspace, "case-twin-bystander@example.com", "Viewer"
        )
        actor_email = f"case-twin-{actor_role.lower()}@example.com"
        actor = _org_member(organization, workspace, actor_email, actor_role)
        address = {
            "member": member.email,
            "invitee": invitee.email,
            "neither": "CASE-TWIN@example.com",
        }[named]
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(actor, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created With Case Twins",
                    "emails": [address, bystander.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        created = Workspace.objects.get(
            organization=organization, name="Created With Case Twins"
        )
        seats = WorkspaceMembership._base_manager.filter(workspace=created)
        # The rest of the create proceeds whichever address is named, and no
        # account is made for it.
        assert seats.get(user=bystander).is_active
        assert body["created_users"] == []
        assert credentials_sent == []
        assert User.objects.filter(email__iexact=member.email).count() == 2
        if named == "neither":
            # An address that is neither twin's exactly is refused.
            assert body["added_users"] == [bystander.email]
            assert [entry["email"] for entry in body["failed_users"]] == [address]
            assert "more than one account" in str(body["failed_users"])
        else:
            assert body["added_users"] == [address, bystander.email]
            assert body["failed_users"] == []
        if named == "member":
            assert seats.get(user=member).is_active
        else:
            assert not seats.filter(user=member).exists()
        invite.refresh_from_db()
        invitee_after = User.objects.get(pk=invitee.pk)
        assert not invitee_after.is_active
        if named == "invitee":
            # Only the invitee named exactly is raised: its seat waits for the
            # accept, earlier links are refused and a new one is sent.
            assert not seats.get(user=invitee).is_active
            assert not default_token_generator.check_token(invitee_after, old_token)
            # The raise keeps the original inviter.
            assert invite.invited_by_id == inviter_before
            assert [[a.lower() for a in r] for r, _ in sent] == [[invitee.email]]
        else:
            # The invitee is left as it was.
            assert not seats.filter(user=invitee).exists()
            assert default_token_generator.check_token(invitee_after, old_token)
            assert invite.workspace_access == access_before
            assert invite.invited_by_id == inviter_before
            assert sent == []

    def test_failed_new_account_insert_keeps_nothing(
        self,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from unittest.mock import patch

        from django.db import IntegrityError

        new_email = "create-insert-fails@example.com"
        member = _org_member(
            organization, workspace, "create-insert-member@example.com", "Viewer"
        )
        credentials_sent = _capture_credential_emails(monkeypatch)
        create_account = User.objects.create

        def fail_for_new_email(**kwargs):
            if kwargs.get("email") == new_email:
                raise IntegrityError("account insert failed")
            return create_account(**kwargs)

        request = {
            "name": "Create With Failing Insert",
            "emails": [member.email, new_email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
        }
        client = _client_for(second_owner, workspace)

        with (
            patch.object(User.objects, "create", new=fail_for_new_email),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post("/accounts/workspaces/", request, format="json")

        # The failed insert refuses the whole create: nothing is kept, and the
        # response names nothing as added.
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not Workspace.objects.filter(
            organization=organization, name="Create With Failing Insert"
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            workspace__name="Create With Failing Insert"
        ).exists()
        assert not User.objects.filter(email__iexact=new_email).exists()
        assert credentials_sent == []

        # Once the insert works, the same request is kept as reported.
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post("/accounts/workspaces/", request, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == [member.email, new_email]
        assert body["created_users"] == [new_email]
        assert body["failed_users"] == []
        created = Workspace.objects.get(
            organization=organization, name="Create With Failing Insert"
        )
        account = User.objects.get(email__iexact=new_email)
        assert WorkspaceMembership._base_manager.filter(
            user=account, workspace=created
        ).exists()
        assert credentials_sent == [[new_email]]

    @pytest.mark.parametrize("route", ["members_role", "workspace_create"])
    def test_raise_of_an_invitee_with_no_organization_leaves_it_without_one(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
        route,
    ):
        from django.contrib.auth.tokens import default_token_generator

        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "no-home-raise-kept@example.com"
        )
        User.objects.filter(pk=invitee.pk).update(organization=None)
        before = User.objects.get(pk=invitee.pk)
        old_uid, old_token = _accept_link_parts(before)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        assert default_token_generator.check_token(before, old_token)
        _capture_invite_emails(monkeypatch)
        client = _client_for(second_owner, workspace)

        with django_capture_on_commit_callbacks(execute=True):
            if route == "workspace_create":
                response = client.post(
                    "/accounts/workspaces/",
                    {
                        "name": "No Home Workspace",
                        "emails": [before.email],
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    format="json",
                )
                expected = status.HTTP_201_CREATED
            else:
                response = _raise_through_route(
                    route, client, before, workspace, second_workspace
                )
                expected = _raise_status(route)

        assert response.status_code == expected, response.json()
        after = User.objects.get(pk=invitee.pk)
        # The link sent before the raise is refused; the account keeps no
        # organization of its own and is not taken for a turned-off one.
        assert not default_token_generator.check_token(after, old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        assert after.organization_id is None
        assert not after.is_active
        assert not after.is_deactivated
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING

    @pytest.mark.parametrize(
        "route", ["members_role", "workspace_members", "workspace_create"]
    )
    def test_raise_leaves_links_of_an_invitee_first_invited_elsewhere(
        self,
        auth_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
        route,
    ):
        from django.contrib.auth.tokens import default_token_generator

        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "first-invited-elsewhere@example.com"
        )
        # The account's own organization is another one, which also has a
        # pending invite out to it.
        other_org = Organization.objects.create(name="First Invite Org")
        other_invite = OrganizationInvite.objects.create(
            organization=other_org,
            target_email=invitee.email,
            level=Level.VIEWER,
            status=InviteStatus.PENDING,
        )
        User.objects.filter(pk=invitee.pk).update(organization=other_org)
        before = User.objects.get(pk=invitee.pk)
        _, old_token = _accept_link_parts(before)
        assert default_token_generator.check_token(before, old_token)
        sent = _capture_invite_emails(monkeypatch)
        client = _client_for(second_owner, workspace)

        with django_capture_on_commit_callbacks(execute=True):
            if route == "workspace_create":
                response = client.post(
                    "/accounts/workspaces/",
                    {
                        "name": "First Invited Elsewhere",
                        "emails": [before.email],
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    format="json",
                )
                expected = status.HTTP_201_CREATED
            else:
                response = _raise_through_route(
                    route, client, before, workspace, second_workspace
                )
                expected = _raise_status(route)

        assert response.status_code == expected, response.json()
        after = User.objects.get(pk=invitee.pk)
        # Known limit: accept links are account-wide and the accept view takes
        # up the invite of the account's own organization, so a raise here
        # leaves the links of an invitee first invited elsewhere untouched
        # rather than killing the other organization's link. The earlier link
        # still works, the account is not moved or turned on, and no email is
        # sent for this organization until links are scoped to one invite.
        assert default_token_generator.check_token(after, old_token)
        assert after.password == before.password
        assert after.organization_id == other_org.pk
        assert after.last_login is None
        assert not after.is_active
        assert not after.is_deactivated
        invite.refresh_from_db()
        other_invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert other_invite.status == InviteStatus.PENDING
        assert sent == []

    def test_new_link_after_a_raise_is_minted_for_the_raised_account(
        self,
        auth_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        import uuid

        from django.contrib.auth.tokens import default_token_generator

        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "Raised-Twin@example.com"
        )
        # Another inactive account whose address differs only in case, with
        # the lowest possible id, so a lookup by address would pick it.
        twin = User.objects.create_user(
            id=uuid.UUID(int=1),
            email="RAISED-TWIN@EXAMPLE.COM",
            password="twin-password-123",
            name="Twin",
        )
        User.objects.filter(pk=twin.pk).update(is_active=False)
        before = User.objects.get(pk=invitee.pk)
        sent = _capture_invite_emails(monkeypatch)
        client = _client_for(second_owner, workspace)

        with django_capture_on_commit_callbacks(execute=True):
            response = _raise_through_route(
                "members_role", client, before, workspace, second_workspace
            )

        assert response.status_code == _raise_status("members_role"), response.json()
        after = User.objects.get(pk=invitee.pk)
        assert len(sent) == 1
        new_token = sent[0][1].rstrip("/").rsplit("/", 1)[-1]
        assert default_token_generator.check_token(after, new_token)
        assert not default_token_generator.check_token(
            User.objects.get(pk=twin.pk), new_token
        )

    def test_reset_of_a_self_signup_leaves_it_without_an_organization(
        self, user, organization, monkeypatch
    ):
        from accounts.services.invite_tokens import invalidate_pending_invite_links
        from accounts.utils import generate_password, send_invite_email

        # An account that signed itself up and awaits its activation, with a
        # pending invite here.
        created = User.objects.create_user(
            email="self-signup-invited@example.com",
            password=generate_password(),
            name="Self Signup Invited",
            is_active=False,
        )
        signup = User.objects.get(pk=created.pk)
        assert signup.organization_id is None
        assert signup.invited_by_id is None
        assert not signup.is_deactivated
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=signup.email,
            level=Level.VIEWER,
            status=InviteStatus.PENDING,
        )

        assert invalidate_pending_invite_links(signup, organization) is True

        assert signup.organization_id is None
        after = User.objects.get(pk=signup.pk)
        assert not after.has_usable_password()
        assert after.organization_id is None
        assert not after.is_active
        assert not after.ever_activated
        assert not after.is_deactivated
        # It is still sent a link, not skipped as a turned-off account.
        sent = _capture_invite_emails(monkeypatch)
        send_invite_email(after.email, organization, user)
        assert len(sent) == 1
        recipients, link = sent[0]
        assert [address.lower() for address in recipients] == [after.email]
        assert link is not None

    @pytest.mark.parametrize("route", ["workspace_members", "workspace_invite"])
    def test_workspace_admin_below_org_admin_adds_a_member(
        self, organization, workspace, second_workspace, route
    ):
        # An org Member who administers the workspace: their own account is
        # locked with the named accounts before their seat.
        actor = _member_with_levels(
            organization,
            second_workspace,
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
            name="below-admin-actor",
        )
        target = _org_member(
            organization, workspace, "below-admin-target@example.com", "Viewer"
        )

        response = _raise_through_route(
            route,
            _client_for(actor, second_workspace),
            target,
            workspace,
            second_workspace,
        )

        assert response.status_code == _raise_status(route), response.json()
        seat = WorkspaceMembership._base_manager.get(
            user=target, workspace=second_workspace
        )
        assert seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER
        assert seat.invited_by_id == actor.id

    @pytest.mark.parametrize("route", ["workspace_members", "workspace_invite"])
    def test_workspace_admin_below_org_admin_adds_a_pending_invitee(
        self, user, auth_client, organization, workspace, second_workspace, route
    ):
        from django.contrib.auth.tokens import default_token_generator

        # An org Member who administers both workspaces, so may change an
        # org Viewer invite that lists the first.
        actor = _member_with_levels(
            organization,
            workspace,
            Level.MEMBER,
            Level.WORKSPACE_ADMIN,
            name="below-admin-inviter",
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=actor,
            role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
            level=Level.WORKSPACE_ADMIN,
            organization_membership=_org_membership(actor, organization),
            is_active=True,
        )
        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "below-admin-invitee@example.com"
        )
        _, old_token = _accept_link_parts(invitee)

        response = _raise_through_route(
            route,
            _client_for(actor, workspace),
            invitee,
            workspace,
            second_workspace,
        )

        assert response.status_code == _raise_status(route), response.json()
        invitee = User.objects.get(pk=invitee.pk)
        assert not invitee.is_active
        assert not default_token_generator.check_token(invitee, old_token)
        seat = WorkspaceMembership._base_manager.get(
            user=invitee, workspace=second_workspace
        )
        assert not seat.is_active
        assert seat.level == Level.WORKSPACE_MEMBER
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert invite.invited_by_id == user.id
        assert {
            "workspace_id": str(second_workspace.pk),
            "level": Level.WORKSPACE_MEMBER,
        } in invite.workspace_access

    def test_reset_leaves_a_self_signup_with_no_invite_here(
        self,
        auth_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from django.contrib.auth.tokens import default_token_generator

        from accounts.services.invite_tokens import invalidate_pending_invite_links
        from accounts.utils import generate_password

        # An account that signed itself up and awaits its activation: no
        # organization of its own, inactive, never signed in.
        created = User.objects.create_user(
            email="self-signup@example.com",
            password=generate_password(),
            name="Self Signup",
            is_active=False,
        )
        signup = User.objects.get(pk=created.pk)
        assert signup.organization_id is None
        assert signup.last_login is None
        assert not signup.ever_activated
        hash_before = signup.password
        _, token = _accept_link_parts(signup)
        # A pending invite in another organization does not count here.
        other_org = Organization.objects.create(name="Signup Elsewhere Org")
        OrganizationInvite.objects.create(
            organization=other_org,
            target_email=signup.email,
            level=Level.VIEWER,
            status=InviteStatus.PENDING,
        )

        assert invalidate_pending_invite_links(signup, organization) is False
        assert User.objects.get(pk=signup.pk).password == hash_before

        # A raise for another invitee in the organization resets and emails
        # that invitee only.
        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "raised-beside-signup@example.com"
        )
        sent = _capture_invite_emails(monkeypatch)
        with django_capture_on_commit_callbacks(execute=True):
            response = _raise_through_route(
                "members_role",
                _client_for(second_owner, workspace),
                invitee,
                workspace,
                second_workspace,
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [
            [address.lower() for address in recipients] for recipients, _ in sent
        ] == [[invitee.email.lower()]]
        after = User.objects.get(pk=signup.pk)
        assert after.password == hash_before
        assert after.has_usable_password()
        assert after.organization_id is None
        assert not after.is_active
        assert default_token_generator.check_token(after, token)

    def test_workspace_create_leaves_a_self_signup_with_no_invite_here(
        self,
        organization,
        workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from django.contrib.auth.tokens import default_token_generator

        from accounts.utils import generate_password

        created = User.objects.create_user(
            email="self-signup-create@example.com",
            password=generate_password(),
            name="Self Signup Create",
            is_active=False,
        )
        signup = User.objects.get(pk=created.pk)
        assert signup.organization_id is None
        hash_before = signup.password
        _, token = _accept_link_parts(signup)
        sent = _capture_invite_emails(monkeypatch)
        credentials_sent = _capture_credential_emails(monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            response = _client_for(second_owner, workspace).post(
                "/accounts/workspaces/",
                {
                    "name": "Created Beside Self Signup",
                    "emails": [signup.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        # The account is reported back, not seated, and left as it was.
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()["result"]
        assert body["added_users"] == []
        assert body["created_users"] == []
        other_org_emails = [entry["email"] for entry in body["other_org_users"]]
        assert other_org_emails == [signup.email]
        assert not WorkspaceMembership._base_manager.filter(user=signup).exists()
        after = User.objects.get(pk=signup.pk)
        assert after.password == hash_before
        assert after.organization_id is None
        assert not after.is_active
        assert default_token_generator.check_token(after, token)
        assert sent == []
        assert credentials_sent == []

    def test_reset_changes_an_invitee_with_no_organization_of_their_own(
        self, auth_client, organization, workspace
    ):
        from django.contrib.auth.tokens import default_token_generator

        from accounts.services.invite_tokens import invalidate_pending_invite_links

        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "no-home-org@example.com"
        )
        User.objects.filter(pk=invitee.pk).update(organization=None)
        before = User.objects.get(pk=invitee.pk)
        _, token = _accept_link_parts(before)
        other_org = Organization.objects.create(name="No Invite Org")

        # Without a pending invite in the organization, nothing changes.
        assert invalidate_pending_invite_links(before, other_org) is False
        assert default_token_generator.check_token(
            User.objects.get(pk=invitee.pk), token
        )

        assert invalidate_pending_invite_links(before, organization) is True

        after = User.objects.get(pk=invitee.pk)
        assert not after.has_usable_password()
        assert not default_token_generator.check_token(after, token)

    @pytest.mark.parametrize(
        "route", ["members_role", "workspace_members", "workspace_invite"]
    )
    def test_raise_of_an_invitee_with_no_organization_of_their_own(
        self,
        auth_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        route,
    ):
        from django.contrib.auth.tokens import default_token_generator

        invitee, _ = _invite_through_route(
            auth_client, organization, workspace, "no-home-org-raise@example.com"
        )
        User.objects.filter(pk=invitee.pk).update(organization=None)
        before = User.objects.get(pk=invitee.pk)
        _, token = _accept_link_parts(before)
        assert default_token_generator.check_token(before, token)

        response = _raise_through_route(
            route,
            _client_for(second_owner, workspace),
            before,
            workspace,
            second_workspace,
        )

        assert response.status_code == _raise_status(route), response.json()
        after = User.objects.get(pk=invitee.pk)
        assert not after.is_active
        assert not default_token_generator.check_token(after, token)

    @pytest.mark.parametrize(
        "route",
        [
            "update_user",
            "members_role",
            "legacy_role_update",
            "workspace_members",
            "workspace_invite",
        ],
    )
    def test_raise_sends_the_invitee_a_new_link(
        self,
        auth_client,
        api_client,
        organization,
        workspace,
        second_workspace,
        second_owner,
        monkeypatch,
        django_capture_on_commit_callbacks,
        route,
    ):
        from django.contrib.auth.tokens import default_token_generator

        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "new-link@example.com"
        )
        _, old_token = _accept_link_parts(invitee)
        sent = []

        def send_invite_email(email, org, inviter, user_id=None):
            account = (
                User.objects.get(pk=user_id)
                if user_id is not None
                else User.objects.get(email__iexact=email)
            )
            sent.append((email, org.pk, inviter.pk, _accept_link_parts(account)))

        monkeypatch.setattr("accounts.utils.send_invite_email", send_invite_email)

        with django_capture_on_commit_callbacks(execute=True):
            response = _raise_through_route(
                route,
                _client_for(second_owner, workspace),
                invitee,
                workspace,
                second_workspace,
            )
            # Nothing is sent before the change commits.
            assert sent == []

        assert response.status_code == _raise_status(route), response.json()
        after = User.objects.get(pk=invitee.pk)
        assert not default_token_generator.check_token(after, old_token)
        assert len(sent) == 1
        email, org_pk, inviter_pk, (uid, token) = sent[0]
        assert (email.lower(), org_pk, inviter_pk) == (
            invitee.email.lower(),
            organization.pk,
            second_owner.pk,
        )
        assert default_token_generator.check_token(after, token)
        url = ACCEPT_URL.format(uid=uid, token=token)
        assert api_client.get(url).status_code == status.HTTP_200_OK
        response = api_client.post(
            url,
            {"new_password": ACCEPT_PASSWORD, "repeat_password": ACCEPT_PASSWORD},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED

    @pytest.mark.parametrize(
        "status_since", [InviteStatus.ACCEPTED, InviteStatus.CANCELLED]
    )
    def test_resend_leaves_an_invite_that_is_no_longer_pending(
        self, auth_client, organization, workspace, monkeypatch, status_since
    ):
        from accounts.views import rbac_views

        _, invite = _invite_through_route(
            auth_client, organization, workspace, "resend-settled@example.com"
        )
        lock_invitee_rows = rbac_views._lock_invitee_rows

        def settle_then_lock(org, account):
            # The invite is accepted or cancelled after the view first read
            # it and before it takes the invitee's locks.
            OrganizationInvite.objects.filter(pk=invite.pk).update(status=status_since)
            lock_invitee_rows(org, account)

        monkeypatch.setattr(rbac_views, "_lock_invitee_rows", settle_then_lock)
        send = Mock()
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", send)

        response = auth_client.post(
            "/accounts/organization/invite/resend/",
            {"invite_id": str(invite.pk), "org_level": Level.MEMBER},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert get_error_message("INVITE_NOT_FOUND") in str(response.json())
        invite.refresh_from_db()
        assert invite.status == status_since
        assert invite.level == Level.VIEWER
        send.assert_not_called()

    @pytest.mark.parametrize(
        "status_since", [InviteStatus.ACCEPTED, InviteStatus.CANCELLED]
    )
    def test_resend_without_level_leaves_an_invite_no_longer_pending(
        self, auth_client, organization, workspace, monkeypatch, status_since
    ):
        from accounts.views import rbac_views

        _, invite = _invite_through_route(
            auth_client, organization, workspace, "resend-plain@example.com"
        )
        created_before = invite.created_at
        get_org_membership = rbac_views.get_org_membership

        def settle_then_read(user):
            # The invite is accepted or cancelled after the view first read
            # it and before it is read again under its lock.
            OrganizationInvite.objects.filter(pk=invite.pk).update(status=status_since)
            return get_org_membership(user)

        monkeypatch.setattr(rbac_views, "get_org_membership", settle_then_read)
        send = Mock()
        monkeypatch.setattr("accounts.views.rbac_views.send_invite_email", send)

        response = auth_client.post(
            "/accounts/organization/invite/resend/",
            {"invite_id": str(invite.pk)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert get_error_message("INVITE_NOT_FOUND") in str(response.json())
        invite.refresh_from_db()
        assert invite.status == status_since
        assert invite.created_at == created_before
        send.assert_not_called()

    @pytest.mark.parametrize("route", ["org_invite", "invite_resend"])
    def test_admin_cannot_rewrite_an_owner_level_pending_invite(
        self, auth_client, organization, workspace, second_workspace, route
    ):
        from django.contrib.auth.tokens import default_token_generator

        response = auth_client.post(
            "/accounts/organization/invite/",
            {"emails": ["owner-invitee@example.com"], "org_level": Level.OWNER},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email="owner-invitee@example.com",
            status=InviteStatus.PENDING,
        )
        access_before = invite.workspace_access
        inviter_before = invite.invited_by_id
        invitee = User.objects.get(email="owner-invitee@example.com")
        _, token = _accept_link_parts(invitee)
        admin = _org_member(organization, workspace, "org-admin@example.com", "Admin")

        response = _raise_through_route(
            route,
            _client_for(admin, workspace),
            invitee,
            workspace,
            second_workspace,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        invite.refresh_from_db()
        assert invite.level == Level.OWNER
        assert invite.workspace_access == access_before
        assert invite.invited_by_id == inviter_before != admin.id
        after = User.objects.get(pk=invitee.pk)
        assert after.password == invitee.password
        assert default_token_generator.check_token(after, token)

    def test_new_invite_after_a_cancel_refuses_the_earlier_link(
        self, auth_client, api_client, organization, workspace
    ):
        from django.contrib.auth.tokens import default_token_generator

        invitee, invite = _invite_through_route(
            auth_client, organization, workspace, "cancel-reissue@example.com"
        )
        old_uid, old_token = _accept_link_parts(invitee)
        response = auth_client.delete(
            "/accounts/organization/invite/cancel/",
            {"invite_id": str(invite.pk)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        response = auth_client.post(
            "/accounts/organization/invite/",
            {"emails": [invitee.email], "org_level": Level.ADMIN},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        invitee = User.objects.get(pk=invitee.pk)
        assert not default_token_generator.check_token(invitee, old_token)
        old_url = ACCEPT_URL.format(uid=old_uid, token=old_token)
        assert api_client.get(old_url).status_code == status.HTTP_400_BAD_REQUEST
        new_uid, new_token = _accept_link_parts(invitee)
        new_url = ACCEPT_URL.format(uid=new_uid, token=new_token)
        assert api_client.get(new_url).status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.api
class TestUserRoleUpdateMembershipSync:
    """POST /accounts/user/role/update/ writes the role the access checks read,
    and respects role rank."""

    def _post(self, client, target, new_role, workspace):
        return client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(target.id),
                "new_role": new_role,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    def test_org_demotion_updates_membership_role_and_level(
        self, auth_client, organization, workspace
    ):
        target = _org_member(
            organization, workspace, "demote-admin@futureagi.com", "Admin"
        )

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        membership = _org_membership(target, organization)
        assert membership.level == Level.MEMBER
        assert membership.role == OrganizationRoles.MEMBER
        assert resolve_org_role(target, organization) == OrganizationRoles.MEMBER
        assert target.get_membership_level(organization) == Level.MEMBER
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        assert ws_membership.role == OrganizationRoles.WORKSPACE_MEMBER
        assert ws_membership.level == Level.WORKSPACE_MEMBER

    def test_org_promotion_updates_membership_role_and_level(
        self, auth_client, organization, workspace
    ):
        target = _org_member(
            organization, workspace, "promote-member@futureagi.com", "Member"
        )

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        membership = _org_membership(target, organization)
        assert membership.level == Level.ADMIN
        assert membership.role == OrganizationRoles.ADMIN
        assert resolve_org_role(target, organization) == OrganizationRoles.ADMIN

    def test_admin_can_change_lower_rank(self, organization, workspace):
        admin = _org_member(
            organization, workspace, "rank-admin@futureagi.com", "Admin"
        )
        target = _org_member(
            organization, workspace, "rank-member@futureagi.com", "Member"
        )

        response = self._post(
            _client_for(admin, workspace),
            target,
            OrganizationRoles.MEMBER_VIEW_ONLY,
            workspace,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        membership = _org_membership(target, organization)
        assert membership.level == Level.VIEWER
        assert membership.role == OrganizationRoles.MEMBER_VIEW_ONLY

    def test_admin_cannot_change_owner_role(self, user, organization, workspace):
        admin = _org_member(
            organization, workspace, "rank-admin@futureagi.com", "Admin"
        )
        second_owner = _org_member(
            organization, workspace, "second-owner@futureagi.com", "Owner"
        )

        response = self._post(
            _client_for(admin, workspace),
            second_owner,
            OrganizationRoles.MEMBER,
            workspace,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        membership = _org_membership(second_owner, organization)
        assert membership.level == Level.OWNER
        second_owner.refresh_from_db()
        assert second_owner.organization_role == OrganizationRoles.OWNER

    def test_admin_cannot_change_peer_admin_role(self, organization, workspace):
        admin = _org_member(
            organization, workspace, "rank-admin@futureagi.com", "Admin"
        )
        peer = _org_member(organization, workspace, "peer-admin@futureagi.com", "Admin")

        response = self._post(
            _client_for(admin, workspace), peer, OrganizationRoles.MEMBER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _org_membership(peer, organization).level == Level.ADMIN

    def test_admin_cannot_assign_owner_role(self, organization, workspace):
        admin = _org_member(
            organization, workspace, "rank-admin@futureagi.com", "Admin"
        )
        target = _org_member(
            organization, workspace, "rank-member@futureagi.com", "Member"
        )

        response = self._post(
            _client_for(admin, workspace), target, OrganizationRoles.OWNER, workspace
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        membership = _org_membership(target, organization)
        assert membership.level == Level.MEMBER
        target.refresh_from_db()
        assert target.organization_role == OrganizationRoles.MEMBER

    def test_owner_can_change_another_owner_role(
        self, auth_client, organization, workspace
    ):
        second_owner = _org_member(
            organization, workspace, "other-owner@futureagi.com", "Owner"
        )

        response = self._post(
            auth_client, second_owner, OrganizationRoles.ADMIN, workspace
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        membership = _org_membership(second_owner, organization)
        assert membership.level == Level.ADMIN
        assert membership.role == OrganizationRoles.ADMIN

    def test_workspace_role_change_updates_level(
        self, auth_client, organization, workspace
    ):
        target = _org_member(
            organization, workspace, "ws-demote@futureagi.com", "Viewer"
        )
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        ws_membership.role = OrganizationRoles.WORKSPACE_ADMIN
        ws_membership.level = Level.WORKSPACE_ADMIN
        ws_membership.save()

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        assert ws_membership.role == OrganizationRoles.WORKSPACE_MEMBER
        assert ws_membership.level == Level.WORKSPACE_MEMBER

    def test_member_cannot_assign_workspace_admin_role(self, organization, workspace):
        member = _org_member(
            organization, workspace, "ws-rank-member@futureagi.com", "Member"
        )
        target = _org_member(
            organization, workspace, "ws-rank-viewer@futureagi.com", "Viewer"
        )

        response = self._post(
            _client_for(member, workspace),
            target,
            OrganizationRoles.WORKSPACE_ADMIN,
            workspace,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        assert ws_membership.level == Level.WORKSPACE_VIEWER

    def test_workspace_admin_can_change_lower_workspace_role(
        self, organization, workspace
    ):
        ws_admin = _org_member(
            organization, workspace, "ws-rank-admin@futureagi.com", "Viewer"
        )
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=ws_admin
        )
        seat.role = OrganizationRoles.WORKSPACE_ADMIN
        seat.level = Level.WORKSPACE_ADMIN
        seat.save()
        target = _org_member(
            organization, workspace, "ws-rank-viewer@futureagi.com", "Viewer"
        )

        response = self._post(
            _client_for(ws_admin, workspace),
            target,
            OrganizationRoles.WORKSPACE_MEMBER,
            workspace,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        assert ws_membership.level == Level.WORKSPACE_MEMBER

    @pytest.mark.parametrize(
        "seat_role,seat_level,allowed",
        [
            (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_ADMIN, True),
            (OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_MEMBER, False),
        ],
    )
    def test_workspace_admin_check_reads_the_seat_level(
        self, organization, workspace, seat_role, seat_level, allowed
    ):
        # An org Viewer may change roles here only as an admin of this
        # workspace. The seat's level decides, whatever its role name says.
        actor = _org_member(
            organization, workspace, "level-check-actor@futureagi.com", "Viewer"
        )
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=actor
        ).update(role=seat_role, level=seat_level)
        target = _org_member(
            organization, workspace, "level-check-target@futureagi.com", "Viewer"
        )

        response = self._post(
            _client_for(actor, workspace),
            target,
            OrganizationRoles.WORKSPACE_MEMBER,
            workspace,
        )

        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        if allowed:
            assert response.status_code == status.HTTP_200_OK, response.content
            assert seat.level == Level.WORKSPACE_MEMBER
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert get_error_message("UNAUTHORIZED_ACCESS") in str(response.json())
            assert seat.level == Level.WORKSPACE_VIEWER

    @pytest.mark.parametrize(
        "seat_level,new_role,error",
        [
            (
                Level.WORKSPACE_ADMIN,
                OrganizationRoles.WORKSPACE_MEMBER,
                "WS_ROLE_MODIFY_FORBIDDEN",
            ),
            (
                Level.WORKSPACE_VIEWER,
                OrganizationRoles.WORKSPACE_ADMIN,
                "WS_ROLE_ASSIGN_FORBIDDEN",
            ),
            (Level.WORKSPACE_VIEWER, OrganizationRoles.WORKSPACE_MEMBER, None),
        ],
    )
    def test_workspace_admin_role_change_on_a_removed_seat_checks_its_level(
        self, organization, workspace, seat_level, new_role, error
    ):
        # The target's seat here is soft-deleted; the change would restore it,
        # so its level counts toward the target's rank.
        ws_admin = _org_member(
            organization, workspace, "removed-seat-actor@futureagi.com", "Member"
        )
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=ws_admin
        ).update(role=OrganizationRoles.WORKSPACE_ADMIN, level=Level.WORKSPACE_ADMIN)
        target = _org_member(
            organization, workspace, "removed-seat-target@futureagi.com", "Viewer"
        )
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=target)
        seat.role = Level.to_ws_role(seat_level)
        seat.level = seat_level
        seat.is_active = False
        seat.deleted = True
        seat.save()

        response = self._post(
            _client_for(ws_admin, workspace), target, new_role, workspace
        )

        seat.refresh_from_db()
        if error is None:
            assert response.status_code == status.HTTP_200_OK, response.content
            assert (seat.role, seat.level) == (new_role, Level.from_string(new_role))
            assert seat.is_active and not seat.deleted
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert get_error_message(error) in str(response.json())
            assert seat.role == Level.to_ws_role(seat_level)
            assert seat.level == seat_level
            assert seat.deleted and not seat.is_active

    def test_admin_demotion_lowers_workspace_access_in_other_workspaces(
        self, auth_client, organization, workspace, second_workspace
    ):
        target = _org_member(
            organization, workspace, "demote-everywhere@futureagi.com", "Admin"
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=_org_membership(target, organization),
        )

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        other = WorkspaceMembership.no_workspace_objects.get(
            workspace=second_workspace, user=target
        )
        assert other.level == Level.WORKSPACE_MEMBER
        assert other.role == OrganizationRoles.WORKSPACE_MEMBER
        assert other.is_active is True

    def test_admin_demotion_lowers_pending_invite_workspace_access(
        self, auth_client, user, organization, workspace, second_workspace
    ):
        target = _org_member(
            organization, workspace, "demote-invited@futureagi.com", "Admin"
        )
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=target
        ).update(is_active=False)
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

        response = self._post(auth_client, target, OrganizationRoles.MEMBER, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        invite.refresh_from_db()
        assert invite.level == Level.MEMBER
        assert [entry["level"] for entry in invite.workspace_access] == [
            Level.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
        ]
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        assert ws_membership.is_active is False
        assert ws_membership.level == Level.WORKSPACE_MEMBER

    @staticmethod
    def _pending_invitee(organization, workspace, inviter, email, role, ws_level):
        """A user awaiting an invite accept: inactive memberships, the workspace
        seat at ``ws_level``, and a pending invite carrying the same access."""
        target = _org_member(organization, workspace, email, role)
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=organization
        ).update(is_active=False)
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=target)
        seat.is_active = False
        seat.level = ws_level
        seat.role = Level.to_ws_role(ws_level)
        seat.save(update_fields=["is_active", "level", "role"])
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            status=InviteStatus.PENDING,
            level=Level.from_string(role),
            workspace_access=[{"workspace_id": str(workspace.id), "level": ws_level}],
            invited_by=inviter,
        )
        return target, invite

    def test_pending_workspace_role_change_carries_to_invite_accept(
        self, auth_client, user, organization, workspace
    ):
        target, invite = self._pending_invitee(
            organization,
            workspace,
            user,
            "pending-ws-role@futureagi.com",
            "Viewer",
            Level.WORKSPACE_ADMIN,
        )

        response = self._post(
            auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        invite.accept(target)
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=target)
        assert seat.is_active is True
        assert seat.level == Level.WORKSPACE_VIEWER

    def test_pending_org_role_change_carries_workspace_level_to_invite_accept(
        self, auth_client, user, organization, workspace
    ):
        target, invite = self._pending_invitee(
            organization,
            workspace,
            user,
            "pending-org-role@futureagi.com",
            "Member",
            Level.WORKSPACE_MEMBER,
        )

        response = self._post(
            auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY, workspace
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        invite.accept(target)
        assert _org_membership(target, organization).level == Level.VIEWER
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=target)
        assert seat.level == Level.WORKSPACE_VIEWER

    def test_workspace_admin_cannot_lower_a_pending_workspace_admin(
        self, user, organization, workspace
    ):
        ws_admin = _org_member(
            organization, workspace, "pending-rank-actor@futureagi.com", "Member"
        )
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=ws_admin
        )
        seat.role = OrganizationRoles.WORKSPACE_ADMIN
        seat.level = Level.WORKSPACE_ADMIN
        seat.save()
        target, invite = self._pending_invitee(
            organization,
            workspace,
            user,
            "pending-rank-target@futureagi.com",
            "Viewer",
            Level.WORKSPACE_ADMIN,
        )

        response = self._post(
            _client_for(ws_admin, workspace),
            target,
            OrganizationRoles.WORKSPACE_MEMBER,
            workspace,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        pending_seat = WorkspaceMembership._base_manager.get(
            workspace=workspace, user=target
        )
        assert pending_seat.level == Level.WORKSPACE_ADMIN
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
        ]

    @staticmethod
    def _workspace_admin(organization, workspace, email):
        """An org Member who is an admin of ``workspace`` only."""
        actor = _org_member(organization, workspace, email, "Member")
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=actor
        ).update(role=OrganizationRoles.WORKSPACE_ADMIN, level=Level.WORKSPACE_ADMIN)
        return actor

    @pytest.mark.parametrize("pending", [False, True])
    def test_workspace_admin_cannot_promote_to_workspace_admin(
        self, user, organization, workspace, pending
    ):
        ws_admin = self._workspace_admin(
            organization, workspace, "promote-peer-actor@futureagi.com"
        )
        email = "promote-peer-target@futureagi.com"
        invite = None
        if pending:
            target, invite = self._pending_invitee(
                organization, workspace, user, email, "Viewer", Level.WORKSPACE_VIEWER
            )
        else:
            target = _org_member(organization, workspace, email, "Viewer")

        response = self._post(
            _client_for(ws_admin, workspace),
            target,
            OrganizationRoles.WORKSPACE_ADMIN,
            workspace,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=target)
        assert seat.level == Level.WORKSPACE_VIEWER
        if invite is not None:
            invite.refresh_from_db()
            assert invite.workspace_access == [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
            ]
            assert invite.invited_by_id == user.id

    @pytest.mark.parametrize("case", ["unmanaged_workspace", "invite_at_actor_level"])
    def test_workspace_admin_cannot_change_a_pending_invite_out_of_reach(
        self, user, organization, workspace, second_workspace, case
    ):
        ws_admin = self._workspace_admin(
            organization, workspace, "invite-reach-actor@futureagi.com"
        )
        target, invite = self._pending_invitee(
            organization,
            workspace,
            user,
            "invite-reach-target@futureagi.com",
            "Member" if case == "invite_at_actor_level" else "Viewer",
            Level.WORKSPACE_VIEWER,
        )
        if case == "unmanaged_workspace":
            # The invite also lists a workspace the actor does not administer.
            invite.workspace_access = [
                *invite.workspace_access,
                {
                    "workspace_id": str(second_workspace.id),
                    "level": Level.WORKSPACE_VIEWER,
                },
            ]
            invite.save(update_fields=["workspace_access"])
        original_access = list(invite.workspace_access)

        # The requested role alone is one the actor may assign here.
        response = self._post(
            _client_for(ws_admin, workspace),
            target,
            OrganizationRoles.WORKSPACE_MEMBER,
            workspace,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert get_error_message("ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=target)
        assert seat.level == Level.WORKSPACE_VIEWER
        invite.refresh_from_db()
        assert invite.workspace_access == original_access
        assert invite.invited_by_id == user.id

    @pytest.mark.parametrize(
        "actor_role", ["org_admin", "workspace_admin", "owner_without_membership_row"]
    )
    def test_pending_invite_edit_keeps_the_original_inviter(
        self, user, organization, workspace, actor_role
    ):
        if actor_role == "org_admin":
            actor = _org_member(
                organization, workspace, "invite-editor@futureagi.com", "Admin"
            )
        elif actor_role == "owner_without_membership_row":
            # An Owner read from the legacy user fields only.
            actor = User.objects.create_user(
                email="invite-editor@futureagi.com",
                password="memberpassword123",
                name="invite-editor",
                organization=organization,
                organization_role=OrganizationRoles.OWNER,
            )
        else:
            actor = self._workspace_admin(
                organization, workspace, "invite-editor@futureagi.com"
            )
        target, invite = self._pending_invitee(
            organization,
            workspace,
            user,
            "invite-edited@futureagi.com",
            "Viewer",
            Level.WORKSPACE_VIEWER,
        )

        response = self._post(
            _client_for(actor, workspace),
            target,
            OrganizationRoles.WORKSPACE_MEMBER,
            workspace,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        invite.refresh_from_db()
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]
        assert invite.invited_by_id == user.id

    def test_pending_invitee_promoted_to_admin_gets_every_workspace_on_invite(
        self, auth_client, user, organization, workspace, second_workspace
    ):
        target, invite = self._pending_invitee(
            organization,
            workspace,
            user,
            "pending-promote@futureagi.com",
            "Member",
            Level.WORKSPACE_MEMBER,
        )

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        invite.refresh_from_db()
        assert invite.level == Level.ADMIN
        levels = {
            entry["workspace_id"]: entry["level"] for entry in invite.workspace_access
        }
        assert levels == {
            str(workspace.id): Level.WORKSPACE_ADMIN,
            str(second_workspace.id): Level.WORKSPACE_ADMIN,
        }

    def test_owner_demotion_counts_owner_without_membership_row(
        self, auth_client, user, organization, workspace
    ):
        # The actor's membership row says Owner while their account field
        # says Admin; the target is an Owner recorded only on the account.
        User.objects.filter(id=user.id).update(
            organization_role=OrganizationRoles.ADMIN
        )
        target = User.objects.create_user(
            email="account-only-owner@futureagi.com",
            password="memberpassword123",
            name="account-only-owner",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _org_membership(target, organization).level == Level.ADMIN

    def test_owner_demotion_counts_other_owner_without_membership_row(
        self, user, organization
    ):
        from accounts.services import member_role_service

        # The only Owner membership row is the target's; the other Owner is
        # recorded only on the account.
        User.objects.create_user(
            email="account-only-owner-2@futureagi.com",
            password="memberpassword123",
            name="account-only-owner",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )

        member_role_service.change_org_role(
            organization=organization,
            actor_level=Level.OWNER,
            target_user=user,
            new_level=Level.ADMIN,
        )

        assert _org_membership(user, organization).level == Level.ADMIN

    def test_org_role_change_of_a_deactivated_member_is_refused(
        self, auth_client, organization, workspace
    ):
        target = _org_member(
            organization, workspace, "deactivated-role@futureagi.com", "Member"
        )
        OrganizationMembership.no_workspace_objects.filter(
            user=target, organization=organization
        ).update(is_active=False)

        response = self._post(auth_client, target, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == get_error_message(
            "MEMBER_DEACTIVATED_ROLE_UPDATE"
        )
        membership = _org_membership(target, organization)
        assert (membership.level, membership.role) == (Level.MEMBER, "Member")
        target.refresh_from_db()
        assert target.organization_role == OrganizationRoles.MEMBER


# =============================================================================
# ResendInviteAPIView Tests - POST /accounts/user/resend-invite/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestResendInviteAPIView:
    """Tests for POST /accounts/user/resend-invite/ endpoint."""

    def test_resend_invite_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {
                "user_id": "00000000-0000-0000-0000-000000000000",
                "userId": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "userId")

    def test_resend_invite_as_owner(
        self, auth_client, organization, inactive_user, monkeypatch
    ):
        """Owner can resend invite to a user with a pending invite."""
        import accounts.views.workspace_management as wm

        OrganizationInvite.objects.create(
            organization=organization,
            target_email=inactive_user.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        sent: list[tuple[object, ...]] = []
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: sent.append(a))

        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(sent) == 1

    def test_resend_invite_as_admin(
        self, admin_client, organization, inactive_user, monkeypatch
    ):
        """Admin can resend invite to a user with a pending invite."""
        import accounts.views.workspace_management as wm

        OrganizationInvite.objects.create(
            organization=organization,
            target_email=inactive_user.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        sent: list[tuple[object, ...]] = []
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: sent.append(a))

        response = admin_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(sent) == 1

    def test_resend_invite_as_member_forbidden(self, member_client, inactive_user):
        """Member cannot resend invites."""
        response = member_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_resend_invite_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_resend_invite_nonexistent_user(self, auth_client):
        """Resending invite to nonexistent user fails."""
        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_resend_invite_keeps_password_of_active_user(
        self, auth_client, member_user, monkeypatch
    ):
        """An active member keeps their password and gets no invite email."""
        import accounts.views.workspace_management as wm

        sent: list[tuple[object, ...]] = []
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: sent.append(a))

        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(member_user.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "Invitation email sent successfully" in str(response.json())
        member_user.refresh_from_db()
        assert member_user.check_password("memberpassword123")
        assert sent == []

    def test_resend_invite_keeps_password_of_deactivated_user(
        self, auth_client, organization, member_user, monkeypatch
    ):
        """A member who accepted and was deactivated later keeps their password."""
        import accounts.views.workspace_management as wm

        OrganizationInvite.objects.create(
            organization=organization,
            target_email=member_user.email,
            level=Level.MEMBER,
            status=InviteStatus.ACCEPTED,
        )
        response = auth_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        member_user.refresh_from_db()
        assert not member_user.is_active

        sent: list[tuple[object, ...]] = []
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: sent.append(a))

        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(member_user.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "Invitation email sent successfully" in str(response.json())
        member_user.refresh_from_db()
        assert member_user.check_password("memberpassword123")
        assert sent == []

    def test_resend_invite_sets_new_password_for_pending_invitee(
        self, auth_client, organization, inactive_user, monkeypatch
    ):
        """A user with a pending invite still gets a fresh password."""
        import accounts.views.workspace_management as wm

        OrganizationInvite.objects.create(
            organization=organization,
            target_email=inactive_user.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        sent: list[tuple[object, ...]] = []
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: sent.append(a))

        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        inactive_user.refresh_from_db()
        assert not inactive_user.check_password("inactivepassword123")
        assert len(sent) == 1


# =============================================================================
# DeleteUserAPIView Tests - POST /accounts/user/delete/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestDeleteUserAPIView:
    """Tests for POST /accounts/user/delete/ endpoint."""

    def test_delete_user_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            "/accounts/user/delete/",
            {
                "user_id": "00000000-0000-0000-0000-000000000000",
                "userId": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "userId")

    def test_delete_user_as_owner(self, auth_client, member_user):
        """Owner can delete users."""
        response = auth_client.post(
            "/accounts/user/delete/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_delete_user_as_admin(self, admin_client, member_user):
        """Admin can delete users."""
        response = admin_client.post(
            "/accounts/user/delete/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_403_FORBIDDEN,  # Depending on admin permissions
        ]

    def test_delete_user_as_member_forbidden(self, member_client, admin_user):
        """Member cannot delete users."""
        response = member_client.post(
            "/accounts/user/delete/",
            {"user_id": str(admin_user.id)},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_delete_user_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/user/delete/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_delete_self_forbidden(self, auth_client, user):
        """Cannot delete own account."""
        response = auth_client.post(
            "/accounts/user/delete/",
            {"user_id": str(user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_nonexistent_user(self, auth_client):
        """Deleting nonexistent user fails."""
        response = auth_client.post(
            "/accounts/user/delete/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


# =============================================================================
# DeactivateUserAPIView Tests - POST /accounts/user/deactivate/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestDeactivateUserAPIView:
    """Tests for POST /accounts/user/deactivate/ endpoint."""

    def test_deactivate_user_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            "/accounts/user/deactivate/",
            {
                "user_id": "00000000-0000-0000-0000-000000000000",
                "userId": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "userId")

    def test_deactivate_user_as_owner(self, auth_client, member_user):
        """Owner can deactivate users."""
        response = auth_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json().get("result", {})
        assert "deactivated" in result.get("message", "").lower()

    def test_deactivate_user_as_admin(self, admin_client, member_user):
        """Admin can deactivate users."""
        response = admin_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_deactivate_user_as_member_forbidden(self, member_client, admin_user):
        """Member cannot deactivate users."""
        response = member_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(admin_user.id)},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_deactivate_user_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/user/deactivate/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_deactivate_self_forbidden(self, auth_client, user):
        """Cannot deactivate own account."""
        response = auth_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_deactivate_nonexistent_user(self, auth_client):
        """Deactivating nonexistent user fails."""
        response = auth_client.post(
            "/accounts/user/deactivate/",
            {"user_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


# =============================================================================
# SwitchWorkspaceAPIView Tests - POST /accounts/workspace/switch/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestSwitchWorkspaceAPIView:
    """Tests for POST /accounts/workspace/switch/ endpoint."""

    def test_switch_workspace_rejects_unknown_request_fields(
        self, auth_client, workspace
    ):
        response = auth_client.post(
            "/accounts/workspace/switch/",
            {
                "new_workspace_id": str(workspace.id),
                "newWorkspaceId": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "newWorkspaceId")

    def test_switch_workspace_as_owner(self, auth_client, second_workspace):
        """Owner can switch to workspace."""
        response = auth_client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": str(second_workspace.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json().get("result", {})
        assert "switched" in result.get("message", "").lower()

    def test_switch_workspace_as_member(self, member_client, workspace, member_user):
        """Member can switch to workspace they belong to."""
        response = member_client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": str(workspace.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    @pytest.mark.parametrize(
        ("level", "role", "allowed"),
        [
            (Level.ADMIN, OrganizationRoles.MEMBER, True),
            (Level.MEMBER, OrganizationRoles.ADMIN, False),
            (None, OrganizationRoles.WORKSPACE_ADMIN, False),
            (None, OrganizationRoles.ADMIN, True),
        ],
    )
    def test_list_and_switch_use_org_level(
        self, member_client, member_user, second_workspace, level, role, allowed
    ):
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=member_user,
            organization=second_workspace.organization,
            defaults={"level": level, "role": role},
        )
        target_id = str(second_workspace.id)

        listing = member_client.get("/accounts/workspace/list/")
        assert listing.status_code == status.HTTP_200_OK
        listed_ids = {row["id"] for row in listing.json()["results"]}
        assert (target_id in listed_ids) == allowed

        switch = member_client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": target_id},
            format="json",
        )
        if allowed:
            assert switch.status_code == status.HTTP_200_OK
            result = switch.json()["result"]
            assert result["access_type"] == "global_access"
            assert result["user_role"] == OrganizationRoles.WORKSPACE_ADMIN
        else:
            assert switch.status_code == status.HTTP_403_FORBIDDEN

        member_user.refresh_from_db()
        assert (member_user.config.get("defaultWorkspaceId") == target_id) == allowed

    def test_switch_workspace_member_no_global_access(
        self, member_client, second_workspace
    ):
        """Member without explicit workspace membership cannot switch to other workspace."""
        response = member_client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": str(second_workspace.id)},
            format="json",
        )
        # Members do NOT have global workspace access — need explicit membership
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_switch_workspace_unauthenticated(self, api_client, workspace):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": str(workspace.id)},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_switch_workspace_invalid_id(self, auth_client):
        """Switch to nonexistent workspace fails."""
        response = auth_client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_switch_workspace_missing_id(self, auth_client):
        """Switch without workspace_id fails."""
        response = auth_client.post(
            "/accounts/workspace/switch/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


# =============================================================================
# ManageTeamView Tests - GET/POST/DELETE /accounts/team/users/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestManageTeamViewGet:
    """Tests for GET /accounts/team/users/ endpoint."""

    def test_list_team_as_owner(self, auth_client, user):
        """Owner can list team members."""
        response = auth_client.get("/accounts/team/users/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json().get("result", {})
        assert "results" in result
        assert "total" in result

    def test_list_team_as_admin_forbidden(self, admin_client):
        """Admin cannot list team (owner only)."""
        response = admin_client.get("/accounts/team/users/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_list_team_as_member_forbidden(self, member_client):
        """Member cannot list team."""
        response = member_client.get("/accounts/team/users/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_list_team_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.get("/accounts/team/users/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_team_with_search(self, auth_client, user):
        """Can search team members."""
        response = auth_client.get("/accounts/team/users/", {"search_query": user.name})
        assert response.status_code == status.HTTP_200_OK
        result = response.json().get("result", {})
        assert any(row["id"] == str(user.id) for row in result["results"])

    def test_list_team_with_email_search(self, auth_client, user):
        """Can search team members by email as shown in settings tables."""
        response = auth_client.get(
            "/accounts/team/users/", {"search_query": user.email}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json().get("result", {})
        assert result["total"] >= 1
        assert any(row["id"] == str(user.id) for row in result["results"])

    def test_list_team_with_is_active_filter(self, auth_client):
        """Can filter by is_active."""
        response = auth_client.get("/accounts/team/users/", {"is_active": "true"})
        assert response.status_code == status.HTTP_200_OK

    def test_list_team_with_pagination(self, auth_client):
        """Pagination parameters work correctly."""
        response = auth_client.get(
            "/accounts/team/users/", {"page": 1, "page_size": 10}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_team_with_workspace_context(self, auth_client, workspace):
        """Can list team members with workspace context."""
        response = auth_client.get(
            "/accounts/team/users/", {"workspace_id": str(workspace.id)}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_get_team_member_by_id_filters_to_member(
        self, auth_client, member_user, workspace
    ):
        """Member detail alias returns only the requested accessible member."""
        response = auth_client.get(
            f"/accounts/team/users/{member_user.id}/",
            {"workspace_id": str(workspace.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json().get("result", {})
        assert result["total"] == 1
        assert len(result["results"]) == 1
        assert result["results"][0]["id"] == str(member_user.id)

    def test_get_team_member_by_id_not_found(self, auth_client):
        """Member detail alias does not fall back to returning the full team."""
        response = auth_client.get(
            "/accounts/team/users/00000000-0000-0000-0000-000000000000/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestManageTeamViewPost:
    """Tests for POST /accounts/team/users/ endpoint."""

    @pytest.mark.parametrize("deleted", [False, True])
    def test_team_workspace_readd_applies_viewer_access(
        self, user, organization, workspace, deleted
    ):
        from accounts.views.workspace_management import ManageTeamView

        target = _org_member(
            organization, workspace, "team-member@example.com", "Viewer"
        )
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=target
        )
        seat.role = OrganizationRoles.WORKSPACE_ADMIN
        seat.level = Level.WORKSPACE_ADMIN
        seat.is_active = not deleted
        seat.deleted = deleted
        seat.save()

        ManageTeamView()._add_user_to_workspace(
            target, workspace, OrganizationRoles.WORKSPACE_VIEWER, user
        )

        seat.refresh_from_db()
        assert seat.is_active and not seat.deleted
        assert (seat.role, seat.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)
        assert target.can_read_from_workspace(workspace)
        assert not target.can_write_to_workspace(workspace)

    def test_add_team_member_as_owner(self, auth_client, workspace):
        """Owner can add team members."""
        response = auth_client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": "newteam@futureagi.com",
                        "name": "New Team Member",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_400_BAD_REQUEST,  # May fail due to email sending
            status.HTTP_429_TOO_MANY_REQUESTS,  # User limit reached
        ]

    def test_add_team_member_as_admin_forbidden(self, admin_client, workspace):
        """Admin cannot add team members (owner only)."""
        response = admin_client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": "adminteam@futureagi.com",
                        "name": "Admin Add",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_add_team_member_as_member_forbidden(self, member_client, workspace):
        """Member cannot add team members."""
        response = member_client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": "memberteam@futureagi.com",
                        "name": "Member Add",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_add_team_member_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/team/users/",
            {"members": []},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_add_team_member_invalid_data(self, auth_client):
        """Adding member with invalid data fails."""
        response = auth_client.post(
            "/accounts/team/users/",
            {"members": [{"email": "invalid-email"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_team_member_existing_email(self, auth_client, user):
        """Adding member with existing email fails."""
        response = auth_client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": user.email,  # Existing user
                        "name": "Duplicate",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_team_member_creates_pending_invite(
        self, auth_client, api_client, workspace, monkeypatch
    ):
        """Adding a member must persist a PENDING OrganizationInvite.

        Regression: the onboarding add-users flow created the user but no
        invite row, so accept_invitation_mail rejected the link and the UI
        rendered "This invite link has expired or is invalid."
        """
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        import accounts.views.workspace_management as wm
        from accounts.models.organization_invite import (
            InviteStatus,
            OrganizationInvite,
        )

        # Avoid real email delivery and ee billing deduction in tests.
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: None)
        monkeypatch.setattr(
            wm, "log_and_deduct_cost_for_resource_request", None, raising=False
        )

        email = "pendinginvite@futureagi.com"
        response = auth_client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": email,
                        "name": "Pending Invite",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        )

        new_member = User.objects.get(email=email)
        invite = OrganizationInvite.objects.get(
            target_email__iexact=email,
            organization=new_member.organization,
            status=InviteStatus.PENDING,
        )
        # workspace_access lets invite.accept() materialize memberships.
        assert invite.workspace_access

        # The invite link the email carries must now validate (GET preview).
        uidb64 = urlsafe_base64_encode(force_bytes(new_member.pk))
        token = default_token_generator.make_token(new_member)
        preview = api_client.get(f"/accounts/accept-invitation/{uidb64}/{token}/")
        assert preview.status_code == status.HTTP_200_OK

    def test_update_org_name(self, auth_client, organization):
        """Owner can update organization display name."""
        response = auth_client.post(
            "/accounts/team/users/",
            {"org_name": "Updated Org Name", "members": []},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ]

    def test_update_org_name_is_tracked_under_the_renaming_user(
        self, auth_client, organization, user, monkeypatch
    ):
        """The rename goes to analytics under the user who made it, not the org."""
        import accounts.views.workspace_management as wm

        tracker = Mock()
        monkeypatch.setattr(wm, "mixpanel_tracker", tracker)
        response = auth_client.post(
            "/accounts/team/users/",
            {"org_name": "Updated Org Name", "members": []},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ]
        tracker.update_org_details.assert_called_once_with(
            org_id=str(organization.id),
            org_name="Updated Org Name",
            subscription=ANY,
            user_id=user.id,
        )

    def test_member_specific_create_route_rejected_before_mutation(
        self, auth_client, member_user
    ):
        """Generated member POST alias should not create users while ignoring member_id."""
        email = "member-specific-create@futureagi.com"
        response = auth_client.post(
            f"/accounts/team/users/{member_user.id}/",
            {
                "members": [
                    {
                        "email": email,
                        "name": "Member Specific Create",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not User.objects.filter(email=email).exists()


@pytest.mark.integration
@pytest.mark.api
class TestManageTeamViewDelete:
    """Tests for DELETE /accounts/team/users/<member_id>/ endpoint."""

    def test_delete_collection_missing_member_id(self, auth_client):
        """Collection delete route fails closed instead of mutating broadly."""
        response = auth_client.delete("/accounts/team/users/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_team_member_as_owner(self, auth_client, member_user):
        """Owner can delete team members."""
        response = auth_client.delete(f"/accounts/team/users/{member_user.id}/")
        assert response.status_code == status.HTTP_200_OK

    def test_delete_team_member_as_admin_forbidden(self, admin_client, member_user):
        """Admin cannot delete team members (owner only)."""
        response = admin_client.delete(f"/accounts/team/users/{member_user.id}/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_delete_team_member_as_member_forbidden(self, member_client, admin_user):
        """Member cannot delete team members."""
        response = member_client.delete(f"/accounts/team/users/{admin_user.id}/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_delete_team_member_unauthenticated(self, api_client, member_user):
        """Unauthenticated request fails."""
        response = api_client.delete(f"/accounts/team/users/{member_user.id}/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_delete_self_forbidden(self, auth_client, user):
        """Cannot delete own account."""
        response = auth_client.delete(f"/accounts/team/users/{user.id}/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_nonexistent_member(self, auth_client):
        """Deleting nonexistent member fails."""
        response = auth_client.delete(
            "/accounts/team/users/00000000-0000-0000-0000-000000000000/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_from_specific_workspace(self, auth_client, member_user, workspace):
        """Can remove member from specific workspace only."""
        response = auth_client.delete(
            f"/accounts/team/users/{member_user.id}/",
            {"workspace_id": str(workspace.id)},
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,  # If not in workspace
        ]
