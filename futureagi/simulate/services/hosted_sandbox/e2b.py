from __future__ import annotations

import inspect
import random
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import structlog
from django.conf import settings

from .base import (
    SandboxCapacityError,
    SandboxCommand,
    SandboxCommandLogs,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxExecResult,
    SandboxFileNotFoundError,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderRetryableError,
    SandboxProviderUnavailableError,
    SandboxRuntimeProvider,
    SandboxSnapshotInfo,
    SandboxSummary,
)
from .command_env import hosted_command_env
from .guest_files import capped_file_head

logger = structlog.get_logger(__name__)

# The guest sizes this log. Stay above hosted_harness_diagnostics' 2 MiB and
# 512 KiB cuts.
_COMMAND_LOG_CEILING_BYTES = 16 * 1024 * 1024
# Time to move a whole ceiling's base64 out of the guest; a caller may allow more.
_COMMAND_LOG_READ_TIMEOUT_SECONDS = 60
_COMMAND_LOG_OVER_CEILING = (
    f"[command log exceeded the {_COMMAND_LOG_CEILING_BYTES >> 20} MiB read ceiling]"
)
# An exit status is a few digits.
_EXIT_FILE_CAP_BYTES = 32

_E2B_STATUS_PREFIX_RE = re.compile(r"^(\d{3}):")
_PLATFORM_SLOT_KEY = "alk:hosted_sandbox:e2b:slots"
_DEFAULT_PLATFORM_CONCURRENCY_CAP = 80
_PENDING_SLOT_MIN_LEASE_SECONDS = 180
_SLOT_TTL_BUFFER_SECONDS = 60
_MIN_SLOT_LEASE_SECONDS = 120
_MIN_PAUSED_RETENTION_SECONDS = 3600
_DEFAULT_E2B_LEASE_TTL_SECONDS = 1800
_SANDBOX_LEASE_CACHE_PREFIX = "hosted_sandbox:lease_expires_at:"
_SANDBOX_LEASE_CACHE_BUFFER_SECONDS = 300


def configured_e2b_lease_ttl() -> int:
    """Return the configured bounded E2B lease duration in seconds (default 1800)."""
    raw_cap = getattr(
        settings, "ALK_E2B_LEASE_TTL_SECONDS", _DEFAULT_E2B_LEASE_TTL_SECONDS
    )
    try:
        lease_cap = int(raw_cap)
    except (TypeError, ValueError):
        lease_cap = _DEFAULT_E2B_LEASE_TTL_SECONDS
    if lease_cap <= 0:
        lease_cap = _DEFAULT_E2B_LEASE_TTL_SECONDS
    return lease_cap


def effective_e2b_lease_ttl(requested_ttl_seconds: int) -> int:
    """Bound E2B sandbox lease TTL to a renewable window (default 30 min)."""
    requested = max(1, int(requested_ttl_seconds))
    return min(requested, configured_e2b_lease_ttl())


def record_sandbox_lease_expiry(
    sandbox_id: str, expires_at: datetime, *, now: datetime | None = None
) -> None:
    """Best-effort shared cache record of a sandbox's own provider lease expiry."""
    if not sandbox_id:
        return
    exp_utc = (
        expires_at.replace(tzinfo=UTC)
        if expires_at.tzinfo is None
        else expires_at.astimezone(UTC)
    )
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    cache_ttl = max(
        60,
        int((exp_utc - current).total_seconds()) + _SANDBOX_LEASE_CACHE_BUFFER_SECONDS,
    )
    try:
        from django.core.cache import cache

        cache.set(
            f"{_SANDBOX_LEASE_CACHE_PREFIX}{sandbox_id}",
            exp_utc.timestamp(),
            timeout=cache_ttl,
        )
    except Exception:  # noqa: BLE001 - lease tracking is fail-open
        return


def get_sandbox_lease_expiry(sandbox_id: str) -> datetime | None:
    """Read the sandbox's own last-known provider lease expiry, or None if unknown."""
    if not sandbox_id:
        return None
    try:
        from django.core.cache import cache

        raw = cache.get(f"{_SANDBOX_LEASE_CACHE_PREFIX}{sandbox_id}")
    except Exception:  # noqa: BLE001 - lease tracking is fail-open
        return None
    if raw is None:
        return None
    try:
        return datetime.fromtimestamp(float(raw), tz=UTC)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def clear_sandbox_lease_expiry(sandbox_id: str) -> None:
    """Clear the cached lease expiry when a sandbox is deleted."""
    if not sandbox_id:
        return
    try:
        from django.core.cache import cache

        cache.delete(f"{_SANDBOX_LEASE_CACHE_PREFIX}{sandbox_id}")
    except Exception:  # noqa: BLE001 - lease tracking is fail-open
        return


_MAX_PAUSED_RETENTION_SECONDS = 3_153_600_000

# The key holds every live lease, so its expiry must outlive the longest one.
# Scripts only ever raise the key TTL (PTTL is -1 right after ZADD creates the
# key), so a short lease written after a long one never drops the long lease.
_GROW_KEY_TTL_LUA = """
local function grow_key_ttl(key, ttl_ms)
    if redis.call("PTTL", key) < ttl_ms then
        redis.call("PEXPIRE", key, ttl_ms)
    end
end
"""

_ACQUIRE_SLOT_LUA = (
    _GROW_KEY_TTL_LUA
    + """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local expires_at = tonumber(ARGV[2])
local cap = tonumber(ARGV[3])
local slot_id = ARGV[4]
local key_ttl_ms = tonumber(ARGV[5])
redis.call("ZREMRANGEBYSCORE", key, "-inf", now)
if redis.call("ZSCORE", key, slot_id) then
    redis.call("ZADD", key, "GT", expires_at, slot_id)
    grow_key_ttl(key, key_ttl_ms)
    return {1, redis.call("ZCARD", key), 0}
end
local active = redis.call("ZCARD", key)
if active >= cap then
    return {0, active, 0}
end
redis.call("ZADD", key, expires_at, slot_id)
grow_key_ttl(key, key_ttl_ms)
return {1, active + 1, 1}
"""
)

_REKEY_SLOT_LUA = (
    _GROW_KEY_TTL_LUA
    + """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local expires_at = tonumber(ARGV[2])
local old_id = ARGV[3]
local new_id = ARGV[4]
local key_ttl_ms = tonumber(ARGV[5])
redis.call("ZREMRANGEBYSCORE", key, "-inf", now)
redis.call("ZREM", key, old_id)
redis.call("ZADD", key, expires_at, new_id)
grow_key_ttl(key, key_ttl_ms)
return redis.call("ZCARD", key)
"""
)

_EXTEND_SLOT_LUA = (
    _GROW_KEY_TTL_LUA
    + """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local expires_at = tonumber(ARGV[2])
local slot_id = ARGV[3]
local key_ttl_ms = tonumber(ARGV[4])
redis.call("ZREMRANGEBYSCORE", key, "-inf", now)
if redis.call("ZSCORE", key, slot_id) then
    redis.call("ZADD", key, expires_at, slot_id)
    grow_key_ttl(key, key_ttl_ms)
    return 1
end
return 0
"""
)


def _resolve_default_redis_client() -> Any | None:
    try:
        from django.core.cache.backends.base import InvalidCacheBackendError
        from django_redis import get_redis_connection
    except ImportError:
        return None
    try:
        return get_redis_connection("default")
    except (InvalidCacheBackendError, NotImplementedError, AttributeError, OSError):
        return None
    except Exception:  # noqa: BLE001 - safe fallback when default cache is not Redis
        return None


