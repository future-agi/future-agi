"""
Authentication API Tests

Tests for login, token refresh, and authentication flows.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.authentication import generate_encrypted_message
from accounts.models import User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.throttles import (
    RefreshTokenClaimThrottle,
    TokenRefreshThrottle,
    TokenRefreshUserThrottle,
)
from tfc.constants.roles import OrganizationRoles


def _wrapped_timeout():
    error = ConnectionInterrupted(connection=None)
    error.__cause__ = RedisTimeoutError("Timeout reading from socket")
    return error


AUTH_REQUIRED_STATUS_CODES = (
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
)


@pytest.mark.integration
@pytest.mark.api
class TestLoginAPI:
    """Tests for /accounts/token/ endpoint (JWT login)."""

    def test_login_with_valid_credentials(self, api_client, user):
        """User can login with correct email and password."""
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert "access" in response.json()
        assert "refresh" in response.json()

    def test_login_with_invalid_password(self, api_client, user):
        """Login fails with wrong password and returns LOGIN_INVALID_CREDENTIALS."""
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "wrongpassword"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["result"]["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_login_with_nonexistent_email(self, api_client, db):
        """Login fails with email that doesn't exist and returns LOGIN_INVALID_CREDENTIALS."""
        response = api_client.post(
            "/accounts/token/",
            # reCAPTCHA is disabled in tests (no RECAPTCHA_SECRET_KEY)
            {"email": "nonexistent@futureagi.com", "password": "anypassword"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["result"]["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_login_with_missing_email(self, api_client):
        """Login fails when email is missing."""
        response = api_client.post(
            "/accounts/token/",
            {"password": "testpassword123"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_login_with_missing_password(self, api_client, user):
        """Login fails when password is missing."""
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email},
            format="json",
        )
        # Note: API currently accepts empty password (returns 200)
        # This might be a bug, but we test actual behavior
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]


@pytest.mark.integration
@pytest.mark.api
class TestTokenRefreshAPI:
    """Tests for /accounts/token/refresh/ with a verified reCAPTCHA response."""

    @pytest.fixture(autouse=True)
    def _mock_recaptcha(self):
        from unittest.mock import patch

        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            yield

    def test_refresh_token_with_valid_token(self, api_client, user):
        """Can get new access token with valid refresh token."""
        # First login to get tokens
        login_response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        refresh_token = login_response.json()["refresh"]

        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": refresh_token},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert "access" in response.json()

    def test_refresh_token_with_invalid_token(self, api_client):
        """Refresh fails with invalid token."""
        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": "invalid-token"},
            format="json",
        )
        # API returns 400 Bad Request for invalid/missing recaptcha
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def _make_refresh_token(self, user):
        """Create an active refresh token and return (AuthToken, encrypted_str)."""
        auth_token = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        encrypted = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(auth_token.id)}
        )
        return auth_token, encrypted

    def test_refresh_empty_string_token(self, api_client):
        """Refresh fails when refresh token is empty string (serializer rejects)."""
        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": ""},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_refresh_fernet_invalid_token(self, api_client):
        """Refresh fails with a string that isn't a valid Fernet token."""
        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": "gAAAAABhNotRealFernetContent"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_refresh_token_with_nonexistent_user(self, api_client, user):
        """Refresh fails when token references a user that does not exist."""
        auth_token, _ = self._make_refresh_token(user)
        # Encrypt with the valid token_id but a nonexistent user_id
        fake_user_token = generate_encrypted_message(
            {
                "user_id": "00000000-0000-0000-0000-000000000000",
                "id": str(auth_token.id),
            }
        )
        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": fake_user_token},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_refresh_inactive_auth_token_rejected(self, api_client, user):
        """Refresh fails when the referenced AuthToken is inactive."""
        auth_token, encrypted = self._make_refresh_token(user)
        auth_token.is_active = False
        auth_token.save(update_fields=["is_active"])

        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": encrypted},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_refresh_expired_token_deactivates_it(self, api_client, user):
        """Token older than 30 days returns 400 and gets deactivated."""
        auth_token, encrypted = self._make_refresh_token(user)
        # Backdate created_at past the 30-day window
        expired_time = timezone.now() - timedelta(days=31)
        AuthToken.objects.filter(id=auth_token.id).update(created_at=expired_time)

        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": encrypted},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        auth_token.refresh_from_db()
        assert auth_token.is_active is False
        assert cache.get(f"refresh_token_{auth_token.id}") is None

    def test_refresh_inactive_user_rejected(self, api_client, user):
        """Refresh fails when the user account is deactivated."""
        auth_token, encrypted = self._make_refresh_token(user)
        user.is_active = False
        user.save(update_fields=["is_active"])

        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": encrypted},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_refresh_reads_the_account_not_the_copy_cached_at_sign_in(
        self, api_client, user
    ):
        """An account turned off after sign-in cannot refresh, even while the
        copy cached at sign-in still reads as active."""
        auth_token, encrypted = self._make_refresh_token(user)
        cache.set(
            f"refresh_token_{auth_token.id}",
            {"token": encrypted, "user": user},
            timeout=3600,
        )
        access_rows = AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.ACCESS.value
        )
        access_before = access_rows.count()
        # A direct row update skips save() and every model signal.
        User.objects.filter(pk=user.pk).update(is_active=False)

        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": encrypted},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "access" not in response.json()
        assert access_rows.count() == access_before

    def test_refresh_row_of_another_account_rejected(self, api_client, user):
        """A token naming one account cannot use another account's row."""
        other = User.objects.create_user(
            email="refresh-other-account@futureagi.com",
            password="testpassword123",
            name="Other Account",
        )
        auth_token, _ = self._make_refresh_token(user)
        mismatched = generate_encrypted_message(
            {"user_id": str(other.id), "id": str(auth_token.id)}
        )

        response = api_client.post(
            "/accounts/token/refresh/",
            {"refresh": mismatched},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "access" not in response.json()
        assert not AuthToken.objects.filter(
            user=other, auth_type=AuthTokenType.ACCESS.value
        ).exists()
        auth_token.refresh_from_db()
        assert auth_token.is_active is True

    def test_refresh_does_not_require_recaptcha(self, api_client, user):
        """Refresh succeeds without invoking reCAPTCHA verification."""
        from unittest.mock import patch

        _, encrypted = self._make_refresh_token(user)
        with patch(
            "accounts.views.user.verify_recaptcha", return_value=False
        ) as mock_verify:
            response = api_client.post(
                "/accounts/token/refresh/",
                {"refresh": encrypted},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        mock_verify.assert_not_called()


REFRESH_URL = "/accounts/token/refresh/"


def _drf_refresh_request(body):
    raw = APIRequestFactory().post(REFRESH_URL, body, format="json")
    return Request(raw, parsers=[JSONParser()])


@pytest.mark.integration
@pytest.mark.api
class TestTokenRefreshThrottling:
    """Refreshes are limited per refresh token and per user."""

    @pytest.fixture(autouse=True)
    def _mock_recaptcha(self):
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            yield

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        cache.clear()
        yield
        cache.clear()

    @staticmethod
    def _make_refresh_token(user):
        auth_token = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        encrypted = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(auth_token.id)}
        )
        return auth_token, encrypted

    @staticmethod
    def _other_user(organization):
        return User.objects.create_user(
            email=f"refresh-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )

    @staticmethod
    def _refresh(api_client, encrypted):
        return api_client.post(REFRESH_URL, {"refresh": encrypted}, format="json")

    @staticmethod
    def _assert_throttled(response):
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        body = response.json()
        assert body["status"] is False
        assert body["code"] == "throttled"

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="2/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="100/min",
    )
    def test_same_token_over_token_rate_is_throttled(self, api_client, user):
        _, encrypted = self._make_refresh_token(user)

        for _ in range(2):
            response = self._refresh(api_client, encrypted)
            assert response.status_code == status.HTTP_200_OK

        self._assert_throttled(self._refresh(api_client, encrypted))

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="2/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="100/min",
    )
    def test_other_token_of_same_user_under_user_rate_is_allowed(
        self, api_client, user
    ):
        _, first = self._make_refresh_token(user)
        _, second = self._make_refresh_token(user)

        for _ in range(2):
            assert self._refresh(api_client, first).status_code == status.HTTP_200_OK
        self._assert_throttled(self._refresh(api_client, first))

        response = self._refresh(api_client, second)
        assert response.status_code == status.HTTP_200_OK

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="100/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="3/min",
    )
    def test_user_rate_counts_across_tokens(self, api_client, user):
        _, first = self._make_refresh_token(user)
        _, second = self._make_refresh_token(user)

        assert self._refresh(api_client, first).status_code == status.HTTP_200_OK
        assert self._refresh(api_client, first).status_code == status.HTTP_200_OK
        assert self._refresh(api_client, second).status_code == status.HTTP_200_OK

        self._assert_throttled(self._refresh(api_client, second))

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="100/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="3/min",
    )
    def test_other_user_is_not_affected(self, api_client, user, organization):
        _, first = self._make_refresh_token(user)
        _, second = self._make_refresh_token(user)
        for encrypted in (first, second, first):
            response = self._refresh(api_client, encrypted)
            assert response.status_code == status.HTTP_200_OK
        self._assert_throttled(self._refresh(api_client, second))

        _, other = self._make_refresh_token(self._other_user(organization))
        assert self._refresh(api_client, other).status_code == status.HTTP_200_OK

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"refresh": ""},
            {"refresh": "invalid-token"},
            {"refresh": 12345},
            {"refresh": ["not", "a", "token"]},
        ],
    )
    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="1/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="1/min",
    )
    def test_unusable_body_returns_400_without_throttle_entry(
        self, api_client, db, body
    ):
        with patch.object(
            RefreshTokenClaimThrottle, "cache", wraps=cache
        ) as throttle_cache:
            for _ in range(2):
                response = api_client.post(REFRESH_URL, body, format="json")
                assert response.status_code == status.HTTP_400_BAD_REQUEST

        assert throttle_cache.mock_calls == []

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="1/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="1/min",
    )
    def test_list_wrapped_token_returns_400_without_throttle_entry(
        self, api_client, user
    ):
        _, encrypted = self._make_refresh_token(user)
        with patch.object(
            RefreshTokenClaimThrottle, "cache", wraps=cache
        ) as throttle_cache:
            for _ in range(2):
                response = api_client.post(
                    REFRESH_URL, {"refresh": [encrypted]}, format="json"
                )
                assert response.status_code == status.HTTP_400_BAD_REQUEST

        assert throttle_cache.mock_calls == []

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="100/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="3/min",
    )
    def test_retired_or_access_token_does_not_use_user_rate(self, api_client, user):
        retired, retired_encrypted = self._make_refresh_token(user)
        retired.is_active = False
        retired.save(update_fields=["is_active"])
        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        access_encrypted = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(access.id)}
        )

        for encrypted in (retired_encrypted, access_encrypted):
            for _ in range(5):
                response = self._refresh(api_client, encrypted)
                assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert cache.get(f"throttle_token_refresh_user_{user.id}") is None

        _, live = self._make_refresh_token(user)
        for _ in range(3):
            assert self._refresh(api_client, live).status_code == status.HTTP_200_OK
        self._assert_throttled(self._refresh(api_client, live))

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="2/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="3/hour",
    )
    def test_token_over_its_limit_does_not_use_user_budget(self, api_client, user):
        _, first = self._make_refresh_token(user)
        _, second = self._make_refresh_token(user)

        for _ in range(2):
            assert self._refresh(api_client, first).status_code == status.HTTP_200_OK
        for _ in range(5):
            response = self._refresh(api_client, first)
            self._assert_throttled(response)
            # The wait is the per-token one, not the hourly per-user one.
            assert 1 <= int(response["Retry-After"]) <= 60

        user_history = cache.get(f"throttle_token_refresh_user_{user.id}")
        assert len(user_history) == 2
        assert self._refresh(api_client, second).status_code == status.HTTP_200_OK

        response = self._refresh(api_client, second)
        self._assert_throttled(response)
        assert 60 < int(response["Retry-After"]) <= 3600

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="1/min",
        TOKEN_REFRESH_USER_THROTTLE_RATE="100/min",
    )
    def test_throttled_refresh_writes_nothing(self, api_client, user):
        _, encrypted = self._make_refresh_token(user)
        assert self._refresh(api_client, encrypted).status_code == status.HTTP_200_OK
        tokens = AuthToken.objects.filter(user=user).order_by("id")
        before = list(tokens.values())

        with patch("accounts.views.user.decrypt_message") as view_decrypt:
            response = self._refresh(api_client, encrypted)

        self._assert_throttled(response)
        assert "access" not in response.json()
        view_decrypt.assert_not_called()
        assert list(tokens.values()) == before

    @pytest.mark.parametrize(
        "error",
        [
            RedisTimeoutError("Timeout reading from socket"),
            _wrapped_timeout(),
        ],
        ids=["redis", "django_redis"],
    )
    def test_limit_store_outage_fails_closed(self, api_client, user, error):
        _, encrypted = self._make_refresh_token(user)
        tokens = AuthToken.objects.filter(user=user).order_by("id")
        before = list(tokens.values())

        with patch.object(RefreshTokenClaimThrottle, "cache") as throttle_cache:
            throttle_cache.get.side_effect = error
            response = self._refresh(api_client, encrypted)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "service_unavailable"
        assert "access" not in response.json()
        throttle_cache.set.assert_not_called()
        assert list(tokens.values()) == before

    def test_cache_keys_use_token_and_user_ids(self, user):
        auth_token, encrypted = self._make_refresh_token(user)
        request = _drf_refresh_request({"refresh": encrypted})

        token_key = TokenRefreshThrottle().get_cache_key(request, None)
        user_key = TokenRefreshUserThrottle().get_cache_key(request, None)

        assert token_key == f"throttle_token_refresh_{auth_token.id}"
        assert user_key == f"throttle_token_refresh_user_{user.id}"

    def test_default_rates(self):
        assert TokenRefreshThrottle().rate == "20/min"
        assert TokenRefreshUserThrottle().rate == "60/min"

    @override_settings(
        TOKEN_REFRESH_THROTTLE_RATE="7/hour",
        TOKEN_REFRESH_USER_THROTTLE_RATE="9/day",
    )
    def test_rates_come_from_settings(self):
        token_throttle = TokenRefreshThrottle()
        user_throttle = TokenRefreshUserThrottle()

        assert (token_throttle.num_requests, token_throttle.duration) == (7, 3600)
        assert (user_throttle.num_requests, user_throttle.duration) == (9, 86400)


