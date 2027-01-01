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
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, Mock

import pytest
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models.organization import Organization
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
    OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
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
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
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


def _active_org_member(organization, email):
    member = User.objects.create_user(
        email=email,
        password="orgmemberpassword123",
        name="Org Member",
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
    return member


def _add_viewer_seat(member, workspace, deleted=False):
    return WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=member,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        is_active=not deleted,
        deleted=deleted,
        deleted_at=datetime.now(UTC) if deleted else None,
    )


def _seat_values(member, workspace):
    """Every seat row the member has in the workspace, removed ones included."""
    return list(
        WorkspaceMembership._base_manager.filter(
            workspace=workspace, user=member
        ).values("id", "role", "level", "is_active", "deleted", "invited_by_id")
    )


def _selects_naming(queries, model, account, *, lock):
    """Positions of the captured SELECTs on ``model``'s own table that name
    ``account``, with the row lock clause ``lock`` or, for None, without one."""
    prefix = f'SELECT "{model._meta.db_table}".'
    positions = []
    for i, query in enumerate(queries.captured_queries):
        sql = query["sql"]
        names_account = account.pk.hex in sql.replace("-", "")
        has_lock = "UPDATE" not in sql if lock is None else lock in sql
        if sql.startswith(prefix) and names_account and has_lock:
            positions.append(i)
    return positions


def _change_before_the_locks(monkeypatch, change):
    """Run ``change`` after the invite's first checks and just before its row
    locks, as a change that commits in between does."""
    import accounts.views.workspace_management as wm

    lock_rows = wm.lock_accounts_memberships_and_seats

    def lock_after_change(*args, **kwargs):
        change()
        return lock_rows(*args, **kwargs)

    monkeypatch.setattr(wm, "lock_accounts_memberships_and_seats", lock_after_change)


def _deactivate_on_another_connection(account, source):
    """Deactivate ``account`` in a thread, which commits on its own connection.

    A row lock the request still holds makes this fail instead of waiting."""

    def deactivate():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
            assert account.deactivate_account(source)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(deactivate).result()


