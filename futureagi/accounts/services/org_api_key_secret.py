"""Seal and verify OrgApiKey.secret_key values at rest.

New and updated secret keys are encrypted as ``enc::`` Fernet tokens via
``CredentialManager`` alongside a salted SHA-256 verifier (``secret_key_hash``)
shared with fi-collector's PostgreSQL key check. Legacy plaintext rows without
the ciphertext prefix remain readable and authenticable during rolling deploys
without rotating existing credentials.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, overload

import structlog
from django.db import models

logger = structlog.get_logger(__name__)

ENCRYPTED_SECRET_PREFIX = "enc::"
SECRET_HASH_PREFIX = "s256$"
_HASH_DOMAIN = b"futureagi:orgapikey:v1:"
_HEX_DIGITS = frozenset("0123456789abcdef")
_UNSEAL_ERRORS = (
    ValueError,
    TypeError,
    AttributeError,
    UnicodeEncodeError,
    UnicodeDecodeError,
)


def is_encrypted_secret(value: Any) -> bool:
    """Return True when ``value`` holds the ``enc::`` ciphertext prefix."""
    return isinstance(value, str) and value.startswith(ENCRYPTED_SECRET_PREFIX)


def _decrypt_token_payload(value: str) -> str:
    from integrations.services.credentials import CredentialManager

    raw_token = value[len(ENCRYPTED_SECRET_PREFIX) :]
    if not raw_token:
        raise ValueError("Empty encrypted token payload")
    payload = CredentialManager.decrypt(raw_token.encode("utf-8"))
    raw = payload.get("v") if isinstance(payload, dict) else None
    if not isinstance(raw, str):
        raise ValueError("Missing secret payload")
    return raw


@overload
def encrypt_secret_key(value: None) -> None: ...


@overload
def encrypt_secret_key(value: str) -> str: ...


def encrypt_secret_key(value: str | None) -> str | None:
    """Encrypt a plaintext API secret into an idempotent ``enc::`` Fernet token."""
    if not isinstance(value, str) or not value or is_encrypted_secret(value):
        return value
    from integrations.services.credentials import CredentialManager

    blob = CredentialManager.encrypt({"v": value})
    token = blob.decode("utf-8") if isinstance(blob, bytes) else str(blob)
    return f"{ENCRYPTED_SECRET_PREFIX}{token}"


@overload
def decrypt_secret_key(value: None) -> None: ...


@overload
def decrypt_secret_key(value: str) -> str: ...


def decrypt_secret_key(value: str | None) -> str | None:
    """Decrypt an ``enc::`` API secret; legacy plaintext passes through unchanged."""
    if value is None or not is_encrypted_secret(value):
        return value
    try:
        return _decrypt_token_payload(value)
    except _UNSEAL_ERRORS:
        logger.warning("org_api_key_secret_decrypt_failed")
        return value


def unseal_secret_key(value: Any) -> str | None:
    """Return usable plaintext from plaintext or ``enc::`` ciphertext, else None."""
    if not isinstance(value, str) or not value:
        return None
    if not is_encrypted_secret(value):
        return value
    try:
        return _decrypt_token_payload(value) or None
    except _UNSEAL_ERRORS:
        logger.warning("org_api_key_secret_unseal_failed")
        return None


def hash_org_api_secret(secret: str) -> str:
    """Compute a domain-separated salted SHA-256 verifier for ``secret``."""
    salt = secrets.token_hex(16)
    digest = hashlib.sha256(
        _HASH_DOMAIN + salt.encode("ascii") + b":" + secret.encode("utf-8")
    ).hexdigest()
    return f"{SECRET_HASH_PREFIX}{salt}${digest}"


def compute_secret_hash_for_value(value: Any) -> str | None:
    """Derive ``secret_key_hash`` from a plaintext or decryptable secret value."""
    plaintext = unseal_secret_key(value)
    return hash_org_api_secret(plaintext) if plaintext else None


def sync_secret_key_hash(org_api_key: Any) -> None:
    """Keep ``secret_key_hash`` synchronized with ``secret_key`` when writable."""
    secret_value = getattr(org_api_key, "secret_key", None)
    existing_hash = getattr(org_api_key, "secret_key_hash", None)
    plain_secret = unseal_secret_key(secret_value)
    if plain_secret is not None:
        if not verify_org_api_secret_hash(existing_hash, plain_secret):
            org_api_key.secret_key_hash = hash_org_api_secret(plain_secret)
    elif not is_encrypted_secret(secret_value):
        org_api_key.secret_key_hash = None


def _is_lower_hex(value: str, expected_len: int) -> bool:
    return len(value) == expected_len and all(ch in _HEX_DIGITS for ch in value)


def verify_org_api_secret_hash(stored_hash: Any, presented: str) -> bool:
    """Constant-time check of ``presented`` against a ``s256$<salt>$<hex>`` hash."""
    if (
        not isinstance(stored_hash, str)
        or not isinstance(presented, str)
        or not presented
    ):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "s256":
        return False
    salt, expected = parts[1], parts[2]
    if not _is_lower_hex(salt, 32) or not _is_lower_hex(expected, 64):
        return False
    candidate = hashlib.sha256(
        _HASH_DOMAIN + salt.encode("ascii") + b":" + presented.encode("utf-8")
    ).hexdigest()
    return hmac.compare_digest(candidate.encode("ascii"), expected.encode("ascii"))


def verify_org_api_key_secret(org_api_key: Any, presented_secret: str) -> bool:
    """Verify ``presented_secret`` against a sealed or legacy plaintext OrgApiKey."""
    if not isinstance(presented_secret, str) or not presented_secret:
        return False
    stored_hash = getattr(org_api_key, "secret_key_hash", None)
    if stored_hash:
        return verify_org_api_secret_hash(stored_hash, presented_secret)
    stored_secret = getattr(org_api_key, "secret_key", None)
    if (
        not isinstance(stored_secret, str)
        or not stored_secret
        or is_encrypted_secret(stored_secret)
    ):
        return False
    return hmac.compare_digest(
        stored_secret.encode("utf-8"), presented_secret.encode("utf-8")
    )


def get_org_api_key_for_secret(queryset: Any, api_key: str, secret_key: str) -> Any:
    """Fetch an undeleted OrgApiKey by ``api_key`` and verify ``secret_key``."""
    org_api_key = queryset.get(api_key=api_key, deleted=False)
    if not verify_org_api_key_secret(org_api_key, secret_key):
        raise queryset.model.DoesNotExist
    return org_api_key


class SealedSecretKeyField(models.TextField):
    """Text column storing API secrets as ``enc::`` Fernet ciphertext."""

    def from_db_value(self, value, expression, connection):
        return decrypt_secret_key(value)

    def get_db_prep_value(self, value, connection, prepared=False):
        value = super().get_db_prep_value(value, connection, prepared)
        if not prepared:
            value = encrypt_secret_key(value)
        return value
