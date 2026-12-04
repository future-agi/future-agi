"""Ephemeral cache for Vapi live-listen capability URLs.

Capability URLs are never persisted to the database, logs, event streams, or
share payloads. They live only in this cache with a bounded TTL and are cleared
as soon as a trial enters grading, seals a receipt, or its run stops/terminates.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, TypedDict
from uuid import UUID

from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import CallMonitorProvider

if TYPE_CHECKING:
    from simulate.models import HostedHarnessJob

logger = logging.getLogger(__name__)

LISTEN_URL_MAX_TTL_SECONDS = 3600
_LISTEN_URL_KEY_PREFIX = "live_run:listen_url"


class CachedListenMonitor(TypedDict):
    listen_url: str
    provider: str
    expires_at: str | None


def listen_url_cache_key(execution_id: UUID | str, scenario_key: str) -> str:
    return f"{_LISTEN_URL_KEY_PREFIX}:{execution_id}:{scenario_key}"


def compute_listen_url_ttl_seconds(
    *,
    expires_at: datetime | None = None,
    max_call_seconds: int | None = None,
    now: datetime | None = None,
) -> int:
    """Compute a bounded cache TTL in seconds, or 0 when already expired."""
    current_time = now if now is not None else timezone.now()
    ttl = LISTEN_URL_MAX_TTL_SECONDS
    if max_call_seconds is not None and max_call_seconds > 0:
        ttl = min(ttl, max_call_seconds)
    if expires_at is not None:
        remaining = math.ceil((expires_at - current_time).total_seconds())
        if remaining <= 0:
            return 0
        ttl = min(ttl, remaining)
    return ttl


def store_listen_url(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    listen_url: str,
    provider: str = CallMonitorProvider.VAPI,
    expires_at: datetime | None = None,
    expires_at_raw: str | None = None,
    max_call_seconds: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Store a capability listen URL in ephemeral cache; never logs the URL."""
    ttl = compute_listen_url_ttl_seconds(
        expires_at=expires_at,
        max_call_seconds=max_call_seconds,
        now=now,
    )
    key = listen_url_cache_key(execution_id, scenario_key)
    if ttl <= 0:
        clear_listen_url(execution_id=execution_id, scenario_key=scenario_key)
        return False
    value: CachedListenMonitor = {
        "listen_url": listen_url,
        "provider": provider,
        "expires_at": (
            expires_at_raw
            if expires_at_raw is not None
            else (expires_at.isoformat() if expires_at is not None else None)
        ),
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


def get_listen_monitor(
    *,
    execution_id: UUID | str,
    scenario_key: str,
    now: datetime | None = None,
) -> CachedListenMonitor | None:
    """Return cached monitor metadata for an active trial, or None (fail-closed)."""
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
    if expires_at_raw is not None:
        parsed_expires_at = parse_datetime(expires_at_raw)
        current_time = now if now is not None else timezone.now()
        if (
            parsed_expires_at is not None
            and not timezone.is_naive(parsed_expires_at)
            and parsed_expires_at <= current_time
        ):
            clear_listen_url(execution_id=execution_id, scenario_key=scenario_key)
            return None
    return {
        "listen_url": listen_url,
        "provider": provider,
        "expires_at": expires_at_raw,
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
    key = listen_url_cache_key(execution_id, scenario_key)
    try:
        cache.delete(key)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup; never log URL
        logger.warning(
            "live listen cache delete failed execution_id=%s scenario_key=%s error=%s",
            execution_id,
            scenario_key,
            type(exc).__name__,
        )


def clear_run_listen_urls(
    *, execution_id: UUID | str, scenario_keys: Iterable[str]
) -> None:
    keys = [
        listen_url_cache_key(execution_id, key) for key in set(scenario_keys) if key
    ]
    if not keys:
        return
    try:
        cache.delete_many(keys)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup; never log URL
        logger.warning(
            "live listen cache bulk delete failed execution_id=%s count=%d error=%s",
            execution_id,
            len(keys),
            type(exc).__name__,
        )


def clear_job_listen_urls(job: HostedHarnessJob) -> None:
    """Clear all cached listen URLs belonging to a hosted harness run."""
    if job.test_execution_id is None:
        return
    from simulate.models import HostedHarnessExecution, HostedHarnessScenario

    execution_keys = list(
        HostedHarnessExecution.no_workspace_objects.filter(job_id=job.id).values_list(
            "execution_key", flat=True
        )
    )
    scenario_keys = list(
        HostedHarnessScenario.no_workspace_objects.filter(job_id=job.id).values_list(
            "scenario_key", flat=True
        )
    )
    clear_run_listen_urls(
        execution_id=job.test_execution_id,
        scenario_keys=[*execution_keys, *scenario_keys],
    )