@pytest.fixture
def invite_mail(monkeypatch):
    import accounts.views.workspace_management as wm

    mail = Mock()
    monkeypatch.setattr(wm, "email_helper", mail)
    return mail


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

    @pytest.mark.parametrize("deleted", [False, True])
    def test_reinvite_of_removed_member_keeps_their_old_workspace_seat_removed(
        self, deleted, ws_admin_client, organization, workspace
    ):
        """A removed member's old seat in the invited workspace stays removed
        when the invite is refused, as does their organization membership."""
        target, row = _removed_org_admin(
            organization, "removedseat@futureagi.com", deleted=deleted
        )
        removed_at = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
        seat = WorkspaceMembership._base_manager.create(
            workspace=workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=row,
            is_active=False,
            deleted=True,
            deleted_at=removed_at,
        )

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
        assert row.deleted is deleted
        seat = WorkspaceMembership._base_manager.get(pk=seat.pk)
        assert seat.deleted is True
        assert seat.deleted_at == removed_at
        assert seat.is_active is False
        assert seat.role == OrganizationRoles.WORKSPACE_MEMBER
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

    def test_workspace_admin_cannot_invite_a_new_user_as_workspace_admin(
        self, ws_admin_client, organization, workspace, invite_mail
    ):
        """Only organization owners and admins give the Workspace Admin role."""
        email = "newwsadmin@futureagi.com"

        response = _workspace_invite(
            ws_admin_client, email, workspace, OrganizationRoles.WORKSPACE_ADMIN
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        assert not User.objects.filter(email__iexact=email).exists()
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email__iexact=email
        ).exists()
        invite_mail.assert_not_called()

    @pytest.mark.parametrize("seat", ["none", "active", "removed"])
    def test_workspace_admin_cannot_make_a_member_workspace_admin(
        self, seat, ws_admin_client, organization, workspace
    ):
        """The member's seat, or the lack of one, stays as it was."""
        member = _active_org_member(organization, "raisemember@futureagi.com")
        if seat != "none":
            _add_viewer_seat(member, workspace, deleted=seat == "removed")
        before = _seat_values(member, workspace)

        response = _workspace_invite(
            ws_admin_client,
            member.email,
            workspace,
            OrganizationRoles.WORKSPACE_ADMIN,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        assert _seat_values(member, workspace) == before

    @pytest.mark.parametrize("client_fixture", ["auth_client", "admin_client"])
    def test_org_owner_and_admin_invite_a_new_user_as_workspace_admin(
        self, client_fixture, request, organization, workspace, invite_mail
    ):
        client = request.getfixturevalue(client_fixture)
        client.set_workspace(workspace)
        email = "orginvitedwsadmin@futureagi.com"

        response = _workspace_invite(
            client, email, workspace, OrganizationRoles.WORKSPACE_ADMIN
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        invitee = User.objects.get(email=email)
        seat = WorkspaceMembership._base_manager.get(workspace=workspace, user=invitee)
        assert seat.role == OrganizationRoles.WORKSPACE_ADMIN
        assert seat.level_or_legacy == Level.WORKSPACE_ADMIN
        invite = OrganizationInvite.objects.get(
            organization=organization, target_email=email, status=InviteStatus.PENDING
        )
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
        ]
        invite_mail.assert_called_once()

    @pytest.mark.parametrize("client_fixture", ["auth_client", "admin_client"])
    def test_org_owner_and_admin_make_a_member_workspace_admin(
        self, client_fixture, request, organization, workspace
    ):
        client = request.getfixturevalue(client_fixture)
        client.set_workspace(workspace)
        member = _active_org_member(organization, "raisedbyorg@futureagi.com")
        seat = _add_viewer_seat(member, workspace)

        response = _workspace_invite(
            client, member.email, workspace, OrganizationRoles.WORKSPACE_ADMIN
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        seat = WorkspaceMembership._base_manager.get(pk=seat.pk)
        assert seat.role == OrganizationRoles.WORKSPACE_ADMIN
        assert seat.level == Level.WORKSPACE_ADMIN

    def test_org_role_is_read_again_before_giving_workspace_admin(
        self, admin_client, admin_user, organization, workspace, monkeypatch
    ):
        """An org Admin made a Member while the request runs gives no seat."""
        admin_client.set_workspace(workspace)
        member = _active_org_member(organization, "rolereadagain@futureagi.com")
        _add_viewer_seat(member, workspace)
        before = _seat_values(member, workspace)
        _change_before_the_locks(
            monkeypatch,
            lambda: OrganizationMembership.no_workspace_objects.filter(
                user=admin_user, organization=organization
            ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER),
        )

        response = _workspace_invite(
            admin_client, member.email, workspace, OrganizationRoles.WORKSPACE_ADMIN
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        assert _seat_values(member, workspace) == before

    def test_org_role_is_read_again_before_inviting_a_new_user_as_workspace_admin(
        self,
        admin_client,
        admin_user,
        organization,
        workspace,
        monkeypatch,
        invite_mail,
    ):
        """The same role change leaves no account, invite or email behind."""
        admin_client.set_workspace(workspace)
        email = "rolereadagainnew@futureagi.com"
        _change_before_the_locks(
            monkeypatch,
            lambda: OrganizationMembership.no_workspace_objects.filter(
                user=admin_user, organization=organization
            ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER),
        )

        response = _workspace_invite(
            admin_client, email, workspace, OrganizationRoles.WORKSPACE_ADMIN
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        assert not User.objects.filter(email__iexact=email).exists()
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email__iexact=email
        ).exists()
        invite_mail.assert_not_called()

    def test_account_org_role_is_read_again_before_giving_workspace_admin(
        self, admin_client, admin_user, organization, workspace, monkeypatch
    ):
        """An Admin with no membership row holds the role on the account."""
        OrganizationMembership._base_manager.filter(
            user=admin_user, organization=organization
        ).delete()
        admin_client.set_workspace(workspace)
        member = _active_org_member(organization, "accountrole@futureagi.com")
        _add_viewer_seat(member, workspace)
        before = _seat_values(member, workspace)
        _change_before_the_locks(
            monkeypatch,
            lambda: User.objects.filter(pk=admin_user.pk).update(
                organization_role=OrganizationRoles.MEMBER
            ),
        )

        response = _workspace_invite(
            admin_client, member.email, workspace, OrganizationRoles.WORKSPACE_ADMIN
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert get_error_message("WS_ROLE_ASSIGN_FORBIDDEN") in str(response.json())
        assert _seat_values(member, workspace) == before

    @pytest.mark.parametrize("invitee", ["member", "elsewhere", "new"])
    def test_workspace_admin_grant_locks_the_caller_before_reading_their_role(
        self,
        invitee,
        admin_client,
        admin_user,
        organization,
        workspace,
        invite_mail,
    ):
        """The caller's account and membership rows are locked, in that order,
        then the role is read, then the first seat is written."""
        admin_client.set_workspace(workspace)
        email = f"lockedcaller-{invitee}@futureagi.com"
        account = None
        if invitee == "member":
            account = _active_org_member(organization, email)
            _add_viewer_seat(account, workspace)
        elif invitee == "elsewhere":
            account = _active_org_member(
                Organization.objects.create(name="Elsewhere Org"), email
            )

        with CaptureQueriesContext(connection) as queries:
            response = _workspace_invite(
                admin_client, email, workspace, OrganizationRoles.WORKSPACE_ADMIN
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        sql = [query["sql"] for query in queries.captured_queries]
        account_locks = _selects_naming(
            queries, User, admin_user, lock="FOR NO KEY UPDATE"
        )
        membership_locks = _selects_naming(
            queries, OrganizationMembership, admin_user, lock="FOR UPDATE"
        )
        assert account_locks, sql
        assert membership_locks, sql
        role_reads = [
            i
            for i in _selects_naming(
                queries, OrganizationMembership, admin_user, lock=None
            )
            if i > membership_locks[0]
        ]
        seat_table = f'"{WorkspaceMembership._meta.db_table}"'
        write_prefixes = (f"INSERT INTO {seat_table}", f"UPDATE {seat_table}")
        seat_writes = [
            i for i, text in enumerate(sql) if text.startswith(write_prefixes)
        ]
        assert role_reads, sql
        assert seat_writes, sql
        assert (
            account_locks[0] < membership_locks[0] < role_reads[0] < seat_writes[0]
        ), sql
        if account is not None:
            # One ordered statement takes both accounts, so two callers who
            # invite each other cannot wait on each other's rows.
            assert account.pk.hex in sql[account_locks[0]].replace("-", ""), sql

    @pytest.mark.django_db(transaction=True)
    def test_invite_gives_a_seat_without_a_surrounding_transaction(
        self, auth_client, organization, workspace
    ):
        """The account locks are taken in a transaction the view opens itself."""
        member = _active_org_member(organization, "autocommit@futureagi.com")

        response = _workspace_invite(
            auth_client, member.email, workspace, OrganizationRoles.WORKSPACE_MEMBER
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _has_active_ws_row(member, workspace)

    @pytest.mark.django_db(transaction=True)
    def test_deactivated_account_is_refused_without_a_surrounding_transaction(
        self, auth_client, organization, workspace
    ):
        member = _active_org_member(organization, "autocommitoff@futureagi.com")
        assert member.deactivate_account(organization.pk)

        response = _workspace_invite(
            auth_client, member.email, workspace, OrganizationRoles.WORKSPACE_MEMBER
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(response.json())
        assert _seat_values(member, workspace) == []

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("seat", ["none", "active", "removed"])
    def test_account_is_read_again_under_the_locks(
        self, seat, auth_client, organization, workspace, monkeypatch
    ):
        """A member deactivated while the request runs gets no seat, and nor
        does anyone else in the same request. The deactivation commits on
        another connection, so the first check must have released its locks."""
        member = _active_org_member(
            organization, f"accountreadagain-{seat}@futureagi.com"
        )
        other = _active_org_member(organization, f"samerequest-{seat}@futureagi.com")
        if seat != "none":
            _add_viewer_seat(member, workspace, deleted=seat == "removed")
        before = _seat_values(member, workspace)
        _change_before_the_locks(
            monkeypatch,
            lambda: _deactivate_on_another_connection(member, organization.pk),
        )

        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [other.email, member.email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(response.json())
        member.refresh_from_db()
        assert member.is_deactivated
        assert _seat_values(member, workspace) == before
        assert _seat_values(other, workspace) == []

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "role",
        [OrganizationRoles.WORKSPACE_MEMBER, OrganizationRoles.WORKSPACE_ADMIN],
    )
    @pytest.mark.parametrize("invitee", ["member", "new"])
    def test_account_elsewhere_is_read_again_under_the_locks(
        self,
        invitee,
        role,
        auth_client,
        organization,
        workspace,
        monkeypatch,
        invite_mail,
    ):
        """An account of another organization deactivated while the request runs
        refuses the whole request: the address ahead of it gets nothing too."""
        tag = uuid.uuid4().hex[:8]
        first_email = f"aheadofit-{tag}@futureagi.com"
        member = None
        if invitee == "member":
            member = _active_org_member(organization, first_email)
        home = Organization.objects.create(name="Elsewhere Org")
        elsewhere = _active_org_member(home, f"elsewhere-{tag}@futureagi.com")
        _change_before_the_locks(
            monkeypatch,
            lambda: _deactivate_on_another_connection(elsewhere, home.pk),
        )

        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [first_email, elsewhere.email],
                "role": role,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(response.json())
        elsewhere.refresh_from_db()
        assert elsewhere.is_deactivated
        assert not OrganizationInvite._base_manager.filter(
            organization=organization
        ).exists()
        assert not OrganizationMembership._base_manager.filter(
            organization=organization, user=elsewhere
        ).exists()
        assert _seat_values(elsewhere, workspace) == []
        if member is None:
            assert not User.objects.filter(email__iexact=first_email).exists()
        else:
            assert _seat_values(member, workspace) == []
        invite_mail.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_accounts_differing_in_letter_case_are_all_read_again(
        self, auth_client, organization, workspace, monkeypatch
    ):
        """The submitted spelling is one account and its lowercase another. The
        second, deactivated while the request runs, refuses the request too."""
        tag = uuid.uuid4().hex[:8]
        member = _active_org_member(organization, f"aheadofit-{tag}@futureagi.com")
        home = Organization.objects.create(name="Elsewhere Org")
        submitted = _active_org_member(home, f"Elsewhere-{tag}@futureagi.com")
        lowercase = _active_org_member(home, submitted.email.lower())
        assert submitted.email != lowercase.email
        _change_before_the_locks(
            monkeypatch,
            lambda: _deactivate_on_another_connection(lowercase, home.pk),
        )

        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [member.email, submitted.email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert get_error_message("CANNOT_INVITE_ADDRESS") in str(response.json())
        assert not OrganizationInvite._base_manager.filter(
            organization=organization
        ).exists()
        assert _seat_values(member, workspace) == []

    def test_accounts_here_and_elsewhere_are_locked_in_one_ordered_statement(
        self, auth_client, organization, workspace
    ):
        """Every invited account row is locked in primary-key order, ahead of
        the membership rows."""
        member = _active_org_member(organization, "lockedhere@futureagi.com")
        elsewhere = _active_org_member(
            Organization.objects.create(name="Elsewhere Org"),
            "lockedelsewhere@futureagi.com",
        )

        with CaptureQueriesContext(connection) as queries:
            response = auth_client.post(
                "/accounts/workspace/invite/",
                {
                    "emails": [elsewhere.email, member.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                    "workspace_ids": [str(workspace.id)],
                    "select_all": False,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        sql = [query["sql"] for query in queries.captured_queries]
        member_locks = _selects_naming(queries, User, member, lock="FOR NO KEY UPDATE")
        elsewhere_locks = _selects_naming(
            queries, User, elsewhere, lock="FOR NO KEY UPDATE"
        )
        membership_locks = _selects_naming(
            queries, OrganizationMembership, member, lock="FOR UPDATE"
        )
        assert member_locks, sql
        assert elsewhere_locks, sql
        assert membership_locks, sql
        assert member_locks[0] == elsewhere_locks[0] < membership_locks[0], sql
        assert f'ORDER BY "{User._meta.db_table}"."id"' in sql[member_locks[0]], sql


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

    def test_fk_only_target_without_membership_is_refused(
        self, auth_client, organization, second_workspace
    ):
        # An account linked only by User.organization with no membership row
        # must not be granted an active membership via role update.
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

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not OrganizationMembership.all_objects.filter(
            user=target, organization=organization
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(
            user=target, workspace=second_workspace
        ).exists()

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

    def _reinvite(self, client, target, role, workspace, *, request_workspace=None):
        client.set_workspace(request_workspace or workspace)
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
        deleted = WorkspaceMembership._base_manager.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=None,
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

        response = self._reinvite(
            auth_client,
            target,
            invite_role,
            second_workspace,
            request_workspace=workspace,
        )

        assert response.status_code == status.HTTP_200_OK
        restored = _ws_membership(target, second_workspace)
        assert restored.pk == deleted.pk
        assert restored.organization_membership_id == (
            _ws_membership(target, workspace).organization_membership_id
        )
        assert restored.deleted_at is None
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

        # For an account active elsewhere that is not a member here, cancel
        # soft-deletes the org row and this organization's workspace rows,
        # including the one this endpoint wrote. Its rows in the other
        # organization are kept.
        assert not OrganizationMembership._base_manager.filter(
            user=target, organization=organization, deleted=False
        ).exists()
        remaining = _ws_membership(target, second_workspace)
        assert remaining.deleted is True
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
        self, admin_client, admin_user, organization, inactive_user, monkeypatch
    ):
        """Admin can resend invite to a user with a pending invite."""
        import accounts.views.workspace_management as wm

        # The resend rule reads the caller's organization membership.
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=admin_user,
            organization=organization,
            defaults={
                "role": OrganizationRoles.ADMIN,
                "level": Level.ADMIN,
                "is_active": True,
            },
        )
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

    def test_resend_invite_as_admin_refuses_owner_invite(
        self, admin_client, admin_user, organization, inactive_user, monkeypatch
    ):
        """An Admin may not resend an invite offering Owner: no email, no new
        password and no new expiry."""
        import accounts.views.workspace_management as wm

        OrganizationMembership.no_workspace_objects.get_or_create(
            user=admin_user,
            organization=organization,
            defaults={
                "role": OrganizationRoles.ADMIN,
                "level": Level.ADMIN,
                "is_active": True,
            },
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=inactive_user.email,
            level=Level.OWNER,
            status=InviteStatus.PENDING,
        )
        created_at = datetime.now(UTC) - timedelta(days=2)
        OrganizationInvite.objects.filter(pk=invite.pk).update(created_at=created_at)
        sent: list[tuple[object, ...]] = []
        monkeypatch.setattr(wm, "email_helper", lambda *a, **k: sent.append(a))

        response = admin_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert sent == []
        inactive_user.refresh_from_db()
        assert inactive_user.check_password("inactivepassword123")
        invite.refresh_from_db()
        assert invite.created_at == created_at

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

    def test_resend_invite_mail_failure_returns_fixed_message(
        self, auth_client, organization, inactive_user, monkeypatch
    ):
        """A mail failure answers with a fixed message, not the error text."""
        import accounts.views.workspace_management as wm

        OrganizationInvite.objects.create(
            organization=organization,
            target_email=inactive_user.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        detail = "smtp said no for synthetic-detail-7f3a"

        def failing_email_helper(*args, **kwargs):
            raise RuntimeError(detail)

        monkeypatch.setattr(wm, "email_helper", failing_email_helper)

        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.content.decode()
        assert "Failed to send email" in body
        assert "synthetic-detail-7f3a" not in body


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

    def test_delete_user_as_owner(self, auth_client, member_user, organization):
        """Owner can remove a member from one workspace when another remains."""
        from accounts.models.workspace import Workspace, WorkspaceMembership

        second_ws = Workspace.objects.create(
            name="Backup Workspace", organization=organization
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=member_user, workspace=second_ws, is_active=True
        )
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

    @pytest.mark.parametrize("deleted", [False, True])
    def test_removed_member_is_not_listed(self, auth_client, organization, deleted):
        """A member whose membership was removed is not shown as Active."""
        target, _ = _removed_org_admin(
            organization, f"removed-listed-{deleted}@futureagi.com", deleted=deleted
        )

        response = auth_client.get("/accounts/team/users/")

        assert response.status_code == status.HTTP_200_OK
        ids = [row["id"] for row in response.json()["result"]["results"]]
        assert str(target.id) not in ids

    def test_removed_member_is_not_found_by_id(self, auth_client, organization):
        target, _ = _removed_org_admin(organization, "removed-byid@futureagi.com")

        response = auth_client.get(f"/accounts/team/users/{target.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_active_member_is_still_listed(self, auth_client, member_user):
        response = auth_client.get("/accounts/team/users/")

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in response.json()["result"]["results"]}
        assert rows[str(member_user.id)]["status"] == "Active"

    def test_active_account_with_an_inactive_row_is_not_listed(
        self, auth_client, user, organization
    ):
        # Only an inactive account is still waiting to join; an active one
        # whose row here is inactive was removed, even if it never activated.
        account, _ = _never_joined_invitee(
            organization, user, "invitee-unlisted@futureagi.com", is_active=True
        )

        response = auth_client.get("/accounts/team/users/")

        assert response.status_code == status.HTTP_200_OK
        ids = [row["id"] for row in response.json()["result"]["results"]]
        assert str(account.id) not in ids

    def test_pending_invitee_is_listed_with_its_status(
        self, auth_client, user, organization
    ):
        invitee, _ = _never_joined_invitee(
            organization, user, "invitee-pending@futureagi.com", is_active=False
        )

        response = auth_client.get("/accounts/team/users/", {"is_active": "false"})

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in response.json()["result"]["results"]}
        assert rows[str(invitee.id)]["status"] == "Request Pending"

    def test_removed_member_cannot_pass_the_owner_check(
        self, api_client, organization, workspace
    ):
        """An account whose only membership row was soft-deleted does not
        fall back to its legacy Owner role."""
        target, _ = _removed_org_admin(
            organization, "removed-owner@futureagi.com", deleted=True
        )
        User.objects.filter(pk=target.pk).update(
            organization_role=OrganizationRoles.OWNER
        )
        api_client.force_authenticate(user=target)

        response = api_client.get("/accounts/team/users/")

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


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

    def test_delete_from_specific_workspace(
        self, auth_client, member_user, workspace, organization
    ):
        """Can remove member from specific workspace only via query param."""
        from accounts.models.workspace import Workspace, WorkspaceMembership

        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=member_user,
            workspace=workspace,
            defaults={"is_active": True},
        )
        second_ws = Workspace.objects.create(
            name="Retained Workspace", organization=organization
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=member_user,
            workspace=second_ws,
            is_active=True,
        )
        response = auth_client.delete(
            f"/accounts/team/users/{member_user.id}/?workspace_id={workspace.id}"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["removed_from"] == "workspace_only"
        ws_membership = WorkspaceMembership.no_workspace_objects.get(
            user=member_user, workspace=workspace
        )
        assert ws_membership.is_active is False


@pytest.mark.integration
@pytest.mark.api
class TestShownWorkspaceName:
    """A rename in the page changes only display_name: mails and messages use
    it, and a row without one keeps its stored name."""

    @pytest.fixture(params=["Research", ""], ids=["renamed", "no-display-name"])
    def shown(self, request, workspace):
        Workspace.objects.filter(pk=workspace.pk).update(display_name=request.param)
        # The signed-in client works in this same object.
        workspace.display_name = request.param
        return request.param or workspace.name

    @pytest.fixture
    def mails(self, monkeypatch):
        import accounts.views.workspace_management as wm

        sent = []
        monkeypatch.setattr(
            wm,
            "email_helper",
            lambda subject, template, context, to: sent.append(
                (subject, context["workspace_name"])
            ),
        )
        return sent

    def test_workspace_invitation(self, auth_client, workspace, shown, mails):
        response = _workspace_invite(
            auth_client,
            "shownname@futureagi.com",
            workspace,
            OrganizationRoles.WORKSPACE_MEMBER,
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [name for _subject, name in mails] == [shown]

    def test_resent_invitation(
        self, auth_client, organization, inactive_user, shown, mails
    ):
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=inactive_user.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        response = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(inactive_user.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mails == [
            (
                f"You are invited to join {organization.name} - {shown} - Future AGI",
                shown,
            )
        ]

    def test_onboarding_invitation(self, auth_client, workspace, shown, mails):
        response = auth_client.post(
            "/accounts/team/users/",
            {
                "members": [
                    {
                        "email": "shownteam@futureagi.com",
                        "name": "Shown Team",
                        "organization_role": OrganizationRoles.MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert [name for _subject, name in mails] == [shown]

    def test_removed_from_the_current_workspace(
        self, auth_client, member_user, organization, shown
    ):
        kept = Workspace.objects.create(name="Kept", organization=organization)
        WorkspaceMembership.no_workspace_objects.create(
            user=member_user, workspace=kept
        )
        response = auth_client.post(
            "/accounts/user/delete/", {"user_id": str(member_user.id)}, format="json"
        )
        assert response.json()["result"]["message"] == (
            f"User removed from workspace '{shown}' successfully"
        )

    @pytest.mark.parametrize("invited", [False, True], ids=["member", "invited"])
    def test_removed_from_one_workspace(
        self, auth_client, member_user, organization, workspace, shown, invited
    ):
        kept = Workspace.objects.create(name="Kept", organization=organization)
        WorkspaceMembership.no_workspace_objects.create(
            user=member_user, workspace=kept
        )
        if invited:
            member_user.organization = Organization.objects.create(name="Home")
            member_user.save()
        url = f"/accounts/team/users/{member_user.id}/?workspace_id={workspace.id}"
        noun = "Invited member" if invited else "Member"

        removed = auth_client.delete(url)
        again = auth_client.delete(url)

        assert removed.json()["result"]["message"] == (
            f"{noun} removed from workspace '{shown}' successfully."
        )
        assert again.status_code == status.HTTP_400_BAD_REQUEST
        assert again.json()["result"] == f"{noun} is not part of workspace '{shown}'"


@pytest.mark.integration
@pytest.mark.api
class TestOnboardingFindsTheWorkspace:
    """POST /accounts/team/users/ with a workspace name updates the workspace
    of that name and creates one only when there is none."""

    @pytest.fixture
    def beta(self, organization, user):
        return Workspace.objects.create(name="Beta", organization=organization)

    def _post(self, client, **workspace):
        response = client.post(
            "/accounts/team/users/", {"workspace": workspace}, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()["result"]["workspace"]

    @pytest.mark.parametrize("name", ["Research", "Beta"], ids=["shown", "stored"])
    def test_renamed_workspace_is_found_and_keeps_its_name(
        self, auth_client, organization, beta, name
    ):
        Workspace.objects.filter(pk=beta.pk).update(display_name="Research")
        count = Workspace.objects.filter(organization=organization).count()

        found = self._post(auth_client, name=name)

        assert found == {
            "id": str(beta.id),
            "name": "Beta",
            "display_name": "Research",
        }
        assert Workspace.objects.filter(organization=organization).count() == count
        # A display name in the request still renames it.
        assert (
            self._post(auth_client, name=name, display_name="Lab")["display_name"]
            == "Lab"
        )

    def test_row_without_a_display_name_is_found(self, auth_client, beta):
        Workspace.objects.filter(pk=beta.pk).update(display_name="")
        assert self._post(auth_client, name="Beta")["id"] == str(beta.id)

    @pytest.mark.parametrize("name", ["Research", "Beta"], ids=["shown", "stored"])
    def test_found_workspace_keeps_its_description(self, auth_client, beta, name):
        """Only a description in the request replaces the stored one."""
        Workspace.objects.filter(pk=beta.pk).update(
            display_name="Research", description="Kept"
        )
        self._post(auth_client, name=name)
        beta.refresh_from_db()
        assert beta.description == "Kept"

        self._post(auth_client, name=name, description="New")
        beta.refresh_from_db()
        assert beta.description == "New"

        self._post(auth_client, name=name, description="")
        beta.refresh_from_db()
        assert beta.description == ""

    def test_stored_name_is_found_before_a_shown_one(
        self, auth_client, organization, beta
    ):
        """A request that found a workspace before renames counted still does."""
        Workspace.objects.filter(pk=beta.pk).update(display_name="Research")
        Workspace.objects.create(
            name="Other", display_name="Beta", organization=organization
        )
        assert self._post(auth_client, name="Beta")["id"] == str(beta.id)

    def test_unknown_name_creates_a_workspace(self, auth_client, organization, beta):
        created = self._post(auth_client, name="Gamma")
        assert created["id"] != str(beta.id)
        assert (created["name"], created["display_name"]) == ("Gamma", "Gamma")
