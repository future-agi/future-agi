"""Tests for one-time emailed sign-in unlock tokens after account-wide lockout."""

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.core.cache import cache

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

    def test_request_signin_unlock_disabled_by_default(self, organization, settings):
        settings.FRONTEND_BASE_URL = "https://app.example.test"
        if hasattr(settings, "SIGNIN_UNLOCK_EMAIL_ENABLED"):
            delattr(settings, "SIGNIN_UNLOCK_EMAIL_ENABLED")
        user = User.objects.create_user(
            email="unlock-default-off@example.com",
            password="Strong-Password-123!",
            name="Default Off",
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
        settings.SIGNIN_UNLOCK_EMAIL_ENABLED = True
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

    def test_request_signin_unlock_skips_inactive_user(self, organization, settings):
        settings.SIGNIN_UNLOCK_EMAIL_ENABLED = True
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
        settings.FRONTEND_BASE_URL = "https://app.example.test/"
        url = build_signin_unlock_url("tok_abc123")
        assert (
            url == "https://app.example.test/auth/jwt/unlock-account?token=tok_abc123"
        )

        settings.FRONTEND_BASE_URL = ""
        settings.FRONTEND_URL = "https://fallback.example.test/"
        fallback_url = build_signin_unlock_url("tok_abc123")
        assert (
            fallback_url
            == "https://fallback.example.test/auth/jwt/unlock-account?token=tok_abc123"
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
