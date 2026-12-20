"""Twilio call-log normalization for pull-based observability.

Twilio Call records carry call metadata but NO transcript, so ``input`` and
``TOTAL_TURNS`` stay empty for Twilio-fronted agents.
"""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import structlog

from simulate.temporal.utils.async_storage import convert_audio_url_to_s3_sync
from tracer.utils.otel import CallAttributes, ConversationAttributes, SpanAttributes
from tracer.utils.vapi_recording import VapiRecordingService

logger = structlog.get_logger(__name__)

_TWILIO_COMBINED_RECORDING_KEY = (
    f"{ConversationAttributes.CONVERSATION_RECORDING}."
    f"{ConversationAttributes.MONO_COMBINED}"
)


def normalize_twilio_data(log: dict, *, project_id: str | None = None) -> dict:
    """Normalizes a single Twilio Call resource into the standard log shape."""
    status_map = {
        "completed": "ok",
        "busy": "error",
        "failed": "error",
        "no-answer": "error",
        "canceled": "error",
    }
    status = status_map.get((log.get("status") or "").lower(), "unset")

    start_time = _parse_rfc2822(log.get("start_time"))
    end_time = _parse_rfc2822(log.get("end_time"))

    price = log.get("price")
    # Twilio reports price as a negative charge (e.g. "-0.0085"); store magnitude.
    cost = abs(float(price)) if price not in (None, "") else None

    eval_attributes = {
        SpanAttributes.SPAN_KIND: "conversation",
        "raw_log": log,
        CallAttributes.TOTAL_TURNS: 0,  # no transcript on the Call resource
        CallAttributes.DURATION: _duration_seconds(log),
        CallAttributes.PARTICIPANT_PHONE_NUMBER: log.get("to"),
        CallAttributes.STATUS: log.get("status"),
        CallAttributes.USER_WPM: None,
        CallAttributes.BOT_WPM: None,
        CallAttributes.TALK_RATIO: None,
    }
    _extract_recording(log, eval_attributes)
    rehost_uploads = _rehost_recording_url_sync(
        log, eval_attributes, project_id=project_id
    )

    return {
        "id": log.get("sid"),
        "start_time": start_time,
        "end_time": end_time,
        "cost": cost,
        "status": status,
        "input": {},  # no transcript available from Twilio
        "metadata": {
            "to": log.get("to"),
            "from": log.get("from"),
            "direction": log.get("direction"),
            "answered_by": log.get("answered_by"),
        },
        "span_attributes": eval_attributes,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "rehost_bytes_uploaded": sum(rehost_uploads.values()),
        "rehost_uploads": rehost_uploads,
    }


def _extract_recording(log: dict, eval_attributes: dict):
    """Extract combined recording URL, preferring any pre-rehosted durable URL."""
    recording = log.get("recording")
    combined = recording.get("combined") if isinstance(recording, dict) else None
    candidates = (combined, log.get("recording_url"), log.get("media_url"))
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            eval_attributes[_TWILIO_COMBINED_RECORDING_KEY] = raw.strip()
            return


def _rehost_recording_url_sync(
    log: dict, eval_attributes: dict, *, project_id: str | None
) -> dict[str, int]:
    """Best-effort inline rehost of Twilio combined recording to storage."""
    if not project_id:
        return {}

    call_id = log.get("sid") if isinstance(log, dict) else None
    source_url = eval_attributes.get(_TWILIO_COMBINED_RECORDING_KEY)
    if not call_id or not source_url or VapiRecordingService.is_fagi_s3_url(source_url):
        return {}

    try:
        durable_url, artifact_bytes = convert_audio_url_to_s3_sync(
            call_id=call_id,
            audio_url=source_url,
            url_type="mono_combined",
            provider="twilio",
            artifact_type="mono_combined",
            project_id=project_id,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort rehost; retain source URL
        logger.warning(
            "twilio_recording_rehost_failed",
            project_id=project_id,
            artifact_type="mono_combined",
            error_type=type(exc).__name__,
        )
        return {}

    if durable_url and durable_url != source_url:
        eval_attributes[_TWILIO_COMBINED_RECORDING_KEY] = durable_url
        return {"mono_combined": artifact_bytes}
    return {}


def _duration_seconds(log: dict) -> int | None:
    duration = log.get("duration")
    if duration in (None, ""):
        return None
    try:
        return int(duration)
    except (TypeError, ValueError):
        return None


def _parse_rfc2822(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = parsedate_to_datetime(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None
