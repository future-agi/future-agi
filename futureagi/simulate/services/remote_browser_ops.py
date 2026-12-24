"""Dispatch-side scale controls for cloud live-web remote browser runs.

Owns:
- Account-wide Redis semaphore + creation token bucket keyed by
  ``(org_id, provider, account_key)`` with bounded lease TTLs.
- Fail-closed pre-dispatch run budget guard.
- Orphan provider-session sweeper for terminal / missing / expired jobs.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings

from simulate.constants.remote_browser import (
    HARD_SESSION_CEILING_S,
    RemoteBrowserProvider,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger("simulate.remote_browser_ops")

# (max_concurrent, creates_per_min) operator defaults per provider.
DEFAULT_PROVIDER_LIMITS: dict[str, tuple[int, int]] = {
    RemoteBrowserProvider.BROWSERBASE: (100, 50),
    RemoteBrowserProvider.STEEL: (100, 60),
    RemoteBrowserProvider.ANCHOR: (100, 60),
    RemoteBrowserProvider.REMOTE_CDP: (32, 600),
}

DEFAULT_LIVE_WEB_BUDGET_USD = 50.0
DEFAULT_AVG_MINUTES_PER_TASK = 3.0
DEFAULT_EST_MB_PER_TASK = 2.0
DEFAULT_EST_MB_PER_TASK_UNBLOCKED = 5.0
DEFAULT_PROVIDER_HOURLY_RATES_USD: dict[str, float] = {
    RemoteBrowserProvider.BROWSERBASE: 0.12,
    RemoteBrowserProvider.STEEL: 0.10,
    RemoteBrowserProvider.ANCHOR: 0.10,
    RemoteBrowserProvider.REMOTE_CDP: 0.05,
}
DEFAULT_GB_RATE_USD = 0.12
DEFAULT_RESIDENTIAL_GB_RATE_USD = 10.0

_SEM_KEY_PREFIX = "alk:remote_browser:sem"
_RATE_KEY_PREFIX = "alk:remote_browser:rate"
_JOB_INDEX_PREFIX = "alk:remote_browser:job"

PLATFORM_ACCOUNT_ORG_ID = "platform"
PLATFORM_ACCOUNT_KEY = "platform"
DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT = 8
DEFAULT_REDIS_FALLBACK_CREATES_PER_MIN = 15

_MANAGED_BROWSER_PROVIDERS: frozenset[str] = frozenset(
    {
        "browserbase",
        "steel",
        "anchor",
    }
)

_ACQUIRE_LUA = """
local sem_key = KEYS[1]
local rate_key = KEYS[2]
local job_key = KEYS[3]

local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local max_concurrent = tonumber(ARGV[3])
local creates_per_min = tonumber(ARGV[4])
local slots = tonumber(ARGV[5])
local job_id = ARGV[6]
local job_meta = ARGV[7]

redis.call('ZREMRANGEBYSCORE', sem_key, '-inf', now)

local members = redis.call('ZRANGE', sem_key, 0, -1)
local prefix = job_id .. ':'
local prefix_len = string.len(prefix)
local existing_for_job = {}
for _, member in ipairs(members) do
  if member == job_id or string.sub(member, 1, prefix_len) == prefix then
    table.insert(existing_for_job, member)
  end
end

local other_active = #members - #existing_for_job
if (other_active + slots) > max_concurrent then
  return {0, #members, 0}
end

local needed_new = slots - #existing_for_job
if needed_new < 0 then
  needed_new = 0
end

local rate_per_sec = creates_per_min / 60.0
local bucket = redis.call('HMGET', rate_key, 'tokens', 'ts')
local tokens = tonumber(bucket[1])
local last_ts = tonumber(bucket[2])
if tokens == nil or last_ts == nil then
  tokens = creates_per_min
  last_ts = now
else
  local elapsed = now - last_ts
  if elapsed > 0 then
    tokens = math.min(creates_per_min, tokens + elapsed * rate_per_sec)
  end
end

if needed_new > 0 and tokens < needed_new then
  local deficit = needed_new - tokens
  local retry_after_ms = math.ceil((deficit / rate_per_sec) * 1000.0)
  return {-1, #members, retry_after_ms}
end

if needed_new > 0 then
  tokens = tokens - needed_new
end

redis.call('HSET', rate_key, 'tokens', tostring(tokens), 'ts', tostring(now))
local rate_ttl = math.max(120, math.floor(ttl) + 60)
redis.call('EXPIRE', rate_key, rate_ttl)

for _, old_member in ipairs(existing_for_job) do
  redis.call('ZREM', sem_key, old_member)
end

local expiry = now + ttl
for i = 0, slots - 1 do
  redis.call('ZADD', sem_key, expiry, job_id .. ':' .. tostring(i))
end
local sem_ttl = math.max(60, math.floor(ttl) + 60)
redis.call('EXPIRE', sem_key, sem_ttl)
redis.call('SET', job_key, job_meta, 'EX', sem_ttl)

return {1, other_active + slots, 0}
"""

_RELEASE_LUA = """
local sem_key = KEYS[1]
local job_key = KEYS[2]
local job_id = ARGV[1]

local members = redis.call('ZRANGE', sem_key, 0, -1)
local prefix = job_id .. ':'
local prefix_len = string.len(prefix)
local removed = 0
for _, member in ipairs(members) do
  if member == job_id or string.sub(member, 1, prefix_len) == prefix then
    removed = removed + redis.call('ZREM', sem_key, member)
  end
end
redis.call('DEL', job_key)
return removed
"""

_ACTIVE_COUNT_LUA = """
local sem_key = KEYS[1]
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', sem_key, '-inf', now)
return redis.call('ZCARD', sem_key)
"""


def _normalize_provider(provider: str) -> str:
    cleaned = str(provider or "").strip().lower()
    if not cleaned:
        raise ValueError("remote browser provider must be non-empty")
    return cleaned


_URL_IN_TEXT_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\",)\]]+")


def _hash_endpoint_account_key(endpoint: str) -> str:
    """Derive a non-reversible opaque account key for a remote browser endpoint URL."""
    digest = hashlib.sha256(endpoint.strip().encode("utf-8")).hexdigest()[:16]
    return f"ep:{digest}"


def _normalize_account_key(account_key: Any) -> str:
    """Normalize an account key, hashing any URL-shaped value to prevent secret leaks."""
    cleaned = str(account_key or "default").strip() or "default"
    if "://" in cleaned:
        return _hash_endpoint_account_key(cleaned)
    return cleaned


def _sanitize_url_for_log(value: Any) -> str:
    """Strip userinfo, query strings, and fragments from a URL before logging."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        return text.split("?", 1)[0].split("#", 1)[0]
    parsed = urlsplit(text)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _redact_urls_in_text(value: Any) -> str:
    """Strip userinfo, query strings, and fragments from any URLs inside log text."""
    text = str(value or "")
    if "://" not in text:
        return text
    return _URL_IN_TEXT_RE.sub(
        lambda match: _sanitize_url_for_log(match.group(0)), text
    )


def _operator_int(name: str, default: int) -> int:
    raw = getattr(settings, name, None)
    if raw is None or raw == "":
        raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "invalid_remote_browser_operator_int setting=%s value=%r; using default=%s",
            name,
            raw,
            default,
        )
        return default
    return max(1, parsed)


def _operator_float(name: str, default: float) -> float:
    raw = getattr(settings, name, None)
    if raw is None or raw == "":
        raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "invalid_remote_browser_operator_float setting=%s value=%r; using default=%s",
            name,
            raw,
            default,
        )
        return default
    return max(0.0, parsed)


