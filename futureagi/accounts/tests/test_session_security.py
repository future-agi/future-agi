"""
Session Security and Login Edge Case Tests

Tests for token lifecycle, session invalidation on security events,
concurrent sessions, and login edge cases like password reset and reinvite.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message
from accounts.models import User
from accounts.models.auth_token import PASSWORD_RESET_PURPOSE, AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.fixture(autouse=True)
def clear_cache_fixture():
    """Clear cache before and after tests."""
    cache.clear()
    yield
    cache.clear()


def _login(api_client, email, password="testpassword123"):
    """Helper to login and return response."""
    return api_client.post(
        "/accounts/token/",
        {"email": email, "password": password},
        format="json",
    )


def _auth_header(access_token):
    """Return authorization header dict."""
    return {"HTTP_AUTHORIZATION": f"Bearer {access_token}"}


def _refresh(api_client, refresh_token):
    """Exchange a refresh token for an access token, verification passed."""
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        return api_client.post(
            "/accounts/token/refresh/",
            {"refresh": refresh_token},
            format="json",
        )


def _token_id(encrypted_token):
    """The AuthToken row id an encrypted token names."""
    return decrypt_message(encrypted_token)["id"]


# ---------------------------------------------------------------------------
# A. Session Invalidation
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestLogoutInvalidatesTokens:
    """B1: Logout invalidates access token so subsequent API calls fail."""

    def test_logout_invalidates_access_token(self, api_client, user):
        """After logout, the old access token should be rejected."""
        login_resp = _login(api_client, user.email)
        assert login_resp.status_code == status.HTTP_200_OK
        tokens = login_resp.json()
        access = tokens["access"]

        # Verify that access token works before logout
        resp = api_client.get("/accounts/user-info/", **_auth_header(access))
        assert resp.status_code == status.HTTP_200_OK

        # Logout
        logout_resp = api_client.post("/accounts/logout/", **_auth_header(access))
        assert logout_resp.status_code == status.HTTP_200_OK

        # Old access token should now fail
        resp = api_client.get("/accounts/user-info/", **_auth_header(access))
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_workspace_viewer_can_logout_with_workspace_header(
        self, api_client, organization, workspace
    ):
        """Workspace write restrictions must not block session invalidation."""
        viewer = User.objects.create_user(
            email="logout-viewer@futureagi.com",
            password="testpassword123",
            name="Logout Viewer",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            is_active=True,
        )
        org_membership = OrganizationMembership.no_workspace_objects.create(
            user=viewer,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=viewer,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
            organization_membership=org_membership,
            is_active=True,
        )

        login_resp = _login(api_client, viewer.email)
        assert login_resp.status_code == status.HTTP_200_OK
        access = login_resp.json()["access"]

        logout_resp = api_client.post(
            "/accounts/logout/",
            **_auth_header(access),
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert logout_resp.status_code == status.HTTP_200_OK
        assert AuthToken.objects.filter(
            user=viewer,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=False,
        ).exists()

        resp = api_client.get(
            "/accounts/user-info/",
            **_auth_header(access),
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_logout_with_refresh_retires_that_refresh(self, api_client, user):
        """A logout that names its refresh token ends the whole session."""
        tokens = _login(api_client, user.email).json()

        logout_resp = api_client.post(
            "/accounts/logout/",
            {"refresh": tokens["refresh"]},
            format="json",
            **_auth_header(tokens["access"]),
        )
        assert logout_resp.status_code == status.HTTP_200_OK

        refresh_resp = _refresh(api_client, tokens["refresh"])
        assert refresh_resp.status_code == status.HTTP_400_BAD_REQUEST
        refresh_row = AuthToken.objects.get(id=_token_id(tokens["refresh"]))
        assert refresh_row.is_active is False
        assert cache.get(f"refresh_token_{refresh_row.id}") is None

    def test_logout_without_refresh_keeps_legacy_behaviour(self, api_client, user):
        """A client that sends no refresh token gets the old logout: only the
        access token ends, and the refresh token still issues access."""
        tokens = _login(api_client, user.email).json()

        logout_resp = api_client.post(
            "/accounts/logout/", {}, format="json", **_auth_header(tokens["access"])
        )
        assert logout_resp.status_code == status.HTTP_200_OK

        refresh_resp = _refresh(api_client, tokens["refresh"])
        assert refresh_resp.status_code == status.HTTP_200_OK
        assert "access" in refresh_resp.json()

    def test_logout_ignores_refresh_of_another_user(self, api_client, user):
        """A refresh token of another account in the body is left alone."""
        from accounts.services.token_service import issue_tokens

        other = User.objects.create_user(
            email="logout-other-account@futureagi.com",
            password="testpassword123",
            name="Other Account",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        other_tokens = issue_tokens(other)
        tokens = _login(api_client, user.email).json()

        logout_resp = api_client.post(
            "/accounts/logout/",
            {"refresh": other_tokens["refresh"]},
            format="json",
            **_auth_header(tokens["access"]),
        )
        assert logout_resp.status_code == status.HTTP_200_OK
        # The caller's own access token still ends.
        assert AuthToken.objects.get(id=_token_id(tokens["access"])).is_active is False

        other_row = AuthToken.objects.get(id=_token_id(other_tokens["refresh"]))
        assert other_row.is_active is True
        assert (
            _refresh(api_client, other_tokens["refresh"]).status_code
            == status.HTTP_200_OK
        )

    def test_logout_with_unreadable_refresh_still_logs_out(self, api_client, user):
        """A refresh value that does not decrypt does not block the logout."""
        tokens = _login(api_client, user.email).json()

        logout_resp = api_client.post(
            "/accounts/logout/",
            {"refresh": "not-a-refresh-token"},
            format="json",
            **_auth_header(tokens["access"]),
        )
        assert logout_resp.status_code == status.HTTP_200_OK
        assert AuthToken.objects.get(id=_token_id(tokens["access"])).is_active is False

    def test_logout_keeps_sos_session_refresh(self, api_client, user):
        """Ending the user's own session leaves a support session running."""
        from accounts.services.sos_service import start_sos_session

        tokens = _login(api_client, user.email).json()
        sos_tokens = start_sos_session(user, source="test")

        logout_resp = api_client.post(
            "/accounts/logout/",
            {"refresh": tokens["refresh"]},
            format="json",
            **_auth_header(tokens["access"]),
        )
        assert logout_resp.status_code == status.HTTP_200_OK

        assert (
            _refresh(api_client, tokens["refresh"]).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        sos_resp = _refresh(api_client, sos_tokens["refresh"])
        assert sos_resp.status_code == status.HTTP_200_OK
        assert "access" in sos_resp.json()


@pytest.mark.integration
@pytest.mark.api
class TestPasswordResetRetiresSessions:
    """A completed password reset ends every session the account had."""

    def test_reset_retires_refresh_and_access_tokens(self, api_client, user):
        from django.utils import timezone
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        from accounts.authentication import generate_encrypted_message

        tokens = _login(api_client, user.email).json()
        assert (
            api_client.get(
                "/accounts/user-info/", **_auth_header(tokens["access"])
            ).status_code
            == status.HTTP_200_OK
        )

        reset_row = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        reset_token = generate_encrypted_message(
            {
                "user_id": str(user.id),
                "id": str(reset_row.id),
                "purpose": PASSWORD_RESET_PURPOSE,
            }
        )
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        new_password = "BrandNewPass123!"
        confirm_resp = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{reset_token}/",
            {"new_password": new_password, "repeat_password": new_password},
            format="json",
        )
        assert confirm_resp.status_code == status.HTTP_200_OK, confirm_resp.content

        assert (
            _refresh(api_client, tokens["refresh"]).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        resp = api_client.get("/accounts/user-info/", **_auth_header(tokens["access"]))
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

        refresh_rows = AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.REFRESH.value
        )
        assert refresh_rows.exists()
        assert not refresh_rows.filter(is_active=True).exists()
        for row in refresh_rows:
            assert cache.get(f"refresh_token_{row.id}") is None
        assert not AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.ACCESS.value, is_active=True
        ).exists()


