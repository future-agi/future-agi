"""Unit tests for self-hosted public signup enforcement, rate limiting, and non-enumeration."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from accounts.views.signup import _signup_rate_limit_enabled, user_signup

factory = APIRequestFactory()


def _signup_request(email="newuser@example.com", password="StrongPassword1!"):
    return factory.post(
        "/accounts/signup/",
        {
            "email": email,
            "full_name": "Test User",
            "company_name": "Acme",
            "password": password,
            "recaptcha_response": "",
        },
        format="json",
    )


@pytest.mark.unit
def test_oss_signup_closed_after_first_owner_exists():
    user_qs = MagicMock()
    user_qs.exists.return_value = True

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request())

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["result"]["error_code"] == "SIGNUP_CLOSED"
    first_signup.assert_not_called()
    # Must fail closed before any per-email lookup (prevents account enumeration).
    user_qs.filter.assert_not_called()


@pytest.mark.unit
def test_oss_signup_rate_limit_enforced_in_production_and_skipped_in_local_or_test(
    monkeypatch,
):
    with patch("accounts.views.signup.is_oss", return_value=True):
        monkeypatch.setenv("ENV_TYPE", "production")
        assert _signup_rate_limit_enabled() is True
        monkeypatch.setenv("ENV_TYPE", "staging")
        assert _signup_rate_limit_enabled() is True
        monkeypatch.delenv("ENV_TYPE", raising=False)
        assert _signup_rate_limit_enabled() is True
        monkeypatch.setenv("ENV_TYPE", "local")
        assert _signup_rate_limit_enabled() is False
        monkeypatch.setenv("ENV_TYPE", "test")
        assert _signup_rate_limit_enabled() is False

    with patch("accounts.views.signup.is_oss", return_value=False):
        monkeypatch.setenv("ENV_TYPE", "test")
        assert _signup_rate_limit_enabled() is True
        monkeypatch.setenv("ENV_TYPE", "local")
        assert _signup_rate_limit_enabled() is False


@pytest.mark.unit
def test_oss_production_signup_invokes_rate_limit_slots_and_blocks_when_capped():
    user_qs = MagicMock()
    user_qs.exists.return_value = False
    refusal = Response(
        {
            "status": False,
            "result": {
                "error": "Too many signups",
                "error_code": "SIGNUP_IP_RATE_LIMITED",
            },
        },
        status=status.HTTP_403_FORBIDDEN,
    )

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(refusal, []),
        ) as reserve_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request())

    assert response is refusal
    reserve_slots.assert_called_once()
    first_signup.assert_not_called()


@pytest.mark.unit
def test_cloud_existing_email_returns_uniform_response_without_enumeration():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip", "slot-domain"]),
        ),
        patch("accounts.views.signup._refund_signup_slots") as refund_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] is True
    assert "already exists" not in str(response.data).lower()
    assert (
        response.data["result"]["message"]
        == "User Created Successfully, Please Check your email to proceed"
    )
    refund_slots.assert_not_called()
    first_signup.assert_not_called()


@pytest.mark.unit
def test_closed_oss_non_uniform_existing_email_refunds_reserved_slots():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.exists.return_value = False
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup._oss_public_signup_open", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip", "slot-domain"]),
        ),
        patch("accounts.views.signup._refund_signup_slots") as refund_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    refund_slots.assert_called_once_with(["slot-ip", "slot-domain"])
    first_signup.assert_not_called()


@pytest.mark.unit
def test_oss_explicit_public_signup_opt_in_still_hides_email_existence():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.exists.return_value = True
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "test", "OSS_ALLOW_PUBLIC_SIGNUP": "true"},
            clear=False,
        ),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_200_OK
    message = (response.data.get("result") or response.data).get("message", "")
    assert "already exists" not in message.lower()
    assert message == "User Created Successfully, Please Check your email to proceed"
    first_signup.assert_not_called()


@pytest.mark.unit
def test_oss_first_owner_signup_succeeds_when_no_users_exist():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = False
    user_qs = MagicMock()
    user_qs.exists.return_value = False
    user_qs.filter.return_value = filter_qs
    created_user = SimpleNamespace(id="u-1", organization_id="org-1")

    with (
        patch.dict("os.environ", {"ENV_TYPE": "test"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup", return_value=created_user),
        patch(
            "accounts.views.signup._login_payload",
            return_value={"access": "a", "refresh": "r", "new_org": True},
        ),
    ):
        response = user_signup(_signup_request(email="owner@example.com"))

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"]["access"] == "a"
