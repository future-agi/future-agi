"""Resumable Temporal backfill for historical Vapi recordings.

Source URL state is the ledger. No billing, manifests, auxiliary status or staging
tables.

ClickHouse observability updates add a new version of a ReplacingMergeTree row:
- A page activity picks the rows of a batch: their identity and version. The
  workflow records the page, so every attempt of the batch works on those rows.
- One INSERT ... SELECT rewrites them from the table itself, joined to patches sent
  with that statement. A row is rewritten only while its newest version is the one
  the page read, and gets that version + 1, so any later update or delete wins.
- attrs Map columns via mapUpdate(s.map, patch_map) with patch-only rows
- attributes_extra (String JSON after migration 013) via exact URL rewrite only
  when the old URL is present in the text
"""

from __future__ import annotations

import contextvars
import copy
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, NoReturn

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

PATHS = {
    "mono_combined": (
        ("artifact", "recording", "mono", "combinedUrl"),
        ("recording", "combined"),
    ),
    "mono_customer": (
        ("artifact", "recording", "mono", "customerUrl"),
        ("recording", "customer"),
    ),
    "mono_assistant": (
        ("artifact", "recording", "mono", "assistantUrl"),
        ("recording", "assistant"),
    ),
    "stereo": (("artifact", "recording", "stereoUrl"), ("recording", "stereo")),
}
CH_KEYS = {
    "mono_combined": ("conversation.recording.mono.combined", "recording_url"),
    "mono_customer": ("conversation.recording.mono.customer",),
    "mono_assistant": ("conversation.recording.mono.assistant",),
    "stereo": ("conversation.recording.stereo", "stereo_recording_url"),
}
TOP_FIELD = {"mono_combined": "recording_url", "stereo": "stereo_recording_url"}
# ``.r2.dev`` matches any public R2 bucket. That is acceptable: these markers only
# select rows to rehost, and a direct URL is fetched through ``safe_fetch``.
VAPI_HOST_MARKERS = ("storage.vapi.ai", "api.vapi.ai", ".r2.dev")
_SAFE_CALL_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_API_RATE_LOCK = threading.Lock()
_API_NEXT_REQUEST_AT = 0.0
# How often a blocked ClickHouse statement heartbeats, well inside the batch's
# 2 minute heartbeat timeout.
HEARTBEAT_SECONDS = 20.0
# Rows per ClickHouse batch. A batch then spans at most 100 daily partitions, the
# most ClickHouse accepts in one insert by default.
MAX_PAGE_ROWS = 100
# The ``spans`` sort key: FINAL keeps the newest row of each.
SPANS_SORT_KEY = (
    "project_id, observation_type, service_name, "
    "toStartOfHour(start_time), trace_id, id"
)
# One live row: the sort key with the exact start_time (see
# ``collector_tombstones``, where one span id can have several). start_time travels
# as the UTC text ClickHouse prints, because the driver cuts a bound datetime to
# whole seconds.
SPAN_IDENTITY_SQL = "observation_type,service_name,toString(start_time),trace_id,id"
# The patches of a batch, sent as external data with the statement that uses them.
PATCH_TABLE = "_vapi_backfill_patches"
# Typed JSON columns of ``spans``. ClickHouse 25.3 cannot hash the JSON type, so the
# proof gate hashes their text, which lists the paths in sorted order.
JSON_COLUMNS = frozenset({"resource_attrs", "metadata"})
# How long one page activity may walk empty days before the next one goes on, well
# inside its 20 minute timeout.
PAGE_SCAN_SECONDS = 600.0


@dataclass
class VapiBackfillInput:
    source: str = "simulation"
    dry_run: bool = False
    limit: int | None = None
    project_id: str | None = None
    shards: int = 1
    shard: int = 0
    batch_size: int = 100
    # ClickHouse keyset cursor: the identity of the last row of the page before
    cursor_time: str | None = None
    cursor_id: str | None = None
    cursor_trace_id: str | None = None
    cursor_type: str | None = None
    cursor_service: str | None = None
    # map = cheap attrs Map scan; extra = day-chunked attributes_extra-only scan
    ch_scan_phase: str = "map"
    cursor_day: str | None = None
    # Independent simulation cursors (CE and Snapshot ID spaces differ)
    ce_cursor_time: str | None = None
    ce_cursor_id: str | None = None
    snap_cursor_time: str | None = None
    snap_cursor_id: str | None = None
    run_id: str = field(
        default_factory=lambda: f"vapi_recording_backfill_{uuid.uuid4().hex[:12]}"
    )
    batch_seq: int = 0
    proof_gate: int | None = None
    min_records_per_second: float = 0.0
    processed: int = 0
    changed: int = 0
    skipped: int = 0
    fatal: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class VapiBackfillResult:
    processed: int = 0
    # simulation: artifacts rewritten; observability: span rows written
    changed: int = 0
    skipped: int = 0
    fatal: int = 0
    cursor_time: str | None = None
    cursor_id: str | None = None
    cursor_trace_id: str | None = None
    cursor_type: str | None = None
    cursor_service: str | None = None
    ch_scan_phase: str = "map"
    cursor_day: str | None = None
    ce_cursor_time: str | None = None
    ce_cursor_id: str | None = None
    snap_cursor_time: str | None = None
    snap_cursor_id: str | None = None
    done: bool = True
    errors: list[str] = field(default_factory=list)


# Where the next batch starts, carried from a result to the next input as a set.
CURSOR_FIELDS = (
    "cursor_time",
    "cursor_id",
    "cursor_trace_id",
    "cursor_type",
    "cursor_service",
    "ch_scan_phase",
    "cursor_day",
    "ce_cursor_time",
    "ce_cursor_id",
    "snap_cursor_time",
    "snap_cursor_id",
)


def _cursors(source: VapiBackfillInput | VapiBackfillResult) -> dict[str, Any]:
    return {name: getattr(source, name) for name in CURSOR_FIELDS}


@dataclass
class VapiSpanKey:
    """One ``spans`` row of a page: its identity and the version the page read."""

    observation_type: str
    service_name: str
    start_time: str
    trace_id: str
    span_id: str
    version: int

    @property
    def identity(self) -> tuple[str, ...]:
        """The values of ``SPAN_IDENTITY_SQL``, in its order."""
        return (
            self.observation_type,
            self.service_name,
            self.start_time,
            self.trace_id,
            self.span_id,
        )


@dataclass
class VapiSpanPage:
    """The rows of one batch, and a result with no counts: where the next starts."""

    keys: list[VapiSpanKey] = field(default_factory=list)
    result: VapiBackfillResult = field(default_factory=VapiBackfillResult)


@dataclass
class SpanPatch:
    """The change to one row. ``extra`` is the whole new text, or None to keep it."""

    key: VapiSpanKey
    patch_map: dict[str, str]
    extra: str | None = None


@contextmanager
def _heartbeats(*details: Any) -> Iterator[None]:
    """Heartbeat from a helper thread while this one waits for ClickHouse.

    The helper runs in a copy of this thread's context, where
    ``activity.heartbeat`` finds the activity it belongs to.
    """
    stop = threading.Event()
    context = contextvars.copy_context()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                context.run(activity.heartbeat, *details)
            except Exception as exc:  # noqa: BLE001 - logged; the next beat still runs
                _log_missed_heartbeat(type(exc).__name__)

    helper = threading.Thread(target=beat, name="vapi-backfill-heartbeat", daemon=True)
    helper.start()
    try:
        yield
    finally:
        stop.set()
        helper.join()


def _get(value: dict[str, Any], path: tuple[str, ...]) -> Any:
    current: Any = value
    for part in path:
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _replace(value: dict[str, Any], path: tuple[str, ...], old: str, new: str) -> bool:
    current: Any = value
    for part in path[:-1]:
        if not isinstance(current, dict):
            return False
        current = current.get(part)
    if isinstance(current, dict) and current.get(path[-1]) == old:
        current[path[-1]] = new
        return True
    return False


def _is_vapi_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    host = (urllib.parse.urlparse(value).hostname or "").lower()
    return host in {"storage.vapi.ai", "api.vapi.ai"} or host.endswith(".r2.dev")


def _artifacts(payload: dict[str, Any] | None) -> tuple[str | None, dict[str, str]]:
    vapi = (payload or {}).get("vapi")
    if not isinstance(vapi, dict):
        return None, {}
    found = {}
    for kind, paths in PATHS.items():
        for path in paths:
            url = _get(vapi, path)
            if _is_vapi_url(url):
                found[kind] = url
                break
    call_id = vapi.get("id") or vapi.get("callId")
    return (str(call_id) if call_id else None), found


def _extra_artifacts(raw: str) -> tuple[str | None, dict[str, str]]:
    """Extract artifact URLs from historical raw Vapi JSON in attributes_extra."""
    try:
        root = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return None, {}
    found: dict[str, str] = {}
    call_id: str | None = None
    key_to_kind = {
        "combinedUrl": "mono_combined",
        "customerUrl": "mono_customer",
        "assistantUrl": "mono_assistant",
        "stereoUrl": "stereo",
    }

    def walk(value: Any) -> None:
        nonlocal call_id
        if isinstance(value, dict):
            if not call_id and ("artifact" in value or "recording" in value):
                candidate = value.get("id") or value.get("callId")
                if candidate:
                    call_id = str(candidate)
            for key, child in value.items():
                kind = key_to_kind.get(key)
                if kind and _is_vapi_url(child):
                    found.setdefault(kind, child)
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(root)
    return call_id, found


