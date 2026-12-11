"""Read-only provider pause projection and auto-clear logic for live run snapshots."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from typing import Any, TypedDict

from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import (
    TERMINAL_LIVE_RUN_STATUSES,
    LiveRunStatus,
    LiveViewEventType,
)

logger = logging.getLogger(__name__)

PAUSE_AUTO_CLEAR_MULTIPLIER = 3
MIN_PAUSE_RETRY_AFTER_FLOOR_SECONDS = 1
MAX_PAUSE_RETRY_AFTER_SECONDS = 3600
MAX_PAUSE_PROVIDER_LENGTH = 64


class ProviderThrottleStatusCode(IntEnum):
    TOO_MANY_REQUESTS = 429
    SERVICE_UNAVAILABLE = 503


ALLOWED_PROVIDER_PAUSE_STATUS_CODES: frozenset[int] = frozenset(
    member.value for member in ProviderThrottleStatusCode
)


class LiveRunPause(TypedDict):
    provider: str
    status_code: int
    retry_after_s: int
    since: str


@dataclass(frozen=True)
class ActiveProviderPause:
    provider: str
    status_code: int
    retry_after_s: int
    paused_at: datetime
    expires_at: datetime


def compute_pause_expires_at(
    *,
    paused_at: datetime,
    retry_after_s: int,
) -> datetime:
    """Return the auto-clear deadline (paused_at + retry_after_s * 3, floored when <= 0)."""
    normalized_paused_at = _normalize_datetime(paused_at)
    bounded_retry_after = min(retry_after_s, MAX_PAUSE_RETRY_AFTER_SECONDS)
    effective_retry_after = max(
        bounded_retry_after,
        MIN_PAUSE_RETRY_AFTER_FLOOR_SECONDS,
    )
    return normalized_paused_at + timedelta(
        seconds=effective_retry_after * PAUSE_AUTO_CLEAR_MULTIPLIER
    )


def pause_expires_at_from_payload(
    pause: Mapping[str, Any] | None,
) -> datetime | None:
    """Derive the auto-clear deadline from a serialized LiveRunPause payload."""
    if not isinstance(pause, Mapping):
        return None
    paused_at = _parse_timestamp(pause.get("since"))
    retry_after_s = pause.get("retry_after_s")
    if (
        paused_at is None
        or not isinstance(retry_after_s, int)
        or isinstance(retry_after_s, bool)
    ):
        return None
    return compute_pause_expires_at(
        paused_at=paused_at,
        retry_after_s=retry_after_s,
    )


class ProviderPauseTracker:
    """Sequence-ordered accumulator over persisted pause/resume/terminal events."""

    def __init__(self) -> None:
        self._active_by_provider: dict[str, ActiveProviderPause] = {}

    def observe(
        self,
        *,
        event_type: str,
        emitted_at: datetime | None,
        payload: Any,
    ) -> bool:
        """Consume pause-related events; return True when the event was handled."""
        if event_type == LiveViewEventType.TERMINAL.value:
            self._active_by_provider.clear()
            return True

        if event_type == LiveViewEventType.PROVIDER_PAUSED.value:
            parsed = _parse_provider_paused_event(
                emitted_at=emitted_at,
                payload=payload,
            )
            if parsed is not None:
                provider_key = parsed.provider.lower()
                # Re-insert so dict ordering reflects most-recently-paused last.
                self._active_by_provider.pop(provider_key, None)
                self._active_by_provider[provider_key] = parsed
            return True

        if event_type == LiveViewEventType.PROVIDER_RESUMED.value:
            provider = (
                _parse_provider_name(payload.get("provider"))
                if isinstance(payload, Mapping)
                else None
            )
            if provider is None:
                logger.warning(
                    "live_run_pause_event_malformed",
                    extra={"event_type": event_type},
                )
            else:
                self._active_by_provider.pop(provider.lower(), None)
            return True

        return False

    def active_pauses(self) -> tuple[ActiveProviderPause, ...]:
        """Return currently unresumed pauses ordered from oldest to newest."""
        return tuple(self._active_by_provider.values())


def resolve_live_pause(
    *,
    run_status: LiveRunStatus,
    active_pauses: Sequence[ActiveProviderPause],
    server_now: datetime,
) -> LiveRunPause | None:
    """Return the newest non-stale active provider pause, or None on terminal/expired runs."""
    if run_status in TERMINAL_LIVE_RUN_STATUSES or not active_pauses:
        return None

    now = _normalize_datetime(server_now)
    for candidate in reversed(active_pauses):
        if now <= candidate.expires_at:
            return {
                "provider": candidate.provider,
                "status_code": candidate.status_code,
                "retry_after_s": candidate.retry_after_s,
                "since": _format_timestamp(candidate.paused_at),
            }
    return None


def _parse_provider_paused_event(
    *,
    emitted_at: datetime | None,
    payload: Any,
) -> ActiveProviderPause | None:
    if not isinstance(payload, Mapping):
        logger.warning(
            "live_run_pause_event_malformed",
            extra={"event_type": LiveViewEventType.PROVIDER_PAUSED.value},
        )
        return None

    provider = _parse_provider_name(payload.get("provider"))
    raw_status_code = payload.get("status_code")
    raw_retry_after = payload.get("retry_after_s")
    paused_at = _parse_timestamp(emitted_at)

    if (
        provider is None
        or paused_at is None
        or not isinstance(raw_status_code, int)
        or isinstance(raw_status_code, bool)
        or raw_status_code not in ALLOWED_PROVIDER_PAUSE_STATUS_CODES
        or not isinstance(raw_retry_after, int)
        or isinstance(raw_retry_after, bool)
    ):
        logger.warning(
            "live_run_pause_event_malformed",
            extra={"event_type": LiveViewEventType.PROVIDER_PAUSED.value},
        )
        return None

    retry_after_s = raw_retry_after
    if retry_after_s < 0 or retry_after_s > MAX_PAUSE_RETRY_AFTER_SECONDS:
        logger.warning(
            "live_run_pause_retry_after_clamped",
            extra={
                "provider": provider,
                "raw_retry_after_s": raw_retry_after,
            },
        )
        retry_after_s = max(0, min(retry_after_s, MAX_PAUSE_RETRY_AFTER_SECONDS))

    return ActiveProviderPause(
        provider=provider,
        status_code=raw_status_code,
        retry_after_s=retry_after_s,
        paused_at=paused_at,
        expires_at=compute_pause_expires_at(
            paused_at=paused_at,
            retry_after_s=retry_after_s,
        ),
    )


def _parse_provider_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:MAX_PAUSE_PROVIDER_LENGTH]


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _normalize_datetime(value)
    if isinstance(value, str) and value.strip():
        parsed = parse_datetime(value.strip())
        if parsed is not None:
            return _normalize_datetime(parsed)
    return None


def _format_timestamp(value: datetime) -> str:
    return _normalize_datetime(value).isoformat().replace("+00:00", "Z")


__all__ = [
    "ALLOWED_PROVIDER_PAUSE_STATUS_CODES",
    "ActiveProviderPause",
    "LiveRunPause",
    "MAX_PAUSE_PROVIDER_LENGTH",
    "MAX_PAUSE_RETRY_AFTER_SECONDS",
    "MIN_PAUSE_RETRY_AFTER_FLOOR_SECONDS",
    "PAUSE_AUTO_CLEAR_MULTIPLIER",
    "ProviderPauseTracker",
    "ProviderThrottleStatusCode",
    "compute_pause_expires_at",
    "pause_expires_at_from_payload",
    "resolve_live_pause",
]
