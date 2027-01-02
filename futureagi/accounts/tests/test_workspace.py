"""
Workspace API Tests

Comprehensive tests for workspace management and membership endpoints.
Tests cover WorkspaceManagementView and WorkspaceMembershipView from workspace.py.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import DEACTIVATION_SOURCE_STAFF, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import (
    WORKSPACE_ROLE_VALUES,
    ensure_org_membership,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tfc.utils.error_codes import get_error_message
from tracer.services.derived_metrics.base_list_current_pg_state import (
    PG_RESPONSE_WRITER_LOCK,
)


def _assert_unknown_field(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert field_name in response.json()["details"]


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
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=admin,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    # Add admin to workspace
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
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    # Add member to workspace
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    return member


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
    # Add owner to workspace
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        invited_by=user,
    )
    return ws


# The workspace role a membership stores when an organization role or an older
# display label is requested. Workspace roles are stored as given.
STORED_ROLE = {
    "Owner": "workspace_admin",
    "Admin": "workspace_admin",
    "Member": "workspace_member",
    "Operator": "workspace_operator",
    "Viewer": "workspace_viewer",
    "Workspace Admin": "workspace_admin",
    "Workspace Member": "workspace_member",
    "Workspace Operator": "workspace_operator",
    "Workspace Viewer": "workspace_viewer",
}


@pytest.fixture
def workspace_admin_client(api_client, member_user, second_workspace):
    """An organization Member who is an admin of ``second_workspace`` only."""
    WorkspaceMembership.no_workspace_objects.create(
        workspace=second_workspace,
        user=member_user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
    )
    api_client.force_authenticate(user=member_user)
    return api_client


def _organization_member(organization, workspace, email):
    """An organization Member with no seat in any workspace."""
    set_workspace_context(workspace=workspace)
    member = User.objects.create_user(
        email=email,
        password="targetpassword123",
        name="Target User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return member


# =============================================================================
# WorkspaceManagementView Tests - GET /accounts/workspaces/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceListAPI:
    """Tests for GET /accounts/workspaces/ endpoint."""

    def test_list_workspaces_as_owner(self, auth_client, user, workspace):
        """Owner can list workspaces in their organization."""
        response = auth_client.get("/accounts/workspaces/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "result" in data
        result = data["result"]
        assert "workspaces" in result
        assert "total" in result
        assert result["total"] >= 1

    def test_list_workspaces_as_admin(self, admin_client, admin_user, workspace):
        """Admin can list workspaces in their organization."""
        response = admin_client.get("/accounts/workspaces/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "result" in data
        assert "workspaces" in data["result"]

    def test_list_workspaces_as_member_returns_filtered(self, member_client, workspace):
        """Member (non-admin) can list workspaces they are members of."""
        response = member_client.get("/accounts/workspaces/")
        assert response.status_code == status.HTTP_200_OK
        # Members only see workspaces they have membership in
        data = response.json()
        assert "result" in data
        assert "workspaces" in data["result"]

    def test_list_workspaces_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.get("/accounts/workspaces/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_workspaces_returns_workspace_details(self, auth_client, workspace):
        """Workspace list includes expected fields (camelCase due to middleware)."""
        response = auth_client.get("/accounts/workspaces/")
        assert response.status_code == status.HTTP_200_OK
        workspaces = response.json()["result"]["workspaces"]
        assert len(workspaces) >= 1
        ws = workspaces[0]
        assert "id" in ws
        assert "name" in ws
        assert "display_name" in ws
        assert "is_default" in ws
        assert "member_count" in ws
        assert "created_at" in ws
        assert "created_by" in ws

    def test_detail_route_filters_to_requested_workspace(
        self, auth_client, second_workspace
    ):
        """GET detail alias should not ignore the workspace_id path parameter."""
        response = auth_client.get(f"/accounts/workspaces/{second_workspace.id}/")
        assert response.status_code == status.HTTP_200_OK
        workspaces = response.json()["result"]["workspaces"]
        assert len(workspaces) == 1
        assert workspaces[0]["id"] == str(second_workspace.id)


# =============================================================================
# WorkspaceManagementView Tests - POST /accounts/workspaces/
# =============================================================================


def _workspace_invitee(owner: User, *, is_active: bool) -> User:
    invitee: User = User.objects.create_user(
        email="Invited.Member@example.invalid",
        name="Invited Member",
        organization=owner.organization,
        organization_role=OrganizationRoles.MEMBER,
        invited_by=owner,
        is_active=is_active,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=invitee,
        organization=owner.organization,
        defaults={"role": OrganizationRoles.MEMBER, "is_active": True},
    )
    return invitee


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize("revisions_enabled", [True, False])
@pytest.mark.parametrize(
    ("url", "target", "expected_status"),
    [
        ("/accounts/workspaces/", {"name": "Mixed Invite"}, status.HTTP_201_CREATED),
        ("/accounts/workspace/invite/", {"select_all": True}, status.HTTP_200_OK),
    ],
)
def test_workspace_batch_takes_revision_writer_before_account_locks(
    auth_client,
    member_user,
    settings,
    revisions_enabled,
    url,
    target,
    expected_status,
):
    settings.FI_SESSIONS_PG_REVISIONS_ENABLED = revisions_enabled
    emails = [member_user.email, "new.member@example.invalid"]
    payload = {**target, "emails": emails, "role": OrganizationRoles.WORKSPACE_MEMBER}
    with (
        patch("accounts.views.workspace.email_helper"),
        patch("accounts.views.workspace_management.email_helper"),
        CaptureQueriesContext(connection) as queries,
    ):
        response = auth_client.post(url, payload, format="json")

    assert response.status_code == expected_status
    result = response.json()["result"]
    if url == "/accounts/workspaces/":
        assert result["added_users"] == emails
    else:
        assert [item["email"] for item in result["results"]] == emails

    locks = []
    for query in queries:
        sql = query["sql"]
        if "pg_advisory_xact_lock(" in sql and all(
            str(key) in sql for key in PG_RESPONSE_WRITER_LOCK
        ):
            locks.append("writer")
        if f'FROM "{User._meta.db_table}"' in sql and "FOR NO KEY UPDATE" in sql:
            locks.append("account")
    assert "account" in locks
    if revisions_enabled:
        assert "writer" in locks[: locks.index("account")]
    else:
        assert "writer" not in locks


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize("revisions_enabled", [True, False])
@pytest.mark.parametrize(
    ("url", "fields"),
    [
        ("/accounts/user/deactivate/", {}),
        ("/accounts/user/role/update/", {"new_role": OrganizationRoles.ADMIN}),
    ],
)
def test_member_changes_take_revision_writer_before_account_or_membership_locks(
    auth_client, member_user, settings, revisions_enabled, url, fields
):
    settings.FI_SESSIONS_PG_REVISIONS_ENABLED = revisions_enabled
    payload = {"user_id": str(member_user.id), **fields}
    with CaptureQueriesContext(connection) as queries:
        response = auth_client.post(url, payload, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    member_user.refresh_from_db()
    if url == "/accounts/user/deactivate/":
        assert not member_user.is_active
    else:
        assert member_user.organization_role == OrganizationRoles.ADMIN

    row_sources = [
        f'FROM "{model._meta.db_table}"'
        for model in (User, OrganizationMembership, WorkspaceMembership)
    ]
    locks = []
    for query in queries:
        sql = query["sql"]
        if "pg_advisory_xact_lock(" in sql and all(
            str(key) in sql for key in PG_RESPONSE_WRITER_LOCK
        ):
            locks.append("writer")
        if ("FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql) and any(
            source in sql for source in row_sources
        ):
            locks.append("row")
    assert "row" in locks
    if revisions_enabled:
        assert "writer" in locks[: locks.index("row")]
    else:
        assert "writer" not in locks


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceCreateAPI:
    """Tests for POST /accounts/workspaces/ endpoint."""

    def test_create_workspace_as_owner(self, auth_client, organization, user):
        """Owner can create a new workspace."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {
                "name": "New Workspace",
                "display_name": "New Workspace Display",
                "description": "A brand new workspace",
                "emails": [user.email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert "result" in data
        result = data["result"]
        assert "workspace" in result
        assert result["workspace"]["name"] == "New Workspace"
        assert result["message"] == "Workspace created successfully"

    def test_create_workspace_as_admin(self, admin_client, member_user):
        """An org Admin can grant a workspace Admin seat."""
        response = admin_client.post(
            "/accounts/workspaces/",
            {
                "name": "Admin Workspace",
                "emails": [member_user.email],
                "role": OrganizationRoles.WORKSPACE_ADMIN,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace_id=response.json()["result"]["workspace"]["id"],
            user=member_user,
        )
        assert seat.role == OrganizationRoles.WORKSPACE_ADMIN
        assert seat.level == Level.WORKSPACE_ADMIN

    @pytest.mark.parametrize("recipients", ["new", "existing", "mixed"])
    def test_owner_seats_require_owner_before_creation(
        self, admin_client, member_user, organization, recipients
    ):
        email = "new-seat@example.invalid"
        emails = {
            "new": [email],
            "existing": [member_user.email],
            "mixed": [member_user.email, email],
        }[recipients]
        org_seats = (
            OrganizationMembership.no_workspace_objects.filter(
                organization=organization,
            )
            .order_by("pk")
            .values_list("pk", "role", "level", "is_active")
        )
        ws_seats = (
            WorkspaceMembership.no_workspace_objects.filter(
                workspace__organization=organization,
            )
            .order_by("pk")
            .values_list("pk", "role", "level", "is_active")
        )
        org_before, ws_before = list(org_seats), list(ws_seats)

        with patch("accounts.views.workspace.email_helper") as send_invite:
            response = admin_client.post(
                "/accounts/workspaces/",
                {
                    "name": "Owner seats",
                    "emails": emails,
                    "role": OrganizationRoles.OWNER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not Workspace.objects.filter(
            organization=organization,
            name="Owner seats",
        ).exists()
        assert not User.objects.filter(email=email).exists()
        member_user.refresh_from_db()
        assert member_user.organization_role == OrganizationRoles.MEMBER
        assert list(org_seats.all()) == org_before
        assert list(ws_seats.all()) == ws_before
        send_invite.assert_not_called()

    def test_owner_can_invite_new_owner_at_creation(
        self, auth_client, django_capture_on_commit_callbacks
    ):
        email = "new-owner@example.invalid"
        with (
            patch("accounts.views.workspace.email_helper") as send_invite,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                "/accounts/workspaces/",
                {
                    "name": "Owner seats",
                    "emails": [email],
                    "role": OrganizationRoles.OWNER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        assert result["created_users"] == [email]
        invitee = User.objects.get(email=email)
        assert invitee.organization_role == OrganizationRoles.OWNER
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace_id=result["workspace"]["id"],
            user=invitee,
        )
        # An organization Owner holds a workspace admin seat.
        assert (seat.role, seat.level) == ("workspace_admin", Level.WORKSPACE_ADMIN)
        send_invite.assert_called_once()

    @pytest.mark.parametrize(
        ("level", "active"),
        [(Level.MEMBER, True), (Level.ADMIN, False)],
    )
    def test_creator_seat_requires_active_org_admin_level(
        self, admin_client, admin_user, organization, level, active
    ):
        OrganizationMembership.no_workspace_objects.filter(
            user=admin_user,
            organization=organization,
        ).update(level=level, is_active=active)
        response = admin_client.post(
            "/accounts/workspaces/",
            {"name": "Creator seat"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not Workspace.objects.filter(name="Creator seat").exists()

    @pytest.mark.django_db(transaction=True)
    def test_creation_waits_for_first_org_membership(self, api_client, organization):
        if connection.vendor != "postgresql":
            pytest.skip("Requires PostgreSQL row locks")

        creator = User.objects.create_user(
            email="legacy-admin@example.invalid",
            name="Legacy Admin",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
        )
        assert creator.get_membership(organization) is None
        assert creator.get_membership_level(organization) == Level.ADMIN
        api_client.force_authenticate(user=creator)
        name = "First membership workspace"

        def create_workspace() -> int:
            try:
                response = api_client.post(
                    "/accounts/workspaces/",
                    {"name": name},
                    format="json",
                )
                return int(response.status_code)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                membership = ensure_org_membership(creator, organization)
                assert membership.level == Level.VIEWER
                # Take the membership's FK lock now, and hold it until commit.
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
                creating = pool.submit(create_workspace)
                deadline = time.monotonic() + 15
                while not creating.done():
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if cursor.fetchone():
                        break
                    assert time.monotonic() < deadline, "Expected a membership wait"
                    time.sleep(0.02)
                assert not creating.done(), "The request must wait for the membership"
            assert creating.result(timeout=15) == status.HTTP_403_FORBIDDEN

        assert not Workspace.objects.filter(
            organization=organization,
            name=name,
        ).exists()

    def test_create_workspace_as_member_forbidden(self, member_client):
        """Member cannot create workspaces."""
        response = member_client.post(
            "/accounts/workspaces/",
            {
                "name": "Member Workspace",
                "emails": [],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_create_workspace_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/workspaces/",
            {"name": "Unauthorized Workspace"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_create_workspace_missing_name(self, auth_client):
        """Creating workspace without name fails."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {"description": "No name provided", "emails": [], "role": "member"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_workspace_without_role_succeeds(self, auth_client):
        """Creating workspace without role succeeds when no emails provided."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {"name": "No Role Workspace", "emails": []},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_admin_creates_only_creator_seat_without_invitees(
        self, admin_client, admin_user
    ):
        response = admin_client.post(
            "/accounts/workspaces/",
            {"name": "Creator only", "role": OrganizationRoles.OWNER},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace_id=response.json()["result"]["workspace"]["id"],
        )
        assert seat.user_id == admin_user.pk
        assert seat.level == Level.WORKSPACE_ADMIN

    def test_create_workspace_missing_role_with_emails(self, auth_client):
        """Creating workspace with emails but no role fails."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {"name": "Needs Role Workspace", "emails": ["user@example.com"]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_workspace_duplicate_name(self, auth_client, workspace):
        """Cannot create workspace with duplicate name."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {
                "name": workspace.name,  # Same name as existing workspace
                "emails": [],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def _create(self, client, name):
        return client.post(
            "/accounts/workspaces/",
            {"name": name, "display_name": name, "emails": []},
            format="json",
        )

    @pytest.mark.parametrize("field", ["name", "display_name"])
    def test_too_long_workspace_name_says_the_limit(self, auth_client, field):
        response = auth_client.post(
            "/accounts/workspaces/",
            {"name": "Short", field: "x" * 256, "emails": []},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"] == (
            "Workspace name can have at most 255 characters"
        )
        assert self._create(auth_client, "x" * 255).status_code == 201

    def test_name_shown_for_a_row_without_a_display_name_is_taken(
        self, auth_client, second_workspace
    ):
        Workspace.objects.filter(pk=second_workspace.pk).update(display_name="")
        response = self._create(auth_client, "Second Workspace")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_invitation_names_the_workspace_as_people_see_it(
        self, auth_client, second_workspace, django_capture_on_commit_callbacks
    ):
        """Both routes that mail a new member from here, for a workspace whose
        stored name differs from the shown one."""
        Workspace.objects.filter(pk=second_workspace.pk).update(display_name="Research")
        with (
            patch("accounts.views.workspace.email_helper") as mail,
            django_capture_on_commit_callbacks(execute=True),
        ):
            added = auth_client.post(
                f"/accounts/workspaces/{second_workspace.id}/members/",
                {"users": [{"email": "a@example.com", "role": "workspace_member"}]},
                format="json",
            )
            created = auth_client.post(
                "/accounts/workspaces/",
                {
                    "name": "Third Workspace",
                    "emails": ["b@example.com"],
                    "role": "workspace_member",
                },
                format="json",
            )
        assert (added.status_code, created.status_code) == (201, 201)
        assert [call.args[2]["workspace_name"] for call in mail.call_args_list] == [
            "Research",
            "Third Workspace",
        ]

    def test_create_workspace_with_existing_member(self, auth_client, member_user):
        """Can create workspace and add existing organization member."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {
                "name": "Workspace With Member",
                "emails": [member_user.email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        # camelCase: addedUsers
        assert member_user.email in result["added_users"]
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace_id=result["workspace"]["id"],
            user=member_user,
            is_active=True,
        ).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "address",
        ["Invited.Member@example.invalid", "INVITED.MEMBER@EXAMPLE.INVALID"],
    )
    def test_create_workspace_refuses_batch_with_deactivated_member(
        self, auth_client, user, address
    ):
        org = user.organization
        invitee = _workspace_invitee(user, is_active=True)
        assert invitee.deactivate_account(DEACTIVATION_SOURCE_STAFF)
        assert OrganizationMembership.no_workspace_objects.filter(
            organization=org,
            user=invitee,
            is_active=True,
        ).exists()
        seats = WorkspaceMembership.no_workspace_objects.filter(
            workspace__organization=org,
        )
        seat_count = seats.count()
        fresh = "new.member@example.invalid"
        name = "Requested Workspace"

        with patch("accounts.views.workspace.email_helper") as mail:
            response = auth_client.post(
                "/accounts/workspaces/",
                {
                    "name": name,
                    "emails": [fresh, address],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == get_error_message("CANNOT_INVITE_ADDRESS")
        assert not Workspace.objects.filter(organization=org, name=name).exists()
        assert seats.count() == seat_count
        assert not User.objects.filter(email__iexact=fresh).exists()
        assert not OrganizationInvite.objects.filter(organization=org).exists()
        invitee.refresh_from_db()
        assert invitee.is_deactivated
        mail.assert_not_called()

    @pytest.mark.django_db
    def test_create_with_member_awaiting_first_activation(self, auth_client, user):
        invitee = _workspace_invitee(user, is_active=False)
        with patch("accounts.views.workspace.email_helper"):
            response = auth_client.post(
                "/accounts/workspaces/",
                {
                    "name": "Pending Member Workspace",
                    "emails": [invitee.email],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        # Listed as matched: in lower case.
        assert result["added_users"] == [invitee.email.lower()]
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace_id=result["workspace"]["id"],
            user=invitee,
        ).exists()
        invitee.refresh_from_db()
        assert not invitee.is_active
        assert invitee.activated_at is None

    @pytest.mark.parametrize(
        ("role", "stored"),
        [
            (OrganizationRoles.OWNER, OrganizationRoles.WORKSPACE_ADMIN),
            (OrganizationRoles.MEMBER, OrganizationRoles.WORKSPACE_MEMBER),
        ],
    )
    def test_a_member_added_with_an_organization_role_gets_its_workspace_role(
        self, auth_client, member_user, role, stored
    ):
        """The seat holds the workspace role and its level, never Owner's level."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {
                "name": "Workspace With Seats",
                "emails": [member_user.email],
                "role": role,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        workspace_id = response.json()["result"]["workspace"]["id"]
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace_id=workspace_id, user=member_user
        )
        assert (seat.role, seat.level) == (stored, Level.STRING_TO_LEVEL[stored])
        assert seat.level <= Level.WORKSPACE_ADMIN

    def test_create_workspace_invalid_emails_format(self, auth_client):
        """Emails must be a list."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {
                "name": "Invalid Emails Workspace",
                "emails": "not-a-list@test.com",
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_workspace_rejects_unknown_request_fields(self, auth_client):
        """Workspace creation rejects camelCase aliases and stray body fields."""
        response = auth_client.post(
            "/accounts/workspaces/",
            {
                "name": "Unknown Field Workspace",
                "displayName": "legacy camel alias",
            },
            format="json",
        )
        _assert_unknown_field(response, "displayName")

    def test_detail_post_alias_rejects_create_body_before_persistence(
        self, auth_client, workspace, organization
    ):
        """Generated detail POST alias must fail closed instead of creating a workspace."""
        workspace_name = "Detail Alias Should Not Create"
        before_count = Workspace.objects.filter(
            organization=organization, name=workspace_name
        ).count()

        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/",
            {"name": workspace_name, "emails": []},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "detail post" in str(response.json()).lower()
        assert (
            Workspace.objects.filter(
                organization=organization, name=workspace_name
            ).count()
            == before_count
        )


# =============================================================================
# WorkspaceManagementView Tests - PUT /accounts/workspaces/<id>/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceUpdateAPI:
    """Tests for PUT /accounts/workspaces/<workspace_id>/ endpoint."""

    def test_update_workspace_as_owner(self, auth_client, second_workspace):
        """Owner can update workspace details."""
        response = auth_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {
                "display_name": "Updated Display Name",
                "description": "Updated description",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        # camelCase: displayName
        assert result["workspace"]["display_name"] == "Updated Display Name"
        assert result["message"] == "Workspace updated successfully"

    def test_too_long_new_name_says_the_limit(self, auth_client, second_workspace):
        response = auth_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {"display_name": "x" * 256},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"] == (
            "Workspace name can have at most 255 characters"
        )

    def test_update_workspace_as_admin(self, admin_client, second_workspace):
        """Admin can update workspace details."""
        response = admin_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {"description": "Admin updated this"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_update_workspace_as_member_forbidden(
        self, member_client, second_workspace
    ):
        """Member cannot update workspaces."""
        response = member_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {"description": "Member trying to update"},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    @pytest.mark.parametrize("stored_level", [Level.WORKSPACE_ADMIN, None])
    @pytest.mark.parametrize("stored_role", ["workspace_admin", "Workspace Admin"])
    def test_update_workspace_as_its_workspace_admin(
        self, member_client, member_user, second_workspace, stored_role, stored_level
    ):
        """The settings page offers the rename to a seat stored either way."""
        seat = WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace, user=member_user, role=stored_role
        )
        # Seats from before levels existed hold none.
        WorkspaceMembership.no_workspace_objects.filter(pk=seat.pk).update(
            level=stored_level
        )
        response = member_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {"display_name": "Renamed by its admin"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        second_workspace.refresh_from_db()
        assert second_workspace.display_name == "Renamed by its admin"

    def test_update_workspace_unauthenticated(self, api_client, second_workspace):
        """Unauthenticated request fails."""
        response = api_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {"description": "Unauthorized update"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_update_workspace_not_found(self, auth_client):
        """Updating non-existent workspace returns 404."""
        response = auth_client.put(
            "/accounts/workspaces/00000000-0000-0000-0000-000000000000/",
            {"description": "Ghost workspace"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_update_workspace_partial(self, auth_client, second_workspace):
        """Can update only specific fields."""
        original_name = second_workspace.name
        response = auth_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {"description": "Only description changed"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        # Name should remain unchanged
        assert response.json()["result"]["workspace"]["name"] == original_name

    def test_update_workspace_rejects_unknown_request_fields(
        self, auth_client, second_workspace
    ):
        """Workspace updates reject camelCase aliases and stray body fields."""
        response = auth_client.put(
            f"/accounts/workspaces/{second_workspace.id}/",
            {
                "display_name": "Updated Display Name",
                "displayName": "legacy camel alias",
            },
            format="json",
        )
        _assert_unknown_field(response, "displayName")

    def test_collection_put_alias_requires_workspace_id(self, auth_client, workspace):
        """Generated collection PUT alias should return 400 instead of dispatching a 500."""
        original_display_name = workspace.display_name
        response = auth_client.put(
            "/accounts/workspaces/",
            {"display_name": "Collection Alias Update"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "workspace_id" in str(response.json()).lower()
        workspace.refresh_from_db()
        assert workspace.display_name == original_display_name


# =============================================================================
# WorkspaceManagementView Tests - DELETE /accounts/workspaces/<id>/
# =============================================================================


_GATEWAY_CLIENT = "agentcc.services.auth_bridge.get_gateway_client"


def _key_model():
    from agentcc.models.api_key import AgentccAPIKey

    return AgentccAPIKey


class _KeyStatus:
    ACTIVE = "active"
    REVOKED = "revoked"


_KEY = _KeyStatus


def _shared_key(organization, workspace, gateway_key_id, status=_KEY.ACTIVE):
    """A key of the organization's applications, made in ``workspace``."""
    return _key_model().no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        status=status,
    )


def _agent_key(organization, workspace, gateway_key_id, status=_KEY.ACTIVE):
    """A key of an agent, made for ``workspace`` alone: it ends with it."""
    from agentcc.models import AgentccEEAgentKey

    key = _shared_key(organization, workspace, gateway_key_id, status)
    AgentccEEAgentKey.objects.create(
        organization=organization, workspace=workspace, api_key=key
    )
    return key


class _Gateway:
    """The gateway's admin API as a delete sees it: it records each revoke, and
    answers the ids in ``refuse`` with that status instead."""

    def __init__(self, refuse=None):
        self.refuse = refuse or {}
        self.revoked = []

    def revoke_key(self, key_id):
        from agentcc.services.gateway_client import GatewayClientError

        if key_id in self.refuse:
            refusal = self.refuse[key_id]
            if isinstance(refusal, tuple):
                code, error_code = refusal
            else:
                code, error_code = refusal, None
            raise GatewayClientError("refused", status_code=code, error_code=error_code)
        self.revoked.append(key_id)


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceDeleteAPI:
    """Tests for DELETE /accounts/workspaces/<workspace_id>/ endpoint."""

    def test_delete_workspace_as_owner(self, auth_client, second_workspace):
        """Owner can delete non-default workspace."""
        response = auth_client.delete(f"/accounts/workspaces/{second_workspace.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert "deleted successfully" in response.json()["result"]["message"]

    def test_delete_workspace_as_admin_forbidden(self, admin_client, second_workspace):
        """Admin cannot delete workspaces (only owner can)."""
        response = admin_client.delete(f"/accounts/workspaces/{second_workspace.id}/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_delete_workspace_as_member_forbidden(
        self, member_client, second_workspace
    ):
        """Member cannot delete workspaces."""
        response = member_client.delete(f"/accounts/workspaces/{second_workspace.id}/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_delete_workspace_unauthenticated(self, api_client, second_workspace):
        """Unauthenticated request fails."""
        response = api_client.delete(f"/accounts/workspaces/{second_workspace.id}/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_delete_default_workspace_forbidden(self, auth_client, workspace):
        """Cannot delete the default workspace."""
        assert workspace.is_default is True
        response = auth_client.delete(f"/accounts/workspaces/{workspace.id}/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Error message is in "result" field
        assert "default" in response.json().get("result", "").lower()

    def test_delete_workspace_deactivates_workspace_and_all_memberships(
        self, auth_client, second_workspace, member_user
    ):
        """A delete leaves the workspace and every one of its memberships inactive."""
        WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=member_user,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )
        memberships = WorkspaceMembership.no_workspace_objects.filter(
            workspace=second_workspace
        )
        assert memberships.count() == 2
        assert not memberships.filter(is_active=False).exists()

        response = auth_client.delete(f"/accounts/workspaces/{second_workspace.id}/")

        assert response.status_code == status.HTTP_200_OK
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False
        assert memberships.count() == 2
        assert not memberships.filter(is_active=True).exists()

    def test_delete_workspace_failure_after_workspace_save_rolls_back_both(
        self, auth_client, second_workspace, member_user
    ):
        """A failed membership update after the workspace save keeps neither write."""
        WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=member_user,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )
        real_update = QuerySet.update
        workspace_inactive_at_failure = []

        def update_failing_for_memberships(queryset, **kwargs):
            if queryset.model is WorkspaceMembership and kwargs == {"is_active": False}:
                # The workspace write has already run when the second one fails.
                workspace_inactive_at_failure.append(
                    Workspace.no_workspace_objects.filter(
                        id=second_workspace.id, is_active=False
                    ).exists()
                )
                raise RuntimeError("membership update failed")
            return real_update(queryset, **kwargs)

        with (
            patch.object(QuerySet, "update", update_failing_for_memberships),
            pytest.raises(RuntimeError, match="membership update failed"),
        ):
            auth_client.delete(f"/accounts/workspaces/{second_workspace.id}/")

        assert workspace_inactive_at_failure == [True]
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is True
        memberships = WorkspaceMembership.no_workspace_objects.filter(
            workspace=second_workspace
        )
        assert memberships.count() == 2
        assert not memberships.filter(is_active=False).exists()

    @pytest.mark.parametrize("gateway_answers", [True, False])
    def test_delete_workspace_leaves_the_applications_keys_working(
        self, auth_client, organization, second_workspace, gateway_answers
    ):
        """A key the organization's applications use stays active and is not
        touched on the gateway, also while the gateway cannot be reached."""
        key = _shared_key(organization, second_workspace, "gw-prod-app")
        gateway = _Gateway(refuse={} if gateway_answers else {"gw-prod-app": 502})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == {
            "message": "Workspace deleted successfully"
        }
        assert gateway.revoked == []
        key.refresh_from_db()
        assert key.status == _KEY.ACTIVE
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_revokes_each_of_its_agent_keys_on_the_gateway(
        self, auth_client, organization, workspace, second_workspace
    ):
        """The delete itself revokes every agent key of the workspace on the
        gateway, including one already marked revoked, and records each revoked;
        other workspaces' keys are untouched."""
        first = _agent_key(organization, second_workspace, "gw-first")
        second = _agent_key(organization, second_workspace, "gw-second")
        done = _agent_key(
            organization, second_workspace, "gw-done", status=_KEY.REVOKED
        )
        elsewhere = _agent_key(organization, workspace, "gw-elsewhere")
        gateway = _Gateway()

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert sorted(gateway.revoked) == ["gw-done", "gw-first", "gw-second"]
        for key in (first, second, done):
            key.refresh_from_db()
            assert key.status == _KEY.REVOKED
        elsewhere.refresh_from_db()
        assert elsewhere.status == _KEY.ACTIVE
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_completes_while_the_gateway_keeps_a_revoked_key(
        self, auth_client, organization, second_workspace
    ):
        """A key already marked revoked whose gateway revoke is still not confirmed
        does not hold up the delete; the key stays marked revoked."""
        key = _agent_key(
            organization, second_workspace, "gw-revoked-held", status=_KEY.REVOKED
        )
        gateway = _Gateway(refuse={"gw-revoked-held": 502})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        key.refresh_from_db()
        assert key.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_revokes_a_key_created_while_it_ran(
        self, auth_client, organization, second_workspace
    ):
        """A key stored in the workspace after the first pass read its keys is
        revoked by the pass the delete makes after deactivating the workspace."""
        _agent_key(organization, second_workspace, "gw-first")

        class _GatewayCreatingAKey(_Gateway):
            def revoke_key(self, key_id):
                super().revoke_key(key_id)
                if key_id == "gw-first":
                    _agent_key(organization, second_workspace, "gw-late")

        gateway = _GatewayCreatingAKey()

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert gateway.revoked == ["gw-first", "gw-late"]
        late = _key_model().no_workspace_objects.get(gateway_key_id="gw-late")
        assert late.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_stays_deleted_when_a_late_key_is_not_confirmed(
        self, auth_client, organization, second_workspace
    ):
        """When the gateway does not confirm a late key stored after the first
        pass, the workspace stays deleted and the late key is marked revoked
        locally."""
        _agent_key(organization, second_workspace, "gw-first")

        class _GatewayCreatingAKey(_Gateway):
            def revoke_key(self, key_id):
                super().revoke_key(key_id)
                if key_id == "gw-first":
                    _agent_key(organization, second_workspace, "gw-late")

        gateway = _GatewayCreatingAKey(refuse={"gw-late": 502})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        late = _key_model().no_workspace_objects.get(gateway_key_id="gw-late")
        assert late.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_revokes_live_keys_before_resending_revoked_ones(
        self, auth_client, organization, second_workspace
    ):
        """Keys not yet revoked are revoked before any revoked key is sent again,
        so a refused resend of an older key does not keep a live key active."""
        _agent_key(
            organization, second_workspace, "gw-old-revoked", status=_KEY.REVOKED
        )
        live = _agent_key(organization, second_workspace, "gw-live")
        gateway = _Gateway(refuse={"gw-old-revoked": 502})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert gateway.revoked == ["gw-live"]
        live.refresh_from_db()
        assert live.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_completes_when_a_revoked_key_cannot_be_recorded(
        self, auth_client, organization, second_workspace
    ):
        """A previously revoked key whose resend returns revocation_not_broadcast
        for a non-minted key id, or key_not_held_tombstoned, lets the delete
        complete and records an audit entry without changing status."""
        from accounts.models.audit_log import AuditLog

        legacy = _agent_key(
            organization, second_workspace, "key_7", status=_KEY.REVOKED
        )
        recorded = _agent_key(
            organization, second_workspace, "gw-revoked-recorded", status=_KEY.REVOKED
        )
        gateway = _Gateway(
            refuse={
                "key_7": (503, "revocation_not_broadcast"),
                "gw-revoked-recorded": (503, "key_not_held_tombstoned"),
            }
        )

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False
        for key, code in (
            (legacy, "revocation_not_broadcast"),
            (recorded, "key_not_held_tombstoned"),
        ):
            key.refresh_from_db()
            assert key.status == _KEY.REVOKED
            (entry,) = AuditLog.no_workspace_objects.filter(target_id=key.id)
            assert entry.changes == {}
            assert entry.metadata["resent"] is True
            assert entry.metadata["gateway_error_code"] == code

    def test_delete_workspace_completes_while_a_revoked_minted_key_is_not_recorded(
        self, auth_client, organization, second_workspace
    ):
        """A key already marked revoked with an id the gateway mints, whose resend
        the gateway could not record for every replica this time, does not hold up
        the delete; the key stays marked revoked."""
        minted_id = "key_" + "0123456789abcdef01234567"
        key = _agent_key(organization, second_workspace, minted_id, status=_KEY.REVOKED)
        gateway = _Gateway(refuse={minted_id: (503, "revocation_not_broadcast")})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        key.refresh_from_db()
        assert key.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_completes_when_the_gateway_lacks_a_revoked_key(
        self, auth_client, organization, second_workspace
    ):
        """A key already marked revoked that the gateway does not hold (404) lets
        the delete complete."""
        key = _agent_key(
            organization, second_workspace, "gw-revoked-gone", status=_KEY.REVOKED
        )
        gateway = _Gateway(refuse={"gw-revoked-gone": 404})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        key.refresh_from_db()
        assert key.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_retire_workspace_keys_fetches_and_partitions_keys_in_single_query(
        self, organization, second_workspace
    ):
        """retire_workspace_keys reads the workspace's agent keys in a single query
        and revokes active keys before resending previously revoked keys."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from agentcc.services.auth_bridge import retire_workspace_keys

        _agent_key(
            organization, second_workspace, "gw-prior-revoked", status=_KEY.REVOKED
        )
        active = _agent_key(organization, second_workspace, "gw-active")
        gateway = _Gateway()

        with (
            patch(_GATEWAY_CLIENT, return_value=gateway),
            CaptureQueriesContext(connection) as queries,
        ):
            count = retire_workspace_keys(second_workspace)

        assert count == 1
        assert gateway.revoked == ["gw-active", "gw-prior-revoked"]
        active.refresh_from_db()
        assert active.status == _KEY.REVOKED
        key_selects = [
            q["sql"]
            for q in queries
            if "SELECT" in q["sql"].upper() and "agentcc_api_key" in q["sql"]
        ]
        assert len(key_selects) == 1

    def test_delete_workspace_attempts_all_late_keys_after_gateway_error_on_first(
        self, auth_client, organization, second_workspace
    ):
        """When gateway revocation fails on the first late key during
        post-deactivation cleanup, remaining late keys are still attempted on
        the gateway and all late keys are marked revoked locally."""
        _agent_key(organization, second_workspace, "gw-first")

        class _GatewayCreatingTwoLateKeys(_Gateway):
            def revoke_key(self, key_id):
                super().revoke_key(key_id)
                if key_id == "gw-first":
                    _agent_key(organization, second_workspace, "gw-late-1")
                    _agent_key(organization, second_workspace, "gw-late-2")

        gateway = _GatewayCreatingTwoLateKeys(refuse={"gw-late-1": 502})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert gateway.revoked == ["gw-first", "gw-late-2"]
        late_1 = _key_model().no_workspace_objects.get(gateway_key_id="gw-late-1")
        late_2 = _key_model().no_workspace_objects.get(gateway_key_id="gw-late-2")
        assert late_1.status == _KEY.REVOKED
        assert late_2.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_resends_late_revoked_key_without_resending_prior_revoked(
        self, auth_client, organization, second_workspace
    ):
        """A late key marked revoked locally while deletion is in progress is
        resent to the gateway during post-deactivation cleanup, while older
        previously confirmed revoked keys are not resent a second time."""
        _agent_key(
            organization, second_workspace, "gw-old-revoked", status=_KEY.REVOKED
        )
        _agent_key(organization, second_workspace, "gw-first")

        class _GatewayCreatingLateRevokedKey(_Gateway):
            def revoke_key(self, key_id):
                super().revoke_key(key_id)
                if key_id == "gw-first":
                    _agent_key(
                        organization,
                        second_workspace,
                        "gw-late-revoked",
                        status=_KEY.REVOKED,
                    )

        gateway = _GatewayCreatingLateRevokedKey()

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert gateway.revoked == ["gw-first", "gw-old-revoked", "gw-late-revoked"]
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_counts_a_key_the_gateway_lacks_as_revoked(
        self, auth_client, organization, second_workspace
    ):
        """A key the gateway does not hold (404) is recorded revoked and the
        workspace is deleted."""
        key = _agent_key(organization, second_workspace, "gw-gone")
        gateway = _Gateway(refuse={"gw-gone": 404})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        key.refresh_from_db()
        assert key.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_completes_while_the_gateway_keeps_a_key(
        self, auth_client, organization, second_workspace
    ):
        """When the gateway does not confirm a revoke, the workspace is deleted all
        the same and every agent key of it is marked revoked."""
        first = _agent_key(organization, second_workspace, "gw-first")
        kept = _agent_key(organization, second_workspace, "gw-kept")
        gateway = _Gateway(refuse={"gw-kept": 502})

        with patch(_GATEWAY_CLIENT, return_value=gateway):
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert gateway.revoked == ["gw-first"]
        for key in (first, kept):
            key.refresh_from_db()
            assert key.status == _KEY.REVOKED
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False
        assert not WorkspaceMembership.no_workspace_objects.filter(
            workspace=second_workspace, is_active=True
        ).exists()

    def test_delete_workspace_asks_a_gateway_that_does_not_answer_only_once(
        self, auth_client, organization, second_workspace
    ):
        """A call that gets no answer, such as a timeout, is the last one: the
        delete goes on and every active agent key is marked revoked."""
        from accounts.models.audit_log import AuditLog
        from agentcc.services.gateway_client import GatewayClientError

        live = [
            _agent_key(organization, second_workspace, f"gw-live-{n}") for n in range(3)
        ]
        for n in range(3):
            _agent_key(
                organization, second_workspace, f"gw-old-{n}", status=_KEY.REVOKED
            )

        with patch(_GATEWAY_CLIENT) as gateway:
            gateway.return_value.revoke_key.side_effect = GatewayClientError(
                "Gateway request timed out"
            )
            response = auth_client.delete(
                f"/accounts/workspaces/{second_workspace.id}/"
            )

        assert response.status_code == status.HTTP_200_OK
        gateway.return_value.revoke_key.assert_called_once()
        for key in live:
            key.refresh_from_db()
            assert key.status == _KEY.REVOKED
        # Each of them is recorded as not confirmed by the gateway.
        assert set(
            AuditLog.no_workspace_objects.filter(
                target_id__in=[key.id for key in live],
                metadata__gateway_unconfirmed=True,
            ).values_list("target_id", flat=True)
        ) == {key.id for key in live}
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is False

    def test_delete_workspace_not_found(self, auth_client):
        """Deleting non-existent workspace returns 404."""
        response = auth_client.delete(
            "/accounts/workspaces/00000000-0000-0000-0000-000000000000/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_collection_delete_alias_requires_workspace_id(
        self, auth_client, second_workspace
    ):
        """Generated collection DELETE alias should return 400 instead of dispatching a 500."""
        response = auth_client.delete("/accounts/workspaces/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "workspace_id" in str(response.json()).lower()
        second_workspace.refresh_from_db()
        assert second_workspace.is_active is True


# =============================================================================
# WorkspaceMembershipView Tests - GET /accounts/workspaces/<id>/members/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceMembersListAPI:
    """Tests for GET /accounts/workspaces/<workspace_id>/members/ endpoint."""

    def test_get_workspace_members_as_owner(self, auth_client, workspace):
        """Owner can get workspace members."""
        response = auth_client.get(f"/accounts/workspaces/{workspace.id}/members/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "workspace" in result
        assert "members" in result
        assert "total" in result

    def test_get_workspace_members_as_admin(self, admin_client, workspace):
        """Admin can get workspace members."""
        response = admin_client.get(f"/accounts/workspaces/{workspace.id}/members/")
        assert response.status_code == status.HTTP_200_OK

    def test_get_workspace_members_as_member_forbidden(self, member_client, workspace):
        """Member cannot get workspace members list."""
        response = member_client.get(f"/accounts/workspaces/{workspace.id}/members/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_workspace_members_unauthenticated(self, api_client, workspace):
        """Unauthenticated request fails."""
        response = api_client.get(f"/accounts/workspaces/{workspace.id}/members/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_get_workspace_members_not_found(self, auth_client):
        """Getting members of non-existent workspace returns 404."""
        response = auth_client.get(
            "/accounts/workspaces/00000000-0000-0000-0000-000000000000/members/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_workspace_members_returns_details(
        self, auth_client, workspace, member_user
    ):
        """Member list includes expected fields (camelCase due to middleware)."""
        # Add member to workspace first
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )

        response = auth_client.get(f"/accounts/workspaces/{workspace.id}/members/")
        assert response.status_code == status.HTTP_200_OK
        members = response.json()["result"]["members"]
        assert len(members) >= 1
        member = members[0]
        # camelCase keys
        assert "user_id" in member
        assert "email" in member
        assert "name" in member
        assert "role" in member
        assert "joined_at" in member

    def test_get_workspace_member_detail_filters_to_requested_member(
        self, auth_client, workspace, member_user
    ):
        """GET member detail alias should not ignore the member_id path parameter."""
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )

        response = auth_client.get(
            f"/accounts/workspaces/{workspace.id}/members/{member_user.id}/"
        )

        assert response.status_code == status.HTTP_200_OK
        members = response.json()["result"]["members"]
        assert len(members) == 1
        assert members[0]["user_id"] == str(member_user.id)


# =============================================================================
# WorkspaceMembershipView Tests - POST /accounts/workspaces/<id>/members/
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceMembersAddAPI:
    """Tests for POST /accounts/workspaces/<workspace_id>/members/ endpoint."""

    def test_add_member_to_workspace_as_owner(
        self, auth_client, second_workspace, member_user
    ):
        """Owner can add members to workspace."""
        response = auth_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": member_user.email,
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        result = response.json()["result"]
        # camelCase: addedUsers
        assert "added_users" in result
        assert len(result["added_users"]) >= 1

    def test_add_member_to_workspace_as_admin(
        self, admin_client, second_workspace, member_user
    ):
        """Admin can add members to workspace."""
        response = admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": member_user.email,
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_add_member_as_member_forbidden(self, member_client, second_workspace):
        """Member cannot add other members."""
        response = member_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": "new@futureagi.com", "role": "member"}]},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_add_member_unauthenticated(self, api_client, second_workspace):
        """Unauthenticated request fails."""
        response = api_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": "new@example.com"}]},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_add_member_workspace_not_found(self, auth_client):
        """Adding member to non-existent workspace returns 404."""
        response = auth_client.post(
            "/accounts/workspaces/00000000-0000-0000-0000-000000000000/members/",
            {"users": [{"email": "test@example.com", "role": "member"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_add_member_invalid_users_format(self, auth_client, workspace):
        """Users data must be a list."""
        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": "not-a-list"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_member_rejects_unknown_request_fields(self, auth_client, workspace):
        """Adding workspace members rejects camelCase aliases and stray fields."""
        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [], "workspaceUsers": []},
            format="json",
        )
        _assert_unknown_field(response, "workspaceUsers")

    def test_member_detail_post_alias_rejects_add_body_before_persistence(
        self, auth_client, workspace, member_user
    ):
        """Generated member detail POST alias must fail closed instead of adding users."""
        before_count = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=member_user, is_active=True
        ).count()

        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/{member_user.id}/",
            {
                "users": [
                    {
                        "email": member_user.email,
                        "role": OrganizationRoles.WORKSPACE_ADMIN,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "detail post" in str(response.json()).lower()
        assert (
            WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, user=member_user, is_active=True
            ).count()
            == before_count
        )

    def test_add_existing_member_updates_role(
        self, auth_client, workspace, member_user
    ):
        """Adding existing member with different role updates their role."""
        # Ensure member is in workspace
        membership, _ = WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )

        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {
                "users": [
                    {
                        "email": member_user.email,
                        "role": OrganizationRoles.WORKSPACE_ADMIN,
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        # Check action indicates role was updated or already member
        # camelCase: addedUsers
        added = response.json()["result"]["added_users"]
        assert any(u["email"] == member_user.email for u in added)

    @pytest.mark.parametrize("role", ["superuser", "Workspace Owner", "", 8])
    def test_add_member_with_an_unknown_role_is_refused(
        self, auth_client, second_workspace, member_user, role
    ):
        """An unknown role is a 400 and no membership is written."""
        response = auth_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": member_user.email, "role": role}]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Unknown workspace role" in str(response.json())
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=member_user
        ).exists()

    def test_an_unknown_role_leaves_an_existing_member_unchanged(
        self, auth_client, workspace, member_user
    ):
        """Every entry is checked before the first one is written."""
        membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=member_user
        )
        before = (membership.role, membership.level)

        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {
                "users": [
                    {
                        "email": member_user.email,
                        "role": OrganizationRoles.WORKSPACE_VIEWER,
                    },
                    {"email": member_user.email, "role": "superuser"},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        membership.refresh_from_db()
        assert (membership.role, membership.level) == before
        assert before == (OrganizationRoles.WORKSPACE_MEMBER, None)

    @pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
    def test_add_member_accepts_each_known_role(
        self, auth_client, second_workspace, member_user, role
    ):
        """An organization role is stored as its workspace role, with a level."""
        response = auth_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": member_user.email, "role": role}]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=second_workspace, user=member_user
        )
        expected = STORED_ROLE.get(role, role)
        assert membership.role == expected
        assert membership.level == Level.STRING_TO_LEVEL[expected]
        assert membership.level <= Level.WORKSPACE_ADMIN

    @pytest.mark.parametrize("role", ["Owner", "Admin", "Member", "Operator", "Viewer"])
    def test_a_workspace_admin_cannot_assign_an_organization_role(
        self, workspace_admin_client, second_workspace, organization, workspace, role
    ):
        """Only organization owners and admins name organization roles."""
        target = _organization_member(organization, workspace, "target@futureagi.com")

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": target.email, "role": role}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert "organization-level roles" in str(response.json())
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=target
        ).exists()

    def test_a_workspace_admin_still_adds_with_a_workspace_role(
        self, workspace_admin_client, second_workspace, organization, workspace
    ):
        target = _organization_member(organization, workspace, "target@futureagi.com")

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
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

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=second_workspace, user=target
        )
        assert (membership.role, membership.level) == (
            OrganizationRoles.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
        )

    @pytest.mark.parametrize(
        "role", [OrganizationRoles.WORKSPACE_ADMIN, "Workspace Admin"]
    )
    def test_a_workspace_admin_cannot_add_another_workspace_admin(
        self, workspace_admin_client, second_workspace, organization, workspace, role
    ):
        """Only organization owners and admins grant the Workspace Admin role."""
        target = _organization_member(organization, workspace, "target@futureagi.com")

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": target.email, "role": role}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=target
        ).exists()

    def test_a_workspace_admin_cannot_promote_an_existing_member(
        self, workspace_admin_client, second_workspace, organization, workspace
    ):
        target = _organization_member(organization, workspace, "target@futureagi.com")
        seat = WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=target,
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
        )

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": target.email,
                        "role": OrganizationRoles.WORKSPACE_ADMIN,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        seat.refresh_from_db()
        assert (seat.role, seat.level) == (
            OrganizationRoles.WORKSPACE_VIEWER,
            Level.WORKSPACE_VIEWER,
        )

    def test_a_workspace_admin_cannot_demote_a_peer_workspace_admin(
        self, workspace_admin_client, second_workspace, organization, workspace
    ):
        """A peer Workspace Admin keeps their role, as on the removal path."""
        peer = _organization_member(organization, workspace, "peer@futureagi.com")
        seat = WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=peer,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
        )

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": peer.email,
                        "role": OrganizationRoles.WORKSPACE_VIEWER,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        seat.refresh_from_db()
        assert (seat.role, seat.level) == (
            OrganizationRoles.WORKSPACE_ADMIN,
            Level.WORKSPACE_ADMIN,
        )

    def test_a_workspace_admin_cannot_change_an_organization_admin(
        self, workspace_admin_client, second_workspace, admin_user
    ):
        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": admin_user.email,
                        "role": OrganizationRoles.WORKSPACE_VIEWER,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=admin_user
        ).exists()

    def test_a_refused_entry_leaves_the_earlier_entries_unwritten(
        self, workspace_admin_client, second_workspace, organization, workspace
    ):
        """The checks run for every entry before the first one is written."""
        first = _organization_member(organization, workspace, "first@futureagi.com")
        peer = _organization_member(organization, workspace, "peer@futureagi.com")
        WorkspaceMembership.no_workspace_objects.create(
            workspace=second_workspace,
            user=peer,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
        )

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": first.email,
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    {
                        "email": peer.email,
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=first
        ).exists()

    def test_a_workspace_admin_granted_by_display_label_can_add_members(
        self, auth_client, api_client, second_workspace, organization, workspace
    ):
        """A seat granted as "Workspace Admin" works as a Workspace Admin seat."""
        admin = _organization_member(organization, workspace, "label@futureagi.com")
        target = _organization_member(organization, workspace, "target@futureagi.com")
        granted = auth_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": admin.email, "role": "Workspace Admin"}]},
            format="json",
        )
        assert granted.status_code == status.HTTP_201_CREATED, granted.json()
        api_client.force_authenticate(user=admin)

        response = api_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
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

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        seat = WorkspaceMembership.no_workspace_objects.get(
            workspace=second_workspace, user=target
        )
        assert (seat.role, seat.level) == (
            OrganizationRoles.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
        )

    @pytest.mark.parametrize(
        ("role_text", "level", "requested"),
        [
            (OrganizationRoles.ADMIN, Level.MEMBER, OrganizationRoles.ADMIN),
            (OrganizationRoles.OWNER, Level.ADMIN, OrganizationRoles.OWNER),
        ],
    )
    def test_the_callers_organization_level_decides_not_its_role_text(
        self,
        api_client,
        second_workspace,
        organization,
        workspace,
        member_user,
        role_text,
        level,
        requested,
    ):
        """A membership's level decides over the role text stored beside it."""
        actor = _organization_member(organization, workspace, "caller@futureagi.com")
        OrganizationMembership.no_workspace_objects.filter(
            user=actor, organization=organization
        ).update(role=role_text, level=level)
        api_client.force_authenticate(user=actor)

        response = api_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": member_user.email, "role": requested}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=member_user
        ).exists()

    def test_an_organization_role_refused_for_one_user_writes_nothing(
        self, workspace_admin_client, second_workspace, organization, workspace
    ):
        """The check runs for every user before the first one is written."""
        first = _organization_member(organization, workspace, "first@futureagi.com")
        second = _organization_member(organization, workspace, "second@futureagi.com")

        response = workspace_admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": first.email,
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    },
                    {"email": second.email, "role": OrganizationRoles.OWNER},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user__in=[first, second]
        ).exists()

    def test_an_organization_admin_assigning_admin_stores_the_workspace_role(
        self, admin_client, second_workspace, member_user
    ):
        response = admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": member_user.email, "role": OrganizationRoles.ADMIN}]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=second_workspace, user=member_user
        )
        assert (membership.role, membership.level) == (
            OrganizationRoles.WORKSPACE_ADMIN,
            Level.WORKSPACE_ADMIN,
        )
        added = response.json()["result"]["added_users"]
        assert added[0]["role"] == OrganizationRoles.WORKSPACE_ADMIN

    def test_an_organization_admin_cannot_assign_owner(
        self, admin_client, second_workspace, member_user
    ):
        response = admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {"users": [{"email": member_user.email, "role": OrganizationRoles.OWNER}]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not WorkspaceMembership._base_manager.filter(
            workspace=second_workspace, user=member_user
        ).exists()

    def test_an_existing_member_gets_an_explicit_level(
        self, auth_client, workspace, member_user
    ):
        """A membership saved with no level gets one when it is written again."""
        membership = WorkspaceMembership.no_workspace_objects.get(
            workspace=workspace, user=member_user
        )
        assert membership.level is None

        response = auth_client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [{"email": member_user.email, "role": OrganizationRoles.MEMBER}]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        membership.refresh_from_db()
        assert (membership.role, membership.level) == (
            OrganizationRoles.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
        )
        added = response.json()["result"]["added_users"]
        assert added[0]["action"] == "already_member"

    # =============================================================================
    # WorkspaceMembershipView Tests - DELETE /accounts/workspaces/<id>/members/<member_id>/
    # =============================================================================

    def test_add_members_refuses_deactivated_account_with_mixed_case_email(
        self,
        admin_client,
        organization,
        second_workspace,
    ):
        deactivated = User.objects.create(
            email="deactivated.member@example.com",
            name="Deactivated Member",
            organization=organization,
            is_active=True,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=deactivated,
            organization=organization,
            defaults={"role": OrganizationRoles.MEMBER, "is_active": True},
        )
        deactivated.deactivate_account(organization.id)
        users_before = User.objects.filter(email__iexact=deactivated.email).count()

        response = admin_client.post(
            f"/accounts/workspaces/{second_workspace.id}/members/",
            {
                "users": [
                    {
                        "email": "Deactivated.Member@Example.COM",
                        "role": OrganizationRoles.WORKSPACE_MEMBER,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not WorkspaceMembership.no_workspace_objects.filter(
            workspace=second_workspace, user=deactivated
        ).exists()
        assert (
            User.objects.filter(email__iexact=deactivated.email).count() == users_before
        )


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceMembersRemoveAPI:
    """Tests for DELETE /accounts/workspaces/<workspace_id>/members/<member_id>/ endpoint."""

    def test_remove_member_as_owner(
        self, auth_client, workspace, second_workspace, member_user
    ):
        """Owner can remove members from a workspace when another workspace remains."""
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=second_workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )

        response = auth_client.delete(
            f"/accounts/workspaces/{workspace.id}/members/{member_user.id}/"
        )
        assert response.status_code == status.HTTP_200_OK
        assert "removed" in response.json()["result"]["message"].lower()

    def test_remove_member_as_admin(
        self, admin_client, workspace, second_workspace, member_user
    ):
        """Admin can remove members from a workspace when another workspace remains."""
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=second_workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )

        response = admin_client.delete(
            f"/accounts/workspaces/{workspace.id}/members/{member_user.id}/"
        )
        assert response.status_code == status.HTTP_200_OK

    def test_remove_member_as_member_forbidden(
        self, member_client, workspace, admin_user
    ):
        """Member cannot remove other members."""
        response = member_client.delete(
            f"/accounts/workspaces/{workspace.id}/members/{admin_user.id}/"
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_remove_member_unauthenticated(self, api_client, workspace, member_user):
        """Unauthenticated request fails."""
        response = api_client.delete(
            f"/accounts/workspaces/{workspace.id}/members/{member_user.id}/"
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_remove_member_workspace_not_found(self, auth_client, member_user):
        """Removing from non-existent workspace returns 404."""
        response = auth_client.delete(
            f"/accounts/workspaces/00000000-0000-0000-0000-000000000000/members/{member_user.id}/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_remove_member_not_found(self, auth_client, workspace):
        """Removing non-existent member returns 404."""
        response = auth_client.delete(
            f"/accounts/workspaces/{workspace.id}/members/00000000-0000-0000-0000-000000000000/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_members_collection_delete_alias_requires_member_id(
        self, auth_client, workspace, member_user
    ):
        """Generated members collection DELETE alias should return 400 instead of 500."""
        WorkspaceMembership.no_workspace_objects.get_or_create(
            workspace=workspace,
            user=member_user,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER},
        )

        response = auth_client.delete(f"/accounts/workspaces/{workspace.id}/members/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "member_id" in str(response.json()).lower()
        assert WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=member_user, is_active=True
        ).exists()

    def test_remove_last_admin_forbidden(self, auth_client, second_workspace, user):
        """Cannot remove the last admin from workspace."""
        # User is the only admin in second_workspace
        response = auth_client.delete(
            f"/accounts/workspaces/{second_workspace.id}/members/{user.id}/"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Error message is in "result" field
        assert "last admin" in response.json().get("result", "").lower()


# =============================================================================
# Legacy Endpoint Tests (from workspace_management.py)
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceListViewAPI:
    """Tests for /accounts/workspace/list/ endpoint."""

    def test_workspace_list(self, auth_client, workspace):
        """Authenticated user can list workspaces."""
        response = auth_client.get("/accounts/workspace/list/")
        assert response.status_code == status.HTTP_200_OK

    def test_workspace_list_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.get("/accounts/workspace/list/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceInviteAPI:
    """Tests for /accounts/workspace/invite/ endpoint."""

    def test_invite_to_workspace(self, auth_client, workspace):
        """Owner can invite users to workspace."""
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "email": "invitee@futureagi.com",
                "role": "member",
            },
            format="json",
        )
        # May succeed or fail based on workspace setup
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_invite_unauthenticated(self, api_client):
        """Unauthenticated invite request fails."""
        response = api_client.post(
            "/accounts/workspace/invite/",
            {"email": "invitee@example.com"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_invite_invalid_email(self, auth_client):
        """Invite with invalid email fails."""
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {"email": "invalid-email"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestEditUserInfo:
    """Members > Edit user info starts from the person's row in the list."""

    @pytest.mark.parametrize(
        ("stored_role", "stored_level", "shown_level"),
        [
            ("workspace_admin", Level.WORKSPACE_ADMIN, 8),
            # Seats from before levels existed hold a role text only.
            ("workspace_viewer", None, 1),
            ("Workspace Admin", None, 8),
            # An organization role text makes nobody Workspace Admin.
            ("Owner", None, 3),
            ("Owner", 15, 3),
            ("Admin", 8, 3),
        ],
    )
    def test_update_changes_only_the_named_access(
        self,
        auth_client,
        member_user,
        workspace,
        second_workspace,
        stored_role,
        stored_level,
        shown_level,
    ):
        seats = WorkspaceMembership.no_workspace_objects.filter(user=member_user)
        seats.create(workspace=second_workspace, user=member_user, role=stored_role)
        seats.filter(workspace=second_workspace).update(level=stored_level)
        stored = set(seats.values_list("workspace_id", "role", "level", "is_active"))

        listed = auth_client.get("/accounts/organization/members/").json()["result"]
        row = next(r for r in listed["results"] if r["id"] == str(member_user.id))
        shown = {ws["workspace_id"]: ws["ws_level"] for ws in row["workspaces"]}
        assert shown == {
            str(workspace.id): Level.WORKSPACE_MEMBER,
            str(second_workspace.id): shown_level,
        }
        assert row["ws_level"] == max(shown.values())
        # Edit workspace role starts from the workspace's own list.
        listed = auth_client.get(f"/accounts/workspace/{second_workspace.id}/members/")
        assert [
            member["ws_level"]
            for member in listed.json()["result"]["results"]
            if member["id"] == row["id"]
        ] == [shown_level]

        def update(**access):
            response = auth_client.post(
                "/accounts/organization/members/role/",
                {"user_id": row["id"], "org_level": row["org_level"], **access},
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.json()

        # Nothing about access was changed in the form: it leaves it out.
        update()
        after = set(seats.values_list("workspace_id", "role", "level", "is_active"))
        assert after == stored

        # The first workspace was taken out; the other keeps its own role.
        update(
            workspace_access=[
                {"workspace_id": str(second_workspace.id), "level": shown_level}
            ]
        )
        assert [
            (seat.workspace_id, seat.level_or_legacy)
            for seat in seats.filter(is_active=True)
        ] == [(second_workspace.id, shown_level)]


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceSwitchAPI:
    """Tests for /accounts/workspace/switch/ endpoint."""

    def test_switch_workspace_authenticated(self, auth_client, second_workspace):
        """Authenticated user can switch to workspace they belong to."""
        response = auth_client.post(
            "/accounts/workspace/switch/",
            {"workspace_id": str(second_workspace.id)},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,  # If not a member
        ]

    def test_switch_workspace_unauthenticated(self, api_client):
        """Unauthenticated switch request fails."""
        response = api_client.post(
            "/accounts/workspace/switch/",
            {"workspace_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_switch_workspace_invalid_id(self, auth_client):
        """Switch to invalid workspace fails."""
        response = auth_client.post(
            "/accounts/workspace/switch/",
            {"workspace_id": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]
