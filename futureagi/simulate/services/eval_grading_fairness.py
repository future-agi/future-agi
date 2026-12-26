"""Per-organization admission cap and fair dispatch queue for eval grading.

Prevents a single organization's bulk grading burst from monopolizing the
shared ``tasks_xl`` queue and starving other organizations past the scoring
start-timeout clock. Uses atomic Redis ZSET leases + a per-org FIFO pending
list when Redis is available, and fails open to immediate dispatch when Redis
is unavailable so grading never stalls on a Redis outage.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

EVAL_FAIRNESS_WAITING_KEY = "eval_fairness_waiting_at"

_IN_FLIGHT_KEY_PREFIX = "simulate:eval_grading:in_flight:org:"
_PENDING_KEY_PREFIX = "simulate:eval_grading:pending:org:"

_ACQUIRE_LUA = """
local org_key = KEYS[1]
local job_id = ARGV[1]
local now = tonumber(ARGV[2])
local expires_at = tonumber(ARGV[3])
local per_org_limit = tonumber(ARGV[4])
local key_ttl = tonumber(ARGV[5])

redis.call('ZREMRANGEBYSCORE', org_key, '-inf', now)

if redis.call('ZSCORE', org_key, job_id) then
    redis.call('ZADD', org_key, expires_at, job_id)
    redis.call('EXPIRE', org_key, key_ttl)
    return {1, 'already_held'}
end

if redis.call('ZCARD', org_key) >= per_org_limit then
    return {0, 'org_capacity'}
end

redis.call('ZADD', org_key, expires_at, job_id)
redis.call('EXPIRE', org_key, key_ttl)
return {1, 'acquired'}
"""

_RELEASE_LUA = """
local org_key = KEYS[1]
local job_id = ARGV[1]
redis.call('ZREM', org_key, job_id)
return 1
"""

_COUNT_LUA = """
local org_key = KEYS[1]
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', org_key, '-inf', now)
return redis.call('ZCARD', org_key)
"""

_redis_lock = threading.Lock()
_redis_state: dict[str, Any] = {"client": None, "retry_after": 0.0}


def max_in_flight_per_org() -> int:
    raw = os.getenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "50")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 50


def slot_ttl_seconds() -> int:
    raw = os.getenv("SIMULATE_EVAL_GRADING_SLOT_TTL_SECONDS", "1800")
    try:
        return max(60, int(raw))
    except (TypeError, ValueError):
        return 1800


def pending_queue_ttl_seconds() -> int:
    raw = os.getenv("SIMULATE_EVAL_GRADING_PENDING_TTL_SECONDS", "21600")
    try:
        return max(300, int(raw))
    except (TypeError, ValueError):
        return 21600


def _normalize_org(org_id: str | None) -> str:
    cleaned = str(org_id or "").strip()
    return cleaned or "default"


def _in_flight_key(org_id: str) -> str:
    return f"{_IN_FLIGHT_KEY_PREFIX}{_normalize_org(org_id)}"


def _pending_key(org_id: str) -> str:
    return f"{_PENDING_KEY_PREFIX}{_normalize_org(org_id)}"


def _redis_exception_types() -> tuple[type[BaseException], ...]:
    base: tuple[type[BaseException], ...] = (
        OSError,
        TimeoutError,
        ValueError,
        TypeError,
        RuntimeError,
        ImportError,
    )
    try:
        from redis.exceptions import RedisError

        return (*base, RedisError)
    except ImportError:
        return base


_BEST_EFFORT_DB_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    RuntimeError,
)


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
        except _redis_exception_types() as exc:
            logger.warning(
                "eval_grading_fairness_redis_unavailable: %s",
                exc,
            )
            _redis_state["retry_after"] = now + 5.0
            return None


def _reset_redis_client(failed_client: Any) -> None:
    with _redis_lock:
        if _redis_state["client"] is failed_client:
            _redis_state["client"] = None
            _redis_state["retry_after"] = time.monotonic() + 5.0


def try_acquire_grading_slot(
    org_id: str | None,
    job_id: str,
    *,
    redis_client: Any | None = None,
) -> tuple[bool, str]:
    """Try to reserve an in-flight grading slot for ``org_id``.

    Fails open (returns ``(True, "redis_unavailable")``) when Redis is
    unreachable so grading never stalls on a Redis outage.
    """
    client = redis_client if redis_client is not None else _get_redis_client()
    if client is None:
        return True, "redis_unavailable"

    now = time.time()
    ttl = slot_ttl_seconds()
    limit = max_in_flight_per_org()
    try:
        raw = client.eval(
            _ACQUIRE_LUA,
            1,
            _in_flight_key(_normalize_org(org_id)),
            str(job_id),
            str(now),
            str(now + ttl),
            str(limit),
            str(ttl + 60),
        )
        admitted = bool(int(raw[0]))
        reason = raw[1].decode("utf-8") if isinstance(raw[1], bytes) else str(raw[1])
        return admitted, reason
    except _redis_exception_types() as exc:
        logger.warning("eval_grading_fairness_acquire_failed: %s", exc)
        if redis_client is None:
            _reset_redis_client(client)
        return True, "redis_unavailable"


def release_grading_slot(
    org_id: str | None,
    job_id: str,
    *,
    redis_client: Any | None = None,
) -> None:
    """Release an in-flight grading slot for ``org_id``."""
    client = redis_client if redis_client is not None else _get_redis_client()
    if client is None:
        return
    try:
        client.eval(
            _RELEASE_LUA,
            1,
            _in_flight_key(_normalize_org(org_id)),
            str(job_id),
        )
    except _redis_exception_types() as exc:
        logger.warning("eval_grading_fairness_release_failed: %s", exc)
        if redis_client is None:
            _reset_redis_client(client)


def in_flight_grading_count(
    org_id: str | None,
    *,
    redis_client: Any | None = None,
) -> int:
    """Return active non-expired in-flight grading count for ``org_id``."""
    client = redis_client if redis_client is not None else _get_redis_client()
    if client is None:
        return 0
    try:
        return int(
            client.eval(
                _COUNT_LUA,
                1,
                _in_flight_key(_normalize_org(org_id)),
                str(time.time()),
            )
        )
    except _redis_exception_types() as exc:
        logger.warning("eval_grading_fairness_count_failed: %s", exc)
        if redis_client is None:
            _reset_redis_client(client)
        return 0


def enqueue_deferred_grading(
    org_id: str | None,
    payload: dict[str, Any],
    *,
    redis_client: Any | None = None,
) -> bool:
    """Append a deferred grading payload to ``org_id``'s FIFO pending queue."""
    client = redis_client if redis_client is not None else _get_redis_client()
    if client is None:
        return False
    key = _pending_key(_normalize_org(org_id))
    try:
        client.rpush(key, json.dumps(payload))
        client.expire(key, pending_queue_ttl_seconds())
        return True
    except _redis_exception_types() as exc:
        logger.warning("eval_grading_fairness_enqueue_failed: %s", exc)
        if redis_client is None:
            _reset_redis_client(client)
        return False