def provider_semaphore_limits(provider: str) -> tuple[int, int]:
    """Return ``(max_concurrent, creates_per_min)`` for ``provider`` from operator config."""
    normalized = _normalize_provider(provider)
    default_concurrent, default_rate = DEFAULT_PROVIDER_LIMITS.get(normalized, (32, 60))
    suffix = normalized.upper()
    max_concurrent = _operator_int(
        f"ALK_REMOTE_BROWSER_MAX_CONCURRENT_{suffix}", default_concurrent
    )
    creates_per_min = _operator_int(
        f"ALK_REMOTE_BROWSER_CREATES_PER_MIN_{suffix}", default_rate
    )
    return max_concurrent, creates_per_min


def platform_org_subquota_limits(
    provider: str, *, max_concurrent: int, creates_per_min: int
) -> tuple[int, int]:
    """Return per-org ``(max_concurrent, creates_per_min)`` sub-quota on shared platform accounts."""
    normalized = _normalize_provider(provider)
    suffix = normalized.upper()
    default_org_max = max(1, max_concurrent // 4)
    default_org_rate = max(1, creates_per_min // 2)
    global_org_max = _operator_int(
        "ALK_REMOTE_BROWSER_PLATFORM_ORG_MAX_CONCURRENT", default_org_max
    )
    org_max = _operator_int(
        f"ALK_REMOTE_BROWSER_PLATFORM_ORG_MAX_CONCURRENT_{suffix}", global_org_max
    )
    global_org_rate = _operator_int(
        "ALK_REMOTE_BROWSER_PLATFORM_ORG_CREATES_PER_MIN", default_org_rate
    )
    org_rate = _operator_int(
        f"ALK_REMOTE_BROWSER_PLATFORM_ORG_CREATES_PER_MIN_{suffix}", global_org_rate
    )
    return min(max_concurrent, max(1, org_max)), min(creates_per_min, max(1, org_rate))


def redis_fallback_limits(
    *, max_concurrent: int, creates_per_min: int
) -> tuple[int, int]:
    """Return conservative per-worker local limits when Redis is unavailable."""
    cap_max = _operator_int(
        "ALK_REMOTE_BROWSER_REDIS_FALLBACK_MAX_CONCURRENT",
        DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT,
    )
    cap_rate = _operator_int(
        "ALK_REMOTE_BROWSER_REDIS_FALLBACK_CREATES_PER_MIN",
        DEFAULT_REDIS_FALLBACK_CREATES_PER_MIN,
    )
    return min(max_concurrent, max(1, cap_max)), min(creates_per_min, max(1, cap_rate))


def _is_platform_managed_browser_payload(
    payload: Mapping[str, Any] | None,
) -> bool:
    """Return True when the dispatch payload uses a platform-managed browser account."""
    if not isinstance(payload, Mapping):
        return False
    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    remote = metadata.get("remote_browser")
    if not isinstance(remote, Mapping):
        return False
    provider = _normalize_provider(str(remote.get("provider") or ""))
    if provider not in _MANAGED_BROWSER_PROVIDERS:
        return False
    agent = payload.get("agent")
    refs = agent.get("secret_refs") if isinstance(agent, Mapping) else None
    if isinstance(refs, Mapping):
        alias = str(remote.get("credential_alias") or "").strip()
        if alias and isinstance(refs.get(alias), Mapping):
            ref = refs[alias]
            if ref.get("purpose") == "browser_provider":
                return str(ref.get("manager") or "").strip() == "platform-config"
        browser_refs = [
            ref
            for ref in refs.values()
            if isinstance(ref, Mapping) and ref.get("purpose") == "browser_provider"
        ]
        if browser_refs:
            return all(
                str(ref.get("manager") or "").strip() == "platform-config"
                for ref in browser_refs
            )
    return not bool(str(remote.get("project_id") or "").strip())


def default_live_web_budget_usd() -> float:
    """Return the operator-configured default per-run live-web budget ceiling in USD."""
    return _operator_float(
        "ALK_LIVE_WEB_DEFAULT_BUDGET_USD", DEFAULT_LIVE_WEB_BUDGET_USD
    )


class RemoteBrowserCapacityError(HostedHarnessError):
    """Retryable error raised when provider account concurrency or create rate is full."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        reason: str = "capacity_exceeded",
        active_count: int = 0,
        max_concurrent: int = 0,
        creates_per_min: int = 0,
        retry_after_s: float | None = None,
    ) -> None:
        self.provider = str(provider)
        self.reason = str(reason)
        self.active_count = int(active_count)
        self.max_concurrent = int(max_concurrent)
        self.creates_per_min = int(creates_per_min)
        self.retry_after_s = retry_after_s
        code = (
            "remote_browser_rate_limited"
            if reason == "rate_limited"
            else "remote_browser_capacity_exceeded"
        )
        super().__init__(
            code,
            message,
            status_code=429,
            retryable=True,
            details={
                "provider": self.provider,
                "reason": self.reason,
                "active_count": self.active_count,
                "max_concurrent": self.max_concurrent,
                "creates_per_min": self.creates_per_min,
                "retry_after_s": self.retry_after_s,
            },
        )


class LiveWebBudgetExceededError(HostedHarnessError):
    """Fail-closed non-retryable error raised when estimated run cost exceeds budget."""

    def __init__(
        self,
        *,
        estimated_cost_usd: float,
        budget_usd: float,
        tasks: int,
        provider: str,
        message: str | None = None,
    ) -> None:
        self.estimated_cost_usd = float(estimated_cost_usd)
        self.budget_usd = float(budget_usd)
        self.tasks = int(tasks)
        self.provider = str(provider)
        super().__init__(
            "live_web_budget_exceeded",
            message
            or (
                f"Estimated live-web run cost (${self.estimated_cost_usd:.2f}) for "
                f"{self.tasks} task(s) on {self.provider} exceeds budget ceiling "
                f"(${self.budget_usd:.2f}); confirm budget to proceed."
            ),
            status_code=400,
            retryable=False,
            details={
                "estimated_cost_usd": round(self.estimated_cost_usd, 4),
                "budget_usd": round(self.budget_usd, 4),
                "tasks": self.tasks,
                "provider": self.provider,
            },
        )


@dataclass(frozen=True)
class LiveWebBudgetEstimate:
    """Computed pre-dispatch cost estimate for a cloud live-web run."""

    estimated_cost_usd: float
    budget_usd: float
    within_budget: bool
    tasks: int
    provider: str
    confirmed: bool = False


class _InMemorySemaphoreStore:
    """Thread-safe in-process fallback mirroring the Redis ZSET + token-bucket contract."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leases: dict[str, dict[str, float]] = {}
        self._buckets: dict[str, tuple[float, float]] = {}
        self._job_index: dict[str, tuple[str, str, str, bool]] = {}

    def acquire(
        self,
        sem_key: str,
        rate_key: str,
        *,
        org_id: str,
        provider: str,
        account_key: str,
        job_id: str,
        slots: int,
        now: float,
        ttl_s: float,
        max_concurrent: int,
        creates_per_min: int,
        record_index: bool = True,
        platform_managed: bool = False,
    ) -> tuple[int, int, float]:
        with self._lock:
            leases = self._leases.setdefault(sem_key, {})
            expired = [member for member, exp in leases.items() if exp <= now]
            for member in expired:
                del leases[member]

            prefix = f"{job_id}:"
            existing = [
                member
                for member in leases
                if member == job_id or member.startswith(prefix)
            ]
            other_active = len(leases) - len(existing)
            if other_active + slots > max_concurrent:
                return 0, len(leases), 0.0

            needed_new = max(0, slots - len(existing))
            rate_per_sec = creates_per_min / 60.0
            tokens, last_ts = self._buckets.get(rate_key, (float(creates_per_min), now))
            elapsed = max(0.0, now - last_ts)
            tokens = min(float(creates_per_min), tokens + elapsed * rate_per_sec)

            if needed_new > 0 and tokens < needed_new:
                retry_after_s = (needed_new - tokens) / rate_per_sec
                return -1, len(leases), retry_after_s

            if needed_new > 0:
                tokens -= needed_new
            self._buckets[rate_key] = (tokens, now)

            for member in existing:
                del leases[member]
            expiry = now + ttl_s
            for idx in range(slots):
                leases[f"{job_id}:{idx}"] = expiry
            if record_index:
                self._job_index[job_id] = (
                    org_id,
                    provider,
                    account_key,
                    platform_managed,
                )
            return 1, len(leases), 0.0

    def release(self, sem_key: str, *, job_id: str, delete_index: bool = True) -> int:
        with self._lock:
            leases = self._leases.get(sem_key)
            if delete_index:
                self._job_index.pop(job_id, None)
            if not leases:
                return 0
            prefix = f"{job_id}:"
            to_remove = [
                member
                for member in leases
                if member == job_id or member.startswith(prefix)
            ]
            for member in to_remove:
                del leases[member]
            return len(to_remove)

    def lookup_job(self, job_id: str) -> tuple[str, str, str, bool] | None:
        with self._lock:
            return self._job_index.get(job_id)

    def active_count(self, sem_key: str, *, now: float) -> int:
        with self._lock:
            leases = self._leases.get(sem_key)
            if not leases:
                return 0
            expired = [member for member, exp in leases.items() if exp <= now]
            for member in expired:
                del leases[member]
            return len(leases)


def _decode_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _resolve_default_redis_client() -> Any | None:
    try:
        from django.core.cache.backends.base import InvalidCacheBackendError
        from django_redis import get_redis_connection
    except ImportError as exc:
        logger.warning(
            "remote_browser_semaphore_redis_unavailable_in_process_fallback "
            "reason=import_error error=%s",
            _redact_urls_in_text(exc),
        )
        return None
    try:
        return get_redis_connection("default")
    except (
        InvalidCacheBackendError,
        NotImplementedError,
        AttributeError,
        OSError,
    ) as exc:
        logger.warning(
            "remote_browser_semaphore_redis_unavailable_in_process_fallback "
            "reason=%s error=%s",
            type(exc).__name__,
            _redact_urls_in_text(exc),
        )
        return None
    except Exception as exc:  # noqa: BLE001 - safe fallback when default cache is not Redis
        logger.warning(
            "remote_browser_semaphore_redis_unavailable_in_process_fallback "
            "reason=%s error=%s",
            type(exc).__name__,
            _redact_urls_in_text(exc),
        )
        return None


class RemoteBrowserAccountSemaphore:
    """Account-wide remote browser concurrency semaphore + creation rate limiter.

    Backed by Redis ZSET leases + token-bucket hash (via atomic Lua), with an
    in-process thread-safe fallback when Redis is unavailable in unit tests.
    """

    def __init__(
        self,
        *,
        redis_client: Any = None,
        lease_ttl_s: int = HARD_SESSION_CEILING_S,
        max_concurrent: int | None = None,
        creates_per_min: int | None = None,
        platform_org_max_concurrent: int | None = None,
        platform_org_creates_per_min: int | None = None,
        clock: Callable[[], float] | None = None,
        use_default_redis: bool = True,
    ) -> None:
        self._explicit_redis = redis_client
        self._use_default_redis = use_default_redis
        self._lease_ttl_s = max(1, min(int(lease_ttl_s), HARD_SESSION_CEILING_S))
        self._max_concurrent_override = max_concurrent
        self._creates_per_min_override = creates_per_min
        self._platform_org_max_override = platform_org_max_concurrent
        self._platform_org_rate_override = platform_org_creates_per_min
        self._clock = clock or time.time
        self._local = _InMemorySemaphoreStore()
        self._client_lock = threading.Lock()

    @staticmethod
    def semaphore_key(org_id: Any, provider: str, account_key: str) -> str:
        return (
            f"{_SEM_KEY_PREFIX}:{str(org_id).strip()}:"
            f"{_normalize_provider(provider)}:{_normalize_account_key(account_key)}"
        )

    @staticmethod
    def rate_key(org_id: Any, provider: str, account_key: str) -> str:
        return (
            f"{_RATE_KEY_PREFIX}:{str(org_id).strip()}:"
            f"{_normalize_provider(provider)}:{_normalize_account_key(account_key)}"
        )

    @staticmethod
    def platform_semaphore_key(provider: str) -> str:
        return RemoteBrowserAccountSemaphore.semaphore_key(
            PLATFORM_ACCOUNT_ORG_ID, provider, PLATFORM_ACCOUNT_KEY
        )

    @staticmethod
    def platform_rate_key(provider: str) -> str:
        return RemoteBrowserAccountSemaphore.rate_key(
            PLATFORM_ACCOUNT_ORG_ID, provider, PLATFORM_ACCOUNT_KEY
        )

    @staticmethod
    def job_index_key(job_id: Any) -> str:
        return f"{_JOB_INDEX_PREFIX}:{str(job_id).strip()}"

    def _limits_for(self, provider: str) -> tuple[int, int]:
        op_max, op_rate = provider_semaphore_limits(provider)
        max_concurrent = (
            max(1, int(self._max_concurrent_override))
            if self._max_concurrent_override is not None
            else op_max
        )
        creates_per_min = (
            max(1, int(self._creates_per_min_override))
            if self._creates_per_min_override is not None
            else op_rate
        )
        return max_concurrent, creates_per_min

    def _platform_org_limits_for(
        self, provider: str, *, max_concurrent: int, creates_per_min: int
    ) -> tuple[int, int]:
        op_org_max, op_org_rate = platform_org_subquota_limits(
            provider, max_concurrent=max_concurrent, creates_per_min=creates_per_min
        )
        org_max = (
            min(max_concurrent, max(1, int(self._platform_org_max_override)))
            if self._platform_org_max_override is not None
            else op_org_max
        )
        org_rate = (
            min(creates_per_min, max(1, int(self._platform_org_rate_override)))
            if self._platform_org_rate_override is not None
            else op_org_rate
        )
        return org_max, org_rate

    def _redis(self) -> Any | None:
        if self._explicit_redis is not None:
            return self._explicit_redis
        if not self._use_default_redis:
            return None
        return _resolve_default_redis_client()

    def _acquire_via_redis(
        self,
        client: Any,
        *,
        sem_key: str,
        rate_key: str,
        job_key: str,
        org_id: str,
        provider: str,
        account_key: str,
        job_id: str,
        slots: int,
        now: float,
        ttl_s: float,
        max_concurrent: int,
        creates_per_min: int,
        job_meta_override: str | None = None,
    ) -> tuple[int, int, float]:
        job_meta = job_meta_override or f"{org_id}\x1f{provider}\x1f{account_key}"
        if callable(getattr(client, "eval", None)):
            try:
                raw = client.eval(
                    _ACQUIRE_LUA,
                    3,
                    sem_key,
                    rate_key,
                    job_key,
                    str(now),
                    str(ttl_s),
                    str(max_concurrent),
                    str(creates_per_min),
                    str(slots),
                    job_id,
                    job_meta,
                )
                status = int(raw[0])
                active = int(raw[1])
                retry_ms = int(raw[2])
                return status, active, retry_ms / 1000.0
            except NotImplementedError:
                pass

        # Fallback for lightweight mock Redis clients exposing ZSET/Hash commands directly.
        with self._client_lock:
            client.zremrangebyscore(sem_key, "-inf", now)
            members = [_decode_str(m) for m in client.zrange(sem_key, 0, -1)]
            prefix = f"{job_id}:"
            existing = [m for m in members if m == job_id or m.startswith(prefix)]
            other_active = len(members) - len(existing)
            if other_active + slots > max_concurrent:
                return 0, len(members), 0.0

            needed_new = max(0, slots - len(existing))
            rate_per_sec = creates_per_min / 60.0
            raw_bucket = client.hgetall(rate_key) or {}
            bucket = {_decode_str(k): _decode_str(v) for k, v in raw_bucket.items()}
            if "tokens" in bucket and "ts" in bucket:
                tokens = float(bucket["tokens"])
                last_ts = float(bucket["ts"])
                elapsed = max(0.0, now - last_ts)
                tokens = min(float(creates_per_min), tokens + elapsed * rate_per_sec)
            else:
                tokens = float(creates_per_min)

            if needed_new > 0 and tokens < needed_new:
                return -1, len(members), (needed_new - tokens) / rate_per_sec

            if needed_new > 0:
                tokens -= needed_new
            client.hset(rate_key, mapping={"tokens": str(tokens), "ts": str(now)})
            rate_ttl = max(120, int(ttl_s) + 60)
            client.expire(rate_key, rate_ttl)

            if existing:
                client.zrem(sem_key, *existing)
            expiry = now + ttl_s
            client.zadd(sem_key, {f"{job_id}:{idx}": expiry for idx in range(slots)})
            sem_ttl = max(60, int(ttl_s) + 60)
            client.expire(sem_key, sem_ttl)
            if callable(getattr(client, "set", None)):
                client.set(job_key, job_meta, ex=sem_ttl)
            return 1, other_active + slots, 0.0

    def _acquire_single(
        self,
        *,
        org_str: str,
        normalized_provider: str,
        acct_str: str,
        job_str: str,
        slot_count: int,
        now: float,
        ttl_s: float,
        max_concurrent: int,
        creates_per_min: int,
        capacity_reason: str = "capacity_exceeded",
        record_index: bool = True,
        platform_managed: bool = False,
        index_org_id: str | None = None,
        index_account_key: str | None = None,
    ) -> None:
        sem_key = self.semaphore_key(org_str, normalized_provider, acct_str)
        r_key = self.rate_key(org_str, normalized_provider, acct_str)
        j_key = self.job_index_key(job_str)
        idx_org = index_org_id or org_str
        idx_acct = index_account_key or acct_str
        job_meta_override = (
            f"{idx_org}\x1f{normalized_provider}\x1f{idx_acct}\x1fplatform"
            if platform_managed
            else f"{idx_org}\x1f{normalized_provider}\x1f{idx_acct}"
        )

        client = self._redis()
        eff_max = max_concurrent
        eff_rate = creates_per_min
        status: int
        active: int
        retry_after_s: float
        if client is not None:
            try:
                status, active, retry_after_s = self._acquire_via_redis(
                    client,
                    sem_key=sem_key,
                    rate_key=r_key,
                    job_key=j_key,
                    org_id=idx_org,
                    provider=normalized_provider,
                    account_key=idx_acct,
                    job_id=job_str,
                    slots=slot_count,
                    now=now,
                    ttl_s=ttl_s,
                    max_concurrent=max_concurrent,
                    creates_per_min=creates_per_min,
                    job_meta_override=job_meta_override,
                )
            except Exception as exc:
                if self._explicit_redis is not None:
                    raise
                eff_max, eff_rate = redis_fallback_limits(
                    max_concurrent=max_concurrent, creates_per_min=creates_per_min
                )
                logger.warning(
                    "remote_browser_semaphore_redis_unavailable_fallback "
                    "key=%s fallback_max=%d fallback_rate=%d error_type=%s error=%s",
                    _redact_urls_in_text(sem_key),
                    eff_max,
                    eff_rate,
                    type(exc).__name__,
                    _redact_urls_in_text(exc),
                )
                status, active, retry_after_s = self._local.acquire(
                    sem_key,
                    r_key,
                    org_id=idx_org,
                    provider=normalized_provider,
                    account_key=idx_acct,
                    job_id=job_str,
                    slots=slot_count,
                    now=now,
                    ttl_s=ttl_s,
                    max_concurrent=eff_max,
                    creates_per_min=eff_rate,
                    record_index=record_index,
                    platform_managed=platform_managed,
                )
        else:
            if self._use_default_redis:
                eff_max, eff_rate = redis_fallback_limits(
                    max_concurrent=max_concurrent, creates_per_min=creates_per_min
                )
            status, active, retry_after_s = self._local.acquire(
                sem_key,
                r_key,
                org_id=idx_org,
                provider=normalized_provider,
                account_key=idx_acct,
                job_id=job_str,
                slots=slot_count,
                now=now,
                ttl_s=ttl_s,
                max_concurrent=eff_max,
                creates_per_min=eff_rate,
                record_index=record_index,
                platform_managed=platform_managed,
            )

        if status == 0:
            raise RemoteBrowserCapacityError(
                f"Remote browser concurrency limit reached for {normalized_provider} "
                f"({active}/{eff_max} active, requested {slot_count}).",
                provider=normalized_provider,
                reason=capacity_reason,
                active_count=active,
                max_concurrent=eff_max,
                creates_per_min=eff_rate,
            )
        if status == -1:
            raise RemoteBrowserCapacityError(
                f"Remote browser session creation rate limit exceeded for "
                f"{normalized_provider} ({eff_rate}/min).",
                provider=normalized_provider,
                reason="rate_limited",
                active_count=active,
                max_concurrent=eff_max,
                creates_per_min=eff_rate,
                retry_after_s=round(max(0.01, retry_after_s), 3),
            )

    def acquire(
        self,
        org_id: Any,
        provider: str,
        account_key: str,
        *,
        job_id: Any,
        slots: int = 1,
        lease_ttl_s: int | None = None,
        platform_managed: bool = False,
    ) -> list[str]:
        """Atomically acquire ``slots`` concurrent session leases for ``job_id``."""
        normalized_provider = _normalize_provider(provider)
        org_str = str(org_id or "default").strip()
        acct_str = _normalize_account_key(account_key)
        job_str = str(job_id or "").strip()
        if not job_str:
            raise ValueError("job_id is required to acquire remote browser semaphore")
        if int(slots) < 1:
            raise ValueError("slots must be >= 1")
        slot_count = int(slots)
        ttl_s = (
            max(1, min(int(lease_ttl_s), HARD_SESSION_CEILING_S))
            if lease_ttl_s is not None
            else self._lease_ttl_s
        )
        max_concurrent, creates_per_min = self._limits_for(normalized_provider)
        now = float(self._clock())

        if platform_managed:
            org_max, org_rate = self._platform_org_limits_for(
                normalized_provider,
                max_concurrent=max_concurrent,
                creates_per_min=creates_per_min,
            )
            # 1. Enforce bounded per-org sub-quota so no single org can starve the shared account.
            self._acquire_single(
                org_str=org_str,
                normalized_provider=normalized_provider,
                acct_str=PLATFORM_ACCOUNT_KEY,
                job_str=job_str,
                slot_count=slot_count,
                now=now,
                ttl_s=float(ttl_s),
                max_concurrent=org_max,
                creates_per_min=org_rate,
                capacity_reason="org_subquota_exceeded",
                record_index=False,
                platform_managed=True,
                index_org_id=org_str,
                index_account_key=PLATFORM_ACCOUNT_KEY,
            )
            # 2. Enforce shared platform-account cap across all orgs; roll back org sub-quota on failure.
            try:
                self._acquire_single(
                    org_str=PLATFORM_ACCOUNT_ORG_ID,
                    normalized_provider=normalized_provider,
                    acct_str=PLATFORM_ACCOUNT_KEY,
                    job_str=job_str,
                    slot_count=slot_count,
                    now=now,
                    ttl_s=float(ttl_s),
                    max_concurrent=max_concurrent,
                    creates_per_min=creates_per_min,
                    capacity_reason="capacity_exceeded",
                    record_index=True,
                    platform_managed=True,
                    index_org_id=org_str,
                    index_account_key=PLATFORM_ACCOUNT_KEY,
                )
            except Exception:
                self._release_single(
                    org_str,
                    normalized_provider,
                    PLATFORM_ACCOUNT_KEY,
                    job_id=job_str,
                    delete_index=True,
                )
                raise
            return [f"{job_str}:{idx}" for idx in range(slot_count)]

        self._acquire_single(
            org_str=org_str,
            normalized_provider=normalized_provider,
            acct_str=acct_str,
            job_str=job_str,
            slot_count=slot_count,
            now=now,
            ttl_s=float(ttl_s),
            max_concurrent=max_concurrent,
            creates_per_min=creates_per_min,
        )
        return [f"{job_str}:{idx}" for idx in range(slot_count)]

    def _release_single(
        self,
        org_str: str,
        normalized_provider: str,
        acct_str: str,
        *,
        job_id: str,
        delete_index: bool = True,
    ) -> int:
        sem_key = self.semaphore_key(org_str, normalized_provider, acct_str)
        j_key = self.job_index_key(job_id)

        client = self._redis()
        if client is not None:
            try:
                if delete_index and callable(getattr(client, "eval", None)):
                    try:
                        return int(client.eval(_RELEASE_LUA, 2, sem_key, j_key, job_id))
                    except NotImplementedError:
                        pass
                with self._client_lock:
                    members = [_decode_str(m) for m in client.zrange(sem_key, 0, -1)]
                    prefix = f"{job_id}:"
                    to_remove = [
                        m for m in members if m == job_id or m.startswith(prefix)
                    ]
                    removed = int(client.zrem(sem_key, *to_remove)) if to_remove else 0
                    if delete_index and callable(getattr(client, "delete", None)):
                        client.delete(j_key)
                    return removed
            except Exception as exc:
                if self._explicit_redis is not None:
                    raise
                logger.warning(
                    "remote_browser_semaphore_release_redis_fallback "
                    "key=%s error_type=%s error=%s",
                    _redact_urls_in_text(sem_key),
                    type(exc).__name__,
                    _redact_urls_in_text(exc),
                )
        return self._local.release(sem_key, job_id=job_id, delete_index=delete_index)

    def release(
        self,
        org_id: Any,
        provider: str,
        account_key: str,
        *,
        job_id: Any,
        platform_managed: bool = False,
    ) -> int:
        """Idempotently release all leases held by ``job_id``."""
        normalized_provider = _normalize_provider(provider)
        org_str = str(org_id or "default").strip()
        acct_str = _normalize_account_key(account_key)
        job_str = str(job_id or "").strip()
        if not job_str:
            return 0
        if platform_managed:
            org_removed = self._release_single(
                org_str,
                normalized_provider,
                PLATFORM_ACCOUNT_KEY,
                job_id=job_str,
                delete_index=False,
            )
            platform_removed = self._release_single(
                PLATFORM_ACCOUNT_ORG_ID,
                normalized_provider,
                PLATFORM_ACCOUNT_KEY,
                job_id=job_str,
                delete_index=True,
            )
            return max(platform_removed, org_removed)
        return self._release_single(
            org_str, normalized_provider, acct_str, job_id=job_str
        )

    def release_by_job_id(self, job_id: Any) -> int:
        """Release leases for ``job_id`` using the stored reverse index."""
        job_str = str(job_id or "").strip()
        if not job_str:
            return 0
        j_key = self.job_index_key(job_str)
        client = self._redis()
        if client is not None and callable(getattr(client, "get", None)):
            try:
                raw_meta = client.get(j_key)
                if raw_meta is not None:
                    parts = _decode_str(raw_meta).split("\x1f")
                    if len(parts) in (3, 4):
                        return self.release(
                            parts[0],
                            parts[1],
                            parts[2],
                            job_id=job_str,
                            platform_managed=(
                                len(parts) == 4 and parts[3] == "platform"
                            ),
                        )
            except Exception as exc:
                if self._explicit_redis is not None:
                    raise
                logger.warning(
                    "remote_browser_semaphore_index_lookup_failed "
                    "job_id=%s error_type=%s error=%s",
                    job_str,
                    type(exc).__name__,
                    _redact_urls_in_text(exc),
                )
        local_meta = self._local.lookup_job(job_str)
        if local_meta is not None:
            return self.release(
                local_meta[0],
                local_meta[1],
                local_meta[2],
                job_id=job_str,
                platform_managed=local_meta[3],
            )
        return 0

    def platform_active_count(self, provider: str) -> int:
        """Return live non-expired lease count on the shared platform account for ``provider``."""
        return self.active_count(
            PLATFORM_ACCOUNT_ORG_ID, provider, PLATFORM_ACCOUNT_KEY
        )

    def active_count(self, org_id: Any, provider: str, account_key: str) -> int:
        """Return live non-expired lease count for ``(org_id, provider, account_key)``."""
        normalized_provider = _normalize_provider(provider)
        sem_key = self.semaphore_key(
            str(org_id or "default").strip(),
            normalized_provider,
            _normalize_account_key(account_key),
        )
        now = float(self._clock())
        client = self._redis()
        if client is not None:
            try:
                if callable(getattr(client, "eval", None)):
                    try:
                        return int(client.eval(_ACTIVE_COUNT_LUA, 1, sem_key, str(now)))
                    except NotImplementedError:
                        pass
                with self._client_lock:
                    client.zremrangebyscore(sem_key, "-inf", now)
                    return int(client.zcard(sem_key))
            except Exception as exc:
                if self._explicit_redis is not None:
                    raise
                logger.warning(
                    "remote_browser_semaphore_active_count_redis_fallback "
                    "key=%s error_type=%s error=%s",
                    _redact_urls_in_text(sem_key),
                    type(exc).__name__,
                    _redact_urls_in_text(exc),
                )
        return self._local.active_count(sem_key, now=now)


_DEFAULT_SEMAPHORE = RemoteBrowserAccountSemaphore()


def get_default_semaphore() -> RemoteBrowserAccountSemaphore:
    return _DEFAULT_SEMAPHORE


def acquire_remote_browser_semaphore(
    org_id: Any,
    provider: str,
    account_key: str,
    *,
    job_id: Any,
    slots: int = 1,
    lease_ttl_s: int | None = None,
    platform_managed: bool = False,
    semaphore: RemoteBrowserAccountSemaphore | None = None,
) -> list[str]:
    sem = semaphore or _DEFAULT_SEMAPHORE
    return sem.acquire(
        org_id,
        provider,
        account_key,
        job_id=job_id,
        slots=slots,
        lease_ttl_s=lease_ttl_s,
        platform_managed=platform_managed,
    )


def release_remote_browser_semaphore(
    org_id: Any,
    provider: str,
    account_key: str,
    *,
    job_id: Any,
    platform_managed: bool = False,
    semaphore: RemoteBrowserAccountSemaphore | None = None,
) -> int:
    sem = semaphore or _DEFAULT_SEMAPHORE
    return sem.release(
        org_id,
        provider,
        account_key,
        job_id=job_id,
        platform_managed=platform_managed,
    )


def _remote_browser_identity(
    payload: Mapping[str, Any] | None,
    *,
    job: Any = None,
) -> tuple[str, str, str, int, int] | None:
    """Extract ``(org_id, provider, account_key, slots, lease_ttl_s)`` for a live-web job."""
    if not isinstance(payload, Mapping):
        return None
    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    remote = metadata.get("remote_browser")
    if not isinstance(remote, Mapping):
        return None
    provider = str(remote.get("provider") or "").strip().lower()
    if not provider:
        return None
    org_id = str(
        getattr(job, "organization_id", None)
        or payload.get("organization_id")
        or "default"
    ).strip()
    raw_project_id = str(remote.get("project_id") or "").strip()
    raw_credential_alias = str(remote.get("credential_alias") or "").strip()
    raw_endpoint = str(remote.get("endpoint") or "").strip()
    if raw_project_id:
        account_key = _normalize_account_key(raw_project_id)
    elif raw_credential_alias:
        account_key = _normalize_account_key(raw_credential_alias)
    elif raw_endpoint:
        account_key = _hash_endpoint_account_key(raw_endpoint)
    else:
        account_key = "default"
    from simulate.services import url_gym

    if url_gym.is_website_job(payload):
        slots = 1
    else:
        runtime = payload.get("runtime")
        raw_parallelism = (
            runtime.get("parallelism") if isinstance(runtime, Mapping) else None
        )
        try:
            slots = max(1, int(raw_parallelism or 1))
        except (TypeError, ValueError):
            slots = 1
    raw_timeout = remote.get("session_timeout_s")
    try:
        lease_ttl_s = max(
            1, min(int(raw_timeout or HARD_SESSION_CEILING_S), HARD_SESSION_CEILING_S)
        )
    except (TypeError, ValueError):
        lease_ttl_s = HARD_SESSION_CEILING_S
    return org_id, provider, account_key, slots, lease_ttl_s


def acquire_remote_browser_semaphore_for_job(
    dispatch_payload: Mapping[str, Any],
    *,
    job: Any,
    semaphore: RemoteBrowserAccountSemaphore | None = None,
) -> list[str]:
    """Acquire account semaphore leases for a hosted dispatch payload if live-web."""
    job_id = getattr(job, "id", None)
    if job_id is None:
        return []
    identity = _remote_browser_identity(dispatch_payload, job=job)
    if identity is None:
        return []
    org_id, provider, account_key, slots, lease_ttl_s = identity
    return acquire_remote_browser_semaphore(
        org_id,
        provider,
        account_key,
        job_id=str(job_id),
        slots=slots,
        lease_ttl_s=lease_ttl_s,
        platform_managed=_is_platform_managed_browser_payload(dispatch_payload),
        semaphore=semaphore,
    )


def release_remote_browser_semaphore_for_job(
    job: Any,
    *,
    semaphore: RemoteBrowserAccountSemaphore | None = None,
) -> int:
    """Idempotently release any semaphore lease associated with ``job``."""
    job_id = getattr(job, "id", None)
    if job_id is None:
        return 0
    sem = semaphore or _DEFAULT_SEMAPHORE
    released = sem.release_by_job_id(str(job_id))
    if released:
        return released
    payload = getattr(job, "payload", None)
    identity = _remote_browser_identity(payload, job=job)
    effective_payload = payload
    if identity is None and isinstance(payload, Mapping):
        from simulate.services import url_gym

        if url_gym.is_website_job(payload):
            effective_payload = url_gym.with_website_remote_browser(payload)
            identity = _remote_browser_identity(effective_payload, job=job)
    if identity is not None:
        org_id, provider, account_key, _slots, _ttl = identity
        return sem.release(
            org_id,
            provider,
            account_key,
            job_id=str(job_id),
            platform_managed=_is_platform_managed_browser_payload(effective_payload),
        )
    return 0


def check_live_web_run_budget(
    *,
    tasks: int,
    provider: str,
    avg_minutes: float | None = None,
    hourly_rate_usd: float | None = None,
    est_mb_per_task: float | None = None,
    gb_rate_usd: float | None = None,
    budget_usd: float | None = None,
    budget_confirmed: bool = False,
    proxy_mode: str = "none",
    block_heavy_media: bool = True,
) -> LiveWebBudgetEstimate:
    """Fail-closed cost guard for cloud live-web runs before dispatch."""
    normalized_provider = _normalize_provider(provider)
    task_count = max(0, int(tasks))
    minutes = (
        float(avg_minutes)
        if avg_minutes is not None
        else _operator_float(
            "ALK_LIVE_WEB_EST_AVG_MINUTES", DEFAULT_AVG_MINUTES_PER_TASK
        )
    )
    hourly = (
        float(hourly_rate_usd)
        if hourly_rate_usd is not None
        else _operator_float(
            f"ALK_LIVE_WEB_HOURLY_RATE_USD_{normalized_provider.upper()}",
            DEFAULT_PROVIDER_HOURLY_RATES_USD.get(normalized_provider, 0.12),
        )
    )
    if est_mb_per_task is not None:
        mb_per_task = float(est_mb_per_task)
    else:
        default_mb = (
            DEFAULT_EST_MB_PER_TASK
            if block_heavy_media
            else DEFAULT_EST_MB_PER_TASK_UNBLOCKED
        )
        mb_per_task = _operator_float("ALK_LIVE_WEB_EST_MB_PER_TASK", default_mb)
    if gb_rate_usd is not None:
        gb_rate = float(gb_rate_usd)
    else:
        normalized_proxy = str(proxy_mode or "none").strip().lower()
        default_gb = (
            DEFAULT_RESIDENTIAL_GB_RATE_USD
            if normalized_proxy == "provider_residential"
            else DEFAULT_GB_RATE_USD
        )
        gb_rate = _operator_float("ALK_LIVE_WEB_GB_RATE_USD", default_gb)

    ceiling = (
        float(budget_usd) if budget_usd is not None else default_live_web_budget_usd()
    )
    estimated_cost = task_count * (max(0.0, minutes) / 60.0) * max(
        0.0, hourly
    ) + task_count * (max(0.0, mb_per_task) / 1024.0) * max(0.0, gb_rate)
    within_budget = estimated_cost <= ceiling
    if not within_budget and not budget_confirmed:
        raise LiveWebBudgetExceededError(
            estimated_cost_usd=estimated_cost,
            budget_usd=ceiling,
            tasks=task_count,
            provider=normalized_provider,
        )
    return LiveWebBudgetEstimate(
        estimated_cost_usd=estimated_cost,
        budget_usd=ceiling,
        within_budget=within_budget,
        tasks=task_count,
        provider=normalized_provider,
        confirmed=bool(budget_confirmed),
    )


def check_live_web_run_budget_for_dispatch(
    dispatch_payload: Any,
    *,
    job: Any = None,
    budget_usd: float | None = None,
) -> LiveWebBudgetEstimate | None:
    """Evaluate the pre-dispatch live-web budget guard if ``remote_browser`` is configured."""
    if not isinstance(dispatch_payload, Mapping):
        return None
    metadata = dispatch_payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    remote = metadata.get("remote_browser")
    if not isinstance(remote, Mapping):
        return None
    provider = str(remote.get("provider") or "").strip().lower()
    if not provider:
        return None

    scenarios = dispatch_payload.get("scenarios")
    if isinstance(scenarios, list) and len(scenarios) > 0:
        tasks = len(scenarios)
    else:
        raw_count = (
            getattr(job, "scenario_count", None)
            or dispatch_payload.get("scenario_count")
            or 1
        )
        try:
            tasks = max(1, int(raw_count))
        except (TypeError, ValueError):
            tasks = 1

    raw_trials = dispatch_payload.get("trials") or metadata.get("trials") or 1
    try:
        trials = max(1, int(raw_trials))
    except (TypeError, ValueError):
        trials = 1

    proxy = remote.get("proxy")
    proxy_mode = (
        str(proxy.get("mode") or "none").strip().lower()
        if isinstance(proxy, Mapping)
        else "none"
    )
    block_heavy_media = bool(remote.get("block_heavy_media", True))
    budget_confirmed = bool(metadata.get("live_web_budget_confirmed", False))

    resolved_budget = budget_usd
    if resolved_budget is None and job is not None:
        org = getattr(job, "organization", None)
        org_budget = getattr(org, "live_web_budget_usd", None)
        if org_budget is not None:
            resolved_budget = float(org_budget)

    return check_live_web_run_budget(
        tasks=tasks * trials,
        provider=provider,
        budget_usd=resolved_budget,
        budget_confirmed=budget_confirmed,
        proxy_mode=proxy_mode,
        block_heavy_media=block_heavy_media,
    )


def _default_is_job_terminal(job_id: str) -> bool:
    """Return True if ``HostedHarnessJob(id=job_id)`` is terminal or missing."""
    from simulate.models import HostedHarnessJob

    try:
        parsed_id = uuid.UUID(str(job_id))
    except (ValueError, TypeError, AttributeError):
        return True
    state = (
        HostedHarnessJob.no_workspace_objects.filter(id=parsed_id)
        .values_list("state", flat=True)
        .first()
    )
    if state is None:
        return True
    return state in {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }


def _parse_created_at_ts(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, datetime):
        return raw.timestamp()
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.fromisoformat(
                raw.strip().replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            return None
    return None


def _extract_job_id_from_tag_value(value: Any, *, tag_prefix: str) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(tag_prefix):
            job_id = stripped[len(tag_prefix) :].strip()
            return job_id or None
    return None


def _extract_session_fields(
    session: Any, *, tag_prefix: str
) -> tuple[str | None, str | None, float | None, str | None, str | None]:
    """Return ``(session_id, job_id, created_at_ts, org_id, account_key)``."""
    if isinstance(session, Mapping):
        getter = session.get
    else:

        def getter(key: str, default: Any = None) -> Any:
            return getattr(session, key, default)

    raw_sid = getter("session_id") or getter("id")
    session_id = str(raw_sid).strip() if raw_sid else None

    tag_key = tag_prefix.rstrip("=")
    job_id: str | None = None
    direct_job_id = getter("job_id")
    if direct_job_id:
        job_id = str(direct_job_id).strip() or None

    if job_id is None:
        for container_name in ("tags", "metadata", "user_metadata"):
            container = getter(container_name)
            if isinstance(container, Mapping):
                candidate = container.get(tag_key)
                if candidate:
                    job_id = str(candidate).strip() or None
                    break
            elif isinstance(container, (list, tuple, set)):
                for item in container:
                    parsed = _extract_job_id_from_tag_value(item, tag_prefix=tag_prefix)
                    if parsed:
                        job_id = parsed
                        break
                if job_id:
                    break

    if job_id is None:
        raw_tag = getter("tag")
        job_id = _extract_job_id_from_tag_value(raw_tag, tag_prefix=tag_prefix)

    created_at_ts = _parse_created_at_ts(getter("created_at") or getter("started_at"))
    org_id = getter("org_id") or getter("organization_id")
    account_key = getter("account_key") or getter("project_id")
    if not org_id or not account_key:
        for container_name in ("tags", "metadata", "user_metadata"):
            container = getter(container_name)
            if isinstance(container, Mapping):
                org_id = (
                    org_id
                    or container.get("org_id")
                    or container.get("organization_id")
                )
                account_key = (
                    account_key
                    or container.get("account_key")
                    or container.get("project_id")
                )
    return (
        session_id,
        job_id,
        created_at_ts,
        str(org_id).strip() if org_id else None,
        str(account_key).strip() if account_key else None,
    )


def _list_provider_sessions(
    client: Any, *, tag_prefix: str, provider_name: str = ""
) -> list[Any]:
    list_fn = getattr(client, "list_sessions", None)
    if not callable(list_fn):
        return []
    try:
        return list(list_fn(tag=tag_prefix) or [])
    except TypeError:
        logger.warning(
            "remote_browser_orphan_sweep_provider_lacks_tag_filter "
            "provider=%s client=%s; skipping provider",
            provider_name or "unknown",
            type(client).__name__,
        )
        return []


def _close_provider_session(client: Any, session_id: str) -> None:
    close_fn = getattr(client, "close_session", None) or getattr(
        client, "release_session", None
    )
    if not callable(close_fn):
        raise AttributeError(
            f"provider client {type(client).__name__} has no close_session method"
        )
    close_fn(session_id)


def _resolve_configured_provider_clients() -> dict[str, Any]:
    """Resolve configured cloud browser provider sweeper clients (empty if none)."""
    resolver = getattr(settings, "ALK_REMOTE_BROWSER_SWEEPER_CLIENTS", None)
    if isinstance(resolver, str):
        dotted_path = resolver.strip()
        if not dotted_path:
            return {}
        try:
            from django.utils.module_loading import import_string

            resolver = import_string(dotted_path)
        except Exception as exc:  # noqa: BLE001 - misconfigured path must not crash sweep
            logger.warning(
                "remote_browser_sweeper_clients_import_failed "
                "path=%s error_type=%s error=%s",
                dotted_path,
                type(exc).__name__,
                _redact_urls_in_text(exc),
            )
            return {}
    if callable(resolver):
        return dict(resolver() or {})
    if isinstance(resolver, Mapping):
        return dict(resolver)
    return {}


def sweep_orphan_remote_browser_sessions(
    *,
    provider_clients: Mapping[str, Any] | None = None,
    is_job_terminal: Callable[[str], bool] | None = None,
    semaphore: RemoteBrowserAccountSemaphore | None = None,
    tag_prefix: str = "alk_job=",
    max_session_age_s: float = HARD_SESSION_CEILING_S,
    now: float | None = None,
) -> dict[str, int]:
    """Release remote browser sessions whose owning job is terminal, missing, or expired.

    Idempotently closes orphaned provider sessions and clears any lingering
    semaphore leases for those jobs. Untagged sessions (``job_id is None``) are
    never closed so shared provider accounts remain safe. Per-session terminal
    lookup or close failures are logged and counted in ``failed_sessions``
    without aborting the sweep.
    """
    clients = (
        dict(provider_clients)
        if provider_clients is not None
        else _resolve_configured_provider_clients()
    )
    terminal_check = is_job_terminal or _default_is_job_terminal
    sem = semaphore or _DEFAULT_SEMAPHORE
    current_ts = float(now) if now is not None else time.time()

    checked_sessions = 0
    released_sessions = 0
    failed_sessions = 0
    skipped_active_sessions = 0

    for provider_name, client in clients.items():
        try:
            sessions = _list_provider_sessions(
                client, tag_prefix=tag_prefix, provider_name=provider_name
            )
        except Exception as exc:  # noqa: BLE001 - one failing provider must not abort sweep
            logger.warning(
                "remote_browser_orphan_sweep_list_failed "
                "provider=%s error_type=%s error=%s",
                provider_name,
                type(exc).__name__,
                _redact_urls_in_text(exc),
            )
            continue

        for session in sessions:
            checked_sessions += 1
            session_id, job_id, created_at_ts, org_id, account_key = (
                _extract_session_fields(session, tag_prefix=tag_prefix)
            )
            if not session_id:
                failed_sessions += 1
                logger.warning(
                    "remote_browser_orphan_sweep_missing_session_id provider=%s",
                    provider_name,
                )
                continue

            if job_id is None:
                skipped_active_sessions += 1
                continue

            is_expired = created_at_ts is not None and (
                current_ts - created_at_ts
            ) > float(max_session_age_s)
            try:
                is_orphan = is_expired or bool(terminal_check(job_id))
                if not is_orphan:
                    skipped_active_sessions += 1
                    continue
                _close_provider_session(client, session_id)
                released_sessions += 1
            except Exception as exc:  # noqa: BLE001 - continue sweeping remaining orphans
                failed_sessions += 1
                logger.warning(
                    "remote_browser_orphan_sweep_close_failed "
                    "provider=%s session_id=%s job_id=%s error_type=%s error=%s",
                    provider_name,
                    session_id,
                    job_id,
                    type(exc).__name__,
                    _redact_urls_in_text(exc),
                )
                continue

            try:
                if org_id and account_key:
                    sem.release(org_id, provider_name, account_key, job_id=job_id)
                sem.release_by_job_id(job_id)
            except Exception as exc:  # noqa: BLE001 - best-effort semaphore cleanup
                logger.warning(
                    "remote_browser_orphan_sweep_semaphore_release_failed "
                    "provider=%s session_id=%s job_id=%s error_type=%s error=%s",
                    provider_name,
                    session_id,
                    job_id,
                    type(exc).__name__,
                    _redact_urls_in_text(exc),
                )

    return {
        "checked_sessions": checked_sessions,
        "released_sessions": released_sessions,
        "failed_sessions": failed_sessions,
        "skipped_active_sessions": skipped_active_sessions,
    }