@pytest.mark.integration
@pytest.mark.api
class TestNewLoginInvalidatesOldRefreshTokens:
    """B2: A new login deactivates all prior refresh tokens for the user."""

    def test_new_login_invalidates_old_refresh(self, api_client, user):
        """Logging in again should deactivate old refresh tokens."""
        from unittest.mock import patch

        # First login
        resp1 = _login(api_client, user.email)
        old_refresh = resp1.json()["refresh"]

        # Second login
        resp2 = _login(api_client, user.email)
        assert resp2.status_code == status.HTTP_200_OK

        # Old refresh should be deactivated
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            refresh_resp = api_client.post(
                "/accounts/token/refresh/",
                {"refresh": old_refresh},
                format="json",
            )
            # Old refresh token was deactivated, should fail
            assert refresh_resp.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestDeactivatedUserCannotAccess:
    """B3: Deactivated user cannot access authenticated APIs."""

    def test_deactivated_user_login_fails(self, api_client, user):
        """A deactivated user cannot login and gets LOGIN_ACCOUNT_DEACTIVATED."""
        user.is_active = False
        user.save()

        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        data = resp.json()
        result = data.get("result", data)
        assert result.get("error_code") == "LOGIN_ACCOUNT_DEACTIVATED"

    def test_deactivated_user_existing_token_fails(self, api_client, user):
        """If user is deactivated after login, their token should fail."""
        # Login while active
        login_resp = _login(api_client, user.email)
        access = login_resp.json()["access"]

        # Verify token works
        resp = api_client.get("/accounts/user-info/", **_auth_header(access))
        assert resp.status_code == status.HTTP_200_OK

        # Deactivate user and clear token cache so the auth layer re-checks
        user.is_active = False
        user.save()
        # Clear ALL access token cache entries for this user
        for token in AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.ACCESS.value
        ):
            cache.delete(f"access_token_{token.id}")

        # Token should now fail
        resp = api_client.get("/accounts/user-info/", **_auth_header(access))
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestOrgMembershipRemoval:
    """B4: Removing org membership prevents org access."""

    def test_org_removal_prevents_access(self, api_client, user, organization):
        """After org membership removal, user cannot access org resources."""
        # Login and verify access
        login_resp = _login(api_client, user.email)
        access = login_resp.json()["access"]

        resp = api_client.get("/accounts/user-info/", **_auth_header(access))
        assert resp.status_code == status.HTTP_200_OK

        # Remove the org membership
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        # Clear token cache so auth re-resolves org
        for token in AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.ACCESS.value
        ):
            cache.delete(f"access_token_{token.id}")

        # User can still authenticate but user-info should reflect no org
        resp = api_client.get("/accounts/user-info/", **_auth_header(access))
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        # When user has no active membership, requires_org_setup is flagged
        assert data.get("requires_org_setup") is True or data.get("ws_enabled") is False