class _PlatformSandboxSlotStore:
    """Platform-wide concurrent E2B sandbox admission semaphore.

    Backed by a shared Redis ZSET of ``slot_id -> expires_at`` leases using
    atomic Lua scripts so all backend and Temporal worker pods enforce a single
    platform-wide limit and expired sandboxes auto-reclaim. Falls back to a
    thread-safe TTL-aware in-process map only when Django's default cache is
    not Redis (for example, unit tests using LocMemCache).
    """

    def __init__(
        self,
        *,
        redis_client: Any = None,
        clock: Callable[[], float] | None = None,
        key: str = _PLATFORM_SLOT_KEY,
    ) -> None:
        self._explicit_redis = redis_client
        self._clock = clock or time.time
        self._key = key
        self._local_lock = threading.Lock()
        self._local_slots: dict[str, float] = {}

    def _redis(self) -> Any | None:
        if self._explicit_redis is not None:
            return self._explicit_redis
        return _resolve_default_redis_client()

    def _now(self) -> float:
        return float(self._clock())

    @staticmethod
    def _normalize_ttl(lease_ttl_seconds: int | float) -> float:
        return float(max(_MIN_SLOT_LEASE_SECONDS, int(lease_ttl_seconds)))

    @staticmethod
    def _key_ttl_ms(ttl_s: float) -> int:
        return max(60_000, int((ttl_s + 300.0) * 1000))

    def _grow_key_ttl(self, client: Any, key_ttl_ms: int) -> None:
        """Raise the key TTL to ``key_ttl_ms``; never shorten it."""
        if not callable(getattr(client, "pexpire", None)):
            return
        if callable(getattr(client, "pttl", None)):
            current = client.pttl(self._key)
            if current is not None and int(current) >= key_ttl_ms:
                return
        client.pexpire(self._key, key_ttl_ms)

    def _prune_local_locked(self, now: float) -> None:
        expired = [sid for sid, exp in self._local_slots.items() if exp <= now]
        for sid in expired:
            self._local_slots.pop(sid, None)

    def acquire_slot(
        self, slot_id: str, *, cap: int, lease_ttl_seconds: int | float
    ) -> tuple[bool, bool]:
        """Acquire or refresh ``slot_id``, returning ``(reserved, newly_acquired)``."""
        if cap <= 0:
            return False, False
        now = self._now()
        ttl_s = self._normalize_ttl(lease_ttl_seconds)
        expires_at = now + ttl_s
        key_ttl_ms = self._key_ttl_ms(ttl_s)
        client = self._redis()
        if client is not None:
            try:
                if callable(getattr(client, "eval", None)):
                    try:
                        raw = client.eval(
                            _ACQUIRE_SLOT_LUA,
                            1,
                            self._key,
                            str(now),
                            str(expires_at),
                            str(cap),
                            slot_id,
                            str(key_ttl_ms),
                        )
                        if int(raw[0]) != 1:
                            raise SandboxCapacityError(
                                f"E2B platform concurrency cap reached ({cap})",
                                status_code=429,
                            )
                        newly_acquired = bool(int(raw[2])) if len(raw) > 2 else True
                        return True, newly_acquired
                    except NotImplementedError:
                        pass
                with self._local_lock:
                    client.zremrangebyscore(self._key, "-inf", now)
                    existing_score = client.zscore(self._key, slot_id)
                    already_held = existing_score is not None
                    if not already_held:
                        active = int(client.zcard(self._key))
                        if active >= cap:
                            raise SandboxCapacityError(
                                f"E2B platform concurrency cap reached ({cap})",
                                status_code=429,
                            )
                    if existing_score is None or float(existing_score) < expires_at:
                        client.zadd(self._key, {slot_id: expires_at})
                    self._grow_key_ttl(client, key_ttl_ms)
                    return True, not already_held
            except SandboxProviderRetryableError:
                raise
            except Exception as exc:  # noqa: BLE001 - degrade gracefully if Redis fails
                logger.warning(
                    "e2b_platform_slot_redis_acquire_fallback",
                    error_type=type(exc).__name__,
                )

        with self._local_lock:
            self._prune_local_locked(now)
            existing_expiry = self._local_slots.get(slot_id)
            already_held = existing_expiry is not None
            if not already_held and len(self._local_slots) >= cap:
                raise SandboxCapacityError(
                    f"E2B platform concurrency cap reached ({cap})",
                    status_code=429,
                )
            self._local_slots[slot_id] = (
                max(existing_expiry, expires_at)
                if existing_expiry is not None
                else expires_at
            )
        return True, not already_held

    def acquire(
        self, slot_id: str, *, cap: int, lease_ttl_seconds: int | float
    ) -> bool:
        reserved, _ = self.acquire_slot(
            slot_id, cap=cap, lease_ttl_seconds=lease_ttl_seconds
        )
        return reserved

    def rekey(
        self,
        old_id: str,
        new_id: str,
        *,
        lease_ttl_seconds: int | float,
    ) -> None:
        if not new_id:
            return
        now = self._now()
        ttl_s = self._normalize_ttl(lease_ttl_seconds)
        expires_at = now + ttl_s
        key_ttl_ms = self._key_ttl_ms(ttl_s)
        client = self._redis()
        if client is not None:
            try:
                if callable(getattr(client, "eval", None)):
                    try:
                        client.eval(
                            _REKEY_SLOT_LUA,
                            1,
                            self._key,
                            str(now),
                            str(expires_at),
                            old_id,
                            new_id,
                            str(key_ttl_ms),
                        )
                        return
                    except NotImplementedError:
                        pass
                with self._local_lock:
                    client.zremrangebyscore(self._key, "-inf", now)
                    if old_id:
                        client.zrem(self._key, old_id)
                    client.zadd(self._key, {new_id: expires_at})
                    self._grow_key_ttl(client, key_ttl_ms)
                    return
            except Exception as exc:  # noqa: BLE001 - best-effort Redis rekey
                logger.warning(
                    "e2b_platform_slot_redis_rekey_fallback",
                    error_type=type(exc).__name__,
                )

        with self._local_lock:
            self._prune_local_locked(now)
            self._local_slots.pop(old_id, None)
            self._local_slots[new_id] = expires_at

    def extend(self, slot_id: str, *, lease_ttl_seconds: int | float) -> None:
        if not slot_id:
            return
        now = self._now()
        ttl_s = self._normalize_ttl(lease_ttl_seconds)
        expires_at = now + ttl_s
        key_ttl_ms = self._key_ttl_ms(ttl_s)
        client = self._redis()
        if client is not None:
            try:
                if callable(getattr(client, "eval", None)):
                    try:
                        client.eval(
                            _EXTEND_SLOT_LUA,
                            1,
                            self._key,
                            str(now),
                            str(expires_at),
                            slot_id,
                            str(key_ttl_ms),
                        )
                        return
                    except NotImplementedError:
                        pass
                with self._local_lock:
                    client.zremrangebyscore(self._key, "-inf", now)
                    if client.zscore(self._key, slot_id) is not None:
                        client.zadd(self._key, {slot_id: expires_at})
                        self._grow_key_ttl(client, key_ttl_ms)
                    return
            except Exception as exc:  # noqa: BLE001 - best-effort Redis extend
                logger.warning(
                    "e2b_platform_slot_redis_extend_fallback",
                    error_type=type(exc).__name__,
                )

        with self._local_lock:
            self._prune_local_locked(now)
            if slot_id in self._local_slots:
                self._local_slots[slot_id] = expires_at

    def release(self, slot_id: str) -> None:
        if not slot_id:
            return
        with self._local_lock:
            self._local_slots.pop(slot_id, None)
        client = self._redis()
        if client is not None:
            try:
                client.zrem(self._key, slot_id)
            except Exception as exc:  # noqa: BLE001 - TTL guarantees eventual expiry
                logger.warning(
                    "e2b_platform_slot_redis_release_failed",
                    error_type=type(exc).__name__,
                )

    def active_count(self) -> int:
        now = self._now()
        client = self._redis()
        if client is not None:
            try:
                client.zremrangebyscore(self._key, "-inf", now)
                return int(client.zcard(self._key))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "e2b_platform_slot_redis_count_failed",
                    error_type=type(exc).__name__,
                )
        with self._local_lock:
            self._prune_local_locked(now)
            return len(self._local_slots)

    def clear(self) -> None:
        with self._local_lock:
            self._local_slots.clear()
        client = self._redis()
        if client is not None:
            try:
                client.delete(self._key)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "e2b_platform_slot_redis_clear_failed",
                    error_type=type(exc).__name__,
                )


