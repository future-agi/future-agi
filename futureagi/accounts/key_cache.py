"""Invalidate OrgApiKey snapshots without coupling model saves to API views."""

from __future__ import annotations

import time
from collections.abc import Iterable
from functools import partial
from typing import Any

import redis
import structlog
from django.conf import settings
from django.db import transaction
from redis.backoff import NoBackoff
from redis.retry import Retry

from accounts import api_secrets
from accounts.services.org_api_key_secret import is_encrypted_secret

logger = structlog.get_logger(__name__)
FI_AUTH_REVOKE_CHANNEL = "fi:auth:revoke"
FI_AUTH_REVOKE_KEY_PREFIX = "fi:auth:revoked:"
FI_AUTH_REVOKE_TTL_SECONDS = 3600


def _revocation_redis_client():
    limits: dict[str, Any] = {
        "socket_connect_timeout": getattr(
            settings, "REDIS_CACHE_SOCKET_CONNECT_TIMEOUT_SECONDS", 1.0
        ),
        "socket_timeout": getattr(settings, "REDIS_CACHE_SOCKET_TIMEOUT_SECONDS", 1.0),
        "retry": Retry(NoBackoff(), 0),
    }
    client = redis.Redis.from_url(
        getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
        decode_responses=True,
        **limits,
    )
    # Options in the URL query (?socket_timeout=...) replace keyword
    # arguments when redis-py parses the URL; apply the limits after that.
    client.connection_pool.connection_kwargs.update(limits)
    return client


def publish_key_revocations(pairs: Iterable[tuple[str, str | None]]) -> int:
    """Evict API keys from collector authentication caches over one bounded
    Redis connection. Best effort; never raises into the caller.

    Always publishes an ``apikey:<sha256(api_key)>`` revocation so eviction works
    even when ``secret_key`` cannot be decrypted, plus the legacy
    ``sha256(api_key:secret_key)`` digest when usable plaintext is available."""
    tokens: list[str] = []
    for api_key, secret_key in pairs:
        if not api_key:
            continue
        plain = (
            secret_key
            if isinstance(secret_key, str)
            and secret_key
            and not is_encrypted_secret(secret_key)
            else None
        )
        tokens.extend(api_secrets.revocation_payloads(api_key, plain))
    cache_keys = list(dict.fromkeys(tokens))
    if not cache_keys:
        return 0
    try:
        revoked_at_ms = str(int(time.time() * 1000))
        with _revocation_redis_client() as conn:
            if len(cache_keys) == 1:
                conn.set(
                    f"{FI_AUTH_REVOKE_KEY_PREFIX}{cache_keys[0]}",
                    revoked_at_ms,
                    ex=FI_AUTH_REVOKE_TTL_SECONDS,
                )
                conn.publish(FI_AUTH_REVOKE_CHANNEL, cache_keys[0])
            else:
                pipe = conn.pipeline(transaction=False)
                for cache_key in cache_keys:
                    pipe.set(
                        f"{FI_AUTH_REVOKE_KEY_PREFIX}{cache_key}",
                        revoked_at_ms,
                        ex=FI_AUTH_REVOKE_TTL_SECONDS,
                    )
                    pipe.publish(FI_AUTH_REVOKE_CHANNEL, cache_key)
                pipe.execute()
        return len(cache_keys)
    except Exception:
        logger.warning("fi_auth_revoke_publish_failed", exc_info=True)
        return 0


def publish_key_revocation(api_key: str, secret_key: str | None = None) -> None:
    """Evict this credential pair from collector authentication caches.

    Best effort, and called synchronously after key saves commit (key creation,
    signup, expiry edits, disable and delete), so one attempt bounded by the
    same socket timeouts as the Django Redis cache: an unresponsive Redis
    delays the caller by at most those timeouts instead of indefinitely.
    """
    publish_key_revocations([(api_key, secret_key)])


def user_key_pairs(
    user_id: Any, *, organization_id: Any = None, using: str = "default"
) -> list[tuple[str, str | None]]:
    """Credential pairs of the API keys belonging to ``user_id`` (optionally
    scoped to ``organization_id``), plus the organization system keys when
    ``user_id`` is that organization's founding user. Raises on lookup errors."""
    from accounts.models.user import OrgApiKey, User

    qs = OrgApiKey.no_workspace_objects.using(using).filter(
        user_id=user_id, deleted=False
    )
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)
    pairs: list[tuple[str, str | None]] = list(qs.values_list("api_key", "secret_key"))

    founder_org_id = organization_id
    if founder_org_id is None:
        founder_org_id = (
            User.objects.using(using)
            .filter(pk=user_id)
            .values_list("organization_id", flat=True)
            .first()
        )
    if founder_org_id is not None:
        earliest_user_id = (
            User.objects.using(using)
            .filter(organization_id=founder_org_id)
            .order_by("created_at", "pk")
            .values_list("pk", flat=True)
            .first()
        )
        if earliest_user_id is not None and str(earliest_user_id) == str(user_id):
            pairs.extend(
                OrgApiKey.no_workspace_objects.using(using)
                .filter(
                    organization_id=founder_org_id,
                    type="system",
                    deleted=False,
                )
                .values_list("api_key", "secret_key")
            )
    return pairs


def publish_user_key_revocations(
    user_id: Any, *, organization_id: Any = None, using: str = "default"
) -> int:
    """Evict all collector-cached API keys belonging to ``user_id`` (optionally
    scoped to ``organization_id``), plus the organization system key when
    ``user_id`` is that organization's founding user.

    Without ``organization_id`` this publishes only for an account that is no
    longer active. An unscoped socket notification also asks sockets to
    recheck their sign-in (logout, password reset, token revocation), and
    those leave the account and its memberships, and so its keys, valid."""
    if user_id is None:
        return 0
    try:
        if organization_id is None:
            from accounts.models.user import User

            if User.objects.using(using).filter(pk=user_id, is_active=True).exists():
                return 0
        pairs = user_key_pairs(user_id, organization_id=organization_id, using=using)
    except Exception:
        logger.warning("fi_auth_user_key_lookup_failed", exc_info=True)
        return 0
    return publish_key_revocations(pairs)


def schedule_deleted_user_key_revocations(
    user_id: Any, *, using: str = "default"
) -> None:
    """Before ``user_id`` is hard-deleted, snapshot its key pairs and publish
    them once the deletion commits. The keys cascade away with the user, so a
    lookup at commit time would find nothing to revoke."""
    if user_id is None:
        return
    try:
        # A savepoint keeps a failed lookup from aborting the caller's delete.
        with transaction.atomic(using=using):
            pairs = user_key_pairs(user_id, using=using)
        if not pairs:
            return
        transaction.on_commit(
            partial(publish_key_revocations, pairs), using=using, robust=True
        )
    except Exception:
        logger.warning("fi_auth_deleted_user_key_schedule_failed", exc_info=True)


def schedule_user_key_revocations(
    user_id: Any, *, organization_id: Any = None, using: str = "default"
) -> None:
    """Publish collector key revocations for ``user_id`` once the current DB
    transaction commits, so collectors never refill from uncommitted state."""
    if user_id is None:
        return
    try:
        transaction.on_commit(
            partial(
                publish_user_key_revocations,
                user_id,
                organization_id=organization_id,
                using=using,
            ),
            using=using,
            robust=True,
        )
    except Exception:
        logger.warning("fi_auth_user_key_schedule_failed", exc_info=True)