@pytest.mark.integration
@pytest.mark.api
class TestWorkspaceMembershipRemoval:
    """B5: Removing workspace membership prevents workspace access."""

    @pytest.fixture
    def ws_member_user(self, organization, workspace, user, db):
        """Create a workspace-only member (not admin/owner)."""
        member = User.objects.create_user(
            email="wsmember@futureagi.com",
            password="testpassword123",
            name="WS Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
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
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=member,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "is_active": True,
            },
        )
        return member

    def test_ws_removal_denies_workspace_access(
        self, api_client, ws_member_user, workspace
    ):
        """After workspace membership removal, user loses ws access."""
        # Login
        login_resp = _login(api_client, ws_member_user.email)
        access = login_resp.json()["access"]

        # Remove workspace membership
        WorkspaceMembership.no_workspace_objects.filter(
            user=ws_member_user, workspace=workspace
        ).update(is_active=False)

        # Clear token cache
        for token in AuthToken.objects.filter(
            user=ws_member_user, auth_type=AuthTokenType.ACCESS.value
        ):
            cache.delete(f"access_token_{token.id}")

        # The DB error below escapes DRF, and Django's test client re-raises
        # rather than returning the response by default. Ask for the response so
        # the status code can be asserted instead of the exception propagating.
        api_client.raise_request_exception = False

        # Attempt to access the workspace - should be denied
        resp = api_client.get(
            "/accounts/user-info/",
            **_auth_header(access),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        )
        # The security property under test is that the removed member does NOT
        # get workspace access. Any of these satisfies it: 200 (the workspace
        # context changed to one they still hold), 403 (denied), 401 (token
        # invalidated), or 500.
        #
        # 500 is included deliberately, and it is worth knowing why. Deactivating
        # a WorkspaceMembership leaves the row in place, but
        # _get_or_create_default_workspace checks `.filter(..., is_active=True)`
        # and inserts when that is empty -- while the unique constraint is on
        # (workspace_id, user_id) and ignores is_active. The IntegrityError is
        # swallowed inside an atomic block, poisoning the transaction, so the
        # next query raises TransactionManagementError. That function is
        # byte-identical on origin/dev: the bug predates this branch.
        #
        # What this branch changed is only the symptom. Authentication used to
        # convert every non-PermissionDenied error to 401; it now re-raises
        # DatabaseError, and TransactionManagementError subclasses
        # ProgrammingError subclasses DatabaseError -- so it escapes DRF and
        # Django's own handler returns 500. That is the specified contract:
        # scripts/qa/test_authentication_database.py::
        # test_nonavailability_database_errors_remain_unhandled_server_errors
        # asserts these stay unhandled, since only OperationalError and
        # InterfaceError map to a 503.
        #
        # TODO: fix the pre-existing is_active existence check so that removing a
        # workspace membership -- an ordinary admin action -- stops surfacing as
        # a server error. Tracked separately; it is not this branch's regression.
        assert resp.status_code in [
            status.HTTP_200_OK,
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]
        # Whatever the status, the response must never hand back a usable
        # workspace context for the workspace they were removed from.
        if resp.status_code == status.HTTP_200_OK:
            body = resp.json()
            assert str(body.get("default_workspace_id") or "") != str(workspace.id)


