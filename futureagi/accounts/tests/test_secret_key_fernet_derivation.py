"""SECRET_KEY-derived Fernet keys work on cryptography releases that accept
only the url-safe base64 alphabet, and tokens minted before the switch still
decrypt."""

import base64
import hashlib
import json
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet, InvalidToken
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import decrypt_message, generate_encrypted_message
from mcp_server.oauth_utils import _get_fernet

# The standard-alphabet key derived from this SECRET_KEY contains "/", which
# cryptography>=50 rejects. The url-safe form encodes the same 32 key bytes.
LEGACY_SECRET_KEY = "legacy-secret-key-1"

# Minted with cryptography 46.0.5 and the former derivation,
# Fernet(base64.b64encode(hashlib.sha256(LEGACY_SECRET_KEY).digest())).
LEGACY_TOKEN = (
    "gAAAAABrI8HFIwEcp6gC2xbNWAKVB7or62SuZgbkAkPTO_si7pdKnvaua9tA0t9je0pu"
    "ipHNv0CKT_LBF7VBHuHSp2KAx3C2gQte-qh7eoSf1p--rHAUpIWOvcV-JXUskQKq-PV7"
    "9Rb3jXslOC_0BGe3_wX3OEvWl3ngK7CDWyr2ixE7JT7W9wE="
)
LEGACY_EXPIRES_AT = datetime(2030, 1, 1, tzinfo=UTC)
LEGACY_PAYLOAD = {"expires_at": LEGACY_EXPIRES_AT, "user_id": "legacy-user"}


def _standard_alphabet_key(secret_key: str) -> bytes:
    return base64.b64encode(hashlib.sha256(secret_key.encode()).digest())


def test_fixture_secret_derives_a_key_outside_the_url_safe_alphabet():
    legacy_key = _standard_alphabet_key(LEGACY_SECRET_KEY)
    assert b"+" in legacy_key or b"/" in legacy_key


def test_installed_cryptography_rejects_the_standard_alphabet_key():
    with pytest.raises(ValueError):
        Fernet(_standard_alphabet_key(LEGACY_SECRET_KEY))


@pytest.mark.parametrize(
    "secret_key",
    [LEGACY_SECRET_KEY, LEGACY_SECRET_KEY.encode()],
    ids=["str", "bytes"],
)
def test_encrypted_message_round_trips(settings, secret_key):
    settings.SECRET_KEY = secret_key
    token = generate_encrypted_message(
        {"user_id": "u-1", "expires_at": LEGACY_EXPIRES_AT}
    )

    assert decrypt_message(token) == {"user_id": "u-1", "expires_at": LEGACY_EXPIRES_AT}


def test_token_minted_with_previous_derivation_still_decrypts(settings):
    settings.SECRET_KEY = LEGACY_SECRET_KEY

    assert decrypt_message(LEGACY_TOKEN) == LEGACY_PAYLOAD


def test_mcp_oauth_fernet_round_trips_and_reads_legacy_token(settings):
    settings.SECRET_KEY = LEGACY_SECRET_KEY
    fernet = _get_fernet()

    assert fernet.decrypt(fernet.encrypt(b"oauth-state")) == b"oauth-state"
    assert json.loads(fernet.decrypt(LEGACY_TOKEN.encode())) == {
        "expires_at": "2030-01-01T00:00:00+00:00",
        "user_id": "legacy-user",
    }


def test_token_from_another_secret_key_fails_cleanly(settings):
    settings.SECRET_KEY = "another-secret-key"

    with pytest.raises(AuthenticationFailed, match="Invalid token encryption"):
        decrypt_message(LEGACY_TOKEN)
    with pytest.raises(InvalidToken):
        _get_fernet().decrypt(LEGACY_TOKEN.encode())


@pytest.mark.parametrize(
    "token",
    ["", "not-a-fernet-token", LEGACY_TOKEN[:-8]],
    ids=["empty", "garbage", "truncated"],
)
def test_malformed_token_fails_cleanly(settings, token):
    settings.SECRET_KEY = LEGACY_SECRET_KEY

    with pytest.raises(AuthenticationFailed):
        decrypt_message(token)
