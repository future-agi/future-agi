from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
import tempfile
import threading
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, BinaryIO, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.db import IntegrityError, OperationalError, connections, transaction
from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from minio.error import S3Error
from urllib3.response import BaseHTTPResponse

from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    EVIDENCE_ARTIFACT_KINDS,
    HARNESS_SUB_GOAL_REASON_MAX_LENGTH,
    SCENARIO_FAILURE_CODES,
    SCENARIO_KEY,
    TRIAL_STATE_KEY,
    blocked_hosts_from,
    egress_blocked_message,
    protected_evidence_bytes,
)
from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallTranscript,
    HarnessSuiteValidation,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessReceipt,
    HostedHarnessScenario,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.services.call_provider import record_harness_target
from simulate.services.call_transcripts import SpokenTurn, store_transcript
from simulate.services.harness_storage import (
    TRIAL_MEDIA_PREFIX,
    presigned_private_url,
)
from simulate.services.harness_workers import attempt_reset, reset_token
from simulate.services.hosted_harness import (
    HostedHarnessError,
    _resolve_scenario_modality,
    accepts_late_run_ending,
    attempt_displaced,
    canonical_digest,
    canonical_json_bytes,
    settle_late_run_delivery,
    update_execution_counts,
)
from simulate.services.hosted_harness_validation import (
    jsonb_keys_storable,
    receipt_call_times,
    storable_jsonb_strings,
    validate_jsonb_strings,
)
from simulate.services.public_benchmark_runtime.grading import (
    _sanitize_verdict_value,
    sanitize_benchmark_verdict_payload,
)
from simulate.services.tool_call_ownership import filter_tool_calls_for_call
from simulate.tasks.alk_sim import dispatch_worker_read
from simulate.types import CallCallActors, is_worker_subject
from simulate.utils.chat_timeline import (
    ALK_REPORTED_DURATION_MS,
    project_tool_times,
    wall_window_ms,
)
from simulate.utils.processing_outcomes import (
    HARNESS_VERDICT_WITHHELD_KEY,
    SILENT_AGENT_SKIP_REASON,
    is_harness_verdict_withheld,
    is_silent_agent_skip,
    set_processing_skip_metadata,
)
from simulate.utils.test_execution_utils import is_fix_check_run
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.temporal.common.db_limits import local_limits
from tfc.utils.private_storage import (
    get_private_object,
    put_private_object,
    remove_private_object,
    stat_private_object,
)
from tfc.utils.storage_client import (
    DEFAULT_PRESIGN_EXPIRY,
    PRIVATE_PREFIXES,
    get_object_url,
    get_storage_client,
)

logger = logging.getLogger(__name__)

# The actor limits a trial reports (agent-learning-kit's actor `Limits`); anything else the sandbox sends is dropped.
_ACTOR_LIMIT_KEYS = (
    "max_active",
    "caller_takes_back_after_turns",
    "actor_seconds_per_call",
    "max_messages",
    "live_turns_per_actor",
    "live_turns_per_trial",
    "model",
)


def _actor_limits(limits: dict) -> dict:
    """The known actor limits, each a number, a short model name or unset."""
    kept: dict[str, Any] = {}
    for key in _ACTOR_LIMIT_KEYS:
        value = limits.get(key)
        if value is None or (
            isinstance(value, (int, float)) and not isinstance(value, bool)
        ):
            kept[key] = value
        elif isinstance(value, str) and len(value) <= 120:
            kept[key] = value
    return {key: value for key, value in kept.items() if key in limits}


_EVENT_TYPES = {
    "stage_changed",
    "parallelism_degraded",
    "baseline_frozen",
    "baseline_inputs_changed",
    "world_unhealthy",
    "scenario_started",
    "scenario_retried",
    "call_connected",
    "log",
    "terminal",
}
# Closed parallelism-degrade enum, exactly C4 §2's FIVE members (v1.3, FROZEN).
# ``port_not_consumable`` is deliberately NOT here — it is a TERMINAL JOB FAILURE
# (decision D28 / C1 v1.3 §4), surfaced via failure.code, never a degrade event.
_DEGRADE_REASONS = {
    "resource_limited",
    "literal_local_endpoint",
    "world_start_failed",
    "fixed_port",
    "conformance_gate_failed",
}
_TERMINAL_STAGES = {"completed", "failed", "canceled"}
_NEUTRAL_RECEIPT_STATUSES = frozenset({"completed", "pending_grade", "pending_grading"})
_TRIAL_FAILURE_COPY = {
    "agent_exited_before_ready": "The agent stopped before it was ready.",
}
# Trial endings said in the customer copy registry's own words, as the call's error message says them.
_REGISTRY_TRIAL_FAILURES = frozenset(
    {"target_agent_stalled", "vapi_target_id_unavailable"}
)


def format_check_broken_message(failure: Mapping[str, Any] | None) -> str | None:
    """User-facing grading error when a scenario's sub-goal check itself is broken."""
    if not isinstance(failure, Mapping) or failure.get("code") != "check_broken":
        return None
    detail = str(failure.get("message") or "").strip()
    if detail:
        return f"This scenario can't be graded: {detail}. Fix the scenario's sub-goals."
    return "This scenario can't be graded. Fix the scenario's sub-goals."


def _truncate_sub_goal_reason(value: str) -> str:
    if len(value) <= HARNESS_SUB_GOAL_REASON_MAX_LENGTH:
        return value
    return value[:HARNESS_SUB_GOAL_REASON_MAX_LENGTH].rstrip()


def _normalized_receipt_for_storage(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize known failure domains at ingest so stored receipts never blame the simulator for broken checks."""
    result = body
    failure = result.get("failure")
    if (
        isinstance(failure, dict)
        and failure.get("code") == "check_broken"
        and failure.get("domain") != "grading"
    ):
        result = {**result, "failure": {**failure, "domain": "grading"}}
    sub_goals = result.get("sub_goals")
    if isinstance(sub_goals, list):
        normalized_goals = []
        changed = False
        for goal in sub_goals:
            if (
                isinstance(goal, dict)
                and isinstance(goal.get("reason"), str)
                and len(goal["reason"]) > HARNESS_SUB_GOAL_REASON_MAX_LENGTH
            ):
                normalized_goals.append(
                    {**goal, "reason": _truncate_sub_goal_reason(goal["reason"])}
                )
                changed = True
            else:
                normalized_goals.append(goal)
        if changed:
            result = {**result, "sub_goals": normalized_goals}
    return result


_ARTIFACT_KINDS = {
    "recording_combined",
    "recording_stereo",
    "recording_customer",
    "recording_assistant",
    "recording_video",
    "visual_timeline",
    "screenshot",
    "cua_guards",
    "rlds_trajectory",
    "transcript",
    "tool_trace",
    # The world's records at a trial's end with its action log, kept so a fixed check can grade it again.
    "world_state",
    # Visual media from browser/desktop trials (screenshots & replay videos). Kept under a
    # private storage prefix and served only via short-lived presigned URLs.
    "video",
    "result",
    "build",
    "trace",
    "log",
    "other",
}
_ALLOWED_ARTIFACTS = {
    "metadata-only": {"build", "result", "log"},
    "traces": {
        "build",
        "result",
        "log",
        "trace",
        "tool_trace",
        "transcript",
        "world_state",
    },
    "traces-and-recordings": _ARTIFACT_KINDS - {"other"},
    "full": _ARTIFACT_KINDS,
}
_GAP_TIMEOUT = timedelta(seconds=60)


_AUDIO_RECORDING_ARTIFACT_KINDS = {
    "recording_combined",
    "recording_stereo",
    "recording_customer",
    "recording_assistant",
}
_VISUAL_ARTIFACT_KINDS = (
    "recording_video",
    "video",
    "visual_timeline",
    "cua_guards",
    "rlds_trajectory",
    "screenshot",
)
_RECORDING_ARTIFACT_KINDS = _AUDIO_RECORDING_ARTIFACT_KINDS | {"recording_video"}
_PRIVATE_MEDIA_ARTIFACT_KINDS = frozenset(
    {
        "screenshot",
        "video",
        "recording_video",
        "visual_timeline",
        "cua_guards",
        "rlds_trajectory",
    }
)


def artifact_read_url(
    object_key: str, *, expires: timedelta = DEFAULT_PRESIGN_EXPIRY
) -> str:
    """Return a browser-reachable read URL for a stored harness artifact.

    Objects under ``PRIVATE_PREFIXES`` (such as trial screenshots and replay videos)
    receive a short-lived presigned URL instead of a permanent unsigned object URL.
    """
    if object_key.startswith(PRIVATE_PREFIXES):
        return presigned_private_url(object_key, expires=expires)
    return get_object_url(UPLOAD_BUCKET_NAME, object_key)


def _normalized_artifact_content_type(
    *, kind: str, supplied: str, header: bytes
) -> str:
    """Correct provably-wrong recording MIME types before object storage.

    The hosted channel historically defaulted every recording to MP4 while
    LiveKit call artifacts were RIFF/WAVE.  Object storage preserves the
    supplied MIME type, so browsers later refused to decode the recording.
    Only normalize recognizable media signatures; otherwise retain the
    sender-provided value for forward compatibility.
    """
    if kind == "screenshot":
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return "image/webp"
        if header.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        raise HostedHarnessError(
            "invalid_screenshot_type",
            "screenshot artifacts must be PNG, WebP, or JPEG raster images",
            status_code=422,
        )
    if kind in ("visual_timeline", "cua_guards"):
        return "application/json"
    if kind == "rlds_trajectory":
        if header.startswith(b"PAR1") or "parquet" in supplied.lower():
            return "application/vnd.apache.parquet"
        return "application/x-ndjson"
    if kind not in _RECORDING_ARTIFACT_KINDS:
        return supplied
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "audio/wav"
    if header.startswith(b"OggS") and b"OpusHead" in header[:64]:
        return "audio/opus"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm" if kind == "recording_video" else "audio/webm"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "video/mp4"
    return supplied


def _signal_terminal_best_effort(job_id: str, attempt_id: str) -> None:
    from simulate.temporal.client import signal_hosted_harness_terminal

    try:
        signal_hosted_harness_terminal(job_id, attempt_id=attempt_id)
    except Exception:  # noqa: BLE001 - wake signal is fail-open; fallback poll reconciles DB
        logger.warning(
            "hosted harness terminal wake signal failed job=%s attempt=%s",
            job_id,
            attempt_id,
            exc_info=True,
        )


DEFAULT_INGESTION_LOCK_TIMEOUT_MS = 2000
DEFAULT_INGESTION_STATEMENT_TIMEOUT_MS = 15000
DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS = 2
DEFAULT_INGESTION_BUSY_RETRY_AFTER_JITTER_SECONDS = 2
DEFAULT_INGESTION_STATEMENT_TIMEOUT_MAX_RETRIES = 3
_STATEMENT_TIMEOUT_WINDOW_SECONDS = 300.0
_STATEMENT_TIMEOUT_TRACKER_LOCK = threading.Lock()
_STATEMENT_TIMEOUT_HITS: dict[tuple[str, str, str], list[float]] = {}
_LOCK_OR_TIMEOUT_SQLSTATES = frozenset({"55P03", "57014"})
_LOCK_OR_TIMEOUT_CLASS_NAMES = frozenset({"LockNotAvailable", "QueryCanceled"})
_LOCK_OR_TIMEOUT_MESSAGES = (
    "lock timeout",
    "canceling statement due to lock timeout",
    "canceling statement due to statement timeout",
    "could not obtain lock",
)
_PREFETCH_READ_ARTIFACT_KINDS = (
    "transcript",
    "tool_trace",
    "visual_timeline",
    "cua_guards",
)
_PREFETCH_SCENARIO_ARTIFACT_KINDS = (
    "tool_trace",
    "visual_timeline",
    "cua_guards",
)


def _ingestion_lock_timeout_ms() -> int:
    return max(
        0,
        int(
            getattr(
                settings,
                "HOSTED_HARNESS_INGESTION_LOCK_TIMEOUT_MS",
                DEFAULT_INGESTION_LOCK_TIMEOUT_MS,
            )
        ),
    )


def _ingestion_statement_timeout_ms() -> int:
    return max(
        0,
        int(
            getattr(
                settings,
                "HOSTED_HARNESS_INGESTION_STATEMENT_TIMEOUT_MS",
                DEFAULT_INGESTION_STATEMENT_TIMEOUT_MS,
            )
        ),
    )


def _ingestion_busy_retry_after_seconds() -> int:
    base = max(
        1,
        int(
            getattr(
                settings,
                "HOSTED_HARNESS_INGESTION_RETRY_AFTER_SECONDS",
                DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS,
            )
        ),
    )
    jitter = max(
        0,
        int(
            getattr(
                settings,
                "HOSTED_HARNESS_INGESTION_RETRY_AFTER_JITTER_SECONDS",
                DEFAULT_INGESTION_BUSY_RETRY_AFTER_JITTER_SECONDS,
            )
        ),
    )
    if jitter <= 0:
        return base
    return base + random.randint(0, jitter)


def _ingestion_statement_timeout_max_retries() -> int:
    return max(
        1,
        int(
            getattr(
                settings,
                "HOSTED_HARNESS_INGESTION_STATEMENT_TIMEOUT_MAX_RETRIES",
                DEFAULT_INGESTION_STATEMENT_TIMEOUT_MAX_RETRIES,
            )
        ),
    )


def _reset_statement_timeout_tracker() -> None:
    with _STATEMENT_TIMEOUT_TRACKER_LOCK:
        _STATEMENT_TIMEOUT_HITS.clear()


def is_ingestion_statement_timeout_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        sqlstate = getattr(cur, "sqlstate", None) or getattr(cur, "pgcode", None)
        if sqlstate == "57014":
            return True
        if type(cur).__name__ == "QueryCanceled":
            return True
        if "statement timeout" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _record_statement_timeout_hit(
    kind: str, attempt_id: Any, scenario_key: str | None
) -> int:
    key = (str(kind or ""), str(attempt_id or ""), str(scenario_key or ""))
    now = time.monotonic()
    cutoff = now - _STATEMENT_TIMEOUT_WINDOW_SECONDS
    with _STATEMENT_TIMEOUT_TRACKER_LOCK:
        if len(_STATEMENT_TIMEOUT_HITS) > 2048:
            for tracked_key in list(_STATEMENT_TIMEOUT_HITS):
                kept = [
                    ts for ts in _STATEMENT_TIMEOUT_HITS[tracked_key] if ts >= cutoff
                ]
                if kept:
                    _STATEMENT_TIMEOUT_HITS[tracked_key] = kept
                else:
                    del _STATEMENT_TIMEOUT_HITS[tracked_key]
        hits = [ts for ts in _STATEMENT_TIMEOUT_HITS.get(key, ()) if ts >= cutoff]
        hits.append(now)
        _STATEMENT_TIMEOUT_HITS[key] = hits
        return len(hits)


def is_ingestion_lock_timeout_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        sqlstate = getattr(cur, "sqlstate", None) or getattr(cur, "pgcode", None)
        if sqlstate in _LOCK_OR_TIMEOUT_SQLSTATES:
            return True
        if type(cur).__name__ in _LOCK_OR_TIMEOUT_CLASS_NAMES:
            return True
        msg = str(cur).lower()
        if any(marker in msg for marker in _LOCK_OR_TIMEOUT_MESSAGES):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def ingestion_busy_error() -> HostedHarnessError:
    return HostedHarnessError(
        "ingestion_busy",
        "Platform is busy processing this attempt; retry shortly.",
        status_code=503,
        retryable=True,
        details={"retry_after": _ingestion_busy_retry_after_seconds()},
    )


def _ingestion_statement_timeout_capped_error() -> HostedHarnessError:
    return HostedHarnessError(
        "ingestion_statement_timeout",
        "Ingestion repeatedly exceeded the database statement timeout.",
        status_code=503,
        retryable=True,
        details={"retry_after": _ingestion_busy_retry_after_seconds()},
    )


_DEFAULT_LOCAL_LIMITS = local_limits


@contextmanager
def _bounded_ingestion_transaction(
    *, kind: str = "", attempt_id: Any = None, scenario_key: str | None = None
):
    try:
        with transaction.atomic():
            if (
                local_limits is not _DEFAULT_LOCAL_LIMITS
                or connections["default"].in_atomic_block
            ):
                with local_limits(
                    statement_ms=_ingestion_statement_timeout_ms(),
                    lock_ms=_ingestion_lock_timeout_ms(),
                ):
                    yield
            else:
                yield
    except OperationalError as exc:
        if is_ingestion_statement_timeout_error(exc):
            hits = _record_statement_timeout_hit(kind, attempt_id, scenario_key)
            max_retries = _ingestion_statement_timeout_max_retries()
            if hits >= max_retries:
                logger.error(
                    "hosted harness ingestion statement timeout retry cap exceeded "
                    "kind=%s attempt=%s scenario=%s hits=%d max_retries=%d",
                    kind,
                    attempt_id,
                    scenario_key,
                    hits,
                    max_retries,
                )
                raise _ingestion_statement_timeout_capped_error() from exc
            logger.warning(
                "hosted harness ingestion statement timeout "
                "kind=%s attempt=%s scenario=%s hits=%d/%d",
                kind,
                attempt_id,
                scenario_key,
                hits,
                max_retries,
            )
            raise ingestion_busy_error() from exc
        if is_ingestion_lock_timeout_error(exc):
            raise ingestion_busy_error() from exc
        raise


def _get_artifact_object(object_key: str, client: Any = None) -> BaseHTTPResponse:
    """Open a stored artifact: private prefixes from the private bucket (with the
    upload-bucket fallback), everything else from the upload bucket."""
    storage = client if client is not None else get_storage_client()
    if object_key.startswith(PRIVATE_PREFIXES):
        return get_private_object(object_key, client=storage)
    response: BaseHTTPResponse = storage.get_object(UPLOAD_BUCKET_NAME, object_key)
    return response


def _put_artifact_object(
    object_key: str,
    data: Any,
    size: int,
    *,
    content_type: str,
    client: Any = None,
) -> None:
    """Write a stored artifact to the bucket its prefix belongs to."""
    storage = client if client is not None else get_storage_client()
    if object_key.startswith(PRIVATE_PREFIXES):
        put_private_object(
            object_key, data, size, content_type=content_type, client=storage
        )
        return
    storage.put_object(
        bucket_name=UPLOAD_BUCKET_NAME,
        object_name=object_key,
        data=cast(BinaryIO, data),
        length=size,
        content_type=content_type,
    )


def _remove_artifact_object(object_key: str, client: Any = None) -> None:
    """Remove a stored artifact from the bucket its prefix belongs to."""
    storage = client if client is not None else get_storage_client()
    if object_key.startswith(PRIVATE_PREFIXES):
        remove_private_object(object_key, client=storage)
        return
    storage.remove_object(UPLOAD_BUCKET_NAME, object_key)


def _read_storage_object_bytes(object_key: str) -> bytes:
    response = None
    try:
        response = _get_artifact_object(object_key)
        return response.read()
    finally:
        if response is not None:
            try:
                response.close()
                response.release_conn()
            except Exception:  # noqa: BLE001 - best-effort response cleanup
                logger.debug(
                    "failed closing hosted artifact response for %s",
                    object_key,
                    exc_info=True,
                )


def _prefetch_receipt_artifact_bytes(
    attempt: HostedHarnessAttempt,
    body: dict[str, Any],
    *,
    recovered_artifact_ids: list[str] | None = None,
) -> dict[str, bytes]:
    call_data = body.get("call")
    if not isinstance(call_data, dict):
        return {}
    job_id = attempt.job_id
    scenario_key = str(body.get("scenario_key") or "")
    digests: list[str] = []
    transcript_id = call_data.get("transcript_artifact")
    if transcript_id:
        digests.append(str(transcript_id).removeprefix("sha256:"))
    for item in recovered_artifact_ids or ():
        digests.append(str(item).removeprefix("sha256:"))

    rows: list[tuple[str, str]] = []
    if digests:
        rows.extend(
            HostedHarnessArtifact.no_workspace_objects.filter(
                job_id=job_id,
                sha256__in=digests,
                kind__in=_PREFETCH_READ_ARTIFACT_KINDS,
            ).values_list("object_key", "kind")
        )
    if scenario_key:
        job_ref = getattr(attempt, "job", None)
        attempt_id_val = body.get("attempt_id")
        rerun_start = (
            _rerun_started_at(job_ref, attempt_id_val) if job_ref is not None else None
        )
        manifest_artifact = None
        manifest_present = False
        if job_ref is not None and attempt_id_val is not None:
            manifest_artifact, manifest_present = manifest_tool_trace_artifact(
                job_ref, scenario_key, attempt_id=attempt_id_val
            )
            if manifest_artifact is not None and manifest_artifact.object_key:
                rows.append((manifest_artifact.object_key, "tool_trace"))
        own_tool_trace_found = False
        for kind in _PREFETCH_SCENARIO_ARTIFACT_KINDS:
            if kind == "tool_trace" and manifest_artifact is not None:
                continue
            qs = HostedHarnessArtifact.no_workspace_objects.filter(
                job_id=job_id,
                scenario_key=scenario_key,
                kind=kind,
            )
            if kind == "tool_trace" and rerun_start is not None:
                qs = qs.filter(created_at__gte=rerun_start)
            newest_key = (
                qs.order_by("-created_at", "-id")
                .values_list("object_key", flat=True)
                .first()
            )
            if newest_key:
                rows.append((newest_key, kind))
                if kind == "tool_trace":
                    own_tool_trace_found = True
        if manifest_artifact is None and not own_tool_trace_found:
            if job_ref is not None and not manifest_present and attempt_id_val is None:
                manifest_artifact, manifest_present = manifest_tool_trace_artifact(
                    job_ref, scenario_key
                )
                if manifest_artifact is not None and manifest_artifact.object_key:
                    rows.append((manifest_artifact.object_key, "tool_trace"))
            if manifest_artifact is None and not manifest_present:
                sibling_qs = HostedHarnessArtifact.no_workspace_objects.filter(
                    job_id=job_id,
                    kind="tool_trace",
                    size__gt=0,
                )
                if rerun_start is not None:
                    sibling_qs = sibling_qs.filter(created_at__gte=rerun_start)
                for sibling_key in sibling_qs.order_by(
                    "-created_at", "-id"
                ).values_list("object_key", flat=True)[
                    :MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS
                ]:
                    if sibling_key:
                        rows.append((sibling_key, "tool_trace"))

    prefetched: dict[str, bytes] = {}
    for object_key, kind in rows:
        if not object_key or object_key in prefetched:
            continue
        try:
            prefetched[object_key] = _read_storage_object_bytes(object_key)
        except Exception:  # noqa: BLE001 - let the locked path preserve exact error handling
            logger.debug(
                "prefetch skipped for hosted %s artifact %s",
                kind,
                object_key,
                exc_info=True,
            )
    return prefetched


def ingest_event_batch(
    attempt: HostedHarnessAttempt, events: list[dict[str, Any]]
) -> dict[str, Any]:
    # Validate the entire raw batch before digest encoding or any event, watermark
    # or heartbeat write, matching the conversation event channel. Payload text is
    # the exception: one NUL, such as in an agent's crash output, must not refuse
    # the batch, so it is checked per event and stored cleaned (_store_event).
    validate_jsonb_strings(
        [
            {**event, "payload": storable_jsonb_strings(event.get("payload"))}
            for event in events
        ],
        field="events",
    )
    rejected: list[dict[str, Any]] = []
    with _bounded_ingestion_transaction(kind="event_batch", attempt_id=attempt.id):
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .defer("job__payload")
            .get(id=attempt.id)
        )
        _assert_current_attempt(attempt)
        was_terminal = attempt.terminal_event_received
        attribution_verdict = None
        attr_fields: list[str] = []
        batch_ctx = _prefetch_event_batch_context(attempt, events)
        for event in events:
            rejection = _validate_event(attempt, event, batch_ctx=batch_ctx)
            if rejection:
                rejected.append(rejection)
            stored_verdict, stored_attr_fields = _store_event(
                attempt, event, rejection, batch_ctx=batch_ctx
            )
            if stored_verdict is not None:
                attribution_verdict = stored_verdict
                attr_fields = stored_attr_fields
        _flush_event_batch_context(attempt, batch_ctx)
        _advance_event_watermark(attempt)
        attempt.heartbeat_at = timezone.now()
        attempt.save(
            update_fields=[
                "event_watermark",
                "gap_started_at",
                "released_event_gaps",
                "heartbeat_at",
                "terminal_stage",
                "terminal_reason",
                "terminal_failure",
                "terminal_event_received",
                "state",
                "updated_at",
                *attr_fields,
            ]
        )
        if not was_terminal and attempt.terminal_event_received:
            transaction.on_commit(
                partial(
                    _signal_terminal_best_effort,
                    str(attempt.job_id),
                    str(attempt.id),
                ),
                robust=True,
            )
        if attribution_verdict is not None:
            from simulate.services.hosted_harness_gateway import (
                _emit_attribution_side_effects,
            )

            _emit_attribution_side_effects(attempt, attribution_verdict, exit_code=None)
        return {
            "acked_through_sequence": attempt.event_watermark,
            "rejected": rejected,
        }


def _receipt_needs_modality_repair(allocation: Any, body: dict[str, Any]) -> bool:
    call = getattr(allocation, "call_execution", None)
    if call is None:
        return False
    return bool(
        call.simulation_call_type != _resolve_scenario_modality(allocation.job, body)
    )


def _unlocked_allocation_for_scenario(
    attempt: HostedHarnessAttempt, scenario_key: str
) -> HostedHarnessExecution | HostedHarnessScenario | None:
    if not scenario_key or getattr(attempt, "job", None) is None:
        return None
    allocation: HostedHarnessExecution | HostedHarnessScenario | None = (
        HostedHarnessExecution.no_workspace_objects.select_related(
            "call_execution", "job"
        )
        .filter(job_id=attempt.job_id, execution_key=scenario_key)
        .first()
    )
    if allocation is None:
        allocation = (
            HostedHarnessScenario.no_workspace_objects.select_related(
                "call_execution", "job"
            )
            .filter(job_id=attempt.job_id, scenario_key=scenario_key)
            .first()
        )
    return allocation


def _stored_recovered_artifact_ids(
    allocation: Any, receipt_digest: str | None
) -> list[str]:
    """Return previously linked recovered artifact IDs that apply to this receipt."""
    call = getattr(allocation, "call_execution", None)
    if call is None:
        return []
    metadata = getattr(call, "call_metadata", None)
    if not isinstance(metadata, dict):
        return []
    if receipt_digest is not None:
        previous_receipt = metadata.get("hosted_harness_receipt")
        if (
            not isinstance(previous_receipt, dict)
            or previous_receipt.get("digest") != receipt_digest
        ):
            return []
    raw_ids = metadata.get("hosted_harness_recovered_artifact_ids")
    if not isinstance(raw_ids, (list, tuple)):
        return []
    return [str(item) for item in raw_ids if item]


def _merge_recovered_artifact_ids(
    existing_ids: list[str], extra_ids: list[str] | None
) -> list[str]:
    merged = list(existing_ids)
    seen = {str(item).removeprefix("sha256:") for item in merged}
    for item in extra_ids or ():
        digest = str(item).removeprefix("sha256:")
        if digest not in seen:
            merged.append(str(item))
            seen.add(digest)
    return merged


def _unlocked_receipt_needs_modality_repair(
    attempt: HostedHarnessAttempt, body: dict[str, Any]
) -> bool:
    """Check before locking whether a same-digest redelivery needs modality repair."""
    allocation = _unlocked_allocation_for_scenario(
        attempt, str(body.get("scenario_key") or "")
    )
    if allocation is None:
        return False
    return _receipt_needs_modality_repair(allocation, body)


def _receipt_needs_recovered_media(
    allocation: Any, recovered_artifact_ids: list[str] | None
) -> bool:
    """Offline replay recovered files this call's projection has not linked yet."""
    if not recovered_artifact_ids:
        return False
    call = getattr(allocation, "call_execution", None)
    if call is None:
        return False
    recorded = (call.call_metadata or {}).get(
        "hosted_harness_recovered_artifact_ids"
    ) or []
    recorded_ids = {str(item).removeprefix("sha256:") for item in recorded}
    return any(
        str(item).removeprefix("sha256:") not in recorded_ids
        for item in recovered_artifact_ids
    )


def ingest_result_receipt(
    attempt: HostedHarnessAttempt,
    body: dict[str, Any],
    *,
    digest_body: dict[str, Any] | None = None,
    recovered_artifact_ids: list[str] | None = None,
    replay_usage: bool = True,
    repair_existing: bool = True,
) -> tuple[HostedHarnessReceipt, bool]:
    from simulate.services.harness_usage import replay_harness_usage

    # The guest signs the JSON object it transmits. Verify that wire object, not
    # DRF's validated representation: serializers legitimately coerce UUIDs and
    # datetimes and trim strings, which must not turn a valid signed request into
    # a digest mismatch.
    signed_body = digest_body if digest_body is not None else body
    supplied_digest = signed_body["digest"]
    canonical = {key: value for key, value in signed_body.items() if key != "digest"}
    if canonical_digest(canonical) != supplied_digest:
        raise HostedHarnessError(
            "digest_mismatch", "result receipt digest did not match", status_code=422
        )
    _assert_body_binding(attempt, body)
    # Offline spool replay bypasses DRF's datetime conversion. Reject malformed
    # call timestamps before receipt writes, while retaining the original wire body.
    if body.get("call") is not None:
        receipt_call_times(body["call"])
    _assert_current_attempt(attempt)
    unlocked_allocation = (
        _unlocked_allocation_for_scenario(attempt, str(body.get("scenario_key") or ""))
        if isinstance(body.get("call"), dict)
        and getattr(attempt, "job", None) is not None
        else None
    )
    skip_prefetch = (
        not repair_existing
        and not recovered_artifact_ids
        and HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=attempt.job_id, digest=supplied_digest
        ).exists()
        and not (
            unlocked_allocation is not None
            and _receipt_needs_modality_repair(unlocked_allocation, body)
        )
    )
    if skip_prefetch:
        prefetched_bytes = {}
    else:
        prefetch_recovered_ids = _merge_recovered_artifact_ids(
            _stored_recovered_artifact_ids(unlocked_allocation, supplied_digest),
            recovered_artifact_ids,
        )
        prefetched_bytes = _prefetch_receipt_artifact_bytes(
            attempt,
            body,
            recovered_artifact_ids=prefetch_recovered_ids or None,
        )
    with _bounded_ingestion_transaction(
        kind="result_receipt",
        attempt_id=attempt.id,
        scenario_key=body.get("scenario_key"),
    ):
        attempt = lock_current_attempt(attempt)
        execution = (
            HostedHarnessExecution.no_workspace_objects.select_related(
                "source_scenario", "call_execution"
            )
            .select_for_update(of=("self",))
            .filter(job=attempt.job, execution_key=body["scenario_key"])
            .first()
        )
        if execution is not None:
            allocation = execution
            registration = execution.source_scenario
        else:
            try:
                registration = (
                    HostedHarnessScenario.no_workspace_objects.select_related(
                        "call_execution"
                    )
                    .select_for_update(of=("self",))
                    .get(job=attempt.job, scenario_key=body["scenario_key"])
                )
            except HostedHarnessScenario.DoesNotExist as exc:
                raise HostedHarnessError(
                    "scenario_unknown",
                    "scenario execution key is not registered",
                    status_code=404,
                ) from exc
            allocation = registration
        if str(registration.scenario_id) != str(body["scenario_id"]):
            raise HostedHarnessError(
                "scenario_mismatch",
                "scenario_id does not match scenario execution",
                status_code=403,
            )
        receipt_filter = {"job": attempt.job}
        if execution is not None:
            receipt_filter["execution"] = execution
        else:
            receipt_filter["scenario"] = registration
            receipt_filter["execution__isnull"] = True
        existing = (
            HostedHarnessReceipt.no_workspace_objects.select_for_update()
            .filter(**receipt_filter)
            .first()
        )
        if existing and existing.digest == supplied_digest:
            # Same-digest receipt delivery is a cheap no-op unless repair is
            # requested, a late authoring output changed the resolved
            # contract modality after the initial projection was stored, or
            # offline replay recovered media the call has not linked yet.
            if (
                repair_existing
                or _receipt_needs_modality_repair(allocation, body)
                or _receipt_needs_recovered_media(allocation, recovered_artifact_ids)
            ):
                _assert_receipt_artifacts(attempt.job, body)
                _apply_receipt_to_call(
                    allocation,
                    body,
                    recovered_artifact_ids=recovered_artifact_ids,
                    prefetched_bytes=prefetched_bytes,
                )
                update_execution_counts(attempt.job)
            if replay_usage:
                transaction.on_commit(
                    lambda: replay_harness_usage(attempt, incremental=True)
                )
            return existing, False
        _assert_receipt_artifacts(attempt.job, body)
        if existing:
            if existing.attempt_number >= attempt.attempt_number:
                raise HostedHarnessError(
                    "receipt_conflict",
                    "a different receipt is already accepted for this scenario",
                    status_code=409,
                )
            # Keep the prior attempt's sealed receipt facts on that attempt before the
            # latest projection is reassigned.  Usage reports are immutable per attempt,
            # so dropping this snapshot would make an already-measured call disappear
            # from billing after a retry.
            previous_attempt = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
                    id=existing.attempt_id
                )
            )
            receipt_history = dict(previous_attempt.receipt_history or {})
            receipt_history.setdefault(
                body["scenario_key"],
                {
                    "status": existing.status,
                    "body": existing.body,
                    "attempt_number": existing.attempt_number,
                    "digest": existing.digest,
                },
            )
            previous_attempt.receipt_history = receipt_history
            previous_attempt.save(update_fields=["receipt_history", "updated_at"])
            # BaseModel.delete() is a soft delete, so delete-then-create still violates the
            # one-latest-receipt-per-job/scenario database constraint. Replace the older attempt
            # atomically in place instead.
            existing.attempt = attempt
            existing.attempt_number = attempt.attempt_number
            existing.digest = supplied_digest
            existing.status = body["status"]
            existing.body = _sanitize_receipt_for_storage(body)
            existing.save(
                update_fields=[
                    "attempt",
                    "attempt_number",
                    "digest",
                    "status",
                    "body",
                    "updated_at",
                ]
            )
            receipt = existing
        else:
            receipt = HostedHarnessReceipt.no_workspace_objects.create(
                job=attempt.job,
                attempt=attempt,
                scenario=registration,
                execution=execution,
                attempt_number=attempt.attempt_number,
                digest=supplied_digest,
                status=body["status"],
                body=_sanitize_receipt_for_storage(body),
            )
        _apply_receipt_to_call(
            allocation,
            body,
            recovered_artifact_ids=recovered_artifact_ids,
            prefetched_bytes=prefetched_bytes,
        )
        update_execution_counts(attempt.job)
        if attempt.cleanup_verified_at is not None:
            settle_late_run_delivery(attempt)
        if replay_usage:
            transaction.on_commit(
                lambda: replay_harness_usage(attempt, incremental=True)
            )
        job = attempt.job
    metadata = (job.payload or {}).get("metadata") or {}
    if not metadata.get("policy_routed_seen"):
        from simulate.models.hosted_harness import TaskSplit
        from simulate.services.rl_runs import (
            fail_fast_if_policy_not_routed,
            mark_policy_routed_seen,
            receipt_shows_policy_routed,
        )

        if (
            job.split == TaskSplit.TRAIN
            and "policy_endpoint" in metadata
            and receipt_shows_policy_routed(body)
        ):
            mark_policy_routed_seen(job)
        else:
            fail_fast_if_policy_not_routed(job, remember_routed=True)
    return receipt, True