_PLATFORM_SLOT_STORE = _PlatformSandboxSlotStore()


def reset_platform_slots() -> None:
    """Clear all active platform sandbox leases (intended for tests)."""
    _PLATFORM_SLOT_STORE.clear()


def _platform_concurrency_cap() -> int:
    raw = getattr(
        settings, "ALK_HOSTED_SANDBOX_MAX_CONCURRENT", _DEFAULT_PLATFORM_CONCURRENCY_CAP
    )
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return _DEFAULT_PLATFORM_CONCURRENCY_CAP
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_PLATFORM_CONCURRENCY_CAP


def _reserve_platform_slot_with_status(
    slot_id: str, *, lease_ttl_seconds: int | float = _PENDING_SLOT_MIN_LEASE_SECONDS
) -> tuple[bool, bool]:
    cap = _platform_concurrency_cap()
    if cap <= 0:
        return False, False
    return _PLATFORM_SLOT_STORE.acquire_slot(
        slot_id, cap=cap, lease_ttl_seconds=lease_ttl_seconds
    )


def _reserve_platform_slot(
    slot_id: str, *, lease_ttl_seconds: int | float = _PENDING_SLOT_MIN_LEASE_SECONDS
) -> bool:
    reserved, _ = _reserve_platform_slot_with_status(
        slot_id, lease_ttl_seconds=lease_ttl_seconds
    )
    return reserved


def _rekey_platform_slot(
    old_id: str,
    new_id: str,
    *,
    lease_ttl_seconds: int | float = _MIN_SLOT_LEASE_SECONDS,
) -> None:
    if not new_id:
        return
    _PLATFORM_SLOT_STORE.rekey(old_id, new_id, lease_ttl_seconds=lease_ttl_seconds)


def _extend_platform_slot(slot_id: str, *, lease_ttl_seconds: int | float) -> None:
    if not slot_id:
        return
    _PLATFORM_SLOT_STORE.extend(
        slot_id, lease_ttl_seconds=int(lease_ttl_seconds) + _SLOT_TTL_BUFFER_SECONDS
    )


def _release_platform_slot(slot_id: str) -> None:
    if not slot_id:
        return
    _PLATFORM_SLOT_STORE.release(slot_id)


def _sandbox_id_of(sandbox: Any) -> str:
    return str(getattr(sandbox, "sandbox_id", None) or getattr(sandbox, "id", "") or "")


def _has_explicit_param(fn: Callable[..., Any], name: str) -> bool:
    """Return True only when ``fn`` names ``name`` as a parameter (not via ``**kwargs``)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get(name)
    return param is not None and param.kind != inspect.Parameter.VAR_KEYWORD


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    if _has_explicit_param(fn, name):
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


def _extract_retry_after(exc: Exception) -> float | None:
    raw = getattr(exc, "retry_after", None)
    if raw is None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None)
        if headers and hasattr(headers, "get"):
            raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _parse_e2b_status_code(exc: Exception) -> int | None:
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    match = _E2B_STATUS_PREFIX_RE.match(str(exc).strip())
    if match:
        return int(match.group(1))
    return None


def _translate_error(exc: Exception) -> SandboxProviderError | None:
    import e2b as e2b_sdk

    sandbox_not_found = getattr(e2b_sdk, "SandboxNotFoundException", None)
    not_running = getattr(e2b_sdk, "SandboxNotRunningException", None)
    file_not_found = getattr(e2b_sdk, "FileNotFoundException", None)
    rate_limit = getattr(e2b_sdk, "RateLimitException", None)
    service_busy = getattr(e2b_sdk, "ServiceBusyException", None)
    auth_error = getattr(e2b_sdk, "AuthenticationException", None)
    invalid_arg = getattr(e2b_sdk, "InvalidArgumentException", None)
    template_error = getattr(e2b_sdk, "TemplateException", None)
    timeout_error = getattr(e2b_sdk, "TimeoutException", None)
    not_enough_space = getattr(e2b_sdk, "NotEnoughSpaceException", None)
    sandbox_error = getattr(e2b_sdk, "SandboxException", None)

    status_code = _parse_e2b_status_code(exc)
    retry_after = _extract_retry_after(exc)
    if (rate_limit is not None and isinstance(exc, rate_limit)) or type(
        exc
    ).__name__ == "RateLimitException":
        return SandboxCapacityError(
            str(exc),
            status_code=status_code or 429,
            retry_after_seconds=retry_after,
        )
    if auth_error is not None and isinstance(exc, auth_error):
        return SandboxProviderError(str(exc), status_code=status_code or 401)
    if invalid_arg is not None and isinstance(exc, invalid_arg):
        return SandboxProviderError(str(exc), status_code=status_code or 400)
    if template_error is not None and isinstance(exc, template_error):
        return SandboxProviderError(str(exc), status_code=status_code or 422)
    if (sandbox_not_found is not None and isinstance(exc, sandbox_not_found)) or (
        not_running is not None and isinstance(exc, not_running)
    ):
        return SandboxNotFoundError(str(exc), status_code=status_code or 404)
    if file_not_found is not None and isinstance(exc, file_not_found):
        return SandboxFileNotFoundError(str(exc), status_code=status_code or 404)
    if timeout_error is not None and isinstance(exc, timeout_error):
        return SandboxProviderError(str(exc), status_code=status_code or 408)
    if not_enough_space is not None and isinstance(exc, not_enough_space):
        return SandboxProviderError(str(exc), status_code=status_code or 507)
    if status_code == 429:
        return SandboxCapacityError(
            str(exc),
            status_code=429,
            retry_after_seconds=retry_after,
        )
    is_service_busy = (
        service_busy is not None and isinstance(exc, service_busy)
    ) or type(exc).__name__ == "ServiceBusyException"
    if is_service_busy or (isinstance(status_code, int) and 500 <= status_code < 600):
        return SandboxProviderRetryableError(
            str(exc),
            status_code=status_code if isinstance(status_code, int) else 503,
            retry_after=retry_after,
        )
    if sandbox_error is not None and isinstance(exc, sandbox_error):
        return SandboxProviderError(str(exc), status_code=status_code)
    return None


def _retry_delay_seconds(attempt: int, retry_after: float | None) -> float:
    base = float(getattr(settings, "ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS", 0.5))
    cap = float(getattr(settings, "ALK_HOSTED_SANDBOX_RETRY_MAX_SECONDS", 15.0))
    if retry_after is not None:
        return min(cap, max(0.0, retry_after))
    if base <= 0:
        return 0.0
    ceiling = min(cap, base * (2**attempt))
    return random.uniform(ceiling * 0.5, ceiling)


def _call(
    operation: Callable[..., Any],
    *args: Any,
    retry_capacity: bool = True,
    **kwargs: Any,
) -> Any:
    max_attempts = max(
        1, int(getattr(settings, "ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS", 4) or 1)
    )
    for attempt in range(max_attempts):
        try:
            return operation(*args, **kwargs)
        except Exception as exc:
            translated = _translate_error(exc)
            if translated is None:
                raise
            if not retry_capacity and isinstance(translated, SandboxCapacityError):
                raise translated from exc
            if (
                isinstance(translated, SandboxProviderRetryableError)
                and attempt + 1 < max_attempts
            ):
                delay = _retry_delay_seconds(attempt, translated.retry_after)
                logger.warning(
                    "e2b_retryable_error",
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    status_code=translated.status_code,
                    delay_seconds=round(delay, 3),
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            raise translated from exc
    raise AssertionError("unreachable")


def _call_sandbox(
    sandbox_id: str | None,
    operation: Callable[..., Any],
    *args: Any,
    retry_capacity: bool = True,
    **kwargs: Any,
) -> Any:
    try:
        return _call(operation, *args, retry_capacity=retry_capacity, **kwargs)
    except SandboxNotFoundError:
        if sandbox_id:
            _release_platform_slot(sandbox_id)
        raise


def _command_words(process: Any) -> list[str]:
    """A listed process's command line, as its words."""
    words = (getattr(process, "cmd", None), *(getattr(process, "args", None) or ()))
    return [str(word or "") for word in words]