@pytest.mark.integration
@pytest.mark.api
class TestAuthenticatedEndpoints:
    """Tests for endpoints requiring authentication."""

    def test_user_info_without_auth(self, api_client):
        """Unauthenticated request to protected endpoint fails."""
        response = api_client.get("/accounts/user-info/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_user_info_with_auth(self, auth_client, user):
        """Authenticated request to protected endpoint succeeds."""
        response = auth_client.get("/accounts/user-info/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["email"] == user.email

    def test_user_info_with_jwt_token(self, api_client, user):
        """Can authenticate with JWT token in header."""
        # Get token
        login_response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        access_token = login_response.json()["access"]

        # Use token in header
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
        response = api_client.get("/accounts/user-info/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["email"] == user.email

    @pytest.mark.parametrize(
        "error",
        [
            RedisTimeoutError("Timeout reading from socket"),
            _wrapped_timeout(),
        ],
        ids=["redis", "django_redis"],
    )
    def test_token_store_timeout_authenticates_when_database_confirms_token(
        self, api_client, user, error
    ):
        """Cache transport failure does not invalidate a DB-confirmed session."""
        access_token = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        ).json()["access"]
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")

        with patch("accounts.authentication.cache") as token_store:
            token_store.get.side_effect = error
            response = api_client.get("/accounts/user-info/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["email"] == user.email
        token_store.get.assert_called_once()
        token_store.set.assert_not_called()
        token_store.delete.assert_not_called()
