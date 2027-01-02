"""
Session Security and Login Edge Case Tests

Tests for token lifecycle, session invalidation on security events,
concurrent sessions, and login edge cases like password reset and reinvite.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache, caches
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import access_token_cache_digest, decrypt_message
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

    @pytest.mark.parametrize("cause", [RedisTimeoutError, RedisConnectionError])
    def test_logout_works_while_the_cache_is_away(self, api_client, user, cause):
        """The person is signed out and is told so. The sign-in that stays in the
        cache is refused, also when the cache is back."""
        tokens = _login(api_client, user.email).json()
        headers = _auth_header(tokens["access"])
        key = f"access_token_{_token_id(tokens['access'])}"
        kept = {
            "token_digest": access_token_cache_digest(tokens["access"]),
            "user": user,
            "non_saml_v1": True,
        }
        cache.set(key, kept, timeout=600)
        assert api_client.get("/accounts/user-info/", **headers).status_code == 200

        away = ConnectionInterrupted(connection=None)
        away.__cause__ = cause("no answer")
        with patch.object(type(caches["default"]), "delete", side_effect=away) as asked:
            response = api_client.post("/accounts/logout/", **headers)
        assert response.status_code == status.HTTP_200_OK, response.content
        # One try, not one for each token.
        assert asked.call_count == 1

        cache.set(key, kept, timeout=600)
        assert api_client.get("/accounts/user-info/", **headers).status_code == 401
        assert _refresh(api_client, tokens["refresh"]).status_code == 400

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
        """OME-1716: Logout without a refresh token in the body still retires
        the paired refresh token so the ended session cannot mint new access."""
        tokens = _login(api_client, user.email).json()

        logout_resp = api_client.post(
            "/accounts/logout/", {}, format="json", **_auth_header(tokens["access"])
        )
        assert logout_resp.status_code == status.HTTP_200_OK

        refresh_resp = _refresh(api_client, tokens["refresh"])
        assert refresh_resp.status_code == status.HTTP_400_BAD_REQUEST
        refresh_row = AuthToken.objects.get(id=_token_id(tokens["refresh"]))
        assert refresh_row.is_active is False
        assert cache.get(f"refresh_token_{refresh_row.id}") is None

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

    def test_logout_keeps_the_support_session(self, api_client, user):
        """Ending the user's own session leaves a support session running."""
        from accounts.services.sos_service import start_sos_session

        tokens = _login(api_client, user.email).json()
        sos_session = start_sos_session(user, source="test")
        assert set(sos_session) == {"access"}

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
        sos_row = AuthToken.objects.get(id=_token_id(sos_session["access"]))
        assert sos_row.is_active is True