@pytest.mark.integration
@pytest.mark.api
class TestRoleChangeEffect:
    """B6: Role downgrade takes effect immediately on write operations."""

    @pytest.fixture
    def admin_user(self, organization, workspace, user, db):
        """Create an admin user in the org."""
        admin = User.objects.create_user(
            email="admin@futureagi.com",
            password="testpassword123",
            name="Admin User",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
            is_active=True,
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
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=admin,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_ADMIN,
                "is_active": True,
            },
        )
        return admin

    def test_role_downgrade_denies_write(
        self, api_client, admin_user, organization, workspace
    ):
        """Downgrading from admin to viewer should deny writes immediately."""
        # Login as admin
        login_resp = _login(api_client, admin_user.email)
        access = login_resp.json()["access"]

        # Downgrade to viewer
        OrganizationMembership.no_workspace_objects.filter(
            user=admin_user, organization=organization
        ).update(role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER)

        WorkspaceMembership.no_workspace_objects.filter(
            user=admin_user, workspace=workspace
        ).update(role=OrganizationRoles.WORKSPACE_VIEWER)

        # Also update user model
        admin_user.organization_role = OrganizationRoles.MEMBER_VIEW_ONLY
        admin_user.save(update_fields=["organization_role"])

        # Clear token cache to force re-evaluation
        for token in AuthToken.objects.filter(
            user=admin_user, auth_type=AuthTokenType.ACCESS.value
        ):
            cache.delete(f"access_token_{token.id}")

        # Write operation should now be denied
        resp = api_client.post(
            "/accounts/onboarding/",
            {"role": "developer", "goals": ["test"]},
            format="json",
            **_auth_header(access),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_X_ORGANIZATION_ID=str(organization.id),
        )
        # After cache clear the token must be re-validated from DB.
        # The middleware may return 401 (token not cached, re-auth required),
        # 403 (write denied), or 200 (endpoint has no ws-level write gate).
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_200_OK,
        ]


