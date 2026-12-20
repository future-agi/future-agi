"""Publish API key revocations so collector caches drop revoked keys promptly."""

from __future__ import annotations

import redis
import structlog
from django.conf import settings

from accounts import api_secrets
from accounts.services.org_api_key_secret import is_encrypted_secret

logger = structlog.get_logger(__name__)

FI_AUTH_REVOKE_CHANNEL = "fi:auth:revoke"


def key_revocation_payloads(org_key) -> list[str]:
    """Return revocation tokens for an OrgApiKey without leaking secrets."""
    api_key = getattr(org_key, "api_key", None)
    if not api_key:
        return []
    raw_secret = getattr(org_key, "secret_key", None)
    plain = (
        raw_secret
        if isinstance(raw_secret, str)
        and raw_secret
        and not is_encrypted_secret(raw_secret)
        else None
    )
    return api_secrets.revocation_payloads(api_key, plain)


def publish_key_revocation(org_key, *, strict: bool = False) -> None:
    """Publish invalidation to Redis; strict mode raises on delivery failure."""
    payloads = key_revocation_payloads(org_key)
    if not payloads:
        return
    try:
        client = redis.Redis.from_url(
            getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
            socket_connect_timeout=getattr(
                settings, "REDIS_CACHE_SOCKET_CONNECT_TIMEOUT_SECONDS", 1.0
            ),
            socket_timeout=getattr(settings, "REDIS_CACHE_SOCKET_TIMEOUT_SECONDS", 1.0),
        )
        try:
            for payload in payloads:
                client.publish(FI_AUTH_REVOKE_CHANNEL, payload)
        finally:
            client.close()
    except Exception:
        logger.warning("fi_auth_revoke_publish_failed", exc_info=True)
        if strict:
            raise
