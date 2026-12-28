"""Tests for one-time emailed sign-in unlock tokens after account-wide lockout."""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.core.cache import cache
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient

from accounts.models import User
from accounts.services.auth_security_rate import (
    account_attempt_keys,
    account_failure_limit,
    login_attempt_keys,
    reserve_account_attempt,
)
from accounts.services.signin_unlock import (
    build_signin_unlock_url,
    consume_owner_signin_pass,
    consume_signin_unlock_token,
    grant_owner_signin_pass,
    has_owner_signin_pass,
    is_account_signin_blocked,
    issue_signin_unlock_token,
    request_signin_unlock,
)


def _block_account(email: str, client_ip: str = "203.0.113.10") -> None:
    attempts_key, block_key = account_attempt_keys(email)
    peer_attempts_key, peer_block_key = login_attempt_keys(email, client_ip)
    expiry = time.time() + 3600
    cache.set(attempts_key, account_failure_limit(), 3600)
    cache.set(block_key, {"blocked": True, "expiry": expiry}, 3600)
    cache.set(peer_attempts_key, 10, 3600)
    cache.set(peer_block_key, {"blocked": True, "expiry": expiry}, 3600)


@pytest.mark.django_db
class TestSigninUnlockService:
    def setup_method(self):
        cache.clear()

    def test_is_account_signin_blocked_detects_active_block_and_attempt_cap(self):
        email = "blocked-check@example.com"
        assert is_account_signin_blocked(email) is False

        attempts_key, block_key = account_attempt_keys(email)
        cache.set(block_key, {"blocked": True, "expiry": time.time() - 10}, 60)
        assert is_account_signin_blocked(email) is False

        cache.set(attempts_key, account_failure_limit(), 3600)
        assert is_account_signin_blocked(email) is True

    def test_request_signin_unlock_respects_disabled_setting(
        self, organization, settings
    ):
        settings.FRONTEND_BASE_URL = "https://app.example.test"
        settings.SIGNIN_UNLOCK_EMAIL_ENABLED = False
        user = User.objects.create_user(
            email="unlock-disabled@example.com",
            password="Strong-Password-123!",
            name="Disabled Setting",
            organization=organization,
        )
        _block_account(user.email)

        with patch(
            "accounts.services.signin_unlock.send_mail", return_value=1
        ) as mock_mail:
            assert request_signin_unlock(user.email) is False
            mock_mail.assert_not_called()

    def test_login_lockout_sends_no_unlock_email_when_disabled(
        self, organization, settings
    ):
        from rest_framework.test import APIClient

        settings.FRONTEND_BASE_URL = "https://app.example.test"
        settings.MAX_LOGIN_ATTEMPTS = 2
        settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 2
        settings.SIGNIN_UNLOCK_EMAIL_ENABLED = False
        user = User.objects.create_user(
            email="unlock-view-off@example.com",
            password="Strong-Password-123!",
            name="View Off",
            organization=organization,
        )

        client = APIClient()
        with (
            patch("accounts.views.user.verify_recaptcha", return_value=True),
            patch(
                "accounts.views.user.get_auth_peer",
                side_effect=["198.51.100.1", "198.51.100.2", "198.51.100.3"],
            ),
            patch(
                "accounts.services.signin_unlock.send_mail", return_value=1
            ) as mock_mail,
        ):
            for attempt in range(3):
                if attempt == 2:
                    # Drop the block key so the third attempt exercises the
                    # counter-cap branch in CustomTokenObtainPairView.post too.
                    cache.delete(account_attempt_keys(user.email)[1])
                resp = client.post(
                    "/accounts/token/",
                    {"email": user.email, "password": "wrong-password"},
                    format="json",
                )
                assert resp.status_code == 400
            mock_mail.assert_not_called()

    def test_request_signin_unlock_emails_only_blocked_active_user(
        self, organization, settings
    ):
        settings.FRONTEND_BASE_URL = "https://app.example.test"
        user = User.objects.create_user(
            email="unlock-owner@example.com",
            password="Strong-Password-123!",
            name="Unlock Owner",
            organization=organization,
        )

        with patch(
            "accounts.services.signin_unlock.send_mail", return_value=1
        ) as mock_mail:
            # Unblocked account receives no email.
            assert request_signin_unlock(user.email) is False
            mock_mail.assert_not_called()

            # Unknown email receives no email even if its counter is at cap.
            _block_account("nobody@example.com")
            assert request_signin_unlock("nobody@example.com") is False
            mock_mail.assert_not_called()

            # Blocked active user receives one email with unlock link.
            _block_account(user.email)
            assert request_signin_unlock(user.email.upper()) is True
            mock_mail.assert_called_once()
            _, kwargs = mock_mail.call_args
            assert kwargs["recipient_list"] == [user.email]
            assert (
                "https://app.example.test/auth/jwt/unlock-account?token="
                in kwargs["message"]
            )

            # Cooldown suppresses immediate repeat emails.
            assert request_signin_unlock(user.email) is False
            mock_mail.assert_called_once()

    def test_request_signin_unlock_skips_inactive_user(self, organization):
        user = User.objects.create_user(
            email="inactive-unlock@example.com",
            password="Strong-Password-123!",
            name="Inactive",
            organization=organization,
            is_active=False,
        )
        _block_account(user.email)

        with patch(
            "accounts.services.signin_unlock.send_mail", return_value=1
        ) as mock_mail:
            assert request_signin_unlock(user.email) is False
            mock_mail.assert_not_called()

    def test_request_signin_unlock_needs_a_backend_that_delivers(
        self, organization, settings
    ):
        user = User.objects.create_user(
            email="console-unlock@example.com",
            password="Strong-Password-123!",
            name="Console Unlock",
            organization=organization,
        )
        _block_account(user.email)
        delivering = settings.EMAIL_BACKEND

        with patch(
            "accounts.services.signin_unlock.send_mail", return_value=1
        ) as mock_mail:
            settings.EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
            assert request_signin_unlock(user.email) is False
            mock_mail.assert_not_called()

            # No link was issued, so no cooldown holds back the first real one.
            settings.EMAIL_BACKEND = delivering
            assert request_signin_unlock(user.email) is True
            mock_mail.assert_called_once()

    def test_consume_token_clears_account_and_peer_blocks_and_is_single_use(
        self, organization
    ):
        client_ip = "198.51.100.7"
        user = User.objects.create_user(
            email="unlock-consume@example.com",
            password="Strong-Password-123!",
            name="Unlock Consume",
            organization=organization,
        )
        _block_account(user.email, client_ip=client_ip)
        assert reserve_account_attempt(user.email) is None

        token = issue_signin_unlock_token(user)
        assert token is not None

        ok, unlocked_email = consume_signin_unlock_token(token, client_ip=client_ip)
        assert ok is True
        assert unlocked_email == user.email
        assert is_account_signin_blocked(user.email) is False
        assert cache.get(login_attempt_keys(user.email, client_ip)[1]) is None
        assert reserve_account_attempt(user.email) == 1

        # Replaying the same token fails closed.
        assert consume_signin_unlock_token(token, client_ip=client_ip) == (False, None)
        assert consume_signin_unlock_token("bogus-token", client_ip=client_ip) == (
            False,
            None,
        )

    def test_concurrent_token_consumption_has_single_winner(self, organization):
        user = User.objects.create_user(
            email="unlock-race@example.com",
            password="Strong-Password-123!",
            name="Unlock Race",
            organization=organization,
        )
        _block_account(user.email)
        token = issue_signin_unlock_token(user)
        assert token is not None

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(lambda _: consume_signin_unlock_token(token)[0], range(6))
            )

        assert results.count(True) == 1
        assert results.count(False) == 5

    def test_build_signin_unlock_url_formats_frontend_path(self, settings):
        settings.APP_BASE_URL = "http://internal-backend:8000"
        settings.FRONTEND_BASE_URL = "https://app.example.test/"
        url = build_signin_unlock_url("tok_abc123")
        assert (
            url == "https://app.example.test/auth/jwt/unlock-account?token=tok_abc123"
        )

    def test_build_signin_unlock_url_falls_back_to_the_app_address(self, settings):
        settings.APP_BASE_URL = "http://localhost:3000"
        settings.FRONTEND_BASE_URL = ""
        assert build_signin_unlock_url("tok_abc123") == (
            "http://localhost:3000/auth/jwt/unlock-account?token=tok_abc123"
        )

    def test_keep_account_block_grants_single_use_owner_pass_only_for_redeeming_peer(
        self, organization
    ):
        owner_ip = "198.51.100.42"
        other_ip = "203.0.113.99"
        user = User.objects.create_user(
            email="scoped-pass@example.com",
            password="Strong-Password-123!",
            name="Scoped Pass",
            organization=organization,
        )
        _block_account(user.email, client_ip=other_ip)
        token = issue_signin_unlock_token(user)
        assert token is not None

        ok, unlocked_email = consume_signin_unlock_token(
            token, client_ip=owner_ip, keep_account_block=True
        )
        assert ok is True
        assert unlocked_email == user.email

        # Account-wide block remains active for every other peer.
        assert is_account_signin_blocked(user.email) is True
        assert reserve_account_attempt(user.email) is None
        assert consume_owner_signin_pass(user.email, other_ip) is False

        # Owner peer gets exactly one pass.
        assert consume_owner_signin_pass(user.email, owner_ip) is True
        assert consume_owner_signin_pass(user.email, owner_ip) is False

    def test_login_view_honors_owner_pass_while_blocking_other_peers(
        self, organization, settings
    ):
        from rest_framework.test import APIClient

        settings.FRONTEND_BASE_URL = "https://app.example.test"
        owner_ip = "198.51.100.55"
        other_ip = "203.0.113.88"
        password = "Strong-Password-123!"
        user = User.objects.create_user(
            email="login-unlock-flow@example.com",
            password=password,
            name="Login Unlock Flow",
            organization=organization,
        )
        _block_account(user.email, client_ip=other_ip)

        client = APIClient()
        with (
            patch("accounts.views.user.verify_recaptcha", return_value=True),
            patch("accounts.views.user.get_auth_peer", return_value=other_ip),
        ):
            blocked_resp = client.post(
                "/accounts/token/",
                {"email": user.email, "password": password},
                format="json",
            )
        assert blocked_resp.status_code == 400
        assert blocked_resp.json()["result"]["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

        # Issue and redeem an owner-scoped unlock token for owner_ip.
        token = issue_signin_unlock_token(user)
        assert token is not None
        ok, _ = consume_signin_unlock_token(
            token, client_ip=owner_ip, keep_account_block=True
        )
        assert ok is True

        # Other peer stays blocked.
        with (
            patch("accounts.views.user.verify_recaptcha", return_value=True),
            patch("accounts.views.user.get_auth_peer", return_value=other_ip),
        ):
            still_blocked = client.post(
                "/accounts/token/",
                {"email": user.email, "password": password},
                format="json",
            )
        assert still_blocked.status_code == 400
        assert still_blocked.json()["result"]["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

        # Owner peer can sign in once using the granted pass.
        with (
            patch("accounts.views.user.verify_recaptcha", return_value=True),
            patch("accounts.views.user.get_auth_peer", return_value=owner_ip),
        ):
            owner_resp = client.post(
                "/accounts/token/",
                {"email": user.email, "password": password},
                format="json",
            )
        assert owner_resp.status_code == 200

    def test_regrant_owner_pass_after_consume_succeeds_for_same_peer(self):
        email = "regrant-owner@example.com"
        owner_ip = "198.51.100.77"

        grant_owner_signin_pass(email, owner_ip)
        assert has_owner_signin_pass(email, owner_ip) is True
        assert consume_owner_signin_pass(email, owner_ip) is True
        assert consume_owner_signin_pass(email, owner_ip) is False

        # Re-granting immediately (e.g. second unlock link) uses a fresh nonce.
        grant_owner_signin_pass(email, owner_ip)
        assert has_owner_signin_pass(email, owner_ip) is True
        assert consume_owner_signin_pass(email, owner_ip) is True
        assert consume_owner_signin_pass(email, owner_ip) is False

    def test_failed_recaptcha_does_not_burn_owner_signin_pass(self, organization):
        from rest_framework.test import APIClient

        owner_ip = "198.51.100.66"
        password = "Strong-Password-123!"
        user = User.objects.create_user(
            email="recaptcha-pass@example.com",
            password=password,
            name="Recaptcha Pass",
            organization=organization,
        )
        _block_account(user.email, client_ip="203.0.113.11")
        grant_owner_signin_pass(user.email, owner_ip)

        client = APIClient()
        with (
            patch("accounts.views.user.verify_recaptcha", return_value=False),
            patch("accounts.views.user.get_auth_peer", return_value=owner_ip),
        ):
            bad_cap = client.post(
                "/accounts/token/",
                {"email": user.email, "password": password},
                format="json",
            )
        assert bad_cap.status_code == 400
        assert bad_cap.json()["result"]["error_code"] == "LOGIN_RECAPTCHA_FAILED"
        assert has_owner_signin_pass(user.email, owner_ip) is True

        with (
            patch("accounts.views.user.verify_recaptcha", return_value=True),
            patch("accounts.views.user.get_auth_peer", return_value=owner_ip),
        ):
            ok_resp = client.post(
                "/accounts/token/",
                {"email": user.email, "password": password},
                format="json",
            )
        assert ok_resp.status_code == 200

    def test_counter_at_limit_without_block_expiry_honors_owner_pass(
        self, organization
    ):
        from rest_framework.test import APIClient

        owner_ip = "198.51.100.67"
        password = "Strong-Password-123!"
        user = User.objects.create_user(
            email="counter-cap-pass@example.com",
            password=password,
            name="Counter Cap Pass",
            organization=organization,
        )
        attempts_key, _ = account_attempt_keys(user.email)
        cache.set(attempts_key, account_failure_limit(), 3600)
        grant_owner_signin_pass(user.email, owner_ip)

        client = APIClient()
        with (
            patch("accounts.views.user.verify_recaptcha", return_value=True),
            patch("accounts.views.user.get_auth_peer", return_value=owner_ip),
        ):
            resp = client.post(
                "/accounts/token/",
                {"email": user.email, "password": password},
                format="json",
            )
        assert resp.status_code == 200

    def test_owner_pass_helpers_fail_closed_on_cache_error(self):
        with patch(
            "accounts.services.signin_unlock.cache.get",
            side_effect=RuntimeError("cache down"),
        ):
            assert has_owner_signin_pass("err@example.com", "198.51.100.1") is False
            assert consume_owner_signin_pass("err@example.com", "198.51.100.1") is False


REDEEM_URL = "/accounts/signin-unlock/redeem/"
OWNER_IP = "198.51.100.90"
OTHER_IP = "203.0.113.90"
PASSWORD = "Strong-Password-123!"


def _redeem(token, peer=OWNER_IP, **extra):
    return APIClient().post(
        REDEEM_URL, {"token": token}, format="json", REMOTE_ADDR=peer, **extra
    )


def _sign_in(email, peer):
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        return APIClient().post(
            "/accounts/token/",
            {"email": email, "password": PASSWORD},
            format="json",
            REMOTE_ADDR=peer,
        )


@pytest.mark.django_db
class TestSigninUnlockRedeemView:
    """POST /accounts/signin-unlock/redeem/, from the page the email links to."""

    @pytest.fixture(autouse=True)
    def _each_peer_is_its_own_address(self, settings):
        settings.AUTH_TRUSTED_PROXY_CIDRS = ""
        cache.clear()

    @pytest.fixture
    def owner(self, organization):
        owner = User.objects.create_user(
            email="redeem-owner@example.com",
            password=PASSWORD,
            name="Redeem Owner",
            organization=organization,
        )
        _block_account(owner.email, client_ip=OTHER_IP)
        return owner

    @pytest.fixture
    def token(self, owner):
        token = issue_signin_unlock_token(owner)
        assert token is not None
        return token

    def test_the_emailed_link_lets_the_owner_sign_in_once(self, owner, settings):
        settings.FRONTEND_BASE_URL = "https://app.example.test"
        assert _sign_in(owner.email, OWNER_IP).status_code == 400

        with patch(
            "accounts.services.signin_unlock.send_mail", return_value=1
        ) as mock_mail:
            assert request_signin_unlock(owner.email) is True
        link = re.search(
            r"https://app\.example\.test/auth/jwt/unlock-account\?token=(\S+)",
            mock_mail.call_args.kwargs["message"],
        )
        assert link is not None

        response = _redeem(link.group(1))
        assert response.status_code == 200
        # A fixed answer: it never names the account.
        assert response.json() == {
            "status": True,
            "result": {"message": "Sign-in is unlocked."},
        }
        assert response["Cache-Control"] == "no-store"

        # Every other peer is limited as before.
        blocked = _sign_in(owner.email, OTHER_IP)
        assert blocked.status_code == 400
        assert blocked.json()["result"]["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

        # The peer that redeemed the link signs in, once.
        assert _sign_in(owner.email, OWNER_IP).status_code == 200
        again = _sign_in(owner.email, OWNER_IP)
        assert again.status_code == 400
        assert again.json()["result"]["error_code"] == "LOGIN_ACCOUNT_BLOCKED"

    def test_only_a_post_spends_the_token(self, owner, token):
        client = APIClient()
        for method in (client.get, client.head):
            response = method(REDEEM_URL, {"token": token}, REMOTE_ADDR=OWNER_IP)
            assert response.status_code == 405
        assert has_owner_signin_pass(owner.email, OWNER_IP) is False

        assert _redeem(token).status_code == 200
        assert has_owner_signin_pass(owner.email, OWNER_IP) is True

    @pytest.mark.parametrize(
        ("body", "content_type"),
        [
            ("{}", "application/json"),
            ("[]", "application/json"),
            ('{"token": ""}', "application/json"),
            ('{"token": null}', "application/json"),
            ('{"token": 5}', "application/json"),
            ('{"token": ["x"]}', "application/json"),
            ('{"token": "\\ud800"}', "application/json"),
            ('{"token":', "application/json"),
            ("token=unknown", "application/x-www-form-urlencoded"),
        ],
        ids=[
            "missing",
            "not-an-object",
            "empty",
            "null",
            "number",
            "list",
            "not-ascii",
            "malformed",
            "form",
        ],
    )
    def test_a_body_without_a_token_is_refused_like_an_unknown_token(
        self, body, content_type
    ):
        unknown = _redeem("unknown-token")
        assert unknown.status_code == 400

        response = APIClient().post(
            REDEEM_URL, body, content_type=content_type, REMOTE_ADDR=OWNER_IP
        )
        assert response.status_code == 400
        assert response.content == unknown.content
        assert response["Cache-Control"] == "no-store"

    def test_a_used_and_an_expired_token_are_refused_like_an_unknown_one(
        self, owner, token
    ):
        unknown = _redeem("unknown-token")

        assert _redeem(token).status_code == 200
        used = _redeem(token, peer=OTHER_IP)
        assert (used.status_code, used.content) == (400, unknown.content)
        assert has_owner_signin_pass(owner.email, OTHER_IP) is False

        expiring = issue_signin_unlock_token(owner)
        assert expiring is not None
        cache.clear()  # The token's time ran out.
        expired = _redeem(expiring)
        assert (expired.status_code, expired.content) == (400, unknown.content)
        assert owner.email.encode() not in unknown.content

    def test_an_old_session_does_not_affect_the_answer(self, token):
        response = _redeem(token, HTTP_AUTHORIZATION="Bearer an-ended-session")
        assert response.status_code == 200

    def test_an_unavailable_store_is_a_service_error(self, token):
        with patch(
            "accounts.views.signin_unlock.consume_signin_unlock_token",
            side_effect=RedisConnectionError("store unavailable"),
        ):
            response = _redeem(token)
        assert response.status_code == 503
        assert response.json()["result"]["error_code"] == "LOGIN_SERVICE_UNAVAILABLE"
        assert response["Cache-Control"] == "no-store"

        # The link still works once the store is back.
        assert _redeem(token).status_code == 200