def pop_next_deferred_grading(
    org_id: str | None,
    *,
    redis_client: Any | None = None,
) -> dict[str, Any] | None:
    """Pop the oldest deferred grading payload for ``org_id``, if any."""
    client = redis_client if redis_client is not None else _get_redis_client()
    if client is None:
        return None
    try:
        raw = client.lpop(_pending_key(_normalize_org(org_id)))
        if raw is None:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except _redis_exception_types() as exc:
        logger.warning("eval_grading_fairness_pop_failed: %s", exc)
        if redis_client is None:
            _reset_redis_client(client)
        return None


def _default_dispatch(
    call_execution_id: str,
    eval_config_ids: list[str] | None = None,
    skip_existing: bool = False,
    expected_reset: Any = None,
) -> Any:
    from simulate.services.test_executor import _run_simulate_evaluations_task

    kwargs: dict[str, Any] = {
        "eval_config_ids": eval_config_ids,
        "skip_existing": skip_existing,
    }
    if expected_reset is not None:
        kwargs["expected_reset"] = expected_reset
    return _run_simulate_evaluations_task.apply_async(
        args=(str(call_execution_id),),
        kwargs=kwargs,
    )


def _mark_call_fairness_waiting(
    call_execution_id: str,
    eval_config_ids: list[str] | None = None,
) -> None:
    """Stamp ``eval_fairness_waiting_at`` so deferred calls don't prematurely start_timeout."""
    from django.db import DatabaseError, transaction

    db_errors: tuple[type[BaseException], ...] = (
        DatabaseError,
        *_BEST_EFFORT_DB_ERRORS,
    )
    try:
        from django.utils import timezone

        from simulate.models import CallExecution

        now_iso = timezone.now().isoformat()
        with transaction.atomic():
            call = (
                CallExecution.objects.select_for_update()
                .only("id", "call_metadata")
                .filter(id=call_execution_id)
                .first()
            )
            if call is None:
                return
            meta = dict(call.call_metadata or {})
            meta[EVAL_FAIRNESS_WAITING_KEY] = now_iso
            call.call_metadata = meta
            call.save(update_fields=["call_metadata"])
    except db_errors as exc:
        logger.warning(
            "eval_grading_fairness_mark_waiting_failed for %s: %s",
            call_execution_id,
            exc,
        )


def _mark_call_fairness_admitted(
    call_execution_id: str,
    eval_config_ids: list[str] | None = None,
) -> None:
    """Clear fairness waiting marker and refresh ``eval_queued_at`` upon real admission."""
    from django.db import DatabaseError, transaction

    db_errors: tuple[type[BaseException], ...] = (
        DatabaseError,
        *_BEST_EFFORT_DB_ERRORS,
    )
    try:
        from django.utils import timezone

        from simulate.models import CallExecution
        from simulate.services.harness_run_evals import EVAL_QUEUED_KEY

        now_iso = timezone.now().isoformat()
        with transaction.atomic():
            call = (
                CallExecution.objects.select_for_update()
                .only("id", "call_metadata")
                .filter(id=call_execution_id)
                .first()
            )
            if call is None:
                return
            meta = dict(call.call_metadata or {})
            meta.pop(EVAL_FAIRNESS_WAITING_KEY, None)
            if eval_config_ids:
                stamps = dict(meta.get(EVAL_QUEUED_KEY) or {})
                for cfg_id in eval_config_ids:
                    stamps[str(cfg_id)] = now_iso
                meta[EVAL_QUEUED_KEY] = stamps
            call.call_metadata = meta
            call.save(update_fields=["call_metadata"])
    except db_errors as exc:
        logger.warning(
            "eval_grading_fairness_mark_admitted_failed for %s: %s",
            call_execution_id,
            exc,
        )