def _artifact_object_exists(object_key: str) -> bool:
    try:
        if object_key.startswith(PRIVATE_PREFIXES):
            stat_private_object(object_key, client=get_storage_client())
        else:
            get_storage_client().stat_object(UPLOAD_BUCKET_NAME, object_key)
    except S3Error as exc:
        if exc.code == "NoSuchKey":
            return False
        raise
    return True


def _check_artifact_budget(
    attempt: HostedHarnessAttempt,
    job: HostedHarnessJob,
    kind: str,
    size: int,
) -> None:
    cap = job.max_artifact_bytes
    if kind not in EVIDENCE_ARTIFACT_KINDS:
        cap -= protected_evidence_bytes(cap)
    if attempt.uploaded_artifact_bytes + size > int(cap * 1.1):
        raise HostedHarnessError(
            "artifact_budget_exceeded",
            "artifact exceeds the remaining attempt upload budget",
            status_code=413,
        )


def ingest_artifact(
    attempt: HostedHarnessAttempt,
    *,
    digest: str,
    kind: str,
    size: int,
    content_type: str,
    scenario_key: str | None,
    stream: BinaryIO,
) -> tuple[HostedHarnessArtifact, bool]:
    digest = digest.lower()
    if kind not in _ARTIFACT_KINDS:
        raise HostedHarnessError(
            "artifact_kind_unknown",
            f"unsupported artifact kind: {kind}",
            status_code=422,
        )
    if size < 0:
        raise HostedHarnessError(
            "size_mismatch", "artifact size must be non-negative", status_code=422
        )
    stored: HostedHarnessArtifact | None = None
    with _bounded_ingestion_transaction(
        kind="artifact_upload_check",
        attempt_id=attempt.id,
        scenario_key=scenario_key,
    ):
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .defer("payload")
            .get(id=attempt.job_id)
        )
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .defer("job__payload")
            .get(id=attempt.id)
        )
        _assert_current_attempt(attempt)
        if kind not in _ALLOWED_ARTIFACTS[job.artifact_level]:
            raise HostedHarnessError(
                "artifact_level_forbidden",
                f"{kind} is forbidden at artifact level {job.artifact_level}",
                status_code=422,
            )
        existing = HostedHarnessArtifact.no_workspace_objects.filter(
            job=job, sha256=digest
        ).first()
        if existing:
            if existing.size != size or existing.kind != kind:
                raise HostedHarnessError(
                    "artifact_conflict",
                    "artifact digest already exists with different metadata",
                    status_code=409,
                )
            stored = existing
        else:
            _check_artifact_budget(attempt, job, kind, size)

    # Checked outside the transaction so row locks are not held over storage I/O.
    if stored is not None and _artifact_object_exists(stored.object_key):
        return stored, False

    temporary = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    actual_size = 0
    hasher = hashlib.sha256()
    while True:
        chunk = stream.read(min(1024 * 1024, size - actual_size + 1))
        if not chunk:
            break
        actual_size += len(chunk)
        if actual_size > size:
            break
        hasher.update(chunk)
        temporary.write(chunk)
    if actual_size != size:
        temporary.close()
        raise HostedHarnessError(
            "size_mismatch",
            "artifact size did not match X-Artifact-Size",
            status_code=422,
        )
    if hasher.hexdigest() != digest:
        temporary.close()
        raise HostedHarnessError(
            "digest_mismatch",
            "artifact bytes did not match URL digest",
            status_code=422,
        )
    temporary.seek(0)
    content_type = _normalized_artifact_content_type(
        kind=kind, supplied=content_type, header=temporary.read(12)
    )
    temporary.seek(0)
    prefix = (
        TRIAL_MEDIA_PREFIX if kind in _PRIVATE_MEDIA_ARTIFACT_KINDS else "alk-harness/"
    )
    object_key = f"{prefix}{attempt.job.organization_id}/{attempt.job_id}/{digest}"
    if stored is not None:
        # Restoring a missing object: keep the row's own key and type, and leave the attempt
        # and job byte accounting alone because the row was already counted when it was created.
        object_key = stored.object_key
        content_type = stored.content_type
        try:
            _put_artifact_object(object_key, temporary, size, content_type=content_type)
        finally:
            temporary.close()
        return stored, False

    # Stage under a publication-private key so refused or superseded uploads
    # never write to (or delete) the shared content-addressed key.
    staging_key = (
        f"{prefix}{attempt.job.organization_id}/{attempt.job_id}/"
        f".staging/{attempt.id}/{uuid4().hex}"
    )
    storage_client = get_storage_client()
    staged = False
    try:
        _put_artifact_object(
            staging_key,
            temporary,
            size,
            content_type=content_type,
            client=storage_client,
        )
        staged = True

        late_media_prefetched: dict[str, bytes] = {}
        if kind in _LATE_MEDIA_ARTIFACT_KINDS and scenario_key:
            uploaded_bytes: bytes | None = None
            if kind in _PREFETCH_READ_ARTIFACT_KINDS:
                temporary.seek(0)
                uploaded_bytes = temporary.read()
                temporary.seek(0)
            late_media_prefetched = _prefetch_late_media_artifact_bytes(
                attempt,
                kind=kind,
                scenario_key=scenario_key,
                digest=digest,
                object_key=object_key,
                uploaded_bytes=uploaded_bytes,
            )

        # Keep the DB transaction strictly free of storage network I/O and
        # acquire row locks in canonical HostedHarnessJob -> HostedHarnessAttempt order.
        with _bounded_ingestion_transaction(
            kind="artifact_upload_commit",
            attempt_id=attempt.id,
            scenario_key=scenario_key,
        ):
            job = (
                HostedHarnessJob.no_workspace_objects.select_for_update()
                .defer("payload")
                .get(id=attempt.job_id)
            )
            locked = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .select_related("job")
                .defer("job__payload")
                .get(id=attempt.id)
            )
            _assert_current_attempt(locked)
            try:
                with transaction.atomic():
                    artifact = HostedHarnessArtifact.no_workspace_objects.create(
                        job=job,
                        sha256=digest,
                        kind=kind,
                        size=size,
                        content_type=content_type,
                        object_key=object_key,
                        scenario_key=scenario_key,
                    )
            except IntegrityError:
                artifact = HostedHarnessArtifact.no_workspace_objects.get(
                    job=job, sha256=digest
                )
                _attach_late_media_artifact(
                    locked, job, artifact, prefetched_bytes=late_media_prefetched
                )
                return artifact, False
            # The first budget check is only an early rejection. Other scenario uploads can finish
            # while this artifact is being streamed to object storage, so repeat the decision while
            # holding the job and attempt row locks immediately before accounting bytes. Raise
            # inside the atomic block so the artifact row is rolled back and never left dangling
            # on budget overflow.
            _check_artifact_budget(locked, job, kind, size)
            locked.uploaded_artifact_bytes += size
            locked.save(update_fields=["uploaded_artifact_bytes", "updated_at"])
            job.uploaded_artifact_bytes += size
            job.save(update_fields=["uploaded_artifact_bytes", "updated_at"])
            _attach_late_media_artifact(
                locked, job, artifact, prefetched_bytes=late_media_prefetched
            )

        # Promote outside the DB transaction so no row locks are held across
        # object-storage network I/O. Compensate the DB row/counters if the
        # final write fails.
        try:
            temporary.seek(0)
            _put_artifact_object(
                object_key,
                temporary,
                size,
                content_type=content_type,
                client=storage_client,
            )
        except Exception:
            with transaction.atomic():
                comp_job = (
                    HostedHarnessJob.no_workspace_objects.select_for_update()
                    .defer("payload")
                    .get(id=attempt.job_id)
                )
                comp_attempt = (
                    HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
                        id=attempt.id
                    )
                )
                deleted_count, _ = HostedHarnessArtifact.no_workspace_objects.filter(
                    id=artifact.id
                ).delete()
                if deleted_count:
                    comp_attempt.uploaded_artifact_bytes = max(
                        0, comp_attempt.uploaded_artifact_bytes - size
                    )
                    comp_attempt.save(
                        update_fields=["uploaded_artifact_bytes", "updated_at"]
                    )
                    comp_job.uploaded_artifact_bytes = max(
                        0, comp_job.uploaded_artifact_bytes - size
                    )
                    comp_job.save(
                        update_fields=["uploaded_artifact_bytes", "updated_at"]
                    )
            raise
        return artifact, True
    finally:
        temporary.close()
        if staged:
            try:
                _remove_artifact_object(staging_key, client=storage_client)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "failed to remove staged harness artifact", exc_info=True
                )


