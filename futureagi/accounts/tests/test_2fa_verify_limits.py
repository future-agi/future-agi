"""Second-factor verification limits: per challenge and per account."""

import json
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
import pytest
from django.core.cache import cache
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import PASSWORD_RESET_PURPOSE, AuthToken, AuthTokenType
from accounts.services import two_factor_challenge
from accounts.services.recovery_service import generate_recovery_codes
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.services.two_factor_challenge import (
    MAX_ATTEMPTS,
    create_challenge,
    validate_challenge,
)
from accounts.tests.test_webauthn_input import credential_envelope

FIFTEEN_MINUTES = 15 * 60
ONE_DAY = 24 * 60 * 60


@pytest.fixture(autouse=True)
def _empty_cache():
    cache.clear()
    yield
    cache.clear()


def _account(user_id=None):
    return SimpleNamespace(id=user_id or uuid.uuid4(), email="synthetic@example.com")


def _attempt(account):
    """One verification attempt on a new challenge; True when it may go on."""
    return validate_challenge(create_challenge(account, ["totp"])) is not None


def _start_new_short_window(account):
    # Stands in for fifteen minutes passing.
    cache.delete(f"2fa_rate:{account.id}:{FIFTEEN_MINUTES}")


class _ReadTogether:
    """The cache, except that every reader of one challenge waits until all of
    them have read it, so no attempt is counted before every attempt has read."""

    def __init__(self, key, parties):
        self.key = key
        self.barrier = threading.Barrier(parties, timeout=10)

    def __getattr__(self, name):
        return getattr(cache, name)

    def get(self, key, *args, **kwargs):
        value = cache.get(key, *args, **kwargs)
        if key == self.key:
            self.barrier.wait()
        return value


