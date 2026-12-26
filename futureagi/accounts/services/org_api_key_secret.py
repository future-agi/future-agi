"""Seal, hash, and verify OrgApiKey.secret_key values at rest.

Builds directly on ``accounts.api_secrets`` for keyed HMAC-SHA256 verification
(``hmac-sha256$<pepper_id>$<hex>``) and display hints so Django and
``fi-collector`` share one verifier format and retired-pepper rotation scheme.
Recoverable secrets are encrypted as ``enc::`` Fernet tokens through
``CredentialManager`` only when a persistent encryption key and configured
pepper are active. Unconfigured/ephemeral installs keep readable legacy
plaintext (plus hash/hint when pepper is configured) instead of sealing under
a throwaway per-process key. Decrypt failures fail closed (returning ``None``,
never raw ciphertext).
"""

from __future__ import annotations

import hmac
import os
from typing import Any, overload

import structlog
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.db import models
from django.db.models.functions import Cast

from accounts import api_secrets
from integrations.services.credentials import (
    CredentialManager,
    EncryptionKeyNotConfigured,
)

logger = structlog.get_logger(__name__)

ENCRYPTED_SECRET_PREFIX = "enc::"
SECRET_HASH_PREFIX = f"{api_secrets.HASH_SCHEME}$"
_HEX_DIGITS = frozenset("0123456789abcdef")
_UNSEAL_ERRORS = (
    EncryptionKeyNotConfigured,
    InvalidToken,
    ValueError,
    TypeError,
    AttributeError,
    UnicodeEncodeError,
    UnicodeDecodeError,
)


def is_encrypted_secret(value: Any) -> bool:
    """Return True when ``value`` holds the ``enc::`` ciphertext prefix."""
    return isinstance(value, str) and value.startswith(ENCRYPTED_SECRET_PREFIX)


def is_ephemeral_encryption_key() -> bool:
    """Detect whether Django generated a throwaway per-process encryption key."""
    explicit = getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", None)
    if explicit is not None:
        return bool(explicit)
    if getattr(settings, "TESTING", False):
        return False
    env_type = (
        str(getattr(settings, "ENV_TYPE", os.environ.get("ENV_TYPE", "local")))
        .strip()
        .lower()
    )
    has_env_key = bool(
        os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
        or os.environ.get("INTEGRATION_ENCRYPTION_KEYS", "").strip()
    )
    return env_type == "local" and not has_env_key


def has_persistent_encryption_key() -> bool:
    """Return True if a valid non-ephemeral Fernet key is configured.

    Raises ``EncryptionKeyNotConfigured`` immediately when a key setting is
    supplied but malformed, so misconfiguration never degrades to plaintext.
    """
    if is_ephemeral_encryption_key():
        return False
    try:
        CredentialManager._get_fernet()
    except EncryptionKeyNotConfigured as exc:
        msg = str(exc)
        if "is not set" in msg or "ephemeral" in msg:
            return False
        raise
    return True


def require_persistent_encryption_key() -> None:
    """Require a valid non-ephemeral encryption key for explicit sealing."""
    if not has_persistent_encryption_key():
        raise EncryptionKeyNotConfigured(
            "OrgApiKey secret sealing requires a valid, persistent "
            "INTEGRATION_ENCRYPTION_KEY (refusing missing or ephemeral key)."
        )


def has_api_secret_pepper() -> bool:
    """Return True if an HMAC pepper is available for secret hashing.

    Raises ``ApiSecretConfigError`` immediately if ``FI_API_SECRET_PEPPER`` is
    configured with fewer than ``MIN_PEPPER_LENGTH`` characters.
    """
    try:
        api_secrets.peppers()
    except api_secrets.ApiSecretConfigError as exc:
        if "must be at least" in str(exc):
            raise
        return False
    return True


def can_seal_secrets() -> bool:
    """Return True when both a persistent Fernet key and pepper are configured."""
    persistent_key = has_persistent_encryption_key()
    has_pepper = has_api_secret_pepper()
    return persistent_key and has_pepper


def _decrypt_token_payload(value: str) -> str:
    raw_token = value[len(ENCRYPTED_SECRET_PREFIX) :]
    if not raw_token:
        raise ValueError("Empty encrypted token payload")
    payload = CredentialManager.decrypt(raw_token.encode("utf-8"))
    raw = payload.get("v") if isinstance(payload, dict) else None
    if not isinstance(raw, str):
        raise ValueError("Missing secret payload")
    return raw


@overload
def encrypt_secret_key(value: None, *, strict: bool = False) -> None: ...


@overload
def encrypt_secret_key(value: str, *, strict: bool = False) -> str: ...


def encrypt_secret_key(value: str | None, *, strict: bool = False) -> str | None:
    """Encrypt plaintext ``value`` into an ``enc::`` Fernet token.

    Never treats input starting with ``enc::`` as already encrypted (closing the
    client-supplied ciphertext decryption oracle). Never encrypts under an
    ephemeral per-process key: when ``strict`` is False and no persistent key or
    pepper is configured, readable plaintext is preserved (while ambiguous
    ``enc::`` literals are refused). When ``strict`` is True, missing/ephemeral
    key configuration raises ``EncryptionKeyNotConfigured`` or
    ``ApiSecretConfigError``.
    """
    if value is None or value == "":
        return value
    if not isinstance(value, str):
        raise TypeError("API secret must be a string")

    if strict:
        require_persistent_encryption_key()
        api_secrets.peppers()
        seal_active = True
    else:
        seal_active = can_seal_secrets()

    if not seal_active:
        if is_encrypted_secret(value):
            raise EncryptionKeyNotConfigured(
                "Refusing to store an enc:: literal without a persistent "
                "INTEGRATION_ENCRYPTION_KEY."
            )
        logger.warning("org_api_key_seal_skipped_unconfigured")
        return value

    blob = CredentialManager.encrypt({"v": value})
    token = blob.decode("utf-8") if isinstance(blob, bytes) else str(blob)
    return f"{ENCRYPTED_SECRET_PREFIX}{token}"