def ingest_manifest(
    attempt: HostedHarnessAttempt,
    body: dict[str, Any],
    *,
    digest_body: dict[str, Any] | None = None,
) -> tuple[HostedHarnessManifest, bool]:
    # As with result receipts, integrity covers the exact parsed wire JSON. The
    # validated body remains authoritative for binding, persistence, and state
    # transitions after integrity has been established.
    signed_body = digest_body if digest_body is not None else body
    supplied_digest = signed_body["digest"]
    canonical = {key: value for key, value in signed_body.items() if key != "digest"}
    if canonical_digest(canonical) != supplied_digest:
        raise HostedHarnessError(
            "digest_mismatch", "manifest digest did not match", status_code=422
        )
    _assert_body_binding(attempt, body)
    with _bounded_ingestion_transaction(kind="manifest", attempt_id=attempt.id):
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .defer("job__payload")
            .get(id=attempt.id)
        )
        _assert_current_attempt(attempt)
        if not attempt.terminal_event_received:
            raise HostedHarnessError(
                "terminal_event_required",
                "manifest is accepted only after the terminal event",
                status_code=409,
            )
        if not body["complete"] and attempt.terminal_stage != "canceled":
            raise HostedHarnessError(
                "manifest_incomplete",
                "only canceled attempts may submit an incomplete manifest",
                status_code=422,
            )
        existing = HostedHarnessManifest.no_workspace_objects.filter(
            attempt=attempt, digest=supplied_digest
        ).first()
        if existing:
            return existing, False
        entries = body["entries"]
        unique_sha256s = list(
            dict.fromkeys(
                entry["artifact_id"].removeprefix("sha256:") for entry in entries
            )
        )
        known_artifacts: set[tuple[str, int, str]] = set()
        chunk_size = 500
        for start in range(0, len(unique_sha256s), chunk_size):
            chunk = unique_sha256s[start : start + chunk_size]
            known_artifacts.update(
                HostedHarnessArtifact.no_workspace_objects.filter(
                    job=attempt.job,
                    sha256__in=chunk,
                ).values_list("sha256", "size", "kind")
            )
        for entry in entries:
            artifact_id = entry["artifact_id"].removeprefix("sha256:")
            if (artifact_id, entry["size"], entry["kind"]) not in known_artifacts:
                raise HostedHarnessError(
                    "artifact_unknown",
                    f"manifest artifact is not acknowledged: {entry['artifact_id']}",
                    status_code=422,
                )
        if body["complete"]:
            present_kinds = {entry["kind"] for entry in body["entries"]}
            missing_kinds = {"build", "result", "log"} - present_kinds
            if missing_kinds:
                raise HostedHarnessError(
                    "manifest_required_artifact_missing",
                    "manifest is missing required artifact kinds: "
                    + ", ".join(sorted(missing_kinds)),
                    status_code=422,
                )
        manifest = HostedHarnessManifest.no_workspace_objects.create(
            attempt=attempt,
            digest=supplied_digest,
            complete=body["complete"],
            body=_json_ready(body),
        )
        attempt.manifest_acked = True
        if attempt.cleanup_verified_at is not None:
            # The sandbox is verified gone and cleanup already decided from the results in
            # then: the Run settled, or its retry was narrowed to the calls without one. A
            # manifest arriving after that is kept on record and reopens neither, nor does
            # it mark the missing calls skipped.
            attempt.save(update_fields=["manifest_acked", "updated_at"])
            return manifest, True
        attempt.state = HostedHarnessAttempt.State.CLEANING_UP
        attempt.save(update_fields=["manifest_acked", "state", "updated_at"])
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .defer("payload")
            .get(id=attempt.job_id)
        )
        _backfill_missing_receipts(attempt)
        update_execution_counts(job)
        job.state = HostedHarnessJob.State.CLEANING_UP
        job.current_stage = "cleaning_up"
        job.save(update_fields=["state", "current_stage", "updated_at"])
        transaction.on_commit(
            partial(
                _signal_terminal_best_effort,
                str(attempt.job_id),
                str(attempt.id),
            ),
            robust=True,
        )
        return manifest, True


@dataclass
class _EventBatchContext:
    existing_by_id: dict[str, tuple[Any, int, str]] = field(default_factory=dict)
    existing_by_seq: dict[int, str] = field(default_factory=dict)
    execution_by_key: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    scenario_by_key: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    pending_events: list[HostedHarnessEvent] = field(default_factory=list)
    pending_stage: str | None = None
    pending_started_executions: list[tuple[Any, Any]] = field(default_factory=list)
    pending_started_scenarios: list[tuple[Any, Any]] = field(default_factory=list)


def _prefetch_event_batch_context(
    attempt: HostedHarnessAttempt, events: Sequence[dict[str, Any]]
) -> _EventBatchContext:
    """Prefetch existing event IDs, sequences, and referenced scenarios in O(1) queries."""
    batch_event_ids = list(
        {
            event["event_id"]
            for event in events
            if event.get("event_id") is not None
            and not (isinstance(event["event_id"], str) and "\x00" in event["event_id"])
        }
    )
    batch_sequences = list(
        {
            event["sequence"]
            for event in events
            if isinstance(event.get("sequence"), int)
            and not isinstance(event.get("sequence"), bool)
        }
    )
    scenario_keys = list(
        {
            event["payload"]["scenario_key"]
            for event in events
            if event.get("type") in ("scenario_started", "call_connected")
            and isinstance(event.get("payload"), dict)
            and isinstance(event["payload"].get("scenario_key"), str)
            and "\x00" not in event["payload"]["scenario_key"]
        }
    )
    existing_by_id: dict[str, tuple[Any, int, str]] = {}
    if batch_event_ids:
        existing_by_id = {
            eid: (att_id, seq, dig)
            for eid, att_id, seq, dig in HostedHarnessEvent.no_workspace_objects.filter(
                event_id__in=batch_event_ids
            ).values_list("event_id", "attempt_id", "sequence", "digest")
        }
    existing_by_seq: dict[int, str] = {}
    if batch_sequences:
        existing_by_seq = dict(
            HostedHarnessEvent.no_workspace_objects.filter(
                attempt=attempt, sequence__in=batch_sequences
            ).values_list("sequence", "event_id")
        )
    execution_by_key: dict[str, tuple[Any, Any]] = {}
    scenario_by_key: dict[str, tuple[Any, Any]] = {}
    if scenario_keys:
        execution_by_key = {
            key: (exec_id, call_id)
            for key, exec_id, call_id in HostedHarnessExecution.no_workspace_objects.filter(
                job_id=attempt.job_id, execution_key__in=scenario_keys
            ).values_list("execution_key", "id", "call_execution_id")
        }
        missing_keys = [key for key in scenario_keys if key not in execution_by_key]
        if missing_keys:
            scenario_by_key = {
                key: (scen_id, call_id)
                for key, scen_id, call_id in HostedHarnessScenario.no_workspace_objects.filter(
                    job_id=attempt.job_id, scenario_key__in=missing_keys
                ).values_list("scenario_key", "id", "call_execution_id")
            }
    return _EventBatchContext(
        existing_by_id=existing_by_id,
        existing_by_seq=existing_by_seq,
        execution_by_key=execution_by_key,
        scenario_by_key=scenario_by_key,
    )


def _flush_pending_event_rows(batch_ctx: _EventBatchContext) -> None:
    if batch_ctx.pending_events:
        HostedHarnessEvent.no_workspace_objects.bulk_create(batch_ctx.pending_events)
        batch_ctx.pending_events.clear()


def _flush_event_batch_context(
    attempt: HostedHarnessAttempt, batch_ctx: _EventBatchContext
) -> None:
    """Persist accumulated batch events and coalesced stage/call updates in O(1) queries."""
    _flush_pending_event_rows(batch_ctx)
    if batch_ctx.pending_stage is not None:
        attempt.job.current_stage = batch_ctx.pending_stage
        attempt.job.content_updated_at = timezone.now()
        attempt.job.save(
            update_fields=["current_stage", "content_updated_at", "updated_at"]
        )
        batch_ctx.pending_stage = None

    ongoing_call_ids: list[Any] = []
    if batch_ctx.pending_started_executions:
        exec_ids = [exec_id for exec_id, _ in batch_ctx.pending_started_executions]
        receipted_exec_ids = set(
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=attempt.job,
                attempt_number=attempt.attempt_number,
                execution_id__in=exec_ids,
            ).values_list("execution_id", flat=True)
        )
        for exec_id, call_id in batch_ctx.pending_started_executions:
            if call_id and exec_id not in receipted_exec_ids:
                ongoing_call_ids.append(call_id)
        batch_ctx.pending_started_executions.clear()

    if batch_ctx.pending_started_scenarios:
        scen_ids = [scen_id for scen_id, _ in batch_ctx.pending_started_scenarios]
        receipted_scen_ids = set(
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=attempt.job,
                attempt_number=attempt.attempt_number,
                scenario_id__in=scen_ids,
                execution__isnull=True,
            ).values_list("scenario_id", flat=True)
        )
        for scen_id, call_id in batch_ctx.pending_started_scenarios:
            if call_id and scen_id not in receipted_scen_ids:
                ongoing_call_ids.append(call_id)
        batch_ctx.pending_started_scenarios.clear()

    if ongoing_call_ids:
        CallExecution.objects.filter(id__in=ongoing_call_ids).update(
            status=CallExecution.CallStatus.ONGOING,
            completed_at=None,
            error_message="",
        )


def _validate_event(
    attempt: HostedHarnessAttempt,
    event: dict[str, Any],
    *,
    batch_ctx: _EventBatchContext | None = None,
) -> dict[str, Any] | None:
    def reject(code: str, message: str) -> dict[str, Any]:
        return {
            "event_id": event["event_id"],
            "sequence": event["sequence"],
            "code": code,
            "message": message,
        }

    try:
        _assert_body_binding(attempt, event)
    except HostedHarnessError as exc:
        return reject(exc.code, exc.message)
    try:
        payload_bytes = canonical_json_bytes(event["payload"])
    except UnicodeEncodeError:
        # A lone surrogate has no UTF-8 form, so no digest can cover the payload.
        return reject(
            "invalid_jsonb_string",
            "event payload contains an invalid Unicode surrogate",
        )
    if len(payload_bytes) > 32 * 1024:
        return reject("event_payload_too_large", "event payload exceeds 32 KB")
    if event["type"] not in _EVENT_TYPES:
        return reject("event_type_unknown", f"unknown event type: {event['type']}")
    if canonical_digest(event["payload"]) != event["digest"]:
        return reject("digest_mismatch", "event payload digest did not match")
    if event["type"] in ("scenario_started", "call_connected") and (
        storable_jsonb_strings(event["payload"]) != event["payload"]
    ):
        # Keys are looked up and stored as sent; never match a cleaned one.
        return reject(
            "event_payload_invalid", "scenario events must contain storable text"
        )
    if not jsonb_keys_storable(event["payload"]):
        # Cleaning a key could merge it with another one the checks below read.
        return reject(
            "event_payload_invalid", "event payload keys must contain storable text"
        )
    # Check the copy that is stored and acted on (_store_event), not the text sent.
    payload_error = _event_payload_error(
        event["type"], event["stage"], storable_jsonb_strings(event["payload"])
    )
    if payload_error:
        return reject("event_payload_invalid", payload_error)
    if event["type"] in ("scenario_started", "call_connected"):
        scenario_key = event["payload"]["scenario_key"]
        if batch_ctx is not None:
            known_scenario = (
                scenario_key in batch_ctx.execution_by_key
                or scenario_key in batch_ctx.scenario_by_key
            )
        else:
            known_scenario = (
                HostedHarnessExecution.no_workspace_objects.filter(
                    job_id=attempt.job_id, execution_key=scenario_key
                ).exists()
                or HostedHarnessScenario.no_workspace_objects.filter(
                    job_id=attempt.job_id, scenario_key=scenario_key
                ).exists()
            )
        if not known_scenario:
            return reject(
                "scenario_unknown", "scenario key is not registered for this job"
            )
    if batch_ctx is not None:
        existing_id_tuple = batch_ctx.existing_by_id.get(event["event_id"])
        if existing_id_tuple is not None and (
            existing_id_tuple[0] != attempt.id
            or existing_id_tuple[1] != event["sequence"]
            or existing_id_tuple[2] != event["digest"]
        ):
            return reject(
                "event_id_conflict", "event_id already identifies another event"
            )
        existing_seq_event_id = batch_ctx.existing_by_seq.get(event["sequence"])
        if (
            existing_seq_event_id is not None
            and existing_seq_event_id != event["event_id"]
        ):
            return reject(
                "event_sequence_conflict", "sequence already identifies another event"
            )
        if event["type"] == "terminal" and attempt.terminal_event_received:
            if existing_id_tuple is None:
                return reject(
                    "terminal_conflict", "attempt already has a terminal event"
                )
        return None
    existing_id = HostedHarnessEvent.no_workspace_objects.filter(
        event_id=event["event_id"]
    ).first()
    if existing_id and (
        existing_id.attempt_id != attempt.id
        or existing_id.sequence != event["sequence"]
        or existing_id.digest != event["digest"]
    ):
        return reject("event_id_conflict", "event_id already identifies another event")
    existing_sequence = HostedHarnessEvent.no_workspace_objects.filter(
        attempt=attempt, sequence=event["sequence"]
    ).first()
    if existing_sequence and existing_sequence.event_id != event["event_id"]:
        return reject(
            "event_sequence_conflict", "sequence already identifies another event"
        )
    if event["type"] == "terminal" and attempt.terminal_event_received:
        if existing_id is None:
            return reject("terminal_conflict", "attempt already has a terminal event")
    return None


def _store_event(
    attempt: HostedHarnessAttempt,
    event: dict[str, Any],
    rejection: dict[str, Any] | None,
    *,
    batch_ctx: _EventBatchContext | None = None,
) -> tuple[Any, list[str]]:
    if batch_ctx is not None:
        if event["event_id"] in batch_ctx.existing_by_id:
            return None, []
    elif HostedHarnessEvent.no_workspace_objects.filter(
        event_id=event["event_id"]
    ).exists():
        return None, []
    if rejection is None:
        # The digest was checked against the payload as sent. Store, and act on
        # (a terminal failure included), a copy JSONB can hold: NUL dropped.
        event = {**event, "payload": storable_jsonb_strings(event["payload"])}
    event_row = HostedHarnessEvent(
        event_id=event["event_id"],
        attempt=attempt,
        sequence=event["sequence"],
        stage=event["stage"],
        event_type=event["type"],
        payload=_json_ready(event["payload"]) if rejection is None else None,
        digest=event["digest"],
        emitted_at=event["emitted_at"],
        accepted=rejection is None,
        rejection_code=rejection and rejection["code"],
        rejection_message=rejection and rejection["message"],
    )
    if batch_ctx is not None:
        batch_ctx.pending_events.append(event_row)
        batch_ctx.existing_by_id[event["event_id"]] = (
            attempt.id,
            event["sequence"],
            event["digest"],
        )
        batch_ctx.existing_by_seq.setdefault(event["sequence"], event["event_id"])
    else:
        event_row.save()
    if (
        rejection is None
        and event["type"] == "stage_changed"
        and attempt.cleanup_verified_at is None
    ):
        if batch_ctx is not None:
            batch_ctx.pending_stage = event["payload"]["to"]
        else:
            attempt.job.current_stage = event["payload"]["to"]
            attempt.job.content_updated_at = timezone.now()
            attempt.job.save(
                update_fields=["current_stage", "content_updated_at", "updated_at"]
            )
    if (
        rejection is None
        and event["type"] == "scenario_started"
        and attempt.cleanup_verified_at is None
    ):
        scenario_key = event["payload"]["scenario_key"]
        if batch_ctx is not None:
            exec_entry = batch_ctx.execution_by_key.get(scenario_key)
            if exec_entry is not None:
                batch_ctx.pending_started_executions.append(exec_entry)
            else:
                scen_entry = batch_ctx.scenario_by_key.get(scenario_key)
                if scen_entry is not None:
                    batch_ctx.pending_started_scenarios.append(scen_entry)
        else:
            execution = HostedHarnessExecution.no_workspace_objects.filter(
                job=attempt.job, execution_key=scenario_key
            ).first()
            if execution is not None:
                call_id = execution.call_execution_id
                receipt_filter = {"execution": execution}
            else:
                registration = HostedHarnessScenario.no_workspace_objects.filter(
                    job=attempt.job, scenario_key=scenario_key
                ).first()
                call_id = registration.call_execution_id if registration else None
                receipt_filter = {"scenario": registration, "execution__isnull": True}
            if (
                call_id
                and not HostedHarnessReceipt.no_workspace_objects.filter(
                    job=attempt.job,
                    attempt_number=attempt.attempt_number,
                    **receipt_filter,
                ).exists()
            ):
                CallExecution.objects.filter(id=call_id).update(
                    status=CallExecution.CallStatus.ONGOING,
                    completed_at=None,
                    error_message="",
                )
    if rejection is None and event["type"] == "parallelism_degraded":
        # Attempt-level degrade projection (C4 §6, decision D26). We reach here
        # only on the FIRST store of the event — the event_id dedup guard at the
        # top of _store_event returns early for a redelivered duplicate — so a
        # redelivery can never double-append a reason. Effective parallelism is
        # min-monotone (an out-of-order duplicate carrying a HIGHER effective can
        # never raise it) and the reason is appended only if absent.
        payload = event["payload"]
        effective = payload["effective"]
        reason = payload["reason"]
        current = attempt.effective_parallelism
        reasons = list(attempt.degrade_reasons or [])
        # C4 §8 per-attempt cross-event invariant check. The two invariants —
        # effective STRICTLY DECREASING across accepted degrade events, and <=1
        # event per reason — are WARNING-ONLY: a violation is logged but never
        # rejects and never changes the projection (still min-monotone below +
        # append-if-absent), so an out-of-order or duplicate delivery is absorbed.
        if current is not None and effective >= current:
            logger.warning(
                "harness degrade event violates strictly-decreasing effective "
                "parallelism invariant (C4 §8)",
                extra={
                    "job_id": str(attempt.job_id),
                    "attempt_id": str(attempt.id),
                    "reason": reason,
                    "incoming_effective": effective,
                    "recorded_effective": current,
                },
            )
        if reason in reasons:
            logger.warning(
                "harness degrade event repeats a reason already recorded for "
                "the attempt (C4 §8)",
                extra={
                    "job_id": str(attempt.job_id),
                    "attempt_id": str(attempt.id),
                    "reason": reason,
                    "incoming_effective": effective,
                    "recorded_effective": current,
                },
            )
        attempt.effective_parallelism = (
            effective if current is None else min(current, effective)
        )
        if reason not in reasons:
            reasons.append(reason)
        attempt.degrade_reasons = reasons
        attempt.save(
            update_fields=[
                "effective_parallelism",
                "degrade_reasons",
                "updated_at",
            ]
        )
    if rejection is None and event["type"] == "terminal":
        if batch_ctx is not None:
            _flush_pending_event_rows(batch_ctx)
        payload = event["payload"]
        from simulate.services.hosted_harness import platform_set_failure

        attempt.terminal_event_received = True
        if (
            attempt.cleanup_verified_at is not None
            and attempt.job.state != HostedHarnessJob.State.RETRY_WAIT
            and not accepts_late_run_ending(attempt)
        ):
            # Keep the event on record without replacing a cancellation, a
            # platform refusal, or the outcome of a non-call job.
            return None, []
        kept = platform_set_failure(attempt)
        guest_failure_raw = payload.get("failure")
        if isinstance(guest_failure_raw, dict):
            from simulate.services.harness_failure_attribution import (
                strip_untrusted_public_keys,
            )

            guest_failure_raw = strip_untrusted_public_keys(guest_failure_raw)
        attempt.terminal_stage = "failed" if kept else payload["stage"]
        attempt.terminal_reason = payload.get("reason")
        attempt.terminal_failure = kept or guest_failure_raw
        attempt.terminal_event_received = True
        if attempt.cleanup_verified_at is None:
            attempt.state = HostedHarnessAttempt.State.FINALIZING
        else:
            # Cleanup is already verified. There is no finalization left to poll.
            settle_late_run_delivery(attempt, guest_ending=True)
        if attempt.terminal_stage == "failed" and isinstance(
            attempt.terminal_failure, dict
        ):
            from simulate.services.harness_failure_attribution import (
                REASON_ATTRIBUTION,
                GuestFailureRecord,
            )
            from simulate.services.hosted_harness_gateway import (
                _apply_failure_attribution,
            )

            guest_payload = payload.get("failure")
            guest_record = None
            if kept is None:
                raw_code = (
                    str(guest_payload.get("code") or "unknown")
                    if isinstance(guest_payload, dict)
                    else "unknown"
                )
                raw_cause = (
                    str(guest_payload.get("cause") or raw_code)
                    if isinstance(guest_payload, dict)
                    else "unknown"
                )
                guest_record = GuestFailureRecord(
                    cause=raw_cause,
                    reason_code=raw_code if raw_code in REASON_ATTRIBUTION else None,
                )
            verdict, fields = _apply_failure_attribution(
                attempt,
                exit_code=None,
                platform_cause=(
                    str(kept.get("code") or "") or None if kept is not None else None
                ),
                guest=guest_record,
            )
            return verdict, list(fields)
    return None, []


def _advance_event_watermark(attempt: HostedHarnessAttempt) -> None:
    sequences = set(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=attempt, sequence__gt=attempt.event_watermark
        ).values_list("sequence", flat=True)
    )
    watermark = attempt.event_watermark
    while watermark + 1 in sequences:
        watermark += 1
    if sequences and max(sequences) > watermark:
        now = timezone.now()
        if attempt.gap_started_at is None:
            attempt.gap_started_at = now
        elif now - attempt.gap_started_at >= _GAP_TIMEOUT:
            gaps = list(attempt.released_event_gaps or [])
            gaps.extend(
                {
                    "from": start,
                    "through": end,
                    "released_at": now.isoformat(),
                }
                for start, end in _missing_ranges(watermark + 1, sorted(sequences))
            )
            attempt.released_event_gaps = gaps
            watermark = max(sequences)
            attempt.gap_started_at = None
    else:
        attempt.gap_started_at = None
    attempt.event_watermark = watermark


