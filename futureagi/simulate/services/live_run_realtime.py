"""Best-effort Django Channels publisher for Simulation Live View WebSocket frames."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import lru_cache, partial
from typing import Any
from uuid import UUID, uuid4

import structlog
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.db import models, transaction
from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import (
    SENSITIVE_LISTEN_FIELD_KEYS,
    LiveViewEventType,
    LiveWsFrameType,
)

logger = structlog.get_logger(__name__)

ALLOWED_LIVE_VIEW_EVENT_TYPES: frozenset[str] = frozenset(LiveViewEventType.values)
CALL_MONITOR_ALLOWED_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"scenario_key", "provider", "expires_at"}
)
_SENSITIVE_FIELD_KEYS: frozenset[str] = SENSITIVE_LISTEN_FIELD_KEYS


class LiveRunChannelMessageType(models.TextChoices):
    EVENT = "live_run.event", "Live run event"
    EVENT_BATCH = "live_run.event_batch", "Live run event batch"
    RESYNC = "live_run.resync", "Live run resync"


def live_run_group_name(test_execution_id: UUID | str) -> str:
    """Return the Channels group name for a live simulation run."""
    return f"run-live-{test_execution_id}"


_JSON_SCALAR_TYPES = (str, int, float, bool)


@lru_cache(maxsize=512)
def _is_sensitive_field_name_str(key: str) -> bool:
    return key.lower().replace("_", "").replace("-", "") in _SENSITIVE_FIELD_KEYS


def _is_sensitive_field_name(key: object) -> bool:
    if type(key) is str:
        return _is_sensitive_field_name_str(key)
    if not isinstance(key, str):
        return False
    return _is_sensitive_field_name_str(str(key))


def _sanitize_value(value: Any) -> tuple[Any, bool]:
    value_type = type(value)
    if value is None or value_type in _JSON_SCALAR_TYPES:
        return value, False
    if value_type is dict or isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        stripped_sensitive = False
        for key, item in value.items():
            if _is_sensitive_field_name(key):
                stripped_sensitive = True
                continue
            normalized_item, item_stripped = _sanitize_value(item)
            if item_stripped:
                stripped_sensitive = True
            sanitized[key if type(key) is str else str(key)] = normalized_item
        return sanitized, stripped_sensitive
    if value_type is list or isinstance(value, list):
        items: list[Any] = []
        stripped_sensitive = False
        for item in value:
            normalized_item, item_stripped = _sanitize_value(item)
            if item_stripped:
                stripped_sensitive = True
            items.append(normalized_item)
        return items, stripped_sensitive
    if isinstance(value, tuple):
        tuple_items: list[Any] = []
        stripped_sensitive = False
        for item in value:
            normalized_item, item_stripped = _sanitize_value(item)
            if item_stripped:
                stripped_sensitive = True
            tuple_items.append(normalized_item)
        return tuple_items, stripped_sensitive
    if isinstance(value, datetime):
        utc_value = (
            value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        )
        return utc_value.isoformat().replace("+00:00", "Z"), False
    if isinstance(value, UUID):
        return str(value), False
    return value, False


def sanitize_live_run_event_payload(
    event_payload: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Return a JSON/msgpack-safe copy of an event with capability URLs removed."""
    sanitized, stripped_sensitive = _sanitize_value(event_payload)
    assert isinstance(sanitized, dict)
    if sanitized.get("type") == LiveViewEventType.CALL_MONITOR.value:
        inner_payload = sanitized.get("payload")
        if isinstance(inner_payload, dict):
            extra_keys = set(inner_payload.keys()) - (
                CALL_MONITOR_ALLOWED_PAYLOAD_KEYS | {"redacted"}
            )
            if extra_keys:
                stripped_sensitive = True
            # Strictly allow-list redacted call_monitor fields so capability URLs
            # cannot leak even under an unexpected key name.
            redacted_payload: dict[str, Any] = {
                key: inner_payload[key]
                for key in CALL_MONITOR_ALLOWED_PAYLOAD_KEYS
                if key in inner_payload
            }
            redacted_payload["redacted"] = True
            sanitized["payload"] = redacted_payload
    return sanitized, stripped_sensitive


