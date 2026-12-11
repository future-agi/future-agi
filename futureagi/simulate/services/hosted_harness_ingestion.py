from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, BinaryIO, TypeGuard, cast
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.db.models import Avg, Count, F, Q, Sum
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from minio.error import S3Error

from simulate.constants.hosted_harness import (
    SCENARIO_FAILURE_CODES,
    SCENARIO_KEY,
    TRIAL_STATE_KEY,
)
from simulate.constants.live_view import (
    SENSITIVE_LISTEN_FIELD_KEYS,
    AlkV14EventType,
    CallMonitorProvider,
    LiveToolCallStatus,
    LiveTurnRole,
    LiveViewEventType,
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
from simulate.services.hosted_harness import (
    HostedHarnessError,
    _resolve_scenario_modality,
    canonical_digest,
    canonical_json_bytes,
    update_execution_counts,
)
from simulate.services.hosted_harness_validation import (
    jsonb_keys_storable,
    prepare_storable_jsonb_payload,
    receipt_call_times,
    storable_jsonb_strings,
    validate_jsonb_strings,
)
from simulate.services.live_listen_cache import (
    DEFAULT_LISTEN_CALL_LENGTH_SECONDS,
    clear_job_listen_urls_unlocked,
    clear_listen_url,
    clear_run_listen_urls,
    clear_trial_listen_url,
    listen_cache_lock,
    store_listen_url,
    store_livekit_monitor,
)
from simulate.services.live_run_realtime import (
    build_live_run_event_item,
    publish_live_run_event,
    publish_live_run_events,
    publish_live_run_resync,
)
from simulate.services.live_view_flag import live_view_enabled
from simulate.services.public_benchmark_runtime.grading import (
    _sanitize_verdict_value,
    sanitize_benchmark_verdict_payload,
)
from simulate.tasks.alk_sim import dispatch_worker_read
from simulate.types import CallCallActors, is_worker_subject
from simulate.utils.test_execution_utils import is_fix_check_run
from tfc.settings.settings import UPLOAD_BUCKET_NAME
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


_EVENT_TYPES = frozenset(
    {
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
        *AlkV14EventType.values,
    }
)
_SCENARIO_SCOPED_EVENT_TYPES = frozenset(
    {
        "scenario_started",
        "call_connected",
        AlkV14EventType.SCENARIO_TURN,
        AlkV14EventType.SCENARIO_GRADING,
        AlkV14EventType.CALL_MONITOR,
    }
)
_STRICT_STORABLE_EVENT_TYPES = frozenset(
    {
        "scenario_started",
        "call_connected",
        AlkV14EventType.HEARTBEAT,
        AlkV14EventType.SCENARIO_GRADING,
        AlkV14EventType.PROVIDER_PAUSED,
        AlkV14EventType.PROVIDER_RESUMED,
        AlkV14EventType.CALL_MONITOR,
    }
)
_LIVE_VIEW_EVENT_TYPES = frozenset(LiveViewEventType.values)
_SNAPSHOT_MUTATING_EVENT_TYPES = frozenset(
    {
        "stage_changed",
        "parallelism_degraded",
        "terminal",
        "scenario_started",
        "scenario_retried",
        "call_connected",
        AlkV14EventType.SCENARIO_GRADING,
        AlkV14EventType.PROVIDER_PAUSED,
        AlkV14EventType.PROVIDER_RESUMED,
        AlkV14EventType.CALL_MONITOR,
    }
)
_LIVE_TURN_ROLES = frozenset(LiveTurnRole.values)
_LIVE_TOOL_CALL_STATUSES = frozenset(LiveToolCallStatus.values)
_CALL_MONITOR_PROVIDERS = frozenset(CallMonitorProvider.values)
_PROVIDER_PAUSE_STATUS_CODES = frozenset({429, 503})
_HEARTBEAT_KEYS = frozenset({"active", "queued"})
_SCENARIO_TURN_KEYS = frozenset(
    {
        "scenario_key",
        "turn",
        "role",
        "participant",
        "start_ms",
        "end_ms",
        "text",
        "truncated",
        "interrupted",
        "tool_calls",
        "handoff",
    }
)
_SCENARIO_TURN_TOOL_CALL_KEYS = frozenset(
    {"id", "name", "status", "latency_ms", "args_preview", "result_preview"}
)
_SCENARIO_TURN_HANDOFF_KEYS = frozenset({"from", "to"})
_SCENARIO_GRADING_KEYS = frozenset({"scenario_key"})
_PROVIDER_PAUSED_KEYS = frozenset(
    {"provider", "status_code", "retry_after_s", "queued"}
)
_PROVIDER_RESUMED_KEYS = frozenset({"provider"})
_CALL_MONITOR_BASE_KEYS = frozenset({"scenario_key", "provider", "expires_at"})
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
_TERMINAL_OR_STOPPING_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.FINALIZING,
        HostedHarnessJob.State.CLEANING_UP,
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_TERMINAL_OR_STOPPING_ATTEMPT_STATES = frozenset(
    {
        HostedHarnessAttempt.State.FINALIZING,
        HostedHarnessAttempt.State.CLEANING_UP,
        HostedHarnessAttempt.State.SUPERSEDED,
        HostedHarnessAttempt.State.COMPLETED,
        HostedHarnessAttempt.State.FAILED,
        HostedHarnessAttempt.State.CANCELED,
    }
)
_NEUTRAL_RECEIPT_STATUSES = frozenset({"completed", "pending_grade", "pending_grading"})
_TRIAL_FAILURE_COPY = {
    "agent_exited_before_ready": "The agent stopped before it was ready.",
    "target_agent_stalled": "The agent stopped responding during the trial.",
}


def format_check_broken_message(failure: Mapping[str, Any] | None) -> str | None:
    """User-facing grading error when a scenario's sub-goal check itself is broken."""
    if not isinstance(failure, Mapping) or failure.get("code") != "check_broken":
        return None
    detail = str(failure.get("message") or "").strip()
    if detail:
        return f"This scenario can't be graded: {detail}. Fix the scenario's sub-goals."
    return "This scenario can't be graded. Fix the scenario's sub-goals."


def _normalized_receipt_for_storage(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize known failure domains at ingest so stored receipts never blame the simulator for broken checks."""
    failure = body.get("failure")
    if (
        isinstance(failure, dict)
        and failure.get("code") == "check_broken"
        and failure.get("domain") != "grading"
    ):
        return {**body, "failure": {**failure, "domain": "grading"}}
    return body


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
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm" if kind == "recording_video" else "audio/webm"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "video/mp4"
    return supplied


_UNSET: Any = object()


def ingest_event_batch(
    attempt: HostedHarnessAttempt,
    events: list[dict[str, Any]],
    *,
    live_delivery: bool = True,
) -> dict[str, Any]:
    # Validate the entire raw batch before digest encoding or any event, watermark
    # or heartbeat write, matching the conversation event channel. Payload text is
    # the exception: one NUL, such as in an agent's crash output, must not refuse
    # the batch, so it is checked per event and stored cleaned (_store_event).
    prepared_payloads = [
        prepare_storable_jsonb_payload(event.get("payload"), field="events")
        for event in events
    ]
    validate_jsonb_strings(
        [
            {key: val for key, val in event.items() if key != "payload"}
            for event in events
        ],
        field="events",
    )
    rejected: list[dict[str, Any]] = []
    pending_listen_ops: list[tuple[str, str | None, dict[str, Any] | None]] = []
    with transaction.atomic():
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=attempt.id)
        )
        _assert_current_attempt(attempt)
        from simulate.selectors.live_run import (
            clear_live_run_turn_overlay,
            invalidate_live_run_snapshot,
            record_live_run_turn_overlay,
            update_live_run_liveness,
        )

        live_view_active = live_view_enabled(org=attempt.job.organization_id)
        if live_view_active and any(
            event.get("type") in _LIVE_VIEW_EVENT_TYPES for event in events
        ):
            # Lock the job after the attempt (same order as artifact/manifest ingestion)
            # so platform-assigned live_seq stays strictly contiguous across attempts.
            attempt.job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=attempt.job_id
            )
        initial_live_event_seq = attempt.job.live_event_seq
        initial_current_stage = attempt.job.current_stage
        initial_content_updated_at = attempt.job.content_updated_at
        initial_effective_parallelism = attempt.effective_parallelism
        initial_degrade_reasons = list(attempt.degrade_reasons or [])
        known_scenario_keys = _load_known_scenario_keys(attempt.job_id, events)
        existing_by_id, existing_by_sequence = _load_existing_event_maps(
            attempt, events
        )
        pending_event_rows: list[HostedHarnessEvent] = []
        pending_live_events: list[tuple[int, dict[str, Any]]] = []
        started_scenario_keys: set[str] = set()
        any_accepted = False
        projected_state_changed = False
        for event, (cleaned_payload, payload_changed, payload_is_json_primitive) in zip(
            events, prepared_payloads, strict=True
        ):
            is_new_event = (
                event["event_id"] not in existing_by_id
                and event["sequence"] not in existing_by_sequence
            )
            rejection, canonical_payload_bytes = _validate_event_with_payload_bytes(
                attempt,
                event,
                known_scenario_keys=known_scenario_keys,
                existing_by_id=existing_by_id,
                existing_by_sequence=existing_by_sequence,
                cleaned_payload=cleaned_payload,
                payload_unchanged=not payload_changed,
            )
            if rejection:
                rejected.append(rejection)
            else:
                any_accepted = True
                if (
                    live_view_active
                    and is_new_event
                    and event["type"] in _SNAPSHOT_MUTATING_EVENT_TYPES
                ):
                    projected_state_changed = True
            listen_op = _store_event(
                attempt,
                event,
                rejection,
                existing_by_id=existing_by_id,
                existing_by_sequence=existing_by_sequence,
                pending_event_rows=pending_event_rows,
                pending_live_events=pending_live_events,
                started_scenario_keys=started_scenario_keys,
                defer_model_saves=True,
                cleaned_payload=cleaned_payload,
                canonical_payload_bytes=canonical_payload_bytes,
                payload_is_json_primitive=payload_is_json_primitive
                and not payload_changed,
                live_view_active=live_view_active,
            )
            if listen_op is not None:
                pending_listen_ops.append(listen_op)
        if pending_event_rows:
            _bulk_insert_harness_events(attempt.id, pending_event_rows)
        if started_scenario_keys:
            _mark_started_scenarios_ongoing(attempt, started_scenario_keys)
        _advance_event_watermark(attempt)
        now = timezone.now()
        attempt.heartbeat_at = now
        update_fields = [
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
        ]
        if (
            attempt.effective_parallelism != initial_effective_parallelism
            or list(attempt.degrade_reasons or []) != initial_degrade_reasons
        ):
            update_fields.extend(["effective_parallelism", "degrade_reasons"])
        if live_delivery and any_accepted:
            attempt.last_guest_event_at = now
            update_fields.append("last_guest_event_at")
        attempt.save(update_fields=update_fields)
        job_update_fields: list[str] = []
        if attempt.job.live_event_seq != initial_live_event_seq:
            job_update_fields.append("live_event_seq")
        if (
            attempt.job.current_stage != initial_current_stage
            or attempt.job.content_updated_at != initial_content_updated_at
        ):
            job_update_fields.extend(["current_stage", "content_updated_at"])
        if job_update_fields:
            attempt.job.updated_at = now
            job_update_fields.append("updated_at")
            HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
                **{field: getattr(attempt.job, field) for field in job_update_fields}
            )
        if live_view_active:
            turn_overlay_events = [
                (seq, item)
                for seq, item in pending_live_events
                if item.get("type") == AlkV14EventType.SCENARIO_TURN
            ]
            retried_overlay_keys = [
                str(item["scenario_key"])
                for _seq, item in pending_live_events
                if item.get("type") == LiveViewEventType.SCENARIO_RETRIED
                and isinstance(item.get("scenario_key"), str)
                and item.get("scenario_key")
            ]
            if retried_overlay_keys:
                clear_live_run_turn_overlay(
                    attempt.job.test_execution_id,
                    scenario_keys=retried_overlay_keys,
                )
            if turn_overlay_events:
                record_live_run_turn_overlay(
                    attempt.job.test_execution_id,
                    attempt_number=attempt.attempt_number,
                    turn_events=turn_overlay_events,
                )
            if projected_state_changed:
                invalidate_live_run_snapshot(attempt.job.test_execution_id)
            elif live_delivery and any_accepted:
                update_live_run_liveness(
                    attempt.job.test_execution_id,
                    last_event_at=attempt.last_guest_event_at,
                    cursor=attempt.job.live_event_seq,
                )
            if pending_live_events and attempt.job.test_execution_id is not None:
                publish_live_run_events(
                    attempt.job.test_execution_id, pending_live_events
                )
        result = {
            "acked_through_sequence": attempt.event_watermark,
            "rejected": rejected,
        }
        attempt_id = attempt.id
        job_id = attempt.job_id
        execution_id = attempt.job.test_execution_id
    if live_view_active:
        _apply_pending_listen_ops(
            attempt_id=attempt_id,
            job_id=job_id,
            execution_id=execution_id,
            ops=pending_listen_ops,
            allow_store=live_delivery,
        )
    return result


def ingest_result_receipt(
    attempt: HostedHarnessAttempt,
    body: dict[str, Any],
    *,
    digest_body: dict[str, Any] | None = None,
    recovered_artifact_ids: list[str] | None = None,
    replay_usage: bool = True,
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
    with transaction.atomic():
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=attempt.id)
        )
        _assert_current_attempt(attempt)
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
        _assert_receipt_artifacts(attempt.job, body)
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
        execution_id = attempt.job.test_execution_id
        duplicate_receipt = False
        if existing:
            if existing.digest == supplied_digest:
                # Receipt delivery is idempotent, but the platform projection may
                # have been created before a late authoring output (notably the
                # contract modality) was synchronized.  Re-applying the same
                # sealed receipt is safe and repairs that derived state without
                # requiring another customer call.
                receipt = existing
                duplicate_receipt = True
            else:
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
            attempt=attempt,
        )
        update_execution_counts(attempt.job)
        live_view_active = live_view_enabled(org=attempt.job.organization_id)
        if live_view_active:
            from simulate.selectors.live_run import invalidate_live_run_snapshot

            invalidate_live_run_snapshot(attempt.job.test_execution_id)
            if not duplicate_receipt and execution_id is not None:
                publish_live_run_resync(execution_id)
        if replay_usage:
            transaction.on_commit(lambda: replay_harness_usage(attempt))
        job = attempt.job
    if live_view_active and execution_id is not None:
        clear_trial_listen_url(
            execution_id=execution_id,
            scenario_key=body["scenario_key"],
        )
    from simulate.services.rl_runs import fail_fast_if_policy_not_routed

    fail_fast_if_policy_not_routed(job)
    return receipt, not duplicate_receipt


_LEGACY_PARTIAL_TRACES_KEY = "__partial__"


def _record_attempt_tool_trace(
    attempt: HostedHarnessAttempt,
    *,
    kind: str,
    scenario_key: str | None,
    digest: str,
) -> None:
    if kind != "tool_trace" or not scenario_key:
        return
    if attempt.uploaded_tool_traces is None:
        traces: dict[str, Any] = {_LEGACY_PARTIAL_TRACES_KEY: True}
    else:
        traces = dict(attempt.uploaded_tool_traces)
    if traces.get(scenario_key) == digest:
        return
    traces[scenario_key] = digest
    attempt.uploaded_tool_traces = traces
    attempt.save(update_fields=["uploaded_tool_traces", "updated_at"])


def _record_existing_attempt_tool_trace(
    attempt_id: Any,
    *,
    kind: str,
    scenario_key: str | None,
    digest: str,
) -> None:
    if kind != "tool_trace" or not scenario_key:
        return
    with transaction.atomic():
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=attempt_id)
        )
        _assert_current_attempt(attempt)
        _record_attempt_tool_trace(
            attempt,
            kind=kind,
            scenario_key=scenario_key,
            digest=digest,
        )


def _artifact_object_exists(object_key: str) -> bool:
    try:
        get_storage_client().stat_object(UPLOAD_BUCKET_NAME, object_key)
    except S3Error as exc:
        if exc.code == "NoSuchKey":
            return False
        raise
    return True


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
    with transaction.atomic():
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=attempt.id)
        )
        _assert_current_attempt(attempt)
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=attempt.job_id
        )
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
            absolute_budget = int(job.max_artifact_bytes * 1.1)
            if job.uploaded_artifact_bytes + size > absolute_budget:
                raise HostedHarnessError(
                    "artifact_budget_exceeded",
                    "artifact exceeds the remaining job upload budget",
                    status_code=413,
                )

    # Checked outside the transaction so row locks are not held over storage I/O.
    if stored is not None and _artifact_object_exists(stored.object_key):
        _record_existing_attempt_tool_trace(
            attempt.id,
            kind=kind,
            scenario_key=scenario_key,
            digest=stored.sha256,
        )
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
        # Restoring a missing object: keep the row's own key and type, and leave the job's
        # byte accounting alone because the row was already counted when it was created.
        object_key = stored.object_key
        content_type = stored.content_type
    try:
        get_storage_client().put_object(
            bucket_name=UPLOAD_BUCKET_NAME,
            object_name=object_key,
            data=temporary,
            length=size,
            content_type=content_type,
        )
    finally:
        # Every scenario can upload artifacts concurrently; do not retain a spooled file when
        # storage is unavailable or rejects the object.
        temporary.close()
    if stored is not None:
        _record_existing_attempt_tool_trace(
            attempt.id,
            kind=kind,
            scenario_key=scenario_key,
            digest=stored.sha256,
        )
        return stored, False

    try:
        with transaction.atomic():
            attempt = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
                id=attempt.id
            )
            job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=attempt.job_id
            )
            attempt.job = job
            # Revalidate attempt currency under locks; never delete the content-addressed
            # storage object on fence because a replacement attempt may share the digest.
            _assert_current_attempt(attempt)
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
                _record_attempt_tool_trace(
                    attempt,
                    kind=kind,
                    scenario_key=scenario_key,
                    digest=artifact.sha256,
                )
                return artifact, False
            # The first budget check is only an early rejection. Other scenario uploads can finish
            # while this artifact is being streamed to object storage, so repeat the decision while
            # holding the job row lock immediately before accounting bytes. Raise inside the atomic
            # block so the artifact row is rolled back and never left dangling on budget overflow.
            absolute_budget = int(job.max_artifact_bytes * 1.1)
            if job.uploaded_artifact_bytes + size > absolute_budget:
                raise HostedHarnessError(
                    "artifact_budget_exceeded",
                    "artifact exceeds the remaining job upload budget",
                    status_code=413,
                )
            job.uploaded_artifact_bytes += size
            job.save(update_fields=["uploaded_artifact_bytes", "updated_at"])
            _record_attempt_tool_trace(
                attempt,
                kind=kind,
                scenario_key=scenario_key,
                digest=artifact.sha256,
            )
            return artifact, True
    except HostedHarnessError as exc:
        if exc.code == "artifact_budget_exceeded":
            # The object was uploaded before the final accounting lock. Remove a rejected unique
            # object so a losing concurrent upload does not leave untracked storage behind.
            # Cleanup is best effort because the budget rejection itself must remain authoritative.
            try:
                get_storage_client().remove_object(UPLOAD_BUCKET_NAME, object_key)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "failed to remove over-budget harness artifact", exc_info=True
                )
        raise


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
    with transaction.atomic():
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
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
        for entry in body["entries"]:
            artifact_id = entry["artifact_id"].removeprefix("sha256:")
            artifact = HostedHarnessArtifact.no_workspace_objects.filter(
                job=attempt.job,
                sha256=artifact_id,
                size=entry["size"],
                kind=entry["kind"],
            ).first()
            if artifact is None:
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
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=attempt.job_id
        )
        _backfill_missing_receipts(attempt)
        update_execution_counts(job)
        job.state = HostedHarnessJob.State.CLEANING_UP
        job.current_stage = "cleaning_up"
        job.save(update_fields=["state", "current_stage", "updated_at"])
        return manifest, True


@dataclass(frozen=True, slots=True)
class _ExistingEventSummary:
    event_id: str
    attempt_id: UUID
    sequence: int
    digest: str


_BULK_INSERT_HARNESS_EVENTS_SQL = (
    'INSERT INTO "simulate_hosted_harness_event" ('
    '"created_at", "updated_at", "deleted", "deleted_at", '
    '"attempt_id", "event_id", "sequence", "live_seq", '
    '"stage", "event_type", "payload", "digest", '
    '"emitted_at", "accepted", "rejection_code", "rejection_message"'
    ") "
    "SELECT %s::timestamptz, %s::timestamptz, FALSE, NULL, "
    "%s::uuid, u.event_id, u.sequence, u.live_seq, "
    "u.stage, u.event_type, u.payload::jsonb, u.digest, "
    "u.emitted_at, u.accepted, u.rejection_code, u.rejection_message "
    "FROM unnest("
    "%s::text[], %s::bigint[], %s::bigint[], "
    "%s::text[], %s::text[], %s::text[], %s::text[], "
    "%s::timestamptz[], %s::boolean[], %s::text[], %s::text[]"
    ") AS u("
    "event_id, sequence, live_seq, "
    "stage, event_type, payload, digest, "
    "emitted_at, accepted, rejection_code, rejection_message"
    ")"
)


def _bulk_insert_harness_events(
    attempt_id: UUID, rows: list[HostedHarnessEvent]
) -> None:
    db_conn = connections[HostedHarnessEvent.no_workspace_objects.db]
    if len(rows) <= 1 or db_conn.vendor != "postgresql":
        HostedHarnessEvent.no_workspace_objects.bulk_create(rows)
        return
    now = timezone.now()
    event_ids: list[str] = []
    sequences: list[int] = []
    live_seqs: list[int | None] = []
    stages: list[str] = []
    event_types: list[str] = []
    payloads: list[str | None] = []
    digests: list[str] = []
    emitted_ats: list[datetime] = []
    accepteds: list[bool] = []
    rejection_codes: list[str | None] = []
    rejection_messages: list[str | None] = []
    for row in rows:
        event_ids.append(row.event_id)
        sequences.append(row.sequence)
        live_seqs.append(row.live_seq)
        stages.append(row.stage)
        event_types.append(row.event_type)
        payloads.append(
            json.dumps(row.payload, allow_nan=False)
            if row.payload is not None
            else None
        )
        digests.append(row.digest)
        emitted_ats.append(row.emitted_at)
        accepteds.append(row.accepted)
        rejection_codes.append(row.rejection_code)
        rejection_messages.append(row.rejection_message)
    with db_conn.cursor() as cursor:
        cursor.execute(
            _BULK_INSERT_HARNESS_EVENTS_SQL,
            [
                now,
                now,
                attempt_id,
                event_ids,
                sequences,
                live_seqs,
                stages,
                event_types,
                payloads,
                digests,
                emitted_ats,
                accepteds,
                rejection_codes,
                rejection_messages,
            ],
        )


def _load_existing_event_maps(
    attempt: HostedHarnessAttempt,
    events: list[dict[str, Any]],
) -> tuple[dict[str, _ExistingEventSummary], dict[int, _ExistingEventSummary]]:
    event_ids = {
        event["event_id"] for event in events if isinstance(event.get("event_id"), str)
    }
    sequences = {
        event["sequence"]
        for event in events
        if isinstance(event.get("sequence"), int)
        and not isinstance(event.get("sequence"), bool)
    }
    existing_by_id: dict[str, _ExistingEventSummary] = {}
    if event_ids:
        for (
            event_id,
            attempt_id,
            sequence,
            digest,
        ) in HostedHarnessEvent.no_workspace_objects.filter(
            event_id__in=event_ids
        ).values_list("event_id", "attempt_id", "sequence", "digest"):
            existing_by_id[event_id] = _ExistingEventSummary(
                event_id=event_id,
                attempt_id=attempt_id,
                sequence=sequence,
                digest=digest,
            )
    existing_by_sequence: dict[int, _ExistingEventSummary] = {}
    if sequences:
        for (
            event_id,
            attempt_id,
            sequence,
            digest,
        ) in HostedHarnessEvent.no_workspace_objects.filter(
            attempt=attempt, sequence__in=sequences
        ).values_list("event_id", "attempt_id", "sequence", "digest"):
            existing_by_sequence[sequence] = _ExistingEventSummary(
                event_id=event_id,
                attempt_id=attempt_id,
                sequence=sequence,
                digest=digest,
            )
    return existing_by_id, existing_by_sequence


def _mark_started_scenarios_ongoing(
    attempt: HostedHarnessAttempt,
    scenario_keys: set[str],
) -> None:
    if not scenario_keys:
        return
    execution_by_key = {
        execution_key: (execution_id, call_id)
        for execution_id, execution_key, call_id in (
            HostedHarnessExecution.no_workspace_objects.filter(
                job=attempt.job,
                execution_key__in=scenario_keys,
            ).values_list("id", "execution_key", "call_execution_id")
        )
    }
    remaining_keys = scenario_keys - execution_by_key.keys()
    registration_by_key: dict[str, tuple[UUID, UUID | None]] = {}
    if remaining_keys:
        registration_by_key = {
            scenario_key: (registration_id, call_id)
            for registration_id, scenario_key, call_id in (
                HostedHarnessScenario.no_workspace_objects.filter(
                    job=attempt.job,
                    scenario_key__in=remaining_keys,
                ).values_list("id", "scenario_key", "call_execution_id")
            )
        }
    exec_call_by_id = {
        execution_id: call_id
        for execution_id, call_id in execution_by_key.values()
        if call_id is not None
    }
    reg_call_by_id = {
        registration_id: call_id
        for registration_id, call_id in registration_by_key.values()
        if call_id is not None
    }
    if not exec_call_by_id and not reg_call_by_id:
        return
    receipt_filter = Q()
    if exec_call_by_id:
        receipt_filter |= Q(execution_id__in=exec_call_by_id)
    if reg_call_by_id:
        receipt_filter |= Q(
            scenario_id__in=reg_call_by_id,
            execution__isnull=True,
        )
    finished_exec_ids: set[UUID] = set()
    finished_reg_ids: set[UUID] = set()
    receipt_rows: list[tuple[UUID | None, UUID | None]] = list(
        HostedHarnessReceipt.no_workspace_objects.filter(
            receipt_filter,
            job=attempt.job,
            attempt_number=attempt.attempt_number,
        ).values_list("execution_id", "scenario_id")
    )
    for execution_id, scenario_id in receipt_rows:
        if execution_id is not None:
            finished_exec_ids.add(execution_id)
        elif scenario_id is not None:
            finished_reg_ids.add(scenario_id)
    call_ids_to_start = [
        call_id
        for execution_id, call_id in exec_call_by_id.items()
        if execution_id not in finished_exec_ids
    ] + [
        call_id
        for registration_id, call_id in reg_call_by_id.items()
        if registration_id not in finished_reg_ids
    ]
    if call_ids_to_start:
        CallExecution.objects.filter(id__in=call_ids_to_start).update(
            status=CallExecution.CallStatus.ONGOING,
            completed_at=None,
            error_message="",
        )


def _load_known_scenario_keys(job_id: UUID, events: list[dict[str, Any]]) -> set[str]:
    candidates: set[str] = set()
    for event in events:
        if event.get("type") not in _SCENARIO_SCOPED_EVENT_TYPES:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        scenario_key = payload.get("scenario_key")
        if (
            isinstance(scenario_key, str)
            and scenario_key
            and "\x00" not in scenario_key
            and (
                scenario_key.isascii()
                or not any("\ud800" <= char <= "\udfff" for char in scenario_key)
            )
        ):
            candidates.add(scenario_key)
    if not candidates:
        return set()
    known = set(
        HostedHarnessExecution.no_workspace_objects.filter(
            job_id=job_id, execution_key__in=candidates
        ).values_list("execution_key", flat=True)
    )
    remaining = candidates - known
    if remaining:
        known.update(
            HostedHarnessScenario.no_workspace_objects.filter(
                job_id=job_id, scenario_key__in=remaining
            ).values_list("scenario_key", flat=True)
        )
    return known


def _validate_event(
    attempt: HostedHarnessAttempt,
    event: dict[str, Any],
    *,
    known_scenario_keys: set[str] | None = None,
    existing_by_id: Mapping[str, _ExistingEventSummary] | None = None,
    existing_by_sequence: Mapping[int, _ExistingEventSummary] | None = None,
    cleaned_payload: Any = _UNSET,
) -> dict[str, Any] | None:
    rejection, _ = _validate_event_with_payload_bytes(
        attempt,
        event,
        known_scenario_keys=known_scenario_keys,
        existing_by_id=existing_by_id,
        existing_by_sequence=existing_by_sequence,
        cleaned_payload=cleaned_payload,
    )
    return rejection


def _validate_event_with_payload_bytes(
    attempt: HostedHarnessAttempt,
    event: dict[str, Any],
    *,
    known_scenario_keys: set[str] | None = None,
    existing_by_id: Mapping[str, _ExistingEventSummary] | None = None,
    existing_by_sequence: Mapping[int, _ExistingEventSummary] | None = None,
    cleaned_payload: Any = _UNSET,
    payload_unchanged: bool | None = None,
) -> tuple[dict[str, Any] | None, bytes | None]:
    def reject(code: str, message: str) -> tuple[dict[str, Any], None]:
        return (
            {
                "event_id": event["event_id"],
                "sequence": event["sequence"],
                "code": code,
                "message": message,
            },
            None,
        )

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
    if "sha256:" + hashlib.sha256(payload_bytes).hexdigest() != event["digest"]:
        return reject("digest_mismatch", "event payload digest did not match")
    if cleaned_payload is _UNSET:
        cleaned_payload = storable_jsonb_strings(event["payload"])
    if payload_unchanged is None:
        payload_unchanged = cleaned_payload == event["payload"]
    if not payload_unchanged:
        if event["type"] in _STRICT_STORABLE_EVENT_TYPES:
            # Identifiers and capability URLs are matched as sent; never accept a cleaned one.
            return reject(
                "event_payload_invalid", "scenario events must contain storable text"
            )
        if event["type"] == AlkV14EventType.SCENARIO_TURN and isinstance(
            event["payload"], dict
        ):
            raw_scenario_key = event["payload"].get("scenario_key")
            if (
                isinstance(raw_scenario_key, str)
                and isinstance(cleaned_payload, dict)
                and cleaned_payload.get("scenario_key") != raw_scenario_key
            ):
                return reject(
                    "event_payload_invalid",
                    "scenario_turn scenario_key must contain storable text",
                )
        if not jsonb_keys_storable(event["payload"]):
            # Cleaning a key could merge it with another one the checks below read.
            return reject(
                "event_payload_invalid",
                "event payload keys must contain storable text",
            )
    # Check the copy that is stored and acted on (_store_event), not the text sent.
    payload_error = _event_payload_error(event["type"], event["stage"], cleaned_payload)
    if payload_error:
        return reject("event_payload_invalid", payload_error)
    if event["type"] in _SCENARIO_SCOPED_EVENT_TYPES:
        scenario_key = event["payload"]["scenario_key"]
        if known_scenario_keys is not None:
            is_known = scenario_key in known_scenario_keys
        else:
            is_known = (
                HostedHarnessExecution.no_workspace_objects.filter(
                    job_id=attempt.job_id, execution_key=scenario_key
                ).exists()
                or HostedHarnessScenario.no_workspace_objects.filter(
                    job_id=attempt.job_id, scenario_key=scenario_key
                ).exists()
            )
        if not is_known:
            return reject(
                "scenario_unknown", "scenario key is not registered for this job"
            )
    existing_id: HostedHarnessEvent | _ExistingEventSummary | None
    if existing_by_id is not None:
        existing_id = existing_by_id.get(event["event_id"])
    else:
        existing_id = HostedHarnessEvent.no_workspace_objects.filter(
            event_id=event["event_id"]
        ).first()
    if existing_id and (
        existing_id.attempt_id != attempt.id
        or existing_id.sequence != event["sequence"]
        or existing_id.digest != event["digest"]
    ):
        return reject("event_id_conflict", "event_id already identifies another event")
    existing_sequence: HostedHarnessEvent | _ExistingEventSummary | None
    if existing_by_sequence is not None:
        existing_sequence = existing_by_sequence.get(event["sequence"])
    else:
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
    return None, payload_bytes if payload_unchanged else None


def _redact_call_monitor_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "scenario_key": payload["scenario_key"],
        "provider": payload["provider"],
        "expires_at": payload["expires_at"],
        "redacted": True,
    }


def _finished_trial_keys(
    attempt: HostedHarnessAttempt, scenario_keys: set[str]
) -> set[str]:
    if not scenario_keys:
        return set()
    finished: set[str] = set()
    receipt_rows = (
        HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=attempt.job_id,
            attempt_number__gte=attempt.attempt_number,
        )
        .filter(
            Q(execution__execution_key__in=scenario_keys)
            | Q(execution__isnull=True, scenario__scenario_key__in=scenario_keys)
        )
        .values_list("execution__execution_key", "scenario__scenario_key")
    )
    for execution_key, scenario_key in receipt_rows:
        matched_key = execution_key or scenario_key
        if matched_key in scenario_keys:
            finished.add(matched_key)

    remaining_keys = scenario_keys - finished
    if not remaining_keys:
        return finished

    latest_lifecycle_rows = (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=attempt,
            event_type__in=(
                AlkV14EventType.SCENARIO_GRADING,
                "scenario_retried",
                "scenario_started",
            ),
            accepted=True,
        )
        .annotate(_payload_scenario_key=KeyTextTransform("scenario_key", "payload"))
        .filter(_payload_scenario_key__in=remaining_keys)
        .order_by(
            "_payload_scenario_key", F("live_seq").desc(nulls_last=True), "-sequence"
        )
        .distinct("_payload_scenario_key")
        .values_list("_payload_scenario_key", "event_type")
    )
    for scenario_key, event_type in latest_lifecycle_rows:
        if event_type == AlkV14EventType.SCENARIO_GRADING:
            finished.add(scenario_key)
    return finished


def _trial_already_finished(attempt: HostedHarnessAttempt, scenario_key: str) -> bool:
    return scenario_key in _finished_trial_keys(attempt, {scenario_key})


def _parse_positive_seconds(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return math.ceil(seconds)


def _configured_call_duration_seconds(job: HostedHarnessJob) -> int:
    """Per-call lifetime ceiling in seconds (never the multi-scenario run budget)."""
    bounds: list[int] = []
    agent = (job.payload or {}).get("agent")
    if isinstance(agent, dict):
        config = agent.get("config")
        if isinstance(config, dict):
            voice_timeout = _parse_positive_seconds(
                config.get("voice_call_timeout_seconds")
            )
            if voice_timeout is not None:
                bounds.append(voice_timeout)
    test_execution = getattr(job, "test_execution", None)
    simulator_agent = (
        getattr(test_execution, "simulator_agent", None)
        if test_execution is not None
        else None
    )
    max_minutes = getattr(simulator_agent, "max_call_duration_in_minutes", None)
    if _is_int(max_minutes) and max_minutes > 0:
        bounds.append(max_minutes * 60)
    if bounds:
        return min(bounds)
    return DEFAULT_LISTEN_CALL_LENGTH_SECONDS


def _event_is_after_retry_boundary(
    *,
    event_live_seq: int | None,
    event_sequence: int,
    retry_live_seq: int | None,
    retry_sequence: int,
) -> bool:
    if event_live_seq is not None and retry_live_seq is not None:
        return (event_live_seq, event_sequence) > (retry_live_seq, retry_sequence)
    return event_sequence > retry_sequence


def _monitored_calls_started_at(
    attempt: HostedHarnessAttempt, scenario_keys: set[str]
) -> dict[str, datetime]:
    """Authoritative platform start times for monitored calls on this attempt."""
    if not scenario_keys:
        return {}
    started_by_key: dict[str, datetime] = {}

    retry_boundary_by_key: dict[str, tuple[int | None, int, datetime]] = {}
    for scenario_key, retry_live_seq, retry_seq, retry_at in (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=attempt,
            event_type=LiveViewEventType.SCENARIO_RETRIED,
            accepted=True,
        )
        .annotate(_payload_scenario_key=KeyTextTransform("scenario_key", "payload"))
        .filter(_payload_scenario_key__in=scenario_keys)
        .order_by(
            "_payload_scenario_key",
            F("live_seq").desc(nulls_last=True),
            "-sequence",
        )
        .distinct("_payload_scenario_key")
        .values_list("_payload_scenario_key", "live_seq", "sequence", "created_at")
    ):
        if scenario_key and retry_at is not None:
            retry_boundary_by_key[scenario_key] = (
                retry_live_seq,
                retry_seq,
                retry_at,
            )

    non_retried_keys = scenario_keys - retry_boundary_by_key.keys()
    if non_retried_keys:
        for (
            execution_key,
            started_at,
        ) in HostedHarnessExecution.no_workspace_objects.filter(
            job_id=attempt.job_id,
            execution_key__in=non_retried_keys,
            call_execution__started_at__isnull=False,
        ).values_list("execution_key", "call_execution__started_at"):
            if execution_key not in started_by_key and started_at is not None:
                started_by_key[execution_key] = started_at

        missing_non_retried = non_retried_keys - started_by_key.keys()
        if missing_non_retried:
            for (
                scenario_key,
                started_at,
            ) in HostedHarnessScenario.no_workspace_objects.filter(
                job_id=attempt.job_id,
                scenario_key__in=missing_non_retried,
                call_execution__started_at__isnull=False,
            ).values_list("scenario_key", "call_execution__started_at"):
                if scenario_key not in started_by_key and started_at is not None:
                    started_by_key[scenario_key] = started_at

    still_missing = scenario_keys - started_by_key.keys()
    if still_missing:
        event_priority = (
            "call_connected",
            "scenario_started",
            AlkV14EventType.CALL_MONITOR,
        )
        earliest_by_key_type: dict[tuple[str, str], datetime] = {}
        for scenario_key, event_type, live_seq, sequence, created_at in (
            HostedHarnessEvent.no_workspace_objects.filter(
                attempt=attempt,
                event_type__in=event_priority,
                accepted=True,
            )
            .annotate(_payload_scenario_key=KeyTextTransform("scenario_key", "payload"))
            .filter(_payload_scenario_key__in=still_missing)
            .order_by(F("live_seq").asc(nulls_last=True), "sequence")
            .values_list(
                "_payload_scenario_key",
                "event_type",
                "live_seq",
                "sequence",
                "created_at",
            )
        ):
            retry_boundary = retry_boundary_by_key.get(scenario_key)
            if retry_boundary is not None and not _event_is_after_retry_boundary(
                event_live_seq=live_seq,
                event_sequence=sequence,
                retry_live_seq=retry_boundary[0],
                retry_sequence=retry_boundary[1],
            ):
                continue
            key_type = (scenario_key, event_type)
            if key_type not in earliest_by_key_type and created_at is not None:
                earliest_by_key_type[key_type] = created_at
        for scenario_key in still_missing:
            for event_type in event_priority:
                recorded_at = earliest_by_key_type.get((scenario_key, event_type))
                if recorded_at is not None:
                    started_by_key[scenario_key] = recorded_at
                    break
            if (
                scenario_key not in started_by_key
                and scenario_key in retry_boundary_by_key
            ):
                started_by_key[scenario_key] = retry_boundary_by_key[scenario_key][2]
    return started_by_key


def _monitored_call_started_at(
    attempt: HostedHarnessAttempt, scenario_key: str
) -> datetime | None:
    return _monitored_calls_started_at(attempt, {scenario_key}).get(scenario_key)


def _run_or_attempt_inactive_for_listen(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt
) -> bool:
    return (
        job.cancel_requested_at is not None
        or job.state in _TERMINAL_OR_STOPPING_JOB_STATES
        or attempt.attempt_number < job.current_attempt_number
        or attempt.terminal_event_received
        or attempt.state in _TERMINAL_OR_STOPPING_ATTEMPT_STATES
    )


def _apply_pending_listen_ops(
    *,
    attempt_id: UUID,
    job_id: UUID,
    execution_id: UUID | None,
    ops: list[tuple[str, str | None, dict[str, Any] | None]],
    allow_store: bool,
) -> None:
    if not ops or execution_id is None:
        return
    clear_all = False
    to_store: dict[tuple[str, str], dict[str, Any]] = {}
    to_clear: set[str] = set()
    for action, scenario_key, data in ops:
        if action == "clear_run":
            clear_all = True
            to_store.clear()
            to_clear.clear()
        elif action == "clear_trial" and scenario_key is not None:
            for pending_key in [key for key in to_store if key[0] == scenario_key]:
                to_store.pop(pending_key, None)
            to_clear.add(scenario_key)
        elif action == "set" and scenario_key is not None and data is not None:
            if allow_store:
                # Keep prior clear_trial so stale keys from earlier attempts are wiped before storing new monitors.
                to_store[(scenario_key, str(data["provider"]))] = data
    if not clear_all and not to_clear and not to_store:
        return
    with listen_cache_lock(execution_id):
        if clear_all:
            clear_job_listen_urls_unlocked(job_id=job_id, execution_id=execution_id)
        for scenario_key in to_clear:
            clear_listen_url(
                execution_id=execution_id,
                scenario_key=scenario_key,
            )
        if not to_store:
            return
        fresh_job = (
            HostedHarnessJob.no_workspace_objects.select_related(
                "test_execution__simulator_agent"
            )
            .filter(id=job_id)
            .first()
        )
        fresh_attempt = HostedHarnessAttempt.no_workspace_objects.filter(
            id=attempt_id
        ).first()
        if (
            fresh_job is None
            or fresh_attempt is None
            or _run_or_attempt_inactive_for_listen(fresh_job, fresh_attempt)
        ):
            clear_run_listen_urls(
                execution_id=execution_id,
                scenario_keys={scenario_key for scenario_key, _ in to_store},
            )
            return
        store_keys = {scenario_key for scenario_key, _ in to_store}
        finished_keys = _finished_trial_keys(fresh_attempt, store_keys)
        started_at_by_key = _monitored_calls_started_at(
            fresh_attempt, store_keys - finished_keys
        )
        max_call_seconds = _configured_call_duration_seconds(fresh_job)
        now = timezone.now()
        for (scenario_key, provider), data in to_store.items():
            if scenario_key in finished_keys:
                clear_listen_url(
                    execution_id=execution_id,
                    scenario_key=scenario_key,
                )
                continue
            call_started_at = started_at_by_key.get(scenario_key)
            expires_at_raw = data["expires_at"]
            expires_at = (
                _parse_rfc3339_datetime(expires_at_raw)
                if isinstance(expires_at_raw, str)
                else None
            )
            if provider == CallMonitorProvider.VAPI.value:
                store_listen_url(
                    execution_id=execution_id,
                    scenario_key=scenario_key,
                    listen_url=data["listen_url"],
                    provider=provider,
                    expires_at=expires_at,
                    expires_at_raw=expires_at_raw,
                    max_call_seconds=max_call_seconds,
                    call_started_at=call_started_at,
                    deadline_at=fresh_job.deadline_at,
                    now=now,
                )
            elif provider == CallMonitorProvider.LIVEKIT.value:
                store_livekit_monitor(
                    execution_id=execution_id,
                    scenario_key=scenario_key,
                    room_name=data["room_name"],
                    livekit_url=data["livekit_url"],
                    provider=provider,
                    expires_at=expires_at,
                    expires_at_raw=expires_at_raw,
                    max_call_seconds=max_call_seconds,
                    call_started_at=call_started_at,
                    deadline_at=fresh_job.deadline_at,
                    now=now,
                )


_JSON_SCALAR_TYPES = (str, int, float, bool)


@lru_cache(maxsize=512)
def _is_sensitive_listen_key_str(key: str) -> bool:
    return key.lower().replace("_", "").replace("-", "") in SENSITIVE_LISTEN_FIELD_KEYS


def _is_sensitive_listen_key(key: object) -> bool:
    if type(key) is str:
        return _is_sensitive_listen_key_str(key)
    if not isinstance(key, str):
        return False
    return _is_sensitive_listen_key_str(str(key))


def _strip_sensitive_listen_fields(value: Any) -> Any:
    value_type = type(value)
    if value is None or value_type in _JSON_SCALAR_TYPES:
        return value
    if value_type is dict or isinstance(value, Mapping):
        changed = False
        cleaned: dict[Any, Any] = {}
        for key, nested in value.items():
            if _is_sensitive_listen_key(key):
                changed = True
                continue
            cleaned_nested = _strip_sensitive_listen_fields(nested)
            if cleaned_nested is not nested:
                changed = True
            cleaned[key] = cleaned_nested
        return cleaned if changed else value
    if value_type is list or isinstance(value, list):
        changed = False
        cleaned_list = []
        for item in value:
            cleaned_item = _strip_sensitive_listen_fields(item)
            if cleaned_item is not item:
                changed = True
            cleaned_list.append(cleaned_item)
        return cleaned_list if changed else value
    if isinstance(value, tuple):
        return [_strip_sensitive_listen_fields(item) for item in value]
    return value


def _store_event(
    attempt: HostedHarnessAttempt,
    event: dict[str, Any],
    rejection: dict[str, Any] | None,
    *,
    existing_by_id: dict[str, _ExistingEventSummary] | None = None,
    existing_by_sequence: dict[int, _ExistingEventSummary] | None = None,
    pending_event_rows: list[HostedHarnessEvent] | None = None,
    pending_live_events: list[tuple[int, dict[str, Any]]] | None = None,
    started_scenario_keys: set[str] | None = None,
    defer_model_saves: bool = False,
    cleaned_payload: Any = _UNSET,
    canonical_payload_bytes: bytes | None = None,
    payload_is_json_primitive: bool = False,
    live_view_active: bool | None = None,
) -> tuple[str, str | None, dict[str, Any] | None] | None:
    if existing_by_id is not None:
        if event["event_id"] in existing_by_id:
            return None
    elif HostedHarnessEvent.no_workspace_objects.filter(
        event_id=event["event_id"]
    ).exists():
        return None
    if existing_by_sequence is not None and event["sequence"] in existing_by_sequence:
        return None
    if rejection is None:
        # The digest was checked against the payload as sent. Store, and act on
        # (a terminal failure included), a copy JSONB can hold: NUL dropped.
        storable_payload = (
            storable_jsonb_strings(event["payload"])
            if cleaned_payload is _UNSET
            else cleaned_payload
        )
        event = {**event, "payload": storable_payload}
    stored_payload: Any = None
    if rejection is None:
        if event["type"] == AlkV14EventType.CALL_MONITOR:
            stored_payload = _redact_call_monitor_payload(event["payload"])
        elif payload_is_json_primitive:
            stored_payload = _strip_sensitive_listen_fields(event["payload"])
        elif canonical_payload_bytes is not None:
            stored_payload = _strip_sensitive_listen_fields(
                json.loads(canonical_payload_bytes)
            )
        else:
            stored_payload = _strip_sensitive_listen_fields(
                _json_ready(event["payload"])
            )
    if live_view_active is None:
        live_view_active = live_view_enabled(org=attempt.job.organization_id)
    live_seq: int | None = None
    if (
        live_view_active
        and rejection is None
        and event["type"] in _LIVE_VIEW_EVENT_TYPES
    ):
        attempt.job.live_event_seq += 1
        live_seq = attempt.job.live_event_seq
    row = HostedHarnessEvent(
        event_id=event["event_id"],
        attempt=attempt,
        sequence=event["sequence"],
        live_seq=live_seq,
        stage=event["stage"],
        event_type=event["type"],
        payload=stored_payload,
        digest=event["digest"],
        emitted_at=event["emitted_at"],
        accepted=rejection is None,
        rejection_code=rejection["code"] if rejection is not None else None,
        rejection_message=rejection["message"] if rejection is not None else None,
    )
    if pending_event_rows is not None:
        pending_event_rows.append(row)
    else:
        row.save(force_insert=True)
    summary = _ExistingEventSummary(
        event_id=event["event_id"],
        attempt_id=attempt.id,
        sequence=event["sequence"],
        digest=event["digest"],
    )
    if existing_by_id is not None:
        existing_by_id[event["event_id"]] = summary
    if existing_by_sequence is not None:
        existing_by_sequence[event["sequence"]] = summary
    if (
        rejection is None
        and live_seq is not None
        and attempt.job.test_execution_id is not None
    ):
        event_item = build_live_run_event_item(
            seq=live_seq,
            event_type=event["type"],
            emitted_at=event["emitted_at"],
            payload=stored_payload,
        )
        if pending_live_events is not None:
            pending_live_events.append((live_seq, event_item))
        else:
            publish_live_run_event(
                attempt.job.test_execution_id,
                live_seq,
                event_item,
            )
    if rejection is None and event["type"] == "stage_changed":
        attempt.job.current_stage = event["payload"]["to"]
        attempt.job.content_updated_at = timezone.now()
        if not defer_model_saves:
            attempt.job.save(
                update_fields=["current_stage", "content_updated_at", "updated_at"]
            )
    if rejection is None and event["type"] == "scenario_started":
        scenario_key = event["payload"]["scenario_key"]
        if started_scenario_keys is not None:
            started_scenario_keys.add(scenario_key)
        else:
            _mark_started_scenarios_ongoing(attempt, {scenario_key})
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
        if not defer_model_saves:
            attempt.save(
                update_fields=[
                    "effective_parallelism",
                    "degrade_reasons",
                    "updated_at",
                ]
            )
    if rejection is None and event["type"] == AlkV14EventType.CALL_MONITOR:
        payload = event["payload"]
        scenario_key = payload["scenario_key"]
        if (
            not attempt.terminal_event_received
            and attempt.job.cancel_requested_at is None
        ):
            provider = payload["provider"]
            if provider == CallMonitorProvider.VAPI.value:
                return (
                    "set",
                    scenario_key,
                    {
                        "listen_url": payload["listen_url"],
                        "provider": provider,
                        "expires_at": payload["expires_at"],
                    },
                )
            if provider == CallMonitorProvider.LIVEKIT.value:
                normalized_livekit_url = _normalize_livekit_origin_url(
                    payload["livekit_url"]
                )
                if normalized_livekit_url is None:
                    return None
                return (
                    "set",
                    scenario_key,
                    {
                        "room_name": payload["room_name"],
                        "livekit_url": normalized_livekit_url,
                        "provider": provider,
                        "expires_at": payload["expires_at"],
                    },
                )
    if rejection is None and event["type"] in {
        AlkV14EventType.SCENARIO_GRADING,
        LiveViewEventType.SCENARIO_RETRIED,
    }:
        scenario_key = event["payload"].get("scenario_key")
        if isinstance(scenario_key, str) and scenario_key:
            return ("clear_trial", scenario_key, None)
    if rejection is None and event["type"] == "terminal":
        payload = event["payload"]
        from simulate.services.hosted_harness import platform_set_failure

        kept = platform_set_failure(attempt)
        attempt.terminal_stage = "failed" if kept else payload["stage"]
        attempt.terminal_reason = payload.get("reason")
        attempt.terminal_failure = kept or payload.get("failure")
        attempt.terminal_event_received = True
        attempt.state = HostedHarnessAttempt.State.FINALIZING
        return ("clear_run", None, None)
    return None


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
    elif event_type == AlkV14EventType.HEARTBEAT:
        return _heartbeat_payload_error(payload)
    elif event_type == AlkV14EventType.SCENARIO_TURN:
        return _scenario_turn_payload_error(payload)
    elif event_type == AlkV14EventType.SCENARIO_GRADING:
        return _scenario_grading_payload_error(payload)
    elif event_type == AlkV14EventType.PROVIDER_PAUSED:
        return _provider_paused_payload_error(payload)
    elif event_type == AlkV14EventType.PROVIDER_RESUMED:
        return _provider_resumed_payload_error(payload)
    elif event_type == AlkV14EventType.CALL_MONITOR:
        return _call_monitor_payload_error(payload)
    return None


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonblank_str(value: object, *, max_length: int) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= max_length


def _parse_rfc3339_datetime(value: object) -> datetime | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or ("T" not in value and "t" not in value)
    ):
        return None
    try:
        parsed = parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    if parsed is None or timezone.is_naive(parsed):
        return None
    return parsed


def _allowed_listen_host_suffixes() -> tuple[str, ...]:
    raw_suffixes = getattr(
        settings,
        "LIVE_VIEW_VAPI_LISTEN_HOST_SUFFIXES",
        (".vapi.ai",),
    )
    if isinstance(raw_suffixes, str):
        suffixes = tuple(
            part.strip().lower() for part in raw_suffixes.split(",") if part.strip()
        )
    else:
        suffixes = tuple(
            str(part).strip().lower() for part in raw_suffixes if str(part).strip()
        )
    from simulate.testing.fake_guest.driver import is_fake_guest_allowed

    if is_fake_guest_allowed() and suffixes == (".vapi.ai",):
        suffixes = (*suffixes, ".vapi.example", "localhost", "127.0.0.1")
    return suffixes


def _hostname_matches_allowed_suffixes(
    hostname: str, suffixes: tuple[str, ...]
) -> bool:
    normalized_host = hostname.lower().rstrip(".")
    for raw_suffix in suffixes:
        normalized_suffix = raw_suffix.strip().lower().rstrip(".")
        if not normalized_suffix:
            continue
        if normalized_suffix.startswith("."):
            bare_domain = normalized_suffix[1:]
            if normalized_host == bare_domain or normalized_host.endswith(
                normalized_suffix
            ):
                return True
        elif normalized_host == normalized_suffix:
            return True
    return False


_VALID_LISTEN_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _is_valid_listen_url(value: object) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or not value.startswith(("ws://", "wss://"))
        or "\\" in value
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return False
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return False
    if (
        not parsed.hostname
        or "@" in parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    normalized_host = parsed.hostname.lower()
    if len(normalized_host) > 253 or not _VALID_LISTEN_HOSTNAME_RE.fullmatch(
        normalized_host
    ):
        return False
    from simulate.testing.fake_guest.driver import is_fake_guest_allowed

    allow_insecure_ws = is_fake_guest_allowed()
    allowed_schemes = {"wss", "ws"} if allow_insecure_ws else {"wss"}
    if parsed.scheme not in allowed_schemes:
        return False
    return _hostname_matches_allowed_suffixes(
        normalized_host, _allowed_listen_host_suffixes()
    )


def _is_valid_livekit_room_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 255
        and value.strip() == value
        and not any(char.isspace() or ord(char) < 32 for char in value)
    )


def _normalize_livekit_origin_url(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or not value.startswith(("ws://", "wss://"))
        or any(char.isspace() or ord(char) < 32 for char in value)
        or any(marker in value for marker in ("?", "#", ";", "\\", "@"))
    ):
        return None
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"ws", "wss"}
        or not parsed.netloc
        or not hostname
        or parsed.netloc.endswith(":")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query != ""
        or parsed.fragment != ""
        or (port is not None and not (1 <= port <= 65535))
    ):
        return None
    scheme = parsed.scheme.lower()
    normalized_host = hostname.lower()
    formatted_host = (
        f"[{normalized_host}]" if ":" in normalized_host else normalized_host
    )
    origin = (
        f"{scheme}://{formatted_host}:{port}"
        if port is not None
        else f"{scheme}://{formatted_host}"
    )
    return origin if len(origin) <= 2048 else None


def _is_valid_livekit_origin_url(value: object) -> bool:
    return _normalize_livekit_origin_url(value) is not None


def _heartbeat_payload_error(payload: dict[str, Any]) -> str | None:
    if not _HEARTBEAT_KEYS.issubset(payload):
        return "heartbeat requires active and queued"
    active = payload["active"]
    if not isinstance(active, list) or len(active) > 5000:
        return "heartbeat active must be a list of at most 5000 scenario keys"
    seen: set[str] = set()
    for scenario_key in active:
        if not _is_nonblank_str(scenario_key, max_length=255):
            return "heartbeat active entries must be non-empty strings up to 255 chars"
        if scenario_key in seen:
            return "heartbeat active entries must be unique"
        seen.add(scenario_key)
    queued = payload["queued"]
    if not _is_int(queued) or queued < 0:
        return "heartbeat queued must be a non-negative integer"
    return None


def _scenario_turn_payload_error(payload: dict[str, Any]) -> str | None:
    if not _SCENARIO_TURN_KEYS.issubset(payload):
        return "scenario_turn payload is missing required v1.4 keys"
    if not _is_nonblank_str(payload["scenario_key"], max_length=255):
        return "scenario_turn requires a non-empty scenario_key up to 255 chars"
    if not _is_int(payload["turn"]) or payload["turn"] < 0:
        return "scenario_turn turn must be a non-negative integer"
    if not isinstance(payload["role"], str) or payload["role"] not in _LIVE_TURN_ROLES:
        return "scenario_turn role must be one of caller, agent, worker, system"
    participant = payload["participant"]
    if not isinstance(participant, str) or len(participant) > 120:
        return "scenario_turn participant must be a string up to 120 chars"
    if not _is_int(payload["start_ms"]) or payload["start_ms"] < 0:
        return "scenario_turn start_ms must be a non-negative integer"
    end_ms = payload["end_ms"]
    if end_ms is not None and (not _is_int(end_ms) or end_ms < 0):
        return "scenario_turn end_ms must be a non-negative integer or null"
    text = payload["text"]
    if not isinstance(text, str) or len(text) > 4000:
        return "scenario_turn text must be a string up to 4000 chars"
    if not isinstance(payload["truncated"], bool):
        return "scenario_turn truncated must be a boolean"
    if not isinstance(payload["interrupted"], bool):
        return "scenario_turn interrupted must be a boolean"
    tool_calls = payload["tool_calls"]
    if not isinstance(tool_calls, list) or len(tool_calls) > 100:
        return "scenario_turn tool_calls must be a list of at most 100 items"
    for tool_call in tool_calls:
        if not isinstance(
            tool_call, dict
        ) or not _SCENARIO_TURN_TOOL_CALL_KEYS.issubset(tool_call):
            return "scenario_turn tool_call is missing required v1.4 keys"
        if not _is_nonblank_str(tool_call["id"], max_length=128):
            return (
                "scenario_turn tool_call id must be a non-empty string up to 128 chars"
            )
        if not _is_nonblank_str(tool_call["name"], max_length=255):
            return "scenario_turn tool_call name must be a non-empty string up to 255 chars"
        if (
            not isinstance(tool_call["status"], str)
            or tool_call["status"] not in _LIVE_TOOL_CALL_STATUSES
        ):
            return "scenario_turn tool_call status must be pending, ok, or error"
        latency_ms = tool_call["latency_ms"]
        if latency_ms is not None and (not _is_int(latency_ms) or latency_ms < 0):
            return "scenario_turn tool_call latency_ms must be a non-negative integer or null"
        if (
            not isinstance(tool_call["args_preview"], str)
            or len(tool_call["args_preview"]) > 500
        ):
            return (
                "scenario_turn tool_call args_preview must be a string up to 500 chars"
            )
        if (
            not isinstance(tool_call["result_preview"], str)
            or len(tool_call["result_preview"]) > 500
        ):
            return "scenario_turn tool_call result_preview must be a string up to 500 chars"
    handoff = payload["handoff"]
    if handoff is not None:
        if not isinstance(handoff, dict) or not _SCENARIO_TURN_HANDOFF_KEYS.issubset(
            handoff
        ):
            return "scenario_turn handoff must be null or an object with from and to"
        if not _is_nonblank_str(handoff["from"], max_length=120):
            return (
                "scenario_turn handoff from must be a non-empty string up to 120 chars"
            )
        if not _is_nonblank_str(handoff["to"], max_length=120):
            return "scenario_turn handoff to must be a non-empty string up to 120 chars"
    return None


def _scenario_grading_payload_error(payload: dict[str, Any]) -> str | None:
    if not _SCENARIO_GRADING_KEYS.issubset(payload):
        return "scenario_grading requires scenario_key"
    if not _is_nonblank_str(payload["scenario_key"], max_length=255):
        return "scenario_grading requires a non-empty scenario_key up to 255 chars"
    return None


def _provider_paused_payload_error(payload: dict[str, Any]) -> str | None:
    if not _PROVIDER_PAUSED_KEYS.issubset(payload):
        return "provider_paused requires provider, status_code, retry_after_s, queued"
    if not _is_nonblank_str(payload["provider"], max_length=64):
        return "provider_paused requires a non-empty provider up to 64 chars"
    if (
        not _is_int(payload["status_code"])
        or payload["status_code"] not in _PROVIDER_PAUSE_STATUS_CODES
    ):
        return "provider_paused status_code must be 429 or 503"
    if (
        not _is_int(payload["retry_after_s"])
        or not 0 <= payload["retry_after_s"] <= 3600
    ):
        return "provider_paused retry_after_s must be an integer between 0 and 3600"
    if not _is_int(payload["queued"]) or payload["queued"] < 0:
        return "provider_paused queued must be a non-negative integer"
    return None


def _provider_resumed_payload_error(payload: dict[str, Any]) -> str | None:
    if not _PROVIDER_RESUMED_KEYS.issubset(payload):
        return "provider_resumed requires provider"
    if not _is_nonblank_str(payload["provider"], max_length=64):
        return "provider_resumed requires a non-empty provider up to 64 chars"
    return None


def _call_monitor_payload_error(payload: dict[str, Any]) -> str | None:
    if not _CALL_MONITOR_BASE_KEYS.issubset(payload):
        return "call_monitor requires scenario_key, provider, and expires_at"
    if not _is_nonblank_str(payload["scenario_key"], max_length=255):
        return "call_monitor requires a non-empty scenario_key up to 255 chars"
    provider = payload["provider"]
    if not isinstance(provider, str) or provider not in _CALL_MONITOR_PROVIDERS:
        return "call_monitor provider must be one of vapi, livekit"
    expires_at = payload["expires_at"]
    if expires_at is not None and _parse_rfc3339_datetime(expires_at) is None:
        return "call_monitor expires_at must be an RFC 3339 timestamp with timezone or null"
    if provider == CallMonitorProvider.VAPI.value:
        if "listen_url" not in payload or not _is_valid_listen_url(
            payload["listen_url"]
        ):
            return "call_monitor listen_url must be a valid ws:// or wss:// URI up to 2048 chars"
        if (
            payload.get("room_name") is not None
            or payload.get("livekit_url") is not None
        ):
            return "call_monitor vapi payload must not include room_name or livekit_url"
        return None
    if provider == CallMonitorProvider.LIVEKIT.value:
        if "room_name" not in payload or not _is_valid_livekit_room_name(
            payload["room_name"]
        ):
            return "call_monitor room_name must be a non-empty string up to 255 chars without whitespace"
        if "livekit_url" not in payload or not _is_valid_livekit_origin_url(
            payload["livekit_url"]
        ):
            return "call_monitor livekit_url must be a valid ws:// or wss:// origin up to 2048 chars"
        if payload.get("listen_url") is not None:
            return "call_monitor livekit payload must not include listen_url"
        return None
    return "call_monitor provider must be one of vapi, livekit"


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


def _assert_current_attempt(attempt: HostedHarnessAttempt) -> None:
    if (
        getattr(attempt, "state", None) == HostedHarnessAttempt.State.SUPERSEDED
        or attempt.attempt_number < attempt.job.current_attempt_number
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


def _resolve_attempt_tool_trace(
    *,
    job: HostedHarnessJob,
    scenario_key: str,
    attempt: HostedHarnessAttempt | None,
    recovered: Sequence[HostedHarnessArtifact],
    existing_artifacts: Mapping[str, Any] | None = None,
    same_receipt_digest: bool = False,
) -> HostedHarnessArtifact | None:
    """Select only a tool_trace uploaded or recovered for this attempt.

    Post-migration attempts start with ``uploaded_tool_traces == {}`` and require
    explicit upload or recovery provenance. Pre-migration attempts (``None`` or
    marked partial during a rolling deploy) retain a bounded compatibility path so
    pre-deploy traces and duplicate receipt replays are preserved without leaking
    prior attempts' traces across reruns.
    """
    if attempt is not None:
        uploaded = attempt.uploaded_tool_traces
        if isinstance(uploaded, dict):
            trace_sha = uploaded.get(scenario_key)
            if isinstance(trace_sha, str) and trace_sha.strip():
                trace = HostedHarnessArtifact.no_workspace_objects.filter(
                    job=job,
                    sha256=trace_sha.strip().removeprefix("sha256:"),
                    kind="tool_trace",
                ).first()
                if trace is not None:
                    return trace
    if recovered:
        candidates = {
            item.sha256: item for item in recovered if item.kind == "tool_trace"
        }
        if len(candidates) == 1:
            return next(iter(candidates.values()))
    if attempt is None:
        return (
            HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                scenario_key=scenario_key,
                kind="tool_trace",
            )
            .order_by("created_at")
            .last()
        )

    is_legacy_untracked = attempt.uploaded_tool_traces is None or (
        isinstance(attempt.uploaded_tool_traces, dict)
        and bool(attempt.uploaded_tool_traces.get(_LEGACY_PARTIAL_TRACES_KEY))
    )
    if not is_legacy_untracked:
        return None

    if same_receipt_digest:
        existing_trace = (
            existing_artifacts.get("tool_trace")
            if isinstance(existing_artifacts, Mapping)
            else None
        )
        existing_sha = (
            existing_trace.get("sha256")
            if isinstance(existing_trace, Mapping)
            else None
        )
        if isinstance(existing_sha, str) and existing_sha.strip():
            return HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256=existing_sha.strip().removeprefix("sha256:"),
                kind="tool_trace",
            ).first()
        return None

    if attempt.attempt_number == 1:
        return (
            HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                scenario_key=scenario_key,
                kind="tool_trace",
            )
            .order_by("created_at")
            .last()
        )

    manifest_trace_shas: set[str] = set()
    for manifest_body in HostedHarnessManifest.no_workspace_objects.filter(
        attempt=attempt
    ).values_list("body", flat=True):
        if not isinstance(manifest_body, Mapping):
            continue
        entries = manifest_body.get("entries")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (
                isinstance(entry, Mapping)
                and entry.get("kind") == "tool_trace"
                and entry.get("scenario_key") == scenario_key
            ):
                raw_artifact_id = entry.get("artifact_id")
                if isinstance(raw_artifact_id, str) and raw_artifact_id.strip():
                    manifest_trace_shas.add(
                        raw_artifact_id.strip().removeprefix("sha256:")
                    )
    if len(manifest_trace_shas) == 1:
        return HostedHarnessArtifact.no_workspace_objects.filter(
            job=job,
            sha256=next(iter(manifest_trace_shas)),
            kind="tool_trace",
        ).first()
    return None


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
    attempt: HostedHarnessAttempt | None = None,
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
        elif call_data.get("duration_ms") is not None:
            call.duration_seconds = round(call_data["duration_ms"] / 1000)
        elif call.started_at and call.ended_at:
            call.duration_seconds = round(
                max(0.0, (call.ended_at - call.started_at).total_seconds())
            )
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
    record_harness_target(metadata, call, job=job)
    previous_receipt = metadata.get("hosted_harness_receipt") or {}
    same_receipt_digest = (
        isinstance(previous_receipt, dict)
        and bool(body.get("digest"))
        and previous_receipt.get("digest") == body.get("digest")
    )
    if not same_receipt_digest:
        metadata.pop("hosted_harness_recovered_artifact_ids", None)
    if recovered_artifact_ids is not None:
        metadata["hosted_harness_recovered_artifact_ids"] = recovered_artifact_ids
    else:
        recovered_artifact_ids = metadata.get("hosted_harness_recovered_artifact_ids")
    metadata["hosted_harness_receipt"] = _sanitize_receipt_for_storage(body)
    # Checks the case's proof never verified on these versions are graded unmeasured; the receipt stays as sealed.
    # The case this call ran, stored once for every reader (a receipt's `scenario_key` names the execution).
    metadata[SCENARIO_KEY] = metadata.get(SCENARIO_KEY) or case_key(allocation)
    unverified = unverified_checks(job, metadata[SCENARIO_KEY])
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
            if isinstance(code, str):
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
        recovered: list[HostedHarnessArtifact] = []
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
        tool_trace = _resolve_attempt_tool_trace(
            job=job,
            scenario_key=scenario_key,
            attempt=attempt,
            recovered=recovered,
            existing_artifacts=metadata.get("hosted_harness_artifacts"),
            same_receipt_digest=same_receipt_digest,
        )
        if tool_trace is not None and all(
            artifact.id != tool_trace.id for artifact in artifacts
        ):
            artifacts.append(tool_trace)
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
                **(
                    {"attempt_id": str(attempt.id)}
                    if artifact.kind == "tool_trace" and attempt is not None
                    else {}
                ),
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

        transcript = next(
            (item for item in artifacts if item.kind == "transcript"), None
        )
        base_time = None
        if transcript is not None:
            base_time = _ingest_hosted_transcript(call, transcript, metadata)
            chat_stored = (
                call.simulation_call_type == CallExecution.SimulationCallType.TEXT
            )
            call.transcript_available = True
            update_fields.append("transcript_available")
        existing_provider_call_data = getattr(call, "provider_call_data", None)
        if tool_trace is not None:
            provider_data = dict(existing_provider_call_data or {})
            livekit_data = dict(provider_data.get("livekit") or {})
            livekit_data["tool_calls"] = _read_hosted_tool_trace(tool_trace, base_time)
            provider_data["livekit"] = livekit_data
            call.provider_call_data = provider_data
            update_fields.append("provider_call_data")
        elif isinstance(existing_provider_call_data, dict):
            existing_livekit = existing_provider_call_data.get("livekit")
            if isinstance(existing_livekit, dict) and "tool_calls" in existing_livekit:
                provider_data = dict(existing_provider_call_data)
                cleaned_livekit = dict(existing_livekit)
                cleaned_livekit.pop("tool_calls", None)
                if cleaned_livekit:
                    provider_data["livekit"] = cleaned_livekit
                else:
                    provider_data.pop("livekit", None)
                call.provider_call_data = provider_data or None
                update_fields.append("provider_call_data")
        _ingest_hosted_visual_artifacts(artifacts, metadata)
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
    call.call_metadata = metadata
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
    )
    from simulate.services.harness_evals import (
        _tool_evaluation_on,
        runnable_eval_config_ids,
    )
    from simulate.services.scoring_status import locked_call_metadata_update

    _apply_harness_evaluation_outputs(call)
    update_fields.append("eval_outputs")
    # The same CallExecution row is intentionally reused across user-triggered reruns so the old
    # result remains visible until its replacement receipt arrives.  Once that receipt lands it
    # is authoritative for this row: never leave an earlier attempt's transport failure attached
    # to a later completed call.
    call.error_message = ""
    if body.get("failure"):
        call.error_message = body["failure"]["message"]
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
    finished_id = call.id
    transaction.on_commit(lambda: dispatch_worker_read(finished_id), robust=True)
    if call.status == CallExecution.CallStatus.COMPLETED:
        call_id = call.id
        run_test_id = getattr(call.test_execution, "run_test_id", None)
        transaction.on_commit(
            lambda: _dispatch_csat_once(CallExecution.objects.get(id=call_id))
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
                    CallExecution.objects.get(id=call_id),
                    eval_config_ids=selected,  # [] stays [], never None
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
                lambda: locked_call_metadata_update(call_id, _mark_eval_side),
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


def sub_goal_result(goal: dict[str, Any]) -> str | None:
    """pass, fail, not_applicable, inconclusive or unmeasured; a receipt from before verdicts reads from `held`."""
    if goal.get("verdict"):
        return str(goal["verdict"])
    if not isinstance(goal.get("held"), bool):
        return None
    return "pass" if goal["held"] else "fail"


# The checks of a trial's case its proof never verified on the run's versions, kept on the call (`unverified_checks`).
UNVERIFIED_KEY = "harness_unverified_checks"
UNVERIFIED_REASON = "This check was never verified for this scenario, so it does not count against the agent."


def case_key(allocation: Any) -> str:
    """The scenario key of the case a call ran: its execution's source scenario, else its registration's. A receipt's
    `scenario_key` names the execution (a trial's own key), never the case."""
    source = getattr(allocation, "source_scenario", None)
    return str(source.scenario_key if source is not None else allocation.scenario_key)


def unverified_checks(job: HostedHarnessJob, scenario_key: str) -> list[str]:
    """The checks the case's proof on the run's suite and environment versions could not verify (its `excused`, which a
    step it could only assume would have decided): the run's agent version's own entry when it has one, else the
    case's entry; none without a proof. A proof plays the reference, not the agent, so another version's still says
    which checks it could verify."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning.versions import OTHER_AGENTS

    if not (job.suite_version_id and job.environment_version_id):
        return []
    proofs = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=job.suite_version_id,
            environment_version_id=job.environment_version_id,
        )
        .values_list("proofs", flat=True)
        .first()
    ) or {}
    token = scenario_token(scenario_key)
    entry = next(
        (one for key, one in proofs.items() if scenario_token(key) == token), None
    )
    if not isinstance(entry, dict):
        return []
    own = (entry.get(OTHER_AGENTS) or {}).get(str(job.agent_version_id))
    entry = own if isinstance(own, dict) else entry
    return sorted(str(one) for one in entry.get("excused") or [])


def graded_sub_goals(sub_goals: list[Any], unverified: list[str]) -> list[Any]:
    """The sub-goals with each task and worker check the proof never verified read unmeasured, whether it held or not:
    what the proof never showed passes right behaviour and fails wrong behaviour is never the agent's pass or failure."""
    return [
        (
            {**goal, "held": None, "verdict": "unmeasured", "reason": UNVERIFIED_REASON}
            if isinstance(goal, dict)
            and goal.get("name") in unverified
            and sub_goal_result(goal) in SUB_GOAL_PASSED
            else goal
        )
        for goal in sub_goals
    ]


def graded_receipt(body: dict[str, Any], unverified: list[str]) -> dict[str, Any]:
    """The receipt as graded: each task check the proof never verified reads unmeasured, and a trial with one is never
    passed: it fails only on a verified check or an evaluation that failed, else it has no score. A trial that ended on
    a failure of the agent's keeps its status; one that ended on a failure of ours (any other domain) is errored, never
    the agent's failure."""
    if not unverified:
        return body
    raw_sub_goals = list(body.get("sub_goals") or [])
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


def graded_call_receipt(metadata: Any) -> Any:
    """A call's stored receipt as graded (`graded_receipt`), from the unverified checks kept beside it."""
    receipt = (
        metadata.get("hosted_harness_receipt") if isinstance(metadata, dict) else None
    )
    unverified = metadata.get(UNVERIFIED_KEY) if isinstance(metadata, dict) else None
    return (
        graded_receipt(receipt, unverified)
        if isinstance(receipt, dict) and unverified
        else receipt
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
                "reason": str(goal.get("reason") or ""),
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
    if not isinstance(value, (int, float)):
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


def _rebased(
    value: dict[str, Any], base_time: float | None, *, field: str
) -> dict[str, Any]:
    """A row with an epoch `at` placed on the transcript's clock as `start_time_ms`."""
    at = _timing_number(value.get("at"), field=field)
    if base_time is not None and at is not None and at > 0:
        value["start_time_ms"] = int(round((at - base_time) * 1000))
    return value


def _read_hosted_json_artifact(artifact: HostedHarnessArtifact, *, field: str) -> Any:
    response = None
    try:
        response = get_storage_client().get_object(
            UPLOAD_BUCKET_NAME, artifact.object_key
        )
        raw = _decode_artifact_text(response.read(), field=field)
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


def _ingest_hosted_visual_artifacts(
    artifacts: list[HostedHarnessArtifact],
    metadata: dict[str, Any],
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
        parsed_tl = _read_hosted_json_artifact(timeline_art, field="visual timeline")
        if isinstance(parsed_tl, (dict, list)):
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
        parsed_guards = _read_hosted_json_artifact(guards_art, field="cua guards")
        if isinstance(parsed_guards, dict):
            visual["cua_guards"] = parsed_guards
    if rlds_art is not None:
        is_parquet = "parquet" in str(rlds_art.content_type or "").lower()
        rlds_meta: dict[str, Any] = {
            "schema_version": "alk.rlds-verl.v1",
            "object_key": rlds_art.object_key,
            "sha256": rlds_art.sha256,
            "format": "parquet" if is_parquet else "jsonl",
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


def _read_hosted_tool_trace(
    artifact: HostedHarnessArtifact, base_time: float | None
) -> list[dict[str, Any]]:
    """Read the sealed JSONL tool trace into the authorized call detail payload.

    A call's epoch ``at`` is rebased onto the transcript's clock, so the call
    sits at its turn in the transcript and playback reaches it.
    """
    response = None
    try:
        response = get_storage_client().get_object(
            UPLOAD_BUCKET_NAME, artifact.object_key
        )
        raw = _decode_artifact_text(response.read(), field="tool trace artifact")
        calls: list[dict[str, Any]] = []
        for line in _jsonl_lines(raw):
            if not line.strip():
                continue
            try:
                value = _load_artifact_json(line, field="tool trace artifact")
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                calls.append(_rebased(value, base_time, field="tool trace artifact"))
        # These calls are stored in provider_call_data. Malformed lines are skipped
        # above; text Postgres cannot store is stored cleaned, as for the transcript,
        # so it does not refuse the graded receipt. The sealed artifact is unchanged.
        return cast(list[dict[str, Any]], storable_jsonb_strings(calls))
    finally:
        if response is not None:
            response.close()
            response.release_conn()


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
    for field in _TARGET_TOKEN_FIELDS.values():
        metrics.pop(field, None)
    for source, field in _TARGET_TOKEN_FIELDS.items():
        if usage.get(source) is not None:
            metrics[field] = usage[source]
    call.conversation_metrics_data = metrics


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
    metadata: dict[str, Any] | None, base_time: float | None
) -> float | None:
    """The world actors' actions put on the transcript's clock; returns that clock's base."""
    for action in (metadata or {}).get(WORLD_ACTIONS_KEY) or []:
        _rebased(action, base_time, field="world actions")
    return base_time


def _ingest_hosted_transcript(
    call: CallExecution,
    artifact: HostedHarnessArtifact,
    metadata: dict[str, Any] | None = None,
) -> float | None:
    """Materialize the sealed transcript artifact into the normal call transcript model.

    The v2 producer emits structured JSON.  Raw text remains supported for artifacts uploaded by
    older guests, so upgrading the platform does not invalidate already-running attempts.
    Returns the epoch second the stored turn offsets are measured from, when the turns are timed.
    """
    base_time = None
    response = None
    try:
        response = get_storage_client().get_object(
            UPLOAD_BUCKET_NAME, artifact.object_key
        )
        raw = _decode_artifact_text(response.read(), field="transcript artifact")
        try:
            payload = _load_artifact_json(raw, field="transcript artifact")
        except json.JSONDecodeError:
            payload = {"transcript": raw, "messages": []}
        # An agent's reply can hold U+0000 or half of an emoji. The rendered call
        # keeps the rest of that text rather than refusing the graded receipt; the
        # sealed artifact and the signed receipt stay as they were verified.
        payload = storable_jsonb_strings(payload)
        messages = payload.get("messages") if isinstance(payload, dict) else []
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
            actions = _entries(actions)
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
                base_time = (
                    call_start
                    if call_start is not None and call_start <= min(sent)
                    else min(sent)
                )
            segments = []
            asked_at = None
            for message in messages:
                segment: dict[str, Any] = {
                    "speaker_role": str(message.get("role") or "unknown"),
                    "content": str(message.get("content") or ""),
                }
                if message.get("tool_calls"):
                    segment["tool_calls"] = message["tool_calls"]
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
            return _placed_world_actions(metadata, base_time)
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
        _apply_receipt_to_call(allocation, body, attempt=attempt)


def _json_ready(value: object) -> object:
    import json

    return json.loads(canonical_json_bytes(value))
