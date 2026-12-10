"""Connector OAuth tokens and client secrets are encrypted at rest."""

import base64

import pytest
from django.test import override_settings

from ee.falcon_ai import oauth_client

PLAIN = "synthetic-token-value"
KEY_ONE = base64.urlsafe_b64encode(b"1" * 32).decode()
KEY_TWO = base64.urlsafe_b64encode(b"2" * 32).decode()


@pytest.fixture(autouse=True)
def integration_key(monkeypatch):
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", KEY_ONE)
    with override_settings(INTEGRATION_ENCRYPTION_KEY=KEY_ONE):
        yield


def test_a_key_made_by_settings_is_not_used_to_encrypt(monkeypatch):
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY")
    stored = oauth_client._encode_token(PLAIN)
    assert not stored.startswith(oauth_client.ENCRYPTED_PREFIX)
    assert stored == base64.b64encode(PLAIN.encode()).decode()
    assert oauth_client._decode_token(stored) == PLAIN


def test_encoded_token_is_not_plaintext_or_base64():
    stored = oauth_client._encode_token(PLAIN)
    assert stored.startswith(oauth_client.ENCRYPTED_PREFIX)
    assert PLAIN not in stored
    assert base64.b64encode(PLAIN.encode()).decode() not in stored


def test_encoded_token_round_trips():
    assert oauth_client._decode_token(oauth_client._encode_token(PLAIN)) == PLAIN


def test_empty_values_stay_empty():
    assert oauth_client._encode_token("") == ""
    assert oauth_client._decode_token("") == ""


def test_legacy_base64_value_is_still_read():
    legacy = base64.b64encode(PLAIN.encode()).decode()
    assert oauth_client._decode_token(legacy) == PLAIN


def test_value_encrypted_under_another_key_reads_as_no_token():
    stored = oauth_client._encode_token(PLAIN)
    with override_settings(INTEGRATION_ENCRYPTION_KEY=KEY_TWO):
        assert oauth_client._decode_token(stored) == ""


def test_value_read_without_a_key_reads_as_no_token():
    stored = oauth_client._encode_token(PLAIN)
    with override_settings(INTEGRATION_ENCRYPTION_KEY=""):
        assert oauth_client._decode_token(stored) == ""


def test_corrupt_encrypted_value_reads_as_no_token():
    stored = oauth_client.ENCRYPTED_PREFIX + "not-a-valid-token"
    assert oauth_client._decode_token(stored) == ""
