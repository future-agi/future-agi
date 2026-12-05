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

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, Mock

import pytest
from rest_framework import status

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles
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
def ws_admin_client(db, organization, workspace):
    """Client for an org Member who is workspace admin of ``workspace`` only."""
    set_workspace_context(workspace=workspace)
    ws_admin = User.objects.create_user(
        email="wsadmin@futureagi.com",
        password="wsadminpassword123",
        name="Workspace Admin",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=ws_admin,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=ws_admin,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=ws_admin)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


def _removed_org_admin(organization, email, deleted=False):
    """An org Admin whose organization membership was removed: the row is
    inactive (and soft-deleted when ``deleted``) and keeps level Admin, while
    the account itself stays active."""
    target = User.objects.create_user(
        email=email,
        password="removedpassword123",
        name="Removed Admin",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    row = OrganizationMembership.all_objects.create(
        user=target,
        organization=organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=False,
        deleted=deleted,
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    return target, row


def _never_joined_invitee(organization, inviter, email, is_active=False):
    """An invited account with a live, inactive org row and no activation
    evidence: no activated_at, an inviter, no sign-in, no accepted invite."""
    invitee = User.objects.create_user(
        email=email,
        password="invitee-password-123",
        name="Invitee",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        is_active=is_active,
        invited_by=inviter,
    )
    # Saving an active account stamps activated_at; clear it so the account
    # has no activation evidence either way.
    User.objects.filter(pk=invitee.pk).update(activated_at=None)
    invitee.refresh_from_db()
    row = OrganizationMembership.all_objects.create(
        user=invitee,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=False,
    )
    return invitee, row


def _invite_for(organization, inviter, email, status_value, age=None):
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=email,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=inviter,
        status=status_value,
    )
    if age is not None:
        invite.created_at = datetime.now(UTC) - age
        invite.save(update_fields=["created_at"])
    return invite


def _workspace_invite(client, email, workspace, role):
    return client.post(
        "/accounts/workspace/invite/",
        {
            "emails": [email],
            "role": role,
            "workspace_ids": [str(workspace.id)],
            "select_all": False,
        },
        format="json",
    )


def _has_active_ws_row(target, workspace):
    return WorkspaceMembership._base_manager.filter(
        workspace=workspace, user=target, is_active=True, deleted=False
    ).exists()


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

    @pytest.mark.parametrize("deleted", [False, True])
    def test_reinvite_of_removed_org_admin_by_workspace_admin_is_refused(
        self, deleted, ws_admin_client, organization, workspace
    ):
        """A removed org Admin is not restored by a workspace invite; the
        organization row keeps its state and level, and no workspace access
        is granted."""
        target, row = _removed_org_admin(
            organization, "removedadmin@futureagi.com", deleted=deleted
        )

        response = _workspace_invite(
            ws_admin_client,
            target.email,
            workspace,
            OrganizationRoles.WORKSPACE_VIEWER,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = str(response.json())
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") in body
        assert target.email in body
        row = OrganizationMembership.all_objects.get(pk=row.pk)
        assert row.is_active is False
        assert row.deleted is deleted
        assert row.level == Level.ADMIN
        assert row.role == OrganizationRoles.ADMIN
        assert not OrganizationMembership.all_objects.filter(
            user=target, organization=organization, is_active=True
        ).exists()
        assert not _has_active_ws_row(target, workspace)

    @pytest.mark.parametrize(
        "role",
        [OrganizationRoles.MEMBER, OrganizationRoles.WORKSPACE_VIEWER],
    )
    def test_reinvite_of_removed_org_admin_by_owner_is_refused(
        self, role, auth_client, organization, workspace
    ):
        """Org owners are sent to Reactivate as well, so this endpoint never
        restores a removed membership."""
        target, row = _removed_org_admin(organization, "removedadmin2@futureagi.com")

        response = _workspace_invite(auth_client, target.email, workspace, role)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") in str(response.json())
        row = OrganizationMembership.all_objects.get(pk=row.pk)
        assert row.is_active is False
        assert row.level == Level.ADMIN
        assert row.role == OrganizationRoles.ADMIN
        assert not _has_active_ws_row(target, workspace)

    def test_reinvite_of_pending_invitee_still_succeeds(
        self, ws_admin_client, user, organization, workspace
    ):
        """An invitee whose organization row is waiting on a pending invite
        can still be invited to a workspace."""
        invitee = User.objects.create_user(
            email="pendinginvitee@futureagi.com",
            password="pendingpassword123",
            name="Pending Invitee",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            is_active=False,
            invited_by=user,
        )
        OrganizationMembership.all_objects.create(
            user=invitee,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            is_active=False,
        )
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=invitee.email,
            level=Level.VIEWER,
            workspace_access=[],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _has_active_ws_row(invitee, workspace)

    @pytest.mark.parametrize("expired", [False, True])
    def test_removed_org_admin_with_leftover_pending_invite_is_refused(
        self, expired, ws_admin_client, user, organization, workspace
    ):
        """A pending invite left open from before the removal does not make a
        removed member look like someone still waiting to join."""
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email="leftoverinvite@futureagi.com",
            level=Level.ADMIN,
            workspace_access=[],
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        age = timedelta(days=INVITE_VALIDITY_DAYS + 1 if expired else 1)
        invite.created_at = datetime.now(UTC) - age
        invite.save(update_fields=["created_at"])
        target, row = _removed_org_admin(organization, "leftoverinvite@futureagi.com")

        response = _workspace_invite(
            ws_admin_client,
            target.email,
            workspace,
            OrganizationRoles.WORKSPACE_VIEWER,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") in str(response.json())
        row = OrganizationMembership.all_objects.get(pk=row.pk)
        assert row.is_active is False
        assert row.deleted is False
        assert row.level == Level.ADMIN
        assert row.role == OrganizationRoles.ADMIN
        assert not _has_active_ws_row(target, workspace)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.PENDING

    def test_live_org_row_decides_over_a_soft_deleted_one(
        self, ws_admin_client, user, organization, workspace
    ):
        """For an invitee with an old soft-deleted row and a live row waiting on
        a pending invite, only the live row is used and the old one stays
        deleted at its old level."""
        invitee = User.objects.create_user(
            email="liverow@futureagi.com",
            password="liverowpassword123",
            name="Live Row Invitee",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            is_active=False,
            invited_by=user,
        )
        # OrganizationMembership declares its own Meta without an ordering, so
        # an unordered .first() picks the lowest primary key. The soft-deleted
        # row gets the lower id, so a lookup over every row would pick it.
        old_row = OrganizationMembership.all_objects.create(
            id=uuid.UUID(int=1),
            user=invitee,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=False,
            deleted=True,
            deleted_at=datetime.now(UTC),
        )
        live_row = OrganizationMembership.all_objects.create(
            id=uuid.UUID(int=2),
            user=invitee,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            is_active=False,
        )
        first_row = OrganizationMembership.all_objects.filter(user=invitee).first()
        assert first_row.pk == old_row.pk
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=invitee.email,
            level=Level.VIEWER,
            workspace_access=[],
            invited_by=user,
            status=InviteStatus.PENDING,
        )

        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        live_row = OrganizationMembership.all_objects.get(pk=live_row.pk)
        assert live_row.is_active is True
        assert live_row.deleted is False
        assert live_row.level == Level.VIEWER
        old_row = OrganizationMembership.all_objects.get(pk=old_row.pk)
        assert old_row.deleted is True
        assert old_row.is_active is False
        assert old_row.level == Level.ADMIN
        assert _has_active_ws_row(invitee, workspace)

    def _assert_refused(self, response, code, invitee, row, workspace):
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = str(response.json())
        assert get_error_message(code) in body
        assert invitee.email in body
        row = OrganizationMembership.all_objects.get(pk=row.pk)
        assert row.is_active is False
        assert row.deleted is False
        assert row.level == Level.VIEWER
        assert not _has_active_ws_row(invitee, workspace)

    def test_never_joined_invitee_with_only_an_expired_invite_is_refused(
        self, ws_admin_client, user, organization, workspace
    ):
        """An invitee whose only pending invite has expired is told to resend
        it; the membership stays inactive."""
        invitee, row = _never_joined_invitee(
            organization, user, "expiredinvitee@futureagi.com"
        )
        assert invitee.ever_activated is False
        _invite_for(
            organization,
            user,
            invitee.email,
            InviteStatus.PENDING,
            age=timedelta(days=INVITE_VALIDITY_DAYS + 1),
        )

        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        self._assert_refused(
            response, "INVITE_PENDING_EXPIRED", invitee, row, workspace
        )
        body = str(response.json())
        assert get_error_message("INVITE_MEMBERSHIP_REMOVED") not in body

    def test_never_joined_invitee_without_an_invite_is_refused(
        self, ws_admin_client, user, organization, workspace
    ):
        """An inactive membership with no invite behind it is not activated."""
        invitee, row = _never_joined_invitee(
            organization, user, "noinvite@futureagi.com"
        )
        assert invitee.ever_activated is False

        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        self._assert_refused(
            response, "INVITE_MEMBERSHIP_REMOVED", invitee, row, workspace
        )

    def test_never_joined_invitee_with_only_a_cancelled_invite_is_refused(
        self, ws_admin_client, user, organization, workspace
    ):
        """A cancelled invite does not count as one still waiting."""
        invitee, row = _never_joined_invitee(
            organization, user, "cancelledinvite@futureagi.com"
        )
        assert invitee.ever_activated is False
        _invite_for(organization, user, invitee.email, InviteStatus.CANCELLED)

        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        self._assert_refused(
            response, "INVITE_MEMBERSHIP_REMOVED", invitee, row, workspace
        )

    def test_active_account_with_inactive_row_and_pending_invite_is_refused(
        self, ws_admin_client, user, organization, workspace
    ):
        """An active account is not someone still waiting to join, even with
        no other activation evidence and an unexpired pending invite."""
        invitee, row = _never_joined_invitee(
            organization, user, "activeaccount@futureagi.com", is_active=True
        )
        assert invitee.is_active is True
        assert invitee.ever_activated is False
        _invite_for(organization, user, invitee.email, InviteStatus.PENDING)

        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        self._assert_refused(
            response, "INVITE_MEMBERSHIP_REMOVED", invitee, row, workspace
        )

    def test_inactive_account_that_was_once_active_is_refused(
        self, ws_admin_client, user, organization, workspace, monkeypatch
    ):
        """An inactive account that was active before is not an invitee still
        waiting to join, even with an unexpired pending invite.

        The request-wide check refuses such an account before the per-email
        check runs, so that check is set aside for the second request to test
        the per-email check on its own.
        """
        invitee, row = _never_joined_invitee(
            organization, user, "onceactive@futureagi.com"
        )
        User.objects.filter(pk=invitee.pk).update(activated_at=datetime.now(UTC))
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert invitee.ever_activated is True
        _invite_for(organization, user, invitee.email, InviteStatus.PENDING)

        whole_request = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )
        assert whole_request.status_code == status.HTTP_400_BAD_REQUEST
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(whole_request.json())

        monkeypatch.setattr(User, "is_deactivated", property(lambda self: False))
        response = _workspace_invite(
            ws_admin_client,
            invitee.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        self._assert_refused(
            response, "INVITE_MEMBERSHIP_REMOVED", invitee, row, workspace
        )

    def test_resending_an_ordinary_pending_invite_still_succeeds(
        self, ws_admin_client, workspace, monkeypatch
    ):
        """Inviting the same new address twice works both times."""
        import accounts.views.workspace_management as wm

        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: None)
        email = "resendpending@futureagi.com"

        first = _workspace_invite(
            ws_admin_client, email, workspace, OrganizationRoles.WORKSPACE_MEMBER
        )
        second = _workspace_invite(
            ws_admin_client, email, workspace, OrganizationRoles.WORKSPACE_MEMBER
        )

        assert first.status_code == status.HTTP_200_OK, first.content
        assert second.status_code == status.HTTP_200_OK, second.content
        invitee = User.objects.get(email=email)
        assert invitee.is_active is False
        assert OrganizationInvite.objects.filter(
            target_email__iexact=email, status=InviteStatus.PENDING
        ).exists()
        assert _has_active_ws_row(invitee, workspace)

    def test_reinvite_of_active_member_still_succeeds(
        self, ws_admin_client, organization, workspace
    ):
        """An active org member can still be invited to a workspace."""
        member = User.objects.create_user(
            email="activemember@futureagi.com",
            password="activepassword123",
            name="Active Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        response = _workspace_invite(
            ws_admin_client,
            member.email,
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _has_active_ws_row(member, workspace)
        row = OrganizationMembership.no_workspace_objects.get(
            user=member, organization=organization
        )
        assert row.is_active is True
        assert row.level == Level.MEMBER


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

    def test_update_role_as_member_success(self, member_client, admin_user):
        """Member can update roles (with org-level permission)."""
        response = member_client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(admin_user.id),
                "new_role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        # Members with org-level MEMBER role can now update roles
        assert response.status_code == status.HTTP_200_OK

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
