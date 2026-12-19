"""Per-endpoint signing secrets: encrypted at rest, HMAC-SHA256 over the raw body."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from integrations.services.credentials import CredentialManager

SECRET_PREFIX = "whsec_"
SIGNATURE_VERSION = "v1"


def new_secret() -> str:
    return SECRET_PREFIX + secrets.token_urlsafe(32)


def secret_hint(secret: str) -> str:
    return secret[-4:]


def encrypt_value(value: str) -> str:
    """Raise ValueError when the installation has no encryption key."""
    return CredentialManager.encrypt({"v": value}).decode("ascii")


def decrypt_value(ciphertext: str) -> str:
    """Raise ValueError for a missing key, a rotated key or a damaged value."""
    try:
        value = CredentialManager.decrypt(ciphertext.encode("ascii"))["v"]
    except (KeyError, TypeError, UnicodeError) as exc:
        raise ValueError("Webhook credential is unavailable.") from exc
    if not isinstance(value, str) or not value:
        raise ValueError("Webhook credential is unavailable.")
    return value


# The signing secret and the full destination URL (which can carry a receiver's
# own token in its path or query) are both stored only as ciphertext.
encrypt_secret = encrypt_value
decrypt_secret = decrypt_value
encrypt_url = encrypt_value
decrypt_url = decrypt_value


def signature(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256
    ).hexdigest()
    return f"{SIGNATURE_VERSION}={digest}"


def signature_headers(secret: str, timestamp: str, body: bytes) -> dict:
    return {
        "X-FutureAGI-Timestamp": timestamp,
        "X-FutureAGI-Signature": signature(secret, timestamp, body),
    }