def _missing_ranges(start: int, received: list[int]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    cursor = start
    for sequence in received:
        if sequence < cursor:
            continue
        if sequence > cursor:
            ranges.append((cursor, sequence - 1))
        cursor = sequence + 1
    return ranges


def _event_payload_error(event_type: str, stage: str, payload: object) -> str | None:
    if not isinstance(payload, dict):
        return "payload must be an object"
    if event_type == "stage_changed":
        if set(payload) != {"from", "to"} or payload["to"] != stage:
            return "stage_changed requires exactly from/to and stage == to"
    elif event_type == "scenario_started":
        key = payload.get("scenario_key")
        if not isinstance(key, str) or not key.strip() or len(key) > 255:
            return "scenario_started requires a nonempty scenario key"
    elif event_type == "call_connected":
        if set(payload) != {"scenario_key", "provider_call_id"} or not all(
            isinstance(value, str) and value.strip() and len(value) <= 255
            for value in payload.values()
        ):
            return "call_connected requires a scenario key and a provider call id"
    elif event_type == "parallelism_degraded":
        if set(payload) != {"requested", "effective", "reason"}:
            return "parallelism_degraded requires requested/effective/reason"
        if payload["reason"] not in _DEGRADE_REASONS:
            return "invalid parallelism degradation reason"
        if not (
            isinstance(payload["requested"], int)
            and isinstance(payload["effective"], int)
        ):
            return "parallelism values must be integers"
        if not 1 <= payload["effective"] < payload["requested"]:
            return "effective parallelism must be lower than requested"
    elif event_type == "terminal":
        if (
            payload.get("stage") not in _TERMINAL_STAGES
            or payload.get("stage") != stage
        ):
            return "terminal stage must match event stage"
        if payload.get("reason") not in {None, "ttl_exceeded", "user_canceled"}:
            return "invalid terminal reason"
    elif event_type == "log":
        if payload.get("level") not in {"debug", "info", "warning", "error"}:
            return "invalid log level"
        if not isinstance(payload.get("message"), str):
            return "log message must be a string"
    return None


def _assert_body_binding(attempt: HostedHarnessAttempt, body: dict[str, Any]) -> None:
    if (
        str(body["job_id"]) != str(attempt.job_id)
        or str(body["attempt_id"]) != str(attempt.id)
        or body["attempt_number"] != attempt.attempt_number
    ):
        raise HostedHarnessError(
            "attempt_mismatch",
            "request body does not match the authenticated attempt",
            status_code=403,
        )


def lock_current_attempt(attempt: HostedHarnessAttempt) -> HostedHarnessAttempt:
    """Read the writable attempt and its job inside the caller's transaction."""
    current: HostedHarnessAttempt = (
        HostedHarnessAttempt.no_workspace_objects.select_for_update()
        .select_related("job")
        .get(id=attempt.id)
    )
    _assert_current_attempt(current)
    return current


def _assert_current_attempt(attempt: HostedHarnessAttempt) -> None:
    if getattr(
        attempt, "state", None
    ) == HostedHarnessAttempt.State.SUPERSEDED or attempt_displaced(
        attempt, attempt.job
    ):
        raise HostedHarnessError(
            "attempt_superseded", "attempt has been superseded", status_code=409
        )
    if timezone.now() >= attempt.expires_at:
        raise HostedHarnessError(
            "attempt_expired", "attempt token has expired", status_code=401
        )


def _assert_receipt_artifacts(job: HostedHarnessJob, body: dict[str, Any]) -> None:
    call = body.get("call") or {}
    artifact_ids = list(call.get("recording_artifacts") or [])
    if call.get("transcript_artifact"):
        artifact_ids.append(call["transcript_artifact"])
    known = set(
        HostedHarnessArtifact.no_workspace_objects.filter(
            job=job,
            sha256__in=[item.removeprefix("sha256:") for item in artifact_ids],
        ).values_list("sha256", flat=True)
    )
    missing = [
        item for item in artifact_ids if item.removeprefix("sha256:") not in known
    ]
    if missing:
        raise HostedHarnessError(
            "artifact_unknown",
            f"receipt references unacknowledged artifact: {missing[0]}",
            status_code=422,
        )


_LATE_MEDIA_ARTIFACT_KINDS = frozenset(
    {
        "transcript",
        "recording_combined",
        "recording_stereo",
        "recording_customer",
        "recording_assistant",
    }
)


def _prefetch_late_media_artifact_bytes(
    attempt: HostedHarnessAttempt,
    *,
    kind: str,
    scenario_key: str,
    digest: str,
    object_key: str,
    uploaded_bytes: bytes | None = None,
) -> dict[str, bytes]:
    """Prefetch receipt-linked object bytes before locking for a late media upload."""
    if kind not in _LATE_MEDIA_ARTIFACT_KINDS or not scenario_key:
        return {}
    execution = (
        HostedHarnessExecution.no_workspace_objects.select_related("call_execution")
        .filter(job_id=attempt.job_id, execution_key=scenario_key)
        .first()
    )
    if execution is not None:
        allocation: Any = execution
        receipt = HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=attempt.job_id, execution=execution, attempt=attempt
        ).first()
    else:
        registration = (
            HostedHarnessScenario.no_workspace_objects.select_related("call_execution")
            .filter(job_id=attempt.job_id, scenario_key=scenario_key)
            .first()
        )
        if registration is None:
            return {}
        allocation = registration
        receipt = HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=attempt.job_id,
            scenario=registration,
            execution__isnull=True,
            attempt=attempt,
        ).first()
    if receipt is None or allocation.call_execution is None:
        return {}
    merged_ids = _merge_recovered_artifact_ids(
        _stored_recovered_artifact_ids(allocation, None),
        [f"sha256:{digest}"],
    )
    if not _receipt_needs_recovered_media(allocation, merged_ids):
        return {}
    prefetched = _prefetch_receipt_artifact_bytes(
        attempt,
        receipt.body,
        recovered_artifact_ids=merged_ids,
    )
    if uploaded_bytes is not None and kind in _PREFETCH_READ_ARTIFACT_KINDS:
        prefetched[object_key] = uploaded_bytes
    return prefetched


def _attach_late_media_artifact(
    attempt: HostedHarnessAttempt,
    job: HostedHarnessJob,
    artifact: HostedHarnessArtifact,
    *,
    prefetched_bytes: Mapping[str, bytes] | None = None,
) -> None:
    """Attach a media artifact acknowledged after its scenario's receipt was projected."""
    if artifact.kind not in _LATE_MEDIA_ARTIFACT_KINDS or not artifact.scenario_key:
        return
    scenario_key = artifact.scenario_key
    execution = (
        HostedHarnessExecution.no_workspace_objects.select_related(
            "call_execution", "job"
        )
        .filter(job=job, execution_key=scenario_key)
        .first()
    )
    if execution is not None:
        allocation: Any = execution
        receipt = HostedHarnessReceipt.no_workspace_objects.filter(
            job=job, execution=execution, attempt=attempt
        ).first()
    else:
        registration = (
            HostedHarnessScenario.no_workspace_objects.select_related(
                "call_execution", "job"
            )
            .filter(job=job, scenario_key=scenario_key)
            .first()
        )
        if registration is None:
            return
        allocation = registration
        receipt = HostedHarnessReceipt.no_workspace_objects.filter(
            job=job, scenario=registration, execution__isnull=True, attempt=attempt
        ).first()
    if receipt is None or allocation.call_execution is None:
        return
    artifact_id = f"sha256:{artifact.sha256}"
    existing_ids = list(
        (allocation.call_execution.call_metadata or {}).get(
            "hosted_harness_recovered_artifact_ids"
        )
        or []
    )
    merged_ids = (
        existing_ids if artifact_id in existing_ids else [*existing_ids, artifact_id]
    )
    if _receipt_needs_recovered_media(allocation, merged_ids):
        _apply_receipt_to_call(
            allocation,
            receipt.body,
            recovered_artifact_ids=merged_ids,
            prefetched_bytes=prefetched_bytes,
        )
        if artifact.kind == "transcript":
            update_execution_counts(job)


def _merge_recovered_call_artifacts(artifacts, recovered):
    """Fill missing media kinds only when the attempt spool is unambiguous."""
    result = list(artifacts)
    present = {artifact.kind for artifact in result}
    allowed = {
        "transcript",
        "recording_combined",
        "recording_stereo",
        "recording_customer",
        "recording_assistant",
    }
    for kind in sorted(allowed - present):
        candidates = {item.sha256: item for item in recovered if item.kind == kind}
        if len(candidates) == 1:
            result.append(next(iter(candidates.values())))
    return result


def _sanitize_receipt_for_storage(body: dict[str, Any]) -> Any:
    """Return a JSON-safe receipt copy with held-out benchmark ground truth scrubbed."""
    ready = _json_ready(_normalized_receipt_for_storage(body))
    if not isinstance(ready, dict):
        return ready
    needs_copy = isinstance(ready.get("benchmark_verdict"), dict) or any(
        isinstance(ready.get(k), (dict, list, tuple))
        for k in ("benchmark_artifacts", "benchmark_trial_artifacts")
    )
    if not needs_copy:
        return ready
    sanitized = dict(ready)
    if isinstance(sanitized.get("benchmark_verdict"), dict):
        sanitized["benchmark_verdict"] = sanitize_benchmark_verdict_payload(
            sanitized["benchmark_verdict"]
        )
    for artifacts_key in ("benchmark_artifacts", "benchmark_trial_artifacts"):
        if isinstance(sanitized.get(artifacts_key), (dict, list, tuple)):
            sanitized[artifacts_key] = _sanitize_verdict_value(sanitized[artifacts_key])
    return sanitized


def _apply_receipt_to_call(
    allocation: Any,
    body: dict[str, Any],
    *,
    recovered_artifact_ids: list[str] | None = None,
    prefetched_bytes: Mapping[str, bytes] | None = None,
) -> None:
    call = allocation.call_execution
    if call is None:
        raise HostedHarnessError(
            "scenario_not_begun",
            "scenario has no pre-allocated execution",
            status_code=409,
        )
    job = allocation.job
    scenario_key = getattr(allocation, "execution_key", None) or allocation.scenario_key
    call.status = _call_lifecycle_status(body)
    call_data = body.get("call")
    call.ended_reason = (call_data or {}).get("stop_reason") or ""
    resolved_modality = _resolve_scenario_modality(job, body)
    if call_data and call_data.get("recording_artifacts"):
        rec_digests = [
            str(item).removeprefix("sha256:")
            for item in call_data.get("recording_artifacts") or []
        ]
        has_audio_recording = HostedHarnessArtifact.no_workspace_objects.filter(
            job=job,
            sha256__in=rec_digests,
            kind__in=_AUDIO_RECORDING_ARTIFACT_KINDS,
        ).exists()
        if has_audio_recording:
            # A persisted audio recording is definitive evidence of a voice call,
            # even if scenario provisioning raced ahead of contract synchronization.
            resolved_modality = CallExecution.SimulationCallType.VOICE
    call.simulation_call_type = resolved_modality
    if call_data:
        call.started_at, call.ended_at = receipt_call_times(call_data)
        call.completed_at = call.ended_at
        if _call_never_connected(body):
            call.duration_seconds = 0
        elif call.started_at and call.ended_at:
            call.duration_seconds = round(
                max(0.0, (call.ended_at - call.started_at).total_seconds())
            )
        elif call_data.get("duration_ms") is not None:
            call.duration_seconds = round(max(0.0, call_data["duration_ms"] / 1000))
    elif body["status"] == "skipped" or call.completed_at is None:
        # Every receipt ends its trial: one with no call data still gets its end, so its worker read is due.
        call.completed_at = timezone.now()
        started_at = getattr(call, "started_at", None)
        if getattr(call, "duration_seconds", None) is None and started_at is not None:
            end_ts = getattr(call, "ended_at", None) or call.completed_at
            if end_ts is not None:
                call.duration_seconds = round(
                    max(0.0, (end_ts - started_at).total_seconds())
                )
    metadata = dict(call.call_metadata or {})
    metadata.pop(ALK_REPORTED_DURATION_MS, None)
    metadata.pop("media_connected_offset_ms", None)
    metadata.pop("ttfw_ms", None)
    record_harness_target(metadata, call, job=job)
    previous_receipt = metadata.get("hosted_harness_receipt") or {}
    if previous_receipt.get("digest") != body.get("digest"):
        metadata.pop("hosted_harness_recovered_artifact_ids", None)
    if recovered_artifact_ids is not None:
        metadata["hosted_harness_recovered_artifact_ids"] = recovered_artifact_ids
    else:
        recovered_artifact_ids = metadata.get("hosted_harness_recovered_artifact_ids")
    metadata["hosted_harness_receipt"] = _sanitize_receipt_for_storage(body)
    # The case this call ran, stored once for every reader (a receipt's `scenario_key` names the execution).
    metadata[SCENARIO_KEY] = metadata.get(SCENARIO_KEY) or case_key(allocation)
    chat_stored = False
    update_fields = [
        "status",
        "simulation_call_type",
        "started_at",
        "ended_at",
        "completed_at",
        "duration_seconds",
        "ended_reason",
        "call_metadata",
        "error_message",
        "updated_at",
    ]
    tool_calls_projected = False
    tool_trace_lookup = _ToolTraceLookup()
    infra_transcript_loss = False
    if call_data:
        artifact_ids = list(call_data.get("recording_artifacts") or [])
        transcript_id = call_data.get("transcript_artifact")
        if transcript_id:
            artifact_ids.append(transcript_id)
        artifacts = list(
            HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256__in=[item.removeprefix("sha256:") for item in artifact_ids],
            )
        )
        # Offline recovery can persist files whose original upload was never
        # acknowledged. Enrich only the projection, never the signed receipt.
        # Use the current attempt's spool IDs, not all historical scenario files.
        if recovered_artifact_ids:
            recovered = list(
                HostedHarnessArtifact.no_workspace_objects.filter(
                    job=job,
                    scenario_key=scenario_key,
                    sha256__in=[
                        item.removeprefix("sha256:") for item in recovered_artifact_ids
                    ],
                )
            )
            artifacts = _merge_recovered_call_artifacts(artifacts, recovered)
        visual_rows = list(
            HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                scenario_key=scenario_key,
                kind__in=_VISUAL_ARTIFACT_KINDS,
            ).order_by("created_at")
        )
        seen_ids = {artifact.id for artifact in artifacts}
        latest_single: dict[str, HostedHarnessArtifact] = {}
        for row in visual_rows:
            if row.kind == "screenshot":
                if row.id not in seen_ids:
                    artifacts.append(row)
                    seen_ids.add(row.id)
            else:
                latest_single[row.kind] = row
        for row in latest_single.values():
            if row.id not in seen_ids:
                artifacts.append(row)
                seen_ids.add(row.id)

        def _artifact_entry(artifact: HostedHarnessArtifact) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "sha256": artifact.sha256,
                "object_key": artifact.object_key,
                "content_type": artifact.content_type,
            }
            if (
                artifact.object_key.startswith(PRIVATE_PREFIXES)
                or artifact.kind in _PRIVATE_MEDIA_ARTIFACT_KINDS
            ):
                # Never persist a permanent unsigned URL for private visual media;
                # authenticated read paths mint a short-lived presigned URL via artifact_read_url().
                entry["private"] = True
            else:
                entry["url"] = get_object_url(UPLOAD_BUCKET_NAME, artifact.object_key)
            return entry

        metadata["hosted_harness_artifacts"] = {
            artifact.kind: _artifact_entry(artifact) for artifact in artifacts
        }
        combined = next(
            (item for item in artifacts if item.kind == "recording_combined"), None
        )
        stereo = next(
            (item for item in artifacts if item.kind == "recording_stereo"), None
        )
        if combined is not None:
            call.recording_url = get_object_url(UPLOAD_BUCKET_NAME, combined.object_key)
            update_fields.append("recording_url")
        if stereo is not None:
            call.stereo_recording_url = get_object_url(
                UPLOAD_BUCKET_NAME, stereo.object_key
            )
            update_fields.append("stereo_recording_url")
        if combined is not None or stereo is not None:
            call.simulation_call_type = CallExecution.SimulationCallType.VOICE
            call.recording_available = True
            update_fields.append("recording_available")
            from simulate.services.alk_simulate_ingestion import (
                _emit_sim_recording_bytes,
            )

            for rec_kind, rec_art in (("combined", combined), ("stereo", stereo)):
                if rec_art is not None and rec_art.size:
                    _emit_sim_recording_bytes(
                        call_execution=call,
                        size_bytes=int(rec_art.size),
                        kind=rec_kind,
                        object_key=rec_art.object_key,
                    )

        transcript = next(
            (item for item in artifacts if item.kind == "transcript"), None
        )
        base_time = None
        if transcript is not None:
            base_time = _ingest_hosted_transcript(
                call,
                transcript,
                metadata,
                prefetched_bytes=prefetched_bytes,
            )
            chat_stored = (
                call.simulation_call_type == CallExecution.SimulationCallType.TEXT
            )
            call.transcript_available = True
            update_fields.append("transcript_available")
        tool_trace, tool_calls = _select_and_read_hosted_tool_trace(
            job,
            scenario_key,
            base_time,
            str(call.id),
            attempt_id=body.get("attempt_id"),
            lookup=tool_trace_lookup,
            prefetched_bytes=prefetched_bytes,
            call=call,
        )
        if tool_trace is not None and tool_calls is not None:
            if all(artifact.id != tool_trace.id for artifact in artifacts):
                artifacts.append(tool_trace)
            metadata["hosted_harness_artifacts"][tool_trace.kind] = _artifact_entry(
                tool_trace
            )
        if tool_calls is not None:
            provider_data = dict(call.provider_call_data or {})
            livekit_data = dict(provider_data.get("livekit") or {})
            livekit_data["tool_calls"] = tool_calls
            provider_data["livekit"] = livekit_data
            call.provider_call_data = provider_data
            update_fields.append("provider_call_data")
            tool_calls_projected = True
        _ingest_hosted_visual_artifacts(
            artifacts, metadata, prefetched_bytes=prefetched_bytes
        )
        record_harness_target(metadata, call, job=job)
        if (
            call.status == CallExecution.CallStatus.COMPLETED
            and transcript is None
            and not metadata.get("alk_visual_artifacts")
            and body.get("status") not in {"skipped", "errored"}
            and isinstance(call_data.get("turns"), int)
            and not isinstance(call_data.get("turns"), bool)
            and call_data["turns"] > 0
        ):
            infra_transcript_loss = True
            logger.warning(
                "hosted receipt completed with turns but no transcript artifact",
                extra={
                    "job_id": str(job.id),
                    "call_execution_id": str(call.id),
                    "scenario_key": scenario_key,
                    "modality": call.simulation_call_type,
                    "turns": call_data["turns"],
                    "receipt_status": body.get("status"),
                },
            )
    stored_provider_data = getattr(call, "provider_call_data", None)
    if (
        not tool_calls_projected
        # A trace that could not be read, or older siblings left unscanned, is
        # not a receipt without tool calls: keep what is stored.
        and tool_trace_lookup.conclusive
        and isinstance(stored_provider_data, dict)
        and isinstance(stored_provider_data.get("livekit"), dict)
        and "tool_calls" in stored_provider_data["livekit"]
    ):
        # The receipt is the only source of tool calls: a redelivery without a
        # trace must not keep ones projected from an earlier attempt.
        provider_data = dict(stored_provider_data)
        livekit_data = dict(provider_data["livekit"])
        del livekit_data["tool_calls"]
        if livekit_data:
            provider_data["livekit"] = livekit_data
        else:
            del provider_data["livekit"]
        call.provider_call_data = provider_data
        update_fields.append("provider_call_data")
    # Checks the case's proof never verified on these versions are graded unmeasured; the receipt stays as sealed.
    # Read after the tool calls are stored: a call that captured some grades the checks that read only them.
    unverified = (
        unverified_checks(job, metadata[SCENARIO_KEY], calls_captured=True)
        if has_stored_tool_calls_data(getattr(call, "provider_call_data", None))
        else unverified_checks(job, metadata[SCENARIO_KEY])
    )
    if unverified:
        metadata[UNVERIFIED_KEY] = unverified
    else:
        metadata.pop(UNVERIFIED_KEY, None)
    graded = graded_receipt(body, unverified)
    metadata["harness_evaluations"] = _receipt_evaluations(graded)
    metadata["harness_outcome_status"] = receipt_outcome_status(graded)
    coverage = _receipt_evaluation_coverage(graded)
    metadata["harness_eval_coverage"] = coverage
    check_broken_message = format_check_broken_message(body.get("failure"))
    if check_broken_message is not None:
        metadata["harness_grading_status"] = "failed"
        metadata["harness_grading_error"] = check_broken_message
    elif coverage["complete"]:
        metadata["harness_grading_status"] = "completed"
        metadata.pop("harness_grading_error", None)
    else:
        metadata["harness_grading_status"] = "failed"
        failure = body.get("failure") or {}
        ending = "This is a grading failure, not an agent failure."
        if failure:
            ending = "The trial ended before grading could finish."
            code = failure.get("code")
            if code == EGRESS_BLOCKED:
                ending = egress_blocked_message(blocked_hosts_from(failure))
            elif isinstance(code, str) and code in _REGISTRY_TRIAL_FAILURES:
                from simulate.services.harness_failure_attribution import (
                    receipt_failure_copy,
                )

                ending = receipt_failure_copy(code) or ending
            elif isinstance(code, str):
                ending = _TRIAL_FAILURE_COPY.get(code, ending)
        metadata["harness_grading_error"] = (
            "Required evaluation coverage was incomplete "
            f"({coverage['executed']}/{coverage['expected']} executed"
            + (
                f", {coverage['unmeasured']} not measured"
                if coverage.get("unmeasured")
                else ""
            )
            + f"). {ending}"
        )
    call.call_metadata = metadata
    call.surface_measurement_status = extract_surface_measurement_status(metadata)
    update_fields.append("surface_measurement_status")
    from simulate.services.public_benchmarks import (
        grade_benchmark_trial,
        is_public_benchmark_environment,
    )

    benchmark_env = job.environment if getattr(job, "environment_id", None) else job
    if (
        is_public_benchmark_environment(benchmark_env)
        and body.get("status") != "skipped"
    ):
        benchmark_verdict = (
            body.get("benchmark_verdict")
            if isinstance(body.get("benchmark_verdict"), dict)
            else None
        )
        benchmark_artifacts = (
            body.get("benchmark_artifacts")
            if isinstance(body.get("benchmark_artifacts"), dict)
            else (
                body.get("benchmark_trial_artifacts")
                if isinstance(body.get("benchmark_trial_artifacts"), dict)
                else None
            )
        )
        verdict = grade_benchmark_trial(
            benchmark_env,
            call,
            verdict=benchmark_verdict,
            artifacts=benchmark_artifacts,
            scenario_key=metadata.get(SCENARIO_KEY),
            save=False,
            trusted_runner_receipt=True,
        )
        if verdict is not None and (
            body.get("status") in _NEUTRAL_RECEIPT_STATUSES
            or benchmark_verdict is not None
        ):
            metadata = dict(call.call_metadata or {})
            metadata["harness_outcome_status"] = _authoritative_benchmark_status(
                verdict
            )
            call.call_metadata = metadata
    from simulate.services.alk_simulate_ingestion import (
        _apply_conversation_metrics,
        _apply_harness_evaluation_outputs,
        _dispatch_csat_once,
        _dispatch_evaluations_once,
        _skip_harness_evals_without_agent,
    )
    from simulate.services.harness_evals import (
        _tool_evaluation_on,
        runnable_eval_config_ids,
    )
    from simulate.services.run_results_v3_scoring import HARNESS_ERROR, HARNESS_FAILED
    from simulate.services.scoring_status import locked_call_metadata_update

    _apply_harness_evaluation_outputs(call)
    # Withhold passing harness verdicts before saving and before eval dispatch reads call_metadata.
    receipt_status = str(body.get("status") or "").strip().lower()
    outcome_status = str(metadata.get("harness_outcome_status") or "").strip().lower()
    skip_silent_withhold = (
        infra_transcript_loss
        or receipt_status in (*HARNESS_ERROR, "skipped")
        or outcome_status in (*HARNESS_ERROR, "skipped")
        or (
            not call_data
            and (receipt_status in HARNESS_FAILED or outcome_status in HARNESS_FAILED)
        )
    )
    if skip_silent_withhold:
        meta = call.call_metadata
        if is_silent_agent_skip(meta):
            meta = set_processing_skip_metadata(meta, skipped=False)
        if is_harness_verdict_withheld(meta):
            meta = {k: v for k, v in meta.items() if k != HARNESS_VERDICT_WITHHELD_KEY}
        call.call_metadata = meta
    else:
        _skip_harness_evals_without_agent(call)
    update_fields.append("eval_outputs")
    # The same CallExecution row is intentionally reused across user-triggered reruns so the old
    # result remains visible until its replacement receipt arrives.  Once that receipt lands it
    # is authoritative for this row: never leave an earlier attempt's transport failure attached
    # to a later completed call.
    call.error_message = ""
    if body.get("failure"):
        from simulate.services.harness_failure_attribution import (
            attribution_enabled,
            public_sentence_for_receipt_failure,
        )

        receipt_failure = body["failure"]
        if attribution_enabled() or receipt_failure.get("code") == EGRESS_BLOCKED:
            call.error_message = public_sentence_for_receipt_failure(receipt_failure)
        else:
            call.error_message = receipt_failure["message"]
    # A sealed voice call stores its transcript, but the hosted path never
    # derived the conversation analytics the non-hosted voice flow computes
    # (turn/message counts, talk ratio, WPM, interruptions, agent latency,
    # token usage), leaving call-details empty.  Compute them from the stored
    # transcript; keep it best-effort so a metrics error never fails ingestion.
    if call.simulation_call_type == CallExecution.SimulationCallType.VOICE:
        try:
            _apply_conversation_metrics(call)
        except Exception:  # noqa: BLE001 - metrics are best-effort, never fatal
            logger.warning(
                "hosted conversation metrics failed for call %s",
                call.id,
                exc_info=True,
            )
        else:
            update_fields.extend(
                [
                    "avg_agent_latency_ms",
                    "user_interruption_count",
                    "user_interruption_rate",
                    "ai_interruption_count",
                    "ai_interruption_rate",
                    "user_wpm",
                    "bot_wpm",
                    "talk_ratio",
                    "avg_stop_time_after_interruption_ms",
                    "message_count",
                    "conversation_metrics_data",
                    "duration_seconds",
                ]
            )
    _apply_target_metrics(call, (call_data or {}).get("target_metrics"))
    if call.simulation_call_type == CallExecution.SimulationCallType.TEXT:
        _apply_receipt_turn_count(call, call_data)
        _apply_chat_metrics(call, chat_stored=chat_stored)
    update_fields.extend(
        [
            "customer_call_id",
            "customer_cost_cents",
            "customer_latency_metrics",
            "conversation_metrics_data",
            "ended_reason",
        ]
    )
    call.save(update_fields=list(dict.fromkeys(update_fields)))
    if resolved_modality == CallExecution.SimulationCallType.VOICE:
        _ensure_run_agent_is_voice(job)
    # Every trial that ended, however it ended: a worker's end state is what the trial's ending made it.
    call_id = call.id
    expected_reset = None
    if transaction.get_connection().in_atomic_block:
        # The receipt's write holds the call lock until commit. Bind deferred work here.
        expected_reset = reset_token(attempt_reset(call_id))
        transaction.on_commit(
            lambda: dispatch_worker_read(call_id, attempt=expected_reset), robust=True
        )
    else:
        # In autocommit mode on_commit runs inline; the worker binds its read immediately.
        transaction.on_commit(lambda: dispatch_worker_read(call_id), robust=True)
    if call.status == CallExecution.CallStatus.COMPLETED:
        run_test_id = getattr(call.test_execution, "run_test_id", None)
        transaction.on_commit(
            lambda: _dispatch_csat_once(
                CallExecution.objects.using("default").get(id=call_id),
                expected_reset=expected_reset,
            )
        )
        # A hosted receipt never travels the SDK result path, so dispatch here, after commit.
        lookup_failed = False
        try:
            # A savepoint: a database error in these reads must not abort the
            # receipt's own transaction, which still has to commit.
            with transaction.atomic():
                known = isinstance(run_test_id, (str, UUID))
                selected = runnable_eval_config_ids(run_test_id) if known else []
                tool_on = _tool_evaluation_on(run_test_id) if known else False
                # A fix's check run starts no grading here: its fix grades the base
                # version's and the winner's runs once it has a winner.
                if is_fix_check_run(call.test_execution_id):
                    selected, tool_on = [], False
            if (body.get("failure") or {}).get("code") in SCENARIO_FAILURE_CODES:
                selected, tool_on = [], False
        except Exception:  # noqa: BLE001 - a receipt is never lost over scheduling
            logger.exception(
                "harness_eval_selection_lookup_failed for call %s", call_id
            )
            selected, tool_on = [], False
            lookup_failed = True
        # The tool-call judge switch is independent of the eval catalogue, so
        # it must still dispatch when this environment has no runnable eval selected.
        if selected or tool_on:
            transaction.on_commit(
                lambda: _dispatch_evaluations_once(
                    CallExecution.objects.using("default").get(id=call_id),
                    eval_config_ids=selected,  # [] stays [], never None
                    expected_reset=expected_reset,
                )
            )
        else:
            # Nothing is dispatched, so the call must not hold its run as still
            # scoring: close its eval side. After a failed lookup it stays open
            # instead, so its evals read as pending and then time out visibly.
            def _mark_eval_side(metadata: dict) -> bool:
                if metadata.get("eval_started"):
                    return False
                metadata["eval_started"] = True
                if not lookup_failed:
                    metadata["eval_completed"] = True
                return True

            transaction.on_commit(
                lambda: locked_call_metadata_update(
                    call_id, _mark_eval_side, expected_reset=expected_reset
                ),
                robust=True,
            )