@overload
def decrypt_secret_key(value: None) -> None: ...


@overload
def decrypt_secret_key(value: str) -> str | None: ...


def decrypt_secret_key(value: str | None) -> str | None:
    """Decrypt an ``enc::`` API secret; fail closed (``None``) on failure.

    Legacy plaintext values without ``enc::`` pass through unchanged.
    """
    if value is None or not is_encrypted_secret(value):
        return value
    try:
        plain = _decrypt_token_payload(value)
        return plain if plain else None
    except _UNSEAL_ERRORS:
        logger.warning("org_api_key_secret_decrypt_failed")
        return None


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
    """Compute an ``hmac-sha256$<pepper_id>$<hex>`` verifier for ``secret``."""
    return api_secrets.hash_secret(secret)


def compute_secret_hash_for_value(value: Any) -> str | None:
    """Derive ``secret_key_hash`` from a plaintext or decryptable secret value."""
    plaintext = unseal_secret_key(value)
    if not plaintext:
        return None
    if not has_api_secret_pepper():
        return None
    return hash_org_api_secret(plaintext)


def secret_hint_for_value(value: Any) -> str | None:
    """Return the masked display hint for ``value`` when plaintext is known."""
    plaintext = unseal_secret_key(value)
    if not plaintext:
        return None
    return api_secrets.secret_hint(plaintext)


def sync_secret_key_hash_and_hint(org_api_key: Any) -> None:
    """Synchronize ``secret_key_hash`` and ``secret_key_hint`` with ``secret_key``."""
    secret_value = getattr(org_api_key, "secret_key", None)
    if secret_value is None:
        return
    plain_secret = (
        secret_value if isinstance(secret_value, str) and secret_value else None
    )
    if plain_secret is None:
        org_api_key.secret_key_hash = None
        org_api_key.secret_key_hint = None
        return

    org_api_key.secret_key_hint = api_secrets.secret_hint(plain_secret)
    if not has_api_secret_pepper():
        org_api_key.secret_key_hash = None
        return

    existing_hash = getattr(org_api_key, "secret_key_hash", None)
    verdict = (
        api_secrets.verify_secret(existing_hash, "", plain_secret)
        if existing_hash and _is_valid_hash_shape(existing_hash)
        else api_secrets.Verdict(False)
    )
    if not verdict.ok or verdict.needs_rehash:
        org_api_key.secret_key_hash = hash_org_api_secret(plain_secret)


def sync_secret_key_hash(org_api_key: Any) -> None:
    """Backward-compatible wrapper around ``sync_secret_key_hash_and_hint``."""
    sync_secret_key_hash_and_hint(org_api_key)


def _is_lower_hex(value: str, expected_len: int | None = None) -> bool:
    if expected_len is not None and len(value) != expected_len:
        return False
    return bool(value) and all(ch in _HEX_DIGITS for ch in value)


def _is_valid_hash_shape(stored_hash: Any) -> bool:
    if not isinstance(stored_hash, str) or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != api_secrets.HASH_SCHEME:
        return False
    pid, digest = parts[1], parts[2]
    return bool(pid) and _is_lower_hex(pid, 8) and _is_lower_hex(digest, 64)


def _dummy_hmac_work(presented: str) -> None:
    if isinstance(presented, str) and presented and has_api_secret_pepper():
        api_secrets.verify_secret("", "", presented)


def verify_org_api_secret_hash(stored_hash: Any, presented: str) -> bool:
    """Constant-time check of ``presented`` against ``hmac-sha256$<pid>$<hex>``."""
    if (
        not isinstance(stored_hash, str)
        or not isinstance(presented, str)
        or not presented
    ):
        return False
    if not _is_valid_hash_shape(stored_hash):
        _dummy_hmac_work(presented)
        return False
    if not has_api_secret_pepper():
        return False
    return api_secrets.verify_secret(stored_hash, "", presented).ok


def verify_org_api_key_secret(org_api_key: Any, presented_secret: str) -> bool:
    """Verify ``presented_secret`` against a sealed or legacy plaintext OrgApiKey."""
    if not isinstance(presented_secret, str) or not presented_secret:
        return False
    stored_hash = getattr(org_api_key, "secret_key_hash", None)
    if stored_hash:
        return verify_org_api_secret_hash(stored_hash, presented_secret)

    # Constant-work floor before legacy/fail-closed checks.
    _dummy_hmac_work(presented_secret)

    raw_secret = getattr(org_api_key, "_raw_secret_key", None)
    stored_secret = (
        raw_secret
        if raw_secret is not None
        else getattr(org_api_key, "secret_key", None)
    )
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
    try:
        org_api_key = queryset.annotate(
            _raw_secret_key=Cast("secret_key", models.TextField())
        ).get(api_key=api_key, deleted=False)
    except queryset.model.DoesNotExist:
        _dummy_hmac_work(secret_key)
        raise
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
