"""Rows stored while Distributed Compose supplied the SECRET_KEY stay readable
once the install runs on its own generated key; sessions do not carry over."""

from datetime import timedelta
from unittest.mock import patch

import pyotp
import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import (
    decrypt_message,
    decrypt_stored_message,
    generate_encrypted_message,
)
from accounts.services.totp_service import (
    confirm_totp_device,
    create_totp_device,
    verify_totp_code,
)
from tfc.utils.compose_secrets import FORMER_COMPOSE_SECRET_KEY

GENERATED_KEY = "5f" * 32


@pytest.mark.django_db
def test_an_authenticator_set_up_before_the_generated_key_still_works(user, settings):
    cache.clear()
    settings.SECRET_KEY = FORMER_COMPOSE_SECRET_KEY
    _, _, secret = create_totp_device(user)
    now = timezone.now()
    totp = pyotp.TOTP(secret)
    with patch("accounts.services.totp_service.timezone.now", return_value=now):
        assert confirm_totp_device(user, totp.at(now - timedelta(seconds=30)))

    settings.SECRET_KEY = GENERATED_KEY
    with patch("accounts.services.totp_service.timezone.now", return_value=now):
        assert verify_totp_code(user, totp.at(now))


@pytest.mark.django_db
def test_a_half_finished_authenticator_setup_can_be_confirmed(user, settings):
    settings.SECRET_KEY = FORMER_COMPOSE_SECRET_KEY
    _, _, secret = create_totp_device(user)

    settings.SECRET_KEY = GENERATED_KEY
    assert confirm_totp_device(user, pyotp.TOTP(secret).now())


def test_a_session_token_is_read_under_the_current_key_only(settings):
    settings.SECRET_KEY = FORMER_COMPOSE_SECRET_KEY
    token = generate_encrypted_message({"id": "session"})
    assert decrypt_message(token) == {"id": "session"}

    settings.SECRET_KEY = GENERATED_KEY
    with pytest.raises(AuthenticationFailed):
        decrypt_message(token)


def test_a_stored_message_under_any_other_key_is_refused(settings):
    settings.SECRET_KEY = "a key this install never had"
    stored = generate_encrypted_message({"secret": "ABC"})

    settings.SECRET_KEY = GENERATED_KEY
    with pytest.raises(AuthenticationFailed):
        decrypt_stored_message(stored)