_MAX_SCENARIO_KEY_LENGTH = 255


def _format_event_timestamp(value: datetime | str) -> Any:
    candidate: Any = value
    if isinstance(candidate, str):
        parsed = parse_datetime(candidate)
        if parsed is not None:
            candidate = parsed
    if isinstance(candidate, datetime):
        utc_value = (
            candidate.replace(tzinfo=UTC)
            if candidate.tzinfo is None
            else candidate.astimezone(UTC)
        )
        return utc_value.isoformat().replace("+00:00", "Z")
    return candidate


def build_live_run_event_item(
    *,
    seq: int,
    event_type: str,
    emitted_at: datetime | str,
    payload: Any,
) -> dict[str, Any]:
    """Build the canonical live-view event item matching REST /live/events/ items."""
    payload_dict: dict[str, Any] = dict(payload) if isinstance(payload, Mapping) else {}
    raw_scenario_key = payload_dict.get("scenario_key")
    scenario_key = (
        raw_scenario_key[:_MAX_SCENARIO_KEY_LENGTH]
        if isinstance(raw_scenario_key, str) and raw_scenario_key
        else None
    )
    return {
        "seq": seq,
        "type": event_type,
        "at": _format_event_timestamp(emitted_at),
        "scenario_key": scenario_key,
        "payload": payload_dict,
    }


def build_live_run_event_frame(seq: int, event_payload: Any) -> dict[str, Any] | None:
    """Validate and sanitize a server-to-client WebSocket event frame."""
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        logger.warning("live_run_ws_invalid_seq", seq_type=type(seq).__name__)
        return None
    if not isinstance(event_payload, Mapping):
        logger.warning(
            "live_run_ws_invalid_event_payload",
            payload_type=type(event_payload).__name__,
        )
        return None

    event_type = event_payload.get("type")
    if (
        not isinstance(event_type, str)
        or event_type not in ALLOWED_LIVE_VIEW_EVENT_TYPES
    ):
        if event_type == "log":
            logger.debug("live_run_ws_skipping_log_event", seq=seq)
        else:
            logger.warning(
                "live_run_ws_unsupported_event_type",
                event_type=event_type,
                seq=seq,
            )
        return None

    sanitized_event, stripped_sensitive = sanitize_live_run_event_payload(event_payload)
    sanitized_event["seq"] = seq
    if stripped_sensitive:
        logger.warning(
            "live_run_ws_sensitive_field_stripped",
            event_type=event_type,
            seq=seq,
        )

    return {
        "type": LiveWsFrameType.EVENT.value,
        "seq": seq,
        "event": sanitized_event,
    }


def build_live_run_resync_frame() -> dict[str, str]:
    """Return a server-to-client WebSocket resync frame."""
    return {"type": LiveWsFrameType.RESYNC.value}


def _normalize_execution_id(test_execution_id: UUID | str | None) -> str | None:
    if test_execution_id is None:
        return None
    normalized = str(test_execution_id).strip()
    return normalized or None


def _group_send_best_effort(group_name: str, message: dict[str, Any]) -> None:
    # Push is an accelerator; channel layer/Redis outages must never break ingestion.
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            logger.warning(
                "live_run_ws_channel_layer_missing",
                group_name=group_name,
                message_type=message.get("type"),
            )
            return
        async_to_sync(channel_layer.group_send)(group_name, message)
    except Exception as exc:  # noqa: BLE001 - best-effort push must fail open with log
        logger.warning(
            "live_run_ws_publish_failed",
            group_name=group_name,
            message_type=message.get("type"),
            error_type=type(exc).__name__,
            exc_info=True,
        )


def _ws_batch_publish_enabled() -> bool:
    return bool(getattr(settings, "LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED", False))


