"""Peppered hashes of organization API key secrets.

The first, expand-only step towards storing API key secrets as hashes only
(docs/runbooks/api-key-hashing.md). Every key keeps its plaintext
``secret_key``. Once ``FI_API_SECRET_PEPPER`` is set, each save also stores
``secret_hash``: ``h1$`` followed by the hex HMAC-SHA256 of the secret under the
pepper. ``manage.py api_secrets backfill`` hashes the keys saved before, and
the bootstrap runs it after every migrate.

A reader accepts a pair by its stored plaintext while there is one, and by the
hash only for a row whose plaintext is empty: a hash-only row, which only a
later release may write. A pod of this release therefore keeps authenticating
every key both before and after that release, so neither upgrade nor rollback
opens a window of refused keys. fi-collector computes the same hash
(pkg/auth/key_hash.go).

The pepper is read from the environment at each use and is never logged.
Without it nothing is hashed and readers use the plaintext alone.
"""

from __future__ import annotations

import hashlib
import hmac
import os

PEPPER_ENV = "FI_API_SECRET_PEPPER"
HASH_SCHEME = "h1$"


def pepper() -> bytes | None:
    """The configured pepper, or None when it is unset or blank."""
    value = os.environ.get(PEPPER_ENV, "").strip()
    return value.encode("utf-8") if value else None


def hash_secret(secret: str | None, key: bytes | None = None) -> str | None:
    """``secret``'s stored hash under ``key`` (default: the configured pepper).

    None when there is no secret or no pepper.
    """
    if key is None:
        key = pepper()
    if not key or not secret:
        return None
    digest = hmac.new(key, secret.encode("utf-8"), hashlib.sha256).hexdigest()
    return HASH_SCHEME + digest


def secret_matches(
    stored_secret: str | None, stored_hash: str | None, presented: str | None
) -> bool:
    """Whether ``presented`` is the secret of a key stored with these values.

    The stored plaintext decides while there is one; the hash is consulted only
    when the plaintext is empty. An empty presented secret never matches.
    """
    if not presented:
        return False
    given = presented.encode("utf-8")
    if stored_secret:
        return hmac.compare_digest(stored_secret.encode("utf-8"), given)
    if not stored_hash:
        return False
    expected = hash_secret(presented)
    if expected is None:
        return False
    return hmac.compare_digest(stored_hash.encode("utf-8"), expected.encode("utf-8"))


def find_key_by_pair(queryset, api_key: str | None, secret_key: str | None):
    """The live key of ``queryset`` that this pair names.

    Raises the model's ``DoesNotExist`` for an unknown key, a deleted key or a
    wrong secret alike, before any other property of the key is read.
    """
    model = queryset.model
    if not api_key or not secret_key:
        raise model.DoesNotExist
    key = queryset.get(api_key=api_key, deleted=False)
    if not secret_matches(key.secret_key, key.secret_hash, secret_key):
        raise model.DoesNotExist
    return key