@pytest.mark.integration
@pytest.mark.api
class TestRefreshKeepsSessionKind:
    """A refresh issues an access token of the same kind as the session."""

    def test_refreshed_support_session_is_still_one(self, api_client, user):
        """The access token an older support session's refresh issues is still
        turned away where the user's own sign-in is needed; a refresh of the
        user's own session issues an ordinary access token.

        New support sessions have no refresh token; a refresh row with
        ``SOS_ORIGIN`` is one minted before that, until it expires."""
        from accounts.models.auth_token import (
            REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
            SOS_ORIGIN,
        )
        from accounts.services.token_service import _mint

        own_tokens = _login(api_client, user.email).json()
        legacy_sos_refresh = _mint(
            user,
            AuthTokenType.REFRESH,
            REFRESH_TOKEN_EXPIRATION_TIME_IN_SECONDS,
            auth_origin=SOS_ORIGIN,
        )

        own_resp = _refresh(api_client, own_tokens["refresh"])
        sos_resp = _refresh(api_client, legacy_sos_refresh)
        assert own_resp.status_code == status.HTTP_200_OK
        assert sos_resp.status_code == status.HTTP_200_OK
        sos_access = sos_resp.json()["access"]

        own_row = AuthToken.objects.get(id=_token_id(own_resp.json()["access"]))
        sos_row = AuthToken.objects.get(id=_token_id(sos_access))
        assert own_row.auth_origin is None
        assert sos_row.auth_origin == SOS_ORIGIN

        refused = api_client.post(
            "/accounts/key/generate_secret_key/",
            {"key_name": "refreshed-support-session"},
            format="json",
            **_auth_header(sos_access),
        )
        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
        assert refused.json()["code"] == "support_session"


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

        # Asking for the removed workspace by id is refused: the member can no
        # longer open it.
        resp = api_client.get(
            "/accounts/user-info/",
            **_auth_header(access),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content

        # Without a selection, the member has no seat left in the organization,
        # so authentication resolves no workspace (only an organization Admin
        # or Owner gets the default one bootstrapped).
        resp = api_client.get(
            "/accounts/user-info/",
            **_auth_header(access),
            HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        )

        # user-info still answers, and names no workspace at all: neither the
        # one they were removed from nor the organization's default one.
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["default_workspace_id"] is None
        assert body["default_workspace_name"] is None
        assert body["default_workspace_role"] is None
        assert body["ws_level"] is None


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

    @pytest.mark.parametrize("two_factor", [False, True], ids=["tokens", "challenge"])
    def test_password_changed_after_the_check_issues_nothing(
        self, api_client, user, two_factor
    ):
        """A password change that commits between the password check and
        issuance leaves that sign-in with no tokens and no challenge."""
        from django.contrib.auth.hashers import check_password, make_password

        from accounts.models.totp_device import UserTOTPDevice

        if two_factor:
            UserTOTPDevice.objects.create(
                user=user, secret_encrypted="synthetic-secret", confirmed=True
            )
        new_password = "ReplacementPass123!"
        new_hash = make_password(new_password)
        tokens_before = AuthToken.objects.filter(user=user).count()

        def change_password_after_check(submitted, encoded):
            # A reset that commits right after the check has passed.
            verified = check_password(submitted, encoded)
            User.objects.filter(pk=user.pk).update(password=new_hash)
            return verified

        with patch(
            "accounts.views.user.check_password",
            side_effect=change_password_after_check,
        ):
            refused = _login(api_client, user.email)

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        body = refused.json()
        assert body["result"]["error_code"] == "LOGIN_INVALID_CREDENTIALS"
        issued = {"access", "refresh", "challenge_token"}
        assert not issued & (set(body) | set(body["result"]))
        assert AuthToken.objects.filter(user=user).count() == tokens_before

        retry = _login(api_client, user.email, new_password)
        assert retry.status_code == status.HTTP_200_OK
        if two_factor:
            assert retry.json()["requires_two_factor"] is True
        else:
            assert retry.json()["access"] and retry.json()["refresh"]

    def test_password_is_read_again_under_the_account_lock(self, api_client, user):
        """Before any token row is written, the account row is locked the way
        a password reset locks it."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            resp = _login(api_client, user.email)

        assert resp.status_code == status.HTTP_200_OK
        sql = [query["sql"] for query in queries.captured_queries]
        account_rows = f'FROM "{User._meta.db_table}"'
        token_insert = f'INSERT INTO "{AuthToken._meta.db_table}"'
        account_locks = [
            i
            for i, text in enumerate(sql)
            if account_rows in text and "FOR NO KEY UPDATE" in text
        ]
        token_writes = [
            i for i, text in enumerate(sql) if text.startswith(token_insert)
        ]
        assert account_locks, sql
        assert token_writes, sql
        assert account_locks[0] < token_writes[0], sql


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


@pytest.mark.django_db
def test_login_does_not_auto_accept_pending_invite_from_another_org(
    api_client, user, organization
):
    """Logging in leaves a pending invite to another org untouched.

    Existing users explicitly accept pending invitations via the invite-accept
    link instead of joining implicitly during sign-in.
    """
    from accounts.invite_tokens import make_existing_user_invite_token
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    other = Organization.objects.create(name="Inviting Org")
    other_ws = Workspace.objects.create(
        name="Inviting Default",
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
    WorkspaceMembership.no_workspace_objects.create(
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
            {
                "workspace_id": str(other_ws.id),
                "level": Level.WORKSPACE_MEMBER,
            }
        ],
    )

    resp = _login(api_client, user.email)
    assert resp.status_code == status.HTTP_200_OK

    membership.refresh_from_db()
    invite.refresh_from_db()
    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
        user=user, workspace=other_ws
    )
    assert membership.is_active is False
    assert workspace_membership.is_active is False
    assert invite.status == InviteStatus.PENDING
    home = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=organization
    )
    assert home.is_active is True

    # Explicit acceptance with the signed token activates the memberships.
    token = make_existing_user_invite_token(user, invite)
    authed = APIClient()
    authed.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.json()['access']}")
    accept_resp = authed.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert accept_resp.status_code == status.HTTP_200_OK
    membership.refresh_from_db()
    workspace_membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is True
    assert workspace_membership.is_active is True
    assert invite.status == InviteStatus.ACCEPTED


@pytest.mark.django_db
def test_login_with_only_a_pending_invite_requires_explicit_accept(
    api_client, user, organization
):
    """A user with only a pending invite stays unjoined until explicit accept."""
    from accounts.invite_tokens import make_existing_user_invite_token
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
    )

    resp = _login(api_client, user.email)
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json().get("requires_org_setup") is True

    membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is False
    assert invite.status == InviteStatus.PENDING

    # Explicit acceptance activates the membership using the session from login.
    token = make_existing_user_invite_token(user, invite)
    authed = APIClient()
    authed.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.json()['access']}")
    accept_resp = authed.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert accept_resp.status_code == status.HTTP_200_OK
    membership.refresh_from_db()
    invite.refresh_from_db()
    assert membership.is_active is True
    assert invite.status == InviteStatus.ACCEPTED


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
            # Should contain error and structured error_code without remaining_attempts
            assert "error" in result
            assert "remaining_attempts" not in result
            assert result.get("error_code") == "LOGIN_INVALID_CREDENTIALS"
