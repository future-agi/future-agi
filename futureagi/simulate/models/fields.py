"""Model fields shared by simulate models."""

from __future__ import annotations

import structlog
from django.db import models

logger = structlog.get_logger(__name__)

ENCRYPTED_PREFIX = "enc::"


def is_encrypted_token(value) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def encrypt_stored_token(value):
    """Return ``enc::`` ciphertext for a plaintext string; anything else as is.

    Empty strings, ``None`` and values that are already ciphertext are not
    changed, so a value read back as stored is never encrypted twice.
    """
    if not isinstance(value, str) or not value or is_encrypted_token(value):
        return value
    from agentcc.services.credential_manager import encrypt_token

    return encrypt_token(value)


def decrypt_stored_token(value):
    """Return the plaintext of an ``enc::`` value; legacy plaintext as is.

    A value that cannot be decrypted (wrong or missing key, damaged text) is
    returned as stored, still ciphertext, so it is never shown or sent as a
    usable key and stays masked wherever the field is masked.
    """
    if not is_encrypted_token(value):
        return value
    from agentcc.services.credential_manager import decrypt_token

    try:
        return decrypt_token(value)
    except (ValueError, TypeError, AttributeError):
        logger.warning("encrypted_token_field_decrypt_failed")
        return value


class EncryptedTokenField(models.TextField):
    """A text column that holds a secret as ``enc::`` Fernet ciphertext.

    Every write through the ORM (``save``, ``create``, ``QuerySet.update``,
    ``bulk_create`` and ``bulk_update``) stores ciphertext. Reads accept both
    ciphertext and legacy plaintext and return plaintext, so a rolling deploy
    and rows written before this field existed keep working.

    Lookups are not encrypted: Fernet ciphertext is randomised, so an equality
    lookup on a secret value cannot match. Empty-string and null lookups work
    because empty and null values are stored as they are.

    ``max_length`` is kept for request validation and the API schema only; the
    column is ``text`` because ciphertext is longer than the plaintext.
    """

    def from_db_value(self, value, expression, connection):
        return decrypt_stored_token(value)

    def get_db_prep_value(self, value, connection, prepared=False):
        value = super().get_db_prep_value(value, connection, prepared)
        # Saves, updates and Value() expressions call this with
        # prepared=False; lookups pass prepared=True and stay plaintext.
        if not prepared:
            value = encrypt_stored_token(value)
        return value
