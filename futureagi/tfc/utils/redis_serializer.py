"""Safe Redis cache serializer with JSON fast-path and HMAC-verified fallback.

Replaces ``django_redis``'s default unsigned ``PickleSerializer`` (CWE-502):

1. JSON-native payloads (``dict`` with string keys, ``list``, ``str``, ``int``,
   ``float``, ``bool``, ``None``) are encoded directly as UTF-8 JSON with a
   ``v2:json:`` prefix — pickle is never invoked for them.
2. Legacy Django objects that are not natively JSON-serializable (such as cached
   ``User`` ORM instances, ``UUID``, ``Decimal``, ``datetime``, ``tuple``,
   ``set``) are encoded as ``v2:hmac:<hex-hmac-sha256>:<pickle-bytes>`` using a
   domain-separated HMAC-SHA256 key derived from ``REDIS_CACHE_SIGNING_KEY`` or
   ``settings.SECRET_KEY``.
3. ``loads()`` **never** calls ``pickle.loads()`` unless the constant-time
   HMAC-SHA256 verification succeeds. Any unsigned raw pickle, legacy value,
   or tampered payload returns ``None`` (cache miss) and logs a warning,
   eliminating untrusted deserialization RCE even if Redis is compromised.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import pickle
from typing import Any

from django.conf import settings
from django_redis.serializers.base import BaseSerializer

logger = logging.getLogger(__name__)

_JSON_PREFIX = b"v2:json:"
_HMAC_PREFIX = b"v2:hmac:"
_HMAC_HEX_LEN = 64
# v1.67.0 and older call pickle.loads() on every value. A pickle ends at its STOP
# opcode, so they read this prefix as None, a cache miss, instead of failing.
_OLD_READER_MISS = b"N."
# How a cached session names its token: by the digest, before December 2026 by itself.
_SESSION_TOKEN = {"token_digest", "token"}
_KEY_DOMAIN = b"futureagi/redis-cache-serializer/v2"


def _is_pure_json(value: Any, _depth: int = 0) -> bool:
    """Return True iff ``value`` round-trips losslessly through stdlib JSON."""
    if _depth > 64:
        return False
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if type(value) is list:
        return all(_is_pure_json(item, _depth + 1) for item in value)
    if type(value) is dict:
        return all(
            type(k) is str and _is_pure_json(v, _depth + 1) for k, v in value.items()
        )
    return False


def _signing_key() -> bytes:
    secret = (
        os.getenv("REDIS_CACHE_SIGNING_KEY")
        or getattr(settings, "REDIS_CACHE_SIGNING_KEY", "")
        or getattr(settings, "SECRET_KEY", "")
    )
    if not secret:
        raise ValueError("Redis cache serializer requires a non-empty SECRET_KEY")
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    return hmac.new(secret_bytes, _KEY_DOMAIN, hashlib.sha256).digest()


def _sign(payload: bytes) -> bytes:
    return hmac.new(_signing_key(), payload, hashlib.sha256).hexdigest().encode("ascii")


class SignedSafeCacheSerializer(BaseSerializer):
    """JSON-first, HMAC-SHA256-authenticated Redis cache serializer."""

    def dumps(self, value: Any) -> bytes:
        if _is_pure_json(value):
            return _JSON_PREFIX + json.dumps(
                value, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        payload = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        tag = _sign(payload)
        raw = _HMAC_PREFIX + tag + b":" + payload
        # A cached session. During a rolling update old pods read it too, and
        # would answer a valid session with 401.
        if type(value) is dict and "user" in value and _SESSION_TOKEN & value.keys():
            return _OLD_READER_MISS + raw
        return raw

    def loads(self, value: Any) -> Any:
        if not isinstance(value, (bytes, bytearray)):
            return None
        raw = bytes(value).removeprefix(_OLD_READER_MISS)
        if raw.startswith(_JSON_PREFIX):
            try:
                return json.loads(raw[len(_JSON_PREFIX) :].decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                logger.warning("redis_cache_invalid_json_payload")
                return None

        if raw.startswith(_HMAC_PREFIX):
            body = raw[len(_HMAC_PREFIX) :]
            if (
                len(body) <= _HMAC_HEX_LEN + 1
                or body[_HMAC_HEX_LEN : _HMAC_HEX_LEN + 1] != b":"
            ):
                logger.warning("redis_cache_malformed_hmac_envelope")
                return None
            got_tag = body[:_HMAC_HEX_LEN]
            payload = body[_HMAC_HEX_LEN + 1 :]
            try:
                expected_tag = _sign(payload)
            except ValueError:
                logger.warning("redis_cache_missing_signing_key")
                return None
            if not hmac.compare_digest(expected_tag, got_tag):
                logger.warning("redis_cache_hmac_mismatch_rejected")
                return None
            try:
                return pickle.loads(payload)
            except (
                pickle.UnpicklingError,
                EOFError,
                AttributeError,
                ImportError,
                ModuleNotFoundError,
                TypeError,
                ValueError,
                KeyError,
                IndexError,
                OSError,
                RecursionError,
            ):
                logger.warning("redis_cache_signed_payload_unreadable")
                return None

        # Reject unsigned/legacy raw pickles or unknown envelopes without deserializing.
        logger.warning("redis_cache_unsigned_payload_rejected")
        return None
