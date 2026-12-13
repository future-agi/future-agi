"""Per-organization and global admission slot ledger for hosted SDK runs.

Tracks active hosted SDK runner leases with bounded TTLs so workflows wait for
runner capacity before dispatching ``run_hosted_sdk_job`` (preserving the
activity's own ``start_to_close`` time budget) and a single organization cannot
monopolize all runner slots. Uses atomic Redis Lua operations when Redis is
available, falling back to a process-local lock when Redis is unavailable.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_GLOBAL_KEY = "hosted_runner:slots:global"
_ORG_KEY_PREFIX = "hosted_runner:slots:org:"

_ACQUIRE_LUA = """
local global_key = KEYS[1]
local org_key = KEYS[2]
local job_id = ARGV[1]
local now = tonumber(ARGV[2])
local expires_at = tonumber(ARGV[3])
local global_limit = tonumber(ARGV[4])
local per_org_limit = tonumber(ARGV[5])
local key_ttl = tonumber(ARGV[6])

redis.call('ZREMRANGEBYSCORE', global_key, '-inf', now)
redis.call('ZREMRANGEBYSCORE', org_key, '-inf', now)

if redis.call('ZSCORE', global_key, job_id) then
    redis.call('ZADD', global_key, expires_at, job_id)
    redis.call('ZADD', org_key, expires_at, job_id)
    redis.call('EXPIRE', global_key, key_ttl)
    redis.call('EXPIRE', org_key, key_ttl)
    return {1, 'already_held'}
end

if redis.call('ZCARD', org_key) >= per_org_limit then
    return {0, 'org_capacity'}
end

if redis.call('ZCARD', global_key) >= global_limit then
    return {0, 'global_capacity'}
end

redis.call('ZADD', global_key, expires_at, job_id)
redis.call('ZADD', org_key, expires_at, job_id)
redis.call('EXPIRE', global_key, key_ttl)
redis.call('EXPIRE', org_key, key_ttl)
return {1, 'acquired'}
"""

_RENEW_LUA = """
local global_key = KEYS[1]
local org_key = KEYS[2]
local job_id = ARGV[1]
local now = tonumber(ARGV[2])
local expires_at = tonumber(ARGV[3])
local key_ttl = tonumber(ARGV[4])

redis.call('ZREMRANGEBYSCORE', global_key, '-inf', now)
redis.call('ZREMRANGEBYSCORE', org_key, '-inf', now)

if redis.call('ZSCORE', global_key, job_id) then
    redis.call('ZADD', global_key, expires_at, job_id)
    redis.call('ZADD', org_key, expires_at, job_id)
    redis.call('EXPIRE', global_key, key_ttl)
    redis.call('EXPIRE', org_key, key_ttl)
    return 1
end
return 0
"""

_RELEASE_LUA = """
local global_key = KEYS[1]
local org_key = KEYS[2]
local job_id = ARGV[1]
redis.call('ZREM', global_key, job_id)
if org_key ~= '' then
    redis.call('ZREM', org_key, job_id)
