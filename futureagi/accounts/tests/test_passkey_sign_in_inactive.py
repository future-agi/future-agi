"""A passkey whose account has been deactivated signs no one in.

The assertion itself checks out, but the account does not: passwordless sign-in
and the passkey step after the password both answer exactly as they answer a
failed assertion, issue no tokens, and leave the passkey's sign count and last
use unchanged.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.user import User
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.services.two_factor_challenge import create_challenge

pytestmark = pytest.mark.django_db

SIGN_IN_URL = "/accounts/passkey/authenticate/verify/"
SECOND_STEP_URL = "/accounts/2fa/verify/passkey/"
FAILED = "Passkey verification failed."
CREDENTIAL_ID = "synthetic-passkey-id"
# base64url of b"synthetic-public-key" and b"synthetic-challenge".
PUBLIC_KEY = "c3ludGhldGljLXB1YmxpYy1rZXk"
CHALLENGE = "c3ludGhldGljLWNoYWxsZW5nZQ"
VERIFY = "accounts.services.webauthn_service.verify_authentication_response"
ISSUE_TOKENS = {
    "sign_in": "accounts.views.webauthn_views.issue_tokens",
    "second_step": "accounts.views.two_factor_views.issue_tokens",
}
PATHS = pytest.mark.parametrize("path", sorted(ISSUE_TOKENS))


@dataclass
class _Verified:
    new_sign_count: int = 7


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _set_active(user, active):
    User.objects.filter(pk=user.pk).update(is_active=active)


def _passkey(user):
    return WebAuthnCredential.objects.create(
        user=user,
        name="Synthetic passkey",
        credential_id=CREDENTIAL_ID,
        public_key=PUBLIC_KEY,
        sign_count=3,
        aaguid="00000000-0000-0000-0000-000000000000",
        last_used_at=timezone.now() - timedelta(days=2),
    )


def _assertion():
    return {
        "id": CREDENTIAL_ID,
        "rawId": CREDENTIAL_ID,
        "type": "public-key",
        "response": {
            "authenticatorData": "dGVzdA",
            "clientDataJSON": "dGVzdA",
            "signature": "dGVzdA",
        },
    }


def _stored_challenge(user_id):
    """A fresh WebAuthn challenge, as the options endpoints store one."""
    session_id = str(uuid.uuid4())
    cache.set(
        f"webauthn_auth_challenge:{session_id}",
        json.dumps({"challenge": CHALLENGE, "user_id": user_id}),
        timeout=120,
    )
    return session_id


def _send(path, user):
    if path == "sign_in":
        body = {"session_id": _stored_challenge(None), "credential": _assertion()}
        return APIClient().post(SIGN_IN_URL, body, format="json")
    body = {
        "challenge_token": create_challenge(user, ["passkey"]),
        "session_id": _stored_challenge(str(user.id)),
        "credential": _assertion(),
    }
    return APIClient().post(SECOND_STEP_URL, body, format="json")


@PATHS
def test_a_deactivated_account_is_refused_like_a_failed_assertion(user, path):
    passkey = _passkey(user)
    before = (passkey.sign_count, passkey.last_used_at)

    with (
        patch(VERIFY, side_effect=ValueError("synthetic bad signature")),
        patch(ISSUE_TOKENS[path]) as issue,
    ):
        failed = _send(path, user)
    issue.assert_not_called()
    assert failed.status_code == 400

    _set_active(user, False)
    with (
        patch(VERIFY, return_value=_Verified()) as verify,
        patch(ISSUE_TOKENS[path]) as issue,
    ):
        refused = _send(path, user)

    # The assertion was checked and passed; the account is what refused it.
    verify.assert_called_once()
    issue.assert_not_called()
    assert refused.status_code == 400
    assert refused.json()["message"] == FAILED
    assert "access" not in refused.json()
    assert "refresh" not in refused.json()
    assert refused.content == failed.content
    passkey.refresh_from_db()
    assert (passkey.sign_count, passkey.last_used_at) == before


@PATHS
def test_the_same_passkey_signs_in_once_the_account_is_active(user, path):
    passkey = _passkey(user)
    _set_active(user, False)
    with patch(VERIFY, return_value=_Verified()):
        assert _send(path, user).status_code == 400

    _set_active(user, True)
    with patch(VERIFY, return_value=_Verified()):
        issued = _send(path, user)

    assert issued.status_code == 200, issued.json()
    assert issued.json()["access"]
    assert issued.json()["refresh"]
    passkey.refresh_from_db()
    assert passkey.sign_count == _Verified.new_sign_count
    assert passkey.last_used_at > timezone.now() - timedelta(minutes=5)