def _is_snapshot(row: Any) -> bool:
    return type(row).__name__ == "CallExecutionSnapshot"


def _call(row: Any) -> Any:
    """Return the CallExecution-like object that owns identity fields."""
    if _is_snapshot(row):
        return row.call_execution
    return row


def _canonical_call_id(row: Any, nested_call_id: str | None) -> str | None:
    """Full Vapi call ID only. Never use truncated snapshot.service_provider_call_id."""
    if nested_call_id:
        return nested_call_id
    call = _call(row)
    if call is None:
        return None
    value = getattr(call, "service_provider_call_id", None)
    return str(value) if value else None


def _row_artifacts(row: Any) -> tuple[str | None, dict[str, str]]:
    nested_id, found = _artifacts(getattr(row, "provider_call_data", None))
    if _is_vapi_url(getattr(row, "recording_url", None)):
        found.setdefault("mono_combined", row.recording_url)
    if _is_vapi_url(getattr(row, "stereo_recording_url", None)):
        found.setdefault("stereo", row.stereo_recording_url)
    return _canonical_call_id(row, nested_id), found


def _project_id(row: Any) -> str:
    call = _call(row)
    if call is None:
        raise ValueError(f"Snapshot {row.pk} has no parent CallExecution")
    execution = call.test_execution
    agent = execution.agent_definition or getattr(
        execution.run_test, "agent_definition", None
    )
    provider = getattr(agent, "observability_provider", None) if agent else None
    value = getattr(provider, "project_id", None)
    if not value:
        raise ValueError(f"No project_id for {row.pk}")
    return str(value)


def _system_vapi_api_key() -> str | None:
    """FutureAGI system Vapi key (env) — same default as ``VapiService``."""
    return os.getenv("VAPI_API_KEY") or None


def _is_alk_call(call: Any) -> bool:
    """True when ``call`` was ingested by the external ALK runner."""
    meta = getattr(call, "call_metadata", None)
    return (
        isinstance(meta, dict)
        and str(meta.get("external_runner") or "").strip().lower() == "alk"
    )


def _row_allows_platform_vapi_key(row: Any, call_id: str | None) -> bool:
    """True only when ``call_id`` is a verified, non-ALK platform-placed Vapi call."""
    from tracer.utils.vapi_recording import VapiRecordingService

    call = _call(row)
    if call is None or not call_id or _is_alk_call(call):
        return False
    return VapiRecordingService._row_has_verified_vapi_call_id(call, call_id)


def _api_key(row: Any, project_id: str, call_id: str | None = None) -> str | None:
    """Match live simulation key selection, binding the platform key to verified calls.

    - outbound → org-scoped AgentDefinition key, else platform ``VAPI_API_KEY`` only
      when the row carries a verified, non-ALK platform-placed Vapi call id, else project
    - inbound / unknown → platform ``VAPI_API_KEY`` only when the row carries a verified,
      non-ALK platform-placed Vapi call id, else project
    """
    from tracer.utils.vapi_recording import VapiRecordingService

    call = _call(row)
    resolved_call_id = call_id
    if resolved_call_id is None:
        nested_id, _ = _artifacts(getattr(row, "provider_call_data", None))
        resolved_call_id = _canonical_call_id(row, nested_id)
    system_key = (
        _system_vapi_api_key()
        if _row_allows_platform_vapi_key(row, resolved_call_id)
        else None
    )

    if call is not None and (
        str((call.call_metadata or {}).get("call_direction") or "").lower()
        == "outbound"
    ):
        agent_id = call.test_execution.agent_definition_id or getattr(
            call.test_execution.run_test, "agent_definition_id", None
        )
        org_id = _project_organization_id(project_id) if agent_id else None
        agent_key = _org_agent_api_key(agent_id, org_id) if org_id else None
        if agent_key:
            return agent_key
        if system_key:
            return system_key
        return VapiRecordingService.get_api_key_for_project(project_id)
    # Inbound (and unknown): verified platform key first, then project.
    if system_key:
        return system_key
    return VapiRecordingService.get_api_key_for_project(project_id)


def _wait_for_api_slot(rate: int) -> None:
    """Process-wide limiter; dedicated worker must run one activity slot."""
    global _API_NEXT_REQUEST_AT  # noqa: PLW0603 - one process-wide pacing slot by design
    with _API_RATE_LOCK:
        now = time.monotonic()
        delay = max(0.0, _API_NEXT_REQUEST_AT - now)
        if delay:
            time.sleep(delay)
        _API_NEXT_REQUEST_AT = max(now, _API_NEXT_REQUEST_AT) + (1 / rate)


def _is_retryable(exc: Exception) -> bool:
    """Classify only transient provider/storage/network errors for activity retry."""
    from tracer.utils.vapi_recording import (
        VapiArtifactNotReadyError,
        VapiAuthError,
        VapiRateLimitError,
    )

    if isinstance(exc, VapiAuthError):
        return False
    if isinstance(exc, (VapiRateLimitError, VapiArtifactNotReadyError)):
        return True
    try:
        import requests

        if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
            return True
        if isinstance(exc, requests.HTTPError):
            status = getattr(exc.response, "status_code", 0) or 0
            return status == 429 or status >= 500
    except ImportError:
        pass
    if getattr(exc, "code", "") in {
        "SlowDown",
        "InternalError",
        "ServiceUnavailable",
        "RequestTimeout",
    }:
        return True
    status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
    if status in {401, 403, 404, 410}:
        return False
    if status == 429 or status >= 500:
        return True
    return type(exc).__name__ in {
        "ReadTimeout",
        "ConnectTimeout",
        "ConnectError",
        "NetworkError",
        "SocketTimeout",
        "ServiceUnavailable",
    }


def _ch_call_id(attrs: dict[str, str], extra_call_id: str | None = None) -> str | None:
    """Resolve Vapi call identity from current and historical span attribute names."""
    value = (
        attrs.get("vapi.call_id")
        or attrs.get("service_provider_call_id")
        or attrs.get("call.id")
        or attrs.get("gen_ai.voice.call_id")
        or extra_call_id
    )
    return str(value) if value else None


def _log_key_lookup_failure(event: str, **fields: str) -> None:
    """Log a failed credential lookup (no secrets); the caller fails closed."""
    import structlog

    structlog.get_logger(__name__).exception(f"vapi_backfill.{event}", **fields)


def _log_missed_heartbeat(error_type: str) -> None:
    import structlog

    structlog.get_logger(__name__).warning(
        "vapi_backfill.heartbeat_failed", error_type=error_type
    )


def _project_organization_id(project_id: str) -> str | None:
    """Organization that owns ``project_id`` (simulation projects included)."""
    from tracer.models.project import Project

    try:
        org_id = (
            Project.with_simulation.filter(id=project_id, deleted=False)
            .values_list("organization_id", flat=True)
            .first()
        )
    except Exception:  # noqa: BLE001 - logged; no org means no key (fail closed)
        _log_key_lookup_failure("project_org_lookup_failed", project_id=project_id)
        return None
    return str(org_id) if org_id else None


def _org_agent_api_key(agent_id: Any, org_id: str) -> str | None:
    """Vapi key of ``agent_id`` only when that agent belongs to ``org_id``.

    Span attributes are written by the customer, so an agent id read from a
    span must never resolve another organization's credentials.
    """
    from simulate.models.agent_definition import AgentDefinition
    from tracer.utils.vapi_recording import VapiRecordingService

    try:
        uuid.UUID(str(agent_id))
    except (ValueError, AttributeError, TypeError):
        return None
    try:
        agent_def = AgentDefinition.objects.filter(
            id=agent_id, organization_id=org_id
        ).first()
        if agent_def is None:
            return None
        return VapiRecordingService._api_key_from_agent_definition(agent_def)
    except Exception:  # noqa: BLE001 - logged; a failed lookup gives no key
        _log_key_lookup_failure("org_agent_key_lookup_failed", agent_id=str(agent_id))
        return None


def _call_verified_in_org(call_id: str | None, org_id: str) -> bool:
    """True when ``call_id`` is a platform-placed call of ``org_id``.

    Same rule as the live mirror path: a CallExecution in the org whose stored
    provider payload carries the same Vapi call id.
    """
    if not call_id:
        return False
    from simulate.models.test_execution import CallExecution
    from tracer.utils.vapi_recording import VapiRecordingService

    try:
        row = (
            CallExecution.objects.filter(
                service_provider_call_id=call_id,
                test_execution__run_test__organization_id=org_id,
                provider_call_data__vapi__id=call_id,
            )
            .only("id", "service_provider_call_id", "provider_call_data")
            .first()
        )
    except Exception:  # noqa: BLE001 - logged; unverified means no platform key
        _log_key_lookup_failure("verified_call_lookup_failed")
        return False
    return row is not None and VapiRecordingService._row_has_verified_vapi_call_id(
        row, call_id
    )