def _ensure_run_agent_is_voice(job: HostedHarnessJob) -> None:
    """Promote the run's agent definition to voice from definitive evidence.

    ``_resolve_scenario_modality`` runs at scenario-provision time, before the
    authoring contract is guaranteed persisted on the job, so a voice run can
    register a ``text`` agent definition and then render through the chat
    schema -- effectively disappearing from call-details.  A sealed recording
    is ground truth and arrives with the receipt, so correct the definition
    here (idempotent; text runs never reach this path).
    """
    run_test = getattr(job, "run_test", None)
    if run_test is None:
        return
    agent = run_test.agent_definition
    if agent is None:
        return
    if agent.agent_type != AgentDefinition.AgentTypeChoices.VOICE:
        fields = ["agent_type", "updated_at"]
        agent.agent_type = AgentDefinition.AgentTypeChoices.VOICE
        # Only the generated placeholder is rewritten, never a recorded prompt.
        if str(agent.description or "").startswith("SDK-provisioned text agent"):
            agent.description = "SDK-provisioned voice agent (ALK ingestion)."
            fields.insert(1, "description")
        agent.save(update_fields=fields)
    # Pre-allocated rows carry call_channel chat, which reads a voice call as chat.
    stale = [
        call
        for call in CallExecution.no_workspace_objects.filter(
            test_execution__run_test_id=run_test.id, deleted=False
        )
        if (call.call_metadata or {}).get("call_channel") == "chat"
    ]
    for call in stale:
        metadata = dict(call.call_metadata or {})
        metadata["call_channel"] = "livekit"
        call.call_metadata = metadata
    if stale:
        CallExecution.no_workspace_objects.bulk_update(stale, ["call_metadata"])


def _authoritative_benchmark_status(verdict: dict[str, Any]) -> str:
    if bool(verdict.get("errored")):
        return "errored"
    if str(verdict.get("grading_status") or "") == "ungraded" or bool(
        verdict.get("nl_assertions_ungraded")
    ):
        return "ungraded"
    return "passed" if bool(verdict.get("passed")) else "failed"


def _call_lifecycle_status(body: dict[str, Any]) -> str:
    """Keep call transport lifecycle separate from harness/eval outcome.

    A scenario can be ``failed`` or ``errored`` after a real call completed
    (for example, missing tool evidence).  When the sealed receipt contains a
    completed call interval, the call row must remain playable/completed and
    the outcome stays in ``harness_outcome_status`` and failure metadata.
    """
    outcome = body["status"]
    if outcome == "skipped":
        return CallExecution.CallStatus.CANCELLED
    failure = body.get("failure")
    if isinstance(failure, dict) and failure.get("code") == "user_canceled":
        # Stopped by the user during the call: cancelled, whatever part of the call ran.
        return CallExecution.CallStatus.CANCELLED
    if _call_never_connected(body):
        return CallExecution.CallStatus.FAILED
    call = body.get("call")
    if isinstance(call, dict) and call.get("started_at") and call.get("ended_at"):
        return CallExecution.CallStatus.COMPLETED
    if outcome in {"passed", "failed"} or outcome in _NEUTRAL_RECEIPT_STATUSES:
        return CallExecution.CallStatus.COMPLETED
    return CallExecution.CallStatus.FAILED


def _call_never_connected(body: dict[str, Any]) -> bool:
    call = body.get("call")
    if body["status"] != "errored" or not isinstance(call, dict):
        return False
    turns = call.get("turns")
    return isinstance(turns, int) and not isinstance(turns, bool) and turns == 0


def receipt_outcome_status(body: dict[str, Any]) -> str:
    """The receipt's status, or no_score when no sub-goal or evaluation passed or failed; an error stays an error."""
    # A worker's own check is reported beside the task's, never in the call's outcome.
    goals = [one for one in body.get("sub_goals") or [] if isinstance(one, dict)]
    results = {
        sub_goal_result(one)
        for one in goals
        if not is_worker_subject(one.get("subject"))
    }
    # Only worker checks: nothing measured the task itself.
    workers_only = not results and any(
        is_worker_subject(one.get("subject")) for one in goals
    )
    decided = any(
        isinstance(one, dict)
        and isinstance(one.get("passed"), bool)
        and not one.get("grading_error")
        for one in body.get("evaluations") or []
    )
    if (
        body["status"] == "passed"
        and (results & {"not_applicable", "inconclusive"} or workers_only)
        and not results & {"pass", "fail"}
        and not decided
    ):
        return "no_score"
    return str(body["status"])


# A sub-goal's pass or fail as `passed`; any other result has no pass or fail.
SUB_GOAL_PASSED: dict[str | None, bool] = {"pass": True, "fail": False}


def sub_goal_result(goal: Mapping[str, Any]) -> str | None:
    """pass, fail, not_applicable, inconclusive or unmeasured; a receipt from before verdicts reads from `held`."""
    if goal.get("verdict"):
        return str(goal["verdict"])
    if not isinstance(goal.get("held"), bool):
        return None
    return "pass" if goal["held"] else "fail"


# The checks of a trial's case its proof never verified on the run's versions, kept on the call (`unverified_checks`).
UNVERIFIED_KEY = "harness_unverified_checks"
UNVERIFIED_REASON = "This check was never verified for this scenario, so it does not count against the agent."
# In-memory marker placed by `graded_sub_goals` on sub-goals masked from the suite proof's `excused` list
# (stripped on raw/unmasked reads so readers distinguish proof excusal from unmeasured evidence structurally).
PROOF_EXCUSED_KEY = "proof_excused"


def case_key(allocation: Any) -> str:
    """The scenario key of the case a call ran: its execution's source scenario, else its registration's. A receipt's
    `scenario_key` names the execution (a trial's own key), never the case."""
    source = getattr(allocation, "source_scenario", None)
    return str(source.scenario_key if source is not None else allocation.scenario_key)


def case_proofs_for_versions(
    suite_version_id: Any,
    environment_version_id: Any,
    scenario_keys: Iterable[str],
    *,
    agent_version_id: Any = None,
) -> dict[str, dict[str, Any]]:
    """Current proof entry per scenario key for ``(suite_version_id,
    environment_version_id)`` in one query: ``agent_version_id``'s own entry when it has
    one, else the case's entry; none without a proof."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning.versions import OTHER_AGENTS

    keys = list(dict.fromkeys(scenario_keys))
    if not keys or not (suite_version_id and environment_version_id):
        return {}
    proofs = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=suite_version_id,
            environment_version_id=environment_version_id,
        )
        .values_list("proofs", flat=True)
        .first()
    ) or {}
    if not isinstance(proofs, Mapping) or not proofs:
        return {}
    by_token: dict[str, Any] = {}
    for key, entry in proofs.items():
        by_token.setdefault(scenario_token(key), entry)
    agent_id = str(agent_version_id)
    out: dict[str, dict[str, Any]] = {}
    for key in keys:
        entry = by_token.get(scenario_token(key))
        if not isinstance(entry, dict):
            continue
        own = (entry.get(OTHER_AGENTS) or {}).get(agent_id)
        out[key] = own if isinstance(own, dict) else entry
    return out


def never_verified(entry: Mapping[str, Any], *, calls_seen: bool = True) -> list[str]:
    """A proof entry's `excused` checks, less each that reads the agent's calls alone (`evidence` is exactly
    `tool_calls`) when a run sees those calls (`calls_seen`): it records them with their outcomes, so its verdict on
    such a check is the agent's. One that reads the world, or whose evidence the proof does not name, stays
    unverified."""
    evidence = entry.get("evidence")
    reads = evidence if isinstance(evidence, Mapping) else {}
    return sorted(
        str(one)
        for one in entry.get("excused") or []
        if not (
            calls_seen
            and isinstance(kinds := reads.get(one), list)
            and {str(kind) for kind in kinds} == {"tool_calls"}
        )
    )


def calls_seen(
    suite_version_id: Any,
    environment_version_id: Any,
    entries: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Whether a run of the pair sees the agent's tool calls: False when its `tool_routing` readiness reads Blocked or
    Unavailable (`uncaptured`). Read only when a proof excuses a check and names what it reads."""
    if not any(one.get("excused") and one.get("evidence") for one in entries.values()):
        return True
    from simulate.models import HarnessEnvironmentVersion, HarnessSuiteVersion
    from simulate.services.harness_scenario_lifecycle import uncaptured

    environment_version = (
        HarnessEnvironmentVersion.no_workspace_objects.select_related("job")
        .filter(id=environment_version_id)
        .first()
    )
    suite_version = HarnessSuiteVersion.no_workspace_objects.filter(
        id=suite_version_id
    ).first()
    if environment_version is None or suite_version is None:
        return True
    return "tool_calls" not in uncaptured(
        environment_version.job, suite_version, environment_version, entries
    )


def has_stored_tool_calls_data(provider_data: Any) -> bool:
    """Whether a call's ``provider_call_data`` holds tool calls its run captured."""
    if not isinstance(provider_data, Mapping):
        return False
    livekit_data = provider_data.get("livekit")
    if not isinstance(livekit_data, Mapping):
        return False
    tool_calls = livekit_data.get("tool_calls")
    return isinstance(tool_calls, (list, tuple)) and bool(tool_calls)