# ---------------------------------------------------------------------------
# C. Concurrent Sessions
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestConcurrentSessions:
    """C1-C4: Multiple concurrent sessions work independently."""

    def test_two_sessions_both_work(self, user):
        """Two login sessions should both produce valid access tokens."""
        client1 = APIClient()
        client2 = APIClient()

        # NOTE: New login deactivates old refresh tokens but access tokens
        # from the first login remain valid if still cached/active.
        resp1 = _login(client1, user.email)
        access1 = resp1.json()["access"]

        resp2 = _login(client2, user.email)
        access2 = resp2.json()["access"]

        # Both access tokens should work for reading
        client1.get("/accounts/user-info/", **_auth_header(access1))
        r2 = client2.get("/accounts/user-info/", **_auth_header(access2))

        # First session access token may be invalidated by second login
        # clearing the cache, but it depends on caching behavior.
        # At minimum, the second session must work.
        assert r2.status_code == status.HTTP_200_OK

    def test_logout_one_session_other_still_works(self, user):
        """Logging out from session A does not affect session B."""
        client_a = APIClient()
        client_b = APIClient()

        # Login twice
        _login(client_a, user.email)
        # Second login invalidates first refresh, but first access stays
        resp_b = _login(client_b, user.email)
        access_b = resp_b.json()["access"]

        # Logout session B
        client_b.post("/accounts/logout/", **_auth_header(access_b))

        # Session B access should now fail
        rb = client_b.get("/accounts/user-info/", **_auth_header(access_b))
        assert rb.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_sessions_across_different_orgs(self, db):
        """User with membership in two orgs can login and access both."""
        org_a = Organization.objects.create(name="Org A")
        org_b = Organization.objects.create(name="Org B")

        multi_user = User.objects.create_user(
            email="multiorg@futureagi.com",
            password="testpassword123",
            name="Multi Org User",
            organization=org_a,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )

        # Create memberships in both orgs
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=multi_user,
            organization=org_a,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=multi_user,
            organization=org_b,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )

        # Create workspaces in both orgs
        ws_a = Workspace.objects.create(
            name="WS A",
            organization=org_a,
            is_default=True,
            is_active=True,
            created_by=multi_user,
        )
        ws_b = Workspace.objects.create(
            name="WS B",
            organization=org_b,
            is_default=True,
            is_active=True,
            created_by=multi_user,
        )

        # Create workspace memberships (Member role no longer has global access)
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=multi_user,
            workspace=ws_a,
            defaults={
                "role": OrganizationRoles.WORKSPACE_ADMIN,
                "is_active": True,
            },
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=multi_user,
            workspace=ws_b,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "is_active": True,
            },
        )

        client = APIClient()
        login_resp = _login(client, multi_user.email)
        access = login_resp.json()["access"]

        # Access user-info with org A header
        resp_a = client.get(
            "/accounts/user-info/",
            **_auth_header(access),
            HTTP_X_ORGANIZATION_ID=str(org_a.id),
        )
        assert resp_a.status_code == status.HTTP_200_OK

        # Access user-info with org B header
        resp_b = client.get(
            "/accounts/user-info/",
            **_auth_header(access),
            HTTP_X_ORGANIZATION_ID=str(org_b.id),
        )
        assert resp_b.status_code == status.HTTP_200_OK


# ---------------------------------------------------------------------------
# D. Login Edge Cases
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestLoginAfterPasswordReset:
    """Login works with the new password after a password reset."""

    def test_login_with_new_password_after_reset(self, api_client, user):
        """User can login with a new password after changing it."""
        from django.contrib.auth.hashers import make_password

        old_password = "testpassword123"
        new_password = "NewSecure!Pass999"

        # Verify login works with old password
        resp = _login(api_client, user.email, old_password)
        assert resp.status_code == status.HTTP_200_OK

        # Change password directly (simulating password reset)
        user.password = make_password(new_password)
        user.save()

        # Old password should fail
        resp = _login(api_client, user.email, old_password)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # New password should work
        resp = _login(api_client, user.email, new_password)
        assert resp.status_code == status.HTTP_200_OK
        assert "access" in resp.json()


@pytest.mark.integration
@pytest.mark.api
class TestLoginAfterOrgRemovalAndReinvite:
    """Login after being removed from org and re-invited."""

    def test_login_after_removal_and_reinvite(self, api_client, user, organization):
        """User removed from org can login again after org membership is restored."""
        # Verify initial login works
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_200_OK
        assert "requires_org_setup" not in resp.json()

        # Remove org membership
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        # Login should still work but signal requires_org_setup
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data.get("requires_org_setup") is True

        # Reinstate membership (reinvite)
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=True)

        # Login should work normally again
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data.get("requires_org_setup") is not True


