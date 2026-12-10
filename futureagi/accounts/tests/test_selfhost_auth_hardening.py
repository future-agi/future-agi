"""Unit tests for self-hosted auth hardening:
- OME-1713: public sign-up lock after first owner (`SIGNUP_MODE`, `AUTH_DISABLE_SIGNUP`),
  OSS per-IP rate cap (`SIGNUP_OSS_MAX_PER_IP_PER_DAY`), and non-enumerating responses.
- OME-1715: authenticated `POST /accounts/change-password/` validation, password update,
  SSO rejection, API-key rejection, and full session revocation.
"""

from __future__ import annotations

import os
import uuid
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.auth_token import AuthTokenType
from accounts.views.signup import (
    SIGNUP_CLOUD_SUCCESS_MESSAGE,
    SIGNUP_DISABLED_MESSAGE,
    SIGNUP_UNABLE_MESSAGE,
    _reserve_oss_signup_ip_slot,
    change_password,
    is_public_signup_open,
    user_signup,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


class TestSignupModePolicy:
    def test_oss_auto_is_open_before_first_owner_and_locked_after(self, monkeypatch):
        monkeypatch.delenv("SIGNUP_MODE", raising=False)
        monkeypatch.delenv("AUTH_DISABLE_SIGNUP", raising=False)
        with patch("accounts.views.signup.is_oss", return_value=True):
            with patch("accounts.views.signup._owner_exists", return_value=False):
                assert is_public_signup_open() is True
            with patch("accounts.views.signup._owner_exists", return_value=True):
                assert is_public_signup_open() is False

    def test_oss_admin_override_open_allows_signup_after_owner_exists(self, monkeypatch):
        monkeypatch.setenv("SIGNUP_MODE", "open")
        monkeypatch.delenv("AUTH_DISABLE_SIGNUP", raising=False)
        with (
            patch("accounts.views.signup.is_oss", return_value=True),
            patch("accounts.views.signup._owner_exists", return_value=True),
        ):
            assert is_public_signup_open() is True

    def test_invite_only_and_auth_disable_signup_close_public_signup(self, monkeypatch):
        monkeypatch.delenv("SIGNUP_MODE", raising=False)
        monkeypatch.setenv("AUTH_DISABLE_SIGNUP", "true")
        with (
            patch("accounts.views.signup.is_oss", return_value=True),
            patch("accounts.views.signup._owner_exists", return_value=False),
        ):
            assert is_public_signup_open() is False

        monkeypatch.delenv("AUTH_DISABLE_SIGNUP", raising=False)
        monkeypatch.setenv("SIGNUP_MODE", "invite_only")
        with patch("accounts.views.signup.is_oss", return_value=False):
            assert is_public_signup_open() is False

    def test_cloud_auto_remains_open(self, monkeypatch):
        monkeypatch.delenv("SIGNUP_MODE", raising=False)
        monkeypatch.delenv("AUTH_DISABLE_SIGNUP", raising=False)
        with patch("accounts.views.signup.is_oss", return_value=False):
            assert is_public_signup_open() is True


class TestUserSignupHardening:
    def test_locked_selfhost_refuses_before_email_lookup(self):
        factory = APIRequestFactory()
        request = factory.post(
            "/accounts/signup/",
            {
                "email": "stranger@example.com",
                "full_name": "Stranger",
                "password": "Str0ngPassword!2026",
            },
            format="json",
        )
        with (
            patch("accounts.views.signup.is_public_signup_open", return_value=False),
            patch("accounts.views.signup.User.objects.filter") as mock_user_filter,
        ):
            response = user_signup(request)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["result"]["error_code"] == "SIGNUP_DISABLED"
        assert response.data["result"]["error"] == SIGNUP_DISABLED_MESSAGE
        mock_user_filter.assert_not_called()

    def test_oss_signup_rate_limit_caps_repeated_requests_from_same_ip(self):
        factory = APIRequestFactory()
        with override_settings(SIGNUP_OSS_MAX_PER_IP_PER_DAY=2):
            r1, keys1 = _reserve_oss_signup_ip_slot(
                factory.post("/accounts/signup/", {}, REMOTE_ADDR="192.168.1.50")
            )
            r2, keys2 = _reserve_oss_signup_ip_slot(
                factory.post("/accounts/signup/", {}, REMOTE_ADDR="192.168.1.50")
            )
            r3, keys3 = _reserve_oss_signup_ip_slot(
                factory.post("/accounts/signup/", {}, REMOTE_ADDR="192.168.1.50")
            )

        assert r1 is None and len(keys1) == 1
        assert r2 is None and len(keys2) == 1
        assert r3 is not None
        assert r3.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert r3.data["result"]["error_code"] == "SIGNUP_IP_RATE_LIMITED"
        assert keys3 == []

    def test_existing_email_never_reveals_account_existence_on_oss_or_cloud(self):
        factory = APIRequestFactory()
        payload = {
            "email": "owner@example.com",
            "full_name": "Owner",
            "password": "Str0ngPassword!2026",
        }
        existing_qs = MagicMock()
        existing_qs.exists.return_value = True

        # OSS open mode: generic non-enumerating 400 (never "already exists")
        with (
            patch.dict(os.environ, {"ENV_TYPE": "production"}, clear=False),
            patch("accounts.views.signup.is_public_signup_open", return_value=True),
            patch("accounts.views.signup.is_oss", return_value=True),
            patch("accounts.views.signup.User.objects.filter", return_value=existing_qs),
        ):
            oss_resp = user_signup(
                factory.post("/accounts/signup/", payload, format="json", REMOTE_ADDR="10.0.0.5")
            )
        assert oss_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" not in str(oss_resp.data).lower()
        assert oss_resp.data["result"]["error"] == SIGNUP_UNABLE_MESSAGE

        # Cloud open mode: identical 200 success message as a brand-new email
        with (
            patch.dict(os.environ, {"ENV_TYPE": "production"}, clear=False),
            patch("accounts.views.signup.is_public_signup_open", return_value=True),
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.views.signup.verify_recaptcha", return_value=True),
            patch("accounts.views.signup._reserve_signup_slots", return_value=(None, [])),
            patch("accounts.views.signup.User.objects.filter", return_value=existing_qs),
        ):
            cloud_resp = user_signup(
                factory.post(
                    "/accounts/signup/",
                    {"email": "owner@example.com", "full_name": "Owner", "recaptcha_response": "ok"},
                    format="json",
                    REMOTE_ADDR="203.0.113.10",
                )
            )
        assert cloud_resp.status_code == status.HTTP_200_OK
        assert cloud_resp.data["result"]["message"] == SIGNUP_CLOUD_SUCCESS_MESSAGE


class TestChangePasswordAPI:
    def _make_user(self, raw_password="OldPassword!123"):
        user = MagicMock()
        user.id = uuid.uuid4()
        user.pk = user.id
        user.email = "alice@example.com"
        user.is_active = True
        user.is_authenticated = True
        user.password = make_password(raw_password)
        return user

    def test_requires_authentication(self):
        factory = APIRequestFactory()
        request = factory.post(
            "/accounts/change-password/",
            {
                "current_password": "OldPassword!123",
                "new_password": "NewPassword!456",
                "confirm_password": "NewPassword!456",
            },
            format="json",
        )
        response = change_password(request)
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_rejects_mismatched_confirmation(self):
        user = self._make_user()
        factory = APIRequestFactory()
        request = factory.post(
            "/accounts/change-password/",
            {
                "current_password": "OldPassword!123",
                "new_password": "NewPassword!456",
                "confirm_password": "DifferentPassword!789",
            },
            format="json",
        )
        force_authenticate(request, user=user)
        response = change_password(request)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "do not match" in str(response.data).lower()

    def test_rejects_incorrect_current_password(self):
        user = self._make_user("OldPassword!123")
        factory = APIRequestFactory()
        request = factory.post(
            "/accounts/change-password/",
            {
                "current_password": "WrongPassword!999",
                "new_password": "NewPassword!456",
                "confirm_password": "NewPassword!456",
            },
            format="json",
        )
        force_authenticate(request, user=user)
        with (
            patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
            patch("accounts.views.signup.User.objects.select_for_update") as mock_lock,
            patch("accounts.views.signup._signs_in_with_sso", return_value=False),
        ):
            mock_lock.return_value.get.return_value = user
            response = change_password(request)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "incorrect" in str(response.data).lower()

    def test_rejects_sso_user(self):
        user = self._make_user("OldPassword!123")
        factory = APIRequestFactory()
        request = factory.post(
            "/accounts/change-password/",
            {
                "current_password": "OldPassword!123",
                "new_password": "NewPassword!456",
                "confirm_password": "NewPassword!456",
            },
            format="json",
        )
        force_authenticate(request, user=user)
        with (
            patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
            patch("accounts.views.signup.User.objects.select_for_update") as mock_lock,
            patch("accounts.views.signup._signs_in_with_sso", return_value=True),
        ):
            mock_lock.return_value.get.return_value = user
            response = change_password(request)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "sso" in str(response.data).lower()

    def test_valid_change_updates_password_revokes_all_prior_tokens_and_issues_fresh_pair(
        self,
    ):
        user = self._make_user("OldPassword!123")
        old_refresh_id = uuid.uuid4()
        old_access_id = uuid.uuid4()
        factory = APIRequestFactory()
        request = factory.post(
            "/accounts/change-password/",
            {
                "current_password": "OldPassword!123",
                "new_password": "NewStrongPassword!456",
                "confirm_password": "NewStrongPassword!456",
            },
            format="json",
        )
        force_authenticate(request, user=user)

        def fake_token_filter(*args, **kwargs):
            qs = MagicMock()
            if kwargs.get("auth_type") == AuthTokenType.REFRESH.value:
                qs.values_list.return_value = [old_refresh_id]
            elif "auth_type__in" in kwargs:
                qs.values_list.return_value = [old_access_id]
            else:
                qs.values_list.return_value = []
            return qs

        with (
            patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
            patch("accounts.views.signup.User.objects.select_for_update") as mock_lock,
            patch("accounts.views.signup._signs_in_with_sso", return_value=False),
            patch("accounts.views.signup.validate_password") as mock_validate,
            patch("accounts.views.signup.invalidate_challenges") as mock_inv,
            patch(
                "accounts.views.signup.AuthToken.objects.filter",
                side_effect=fake_token_filter,
            ),
            patch("accounts.views.signup.revoke_cached_access_token") as mock_revoke_cache,
            patch(
                "accounts.views.signup.issue_tokens",
                return_value={"access": "fresh-access-tok", "refresh": "fresh-refresh-tok"},
            ),
        ):
            mock_lock.return_value.get.return_value = user
            response = change_password(request)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["access"] == "fresh-access-tok"
        assert response.data["result"]["refresh"] == "fresh-refresh-tok"
        assert check_password("NewStrongPassword!456", user.password)
        user.save.assert_called_once_with(update_fields=["password"])
        mock_validate.assert_called_once()
        mock_inv.assert_called_once_with(user)
        revoked_ids = {call.args[0] for call in mock_revoke_cache.call_args_list}
        assert str(old_refresh_id) in revoked_ids
        assert str(old_access_id) in revoked_ids