def _api_key_for_attributes(
    attrs: dict[str, str], project_id: str, call_id: str | None = None
) -> str | None:
    """Vapi key for an observability span, bound to the span project's org.

    - outbound with an agent id: that agent's key, only if the agent belongs
      to the project's organization;
    - else the project's own Vapi key;
    - the platform ``VAPI_API_KEY`` only when ``call_id`` is verified against
      a CallExecution of the same organization. Otherwise no key, so a span
      cannot make the backfill fetch a recording the tenant does not own.
    """
    from tracer.utils.vapi_recording import VapiRecordingService

    org_id = _project_organization_id(project_id)
    if not org_id:
        return None
    direction = (
        attrs.get("call.direction") or attrs.get("call_direction") or ""
    ).lower()
    agent_id = attrs.get("agent_definition_id") or attrs.get("agent.id")
    if direction == "outbound" and agent_id:
        agent_key = _org_agent_api_key(agent_id, org_id)
        if agent_key:
            return agent_key
    project_key = VapiRecordingService.get_api_key_for_project(project_id)
    if project_key:
        return project_key
    if _call_verified_in_org(call_id, org_id):
        return _system_vapi_api_key()
    return None


def _validate_storage_stat(stat: Any) -> None:
    content_type = str(getattr(stat, "content_type", "") or "")
    if int(getattr(stat, "size", 0) or 0) <= 0 or not content_type.startswith("audio/"):
        raise RuntimeError(f"S3 HEAD validation failed ({content_type!r})")


def _valid_direct_audio(response: Any) -> tuple[bytes, str] | None:
    """Accept a direct URL response only when the body is non-empty real audio.

    storage.vapi.ai and other hosts can return 200 HTML/JSON error pages.
    Reuse ``_detected_audio_extension`` (ffmpeg + supported format map) and
    return the detected extension so ``_stored`` does not run ffmpeg again.
    """
    from simulate.temporal.utils.async_storage import _detected_audio_extension

    content = getattr(response, "content", None) or b""
    if not content:
        return None
    headers = getattr(response, "headers", None) or {}
    content_type = str(headers.get("Content-Type") or headers.get("content-type") or "")
    content_type = content_type.split(";", 1)[0].strip().lower()
    # Explicit non-audio types lose before the expensive detector.
    if content_type.startswith(("text/", "application/json", "application/xml")):
        return None
    try:
        ext = _detected_audio_extension(content)
    except Exception:  # noqa: BLE001 - any detector failure means "not audio"
        return None
    return content, ext


def _raise_authenticated_download_failed(
    error: BaseException | None, *, reason: str
) -> NoReturn:
    if isinstance(error, Exception) and _is_retryable(error):
        raise error
    if error is not None:
        raise RuntimeError(f"{reason}: {error}") from error
    raise RuntimeError(reason)


def _download(
    url: str,
    call_id: str,
    kind: str,
    api_key_provider: Any | None = None,
) -> tuple[bytes, str | None]:
    """Authenticated Vapi API first (live rehost), public URL only as last resort.

    Public CDN hosts are expired; production path is API-key download via
    ``VapiRecordingService.download_artifact_sync``, same as
    ``convert_audio_url_to_s3_sync`` / live normalize rehost.

    Returns ``(audio_bytes, detected_extension_or_None)``.
    """
    from simulate.temporal.utils.async_storage import MAX_AUDIO_FILE_SIZE
    from tfc.utils.ssrf_guard import safe_fetch
    from tracer.models.observability_provider import ProviderChoices
    from tracer.utils.vapi_recording import VapiRecordingService

    artifact = VapiRecordingService.artifact_for_url_type(kind)
    api_key = api_key_provider() if callable(api_key_provider) else None

    # --- Preferred path: authenticated artifact API (live rehost parity) ---
    if (
        artifact
        and api_key
        and VapiRecordingService.is_authenticated_download(
            ProviderChoices.VAPI, api_key, call_id, artifact
        )
    ):
        rate = int(os.getenv("VAPI_API_RATE_LIMIT_PER_SECOND", "0") or "0")
        if rate > 0:
            _wait_for_api_slot(rate)
        data = VapiRecordingService.download_artifact_sync(call_id, artifact, api_key)
        if not data:
            raise RuntimeError("Empty Vapi artifact")
        return data, None

    # --- Last resort: direct URL (legacy / non-Vapi hosts if any remain) ---
    direct_error: BaseException | None = None
    if url:
        try:
            response = safe_fetch(
                url,
                method="GET",
                timeout=60,
                max_bytes=MAX_AUDIO_FILE_SIZE,
            )
            response.raise_for_status()
            validated = _valid_direct_audio(response)
            if validated is not None:
                return validated
            headers = getattr(response, "headers", None) or {}
            content_type = str(
                headers.get("Content-Type") or headers.get("content-type") or ""
            )
            direct_error = RuntimeError(
                f"Direct URL response is not valid audio (content_type={content_type!r}, "
                f"bytes={len(getattr(response, 'content', b'') or b'')})"
            )
        except Exception as exc:  # noqa: BLE001 - kept and re-raised by the caller below
            direct_error = exc

    if not api_key:
        _raise_authenticated_download_failed(
            direct_error,
            reason="Vapi API key unavailable and direct URL download failed",
        )
    if not artifact:
        raise ValueError(f"Unknown artifact type {kind}")
    if not call_id:
        raise ValueError("call_id is required for authenticated Vapi download")
    _raise_authenticated_download_failed(
        direct_error,
        reason="Authenticated Vapi download prerequisites missing after direct URL failure",
    )


def _object_key_from_existing_url(base: str, url: str) -> str | None:
    """Map a durable storage URL back to its object key without re-stat."""
    from simulate.temporal.utils.async_storage import (
        _REHOST_AUDIO_EXTENSIONS,
        _rehost_object_key,
    )

    path = urllib.parse.urlparse(url).path.lstrip("/")
    for ext in _REHOST_AUDIO_EXTENSIONS:
        candidate = _rehost_object_key(base, ext)
        if path == candidate or path.endswith("/" + candidate):
            return candidate
    return None


def _stored(
    project_id: str,
    call_id: str,
    kind: str,
    original: str,
    audio: bytes | None,
    audio_ext: str | None = None,
) -> str:
    from simulate.temporal.utils.async_storage import (
        _detected_audio_extension,
        _existing_rehosted_audio,
        _rehost_object_key,
        _rehost_object_key_base,
    )
    from tfc.settings.settings import UPLOAD_BUCKET_NAME
    from tfc.utils.storage import upload_audio_to_s3
    from tfc.utils.storage_client import get_storage_client
    from tracer.utils.vapi_recording import VapiRecordingService

    base = _rehost_object_key_base(call_id, kind, project_id, "vapi")
    existing = _existing_rehosted_audio(base)
    if existing:
        url = existing[0]
        object_key = _object_key_from_existing_url(base, url)
        if not object_key:
            raise RuntimeError("Existing S3 URL has no matching object key")
    else:
        if not audio:
            raise RuntimeError("Missing audio bytes")
        # Prefer extension carried from direct-URL validation (one ffmpeg).
        ext = audio_ext or _detected_audio_extension(audio)
        object_key = _rehost_object_key(base, ext)
        url = upload_audio_to_s3({"bytes": audio}, object_key=object_key)
    if url == original or not VapiRecordingService.is_fagi_s3_url(url):
        raise RuntimeError("Upload returned an invalid storage URL")
    stat = get_storage_client().stat_object(UPLOAD_BUCKET_NAME, object_key)
    _validate_storage_stat(stat)
    return url


def _update_pg(row: Any, kind: str, old: str, new: str) -> bool:
    """Rewrite recording URLs on a fresh locked row.

    Re-reads under ``select_for_update`` so concurrent writers that deep-merge
    ``provider_call_data`` (e.g. agent egress_id) are not clobbered by a stale
    in-memory snapshot held across downloads.
    """
    from django.db import transaction

    model = type(row)
    with transaction.atomic():
        locked = model.objects.select_for_update().get(pk=row.pk)
        fields: list[str] = []
        field_name = TOP_FIELD.get(kind)
        if field_name and getattr(locked, field_name, None) == old:
            setattr(locked, field_name, new)
            fields.append(field_name)
        original = locked.provider_call_data or {}
        vapi = original.get("vapi")
        if isinstance(vapi, dict):
            vapi_copy = copy.deepcopy(vapi)
            nested_changed = False
            for path in PATHS[kind]:
                nested_changed = _replace(vapi_copy, path, old, new) or nested_changed
            if nested_changed:
                payload = dict(original)
                payload["vapi"] = vapi_copy
                locked.provider_call_data = payload
                fields.append("provider_call_data")
        if not fields:
            return False
        locked.save(update_fields=list(dict.fromkeys(fields)))
        # Keep the caller's in-memory row aligned for subsequent kinds.
        if field_name and field_name in fields:
            setattr(row, field_name, getattr(locked, field_name))
        if "provider_call_data" in fields:
            row.provider_call_data = locked.provider_call_data
        return True


