"""Unit tests for POST /accounts/change-password/."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.views.signup import CHANGE_PASSWORD_MAX_ATTEMPTS, change_password

factory = APIRequestFactory()


def _fake_user(*, active=True, usable_password=True, raw_password="OldPassword1!"):
    user = SimpleNamespace(
        pk=uuid4(),
        id=None,
        email="user@example.com",
        is_active=active,
        is_authenticated=True,
        password=make_password(raw_password) if usable_password else "!unusable",
        has_usable_password=lambda: usable_password,
        save=MagicMock(),
    )
    user.id = user.pk
    return user


def _post(user, payload, *, auth_header=None):
    extra = {}
    if auth_header:
        extra["HTTP_AUTHORIZATION"] = auth_header
    request = factory.post(
        "/accounts/change-password/", payload, format="json", **extra
    )
    force_authenticate(request, user=user)
    return change_password(request)


@pytest.mark.unit
def test_change_password_unauthenticated_rejected():
    request = factory.post(
        "/accounts/change-password/",
        {
            "current_password": "OldPassword1!",
            "new_password": "NewPassword2!",
            "repeat_password": "NewPassword2!",
        },
        format="json",
    )
    response = change_password(request)
    assert response.status_code in {
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    }


@pytest.mark.unit
def test_change_password_rejects_mismatched_confirmation():
    user = _fake_user()
    with patch("accounts.views.signup._is_sos_access_session", return_value=False):
        response = _post(
            user,
            {
                "current_password": "OldPassword1!",
                "new_password": "NewPassword2!",
                "repeat_password": "DifferentPassword2!",
            },
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "Passwords do not match."


@pytest.mark.unit
def test_change_password_rejects_unknown_fields():
    user = _fake_user()
    response = _post(
        user,
        {
            "current_password": "OldPassword1!",
            "new_password": "NewPassword2!",
            "repeat_password": "NewPassword2!",
            "unexpected": True,
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.unit
def test_change_password_rejects_sos_support_session():
    user = _fake_user()
    with patch("accounts.views.signup._is_sos_access_session", return_value=True):
        response = _post(
            user,
            {
                "current_password": "OldPassword1!",
                "new_password": "NewPassword2!",
                "repeat_password": "NewPassword2!",
            },
            auth_header="Bearer sos-token",
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert "support session" in response.data["message"].lower()


@pytest.mark.unit
def test_change_password_rate_limits_excess_wrong_attempts():
    user = _fake_user()
    fake_cache = MagicMock()
    fake_cache.get.return_value = CHANGE_PASSWORD_MAX_ATTEMPTS
    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
    ):
        response = _post(
            user,
            {
                "current_password": "WrongPassword1!",
                "new_password": "NewPassword2!",
                "repeat_password": "NewPassword2!",
            },
        )

    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert response.data["result"]["error_code"] == "CHANGE_PASSWORD_RATE_LIMITED"


@pytest.mark.unit
def test_change_password_rejects_wrong_current_password_and_records_attempt():
    user = _fake_user(raw_password="RealPassword1!")
    fake_cache = MagicMock()
    fake_cache.get.return_value = 0
    locked_qs = MagicMock()
    locked_qs.get.return_value = user
    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
        patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
        patch(
            "accounts.views.signup.User.objects.select_for_update",
            return_value=locked_qs,
        ),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
    ):
        response = _post(
            user,
            {
                "current_password": "WrongPassword1!",
                "new_password": "NewPassword2!",
                "repeat_password": "NewPassword2!",
            },
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "Current password is incorrect."
    fake_cache.incr.assert_called_once()
    user.save.assert_not_called()


@pytest.mark.unit
def test_change_password_rejects_sso_only_account():
    user = _fake_user()
    fake_cache = MagicMock()
    fake_cache.get.return_value = 0
    locked_qs = MagicMock()
    locked_qs.get.return_value = user
    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
        patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
        patch(
            "accounts.views.signup.User.objects.select_for_update",
            return_value=locked_qs,
        ),
        patch("accounts.views.signup._signs_in_with_sso", return_value=True),
    ):
        response = _post(
            user,
            {
                "current_password": "OldPassword1!",
                "new_password": "NewPassword2!",
                "repeat_password": "NewPassword2!",
            },
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    user.save.assert_not_called()


@pytest.mark.unit
def test_change_password_tells_an_account_without_one_how_to_set_it():
    user = _fake_user(usable_password=False)
    fake_cache = MagicMock()
    fake_cache.get.return_value = 0
    locked_qs = MagicMock()
    locked_qs.get.return_value = user
    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
        patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
        patch(
            "accounts.views.signup.User.objects.select_for_update",
            return_value=locked_qs,
        ),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
    ):
        response = _post(
            user,
            {
                "current_password": "Anything1!",
                "new_password": "NewPassword2!",
                "repeat_password": "NewPassword2!",
            },
        )

    # The session alone sets no first password; the answer names what does.
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert "no password yet" in response.data["message"]
    assert "Reset Password" in response.data["message"]
    user.save.assert_not_called()


@pytest.mark.unit
def test_change_password_rejects_weak_and_reused_password():
    user = _fake_user(raw_password="OldPassword1!")
    fake_cache = MagicMock()
    fake_cache.get.return_value = 0
    locked_qs = MagicMock()
    locked_qs.get.return_value = user

    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
        patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
        patch(
            "accounts.views.signup.User.objects.select_for_update",
            return_value=locked_qs,
        ),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
        patch(
            "accounts.views.signup.validate_password",
            side_effect=ValidationError(["Password is too short."]),
        ),
    ):
        weak_resp = _post(
            user,
            {
                "current_password": "OldPassword1!",
                "new_password": "short",
                "repeat_password": "short",
            },
        )

    assert weak_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "too short" in weak_resp.data["message"]

    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
        patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
        patch(
            "accounts.views.signup.User.objects.select_for_update",
            return_value=locked_qs,
        ),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
        patch("accounts.views.signup.validate_password"),
    ):
        reused_resp = _post(
            user,
            {
                "current_password": "OldPassword1!",
                "new_password": "OldPassword1!",
                "repeat_password": "OldPassword1!",
            },
        )

    assert reused_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "same as the old password" in reused_resp.data["message"]


@pytest.mark.unit
def test_change_password_updates_hash_retires_old_sessions_and_mints_new_pair():
    user = _fake_user(raw_password="OldPassword1!")
    old_hash = user.password
    fake_cache = MagicMock()
    fake_cache.get.return_value = 0
    locked_qs = MagicMock()
    locked_qs.get.return_value = user

    refresh_qs = MagicMock()
    refresh_qs.values_list.return_value = ["ref-1"]
    access_qs = MagicMock()
    access_qs.values_list.return_value = ["acc-1"]
    update_qs = MagicMock()

    filter_calls = [refresh_qs, update_qs, access_qs, update_qs]

    with (
        patch("accounts.views.signup._is_sos_access_session", return_value=False),
        patch("accounts.views.signup.cache", fake_cache),
        patch("accounts.views.signup.transaction.atomic", return_value=nullcontext()),
        patch("accounts.views.signup.transaction.on_commit") as on_commit,
        patch(
            "accounts.views.signup.User.objects.select_for_update",
            return_value=locked_qs,
        ),
        patch("accounts.views.signup._signs_in_with_sso", return_value=False),
        patch("accounts.views.signup.validate_password"),
        patch("accounts.views.signup.invalidate_challenges") as invalidate_challenges,
        patch("accounts.views.signup.clear_account_limits") as clear_limits,
        patch(
            "accounts.views.signup.AuthToken.objects.filter",
            side_effect=filter_calls,
        ),
        patch(
            "accounts.views.signup.issue_tokens",
            return_value={"access": "new-access-jwt", "refresh": "new-refresh-jwt"},
        ) as issue_tokens,
        patch("sockets.membership.revalidate_user_sockets") as revalidate_sockets,
    ):
        response = _post(
            user,
            {
                "current_password": "OldPassword1!",
                "new_password": "BrandNewPassword9!",
                "repeat_password": "BrandNewPassword9!",
            },
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] is True
    assert response.data["result"] == {
        "message": "Password changed successfully.",
        "access": "new-access-jwt",
        "refresh": "new-refresh-jwt",
    }
    assert user.password != old_hash
    user.save.assert_called_once_with(update_fields=["password"])
    issue_tokens.assert_called_once_with(user, accept_invites=False, interactive=True)
    assert invalidate_challenges.call_count == 2
    clear_limits.assert_called_once_with(user)
    on_commit.assert_called_once()
    # The other sessions' open sockets close with their tokens.
    revalidate_sockets.assert_called_once_with(user.pk)
    fake_cache.delete.assert_any_call("refresh_token_ref-1")
    fake_cache.delete.assert_any_call("access_token_acc-1")