class E2BFilesystem:
    def __init__(self, sandbox: Any, os_user: str) -> None:
        self._sandbox = sandbox
        self._os_user = os_user

    def upload_file(self, data: bytes, path: str) -> None:
        _call_sandbox(
            _sandbox_id_of(self._sandbox),
            self._sandbox.files.write,
            path,
            data,
            user=self._os_user,
        )

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        try:
            body = self._sandbox.files.read(
                path, format="bytes", request_timeout=timeout, user=self._os_user
            )
        except Exception as exc:
            if _is_file_not_found(exc):
                raise SandboxFileNotFoundError(str(exc)) from exc
            translated = _translate_error(exc)
            if translated is None:
                raise
            if isinstance(translated, SandboxNotFoundError):
                _release_platform_slot(_sandbox_id_of(self._sandbox))
            raise translated from exc
        return bytes(body)

    def download_file_stream(
        self, path: str, timeout: int | None = None
    ) -> Iterator[bytes]:
        # Translated as download_file does, whether the read fails as it opens or
        # part way, so a missing file reads as missing here too.
        try:
            with self._sandbox.files.read(
                path, format="stream", request_timeout=timeout, user=self._os_user
            ) as reader:
                yield from reader
        except Exception as exc:
            if _is_file_not_found(exc):
                raise SandboxFileNotFoundError(str(exc)) from exc
            translated = _translate_error(exc)
            if translated is None:
                raise
            if isinstance(translated, SandboxNotFoundError):
                _release_platform_slot(_sandbox_id_of(self._sandbox))
            raise translated from exc


