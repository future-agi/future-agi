"""Constant-time verification for internal service secrets during rotation."""

from __future__ import annotations

import secrets

from django.conf import settings


def _to_utf8_bytes(value: str | bytes | object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    return b""


def matches_internal_api_secret(
    candidate: str | bytes,
    *,
    current: str | None = None,
    previous: str | None = None,
) -> bool:
    """Verify ``candidate`` against current and optional previous internal secrets.

    Verification-only: never logs or returns secrets. Requires ``current``
    (``INTERNAL_API_SECRET``) to be non-empty; an unset or empty ``previous``
    (``INTERNAL_API_SECRET_PREVIOUS``) accepts nothing extra.
    """
    current_secret = (
        getattr(settings, "INTERNAL_API_SECRET", "") if current is None else current
    )
    previous_secret = (
        getattr(settings, "INTERNAL_API_SECRET_PREVIOUS", "")
        if previous is None
        else previous
    )

    if not isinstance(current_secret, str) or not current_secret:
        return False

    candidate_bytes = _to_utf8_bytes(candidate)
    if not candidate_bytes:
        return False

    current_match = secrets.compare_digest(
        candidate_bytes, current_secret.encode("utf-8")
    )
    previous_match = False
    if isinstance(previous_secret, str) and previous_secret:
        previous_match = secrets.compare_digest(
            candidate_bytes, previous_secret.encode("utf-8")
        )
    return current_match or previous_match
