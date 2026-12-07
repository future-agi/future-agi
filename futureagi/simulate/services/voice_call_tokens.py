"""Per-call credentials for the voice agent worker.

A token names one call execution and its organization and carries its own
expiry. It is signed with ``VOICE_CALL_TOKEN_KEY`` when that is set, and
otherwise with a key derived from ``SECRET_KEY`` under a fixed salt.
"""

from __future__ import annotations

import time

from django.conf import settings
from django.core import signing

CALL_TOKEN_PREFIX = "vct1."
_SALT = "voice-call-token"


class CallTokenError(Exception):
    """The token is malformed, wrongly signed or expired."""


def _dedicated_key() -> str:
    key = getattr(settings, "VOICE_CALL_TOKEN_KEY", "")
    return key if isinstance(key, str) else ""


def _key() -> str:
    return _dedicated_key() or str(settings.SECRET_KEY)


def _now() -> int:
    return int(time.time())


def mint_call_token(call_execution_id, organization_id, ttl_seconds: int) -> str:
    """Return a token for one call, valid for ``ttl_seconds``."""
    ttl = int(ttl_seconds)
    if ttl <= 0:
        raise ValueError("ttl_seconds must be positive")
    if not call_execution_id or not organization_id:
        raise ValueError("call and organization are required")
    payload = {
        "c": str(call_execution_id),
        "o": str(organization_id),
        "exp": _now() + ttl,
    }
    return CALL_TOKEN_PREFIX + signing.dumps(payload, key=_key(), salt=_SALT)


def verify_call_token(token: object) -> tuple[str, str]:
    """Return ``(call_id, organization_id)`` for a valid token.

    Raises ``CallTokenError`` for anything else. The signature check is the
    constant-time comparison in ``django.core.signing``.
    """
    if not isinstance(token, str) or not token.startswith(CALL_TOKEN_PREFIX):
        raise CallTokenError("malformed")
    dedicated = _dedicated_key()
    try:
        payload = signing.loads(
            token[len(CALL_TOKEN_PREFIX) :],
            key=dedicated or str(settings.SECRET_KEY),
            salt=_SALT,
            # A dedicated key verifies alone; a key derived from SECRET_KEY
            # keeps SECRET_KEY_FALLBACKS so a rotation spares calls in flight.
            fallback_keys=[] if dedicated else None,
        )
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise CallTokenError("bad signature") from exc
    if not isinstance(payload, dict):
        raise CallTokenError("malformed")
    call_id = payload.get("c")
    org_id = payload.get("o")
    expires = payload.get("exp")
    if not (isinstance(call_id, str) and call_id):
        raise CallTokenError("malformed")
    if not (isinstance(org_id, str) and org_id):
        raise CallTokenError("malformed")
    if isinstance(expires, bool) or not isinstance(expires, int):
        raise CallTokenError("malformed")
    if expires <= _now():
        raise CallTokenError("expired")
    return call_id, org_id