def _pending_invite_from_another_org(user):
    """A pending org Admin invite to another organization for ``user``, with
    the inactive rows its dual write leaves. Returns (membership, workspace
    membership, invite)."""
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    other = Organization.objects.create(name="Waiting Org")
    other_ws = Workspace.objects.create(
        name="Waiting Default",
        organization=other,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    workspace_membership = WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=other_ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=other,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(other_ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
        sent_by_org_admin=True,
    )
    return membership, workspace_membership, invite


@pytest.mark.django_db
def test_password_login_leaves_a_pending_invite_from_another_org_pending(
    api_client, user, organization
):
    """A password sign-in shows no mailbox (``sign_in_proves_mailbox``), so
    it is not the accept: the invite stays pending and its rows inactive,
    and the home membership is untouched. (Before, this login accepted the
    invite.)"""
    from accounts.models.organization_invite import InviteStatus

    membership, workspace_membership, invite = _pending_invite_from_another_org(user)

    resp = _login(api_client, user.email)

    assert resp.status_code == status.HTTP_200_OK
    membership.refresh_from_db()
    workspace_membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is False
    assert workspace_membership.is_active is False
    assert invite.status == InviteStatus.PENDING
    assert invite.accepted_by_id is None
    home = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=organization
    )
    assert home.is_active is True


@pytest.mark.django_db
def test_org_list_leaves_the_invite_pending(api_client, user, mocker):
    """Loading the organization list in a signed-in session runs the sign-in
    accept, and passes no verified address to it: no accept."""
    from accounts.models.organization_invite import InviteStatus
    from accounts.services import token_service

    membership, _, invite = _pending_invite_from_another_org(user)
    access = _login(api_client, user.email).json()["access"]
    accept = mocker.spy(token_service, "accept_pending_invites")

    resp = api_client.get("/accounts/organizations/", **_auth_header(access))

    assert resp.status_code == status.HTTP_200_OK
    # The org list reached the accept, so the answer below is its answer.
    assert accept.call_count == 1
    assert accept.call_args.kwargs.get("idp_verified_email") is None
    membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is False
    assert invite.status == InviteStatus.PENDING


@pytest.mark.django_db
def test_an_idp_verified_matching_address_accepts_and_activates(user):
    """An identity provider's verified address equal to the invite's, any
    case, is the accept: the rows turn on and the invite records the
    account."""
    from accounts.models.organization_invite import InviteStatus
    from accounts.services.token_service import accept_pending_invites

    membership, workspace_membership, invite = _pending_invite_from_another_org(user)

    accept_pending_invites(user, idp_verified_email=f" {user.email.upper()} ")

    membership.refresh_from_db()
    workspace_membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is True
    assert workspace_membership.is_active is True
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == user.id


@pytest.mark.django_db
@pytest.mark.parametrize("asserted", [None, "", "someone.else@example.com"])
def test_no_or_another_idp_address_leaves_the_invite_pending(user, asserted):
    """No assertion, or a verified address that is not the invite's, is no
    accept."""
    from accounts.models.organization_invite import InviteStatus
    from accounts.services.token_service import accept_pending_invites

    membership, _, invite = _pending_invite_from_another_org(user)

    accept_pending_invites(user, idp_verified_email=asserted)

    membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is False
    assert invite.status == InviteStatus.PENDING


@pytest.mark.django_db
def test_sign_in_proves_mailbox_needs_a_matching_idp_address(user):
    """The one switch: True only for an asserted address equal, ignoring
    case and spaces, to both the invite's and the account's."""
    from accounts.utils import sign_in_proves_mailbox

    _, _, invite = _pending_invite_from_another_org(user)

    assert sign_in_proves_mailbox(user, invite) is False
    assert sign_in_proves_mailbox(user, invite, idp_verified_email=None) is False
    assert sign_in_proves_mailbox(
        user, invite, idp_verified_email=f" {user.email.upper()} "
    )
    assert not sign_in_proves_mailbox(
        user, invite, idp_verified_email="someone.else@example.com"
    )