@pytest.mark.unit
def test_concurrent_attempts_on_one_challenge_get_only_the_allowed_number():
    challenge_id = create_challenge(_account(), ["totp"])
    together = _ReadTogether(f"2fa_challenge:{challenge_id}", 20)
    passed = []

    def attempt():
        if validate_challenge(challenge_id) is not None:
            passed.append(1)

    with patch.object(two_factor_challenge, "cache", together):
        threads = [threading.Thread(target=attempt) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert len(passed) == MAX_ATTEMPTS
    assert validate_challenge(challenge_id) is None


@pytest.mark.unit
def test_an_account_gets_fifteen_attempts_in_fifteen_minutes_across_challenges():
    account = _account()
    results = [_attempt(account) for _ in range(20)]
    assert results == [True] * 15 + [False] * 5


@pytest.mark.unit
def test_an_account_gets_fifty_attempts_in_a_day():
    account = _account()
    passed = 0
    for _ in range(4):
        _start_new_short_window(account)
        passed += sum(_attempt(account) for _ in range(15))
    assert passed == 50
    _start_new_short_window(account)
    assert _attempt(account) is False


@pytest.mark.unit
def test_limits_are_per_account():
    first, second = _account(), _account()
    for _ in range(15):
        _attempt(first)
    assert _attempt(first) is False
    assert _attempt(second) is True


@pytest.mark.unit
def test_a_read_only_check_counts_nothing():
    account = _account()
    challenge_id = create_challenge(account, ["totp"])
    for _ in range(MAX_ATTEMPTS + 2):
        assert validate_challenge(challenge_id, count_attempt=False) is not None
    assert cache.get(f"2fa_challenge_attempts:{challenge_id}") is None
    assert cache.get(f"2fa_rate:{account.id}:{FIFTEEN_MINUTES}") is None


@pytest.mark.unit
def test_a_read_only_check_sees_a_used_up_challenge():
    challenge_id = create_challenge(_account(), ["totp"])
    for _ in range(MAX_ATTEMPTS):
        assert validate_challenge(challenge_id) is not None
    assert validate_challenge(challenge_id, count_attempt=False) is None


@pytest.mark.unit
def test_a_counter_that_expires_mid_count_starts_a_new_window(monkeypatch):
    real_incr = cache.incr
    calls = []

    def incr_once_missing(key, *args, **kwargs):
        calls.append(key)
        if len(calls) == 1:
            cache.delete(key)
        return real_incr(key, *args, **kwargs)

    monkeypatch.setattr(two_factor_challenge.cache, "incr", incr_once_missing)
    assert two_factor_challenge._count("2fa_rate:synthetic:900", 900) == 1


@pytest.mark.django_db
def test_a_completed_password_reset_clears_the_account_limits(api_client, user):
    for _ in range(15):
        _attempt(user)
    assert _attempt(user) is False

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
    response = api_client.post(
        f"/accounts/password-reset-confirm/{uidb64}/{reset_token}/",
        {"new_password": new_password, "repeat_password": new_password},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content

    assert cache.get(f"2fa_rate:{user.id}:{FIFTEEN_MINUTES}") is None
    assert cache.get(f"2fa_rate:{user.id}:{ONE_DAY}") is None
    assert _attempt(user) is True


def _complete_a_password_reset(api_client, user) -> None:
    reset_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    payload: dict[str, str] = {
        "user_id": str(user.id),
        "id": str(reset_row.id),
        "purpose": PASSWORD_RESET_PURPOSE,
    }
    reset_token: str = generate_encrypted_message(payload)
    uidb64: str = urlsafe_base64_encode(force_bytes(user.pk))
    chosen: str = "Reset-Synthetic-Pass-6402!"
    response = api_client.post(
        f"/accounts/password-reset-confirm/{uidb64}/{reset_token}/",
        {"new_password": chosen, "repeat_password": chosen},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content


@pytest.mark.django_db
def test_a_completed_password_reset_ends_open_challenges(api_client, user):
    opened_before: str = create_challenge(user, ["totp"])
    assert validate_challenge(opened_before, count_attempt=False) is not None

    _complete_a_password_reset(api_client, user)

    assert validate_challenge(opened_before, count_attempt=False) is None
    assert validate_challenge(opened_before) is None
    opened_after: str = create_challenge(user, ["totp"])
    assert validate_challenge(opened_after) is not None


@pytest.mark.django_db
def test_a_reset_whose_challenge_mark_cannot_be_written_changes_nothing(
    api_client, user
):
    reset_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    payload: dict[str, str] = {
        "user_id": str(user.id),
        "id": str(reset_row.id),
        "purpose": PASSWORD_RESET_PURPOSE,
    }
    reset_token: str = generate_encrypted_message(payload)
    uidb64: str = urlsafe_base64_encode(force_bytes(user.pk))
    chosen: str = "Reset-Synthetic-Pass-7513!"
    old_hash: str = user.password
    session = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.REFRESH.value,
        is_active=True,
        last_used_at=timezone.now(),
    )

    with patch(
        "accounts.views.signup.invalidate_challenges",
        side_effect=ConnectionError("down"),
    ) as mark:
        response = api_client.post(
            f"/accounts/password-reset-confirm/{uidb64}/{reset_token}/",
            {"new_password": chosen, "repeat_password": chosen},
            format="json",
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    mark.assert_called_once()
    user.refresh_from_db()
    reset_row.refresh_from_db()
    session.refresh_from_db()
    assert user.password == old_hash
    assert reset_row.is_active is True
    assert session.is_active is True
    assert cache.get(two_factor_challenge._invalid_before_key(user.id)) is None


@pytest.mark.django_db
def test_a_password_reset_ends_only_that_accounts_challenges(api_client, user):
    other = _account()
    others_challenge: str = create_challenge(other, ["totp"])

    _complete_a_password_reset(api_client, user)

    assert validate_challenge(others_challenge) is not None


@pytest.mark.django_db
def test_a_sign_in_waiting_for_its_second_factor_cannot_finish_after_a_reset(
    api_client, user
):
    _device, _uri, secret = create_totp_device(user)
    confirm_totp_device(user, pyotp.TOTP(secret).now())
    # The old password was accepted and the second factor is still pending.
    waiting: str = create_challenge(user, ["totp"])

    _complete_a_password_reset(api_client, user)

    response = api_client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": waiting, "code": pyotp.TOTP(secret).now()},
        format="json",
    )
    _refused(response)
    assert "Invalid or expired verification session." in response.content.decode()


def _use_up_account_window(user):
    for _ in range(15):
        assert _attempt(user)


def _refused(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "access" not in response.json()


@pytest.mark.django_db
def test_totp_verification_holds_the_account_limit(api_client, user):
    _device, _uri, secret = create_totp_device(user)
    totp = pyotp.TOTP(secret)
    confirm_totp_device(user, totp.at(timezone.now() - timedelta(seconds=30)))
    _use_up_account_window(user)

    # A correct code: only the limit can refuse it.
    response = api_client.post(
        "/accounts/2fa/verify/totp/",
        {
            "challenge_token": create_challenge(user, ["totp"]),
            "code": totp.now(),
        },
        format="json",
    )
    _refused(response)


@pytest.mark.django_db
def test_recovery_code_verification_holds_the_account_limit(api_client, user):
    codes = generate_recovery_codes(user)
    _use_up_account_window(user)

    # A correct, unused code: only the limit can refuse it.
    response = api_client.post(
        "/accounts/2fa/verify/recovery/",
        {"challenge_token": create_challenge(user, ["recovery"]), "code": codes[0]},
        format="json",
    )
    _refused(response)


def _passkey_verify(api_client, user):
    """A passkey verification that passes every check but the limits."""
    session_id = "limit-test-session"
    cache.set(
        f"webauthn_auth_challenge:{session_id}",
        json.dumps({"challenge": "dGVzdA", "user_id": str(user.id)}),
        timeout=120,
    )
    with patch(
        "accounts.views.two_factor_views.verify_authentication"
    ) as verify_authentication:
        response = api_client.post(
            "/accounts/2fa/verify/passkey/",
            {
                "challenge_token": create_challenge(user, ["passkey"]),
                "credential": credential_envelope(),
                "session_id": session_id,
            },
            format="json",
        )
    return response, verify_authentication


@pytest.mark.django_db
def test_passkey_verification_succeeds_within_the_account_limit(api_client, user):
    response, verify_authentication = _passkey_verify(api_client, user)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert "access" in response.json()
    verify_authentication.assert_called_once()


@pytest.mark.django_db
def test_passkey_verification_holds_the_account_limit(api_client, user):
    _use_up_account_window(user)

    response, verify_authentication = _passkey_verify(api_client, user)

    _refused(response)
    assert "Invalid or expired verification session." in response.content.decode()
    verify_authentication.assert_not_called()