class E2BProcess:
    _COMMAND_DIR = "/run/futureagi/provider-commands"
    # Where a background command's wrapper writes its exit code, named by its token.
    _EXIT_PATH = re.compile(re.escape(_COMMAND_DIR) + r"/([0-9a-f]{32})\.exit")
    _EXIT_NAME = re.compile(r"[0-9a-f]{32}\.exit")
    # An ALK image whose harness can run each customer process as its own OS user has this.
    _ISOLATION_MARKER = "/opt/alk/process-isolation"
    # What that harness holds: start a declared user, then stop and remove what it owns.
    _ISOLATION_CAPABILITIES = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"
    # Atomic no-follow exit-file writer: walks parent directories with O_NOFOLLOW,
    # creates a fresh 0600 file, transfers ownership on the open fd, then replaces
    # the exit path via renameat so a guest-planted link is never followed.
    _WRITE_EXIT_FILE_SCRIPT = "\n".join(
        (
            "import os, pwd, secrets, sys",
            "path, code, user = sys.argv[1], sys.argv[2], sys.argv[3]",
            'parts = [p for p in path.split("/") if p]',
            'if not path.startswith("/") or not parts:',
            '    raise ValueError("invalid exit path")',
            'if any(p in (".", "..") for p in parts):',
            '    raise ValueError("invalid exit path")',
            "name = parts.pop()",
            "dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW",
            'dfd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)',
            "try:",
            "    for p in parts:",
            "        nxt = os.open(p, dflags, dir_fd=dfd)",
            "        os.close(dfd)",
            "        dfd = nxt",
            '    tmp = f".{name}.{secrets.token_hex(8)}.tmp"',
            "    fflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW",
            "    fd = os.open(tmp, fflags, 0o600, dir_fd=dfd)",
            "    replaced = False",
            "    try:",
            "        try:",
            "            os.fchmod(fd, 0o600)",
            "            data = code.encode()",
            "            while data:",
            "                written = os.write(fd, data)",
            "                if written <= 0:",
            '                    raise OSError("short write")',
            "                data = data[written:]",
            "            if os.geteuid() == 0:",
            "                pw = pwd.getpwnam(user)",
            "                os.fchown(fd, pw.pw_uid, pw.pw_gid)",
            "        finally:",
            "            os.close(fd)",
            "        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)",
            "        replaced = True",
            "    finally:",
            "        if not replaced:",
            "            try:",
            "                os.unlink(tmp, dir_fd=dfd)",
            "            except OSError:",
            "                pass",
            "finally:",
            "    os.close(dfd)",
        )
    )

    def __init__(self, sandbox: Any, os_user: str) -> None:
        self._sandbox = sandbox
        self._os_user = os_user

    def exec(
        self,
        command: str,
        *,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
    ) -> SandboxExecResult:
        marker = f"__FUTUREAGI_EXIT_{uuid.uuid4().hex}__"
        wrapped = (
            f"set +e; ( {command} ); _futureagi_code=$?; "
            f"printf '\\n{marker}%s\\n' \"$_futureagi_code\"; exit 0"
        )
        result = _call_sandbox(
            _sandbox_id_of(self._sandbox),
            self._sandbox.commands.run,
            wrapped,
            timeout=timeout or 60,
            envs=hosted_command_env(env),
            user=self._os_user,
        )
        stdout = str(getattr(result, "stdout", "") or "")
        stderr = str(getattr(result, "stderr", "") or "")
        exit_code = 1
        cleaned: list[str] = []
        for line in stdout.splitlines():
            if line.startswith(marker):
                try:
                    exit_code = int(line.removeprefix(marker))
                except ValueError:
                    exit_code = 1
            else:
                cleaned.append(line)
        clean_stdout = "\n".join(cleaned)
        return SandboxExecResult(
            exit_code=exit_code,
            result="\n".join(part for part in (clean_stdout, stderr) if part),
            stdout=clean_stdout,
            stderr=stderr,
        )

    def create_session(self, _session_id: str) -> None:
        return None

    def execute_session_command(
        self, _session_id: str, request: SandboxCommandRequest
    ) -> SandboxCommand:
        if not request.run_async:
            if request.require_isolation:
                raise SandboxIsolationUnavailable(
                    "synchronous session commands cannot isolate"
                )
            result = self.exec(request.command, env=request.env)
            return SandboxCommand(
                cmd_id=uuid.uuid4().hex,
                exit_code=result.exit_code,
                status="finished",
            )
        command_token = (request.recovery_token or uuid.uuid4()).hex
        log_path = f"{self._COMMAND_DIR}/{command_token}.log"
        exit_path = f"{self._COMMAND_DIR}/{command_token}.exit"
        isolate = False
        if request.steps:
            try:
                probe = self.exec(f"test -f {self._ISOLATION_MARKER}")
            except Exception as exc:
                # The entrypoint itself was never sent, so nothing started.
                raise SandboxCommandNotSentError(
                    "isolation probe failed before the command was sent",
                    status_code=getattr(exc, "status_code", None),
                ) from exc
            isolate = probe.exit_code == 0
            if not isolate:
                if request.require_isolation:
                    raise SandboxIsolationUnavailable("isolation marker missing")
                # An image the platform expects to isolate: one without the marker is a pin moved back.
                logger.warning(
                    "hosted_isolation_marker_missing",
                    sandbox_id=getattr(self._sandbox, "sandbox_id", None),
                )
        if isolate:
            wrapped = self._isolated_command(request.steps, log_path, exit_path)
            user = "root"
        else:
            wrapped = (
                f"mkdir -p {shlex.quote(self._COMMAND_DIR)}; set +e; "
                f"( {request.command} ) > {shlex.quote(log_path)} 2>&1; "
                "_futureagi_code=$?; "
                f"printf '%s' \"$_futureagi_code\" > {shlex.quote(exit_path)}; "
                'exit "$_futureagi_code"'
            )
            user = self._os_user
        handle = _call_sandbox(
            _sandbox_id_of(self._sandbox),
            self._sandbox.commands.run,
            wrapped,
            background=True,
            timeout=0,
            envs=hosted_command_env(request.env),
            user=user,
        )
        return SandboxCommand(cmd_id=f"{handle.pid}:{command_token}", status="running")

    @classmethod
    def _write_exit_file_command(cls, exit_path: str, os_user: str) -> str:
        return (
            f"python3 -I -c {shlex.quote(cls._WRITE_EXIT_FILE_SCRIPT)} "
            f'{shlex.quote(exit_path)} "$_futureagi_code" {shlex.quote(os_user)}'
        )

    def _isolated_command(
        self, steps: Sequence[SandboxCommandStep], log_path: str, exit_path: str
    ) -> str:
        """The root shell of an isolated session. It only wraps each step: every step
        runs as the sandbox user, and only a harness step holds the capabilities and
        asks for isolation. Root locks /work down first, since it can hold files a
        declared user owns, and writes the exit file without following links, so a
        step that could not even start still ends with its code."""
        name = self._os_user
        user = shlex.quote(name)
        caps = self._ISOLATION_CAPABILITIES

        def drop(step: SandboxCommandStep) -> str:
            grant = (
                f"--inh-caps={caps} --ambient-caps={caps} "
                if step.harness
                else "--inh-caps=-all --ambient-caps=-all "
            )
            step_env = dict(step.env)
            if step.harness:
                step_env.setdefault("ALK_PROCESS_ISOLATION", "required")
            extra = "".join(
                f" {env_key}={shlex.quote(str(env_val))}"
                for env_key, env_val in step_env.items()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(env_key))
            )
            return (
                f"setpriv --reuid={user} --regid={user} --init-groups {grant}-- "
                f"env HOME=/home/{name} USER={name} LOGNAME={name}{extra} "
                f"sh -c {shlex.quote(f'umask 077; {step.command}')}"
            )

        chain = " && ".join(drop(step) for step in steps)
        log = shlex.quote(log_path)
        write_exit = self._write_exit_file_command(exit_path, name)
        return (
            f"install -d -m 0700 -o {user} -g {user} {shlex.quote(self._COMMAND_DIR)} && "
            f"install -m 0600 -o {user} -g {user} /dev/null {log}; set +e; "
            f"( chmod -R go-rwx /work && chmod 0711 /work && {chain} ) >> {log} 2>&1; "
            "_futureagi_code=$?; "
            f"{write_exit}; "
            'exit "$_futureagi_code"'
        )

    def recover_command_id(
        self,
        _session_id: str,
        token: uuid.UUID,
        *,
        request_timeout: int,
        legacy_others: Collection[str] | None = None,
    ) -> str | None:
        # Even if the worker never received the pid, the wrapper wrote its status
        # and logs under the token allocated before submission. No pid is needed
        # to inspect a finished command. A running one carries the token in its
        # command line. Until either shows, its outcome is unknown.
        try:
            status = _call(
                self._sandbox.files.read,
                f"{self._COMMAND_DIR}/{token.hex}.exit",
                request_timeout=request_timeout,
                user=self._os_user,
            )
        except SandboxFileNotFoundError:
            status = ""
        if status.strip():
            return f"0:{token.hex}"
        processes = _call(self._sandbox.commands.list, request_timeout=request_timeout)
        for process in processes:
            if any(token.hex in word for word in _command_words(process)):
                return f"{int(process.pid)}:{token.hex}"
        if legacy_others is None:
            return None
        return self._legacy_command_id(processes, legacy_others, request_timeout)

    def _legacy_command_id(
        self, processes: Sequence[Any], others: Collection[str], request_timeout: int
    ) -> str | None:
        """The command submitted before commands carried a recovery token, whose wrapper
        named a random token of its own. ``others`` identifies the sandbox's other
        commands, by command id or by part of their command line. The one wrapper left,
        running or else finished, is taken; with none or several the outcome stays
        unknown, as a wrong command would be read as the entrypoint's."""
        skip = {other.partition(":")[2] or other for other in others}
        running: dict[str, int] = {}
        for process in processes:
            words = _command_words(process)
            if any(part in word for part in skip for word in words):
                continue
            for word in words:
                for found in self._EXIT_PATH.findall(word):
                    running[found] = int(process.pid)
        if running:
            if len(running) != 1:
                return None
            ((found, pid),) = running.items()
            return f"{pid}:{found}"
        listing = self.exec(
            f"ls -1 {shlex.quote(self._COMMAND_DIR)} 2>/dev/null",
            timeout=request_timeout,
        )
        finished = {
            name.removesuffix(".exit")
            for name in listing.stdout.split()
            if self._EXIT_NAME.fullmatch(name)
        } - skip
        if len(finished) != 1:
            return None
        return f"0:{finished.pop()}"

    @staticmethod
    def _command_parts(command_id: str) -> tuple[int, str]:
        pid, separator, token = str(command_id).partition(":")
        if not separator or not token:
            raise ValueError("invalid E2B command identifier")
        return int(pid), token

    def get_session_command(
        self,
        _session_id: str,
        command_id: str,
        request_timeout: int | None = None,
    ) -> SandboxCommand:
        pid, token = self._command_parts(command_id)
        exit_path = f"{self._COMMAND_DIR}/{token}.exit"
        try:
            # Capped, as the guest can write it; through this adapter's exec, so the
            # read runs as the sandbox user, in the caller's time or exec's 60 s.
            body = capped_file_head(
                SimpleNamespace(process=self),
                exit_path,
                request_timeout or 60,
                _EXIT_FILE_CAP_BYTES,
            )
        except SandboxFileNotFoundError:
            pass
        else:
            if body is None:
                # No exit status is this long: it fails as a malformed marker does.
                raise ValueError(f"E2B command {command_id!r} exit marker is too long")
            return SandboxCommand(
                cmd_id=command_id,
                exit_code=int(body.decode("utf-8", errors="replace").strip()),
                status="finished",
            )
        processes = _call_sandbox(
            _sandbox_id_of(self._sandbox),
            self._sandbox.commands.list,
            request_timeout=request_timeout,
        )
        running = any(int(getattr(process, "pid", -1)) == pid for process in processes)
        if not running:
            raise SandboxProviderError(
                f"E2B command {command_id!r} disappeared without an exit marker"
            )
        return SandboxCommand(
            cmd_id=command_id,
            exit_code=None,
            status="running",
        )

    def get_session_command_logs(
        self,
        _session_id: str,
        command_id: str,
        request_timeout: int | None = None,
    ) -> SandboxCommandLogs:
        _, token = self._command_parts(command_id)
        log_path = f"{self._COMMAND_DIR}/{token}.log"
        try:
            # Through this adapter's exec, so the read runs as the sandbox user.
            body = capped_file_head(
                SimpleNamespace(process=self),
                log_path,
                max(request_timeout or 0, _COMMAND_LOG_READ_TIMEOUT_SECONDS),
                _COMMAND_LOG_CEILING_BYTES,
            )
        except SandboxFileNotFoundError:
            body = b""
        if body is None:
            # Nothing of it: a cut could end inside a secret redaction then misses.
            return SandboxCommandLogs(output=_COMMAND_LOG_OVER_CEILING)
        # UTF-8 with invalid bytes replaced, as E2B's text read gave a UTF-8 file.
        return SandboxCommandLogs(output=body.decode("utf-8", errors="replace"))


class E2BSandbox:
    def __init__(self, sandbox: Any, os_user: str) -> None:
        self._sandbox = sandbox
        self.id = str(sandbox.sandbox_id)
        self.traffic_access_token = str(
            getattr(sandbox, "traffic_access_token", "") or ""
        )
        self.fs = E2BFilesystem(sandbox, os_user)
        self.process = E2BProcess(sandbox, os_user)

    def delete(self) -> None:
        try:
            _call_sandbox(self.id, self._sandbox.kill)
        except SandboxNotFoundError:
            _release_platform_slot(self.id)
            clear_sandbox_lease_expiry(self.id)
            raise
        _release_platform_slot(self.id)
        clear_sandbox_lease_expiry(self.id)