def unverified_pair(
    entries: Mapping[str, Mapping[str, Any]], seen: bool
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Unverified checks per scenario key, two ways: for a call that captured no tool calls, where readiness says
    whether the run sees them (``seen``), and for a call that captured some, which grades the checks that read only
    them. The one place the rule is written: a run's grading, its plan's warning and Epoch all read it here."""
    by_readiness = {
        key: names
        for key, entry in entries.items()
        if (names := never_verified(entry, calls_seen=seen))
    }
    by_captured = (
        by_readiness
        if seen
        else {
            key: names
            for key, entry in entries.items()
            if (names := never_verified(entry, calls_seen=True))
        }
    )
    return by_readiness, by_captured


def unverified_checks_pair_for_versions(
    suite_version_id: Any,
    environment_version_id: Any,
    scenario_keys: Iterable[str],
    *,
    agent_version_id: Any = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """`unverified_pair` for the pair's current proofs, in one proof read."""
    entries = case_proofs_for_versions(
        suite_version_id,
        environment_version_id,
        scenario_keys,
        agent_version_id=agent_version_id,
    )
    return unverified_pair(
        entries, calls_seen(suite_version_id, environment_version_id, entries)
    )


def unverified_checks_as_captured(
    suite_version_id: Any,
    environment_version_id: Any,
    scenario_keys: Iterable[str],
    with_calls: Collection[str],
    *,
    agent_version_id: Any = None,
) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
    """Each scenario key's unverified checks as its calls read them (the keys in ``with_calls`` captured tool calls,
    the rest follow readiness), and for each key in ``with_calls`` the names a stored list must drop: the checks
    unverified only for a call that captured none."""
    by_readiness, by_captured = unverified_checks_pair_for_versions(
        suite_version_id,
        environment_version_id,
        scenario_keys,
        agent_version_id=agent_version_id,
    )
    current = {
        key: names
        for key in {*by_readiness, *by_captured}
        if (names := (by_captured if key in with_calls else by_readiness).get(key))
    }
    calls_only = {
        key: set(by_readiness.get(key) or ()) - set(by_captured.get(key) or ())
        for key in with_calls
    }
    return current, calls_only


def unverified_checks_for_versions(
    suite_version_id: Any,
    environment_version_id: Any,
    scenario_keys: Iterable[str],
    *,
    agent_version_id: Any = None,
) -> dict[str, list[str]]:
    """Current unverified checks (`never_verified`) per scenario key for a call that captured no tool calls, from
    `case_proofs_for_versions`."""
    return unverified_checks_pair_for_versions(
        suite_version_id,
        environment_version_id,
        scenario_keys,
        agent_version_id=agent_version_id,
    )[0]


def unverified_checks_for_run(
    job: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> dict[str, list[str]]:
    """Current proof-excused checks per scenario key for ``job``'s suite and environment
    versions in one query."""
    return unverified_checks_for_versions(
        job.suite_version_id,
        job.environment_version_id,
        scenario_keys,
        agent_version_id=getattr(job, "agent_version_id", None),
    )


def unverified_checks(
    job: HostedHarnessJob, scenario_key: str, *, calls_captured: bool = False
) -> list[str]:
    """The checks the case's proof on the run's suite and environment versions could not verify (`never_verified`): the
    run's agent version's own entry when it has one, else the case's entry; none without a proof. A proof plays the
    reference, not the agent, so another version's still says which checks it could verify. ``calls_captured`` says the
    call captured tool calls, so its checks that read only them are graded whatever readiness reads."""
    current, _ = unverified_checks_as_captured(
        job.suite_version_id,
        job.environment_version_id,
        [scenario_key],
        [scenario_key] if calls_captured else (),
        agent_version_id=getattr(job, "agent_version_id", None),
    )
    return current.get(scenario_key, [])


def _strip_proof_excused_marker(body: dict[str, Any]) -> dict[str, Any]:
    """Strip any stray ``PROOF_EXCUSED_KEY`` from a receipt's sub-goals without copying
    when absent, so unverified checks can only be marked by ``graded_sub_goals``."""
    raw_sub_goals = body.get("sub_goals")
    if not isinstance(raw_sub_goals, list) or not any(
        isinstance(one, dict) and PROOF_EXCUSED_KEY in one for one in raw_sub_goals
    ):
        return body
    return {
        **body,
        "sub_goals": [
            (
                {k: v for k, v in one.items() if k != PROOF_EXCUSED_KEY}
                if isinstance(one, dict) and PROOF_EXCUSED_KEY in one
                else one
            )
            for one in raw_sub_goals
        ],
    }


def graded_sub_goals(sub_goals: list[Any], unverified: list[str]) -> list[Any]:
    """The sub-goals with each task and worker check the proof never verified read unmeasured, whether it held or not:
    what the proof never showed passes right behaviour and fails wrong behaviour is never the agent's pass or failure."""
    return [
        (
            {
                **goal,
                "held": None,
                "verdict": "unmeasured",
                "reason": UNVERIFIED_REASON,
                PROOF_EXCUSED_KEY: True,
            }
            if isinstance(goal, dict)
            and goal.get("name") in unverified
            and sub_goal_result(goal) in SUB_GOAL_PASSED
            else (
                {k: v for k, v in goal.items() if k != PROOF_EXCUSED_KEY}
                if isinstance(goal, dict) and PROOF_EXCUSED_KEY in goal
                else goal
            )
        )
        for goal in sub_goals
    ]


def graded_receipt(body: dict[str, Any], unverified: list[str]) -> dict[str, Any]:
    """The receipt as graded: each task check the proof never verified reads unmeasured, and a trial with one is never
    passed: it fails only on a verified check or an evaluation that failed, else it has no score. A trial that ended on
    a failure of the agent's keeps its status; one that ended on a failure of ours (any other domain) is errored, never
    the agent's failure."""
    clean = _strip_proof_excused_marker(body)
    if not unverified:
        return clean
    raw_sub_goals = list(clean.get("sub_goals") or [])
    sub_goals = graded_sub_goals(raw_sub_goals, unverified)
    status = body.get("status")
    failure = body.get("failure") if isinstance(body.get("failure"), dict) else None
    found = body.get("call")
    call: dict[str, Any] = found if isinstance(found, dict) else {}
    task_masked = [
        one
        for one in sub_goals
        if not (isinstance(one, dict) and is_worker_subject(one.get("subject")))
    ] != [
        one
        for one in raw_sub_goals
        if not (isinstance(one, dict) and is_worker_subject(one.get("subject")))
    ]
    if status in ("passed", "failed") and task_masked:
        if call.get("duplicate_commits"):
            # The world applied a write twice after the agent's answer was lost: the agent's failure.
            status = "failed"
        elif failure is not None:
            status = status if failure.get("domain") == "agent" else "errored"
        else:
            failing = any(
                isinstance(one, dict)
                and not is_worker_subject(one.get("subject"))
                and sub_goal_result(one) == "fail"
                for one in sub_goals
            ) or any(
                isinstance(one, dict)
                and one.get("passed") is False
                and not one.get("grading_error")
                for one in body.get("evaluations") or []
            )
            status = "failed" if failing else "no_score"
    return {**body, "sub_goals": sub_goals, "status": status}


def _cua_agent_acted(call_execution: Any) -> bool:
    """Whether a browser/desktop CUA call recorded agent actions in visual artifacts."""
    metadata = getattr(call_execution, "call_metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    visual = metadata.get("alk_visual_artifacts")
    if not isinstance(visual, Mapping):
        return False
    if "timeline" in visual and visual["timeline"] is not None:
        timeline = visual["timeline"]
        if isinstance(timeline, Mapping):
            steps = timeline.get("steps")
            return isinstance(steps, list) and bool(steps)
        if isinstance(timeline, list):
            return bool(timeline)
        return False
    rlds = visual.get("rlds_trajectory")
    if not isinstance(rlds, Mapping) or not rlds:
        return False
    if "size" not in rlds or rlds["size"] is None:
        return True
    size = rlds["size"]
    return isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0


def _is_passing_sub_goal(goal: Any) -> bool:
    if not isinstance(goal, Mapping):
        return False
    from simulate.services.run_results_v3_scoring import HARNESS_PASSED

    result = sub_goal_result(goal)
    if result is not None:
        return str(result).strip().lower() in HARNESS_PASSED
    return goal.get("passed") is True


def withheld_sub_goals(sub_goals: list[Any]) -> list[Any]:
    """Withhold passing sub-goals on a call the agent never answered; keep explicit failures."""
    out: list[Any] = []
    for goal in sub_goals:
        if _is_passing_sub_goal(goal):
            updated = {
                k: v
                for k, v in goal.items()
                if k not in ("passed", "result", PROOF_EXCUSED_KEY)
            }
            updated["held"] = None
            updated["verdict"] = "inconclusive"
            updated["reason"] = SILENT_AGENT_SKIP_REASON
            out.append(updated)
        else:
            out.append(goal)
    return out


def _is_failing_harness_entry(
    entry: Mapping[str, Any],
    spec: Any = None,
) -> bool:
    """Whether a harness evaluation or stored eval_outputs entry is an explicit failure."""
    from simulate.services.run_results_v3_scoring import (
        HARNESS_FAILED,
        NATIVE_FAILED,
        EvalScoringSpec,
        judge_stored_eval,
    )

    if entry.get("passed") is False:
        return True
    result_token = str(entry.get("result") or "").strip().lower()
    if result_token in NATIVE_FAILED or result_token in HARNESS_FAILED:
        return True
    sg_res = sub_goal_result(entry)
    if sg_res is not None and str(sg_res).strip().lower() in HARNESS_FAILED:
        return True
    eval_data = dict(entry)
    if "output" not in eval_data and eval_data.get("score") is not None:
        eval_data["output"] = eval_data["score"]
    if spec is not None:
        return judge_stored_eval(eval_data, spec).outcome == "failed"
    raw_threshold = (
        entry.get("pass_threshold")
        if entry.get("pass_threshold") is not None
        else entry.get("threshold")
    )
    if (
        isinstance(raw_threshold, (int, float))
        and not isinstance(raw_threshold, bool)
        and math.isfinite(float(raw_threshold))
        and 0.0 <= float(raw_threshold) <= 1.0
    ):
        entry_spec = EvalScoringSpec(
            output_type="percentage",
            threshold=float(raw_threshold),
            reverse_output=bool(entry.get("reverse_output", False)),
            choice_scores={},
        )
        return judge_stored_eval(eval_data, entry_spec).outcome == "failed"
    output = eval_data.get("output")
    if isinstance(output, bool):
        return output is False
    if isinstance(output, str):
        return output.strip().lower() in NATIVE_FAILED
    return False


def withheld_receipt_evaluations(evaluations: list[Any]) -> list[Any]:
    """Withhold passing/scored receipt evaluations on a silent call; preserve explicit failures."""
    out: list[Any] = []
    for ev in evaluations:
        if not isinstance(ev, Mapping):
            out.append(ev)
            continue
        if ev.get("grading_error") or _is_failing_harness_entry(ev):
            out.append(ev)
            continue
        updated = {k: v for k, v in ev.items() if k != "score"}
        updated["passed"] = None
        updated["result"] = "inconclusive"
        updated["reason"] = SILENT_AGENT_SKIP_REASON
        out.append(updated)
    return out


def withheld_receipt(body: dict[str, Any]) -> dict[str, Any]:
    """Withhold passing sub-goals, evaluations, and passing status on a silent call."""
    from simulate.services.run_results_v3_scoring import HARNESS_PASSED

    updated = dict(body)
    if isinstance(updated.get("sub_goals"), list):
        updated["sub_goals"] = withheld_sub_goals(updated["sub_goals"])
    if isinstance(updated.get("evaluations"), list):
        updated["evaluations"] = withheld_receipt_evaluations(updated["evaluations"])
    if str(updated.get("status") or "").strip().lower() in HARNESS_PASSED:
        updated["status"] = "inconclusive"
    return updated


def graded_call_receipt(metadata: Any) -> Any:
    """A call's stored receipt as graded (`graded_receipt`), from the unverified checks kept beside it."""
    receipt = (
        metadata.get("hosted_harness_receipt")
        if isinstance(metadata, Mapping)
        else None
    )
    unverified = metadata.get(UNVERIFIED_KEY) if isinstance(metadata, Mapping) else None
    if not isinstance(receipt, dict):
        return receipt
    if is_harness_verdict_withheld(metadata):
        receipt = withheld_receipt(receipt)
    return (
        graded_receipt(receipt, unverified)
        if unverified
        else _strip_proof_excused_marker(receipt)
    )


def _receipt_evaluations(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert hosted receipt checks to the platform's existing eval-output shape."""
    results: list[dict[str, Any]] = []
    for goal in body.get("sub_goals") or []:
        if not isinstance(goal, dict) or not goal.get("name"):
            continue
        result = sub_goal_result(goal)
        # Nothing decided this sub-goal (or nothing could measure it), which is not the same as deciding against it.
        # Publishing it would read as a failed, reasonless eval. Coverage carries the count.
        if result in (None, "unmeasured"):
            continue
        results.append(
            {
                "name": str(goal["name"]),
                "kind": "judge" if goal.get("judged") else "checkpoint",
                "passed": SUB_GOAL_PASSED.get(result),
                "reason": _truncate_sub_goal_reason(str(goal.get("reason") or "")),
                **({"result": result} if result not in ("pass", "fail") else {}),
                # A worker's own check, reported beside the task's: kept apart wherever results are listed.
                **(
                    {"subject": str(goal["subject"])}
                    if is_worker_subject(goal.get("subject"))
                    else {}
                ),
            }
        )
    for evaluation in body.get("evaluations") or []:
        if isinstance(evaluation, dict):
            results.append(dict(evaluation))
    return results


def _receipt_evaluation_coverage(body: dict[str, Any]) -> dict[str, int | bool]:
    """Describe whether every declared hosted judgement produced a verdict."""
    sub_goals = [item for item in body.get("sub_goals") or [] if isinstance(item, dict)]
    evaluations = [
        item for item in body.get("evaluations") or [] if isinstance(item, dict)
    ]
    expected = len(sub_goals) + len(evaluations)
    # An unmeasured sub-goal stays among those requested and is never counted as evaluated, passed or failed.
    unmeasured = sum(sub_goal_result(item) == "unmeasured" for item in sub_goals)
    executed = sum(
        sub_goal_result(item) not in (None, "unmeasured") for item in sub_goals
    ) + sum(not bool(item.get("grading_error")) for item in evaluations)
    return {
        "expected": expected,
        "executed": executed,
        "failed": max(0, expected - executed - unmeasured),
        "unmeasured": unmeasured,
        "complete": executed + unmeasured == expected,
    }


def _decode_artifact_text(data: bytes, *, field: str) -> str:
    """Decode an uploaded artifact, refusing bytes that are not UTF-8 without echoing them."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise HostedHarnessError(
            "invalid_jsonb_string",
            f"{field} is not valid UTF-8 text",
            status_code=400,
        ) from None


def _load_artifact_json(text: str, *, field: str) -> Any:
    """Parse artifact JSON, refusing unsupported numbers before any timing math."""

    def nonfinite(_token: str) -> float:
        raise HostedHarnessError(
            "invalid_jsonb_number",
            f"{field} contains a non-finite number",
            status_code=400,
        )

    def finite_float(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            nonfinite(token)
        return value

    def bounded_int(token: str) -> int:
        try:
            return int(token)
        except ValueError:
            # Python's integer digit limit raises ValueError, not JSONDecodeError.
            # Refuse it rather than treating it as legacy text or a skippable line.
            raise HostedHarnessError(
                "invalid_jsonb_number",
                f"{field} contains an integer exceeding the digit limit",
                status_code=400,
            ) from None

    return json.loads(
        text,
        parse_constant=nonfinite,
        parse_float=finite_float,
        parse_int=bounded_int,
    )


# The latest epoch second a timing value may name (9999-12-31T23:59:59Z). Bounding
# timing inputs keeps every derived offset within float and BigInteger range.
_MAX_TIMING_SECONDS = 253402300799


def _timing_number(value: Any, *, field: str, scale: float = 1.0) -> float | None:
    """A timing number from an artifact, or None when it is not a number.

    ``scale`` is 1000 for millisecond values. A number beyond any plausible
    timestamp (or too large for a float) is refused instead of overflowing the
    offset arithmetic or the stored offset column.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or abs(number) > _MAX_TIMING_SECONDS * scale:
        raise HostedHarnessError(
            "invalid_jsonb_number",
            f"{field} contains a timing value out of range",
            status_code=400,
        )
    return number


def _jsonl_lines(text: str) -> list[str]:
    """Split JSONL on newlines only; U+2028 and other separators belong to the data."""
    return [line.removesuffix("\r") for line in text.split("\n")]


def _relative_offset_ms(value: Any, *, seconds: bool, field: str) -> int | None:
    # Numeric strings are accepted by the drawer alongside JSON numbers.
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool):
        return None
    number = _timing_number(value, field=field, scale=1 if seconds else 1000)
    return None if number is None else round(number * 1000 if seconds else number)


def _rebased(
    value: dict[str, Any],
    base_time: float | None,
    *,
    field: str,
    call: CallExecution | None = None,
) -> dict[str, Any]:
    """A row with an epoch `at` placed on the transcript's clock as `start_time_ms`."""
    # Only the projection below may say when a bounded row was observed.
    value.pop("observed_start_time_ms", None)
    text = (
        call is not None
        and call.simulation_call_type == CallExecution.SimulationCallType.TEXT
    )
    if text and call is not None and base_time is None:
        base_time = _epoch_seconds(call.started_at)
    at = _timing_number(value.get("at"), field=field)
    epoch_ms = None
    if base_time is not None and at is not None and at > 0:
        epoch_ms = round((at - base_time) * 1000)
        value["start_time_ms"] = epoch_ms
    if not text or call is None:
        return value

    # Project one relative clock. Keeping stale aliases alongside the rebased
    # offset lets the drawer select a different time from the one stored here.
    return project_tool_times(
        value,
        wall_window_ms(call.started_at, call.ended_at),
        epoch_ms=epoch_ms,
        read_ms=lambda raw, seconds: _relative_offset_ms(
            raw, seconds=seconds, field=field
        ),
        # The worker record and the drawer's order read when it ran.
        keep_observed=True,
    )


def _read_hosted_json_artifact(
    artifact: HostedHarnessArtifact,
    *,
    field: str,
    prefetched_bytes: Mapping[str, bytes] | None = None,
) -> Any:
    response = None
    try:
        if prefetched_bytes is not None and artifact.object_key in prefetched_bytes:
            raw_bytes = prefetched_bytes[artifact.object_key]
        else:
            response = _get_artifact_object(artifact.object_key)
            raw_bytes = response.read()
        raw = _decode_artifact_text(raw_bytes, field=field)
        return _load_artifact_json(raw, field=field)
    except Exception:  # noqa: BLE001 - best-effort visual artifact read
        logger.warning(
            "failed reading hosted %s artifact %s", field, artifact.id, exc_info=True
        )
        return None
    finally:
        if response is not None:
            try:
                response.close()
                response.release_conn()
            except Exception:  # noqa: BLE001 - best-effort response cleanup
                logger.debug(
                    "failed closing hosted %s artifact response", field, exc_info=True
                )


_SAFE_REMOTE_BROWSER_TIMELINE_KEYS = (
    "provider",
    "session_id",
    "replay_ref",
    "context_mode",
    "egress_policy",
    "viewer_url",
)

_SENSITIVE_URL_QUERY_MARKERS = (
    "token",
    "secret",
    "key",
    "sig",
    "auth",
    "pass",
    "cred",
)

_VALID_SURFACE_MEASUREMENT_STATUSES = frozenset(
    choice for choice, _label in CallExecution.SurfaceMeasurementStatus.choices
)


def _sanitize_viewer_url(raw_url: str) -> str | None:
    """Return a credential-free http(s) viewer URL, or None if unsafe."""
    trimmed = raw_url.strip()
    if not trimmed or len(trimmed) > 2048:
        return None
    try:
        parsed = urlsplit(trimmed)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    safe_query = ""
    if parsed.query:
        kept_params = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if not any(marker in k.lower() for marker in _SENSITIVE_URL_QUERY_MARKERS)
        ]
        safe_query = urlencode(kept_params)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, safe_query, ""))


def sanitize_remote_browser_metadata(raw: Any) -> dict[str, Any] | None:
    """Return a sanitized remote-browser timeline metadata dict without credentials/tokens."""
    if not isinstance(raw, dict):
        return None
    sanitized: dict[str, Any] = {}
    for key in _SAFE_REMOTE_BROWSER_TIMELINE_KEYS:
        val = raw.get(key)
        if not isinstance(val, str):
            continue
        trimmed = val.strip()
        if not trimmed:
            continue
        if key == "viewer_url":
            safe_url = _sanitize_viewer_url(trimmed)
            if safe_url is not None:
                sanitized[key] = safe_url
        else:
            sanitized[key] = trimmed[:256]
    return sanitized or None


def extract_live_web_health(metadata: Any) -> dict[str, Any] | None:
    """Extract ``live_web_health`` dict from ingested call metadata if present."""
    if not isinstance(metadata, dict):
        return None
    visual = metadata.get("alk_visual_artifacts")
    if not isinstance(visual, dict):
        return None
    guards = visual.get("cua_guards")
    if isinstance(guards, dict) and isinstance(guards.get("live_web_health"), dict):
        return dict(guards["live_web_health"])
    if isinstance(visual.get("live_web_health"), dict):
        return dict(visual["live_web_health"])
    return None


def extract_surface_measurement_status(metadata: Any) -> str | None:
    """Return a valid ``CallExecution.SurfaceMeasurementStatus`` value from call metadata, or None."""
    if not isinstance(metadata, dict):
        return None
    candidates: list[Any] = []
    health = extract_live_web_health(metadata)
    if isinstance(health, dict):
        candidates.append(health.get("status"))
    visual = metadata.get("alk_visual_artifacts")
    if isinstance(visual, dict):
        guards = visual.get("cua_guards")
        if isinstance(guards, dict):
            candidates.append(guards.get("measurement_status"))
        candidates.append(visual.get("surface_measurement_status"))
    candidates.append(metadata.get("surface_measurement_status"))

    for raw in candidates:
        if isinstance(raw, str):
            normalized = raw.strip().lower()
            if normalized in _VALID_SURFACE_MEASUREMENT_STATUSES:
                return normalized
    return None


def extract_bot_challenge_step(metadata: Any) -> int | None:
    """Return the first step index where a bot challenge was observed, if any."""
    health = extract_live_web_health(metadata)
    candidates: list[Any] = []
    if isinstance(health, dict):
        candidates.append(health.get("first_seen_step"))
    if isinstance(metadata, dict):
        visual = metadata.get("alk_visual_artifacts")
        if isinstance(visual, dict):
            guards = visual.get("cua_guards")
            if isinstance(guards, dict):
                candidates.append(guards.get("bot_challenge_step"))
    for raw in candidates:
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
    return None


def live_web_run_metrics(
    test_execution: Any, *, only_if_present: bool = False
) -> dict[str, Any] | None:
    """Aggregate live-web measurement metrics for a ``TestExecution`` in one SQL query.

    ``measured_calls`` and ``measured_pass_rate`` exclude ``bot_challenge`` and
    ``provider_error`` from the denominator while retaining ``agent_induced_block``
    in the denominator as an agent failure. When ``only_if_present`` is True, returns
    ``None`` for runs with no ``surface_measurement_status`` recorded on any call.
    """
    from simulate.services.run_results_v3_scoring import (
        HARNESS_PASSED,
        WITHHELD_UNMEASURED_HARNESS_STATUSES,
    )

    test_execution_id = getattr(test_execution, "id", test_execution)
    status_enum = CallExecution.SurfaceMeasurementStatus
    terminal_statuses = (
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
    )
    not_withheld_q = Q(call_metadata__isnull=True) | ~Q(
        call_metadata__contains={HARNESS_VERDICT_WITHHELD_KEY: True}
    )
    not_excluded_withheld_q = (
        not_withheld_q
        | Q(surface_measurement_status=status_enum.AGENT_INDUCED_BLOCK)
        | Q(call_metadata__harness_outcome_status__isnull=True)
        | ~Q(
            call_metadata__harness_outcome_status__in=list(
                WITHHELD_UNMEASURED_HARNESS_STATUSES
            )
        )
    )
    measured_q = (
        Q(status__in=terminal_statuses)
        & (
            Q(
                surface_measurement_status__in=(
                    status_enum.MEASURED,
                    status_enum.AGENT_INDUCED_BLOCK,
                )
            )
            | Q(surface_measurement_status__isnull=True)
        )
        & not_excluded_withheld_q
    )
    passed_q = (
        measured_q
        & ~Q(surface_measurement_status=status_enum.AGENT_INDUCED_BLOCK)
        & Q(status=CallExecution.CallStatus.COMPLETED)
        & Q(call_metadata__harness_outcome_status__in=list(HARNESS_PASSED))
        & not_withheld_q
    )

    agg = CallExecution.no_workspace_objects.filter(
        test_execution_id=test_execution_id,
        deleted=False,
    ).aggregate(
        total_calls=Count("id"),
        surface_status_calls=Count(
            "id",
            filter=Q(surface_measurement_status__isnull=False),
        ),
        measured_calls=Count("id", filter=measured_q),
        passed_calls=Count("id", filter=passed_q),
        bot_challenge_count=Count(
            "id",
            filter=Q(surface_measurement_status=status_enum.BOT_CHALLENGE),
        ),
        provider_error_count=Count(
            "id",
            filter=Q(surface_measurement_status=status_enum.PROVIDER_ERROR),
        ),
        agent_induced_block_count=Count(
            "id",
            filter=Q(surface_measurement_status=status_enum.AGENT_INDUCED_BLOCK),
        ),
    )

    if only_if_present and int(agg["surface_status_calls"] or 0) == 0:
        return None

    total_calls = int(agg["total_calls"] or 0)
    measured_calls = int(agg["measured_calls"] or 0)
    passed_calls = int(agg["passed_calls"] or 0)
    bot_challenge_count = int(agg["bot_challenge_count"] or 0)
    provider_error_count = int(agg["provider_error_count"] or 0)
    agent_induced_block_count = int(agg["agent_induced_block_count"] or 0)

    return {
        "total_calls": total_calls,
        "measured_calls": measured_calls,
        "bot_challenge_count": bot_challenge_count,
        "provider_error_count": provider_error_count,
        "agent_induced_block_count": agent_induced_block_count,
        "bot_challenge_rate": (
            bot_challenge_count / total_calls if total_calls > 0 else 0.0
        ),
        "provider_error_rate": (
            provider_error_count / total_calls if total_calls > 0 else 0.0
        ),
        "measured_pass_rate": (
            passed_calls / measured_calls if measured_calls > 0 else None
        ),
    }