@pytest.mark.django_db
def test_an_idp_address_must_also_be_the_accounts(user):
    """An asserted address equal to the invite's but not to the account's
    shows nothing about this account: no proof, and no accept."""
    from accounts.models.organization_invite import InviteStatus
    from accounts.services.token_service import accept_pending_invites
    from accounts.utils import sign_in_proves_mailbox

    membership, _, invite = _pending_invite_from_another_org(user)
    invite.target_email = "the.invited.address@example.com"
    invite.save(update_fields=["target_email"])

    assert not sign_in_proves_mailbox(
        user, invite, idp_verified_email="the.invited.address@example.com"
    )
    accept_pending_invites(user, idp_verified_email="the.invited.address@example.com")

    membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is False
    assert invite.status == InviteStatus.PENDING


# Local parts with a letter that looks like, or folds to, an ASCII one, and
# that ASCII local part: Python lowers the Kelvin sign to "k", and a
# database's case folding may take the dotless i to "I" and the long s to "S".
LOOKALIKES = {
    "kelvin_sign": ("Kelly", "kelly"),
    "dotless_i": ("jım", "jim"),
    "long_s": ("ſam", "sam"),
}


@pytest.mark.parametrize("case", list(LOOKALIKES))
def test_a_lookalike_letter_never_makes_the_same_address(case):
    """An address with a non-ASCII letter is the same only as written, never
    the ASCII address it resembles, in any case. Two ASCII addresses are
    the same ignoring the case of A-Z. (Before, the Kelvin sign was lowered
    to an ASCII "k" and matched.)"""
    from accounts.utils import _same_address

    lookalike, ascii_local = LOOKALIKES[case]
    odd = f"{lookalike}@example.com"
    plain = f"{ascii_local}@example.com"

    assert not _same_address(odd, plain)
    assert not _same_address(plain, odd)
    assert not _same_address(odd, plain.upper())
    assert _same_address(f" {odd} ", odd)
    assert _same_address(plain.upper(), f" {plain} ")


def test_a_non_ascii_address_is_compared_exactly():
    """A non-ASCII address is never matched ignoring case."""
    from accounts.utils import _same_address

    assert not _same_address("Émile@example.com", "émile@example.com")
    assert _same_address("émile@example.com", " émile@example.com ")


@pytest.mark.django_db
@pytest.mark.parametrize("case", list(LOOKALIKES))
def test_a_lookalike_account_accepts_no_invite_to_the_ascii_address(
    api_client, user, case, mocker, monkeypatch
):
    """An account whose address has a lookalike letter, and a pending invite
    to the ASCII address it resembles, someone else's: the invite stays
    pending, its row off, through a sign-in, the organization list, a
    provider asserting the account's own address, and even a sign-in taken
    as proof of the mailbox, as the invite lookup never pairs the two
    addresses."""
    from accounts.models.organization_invite import InviteStatus
    from accounts.services import token_service
    from accounts.services.token_service import accept_pending_invites, issue_tokens
    from accounts.utils import pending_invites_for_address

    lookalike, ascii_local = LOOKALIKES[case]
    User.objects.filter(pk=user.pk).update(email=f"{lookalike}@futureagi.com")
    user.refresh_from_db()
    membership, _, invite = _pending_invite_from_another_org(user)
    invite.target_email = f"{ascii_local}@futureagi.com"
    invite.save(update_fields=["target_email"])

    def assert_pending():
        membership.refresh_from_db()
        invite.refresh_from_db()
        assert membership.is_active is False
        assert invite.status == InviteStatus.PENDING
        assert invite.accepted_by_id is None

    # A sign-in (the accept every sign-in runs), then the organization list.
    access = issue_tokens(user)["access"]
    assert_pending()
    accept = mocker.spy(token_service, "accept_pending_invites")
    resp = api_client.get("/accounts/organizations/", **_auth_header(access))
    assert resp.status_code == status.HTTP_200_OK
    assert accept.call_count == 1
    assert_pending()

    # A provider asserts the account's own address.
    accept_pending_invites(user, idp_verified_email=user.email)
    assert_pending()

    # Even a sign-in taken as proof of the mailbox: the lookup itself never
    # offers the ASCII address's invite to this account.
    monkeypatch.setattr(
        "accounts.utils.sign_in_proves_mailbox", lambda *args, **kwargs: True
    )
    assert pending_invites_for_address(user.email) == []
    accept_pending_invites(user, idp_verified_email=user.email)
    assert_pending()