def _pg_pending_q():
    from django.db.models import Q

    pending = Q()
    for marker in VAPI_HOST_MARKERS:
        pending |= Q(recording_url__icontains=marker)
        pending |= Q(stereo_recording_url__icontains=marker)
        pending |= Q(provider_call_data__icontains=marker)
    return pending


def _pg_project_q(model_name: str, project_id: str):
    from django.db.models import Q

    prefix = "" if model_name == "CallExecution" else "call_execution__"
    return Q(
        **{
            f"{prefix}test_execution__agent_definition__observability_provider__project_id": project_id
        }
    ) | Q(
        **{
            f"{prefix}test_execution__run_test__agent_definition__observability_provider__project_id": project_id
        }
    )


def _pg_select_related(model_name: str) -> tuple[str, ...]:
    if model_name == "CallExecution":
        return (
            "test_execution__agent_definition__observability_provider",
            "test_execution__run_test__agent_definition__observability_provider",
        )
    return (
        "call_execution__test_execution__agent_definition__observability_provider",
        "call_execution__test_execution__run_test__agent_definition__observability_provider",
        "call_execution",
    )


def _query_pg_table(
    model: Any,
    *,
    cursor_time: str | None,
    cursor_id: str | None,
    project_id: str | None,
    shards: int,
    shard: int,
    limit: int,
) -> list[Any]:
    from django.db.models import Q

    if limit <= 0:
        return []
    cursor = Q()
    if cursor_time and cursor_id:
        cursor = Q(created_at__lt=cursor_time) | Q(
            created_at=cursor_time, id__lt=cursor_id
        )
    qs = model.objects.filter(_pg_pending_q()).filter(cursor)
    if project_id:
        qs = qs.filter(_pg_project_q(model.__name__, project_id))
    if shards > 1:
        qs = qs.extra(
            where=["MOD(ABS(hashtext(id::text)), %s) = %s"],
            params=[shards, shard],
        )
    return list(
        qs.select_related(*_pg_select_related(model.__name__)).order_by(
            "-created_at", "-id"
        )[:limit]
    )


def _pg_rows(inp: VapiBackfillInput) -> tuple[list[Any], dict[str, Any]]:
    """Return interleaved newest-first rows with independent per-table cursors."""
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    remaining = (
        inp.batch_size
        if inp.limit is None
        else min(inp.batch_size, inp.limit - inp.processed)
    )
    if remaining <= 0:
        return [], {
            "ce_cursor_time": inp.ce_cursor_time,
            "ce_cursor_id": inp.ce_cursor_id,
            "snap_cursor_time": inp.snap_cursor_time,
            "snap_cursor_id": inp.snap_cursor_id,
        }

    ce_rows = _query_pg_table(
        CallExecution,
        cursor_time=inp.ce_cursor_time,
        cursor_id=inp.ce_cursor_id,
        project_id=inp.project_id,
        shards=inp.shards,
        shard=inp.shard,
        limit=remaining,
    )
    snap_rows = _query_pg_table(
        CallExecutionSnapshot,
        cursor_time=inp.snap_cursor_time,
        cursor_id=inp.snap_cursor_id,
        project_id=inp.project_id,
        shards=inp.shards,
        shard=inp.shard,
        limit=remaining,
    )

    # Merge two already-sorted streams for true union top-N.
    merged: list[Any] = []
    i = j = 0
    while len(merged) < remaining and (i < len(ce_rows) or j < len(snap_rows)):
        take_ce = j >= len(snap_rows) or (
            i < len(ce_rows)
            and (ce_rows[i].created_at, ce_rows[i].id)
            >= (snap_rows[j].created_at, snap_rows[j].id)
        )
        if take_ce:
            merged.append(ce_rows[i])
            i += 1
        else:
            merged.append(snap_rows[j])
            j += 1

    ce_cursor_time, ce_cursor_id = inp.ce_cursor_time, inp.ce_cursor_id
    snap_cursor_time, snap_cursor_id = inp.snap_cursor_time, inp.snap_cursor_id
    for row in merged:
        if _is_snapshot(row):
            snap_cursor_time, snap_cursor_id = row.created_at.isoformat(), str(row.id)
        else:
            ce_cursor_time, ce_cursor_id = row.created_at.isoformat(), str(row.id)

    return merged, {
        "ce_cursor_time": ce_cursor_time,
        "ce_cursor_id": ce_cursor_id,
        "snap_cursor_time": snap_cursor_time,
        "snap_cursor_id": snap_cursor_id,
    }


@activity.defn(name="vapi-simulation-backfill-batch")
def vapi_simulation_backfill_batch(inp: VapiBackfillInput) -> VapiBackfillResult:
    from django.db import close_old_connections

    from simulate.temporal.utils.async_storage import (
        _existing_rehosted_audio,
        _rehost_object_key_base,
    )

    close_old_connections()
    try:
        rows, cursors = _pg_rows(inp)
        out = VapiBackfillResult(done=not rows, **cursors)
        if not rows:
            return out
        for row in rows:
            call_id, artifacts = _row_artifacts(row)
            if not artifacts:
                out.skipped += 1
                out.processed += 1
                continue
            if not call_id:
                out.fatal += len(artifacts)
                out.errors.append(
                    f"{type(row).__name__}:{row.pk}: missing full Vapi call ID"
                )
                out.processed += 1
                continue
            if not _SAFE_CALL_ID_RE.fullmatch(str(call_id)):
                out.fatal += len(artifacts)
                out.errors.append(
                    f"{type(row).__name__}:{row.pk}: invalid Vapi call ID"
                )
                out.processed += 1
                continue
            try:
                project_id = _project_id(row)
            except Exception as exc:  # noqa: BLE001 - counted as fatal for this row
                out.fatal += len(artifacts)
                out.errors.append(
                    f"{type(row).__name__}:{row.pk}: identity resolution: {type(exc).__name__}: {exc}"
                )
                out.processed += 1
                continue

            def api_key_provider(row=row, project_id=project_id, call_id=call_id):
                return _api_key(row, project_id, call_id)

            for kind, old in artifacts.items():
                activity.heartbeat(out.processed, out.changed, out.fatal)
                if inp.dry_run:
                    out.changed += 1
                    activity.heartbeat(out.processed, out.changed, out.fatal)
                    continue
                try:
                    base = _rehost_object_key_base(call_id, kind, project_id, "vapi")
                    audio = None
                    audio_ext = None
                    if not _existing_rehosted_audio(base):
                        audio, audio_ext = _download(
                            old, call_id, kind, api_key_provider
                        )
                    try:
                        new = _stored(
                            project_id,
                            call_id,
                            kind,
                            old,
                            audio,
                            audio_ext=audio_ext,
                        )
                    finally:
                        # Drop recording bytes immediately — never hold batch audio in RAM.
                        audio = None
                    if not _update_pg(row, kind, old, new):
                        raise RuntimeError(
                            "S3 object stored but source row was not updated"
                        )
                    out.changed += 1
                except Exception as exc:
                    if _is_retryable(exc):
                        raise
                    out.fatal += 1
                    out.errors.append(
                        f"{type(row).__name__}:{row.pk}:{kind}: {type(exc).__name__}: {exc}"
                    )
                activity.heartbeat(out.processed, out.changed, out.fatal)
            out.processed += 1
            activity.heartbeat(out.processed, out.changed, out.fatal)
        remaining = (
            inp.batch_size
            if inp.limit is None
            else min(inp.batch_size, inp.limit - inp.processed)
        )
        out.done = len(rows) < remaining
        return out
    finally:
        close_old_connections()


def _json_replace(raw: str, replacements: dict[str, str]) -> tuple[str, bool]:
    """Replace exact URL values inside String JSON and report whether it changed.

    Raises if rewrite is required but the payload is not valid JSON, so we never
    write a half-broken attributes_extra (fail closed → original span kept).
    """
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(
            "attributes_extra contains a Vapi URL but is not valid JSON; "
            "refusing to rewrite"
        ) from exc

    def walk(item: Any) -> tuple[Any, bool]:
        if isinstance(item, str):
            replacement = replacements.get(item, item)
            return replacement, replacement != item
        if isinstance(item, dict):
            changed = False
            rewritten = {}
            for key, val in item.items():
                rewritten_val, val_changed = walk(val)
                rewritten[key] = rewritten_val
                changed = val_changed or changed
            return rewritten, changed
        if isinstance(item, list):
            changed = False
            rewritten_items = []
            for val in item:
                rewritten_val, val_changed = walk(val)
                rewritten_items.append(rewritten_val)
                changed = val_changed or changed
            return rewritten_items, changed
        return item, False

    rewritten, changed = walk(value)
    return json.dumps(rewritten, separators=(",", ":"), ensure_ascii=False), changed


def _require_spans_engine(ch: Any) -> None:
    """Refuse a ``spans`` table where FINAL would not settle the newest row.

    The rewrite relies on it. Plain, Replicated and Shared ReplacingMergeTree
    tables qualify; a Distributed table or another sort key does not.
    """
    rows = ch.execute(
        "SELECT engine, sorting_key FROM system.tables WHERE database=currentDatabase() AND name='spans'"
    )
    engine, sorting_key = rows[0] if rows else ("", "")
    if not engine.endswith("ReplacingMergeTree") or sorting_key != SPANS_SORT_KEY:
        raise RuntimeError(
            "Vapi recording backfill needs a ReplacingMergeTree spans table sorted "
            f"by ({SPANS_SORT_KEY}); found {engine or 'no table'} ({sorting_key})"
        )