def live_web_run_metrics_from_rows(
    rows: Sequence[Mapping[str, Any]], *, only_if_present: bool = False
) -> dict[str, Any] | None:
    """Aggregate live-web measurement metrics from already-fetched call rows (zero SQL queries)."""
    status_enum = CallExecution.SurfaceMeasurementStatus
    terminal_statuses = {
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
    }
    total_calls = len(rows)
    surface_status_calls = 0
    measured_calls = 0
    passed_calls = 0
    bot_challenge_count = 0
    provider_error_count = 0
    agent_induced_block_count = 0
    for row in rows:
        sms = row.get("surface_measurement_status")
        call_status = row.get("status")
        if sms is not None:
            surface_status_calls += 1
            if sms == status_enum.BOT_CHALLENGE:
                bot_challenge_count += 1
            elif sms == status_enum.PROVIDER_ERROR:
                provider_error_count += 1
            elif sms == status_enum.AGENT_INDUCED_BLOCK:
                agent_induced_block_count += 1
        if call_status in terminal_statuses and (
            sms in (status_enum.MEASURED, status_enum.AGENT_INDUCED_BLOCK)
            or sms is None
        ):
            withheld_unmeasured = (
                bool(row["result_withheld_unmeasured"])
                if "result_withheld_unmeasured" in row
                else (
                    bool(row.get("result_verdict_withheld"))
                    and not bool(row.get("result_harness_failed"))
                )
            )
            if withheld_unmeasured and sms != status_enum.AGENT_INDUCED_BLOCK:
                continue
            measured_calls += 1
            if (
                sms != status_enum.AGENT_INDUCED_BLOCK
                and call_status == CallExecution.CallStatus.COMPLETED
                and bool(row.get("result_harness_passed"))
            ):
                passed_calls += 1
    if only_if_present and surface_status_calls == 0:
        return None
    return {
        "total_calls": total_calls,
        "measured_calls": measured_calls,
        "bot_challenge_count": bot_challenge_count,
        "provider_error_count": provider_error_count,
        "agent_induced_block_count": agent_induced_block_count,
        "bot_challenge_rate": (
            bot_challenge_count / total_calls if total_calls > 0 else 0.0
        ),
        "provider_error_rate": (
            provider_error_count / total_calls if total_calls > 0 else 0.0
        ),
        "measured_pass_rate": (
            passed_calls / measured_calls if measured_calls > 0 else None
        ),
    }


MAX_DOCUMENT_LAYER_ELEMENTS = 200
MAX_DOCUMENT_LAYERS_BYTES = 256 * 1024


def _json_byte_size(value: Any) -> int:
    return len(
        json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")
    )


def _bound_document_layers(
    raw: Any,
    *,
    max_elements: int = MAX_DOCUMENT_LAYER_ELEMENTS,
    max_bytes: int = MAX_DOCUMENT_LAYERS_BYTES,
) -> dict[str, Any] | list[Any] | None:
    """Copy and bound ``document_layers`` from a visual timeline to at most
    ``max_elements`` (200) elements and ``max_bytes`` (256 KB) serialized."""
    if isinstance(raw, list):
        items = list(raw[:max_elements])
        if _json_byte_size(items) <= max_bytes:
            return items
        lo, hi = 0, len(items)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_byte_size(items[:mid]) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        return items[:lo]
    if isinstance(raw, Mapping):
        doc = dict(raw)
        raw_elements = doc.get("elements")
        truncated = False
        if isinstance(raw_elements, list):
            elements = list(raw_elements[:max_elements])
            if len(raw_elements) > max_elements:
                truncated = True
            doc["elements"] = elements
            if truncated:
                doc["truncated"] = True
            if _json_byte_size(doc) <= max_bytes:
                return doc
            lo, hi = 0, len(elements)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                candidate = {**doc, "elements": elements[:mid], "truncated": True}
                if _json_byte_size(candidate) <= max_bytes:
                    lo = mid
                else:
                    hi = mid - 1
            bounded = {**doc, "elements": elements[:lo], "truncated": True}
            return bounded if _json_byte_size(bounded) <= max_bytes else None
        if _json_byte_size(doc) <= max_bytes:
            return doc
        return None
    return None


def _ingest_hosted_visual_artifacts(
    artifacts: list[HostedHarnessArtifact],
    metadata: dict[str, Any],
    *,
    prefetched_bytes: Mapping[str, bytes] | None = None,
) -> None:
    """Persist uploaded Browser/CUA visual artifacts into ``call_metadata["alk_visual_artifacts"]``."""
    video = next(
        (item for item in artifacts if item.kind in ("recording_video", "video")), None
    )
    timeline_art = next(
        (item for item in artifacts if item.kind == "visual_timeline"), None
    )
    guards_art = next((item for item in artifacts if item.kind == "cua_guards"), None)
    rlds_art = next(
        (item for item in artifacts if item.kind == "rlds_trajectory"), None
    )
    shots = [item for item in artifacts if item.kind == "screenshot"]
    if not any([video, timeline_art, guards_art, rlds_art, shots]):
        return

    visual = dict(metadata.get("alk_visual_artifacts") or {})
    if video is not None:
        is_private_video = video.object_key.startswith(PRIVATE_PREFIXES)
        rec_video: dict[str, Any] = {
            "object_key": video.object_key,
            "sha256": video.sha256,
            "content_type": video.content_type,
        }
        if is_private_video:
            rec_video["private"] = True
            visual.pop("video_url", None)
        else:
            vurl = get_object_url(UPLOAD_BUCKET_NAME, video.object_key)
            visual["video_url"] = vurl
            rec_video["url"] = vurl
            rec_video["recording_url"] = vurl
        visual["recording_video"] = rec_video
    if timeline_art is not None:
        parsed_tl = _read_hosted_json_artifact(
            timeline_art,
            field="visual timeline",
            prefetched_bytes=prefetched_bytes,
        )
        if isinstance(parsed_tl, (dict, list)):
            if isinstance(parsed_tl, dict) and "remote_browser" in parsed_tl:
                parsed_tl = dict(parsed_tl)
                sanitized_rb = sanitize_remote_browser_metadata(
                    parsed_tl.get("remote_browser")
                )
                if sanitized_rb is not None:
                    parsed_tl["remote_browser"] = sanitized_rb
                    visual["remote_browser"] = sanitized_rb
                else:
                    parsed_tl.pop("remote_browser", None)
            if isinstance(parsed_tl, dict):
                if "document_layers" in parsed_tl:
                    parsed_tl = dict(parsed_tl)
                    bounded_layers = _bound_document_layers(
                        parsed_tl.pop("document_layers", None)
                    )
                    if bounded_layers is not None:
                        visual["document_layers"] = bounded_layers
            visual["timeline"] = parsed_tl
            if isinstance(parsed_tl, dict):
                if parsed_tl.get("surface"):
                    visual["surface"] = str(parsed_tl["surface"])
                if parsed_tl.get("works_by"):
                    visual["works_by"] = str(parsed_tl["works_by"])
                if parsed_tl.get("viewport"):
                    visual["viewport"] = parsed_tl["viewport"]
                if isinstance(parsed_tl.get("site_changes"), list):
                    visual["site_changes"] = parsed_tl["site_changes"]
                if isinstance(parsed_tl.get("allowed_sites"), list):
                    visual["allowed_sites"] = parsed_tl["allowed_sites"]
    if guards_art is not None:
        parsed_guards = _read_hosted_json_artifact(
            guards_art, field="cua guards", prefetched_bytes=prefetched_bytes
        )
        if isinstance(parsed_guards, dict):
            visual["cua_guards"] = parsed_guards
            if isinstance(parsed_guards.get("live_web_health"), dict):
                visual["live_web_health"] = dict(parsed_guards["live_web_health"])
    if rlds_art is not None:
        is_parquet = "parquet" in str(rlds_art.content_type or "").lower()
        rlds_meta: dict[str, Any] = {
            "schema_version": "alk.rlds-verl.v1",
            "object_key": rlds_art.object_key,
            "sha256": rlds_art.sha256,
            "format": "parquet" if is_parquet else "jsonl",
            "size": rlds_art.size,
        }
        visual["rlds_trajectory"] = rlds_meta
    timeline_steps = (
        visual.get("timeline", {}).get("steps")
        if isinstance(visual.get("timeline"), dict)
        else (
            visual.get("timeline") if isinstance(visual.get("timeline"), list) else []
        )
    )
    frame_meta_map: dict[str, dict[str, Any]] = {}
    if isinstance(timeline_steps, list):
        for step_idx, step_obj in enumerate(timeline_steps):
            if not isinstance(step_obj, dict):
                continue
            raw_step = step_obj.get("step")
            step_num = (
                raw_step
                if isinstance(raw_step, int) and not isinstance(raw_step, bool)
                else None
            )
            raw_at = step_obj.get("at")
            if raw_at is None:
                raw_at = step_obj.get("t_s")
            at_val = (
                raw_at
                if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool)
                else None
            )
            raw_frame_kind = step_obj.get("frame_kind")
            frame_kind = (
                raw_frame_kind.strip()
                if isinstance(raw_frame_kind, str) and raw_frame_kind.strip()
                else None
            )
            for role_order, (ref_key, frame_role) in enumerate(
                (("before_frame", "before"), ("after_frame", "after"))
            ):
                ref = step_obj.get(ref_key)
                if isinstance(ref, str) and ref.startswith("frames/"):
                    prefix = ref.removeprefix("frames/").split(".", 1)[0].lower()
                    if len(prefix) >= 8 and prefix not in frame_meta_map:
                        frame_meta_map[prefix] = {
                            "order": (step_idx, role_order),
                            "step": step_num,
                            "frame_ref": ref,
                            "frame_role": frame_role,
                            "frame_kind": frame_kind,
                            "at": at_val,
                        }

    def _lookup_frame_meta(sha256: str | None) -> dict[str, Any] | None:
        full = str(sha256 or "").lower()
        if not full:
            return None
        hit = frame_meta_map.get(full[:16])
        if hit is not None:
            return hit
        for prefix, meta in frame_meta_map.items():
            if full.startswith(prefix):
                return meta
        return None

    # Content-addressed dedupe on (job, sha256) can attach a shared PNG to an earlier scenario;
    # resolve any timeline-referenced screenshot prefixes across the same job.
    known_shas = [str(shot.sha256 or "").lower() for shot in shots]
    missing_prefixes = [
        p for p in frame_meta_map if not any(sha.startswith(p) for sha in known_shas)
    ]
    if missing_prefixes and artifacts:
        job_id = getattr(artifacts[0], "job_id", None)
        if job_id is not None:
            for prefix in missing_prefixes:
                shared = (
                    HostedHarnessArtifact.no_workspace_objects.filter(
                        job_id=job_id,
                        kind="screenshot",
                        sha256__startswith=prefix,
                    )
                    .order_by("created_at")
                    .first()
                )
                if shared is not None and all(s.id != shared.id for s in shots):
                    shots.append(shared)
                    known_shas.append(str(shared.sha256 or "").lower())
    if shots:

        def _shot_sort_key(shot: HostedHarnessArtifact) -> tuple[int, int, int]:
            meta = _lookup_frame_meta(shot.sha256)
            if meta is None:
                return (1, 0, 0)
            step_idx, role_order = meta["order"]
            return (0, step_idx, role_order)

        ordered_shots = sorted(shots, key=_shot_sort_key)
        built_shots = []
        for idx, shot in enumerate(ordered_shots):
            frame_meta = _lookup_frame_meta(shot.sha256) or {}
            is_private_shot = shot.object_key.startswith(PRIVATE_PREFIXES)
            entry: dict[str, Any] = {
                "index": idx,
                "object_key": shot.object_key,
                "sha256": shot.sha256,
                "content_type": shot.content_type,
            }
            if is_private_shot:
                entry["private"] = True
            else:
                entry["url"] = get_object_url(UPLOAD_BUCKET_NAME, shot.object_key)
            if frame_meta.get("step") is not None:
                entry["step"] = frame_meta["step"]
            if frame_meta.get("frame_ref") is not None:
                entry["frame_ref"] = frame_meta["frame_ref"]
            if frame_meta.get("frame_role") is not None:
                entry["frame_role"] = frame_meta["frame_role"]
            if frame_meta.get("frame_kind") is not None:
                entry["frame_kind"] = frame_meta["frame_kind"]
            if frame_meta.get("at") is not None:
                entry["at"] = frame_meta["at"]
            built_shots.append(entry)
        visual["screenshots"] = built_shots
    visual.setdefault("surface", "browser")
    metadata["alk_visual_artifacts"] = visual
    measurement_status = extract_surface_measurement_status(metadata)
    if measurement_status is not None:
        visual["surface_measurement_status"] = measurement_status


def parse_hosted_tool_trace_rows(
    artifact: HostedHarnessArtifact,
    *,
    prefetched_bytes: Mapping[str, bytes] | None = None,
) -> list[dict[str, Any]]:
    """Read tool calls from a sealed tool_trace, excluding the kit's stray_calls summary."""
    response = None
    try:
        if prefetched_bytes is not None and artifact.object_key in prefetched_bytes:
            raw_bytes = prefetched_bytes[artifact.object_key]
        else:
            response = _get_artifact_object(artifact.object_key)
            raw_bytes = response.read()
        raw = _decode_artifact_text(raw_bytes, field="tool trace artifact")
        tool_name_keys = {"name", "tool", "tool_name"}
        rows: list[dict[str, Any]] = []
        for line in _jsonl_lines(raw):
            if not line.strip():
                continue
            try:
                value = _load_artifact_json(line, field="tool trace artifact")
            except json.JSONDecodeError:
                continue
            if not isinstance(value, dict):
                continue
            if "stray_calls" in value and tool_name_keys.isdisjoint(value):
                continue
            rows.append(value)
        return rows
    finally:
        if response is not None:
            response.close()
            response.release_conn()


MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS = 16


@dataclass
class _ToolTraceLookup:
    """Whether a tool-trace lookup that found no trace read every candidate."""

    conclusive: bool = True


def manifest_tool_trace_artifact(
    job: HostedHarnessJob,
    scenario_key: str,
    *,
    attempt_id: object = None,
) -> tuple[HostedHarnessArtifact | None, bool]:
    """Resolve a scenario's tool_trace from the latest upload manifest in scope."""
    queryset = HostedHarnessManifest.no_workspace_objects.filter(attempt__job=job)
    if attempt_id is not None:
        try:
            parsed_attempt_id = UUID(str(attempt_id))
        except ValueError:
            return None, False
        queryset = queryset.filter(attempt_id=parsed_attempt_id)
    latest_body = (
        queryset.order_by("-attempt__attempt_number", "-created_at", "-id")
        .values_list("body", flat=True)
        .first()
    )
    if latest_body is None:
        return None, False
    if not isinstance(latest_body, dict):
        return None, True
    matched_digest: str | None = None
    for entry in latest_body.get("entries") or []:
        if (
            isinstance(entry, dict)
            and entry.get("kind") == "tool_trace"
            and entry.get("scenario_key") == scenario_key
        ):
            digest = str(entry.get("artifact_id") or "").removeprefix("sha256:").strip()
            if digest:
                matched_digest = digest
    if not matched_digest:
        return None, True
    artifact = HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, sha256=matched_digest, kind="tool_trace"
    ).first()
    return artifact, True


def _rerun_started_at(job: HostedHarnessJob, attempt_id: object) -> datetime | None:
    if attempt_id is None:
        return None
    try:
        parsed_attempt_id = UUID(str(attempt_id))
    except ValueError:
        return None
    attempt = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            id=parsed_attempt_id, job=job, attempt_number__gt=1
        )
        .only("created_at")
        .first()
    )
    return attempt.created_at if attempt else None


def _select_and_read_hosted_tool_trace(
    job: HostedHarnessJob,
    scenario_key: str,
    base_time: float | None,
    call_execution_id: str,
    *,
    attempt_id: object = None,
    lookup: _ToolTraceLookup | None = None,
    prefetched_bytes: Mapping[str, bytes] | None = None,
    call: CallExecution | None = None,
) -> tuple[HostedHarnessArtifact | None, list[dict[str, Any]] | None]:
    manifest_present = False
    if attempt_id is not None:
        manifest_artifact, manifest_present = manifest_tool_trace_artifact(
            job, scenario_key, attempt_id=attempt_id
        )
        if manifest_artifact is not None:
            return manifest_artifact, _read_hosted_tool_trace(
                manifest_artifact,
                base_time,
                call_execution_id=call_execution_id,
                prefetched_bytes=prefetched_bytes,
                call=call,
            )

    artifacts = HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, kind="tool_trace"
    )
    rerun_start = _rerun_started_at(job, attempt_id)
    if rerun_start is not None:
        artifacts = artifacts.filter(created_at__gte=rerun_start)
    latest_artifact = (
        artifacts.filter(scenario_key=scenario_key).order_by("created_at", "id").last()
    )
    if latest_artifact is not None:
        # The scenario's newest trace is authoritative; never fall back to older attempts or scan siblings.
        return latest_artifact, _read_hosted_tool_trace(
            latest_artifact,
            base_time,
            call_execution_id=call_execution_id,
            prefetched_bytes=prefetched_bytes,
            call=call,
        )

    if not manifest_present and attempt_id is None:
        manifest_artifact, manifest_present = manifest_tool_trace_artifact(
            job, scenario_key
        )
        if manifest_artifact is not None:
            return manifest_artifact, _read_hosted_tool_trace(
                manifest_artifact,
                base_time,
                call_execution_id=call_execution_id,
                prefetched_bytes=prefetched_bytes,
                call=call,
            )

    if manifest_present:
        return None, [] if rerun_start is not None else None

    scanned = 0
    for artifact in artifacts.filter(size__gt=0).order_by("-created_at", "-id")[
        :MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS
    ]:
        scanned += 1
        try:
            rows = parse_hosted_tool_trace_rows(
                artifact, prefetched_bytes=prefetched_bytes
            )
        except (HostedHarnessError, S3Error):
            if lookup is not None:
                lookup.conclusive = False
            continue
        filtered = filter_tool_calls_for_call(
            rows, call_execution_id, require_identified=True
        )
        if filtered:
            calls = [
                _rebased(value, base_time, field="tool trace artifact", call=call)
                for value in filtered
            ]
            return artifact, cast(list[dict[str, Any]], storable_jsonb_strings(calls))

    if lookup is not None and scanned >= MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS:
        # Older sibling traces were never read; one of them may hold this call.
        lookup.conclusive = False
    return None, [] if rerun_start is not None else None


def _read_hosted_tool_trace(
    artifact: HostedHarnessArtifact,
    base_time: float | None,
    *,
    call_execution_id: str | None = None,
    prefetched_bytes: Mapping[str, bytes] | None = None,
    call: CallExecution | None = None,
) -> list[dict[str, Any]]:
    """Read the sealed JSONL tool trace into the authorized call detail payload.

    A call's epoch ``at`` is rebased onto the transcript's clock, so the call
    sits at its turn in the transcript and playback reaches it.
    """
    rows = parse_hosted_tool_trace_rows(artifact, prefetched_bytes=prefetched_bytes)
    if call_execution_id is not None:
        rows = filter_tool_calls_for_call(rows, call_execution_id)
    calls = [
        _rebased(value, base_time, field="tool trace artifact", call=call)
        for value in rows
    ]
    # These calls are stored in provider_call_data. Malformed lines are skipped
    # above; text Postgres cannot store is stored cleaned, as for the transcript,
    # so it does not refuse the graded receipt. The sealed artifact is unchanged.
    return cast(list[dict[str, Any]], storable_jsonb_strings(calls))


_TARGET_TOKEN_FIELDS = {
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
    "total_tokens": "total_tokens",
}


def _apply_target_metrics(call: CallExecution, target: dict[str, Any] | None) -> None:
    """Store provider-reported identity, cost, latency and tokens.

    These go in the customer fields the native Vapi flow fills, never in ``cost_cents`` (the
    platform's own cost). A rerun reuses this row, so a receipt without them clears the last
    attempt's provider ID, cost and latency instead of leaving them attached to another call.
    """
    target = target or {}
    call.customer_call_id = target.get("provider_call_id")
    call.customer_cost_cents = target.get("cost_cents")
    latency = dict(target.get("latency") or {})
    turns = latency.pop("turns", [])
    call.customer_latency_metrics = (
        {"systemMetrics": latency, "turnLatencies": turns} if latency or turns else None
    )
    usage = target.get("usage") or {}
    metrics = dict(call.conversation_metrics_data or {})
    for field_name in _TARGET_TOKEN_FIELDS.values():
        metrics.pop(field_name, None)
    for source, field_name in _TARGET_TOKEN_FIELDS.items():
        if usage.get(source) is not None:
            metrics[field_name] = usage[source]
    call.conversation_metrics_data = metrics
    metadata = dict(getattr(call, "call_metadata", None) or {})
    provider_end_reason = target.get("provider_end_reason")
    if isinstance(provider_end_reason, str) and provider_end_reason.strip():
        metadata["provider_end_reason"] = provider_end_reason.strip()
    else:
        metadata.pop("provider_end_reason", None)
    call.call_metadata = metadata


_CHAT_ASKING_ROLES = frozenset({"user", "customer", "actor", "task"})