def _group_send_many_best_effort(
    group_name: str,
    messages: list[dict[str, Any]],
) -> None:
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            logger.warning(
                "live_run_ws_channel_layer_missing",
                group_name=group_name,
                message_type=LiveRunChannelMessageType.EVENT.value,
            )
            return

        async def _send_all() -> None:
            for message in messages:
                await channel_layer.group_send(group_name, message)

        async_to_sync(_send_all)()
    except Exception as exc:  # noqa: BLE001 - best-effort push must fail open with log
        logger.warning(
            "live_run_ws_publish_failed",
            group_name=group_name,
            message_type=LiveRunChannelMessageType.EVENT.value,
            error_type=type(exc).__name__,
            exc_info=True,
        )


def _schedule_group_send(group_name: str, message: dict[str, Any]) -> bool:
    try:
        transaction.on_commit(
            partial(_group_send_best_effort, group_name, message),
            robust=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort push must fail open with log
        logger.warning(
            "live_run_ws_schedule_failed",
            group_name=group_name,
            message_type=message.get("type"),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return False


def _schedule_group_send_many(
    group_name: str,
    messages: list[dict[str, Any]],
) -> bool:
    try:
        transaction.on_commit(
            partial(_group_send_many_best_effort, group_name, messages),
            robust=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort push must fail open with log
        logger.warning(
            "live_run_ws_schedule_failed",
            group_name=group_name,
            message_type=LiveRunChannelMessageType.EVENT.value,
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return False


def publish_live_run_event(
    test_execution_id: UUID | str | None,
    seq: int,
    event_payload: Mapping[str, Any],
) -> bool:
    """Publish a sanitized live-view event frame after the current DB transaction commits."""
    execution_id = _normalize_execution_id(test_execution_id)
    if execution_id is None:
        return False

    frame = build_live_run_event_frame(seq, event_payload)
    if frame is None:
        return False

    message = {
        "type": LiveRunChannelMessageType.EVENT.value,
        "frame": frame,
        "broadcast_id": uuid4().hex,
    }
    return _schedule_group_send(live_run_group_name(execution_id), message)


def publish_live_run_events(
    test_execution_id: UUID | str | None,
    events: Sequence[tuple[int, Mapping[str, Any]]],
) -> bool:
    """Publish one or more sanitized live-view event frames after the current DB commit."""
    execution_id = _normalize_execution_id(test_execution_id)
    if execution_id is None or not events:
        return False

    frames: list[dict[str, Any]] = []
    for seq, event_payload in events:
        frame = build_live_run_event_frame(seq, event_payload)
        if frame is not None:
            frames.append(frame)
    if not frames:
        return False

    group_name = live_run_group_name(execution_id)
    if len(frames) == 1:
        return _schedule_group_send(
            group_name,
            {
                "type": LiveRunChannelMessageType.EVENT.value,
                "frame": frames[0],
                "broadcast_id": uuid4().hex,
            },
        )
    if _ws_batch_publish_enabled():
        return _schedule_group_send(
            group_name,
            {
                "type": LiveRunChannelMessageType.EVENT_BATCH.value,
                "frames": frames,
                "broadcast_id": uuid4().hex,
            },
        )
    return _schedule_group_send_many(
        group_name,
        [
            {
                "type": LiveRunChannelMessageType.EVENT.value,
                "frame": frame,
                "broadcast_id": uuid4().hex,
            }
            for frame in frames
        ],
    )


def publish_live_run_resync(test_execution_id: UUID | str | None) -> bool:
    """Publish a resync frame after the current DB transaction commits."""
    execution_id = _normalize_execution_id(test_execution_id)
    if execution_id is None:
        return False

    message = {
        "type": LiveRunChannelMessageType.RESYNC.value,
        "frame": build_live_run_resync_frame(),
    }
    return _schedule_group_send(live_run_group_name(execution_id), message)


__all__ = [
    "ALLOWED_LIVE_VIEW_EVENT_TYPES",
    "CALL_MONITOR_ALLOWED_PAYLOAD_KEYS",
    "LiveRunChannelMessageType",
    "build_live_run_event_frame",
    "build_live_run_event_item",
    "build_live_run_resync_frame",
    "live_run_group_name",
    "publish_live_run_event",
    "publish_live_run_events",
    "publish_live_run_resync",
    "sanitize_live_run_event_payload",
]