def _ch_shape(ch: Any) -> tuple[str, str | None, str, str, str]:
    from tracer.services.clickhouse.schema import detect_spans_table_shape

    shape = detect_spans_table_shape(ch.execute)
    if shape not in {"v1", "v2"}:
        raise RuntimeError(f"Unsupported spans shape {shape}")
    # v1 uses _peerdb_version counters, so the version after the one read can be the
    # next change's own, a soft delete included. Prod is v2-only.
    if shape == "v1":
        raise RuntimeError(
            "Vapi recording backfill requires spans v2 (_version); "
            "refusing v1/_peerdb_version shape"
        )
    active = "attrs_string"
    columns = {
        row[0]: row[1]
        for row in ch.execute(
            "SELECT name,type FROM system.columns WHERE database=currentDatabase() AND table='spans'"
        )
    }
    extra, version_col, deleted_col = "attributes_extra", "_version", "is_deleted"
    if active not in columns:
        raise RuntimeError(f"spans missing active map column {active}")
    return (
        active,
        (extra if extra in columns else None),
        columns[active],
        version_col,
        deleted_col,
    )


def _ch_map_predicate(active: str) -> str:
    """Pending Vapi/R2 URLs in the active string Map only (cheap, no wide JSON)."""
    keys = [key for group in CH_KEYS.values() for key in group]
    value = " OR ".join(
        f"position({active}['{key}'], '{domain}') > 0"
        for key in keys
        for domain in VAPI_HOST_MARKERS
    )
    return f"({value})"


def _ch_extra_predicate(extra: str) -> str:
    """Pending Vapi/R2 host markers inside attributes_extra String JSON."""
    value = " OR ".join(
        f"position({extra}, '{domain}') > 0" for domain in VAPI_HOST_MARKERS
    )
    return f"({value})"


def _ch_predicate(active: str, extra: str | None) -> str:
    """Full pending predicate. Prefer map-only / day-chunked helpers for scans."""
    map_clause = _ch_map_predicate(active)
    if not extra:
        return map_clause
    return f"({map_clause} OR {_ch_extra_predicate(extra)})"


def _ch_scan_settings(*, max_memory_bytes: int | None = None) -> dict[str, Any]:
    """Conservative settings so cold attributes_extra scans do not OOM the server."""
    memory = max_memory_bytes or int(
        os.getenv("BACKFILL_CH_MAX_MEMORY_BYTES", str(2 * 1024**3))
    )
    return {
        "max_execution_time": int(
            os.getenv("BACKFILL_CH_MAX_EXECUTION_SECONDS", "120")
        ),
        "max_memory_usage": memory,
        "max_threads": int(os.getenv("BACKFILL_CH_MAX_THREADS", "2")),
        # Prefer external spill over abort when possible.
        "max_bytes_before_external_group_by": memory // 2,
        "max_bytes_before_external_sort": memory // 2,
        # A skip index on is_deleted could hide a newer deleted row from FINAL.
        "use_skip_indexes_if_final": 0,
    }


def _ch_key_scope(
    project_id: str, keys: list[VapiSpanKey]
) -> tuple[str, dict[str, Any]]:
    """Narrow a ``spans`` read to the sort keys of these rows.

    Safe before FINAL: every version of a row shares its sort key. The exact
    start_time is left out, since a newer row of the same sort key can differ in it.
    """
    return (
        "project_id=%(project)s AND toDate(start_time) IN %(days)s "
        "AND toStartOfHour(start_time) IN %(hours)s "
        "AND observation_type IN %(types)s AND service_name IN %(services)s "
        "AND trace_id IN %(traces)s AND id IN %(ids)s",
        {
            "project": project_id,
            "days": tuple(dict.fromkeys(key.start_time[:10] for key in keys)),
            "hours": tuple(
                dict.fromkeys(f"{key.start_time[:13]}:00:00" for key in keys)
            ),
            "types": tuple(dict.fromkeys(key.observation_type for key in keys)),
            "services": tuple(dict.fromkeys(key.service_name for key in keys)),
            "traces": tuple(dict.fromkeys(key.trace_id for key in keys)),
            "ids": tuple(dict.fromkeys(key.span_id for key in keys)),
        },
    )


def _ch_newest_rows(
    execute: Callable[..., Any],
    *,
    columns: list[str],
    project_id: str,
    keys: list[VapiSpanKey],
    version_col: str,
    deleted_col: str,
) -> dict[tuple[str, ...], tuple[Any, ...]]:
    """``{identity: (version, *columns)}`` of these rows, newest version, live only."""
    scope, params = _ch_key_scope(project_id, keys)
    rows = execute(
        f"SELECT {','.join([SPAN_IDENTITY_SQL, version_col, *columns])} "
        f"FROM spans FINAL PREWHERE {scope} WHERE {deleted_col}=0",
        params,
        settings=_ch_scan_settings(),
    )
    return {tuple(row[:5]): (int(row[5]), *row[6:]) for row in rows}


def _ch_page_keys(
    ch: Any,
    *,
    inp: VapiBackfillInput,
    predicate: str,
    version_col: str,
    deleted_col: str,
    limit: int,
    after: tuple[str, ...] | None,
    day: str | None = None,
) -> list[VapiSpanKey]:
    """Pending rows after the cursor, newest first. Returns keys, never payloads."""
    scope = "project_id=%(project)s"
    params: dict[str, Any] = {
        "project": inp.project_id,
        "shards": inp.shards,
        "shard": inp.shard,
        "limit": limit,
    }
    if day is not None:
        scope += " AND toDate(start_time)=toDate(%(day)s)"
        params["day"] = day
    keyset = ""
    if after is not None:
        names = ("time", "trace", "id", "type", "service")
        params.update(zip(names, after, strict=True))
        keyset = (
            "AND (start_time,trace_id,id,observation_type,service_name) < "
            "(toDateTime64(%(time)s, 6, 'UTC'),%(trace)s,%(id)s,%(type)s,%(service)s)"
        )
    # PREWHERE prunes the project before evaluating Map values.
    rows = ch.execute(
        f"SELECT {SPAN_IDENTITY_SQL},{version_col} FROM spans FINAL "
        f"PREWHERE {scope} "
        f"WHERE {deleted_col}=0 "
        f"AND cityHash64(trace_id) %% %(shards)s=%(shard)s "
        f"AND {predicate} {keyset} "
        "ORDER BY start_time DESC,trace_id DESC,id DESC,"
        "observation_type DESC,service_name DESC LIMIT %(limit)s",
        params,
        settings=_ch_scan_settings(),
    )
    return [
        VapiSpanKey(kind, service, start, trace, span, int(version))
        for kind, service, start, trace, span, version in rows
    ]


def _ch_write_patches(
    ch: Any,
    *,
    patches: list[SpanPatch],
    stored: list[str],
    active: str,
    extra: str | None,
    map_type: str,
    version_col: str,
    deleted_col: str,
    project_id: str,
) -> dict[tuple[str, ...], int]:
    """Write a new version of each patched row; return the newest versions after.

    FINAL picks the newest row of each sort key before deleted rows are dropped,
    and the join then keeps a row only at the version its patch was made from, so
    a row updated or deleted since is left alone. ``version + 1`` is below the
    version of any later write, so one that lands during or after this statement
    wins too.

    The patches are external data of the statement: nothing stays on the server,
    and any replica can run it. The read-back uses the same connection, so it
    reads the server that wrote.
    """
    keys = [patch.key for patch in patches]
    scope, params = _ch_key_scope(project_id, keys)
    expressions = []
    for col in stored:
        if col == active:
            # Official Map helper: keep existing keys, overwrite patch keys.
            expressions.append(f"mapUpdate(s.{active}, m.patch_map)")
        elif extra and col == extra:
            expressions.append(f"if(m.extra_changed = 1, m.extra, s.{extra})")
        elif col == version_col:
            expressions.append("m.read_version + 1")
        else:
            expressions.append(f"s.{col}")
    statement = (
        f"INSERT INTO spans ({','.join(stored)}) SELECT {','.join(expressions)} "
        f"FROM (SELECT {','.join(stored)} FROM spans FINAL PREWHERE {scope} "
        f"WHERE {deleted_col}=0) AS s INNER JOIN {PATCH_TABLE} AS m "
        "ON s.observation_type=m.observation_type AND s.service_name=m.service_name "
        "AND s.start_time=toDateTime64(m.start_time, 6, 'UTC') "
        "AND s.trace_id=m.trace_id AND s.id=m.span_id "
        f"AND s.{version_col}=m.read_version"
    )
    table = {
        "name": PATCH_TABLE,
        "structure": [
            ("observation_type", "String"),
            ("service_name", "String"),
            ("start_time", "String"),
            ("trace_id", "String"),
            ("span_id", "String"),
            ("read_version", "UInt64"),
            ("patch_map", map_type),
            ("extra", "String"),
            ("extra_changed", "UInt8"),
        ],
        "data": [
            (
                *patch.key.identity,
                patch.key.version,
                patch.patch_map,
                patch.extra or "",
                int(patch.extra is not None),
            )
            for patch in patches
        ],
    }
    with ch.connection() as connection:
        connection.execute(
            statement,
            params,
            external_tables=[table],
            settings=_ch_scan_settings(),
        )
        newest = _ch_newest_rows(
            connection.execute,
            columns=[],
            project_id=project_id,
            keys=keys,
            version_col=version_col,
            deleted_col=deleted_col,
        )
    return {identity: row[0] for identity, row in newest.items()}


