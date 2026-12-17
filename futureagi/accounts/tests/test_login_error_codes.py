"""
Login Structured Error Codes — Tests

Verifies that every login failure path returns a machine-readable
`error_code` field so the frontend can switch on codes instead of
matching raw strings.

Covers:
  - All 7 bad_request() paths in CustomTokenObtainPairView
  - All 4 HttpResponseForbidden → JSON-403 paths in AuthMonitoringMiddleware
  - Response shape (status/result envelope)
  - Backward-compat: existing `error` strings are unchanged
  - No error_code leaking into successful responses
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Semaphore
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import InterfaceError, OperationalError
from django.http import HttpResponse
from django.test import RequestFactory
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status

from accounts.services.auth_security_rate import (
    account_attempt_keys,
    login_attempt_keys,
)
from tfc.utils.error_codes import LOGIN_ERROR_CODES


def _keys(email):
    return login_attempt_keys(email, "127.0.0.1")


# Peers outside the listed proxy range are keyed on their own address.
PROXIES = "198.51.100.0/24"


def _attempt(api_client, email, password, peer):
    """One sign-in from ``peer``, answered by the view itself: the OSS edition
    skips admission, which can refuse a repeat from one peer before the view."""
    with patch("accounts.authentication.is_oss", return_value=True):
        return api_client.post(
            "/accounts/token/",
            {"email": email, "password": password},
            format="json",
            REMOTE_ADDR=peer,
        )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def inactive_user(organization, db):
    from accounts.models import User
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create_user(
        email="inactive_ec@futureagi.com",
        password="testpassword123",
        name="Inactive EC User",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )


def _login(api_client, email, password="testpassword123"):
    return api_client.post(
        "/accounts/token/",
        {"email": email, "password": password},
        format="json",
    )


def _result(response):
    """Extract the `result` dict from a response, handling both shapes."""
    data = response.json()
    return data.get("result", data)


# ---------------------------------------------------------------------------
# 1. View — LOGIN_INVALID_CREDENTIALS
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestInvalidCredentialsErrorCode:
    """Wrong password and non-existent email both return LOGIN_INVALID_CREDENTIALS."""

    def test_wrong_password_error_code(self, api_client, user):
        resp = _login(api_client, user.email, "absolutelywrong")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_wrong_password_preserves_legacy_error_string(self, api_client, user):
        """Backward compat: `error` field still says 'Invalid credentials'."""
        resp = _login(api_client, user.email, "absolutelywrong")
        result = _result(resp)
        assert result["error"] == "Invalid credentials"

    def test_wrong_password_omits_remaining_attempts(self, api_client, user):
        """Invalid credentials response must not expose remaining_attempts."""
        resp = _login(api_client, user.email, "absolutelywrong")
        result = _result(resp)
        assert "remaining_attempts" not in result

    def test_nonexistent_email_error_code(self, api_client, db):
        resp = _login(api_client, "nobody@futureagi.com", "anypass")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_nonexistent_email_preserves_legacy_error_string(self, api_client, db):
        resp = _login(api_client, "nobody@futureagi.com", "anypass")
        result = _result(resp)
        assert result["error"] == "Invalid credentials"


# ---------------------------------------------------------------------------
# 2. View — LOGIN_ACCOUNT_DEACTIVATED
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestAccountDeactivatedErrorCode:
    """Deactivated user sees LOGIN_ACCOUNT_DEACTIVATED."""

    def test_deactivated_user_error_code(self, api_client, inactive_user):
        resp = _login(api_client, inactive_user.email)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_ACCOUNT_DEACTIVATED"

    def test_deactivated_user_preserves_legacy_error_string(
        self, api_client, inactive_user
    ):
        resp = _login(api_client, inactive_user.email)
        result = _result(resp)
        assert result["error"] == "Account deactivated"

    def test_deactivated_user_includes_message(self, api_client, inactive_user):
        resp = _login(api_client, inactive_user.email)
        result = _result(resp)
        assert "deactivated" in result.get("message", "").lower()

    def test_deactivated_user_no_remaining_attempts(self, api_client, inactive_user):
        """Deactivated response must NOT expose remaining_attempts."""
        resp = _login(api_client, inactive_user.email)
        result = _result(resp)
        assert "remaining_attempts" not in result

    def test_deactivated_user_after_active_login(self, api_client, user):
        """User deactivated post-creation sees error_code correctly."""
        user.is_active = False
        user.save(update_fields=["is_active"])
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_ACCOUNT_DEACTIVATED"


# ---------------------------------------------------------------------------
# 3. View — LOGIN_RECAPTCHA_FAILED
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestRecaptchaFailedErrorCode:
    """Failed reCAPTCHA returns LOGIN_RECAPTCHA_FAILED."""

    def test_recaptcha_failed_error_code(self, api_client, user):
        with patch("accounts.views.user.verify_recaptcha", return_value=False):
            # Use a non-localhost, non-special-email address to trigger recaptcha
            from accounts.models import User
            from tfc.constants.roles import OrganizationRoles

            external_user = User.objects.create_user(
                email="external@example.com",
                password="testpassword123",
                name="External User",
                organization=user.organization,
                organization_role=OrganizationRoles.MEMBER,
                is_active=True,
            )
            resp = api_client.post(
                "/accounts/token/",
                {
                    "email": external_user.email,
                    "password": "testpassword123",
                    "recaptcha_response": "bad-token",
                },
                format="json",
                SERVER_NAME="example.com",
            )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_RECAPTCHA_FAILED"

    def test_recaptcha_failed_preserves_legacy_error_string(self, api_client, user):
        with patch("accounts.views.user.verify_recaptcha", return_value=False):
            from accounts.models import User
            from tfc.constants.roles import OrganizationRoles

            external_user = User.objects.create_user(
                email="external2@example.com",
                password="testpassword123",
                name="External User 2",
                organization=user.organization,
                organization_role=OrganizationRoles.MEMBER,
                is_active=True,
            )
            resp = api_client.post(
                "/accounts/token/",
                {
                    "email": external_user.email,
                    "password": "testpassword123",
                    "recaptcha_response": "bad-token",
                },
                format="json",
                SERVER_NAME="example.com",
            )
        result = _result(resp)
        assert result["error"] == "reCAPTCHA verification failed"


# ---------------------------------------------------------------------------
# 4. View — LOGIN_ACCOUNT_BLOCKED
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestAccountBlockedErrorCode:
    """Account blocked after too many failures returns LOGIN_ACCOUNT_BLOCKED."""

    def _seed_block(self, email: str) -> None:
        """Pre-seed the block cache entry exactly as the view writes it."""
        _, block_key = _keys(email)
        cache.set(
            block_key,
            {"blocked": True, "expiry": time.time() + 3600},
            3600,
        )

    def test_account_blocked_error_code(self, api_client, user):
        """Seed the cache as if the account is already blocked, then login."""
        self._seed_block(user.email)
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

    def test_login_failure_only_counts_for_its_peer(self, api_client, user, settings):
        settings.MAX_LOGIN_ATTEMPTS = 1

        def attempt(peer, password):
            return _attempt(api_client, user.email, password, peer)

        a, b = "192.0.2.10", "192.0.2.11"
        denied = attempt(a, "wrong-password")
        assert _result(denied)["error_code"] == "LOGIN_TOO_MANY_ATTEMPTS"
        assert attempt(b, "testpassword123").status_code == 200
        assert _result(attempt(a, "testpassword123"))["error_code"] == (
            "LOGIN_ACCOUNT_BLOCKED"
        )

    @pytest.mark.parametrize("known", [True, False], ids=["account", "no-account"])
    def test_many_peers_share_one_account_budget(
        self, api_client, user, settings, known
    ):
        settings.MAX_LOGIN_ATTEMPTS = 2
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 3
        email = user.email if known else "nobody@futureagi.com"
        codes = [
            _result(_attempt(api_client, email, "wrong-password", peer))["error_code"]
            for peer in ("192.0.2.20", "192.0.2.21", "192.0.2.22")
        ]
        # Each peer failed once, below its own limit; the third filled the
        # account budget.
        assert codes == ["LOGIN_INVALID_CREDENTIALS"] * 2 + ["LOGIN_TOO_MANY_ATTEMPTS"]
        fresh = _attempt(api_client, email, "testpassword123", "192.0.2.30")
        assert _result(fresh)["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

    def test_parallel_guesses_check_at_most_the_account_limit(self, user, settings):
        """Eight wrong passwords for one account from eight peers at once: three
        are checked, the account's limit, and the others are answered as
        blocked. A correct password sent while those three checks run is
        answered as blocked too, with no check and no tokens."""
        from django.contrib.auth.hashers import check_password

        from accounts.views.user import CustomTokenObtainPairView

        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 3
        guesses, wrong = 8, "wrong-password"
        view = CustomTokenObtainPairView.as_view()
        checked = []
        start, gate, arrived = Barrier(guesses), Event(), Semaphore(0)

        def counted_check(password, encoded):
            checked.append(password)
            if password == wrong:
                # An admitted guess waits in its check until every guess is in.
                arrived.release()
                gate.wait(timeout=10)
            return check_password(password, encoded)

        def sign_in(password, peer):
            request = RequestFactory().post(
                "/accounts/token/",
                data={"email": user.email, "password": password},
                content_type="application/json",
                REMOTE_ADDR=peer,
            )
            data = view(request).data
            return data.get("result", data)

        def guess(n):
            start.wait(timeout=10)
            code = sign_in(wrong, f"192.0.2.{100 + n}")["error_code"]
            if code == "LOGIN_ACCOUNT_BLOCKED":
                # Answered with no password check.
                arrived.release()
            return code

        with (
            patch("accounts.views.user.check_password", side_effect=counted_check),
            # Worker threads have database connections of their own, which do
            # not see this test's account: the lookup hands it to the view.
            patch("accounts.views.user.User.objects.select_related") as lookup,
            ThreadPoolExecutor(max_workers=guesses) as pool,
        ):
            lookup.return_value.get.return_value = user
            futures = [pool.submit(guess, n) for n in range(guesses)]
            try:
                # Each guess is in its password check or already answered.
                assert all(arrived.acquire(timeout=10) for _ in range(guesses))
                correct = sign_in("testpassword123", "192.0.2.200")
            finally:
                gate.set()
            codes = sorted(future.result(timeout=10) for future in futures)

        assert "access" not in correct
        assert correct["error_code"] == "LOGIN_ACCOUNT_BLOCKED"
        assert checked == [wrong] * 3
        assert codes == (
            ["LOGIN_ACCOUNT_BLOCKED"] * 5
            + ["LOGIN_INVALID_CREDENTIALS"] * 2
            + ["LOGIN_TOO_MANY_ATTEMPTS"]
        )
        # The refused attempts were given back: the count is the three checks.
        assert cache.get(account_attempt_keys(user.email)[0]) == 3

    def test_a_verified_password_clears_the_account_count(
        self, api_client, user, settings
    ):
        """Two failures, a sign-in, then two more failures: had the sign-in
        kept the account count, the third failure would fill its budget."""
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 3

        def fail(peer):
            failed = _attempt(api_client, user.email, "wrong-password", peer)
            return _result(failed)["error_code"]

        before = [fail(peer) for peer in ("192.0.2.50", "192.0.2.51")]
        signed_in = _attempt(api_client, user.email, "testpassword123", "192.0.2.52")
        after = [fail(peer) for peer in ("192.0.2.53", "192.0.2.54")]

        assert signed_in.status_code == status.HTTP_200_OK
        assert before + after == ["LOGIN_INVALID_CREDENTIALS"] * 4

    def test_an_account_at_its_cap_can_still_reset_its_password(
        self, api_client, user, settings
    ):
        """The account cap refuses sign-ins only: a reset starts and completes,
        and the completed reset lets the owner sign in with the new password."""
        from django.contrib.auth.hashers import check_password
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 1
        failed = _attempt(api_client, user.email, "wrong-password", "192.0.2.60")
        assert _result(failed)["error_code"] == "LOGIN_TOO_MANY_ATTEMPTS"
        capped = _attempt(api_client, user.email, "testpassword123", "192.0.2.61")
        assert _result(capped)["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.views.signup.track_mixpanel_event"),
            patch("accounts.services.password_reset.email_helper") as mail,
        ):
            started = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
        assert started.status_code == status.HTTP_200_OK, started.content
        token = mail.call_args[0][2]["token"]
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        new_password = "Fresh-Synthetic-Pass-4821!"
        completed = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": new_password, "repeat_password": new_password},
            format="json",
        )
        assert completed.status_code == status.HTTP_200_OK, completed.content
        user.refresh_from_db()
        assert check_password(new_password, user.password)
        signed_in = _attempt(api_client, user.email, new_password, "192.0.2.62")
        assert signed_in.status_code == status.HTTP_200_OK, signed_in.content

    def test_a_peer_at_its_limit_signs_in_from_itself_after_its_reset(
        self, api_client, user, settings
    ):
        """A peer that reached its own limit for the account completes the
        reset, then signs in from that same peer with the new password."""
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        settings.MAX_LOGIN_ATTEMPTS = 1
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 3
        peer = "192.0.2.70"
        failed = _attempt(api_client, user.email, "wrong-password", peer)
        assert _result(failed)["error_code"] == "LOGIN_TOO_MANY_ATTEMPTS"
        blocked = _attempt(api_client, user.email, "testpassword123", peer)
        assert _result(blocked)["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.views.signup.track_mixpanel_event"),
            patch("accounts.services.password_reset.email_helper") as mail,
        ):
            started = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
        assert started.status_code == status.HTTP_200_OK, started.content
        token = mail.call_args[0][2]["token"]
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        new_password = "Fresh-Synthetic-Pass-4821!"
        # The reset completes from the peer that reached its limit.
        completed = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{token}/",
            {"new_password": new_password, "repeat_password": new_password},
            format="json",
            REMOTE_ADDR=peer,
        )
        assert completed.status_code == status.HTTP_200_OK, completed.content
        signed_in = _attempt(api_client, user.email, new_password, peer)
        assert signed_in.status_code == status.HTTP_200_OK, signed_in.content

    def test_emails_apart_only_by_sharp_s_keep_their_own_account_counts(
        self, api_client, user, settings
    ):
        """Two accounts whose emails differ only by ß and ss: a verified
        password on one leaves the other's account count and block in place."""
        from accounts.models import User
        from tfc.constants.roles import OrganizationRoles

        settings.MAX_LOGIN_ATTEMPTS = 2
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 2
        sharp, plain = "owner@straße.example", "owner@strasse.example"
        # Sign-up now refuses a domain that IDNA folds to ASCII (ß -> ss), so
        # the ß account is one stored before that check, written as such.
        sharp_user = User(
            email=sharp,
            name="Sharp S User",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        sharp_user.set_password("testpassword123")
        sharp_user.save()
        user.email = plain
        user.save(update_fields=["email"])
        peer = "192.0.2.80"
        assert login_attempt_keys(sharp, peer) != login_attempt_keys(plain, peer)

        def fail(email, address):
            failed = _attempt(api_client, email, "wrong-password", address)
            return _result(failed)["error_code"]

        def sign_in(email, address):
            return _attempt(api_client, email, "testpassword123", address)

        assert fail(sharp, peer) == "LOGIN_INVALID_CREDENTIALS"
        assert sign_in(plain, "192.0.2.81").status_code == status.HTTP_200_OK
        # The ß account's one failure still counts: this one fills its budget.
        assert fail(sharp, "192.0.2.82") == "LOGIN_TOO_MANY_ATTEMPTS"
        assert sign_in(plain, "192.0.2.83").status_code == status.HTTP_200_OK
        blocked = sign_in(sharp, "192.0.2.84")
        assert _result(blocked)["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

    def test_account_blocked_includes_block_time_remaining(self, api_client, user):
        self._seed_block(user.email)
        resp = _login(api_client, user.email)
        result = _result(resp)
        assert "block_time_remaining" in result
        assert isinstance(result["block_time_remaining"], int)
        assert result["block_time_remaining"] > 0

    def test_account_blocked_includes_blocked_flag(self, api_client, user):
        self._seed_block(user.email)
        resp = _login(api_client, user.email)
        result = _result(resp)
        assert result.get("blocked") is True

    def test_account_blocked_preserves_legacy_error_string(self, api_client, user):
        self._seed_block(user.email)
        resp = _login(api_client, user.email)
        result = _result(resp)
        assert "blocked" in result["error"].lower()


@pytest.mark.integration
@pytest.mark.api
class TestResetClearsAdmissionSignInPair:
    """Once a reset commits, the admission sign-in pair of its email from the
    peer that completed it is cleared, and no other admission key."""

    PEER = "192.0.2.90"
    OTHER_PEER = "192.0.2.91"
    NEW_PASSWORD = "Fresh-Synthetic-Pass-4821!"

    @pytest.fixture(autouse=True)
    def _admission(self, settings):
        """Admission in front of the views, as a hosted edition runs it (the
        test settings leave it out), with a sign-in pair of one request."""
        settings.MIDDLEWARE = [
            *settings.MIDDLEWARE,
            "accounts.authentication.AuthMonitoringMiddleware",
        ]
        settings.AUTH_TRUSTED_PROXY_CIDRS = PROXIES
        settings.AUTH_SECURITY_RATE_LIMIT_ENABLED = True
        settings.AUTH_SECURITY_IP_LIMIT = 10
        settings.AUTH_SECURITY_PAIR_LIMIT = 1
        with patch("accounts.authentication.is_oss", return_value=False):
            yield

    @staticmethod
    def _sign_in(api_client, email, password, peer):
        return api_client.post(
            "/accounts/token/",
            {"email": email, "password": password},
            format="json",
            REMOTE_ADDR=peer,
        )

    @staticmethod
    def _assert_refused(response):
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert _result(response)["error_code"] == "AUTH_RATE_LIMITED"

    def _fill_pair(self, api_client, email, peer):
        """A failed sign-in fills the peer's pair: the next one is refused."""
        failed = self._sign_in(api_client, email, "wrong-password", peer)
        assert failed.status_code == status.HTTP_400_BAD_REQUEST, failed.content
        self._assert_refused(self._sign_in(api_client, email, "wrong-password", peer))

    @staticmethod
    def _reset_link(api_client, user):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.views.signup.track_mixpanel_event"),
            patch("accounts.services.password_reset.email_helper") as mail,
        ):
            started = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
        assert started.status_code == status.HTTP_200_OK, started.content
        token = mail.call_args[0][2]["token"]
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        return f"/accounts/password-reset-confirm/{uidb64}/{token}/"

    @staticmethod
    def _confirm(api_client, link, password, peer):
        return api_client.post(
            link,
            {"new_password": password, "repeat_password": password},
            format="json",
            REMOTE_ADDR=peer,
        )

    def test_a_peer_at_its_pair_limit_signs_in_after_its_reset(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        self._fill_pair(api_client, user.email, self.PEER)
        link = self._reset_link(api_client, user)
        with django_capture_on_commit_callbacks(execute=True):
            completed = self._confirm(api_client, link, self.NEW_PASSWORD, self.PEER)
            assert completed.status_code == status.HTTP_200_OK, completed.content
            # Until the reset commits, the pair keeps its count.
            self._assert_refused(
                self._sign_in(api_client, user.email, self.NEW_PASSWORD, self.PEER)
            )
        signed_in = self._sign_in(api_client, user.email, self.NEW_PASSWORD, self.PEER)
        assert signed_in.status_code == status.HTTP_200_OK, signed_in.content

    def test_a_reset_leaves_another_peers_pair_for_the_email(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        self._fill_pair(api_client, user.email, self.PEER)
        self._fill_pair(api_client, user.email, self.OTHER_PEER)
        link = self._reset_link(api_client, user)
        with django_capture_on_commit_callbacks(execute=True):
            completed = self._confirm(api_client, link, self.NEW_PASSWORD, self.PEER)
        assert completed.status_code == status.HTTP_200_OK, completed.content
        self._assert_refused(
            self._sign_in(api_client, user.email, self.NEW_PASSWORD, self.OTHER_PEER)
        )
        signed_in = self._sign_in(api_client, user.email, self.NEW_PASSWORD, self.PEER)
        assert signed_in.status_code == status.HTTP_200_OK, signed_in.content

    def test_a_reused_reset_link_clears_no_pair(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        self._fill_pair(api_client, user.email, self.PEER)
        link = self._reset_link(api_client, user)
        with django_capture_on_commit_callbacks(execute=True):
            completed = self._confirm(api_client, link, self.NEW_PASSWORD, self.PEER)
        assert completed.status_code == status.HTTP_200_OK, completed.content
        # The pair fills again; the second use of the link leaves it full.
        self._fill_pair(api_client, user.email, self.PEER)
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            reused = self._confirm(
                api_client, link, "Other-Synthetic-Pass-7395!", self.PEER
            )
        assert reused.status_code == status.HTTP_403_FORBIDDEN, reused.content
        assert callbacks == []
        self._assert_refused(
            self._sign_in(api_client, user.email, self.NEW_PASSWORD, self.PEER)
        )


# ---------------------------------------------------------------------------
# 5. View — LOGIN_TOO_MANY_ATTEMPTS (transition moment)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestTooManyAttemptsErrorCode:
    """Only a credential failure consumes the last attempt for this peer."""

    def _seed_attempts(self, email: str, count: int) -> None:
        cache.set(_keys(email)[0], count, 3600)

    def test_too_many_attempts_error_code(self, api_client, user):
        """The last failed password returns LOGIN_TOO_MANY_ATTEMPTS."""
        from django.conf import settings

        max_attempts = getattr(settings, "MAX_LOGIN_ATTEMPTS", 10)
        self._seed_attempts(user.email, max_attempts - 1)
        resp = _login(api_client, user.email, "wrong-password")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_TOO_MANY_ATTEMPTS"

    def test_too_many_attempts_includes_blocked_flag(self, api_client, user):
        from django.conf import settings

        max_attempts = getattr(settings, "MAX_LOGIN_ATTEMPTS", 10)
        self._seed_attempts(user.email, max_attempts - 1)
        resp = _login(api_client, user.email, "wrong-password")

        result = _result(resp)
        assert result.get("blocked") is True

    def test_too_many_attempts_includes_block_time(self, api_client, user):
        from django.conf import settings

        max_attempts = getattr(settings, "MAX_LOGIN_ATTEMPTS", 10)
        self._seed_attempts(user.email, max_attempts - 1)
        resp = _login(api_client, user.email, "wrong-password")

        result = _result(resp)
        assert "block_time" in result


# ---------------------------------------------------------------------------
# 6. View — LOGIN_UNEXPECTED_ERROR
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestUnexpectedErrorCode:
    """Unhandled exception returns LOGIN_UNEXPECTED_ERROR."""

    def test_unexpected_error_code(self, api_client, user):
        with patch(
            "accounts.views.user.check_password",
            side_effect=RuntimeError("unexpected boom"),
        ):
            resp = _login(api_client, user.email)

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        result = _result(resp)
        assert result["error_code"] == "LOGIN_UNEXPECTED_ERROR"

    def test_unexpected_error_preserves_legacy_error_string(self, api_client, user):
        with patch(
            "accounts.views.user.check_password",
            side_effect=RuntimeError("boom"),
        ):
            resp = _login(api_client, user.email)
        result = _result(resp)
        assert result["error"] == "Login failed"

    def test_unexpected_error_does_not_count(self, api_client, user):
        with patch(
            "accounts.views.user.check_password",
            side_effect=RuntimeError("boom"),
        ):
            resp = _login(api_client, user.email)
        result = _result(resp)
        assert "remaining_attempts" not in result
        assert cache.get(_keys(user.email)[0]) is None

    def test_unexpected_error_gives_back_the_account_attempt(
        self,
        api_client,
        user,
        settings,
    ):
        """With an account limit of one, the sign-in after an unexpected error
        still has its attempt."""
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 1
        with patch(
            "accounts.views.user.check_password",
            side_effect=RuntimeError("boom"),
        ):
            resp = _login(api_client, user.email)
        assert _result(resp)["error_code"] == "LOGIN_UNEXPECTED_ERROR"
        # Reserved before the check, then given back.
        assert cache.get(account_attempt_keys(user.email)[0]) == 0
        assert _login(api_client, user.email).status_code == status.HTTP_200_OK


# ---------------------------------------------------------------------------
# 6b. View — LOGIN_SERVICE_UNAVAILABLE (infrastructure, not credentials)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestInfrastructureErrorCode:
    """Postgres/Redis failures return 503 and never count towards the lockout.

    They used to take the generic except branch, which returned
    LOGIN_UNEXPECTED_ERROR with remaining_attempts and incremented
    login_attempts_<email>, so a slow database locked valid users out.
    """

    def _assert_service_unavailable(self, resp):
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        result = _result(resp)
        assert result["error_code"] == "LOGIN_SERVICE_UNAVAILABLE"
        assert "remaining_attempts" not in result
        assert result["message"] == LOGIN_ERROR_CODES["LOGIN_SERVICE_UNAVAILABLE"][0]

    @pytest.mark.parametrize(
        "error",
        [
            OperationalError("connection to server failed"),
            InterfaceError("connection already closed"),
        ],
        ids=["operational", "interface"],
    )
    def test_database_error_is_503_and_not_counted(self, api_client, user, error):
        with patch(
            "accounts.views.user.User.objects.select_related", side_effect=error
        ):
            resp = _login(api_client, user.email)

        self._assert_service_unavailable(resp)
        assert cache.get(_keys(user.email)[0]) is None

    def test_database_error_at_the_threshold_does_not_lock_the_account(
        self, api_client, user
    ):
        from django.conf import settings

        max_attempts = settings.MAX_LOGIN_ATTEMPTS
        cache.set(_keys(user.email)[0], max_attempts - 1, 3600)

        with patch(
            "accounts.views.user.check_password",
            side_effect=OperationalError("server closed the connection"),
        ):
            resp = _login(api_client, user.email)

        self._assert_service_unavailable(resp)
        assert cache.get(_keys(user.email)[0]) == max_attempts - 1
        assert cache.get(_keys(user.email)[1]) is None

        # Once the database is back, the right password still works.
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_200_OK

    def test_database_error_gives_back_the_account_attempt(
        self,
        api_client,
        user,
        settings,
    ):
        """With an account limit of one, the sign-in after a 503 still has its
        attempt."""
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 1
        with patch(
            "accounts.views.user.check_password",
            side_effect=OperationalError("server closed the connection"),
        ):
            resp = _login(api_client, user.email)

        self._assert_service_unavailable(resp)
        # Reserved before the check, then given back.
        assert cache.get(account_attempt_keys(user.email)[0]) == 0
        assert _login(api_client, user.email).status_code == status.HTTP_200_OK

    @pytest.mark.parametrize(
        "error",
        [
            ConnectionInterrupted(connection=None),
            RedisConnectionError("Error 111 connecting to redis:6379"),
        ],
        ids=["django-redis", "redis"],
    )
    def test_cache_error_is_503_without_touching_the_cache(
        self, api_client, user, error
    ):
        broken_cache = MagicMock()
        broken_cache.get.side_effect = error

        with patch("accounts.views.user.cache", broken_cache):
            resp = _login(api_client, user.email)

        self._assert_service_unavailable(resp)
        broken_cache.set.assert_not_called()

    def test_wrong_password_still_counts(self, api_client, user):
        resp = _login(api_client, user.email, "absolutelywrong")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert _result(resp)["error_code"] == "LOGIN_INVALID_CREDENTIALS"
        assert cache.get(_keys(user.email)[0]) == 1

    def test_503_is_declared_in_the_login_contract(self):
        from accounts.views.user import CustomTokenObtainPairView

        declared = CustomTokenObtainPairView.post._swagger_auto_schema["responses"]
        assert 503 in declared

    def test_503_is_declared_in_the_refresh_contract(self):
        from accounts.serializers.contracts import AccountsErrorResponseSerializer
        from accounts.views.user import CustomTokenRefreshView

        declared = CustomTokenRefreshView.post._swagger_auto_schema["responses"]
        assert declared[503] is AccountsErrorResponseSerializer


# ---------------------------------------------------------------------------
# 7. Middleware unit tests — _json_forbidden helper + per-path routing
#
# We test the middleware directly via RequestFactory rather than the full
# test client, so we control the IP precisely without needing DB access.
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestMiddlewareJsonForbidden:
    """AuthMonitoringMiddleware._json_forbidden returns structured JSON 403."""

    def _middleware(self):
        from accounts.authentication import AuthMonitoringMiddleware

        return AuthMonitoringMiddleware(lambda r: HttpResponse("OK", status=200))

    def test_json_forbidden_status_code(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "blocked")
        assert resp.status_code == 403

    def test_json_forbidden_content_type(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "blocked")
        assert "application/json" in resp.get("Content-Type", "")

    def test_json_forbidden_body_is_valid_json(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "blocked message")
        body = json.loads(resp.content)
        assert isinstance(body, dict)

    def test_json_forbidden_envelope_shape(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "blocked message")
        body = json.loads(resp.content)
        assert body["status"] is False
        assert "result" in body
        assert "error" in body["result"]
        assert "error_code" in body["result"]

    def test_json_forbidden_error_code_value(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "msg")
        body = json.loads(resp.content)
        assert body["result"]["error_code"] == "LOGIN_IP_BLOCKED"

    def test_json_forbidden_error_message(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "custom message")
        body = json.loads(resp.content)
        assert body["result"]["error"] == "custom message"

    def test_json_forbidden_extra_kwargs(self):
        middleware = self._middleware()
        resp = middleware._json_forbidden("LOGIN_IP_BLOCKED", "msg", blocked=True)
        body = json.loads(resp.content)
        assert body["result"]["blocked"] is True


@pytest.fixture
def non_oss_mode():
    """Exercise admission with the hosted policy for other login forms."""
    with patch("accounts.authentication.is_oss", return_value=False):
        yield


@pytest.mark.unit
class TestMiddlewareIpBlockedRouting:
    """Middleware blocks /login/, /token/, /signup/ paths when IP is cached."""

    TEST_IP = "10.10.10.99"

    @pytest.fixture(autouse=True)
    def _non_oss(self, non_oss_mode):
        yield

    def _middleware(self):
        from accounts.authentication import AuthMonitoringMiddleware

        return AuthMonitoringMiddleware(lambda r: HttpResponse("OK", status=200))

    def _request(self, path: str):
        factory = RequestFactory()
        req = factory.post(path, content_type="application/json")
        req.META["REMOTE_ADDR"] = self.TEST_IP
        return req

    @pytest.mark.parametrize(
        "path",
        [
            "/api/accounts/token/",
            "/api/accounts/login/",
            "/api/accounts/token/refresh/",
        ],
    )
    def test_spent_reset_budget_leaves_sign_in_and_refresh_open(self, path, settings):
        settings.AUTH_TRUSTED_PROXY_CIDRS = PROXIES
        settings.AUTH_SECURITY_IP_LIMIT = 1
        middleware = self._middleware()
        reset = "/api/accounts/password-reset-initiate/"
        assert middleware(self._request(reset)).status_code == 200
        refused = middleware(self._request(reset))
        assert refused.status_code == 429
        assert refused["Cache-Control"] == "no-store"
        assert int(refused["Retry-After"]) >= 1
        result = json.loads(refused.content)["result"]
        assert result["error_code"] == "AUTH_RATE_LIMITED"
        # Sign-in and refresh spend a peer budget of their own, and their
        # successes give back the slot they took.
        for _ in range(3):
            assert middleware(self._request(path)).status_code == 200

    def test_non_blocked_ip_passes_through(self):
        """Unblocked IP is not intercepted — passes through to next handler."""
        middleware = self._middleware()
        resp = middleware(self._request("/api/accounts/token/"))
        # Passes through to the dummy lambda which returns 200
        assert resp.status_code == 200


@pytest.mark.unit
class TestMiddlewarePasswordResetRouting:
    """Middleware rate-limits /password-reset-initiate/ correctly."""

    TEST_IP = "10.10.20.50"

    @pytest.fixture(autouse=True)
    def _non_oss(self, non_oss_mode):
        yield

    def _middleware(self):
        from accounts.authentication import AuthMonitoringMiddleware

        return AuthMonitoringMiddleware(lambda r: HttpResponse("OK", status=200))

    def _request(self):
        factory = RequestFactory()
        req = factory.post(
            "/api/accounts/password-reset-initiate/",
            content_type="application/json",
        )
        req.META["REMOTE_ADDR"] = self.TEST_IP
        return req

    def test_password_reset_refusals_do_not_extend_the_window(self, settings):
        settings.AUTH_SECURITY_PAIR_LIMIT = 1
        middleware = self._middleware()
        with patch("accounts.services.auth_security_rate.time.monotonic") as clock:
            clock.return_value = 0
            assert middleware(self._request()).status_code == 200
            clock.return_value = 3599
            refused = middleware(self._request())
            assert refused.status_code == 429
            assert refused["Retry-After"] == "1"
            body = json.loads(refused.content)
            assert body["status"] is False
            assert body["result"]["error_code"] == "AUTH_RATE_LIMITED"
            clock.return_value = 3600
            assert middleware(self._request()).status_code == 200


@pytest.mark.unit
class TestMiddlewareOssAdmission:
    """The OSS edition skips admission: the edition check comes first."""

    TEST_IP = "10.10.30.77"

    @pytest.fixture(autouse=True)
    def _oss(self):
        with patch("accounts.authentication.is_oss", return_value=True):
            yield

    def _middleware(self):
        from accounts.authentication import AuthMonitoringMiddleware

        return AuthMonitoringMiddleware(lambda r: HttpResponse("OK", status=200))

    def _request(self, path: str):
        factory = RequestFactory()
        req = factory.post(path, content_type="application/json")
        req.META["REMOTE_ADDR"] = self.TEST_IP
        return req

    def test_blocked_ip_passes_through_on_login_paths(self):
        cache.set(f"blocked_ip_{self.TEST_IP}", True, 3600)
        middleware = self._middleware()
        for path in (
            "/api/accounts/token/",
            "/api/accounts/login/",
            "/api/accounts/signup/",
        ):
            resp = middleware(self._request(path))
            assert resp.status_code == 200

    def test_rate_limited_ip_passes_through_on_password_reset(self):
        cache.set(f"rate_limit_{self.TEST_IP}", True, 3600)
        middleware = self._middleware()
        resp = middleware(self._request("/api/accounts/password-reset-initiate/"))
        assert resp.status_code == 200

    def test_oss_edition_skips_admission(self, settings):
        settings.AUTH_TRUSTED_PROXY_CIDRS = PROXIES
        middleware = self._middleware()
        with patch("accounts.authentication.admit") as admitted:
            for path in ("/accounts/signup/", "/accounts/token/") * 6:
                assert middleware(self._request(path)).status_code == 200
        admitted.assert_not_called()

    def test_edition_is_checked_before_admission(self):
        calls = MagicMock()
        calls.is_oss.return_value = False
        calls.admit.return_value = HttpResponse("OK", status=200)
        with (
            patch("accounts.authentication.is_oss", calls.is_oss),
            patch("accounts.authentication.admit", calls.admit),
        ):
            response = self._middleware()(self._request("/accounts/token/"))
        assert response.status_code == 200
        assert [name for name, _, _ in calls.mock_calls] == ["is_oss", "admit"]


# ---------------------------------------------------------------------------
# 9. Successful login — no error_code leaked
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestSuccessfulLoginHasNoErrorCode:
    """Successful login response must NOT include error_code."""

    def test_successful_login_has_no_error_code(self, api_client, user):
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert "error_code" not in data
        assert "error_code" not in data.get("result", {})

    def test_successful_login_tokens_present(self, api_client, user):
        resp = _login(api_client, user.email)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert "access" in data
        assert "refresh" in data


# ---------------------------------------------------------------------------
# 10. Response envelope shape (all error responses)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestErrorResponseEnvelope:
    """Every error response wraps in {status: false, result: {...}}."""

    def test_invalid_credentials_envelope(self, api_client, user):
        resp = _login(api_client, user.email, "wrong")
        data = resp.json()
        assert data["status"] is False
        assert "result" in data
        assert "error" in data["result"]
        assert "error_code" in data["result"]

    def test_account_deactivated_envelope(self, api_client, inactive_user):
        resp = _login(api_client, inactive_user.email)
        data = resp.json()
        assert data["status"] is False
        assert "result" in data
        assert "error_code" in data["result"]

    def test_unexpected_error_envelope(self, api_client, user):
        with patch(
            "accounts.views.user.check_password", side_effect=RuntimeError("boom")
        ):
            resp = _login(api_client, user.email)
        data = resp.json()
        assert data["status"] is False
        assert "error_code" in data["result"]


@pytest.mark.unit
@pytest.mark.usefixtures("non_oss_mode")
class TestMiddlewareCacheOutage:
    """Admission needs a working store only for protected POST routes."""

    def _call(self, path, error, method="POST"):
        from accounts.authentication import AuthMonitoringMiddleware

        request = RequestFactory(SCRIPT_NAME="/api").generic(method, path)
        view = MagicMock(return_value=HttpResponse("OK", status=200))
        with patch("accounts.authentication.cache.get", side_effect=error):
            return AuthMonitoringMiddleware(view)(request), view

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/accounts/signup/"),
            ("OPTIONS", "/accounts/password-reset-initiate/"),
            ("GET", "/simulate/run-tests/get-id-by-name/newsletter-signup/"),
        ],
    )
    def test_unreachable_cache_lets_the_request_through(self, method, path):
        # django-redis raises ConnectionInterrupted from the redis-py error.
        error = ConnectionInterrupted(connection=None)
        error.__cause__ = RedisConnectionError("Error 111 connecting to redis:6379")
        response, view = self._call(path, error, method)
        assert response is view.return_value
        view.assert_called_once()

    @pytest.mark.parametrize(
        "path",
        [
            "/accounts/signup/",
            "/accounts/token/refresh/",
            "/accounts/login/",
            "/accounts/password-reset-initiate/",
        ],
    )
    def test_unreachable_cache_returns_service_unavailable(self, path):
        response, view = self._call(path, RedisConnectionError())
        assert response.status_code == 503
        assert response["Content-Type"] == "application/json"
        assert response["Retry-After"] == "2"
        view.assert_not_called()
        assert json.loads(response.content)["result"]["error_code"] == (
            "AUTH_RATE_LIMIT_UNAVAILABLE"
        )
