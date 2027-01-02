"""
Signup & Account API Tests

Tests for user registration, logout, password reset, and account management.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import call, patch

import pytest
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.db import OperationalError, connection, connections, transaction
from django.test import override_settings
from psycopg.errors import LockNotAvailable
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import DEACTIVATION_SOURCE_STAFF
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context


def assert_unknown_field(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["details"][field_name] == ["Unknown field."]


@pytest.fixture
def second_user(organization, db):
    """Create a second user in the same organization for testing."""
    from accounts.models import User
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create_user(
        email="seconduser@test.com",
        password="testpassword123",
        name="Second User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )


@pytest.fixture
def second_user_client(second_user):
    """API client authenticated as second user."""
    client = APIClient()
    client.force_authenticate(user=second_user)
    return client


@pytest.fixture
def owner_user(organization, db):
    """Create an owner user in the organization."""
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    user = User.objects.create_user(
        email="owner@test.com",
        password="testpassword123",
        name="Owner User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    return user


@pytest.fixture
def owner_client(owner_user):
    """API client authenticated as owner."""
    client = APIClient()
    client.force_authenticate(user=owner_user)
    return client


@pytest.fixture
def other_org_user(db):
    """Create a user in a different organization for IDOR tests."""
    from accounts.models import Organization, User
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(name="Other Test Org")
    return User.objects.create_user(
        email="otheruser@other-org.com",
        password="testpassword123",
        name="Other Org User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )


@pytest.fixture
def other_org_client(other_org_user):
    """API client authenticated as user from different organization."""
    client = APIClient()
    client.force_authenticate(user=other_org_user)
    return client


@pytest.mark.integration
@pytest.mark.api
class TestSignupAPI:
    """Tests for /accounts/signup/ endpoint."""

    @patch.dict("os.environ", {"ENV_TYPE": "local"})
    @patch("tfc.temporal.drop_in.start_activity")
    def test_signup_with_valid_data(self, mock_start_activity, api_client, db):
        """User can register with valid data."""
        from accounts.models import User

        email = "newuser@signup-test.dev"
        response = api_client.post(
            "/accounts/signup/",
            {
                "email": email,
                "password": "SecurePass123!",
                "full_name": "New User",
                "company_name": "Test Org",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        created_user = User.objects.get(email=email)
        assert created_user.name == "New User"
        assert created_user.organization is not None
        assert created_user.is_active is True

    def test_signup_with_existing_email(self, api_client, user):
        """Signup fails with already registered email."""
        response = api_client.post(
            "/accounts/signup/",
            {
                "email": user.email,
                "password": "SecurePass123!",
                "name": "Duplicate User",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_signup_with_invalid_email(self, api_client, db):
        """Signup fails with invalid email format."""
        response = api_client.post(
            "/accounts/signup/",
            {
                "email": "invalid-email",
                "password": "SecurePass123!",
                "name": "Test User",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_signup_with_missing_email(self, api_client, db):
        """Signup fails when email is missing."""
        response = api_client.post(
            "/accounts/signup/",
            {
                "password": "SecurePass123!",
                "name": "Test User",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_signup_with_missing_password(self, api_client, db):
        """Signup fails when password is missing."""
        response = api_client.post(
            "/accounts/signup/",
            {
                "email": "test@futureagi.com",
                "name": "Test User",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestLogoutAPI:
    """Tests for /accounts/logout/ endpoint."""

    def test_logout_authenticated_user(self, api_client, user):
        """Authenticated user can logout."""
        from django.utils import timezone

        from accounts.authentication import generate_encrypted_message
        from accounts.models.auth_token import AuthToken, AuthTokenType

        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        access_token = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(access.id)}
        )

        response = api_client.post(
            "/accounts/logout/",
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {access_token}",
        )

        assert response.status_code == status.HTTP_200_OK
        access.refresh_from_db()
        assert access.is_active is False

    def test_logout_unauthenticated_user(self, api_client):
        """Unauthenticated logout request fails."""
        response = api_client.post("/accounts/logout/", format="json")
        # API returns 400 for missing refresh token
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
class TestPasswordResetAPI:
    """Tests for password reset endpoints."""

    def test_initiate_password_reset_valid_email(self, api_client, user):
        """Can initiate password reset for existing user."""
        response = api_client.post(
            "/accounts/password-reset-initiate/",
            {"email": user.email},
            format="json",
        )
        # Should return success even if email doesn't exist (security)
        assert response.status_code == status.HTTP_200_OK

    def test_reset_link_not_logged(self, api_client, user):
        """Issuing a reset link logs no part of the link, even under DEBUG."""
        with (
            override_settings(DEBUG=True),
            patch("accounts.views.signup.is_oss", return_value=False),
            patch(
                "accounts.views.signup.oss_reset_link_in_response",
                return_value=False,
            ),
            patch("accounts.services.password_reset.email_helper") as mail,
            patch("accounts.services.password_reset.logger") as logger,
        ):
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        mail.assert_called_once()
        context = mail.call_args[0][2]
        logged = str(logger.mock_calls)
        assert user.email not in logged
        assert context["token"] not in logged
        assert context["uid"] not in logged
        assert "/auth/jwt/verify/" not in logged
        # The issuance is still recorded, by row id only.
        from accounts.authentication import decrypt_message

        issued = [
            call
            for call in logger.info.call_args_list
            if call.args and call.args[0] == "password_reset_link_issued"
        ]
        assert len(issued) == 1
        assert issued[0].kwargs == {
            "user_id": str(user.id),
            "reset_token_id": decrypt_message(context["token"])["id"],
        }

    def test_initiate_password_reset_nonexistent_email(self, api_client, db):
        """Password reset for nonexistent email still returns success (security)."""
        response = api_client.post(
            "/accounts/password-reset-initiate/",
            {"email": "nonexistent@futureagi.com"},
            format="json",
        )
        # Should return success to prevent email enumeration
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]

    def test_initiate_password_reset_invalid_email(self, api_client, db):
        """Password reset with invalid email format."""
        response = api_client.post(
            "/accounts/password-reset-initiate/",
            {"email": "invalid-email"},
            format="json",
        )
        # API may accept any string and return success for security
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_initiate_password_reset_rejects_unknown_request_fields(
        self, api_client, db
    ):
        response = api_client.post(
            "/accounts/password-reset-initiate/",
            {
                "email": "person@example.com",
                "emailAddress": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "emailAddress")

    def test_password_reset_confirm_invalid_token(self, api_client, db):
        """Password reset confirm with invalid token fails."""
        response = api_client.post(
            "/accounts/password-reset-confirm/invalid-uid/invalid-token/",
            {"password": "NewSecurePass123!"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]

    def test_password_reset_confirm_rejects_unknown_request_fields(
        self, api_client, db
    ):
        response = api_client.post(
            "/accounts/password-reset-confirm/invalid-uid/invalid-token/",
            {
                "new_password": "NewSecurePass123!",
                "repeat_password": "NewSecurePass123!",
                "newPassword": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "newPassword")


@pytest.mark.integration
@pytest.mark.api
class TestAcceptInvitationAPI:
    """Tests for /accounts/accept-invitation/<uid>/<token>/ endpoint."""

    def test_accept_invitation_rejects_unknown_request_fields(self, api_client, db):
        response = api_client.post(
            "/accounts/accept-invitation/invalid-uid/invalid-token/",
            {
                "new_password": "NewSecurePass123!",
                "repeat_password": "NewSecurePass123!",
                "newPassword": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "newPassword")


@pytest.mark.integration
@pytest.mark.api
class TestUserProfileAPI:
    """Tests for user profile endpoints."""

    def test_get_user_profile_authenticated(self, auth_client, user):
        """Authenticated user can get their profile."""
        response = auth_client.get("/accounts/get-user-profile-details/")
        assert response.status_code == status.HTTP_200_OK

    def test_get_user_profile_unauthenticated(self, api_client):
        """Unauthenticated user cannot get profile."""
        response = api_client.get("/accounts/get-user-profile-details/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_update_user(self, auth_client, user):
        """Authenticated user can update their profile."""
        response = auth_client.post(
            "/accounts/update-user/",
            {"user_id": str(user.id), "name": "Updated Name"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        assert user.name == "Updated Name"

    def test_update_user_full_name(self, auth_client, user):
        """Authenticated user can update their full name."""
        response = auth_client.post(
            "/accounts/update-user-full-name/",
            {"name": "New Full Name"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        assert user.name == "New Full Name"

    def test_update_user_unauthenticated(self, api_client):
        """Unauthenticated user cannot update profile."""
        response = api_client.post(
            "/accounts/update-user/",
            {"name": "Hacker"},
            format="json",
        )
        # API may return 400 for validation before auth check
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestSignupEmailValidation:
    """Tests for email validation in signup."""

    def test_signup_with_empty_email(self, api_client, db):
        """Signup fails when email is empty string."""
        response = api_client.post(
            "/accounts/signup/",
            {
                "email": "",
                "password": "SecurePass123!",
                "name": "Test User",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_signup_email_case_insensitive(self, api_client, user):
        """Signup recognizes existing email case-insensitively."""
        response = api_client.post(
            "/accounts/signup/",
            {
                "email": user.email.upper(),  # Use uppercase version
                "password": "SecurePass123!",
                "name": "Test User",
            },
            format="json",
        )
        # Should fail - user already exists
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestDeleteUsersAPI:
    """Tests for /accounts/delete-users/ endpoint."""

    @pytest.fixture
    def admin_client(self, organization: Organization) -> APIClient:
        admin = User.objects.create_user(
            email="admin@example.invalid",
            organization=organization,
            organization_role="Admin",
        )
        OrganizationMembership.objects.create(
            organization=organization,
            user=admin,
            role="Admin",
            level=Level.ADMIN,
        )
        client = APIClient()
        client.force_authenticate(user=admin)
        return client

    def test_delete_users_rejects_unknown_request_fields(self, owner_client):
        response = owner_client.delete(
            "/accounts/delete-users/",
            {
                "user_ids": [],
                "userIds": ["legacy camel alias"],
            },
            format="json",
        )

        assert_unknown_field(response, "userIds")

    def test_delete_users_unauthenticated(self, api_client, second_user):
        """Unauthenticated request fails."""
        response = api_client.delete(
            "/accounts/delete-users/",
            {"user_ids": [str(second_user.id)]},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_cannot_delete_own_account(self, auth_client, user):
        """Cannot delete your own account."""
        response = auth_client.delete(
            "/accounts/delete-users/",
            {"user_ids": [str(user.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["status"] is False
        assert data["type"] == "validation_error"
        assert data["code"] == "invalid"
        assert data["detail"] == "Cannot delete your own account. Please try again."
        assert data["message"] == data["detail"]
        assert data["error"] == data["detail"]
        assert data["result"] == data["detail"]

    def test_delete_user_same_org(self, owner_client, second_user):
        """Owner can delete user in same organization."""
        from accounts.models import User

        user_id = second_user.id
        response = owner_client.delete(
            "/accounts/delete-users/",
            {"user_ids": [str(user_id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert not User.objects.filter(pk=user_id).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("role", "row_level", "row_active", "has_offer"),
        [
            pytest.param("Member", Level.ADMIN, True, False, id="active-peer"),
            pytest.param("Owner", None, False, False, id="legacy-owner"),
            pytest.param("Member", Level.ADMIN, False, False, id="inactive-peer"),
            pytest.param("Member", Level.MEMBER, False, True, id="offer-with-row"),
            pytest.param("Member", None, False, True, id="offer-without-row"),
        ],
    )
    def test_admin_deletes_only_lower_ranked_targets(
        self, admin_client, organization, role, row_level, row_active, has_offer
    ):
        target = User.objects.create_user(
            email="target@example.invalid",
            organization=organization,
            organization_role=role,
            is_active=not has_offer,
        )
        if row_level is not None:
            OrganizationMembership.objects.create(
                user=target,
                organization=organization,
                level=row_level,
                role=Level.to_org_string(row_level),
                is_active=row_active,
            )
        if has_offer:
            for email, level in (
                (target.email.upper(), Level.ADMIN),
                (target.email, Level.VIEWER),
            ):
                OrganizationInvite.objects.create(
                    organization=organization,
                    target_email=email,
                    level=level,
                )

        member = User.objects.create_user(
            email="member@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        OrganizationInvite.objects.create(
            organization=Organization.objects.create(name="Other organization"),
            target_email=member.email,
            level=Level.ADMIN,
        )
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=member.email,
            level=Level.ADMIN,
            status=InviteStatus.CANCELLED,
        )
        invites = (
            OrganizationInvite.objects.filter(target_email__iexact=target.email)
            .order_by("pk")
            .values()
        )
        memberships = OrganizationMembership.objects.filter(user=target).values()
        initial_invites = list(invites)
        initial_memberships = list(memberships)
        target_id, member_id = str(target.pk), str(member.pk)
        with patch("accounts.views.signup.clear_user_redis_cache") as clear_cache:
            response = admin_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [target_id, member_id]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {
                "user_id": target_id,
                "error": "You cannot delete a user at or above your own level.",
            },
            {"user_id": member_id, "message": "User deleted successfully."},
        ]
        clear_cache.assert_called_once_with(member_id)
        target.refresh_from_db()
        assert target.organization_id == organization.pk
        assert target.organization_role == role
        assert target.is_active == (not has_offer)
        assert list(memberships.all()) == initial_memberships
        assert list(invites.all()) == initial_invites
        assert not User.objects.filter(pk=member_id).exists()

    @pytest.mark.django_db(transaction=True)
    def test_rank_check_serializes_membership_restoration(
        self, admin_client, organization
    ):
        if connection.vendor != "postgresql":
            pytest.skip("Requires PostgreSQL row locks")
        target = User.objects.create_user(
            email="restored@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        history = OrganizationMembership.all_objects.create(
            user=target,
            organization=organization,
            level=Level.MEMBER,
            is_active=False,
            deleted=True,
        )
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=target.email,
            level=Level.ADMIN,
        )

        def restore_membership() -> None:
            try:
                with transaction.atomic():
                    rows = OrganizationMembership.all_objects.filter(pk=history.pk)
                    row = rows.select_for_update(nowait=True).get()
                    row.deleted = False
                    row.is_active = True
                    row.role = "Admin"
                    row.level = Level.ADMIN
                    row.save(update_fields=["deleted", "is_active", "role", "level"])
            finally:
                connections.close_all()

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("accounts.views.signup.clear_user_redis_cache") as clear_cache,
        ):
            with transaction.atomic():
                response = admin_client.delete(
                    "/accounts/delete-users/",
                    {"user_ids": [str(target.pk)]},
                    format="json",
                )
                assert response.status_code == status.HTTP_200_OK
                assert response.json() == [
                    {
                        "user_id": str(target.pk),
                        "error": "You cannot delete a user at or above your own level.",
                    }
                ]
                with pytest.raises(OperationalError) as locked:
                    pool.submit(restore_membership).result(timeout=5)
                assert isinstance(locked.value.__cause__, LockNotAvailable)
            pool.submit(restore_membership).result(timeout=5)
        clear_cache.assert_not_called()
        history.refresh_from_db()
        assert history.is_active and not history.deleted
        assert history.level == Level.ADMIN

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "link",
        ["account", "membership", "workspace-inviter", "workspace-creator"],
    )
    def test_admin_retains_peer_and_inviter(self, admin_client, organization, link):
        inviter = User.objects.create_user(
            email="inviter@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        peer = User.objects.create_user(
            email="peer@example.invalid",
            organization=organization,
            organization_role="Admin",
            invited_by=inviter if link == "account" else None,
        )
        membership = OrganizationMembership.objects.create(
            organization=organization,
            user=peer,
            role="Admin",
            level=Level.ADMIN,
            invited_by=inviter if link == "membership" else None,
        )
        workspace = Workspace.objects.create(
            name="Shared workspace",
            organization=organization,
            created_by=inviter if link == "workspace-creator" else peer,
        )
        workspace_member = WorkspaceMembership.objects.create(
            workspace=workspace,
            user=peer,
            organization_membership=membership,
            invited_by=inviter if link == "workspace-inviter" else None,
        )
        with patch("accounts.views.signup.clear_user_redis_cache") as clear_cache:
            response = admin_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [str(peer.pk), str(inviter.pk)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {
                "user_id": str(peer.pk),
                "error": "You cannot delete a user at or above your own level.",
            },
            {
                "user_id": str(inviter.pk),
                "error": "This account cannot be deleted from this organization.",
            },
        ]
        clear_cache.assert_not_called()
        assert User.objects.filter(pk=inviter.pk).exists()
        peer.refresh_from_db()
        membership.refresh_from_db()
        assert peer.invited_by_id == (inviter.pk if link == "account" else None)
        assert membership.invited_by_id == (
            inviter.pk if link == "membership" else None
        )
        assert membership.level == Level.ADMIN
        assert membership.is_active and not membership.deleted
        workspace_member.refresh_from_db()
        assert workspace_member.user_id == peer.pk
        assert workspace_member.workspace_id == workspace.pk
        assert workspace_member.is_active and not workspace_member.deleted

    @pytest.mark.django_db
    def test_default_workspace_retains_sole_member(self, admin_client, organization):
        creator = User.objects.create_user(
            email="creator@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        workspace = Workspace.objects.create(
            name="Default",
            organization=organization,
            created_by=creator,
            is_default=True,
        )
        member = WorkspaceMembership.objects.create(workspace=workspace, user=creator)
        with (
            override_settings(READ_REPLICA_OPT_IN=["Workspace"]),
            patch("tfc.routers._replica_configured", return_value=True),
            patch("accounts.views.signup.clear_user_redis_cache") as clear_cache,
        ):
            assert Workspace._base_manager.all().db == "replica"
            response = admin_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [str(creator.pk)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {
                "user_id": str(creator.pk),
                "error": "This account cannot be deleted from this organization.",
            }
        ]
        clear_cache.assert_not_called()
        workspace.refresh_from_db()
        assert workspace.created_by_id == creator.pk
        assert workspace.is_default and workspace.is_active and not workspace.deleted
        assert WorkspaceMembership.objects.filter(pk=member.pk, user=creator).exists()

    @pytest.mark.django_db(transaction=True)
    def test_each_deletion_requires_an_active_admin(self, admin_client, organization):
        admin = User.objects.get(email="admin@example.invalid")
        first, second = [
            User.objects.create_user(
                email=f"{name}@example.invalid",
                organization=organization,
                organization_role="Member",
            )
            for name in ("first", "second")
        ]

        def deactivate_after_item(_user_id: str) -> None:
            transaction.on_commit(
                lambda: admin.deactivate_account(DEACTIVATION_SOURCE_STAFF)
            )

        with patch(
            "accounts.views.signup.clear_user_redis_cache",
            side_effect=deactivate_after_item,
        ) as clear_cache:
            response = admin_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [str(first.pk), str(second.pk)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {"user_id": str(first.pk), "message": "User deleted successfully."},
            {"user_id": str(second.pk), "error": "Organization admin access required."},
        ]
        clear_cache.assert_called_once_with(str(first.pk))
        admin.refresh_from_db()
        assert not admin.is_active
        assert not User.objects.filter(pk=first.pk).exists()
        assert User.objects.filter(pk=second.pk).exists()

    @pytest.mark.django_db
    def test_deletion_revokes_removed_keys_on_commit(
        self, admin_client, organization, django_capture_on_commit_callbacks
    ):
        member = User.objects.create_user(
            email="member@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        direct = OrgApiKey.objects.create(
            organization=organization,
            type="user",
            user=member,
        )
        minted = OrgApiKey.objects.create(
            organization=organization,
            type="rl_trainer",
            minted_by=member,
        )
        retained = OrgApiKey.objects.create(organization=organization, type="system")
        with (
            patch("accounts.views.signup.clear_user_redis_cache"),
            patch("accounts.key_cache.publish_key_revocation") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = admin_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [str(member.pk)]},
                format="json",
            )
            publish.assert_not_called()

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {"user_id": str(member.pk), "message": "User deleted successfully."}
        ]
        assert publish.call_count == 2
        publish.assert_has_calls(
            [call(key.api_key, key.secret_key) for key in (direct, minted)],
            any_order=True,
        )
        assert not OrgApiKey.objects.filter(pk__in=(direct.pk, minted.pk)).exists()
        assert OrgApiKey.objects.filter(pk=retained.pk).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("active", [True, False])
    def test_admin_retains_member_of_another_org(
        self, admin_client, organization, active
    ):
        member = User.objects.create_user(
            email="member@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        local = OrganizationMembership.objects.create(
            user=member,
            organization=organization,
            level=Level.MEMBER,
        )
        foreign = OrganizationMembership.objects.create(
            user=member,
            organization=Organization.objects.create(name="Other organization"),
            role="Owner",
            level=Level.OWNER,
            is_active=active,
        )
        with patch("accounts.views.signup.clear_user_redis_cache") as clear_cache:
            response = admin_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [str(member.pk)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {
                "user_id": str(member.pk),
                "error": "This account cannot be deleted from this organization.",
            },
        ]
        clear_cache.assert_not_called()
        member.refresh_from_db()
        assert member.organization_id == organization.pk
        assert OrganizationMembership.objects.filter(pk=local.pk, user=member).exists()
        foreign.refresh_from_db()
        assert foreign.user_id == member.pk
        assert foreign.level == Level.OWNER
        assert foreign.is_active == active
        assert not foreign.deleted

    @pytest.mark.django_db
    def test_owner_deletes_ranked_peer_but_retains_unresolved_account(
        self, owner_client, organization
    ):
        peer = User.objects.create_user(
            email="peer@example.invalid",
            organization=organization,
            organization_role="Owner",
        )
        former = User.objects.create_user(
            email="former@example.invalid",
            organization=organization,
            organization_role="Member",
        )
        OrganizationMembership.all_objects.create(
            user=former,
            organization=organization,
            level=Level.MEMBER,
            deleted=True,
        )
        with patch("accounts.views.signup.clear_user_redis_cache") as clear_cache:
            response = owner_client.delete(
                "/accounts/delete-users/",
                {"user_ids": [str(former.pk), str(peer.pk)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {
                "user_id": str(former.pk),
                "error": "You cannot delete a user at or above your own level.",
            },
            {"user_id": str(peer.pk), "message": "User deleted successfully."},
        ]
        clear_cache.assert_called_once_with(str(peer.pk))
        assert User.objects.filter(pk=former.pk).exists()
        assert not User.objects.filter(pk=peer.pk).exists()

    def test_cannot_delete_user_different_org(self, auth_client, other_org_user):
        """Cannot delete user from different organization (IDOR prevention)."""
        original_state = (
            other_org_user.name,
            other_org_user.email,
            other_org_user.organization_id,
        )
        response = auth_client.delete(
            "/accounts/delete-users/",
            {"user_ids": [str(other_org_user.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        other_org_user.refresh_from_db()
        assert (
            other_org_user.name,
            other_org_user.email,
            other_org_user.organization_id,
        ) == original_state

    def test_delete_nonexistent_user(self, auth_client):
        """Deleting nonexistent user returns error in response."""
        user_id = "00000000-0000-0000-0000-000000000000"
        response = auth_client.delete(
            "/accounts/delete-users/",
            {"user_ids": [user_id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {"user_id": user_id, "error": "User does not exist."}
        ]


@pytest.mark.integration
@pytest.mark.api
class TestUpdateUserRoles:
    """Tests for role updates in /accounts/update-user/ endpoint."""

    def test_update_user_rejects_unknown_request_fields(
        self, owner_client, second_user
    ):
        response = owner_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(second_user.id),
                "name": "Updated Name",
                "userId": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "userId")

    def test_owner_can_change_roles(self, owner_client, second_user):
        """Owner can change another user's role."""
        from tfc.constants.roles import OrganizationRoles

        response = owner_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(second_user.id),
                "organization_role": OrganizationRoles.ADMIN,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_workspace_role_sets_org_member_not_admin(
        self, owner_client, second_user, organization
    ):
        """A workspace role string sets the org row to Member, never Admin."""
        from accounts.models.organization_membership import OrganizationMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        membership = OrganizationMembership.objects.create(
            user=second_user,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        response = owner_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(second_user.id),
                "organization_role": OrganizationRoles.WORKSPACE_ADMIN,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        membership.refresh_from_db()
        assert membership.level == Level.MEMBER
        assert membership.role == OrganizationRoles.MEMBER
        assert second_user.get_membership_level(organization) < Level.ADMIN

    def test_role_change_sets_org_role_with_level(
        self, owner_client, second_user, organization
    ):
        """The org row's role name moves together with its level."""
        from accounts.models.organization_membership import OrganizationMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        membership = OrganizationMembership.objects.create(
            user=second_user,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        response = owner_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(second_user.id),
                "organization_role": OrganizationRoles.ADMIN,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        membership.refresh_from_db()
        assert membership.level == Level.ADMIN
        assert membership.role == OrganizationRoles.ADMIN

    def test_member_cannot_change_roles(self, second_user_client, user):
        """Member cannot change roles (only owners can)."""
        from tfc.constants.roles import OrganizationRoles

        response = second_user_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(user.id),
                "organization_role": OrganizationRoles.MEMBER,
            },
            format="json",
        )
        # Should fail - member cannot change roles
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_cannot_demote_last_owner(self, owner_client, owner_user):
        """Cannot demote the last owner of an organization."""
        from tfc.constants.roles import OrganizationRoles

        response = owner_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(owner_user.id),
                "organization_role": OrganizationRoles.MEMBER,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "status": False,
            "type": "validation_error",
            "code": "invalid",
            "detail": "Cannot demote the last owner.",
            "message": "Cannot demote the last owner.",
            "error": "Cannot demote the last owner.",
            "result": "Cannot demote the last owner.",
        }

    def test_cannot_update_user_different_org(self, auth_client, other_org_user):
        """Cannot update user from different organization (IDOR prevention)."""
        original_state = (
            other_org_user.name,
            other_org_user.email,
            other_org_user.organization_id,
        )
        response = auth_client.post(
            "/accounts/update-user/",
            {
                "user_id": str(other_org_user.id),
                "name": "Hacked Name",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_org_user.refresh_from_db()
        assert (
            other_org_user.name,
            other_org_user.email,
            other_org_user.organization_id,
        ) == original_state

    def test_update_user_missing_user_id(self, auth_client):
        """Update user fails without user_id."""
        response = auth_client.post(
            "/accounts/update-user/",
            {"name": "New Name"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestUpdateUserFullName:
    """Tests for /accounts/update-user-full-name/ endpoint."""

    def test_update_full_name_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            "/accounts/update-user-full-name/",
            {
                "name": "New Full Name",
                "fullName": "legacy camel alias",
            },
            format="json",
        )

        assert_unknown_field(response, "fullName")

    def test_update_full_name_authenticated(self, auth_client, user):
        """Authenticated user can update their full name."""
        response = auth_client.post(
            "/accounts/update-user-full-name/",
            {"name": "New Full Name"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        assert user.name == "New Full Name"

    def test_update_full_name_unauthenticated(self, api_client):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/update-user-full-name/",
            {"name": "Hacker"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_update_full_name_empty_name(self, auth_client, user):
        """Updating with empty name doesn't change anything."""
        original_name = user.name
        response = auth_client.post(
            "/accounts/update-user-full-name/",
            {"name": ""},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        assert user.name == original_name  # Name unchanged

    def test_update_full_name_deleted_user_uses_error_envelope(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        user_id = user.id
        # The fixture user is the deletion target, not the membership audit actor.
        set_workspace_context(user=None)
        user.delete()

        response = client.post(
            "/accounts/update-user-full-name/",
            {"name": "Ghost User"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        data = response.json()
        assert data["status"] is False
        assert data["type"] == "not_found"
        assert data["code"] == "not_found"
        assert data["detail"] == "User does not exist."
        assert data["message"] == data["detail"]
        assert data["error"] == data["detail"]
        assert data["result"] == data["detail"]
        assert str(user_id) not in str(data)


@pytest.mark.integration
@pytest.mark.api
class TestPasswordResetValidation:
    """Tests for password reset validation."""

    def test_password_reset_missing_email(self, api_client, db):
        """Password reset fails when email is missing."""
        response = api_client.post(
            "/accounts/password-reset-initiate/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_password_reset_null_email(self, api_client, db):
        """Password reset fails when email is null."""
        response = api_client.post(
            "/accounts/password-reset-initiate/",
            {"email": None},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_password_reset_confirm_passwords_mismatch(self, api_client, db):
        """Password reset confirm fails when passwords don't match."""
        response = api_client.post(
            "/accounts/password-reset-confirm/test-uid/test-token/",
            {
                "new_password": "NewPass123!",
                "repeat_password": "DifferentPass123!",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestResendInvitationEmails:
    """Tests for /accounts/resend-invitation-emails/ endpoint."""

    def test_resend_invitation_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            "/accounts/resend-invitation-emails/",
            {
                "user_ids": [],
                "userIds": ["legacy camel alias"],
            },
            format="json",
        )

        assert_unknown_field(response, "userIds")

    def test_resend_invitation_unauthenticated(self, api_client, second_user):
        """Unauthenticated request fails."""
        response = api_client.post(
            "/accounts/resend-invitation-emails/",
            {"user_ids": [str(second_user.id)]},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_resend_invitation_nonexistent_user(self, auth_client):
        """Resending to nonexistent user returns error."""
        response = auth_client.post(
            "/accounts/resend-invitation-emails/",
            {"user_ids": ["00000000-0000-0000-0000-000000000000"]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()
        # Should have error in response
        assert any("error" in r for r in result if isinstance(r, dict))


@pytest.mark.integration
@pytest.mark.api
class TestUserProfileDetails:
    """Additional tests for user profile details."""

    def test_profile_returns_correct_fields(self, auth_client, user):
        """Profile response includes expected fields."""
        response = auth_client.get("/accounts/get-user-profile-details/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "name" in data
        assert "email" in data
        assert "org_name" in data

    def test_profile_includes_org_name(self, auth_client, user, organization):
        """Profile includes organization name when user has org."""
        response = auth_client.get("/accounts/get-user-profile-details/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        org_name = data.get("org_name")
        assert org_name is not None

    def test_profile_says_how_the_password_can_be_changed(
        self, auth_client, user, organization
    ):
        """The Profile page offers what change-password will accept."""
        from accounts.models.organization_membership import OrganizationMembership
        from saml2_auth.models import SAMLMetadataModel

        def password_facts():
            data = auth_client.get("/accounts/get-user-profile-details/").json()
            return data["has_password"], data["signs_in_with_sso"]

        assert password_facts() == (True, False)

        # As a Google, GitHub or marketplace sign-up is stored.
        user.set_unusable_password()
        user.save(update_fields=["password"])
        assert password_facts() == (False, False)

        OrganizationMembership.no_workspace_objects.get_or_create(
            user=user, organization=organization, defaults={"is_active": True}
        )
        SAMLMetadataModel.objects.create(
            organization=organization,
            identity_type=SAMLMetadataModel.IDENTITY_OKTA,
            relay_state="idp-profile-test",
            is_enabled=True,
        )
        assert password_facts() == (False, True)

    def test_the_mailed_link_sets_the_first_password(
        self, auth_client, api_client, user, no_outbound_email
    ):
        """What the Profile page offers an account without a password works."""
        user.set_unusable_password()
        user.save(update_fields=["password"])

        response = auth_client.post(
            "/accounts/password-reset-initiate/", {"email": user.email}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        no_outbound_email.assert_called_once()
        _subject, template, link, recipients = no_outbound_email.call_args.args
        assert (template, recipients) == ("reset_password.html", [user.email])

        first_password = "FirstPassword1!"
        response = api_client.post(
            f"/accounts/password-reset-confirm/{link['uid']}/{link['token']}/",
            {"new_password": first_password, "repeat_password": first_password},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        user.refresh_from_db()
        assert user.has_usable_password()
        assert user.check_password(first_password)


@pytest.mark.integration
@pytest.mark.api
class TestResponseFormats:
    """Tests for consistent response formats across endpoints."""

    def test_signup_error_has_correct_format(self, api_client, db):
        """Signup error response has correct format."""
        response = api_client.post(
            "/accounts/signup/",
            {"email": ""},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "status" in data or "error" in data

    def test_profile_update_success_has_message(self, auth_client, user):
        """Profile update success includes message."""
        response = auth_client.post(
            "/accounts/update-user-full-name/",
            {"name": "Test Name"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "message" in data


@pytest.mark.integration
@pytest.mark.api
class TestAccountTakeoverVulnerabilityFixed:
    """Regression tests for account takeover via update_true (reported 2026-04-28).

    The signup endpoint previously accepted update_true/old_email params that
    allowed an unauthenticated attacker to change any existing user's email and
    password. These tests prove the vulnerability is fixed.
    """

    def test_update_true_cannot_modify_existing_user(self, api_client, user):
        """Sending update_true=True with old_email must NOT modify an existing user."""
        original_email = user.email
        original_password_hash = user.password

        api_client.post(
            "/accounts/signup/",
            {
                "email": "attacker@futureagi.com",
                "full_name": "Attacker",
                "company_name": "Evil Corp",
                "update_true": True,
                "old_email": original_email,
                "allow_email": True,
            },
            format="json",
        )

        # Verify the existing user was NOT modified
        user.refresh_from_db()
        assert user.email == original_email
        assert user.password == original_password_hash

    @override_settings(AUTH_TRUSTED_PROXY_CIDRS="")
    def test_signup_rejects_existing_email_even_with_update_true(
        self, api_client, user
    ):
        """Signup must reject when target email exists, regardless of update_true."""
        original_name = user.name
        with capture_logs() as records:
            response = api_client.post(
                "/accounts/signup/",
                {
                    "email": user.email,
                    "full_name": "Attacker Overwrite",
                    "company_name": "",
                    "update_true": True,
                    "old_email": user.email,
                    "allow_email": True,
                },
                format="json",
                REMOTE_ADDR="192.0.2.5",
                HTTP_X_FORWARDED_FOR="198.51.100.4",
            )
        assert response.status_code == status.HTTP_200_OK
        assert [
            r["ip"] for r in records if r["event"] == "signup_blocked_update_attempt"
        ] == ["192.0.2.5"]
        user.refresh_from_db()
        assert user.name == original_name
        assert user.name != "Attacker Overwrite"

    def test_old_email_param_is_stripped(self, api_client, user):
        """The old_email parameter must be stripped and never reach first_signup."""
        original_email = user.email
        original_password_hash = user.password

        api_client.post(
            "/accounts/signup/",
            {
                "email": "newuser@futureagi.com",
                "full_name": "New User",
                "company_name": "",
                "old_email": original_email,
                "allow_email": True,
            },
            format="json",
        )

        # Regardless of response, the original user must be untouched
        user.refresh_from_db()
        assert user.email == original_email
        assert user.password == original_password_hash

    def test_full_attack_scenario(self, api_client, user):
        """Full attack scenario: attacker cannot take over victim's account."""
        victim_email = user.email
        victim_name = user.name
        victim_password_hash = user.password
        attacker_email = "attacker-ato@futureagi.com"

        # Attempt the exact attack from the security report
        api_client.post(
            "/accounts/signup/",
            {
                "email": attacker_email,
                "full_name": "ATO Validation Controlled",
                "company_name": "Audit",
                "old_email": victim_email,
                "update_true": True,
                "allow_email": True,
            },
            format="json",
        )

        # Verify victim's account is completely untouched
        user.refresh_from_db()
        assert user.email == victim_email
        assert user.name == victim_name
        assert user.password == victim_password_hash

        # Verify attacker email is NOT linked to victim's user ID
        from accounts.models import User as UserModel

        attacker_users = UserModel.objects.filter(email=attacker_email)
        for u in attacker_users:
            assert u.id != user.id


@pytest.mark.integration
@pytest.mark.api
class TestActivateAccountAPI:
    """Tests for GET /accounts/activate/<uidb64>/<token>/."""

    def _inactive_user(self, db):
        from accounts.models import User

        return User.objects.create_user(
            email="inactive-activate@test.com",
            password="testpassword123",
            name="Inactive Activate",
            is_active=False,
        )

    def _activation_url(self, user):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.views.signup import account_activation_token

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = account_activation_token.make_token(user)
        return f"/accounts/activate/{uid}/{token}/"

    def test_activate_account_happy_path(self, api_client, db):
        """Valid activation token activates user and creates owner org."""
        from django.core.cache import cache

        from accounts.models.organization_membership import OrganizationMembership

        cache.clear()
        user = self._inactive_user(db)
        response = api_client.get(self._activation_url(user))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["message"] == "Account successfully activated."

        user.refresh_from_db()
        assert user.is_active is True
        assert user.organization is not None
        assert user.organization_role == "Owner"
        assert OrganizationMembership.objects.filter(
            user=user, organization=user.organization, is_active=True, role="Owner"
        ).exists()

    def test_activate_account_invalid_token(self, api_client, db):
        """Invalid token is rejected."""
        from django.core.cache import cache
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        cache.clear()
        user = self._inactive_user(db)
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        response = api_client.get(f"/accounts/activate/{uid}/not-a-valid-token/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        user.refresh_from_db()
        assert user.is_active is False

    @pytest.mark.parametrize("bad_uid", ["a", "_w", "bm90LWEtdXVpZA", "4piD", "bnVsbA"])
    def test_activate_account_malformed_uid_returns_bad_request(
        self, api_client, db, bad_uid
    ):
        """Malformed base64, UTF-8 or UUID identifiers return 400, not 500."""
        from django.core.cache import cache

        cache.clear()
        response = api_client.get(f"/accounts/activate/{bad_uid}/any-token/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Activation link is invalid or has expired." in response.json()["result"]

    def test_activate_account_unknown_user(self, api_client, db):
        """Unknown uid returns bad request."""
        from django.core.cache import cache
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        cache.clear()
        uid = urlsafe_base64_encode(force_bytes("00000000-0000-0000-0000-000000000000"))
        response = api_client.get(f"/accounts/activate/{uid}/any-token/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


def _reset_token(user_id: str, token_id: str) -> str:
    """A reset link token shaped as ``initiate_password_reset`` mints it."""
    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import PASSWORD_RESET_PURPOSE

    payload: dict[str, str] = {
        "user_id": user_id,
        "id": token_id,
        "purpose": PASSWORD_RESET_PURPOSE,
    }
    return generate_encrypted_message(payload)


@pytest.mark.integration
@pytest.mark.api
class TestPasswordResetConfirmHappyPath:
    """Happy-path coverage for POST /accounts/password-reset-confirm/."""

    def test_password_reset_confirm_valid_token(self, api_client, user):
        """Valid encrypted token resets password and returns success."""
        from django.contrib.auth.hashers import check_password
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.models.auth_token import AuthToken, AuthTokenType

        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        token = _reset_token(str(user.id), str(access.id))
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        new_password = "BrandNewPass123!"

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": new_password, "repeat_password": new_password},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content

        user.refresh_from_db()
        assert check_password(new_password, user.password)
        access.refresh_from_db()
        assert access.is_active is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
class TestPasswordResetConfirmAcceptsOnlyResetLinks:
    """Only a token minted for a reset link sets a password, and only once."""

    NEW_PASSWORD = "Fresh-Synthetic-Pass-4821!"
    OLD_PASSWORD = "testpassword123"

    @staticmethod
    def _reset_row(user):
        from django.utils import timezone

        from accounts.models.auth_token import AuthToken, AuthTokenType

        return AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )

    def _confirm(self, api_client, user, token: str, password: str | None = None):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        uidb64: str = urlsafe_base64_encode(force_bytes(user.pk))
        chosen: str = password or self.NEW_PASSWORD
        body: dict[str, str] = {"new_password": chosen, "repeat_password": chosen}
        url: str = f"/accounts/password-reset-confirm/{uidb64}/{token}/"
        return api_client.post(url, body, format="json")

    def test_password_policy_uses_current_account(self, api_client, user):
        row = self._reset_row(user)
        token = _reset_token(str(user.pk), str(row.pk))
        response = self._confirm(api_client, user, token, password=user.email)
        assert response.status_code == 400
        row.refresh_from_db()
        user.refresh_from_db()
        assert row.is_active
        assert user.check_password(self.OLD_PASSWORD)
        assert self._confirm(api_client, user, token).status_code == 200

    def _assert_refused_like_an_unreadable_token(self, api_client, user, response):
        from django.contrib.auth.hashers import check_password

        unreadable = self._confirm(api_client, user, "not-a-fernet-token")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json() == unreadable.json()
        user.refresh_from_db()
        assert check_password(self.OLD_PASSWORD, user.password)

    @pytest.mark.parametrize("kind", ["access", "refresh"])
    def test_a_sign_in_token_is_refused(self, api_client, user, kind):
        from accounts.services.token_service import issue_tokens

        session: dict[str, str] = issue_tokens(user)

        response = self._confirm(api_client, user, session[kind])

        self._assert_refused_like_an_unreadable_token(api_client, user, response)

    @pytest.mark.parametrize(
        "extra",
        [{}, {"purpose": None}, {"purpose": "synthetic_other_purpose"}],
        ids=["no-purpose", "null-purpose", "other-purpose"],
    )
    def test_a_link_without_the_reset_purpose_is_refused(self, api_client, user, extra):
        from accounts.authentication import generate_encrypted_message

        reset_row = self._reset_row(user)
        payload: dict[str, str | None] = {
            "user_id": str(user.id),
            "id": str(reset_row.id),
            **extra,
        }
        token: str = generate_encrypted_message(payload)

        response = self._confirm(api_client, user, token)

        self._assert_refused_like_an_unreadable_token(api_client, user, response)
        reset_row.refresh_from_db()
        assert reset_row.is_active is True

    @staticmethod
    def _issue(api_client, user):
        from django.core.cache import cache

        from accounts.views.signup import _password_reset_email_hash

        email_hash = _password_reset_email_hash(user.email)
        cache.delete_many(
            [
                "rate_limit_127.0.0.1",
                "rate_limit_requests_127.0.0.1",
                f"pw_reset:cooldown:{email_hash}",
            ]
        )
        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.services.password_reset.email_helper") as mail,
        ):
            issued = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
        assert issued.status_code == status.HTTP_200_OK, issued.content
        return mail.call_args[0][2]["token"]

    @pytest.mark.parametrize("minutes, expected_status", [(59, 200), (61, 403)])
    def test_an_issued_reset_link_lasts_one_hour(
        self, api_client, user, minutes, expected_status
    ):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.authentication import decrypt_message
        from accounts.models.auth_token import AuthToken

        token = self._issue(api_client, user)
        AuthToken.objects.filter(pk=decrypt_message(token)["id"]).update(
            last_used_at=timezone.now() - timedelta(minutes=minutes)
        )

        response = self._confirm(api_client, user, token)

        assert response.status_code == expected_status
        user.refresh_from_db()
        password = self.NEW_PASSWORD if expected_status == 200 else self.OLD_PASSWORD
        assert user.check_password(password)

    def test_only_the_latest_link_for_the_account_works(
        self, api_client, user, second_user
    ):
        other = self._issue(api_client, second_user)
        first = self._issue(api_client, user)
        second = self._issue(api_client, user)

        assert self._confirm(api_client, user, first).status_code == 403
        assert self._confirm(api_client, user, second).status_code == 200
        assert self._confirm(api_client, second_user, other).status_code == 200
        user.refresh_from_db()
        assert user.check_password(self.NEW_PASSWORD)

    def test_account_saves_that_keep_the_password_preserve_the_link(
        self, api_client, user
    ):
        token = self._issue(api_client, user)
        user.name = "Renamed Member"
        user.save()
        user.set_password("Unsaved-Synthetic-Pass-5781!")
        user.save(update_fields=iter(["name"]))

        assert self._confirm(api_client, user, token).status_code == 200

    def test_signed_in_password_change_retires_a_link(self, client, api_client, user):
        from django.urls import reverse

        user.is_staff = True
        user.save(update_fields=["is_staff"])
        assert client.login(email=user.email, password=self.OLD_PASSWORD)
        token = self._issue(api_client, user)
        chosen = "Changed-Synthetic-Pass-7531!"
        changed = client.post(
            reverse("admin:password_change"),
            {
                "old_password": self.OLD_PASSWORD,
                "new_password1": chosen,
                "new_password2": chosen,
            },
        )
        assert changed.status_code == 302
        assert changed.url == reverse("admin:password_change_done")

        assert self._confirm(api_client, user, token).status_code == 403
        user.refresh_from_db()
        assert user.check_password(chosen)

    def test_setting_an_invitation_password_retires_a_link(self, api_client, user):
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.authentication import generate_encrypted_message
        from accounts.invite_tokens import invite_token_generator
        from accounts.models.auth_token import (
            PASSWORD_RESET_ORIGIN,
            PASSWORD_RESET_PURPOSE,
            AuthToken,
            AuthTokenType,
        )
        from accounts.models.organization_invite import OrganizationInvite
        from tfc.constants.levels import Level

        invited = User.objects.create(
            email="invited-retire-link@example.com",
            name="Invited Retire",
            organization=user.organization,
            invited_by=user,
            is_active=False,
        )
        reset_row = AuthToken.objects.create(
            user=invited,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
            auth_origin=PASSWORD_RESET_ORIGIN,
        )
        token = generate_encrypted_message(
            {
                "user_id": str(invited.id),
                "id": str(reset_row.id),
                "purpose": PASSWORD_RESET_PURPOSE,
            }
        )
        OrganizationInvite.objects.create(
            organization=user.organization,
            target_email=invited.email,
            invited_by=user,
            level=Level.MEMBER,
        )
        uid = urlsafe_base64_encode(force_bytes(invited.pk))
        invitation = invite_token_generator.make_token(invited)
        chosen = "Invitation-Synthetic-Pass-7319!"
        accepted = api_client.post(
            f"/accounts/accept-invitation/{uid}/{invitation}/",
            {"new_password": chosen, "repeat_password": chosen},
            format="json",
        )
        assert accepted.status_code == 200, accepted.content

        assert self._confirm(api_client, invited, token).status_code == 403
        invited.refresh_from_db()
        assert invited.check_password(chosen)

    def test_an_issued_reset_link_sets_the_password_once(self, api_client, user):
        from django.contrib.auth.hashers import check_password

        from accounts.authentication import decrypt_message
        from accounts.models.auth_token import PASSWORD_RESET_PURPOSE

        token = self._issue(api_client, user)
        assert decrypt_message(token)["purpose"] == PASSWORD_RESET_PURPOSE

        first = self._confirm(api_client, user, token)
        second = self._confirm(api_client, user, token, "Second-Synthetic-Pass-7314!")

        assert first.status_code == status.HTTP_200_OK, first.content
        assert second.status_code == status.HTTP_403_FORBIDDEN, second.content
        user.refresh_from_db()
        assert check_password(self.NEW_PASSWORD, user.password)

    def test_a_link_spent_while_the_password_is_checked_sets_nothing(
        self, api_client, user
    ):
        from django.contrib.auth.hashers import check_password

        from accounts.models.auth_token import AuthToken

        reset_row = self._reset_row(user)
        token: str = _reset_token(str(user.id), str(reset_row.id))

        def spent_meanwhile(*args, **kwargs):
            # Another use of the same link got past its checks first and
            # spent it, after this request's own checks of the row.
            AuthToken.objects.filter(id=reset_row.id).update(is_active=False)

        with patch(
            "accounts.views.signup.validate_password", side_effect=spent_meanwhile
        ) as checked:
            response = self._confirm(api_client, user, token)

        checked.assert_called_once()
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        user.refresh_from_db()
        assert check_password(self.OLD_PASSWORD, user.password)

    def test_a_reset_link_never_signs_a_request_in(self, api_client, user):
        reset_row = self._reset_row(user)
        token: str = _reset_token(str(user.id), str(reset_row.id))

        response = api_client.get(
            "/accounts/user-info/", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        reset_row.refresh_from_db()
        assert reset_row.is_active is True

    def test_a_reset_ends_every_earlier_session(self, api_client, user):
        from accounts.services.token_service import issue_tokens

        session: dict[str, str] = issue_tokens(user)
        bearer: str = f"Bearer {session['access']}"
        before = api_client.get("/accounts/user-info/", HTTP_AUTHORIZATION=bearer)
        assert before.status_code == status.HTTP_200_OK, before.content
        reset_row = self._reset_row(user)
        token: str = _reset_token(str(user.id), str(reset_row.id))

        confirmed = self._confirm(api_client, user, token)

        assert confirmed.status_code == status.HTTP_200_OK, confirmed.content
        after = api_client.get("/accounts/user-info/", HTTP_AUTHORIZATION=bearer)
        assert after.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            refreshed = api_client.post(
                "/accounts/token/refresh/",
                {"refresh": session["refresh"]},
                format="json",
            )
        assert refreshed.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestResetRowsNeverSignIn:
    """The row behind a reset link is marked as such and never signs in, by
    whatever payload names it, and its expiry never moves."""

    @staticmethod
    def _marked_reset_row(user):
        from django.utils import timezone

        from accounts.models.auth_token import (
            PASSWORD_RESET_ORIGIN,
            AuthToken,
            AuthTokenType,
        )

        return AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
            auth_origin=PASSWORD_RESET_ORIGIN,
        )

    @staticmethod
    def _purpose_less(user, row) -> str:
        from accounts.authentication import generate_encrypted_message

        payload: dict[str, str] = {"user_id": str(user.id), "id": str(row.id)}
        return generate_encrypted_message(payload)

    @staticmethod
    def _assert_not_signed_in(api_client, token: str) -> None:
        response = api_client.get(
            "/accounts/user-info/", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ), response.content

    @pytest.mark.usefixtures("deliver_reset_mail_inline")
    def test_an_issued_reset_row_carries_the_reset_origin(self, api_client, user):
        from django.core.cache import cache

        from accounts.authentication import decrypt_message
        from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken

        cache.delete_many(["rate_limit_127.0.0.1", "rate_limit_requests_127.0.0.1"])
        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.services.password_reset.email_helper") as mail,
        ):
            issued = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert issued.status_code == status.HTTP_200_OK, issued.content
        token: str = mail.call_args[0][2]["token"]
        row = AuthToken.objects.get(id=decrypt_message(token)["id"])
        assert row.auth_origin == PASSWORD_RESET_ORIGIN
        self._assert_not_signed_in(api_client, token)

    def test_a_reset_row_is_refused_by_a_payload_without_purpose(
        self, api_client, user
    ):
        reset_row = self._marked_reset_row(user)
        used_before = reset_row.last_used_at

        self._assert_not_signed_in(api_client, self._purpose_less(user, reset_row))

        reset_row.refresh_from_db()
        assert reset_row.last_used_at == used_before

    def test_a_cached_reset_row_is_refused_and_keeps_its_expiry(self, api_client, user):
        from django.core.cache import cache

        from accounts.authentication import access_token_cache_digest

        reset_row = self._marked_reset_row(user)
        used_before = reset_row.last_used_at
        token: str = self._purpose_less(user, reset_row)
        cache.set(
            f"access_token_{reset_row.id}",
            {
                "token_digest": access_token_cache_digest(token),
                "user": user,
                "non_saml_v1": True,
            },
            timeout=60,
        )

        self._assert_not_signed_in(api_client, token)

        reset_row.refresh_from_db()
        assert reset_row.last_used_at == used_before

    def test_a_reset_link_still_sets_the_password_once(self, api_client, user):
        from django.contrib.auth.hashers import check_password
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        reset_row = self._marked_reset_row(user)
        token: str = _reset_token(str(user.id), str(reset_row.id))
        uidb64: str = urlsafe_base64_encode(force_bytes(user.pk))
        chosen: str = "Marked-Synthetic-Pass-5190!"
        body: dict[str, str] = {"new_password": chosen, "repeat_password": chosen}
        url: str = f"/accounts/password-reset-confirm/{uidb64}/{token}/"

        response = api_client.post(url, body, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        user.refresh_from_db()
        assert check_password(chosen, user.password)
        reset_row.refresh_from_db()
        assert reset_row.is_active is False

    def test_a_password_sign_in_is_unaffected(self, api_client, user):
        from accounts.models.auth_token import AuthToken

        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            login = api_client.post(
                "/accounts/token/",
                {"email": user.email, "password": "testpassword123"},
                format="json",
            )
        assert login.status_code == status.HTTP_200_OK, login.content
        bearer: str = f"Bearer {login.json()['access']}"

        response = api_client.get("/accounts/user-info/", HTTP_AUTHORIZATION=bearer)

        assert response.status_code == status.HTTP_200_OK, response.content
        marked = AuthToken.objects.filter(user=user, auth_origin__isnull=False)
        assert not marked.exists()


@pytest.mark.integration
@pytest.mark.api
class TestActivateAccountRateLimit:
    """Rate-limit boundary tests for GET /accounts/activate/<uidb64>/<token>/."""

    @pytest.fixture(autouse=True)
    def _non_oss(self):
        # The IP rate limit is skipped entirely in OSS mode (TH-7179), and
        # this repo's test environment defaults to OSS — pin non-OSS so the
        # blocking behavior stays exercised.
        with patch("accounts.views.signup.is_oss", return_value=False):
            yield

    @pytest.fixture(autouse=True)
    def _clear_rate_limit_cache(self):
        yield
        from django.core.cache import cache

        for ip in ("10.20.30.1", "10.20.30.2", "10.20.30.3", "10.20.30.4"):
            cache.delete(f"activate_account_rate:{ip}")

    def _inactive_user(self, db):
        from accounts.models import User

        return User.objects.create_user(
            email="rate-limit-activate@test.com",
            password="testpassword123",
            name="Rate Limit Activate",
            is_active=False,
        )

    def _activation_url(self, user):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.views.signup import account_activation_token

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = account_activation_token.make_token(user)
        return f"/accounts/activate/{uid}/{token}/"

    def test_rate_limit_returns_429_at_boundary(self, api_client, db):
        """11th activation attempt within a minute returns429."""
        from django.core.cache import cache

        user = self._inactive_user(db)
        url = self._activation_url(user)
        ip = "10.20.30.1"
        cache.set(f"activate_account_rate:{ip}", 10, timeout=60)

        response = api_client.get(url, REMOTE_ADDR=ip)
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

        # Verify the cache key was not incremented (rate limit short-circuits)
        assert cache.get(f"activate_account_rate:{ip}") == 10

    def test_rate_limit_allows_10th_attempt(self, api_client, db):
        """10th activation attempt succeeds (boundary is >=10, so 9 is allowed)."""
        from django.core.cache import cache

        user = self._inactive_user(db)
        url = self._activation_url(user)
        ip = "10.20.30.2"
        cache.set(f"activate_account_rate:{ip}", 9, timeout=60)

        response = api_client.get(url, REMOTE_ADDR=ip)
        assert response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        assert user.is_active is True
        assert cache.get(f"activate_account_rate:{ip}") == 10

    def test_rate_limit_increments_on_each_attempt(self, api_client, db):
        """Each activation attempt increments the rate counter."""
        from django.core.cache import cache

        user = self._inactive_user(db)
        url = self._activation_url(user)
        ip = "10.20.30.3"
        cache.set(f"activate_account_rate:{ip}", 0, timeout=60)

        api_client.get(url, REMOTE_ADDR=ip)
        assert cache.get(f"activate_account_rate:{ip}") == 1

    def test_overlapping_attempts_share_the_last_slot(self, api_client, db):
        """With one attempt left, an attempt counted while this one is admitted
        takes the slot: this one is refused before the account is read."""
        from django.core.cache import cache

        from accounts.views import signup

        user = self._inactive_user(db)
        url = self._activation_url(user)
        ip = "10.20.30.1"
        key = f"activate_account_rate:{ip}"
        cache.set(key, 9, timeout=60)

        class OverlappingAttempt:
            """The real cache; another request's attempt is counted right
            after this request first touches the counter."""

            landed = False

            def __getattr__(self, name):
                operation = getattr(cache, name)

                def call(*args, **kwargs):
                    result = operation(*args, **kwargs)
                    if not self.landed and args and args[0] == key:
                        self.landed = True
                        cache.incr(key)
                    return result

                return call

        with (
            patch.object(signup, "cache", OverlappingAttempt()),
            # Decoding the link is the step right before the account lookup.
            patch.object(
                signup,
                "urlsafe_base64_decode",
                wraps=signup.urlsafe_base64_decode,
            ) as decoded,
        ):
            response = api_client.get(url, REMOTE_ADDR=ip)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        decoded.assert_not_called()
        user.refresh_from_db()
        assert user.is_active is False
        # The refused attempt is given back; the other one keeps its slot.
        assert cache.get(key) == 10

    def test_rate_limit_ignores_x_forwarded_for_without_listed_proxy(
        self, api_client, db, settings, monkeypatch
    ):
        """With no proxy listed, the connection's address is the rate-limit key."""
        from django.core.cache import cache

        monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
        settings.AUTH_TRUSTED_PROXY_CIDRS = ""
        user = self._inactive_user(db)
        url = self._activation_url(user)
        cache.set("activate_account_rate:10.20.30.4", 10, timeout=60)
        cache.set("activate_account_rate:10.20.30.5", 0, timeout=60)

        response = api_client.get(
            url,
            REMOTE_ADDR="10.20.30.5",
            HTTP_X_FORWARDED_FOR="10.20.30.4, 192.168.1.1",
        )
        assert response.status_code == status.HTTP_200_OK
        assert cache.get("activate_account_rate:10.20.30.5") == 1
        assert cache.get("activate_account_rate:10.20.30.4") == 10

    def test_rate_limit_uses_x_forwarded_for_through_listed_proxy(
        self, api_client, db, settings
    ):
        """Behind a listed proxy, the forwarded client is the rate-limit key."""
        from django.core.cache import cache

        settings.AUTH_TRUSTED_PROXY_CIDRS = "10.20.30.1/32,192.168.1.1/32"
        user = self._inactive_user(db)
        url = self._activation_url(user)
        forwarded_ip = "10.20.30.4"
        cache.set(f"activate_account_rate:{forwarded_ip}", 10, timeout=60)

        response = api_client.get(
            url,
            REMOTE_ADDR="10.20.30.1",
            HTTP_X_FORWARDED_FOR=f"{forwarded_ip}, 192.168.1.1",
        )
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    def test_rate_limit_skipped_in_oss_mode(self, api_client, db):
        """OSS mode skips IP rate limiting — all traffic shares one IP (TH-7179)."""
        from django.core.cache import cache

        user = self._inactive_user(db)
        url = self._activation_url(user)
        ip = "10.20.30.1"
        cache.set(f"activate_account_rate:{ip}", 10, timeout=60)

        with patch("accounts.views.signup.is_oss", return_value=True):
            response = api_client.get(url, REMOTE_ADDR=ip)

        assert response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        assert user.is_active is True
        # OSS mode must not touch the rate-limit counter either
        assert cache.get(f"activate_account_rate:{ip}") == 10


@pytest.mark.integration
@pytest.mark.api
class TestActivateAccountReplay:
    """Replay tests for GET /accounts/activate/<uidb64>/<token>/."""

    def _inactive_user(self, db):
        from uuid import uuid4

        from accounts.models import User

        return User.objects.create_user(
            email=f"replay-activate-{uuid4().hex}@test.com",
            password="testpassword123",
            name="Replay Activate",
            is_active=False,
        )

    def _activation_url(self, user):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.views.signup import account_activation_token

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = account_activation_token.make_token(user)
        return f"/accounts/activate/{uid}/{token}/"

    def test_reactivate_already_active_user_rejected(self, api_client, db):
        """Re-activating an already-active user returns400 (token invalidated by is_active change)."""
        from django.core.cache import cache

        cache.clear()
        user = self._inactive_user(db)
        url = self._activation_url(user)

        # First call succeeds
        response1 = api_client.get(url)
        assert response1.status_code == status.HTTP_200_OK

        user.refresh_from_db()
        assert user.is_active is True

        # Second call with same token fails — token hash now includes is_active=True
        response2 = api_client.get(url)
        assert response2.status_code == status.HTTP_400_BAD_REQUEST
        data = response2.json()
        assert (
            "invalid" in data.get("message", "").lower()
            or "expired" in data.get("message", "").lower()
        )

    def test_reactivate_creates_no_duplicate_organization(self, api_client, db):
        """Activation replay does not create a second organization."""
        from django.core.cache import cache

        from accounts.models import Organization

        cache.clear()
        user = self._inactive_user(db)
        url = self._activation_url(user)
        organizations_before = Organization.objects.count()

        first_response = api_client.get(url)
        assert first_response.status_code == status.HTTP_200_OK
        user.refresh_from_db()
        org_id = user.organization_id
        assert org_id is not None
        assert Organization.objects.count() == organizations_before + 1

        replay_response = api_client.get(url)
        assert replay_response.status_code == status.HTTP_400_BAD_REQUEST
        user.refresh_from_db()
        assert user.organization_id == org_id
        assert Organization.objects.count() == organizations_before + 1

    def test_deactivated_account_cannot_replay_its_activation_link(
        self, api_client, db
    ):
        """Turned off with a direct row update, the account is inactive again,
        as when the link was issued; the link still does not activate it."""
        from django.core.cache import cache

        from accounts.models import Organization, User

        cache.clear()
        user = self._inactive_user(db)
        url = self._activation_url(user)
        assert api_client.get(url).status_code == status.HTTP_200_OK
        user.refresh_from_db()
        org_id = user.organization_id
        organizations = Organization.objects.count()
        User.objects.filter(pk=user.pk).update(is_active=False)
        uid = url.split("/")[3]
        invalid = api_client.get(f"/accounts/activate/{uid}/not-a-valid-token/")

        replay = api_client.get(url)

        assert replay.status_code == status.HTTP_400_BAD_REQUEST
        assert replay.json() == invalid.json()
        user.refresh_from_db()
        assert user.is_active is False
        assert user.organization_id == org_id
        assert Organization.objects.count() == organizations

    def test_link_issued_to_a_deactivated_account_is_refused(self, api_client, db):
        """A link made while the account is off matches its current state, and
        still gets the invalid-link answer instead of activating it."""
        from django.core.cache import cache

        from accounts.models import Organization, User

        cache.clear()
        user = User.objects.create_user(
            email="activate-turned-off@futureagi.com",
            password="testpassword123",
            name="Turned Off",
        )
        assert user.activated_at is not None
        user.is_active = False
        user.save(update_fields=["is_active"])
        organizations = Organization.objects.count()
        url = self._activation_url(user)
        uid = url.split("/")[3]
        invalid = api_client.get(f"/accounts/activate/{uid}/not-a-valid-token/")

        response = api_client.get(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == invalid.json()
        user.refresh_from_db()
        assert user.is_active is False
        assert user.organization_id is None
        assert Organization.objects.count() == organizations

    @pytest.mark.parametrize(
        "history", ["accepted_invite", "refresh_token", "own_organization"]
    )
    def test_link_to_an_account_turned_off_before_the_stamp_is_refused(
        self, api_client, db, history
    ):
        """An account created and last active before ``activated_at`` existed
        has no stamp; its history marks it as once active, so its link does not
        activate it."""
        from datetime import timedelta

        from django.core.cache import cache
        from django.utils import timezone

        from accounts.models import Organization, User
        from accounts.models.auth_token import AuthToken, AuthTokenType
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite
        from accounts.models.user import ACTIVATED_AT_INTRODUCED
        from tfc.constants.levels import Level

        cache.clear()
        user = self._inactive_user(db)
        User.objects.filter(pk=user.pk).update(
            created_at=ACTIVATED_AT_INTRODUCED - timedelta(days=30)
        )
        user.refresh_from_db()
        assert user.ever_activated is False
        if history == "accepted_invite":
            OrganizationInvite.objects.create(
                organization=Organization.objects.create(name="Replay Invite Org"),
                target_email=user.email.upper(),
                level=Level.MEMBER,
                status=InviteStatus.ACCEPTED,
            )
        elif history == "refresh_token":
            AuthToken.objects.create(
                user=user,
                auth_type=AuthTokenType.REFRESH.value,
                is_active=False,
                last_used_at=timezone.now(),
            )
        else:
            # A signup that was activated has an organization of its own.
            User.objects.filter(pk=user.pk).update(
                organization=Organization.objects.create(name="Replay Own Org")
            )
        user.refresh_from_db()
        assert user.activated_at is None
        assert user.is_deactivated is True
        organizations = Organization.objects.count()
        url = self._activation_url(user)
        uid = url.split("/")[3]
        invalid = api_client.get(f"/accounts/activate/{uid}/not-a-valid-token/")

        response = api_client.get(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == invalid.json()
        user.refresh_from_db()
        assert user.is_active is False
        assert user.activated_at is None
        assert Organization.objects.count() == organizations


@pytest.mark.integration
@pytest.mark.api
class TestPasswordResetConfirmEdgeCases:
    """Edge-case tests for POST /accounts/password-reset-confirm/<uidb64>/<token>/."""

    @pytest.mark.parametrize("bad_uid", ["a", "_w", "bm90LWEtdXVpZA", "4piD", "bnVsbA"])
    def test_password_reset_confirm_malformed_uid_returns_bad_request(
        self, api_client, db, bad_uid
    ):
        """Malformed base64, UTF-8 or UUID identifiers return 400, not 500."""
        response = api_client.post(
            f"/accounts/password-reset-confirm/{bad_uid}/any-token/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid reset link." in response.json()["result"]

    @pytest.mark.parametrize("bad_token", ["None", "not-a-fernet-token", "Z0FBQUFB"])
    def test_password_reset_confirm_undecryptable_token_returns_bad_request(
        self, api_client, user, bad_token
    ):
        """A valid uid with a token that does not decrypt returns 400, not 500."""
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{bad_token}/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid token." in response.json()["result"]

    def test_inactive_auth_token_rejected(self, api_client, user):
        """Reset confirm rejects when the AuthToken is inactive."""
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.models.auth_token import AuthToken, AuthTokenType

        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=False,  # Inactive token
            last_used_at=timezone.now(),
        )
        token = _reset_token(str(user.id), str(access.id))
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "expired" in response.json()["message"].lower()

    def test_expired_auth_token_rejected(self, api_client, user):
        """Reset confirm rejects when the AuthToken's last_used_at is too old."""
        from datetime import timedelta

        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.models.auth_token import AuthToken, AuthTokenType

        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now() - timedelta(days=3),
        )
        token = _reset_token(str(user.id), str(access.id))
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "expired" in response.json()["message"].lower()

    def test_user_id_mismatch_rejected(self, api_client, user, db):
        """Reset confirm rejects when token's user_id doesn't match the URL uid."""
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.models import User
        from accounts.models.auth_token import AuthToken, AuthTokenType

        other_user = User.objects.create_user(
            email="other-reset-confirm@test.com",
            password="testpassword123",
            name="Other Reset User",
        )

        # Create token for other_user
        access = AuthToken.objects.create(
            user=other_user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        token = _reset_token(str(other_user.id), str(access.id))

        # But URL uidb64 is for `user`
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "invalid token" in response.json()["message"].lower()

    def test_nonexistent_auth_token_id_rejected(self, api_client, user):
        """Reset confirm rejects when token references a non-existent AuthToken ID."""
        import uuid

        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        fake_id = str(uuid.uuid4())
        token = _reset_token(str(user.id), fake_id)
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "invalid token id" in response.json()["message"].lower()

    def test_same_password_as_old_rejected(self, api_client, user):
        """Reset confirm rejects when new password is identical to the old one."""
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.models.auth_token import AuthToken, AuthTokenType

        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        token = _reset_token(str(user.id), str(access.id))
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

        # Try to set the password to the same value
        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": "testpassword123", "repeat_password": "testpassword123"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "same as the old" in response.json()["message"].lower()

    def _mint_reset_link(self, user):
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.models.auth_token import AuthToken, AuthTokenType

        reset_row = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        token = _reset_token(str(user.id), str(reset_row.id))
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        return reset_row, f"/accounts/password-reset-confirm/{uidb64}/{token}/"

    def test_inactive_user_reset_refused(self, api_client, user):
        """A link issued before the account was deactivated sets nothing."""
        from django.contrib.auth.hashers import check_password

        reset_row, url = self._mint_reset_link(user)
        user.is_active = False
        user.save(update_fields=["is_active"])

        response = api_client.post(
            url,
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "invalid token" in response.json()["message"].lower()
        user.refresh_from_db()
        assert check_password("testpassword123", user.password)
        assert user.is_active is False
        reset_row.refresh_from_db()
        assert reset_row.is_active is False

    def test_sso_user_reset_refused_at_confirm(self, api_client, user):
        """A link issued before the organization turned on SSO sets nothing."""
        from django.contrib.auth.hashers import check_password

        from saml2_auth.models import SAMLMetadataModel

        reset_row, url = self._mint_reset_link(user)
        SAMLMetadataModel.objects.create(
            organization=user.organization,
            identity_type=SAMLMetadataModel.IDENTITY_OKTA,
            relay_state="reset-confirm-sso-relay",
            is_enabled=True,
        )

        response = api_client.post(
            url,
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        user.refresh_from_db()
        assert check_password("testpassword123", user.password)
        reset_row.refresh_from_db()
        assert reset_row.is_active is False

    def test_nonexistent_user_rejected(self, api_client, db):
        """Reset confirm rejects when uidb64 decodes to a non-existent user."""
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.authentication import generate_encrypted_message

        fake_uid = urlsafe_base64_encode(
            force_bytes("00000000-0000-0000-0000-000000000000")
        )
        token = generate_encrypted_message(
            {"user_id": "00000000-0000-0000-0000-000000000000", "id": "fake-token-id"}
        )

        response = api_client.post(
            f"/accounts/password-reset-confirm/{fake_uid}/{token}/",
            {"new_password": "BrandNewPass123!", "repeat_password": "BrandNewPass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not exist" in response.json()["message"].lower()


@pytest.mark.integration
@pytest.mark.api
class TestAcceptInvitationEdgeCases:
    """Edge-case tests for /accounts/accept-invitation/<uidb64>/<token>/."""

    def _create_inactive_user(self, db, email, organization):
        from accounts.models import User

        # An invitee has an inviter. Without one, an inactive account with an
        # organization reads as a signup that was active and then turned off.
        inviter = User.objects.create_user(
            email=f"inviter-{email}",
            password="testpassword123",
            name=f"Inviter {email}",
            organization=organization,
        )
        return User.objects.create_user(
            email=email,
            password="testpassword123",
            name=f"Invite User {email}",
            is_active=False,
            organization=organization,
            invited_by=inviter,
        )

    def _make_invite_token(self, user):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        return uid, token

    def test_invitation_password_policy_uses_invitee(self, api_client, user, db):
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        target = self._create_inactive_user(
            db, "invitee@example.test", user.organization
        )
        invite = OrganizationInvite.objects.create(
            target_email=target.email,
            organization=user.organization,
            level=3,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        uid, token = self._make_invite_token(target)
        response = api_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": target.email, "repeat_password": target.email},
            format="json",
        )
        assert response.status_code == 400
        assert "similar" in str(response.json()).lower()
        invite.refresh_from_db()
        target.refresh_from_db()
        assert invite.status == InviteStatus.PENDING
        assert not target.is_active
        assert target.check_password("testpassword123")

    def test_authenticated_user_mismatch_rejected(self, api_client, user, db):
        """POST rejected when a different user is logged in (account takeover prevention)."""
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        org = user.organization
        target_user = self._create_inactive_user(
            db, "invite-target-mismatch@test.com", org
        )
        OrganizationInvite.objects.create(
            target_email=target_user.email,
            organization=org,
            level=3,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        uid, token = self._make_invite_token(target_user)
        # Supply a real bearer token so the view can detect the mismatch.
        from django.utils import timezone

        from accounts.authentication import generate_encrypted_message
        from accounts.models.auth_token import AuthToken, AuthTokenType

        access_token = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            last_used_at=timezone.now(),
            is_active=True,
        )
        bearer = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(access_token.id)}
        )
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer}")
        response = api_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        data = response.json()
        assert data.get("code") == "authenticated_user_mismatch"
        assert "different user" in data["message"].lower()

        # Target user should still be inactive
        target_user.refresh_from_db()
        assert target_user.is_active is False

    def test_cancelled_invitation_rejected(self, api_client, db):
        """POST rejected when the invite has been cancelled (no pending invite found)."""
        from accounts.models.organization import Organization
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        org = Organization.objects.create(name="Cancelled Invite Org")
        target_user = self._create_inactive_user(db, "invite-cancelled@test.com", org)
        # Create a CANCELLED invite
        OrganizationInvite.objects.create(
            target_email=target_user.email,
            organization=org,
            level=3,
            invited_by=target_user,
            status=InviteStatus.CANCELLED,
        )
        uid, token = self._make_invite_token(target_user)

        response = api_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "cancelled or expired" in response.json()["message"].lower()

        target_user.refresh_from_db()
        assert target_user.is_active is False

    def test_no_pending_invitation_rejected(self, api_client, db):
        """POST rejected when no OrganizationInvite record exists at all."""
        from accounts.models.organization import Organization

        org = Organization.objects.create(name="No Invite Org")
        target_user = self._create_inactive_user(db, "invite-none@test.com", org)
        # No OrganizationInvite created
        uid, token = self._make_invite_token(target_user)

        response = api_client.post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "cancelled or expired" in response.json()["message"].lower()

    def test_invalid_token_rejected(self, api_client, db):
        """POST rejected with invalid/unknown token."""
        from accounts.models.organization import Organization

        org = Organization.objects.create(name="Bad Token Org")
        target_user = self._create_inactive_user(db, "invite-bad-token@test.com", org)
        uid, _ = self._make_invite_token(target_user)

        response = api_client.post(
            f"/accounts/accept-invitation/{uid}/definitely-not-valid/",
            {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            "invalid" in response.json()["message"].lower()
            or "expired" in response.json()["message"].lower()
        )

    def test_get_validates_token_returns_org_info(self, api_client, db):
        """GET validates token and returns org info without consuming it."""
        from accounts.models.organization import Organization
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        org = Organization.objects.create(name="Validate Org")
        target_user = self._create_inactive_user(db, "invite-validate@test.com", org)
        OrganizationInvite.objects.create(
            target_email=target_user.email,
            organization=org,
            level=3,
            invited_by=target_user,
            status=InviteStatus.PENDING,
        )
        uid, token = self._make_invite_token(target_user)

        response = api_client.get(
            f"/accounts/accept-invitation/{uid}/{token}/",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["valid"] is True
        assert data["email"] == target_user.email
        assert data["org_name"] == org.name

        # Token should still be valid (not consumed by GET)
        response2 = api_client.get(
            f"/accounts/accept-invitation/{uid}/{token}/",
        )
        assert response2.status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
class TestInitiatePasswordResetSSO:
    """POST /accounts/password-reset-initiate/ for an SSO organization's user."""

    def test_sso_user_gets_the_standard_response(self, api_client, user, db):
        """No reset for an SSO organization's user, but no distinct answer
        either: the standard response, and no email."""
        from saml2_auth.models import SAMLMetadataModel

        SAMLMetadataModel.objects.create(
            organization=user.organization,
            identity_type=SAMLMetadataModel.IDENTITY_OKTA,
            relay_state="test-saml-relay",
            is_enabled=True,
        )

        unknown = "reset-nobody@futureagi.com"
        with patch("accounts.services.password_reset.email_helper") as mail:
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
            nobody = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": unknown},
                format="json",
            )
        # Whatever the install's reset mode, the answer matches an address
        # with no account.
        assert response.status_code == nobody.status_code
        assert str(response.json()).replace(user.email, "<address>") == str(
            nobody.json()
        ).replace(unknown, "<address>")
        mail.assert_not_called()


OSS_SIGNUP_PASSWORD = "Quartz-Sparrow-9867!"


def _oss(enabled=True):
    return patch("accounts.views.signup.is_oss", return_value=enabled)


def _oss_signup_payload(email, **overrides):
    payload = {
        "email": email,
        "full_name": "New Owner",
        "company_name": "",
        "recaptcha_response": "",
        "allow_email": True,
        "password": OSS_SIGNUP_PASSWORD,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def no_outbound_email():
    """Signup and reset both fan out to third parties. Left live, these tests
    would depend on the network and, worse, actually mail a real address."""
    with (
        patch("accounts.views.signup.email_helper") as mail,
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
        patch("accounts.services.password_reset.email_helper", mail),
        patch("accounts.services.password_reset.track_mixpanel_event"),
    ):
        yield mail


@pytest.mark.integration
@pytest.mark.api
class TestOssSignupReturnsASession:
    """OSS takes the password on the form and logs the new owner straight in."""

    def test_returns_tokens_in_the_success_envelope(
        self, db, api_client, no_outbound_email
    ):
        from accounts.models import User  # noqa: F401

        with _oss():
            response = api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("oss-owner-a@futureagi.com"),
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True
        assert body["result"]["access"]
        assert body["result"]["refresh"]

    def test_result_carries_new_org_for_routing(
        self, db, api_client, no_outbound_email
    ):
        """The frontend routes to org setup on this flag, exactly as after login."""
        with _oss():
            response = api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("oss-owner-b@futureagi.com"),
                format="json",
            )

        assert response.json()["result"]["new_org"] is True

    def test_carries_the_same_fields_as_a_login(
        self, db, api_client, no_outbound_email
    ):
        """Signup and login differ in the envelope, never in the data."""
        email = "oss-owner-c@futureagi.com"
        with _oss():
            signup = api_client.post(
                "/accounts/signup/", _oss_signup_payload(email), format="json"
            ).json()["result"]

        login = api_client.post(
            "/accounts/token/",
            {
                "email": email,
                "password": OSS_SIGNUP_PASSWORD,
                "recaptcha_response": "",
            },
            format="json",
        )

        assert login.status_code == status.HTTP_200_OK
        assert set(signup) == set(login.json())

    def test_the_chosen_password_is_the_one_that_works(
        self, db, api_client, no_outbound_email
    ):
        """The whole point: no emailed link, so this password must be live."""
        email = "oss-owner-d@futureagi.com"
        with _oss():
            api_client.post(
                "/accounts/signup/", _oss_signup_payload(email), format="json"
            )

        response = api_client.post(
            "/accounts/token/",
            {
                "email": email,
                "password": OSS_SIGNUP_PASSWORD,
                "recaptcha_response": "",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["access"]

    def test_organization_is_selected_server_side(
        self, db, api_client, no_outbound_email
    ):
        """Login does this from the first membership; signup must match, or the
        next authenticated request arrives with no org context."""
        from accounts.models import User

        email = "oss-owner-e@futureagi.com"
        with _oss():
            api_client.post(
                "/accounts/signup/", _oss_signup_payload(email), format="json"
            )

        created = User.objects.get(email=email)
        assert created.is_active is True
        assert created.config["selected_organization_id"] == str(
            created.organization.id
        )
        assert created.config["currentOrganizationId"] == str(created.organization.id)

    def test_no_signup_email_is_sent(self, db, api_client, no_outbound_email):
        with _oss():
            api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("oss-owner-f@futureagi.com"),
                format="json",
            )

        no_outbound_email.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestOssSignupPasswordValidation:
    """Django's validators now run, and their messages reach the form."""

    @pytest.mark.parametrize("weak_password", ["abc", "password", "12345678"])
    def test_weak_password_is_rejected_with_field_errors(
        self, db, api_client, no_outbound_email, weak_password
    ):
        """Used to surface as the opaque catch-all; now it is per-field."""
        with _oss():
            response = api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("oss-weak@futureagi.com", password=weak_password),
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        result = response.json()["result"]
        assert result["error_code"] == "SIGNUP_VALIDATION_FAILED"
        assert result["field_errors"]["password"]

    def test_field_errors_are_renderable_strings(
        self, db, api_client, no_outbound_email
    ):
        """The frontend prints these straight onto the form."""
        with _oss():
            response = api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("oss-weak2@futureagi.com", password="abc"),
                format="json",
            )

        messages = response.json()["result"]["field_errors"]["password"]
        assert isinstance(messages, list)
        assert all(isinstance(m, str) and m for m in messages)

    def test_rejected_signup_creates_no_account(
        self, db, api_client, no_outbound_email
    ):
        from accounts.models import User

        with _oss():
            api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("oss-weak3@futureagi.com", password="abc"),
                format="json",
            )

        assert not User.objects.filter(email="oss-weak3@futureagi.com").exists()


@pytest.mark.integration
@pytest.mark.api
class TestCloudSignupUnchanged:
    """The OSS branch must not leak into Cloud/EE."""

    def test_cloud_returns_the_check_your_email_message(
        self, db, api_client, no_outbound_email
    ):
        with (
            _oss(False),
            patch("accounts.views.signup.verify_recaptcha", return_value=True),
        ):
            response = api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("cloud-a@futureagi.com"),
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert "message" in response.json()["result"]

    def test_cloud_never_returns_a_session(self, db, api_client, no_outbound_email):
        """Tokens before verification would skip the verification entirely."""
        with (
            _oss(False),
            patch("accounts.views.signup.verify_recaptcha", return_value=True),
        ):
            response = api_client.post(
                "/accounts/signup/",
                _oss_signup_payload("cloud-b@futureagi.com"),
                format="json",
            )

        result = response.json()["result"]
        assert "access" not in result
        assert "refresh" not in result

    def test_cloud_ignores_a_posted_password(self, db, api_client, no_outbound_email):
        """password is allowlisted on OSS only, so a cloud caller cannot set one."""
        email = "cloud-c@futureagi.com"
        with (
            _oss(False),
            patch("accounts.views.signup.verify_recaptcha", return_value=True),
        ):
            api_client.post(
                "/accounts/signup/", _oss_signup_payload(email), format="json"
            )

        response = api_client.post(
            "/accounts/token/",
            {
                "email": email,
                "password": OSS_SIGNUP_PASSWORD,
                "recaptcha_response": "",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestOssPasswordResetLink:
    """OSS returns the reset link instead of mailing it, once an operator opts in.

    The endpoint takes no authentication and the link takes over the account it
    names, so the link is withheld unless ``OSS_RETURN_PASSWORD_RESET_LINK`` says
    the deployment already trusts everyone who can reach it.
    """

    @pytest.fixture(autouse=True)
    def _link_in_response(self):
        from accounts.services.password_reset import send_password_reset_email

        with (
            patch.dict(os.environ, {"OSS_RETURN_PASSWORD_RESET_LINK": "true"}),
            patch.object(send_password_reset_email, "apply_async") as send,
        ):
            yield
            send.assert_not_called()

    def test_link_is_returned_in_the_response(
        self, api_client, user, no_outbound_email
    ):
        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["reset_link"]

    def test_link_points_at_the_verify_route(self, api_client, user, no_outbound_email):
        """Same URL the email would have carried, so the existing confirm screen
        handles it unchanged."""
        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert "/auth/jwt/verify/" in response.json()["result"]["reset_link"]

    def test_no_email_is_sent(self, api_client, user, no_outbound_email):
        """The send is skipped entirely, not merely ignored."""
        with _oss():
            api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        no_outbound_email.assert_not_called()

    def test_unknown_address_is_told_so_plainly(
        self, api_client, db, no_outbound_email
    ):
        """Self-hosted has no enumeration risk worth the confusion — an admin
        who mistypes an address should be told, not handed a false success."""
        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": "nobody-oss@futureagi.com"},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "nobody-oss@futureagi.com" in response.json()["message"]

    def test_unknown_address_still_gets_no_link(
        self, api_client, db, no_outbound_email
    ):
        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": "nobody-oss@futureagi.com"},
                format="json",
            )

        assert "reset_link" not in response.json().get("result", {})
        no_outbound_email.assert_not_called()

    def test_each_request_issues_a_fresh_link(
        self, api_client, user, no_outbound_email
    ):
        with _oss():
            first = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()["result"]["reset_link"]
            second = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()["result"]["reset_link"]

        assert first != second

    def test_a_new_reset_invalidates_the_previous_link(
        self, api_client, user, no_outbound_email
    ):
        """An older reset link must not still change the password after a
        newer one was requested."""
        from django.contrib.auth.hashers import check_password
        from django.urls import reverse

        def confirm_path(reset_link):
            marker = "/auth/jwt/verify/"
            uid_token = reset_link.split(marker, 1)[1]
            uidb64, token = uid_token.split("/", 1)
            return reverse(
                "reset-password-confirm",
                kwargs={"uidb64": uidb64, "token": token},
            )

        with _oss():
            first = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()["result"]["reset_link"]
            second = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()["result"]["reset_link"]

        stale = api_client.post(
            confirm_path(first),
            {
                "new_password": "StaleResetPass123!",
                "repeat_password": "StaleResetPass123!",
            },
            format="json",
        )
        assert stale.status_code == status.HTTP_403_FORBIDDEN, stale.content
        user.refresh_from_db()
        assert not check_password("StaleResetPass123!", user.password)

        newest = api_client.post(
            confirm_path(second),
            {
                "new_password": "NewestResetPass123!",
                "repeat_password": "NewestResetPass123!",
            },
            format="json",
        )
        assert newest.status_code == status.HTTP_200_OK, newest.content
        user.refresh_from_db()
        assert check_password("NewestResetPass123!", user.password)

    def test_a_reset_request_leaves_a_live_session_signed_in(
        self, api_client, user, no_outbound_email
    ):
        """The reset secret shares the ACCESS type with a session. Asking for
        a reset must not sign that session out."""
        from django.core.cache import cache
        from django.utils import timezone

        from accounts.authentication import generate_encrypted_message
        from accounts.models.auth_token import AuthToken, AuthTokenType

        session = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        session_secret = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(session.id)}
        )
        cache.set(f"access_token_{session.id}", {"token": session_secret, "user": user})

        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        session.refresh_from_db()
        assert session.is_active is True
        assert cache.get(f"access_token_{session.id}") is not None

    def test_signing_in_again_retires_an_outstanding_reset_link(
        self, api_client, user, no_outbound_email
    ):
        from urllib.parse import urlparse

        from accounts.services.token_service import issue_tokens

        with _oss():
            link = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()["result"]["reset_link"]

        issue_tokens(user)
        uid_token = urlparse(link).path.split("/auth/jwt/verify/", 1)[1]
        uidb64, token = uid_token.split("/", 1)
        stale = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {
                "new_password": "AfterLoginReset123!",
                "repeat_password": "AfterLoginReset123!",
            },
            format="json",
        )
        assert stale.status_code == status.HTTP_403_FORBIDDEN, stale.content

    def test_password_login_retires_an_outstanding_reset_link(
        self, api_client, user, no_outbound_email
    ):
        """POST /accounts/token/ mints the session itself. It must retire the
        reset link, not only the helper that other sign-in paths call."""
        from urllib.parse import urlparse

        from django.contrib.auth.hashers import check_password

        with _oss():
            link = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()["result"]["reset_link"]

        login = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == status.HTTP_200_OK, login.content
        assert "access" in login.json()

        uid_token = urlparse(link).path.split("/auth/jwt/verify/", 1)[1]
        uidb64, token = uid_token.split("/", 1)
        stale = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {
                "new_password": "AfterPasswordLogin123!",
                "repeat_password": "AfterPasswordLogin123!",
            },
            format="json",
        )
        assert stale.status_code == status.HTTP_403_FORBIDDEN, stale.content
        user.refresh_from_db()
        assert not check_password("AfterPasswordLogin123!", user.password)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
class TestCloudPasswordResetUnchanged:
    def test_cloud_emails_the_link_and_does_not_return_it(
        self, api_client, user, no_outbound_email
    ):
        with _oss(False):
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert "reset_link" not in response.json()["result"]
        no_outbound_email.assert_called_once()

    def test_cloud_response_is_identical_for_known_and_unknown_addresses(
        self, api_client, user, no_outbound_email
    ):
        """Cloud must not become an account-existence oracle."""
        with _oss(False):
            known = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()
            unknown = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": "nobody-cloud@futureagi.com"},
                format="json",
            ).json()

        assert set(known["result"]) == set(unknown["result"]) == {"message"}


CONSOLE_EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"


@pytest.mark.unit
class TestOssResetUnavailableMessage:
    @pytest.mark.parametrize(
        "setup, command",
        [
            ("standalone", "docker compose exec --user 10001 app python manage.py"),
            ("distributed", "docker compose exec backend python manage.py"),
            (
                "helm",
                "kubectl -n <namespace> exec -it deploy/<release>-futureagi-backend "
                "-c backend -- python manage.py",
            ),
        ],
    )
    def test_names_the_recovery_command_of_the_setup(self, setup, command):
        """There is no container called futureagi-backend-1 in any setup."""
        from accounts.views.signup import oss_reset_unavailable_message

        with patch("tfc.utils.install_setup.current_setup", return_value=setup):
            message = oss_reset_unavailable_message()

        assert f"`{command} reset_password --email <address>`" in message
        assert "MAILGUN_API_KEY" in message


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
class TestOssPasswordResetByEmail:
    """A self-hosted install with email delivery configured mails the reset
    link like Cloud does; without it, the answer names the recovery command."""

    @pytest.fixture(autouse=True)
    def _link_withheld(self):
        with patch.dict(
            os.environ,
            {"OSS_RETURN_PASSWORD_RESET_LINK": "false", "MAILGUN_API_KEY": "key-test"},
        ):
            yield

    def test_the_link_is_mailed_once_email_is_configured(
        self, api_client, user, no_outbound_email
    ):
        # The test settings' locmem backend stands in for Mailgun.
        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert "reset_link" not in response.json()["result"]
        no_outbound_email.assert_called_once()
        assert no_outbound_email.call_args.args[1] == "reset_password.html"
        assert no_outbound_email.call_args.args[3] == [user.email]

    def test_unknown_address_gets_the_same_answer(
        self, api_client, user, db, no_outbound_email
    ):
        """With the link mailed, naming the address would make the endpoint
        an account-existence oracle, as it would on Cloud."""
        with _oss():
            known = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            ).json()
            unknown = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": "nobody-oss@futureagi.com"},
                format="json",
            ).json()

        assert set(known["result"]) == set(unknown["result"]) == {"message"}
        no_outbound_email.assert_called_once()

    @override_settings(EMAIL_BACKEND=CONSOLE_EMAIL_BACKEND)
    def test_without_delivery_the_answer_names_the_recovery_command(
        self, api_client, user, no_outbound_email, monkeypatch
    ):
        monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
        with _oss():
            response = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        message = response.json()["result"]["message"]
        assert (
            "docker compose exec --user 10001 app python manage.py reset_password "
            "--email <address>" in message
        )
        no_outbound_email.assert_not_called()


def _oss_gate(enabled=True):
    return patch("tfc.ee_gating.is_oss", return_value=enabled)


def _first_signup_payload(email):
    return {
        "email": email,
        "full_name": "Solo Dev",
        "company_name": "",
        "password": OSS_SIGNUP_PASSWORD,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("supplied_password", [True, False])
def test_every_signup_dispatches_demo_seeding_after_commit(
    supplied_password, no_outbound_email, django_capture_on_commit_callbacks
):
    from accounts.utils import first_signup

    payload = _first_signup_payload("demo-seed@futureagi.com")
    if not supplied_password:
        payload.pop("password")
    with (
        patch("accounts.utils.process_post_registration") as dispatch,
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
        patch("accounts.utils._record_signup_api_key_event"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            user = first_signup(payload)
            dispatch.assert_not_called()
        dispatch.assert_called_once()
        assert dispatch.call_args.args == (user.id,)
        assert dispatch.call_args.kwargs == {}
        user.refresh_from_db()
        assert user.has_usable_password() is supplied_password


@pytest.mark.django_db
def test_signup_survives_unavailable_post_registration_worker(
    no_outbound_email, django_capture_on_commit_callbacks, caplog
):
    from accounts.utils import first_signup

    payload = _first_signup_payload("demo-seed-worker-down@futureagi.com")
    with (
        patch(
            "accounts.utils.process_post_registration",
            side_effect=RuntimeError("Temporal unavailable"),
        ) as dispatch,
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration") as telemetry,
        patch("accounts.utils._record_signup_api_key_event"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            user = first_signup(payload)
            dispatch.assert_not_called()
        dispatch.assert_called_once_with(user.id)
        telemetry.assert_called_once()

    user.refresh_from_db()
    assert user.check_password(payload["password"])
    assert "Temporal unavailable" in caplog.text


def _deployment(monkeypatch, *, cloud=False, ee=False):
    """Set the deployment identity the signup gate actually reads.

    The gate keys on CLOUD_DEPLOYMENT, not on is_oss(), so an EE licence must
    be able to sit on a self-hosted install without turning the gate on.
    Both are read off `settings`, which parses the env once at import — setting
    the env var here would not reach the gate.
    """
    monkeypatch.setattr(settings, "CLOUD_DEPLOYMENT", "US" if cloud else "")
    monkeypatch.setattr(settings, "EE_LICENSE_KEY", "test-licence" if ee else "")


@pytest.mark.integration
class TestWorkEmailGate:
    """Self-hosters run on personal addresses, so every self-hosted install —
    licensed or not — accepts any domain. Only managed cloud requires a work
    email, and an operator can opt out of that."""

    def test_oss_accepts_a_free_provider_address(
        self, db, no_outbound_email, monkeypatch
    ):
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch)

        user = first_signup(_first_signup_payload("solo.dev@gmail.com"))

        assert user.email == "solo.dev@gmail.com"

    def test_ee_accepts_a_free_provider_address(
        self, db, no_outbound_email, monkeypatch
    ):
        """An EE licence buys features, not a different signup policy — the
        install is still self-hosted."""
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch, ee=True)

        user = first_signup(_first_signup_payload("solo.dev@gmail.com"))

        assert user.email == "solo.dev@gmail.com"

    def test_cloud_still_rejects_a_free_provider_address(
        self, db, no_outbound_email, monkeypatch
    ):
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch, cloud=True)

        with pytest.raises(Exception, match="work email address"):
            first_signup(_first_signup_payload("solo.dev@gmail.com"))

    @pytest.mark.parametrize("region", ["us", " EU "])
    def test_any_spelling_of_a_cloud_region_rejects_a_free_provider_address(
        self, db, no_outbound_email, monkeypatch, region
    ):
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        monkeypatch.setattr(settings, "CLOUD_DEPLOYMENT", region)

        with pytest.raises(Exception, match="work email address"):
            first_signup(_first_signup_payload("solo.dev@gmail.com"))

    def test_cloud_rejects_every_domain_on_the_list(
        self, db, no_outbound_email, monkeypatch
    ):
        """The list is mirrored in frontend/src/utils/workEmail.js — a domain
        added to one and not the other puts the form and the server at odds."""
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch, cloud=True)

        for domain in ("zoho.com", "icloud.com", "proton.me", "rediffmail.com"):
            with pytest.raises(Exception, match="work email address"):
                first_signup(_first_signup_payload(f"solo.dev@{domain}"))

    @pytest.mark.usefixtures("listed_example_provider")
    @pytest.mark.parametrize(
        ("domain", "expected_name"),
        [
            ("provider.example.invalid", ""),
            ("inbox.mailinator.com", ""),
            ("example.com", ""),
            ("company.example.invalid", "company"),
            ("café\N{IDEOGRAPHIC FULL STOP}example.invalid", "café"),
        ],
    )
    def test_work_email_and_default_company_name(
        self, db, no_outbound_email, monkeypatch, domain, expected_name
    ):
        from accounts.utils import first_signup, is_work_email

        monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
        address = f"member@{domain}"
        assert is_work_email(address) is bool(expected_name)
        user = first_signup(_first_signup_payload(address))
        assert user.organization.name == expected_name

    @pytest.mark.usefixtures("listed_example_provider")
    def test_a_domain_folding_to_a_free_provider_is_refused(
        self, db, no_outbound_email, monkeypatch
    ):
        """A fullwidth spelling of a free provider is not a work address, and
        sign-up refuses the domain outright instead of storing its fold."""
        from accounts.models import User
        from accounts.utils import first_signup, is_work_email

        monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
        address = "member@\N{FULLWIDTH LATIN SMALL LETTER I}Cloud.COM"
        assert is_work_email(address) is False
        with pytest.raises(ValueError, match="folding"):
            first_signup(_first_signup_payload(address))
        assert not User.objects.filter(email__iexact="member@icloud.com").exists()

    @pytest.mark.parametrize(
        "dot",
        [
            "\N{IDEOGRAPHIC FULL STOP}",
            "\N{FULLWIDTH FULL STOP}",
            "\N{HALFWIDTH IDEOGRAPHIC FULL STOP}",
        ],
    )
    def test_company_address_with_idna_label_separator(self, db, dot):
        from accounts.utils import is_work_email
        from tfc.constants.email import default_organization_name

        address = f"owner@acme{dot}invalid"
        assert is_work_email(address)
        assert default_organization_name(address) == "acme"

    def test_explicit_false_still_overrides_the_self_hosted_default(
        self, db, no_outbound_email, monkeypatch
    ):
        """An operator who sets it explicitly outranks the deployment default."""
        from accounts.utils import first_signup

        monkeypatch.setenv("ALLOW_ANY_EMAIL", "false")
        _deployment(monkeypatch)

        with pytest.raises(Exception, match="work email address"):
            first_signup(_first_signup_payload("solo.dev@gmail.com"))

    def test_explicit_true_still_opens_cloud_up(
        self, db, no_outbound_email, monkeypatch
    ):
        from accounts.utils import first_signup

        monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
        _deployment(monkeypatch, cloud=True)

        user = first_signup(_first_signup_payload("solo.dev@gmail.com"))

        assert user.email == "solo.dev@gmail.com"

    def test_work_email_is_accepted_on_every_deployment(
        self, db, no_outbound_email, monkeypatch
    ):
        from accounts.utils import first_signup

        monkeypatch.delenv("ALLOW_ANY_EMAIL", raising=False)
        _deployment(monkeypatch, cloud=True)

        user = first_signup(_first_signup_payload("owner@acmecorp.dev"))

        assert user.email == "owner@acmecorp.dev"


@pytest.mark.unit
class TestDisposableEmailDomains:
    """The packaged blocklist and the hand-maintained free-provider set cover
    different things, so the gate has to consult both."""

    def test_a_listed_throwaway_provider_is_disposable(self):
        from accounts.utils import is_disposable_email_domain

        assert is_disposable_email_domain("mailinator.com")

    def test_subdomains_of_a_listed_provider_are_disposable(self):
        """Mailinator hands out `anything.mailinator.com`; matching the exact
        domain alone would let every one of those through."""
        from accounts.utils import is_disposable_email_domain

        assert is_disposable_email_domain("inbox.mailinator.com")
        assert is_disposable_email_domain("deep.nested.mailinator.com")

    def test_a_company_domain_is_not_disposable(self):
        from accounts.utils import is_disposable_email_domain

        assert not is_disposable_email_domain("futureagi.com")
        assert not is_disposable_email_domain("mail.futureagi.com")

    def test_a_never_disposable_provider_wins_over_the_refreshed_list(self):
        """A weekly refresh that lists a real provider must not start
        rejecting its users; the exemption covers its subdomains too."""
        from tfc.constants import email

        listed = {"agent.qq.com", "throwaway.agent.qq.com"}
        refreshed = email.DISPOSABLE_EMAIL_DOMAINS | listed
        with patch.object(email, "DISPOSABLE_EMAIL_DOMAINS", refreshed):
            assert not email.is_disposable_email_domain("agent.qq.com")
            assert not email.is_disposable_email_domain("team.agent.qq.com")
            # A more specific listed subdomain is still caught first.
            assert email.is_disposable_email_domain("throwaway.agent.qq.com")
            assert email.is_disposable_email_domain("mailinator.com")

    def test_the_bare_tld_is_never_matched(self):
        """The walk stops before the last label, so a stray `.com` in the
        blocklist could not take out every commercial domain."""
        from accounts.utils import is_disposable_email_domain

        assert not is_disposable_email_domain("com")

    def test_locally_added_providers_are_disposable(self):
        """Domains we saw at signup before upstream listed them. The packaged
        list is regenerated wholesale, so these live in a separate set that the
        weekly refresh cannot clobber."""
        from accounts.utils import is_disposable_email_domain

        assert is_disposable_email_domain("insight-travel.my.id")
        assert is_disposable_email_domain("uberip.com")
        assert is_disposable_email_domain("mail.uberip.com")

    @pytest.mark.parametrize(
        "domain",
        [
            "acme-corp.io",
            "euploading.com",
            "freelet.org",
            "futureagi-probe.com",
            "g3m4.dev",
            "securitytest.net",
            "ethereal.email",
            "inbox.mailtrap.io",
            "mailosaur.net",
            "testmail.app",
        ],
    )
    def test_bulk_signup_domains_are_refused(self, db, domain):
        """Domains seen only on bulk throwaway sign-ups are refused, and so is
        any subdomain of them."""
        from accounts.utils import is_disposable_email_domain, is_work_email

        assert is_disposable_email_domain(domain)
        assert is_disposable_email_domain(f"mail.{domain}")
        assert not is_work_email(f"someone@{domain}")

    def test_test_inbox_services_do_not_swallow_their_company_domains(self):
        """Only the receive-only test inboxes are refused, not the vendors'
        own company domains."""
        from accounts.utils import is_disposable_email_domain

        assert not is_disposable_email_domain("mailtrap.io")
        assert not is_disposable_email_domain("mailosaur.com")

    def test_the_local_set_does_not_swallow_its_parent_domain(self):
        """`insight-travel.my.id` is one host under the `my.id` public suffix,
        not the whole namespace -- listing it must not block every `.my.id`."""
        from accounts.utils import is_disposable_email_domain

        assert not is_disposable_email_domain("acme.my.id")

    def test_free_providers_are_absent_from_the_package_list(self):
        """gmail and friends are permanent mailboxes, not throwaways, so the
        package does not list them. Dropping the hand-maintained set in favour
        of the package alone would silently reopen the gate to them."""
        from accounts.disposable_domains import DISPOSABLE_EMAIL_DOMAINS

        assert "gmail.com" not in DISPOSABLE_EMAIL_DOMAINS
        assert "yahoo.com" not in DISPOSABLE_EMAIL_DOMAINS


@pytest.mark.unit
class TestAuthLinkBuilders:
    def test_reset_link_uses_the_uid_and_token_it_is_given(self):
        """The caller has already minted the AuthToken the token encodes;
        deriving a second one here would leave a stray active token behind."""
        from accounts.utils import build_password_reset_link

        assert build_password_reset_link("UID123", "TOKEN456").endswith(
            "/auth/jwt/verify/UID123/TOKEN456"
        )

    def test_invite_and_reset_links_target_different_routes(self, user):
        from accounts.utils import build_invite_accept_link, build_password_reset_link

        assert "/auth/jwt/invitation/accept/" in build_invite_accept_link(user)
        assert "/auth/jwt/verify/" in build_password_reset_link("u", "t")

    @override_settings(
        APP_URL="localhost:3000",
        APP_BASE_URL="http://localhost:3000",
        FRONTEND_BASE_URL="",
    )
    def test_links_carry_a_scheme(self):
        """APP_URL is a bare host; a link built from it alone
        (``localhost:3000/auth/...``) does not open from a copied invite."""
        from accounts.models import User
        from accounts.utils import build_invite_accept_link, build_password_reset_link

        invitee = User(email="invitee-oss@futureagi.com")

        assert build_invite_accept_link(invitee).startswith(
            "http://localhost:3000/auth/jwt/invitation/accept/"
        )
        assert build_password_reset_link("UID123", "TOKEN456") == (
            "http://localhost:3000/auth/jwt/verify/UID123/TOKEN456"
        )

    @override_settings(
        APP_BASE_URL="http://internal-backend:8000",
        FRONTEND_BASE_URL="https://app.example.test/",
    )
    def test_reset_link_uses_configured_public_frontend_origin(self):
        """build_password_reset_link prefers FRONTEND_BASE_URL over APP_BASE_URL."""
        from accounts.utils import build_password_reset_link

        assert build_password_reset_link("UID123", "TOKEN456") == (
            "https://app.example.test/auth/jwt/verify/UID123/TOKEN456"
        )


@pytest.fixture
def pending_invite(db, user):
    """An invited-but-not-yet-active user, plus the PENDING invite row the
    member list joins against."""
    from accounts.models import User
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level

    invitee = User.objects.create_user(
        email="invitee-oss@futureagi.com",
        password="unusable-until-accepted",
        name="Invitee",
        organization=user.organization,
        invited_by=user,
        is_active=False,
    )
    OrganizationInvite.objects.create(
        organization=user.organization,
        target_email=invitee.email,
        status=InviteStatus.PENDING,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=user,
    )
    return invitee


def _member_rows(client):
    response = client.get("/accounts/organization/members/")
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    return result["results"] if isinstance(result, dict) else result


@pytest.mark.integration
@pytest.mark.api
class TestInviteLinkOnMemberList:
    """Without SMTP the invite mail never lands, so an admin needs the link."""

    def test_oss_exposes_the_link_on_pending_invites(self, auth_client, pending_invite):
        with _oss_gate(True):
            rows = _member_rows(auth_client)

        invite = next(r for r in rows if r.get("type") == "invite")
        assert "/auth/jwt/invitation/accept/" in invite["invite_link"]

    def test_cloud_keeps_the_link_email_only(self, auth_client, pending_invite):
        with _oss_gate(False):
            rows = _member_rows(auth_client)

        invite = next(r for r in rows if r.get("type") == "invite")
        assert "invite_link" not in invite

    def test_active_members_never_carry_a_link(self, auth_client, pending_invite):
        """Only an unclaimed invite has a link; an active account must not."""
        with _oss_gate(True):
            rows = _member_rows(auth_client)

        for row in rows:
            if row.get("type") == "member":
                assert "invite_link" not in row


INVITE_CREATE_URL = "/accounts/organization/invite/"
FRESH_INVITEE = "fresh-invitee@futureagi.com"


def _invite(client, emails):
    from tfc.constants.levels import Level

    return client.post(
        INVITE_CREATE_URL,
        {"emails": emails, "org_level": Level.VIEWER},
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
class TestInviteLinkOnInviteCreate:
    """Returning the link on create saves the admin a trip to the member list."""

    def test_oss_returns_a_link_per_new_invite(self, auth_client):
        with _oss_gate(True):
            response = _invite(auth_client, [FRESH_INVITEE])

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["invited"] == [FRESH_INVITEE]
        (invite,) = result["invites"]
        assert invite["email"] == FRESH_INVITEE
        assert "/auth/jwt/invitation/accept/" in invite["invite_link"]

    def test_cloud_keeps_the_link_email_only(self, auth_client):
        with _oss_gate(False):
            response = _invite(auth_client, [FRESH_INVITEE])

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["invited"] == [FRESH_INVITEE]
        assert "invites" not in result

    def test_already_active_accounts_get_no_link(self, auth_client, second_user):
        """An account that can already log in has nothing to accept."""
        with _oss_gate(True):
            response = _invite(auth_client, [FRESH_INVITEE, second_user.email])

        result = response.json()["result"]
        assert set(result["invited"]) == {FRESH_INVITEE, second_user.email}
        assert [i["email"] for i in result["invites"]] == [FRESH_INVITEE]