def _ch_project_days(ch: Any, *, project_id: str, deleted_col: str) -> list[str]:
    """Newest-first partition days for a project (partition key is toDate(start_time))."""
    rows = ch.execute(
        f"SELECT toString(toDate(start_time)) AS day "
        f"FROM spans PREWHERE project_id=%(project)s "
        f"WHERE {deleted_col}=0 "
        f"GROUP BY day ORDER BY day DESC",
        {"project": project_id},
        settings=_ch_scan_settings(max_memory_bytes=512 * 1024**2),
    )
    return [str(row[0]) for row in rows]


def _ch_count_map_pending(
    ch: Any,
    *,
    active: str,
    deleted_col: str,
    project_id: str | None = None,
) -> list[tuple[str, int]] | int:
    """Map-only pending counts. Safe for all-project scans (no attributes_extra)."""
    settings = _ch_scan_settings()
    if project_id:
        return int(
            ch.execute(
                f"SELECT count() FROM spans FINAL "
                f"PREWHERE project_id=%(project)s "
                f"WHERE {deleted_col}=0 AND {_ch_map_predicate(active)}",
                {"project": project_id},
                settings=settings,
            )[0][0]
        )
    # All-project map scan: avoid FINAL here (OOM + is_deleted PREWHERE bug).
    # Soft-deleted dupes are rare for historical Vapi URLs; reconcile is approximate.
    rows = ch.execute(
        f"SELECT toString(project_id), count() FROM spans "
        f"WHERE {deleted_col}=0 AND {_ch_map_predicate(active)} "
        f"GROUP BY project_id ORDER BY count() DESC",
        settings=settings,
    )
    return [(str(project), int(count)) for project, count in rows]


def _ch_count_extra_pending_day_chunked(
    ch: Any,
    *,
    active: str,
    extra: str,
    deleted_col: str,
    project_id: str,
) -> int:
    """Count extra-only pending spans one partition day at a time (avoids Code 241)."""
    total = 0
    settings = _ch_scan_settings()
    for day in _ch_project_days(ch, project_id=project_id, deleted_col=deleted_col):
        total += int(
            ch.execute(
                f"SELECT count() FROM spans FINAL "
                f"PREWHERE project_id=%(project)s AND toDate(start_time)=toDate(%(day)s) "
                f"WHERE {deleted_col}=0 "
                f"AND NOT {_ch_map_predicate(active)} "
                f"AND {_ch_extra_predicate(extra)}",
                {"project": project_id, "day": day},
                settings=settings,
            )[0][0]
        )
    return total


def _proof_light_select(
    stored: list[str], active: str, extra: str | None, version_col: str
) -> tuple[list[str], str]:
    """Columns Python is allowed to pull for proof-gate (never input/output/etc.)."""
    light = ["id", active, version_col]
    if extra:
        light.append(extra)
    ignored = set(light)
    others = [
        f"toJSONString({col})" if col in JSON_COLUMNS else col
        for col in stored
        if col not in ignored
    ]
    # Hash remaining wide columns server-side so Python never materializes them.
    other_hash = f"cityHash64(tuple({', '.join(others)}))" if others else "toUInt64(0)"
    return light, other_hash


def _proof_rows(
    ch: Any,
    *,
    stored: list[str],
    active: str,
    extra: str | None,
    version_col: str,
    project_id: str,
    keys: list[VapiSpanKey],
) -> dict[tuple[str, ...], tuple[Any, ...]]:
    """Load only id/map/extra/version + server-side hash of all other columns."""
    if not keys:
        return {}
    light, other_hash = _proof_light_select(stored, active, extra, version_col)
    scope, params = _ch_key_scope(project_id, keys)
    rows = ch.execute(
        f"SELECT {', '.join(light)}, {other_hash} AS other_hash, {SPAN_IDENTITY_SQL} "
        f"FROM spans FINAL PREWHERE {scope}",
        params,
        settings=_ch_scan_settings(),
    )
    # row layout: light... + other_hash + identity
    return {tuple(row[-5:]): row for row in rows}


def _assert_ch_gate_clear(ch: Any) -> None:
    pending_mutations = ch.execute(
        "SELECT count() FROM system.mutations WHERE database=currentDatabase() AND table='spans' AND is_done=0"
    )[0][0]
    if pending_mutations:
        raise RuntimeError(
            f"Proof gate blocked by {pending_mutations} pending spans mutations"
        )
    merge_count, max_elapsed = ch.execute(
        "SELECT count(), coalesce(max(elapsed), 0) FROM system.merges WHERE database=currentDatabase() AND table='spans'"
    )[0]
    max_merges = int(os.getenv("BACKFILL_MAX_ACTIVE_MERGES", "20"))
    max_merge_seconds = int(os.getenv("BACKFILL_MAX_MERGE_SECONDS", "300"))
    if merge_count > max_merges or max_elapsed > max_merge_seconds:
        raise RuntimeError(
            f"Proof gate merge backlog exceeded: count={merge_count}, max_elapsed={max_elapsed}"
        )


def _verify_proof_gate(
    *,
    ch: Any,
    stored: list[str],
    active: str,
    extra: str | None,
    project_id: str,
    before: dict[tuple[str, ...], tuple[Any, ...]],
    patches: list[SpanPatch],
    version_col: str = "_version",
) -> None:
    """Validate mapUpdate patches + optional attributes_extra exact rewrite.

    Python only inspects light columns (id/map/extra/version). Unrelated wide
    columns are compared via a server-side cityHash64 so we never OOM on
    input/output/raw payloads.
    """
    _assert_ch_gate_clear(ch)
    after = _proof_rows(
        ch,
        stored=stored,
        active=active,
        extra=extra,
        version_col=version_col,
        project_id=project_id,
        keys=[item.key for item in patches],
    )
    light, _ = _proof_light_select(stored, active, extra, version_col)
    # layout: id, active, version, [extra], other_hash, identity
    idx_active = 1
    idx_version = 2
    idx_extra = 3 if extra else None
    idx_hash = len(light)
    missing = [item.key.span_id for item in patches if item.key.identity not in after]
    if missing:
        raise RuntimeError(f"Proof gate lost spans: {missing[:5]}")
    for item in patches:
        span_id = item.key.span_id
        new_row = after[item.key.identity]
        old_row = before.get(item.key.identity)
        if old_row is not None and old_row[idx_hash] != new_row[idx_hash]:
            raise RuntimeError(
                f"Proof gate changed unrelated wide columns on {span_id}"
            )
        new_map = dict(new_row[idx_active] or {})
        patch = item.patch_map
        for key, value in patch.items():
            if new_map.get(key) != value:
                raise RuntimeError(f"Proof gate map patch miss on {span_id}:{key}")
        if old_row is not None:
            old_map = dict(old_row[idx_active] or {})
            for key, value in old_map.items():
                if key not in patch and new_map.get(key) != value:
                    raise RuntimeError(
                        f"Proof gate map clobbered unrelated key {key} on {span_id}"
                    )
        if extra and idx_extra is not None:
            if item.extra is not None:
                if new_row[idx_extra] != item.extra:
                    raise RuntimeError(
                        f"Proof gate attributes_extra mismatch on {span_id}"
                    )
            elif old_row is not None and new_row[idx_extra] != old_row[idx_extra]:
                raise RuntimeError(
                    f"Proof gate unexpectedly rewrote attributes_extra on {span_id}"
                )
        if int(new_row[idx_version]) <= item.key.version:
            raise RuntimeError(f"Proof gate version did not win on {span_id}")


def _page(
    keys: list[VapiSpanKey],
    *,
    phase: str,
    day: str | None = None,
    last: VapiSpanKey | None = None,
    done: bool = False,
) -> VapiSpanPage:
    """A page whose next one starts after ``last``, or fresh in ``phase``/``day``."""
    result = VapiBackfillResult(done=done, ch_scan_phase=phase, cursor_day=day)
    if last is not None:
        result.cursor_time = last.start_time
        result.cursor_trace_id = last.trace_id
        result.cursor_id = last.span_id
        result.cursor_type = last.observation_type
        result.cursor_service = last.service_name
    return VapiSpanPage(keys=keys, result=result)


