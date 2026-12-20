"""Twilio call-log normalization for pull-based observability.

Twilio Call records carry call metadata but NO transcript, so ``input`` and
``TOTAL_TURNS`` stay empty for Twilio-fronted agents.
"""

import base64
import json
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import structlog

from simulate.temporal.utils.async_storage import convert_audio_url_to_s3_sync
from tfc.utils.ssrf_guard import safe_fetch
from tracer.utils.otel import CallAttributes, ConversationAttributes, SpanAttributes
from tracer.utils.vapi_recording import VapiRecordingService

logger = structlog.get_logger(__name__)

_TWILIO_COMBINED_RECORDING_KEY = (
    f"{ConversationAttributes.CONVERSATION_RECORDING}."
    f"{ConversationAttributes.MONO_COMBINED}"
)


_TWILIO_API_HOST = "api.twilio.com"
_TWILIO_RECORDINGS_LIST_TIMEOUT = 30.0
_TWILIO_RECORDINGS_LIST_MAX_BYTES = 2 * 1024 * 1024
_TWILIO_SKIPPED_RECORDING_STATUSES = frozenset(
    {"in-progress", "processing", "absent", "deleted", "failed"}
)


def normalize_twilio_data(
    log: dict,
    *,
    project_id: str | None = None,
    api_key: str | None = None,
) -> dict:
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
        log, eval_attributes, project_id=project_id, api_key=api_key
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


def _twilio_basic_auth(api_key: str | None) -> tuple[str, dict[str, str]] | None:
    """Parse ``<AccountSid>:<AuthToken>`` into account SID and Basic auth header."""
    if not isinstance(api_key, str) or ":" not in api_key.strip():
        return None
    account_sid, auth_token = api_key.strip().split(":", 1)
    if not account_sid or not auth_token:
        return None
    raw_pair = f"{account_sid}:{auth_token}".encode()
    encoded = base64.b64encode(raw_pair).decode("ascii")
    return account_sid, {"Authorization": f"Basic {encoded}"}


def _twilio_recordings_list_url(log: dict, account_sid: str) -> str | None:
    """Build the Twilio recordings subresource URL strictly on ``api.twilio.com``."""
    subresources = log.get("subresource_uris")
    if isinstance(subresources, dict):
        raw_rel = subresources.get("recordings")
        if isinstance(raw_rel, str):
            rel = raw_rel.strip()
            if (
                rel.startswith("/")
                and not rel.startswith("//")
                and ".." not in rel
                and "\r" not in rel
                and "\n" not in rel
            ):
                return f"https://{_TWILIO_API_HOST}{rel}"

    call_sid = log.get("sid")
    if isinstance(call_sid, str) and call_sid.strip():
        return (
            f"https://{_TWILIO_API_HOST}/2010-04-01/Accounts/"
            f"{quote(account_sid, safe='')}/Recordings.json"
            f"?CallSid={quote(call_sid.strip(), safe='')}"
        )
    return None


def _recording_mp3_url(recording: dict, account_sid: str) -> str | None:
    """Convert a Twilio Recording resource entry into its ``.mp3`` media URL."""
    raw_uri = recording.get("uri")
    if isinstance(raw_uri, str):
        uri = raw_uri.strip()
        if uri.startswith("/") and not uri.startswith("//") and ".." not in uri:
            if uri.endswith(".json"):
                uri = f"{uri[:-5]}.mp3"
            elif not uri.endswith((".mp3", ".wav")):
                uri = f"{uri}.mp3"
            return f"https://{_TWILIO_API_HOST}{uri}"

    rec_sid = recording.get("sid")
    if isinstance(rec_sid, str) and rec_sid.strip():
        raw_acct = recording.get("account_sid")
        acct = (
            raw_acct.strip()
            if isinstance(raw_acct, str) and raw_acct.strip()
            else account_sid
        )
        return (
            f"https://{_TWILIO_API_HOST}/2010-04-01/Accounts/"
            f"{quote(acct, safe='')}/Recordings/"
            f"{quote(rec_sid.strip(), safe='')}.mp3"
        )

    raw_media = recording.get("media_url")
    if isinstance(raw_media, str) and raw_media.strip():
        media = raw_media.strip()
        return media if media.endswith((".mp3", ".wav")) else f"{media}.mp3"
    return None


def _resolve_twilio_recording_url(log: dict, *, api_key: str | None) -> str | None:
    """Fetch the Twilio call's recordings list and return the completed ``.mp3`` URL."""
    auth_parts = _twilio_basic_auth(api_key)
    if auth_parts is None:
        return None
    account_sid, headers = auth_parts
    list_url = _twilio_recordings_list_url(log, account_sid)
    if not list_url:
        return None

    try:
        response = safe_fetch(
            list_url,
            method="GET",
            headers=headers,
            allowed_hosts=(_TWILIO_API_HOST,),
            allowed_schemes=("https",),
            allowed_ports=(443,),
            follow_redirects=False,
            timeout=_TWILIO_RECORDINGS_LIST_TIMEOUT,
            max_bytes=_TWILIO_RECORDINGS_LIST_MAX_BYTES,
        )
        response.raise_for_status()
        payload = json.loads(response.content)
    except Exception as exc:  # noqa: BLE001 - best-effort lookup; never log credentials
        logger.warning(
            "twilio_recording_list_fetch_failed",
            error_type=type(exc).__name__,
        )
        return None

    recordings = payload.get("recordings") if isinstance(payload, dict) else None
    if not isinstance(recordings, list):
        return None

    fallback: dict | None = None
    for item in recordings:
        if not isinstance(item, dict):
            continue
        status = (item.get("status") or "").lower()
        if status == "completed":
            url = _recording_mp3_url(item, account_sid)
            if url:
                return url
        elif not status and fallback is None:
            fallback = item
        elif status not in _TWILIO_SKIPPED_RECORDING_STATUSES and fallback is None:
            fallback = item

    return _recording_mp3_url(fallback, account_sid) if fallback else None


def _rehost_recording_url_sync(
    log: dict,
    eval_attributes: dict,
    *,
    project_id: str | None,
    api_key: str | None = None,
) -> dict[str, int]:
    """Best-effort inline rehost of Twilio combined recording to storage."""
    if not project_id:
        return {}

    call_id = log.get("sid") if isinstance(log, dict) else None
    if not call_id:
        return {}

    source_url = eval_attributes.get(_TWILIO_COMBINED_RECORDING_KEY)
    if not source_url and api_key:
        source_url = _resolve_twilio_recording_url(log, api_key=api_key)
        if source_url:
            eval_attributes[_TWILIO_COMBINED_RECORDING_KEY] = source_url

    if not source_url or VapiRecordingService.is_fagi_s3_url(source_url):
        return {}

    try:
        durable_url, artifact_bytes = convert_audio_url_to_s3_sync(
            call_id=call_id,
            audio_url=source_url,
            url_type="mono_combined",
            provider="twilio",
            api_key=api_key,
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