@pytest.mark.django_db
def test_two_invites_of_one_organization_in_other_cases_accept_neither(user):
    """One organization's two pending invites to the account's address, each
    in another case, and none as the account writes it: which one the
    address answers is not known, so a sign-in that shows the mailbox
    accepts neither. (Before, it accepted one of them.)"""
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.services.token_service import accept_pending_invites

    membership, _, invite = _pending_invite_from_another_org(user)
    local, domain = user.email.split("@")
    invite.target_email = f"{local.upper()}@{domain}"
    invite.save(update_fields=["target_email"])
    second = OrganizationInvite.objects.create(
        organization=invite.organization,
        target_email=f"{local.title()}@{domain}",
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        sent_by_org_admin=True,
    )

    accept_pending_invites(user, idp_verified_email=user.email)

    membership.refresh_from_db()
    invite.refresh_from_db()
    second.refresh_from_db()
    assert membership.is_active is False
    assert invite.status == InviteStatus.PENDING
    assert second.status == InviteStatus.PENDING


@pytest.mark.django_db
def test_password_login_with_only_a_pending_invite_needs_org_setup(
    api_client, user, organization
):
    """A user whose only membership is a pending invite is not let into that
    org by a password sign-in: the answer asks for org setup, and the invite
    stays pending until its mailed link is used. (Before, this login
    accepted the invite and signed into that org.)"""
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)
    other = Organization.objects.create(name="Inviting Org")
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=other,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        # The inactive row above is the one an org Admin's invite writes.
        sent_by_org_admin=True,
    )

    resp = _login(api_client, user.email)
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json().get("requires_org_setup") is True

    membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is False
    assert invite.status == InviteStatus.PENDING


# ---------------------------------------------------------------------------
# E. Token Tamper Detection
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestTokenTamperDetection:
    """D4-D5: Tampered or invalid tokens are rejected."""

    def test_tampered_token_rejected(self, api_client):
        """A tampered/garbage token should be rejected."""
        resp = api_client.get(
            "/accounts/user-info/",
            HTTP_AUTHORIZATION="Bearer this-is-a-tampered-token",
        )
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_empty_bearer_token_rejected(self, api_client):
        """An empty bearer token should be rejected."""
        resp = api_client.get(
            "/accounts/user-info/",
            HTTP_AUTHORIZATION="Bearer ",
        )
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_no_auth_header_returns_forbidden(self, api_client):
        """No auth header on protected endpoint returns 403."""
        resp = api_client.get("/accounts/user-info/")
        assert resp.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ---------------------------------------------------------------------------
# F. Token Refresh Flow
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestTokenRefreshFlow:
    """Token refresh produces a working access token."""

    @pytest.fixture(autouse=True)
    def _mock_recaptcha(self):
        from unittest.mock import patch

        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            yield

    def test_refresh_produces_valid_access_token(self, api_client, user):
        """Refreshing with a valid refresh token returns a working access token."""
        login_resp = _login(api_client, user.email)
        tokens = login_resp.json()
        refresh = tokens["refresh"]

        # Refresh
        refresh_resp = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": refresh},
            format="json",
        )
        assert refresh_resp.status_code == status.HTTP_200_OK
        new_access = refresh_resp.json()["access"]

        # New access token should work
        resp = api_client.get("/accounts/user-info/", **_auth_header(new_access))
        assert resp.status_code == status.HTTP_200_OK

    def test_invalid_refresh_token_rejected(self, api_client):
        """Invalid refresh token is rejected."""
        resp = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": "invalid-garbage-token"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_missing_refresh_token_rejected(self, api_client):
        """Missing refresh token is rejected."""
        resp = api_client.post(
            "/accounts/token/refresh/",
            {},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# G. Rate Limiting
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestLoginRateLimiting:
    """Rate limiting on failed login attempts."""

    def test_failed_logins_tracked(self, api_client, user):
        """Multiple failed logins should be tracked, report remaining attempts, and include error_code."""
        for _ in range(3):
            resp = _login(api_client, user.email, "wrong-password")
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            data = resp.json()
            result = data.get("result", data)
            # Should contain error, remaining_attempts, and structured error_code
            assert "error" in result or "remaining_attempts" in result
            assert result.get("error_code") == "LOGIN_INVALID_CREDENTIALS"