@activity.defn(name="vapi-observability-backfill-page")
def vapi_observability_backfill_page(inp: VapiBackfillInput) -> VapiSpanPage:
    """Pick the rows of the next batch. Reads only.

    Never more rows than the run's limit still allows. The workflow hands the
    same page to every attempt of the batch, so a retry cannot go past it. After
    ``PAGE_SCAN_SECONDS`` of days without rows the page is empty but not done, and
    the next one goes on from the following day.
    """
    from tracer.services.clickhouse.client import get_clickhouse_client

    if not inp.project_id:
        raise ValueError("--project-id is required for observability")
    phase = inp.ch_scan_phase or "map"
    limit = min(inp.batch_size, MAX_PAGE_ROWS)
    if inp.limit is not None:
        limit = min(limit, inp.limit - inp.processed)
    if limit <= 0:
        return _page([], phase=phase, done=True)
    after = (
        (
            inp.cursor_time,
            inp.cursor_trace_id or "",
            inp.cursor_id or "",
            inp.cursor_type or "",
            inp.cursor_service or "",
        )
        if inp.cursor_time
        else None
    )
    scan_until = time.monotonic() + PAGE_SCAN_SECONDS
    with _heartbeats():
        ch = get_clickhouse_client()
        active, extra, _, version_col, deleted_col = _ch_shape(ch)
        _require_spans_engine(ch)
        map_pending = _ch_map_predicate(active)
        cursor_day = inp.cursor_day
        if phase == "map":
            keys = _ch_page_keys(
                ch,
                inp=inp,
                predicate=map_pending,
                version_col=version_col,
                deleted_col=deleted_col,
                limit=limit,
                after=after,
            )
            if len(keys) >= limit:
                return _page(keys, phase="map", last=keys[-1])
            if keys and extra:
                return _page(keys, phase="extra")
            # Nothing left in the map: the extra phase starts from its newest day.
            after = cursor_day = None
        else:
            keys = []
        if not extra:
            return _page(keys, phase="map", done=True)
        days = _ch_project_days(ch, project_id=inp.project_id, deleted_col=deleted_col)
        if cursor_day is not None:
            # Resume from current day inclusive, then older days.
            days = [day for day in days if day <= cursor_day]
        for index, day in enumerate(days):
            # Map-negative + extra-positive on a single partition day only.
            keys = _ch_page_keys(
                ch,
                inp=inp,
                predicate=f"NOT {map_pending} AND {_ch_extra_predicate(extra)}",
                version_col=version_col,
                deleted_col=deleted_col,
                limit=limit,
                # The cursor belongs to the day it was taken in.
                after=after if day == cursor_day else None,
                day=day,
            )
            if len(keys) >= limit:
                return _page(keys, phase="extra", day=day, last=keys[-1])
            older = days[index + 1 :]
            if keys or (older and time.monotonic() >= scan_until):
                return _page(
                    keys,
                    phase="extra",
                    day=older[0] if older else None,
                    done=not older,
                )
        return _page([], phase="extra", done=True)


@activity.defn(name="vapi-observability-backfill-batch")
def vapi_observability_backfill_batch(
    inp: VapiBackfillInput, page: VapiSpanPage
) -> VapiBackfillResult:
    """Rehost and rewrite the recordings of one page.

    Safe to repeat: a row an earlier attempt wrote carries the page's version + 1
    and is counted, not written again. A row at any other version was updated or
    deleted since the page was read; it is left as it is, and a later run picks it
    up if it is still pending.
    """
    from simulate.temporal.utils.async_storage import (
        _existing_rehosted_audio,
        _rehost_object_key_base,
    )
    from tracer.services.clickhouse.client import get_clickhouse_client

    if not inp.project_id:
        raise ValueError("--project-id is required for observability")
    out = replace(page.result, errors=[])

    def keep(span: VapiSpanKey) -> None:
        out.skipped += 1
        out.errors.append(
            f"span:{span.span_id}: updated or deleted since it was read; left as it is"
        )

    with _heartbeats():
        ch = get_clickhouse_client()
        active, extra, map_type, version_col, deleted_col = _ch_shape(ch)
        _require_spans_engine(ch)
        newest = _ch_newest_rows(
            ch.execute,
            columns=["toString(project_id)", active, *([extra] if extra else [])],
            project_id=inp.project_id,
            keys=page.keys,
            version_col=version_col,
            deleted_col=deleted_col,
        )
    clock = time.time_ns()
    patches: list[SpanPatch] = []
    for span in page.keys:
        row = newest.get(span.identity)
        if row is not None and row[0] == span.version + 1:
            if inp.proof_gate:
                raise ApplicationError(
                    "Proof gate: an earlier attempt wrote rows it did not verify; "
                    "start a new run",
                    non_retryable=True,
                )
            out.changed += 1
            out.processed += 1
            continue
        # A version at or ahead of the clock leaves no room under the next delete,
        # which is stamped with the clock or this version + 1.
        if row is None or row[0] != span.version or span.version + 1 >= clock:
            keep(span)
            out.processed += 1
            continue
        span_id, project_id = span.span_id, row[1]
        attrs, raw_extra = dict(row[2] or {}), (row[3] if extra else "{}")
        extra_call_id, extra_urls = _extra_artifacts(raw_extra)
        call_id = _ch_call_id(attrs, extra_call_id)
        replacements: dict[str, str] = {}
        patch_map: dict[str, str] = {}
        would_change = False
        for kind, keys in CH_KEYS.items():
            activity.heartbeat(out.processed, out.changed, out.fatal)
            old = next(
                (attrs[key] for key in keys if _is_vapi_url(attrs.get(key))), None
            ) or extra_urls.get(kind)
            if not old:
                continue
            if not call_id:
                out.fatal += 1
                out.errors.append(f"span:{span_id}:{kind}: missing Vapi call ID")
                activity.heartbeat(out.processed, out.changed, out.fatal)
                continue
            if not _SAFE_CALL_ID_RE.fullmatch(str(call_id)):
                # The call id comes from span attributes and becomes part of
                # the storage key; refuse anything but a plain identifier.
                out.fatal += 1
                out.errors.append(f"span:{span_id}:{kind}: invalid Vapi call ID")
                activity.heartbeat(out.processed, out.changed, out.fatal)
                continue
            if inp.dry_run:
                would_change = True
                activity.heartbeat(out.processed, out.changed, out.fatal)
                continue
            try:
                base = _rehost_object_key_base(
                    str(call_id), kind, str(project_id), "vapi"
                )
                audio = None
                audio_ext = None
                if not _existing_rehosted_audio(base):
                    # Resolve credentials only if authenticated Vapi API fallback runs.
                    audio, audio_ext = _download(
                        old,
                        str(call_id),
                        kind,
                        lambda attrs=attrs, project_id=str(project_id), call_id=str(call_id): (
                            _api_key_for_attributes(attrs, project_id, call_id)
                        ),
                    )
                try:
                    new = _stored(
                        str(project_id),
                        str(call_id),
                        kind,
                        old,
                        audio,
                        audio_ext=audio_ext,
                    )
                finally:
                    # Drop recording bytes immediately — never hold batch audio in RAM.
                    audio = None
                replacements[old] = new
                # Send only changed Map keys; CH applies mapUpdate server-side.
                for key_name in keys:
                    if attrs.get(key_name) == old:
                        patch_map[key_name] = new
            except Exception as exc:
                if _is_retryable(exc):
                    raise
                out.fatal += 1
                out.errors.append(f"span:{span_id}:{kind}: {type(exc).__name__}: {exc}")
            activity.heartbeat(out.processed, out.changed, out.fatal)
        if would_change:
            out.changed += 1
        if replacements:
            raw_extra_text = raw_extra or "{}"
            # attributes_extra is String JSON. Only rewrite exact URL values;
            # URLs embedded in non-target strings remain unchanged.
            rewritten_extra = ""
            extra_changed = False
            if any(old in raw_extra_text for old in replacements):
                rewritten_extra, extra_changed = _json_replace(
                    raw_extra_text, replacements
                )
            patches.append(
                SpanPatch(
                    key=span,
                    patch_map=patch_map,
                    extra=rewritten_extra if extra_changed else None,
                )
            )
        out.processed += 1
        activity.heartbeat(out.processed, out.changed, out.fatal)
    if not patches:
        return out

    with _heartbeats(out.processed, out.changed, out.fatal):
        if inp.proof_gate:
            _assert_ch_gate_clear(ch)
        stored = [
            row[0]
            for row in ch.execute(
                "SELECT name FROM system.columns WHERE database=currentDatabase() AND table='spans' AND default_kind NOT IN ('MATERIALIZED','ALIAS') ORDER BY position"
            )
        ]
        before = (
            _proof_rows(
                ch,
                stored=stored,
                active=active,
                extra=extra,
                version_col=version_col,
                project_id=inp.project_id,
                keys=[patch.key for patch in patches],
            )
            if inp.proof_gate
            else {}
        )
        versions = _ch_write_patches(
            ch,
            patches=patches,
            stored=stored,
            active=active,
            extra=extra,
            map_type=map_type,
            version_col=version_col,
            deleted_col=deleted_col,
            project_id=inp.project_id,
        )
        written: list[SpanPatch] = []
        unwritten = 0
        for patch in patches:
            version = versions.get(patch.key.identity)
            if version == patch.key.version + 1:
                written.append(patch)
            elif version == patch.key.version:
                unwritten += 1
            else:
                keep(patch.key)
        if unwritten:
            # Still at the version read, so no other write explains it.
            raise RuntimeError(
                f"Rewrite wrote {len(written)} of {len(patches)} rows; "
                f"{unwritten} unchanged rows were not written"
            )
        out.changed += len(written)
        if inp.proof_gate:
            try:
                _verify_proof_gate(
                    ch=ch,
                    stored=stored,
                    active=active,
                    extra=extra,
                    project_id=inp.project_id,
                    before=before,
                    patches=written,
                    version_col=version_col,
                )
            except Exception as exc:
                # The rows are written: a retry could not check them again.
                raise ApplicationError(
                    f"Proof gate failed after writing: {exc}", non_retryable=True
                ) from exc
    return out