def _apply_chat_metrics(call: CallExecution, *, chat_stored: bool) -> None:
    """Store a text call's tokens and agent response time from its stored chat.

    Native chat calls sum these from their chat messages when the conversation ends; a hosted
    text call never did, so its tokens and latency read as missing. Tokens the target reported
    in its receipt win over the messages' estimate. Only a chat this receipt stored is counted:
    a receipt without a transcript clears the last attempt's latency, and turns without timing
    leave it missing rather than zero.
    """
    metrics = dict(call.conversation_metrics_data or {})
    metrics.pop("avg_latency_ms", None)
    if chat_stored:
        stored = ChatMessageModel.objects.filter(call_execution=call).aggregate(
            count=Count("id"),
            total=Sum("tokens"),
            simulator=Sum("tokens", filter=Q(role=ChatMessageModel.RoleChoices.USER)),
            agent=Sum("tokens", filter=Q(role=ChatMessageModel.RoleChoices.ASSISTANT)),
            latency=Avg("latency_ms"),
        )
        reported = any(
            metrics.get(field) is not None for field in _TARGET_TOKEN_FIELDS.values()
        )
        if stored["count"] and not reported:
            # The native convention: input is the simulator's side, output the agent's.
            metrics["total_tokens"] = stored["total"] or 0
            metrics["input_tokens"] = stored["simulator"] or 0
            metrics["output_tokens"] = stored["agent"] or 0
        if stored["latency"] is not None:
            metrics["avg_latency_ms"] = int(round(stored["latency"]))
    call.conversation_metrics_data = metrics


def _apply_receipt_turn_count(
    call: CallExecution, call_data: dict[str, Any] | None
) -> None:
    """Store a text call's turn count from its receipt.

    Voice calls derive their counts from the stored transcript; a text call
    never does, so without this its ``turn_count`` reads as missing and the
    run's average turn count as 0. The receipt's ``turns`` counts exchanges,
    the same meaning as a native chat call's ``turn_count``. A rerun reuses
    the row, so a receipt without a call clears the last attempt's count.
    """
    metrics = dict(call.conversation_metrics_data or {})
    turns = (call_data or {}).get("turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0:
        metrics["turn_count"] = turns
    else:
        metrics.pop("turn_count", None)
    call.conversation_metrics_data = metrics


def _epoch_seconds(value: Any) -> float | None:
    """Epoch seconds for a datetime or ISO string; None when it can't be read."""
    if isinstance(value, str):
        value = parse_datetime(value)
    return value.timestamp() if isinstance(value, datetime) else None


# Where a call keeps its world actors' actions, sealed in the transcript beside the actors.
WORLD_ACTIONS_KEY = "harness_world_actions"
# What started a call that no person began: the scenario's own task.
STARTED_BY_KEY = "harness_started_by"
STARTED_BY_TASK = "task"
# The most entries one list from the sandbox may add to a call's metadata; the rest is dropped, not stored.
MAX_RECORDED_ENTRIES = 500
# Longest text one field of a record change keeps, as the harness cuts it: a document column from an older harness or
# another producer would otherwise ride whole into the call's metadata.
MAX_CHANGE_VALUE_CHARS = 2000


def _entries(raw: object) -> list[dict[str, Any]]:
    """A sandbox list's dict entries, at most MAX_RECORDED_ENTRIES of them, in their order."""
    if not isinstance(raw, list):
        return []
    return [one for one in raw if isinstance(one, dict)][:MAX_RECORDED_ENTRIES]


def _call_actor_record(raw: object) -> CallCallActors | None:
    """The transcript's actor record, keeping only the entries of its three lists."""
    if not isinstance(raw, dict):
        return None
    record = cast(
        CallCallActors,
        {
            key: _entries(raw[key])
            for key in ("resolved", "summary", "events")
            if isinstance(raw.get(key), list)
        },
    )
    return record or None


_START_STATES = ("seeded", "differs", "unknown")
_START_BASELINES = ("sealed_seed", "first_trial")


def _shown_record(row: object) -> object:
    """A record in a change with each field's text cut at MAX_CHANGE_VALUE_CHARS, saying how much was cut."""
    if not isinstance(row, dict):
        return row
    shown: dict[str, Any] = {}
    for name, value in row.items():
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, default=str)
            if isinstance(value, (dict, list))
            else None
        )
        if text is not None and len(text) > MAX_CHANGE_VALUE_CHARS:
            value = f"{text[:MAX_CHANGE_VALUE_CHARS]}... ({len(text) - MAX_CHANGE_VALUE_CHARS} more characters)"
        shown[str(name)] = value
    return shown


def _shown_change(change: dict[str, Any]) -> dict[str, Any]:
    return {
        **change,
        **{
            side: _shown_record(change[side])
            for side in ("before", "after")
            if side in change
        },
    }


def _world_change_fields(world: dict[str, Any]) -> dict[str, Any]:
    """World changes beyond each participant's attempts: why they were not recorded (an agent whose tools run
    inside it), whether they could be read, the records before and after, and whether the trial started from the
    seeded records. Lists are capped at MAX_RECORDED_ENTRIES; what is cut is counted in `truncated`."""
    kept: dict[str, Any] = {}
    if world.get("recorded") is False:
        kept["recorded"] = False
        kept["why"] = str(world.get("why") or "")[:64]
    elif world.get("door") is True:
        # A door stood for these counts; a record without this is from before the harness said so.
        kept["door"] = True
        if world.get("worker_channels") is True:
            # And it held each separate worker on its own channel: the only evidence a worker was held.
            kept["worker_channels"] = True
    if world.get("stopped_workers_unreadable") is True:
        # Which workers the harness stopped could not be read: never read as "none was".
        kept["stopped_workers_unreadable"] = True
    records = world.get("records")
    if world.get("unreadable") or (
        isinstance(records, dict) and records.get("unreadable")
    ):
        kept["unreadable"] = True
    elif isinstance(records, dict):
        changes = [one for one in records.get("changes") or [] if isinstance(one, dict)]
        try:
            truncated = max(int(records.get("truncated") or 0), 0)
        except (TypeError, ValueError):
            truncated = 0
        kept["records"] = {
            "changes": [_shown_change(one) for one in changes[:MAX_RECORDED_ENTRIES]],
            "skipped": _entries(records.get("skipped")),
            "truncated": truncated + max(len(changes) - MAX_RECORDED_ENTRIES, 0),
        }
    end_state = world.get("end_state_artifact")
    if isinstance(end_state, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", end_state):
        kept["end_state_artifact"] = end_state
    start = world.get("start")
    if isinstance(start, dict) and start.get("state") in _START_STATES:
        kept["start"] = {
            "state": start["state"],
            "tables": [
                str(one) for one in start.get("tables") or [] if isinstance(one, str)
            ][:MAX_RECORDED_ENTRIES],
            **(
                {"against": start["against"]}
                if start.get("against") in _START_BASELINES
                else {}
            ),
        }
    return kept


def _placed_world_actions(
    metadata: dict[str, Any] | None,
    base_time: float | None,
    *,
    call: CallExecution | None = None,
) -> float | None:
    """The world actors' actions put on the transcript's clock; returns that clock's base."""
    for action in (metadata or {}).get(WORLD_ACTIONS_KEY) or []:
        _rebased(action, base_time, field="world actions", call=call)
    return base_time


def _ingest_hosted_transcript(
    call: CallExecution,
    artifact: HostedHarnessArtifact,
    metadata: dict[str, Any] | None = None,
    *,
    prefetched_bytes: Mapping[str, bytes] | None = None,
) -> float | None:
    """Materialize the sealed transcript artifact into the normal call transcript model.

    The v2 producer emits structured JSON.  Raw text remains supported for artifacts uploaded by
    older guests, so upgrading the platform does not invalidate already-running attempts.
    Returns the epoch second the stored turn offsets are measured from, when the turns are timed.
    """
    base_time = None
    response = None
    try:
        if prefetched_bytes is not None and artifact.object_key in prefetched_bytes:
            raw_bytes = prefetched_bytes[artifact.object_key]
        else:
            response = _get_artifact_object(artifact.object_key)
            raw_bytes = response.read()
        raw = _decode_artifact_text(raw_bytes, field="transcript artifact")
        try:
            payload = _load_artifact_json(raw, field="transcript artifact")
        except json.JSONDecodeError:
            payload = {"transcript": raw, "messages": []}
        # An agent's reply can hold U+0000 or half of an emoji. The rendered call
        # keeps the rest of that text rather than refusing the graded receipt; the
        # sealed artifact and the signed receipt stay as they were verified.
        payload = storable_jsonb_strings(payload)
        messages = payload.get("messages") if isinstance(payload, dict) else []
        call_execution_id = str(call.id)
        # Who else was in the call, who took part and when; a rerun without them clears it.
        if metadata is not None:
            record = _call_actor_record(
                payload.get("call_actors") if isinstance(payload, dict) else None
            )
            if record:
                metadata["harness_call_actors"] = record
            else:
                metadata.pop("harness_call_actors", None)
            # World actors' actions are theirs, never the agent's tool calls; placed on the clock once it is known.
            world = payload.get("world_actors") if isinstance(payload, dict) else None
            actions = world.get("actions") if isinstance(world, dict) else None
            actions = filter_tool_calls_for_call(_entries(actions), call_execution_id)
            if actions:
                metadata[WORLD_ACTIONS_KEY] = actions
            else:
                metadata.pop(WORLD_ACTIONS_KEY, None)
            trial: dict[str, Any] = {
                key: _entries(world.get(key))
                for key in (
                    "state_changes",
                    "decisions",
                    "approvals",
                    "usage",
                    "duplicates",
                    "shared_records",
                    "stopped_workers",
                    "unenforced_deadlines",
                )
                if isinstance(world, dict) and isinstance(world.get(key), list)
            }
            if "state_changes" in trial:
                trial["state_changes"] = filter_tool_calls_for_call(
                    trial["state_changes"], call_execution_id
                )
            # Whether the harness cut the list of shared records, as it sealed it beside the list.
            if isinstance(world, dict) and isinstance(
                world.get("shared_records_truncated"), bool
            ):
                trial["shared_records_truncated"] = world["shared_records_truncated"]
            # The limits the trial ran with, so the record says which applied.
            if isinstance(world, dict) and isinstance(world.get("limits"), dict):
                trial["limits"] = _actor_limits(world["limits"])
            if isinstance(world, dict):
                trial.update(_world_change_fields(world))
            # What the person should know about how the trial ran, e.g. a fault that did not take effect.
            notices = payload.get("notices") if isinstance(payload, dict) else None
            notices = [
                # A fault's notice names its action, call and mode; evidence_incomplete counts the pieces instead.
                {
                    **{
                        key: one.get(key)
                        for key in (
                            "code",
                            "message",
                            "action",
                            "on_call",
                            "mode",
                            "count",
                        )
                        if key in one
                    },
                    # The workers a notice names, e.g. a separate worker that bypassed its channel.
                    **(
                        {"workers": one["workers"]}
                        if isinstance(one.get("workers"), list)
                        and all(isinstance(worker, str) for worker in one["workers"])
                        else {}
                    ),
                }
                for one in _entries(notices)
                if isinstance(one.get("message"), str)
            ]
            if notices:
                trial["notices"] = notices
            if any(trial.values()):
                metadata[TRIAL_STATE_KEY] = trial
            else:
                metadata.pop(TRIAL_STATE_KEY, None)
        # Guests predating the structured transcript contract uploaded the
        # rendered `customer: ...` / `agent: ...` text. Preserve visibility for
        # those in-flight and retained runs while all new guests emit JSON.
        if (
            call.simulation_call_type == CallExecution.SimulationCallType.TEXT
            and not messages
            and isinstance(payload, dict)
            and payload.get("transcript")
        ):
            messages = []
            for line in str(payload["transcript"]).splitlines():
                speaker, separator, content = line.partition(":")
                if separator and speaker.strip().lower() in {"customer", "agent"}:
                    messages.append(
                        {
                            "role": (
                                "user"
                                if speaker.strip().lower() == "customer"
                                else "assistant"
                            ),
                            "content": content.strip(),
                        }
                    )
        if (
            call.simulation_call_type == CallExecution.SimulationCallType.TEXT
            and isinstance(messages, list)
        ):
            from simulate.services.alk_simulate_ingestion import (
                _store_alk_chat_messages,
            )

            # Turns carry the epoch second they were delivered (`at`), on the tool trace's
            # clock, so turns and tool calls are measured from one base into one timeline.
            def sent_at(message: dict) -> float | None:
                value = _timing_number(message.get("at"), field="transcript artifact")
                return value if value is not None and value > 0 else None

            messages = [
                message
                for message in messages
                if isinstance(message, dict) and message.get("content") is not None
            ]
            sent = [at for at in map(sent_at, messages) if at is not None]
            if sent:
                call_start = _epoch_seconds(call.started_at)
                # `at` is an absolute delivery time. An early turn must not
                # shift the clock for later turns, tools or world actions.
                base_time = call_start if call_start is not None else min(sent)
            segments = []
            asked_at = None
            for message in messages:
                segment: dict[str, Any] = {
                    "speaker_role": str(message.get("role") or "unknown"),
                    "content": str(message.get("content") or ""),
                }
                raw_tool_calls = message.get("tool_calls")
                if isinstance(raw_tool_calls, list) and raw_tool_calls:
                    kept_tool_calls = filter_tool_calls_for_call(
                        raw_tool_calls, call_execution_id
                    )
                    if kept_tool_calls:
                        segment["tool_calls"] = kept_tool_calls
                elif raw_tool_calls:
                    segment["tool_calls"] = raw_tool_calls
                if segment["speaker_role"] == CallTranscript.SpeakerRole.ACTOR:
                    segment["actor"] = str(message.get("actor") or "")
                    segment["name"] = str(message.get("name") or "")
                at = sent_at(message)
                if base_time is not None and at is not None:
                    segment["start_time_ms"] = int(round((at - base_time) * 1000))
                # The agent's response time: from a turn on the person's side to the agent's
                # first reply to it, both on the transcript's clock. Untimed turns leave it unset.
                role = segment["speaker_role"].lower()
                if role in _CHAT_ASKING_ROLES and segment["content"].strip():
                    asked_at = at
                elif (
                    role == "assistant"
                    and segment["content"].strip()
                    and asked_at is not None
                    and at is not None
                ):
                    segment["latency_ms"] = int(round((at - asked_at) * 1000))
                    asked_at = None
                segments.append(segment)
            # Reject before replacing the stored chat, so the receipt rolls back to
            # a stable 400 rather than a database error the runner would retry.
            validate_jsonb_strings(segments, field="transcript artifact")
            ChatMessageModel.objects.filter(call_execution=call).delete()
            CallTranscript.objects.filter(call_execution=call).delete()
            if segments:
                _store_alk_chat_messages(call, segments)
            if metadata is not None:
                # Started by the scenario's own task, with no person: the call has no customer to show.
                if any(one["speaker_role"] == STARTED_BY_TASK for one in segments):
                    metadata[STARTED_BY_KEY] = STARTED_BY_TASK
                else:
                    metadata.pop(STARTED_BY_KEY, None)
                metadata.pop("media_connected_offset_ms", None)
                metadata.pop("ttfw_ms", None)
            return _placed_world_actions(metadata, base_time, call=call)
        media_connected_offset_ms = _timing_number(
            payload.get("media_connected_offset_ms")
            if isinstance(payload, dict)
            else None,
            field="transcript artifact",
            scale=1000,
        )
        ttfw_ms = _timing_number(
            payload.get("ttfw_ms") if isinstance(payload, dict) else None,
            field="transcript artifact",
            scale=1000,
        )
        rows: list[SpokenTurn] = []
        if isinstance(messages, list):
            # The v2 transcript carries absolute speech timing
            # (``started_speaking_at`` / ``stopped_speaking_at`` in epoch
            # seconds).  Store them as per-turn offsets in ms: conversation
            # metrics (talk ratio, WPM, agent latency, interruptions) are all
            # derived from these and collapse to zero when every turn shares
            # the row index.
            #
            # The offsets are measured from where the recording begins, so the
            # drawer's transcript highlight follows playback. The runner reports
            # that point as ``recording_offset_ms``: how long the recording ran
            # before the first word. Without it, the call start is the anchor
            # (the recorder attaches after the call starts, so this lands
            # late), and a call start after the first word (clock skew) falls
            # back to that word.
            def spoken_at(message: dict, key: str) -> float | None:
                return _timing_number(message.get(key), field="transcript artifact")

            speech_starts = [
                start
                for message in messages
                if isinstance(message, dict)
                and (start := spoken_at(message, "started_speaking_at")) is not None
            ]
            first_speech = min(speech_starts) if speech_starts else None
            recording_offset = _timing_number(
                payload.get("recording_offset_ms")
                if isinstance(payload, dict)
                else None,
                field="transcript artifact",
                scale=1000,
            )
            call_start = _epoch_seconds(call.started_at)
            if first_speech is not None and recording_offset is not None:
                base_time = first_speech - max(0.0, recording_offset) / 1000
            elif (
                first_speech is not None
                and call_start is not None
                and call_start <= first_speech
            ):
                base_time = call_start
            else:
                base_time = first_speech
            previous_end_ms = 0
            valid_roles = {
                choice for choice, _label in CallTranscript.SpeakerRole.choices
            }
            for index, message in enumerate(messages):
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if content is None:
                    continue
                role = str(message.get("role") or "unknown")
                started = spoken_at(message, "started_speaking_at")
                stopped = spoken_at(message, "stopped_speaking_at")
                if base_time is not None and started is not None:
                    start_ms = int(round((started - base_time) * 1000))
                    end_ms = (
                        int(round((stopped - base_time) * 1000))
                        if stopped is not None
                        else start_ms
                    )
                    previous_end_ms = end_ms
                elif base_time is not None:
                    # An untimed message in a timed transcript (e.g. the second
                    # half of a greeting) sits where the turn before it ended,
                    # not at its row index near the start of the call.
                    start_ms = previous_end_ms
                    end_ms = previous_end_ms
                else:
                    # Older guests emit no timing; preserve turn order only.
                    start_ms = index
                    end_ms = index
                spoken_by_actor = role == CallTranscript.SpeakerRole.ACTOR
                rows.append(
                    SpokenTurn(
                        row=CallTranscript(
                            call_execution=call,
                            speaker_role=role if role in valid_roles else "unknown",
                            content=str(content),
                            start_time_ms=start_ms,
                            end_time_ms=end_ms,
                        ),
                        speaker_name=(
                            str(message.get("name") or "")[:255]
                            if spoken_by_actor
                            else ""
                        ),
                        actor_id=(
                            str(message.get("actor") or "")[:255] or None
                            if spoken_by_actor
                            else None
                        ),
                    )
                )
        if not rows and isinstance(payload, dict) and payload.get("transcript"):
            rows.append(
                SpokenTurn(
                    row=CallTranscript(
                        call_execution=call,
                        speaker_role=CallTranscript.SpeakerRole.UNKNOWN,
                        content=str(payload["transcript"]),
                    )
                )
            )
        # Transcript text columns reject U+0000 and lone surrogates as JSONB does.
        validate_jsonb_strings(
            [turn.row.content for turn in rows], field="transcript artifact"
        )
        CallTranscript.objects.filter(call_execution=call).delete()
        if rows:
            store_transcript(rows)
        if metadata is not None:
            if media_connected_offset_ms is not None:
                metadata["media_connected_offset_ms"] = max(
                    0, int(round(media_connected_offset_ms))
                )
            else:
                metadata.pop("media_connected_offset_ms", None)
            if ttfw_ms is not None and ttfw_ms >= 0:
                metadata["ttfw_ms"] = int(round(ttfw_ms))
            else:
                metadata.pop("ttfw_ms", None)
        return _placed_world_actions(metadata, base_time)
    finally:
        if response is not None:
            response.close()
            response.release_conn()


# The platform's own failure for a started call whose result it never stored.
_RESULT_NOT_RECEIVED = {
    "domain": "platform_sync",
    "stage": "running",
    "code": "result_not_received",
    "message": "The call ran, but its result did not reach the platform.",
}


def _backfill_missing_receipts(attempt: HostedHarnessAttempt) -> None:
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=attempt.job)
        .select_related("source_scenario", "call_execution")
        .order_by("created_at")
    )
    if executions:
        existing = set(
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=attempt.job, execution__isnull=False
            ).values_list("execution_id", flat=True)
        )
        allocations: list[
            tuple[Any, HostedHarnessScenario, HostedHarnessExecution | None]
        ] = [
            (execution, execution.source_scenario, execution)
            for execution in executions
            if execution.id not in existing
        ]
    elif attempt.job.test_execution_id:
        existing = set(
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=attempt.job, execution__isnull=True
            ).values_list("scenario_id", flat=True)
        )
        allocations = [
            (registration, registration, None)
            for registration in HostedHarnessScenario.no_workspace_objects.filter(
                job=attempt.job
            )
            if registration.id not in existing
        ]
    else:
        # An authored environment has registrations but intentionally no
        # simulation results until a user submits a Run.
        return

    # The guest ended its run completed, so a call it started yet delivered no result
    # for was not skipped: its result was refused or never arrived. It is recorded as
    # the platform's failure: not a delivered result, never charged, and not the
    # agent's failure. It runs again only where a retry is already pending.
    started: set[str] = set()
    if attempt.terminal_stage == "completed":
        started = {
            str((payload or {}).get("scenario_key") or "")
            for payload in HostedHarnessEvent.no_workspace_objects.filter(
                attempt=attempt,
                accepted=True,
                event_type__in=("scenario_started", "call_connected"),
            ).values_list("payload", flat=True)
        }

    for allocation, registration, execution in allocations:
        scenario_key = (
            getattr(allocation, "execution_key", None) or registration.scenario_key
        )
        lost = scenario_key in started
        status = "errored" if lost else "skipped"
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(attempt.job_id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "scenario_key": scenario_key,
            "scenario_id": str(registration.scenario_id),
            "scenario_attempt": 1,
            "world_index": None,
            "status": status,
            "sub_goals": [],
            "evaluations": [],
            "call": None,
            "failure": dict(_RESULT_NOT_RECEIVED) if lost else None,
        }
        digest = canonical_digest(body)
        body["digest"] = digest
        HostedHarnessReceipt.no_workspace_objects.create(
            job=attempt.job,
            attempt=attempt,
            scenario=registration,
            execution=execution,
            attempt_number=attempt.attempt_number,
            digest=digest,
            status=status,
            body=body,
        )
        _apply_receipt_to_call(allocation, body)


def _json_ready(value: object) -> object:
    import json

    return json.loads(canonical_json_bytes(value))