def dispatch_eval_grading_with_fairness(
    call_execution_id: str,
    *,
    org_id: str | None,
    eval_config_ids: list[str] | None = None,
    skip_existing: bool = False,
    expected_reset: Any = None,
    dispatch_fn: Callable[..., Any] | None = None,
    mark_deferred_fn: Callable[[str, list[str] | None], None] | None = None,
    redis_client: Any | None = None,
) -> dict[str, Any]:
    """Admit and dispatch a grading job under ``org_id``'s per-org in-flight cap.

    When ``org_id`` is at capacity, queues the job in ``org_id``'s deferred FIFO
    list and marks the call as waiting for fairness admission so its start-timeout
    clock does not expire before it actually enters ``tasks_xl``.
    """
    dispatch = dispatch_fn or _default_dispatch
    job_id = str(call_execution_id)
    admitted, reason = try_acquire_grading_slot(
        org_id, job_id, redis_client=redis_client
    )
    if admitted:
        try:
            task = dispatch(
                job_id,
                eval_config_ids=eval_config_ids,
                skip_existing=skip_existing,
                expected_reset=expected_reset,
            )
        except Exception:
            if reason != "redis_unavailable":
                release_grading_slot(org_id, job_id, redis_client=redis_client)
            raise
        return {
            "admitted": True,
            "reason": reason,
            "deferred": False,
            "task": task,
        }

    payload = {
        "call_execution_id": job_id,
        "eval_config_ids": list(eval_config_ids)
        if eval_config_ids is not None
        else None,
        "skip_existing": bool(skip_existing),
        "expected_reset": expected_reset,
    }
    enqueued = enqueue_deferred_grading(org_id, payload, redis_client=redis_client)
    if not enqueued:
        # Fail open if enqueue failed mid-outage so the job is never dropped.
        task = dispatch(
            job_id,
            eval_config_ids=eval_config_ids,
            skip_existing=skip_existing,
            expected_reset=expected_reset,
        )
        return {
            "admitted": True,
            "reason": "enqueue_failed_fail_open",
            "deferred": False,
            "task": task,
        }

    marker = mark_deferred_fn or _mark_call_fairness_waiting
    marker(job_id, eval_config_ids)
    return {
        "admitted": False,
        "reason": reason,
        "deferred": True,
        "task": None,
    }


def on_grading_job_finished(
    org_id: str | None,
    job_id: str,
    *,
    dispatch_fn: Callable[..., Any] | None = None,
    on_admitted_fn: Callable[[str, list[str] | None], None] | None = None,
    redis_client: Any | None = None,
    max_admit: int | None = None,
) -> int:
    """Release ``job_id``'s slot and admit queued work for ``org_id`` up to cap."""
    release_grading_slot(org_id, job_id, redis_client=redis_client)
    dispatch = dispatch_fn or _default_dispatch
    admitted_hook = on_admitted_fn or _mark_call_fairness_admitted
    cap = max_admit if max_admit is not None else max_in_flight_per_org()

    admitted_count = 0
    for _ in range(max(1, cap)):
        pending = pop_next_deferred_grading(org_id, redis_client=redis_client)
        if pending is None:
            break
        next_call_id = str(pending.get("call_execution_id") or "")
        if not next_call_id:
            continue
        next_configs = pending.get("eval_config_ids")
        next_skip = bool(pending.get("skip_existing", False))
        next_reset = pending.get("expected_reset")

        ok, reason = try_acquire_grading_slot(
            org_id, next_call_id, redis_client=redis_client
        )
        if not ok:
            # Another worker took the slot; re-enqueue and stop draining.
            enqueue_deferred_grading(org_id, pending, redis_client=redis_client)
            break

        try:
            dispatch(
                next_call_id,
                eval_config_ids=next_configs,
                skip_existing=next_skip,
                expected_reset=next_reset,
            )
        except Exception as exc:  # noqa: BLE001 - broker/dispatch error must roll back slot and deferred state
            logger.warning(
                "eval_grading_fairness_admit_dispatch_failed for %s: %s",
                next_call_id,
                exc,
            )
            if reason != "redis_unavailable":
                release_grading_slot(org_id, next_call_id, redis_client=redis_client)
            enqueue_deferred_grading(org_id, pending, redis_client=redis_client)
            break

        admitted_hook(next_call_id, next_configs)
        admitted_count += 1

    return admitted_count
