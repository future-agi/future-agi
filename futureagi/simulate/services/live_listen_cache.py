"""Ephemeral cache for live-listen capability URLs and LiveKit room monitors.

Capability URLs and LiveKit room monitor details are never persisted to the
database, logs, event streams, or share payloads. They live only in this cache
with a bounded TTL and are cleared as soon as a trial enters grading, seals a
receipt, or its run stops/terminates.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, TypedDict
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import CallMonitorProvider

if TYPE_CHECKING:
    from simulate.models import HostedHarnessJob

logger = logging.getLogger(__name__)

LISTEN_URL_MAX_TTL_SECONDS = 3600
# Matches ALK call_runner._DEFAULT_CALL_TIMEOUT_SECONDS when no explicit per-call limit is set.
DEFAULT_LISTEN_CALL_LENGTH_SECONDS = 480
_LISTEN_URL_KEY_PREFIX = "live_run:listen_url"
_LIVEKIT_MONITOR_KEY_PREFIX = "live_run:listen_livekit"
_LISTEN_LOCK_PREFIX = "live-listen"


class CachedListenMonitor(TypedDict):
    listen_url: str
    provider: str
    expires_at: str | None


class CachedLiveKitMonitor(TypedDict):
    provider: str
    room_name: str
    livekit_url: str
    expires_at: str | None
    cache_expires_at: str | None


def listen_url_cache_key(execution_id: UUID | str, scenario_key: str) -> str:
    return f"{_LISTEN_URL_KEY_PREFIX}:{execution_id}:{scenario_key}"


def livekit_monitor_cache_key(execution_id: UUID | str, scenario_key: str) -> str:
    return f"{_LIVEKIT_MONITOR_KEY_PREFIX}:{execution_id}:{scenario_key}"


@contextmanager
def listen_cache_lock(execution_id: UUID | str) -> Iterator[None]:
    """Serialize listen-monitor publication and lifecycle cleanup for one run."""
    from simulate.services.harness_agent_versions import advisory_xact_lock

    with transaction.atomic():
        advisory_xact_lock(f"{_LISTEN_LOCK_PREFIX}:{execution_id}")
        yield


def compute_listen_url_ttl_seconds(
    *,
    expires_at: datetime | None = None,
    max_call_seconds: int | None = None,
    call_started_at: datetime | None = None,
    deadline_at: datetime | None = None,
    now: datetime | None = None,
) -> int:
    """Compute a bounded cache TTL in seconds, or 0 when any bound is exhausted."""
    current_time = now if now is not None else timezone.now()
    ttl = LISTEN_URL_MAX_TTL_SECONDS

    if max_call_seconds is not None:
        if max_call_seconds <= 0:
            return 0
        ttl = min(ttl, max_call_seconds)
        if call_started_at is not None:
            call_deadline = call_started_at + timedelta(seconds=max_call_seconds)
            remaining_call = math.ceil((call_deadline - current_time).total_seconds())
            if remaining_call <= 0:
                return 0
            ttl = min(ttl, remaining_call)

    if deadline_at is not None:
        remaining_deadline = math.ceil((deadline_at - current_time).total_seconds())
        if remaining_deadline <= 0:
            return 0
        ttl = min(ttl, remaining_deadline)

    if expires_at is not None:
        remaining_provider = math.ceil((expires_at - current_time).total_seconds())
        if remaining_provider <= 0:
            return 0
        ttl = min(ttl, remaining_provider)

    return ttl


def _delete_single_cache_key(
    *, key: str, execution_id: UUID | str, scenario_key: str
) -> None:
    try:
        cache.delete(key)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup; never log URL or room
        logger.warning(
            "live listen cache delete failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )


def store_listen_url(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    listen_url: str,
    provider: str = CallMonitorProvider.VAPI,
    expires_at: datetime | None = None,
    expires_at_raw: str | None = None,
    max_call_seconds: int | None = None,
    call_started_at: datetime | None = None,
    deadline_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """Store a capability listen URL in ephemeral cache; never logs the URL."""
    current_time = now if now is not None else timezone.now()
    ttl = compute_listen_url_ttl_seconds(
        expires_at=expires_at,
        max_call_seconds=max_call_seconds,
        call_started_at=call_started_at,
        deadline_at=deadline_at,
        now=current_time,
    )
    key = listen_url_cache_key(execution_id, scenario_key)
    if ttl <= 0:
        _delete_single_cache_key(
            key=key, execution_id=execution_id, scenario_key=scenario_key
        )
        return False
    cache_expires_at = (current_time + timedelta(seconds=ttl)).isoformat()
    value = {
        "listen_url": listen_url,
        "provider": str(provider),
        "expires_at": (
            expires_at_raw
            if expires_at_raw is not None
            else (expires_at.isoformat() if expires_at is not None else None)
        ),
        "cache_expires_at": cache_expires_at,
    }
    try:
        cache.set(key, value, timeout=ttl)
    except Exception as exc:  # noqa: BLE001 - fail-open on cache write; never log URL
        logger.warning(
            "live listen cache write failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )
        return False
    return True


def store_livekit_monitor(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    room_name: str,
    livekit_url: str,
    provider: str = CallMonitorProvider.LIVEKIT,
    expires_at: datetime | None = None,
    expires_at_raw: str | None = None,
    max_call_seconds: int | None = None,
    call_started_at: datetime | None = None,
    deadline_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """Store LiveKit room monitor metadata in ephemeral cache; never logs URL or room."""
    current_time = now if now is not None else timezone.now()
    ttl = compute_listen_url_ttl_seconds(
        expires_at=expires_at,
        max_call_seconds=max_call_seconds,
        call_started_at=call_started_at,
        deadline_at=deadline_at,
        now=current_time,
    )
    key = livekit_monitor_cache_key(execution_id, scenario_key)
    if ttl <= 0:
        _delete_single_cache_key(
            key=key, execution_id=execution_id, scenario_key=scenario_key
        )
        return False
    cache_expires_at = (current_time + timedelta(seconds=ttl)).isoformat()
    value = {
        "provider": str(provider),
        "room_name": room_name,
        "livekit_url": livekit_url,
        "expires_at": (
            expires_at_raw
            if expires_at_raw is not None
            else (expires_at.isoformat() if expires_at is not None else None)
        ),
        "cache_expires_at": cache_expires_at,
    }
    try:
        cache.set(key, value, timeout=ttl)
    except Exception as exc:  # noqa: BLE001 - fail-open on cache write; never log details
        logger.warning(
            "live listen livekit cache write failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )
        return False
    return True


def _is_expired_timestamp(raw: object, current_time: datetime) -> bool:
    if not isinstance(raw, str):
        return False
    parsed = parse_datetime(raw)
    return (
        parsed is not None and not timezone.is_naive(parsed) and parsed <= current_time
    )


def get_listen_monitor(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    now: datetime | None = None,
) -> CachedListenMonitor | None:
    """Return cached Vapi monitor metadata for an active trial, or None (fail-closed)."""
    key = listen_url_cache_key(execution_id, scenario_key)
    try:
        stored = cache.get(key)
    except Exception as exc:  # noqa: BLE001 - fail-closed on cache read errors
        logger.warning(
            "live listen cache read failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )
        return None
    if not isinstance(stored, dict):
        return None
    listen_url = stored.get("listen_url")
    provider = stored.get("provider")
    expires_at_raw = stored.get("expires_at")
    if (
        not isinstance(listen_url, str)
        or not isinstance(provider, str)
        or (expires_at_raw is not None and not isinstance(expires_at_raw, str))
    ):
        return None
    current_time = now if now is not None else timezone.now()
    if _is_expired_timestamp(expires_at_raw, current_time) or _is_expired_timestamp(
        stored.get("cache_expires_at"), current_time
    ):
        _delete_single_cache_key(
            key=key, execution_id=execution_id, scenario_key=scenario_key
        )
        return None
    return {
        "listen_url": listen_url,
        "provider": provider,
        "expires_at": expires_at_raw,
    }


def get_livekit_monitor(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    now: datetime | None = None,
) -> CachedLiveKitMonitor | None:
    """Return cached LiveKit room monitor metadata for an active trial, or None (fail-closed)."""
    key = livekit_monitor_cache_key(execution_id, scenario_key)
    try:
        stored = cache.get(key)
    except Exception as exc:  # noqa: BLE001 - fail-closed on cache read errors
        logger.warning(
            "live listen livekit cache read failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )
        return None
    if not isinstance(stored, dict):
        return None
    provider = stored.get("provider")
    room_name = stored.get("room_name")
    livekit_url = stored.get("livekit_url")
    expires_at_raw = stored.get("expires_at")
    cache_expires_at_raw = stored.get("cache_expires_at")
    if (
        provider != CallMonitorProvider.LIVEKIT.value
        or not isinstance(room_name, str)
        or not room_name
        or not isinstance(livekit_url, str)
        or not livekit_url
        or (expires_at_raw is not None and not isinstance(expires_at_raw, str))
        or (
            cache_expires_at_raw is not None
            and not isinstance(cache_expires_at_raw, str)
        )
    ):
        return None
    current_time = now if now is not None else timezone.now()
    if _is_expired_timestamp(expires_at_raw, current_time) or _is_expired_timestamp(
        cache_expires_at_raw, current_time
    ):
        _delete_single_cache_key(
            key=key, execution_id=execution_id, scenario_key=scenario_key
        )
        return None
    return {
        "provider": provider,
        "room_name": room_name,
        "livekit_url": livekit_url,
        "expires_at": expires_at_raw,
        "cache_expires_at": cache_expires_at_raw,
    }


def get_listen_url(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    now: datetime | None = None,
) -> str | None:
    entry = get_listen_monitor(
        execution_id=execution_id,
        scenario_key=scenario_key,
        now=now,
    )
    return entry["listen_url"] if entry is not None else None


def clear_listen_url(*, execution_id: UUID | str, scenario_key: str) -> None:
    """Clear both Vapi and LiveKit monitor entries for one trial."""
    keys = [
        listen_url_cache_key(execution_id, scenario_key),
        livekit_monitor_cache_key(execution_id, scenario_key),
    ]
    try:
        cache.delete_many(keys)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup; never log URL or room
        logger.warning(
            "live listen cache delete failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )


def clear_trial_listen_url(*, execution_id: UUID | str, scenario_key: str) -> None:
    """Clear both Vapi and LiveKit listen entries for a trial serialized against publication."""
    with listen_cache_lock(execution_id):
        clear_listen_url(execution_id=execution_id, scenario_key=scenario_key)


def clear_run_listen_urls(
    *, execution_id: UUID | str, scenario_keys: Iterable[str]
) -> None:
    unique_keys = [key for key in set(scenario_keys) if key]
    keys = [
        cache_key
        for scenario_key in unique_keys
        for cache_key in (
            listen_url_cache_key(execution_id, scenario_key),
            livekit_monitor_cache_key(execution_id, scenario_key),
        )
    ]
    if not keys:
        return
    try:
        cache.delete_many(keys)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup; never log URL or room
        logger.warning(
            "live listen cache bulk delete failed execution_id=%s count=%d error=%s",
            execution_id,
            len(keys),
            type(exc).__name__,
        )


def clear_job_listen_urls_unlocked(*, job_id: UUID, execution_id: UUID | str) -> None:
    """Clear all trial listen entries for a job; caller must hold listen_cache_lock."""
    from simulate.models import HostedHarnessExecution, HostedHarnessScenario

    execution_keys = list(
        HostedHarnessExecution.no_workspace_objects.filter(job_id=job_id).values_list(
            "execution_key", flat=True
        )
    )
    scenario_keys = list(
        HostedHarnessScenario.no_workspace_objects.filter(job_id=job_id).values_list(
            "scenario_key", flat=True
        )
    )
    clear_run_listen_urls(
        execution_id=execution_id,
        scenario_keys=[*execution_keys, *scenario_keys],
    )


def clear_job_listen_urls(job: HostedHarnessJob) -> None:
    """Clear all cached listen entries belonging to a hosted harness run."""
    if job.test_execution_id is None:
        return
    with listen_cache_lock(job.test_execution_id):
        clear_job_listen_urls_unlocked(
            job_id=job.id, execution_id=job.test_execution_id
        )