end
return 1
"""

_local_lock = threading.Lock()
# job_id -> (org_id, expires_at)
_local_leases: dict[str, tuple[str, float]] = {}
_redis_lock = threading.Lock()
_redis_state: dict[str, Any] = {"client": None, "retry_after": 0.0}


def global_slot_limit() -> int:
    raw = os.getenv(
        "ALK_RUNNER_GLOBAL_MAX_CONCURRENCY",
        os.getenv("ALK_RUNNER_MAX_CONCURRENCY", "4"),
    )
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 4


def per_org_slot_limit(global_limit: int | None = None) -> int:
    g_limit = global_slot_limit() if global_limit is None else max(1, int(global_limit))
    default_org = max(1, g_limit // 2) if g_limit > 1 else 1
    raw = os.getenv("ALK_RUNNER_MAX_CONCURRENCY_PER_ORG")
    if raw is None or not raw.strip():
        return default_org
    try:
        return max(1, min(g_limit, int(raw)))
    except (TypeError, ValueError):
        return default_org


def slot_lease_ttl_seconds() -> int:
    raw = os.getenv("ALK_RUNNER_SLOT_LEASE_TTL_SECONDS", "180")
    try:
        return max(30, int(raw))
    except (TypeError, ValueError):
        return 180


def _normalize_org(org_id: str | None) -> str:
    cleaned = str(org_id or "").strip()
    return cleaned or "default"


def _get_redis_client() -> Any | None:
    now = time.monotonic()
    with _redis_lock:
        if _redis_state["client"] is not None:
            return _redis_state["client"]
        if now < float(_redis_state["retry_after"]):
            return None
        try:
            import redis
            from django.conf import settings

            url = getattr(settings, "REDIS_URL", None) or os.getenv("REDIS_URL")
            if url:
                client = redis.Redis.from_url(
                    str(url), socket_connect_timeout=1, socket_timeout=1
                )
            else:
                host_raw = getattr(settings, "REDIS_HOST", None) or os.getenv(
                    "REDIS_HOST", "localhost"
                )
                port_raw = getattr(settings, "REDIS_PORT", None) or os.getenv(
                    "REDIS_PORT", "6379"
                )
                client = redis.Redis(
                    host=str(host_raw or "localhost"),
                    port=int(str(port_raw or "6379")),
                    socket_connect_timeout=1,
                    socket_timeout=1,
                )
            client.ping()
            _redis_state["client"] = client
            return client
        except Exception:  # noqa: BLE001 - fall back to in-process ledger when Redis is absent
            _redis_state["retry_after"] = now + 5.0
            return None


def _reset_redis_client() -> None:
    with _redis_lock:
        client = _redis_state["client"]
        _redis_state["client"] = None
        _redis_state["retry_after"] = time.monotonic() + 5.0
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            logger.debug(
                "hosted_runner_slots: failed to close Redis client", exc_info=True
            )


def _prune_local(now: float) -> None:
    expired = [jid for jid, (_org, exp) in _local_leases.items() if exp <= now]
    for jid in expired:
        _local_leases.pop(jid, None)


def clear_local_runner_slots() -> None:
    """Test helper: clear in-process fallback slot leases."""
    with _local_lock:
        _local_leases.clear()


def try_acquire_runner_slot(
    job_id: str,
    org_id: str,
    *,
    global_limit: int | None = None,
    per_org_limit: int | None = None,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Attempt to acquire a hosted SDK runner slot for ``(job_id, org_id)``."""
    g_limit = global_slot_limit() if global_limit is None else max(1, int(global_limit))
    o_limit = (
        per_org_slot_limit(g_limit)
        if per_org_limit is None
        else max(1, min(g_limit, int(per_org_limit)))
    )
    ttl = slot_lease_ttl_seconds() if ttl_seconds is None else max(1, int(ttl_seconds))
    current = time.time() if now is None else float(now)
    expires_at = current + ttl
    org = _normalize_org(org_id)

    client = _get_redis_client()
    if client is not None:
        try:
            result = client.eval(
                _ACQUIRE_LUA,
                2,
                _GLOBAL_KEY,
                f"{_ORG_KEY_PREFIX}{org}",
                str(job_id),
                current,
                expires_at,
                g_limit,
                o_limit,
                max(60, ttl * 3),
            )
            admitted = bool(int(result[0]))
            raw_reason = result[1]
            reason = (
                raw_reason.decode("utf-8")
                if isinstance(raw_reason, bytes)
                else str(raw_reason)
            )
            return admitted, reason
        except Exception:  # noqa: BLE001
            _reset_redis_client()
            logger.warning(
                "hosted_runner_slots: Redis acquire failed; using local fallback",
                exc_info=True,
            )

    with _local_lock:
        _prune_local(current)
        if job_id in _local_leases:
            _local_leases[job_id] = (org, expires_at)
            return True, "already_held"
        org_count = sum(
            1 for leased_org, _exp in _local_leases.values() if leased_org == org
        )
        if org_count >= o_limit:
            return False, "org_capacity"
        if len(_local_leases) >= g_limit:
            return False, "global_capacity"
        _local_leases[job_id] = (org, expires_at)
        return True, "acquired"


def renew_runner_slot(
    job_id: str,
    org_id: str,
    *,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> bool:
    """Extend an active runner slot lease while the child process runs."""
    ttl = slot_lease_ttl_seconds() if ttl_seconds is None else max(1, int(ttl_seconds))
    current = time.time() if now is None else float(now)
    expires_at = current + ttl
    org = _normalize_org(org_id)

    client = _get_redis_client()
    if client is not None:
        try:
            updated = client.eval(
                _RENEW_LUA,
                2,
                _GLOBAL_KEY,
                f"{_ORG_KEY_PREFIX}{org}",
                str(job_id),
                current,
                expires_at,
                max(60, ttl * 3),
            )
            return bool(int(updated))
        except Exception:  # noqa: BLE001
            _reset_redis_client()
            logger.warning(
                "hosted_runner_slots: Redis renew failed; using local fallback",
                exc_info=True,
            )

    with _local_lock:
        _prune_local(current)
        if job_id in _local_leases:
            _local_leases[job_id] = (org, expires_at)
            return True
        return False


def release_runner_slot(job_id: str, org_id: str | None = None) -> None:
    """Release a held runner slot lease immediately upon completion or cancellation."""
    org = _normalize_org(org_id) if org_id else ""
    client = _get_redis_client()
    if client is not None:
        try:
            client.eval(
                _RELEASE_LUA,
                2,
                _GLOBAL_KEY,
                f"{_ORG_KEY_PREFIX}{org}" if org else "",
                str(job_id),
            )
            return
        except Exception:  # noqa: BLE001
            _reset_redis_client()
            logger.warning(
                "hosted_runner_slots: Redis release failed; using local fallback",
                exc_info=True,
            )

    with _local_lock:
        _local_leases.pop(job_id, None)
