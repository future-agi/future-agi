"""Resumable Temporal backfill for historical Vapi recordings.

Source URL state is the ledger. No billing, manifests, or auxiliary status tables.

Observability spans are patched in TrajectDB by a row that names only what changes:
- the recording attributes that held the URL
- ``attributes_extra``, by exact URL rewrite, only when the old URL is in the text
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, NoReturn

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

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
# The span attributes that hold each recording's URL.
RECORDING_KEYS = {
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


@dataclass
class VapiBackfillInput:
    source: str = "simulation"
    dry_run: bool = False
    limit: int | None = None
    project_id: str | None = None
    shards: int = 1
    shard: int = 0
    batch_size: int = 100
    # Span cursor: the UTC day, and the last span read in it (its start in epoch ns)
    cursor_time: str | None = None
    cursor_id: str | None = None
    cursor_trace_id: str | None = None
    # No longer read; part of the input that running workflows hold.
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
    changed: int = 0
    skipped: int = 0
    fatal: int = 0
    cursor_time: str | None = None
    cursor_id: str | None = None
    cursor_trace_id: str | None = None
    ch_scan_phase: str = "map"
    cursor_day: str | None = None
    ce_cursor_time: str | None = None
    ce_cursor_id: str | None = None
    snap_cursor_time: str | None = None
    snap_cursor_id: str | None = None
    done: bool = True
    errors: list[str] = field(default_factory=list)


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


def _span_call_id(attrs: dict[str, str], extra_call_id: str | None = None) -> str | None:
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


# -- observability spans --------------------------------------------------------------
#
# TrajectDB has no UPDATE for spans. A row sent again with a higher ``_version`` and
# without ``metadata`` is merged into the stored one: the columns and attributes it
# names are replaced and every other one is kept. A patch must name the session id
# and ``is_deleted``, which the merge would otherwise lose, and at least one
# attribute: an empty ``attributes`` erases all the stored ones.
#
# A patch is a second version of its span. The store can be left unreconciled by such
# rows: it then removes the older versions on every read, and a whole-project read can
# take hundreds of times longer. So each run ends with ``_reconcile_spans``.

_DAY_NS = 86_400 * 10**9
_SPAN_COLUMNS = (
    "span_id",
    "project_id",
    "trace_id",
    "start_ns",
    "ifNull(_version, 0) AS span_version",
    "trace_session_id",
    "toJSONString(attributes) AS attributes_json",
    "ifNull(attributes_extra, '') AS extra_json",
)


def _query_seconds() -> int:
    return int(os.getenv("BACKFILL_QUERY_TIMEOUT_SECONDS", "120"))


def _span_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    from tracer.services.trajectdb import get_trajectdb_client

    result = get_trajectdb_client("app").query(
        sql, params, timeout_seconds=_query_seconds()
    )
    return result.as_dicts()


def _pending_sql() -> str:
    """Whether a span holds a Vapi or R2 URL, in a recording attribute or anywhere
    in its overflow attributes."""
    markers = "[" + ", ".join(f"'{marker}'" for marker in VAPI_HOST_MARKERS) + "]"
    texts = [
        f"ifNull(toString(attributes['{key}']), '')"
        for keys in RECORDING_KEYS.values()
        for key in keys
    ]
    texts.append("ifNull(attributes_extra, '')")
    return (
        "(" + " OR ".join(f"multiSearchAny({t}, {markers}) > 0" for t in texts) + ")"
    )


def _day_text(day: int) -> str:
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(days=day)).date().isoformat()


def _day_number(text: str) -> int:
    return (date.fromisoformat(text) - date(1970, 1, 1)).days


def _project_days(project_id: str) -> list[int]:
    """The UTC days, as days since the epoch, that hold a span, newest first."""
    rows = _span_rows(
        f"SELECT DISTINCT intDiv(start_ns, {_DAY_NS}) AS day FROM spans "
        "WHERE project_id = {project:String} AND is_deleted = 0",
        {"project": project_id},
    )
    return sorted((int(row["day"]) for row in rows), reverse=True)


def _pending_spans(inp: VapiBackfillInput, day: int, limit: int) -> list[dict]:
    """The day's pending spans of the shard, newest first, after the cursor when
    the cursor is in this day."""
    params: dict[str, Any] = {
        "project": inp.project_id,
        "day_start": day * _DAY_NS,
        "day_end": (day + 1) * _DAY_NS,
        "shards": inp.shards,
        "shard": inp.shard,
        "limit": limit,
    }
    cursor = ""
    if (
        inp.cursor_day == _day_text(day)
        and inp.cursor_time
        and inp.cursor_trace_id
        and inp.cursor_id
    ):
        params.update(
            time=int(inp.cursor_time), trace=inp.cursor_trace_id, id=inp.cursor_id
        )
        cursor = (
            "AND (start_ns < {time:Int64} OR (start_ns = {time:Int64} "
            "AND (trace_id < {trace:String} OR (trace_id = {trace:String} "
            "AND span_id < {id:String})))) "
        )
    return _span_rows(
        f"SELECT {', '.join(_SPAN_COLUMNS)} FROM spans "
        "WHERE project_id = {project:String} AND is_deleted = 0 "
        "AND start_ns >= {day_start:Int64} AND start_ns < {day_end:Int64} "
        "AND modulo(sipHash64(trace_id), {shards:Int64}) = {shard:Int64} "
        f"AND {_pending_sql()} {cursor}"
        "ORDER BY start_ns DESC, trace_id DESC, span_id DESC LIMIT {limit:UInt64}",
        params,
    )


def _patch_rows(patches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for patch in patches:
        span = patch["span"]
        session_id = span["trace_session_id"] or ""
        row = {
            "project_id": span["project_id"],
            "trace_id": span["trace_id"],
            "span_id": span["span_id"],
            "trace_session_id": session_id,
            "is_deleted": 0,
            "_version": max(time.time_ns(), int(span["span_version"]) + 1),
            "attributes": {"trace_session_id": session_id, **patch["attributes"]},
        }
        if patch["extra"] is not None:
            row["attributes_extra"] = patch["extra"]
        rows.append(row)
    return rows


def _whole_spans(patches: list[dict[str, Any]]) -> dict[tuple[str, str], dict]:
    """Each span as it is stored, its attributes as an object."""
    found = {}
    for patch in patches:
        span = patch["span"]
        for row in _span_rows(
            "SELECT * EXCEPT (attributes), toJSONString(attributes) AS attributes_json "
            "FROM spans WHERE project_id = {project:String} AND is_deleted = 0 "
            "AND trace_id = {trace:String} AND span_id = {span:String}",
            {
                "project": span["project_id"],
                "trace": span["trace_id"],
                "span": span["span_id"],
            },
        ):
            row["attributes"] = json.loads(row.pop("attributes_json"))
            found[(span["trace_id"], span["span_id"])] = row
    return found


def _verify_patches(
    before: dict[tuple[str, str], dict], patches: list[dict[str, Any]]
) -> None:
    """Refuse to go on unless each patch, and nothing beside it, is stored."""
    after = _whole_spans(patches)
    # What a patch changes by itself, in the columns and among the attributes.
    own = {"_version", "attributes_extra", "is_deleted"}
    for patch in patches:
        key = (patch["span"]["trace_id"], patch["span"]["span_id"])
        old, new = before.get(key), after.get(key)
        if old is None or new is None:
            raise RuntimeError(f"Proof gate lost span {key[1]}")
        attributes = {
            name: value for name, value in new["attributes"].items() if name not in own
        }
        expected = {
            **{n: v for n, v in old["attributes"].items() if n not in own},
            **patch["attributes"],
        }
        if attributes != expected:
            raise RuntimeError(f"Proof gate attribute mismatch on {key[1]}")
        extra = old["attributes_extra"] if patch["extra"] is None else patch["extra"]
        if new["attributes_extra"] != extra:
            raise RuntimeError(f"Proof gate attributes_extra mismatch on {key[1]}")
        for name, value in old.items():
            if name not in own | {"attributes"} and new.get(name) != value:
                raise RuntimeError(f"Proof gate changed {name} on {key[1]}")


@activity.defn(name="vapi-observability-backfill-batch")
def vapi_observability_backfill_batch(inp: VapiBackfillInput) -> VapiBackfillResult:
    """Rehost the recordings of one page of a project's spans, day by day from the
    newest, and patch their URLs."""
    from simulate.temporal.utils.async_storage import (
        _existing_rehosted_audio,
        _rehost_object_key_base,
    )
    from tracer.services.trajectdb import get_trajectdb_client

    if not inp.project_id:
        raise ValueError("--project-id is required for observability")
    remaining = (
        inp.batch_size
        if inp.limit is None
        else min(inp.batch_size, inp.limit - inp.processed)
    )
    out = VapiBackfillResult(done=True, ch_scan_phase=inp.ch_scan_phase)
    if remaining <= 0:
        return out

    last_day = _day_number(inp.cursor_day) if inp.cursor_day else None
    days = [
        day
        for day in _project_days(inp.project_id)
        if last_day is None or day <= last_day
    ]
    rows: list[dict] = []
    day = 0
    for day in days:
        activity.heartbeat(out.processed, out.changed, out.fatal)
        rows = _pending_spans(inp, day, remaining)
        if rows:
            break
    if not rows:
        return out

    patches: list[dict[str, Any]] = []
    for row in rows:
        span_id, project_id = str(row["span_id"]), str(row["project_id"])
        attrs = {
            key: value
            for key, value in json.loads(row["attributes_json"]).items()
            if isinstance(value, str)
        }
        raw_extra = row["extra_json"] or "{}"
        extra_call_id, extra_urls = _extra_artifacts(raw_extra)
        call_id = _span_call_id(attrs, extra_call_id)
        replacements: dict[str, str] = {}
        patch: dict[str, str] = {}
        for kind, keys in RECORDING_KEYS.items():
            activity.heartbeat(out.processed, out.changed, out.fatal)
            old = next(
                (attrs[key] for key in keys if _is_vapi_url(attrs.get(key))), None
            ) or extra_urls.get(kind)
            if not old:
                continue
            if not call_id:
                out.fatal += 1
                out.errors.append(f"span:{span_id}:{kind}: missing Vapi call ID")
                continue
            if not _SAFE_CALL_ID_RE.fullmatch(str(call_id)):
                # The call id comes from span attributes and becomes part of
                # the storage key; refuse anything but a plain identifier.
                out.fatal += 1
                out.errors.append(f"span:{span_id}:{kind}: invalid Vapi call ID")
                continue
            if inp.dry_run:
                out.changed += 1
                continue
            try:
                base = _rehost_object_key_base(str(call_id), kind, project_id, "vapi")
                audio = None
                audio_ext = None
                if not _existing_rehosted_audio(base):
                    # Resolve credentials only if authenticated Vapi API fallback runs.
                    audio, audio_ext = _download(
                        old,
                        str(call_id),
                        kind,
                        lambda attrs=attrs, project_id=project_id, call_id=str(call_id): (
                            _api_key_for_attributes(attrs, project_id, call_id)
                        ),
                    )
                try:
                    new = _stored(
                        project_id, str(call_id), kind, old, audio, audio_ext=audio_ext
                    )
                finally:
                    # Drop recording bytes immediately — never hold batch audio in RAM.
                    audio = None
                replacements[old] = new
                patch.update(
                    {name: new for name in keys if attrs.get(name) == old}
                )
                out.changed += 1
            except Exception as exc:
                if _is_retryable(exc):
                    raise
                out.fatal += 1
                out.errors.append(f"span:{span_id}:{kind}: {type(exc).__name__}: {exc}")
        if replacements:
            # Only exact URL values are rewritten in the overflow attributes; a URL
            # inside another string stays as it is.
            extra = None
            if any(old in raw_extra for old in replacements):
                rewritten, changed = _json_replace(raw_extra, replacements)
                extra = rewritten if changed else None
            if patch or extra is not None:
                patches.append({"span": row, "attributes": patch, "extra": extra})
        out.processed += 1
        activity.heartbeat(out.processed, out.changed, out.fatal)

    if patches:
        before = _whole_spans(patches) if inp.proof_gate else {}
        get_trajectdb_client("app").insert_rows("spans", _patch_rows(patches))
        if inp.proof_gate:
            _verify_patches(before, patches)

    if len(rows) >= remaining:
        # The page was full: this day may hold more.
        last = rows[-1]
        out.done = False
        out.cursor_day = _day_text(day)
        out.cursor_time = str(last["start_ns"])
        out.cursor_trace_id, out.cursor_id = str(last["trace_id"]), str(last["span_id"])
    elif older := [other for other in days if other < day]:
        out.done = False
        out.cursor_day = _day_text(older[0])
    return out


# Kept with the activity below for the runs whose history holds it.
DROP_MAPPING_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=5,
)


RECONCILE_SQL = "OPTIMIZE TABLE spans FINAL"
# Below the closing step's ``start_to_close_timeout``, so the step ends by itself.
RECONCILE_SECONDS = 25 * 60


def _reconcile_spans() -> None:
    """Fold the patched rows into the stored spans. Safe to repeat, and to run from
    several shards at once."""
    from tracer.services.trajectdb import get_trajectdb_client

    get_trajectdb_client("admin").command(
        RECONCILE_SQL,
        timeout_seconds=RECONCILE_SECONDS,
        # One key per call: a key used before only repeats the first answer.
        idempotency_key=f"vapi-backfill-optimize-{uuid.uuid4().hex}",
    )


@activity.defn(name="vapi-drop-observability-mapping")
def drop_observability_mapping(run_id: str, shard: int = 0) -> None:
    """The closing step of a run that patched spans: reconcile them. It keeps the
    name of the step that dropped a staging table, which running workflows hold in
    their history.

    The patches are stored and correct without it, so once the retries are used up it
    logs what an operator has to run and lets the backfill end."""
    try:
        _reconcile_spans()
    except Exception as exc:
        attempts = DROP_MAPPING_RETRY_POLICY.maximum_attempts
        if activity.in_activity() and activity.info().attempt < attempts:
            raise
        activity.logger.error(
            "vapi backfill: spans are not reconciled, whole-project reads stay slow; "
            "run %s by hand (run %s, shard %s): %s",
            RECONCILE_SQL,
            run_id,
            shard,
            type(exc).__name__,
        )


@activity.defn(name="vapi-backfill-reconcile-sample")
def reconcile_backfill_sample(inp: VapiBackfillInput) -> dict[str, Any]:
    """Report pending counts for operator reconciliation (no mutations): of one
    project's spans, day by day, or of every project's."""
    report: dict[str, Any] = {"source": inp.source, "project_id": inp.project_id}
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
    if not inp.project_id:
        rows = _span_rows(
            "SELECT project_id, count() AS pending FROM spans "
            f"WHERE is_deleted = 0 AND {_pending_sql()} GROUP BY project_id",
            {},
        )
        by_project = sorted(rows, key=lambda row: -int(row["pending"]))
        report["projects"] = len(by_project)
        report["spans_pending"] = sum(int(row["pending"]) for row in by_project)
        report["by_project"] = [
            {"project_id": str(row["project_id"]), "spans_pending": int(row["pending"])}
            for row in by_project
        ]
        return report
    report["spans_pending"] = sum(
        int(row["pending"])
        for day in _project_days(inp.project_id)
        for row in _span_rows(
            "SELECT count() AS pending FROM spans "
            "WHERE project_id = {project:String} AND is_deleted = 0 "
            "AND start_ns >= {day_start:Int64} AND start_ns < {day_end:Int64} "
            f"AND {_pending_sql()}",
            {
                "project": inp.project_id,
                "day_start": day * _DAY_NS,
                "day_end": (day + 1) * _DAY_NS,
            },
        )
    )
    return report


@workflow.defn(name="VapiMinimalBackfillWorkflow")
class VapiMinimalBackfillWorkflow:
    def __init__(self) -> None:
        self.paused = False
        self.cancelled = False
        self.mapping_dropped = False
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

    async def _cleanup(self, inp: VapiBackfillInput) -> None:
        if inp.source == "observability" and not inp.dry_run:
            await workflow.execute_activity(
                drop_observability_mapping,
                args=[inp.run_id, inp.shard],
                task_queue="backfill",
                start_to_close_timeout=timedelta(minutes=30),
                # Bounded: with Temporal's default (unlimited) retries, a step that
                # keeps failing would keep the run Running forever instead of
                # ending with its own error.
                retry_policy=DROP_MAPPING_RETRY_POLICY,
            )
        self.mapping_dropped = True

    @workflow.run
    async def run(self, inp: VapiBackfillInput) -> VapiBackfillResult:
        if inp.source not in {"simulation", "observability"}:
            raise ValueError("invalid source")
        try:
            return await self._run_batches(inp)
        except workflow.ContinueAsNewError:
            raise
        except BaseException:
            # A run that ends early takes the closing step too, as it did when
            # that step dropped a staging table: its history must not change.
            if not self.mapping_dropped:
                try:
                    await self._cleanup(inp)
                except Exception:  # noqa: BLE001 - keep the original failure
                    workflow.logger.warning(
                        "vapi backfill: the closing step failed",
                        extra={"run_id": inp.run_id, "shard": inp.shard},
                    )
            raise

    async def _run_batches(self, inp: VapiBackfillInput) -> VapiBackfillResult:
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
                await self._cleanup(state)
                return VapiBackfillResult(
                    processed=state.processed,
                    changed=state.changed,
                    skipped=state.skipped,
                    fatal=state.fatal,
                    errors=state.errors,
                    cursor_time=state.cursor_time,
                    cursor_id=state.cursor_id,
                    cursor_trace_id=state.cursor_trace_id,
                    ch_scan_phase=state.ch_scan_phase,
                    cursor_day=state.cursor_day,
                    ce_cursor_time=state.ce_cursor_time,
                    ce_cursor_id=state.ce_cursor_id,
                    snap_cursor_time=state.snap_cursor_time,
                    snap_cursor_id=state.snap_cursor_id,
                )
            batch_options: dict[str, Any] = {
                "task_queue": "backfill",
                "start_to_close_timeout": timedelta(minutes=20),
                "heartbeat_timeout": timedelta(minutes=2),
                "retry_policy": RetryPolicy(
                    initial_interval=timedelta(seconds=2),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(minutes=2),
                    maximum_attempts=5,
                ),
            }
            started_at = workflow.now()
            # Name each activity at its call so the worker registry can read it.
            if state.source == "simulation":
                batch = await workflow.execute_activity(
                    vapi_simulation_backfill_batch, state, **batch_options
                )
            else:
                batch = await workflow.execute_activity(
                    vapi_observability_backfill_batch, state, **batch_options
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
                await self._cleanup(state)
                if state.proof_gate and (
                    totals["processed"] != state.proof_gate or totals["fatal"] > 0
                ):
                    raise RuntimeError(
                        f"Proof gate failed: expected {state.proof_gate} rows, "
                        f"processed={totals['processed']}, fatal={totals['fatal']}"
                    )
                return VapiBackfillResult(
                    **totals,
                    cursor_time=batch.cursor_time,
                    cursor_id=batch.cursor_id,
                    cursor_trace_id=batch.cursor_trace_id,
                    ch_scan_phase=batch.ch_scan_phase,
                    cursor_day=batch.cursor_day,
                    ce_cursor_time=batch.ce_cursor_time,
                    ce_cursor_id=batch.ce_cursor_id,
                    snap_cursor_time=batch.snap_cursor_time,
                    snap_cursor_id=batch.snap_cursor_id,
                    errors=errors,
                )
            fatal_breach = batch.processed > 0 and batch.fatal / batch.processed > 0.05
            throughput_breach = (
                state.min_records_per_second > 0
                and elapsed >= 60
                and batch.processed / elapsed < state.min_records_per_second * 0.5
            )
            state = VapiBackfillInput(
                **{
                    **state.__dict__,
                    **totals,
                    "errors": errors,
                    "cursor_time": batch.cursor_time,
                    "cursor_id": batch.cursor_id,
                    "cursor_trace_id": batch.cursor_trace_id,
                    "ch_scan_phase": batch.ch_scan_phase,
                    "cursor_day": batch.cursor_day,
                    "ce_cursor_time": batch.ce_cursor_time,
                    "ce_cursor_id": batch.ce_cursor_id,
                    "snap_cursor_time": batch.snap_cursor_time,
                    "snap_cursor_id": batch.snap_cursor_id,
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
                    await self._cleanup(state)
                    return VapiBackfillResult(
                        **totals,
                        errors=errors,
                        cursor_time=state.cursor_time,
                        cursor_id=state.cursor_id,
                        cursor_trace_id=state.cursor_trace_id,
                        ch_scan_phase=state.ch_scan_phase,
                        cursor_day=state.cursor_day,
                        ce_cursor_time=state.ce_cursor_time,
                        ce_cursor_id=state.ce_cursor_id,
                        snap_cursor_time=state.snap_cursor_time,
                        snap_cursor_id=state.snap_cursor_id,
                    )
            if self.paused or self.cancelled:
                await workflow.wait_condition(lambda: not self.paused or self.cancelled)
                if self._cancel_requested():
                    await self._cleanup(state)
                    return VapiBackfillResult(
                        **totals,
                        errors=errors,
                        cursor_time=state.cursor_time,
                        cursor_id=state.cursor_id,
                        cursor_trace_id=state.cursor_trace_id,
                        ch_scan_phase=state.ch_scan_phase,
                        cursor_day=state.cursor_day,
                        ce_cursor_time=state.ce_cursor_time,
                        ce_cursor_id=state.ce_cursor_id,
                        snap_cursor_time=state.snap_cursor_time,
                        snap_cursor_id=state.snap_cursor_id,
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
        vapi_observability_backfill_batch,
        drop_observability_mapping,
        reconcile_backfill_sample,
    ]
