"""Regression tests verifying User.last_login is recorded on sign-in completion."""

import inspect
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens, record_last_login
from accounts.views.user import _finish_password_step
from saml2_auth import services as saml_services
from saml2_auth import views as saml_views


@pytest.mark.django_db
def test_issue_tokens_records_last_login(user):
    User.objects.filter(pk=user.pk).update(last_login=None)
    user.refresh_from_db()
    assert user.last_login is None

    before = timezone.now()
    with patch("accounts.services.token_service.cache.set"):
        issue_tokens(user, accept_invites=False)
    after = timezone.now()

    user.refresh_from_db()
    assert user.last_login is not None
    assert before <= user.last_login <= after


@pytest.mark.django_db
def test_password_step_records_last_login_only_when_signin_completes(user):
    User.objects.filter(pk=user.pk).update(last_login=None)
    device = UserTOTPDevice.objects.create(
        user=user, secret_encrypted="synthetic-secret", confirmed=True
    )
    user.refresh_from_db()

    with patch(
        "accounts.services.two_factor_challenge.create_challenge",
        return_value="challenge-tok",
    ):
        challenge = _finish_password_step(user, remember_me=False)

    assert challenge["requires_two_factor"] is True
    user.refresh_from_db()
    assert user.last_login is None

    UserTOTPDevice.objects.filter(pk=device.pk).update(confirmed=False)
    user = User.objects.get(pk=user.pk)
    with patch("accounts.services.token_service.cache.set"):
        tokens = _finish_password_step(user, remember_me=False)

    assert "access" in tokens and "refresh" in tokens
    user.refresh_from_db()
    assert user.last_login is not None


@pytest.mark.django_db
def test_sos_session_does_not_modify_last_login(user):
    earlier = timezone.now() - timedelta(days=5)
    User.objects.filter(pk=user.pk).update(last_login=earlier)
    user.refresh_from_db()

    with patch("accounts.services.token_service.cache.set"):
        start_sos_session(user, source="test")

    user.refresh_from_db()
    assert user.last_login == earlier


@pytest.mark.django_db
def test_record_last_login_updates_db_and_instance(user):
    stamp = timezone.now() - timedelta(hours=2)
    returned = record_last_login(user, at=stamp)
    assert returned == stamp
    assert user.last_login == stamp
    user.refresh_from_db()
    assert user.last_login == stamp


def test_sso_and_oauth_sign_in_paths_call_record_last_login():
    """Every direct SSO/OAuth sign-in token mint calls record_last_login."""
    helper_src = inspect.getsource(saml_views._issue_oauth_access_token)
    assert "record_last_login(user_model)" in helper_src

    for view_cls in (
        saml_views.Auth0CallbackView,
        saml_views.GithubCallbackView,
        saml_views.MicrosoftCallbackView,
    ):
        view_src = inspect.getsource(view_cls)
        assert (
            "_issue_oauth_access_token(" in view_src
            or "record_last_login(user_model)" in view_src
        )

    services_src = Path(saml_services.__file__).read_text(encoding="utf-8")
    assert "record_last_login(user, at=now)" in services_src