class E2BSandboxRuntimeProvider(SandboxRuntimeProvider):
    name = "e2b"
    max_egress_domains = None
    supports_adjustments = True
    supports_public_ingress = True
    supports_memory_pause = True

    def renew_ttl(
        self,
        sandbox: E2BSandbox,
        ttl_seconds: int,
        *,
        bounded_lease: bool = False,
    ) -> None:
        self.validate_requested_resources(*self.configured_resources(), ttl_seconds)
        lease_ttl = (
            effective_e2b_lease_ttl(ttl_seconds)
            if bounded_lease
            else max(1, int(ttl_seconds))
        )
        _call_sandbox(sandbox.id, sandbox._sandbox.set_timeout, lease_ttl)
        _extend_platform_slot(sandbox.id, lease_ttl_seconds=lease_ttl)
        record_sandbox_lease_expiry(
            sandbox.id, datetime.now(UTC) + timedelta(seconds=lease_ttl)
        )

    def release_slot(self, sandbox_id: str) -> None:
        _release_platform_slot(sandbox_id)

    def __init__(self) -> None:
        # Every method below imports `e2b` lazily; check it once here so a
        # backend image without the optional `sandbox` extra fails with a
        # typed, non-retryable error instead of a ModuleNotFoundError mid-job.
        try:
            import e2b  # noqa: F401
        except ImportError as exc:
            raise SandboxProviderUnavailableError("E2B", "e2b") from exc

        self.api_key = str(getattr(settings, "E2B_API_KEY", "") or "")
        self.runtime_name = str(
            getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""
        )
        self.runtime_digest = str(
            getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""
        )
        if not self.api_key or not self.runtime_name or not self.runtime_digest:
            raise SandboxProviderConfigurationError(
                "E2B_API_KEY, ALK_E2B_TEMPLATE_REFERENCE, and "
                "ALK_E2B_TEMPLATE_BUILD_ID are required"
            )
        if not self.runtime_name.endswith(f":{self.runtime_digest}"):
            raise SandboxProviderConfigurationError(
                "ALK_E2B_TEMPLATE_REFERENCE must pin ALK_E2B_TEMPLATE_BUILD_ID"
            )
        self.template_reference = self.runtime_name
        self.desktop_template_reference = (
            str(getattr(settings, "ALK_E2B_DESKTOP_TEMPLATE_REFERENCE", "") or "")
            or self.template_reference
        )
        self._configured_coding_agent_template_reference = str(
            getattr(settings, "ALK_E2B_CODING_AGENT_TEMPLATE_REFERENCE", "") or ""
        )
        self.coding_agent_template_reference = (
            self._configured_coding_agent_template_reference or self.template_reference
        )
        (
            self.template_cpu_units,
            self.template_memory_mb,
            self.template_disk_gb,
        ) = self.configured_resources()

    @staticmethod
    def configured_resources() -> tuple[int, int, int]:
        return (
            int(getattr(settings, "ALK_E2B_TEMPLATE_CPU_UNITS", 4)),
            int(getattr(settings, "ALK_E2B_TEMPLATE_MEMORY_MB", 8192)),
            int(getattr(settings, "ALK_E2B_TEMPLATE_DISK_GB", 10)),
        )

    @classmethod
    def validate_requested_resources(
        cls,
        cpu_units: int,
        memory_mb: int,
        disk_gb: int,
        ttl_seconds: int | None = None,
    ) -> None:
        template_cpu_units, template_memory_mb, template_disk_gb = (
            cls.configured_resources()
        )
        template_name = str(getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or "")
        if (
            cpu_units > template_cpu_units
            or memory_mb > template_memory_mb
            or disk_gb > template_disk_gb
        ):
            raise SandboxProviderConfigurationError(
                f"E2B template {template_name!r} provides "
                f"{template_cpu_units} vCPU/{template_memory_mb} MiB/{template_disk_gb} GiB, "
                f"but the job requires {cpu_units} vCPU/{memory_mb} MiB/{disk_gb} GiB"
            )
        max_ttl_seconds = int(getattr(settings, "ALK_E2B_MAX_TTL_SECONDS", 0))
        if max_ttl_seconds <= 0:
            raise SandboxProviderConfigurationError(
                "ALK_E2B_MAX_TTL_SECONDS must match the selected E2B plan limit"
            )
        if ttl_seconds is not None and ttl_seconds > max_ttl_seconds:
            raise SandboxProviderConfigurationError(
                f"E2B is configured for at most {max_ttl_seconds} seconds of continuous "
                f"runtime, but the job requires a {ttl_seconds}-second sandbox lifetime"
            )

    @property
    def supports_coding_agent_template(self) -> bool:
        return bool(self._configured_coding_agent_template_reference)

    def template_reference_for_needs(
        self, environment_needs: list[str] | tuple[str, ...] | set[str] | str | None
    ) -> str:
        """Select specialized E2B desktop or coding-agent templates when requested."""
        if isinstance(environment_needs, str):
            needs = {
                part.strip().lower()
                for part in environment_needs.split(",")
                if part.strip()
            }
        else:
            needs = {str(n).strip().lower() for n in (environment_needs or ())}
        if "desktop" in needs:
            return self.desktop_template_reference
        if "coding_agent" in needs or "coding-agent" in needs:
            return self.coding_agent_template_reference
        return self.template_reference

    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> E2BSandbox:
        from e2b import Sandbox

        self.validate_requested_resources(
            spec.cpu_units,
            spec.memory_mb,
            spec.disk_gb,
            spec.ttl_seconds,
        )
        network: dict[str, Any] = {"allow_public_traffic": False}
        allow_out = [*spec.allowed_domains, *spec.allowed_cidrs]
        if not spec.unrestricted_egress:
            network["deny_out"] = ["0.0.0.0/0"]
            if allow_out:
                network["allow_out"] = allow_out
        needs_template = self.template_reference_for_needs(
            (spec.labels or {}).get("environment_needs")
        )
        template = (
            spec.runtime_name
            if spec.runtime_name and spec.runtime_name != self.template_reference
            else needs_template
        )
        pending_slot = f"pending-{uuid.uuid4().hex}"
        pending_lease = max(
            int(timeout or 0) + _SLOT_TTL_BUFFER_SECONDS,
            _PENDING_SLOT_MIN_LEASE_SECONDS,
        )
        reserved = _reserve_platform_slot(pending_slot, lease_ttl_seconds=pending_lease)
        lease_ttl = (
            effective_e2b_lease_ttl(spec.ttl_seconds)
            if spec.bounded_lease
            else max(1, int(spec.ttl_seconds))
        )
        create_kwargs: dict[str, Any] = {
            "template": template,
            "timeout": lease_ttl,
            "secure": True,
            "allow_internet_access": True,
            "network": network,
            "metadata": spec.labels,
            "api_key": self.api_key,
            "request_timeout": timeout,
        }
        if _supports_kwarg(Sandbox.create, "idempotency_key"):
            create_kwargs["idempotency_key"] = pending_slot
        try:
            sandbox = _call(Sandbox.create, retry_capacity=False, **create_kwargs)
        except Exception:
            if reserved:
                _release_platform_slot(pending_slot)
            raise
        sandbox_id = str(getattr(sandbox, "sandbox_id", "") or "")
        sandbox_lease = max(
            lease_ttl + _SLOT_TTL_BUFFER_SECONDS,
            _MIN_SLOT_LEASE_SECONDS,
        )
        if reserved:
            _rekey_platform_slot(
                pending_slot,
                sandbox_id or pending_slot,
                lease_ttl_seconds=sandbox_lease,
            )
        if sandbox_id:
            record_sandbox_lease_expiry(
                sandbox_id, datetime.now(UTC) + timedelta(seconds=lease_ttl)
            )
        try:
            initialized = _call(
                sandbox.commands.run,
                "install -d -o svc-control -g svc-control -m 0700 "
                "/run/futureagi /run/user/2000 && "
                "rm -f /usr/local/bin/python && "
                "printf '#!/bin/sh\\nexec /opt/alk-venv/bin/python \"$@\"\\n' "
                "> /usr/local/bin/python && chmod 0755 /usr/local/bin/python && "
                "ln -sfn /opt/alk-venv/bin/pip /usr/local/bin/pip && "
                "if [ -x /opt/alk-venv/bin/uv ]; then "
                "ln -sfn /opt/alk-venv/bin/uv /usr/local/bin/uv; fi && "
                "if [ -x /opt/alk-venv/bin/uvx ]; then "
                "ln -sfn /opt/alk-venv/bin/uvx /usr/local/bin/uvx; fi && "
                "test -x /usr/local/bin/uv && test -x /usr/local/bin/uvx",
                timeout=min(timeout, 60),
                envs=hosted_command_env(),
                user="root",
            )
            if getattr(initialized, "exit_code", None) != 0:
                raise SandboxProviderError(
                    "E2B sandbox runtime initialization failed",
                    status_code=502,
                )
        except Exception as exc:
            try:
                _call_sandbox(sandbox_id, sandbox.kill)
            except SandboxNotFoundError:
                if reserved:
                    _release_platform_slot(sandbox_id)
                    _release_platform_slot(pending_slot)
            except Exception:
                logger.warning(
                    "e2b_init_cleanup_kill_failed",
                    sandbox_id=sandbox_id,
                    exc_info=True,
                )
                if sandbox_id and isinstance(exc, SandboxProviderError):
                    exc.unverified_sandbox_id = sandbox_id
                elif sandbox_id:
                    raise SandboxProviderError(
                        str(exc), unverified_sandbox_id=sandbox_id
                    ) from exc
            else:
                if reserved:
                    _release_platform_slot(sandbox_id)
                    _release_platform_slot(pending_slot)
            raise
        return E2BSandbox(sandbox, spec.os_user)

    def _is_sandbox_running(
        self,
        sandbox_id: str,
        *,
        request_timeout: int | None = None,
        fail_fast_429: bool = False,
    ) -> bool:
        from e2b import Sandbox

        get_info_fn = getattr(Sandbox, "get_info", None)
        if not callable(get_info_fn):
            return False
        info_kwargs: dict[str, Any] = {}
        if _supports_kwarg(get_info_fn, "api_key"):
            info_kwargs["api_key"] = self.api_key
        if request_timeout is not None and _supports_kwarg(
            get_info_fn, "request_timeout"
        ):
            info_kwargs["request_timeout"] = request_timeout
        info = _call_sandbox(
            sandbox_id,
            get_info_fn,
            sandbox_id,
            retry_capacity=not fail_fast_429,
            **info_kwargs,
        )
        state = getattr(info, "state", None)
        state_value = str(getattr(state, "value", state) or "").strip().lower()
        return state_value == "running"

    def _connect_with_slot(
        self,
        sandbox_id: str,
        *,
        timeout: int | None = None,
        on_resume: str | None = None,
        request_timeout: int | None = None,
        fail_fast_429: bool = False,
        validate_resources: bool = False,
        allow_unslotted_running: bool = False,
    ) -> E2BSandbox:
        from e2b import Sandbox

        if validate_resources and timeout is not None:
            self.validate_requested_resources(*self.configured_resources(), timeout)
        lease_ttl = max(
            int(timeout or 0) + _SLOT_TTL_BUFFER_SECONDS,
            _MIN_SLOT_LEASE_SECONDS,
        )
        # Sandbox.connect auto-resumes paused sandboxes, so both get() and
        # resume() must hold a slot before resuming a paused sandbox. Running
        # sandboxes already own their longer lease (preserved via GT/max), and
        # unslotted running sandboxes may still be polled/deleted at cap.
        try:
            reserved, newly_acquired = _reserve_platform_slot_with_status(
                sandbox_id, lease_ttl_seconds=lease_ttl
            )
        except SandboxCapacityError:
            if not allow_unslotted_running or not self._is_sandbox_running(
                sandbox_id,
                request_timeout=request_timeout,
                fail_fast_429=fail_fast_429,
            ):
                raise
            reserved, newly_acquired = False, False
        connect_kwargs: dict[str, Any] = {
            "api_key": self.api_key,
            "request_timeout": request_timeout,
        }
        if timeout is not None and _has_explicit_param(Sandbox.connect, "timeout"):
            connect_kwargs["timeout"] = timeout
        if on_resume is not None and _has_explicit_param(Sandbox.connect, "on_resume"):
            connect_kwargs["on_resume"] = on_resume
        try:
            raw = _call_sandbox(
                sandbox_id,
                Sandbox.connect,
                sandbox_id,
                retry_capacity=not fail_fast_429,
                **connect_kwargs,
            )
        except SandboxNotFoundError:
            if reserved:
                _release_platform_slot(sandbox_id)
            raise
        except Exception:
            if reserved and newly_acquired:
                _release_platform_slot(sandbox_id)
            raise
        return E2BSandbox(
            raw,
            str(getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")),
        )

    def get(
        self,
        sandbox_id: str,
        *,
        request_timeout: int | None = None,
        fail_fast_429: bool = False,
    ) -> E2BSandbox:
        return self._connect_with_slot(
            sandbox_id,
            request_timeout=request_timeout,
            fail_fast_429=fail_fast_429,
            allow_unslotted_running=True,
        )

    def delete(self, sandbox: E2BSandbox, *, timeout: int, wait: bool) -> bool:
        del timeout, wait
        sandbox_id = str(getattr(sandbox, "id", "") or "")
        try:
            deleted = bool(_call_sandbox(sandbox_id, sandbox._sandbox.kill))
        except SandboxNotFoundError:
            _release_platform_slot(sandbox_id)
            raise
        if deleted:
            _release_platform_slot(sandbox_id)
        return deleted

    def create_preview_url(
        self, sandbox: E2BSandbox, port: int, *, expires_in_seconds: int
    ) -> SandboxPreview:
        del expires_in_seconds
        host = str(
            _call_sandbox(sandbox.id, sandbox._sandbox.get_host, port) or ""
        ).strip()
        if not host or not sandbox.traffic_access_token:
            raise SandboxProviderError(
                "E2B sandbox did not return a traffic access token for its public host",
                status_code=502,
            )
        return SandboxPreview(
            url=f"https://{host}",
            headers={"E2B-Traffic-Access-Token": sandbox.traffic_access_token},
        )

    @staticmethod
    def _validate_retention_seconds(retention_seconds: Any) -> int:
        if (
            isinstance(retention_seconds, bool)
            or not isinstance(retention_seconds, int)
            or not (
                _MIN_PAUSED_RETENTION_SECONDS
                <= retention_seconds
                <= _MAX_PAUSED_RETENTION_SECONDS
            )
        ):
            raise SandboxProviderConfigurationError(
                "retention_seconds must be an integer between "
                f"{_MIN_PAUSED_RETENTION_SECONDS} and {_MAX_PAUSED_RETENTION_SECONDS}"
            )
        return int(retention_seconds)

    @staticmethod
    def _snapshot_to_info(raw: Any, *, mode: str | None = None) -> SandboxSnapshotInfo:
        snapshot_id = str(getattr(raw, "snapshot_id", None) or getattr(raw, "id", ""))
        raw_names = getattr(raw, "names", None)
        names = tuple(str(item) for item in raw_names if item) if raw_names else ()
        raw_name = getattr(raw, "name", None)
        name = str(raw_name) if raw_name is not None else (names[0] if names else None)
        created_raw = getattr(raw, "created_at", None)
        created_at = (
            created_raw.isoformat()
            if isinstance(created_raw, datetime)
            else str(created_raw)
            if created_raw
            else None
        )
        raw_mode = getattr(raw, "mode", None)
        resolved_mode = str(raw_mode) if raw_mode is not None else mode
        return SandboxSnapshotInfo(
            id=snapshot_id,
            name=name,
            names=names,
            mode=resolved_mode,
            created_at=created_at,
        )

    def set_paused_retention(self, sandbox: E2BSandbox, retention_seconds: int) -> None:
        validated = self._validate_retention_seconds(retention_seconds)
        setter = getattr(sandbox._sandbox, "set_paused_retention", None)
        if not callable(setter):
            raise SandboxProviderConfigurationError(
                "Installed E2B sandbox object does not expose set_paused_retention"
            )
        _call_sandbox(sandbox.id, setter, validated)

    def pause(
        self,
        sandbox: E2BSandbox,
        *,
        keep_memory: bool = False,
        retention_seconds: int | None = None,
    ) -> bool:
        validated_retention = (
            self._validate_retention_seconds(retention_seconds)
            if retention_seconds is not None
            else None
        )
        pause_fn = getattr(sandbox._sandbox, "pause", None)
        if not callable(pause_fn):
            pause_fn = getattr(sandbox._sandbox, "beta_pause", None)
        if not callable(pause_fn):
            raise SandboxProviderConfigurationError(
                "Installed E2B sandbox object does not support pause"
            )
        # e2b >=2.67 refuses passing both deprecated keep_memory and mode;
        # inspect explicit parameters rather than **opts so older SDKs still
        # receive keep_memory cleanly and newer SDKs receive only mode.
        kwargs: dict[str, Any] = {}
        if _has_explicit_param(pause_fn, "mode"):
            kwargs["mode"] = "full" if keep_memory else "filesystem"
        elif _has_explicit_param(pause_fn, "keep_memory"):
            kwargs["keep_memory"] = keep_memory
        result = _call_sandbox(sandbox.id, pause_fn, **kwargs)
        paused = True if result is None else bool(result)
        if paused:
            _release_platform_slot(sandbox.id)
            if validated_retention is not None:
                self.set_paused_retention(sandbox, validated_retention)
        return paused

    def resume(
        self,
        sandbox_id: str,
        *,
        timeout: int = 60,
        request_timeout: int | None = None,
    ) -> E2BSandbox:
        return self._connect_with_slot(
            sandbox_id,
            timeout=timeout,
            on_resume="restore",
            request_timeout=request_timeout,
            validate_resources=True,
        )

    def create_snapshot(
        self,
        sandbox: E2BSandbox,
        *,
        name: str | None = None,
        mode: str = "filesystem",
    ) -> SandboxSnapshotInfo:
        if mode not in {"full", "filesystem"}:
            raise SandboxProviderConfigurationError(
                f"invalid E2B snapshot mode {mode!r}; expected 'full' or 'filesystem'"
            )
        create_fn = getattr(sandbox._sandbox, "create_snapshot", None)
        if not callable(create_fn):
            raise SandboxProviderConfigurationError(
                "Installed E2B sandbox object does not expose create_snapshot"
            )
        kwargs: dict[str, Any] = {}
        if name is not None and _has_explicit_param(create_fn, "name"):
            kwargs["name"] = name
        if _has_explicit_param(create_fn, "mode"):
            kwargs["mode"] = mode
        raw = _call_sandbox(sandbox.id, create_fn, **kwargs)
        return self._snapshot_to_info(raw, mode=mode)

    def list_snapshots(
        self,
        *,
        sandbox: E2BSandbox | None = None,
        sandbox_id: str | None = None,
        name: str | None = None,
        limit: int | None = None,
    ) -> list[SandboxSnapshotInfo]:
        from e2b import Sandbox

        target_sandbox_id = str(
            (sandbox.id if sandbox is not None else None) or sandbox_id or ""
        ).strip()
        if not target_sandbox_id:
            raise SandboxProviderConfigurationError(
                "sandbox or sandbox_id is required to scope snapshot listing"
            )
        kwargs: dict[str, Any] = {}
        # e2b.Sandbox.list_snapshots uses @class_method_variant("_cls_list_snapshots"),
        # so inspect.signature(Sandbox.list_snapshots) reports the instance signature
        # without sandbox_id even though Sandbox.list_snapshots(sandbox_id=...) supports it.
        list_fn = getattr(Sandbox, "list_snapshots", None)
        if callable(list_fn):
            call_fn = list_fn
            kwargs["sandbox_id"] = target_sandbox_id
        elif sandbox is not None and callable(
            getattr(sandbox._sandbox, "list_snapshots", None)
        ):
            call_fn = sandbox._sandbox.list_snapshots
        else:
            raise SandboxProviderConfigurationError(
                "Installed E2B SDK does not support sandbox-scoped list_snapshots"
            )
        if _supports_kwarg(call_fn, "api_key"):
            kwargs["api_key"] = self.api_key
        if name is not None and _has_explicit_param(call_fn, "name"):
            kwargs["name"] = name
        if limit is not None and _has_explicit_param(call_fn, "limit"):
            kwargs["limit"] = limit

        paginator = _call(call_fn, **kwargs)
        items: list[Any] = []
        if hasattr(paginator, "next_items") and callable(paginator.next_items):
            while True:
                batch = list(paginator.next_items() or [])
                if not batch:
                    break
                items.extend(batch)
                if (limit is not None and len(items) >= limit) or not getattr(
                    paginator, "has_next", False
                ):
                    break
        elif paginator is not None:
            items = list(paginator)
        if limit is not None:
            items = items[:limit]
        return [self._snapshot_to_info(item) for item in items]

    def list_sandboxes(
        self,
        *,
        metadata: dict[str, str] | Any = None,
        limit: int | None = None,
        timeout: int = 30,
    ) -> list[SandboxSummary]:
        from e2b import Sandbox

        list_fn = getattr(Sandbox, "list", None)
        if not callable(list_fn):
            return []
        kwargs: dict[str, Any] = {}
        if _supports_kwarg(list_fn, "api_key"):
            kwargs["api_key"] = self.api_key
        if _supports_kwarg(list_fn, "request_timeout"):
            kwargs["request_timeout"] = timeout
        if limit is not None and _has_explicit_param(list_fn, "limit"):
            kwargs["limit"] = limit
        paginator = _call(list_fn, **kwargs)
        items: list[Any] = []
        if hasattr(paginator, "next_items") and callable(paginator.next_items):
            while True:
                batch = list(paginator.next_items() or [])
                if not batch:
                    break
                items.extend(batch)
                if (limit is not None and len(items) >= limit) or not getattr(
                    paginator, "has_next", False
                ):
                    break
        elif paginator is not None:
            items = list(paginator)
        results: list[SandboxSummary] = []
        for raw in items:
            sid = _sandbox_id_of(raw)
            if not sid:
                continue
            raw_meta = getattr(raw, "metadata", None)
            meta = (
                {str(k): str(v) for k, v in raw_meta.items()}
                if isinstance(raw_meta, dict)
                else {}
            )
            if metadata and any(
                meta.get(str(k)) != str(v) for k, v in metadata.items()
            ):
                continue
            raw_started = getattr(raw, "started_at", None)
            started_at: datetime | None = None
            if isinstance(raw_started, datetime):
                started_at = (
                    raw_started.replace(tzinfo=UTC)
                    if raw_started.tzinfo is None
                    else raw_started
                )
            elif isinstance(raw_started, str) and raw_started.strip():
                try:
                    parsed = datetime.fromisoformat(raw_started.replace("Z", "+00:00"))
                    started_at = (
                        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
                    )
                except ValueError:
                    started_at = None
            raw_state = getattr(raw, "state", None)
            results.append(
                SandboxSummary(
                    id=sid,
                    metadata=meta,
                    started_at=started_at,
                    state=str(raw_state) if raw_state is not None else None,
                )
            )
            if limit is not None and len(results) >= limit:
                break
        return results

    def delete_snapshot(
        self, snapshot_id: str, *, sandbox_id: str | None = None
    ) -> bool:
        from e2b import Sandbox

        if sandbox_id is not None:
            owned = self.list_snapshots(sandbox_id=sandbox_id)
            if not any(item.id == snapshot_id for item in owned):
                return False
        delete_fn = getattr(Sandbox, "delete_snapshot", None)
        if not callable(delete_fn):
            raise SandboxProviderConfigurationError(
                "Installed E2B SDK does not expose Sandbox.delete_snapshot"
            )
        kwargs: dict[str, Any] = {}
        if _supports_kwarg(delete_fn, "api_key"):
            kwargs["api_key"] = self.api_key
        return bool(_call(delete_fn, snapshot_id, **kwargs))


def _is_file_not_found(exc: Exception) -> bool:
    from e2b import FileNotFoundException

    return isinstance(exc, FileNotFoundException)