@activity.defn(name="vapi-backfill-reconcile-sample")
def reconcile_backfill_sample(inp: VapiBackfillInput) -> dict[str, Any]:
    """Report pending counts for operator reconciliation (no mutations).

    Observability never cold-scans attributes_extra across a whole project:
    - map_pending: cheap Map-only count (safe all-project)
    - extra_pending: day-chunked count of extra-only rows (per project)
    - spans_pending: map_pending + extra_pending

    Without a project id the counts cover every project, and ``scope`` says so.
    """
    report: dict[str, Any] = {
        "source": inp.source,
        "project_id": inp.project_id,
        "scope": "one project" if inp.project_id else "all projects",
    }
    if inp.source == "simulation":
        from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

        for name, model in (
            ("call_execution", CallExecution),
            ("call_execution_snapshot", CallExecutionSnapshot),
        ):
            qs = model.objects.filter(_pg_pending_q())
            if inp.project_id:
                qs = qs.filter(_pg_project_q(model.__name__, inp.project_id))
            report[name] = qs.count()
        return report
    from tracer.services.clickhouse.client import get_clickhouse_client

    ch = get_clickhouse_client()
    active, extra, _, _, deleted_col = _ch_shape(ch)
    report["shape"] = {
        "active": active,
        "extra": extra,
        "deleted": deleted_col,
    }
    if not inp.project_id:
        # All-project: map-only only (attributes_extra full scan OOMs).
        by_project = _ch_count_map_pending(
            ch, active=active, deleted_col=deleted_col, project_id=None
        )
        assert isinstance(by_project, list)
        report["mode"] = "map_only_all_projects"
        report["projects"] = len(by_project)
        report["map_pending_total"] = sum(count for _, count in by_project)
        report["by_project"] = [
            {"project_id": project, "map_pending": count}
            for project, count in by_project
        ]
        report["note"] = (
            "extra_pending requires --project-id (day-chunked). "
            "map_pending is the safe all-project baseline."
        )
        return report

    map_pending = _ch_count_map_pending(
        ch, active=active, deleted_col=deleted_col, project_id=inp.project_id
    )
    assert isinstance(map_pending, int)
    report["mode"] = "map_plus_day_chunked_extra"
    report["map_pending"] = map_pending
    if extra:
        extra_pending = _ch_count_extra_pending_day_chunked(
            ch,
            active=active,
            extra=extra,
            deleted_col=deleted_col,
            project_id=inp.project_id,
        )
    else:
        extra_pending = 0
    report["extra_pending"] = extra_pending
    report["spans_pending"] = map_pending + extra_pending
    return report


@workflow.defn(name="VapiMinimalBackfillWorkflow")
class VapiMinimalBackfillWorkflow:
    def __init__(self) -> None:
        self.paused = False
        self.cancelled = False
        self.progress: dict[str, Any] = {"state": "starting"}

    @workflow.signal
    async def pause(self) -> None:
        self.paused = True

    @workflow.signal
    async def resume(self) -> None:
        self.paused = False

    @workflow.signal
    async def cancel(self) -> None:
        # Soft-cancel: current activity drains, then workflow stops before the next batch.
        self.cancelled = True

    @workflow.query
    def status(self) -> dict[str, Any]:
        return {
            **self.progress,
            "paused": self.paused,
            "cancelled": self.cancelled,
        }

    def _cancel_requested(self) -> bool:
        # A method, not the attribute: a signal can set it while awaiting.
        return self.cancelled

    @workflow.run
    async def run(self, inp: VapiBackfillInput) -> VapiBackfillResult:
        # ApplicationError ends the run as failed. Any other exception type would
        # only fail the workflow task, which Temporal repeats without end.
        if inp.source not in {"simulation", "observability"}:
            raise ApplicationError("invalid source", non_retryable=True)
        state = inp
        batches_in_history = 0
        self.progress = {
            "state": "running",
            "processed": state.processed,
            "changed": state.changed,
            "skipped": state.skipped,
            "fatal": state.fatal,
            "batch_seq": state.batch_seq,
            "shard": state.shard,
            "note": "cancel is soft: in-flight batch may finish mutating",
        }
        while True:
            await workflow.wait_condition(lambda: not self.paused or self.cancelled)
            if self.cancelled:
                return VapiBackfillResult(
                    processed=state.processed,
                    changed=state.changed,
                    skipped=state.skipped,
                    fatal=state.fatal,
                    errors=state.errors,
                    **_cursors(state),
                )
            # A simulation batch picks its own rows, so a second attempt would go on
            # to rows past the limit: with a limit it gets one attempt.
            one_attempt = state.source == "simulation" and state.limit is not None
            batch_options: dict[str, Any] = {
                "task_queue": "backfill",
                "start_to_close_timeout": timedelta(minutes=20),
                "heartbeat_timeout": timedelta(minutes=2),
                "retry_policy": RetryPolicy(
                    initial_interval=timedelta(seconds=2),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(minutes=2),
                    maximum_attempts=1 if one_attempt else 5,
                ),
            }
            started_at = workflow.now()
            # Name each activity at its call so the worker registry can read it.
            if state.source == "simulation":
                batch = await workflow.execute_activity(
                    vapi_simulation_backfill_batch, state, **batch_options
                )
            else:
                # The page is in the history before the batch starts, so each
                # attempt of the batch gets the same rows.
                page = await workflow.execute_activity(
                    vapi_observability_backfill_page, state, **batch_options
                )
                batch = page.result
                if page.keys:
                    batch = await workflow.execute_activity(
                        vapi_observability_backfill_batch,
                        args=[state, page],
                        **batch_options,
                    )
            elapsed = max((workflow.now() - started_at).total_seconds(), 0.001)
            totals: dict[str, Any] = {
                "processed": state.processed + batch.processed,
                "changed": state.changed + batch.changed,
                "skipped": state.skipped + batch.skipped,
                "fatal": state.fatal + batch.fatal,
            }
            errors = (state.errors + batch.errors)[-100:]
            self.progress = {
                **totals,
                "batch_seq": state.batch_seq,
                "errors": len(errors),
                "records_per_second": batch.processed / elapsed,
                "state": "running",
                "shard": state.shard,
                "ch_scan_phase": batch.ch_scan_phase,
                "cursor_day": batch.cursor_day,
                "note": "cancel is soft: in-flight batch may finish mutating",
            }
            reached_limit = (
                state.limit is not None and totals["processed"] >= state.limit
            )
            if batch.done or reached_limit:
                # A skipped row was not rewritten, so it proves nothing.
                if state.proof_gate and (
                    totals["processed"] != state.proof_gate
                    or totals["fatal"] > 0
                    or totals["skipped"] > 0
                ):
                    raise ApplicationError(
                        f"Proof gate failed: expected {state.proof_gate} rows, "
                        f"processed={totals['processed']}, fatal={totals['fatal']}, "
                        f"skipped={totals['skipped']}",
                        non_retryable=True,
                    )
                return VapiBackfillResult(**totals, **_cursors(batch), errors=errors)
            fatal_breach = batch.processed > 0 and batch.fatal / batch.processed > 0.05
            throughput_breach = (
                state.min_records_per_second > 0
                # A page of empty days has no rows to measure.
                and batch.processed > 0
                and elapsed >= 60
                and batch.processed / elapsed < state.min_records_per_second * 0.5
            )
            state = VapiBackfillInput(
                **{
                    **state.__dict__,
                    **totals,
                    **_cursors(batch),
                    "errors": errors,
                    "batch_seq": state.batch_seq + 1,
                }
            )
            if fatal_breach or throughput_breach:
                self.paused = True
                self.progress["state"] = "auto_paused"
                self.progress["reason"] = (
                    "fatal_rate_above_5_percent"
                    if fatal_breach
                    else "throughput_below_50_percent"
                )
                await workflow.wait_condition(lambda: not self.paused or self.cancelled)
                if self._cancel_requested():
                    return VapiBackfillResult(
                        **totals, **_cursors(state), errors=errors
                    )
            if self.paused or self.cancelled:
                await workflow.wait_condition(lambda: not self.paused or self.cancelled)
                if self._cancel_requested():
                    return VapiBackfillResult(
                        **totals, **_cursors(state), errors=errors
                    )
            batches_in_history += 1
            if (
                batches_in_history >= 200
                or workflow.info().is_continue_as_new_suggested()
            ):
                workflow.continue_as_new(state)


def get_workflows() -> list[type]:
    return [VapiMinimalBackfillWorkflow]


def get_activities() -> list[Any]:
    return [
        vapi_simulation_backfill_batch,
        vapi_observability_backfill_page,
        vapi_observability_backfill_batch,
        reconcile_backfill_sample,
    ]
