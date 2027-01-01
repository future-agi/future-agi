"""Invalidate OrgApiKey snapshots without coupling model saves to API views."""

from __future__ import annotations

import hashlib
import hmac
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
from accounts.host_events.config import load_shared_secret
from accounts.services.org_api_key_secret import is_encrypted_secret

logger = structlog.get_logger(__name__)
FI_AUTH_REVOKE_CHANNEL = "fi:auth:revoke"
FI_AUTH_REVOKE_KEY_PREFIX = "fi:auth:revoked:"
FI_AUTH_REVOKE_TTL_SECONDS = 3600
FI_AUTH_REVOKE_HEARTBEAT_KEY = "fi:auth:revocation_feed:heartbeat"
FI_AUTH_REVOKE_HEARTBEAT_TTL_SECONDS = 60
FI_AUTH_REVOKE_HEARTBEAT_DOMAIN = "fi-auth-revocation-heartbeat/v1\n"
_HEARTBEAT_MIN_REFRESH_SECONDS = 15.0
_last_heartbeat_at: dict[tuple[str, str], float] = {}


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


def _signed_revocation_heartbeat(now_ms: int | None = None) -> tuple[str, str] | None:
    """Return ``(key_id, signed_value)`` for ``FI_AUTH_REVOKE_HEARTBEAT_KEY``, or
    ``None`` when no shared host-events secret is configured."""
    signing = load_shared_secret()
    if signing is None:
        return None
    key_id, secret = signing
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    message = f"{FI_AUTH_REVOKE_HEARTBEAT_DOMAIN}{ts_ms}".encode("ascii")
    sig = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return key_id, f"t={ts_ms},kid={key_id},v1={sig}"


def touch_revocation_feed_heartbeat(*, force: bool = False) -> bool:
    """Write a short-lived HMAC-signed heartbeat into Django's revocation Redis so
    omega-gateway can verify that ``OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL`` targets
    the same Redis instance receiving ``fi:auth:revoked:*`` and ``fi:auth:revoke``.

    Throttled per process and URL to avoid per-request Redis writes; best effort and
    never raises into the caller.
    """
    signed = _signed_revocation_heartbeat()
    if signed is None:
        return False
    key_id, payload = signed
    redis_url = str(getattr(settings, "REDIS_URL", "redis://localhost:6379/0"))
    cache_key = (redis_url, key_id)
    now_mono = time.monotonic()
    if (
        not force
        and (now_mono - _last_heartbeat_at.get(cache_key, -1e9))
        < _HEARTBEAT_MIN_REFRESH_SECONDS
    ):
        return True
    try:
        with _revocation_redis_client() as conn:
            conn.set(
                FI_AUTH_REVOKE_HEARTBEAT_KEY,
                payload,
                ex=FI_AUTH_REVOKE_HEARTBEAT_TTL_SECONDS,
            )
        _last_heartbeat_at[cache_key] = now_mono
        return True
    except Exception:
        logger.warning("fi_auth_revoke_heartbeat_failed", exc_info=True)
        return False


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
        now_ms = int(time.time() * 1000)
        revoked_at_ms = str(now_ms)
        signed_hb = _signed_revocation_heartbeat(now_ms)
        with _revocation_redis_client() as conn:
            if len(cache_keys) == 1 and signed_hb is None:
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
                if signed_hb is not None:
                    pipe.set(
                        FI_AUTH_REVOKE_HEARTBEAT_KEY,
                        signed_hb[1],
                        ex=FI_AUTH_REVOKE_HEARTBEAT_TTL_SECONDS,
                    )
                pipe.execute()
        if signed_hb is not None:
            redis_url = str(getattr(settings, "REDIS_URL", "redis://localhost:6379/0"))
            _last_heartbeat_at[(redis_url, signed_hb[0])] = time.monotonic()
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


def revoke_keys_on_commit(queryset: Any, *, disable: bool) -> int:
    """Lock the keys in ``queryset`` and evict them from collector caches once
    the current transaction commits; a rollback evicts nothing. With
    ``disable``, turn off the ones read as enabled under those locks, by
    primary key, and evict exactly those. Returns the number of keys disabled."""
    locked = list(
        queryset.select_for_update()
        .order_by("pk")
        .values_list("pk", "enabled", "api_key", "secret_key")
    )
    selected = [
        (pk, api_key, secret_key)
        for pk, enabled, api_key, secret_key in locked
        if enabled or not disable
    ]
    if not selected:
        return 0
    updated: int = 0
    if disable:
        enabled_pks = [pk for pk, _, _ in selected]
        enabled_keys = queryset.model._base_manager.filter(pk__in=enabled_pks)
        updated = enabled_keys.update(enabled=False)
    pairs = [(api_key, secret_key) for _, api_key, secret_key in selected]
    transaction.on_commit(partial(publish_key_revocations, pairs), robust=True)
    return updated


def disable_member_org_keys_on_commit(user_id: Any, organization: Any) -> int:
    """Disable all non-system API keys held or minted by ``user_id`` in
    ``organization`` and evict them from collector caches once the current
    transaction commits. Returns the number of keys disabled."""
    from django.db.models import Q

    from accounts.models.user import OrgApiKey

    organization_id = getattr(organization, "pk", organization)
    return revoke_keys_on_commit(
        OrgApiKey.no_workspace_objects.filter(
            Q(user_id=user_id) | Q(minted_by_id=user_id),
            organization_id=organization_id,
        ).exclude(type="system"),
        disable=True,
    )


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
