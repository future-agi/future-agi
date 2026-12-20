"""Falcon-only credential boundary; shared legacy readers remain unchanged."""

import os

from django.conf import settings

from agentcc.services.credential_manager import (
    ENCRYPTED_PREFIX,
    decrypt_token,
    encrypt_token,
)
from integrations.services.credentials import CredentialManager

AUTH_REQUIRED = "CONNECTOR_AUTH_REQUIRED"


class FalconCredentialError(RuntimeError):
    """A connector credential cannot be safely stored or read."""


def is_ephemeral_encryption_key() -> bool:
    """Detect whether the active encryption key is an ephemeral per-process key.

    Checks both the explicit ``INTEGRATION_ENCRYPTION_KEY_EPHEMERAL`` flag and
    the dev local fallback where ``settings.py`` generates a throwaway key when
    ``ENV_TYPE=local`` and ``INTEGRATION_ENCRYPTION_KEY`` is unset in the env.
    """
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
    return (
        env_type == "local"
        and not os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
    )


def require_persistent_key():
    """Validate Falcon's key policy without changing shared helper semantics."""
    try:
        if is_ephemeral_encryption_key():
            raise ValueError
        # Constructing Fernet validates missing/malformed configured keys. Never
        # include the shared helper's exception text or the key in our error.
        CredentialManager._get_fernet()
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        raise FalconCredentialError("Connector credential key unavailable") from None


def encrypt_falcon_token(value: str) -> str:
    """Encrypt plaintext, including plaintext that happens to start with enc::.

    Unlike the shared idempotent helper, this function takes *plaintext only*.
    It is called at provider/input boundaries, never on stored ciphertext.
    """
    require_persistent_key()
    if not value:
        return ""
    try:
        if value.startswith(ENCRYPTED_PREFIX):
            # The shared helper deliberately treats this prefix as already
            # encrypted. Provider tokens and user input have no such guarantee.
            blob = CredentialManager.encrypt({"v": value})
            return ENCRYPTED_PREFIX + blob.decode("utf-8")
        return encrypt_token(value)
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        raise FalconCredentialError("Connector credential encryption failed") from None


def decrypt_falcon_token(value: str) -> str:
    """Read encrypted storage only; an empty optional credential stays empty."""
    require_persistent_key()
    if not value:
        return ""
    if not value.startswith(ENCRYPTED_PREFIX):
        raise FalconCredentialError("Connector credential requires encrypted storage")
    try:
        plaintext = decrypt_token(value)
        if not isinstance(plaintext, str) or not plaintext:
            raise ValueError
        return plaintext
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        raise FalconCredentialError("Connector credential decryption failed") from None
