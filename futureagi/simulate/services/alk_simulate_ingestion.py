"""Business logic for ALK sim ingestion.

All view code delegates here. Nothing in this module knows about DRF, requests,
or serializers — inputs are plain Python objects/dicts, outputs are dataclasses
or dicts. Callable from views, Temporal activities, tests, or the shell.

Recording/artifact URLs are supplied by the client as strings; the backend
never uploads bytes (same pattern as the Vapi provider adapter).
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any, BinaryIO, cast

import structlog
from django.core.files.base import File
from django.db import transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from model_hub.models.evals_metric import EvalTemplate
from simulate.constants.hosted_harness import (
    ALK_ONGOING_AT_KEY,
    ALK_REPORTED_DURATION_KEY,
    SCENARIO_KEY,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.scenarios import run_test_scenario_scope
from simulate.models.test_execution import CallTranscript
from simulate.pydantic_schemas.chat import ChatRole
from simulate.semantics import SupportedProviders
from simulate.serializers.alk_simulate_ingestion import MAX_RESULT_DURATION_SECONDS
from simulate.services.call_metadata_prompts import (
    CALL_PROMPT_REFS_KEY,
    deduplicate_call_metadata_prompts,
)
from simulate.services.call_provider import HOSTED_TARGET_PROVIDER
from simulate.services.call_transcripts import SpokenTurn, store_transcript
from simulate.services.harness_run_evals import stamp_eval_queued
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.services.scoring_status import (
    CSAT_STAMP_KEY,
    TRANSPORT_RUN_STATUSES,
    locked_call_metadata_update,
    settle_run_after_commit,
)
from simulate.services.test_executor import (
    TestExecutor,
    _run_simulate_evaluations_task,
)
from simulate.types import worker_subject_id
from simulate.utils.chat_timeline import (
    ALK_REPORTED_DURATION_MS,
    chat_start_ms,
    in_call_ms,
    wall_window_ms,
)
from simulate.utils.ended_reason import (
    ENDED_REASON_SOURCE_KEY,
    to_canonical_ended_reason,
)
from simulate.utils.eval_summary import INCONCLUSIVE_OUTPUT, NOT_APPLICABLE_OUTPUT
from simulate.utils.processing_outcomes import (
    HARNESS_VERDICT_WITHHELD_KEY,
    SILENT_AGENT_SKIP_REASON,
    build_skipped_eval_output_payload,
    is_harness_verdict_withheld,
    is_silent_agent_skip,
    set_processing_skip_metadata,
)
from simulate.utils.template_rows import (
    SCENARIO_ROW_ATTRIBUTION,
    UNKNOWN_PERSONA,
    names_own_scenario,
)
from simulate.utils.test_execution_utils import (
    generate_simulator_agent_prompt,
    is_fix_check_run,
)
from simulate.utils.websocket_notifications import notify_simulation_update
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import get_object_url, get_storage_client
from tracer.models.observability_provider import ProviderChoices

logger = structlog.get_logger(__name__)

DEFAULT_BATCH_SIZE = 9
# The origin of a run test's one scenario that holds every persona as a dataset row.
GROUPED_SCENARIOS_ORIGIN = "alk_sdk_ingestion_grouped"
# Who records an execution's call results, kept in its ``execution_metadata``.
# The SDK start route marks the executions an SDK caller starts and so records
# itself; the platform's hosted runner and hosted harness mark the executions
# they start. Written once the execution exists, before any call is allocated.
# The same key in a call's ``call_metadata`` hands that one call to the
# platform, as a hosted rerun of chosen calls does.
RESULT_SINK_KEY = "result_sink"
SDK_RESULT_SINK = "sdk"
HOSTED_RUNNER_RESULT_SINK = "hosted_runner"
HOSTED_HARNESS_RESULT_SINK = "hosted_harness"
NATIVE_TEMPORAL_RESULT_SINK = "native_temporal"
PLATFORM_RESULT_SINKS = (
    HOSTED_RUNNER_RESULT_SINK,
    HOSTED_HARNESS_RESULT_SINK,
    NATIVE_TEMPORAL_RESULT_SINK,
)
_ALK_BATCH_CLAIMED_KEY = "alk_batch_claimed"
# Most an SDK caller's reported duration may differ from its start and end times.
_DURATION_TIMES_TOLERANCE_SECONDS = 5
# Leeway on the time since the internal runner's case-started ping, for clock
# skew and the request in flight.
_PING_CLOCK_LEEWAY_SECONDS = 5
# Bookkeeping keys the backend owns inside ``call_metadata``. A result PATCH
# merges caller-supplied ``call_metadata`` caller-wins, so the caller must not be
# able to set these — otherwise a PATCH could release a claimed row
# (``alk_batch_claimed``) or re-trigger cost deduction / CSAT dispatch.
_RESERVED_CALL_METADATA_KEYS = frozenset(
    {
        _ALK_BATCH_CLAIMED_KEY,
        ALK_REPORTED_DURATION_MS,
        HOSTED_TARGET_PROVIDER,
        # Marks a call an ALK runner records, and who records it; the per-call
        # routes and /batch read them.
        "external_runner",
        RESULT_SINK_KEY,
        "cost_deducted",
        "csat_dispatched",
        # Eval/CSAT idempotency guards + failure diagnostics the backend owns;
        # a caller flipping these could suppress or re-trigger eval dispatch.
        "eval_started",
        "eval_dispatch_failed",
        "csat_dispatch_failed",
        "csat_status",
        "csat_error",
        # The scoring clocks and the run gate read these; a caller setting them
        # could hold a call open, time it out early, or close it unscored.
        "eval_completed",
        "eval_queued",
        "eval_progress_at",
        "csat_stamped_at",
        "alk_result_digest",
        "alk_artifact_manifest_digest",
        "alk_recording_artifacts",
        "alk_visual_artifacts",
        # Server-owned benchmark grading verdicts and artifacts — callers must
        # never forge official benchmark scores via call_metadata.
        "benchmark_grader",
        "benchmark_verdict",
        "benchmark_trial_artifacts",
        "hosted_harness_receipt",
        # The billed duration's bounds and the agent's call limit snapshot.
        ALK_ONGOING_AT_KEY,
        ALK_REPORTED_DURATION_KEY,
        "max_call_duration_in_minutes",
        # Backend-owned simulation routing, session, harness, and billing-guard keys.
        "simulation_assistant_id",
        "simulation_phone_id",
        "harness_outcome_status",
        "chat_session_id",
        "voice_cost_charged_attempt",
        "text_cost_charged_attempt",
        "billed_text_tokens",
        "text_call_usage_receipts",
        "system_engine_costs_verified",
        "system_engine_cost_micros",
        # Server-owned template-row reconciliation markers used for batch slot
        # deduplication and serializer leak guards.
        "persona_attribution",
        "template_row_id_replaced",
        "template_row_data_replaced",
        # Where the end reason came from; only the backend sets it.
        ENDED_REASON_SOURCE_KEY,
    }
)

_RESERVED_CALL_METADATA_PREFIXES = ("harness_",)

# The harness reports the checks it ran on the result it sends: these keys are
# the result caller's, read and normalized by _apply_harness_evaluation_outputs,
# even though they share the backend-owned prefix.
_RESULT_CALLER_HARNESS_KEYS = frozenset({"harness_evaluations"})


def is_reserved_call_metadata_key(key: str) -> bool:
    """Return True if ``key`` is backend-owned and must not be set by callers."""
    return key in _RESERVED_CALL_METADATA_KEYS or any(
        key.startswith(prefix) for prefix in _RESERVED_CALL_METADATA_PREFIXES
    )


def _is_reserved_result_metadata_key(key: str) -> bool:
    """Like is_reserved_call_metadata_key, for the metadata of an SDK call result."""
    if key in _RESULT_CALLER_HARNESS_KEYS:
        return False
    return is_reserved_call_metadata_key(key)


_STATUS_MAP = {
    "completed": CallExecution.CallStatus.COMPLETED,
    "failed": CallExecution.CallStatus.FAILED,
    "cancelled": CallExecution.CallStatus.CANCELLED,
}

_COST_FIELDS = (
    "stt_cost_cents",
    "llm_cost_cents",
    "tts_cost_cents",
    "storage_cost_cents",
    "cost_cents",
)

_TRANSCRIPT_ROLE_TO_METRIC_ROLE = {
    CallTranscript.SpeakerRole.USER: "user",
    CallTranscript.SpeakerRole.ASSISTANT: "bot",
}

# Stable IDs let externally-computed harness checks live in ``eval_outputs``
# without creating a new global EvalTemplate for every deterministic database
# assertion. Platform-backed checks use their real SimulateEvalConfig ID; only
# execution-native checks use this namespace.
_HARNESS_EVAL_NAMESPACE = uuid.UUID("754ea237-3306-4c91-a718-c3e1c304689c")
# Not applicable and inconclusive are neither a pass nor a fail: no pass rate counts them.
_HARNESS_OUTPUTS = {
    "pass": "Passed",
    "fail": "Failed",
    "not_applicable": NOT_APPLICABLE_OUTPUT,
    "inconclusive": INCONCLUSIVE_OUTPUT,
}


@dataclass(frozen=True)
class BatchCreateResult:
    call_execution_ids: list[str]
    has_more: bool
    batched_scenarios: list[str]


@dataclass(frozen=True)
class IngestionResult:
    call_execution_id: str
    status: str
    eval_dispatched: bool


class ALKSimulateIngestionError(Exception):
    """Raised when a LiveKit ingestion request cannot be satisfied.

    Views translate this into a 400 response; internal callers can catch and
    branch. The message is safe to surface to the caller — do not include
    sensitive detail.
    """


class ALKSimulateInvalidCallTypeError(ALKSimulateIngestionError):
    """The target CallExecution is not a VOICE row."""


class ALKSimulateNothingToCreateError(ALKSimulateIngestionError):
    """All scenarios and dataset rows for this test execution are already batched."""


class ALKSimulateFinishedCallError(ALKSimulateIngestionError):
    """An SDK write reached a call that has already finished."""


class ALKSimulateCallNotFoundError(ALKSimulateIngestionError):
    """The call is not one an SDK caller may write; answered as a missing call."""


class ALKSimulateExecutionNotFoundError(ALKSimulateIngestionError):
    """The execution is not one an SDK caller allocates calls for; answered as a
    missing execution."""


class ALKSimulateRecordingsNotKeptError(ALKSimulateIngestionError):
    """The call's environment does not keep recordings."""


class ALKSimulateIdempotencyConflictError(ALKSimulateIngestionError):
    """Raised when an Idempotency-Key is reused with a different request payload."""


_MAX_IDEMPOTENCY_KEY_LEN = 255


def _normalize_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    cleaned = str(key).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_IDEMPOTENCY_KEY_LEN:
        raise ALKSimulateIngestionError(
            f"Idempotency-Key must be at most {_MAX_IDEMPOTENCY_KEY_LEN} characters"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ALKSimulateIngestionError(
            "Idempotency-Key must not contain control characters"
        )
    return cleaned


def _idempotency_fingerprint(payload: dict) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


FINISHED_CALL_WRITE_REFUSAL = "This call has finished and takes no further results"
RECORDINGS_NOT_KEPT_REFUSAL = (
    "Recordings are not kept for this environment's artifact level"
)


def _recordings_allowed_for_upload(run_test_id) -> bool:
    """Whether ALK ingestion may store audio or recording URLs for ``run_test_id``.

    Reads every harness job owning the run test, soft-deleted ones included,
    and allows storage only when either no harness job owns the run test or
    every owning job's artifact level explicitly admits recording artifacts.
    An unrecognized or empty level on a harness job is treated as not keeping
    recordings.
    """
    if not run_test_id:
        return True
    from simulate.services.harness_evals import _run_test_owners
    from simulate.services.hosted_harness_ingestion import (
        _ALLOWED_ARTIFACTS,
        _RECORDING_ARTIFACT_KINDS,
    )

    levels = list(
        _run_test_owners()
        .filter(run_test_id=run_test_id)
        .values_list("artifact_level", flat=True)
        .distinct()
    )
    if not levels:
        return True
    for level in levels:
        allowed = _ALLOWED_ARTIFACTS.get(str(level or ""))
        if allowed is None or set(allowed).isdisjoint(_RECORDING_ARTIFACT_KINDS):
            return False
    return True


def with_result_sink(metadata: dict | None, sink: str) -> dict:
    """A copy of an execution's ``execution_metadata`` or a call's
    ``call_metadata`` naming ``sink`` as who records its call results."""
    metadata = dict(metadata or {})
    metadata[RESULT_SINK_KEY] = sink
    return metadata


def is_platform_owned_call(call_execution: CallExecution) -> bool:
    """Whether this one call was handed to the platform (see ``RESULT_SINK_KEY``)."""
    metadata = call_execution.call_metadata or {}
    return metadata.get(RESULT_SINK_KEY) in PLATFORM_RESULT_SINKS


def sdk_writable_calls(queryset):
    """``queryset`` narrowed to the calls an SDK caller may write: marked for an
    ALK runner, never queued for the platform to place, not linked to a hosted
    harness job, not handed to the platform themselves, and not on an execution
    whose results the platform records."""
    from simulate.models.hosted_harness import HostedHarnessJob
    from simulate.models.run_test import CreateCallExecution

    placed_by_platform = Exists(
        CreateCallExecution._base_manager.filter(call_execution_id=OuterRef("pk"))
    )
    owned_by_harness = Exists(
        HostedHarnessJob._base_manager.filter(
            test_execution_id=OuterRef("test_execution_id")
        )
    )
    queryset = queryset.filter(
        ~placed_by_platform,
        ~owned_by_harness,
        call_metadata__contains={"external_runner": "alk"},
    )
    for sink in PLATFORM_RESULT_SINKS:
        platform_sink = {RESULT_SINK_KEY: sink}
        queryset = queryset.exclude(call_metadata__contains=platform_sink)
        queryset = queryset.exclude(
            test_execution__execution_metadata__contains=platform_sink
        )
    return queryset


def _refuse_unless_sdk_writable(call_execution: CallExecution) -> None:
    """Raise unless the call, as it is now, is one an SDK caller may write.
    Called with the call's row locked, so the answer holds for the write."""
    calls = CallExecution._base_manager.filter(id=call_execution.id, deleted=False)
    if not sdk_writable_calls(calls).exists():
        raise ALKSimulateCallNotFoundError("Call execution not found")


def is_sdk_owned_execution(test_execution: TestExecution) -> bool:
    """Whether an SDK caller started this execution and so allocates its calls.

    An execution started before executions recorded who records their results
    carries no ``RESULT_SINK_KEY``. It counts as the SDK's when it has no call
    queued for the platform to place and either:
    - already holds a call marked for an ALK runner (an SDK run past its first
      page), or
    - has zero calls and still carries the pre-allocation SDK execution shape
      (``picked_up_by_executor=True``, ``PENDING``, ``total_calls=0``, not
      completed, and no hosted-harness metadata keys).
    """
    from simulate.models.hosted_harness import HostedHarnessJob
    from simulate.models.run_test import CreateCallExecution

    if HostedHarnessJob._base_manager.filter(
        test_execution_id=test_execution.id
    ).exists():
        return False
    metadata = test_execution.execution_metadata or {}
    if RESULT_SINK_KEY in metadata:
        return bool(metadata[RESULT_SINK_KEY] == SDK_RESULT_SINK)
    if CreateCallExecution._base_manager.filter(
        call_execution__test_execution_id=test_execution.id
    ).exists():
        return False
    calls = CallExecution._base_manager.filter(test_execution_id=test_execution.id)
    if calls.filter(
        deleted=False,
        call_metadata__contains={"external_runner": "alk"},
    ).exists():
        return True
    if calls.exists():
        return False
    return bool(
        test_execution.picked_up_by_executor
        and test_execution.status == TestExecution.ExecutionStatus.PENDING
        and test_execution.completed_at is None
        and test_execution.total_calls == 0
        and not metadata.get("environment_job_id")
        and not metadata.get("harness_executions")
    )


# A call in one of these states has finished and takes no further SDK writes.
# ANALYZING is a chat whose conversation has ended and is being scored.
TERMINAL_CALL_STATUSES = frozenset(
    {
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
        CallExecution.CallStatus.ANALYZING,
    }
)


def is_terminal_call(call_execution: CallExecution) -> bool:
    return call_execution.status in TERMINAL_CALL_STATUSES


def is_sealed_result_retry(
    call_execution: CallExecution, payload: dict[str, Any]
) -> bool:
    """Whether this result repeats the one the call already holds: a stored
    result digest exists and the incoming digest equals it. A call with no
    stored digest has no result a retry could repeat."""
    stored = (call_execution.call_metadata or {}).get("alk_result_digest")
    return bool(stored) and stored == payload.get("result_digest")


def sealed_retry_outcome(call_execution: CallExecution) -> IngestionResult:
    """The answer to a retry of a finished call's result, which writes nothing
    to the call and charges and dispatches nothing. It does run the parent's
    roll-up again, which only moves a run still in transport whose calls have
    all finished, so a roll-up that failed after the first result is repaired."""
    try:
        _roll_up_external_execution(call_execution.test_execution_id)
    except Exception:
        logger.exception(
            "alk_sealed_retry_roll_up_failed",
            call_execution_id=str(call_execution.id),
        )
    return IngestionResult(
        call_execution_id=str(call_execution.id),
        status="ingested",
        eval_dispatched=False,
    )


_ALK_RECORDING_PREFIX = "alk-sim/recordings"
_RECORDING_CHUNK_BYTES = 1024 * 1024
# The audio extensions a recording's key and URL may end in.
_CONTENT_TYPE_BY_EXT = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
    "webm": "audio/webm",
    "m4a": "audio/mp4",
    "flac": "audio/flac",
    "aac": "audio/aac",
}


@dataclass(frozen=True)
class RecordingUploadResult:
    recording_url: str
    object_key: str


def store_alk_recording(
    call_execution: CallExecution,
    recording: File,
    *,
    filename: str | None = None,
    expected_sha256: str | None = None,
    kind: str = "combined",
    refuse_finished: bool = False,
    sdk_caller: bool = False,
) -> RecordingUploadResult:
    """Persist an ALK-supplied recording to the shared upload bucket.

    Uses the storage client directly (``put_object``) — bypasses
    ``tfc.utils.storage.upload_audio_to_s3`` because that helper calls
    ``ensure_bucket``/``bucket_exists``, which needs list-bucket permission
    the prod HMAC credentials do not grant. Bucket lifecycle here is owned
    by infra (Terraform / Helm); this path only writes objects into it.

    With ``refuse_finished`` (an SDK caller), a call that has finished takes
    no recording; that is checked under the row lock, before storage.

    With ``sdk_caller``, a call an SDK caller may not write (see
    ``sdk_writable_calls``) raises ``ALKSimulateCallNotFoundError``; checked
    with the row locked, before anything else.
    """
    if call_execution.simulation_call_type != CallExecution.SimulationCallType.VOICE:
        raise ALKSimulateInvalidCallTypeError(
            "Recording uploads are only valid for VOICE call executions"
        )
    size = recording.size
    if not size:
        raise ALKSimulateIngestionError("recording upload was empty")

    hasher = hashlib.sha256()
    header_prefix = bytearray()
    try:
        for chunk in recording.chunks(_RECORDING_CHUNK_BYTES):
            if len(header_prefix) < 64:
                header_prefix.extend(chunk[: 64 - len(header_prefix)])
            hasher.update(chunk)
    except OSError as exc:
        raise ALKSimulateIngestionError("failed to read uploaded recording") from exc
    digest = hasher.hexdigest()
    expected = (expected_sha256 or "").removeprefix("sha256:").lower()
    if expected and digest != expected:
        raise ALKSimulateIngestionError("recording sha256 did not match uploaded bytes")

    # Distinct tracks can arrive concurrently. Lock the row while checking and
    # extending the per-kind artifact map so one upload cannot overwrite another.
    # The object key is content addressed, which makes a retry after a database
    # failure safe even if storage already accepted the bytes.
    with transaction.atomic():
        call_execution = CallExecution.objects.select_for_update().get(
            id=call_execution.id
        )
        if sdk_caller:
            _refuse_unless_sdk_writable(call_execution)
        run_test_id = (
            TestExecution.objects.filter(id=call_execution.test_execution_id)
            .values_list("run_test_id", flat=True)
            .first()
            if call_execution.test_execution_id
            else None
        )
        if not _recordings_allowed_for_upload(run_test_id):
            raise ALKSimulateRecordingsNotKeptError(RECORDINGS_NOT_KEPT_REFUSAL)
        metadata = dict(call_execution.call_metadata or {})
        artifacts = dict(metadata.get("alk_recording_artifacts") or {})
        existing_artifact = dict(artifacts.get(kind) or {})
        existing_digest = existing_artifact.get("sha256")
        if existing_digest and existing_digest != digest:
            raise ALKSimulateIngestionError(
                "recording digest conflicts with the previously ingested artifact"
            )
        existing_key = existing_artifact.get("object_key")
        existing_url = existing_artifact.get("recording_url")
        if existing_digest == digest and existing_key and existing_url:
            # The same bytes again (an SDK reconciling a lost response): the
            # stored link, with nothing written, even once the call has finished.
            return RecordingUploadResult(
                recording_url=existing_url,
                object_key=existing_key,
            )
        if refuse_finished and is_terminal_call(call_execution):
            raise ALKSimulateFinishedCallError(FINISHED_CALL_WRITE_REFUSAL)

        ext = _extension_from_filename(filename, header=bytes(header_prefix))
        content_type = _CONTENT_TYPE_BY_EXT.get(ext, "application/octet-stream")
        org_id = getattr(
            getattr(call_execution, "run_test", None), "organization_id", None
        )
        org_segment = f"{org_id}/" if org_id else ""
        object_key = f"{_ALK_RECORDING_PREFIX}/{org_segment}{call_execution.id}/{kind}/{digest}.{ext}"
        client = get_storage_client()
        recording.seek(0)
        client.put_object(
            bucket_name=UPLOAD_BUCKET_NAME,
            object_name=object_key,
            data=cast(BinaryIO, recording),
            length=size,
            content_type=content_type,
        )
        recording_url = get_object_url(UPLOAD_BUCKET_NAME, object_key)
        update_fields = ["call_metadata"]
        if kind == "combined":
            call_execution.recording_url = recording_url
            call_execution.recording_available = True
            update_fields.extend(["recording_url", "recording_available"])
        elif kind == "stereo":
            call_execution.stereo_recording_url = recording_url
            call_execution.recording_available = True
            update_fields.extend(["stereo_recording_url", "recording_available"])
        artifacts[kind] = {
            "sha256": digest,
            "object_key": object_key,
            "recording_url": recording_url,
            "size_bytes": size,
        }
        metadata["alk_recording_artifacts"] = artifacts
        call_execution.call_metadata = metadata
        call_execution.save(update_fields=update_fields)
        _emit_sim_recording_bytes(
            call_execution=call_execution,
            size_bytes=size,
            kind=kind,
            object_key=object_key,
        )
        return RecordingUploadResult(
            recording_url=recording_url,
            object_key=object_key,
        )


def _emit_sim_recording_bytes(
    *,
    call_execution: CallExecution,
    size_bytes: int,
    kind: str,
    object_key: str,
) -> None:
    """Emit sim_recording_bytes telemetry for extended retention billing."""
    if size_bytes <= 0:
        return
    try:
        from uuid import NAMESPACE_URL, uuid5

        from ee.usage.schemas.event_types import V2BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit
    except ImportError:
        return
    org_id = getattr(
        getattr(getattr(call_execution, "test_execution", None), "run_test", None),
        "organization_id",
        None,
    )
    if not org_id:
        return
    workspace_id = getattr(
        getattr(getattr(call_execution, "test_execution", None), "run_test", None),
        "workspace_id",
        None,
    )
    try:
        emit(
            UsageEvent(
                event_id=str(
                    uuid5(
                        NAMESPACE_URL,
                        f"sim-recording-bytes:{org_id}:{call_execution.id}:{kind}:{object_key}",
                    )
                ),
                org_id=str(org_id),
                event_type=V2BillingEventType.SIM_RECORDING_BYTES.value,
                amount=int(size_bytes),
                properties={
                    "source": "simulate_recording",
                    "call_execution_id": str(call_execution.id),
                    "workspace_id": str(workspace_id or ""),
                    "kind": kind,
                    "object_key": object_key,
                    "bytes": int(size_bytes),
                },
            )
        )
    except Exception:
        logger.debug("sim_recording_bytes_emit_failed", exc_info=True)


def _extension_from_filename(filename: str | None, *, header: bytes = b"") -> str:
    """The audio extension of an uploaded recording's name when it is one of
    ``_CONTENT_TYPE_BY_EXT``, falling back to Opus header detection then ``wav``."""
    if filename:
        _, sep, tail = filename.rpartition(".")
        if sep:
            tail = tail.lower().strip()
            if tail in _CONTENT_TYPE_BY_EXT:
                return tail
    if header.startswith(b"OggS") and b"OpusHead" in header[:64]:
        return "opus"
    return "wav"


def _provision_agent_definition(
    organization,
    agent_definition_id,
    agent_name,
    description,
    modality="text",
    workspace=None,
):
    """Resolve a modality-correct agent definition for an external ALK run.

    This endpoint does not originate a platform-hosted voice call. It records a call
    already executed by an authenticated ALK runner, so the definition must preserve
    the submitted modality for the transcript, recording and analytics UI.
    """
    expected_type = (
        AgentDefinition.AgentTypeChoices.VOICE
        if modality == "voice"
        else AgentDefinition.AgentTypeChoices.TEXT
    )
    if agent_definition_id:
        from simulate.services.voice_binding import workspace_scope_q

        try:
            agent_definition = AgentDefinition.no_workspace_objects.get(
                workspace_scope_q(workspace, organization.id),
                id=agent_definition_id,
                organization=organization,
                deleted=False,
            )
        except AgentDefinition.DoesNotExist as exc:
            raise ALKSimulateIngestionError(
                f"agent definition {agent_definition_id} not found"
            ) from exc
        if agent_definition.agent_type != expected_type:
            raise ALKSimulateIngestionError(
                "agent definition modality does not match the ALK run modality"
            )
        # A run recorded against an existing agent is use of it: the Agents
        # list orders by this.
        AgentDefinition.no_workspace_objects.filter(id=agent_definition.id).update(
            updated_at=timezone.now()
        )
        return agent_definition
    return AgentDefinition.objects.create(
        agent_name=agent_name or "alk-sdk-agent",
        agent_type=expected_type,
        inbound=True,
        description=description or f"SDK-provisioned {modality} agent (ALK ingestion).",
        organization=organization,
        workspace=workspace,
    )


def provision_alk_sim_run_test(
    organization,
    *,
    workspace=None,
    name: str,
    personas: list[dict] | None = None,
    scenario_ids: list | None = None,
    agent_definition_id: str | None = None,
    agent_definition: AgentDefinition | None = None,
    agent_name: str | None = None,
    description: str = "",
    modality: str = "text",
    enable_tool_evaluation: bool = False,
    idempotency_key: str | None = None,
) -> tuple[RunTest, list[Scenarios], AgentDefinition]:
    """Stand up a modality-correct RunTest for an SDK-first run, two ways.

    * ``scenario_ids`` — attach existing (natively generated) scenarios. Nothing
      is fabricated or mutated; the scenarios keep their real datasets so they
      render in the UI. A run-test-level ``simulator_agent`` is set from the
      scenarios so the batch never writes ``simulator_agent`` back onto the
      shared scenario. Preferred.
    * ``personas`` — create one COMPLETED dataset scenario whose rows are the
      supplied personas (see ``_build_persona_scenario_dataset``). This matches
      the platform's native dataset model: a scenario suite is one dataset and
      every conversation case is one datapoint.

    ``agent_definition`` is one the caller has already authorised and checked the
    modality of; ``agent_definition_id`` is resolved in this workspace's
    ``workspace_scope_q``, so the default workspace also finds the organization's
    agents saved with no workspace.

    ``enable_tool_evaluation`` starts the run test with the tool-call judge on.
    Defaults to off, since it costs an extra judge per call. A v3 environment
    leaves it off here and turns it on later through
    ``PUT /simulate/api/harness-environments/{id}/evaluations/tool-call/``.

    One CallExecution is created per dataset row at batch time, so keep the row
    count (== persona count, or the reused scenarios' rows) equal to the
    conversations the run posts per execution; extras leave dangling PENDING rows.
    """
    from django.db import transaction

    norm_key = _normalize_idempotency_key(idempotency_key)
    fingerprint = (
        _idempotency_fingerprint(
            {
                "workspace_id": str(workspace.id) if workspace is not None else None,
                "name": name,
                "personas": personas,
                "scenario_ids": [str(sid) for sid in scenario_ids]
                if scenario_ids is not None
                else None,
                "agent_definition_id": (
                    str(agent_definition.id)
                    if agent_definition is not None
                    else (
                        str(agent_definition_id)
                        if agent_definition_id is not None
                        else None
                    )
                ),
                "agent_name": agent_name,
                "description": description,
                "modality": modality,
                "enable_tool_evaluation": bool(enable_tool_evaluation),
            }
        )
        if norm_key is not None
        else None
    )

    with transaction.atomic():
        if norm_key is not None:
            from simulate.models.alk_idempotency import ALKSimulateIdempotency
            from simulate.services.harness_agent_versions import advisory_xact_lock

            advisory_xact_lock(f"simulate.alk_provision:{organization.id}:{norm_key}")
            record = ALKSimulateIdempotency.objects.filter(
                organization=organization,
                endpoint="provision",
                idempotency_key=norm_key,
            ).first()
            if record is not None:
                if record.request_fingerprint != fingerprint:
                    raise ALKSimulateIdempotencyConflictError(
                        "Idempotency-Key was already used with a different provision payload"
                    )
                stored = record.response_payload or {}
                stored_rt_id = stored.get("run_test_id")
                existing = (
                    RunTest._base_manager.filter(
                        id=stored_rt_id, organization=organization
                    )
                    .select_related("agent_definition")
                    .first()
                    if isinstance(stored_rt_id, str) and stored_rt_id
                    else None
                )
                if existing is not None and existing.agent_definition is not None:
                    stored_ids = [
                        str(sid) for sid in (stored.get("scenario_ids") or [])
                    ]
                    by_id = {str(s.id): s for s in existing.scenarios.all()}
                    replayed_scenarios = [
                        by_id[sid] for sid in stored_ids if sid in by_id
                    ] or list(existing.scenarios.all())
                    return existing, replayed_scenarios, existing.agent_definition

        # Resolved before the agent definition so a bad scenario id is still
        # the first thing reported (everything here is inside one
        # transaction, so the ordering buys error precedence, not less
        # rollback).
        scenarios: list[Scenarios] = []
        if scenario_ids:
            scenarios = list(
                Scenarios.objects.filter(
                    id__in=scenario_ids,
                    organization=organization,
                    workspace=workspace,
                    deleted=False,
                ).select_related("agent_definition", "simulator_agent")
            )
            found = {str(s.id) for s in scenarios}
            missing = [str(sid) for sid in scenario_ids if str(sid) not in found]
            if missing:
                raise ALKSimulateIngestionError(
                    f"scenario(s) not found: {', '.join(missing)}"
                )

        supplied_agent = agent_definition is not None
        agent_definition = agent_definition or _provision_agent_definition(
            organization,
            agent_definition_id,
            agent_name,
            description,
            modality,
            workspace,
        )
        # Both provisioning shapes refuse the same thing on the same terms, so
        # the refusal is stated once, here, rather than once per shape: a voice
        # agent with no version yet exposes no credentials for the tool-call
        # judge to read, so the switch cannot be honoured for it.
        if (
            enable_tool_evaluation
            and agent_definition.agent_type == AgentDefinition.AgentTypeChoices.VOICE
            and agent_definition.latest_version is None
        ):
            raise ALKSimulateIngestionError(
                "Tool-call evaluation is not available for a voice environment yet"
            )
        if supplied_agent:
            # A run recorded against an agent the caller handed in is use of it
            # too, as when it is found by id: the Agents list orders by this.
            AgentDefinition.no_workspace_objects.filter(id=agent_definition.id).update(
                updated_at=timezone.now()
            )

        if scenario_ids:
            simulator_agent = next(
                (s.simulator_agent for s in scenarios if s.simulator_agent), None
            )
            if simulator_agent is None:
                # None of the reused scenarios carries a simulator agent — give
                # the run test its own so batch's _resolve_simulator_agent returns
                # it instead of creating one and writing it onto the shared scenario.
                simulator_agent = SimulatorAgent.objects.create(
                    name=f"{name} · simulator",
                    prompt=generate_simulator_agent_prompt(agent_version=None),
                    organization=organization,
                    workspace=workspace,
                )
            run_test = RunTest.objects.create(
                name=name,
                description=description,
                agent_definition=agent_definition,
                simulator_agent=simulator_agent,
                organization=organization,
                workspace=workspace,
                enable_tool_evaluation=enable_tool_evaluation,
            )
            run_test.scenarios.set(scenarios)
            if norm_key is not None:
                from simulate.models.alk_idempotency import ALKSimulateIdempotency

                ALKSimulateIdempotency.objects.update_or_create(
                    organization=organization,
                    endpoint="provision",
                    idempotency_key=norm_key,
                    defaults={
                        "request_fingerprint": fingerprint or "",
                        "response_payload": {
                            "run_test_id": str(run_test.id),
                            "scenario_ids": [str(s.id) for s in scenarios],
                            "agent_definition_id": str(agent_definition.id),
                        },
                    },
                )
            return run_test, scenarios, agent_definition

        scenarios = _create_persona_scenarios(
            organization,
            workspace,
            agent_definition,
            personas,
            suite_name=name,
            description=description,
        )

        run_test = RunTest.objects.create(
            name=name,
            description=description,
            agent_definition=agent_definition,
            organization=organization,
            workspace=workspace,
            enable_tool_evaluation=enable_tool_evaluation,
        )
        run_test.scenarios.set(scenarios)
        if norm_key is not None:
            from simulate.models.alk_idempotency import ALKSimulateIdempotency

            ALKSimulateIdempotency.objects.update_or_create(
                organization=organization,
                endpoint="provision",
                idempotency_key=norm_key,
                defaults={
                    "request_fingerprint": fingerprint or "",
                    "response_payload": {
                        "run_test_id": str(run_test.id),
                        "scenario_ids": [str(s.id) for s in scenarios],
                        "agent_definition_id": str(agent_definition.id),
                    },
                },
            )

    return run_test, scenarios, agent_definition


def append_alk_sim_scenarios(run_test, personas):
    """Append persona rows to an existing ALK scenario dataset.

    Returns ``(scenario, rows)`` so the hosted registration can retain the exact
    scenario-key -> dataset-row identity. Jobs provisioned before grouped
    datasets existed retain the legacy one-scenario-per-persona representation.
    """
    from django.db import transaction

    with transaction.atomic():
        existing = list(run_test.scenarios.filter(deleted=False).order_by("created_at"))
        if (
            len(existing) == 1
            and (existing[0].metadata or {}).get("origin") == GROUPED_SCENARIOS_ORIGIN
            and existing[0].dataset_id
        ):
            scenario = existing[0]
            rows = _append_persona_dataset_rows(scenario.dataset, personas)
            metadata = dict(scenario.metadata or {})
            metadata["persona_count"] = scenario.dataset.row_set.filter(
                deleted=False
            ).count()
            scenario.metadata = metadata
            scenario.save(update_fields=["metadata", "updated_at"])
            return scenario, rows

        created = _create_persona_scenarios_legacy(
            run_test.organization,
            run_test.workspace,
            run_test.agent_definition,
            personas,
            name_offset=run_test.scenarios.count(),
        )
        run_test.scenarios.add(*created)
        return None, created


def _create_persona_scenarios(
    organization,
    workspace,
    agent_definition,
    personas,
    *,
    suite_name,
    description="",
):
    """Create one DATASET scenario with one row per authored persona."""
    from model_hub.models.choices import StatusType

    personas = [dict(persona or {}) for persona in (personas or [])]
    only_persona = personas[0] if len(personas) == 1 else None
    scenario_name = str(
        (only_persona or {}).get("scenario_name")
        or (only_persona or {}).get("situation")
        or suite_name
        or "ALK scenario suite"
    ).strip()[:255]
    dataset, _rows = _build_persona_scenario_dataset(
        organization, scenario_name, personas, workspace=workspace
    )
    first_situation = str((personas[0] if personas else {}).get("situation") or "")
    scenario = Scenarios.objects.create(
        name=scenario_name,
        source=str(description or first_situation or scenario_name),
        description=description or None,
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
        metadata={
            "origin": GROUPED_SCENARIOS_ORIGIN,
            "persona_count": len(personas),
            **({"persona": only_persona} if only_persona is not None else {}),
        },
    )
    return [scenario]


def _build_persona_scenario_dataset(
    organization, scenario_name: str, personas: list[dict], *, workspace=None
):
    """Materialize an SDK scenario suite as one multi-row dataset.

    Mirrors the native dataset-scenario grid (persona / situation / outcome
    columns) minus the async LLM generation — the SDK already carries the
    persona. Gives the scenario a real row (``row_count`` > 0, so it renders in
    the scenarios tab) and lets ``_generate_dynamic_prompt`` resolve the
    ``{{persona}}`` / ``{{situation}}`` placeholders against it.
    """
    from model_hub.models.choices import (
        DatasetSourceChoices,
        DataTypeChoices,
        SourceChoices,
        StatusType,
    )
    from model_hub.models.develop_dataset import Column, Dataset

    dataset = Dataset.objects.create(
        name=f"{scenario_name} · scenarios"[:2000],
        source=DatasetSourceChoices.SCENARIO.value,
        organization=organization,
        workspace=workspace,
    )
    column_specs = (
        ("persona", DataTypeChoices.PERSONA.value),
        ("situation", DataTypeChoices.TEXT.value),
        ("outcome", DataTypeChoices.TEXT.value),
    )
    columns = {
        col_name: Column.objects.create(
            name=col_name,
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
            dataset=dataset,
            status=StatusType.COMPLETED.value,
        )
        for col_name, data_type in column_specs
    }
    # The dotted-path walker's no-context branch reads only `column_order`;
    # without it `scenario_columns.situation.value` resolves to an empty
    # string on every harness call, silently.
    dataset.column_order = [
        str(columns[col_name].id) for col_name, _type in column_specs
    ]
    # `updated_at` alongside the field that actually changed: a save that
    # omits it leaves `updated_at` silently stale on a row that did change.
    dataset.save(update_fields=["column_order", "updated_at"])
    rows = _append_persona_dataset_rows(dataset, personas, columns=columns)
    return dataset, rows


def _append_persona_dataset_rows(dataset, personas, *, columns=None):
    """Append persona datapoints, preserving stable row order."""
    from model_hub.models.develop_dataset import Cell, Column, Row

    if columns is None:
        columns = {
            column.name: column for column in Column.objects.filter(dataset=dataset)
        }
    required = {"persona", "situation", "outcome"}
    if not required.issubset(columns):
        raise ALKSimulateIngestionError(
            "ALK scenario dataset is missing persona, situation, or outcome columns"
        )
    last_order = (
        Row.objects.filter(dataset=dataset, deleted=False)
        .order_by("-order")
        .values_list("order", flat=True)
        .first()
    )
    start_order = 0 if last_order is None else last_order + 1
    rows = []
    cells = []
    for offset, raw_persona in enumerate(personas or []):
        persona = dict(raw_persona or {})
        identity = persona.get("persona")
        if not isinstance(identity, dict):
            identity = {
                key: value
                for key, value in (
                    ("name", persona.get("name")),
                    ("role", persona.get("role")),
                )
                if value
            }
        scenario_key = str(persona.get("scenario_key") or "").strip()
        row_metadata = {"scenario_name": persona.get("scenario_name") or ""}
        if scenario_key:
            row_metadata["scenario_key"] = scenario_key
        row = Row(
            dataset=dataset,
            order=start_order + offset,
            metadata=row_metadata,
        )
        rows.append(row)
    Row.objects.bulk_create(rows)
    for row, raw_persona in zip(rows, personas or [], strict=True):
        persona = dict(raw_persona or {})
        identity = persona.get("persona")
        if not isinstance(identity, dict):
            identity = {
                key: value
                for key, value in (
                    ("name", persona.get("name")),
                    ("role", persona.get("role")),
                )
                if value
            }
        values = {
            "persona": json.dumps(identity, ensure_ascii=False),
            "situation": str(persona.get("situation") or "").strip(),
            "outcome": str(persona.get("outcome") or "").strip(),
        }
        cells.extend(
            Cell(dataset=dataset, column=columns[key], row=row, value=value)
            for key, value in values.items()
        )
    Cell.objects.bulk_create(cells)
    return rows


def _create_persona_scenarios_legacy(
    organization, workspace, agent_definition, personas, *, name_offset=0
):
    """Compatibility path for extending jobs created before grouped datasets."""
    from model_hub.models.choices import StatusType

    created = []
    for idx, persona in enumerate(personas or []):
        persona = dict(persona or {})
        persona_name = str(persona.get("name") or f"persona-{name_offset + idx + 1}")
        situation = str(persona.get("situation") or "").strip()
        scenario_name = str(
            persona.get("scenario_name") or situation or persona_name
        ).strip()[:255]
        dataset, _rows = _build_persona_scenario_dataset(
            organization, scenario_name, [persona], workspace=workspace
        )
        created.append(
            Scenarios.objects.create(
                name=scenario_name,
                source=situation or persona_name,
                scenario_type=Scenarios.ScenarioTypes.DATASET,
                source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
                agent_definition=agent_definition,
                organization=organization,
                workspace=workspace,
                dataset=dataset,
                status=StatusType.COMPLETED.value,
                metadata={"origin": "alk_sdk_ingestion", "persona": persona},
            )
        )
    return created


def resolved_agent_version(run_test: RunTest) -> AgentVersion | None:
    # Same ladder the runner uses, so a run is filed under the version it ran.
    from simulate.services.hosted_runner import resolve_run_agent_version

    return resolve_run_agent_version(run_test)


def _grouped_persona_rows(scenario: Scenarios) -> dict[str, set[str]]:
    from model_hub.models.develop_dataset import Cell

    rows_by_name: dict[str, set[str]] = defaultdict(set)
    dataset_id = scenario.dataset_id
    if dataset_id is None:
        return rows_by_name
    cells = Cell.objects.filter(
        row__dataset_id=dataset_id,
        row__deleted=False,
        column__name="persona",
        column__deleted=False,
    ).values_list("row_id", "value")
    for row_id, value in cells:
        try:
            identity = json.loads(value or "{}")
        except ValueError:
            continue
        if isinstance(identity, dict) and identity.get("name"):
            rows_by_name[str(identity["name"]).strip()].add(str(row_id))
    return rows_by_name


def _selectors_fit_rows(
    rows: dict[str, Any],
    persona_rows: dict[str, set[str]],
    keys: list[str],
    selectors: list[dict[str, str]],
) -> bool:
    """Whether every selector can be the row in its position.

    Unless a key is its row's name, it must not be another row's name, and a
    selector's persona name must equal its row's persona name when both exist.
    """
    names = {name for name in rows.values() if name}
    row_personas = {row: name for name, ids in persona_rows.items() for row in ids}
    for (row_id, name), key, selector in zip(
        rows.items(), keys, selectors, strict=True
    ):
        persona = str(selector.get("persona_name") or "").strip()
        if key == name:
            continue
        if key in names or (persona and row_personas.get(row_id, persona) != persona):
            return False
    return True


def _grouped_selector_metadata(
    run_test: RunTest,
    scenario: Scenarios,
    selectors: list[dict[str, str]],
    *,
    with_ids: bool,
) -> dict[str, Any]:
    """Bind the provisioned order once; reruns may reorder or omit rows.

    Rows added after the binding was saved are matched by name or persona.
    """
    from model_hub.models.develop_dataset import Row

    scenario_id = str(scenario.id)
    dataset_id = scenario.dataset_id
    rows = (
        {
            str(row.id): (
                (row.metadata or {}).get("scenario_key")
                or (row.metadata or {}).get("scenario_name")
            )
            for row in Row.objects.filter(
                dataset_id=dataset_id, dataset__deleted=False, deleted=False
            ).order_by("order", "id")
        }
        if dataset_id is not None
        else {}
    )
    keys = [str(selector.get("scenario_key") or "").strip() for selector in selectors]
    saved = (
        TestExecution._base_manager.filter(
            run_test_id=run_test.id,
            scenario_ids=[scenario_id],
            execution_metadata__alk_grouped_binding=True,
        )
        .order_by("created_at", "id")
        .values_list("execution_metadata__harness_executions", flat=True)
        .first()
    )
    metadata: dict[str, Any] = {"alk_grouped_manifest": True}
    by_persona = _grouped_persona_rows(scenario)
    # Only the full start immediately after provision supplies a positional map,
    # and only when no selector names a different row than the one in its place.
    if (
        with_ids
        and not saved
        and len(keys) == len(rows)
        and all(keys)
        and _selectors_fit_rows(rows, by_persona, keys, selectors)
    ):
        if len(set(keys)) != len(keys):
            raise ALKSimulateIngestionError("Grouped scenario keys must be unique")
        selected = list(rows)
        metadata["alk_grouped_binding"] = True
    else:
        bound = {
            entry["scenario_key"]: entry["dataset_row_id"] for entry in saved or []
        }
        held = set(bound.values())
        by_key: dict[str, set[str]] = defaultdict(set)
        for row_id, name in rows.items():
            if name:
                by_key[str(name)].add(row_id)
        if not saved:
            # A single-case suite may have the name only on the parent persona.
            if len(rows) == 1 and scenario.metadata.get("persona_count") == 1:
                persona = scenario.metadata.get("persona") or {}
                if persona.get("scenario_key"):
                    by_key[persona["scenario_key"]].update(rows)
                if persona.get("name") and not by_persona:
                    by_persona[persona["name"]] = set(rows)
        selected = []
        for key, selector in zip(keys, selectors, strict=True):
            persona_name = str(selector.get("persona_name") or "").strip()
            # A key the binding lacks can name only a row the binding does not hold.
            taken = held if key else set()
            matches = {bound[key]} if key in bound else by_key.get(key, set()) - taken
            if persona_name and key not in bound:
                persona_matches = by_persona.get(persona_name, set()) - taken
                if matches and persona_matches and matches.isdisjoint(persona_matches):
                    raise ALKSimulateIngestionError(
                        "Scenario name and persona match different rows"
                    )
                matches = matches or persona_matches
            if len(matches) != 1:
                label = key or persona_name or "<empty>"
                raise ALKSimulateIngestionError(
                    f"Scenario selector {label!r} matched {len(matches)} saved rows"
                )
            (row_id,) = matches
            if row_id not in rows or row_id in selected:
                raise ALKSimulateIngestionError("Scenario row is missing or repeated")
            selected.append(row_id)

    metadata["harness_executions"] = [
        {
            "scenario_id": scenario_id,
            "dataset_row_id": row_id,
            "scenario_key": key,
            "execution_key": uuid.uuid4().hex,
            "trial_index": 1,
        }
        for key, row_id in zip(keys, selected, strict=True)
    ]
    return metadata


def create_alk_sim_test_execution(
    run_test: RunTest,
    *,
    scenario_ids: list[str] | None = None,
    scenario_selectors: list[dict[str, str]] | None = None,
    simulator_agent: SimulatorAgent | None = None,
    harness_job_id: str | None = None,
    agent_version: AgentVersion | None = None,
    result_sink: str | None = None,
    idempotency_key: str | None = None,
    admit: Callable[[], None] | None = None,
    notify_after_commit: bool = False,
) -> TestExecution:
    """Create a TestExecution shell for an ALK-owned run.

    Unlike ``RunTestExecutionView`` this does not dispatch Temporal or Celery
    orchestration — the SDK already ran the simulation and will PATCH results
    into the CallExecution rows created by ``create_alk_sim_call_execution_batch``.

    ``result_sink`` names who records the execution's call results (see
    ``RESULT_SINK_KEY``); none is recorded when it is not given. ``admit`` runs
    only when a new execution would be created, not on an idempotent replay, and
    refuses the start by raising.
    """
    norm_key = _normalize_idempotency_key(idempotency_key)
    fingerprint = (
        _idempotency_fingerprint(
            {
                "run_test_id": str(run_test.id),
                "scenario_ids": [str(sid) for sid in scenario_ids]
                if scenario_ids is not None
                else None,
                "scenario_selectors": scenario_selectors,
                "simulator_agent_id": (
                    str(simulator_agent.id) if simulator_agent is not None else None
                ),
                "harness_job_id": (
                    str(harness_job_id) if harness_job_id is not None else None
                ),
                "agent_version_id": (
                    str(agent_version.id) if agent_version is not None else None
                ),
                "result_sink": result_sink,
            }
        )
        if norm_key is not None
        else None
    )

    with transaction.atomic():
        if norm_key is not None:
            from simulate.models.alk_idempotency import ALKSimulateIdempotency
            from simulate.services.harness_agent_versions import advisory_xact_lock

            advisory_xact_lock(
                f"simulate.alk_start:{run_test.organization_id}:{norm_key}"
            )
            record = ALKSimulateIdempotency.objects.filter(
                organization_id=run_test.organization_id,
                endpoint="start",
                idempotency_key=norm_key,
            ).first()
            if record is not None:
                if record.request_fingerprint != fingerprint:
                    raise ALKSimulateIdempotencyConflictError(
                        "Idempotency-Key was already used with a different start payload"
                    )
                stored_te_id = (record.response_payload or {}).get("test_execution_id")
                existing = (
                    TestExecution._base_manager.filter(
                        id=stored_te_id,
                        run_test__organization_id=run_test.organization_id,
                    ).first()
                    if isinstance(stored_te_id, str) and stored_te_id
                    else None
                )
                if existing is not None:
                    return existing

        if admit is not None:
            admit()

        active = run_test.scenarios.filter(deleted=False)
        active_scenario_ids = list(active.values_list("id", flat=True))
        if scenario_ids:
            requested = {str(sid) for sid in scenario_ids}
            allowed = {str(sid) for sid in active_scenario_ids}
            chosen = [sid for sid in scenario_ids if str(sid) in allowed]
            missing = requested - allowed
            if missing:
                raise ALKSimulateIngestionError(
                    f"Scenarios not attached to this run test: {sorted(missing)}"
                )
        else:
            chosen = [str(sid) for sid in active_scenario_ids]

        selector_metadata = {}
        attached = list(active.filter(id__in=chosen)) if scenario_selectors else []
        if (
            scenario_selectors
            and len(attached) == 1
            and (attached[0].metadata or {}).get("origin") == GROUPED_SCENARIOS_ORIGIN
        ):
            chosen = [str(attached[0].id)]
            selector_metadata = _grouped_selector_metadata(
                run_test, attached[0], scenario_selectors, with_ids=bool(scenario_ids)
            )
        elif scenario_selectors and not scenario_ids:
            chosen = []
            used: set[str] = set()
            for selector in scenario_selectors:
                scenario_key = str(selector.get("scenario_key") or "").strip()
                persona_name = str(selector.get("persona_name") or "").strip()
                exact = []
                fallback = []
                for scenario in attached:
                    if str(scenario.id) in used:
                        continue
                    persona = (scenario.metadata or {}).get("persona") or {}
                    if str(persona.get("scenario_key") or "") == scenario_key:
                        exact.append(scenario)
                    identity = persona.get("persona") or {}
                    stored_name = str(identity.get("name") or persona.get("name") or "")
                    if persona_name and stored_name == persona_name:
                        fallback.append(scenario)
                matches = exact or fallback
                if len(matches) != 1:
                    label = scenario_key or persona_name or "<empty>"
                    raise ALKSimulateIngestionError(
                        f"Scenario selector {label!r} matched {len(matches)} saved scenarios"
                    )
                selected = matches[0]
                chosen.append(str(selected.id))
                used.add(str(selected.id))

        if not chosen:
            raise ALKSimulateIngestionError(
                "run_test has no scenarios; attach at least one before starting an ALK execution"
            )

        execution_metadata = {
            **selector_metadata,
            **({"harness_job_id": str(harness_job_id)} if harness_job_id else {}),
            **({RESULT_SINK_KEY: result_sink} if result_sink else {}),
            GRADING_SNAPSHOT_KEY: build_grading_snapshot(run_test),
        }

        test_execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            started_at=timezone.now(),
            total_scenarios=len(chosen),
            scenario_ids=[str(sid) for sid in chosen],
            picked_up_by_executor=True,
            simulator_agent=simulator_agent or run_test.simulator_agent,
            agent_definition=run_test.agent_definition,
            agent_version=agent_version or resolved_agent_version(run_test),
            execution_metadata=execution_metadata,
        )
        if norm_key is not None:
            from simulate.models.alk_idempotency import ALKSimulateIdempotency

            ALKSimulateIdempotency.objects.update_or_create(
                organization_id=run_test.organization_id,
                endpoint="start",
                idempotency_key=norm_key,
                defaults={
                    "request_fingerprint": fingerprint or "",
                    "response_payload": {
                        "test_execution_id": str(test_execution.id),
                        "run_test_id": str(run_test.id),
                    },
                },
            )

    # A repository rerun creates a new execution while the user may still be
    # viewing the previous one. Publish its identity immediately rather than
    # waiting for the first call result.
    def notify() -> None:
        try:
            notify_simulation_update(
                organization_id=str(run_test.organization_id),
                run_test_id=str(run_test.id),
                test_execution_id=str(test_execution.id),
                workspace_id=run_test.workspace_id,
                status=str(test_execution.status),
                publish_environment=True,
            )
        except Exception:  # noqa: BLE001 - notification is best effort
            logger.exception(
                "alk_sim_start_notify_failed", test_execution_id=str(test_execution.id)
            )

    if notify_after_commit:
        transaction.on_commit(notify)
    else:
        notify()
    return test_execution


def create_alk_sim_call_execution_batch(
    test_execution: TestExecution,
    *,
    count: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sdk_caller: bool = False,
) -> BatchCreateResult:
    """Claim rows for an ALK runner batch.

    Hosted executions pre-create unclaimed PENDING rows so the UI can render
    immediately. SDK-first executions have no rows yet. This function supports
    both: it adopts unclaimed rows and creates only missing rows, preserving the
    existing paginated ``call_execution_ids`` contract without duplicates.

    An explicit ``count`` selects at most that exact number of remaining rows.
    When omitted, the legacy ``batch_size + 1`` behavior is preserved.

    A ``count`` that covers every expected row cannot be a page: it asks for
    the whole execution again, e.g. after an earlier page's response was lost.
    Such a request also gets back rows an earlier call claimed that have not
    started yet (still PENDING), in canonical order, so a retry after a lost
    or failed page sees the same ids instead of only the unclaimed rest or a
    nothing-to-create error. Rows that started or finished are never
    re-issued.

    With ``sdk_caller``, only an execution the SDK start route marked as its
    own (``is_sdk_owned_execution``) takes a batch, and a call handed to the
    platform (``is_platform_owned_call``) is never claimed; both checked under
    the execution's row lock, which a hosted rerun's hand-over also takes.

    Without ``sdk_caller`` (internal runner): on an SDK-started execution
    (``result_sink == "sdk"``), only rows already handed over to the platform
    are adopted and no new rows are created; on any other execution without a
    platform sink, rows created or adopted are stamped with
    ``HOSTED_RUNNER_RESULT_SINK`` so an SDK caller cannot write them.
    """
    if count is not None and count < 1:
        raise ALKSimulateIngestionError("count must be at least 1")

    with transaction.atomic():
        locked_execution = TestExecution.objects.select_for_update().get(
            id=test_execution.id
        )
        if sdk_caller and not is_sdk_owned_execution(locked_execution):
            raise ALKSimulateExecutionNotFoundError("Test execution not found")
        execution_metadata = locked_execution.execution_metadata or {}
        execution_sink = execution_metadata.get(RESULT_SINK_KEY)
        # On an SDK-started execution, the internal runner claims only rows
        # explicitly handed over for a hosted rerun and never creates new rows.
        handed_over_only = not sdk_caller and execution_sink == SDK_RESULT_SINK
        # On any other execution without a platform sink (native or pre-deploy),
        # stamp rows created or adopted by an internal batch for the hosted runner.
        stamp_hosted_runner = (
            not sdk_caller and execution_sink not in PLATFORM_RESULT_SINKS
        )
        expected_calls = _build_expected_call_executions(locked_execution)
        existing_calls = list(
            locked_execution.calls.select_for_update()
            .filter(deleted=False)
            .order_by("created_at", "id")
        )
        existing_by_key = {_call_execution_key(call): call for call in existing_calls}
        # A whole-execution request re-issues claimed rows that have not started.
        reclaim_pending = (
            count is not None
            and len(expected_calls) > 0
            and count >= len(expected_calls)
        )

        available: list[tuple[CallExecution, bool]] = []
        for expected_call in expected_calls:
            existing_call = existing_by_key.get(_call_execution_key(expected_call))
            if existing_call is None:
                if not handed_over_only:
                    available.append((expected_call, False))
                continue

            is_claimable = (
                existing_call.status == CallExecution.CallStatus.PENDING
                and (
                    reclaim_pending
                    or not (existing_call.call_metadata or {}).get(
                        _ALK_BATCH_CLAIMED_KEY
                    )
                )
            )
            # A call handed to the platform is the platform's runner's to claim;
            # on an SDK-started execution, the runner claims only handed-over calls.
            if sdk_caller and is_platform_owned_call(existing_call):
                is_claimable = False
            elif handed_over_only and not is_platform_owned_call(existing_call):
                is_claimable = False
            if is_claimable:
                available.append((existing_call, True))

        if not available:
            raise ALKSimulateNothingToCreateError(
                "No remaining call executions to create. All scenarios and rows "
                "have been processed."
            )

        batch_limit = count if count is not None else batch_size + 1
        selected = available[:batch_limit]
        adopted: list[CallExecution] = []
        new_calls: list[CallExecution] = []
        for call, already_exists in selected:
            metadata = dict(call.call_metadata or {})
            metadata[_ALK_BATCH_CLAIMED_KEY] = True
            if stamp_hosted_runner and not is_platform_owned_call(call):
                metadata[RESULT_SINK_KEY] = HOSTED_RUNNER_RESULT_SINK
            call.call_metadata = metadata
            if already_exists:
                adopted.append(call)
            else:
                new_calls.append(call)

        if adopted:
            CallExecution.objects.bulk_update(adopted, ["call_metadata"])
        update_fields = []
        if new_calls:
            if deduplicate_call_metadata_prompts(
                locked_execution,
                new_calls,
                total_expected_calls=len(expected_calls),
            ):
                update_fields.append("execution_metadata")
            CallExecution.objects.bulk_create(new_calls)
            locked_execution.total_calls = len(existing_calls) + len(new_calls)
            update_fields.append("total_calls")
        # An SDK pages its calls, so an earlier page may already have settled
        # the run, or failed it because every call on that page failed. That
        # verdict did not see this page: back in transport, the roll-up and
        # the settle count it too, and completed_at is stamped again once
        # these calls finish scoring. A stopped run stays stopped.
        if locked_execution.status in (
            TestExecution.ExecutionStatus.EVALUATING,
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.FAILED,
        ):
            locked_execution.status = TestExecution.ExecutionStatus.RUNNING
            update_fields.append("status")
        if update_fields:
            locked_execution.save(update_fields=update_fields)

        return BatchCreateResult(
            call_execution_ids=[str(call.id) for call, _ in selected],
            has_more=len(available) > batch_limit,
            batched_scenarios=sorted({str(call.scenario_id) for call, _ in selected}),
        )


def precreate_alk_sim_call_executions(
    test_execution: TestExecution,
    *,
    execution_manifest: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Create the hosted execution's visible PENDING rows before dispatch."""
    with transaction.atomic():
        locked_execution = TestExecution.objects.select_for_update().get(
            id=test_execution.id
        )
        expected_calls = _build_expected_call_executions(
            locked_execution, execution_manifest=execution_manifest
        )
        existing_calls = list(
            locked_execution.calls.filter(deleted=False).order_by("created_at", "id")
        )
        existing_by_key = {_call_execution_key(call): call for call in existing_calls}

        ordered_calls: list[CallExecution] = []
        missing_calls: list[CallExecution] = []
        for expected_call in expected_calls:
            existing_call = existing_by_key.get(_call_execution_key(expected_call))
            if existing_call is not None:
                ordered_calls.append(existing_call)
                continue
            metadata = dict(expected_call.call_metadata or {})
            metadata[_ALK_BATCH_CLAIMED_KEY] = False
            expected_call.call_metadata = metadata
            missing_calls.append(expected_call)
            ordered_calls.append(expected_call)

        prompt_store_changed = False
        if missing_calls:
            prompt_store_changed = deduplicate_call_metadata_prompts(
                locked_execution,
                missing_calls,
                total_expected_calls=len(expected_calls),
            )
            CallExecution.objects.bulk_create(missing_calls)

        locked_execution.total_calls = len(ordered_calls)
        update_fields = ["total_calls"]
        if prompt_store_changed:
            update_fields.append("execution_metadata")
        locked_execution.save(update_fields=update_fields)
        return [str(call.id) for call in ordered_calls]


def mark_alk_sim_call_ongoing(
    call_execution: CallExecution, *, sdk_caller: bool = False
) -> bool:
    """Flip a pre-created PENDING call row to ONGOING when its case starts.

    PENDING-gated under the row lock, so it is idempotent and a late/duplicate
    ping can never clobber a terminal result — a row already COMPLETED/FAILED/
    CANCELLED (or already ONGOING) is left untouched. A voice call keeps when it
    first went ONGOING. Returns whether a row transitioned.

    With ``sdk_caller``, a call an SDK caller may not write (see
    ``sdk_writable_calls``) is left untouched; checked with the row locked.
    """
    if not sdk_caller:
        return _flip_pending_to_ongoing(call_execution.id)
    with transaction.atomic():
        try:
            locked = CallExecution.objects.select_for_update().get(id=call_execution.id)
        except CallExecution.DoesNotExist:
            return False
        try:
            _refuse_unless_sdk_writable(locked)
        except ALKSimulateCallNotFoundError:
            return False
        return _flip_pending_to_ongoing(locked.id)


def _flip_pending_to_ongoing(call_execution_id) -> bool:
    with transaction.atomic():
        call = (
            CallExecution.objects.select_for_update()
            .filter(id=call_execution_id, status=CallExecution.CallStatus.PENDING)
            .first()
        )
        if call is None:
            return False
        call.status = CallExecution.CallStatus.ONGOING
        if call.simulation_call_type == CallExecution.SimulationCallType.VOICE:
            metadata = call.call_metadata or {}
            metadata.setdefault(ALK_ONGOING_AT_KEY, timezone.now().isoformat())
            call.call_metadata = metadata
        call.save(update_fields=["status", "call_metadata", "updated_at"])
        return True


def ingest_alk_sim_result(
    call_execution: CallExecution,
    organization,
    payload: dict[str, Any],
    *,
    refuse_finished: bool = False,
    sdk_caller: bool = False,
) -> IngestionResult:
    """Apply a finished LiveKit result to a CallExecution.

    Idempotent for evaluation dispatch: a second call updates fields but does
    not dispatch a second evaluation (guarded by `call_metadata['eval_started']`).

    With ``refuse_finished`` (an SDK caller), a call that has finished takes
    only a retry of the result it holds (see ``is_sealed_result_retry``), and
    that retry writes, charges and dispatches nothing; any other result is
    refused. Checked under the row lock, before the digest claim.

    With ``sdk_caller``, a call an SDK caller may not write (see
    ``sdk_writable_calls``) raises ``ALKSimulateCallNotFoundError``; checked
    with the row locked, before anything else. The call's final duration is
    then also held to ``_refuse_unbillable_duration``.
    """
    from simulate.services.harness_evals import _tool_evaluation_on

    if call_execution.simulation_call_type not in (
        CallExecution.SimulationCallType.VOICE,
        CallExecution.SimulationCallType.TEXT,
    ):
        raise ALKSimulateInvalidCallTypeError(
            "ALK result can only be submitted to VOICE or TEXT call executions"
        )
    # Before anything is locked, stored or dispatched, so a refused row id
    # leaves the call exactly as it was.
    _validate_call_metadata_row_id(call_execution, payload)

    sealed_retry = False
    with transaction.atomic():
        call_execution = CallExecution.objects.select_for_update().get(
            id=call_execution.id
        )
        if sdk_caller:
            _refuse_unless_sdk_writable(call_execution)
        # The caller's own check read an unlocked row; a concurrent first
        # result may have finished the call since, so decide again here.
        if refuse_finished and is_terminal_call(call_execution):
            if not is_sealed_result_retry(call_execution, payload):
                raise ALKSimulateFinishedCallError(FINISHED_CALL_WRITE_REFUSAL)
            sealed_retry = True
        else:
            _claim_result_digest(call_execution, payload)
            _apply_payload(call_execution, payload, sdk_caller=sdk_caller)

    if sealed_retry:
        # Run the parent roll-up after releasing the call row lock so this path
        # never locks CallExecution -> TestExecution opposite to /batch and reruns.
        return sealed_retry_outcome(call_execution)

    from simulate.models import HostedHarnessJob
    from simulate.services.public_benchmarks import (
        grade_benchmark_trial,
        is_public_benchmark_environment,
    )

    harness_run = (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=call_execution.test_execution_id,
            deleted=False,
        )
        .select_related("environment")
        .first()
    )
    if harness_run is not None:
        benchmark_env = harness_run.environment or harness_run
        if is_public_benchmark_environment(benchmark_env):
            benchmark_artifacts = (
                payload.get("benchmark_artifacts")
                if isinstance(payload.get("benchmark_artifacts"), dict)
                else (
                    payload.get("benchmark_trial_artifacts")
                    if isinstance(payload.get("benchmark_trial_artifacts"), dict)
                    else None
                )
            )
            grade_benchmark_trial(
                benchmark_env,
                call_execution,
                artifacts=benchmark_artifacts,
                trusted_runner_receipt=False,
            )

    eval_dispatched = False
    if call_execution.status == CallExecution.CallStatus.COMPLETED:
        # Chat attempts CSAT synchronously with its native metric aggregation.
        # If that scorer is unavailable, the same durable async path used by
        # voice retries it instead of silently leaving a completed call with a
        # null score.
        _dispatch_csat_once(call_execution)
        call_metadata = call_execution.call_metadata or {}
        # Dispatched only once the row is COMPLETED, with the config ids chosen at provision.
        selected_eval_config_ids = _selected_eval_config_ids(call_execution)
        # The tool-call judge switch is independent of the eval catalogue, so
        # a switched-on run test must still take the dispatch arm below even
        # with no catalogue eval selected.
        run_test_id = getattr(call_execution.test_execution, "run_test_id", None)
        # A fix's check run starts no grading here: its fix grades the base version's and
        # the winner's runs once it has a winner, and a fix with none pays for no evals.
        if is_fix_check_run(call_execution.test_execution_id) or (
            "harness_evaluations" in call_metadata
            and not selected_eval_config_ids
            and not _tool_evaluation_on(run_test_id)
        ):
            # An ALK harness result already contains the execution-backed
            # checks. Starting the platform evaluator as well leaves the call
            # permanently `eval_started` when no platform eval templates are
            # configured, and therefore leaves the parent run pending. Mark
            # this evaluation source complete instead of double-evaluating it.
            call_metadata["eval_started"] = True
            call_metadata["eval_completed"] = True
            call_execution.call_metadata = call_metadata
            call_execution.save(update_fields=["call_metadata"])
        else:
            # A harness receipt's selection must reach the dispatcher
            # unchanged -- `[]` stays `[]`, never widened to `None` ("every
            # config on the run test") -- so a switch-driven dispatch cannot
            # re-grade a harness result column. A non-harness ALK run keeps
            # its pre-existing `or None` fallback.
            eval_dispatched = _dispatch_evaluations_once(
                call_execution,
                eval_config_ids=(
                    selected_eval_config_ids
                    if "harness_evaluations" in call_metadata
                    else (selected_eval_config_ids or None)
                ),
            )

    all_terminal = _roll_up_external_execution(call_execution.test_execution_id)

    try:
        notify_simulation_update(
            organization_id=str(organization.id),
            run_test_id=str(call_execution.test_execution.run_test_id),
            test_execution_id=str(call_execution.test_execution_id),
            workspace_id=call_execution.test_execution.run_test.workspace_id,
            call_execution_id=str(call_execution.id),
            status=str(call_execution.status),
            publish_environment=True,
        )
    except Exception:
        logger.exception(
            "alk_sim_notify_failed", call_execution_id=str(call_execution.id)
        )

    # Roll up parent TestExecution when children reach terminal states — mirrors
    # store_chat_messages so the frontend's simulation-runs grid actually moves
    # off "pending" once a call lands. Debounce non-terminal bursts to at most
    # one pending monitor per execution while always dispatching once all calls
    # have reached a terminal state.
    try:
        from simulate.tasks.chat_sim import enqueue_monitor_test_execution_for_chat

        enqueue_monitor_test_execution_for_chat(
            str(call_execution.test_execution_id),
            force=all_terminal,
        )
    except Exception:
        logger.exception(
            "alk_sim_monitor_dispatch_failed",
            call_execution_id=str(call_execution.id),
        )

    return IngestionResult(
        call_execution_id=str(call_execution.id),
        status="ingested",
        eval_dispatched=eval_dispatched,
    )


_ROW_ID_NOT_IN_SCENARIO_DATASET = (
    "call_metadata.row_id must name a row of this call's scenario dataset"
)


def _validate_call_metadata_row_id(
    call_execution: CallExecution, payload: dict[str, Any]
) -> None:
    """Refuse a ``call_metadata.row_id`` that is not this call's own dataset row.

    ``call_metadata`` is merged caller-wins, and every read of a call's dataset
    row falls back to ``call_metadata["row_id"]`` when the ``row_id`` column is
    null (a scenario without a dataset). Row has no workspace field, so the
    model managers do not tenant-filter it: a stored row id is read as given.
    Accepted: no row id (``None`` or ``""``, which batch creation itself writes
    for a dataset-less scenario), the row id the call already carries, or a
    live row of the call's scenario dataset in the execution's organization.
    Another organization's row, a soft-deleted or made-up row and a malformed
    id all get the same error, so the answer says nothing about which rows
    exist.
    """
    metadata = payload.get("call_metadata")
    if not isinstance(metadata, dict) or metadata.get("row_id") in (None, ""):
        return
    try:
        row_id = uuid.UUID(str(metadata["row_id"]))
    except ValueError as exc:
        raise ALKSimulateIngestionError(_ROW_ID_NOT_IN_SCENARIO_DATASET) from exc
    if row_id == call_execution.row_id:
        return
    from model_hub.models.develop_dataset import Row

    dataset_id = call_execution.scenario.dataset_id
    organization_id = call_execution.test_execution.run_test.organization_id
    if (
        dataset_id
        and Row.objects.filter(
            id=row_id,
            dataset_id=dataset_id,
            dataset__organization_id=organization_id,
        ).exists()
    ):
        return
    raise ALKSimulateIngestionError(_ROW_ID_NOT_IN_SCENARIO_DATASET)


def _claim_result_digest(
    call_execution: CallExecution, payload: dict[str, Any]
) -> None:
    """Atomically make retries idempotent and reject conflicting evidence."""
    incoming = payload.get("result_digest")
    manifest = payload.get("artifact_manifest_digest")
    metadata = dict(call_execution.call_metadata or {})
    existing = metadata.get("alk_result_digest")
    if existing and not incoming:
        raise ALKSimulateIngestionError(
            "result_digest is required when retrying a sealed result"
        )
    if existing and existing != incoming:
        raise ALKSimulateIngestionError(
            "result digest conflicts with the previously ingested result"
        )
    existing_manifest = metadata.get("alk_artifact_manifest_digest")
    if existing_manifest and manifest and existing_manifest != manifest:
        raise ALKSimulateIngestionError(
            "artifact manifest digest conflicts with this execution"
        )
    if incoming:
        metadata["alk_result_digest"] = incoming
    if manifest:
        metadata["alk_artifact_manifest_digest"] = manifest
    call_execution.call_metadata = metadata


def _roll_up_external_execution(test_execution_id) -> bool:
    """Synchronously close an SDK-owned parent once all child calls finish.

    The regular platform executor has Temporal/Celery monitoring its lifecycle.
    An external SDK runner does not, so ingestion itself must make the terminal
    transition deterministic. Async monitoring still runs for summaries and
    notifications, but the list view no longer depends on a worker race.

    Returns ``True`` when every non-deleted call on the execution is in a
    terminal state, ``False`` otherwise.
    """
    calls = CallExecution.objects.filter(
        test_execution_id=test_execution_id, deleted=False
    )
    if not calls.exists():
        return False
    terminal = (
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
    )
    if calls.exclude(status__in=terminal).exists():
        return False

    # Transport, not verdicts; scenario outcomes are counted on the job.
    completed_calls = calls.filter(status=CallExecution.CallStatus.COMPLETED).count()
    failed_calls = calls.filter(
        status__in=(
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.CANCELLED,
        )
    ).count()
    counts = {
        "total_calls": calls.count(),
        "completed_calls": completed_calls,
        "failed_calls": failed_calls,
    }
    # Only a run still in transport is moved, so a replayed ingest neither
    # re-stamps nor bounces a finished run, nor overrides a cancel.
    in_transport = TestExecution.objects.filter(
        id=test_execution_id, status__in=TRANSPORT_RUN_STATUSES
    )
    if completed_calls:
        # Its calls may still be scoring: the settle decides when it is done.
        in_transport.update(status=TestExecution.ExecutionStatus.EVALUATING, **counts)
        settle_run_after_commit(test_execution_id)
    else:
        in_transport.update(
            status=TestExecution.ExecutionStatus.FAILED,
            completed_at=timezone.now(),
            **counts,
        )
    return True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_expected_call_executions(
    test_execution: TestExecution,
    *,
    execution_manifest: list[dict[str, Any]] | None = None,
) -> list[CallExecution]:
    manifest = (
        list(execution_manifest)
        if execution_manifest is not None
        else list(
            (test_execution.execution_metadata or {}).get("harness_executions") or []
        )
    )
    if manifest:
        return _build_manifest_call_executions(test_execution, manifest)
    run_test = test_execution.run_test
    agent_definition = run_test.agent_definition
    selected_version = test_execution.agent_version or agent_definition.latest_version
    call_type = _call_type_for_execution(test_execution, agent_definition)
    test_executor = TestExecutor(initialize_voice_service=False)
    expected_calls: list[CallExecution] = []

    for scenario_id in test_execution.scenario_ids:
        try:
            scenario = Scenarios.objects.select_related(
                "simulator_agent", "dataset", "agent_definition"
            ).get(run_test_scenario_scope(run_test), id=scenario_id, deleted=False)
        except Scenarios.DoesNotExist:
            logger.warning(
                "livekit_batch_scenario_missing", scenario_id=str(scenario_id)
            )
            continue

        simulator_agent = _resolve_simulator_agent(scenario, run_test, selected_version)
        base_prompt = simulator_agent.prompt
        if scenario.dataset:
            scenario_row_ids = list(test_executor._parse_dataset_scenario(scenario))
            prefetched_rows = test_executor.prefetch_row_data(scenario_row_ids)
            for row_id in scenario_row_ids:
                row_data_info = test_executor._get_row_data_and_generate_prompt(
                    row_id=row_id,
                    base_prompt=base_prompt,
                    agent_version=selected_version,
                    prefetched_rows=prefetched_rows,
                )
                expected_calls.append(
                    _build_call_execution(
                        test_execution=test_execution,
                        scenario=scenario,
                        agent_definition=agent_definition,
                        selected_version=selected_version,
                        simulator_agent=simulator_agent,
                        base_prompt=base_prompt,
                        row_id=row_id,
                        row_data_info=row_data_info,
                        call_type=call_type,
                    )
                )
        else:
            expected_calls.append(
                _build_call_execution(
                    test_execution=test_execution,
                    scenario=scenario,
                    agent_definition=agent_definition,
                    selected_version=selected_version,
                    simulator_agent=simulator_agent,
                    base_prompt=base_prompt,
                    row_id=None,
                    row_data_info=None,
                    call_type=call_type,
                )
            )

    return expected_calls


_CONNECTOR_CALL_TYPES = {
    "vapi": CallExecution.SimulationCallType.VOICE,
    "retell": CallExecution.SimulationCallType.VOICE,
    "phone": CallExecution.SimulationCallType.VOICE,
    "livekit": CallExecution.SimulationCallType.VOICE,
    "retell_chat": CallExecution.SimulationCallType.TEXT,
    "http": CallExecution.SimulationCallType.TEXT,
    "chat_endpoint": CallExecution.SimulationCallType.TEXT,
    "cua_endpoint": CallExecution.SimulationCallType.TEXT,
    "hosted_agent": CallExecution.SimulationCallType.TEXT,
    "mcp_client": CallExecution.SimulationCallType.TEXT,
}


def _call_type_for_execution(
    test_execution: TestExecution, agent_definition: Any
) -> str:
    """Derive a call's modality from the run's stored connector when available."""
    job_id = (test_execution.execution_metadata or {}).get("harness_job_id")
    if job_id:
        from simulate.models import HostedHarnessJob

        payload = (
            HostedHarnessJob._base_manager.filter(
                id=job_id, organization_id=test_execution.run_test.organization_id
            )
            .values_list("payload", flat=True)
            .first()
        )
        connector = (
            str(((payload or {}).get("agent") or {}).get("connector") or "")
            .strip()
            .lower()
        )
        if connector in _CONNECTOR_CALL_TYPES:
            return _CONNECTOR_CALL_TYPES[connector]
    return (
        getattr(agent_definition, "agent_type", None)
        or CallExecution.SimulationCallType.VOICE
    )


def _pinned_agent_prompt(test_execution: TestExecution) -> str:
    """The prompt the agent version a run is pinned to stands for.

    A version with a credential set of its own records its prompt. A legacy one is
    shared by every environment on its definition and runs the run's own payload, as
    its other facts do, so the prompt that payload configures is its prompt. Without
    one, as for an unpinned run, the definition's is read.
    """
    from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
    from simulate.services.harness_agent_versions import (
        configured_prompt,
        own_credential_set,
    )

    version = test_execution.agent_version
    job_id = (test_execution.execution_metadata or {}).get("harness_job_id")
    # Only a job of the run's organization is read; any other is no job.
    payload = (
        HostedHarnessJob._base_manager.filter(
            id=job_id, organization_id=test_execution.run_test.organization_id
        )
        .values_list("payload", flat=True)
        .first()
        if job_id
        else None
    ) or {}
    pins = (payload.get("metadata") or {}).get("version_pins") or {}
    if version is None or not pins.get("agent_version_id"):
        # Not pinned by its run, as with versioning off: the definition's, as before.
        return ""
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version.id
        )
        .only("id", "preflight_status", "credential_blob")
        .first()
    )
    if runtime is not None and own_credential_set(runtime):
        return version.description or ""
    # TODO: a legacy version's own recorded prompt, once legacy versions record
    # their payload.
    return configured_prompt(payload)


def _build_manifest_call_executions(
    test_execution: TestExecution,
    execution_manifest: list[dict[str, Any]],
) -> list[CallExecution]:
    """Build exactly the immutable scenario/trial rows frozen by the environment Run."""

    run_test = test_execution.run_test
    agent_definition = run_test.agent_definition
    selected_version = test_execution.agent_version or agent_definition.latest_version
    agent_description = (
        _pinned_agent_prompt(test_execution) or agent_definition.description
    )
    call_type = _call_type_for_execution(test_execution, agent_definition)
    scenario_ids = {
        str(entry["scenario_id"])
        for entry in execution_manifest
        if entry.get("scenario_id")
    }
    scenarios = {
        str(scenario.id): scenario
        for scenario in Scenarios.objects.select_related(
            "simulator_agent", "dataset", "agent_definition"
        ).filter(id__in=scenario_ids, deleted=False)
    }
    if len(scenarios) != len(scenario_ids):
        raise ALKSimulateIngestionError(
            "a selected harness scenario is no longer available"
        )

    if (test_execution.execution_metadata or {}).get("alk_grouped_manifest"):
        from model_hub.models.develop_dataset import Row

        (parent,) = scenarios.values()
        row_ids = [entry["dataset_row_id"] for entry in execution_manifest]
        # Lock the rows and their current dataset link until the batch is written.
        active_rows = (
            Row.objects.select_for_update()
            .filter(
                id__in=row_ids,
                deleted=False,
                dataset__deleted=False,
                dataset__scenarios=parent,
                dataset__scenarios__deleted=False,
            )
            .values_list("id", flat=True)
        )
        if len(active_rows) != len(row_ids):
            raise ALKSimulateIngestionError(
                "A selected scenario row is no longer available"
            )

    run_persona = (test_execution.execution_metadata or {}).get("persona")
    if not isinstance(run_persona, dict):
        run_persona = None
    test_executor = TestExecutor(initialize_voice_service=False)
    manifest_row_ids = [
        entry["dataset_row_id"]
        for entry in execution_manifest
        if entry.get("dataset_row_id")
    ]
    prefetched_rows = test_executor.prefetch_row_data(manifest_row_ids)
    expected: list[CallExecution] = []
    for entry in execution_manifest:
        scenario = scenarios[str(entry["scenario_id"])]
        simulator_agent = _resolve_simulator_agent(scenario, run_test, selected_version)
        base_prompt = simulator_agent.prompt
        row_id = entry.get("dataset_row_id")
        row_data_info = (
            test_executor._get_row_data_and_generate_prompt(
                row_id=row_id,
                base_prompt=base_prompt,
                agent_version=selected_version,
                prefetched_rows=prefetched_rows,
            )
            if row_id
            else None
        )
        call = _build_call_execution(
            test_execution=test_execution,
            scenario=scenario,
            agent_definition=agent_definition,
            selected_version=selected_version,
            simulator_agent=simulator_agent,
            base_prompt=base_prompt,
            row_id=row_id,
            row_data_info=row_data_info,
            call_type=call_type,
            agent_description=agent_description,
        )
        extra_call_meta: dict[str, Any] = {
            "harness_execution_key": entry["execution_key"],
            SCENARIO_KEY: entry["scenario_key"],
            "harness_trial_index": entry["trial_index"],
        }
        if run_persona is not None:
            extra_call_meta["persona"] = dict(run_persona)
            if run_persona.get("id"):
                extra_call_meta["persona_id"] = run_persona["id"]
            if run_persona.get("name"):
                extra_call_meta["persona_name"] = run_persona["name"]
            languages = run_persona.get("languages")
            if isinstance(languages, list) and languages:
                extra_call_meta["language"] = str(languages[0])
        call.call_metadata.update(extra_call_meta)
        expected.append(call)
    return expected


def _call_execution_key(call_execution: CallExecution) -> tuple[str, ...]:
    call_metadata = (
        call_execution.call_metadata
        if isinstance(call_execution.call_metadata, dict)
        else {}
    )
    execution_key = call_metadata.get("harness_execution_key")
    if execution_key:
        return ("harness", str(execution_key))
    row_key = str(call_execution.row_id) if call_execution.row_id else ""
    if not row_key:
        replaced_row_id = call_metadata.get("template_row_id_replaced")
        if replaced_row_id is not None and not isinstance(
            replaced_row_id, (bool, dict, list, tuple, set)
        ):
            row_key = str(replaced_row_id).strip()
    return (
        str(call_execution.scenario_id),
        row_key,
    )


# The manifest identity `_call_execution_key` matches a call by. A call reset for a
# rerun keeps it, so /batch adopts that call again instead of allocating another.
MANIFEST_CALL_METADATA_KEYS = (
    "harness_execution_key",
    SCENARIO_KEY,
    "harness_trial_index",
)


def _simulator_llm_model() -> str:
    """The model the simulated caller runs on, so the stored value matches the one that spoke."""
    import os

    return str(os.environ.get("SIMULATOR_LLM_MODEL") or "gpt-4.1").strip()


def _resolve_simulator_agent(scenario, run_test, selected_version) -> SimulatorAgent:
    simulator_agent = scenario.simulator_agent or run_test.simulator_agent
    if simulator_agent is not None:
        return simulator_agent
    fallback_prompt = generate_simulator_agent_prompt(agent_version=selected_version)
    simulator_agent = SimulatorAgent.objects.create(
        name=scenario.name,
        prompt=fallback_prompt,
        voice_provider="livekit",
        voice_name="alk-simulator",
        model=_simulator_llm_model(),
        llm_temperature=0.7,
        initial_message="Hi!",
        max_call_duration_in_minutes=30,
        interrupt_sensitivity=0.5,
        conversation_speed=1.0,
        finished_speaking_sensitivity=0.5,
        initial_message_delay=0,
        organization=scenario.organization,
        workspace=scenario.workspace,
    )
    scenario.simulator_agent = simulator_agent
    scenario.save(update_fields=["simulator_agent"])
    return simulator_agent


# What a harness call carries from preallocation (`_build_call_execution` plus the
# manifest identity added in `_build_manifest_call_executions`). Grading and the results
# grid read these, so a call re-run in place keeps them while its result is cleared.
PREALLOCATED_CALL_METADATA_KEYS = (
    "call_channel",
    "external_runner",
    "row_data",
    "dataset_id",
    "base_prompt",
    "agent_description",
    "agent_prompt",
    "dynamic_prompt",
    "language",
    "initial_message",
    "voice_name",
    "conversation_speed",
    "interrupt_sensitivity",
    "finished_speaking_sensitivity",
    "max_call_duration_in_minutes",
    "initial_message_delay",
    "system_prompt",
    CALL_PROMPT_REFS_KEY,
    "harness_execution_key",
    "harness_scenario_key",
    "harness_trial_index",
)


def _build_call_execution(
    *,
    test_execution: TestExecution,
    scenario: Scenarios,
    agent_definition,
    selected_version,
    simulator_agent: SimulatorAgent,
    base_prompt: str,
    row_id: str | None,
    row_data_info: dict | None,
    call_type: str = CallExecution.SimulationCallType.VOICE,
    agent_description: str | None = None,
) -> CallExecution:
    row_data_info = row_data_info or {}
    if agent_description is None:
        agent_description = agent_definition.description
    system_prompt = row_data_info.get("dynamic_prompt", base_prompt)
    is_text = call_type == CallExecution.SimulationCallType.TEXT
    return CallExecution(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="",
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=call_type,
        agent_version=selected_version,
        row_id=row_id,
        call_metadata={
            "call_channel": "chat" if is_text else "livekit",
            "external_runner": "alk",
            "row_id": row_id,
            "row_data": row_data_info.get("row_data", {}),
            "dataset_id": row_data_info.get("dataset_id"),
            "base_prompt": base_prompt,
            "agent_description": agent_description,
            "agent_prompt": agent_description,
            "dynamic_prompt": row_data_info.get("dynamic_prompt"),
            "language": "en",
            "initial_message": simulator_agent.initial_message,
            "voice_name": simulator_agent.voice_name,
            "conversation_speed": simulator_agent.conversation_speed,
            "interrupt_sensitivity": simulator_agent.interrupt_sensitivity,
            "finished_speaking_sensitivity": simulator_agent.finished_speaking_sensitivity,
            "max_call_duration_in_minutes": simulator_agent.max_call_duration_in_minutes,
            "initial_message_delay": simulator_agent.initial_message_delay,
            "system_prompt": system_prompt,
        },
    )


_BOUND_LIVEKIT_KEYS = ("workflow_id", "bridge_room_sid")
# Result verification trusts outbound_sip as written by the platform's own phone
# dispatch, so a result payload may not carry it.
_REFUSED_LIVEKIT_KEYS = (*_BOUND_LIVEKIT_KEYS, "outbound_sip")


def _apply_payload(
    call_execution: CallExecution, payload: dict[str, Any], *, sdk_caller: bool = False
) -> None:
    is_voice = (
        call_execution.simulation_call_type == CallExecution.SimulationCallType.VOICE
    )
    # A charged voice call keeps the duration it was billed for.
    duration_frozen = (
        is_voice
        and bool((call_execution.call_metadata or {}).get("cost_deducted"))
        and call_execution.duration_seconds is not None
    )
    call_execution.status = _STATUS_MAP[payload["status"]]

    started_at = payload.get("started_at")
    ended_at = payload.get("ended_at")
    if started_at and not call_execution.started_at:
        call_execution.started_at = started_at
    if ended_at:
        call_execution.ended_at = ended_at
        call_execution.completed_at = ended_at
    # Checked before any duration is worked out: an SDK caller's call may not
    # end before it started, however small the gap and whatever duration the
    # result also gives.
    if (
        sdk_caller
        and call_execution.started_at
        and call_execution.ended_at
        and call_execution.ended_at < call_execution.started_at
    ):
        raise ALKSimulateIngestionError("the call cannot end before it started")

    duration = payload.get("duration_seconds")
    stored_duration = call_execution.duration_seconds
    span = (
        int((call_execution.ended_at - call_execution.started_at).total_seconds())
        if call_execution.started_at and call_execution.ended_at
        else None
    )
    if (
        sdk_caller
        and is_voice
        and duration is not None
        and started_at
        and ended_at
        and abs(duration - (ended_at - started_at).total_seconds())
        > _DURATION_TIMES_TOLERANCE_SECONDS
    ):
        raise ALKSimulateIngestionError(
            "the call's duration does not match its start and end times"
        )
    if not duration_frozen:
        if duration is not None:
            call_execution.duration_seconds = duration
        elif span is not None:
            call_execution.duration_seconds = span
    if sdk_caller:
        _refuse_unbillable_duration(call_execution)

    for field in ("ended_reason", "error_message", "call_summary"):
        value = payload.get(field)
        if value:
            if field == "ended_reason":
                value = to_canonical_ended_reason(value)
            setattr(call_execution, field, value)

    recording_url = payload.get("recording_url")
    stereo = payload.get("stereo_recording_url")
    if recording_url or stereo:
        run_test_id = (
            call_execution.test_execution.run_test_id
            if call_execution.test_execution_id
            else None
        )
        if _recordings_allowed_for_upload(run_test_id):
            if recording_url:
                call_execution.recording_url = recording_url
                call_execution.recording_available = True
            if stereo:
                call_execution.stereo_recording_url = stereo

    costs = payload.get("costs") or {}
    for field in _COST_FIELDS:
        if costs.get(field) is not None:
            setattr(call_execution, field, costs[field])

    provider_data = payload.get("provider_call_data")
    if provider_data is not None:
        existing = dict(call_execution.provider_call_data or {})
        existing_lk = existing.get("livekit")
        # The bound workflow and SIP bridge room SID belong to the dispatch, not
        # to the result payload, so they survive the livekit bucket's replacement.
        bound_lk = (
            {k: existing_lk[k] for k in _BOUND_LIVEKIT_KEYS if existing_lk.get(k)}
            if isinstance(existing_lk, dict)
            else {}
        )
        if provider_data and set(provider_data.keys()).issubset(SupportedProviders):
            for provider_key, provider_val in provider_data.items():
                if provider_key == "livekit" and isinstance(provider_val, dict):
                    sanitized_lk = {
                        k: v
                        for k, v in provider_val.items()
                        if k not in _REFUSED_LIVEKIT_KEYS
                    }
                    sanitized_lk.update(bound_lk)
                    existing["livekit"] = sanitized_lk
                else:
                    existing[provider_key] = provider_val
        elif isinstance(provider_data, dict):
            sanitized_lk = {
                k: v for k, v in provider_data.items() if k not in _REFUSED_LIVEKIT_KEYS
            }
            sanitized_lk.update(bound_lk)
            existing["livekit"] = sanitized_lk
        else:
            existing["livekit"] = provider_data
        call_execution.provider_call_data = existing

    from simulate.services.voice_billing import clear_system_engine_costs

    if payload.get("call_metadata"):
        # Caller-wins merge, so drop the backend-owned bookkeeping keys first —
        # the caller must not release a claimed row or reset cost/CSAT flags.
        incoming = {
            k: v
            for k, v in payload["call_metadata"].items()
            if not _is_reserved_result_metadata_key(k)
        }
        merged = dict(call_execution.call_metadata or {})
        merged.update(incoming)
        clear_system_engine_costs(merged)
        call_execution.call_metadata = merged
    elif isinstance(call_execution.call_metadata, dict):
        cleaned = dict(call_execution.call_metadata)
        if clear_system_engine_costs(cleaned):
            call_execution.call_metadata = cleaned

    _reconcile_template_row_attribution(call_execution, payload, sdk_caller=sdk_caller)

    segments = payload.get("transcript") or []
    is_text = (
        call_execution.simulation_call_type == CallExecution.SimulationCallType.TEXT
    )

    if is_text:
        # The whole-second model field can be derived from the wall clock;
        # retain the input separately so an explicit zero survives detail GET.
        metadata = dict(call_execution.call_metadata or {})
        metadata[ALK_REPORTED_DURATION_MS] = (
            duration * 1000 if duration is not None else None
        )
        call_execution.call_metadata = metadata
        # Chat runs render from ChatMessage rows (voice CallTranscript is ignored
        # by the chat UI), and metrics/CSAT come from the chat aggregator — the
        # same path native chat uses. See simulate/utils/chat_simulation.py.
        if (
            segments
            and not ChatMessageModel.objects.filter(
                call_execution=call_execution
            ).exists()
        ):
            _store_alk_chat_messages(call_execution, segments)
            call_execution.transcript_available = True
            call_execution.message_count = len(segments)
        _apply_harness_verdicts(call_execution, segments)
        call_execution.save()
        from simulate.utils.chat_simulation import _aggregate_chat_metrics

        _aggregate_chat_metrics(call_execution)
        if sdk_caller:
            _refuse_unbillable_duration(call_execution)
        call_execution.save()
        _deduct_alk_sim_cost_once(call_execution)
        return

    # Atomic so a failure in _apply_conversation_metrics (whose first statement
    # is a bare ee.voice import) rolls back the transcript bulk_create — without
    # it the row is left with transcripts written but status still PENDING and no
    # recovery path. Scoped to the voice mutation only: the chat branch returned
    # above, so its synchronous CSAT LLM call is never held in a transaction, and
    # _apply_conversation_metrics is pure computation (no network) so the lock
    # window stays short.
    with transaction.atomic():
        if (
            segments
            and not CallTranscript.objects.filter(
                call_execution=call_execution
            ).exists()
        ):
            store_transcript(
                [
                    SpokenTurn(
                        row=CallTranscript(
                            call_execution=call_execution,
                            speaker_role=seg["speaker_role"],
                            content=seg["content"],
                            start_time_ms=seg.get("start_time_ms") or 0,
                            end_time_ms=seg.get("end_time_ms") or 0,
                            confidence_score=(
                                seg["confidence_score"]
                                if seg.get("confidence_score") is not None
                                else 1.0
                            ),
                        ),
                        speaker_name=(
                            seg.get("speaker_name") or ""
                            if seg["speaker_role"] == CallTranscript.SpeakerRole.ACTOR
                            else ""
                        ),
                    )
                    for seg in segments
                ]
            )
            call_execution.transcript_available = True

        _apply_harness_verdicts(call_execution, segments)
        _apply_conversation_metrics(call_execution)
        if not duration_frozen:
            # A re-PATCH that omits the duration cannot lower the stored one.
            _bound_billed_voice_duration(
                call_execution,
                duration if duration is not None else stored_duration,
                span,
                sdk_caller=sdk_caller,
            )
        if sdk_caller:
            _refuse_unbillable_duration(call_execution)
        call_execution.save()
    _deduct_alk_sim_cost_once(call_execution)


def _extract_persona_name(value: Any) -> str:
    import json

    if isinstance(value, dict):
        return str(value.get("name") or value.get("persona_name") or "").strip()
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return str(
                        parsed.get("name") or parsed.get("persona_name") or ""
                    ).strip()
            except ValueError:
                pass
        return raw
    return ""


def _is_alk_provisioned_call(call_execution: CallExecution) -> bool:
    execution = getattr(call_execution, "test_execution", None)
    exec_meta = getattr(execution, "execution_metadata", None) or {}
    if exec_meta.get("harness_executions") or exec_meta.get("harness_job_id"):
        return True
    scenario = getattr(call_execution, "scenario", None)
    scenario_meta = getattr(scenario, "metadata", None) or {}
    if scenario_meta.get("origin") in ("alk_sdk_ingestion", GROUPED_SCENARIOS_ORIGIN):
        return True
    return False


def _reconcile_template_row_attribution(
    call_execution: CallExecution,
    payload: dict[str, Any],
    *,
    sdk_caller: bool = False,
) -> None:
    """Prevent external ALK results imported into a template run test from
    silently inheriting an unrelated template row's persona, scenario, or
    ideal outcome (which would score the conversation against the wrong
    expected outcome)."""
    merged = dict(call_execution.call_metadata or {})
    existing_row = merged.get("row_data")
    row_data = dict(existing_row) if isinstance(existing_row, dict) else {}
    raw_meta = payload.get("call_metadata")
    incoming_meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}

    submitted_persona = (
        payload.get("persona")
        if payload.get("persona") not in (None, "")
        else incoming_meta.get("persona") or incoming_meta.get("persona_name")
    )
    # A lone chat-engine ``call_metadata.scenario_name`` names the target
    # scenario, not another case: it is compared with the call's own below.
    submitted_scenario = (
        payload.get("scenario")
        or incoming_meta.get("scenario")
        or incoming_meta.get("situation")
    )
    submitted_outcome = (
        payload.get("ideal_outcome")
        or incoming_meta.get("ideal_outcome")
        or incoming_meta.get("expected_outcome")
        or incoming_meta.get("outcome")
    )
    allow_positional = bool(
        payload.get("allow_positional_mapping")
        or incoming_meta.get("allow_positional_mapping")
    )
    has_submitted_identity = any(
        v not in (None, "", {})
        for v in (submitted_persona, submitted_scenario, submitted_outcome)
    )

    row_persona_name = _extract_persona_name(
        row_data.get("persona") or row_data.get("persona_name")
    )
    row_has_template_identity = bool(
        row_persona_name
        or row_data.get("ideal_outcome")
        or row_data.get("expected_outcome")
        or row_data.get("outcome")
    )
    is_template_row = row_has_template_identity and not _is_alk_provisioned_call(
        call_execution
    )

    if has_submitted_identity:
        submitted_name = _extract_persona_name(submitted_persona)
        names_match = (
            bool(submitted_name)
            and bool(row_persona_name)
            and submitted_name.lower() == row_persona_name.lower()
        )
        if not is_template_row or names_match:
            if submitted_persona not in (None, ""):
                row_data["persona"] = submitted_persona
            if submitted_scenario:
                row_data["situation"] = str(submitted_scenario).strip()
            if submitted_outcome:
                row_data["outcome"] = str(submitted_outcome).strip()
                row_data["ideal_outcome"] = str(submitted_outcome).strip()
            merged["row_data"] = row_data
            if submitted_name:
                merged["persona_name"] = submitted_name
            merged["persona_attribution"] = "matched" if names_match else "submitted"
            call_execution.call_metadata = merged
            return

        # Submitted case differs from the template row: never retain the
        # unrelated template row's persona, situation, or ideal outcome.
        if "template_row_data_replaced" not in merged and row_data:
            merged["template_row_data_replaced"] = dict(row_data)
        replaced: dict[str, Any] = {}
        if submitted_persona not in (None, ""):
            replaced["persona"] = submitted_persona
        else:
            replaced["persona"] = UNKNOWN_PERSONA
        if submitted_scenario:
            replaced["situation"] = str(submitted_scenario).strip()
        if submitted_outcome:
            replaced["outcome"] = str(submitted_outcome).strip()
            replaced["ideal_outcome"] = str(submitted_outcome).strip()
        merged["row_data"] = replaced
        merged["persona_name"] = submitted_name or UNKNOWN_PERSONA
        merged["persona_attribution"] = "mapped"
        existing_row_id = getattr(call_execution, "row_id", None) or merged.get(
            "row_id"
        )
        if existing_row_id and "template_row_id_replaced" not in merged:
            merged["template_row_id_replaced"] = str(existing_row_id)
        merged.pop("row_id", None)
        if hasattr(call_execution, "row_id"):
            call_execution.row_id = None
        call_execution.call_metadata = merged
        return

    if sdk_caller and is_template_row:
        # The public SDK's chat results carry only the scenario name and have no
        # way to opt in. This call was created for one row of that scenario and
        # nothing says another case ran: it keeps its row and is graded with it.
        if names_own_scenario(incoming_meta.get("scenario_name"), call_execution):
            merged["persona_attribution"] = SCENARIO_ROW_ATTRIBUTION
            call_execution.call_metadata = merged
            return
        # Another scenario's name is enough to be stored, but as unknown.
        if not (allow_positional or incoming_meta.get("scenario_name")):
            raise ALKSimulateIngestionError(
                "Target run test uses template scenario rows whose persona, "
                "scenario, and ideal outcome do not match external ALK results "
                "submitted without case identity. Provision a matching run test "
                "via POST /simulate/api/alk-simulate/run-tests/provision/, "
                "include persona/scenario/ideal_outcome in the result payload, "
                "or set allow_positional_mapping=true."
            )
        if "template_row_data_replaced" not in merged and row_data:
            merged["template_row_data_replaced"] = dict(row_data)
        merged["row_data"] = {"persona": UNKNOWN_PERSONA}
        merged["persona_name"] = UNKNOWN_PERSONA
        merged["persona_attribution"] = "unknown"
        existing_row_id = getattr(call_execution, "row_id", None) or merged.get(
            "row_id"
        )
        if existing_row_id and "template_row_id_replaced" not in merged:
            merged["template_row_id_replaced"] = str(existing_row_id)
        merged.pop("row_id", None)
        if hasattr(call_execution, "row_id"):
            call_execution.row_id = None
        call_execution.call_metadata = merged


def _billing_now() -> datetime:
    return timezone.now()


def _transcript_end_seconds(call_execution: CallExecution) -> int | None:
    """The stored transcript's last end offset in whole seconds; None when no
    turn has a positive end offset."""
    last_end_ms = CallTranscript.objects.filter(
        call_execution=call_execution
    ).aggregate(last_end=Max("end_time_ms"))["last_end"]
    if not last_end_ms or last_end_ms <= 0:
        return None
    return int(round(last_end_ms / 1000.0))


def _bound_billed_voice_duration(
    call_execution: CallExecution,
    reported: int | None,
    span: int | None,
    *,
    sdk_caller: bool,
) -> None:
    """Bill the longest of the reported duration, the call's start-to-end span
    and its transcript; the internal runner's is also held to the longest call
    and to the time since its case-started ping. Nothing to bill leaves the
    duration as it is."""
    billed = max(reported or 0, span or 0, _transcript_end_seconds(call_execution) or 0)
    if billed <= 0:
        return
    metadata = call_execution.call_metadata or {}
    if not sdk_caller:
        cap = MAX_RESULT_DURATION_SECONDS
        ongoing_at = parse_datetime(str(metadata.get(ALK_ONGOING_AT_KEY) or ""))
        if ongoing_at is not None:
            elapsed = math.ceil((_billing_now() - ongoing_at).total_seconds())
            cap = min(cap, max(0, elapsed) + _PING_CLOCK_LEEWAY_SECONDS)
        if billed > cap:
            logger.warning(
                "alk_sim_duration_clamped",
                call_execution_id=str(call_execution.id),
                reported=reported,
                billed=billed,
                cap=cap,
            )
            billed = cap
    call_execution.duration_seconds = billed
    if reported is not None and reported != billed:
        metadata[ALK_REPORTED_DURATION_KEY] = reported
        call_execution.call_metadata = metadata


def _refuse_unbillable_duration(call_execution: CallExecution) -> None:
    """Raise unless the call's duration, whatever supplied it, lies between zero
    and the longest call a simulator agent can run. Applied to an SDK caller's
    results; the internal runner's are held to ``_bound_billed_voice_duration``."""
    duration = call_execution.duration_seconds
    if duration is None:
        return
    if duration < 0:
        raise ALKSimulateIngestionError("the call's duration cannot be negative")
    if duration > MAX_RESULT_DURATION_SECONDS:
        raise ALKSimulateIngestionError(
            "the call's duration is longer than the longest call"
        )


_ALK_CHAT_SESSION_PREFIX = "alk-chat"


_CHAT_AGENT_SPEAKER_ROLES = {"assistant", "tool_calls", "tool_call_result", "system"}


def _store_alk_chat_messages(
    call_execution: CallExecution, segments: list[dict]
) -> int:
    """Persist a chat transcript as ChatMessage rows in the native shape.

    Groups the transcript into exchanges — a new exchange begins at each USER
    (simulator) turn, and every following agent-side segment (assistant text,
    ``tool_calls``, ``tool_call_result``) folds into that exchange's single
    ASSISTANT row. Folding keeps the agent's real tool activity visible while
    ``turn_count`` (COUNT of ASSISTANT rows) still equals the exchange count, the
    native chat semantic.

    Each row gets its own ``created_at``, in conversation order, anchored at the
    call's ``started_at`` (the receipt's start time): the row's earliest observed
    offset when known offsets are nondecreasing, else one second per row.
    An untimed row does not displace known anchors. The stored receipt ordinal
    breaks timestamp ties.
    The times stay within the call's ``started_at`` and
    ``ended_at`` (see ``_times_within_call``).

    Mirrors ``simulate/tasks/chat_sim.py`` store_chat_messages (agent → ASSISTANT,
    simulator → USER). ``latency_ms`` is carried from the last agent segment that
    supplied one; transcripts without timing leave it null, as native does.
    """
    from simulate.utils.chat_simulation import estimate_tokens_text
    from simulate.utils.stored_transcript_roles import call_actor_label

    run_test = call_execution.test_execution.run_test
    base = call_execution.started_at or timezone.now()
    session_id = f"{_ALK_CHAT_SESSION_PREFIX}-{call_execution.id}"
    # Even an open call cannot represent an offset beyond the last datetime.
    end = call_execution.ended_at
    if end is None or end < base:
        end = datetime.max.replace(tzinfo=base.tzinfo)
    window_ms = wall_window_ms(base, end)

    def _seg_latency(seg: dict) -> int | None:
        value = seg.get("latency_ms")
        return int(value) if isinstance(value, (int, float)) and value > 0 else None

    exchanges: list[dict] = []
    current: dict | None = None
    for seg in segments:
        role = (seg.get("speaker_role") or "").lower()
        if not (seg.get("content") or "").strip() and not seg.get("tool_calls"):
            continue
        if role in {"user", "customer", "actor", "task"}:
            # Someone else in the conversation (an actor) writes on the person's side, as their own turn.
            current = {"user": seg, "agent": []}
            exchanges.append(current)
        elif role in _CHAT_AGENT_SPEAKER_ROLES:
            if current is None:
                current = {"user": None, "agent": []}
                exchanges.append(current)
            current["agent"].append(seg)

    def _text(seg: dict) -> str:
        if (seg.get("speaker_role") or "").lower() == "actor":
            return f"{call_actor_label(seg.get('name'))}: {seg.get('content') or ''}"
        return seg.get("content") or ""

    def _row(role, role_str, segs, created_at, latency_ms=None) -> ChatMessageModel:
        texts = [_text(seg) for seg in segs]
        content_items: list[dict] = []
        for seg in segs:
            speaker = (seg.get("speaker_role") or "").lower()
            # The task's turn keeps its own role, so it is never read as the person's.
            item = {
                "role": "task" if speaker == "task" else role_str,
                "content": _text(seg),
            }
            if seg.get("actor"):
                item["actor"] = seg["actor"]
                if seg.get("name"):
                    item["name"] = seg["name"]
            if seg.get("tool_calls"):
                item["tool_calls"] = seg["tool_calls"]
            # Marked so a reader of the row never takes tool activity or a system segment for the agent speaking.
            if speaker in {"tool_calls", "tool_call_result", "system"}:
                item["kind"] = speaker
            observed_ms = seg.get("start_time_ms")
            if isinstance(observed_ms, int):
                item["start_time_ms"] = in_call_ms(observed_ms, window_ms)
                if item["start_time_ms"] != observed_ms:
                    # Reply latency measures delivery, not the bounded display position.
                    item["observed_start_time_ms"] = observed_ms
            content_items.append(item)
        joined = "\n".join(t for t in texts if t)
        return ChatMessageModel(
            id=uuid.uuid4(),
            role=role,
            call_execution=call_execution,
            messages=texts,
            content=content_items,
            session_id=session_id,
            created_at=created_at,
            organization=run_test.organization,
            workspace=run_test.workspace,
            tokens=estimate_tokens_text(joined),
            latency_ms=latency_ms,
        )

    rows: list[ChatMessageModel] = []
    for exchange in exchanges:
        if exchange["user"] is not None:
            rows.append(_row(ChatRole.USER, "user", [exchange["user"]], base))
        agent_segs = exchange["agent"]
        if agent_segs:
            latency = next(
                (
                    lat
                    for lat in (_seg_latency(s) for s in reversed(agent_segs))
                    if lat is not None
                ),
                None,
            )
            rows.append(
                _row(ChatRole.ASSISTANT, "assistant", agent_segs, base, latency)
            )

    row_offsets = [chat_start_ms(row.content) for row in rows]
    known = [ms for ms in row_offsets if ms is not None]
    if known and all(b >= a for a, b in pairwise(known)):
        offsets = [timedelta(milliseconds=ms) for ms in known]
        anchored = iter(_times_within_call(base, end, offsets))
        # Untimed turns share the preceding anchor (call start for a leading
        # gap). Receipt ordinal keeps their order without moving known times
        # or claiming an observed delivery offset for an untimed turn.
        previous = base
        transcript_times = []
        for ms in row_offsets:
            if ms is not None:
                previous = next(anchored)
            transcript_times.append(previous)
    else:
        offsets = [timedelta(seconds=index) for index in range(len(rows))]
        transcript_times = _times_within_call(base, end, offsets)

    if rows:
        # ``created_at`` is ``auto_now_add``, so bulk_create stamps every row
        # with the import time. Write the transcript's own times back after the
        # insert so the conversation keeps the date it actually happened. The
        # write-back goes by primary key through the unscoped manager: the
        # ingesting worker's workspace context (none, or another workspace) must
        # not hide the rows just created and silently keep the import time.
        for ordinal, row in enumerate(rows):
            row.receipt_ordinal = ordinal
        ChatMessageModel.objects.bulk_create(rows)
        for row, created_at in zip(rows, transcript_times, strict=True):
            row.created_at = created_at
        ChatMessageModel.no_workspace_objects.filter(
            call_execution_id=call_execution.pk, pk__in=[row.pk for row in rows]
        ).bulk_update(rows, ["created_at"])
    return len(rows)


def _times_within_call(
    started_at: datetime, ended_at: datetime, offsets: list[timedelta]
) -> list[datetime]:
    """Clamp increasing offsets without shifting unaffected delivery times."""
    window = ended_at - started_at
    last = len(offsets) - 1
    tick = timedelta.resolution
    if window < last * tick:
        tick = timedelta(0)  # The receipt ordinal orders otherwise inseparable rows.

    floor = timedelta(0)
    times = []
    for index, offset in enumerate(offsets):
        placed = min(max(offset, floor), window - (last - index) * tick)
        times.append(started_at + placed)
        floor = placed + tick
    return times


def _deduct_alk_sim_cost_once(call_execution: CallExecution) -> None:
    """Charge an ALK-ingested sim run the same way native does
    (TestExecutor._deduct_call_cost: text_call by turns/tokens, voice_call by
    duration, each with its TEXT_CALL/VOICE_CALL usage event). Guarded so a
    re-ingest of the same result does not double-charge; a voice call with no
    billable duration is skipped, mirroring native deduct_call_cost."""
    meta = call_execution.call_metadata or {}
    if meta.get("cost_deducted"):
        return
    if (
        call_execution.simulation_call_type == CallExecution.SimulationCallType.VOICE
        and not call_execution.duration_seconds
    ):
        return
    from simulate.services.test_executor import TestExecutor

    try:
        TestExecutor._deduct_call_cost(call_execution, attempt_messages_only=True)
    except Exception:
        logger.exception(
            "alk_sim_cost_deduct_failed", call_execution_id=str(call_execution.id)
        )
        return
    meta["cost_deducted"] = True
    call_execution.call_metadata = meta
    call_execution.save(update_fields=["call_metadata"])


def _apply_conversation_metrics(call_execution: CallExecution) -> None:
    """Compute + persist conversation metrics from CallTranscript.

    Mirrors ee/voice/temporal/activities/voice_large.py:
    - runs ConversationMetricsCalculator on a NormalizedTranscriptData
      built from CallTranscript rows
    - writes individual CallExecution columns + conversation_metrics_data
    """
    from ee.voice.services.conversation_metrics import (
        ConversationMetricsCalculator,
    )
    from ee.voice.services.types.voice import (
        NormalizedTranscriptData,
        TranscriptMessage,
    )

    transcripts = list(
        CallTranscript.objects.filter(call_execution=call_execution).order_by(
            "start_time_ms"
        )
    )
    if not transcripts:
        return

    messages: list[TranscriptMessage] = []
    for t in transcripts:
        role = _TRANSCRIPT_ROLE_TO_METRIC_ROLE.get(t.speaker_role)
        if role is None:
            continue
        # A trailing target turn captured from LiveKit's text stream can be
        # retained for display without having audio timestamps. Its synthetic
        # zero-duration position preserves ordering, but must not fabricate an
        # agent-latency sample.
        if role == "bot" and (t.end_time_ms or 0) <= (t.start_time_ms or 0):
            continue
        start_s = (t.start_time_ms or 0) / 1000.0
        end_s = (t.end_time_ms or 0) / 1000.0 if t.end_time_ms else None
        messages.append(
            TranscriptMessage(
                role=role,
                content=t.content or "",
                time=start_s,
                end_time=end_s,
                duration=(end_s - start_s) if end_s is not None else None,
            )
        )
    if not messages:
        return

    is_outbound = (call_execution.call_metadata or {}).get(
        "call_direction"
    ) == "outbound"
    normalized = NormalizedTranscriptData(messages=messages)
    calculator = ConversationMetricsCalculator(
        voice_service_provider=ProviderChoices.LIVEKIT
    )
    metrics = calculator.calculate_metrics_from_normalized(
        normalized, is_outbound=is_outbound
    )

    call_execution.avg_agent_latency_ms = metrics.avg_agent_latency_ms
    call_execution.user_interruption_count = metrics.user_interruption_count
    call_execution.user_interruption_rate = metrics.user_interruption_rate
    call_execution.ai_interruption_count = metrics.ai_interruption_count
    call_execution.ai_interruption_rate = metrics.ai_interruption_rate
    call_execution.user_wpm = metrics.user_wpm
    call_execution.bot_wpm = metrics.bot_wpm
    call_execution.talk_ratio = metrics.talk_ratio
    call_execution.avg_stop_time_after_interruption_ms = (
        metrics.avg_stop_time_after_interruption_ms
    )

    detailed_data = dict(metrics.detailed_data or {})
    full_metric_roles = [
        role
        for transcript in transcripts
        if (role := _TRANSCRIPT_ROLE_TO_METRIC_ROLE.get(transcript.speaker_role))
        is not None
    ]
    full_user_count = full_metric_roles.count("user")
    full_bot_count = full_metric_roles.count("bot")
    # message_count is every message; turn_count and agent_turn_count are the agent's only.
    detailed_data.update(
        {
            "message_count": len(full_metric_roles),
            "turn_count": full_bot_count,
            "agent_turn_count": full_bot_count,
            "user_message_count": full_user_count,
            "bot_message_count": full_bot_count,
        }
    )

    # Preserve csat_score across recomputes — CSAT is written by a later task
    # into conversation_metrics_data; a second (idempotent) ingest must not
    # wipe it when it rebuilds the metrics blob.
    existing_csat = (call_execution.conversation_metrics_data or {}).get("csat_score")
    if existing_csat is not None:
        detailed_data["csat_score"] = existing_csat

    # Fold in the target agent's LLM token usage (provider-reported, stored on
    # provider_call_data by ingestion) the same way voice_large.py does, so the
    # frontend's token cells and the KPI aggregate light up.
    token_usage = _extract_llm_token_usage(call_execution.provider_call_data)
    if token_usage is not None:
        if token_usage.get("input_tokens") is not None:
            detailed_data["input_tokens"] = token_usage["input_tokens"]
        if token_usage.get("output_tokens") is not None:
            detailed_data["output_tokens"] = token_usage["output_tokens"]
        if token_usage.get("total_tokens") is not None:
            detailed_data["total_tokens"] = token_usage["total_tokens"]

    if call_execution.message_count is None:
        call_execution.message_count = len(full_metric_roles)
    call_execution.conversation_metrics_data = detailed_data

    # Backfill duration from transcript span when the SDK payload carried no
    # explicit duration and no start/end timestamps — the last segment's
    # end offset is the best observed call length.
    if call_execution.duration_seconds is None:
        last_end = _transcript_end_seconds(call_execution)
        if last_end is not None:
            call_execution.duration_seconds = last_end


def _extract_llm_token_usage(
    provider_call_data: dict | None,
) -> dict[str, int] | None:
    """Return normalized {input_tokens, output_tokens, total_tokens} usage.

    Mirrors ee/voice get_normalized_transcript_data: reads the normalized
    ``usage.llm`` bucket the SDK writes under each provider key. Providers that
    only report a total (e.g. Retell) yield total_tokens without a split.
    Returns None when no LLM usage was reported.
    """
    if not isinstance(provider_call_data, dict):
        return None
    for provider_data in provider_call_data.values():
        if not isinstance(provider_data, dict):
            continue
        usage = provider_data.get("usage")
        if not isinstance(usage, dict):
            continue
        llm_usage = usage.get("llm")
        if not isinstance(llm_usage, dict):
            continue

        prompt = _coerce_token(
            llm_usage.get("prompt_tokens", llm_usage.get("promptTokens"))
        )
        completion = _coerce_token(
            llm_usage.get("completion_tokens", llm_usage.get("completionTokens"))
        )
        total = _coerce_token(
            llm_usage.get("total_tokens", llm_usage.get("totalTokens"))
        )

        result: dict[str, int] = {}
        if prompt is not None:
            result["input_tokens"] = prompt
        if completion is not None:
            result["output_tokens"] = completion
        if total is not None:
            result["total_tokens"] = total
        elif prompt is not None or completion is not None:
            result["total_tokens"] = (prompt or 0) + (completion or 0)

        if any(v for v in result.values()):
            return result
    return None


def _coerce_token(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _render_harness_transcript(segments: list[dict[str, Any]]) -> str:
    """Render the submitted conversation as stable localizer input."""
    lines = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        content = str(segment.get("content") or "").strip()
        if not content:
            continue
        speaker = str(segment.get("speaker_role") or "unknown").strip().lower()
        lines.append(f"{speaker}: {content}")
    return "\n".join(lines)


def _agent_acted_in(segments: list[dict[str, Any]] | None) -> bool:
    """Whether an agent segment carries tool calls: it answered without words."""
    return any(
        isinstance(segment, dict)
        and segment.get("tool_calls")
        and str(segment.get("speaker_role") or "").lower()
        in {"assistant", "tool_calls"}
        for segment in segments or ()
    )


def _call_agent_acted(
    call_execution: CallExecution, segments: list[dict[str, Any]] | None = None
) -> bool:
    """Whether the tested agent spoke, called tools, or took visual CUA actions."""
    from simulate.services.hosted_harness_ingestion import (
        _cua_agent_acted,
        has_stored_tool_calls_data,
    )
    from simulate.services.test_executor import conversation_presence_signals

    _, has_agent_message, _ = conversation_presence_signals(call_execution)
    return (
        has_agent_message
        or _agent_acted_in(segments)
        or has_stored_tool_calls_data(
            getattr(call_execution, "provider_call_data", None)
        )
        or _cua_agent_acted(call_execution)
    )


def _skip_harness_evals_without_agent(
    call_execution: CallExecution, segments: list[dict[str, Any]] | None = None
) -> bool:
    """Withhold passing harness verdicts of a call the agent never answered.

    Explicit failing harness entries are preserved; passing, scored, and other
    non-failing harness entries become skipped payloads, and the call is marked
    ``processing_skipped`` and ``harness_verdict_withheld``. Run once transcript
    rows and visual/tool artifacts are stored. A call that later shows agent
    activity loses an earlier silent-agent mark.
    """
    from simulate.services.hosted_harness_ingestion import _is_failing_harness_entry

    if _call_agent_acted(call_execution, segments):
        metadata = call_execution.call_metadata
        if is_silent_agent_skip(metadata):
            metadata = set_processing_skip_metadata(metadata, skipped=False)
        if is_harness_verdict_withheld(metadata):
            metadata = {
                k: v for k, v in metadata.items() if k != HARNESS_VERDICT_WITHHELD_KEY
            }
        call_execution.call_metadata = metadata
        return False

    outputs = dict(call_execution.eval_outputs or {})
    harness_ids = [
        output_id
        for output_id, entry in outputs.items()
        if isinstance(entry, dict) and entry.get("source") == "harness"
    ]
    specs: Mapping[str, Any] = {}
    if harness_ids:
        execution = getattr(call_execution, "test_execution", None)
        run_test_id = getattr(execution, "run_test_id", None)
        if run_test_id is not None:
            from simulate.services.run_results_v3_scoring import live_eval_specs

            specs = live_eval_specs(run_test_id)

    for output_id in harness_ids:
        entry = outputs[output_id]
        live = specs.get(str(output_id))
        spec = live.spec if live is not None else None
        if _is_failing_harness_entry(entry, spec):
            continue
        skipped_entry: dict[str, Any] = {
            **build_skipped_eval_output_payload(
                eval_name=entry.get("name") or "",
                reason=SILENT_AGENT_SKIP_REASON,
            ),
            "source": "harness",
        }
        for preserved_key in ("subject", "kind", "platform_template"):
            if preserved_key in entry:
                skipped_entry[preserved_key] = entry[preserved_key]
        outputs[output_id] = skipped_entry

    call_execution.eval_outputs = outputs
    call_execution.call_metadata = {
        **set_processing_skip_metadata(
            call_execution.call_metadata,
            skipped=True,
            reason=SILENT_AGENT_SKIP_REASON,
        ),
        HARNESS_VERDICT_WITHHELD_KEY: True,
    }
    return True


def _should_skip_silent_withhold_for_alk_call(
    call_execution: CallExecution, segments: list[dict[str, Any]]
) -> bool:
    from simulate.services.run_results_v3_scoring import HARNESS_ERROR, HARNESS_FAILED

    if call_execution.status in (
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
    ):
        return True
    metadata = (
        call_execution.call_metadata
        if isinstance(call_execution.call_metadata, dict)
        else {}
    )
    outcome_status = str(metadata.get("harness_outcome_status") or "").strip().lower()
    if outcome_status in (*HARNESS_ERROR, "skipped"):
        return True
    receipt = metadata.get("hosted_harness_receipt")
    if isinstance(receipt, dict):
        receipt_status = str(receipt.get("status") or "").strip().lower()
        if receipt_status in (*HARNESS_ERROR, "skipped"):
            return True
        if (
            "call" in receipt
            and receipt.get("call") is None
            and (receipt_status in HARNESS_FAILED or outcome_status in HARNESS_FAILED)
        ):
            return True
        receipt_call = receipt.get("call")
        if (
            isinstance(receipt_call, dict)
            and not segments
            and not call_execution.transcript_available
            and not metadata.get("alk_visual_artifacts")
            and isinstance(receipt_call.get("turns"), int)
            and not isinstance(receipt_call.get("turns"), bool)
            and receipt_call["turns"] > 0
        ):
            return True
    return False


def _apply_harness_verdicts(
    call_execution: CallExecution, segments: list[dict[str, Any]]
) -> None:
    """Store harness verdicts, then withhold passing ones if the agent never answered."""
    _apply_harness_evaluation_outputs(
        call_execution,
        transcript_segments=segments,
        localize_errors=_call_agent_acted(call_execution, segments),
    )
    if _should_skip_silent_withhold_for_alk_call(call_execution, segments):
        metadata = call_execution.call_metadata
        if is_silent_agent_skip(metadata):
            metadata = set_processing_skip_metadata(metadata, skipped=False)
        if is_harness_verdict_withheld(metadata):
            metadata = {
                k: v for k, v in metadata.items() if k != HARNESS_VERDICT_WITHHELD_KEY
            }
        call_execution.call_metadata = metadata
        return
    _skip_harness_evals_without_agent(call_execution, segments)


def _apply_harness_evaluation_outputs(
    call_execution: CallExecution,
    *,
    transcript_segments: list[dict[str, Any]] | None = None,
    localize_errors: bool = True,
) -> None:
    """Normalize execution-backed harness checks into the platform eval shape.

    The harness has already run these checks; executing the platform evaluator a
    second time would both waste money and risk producing a different answer.
    Platform-backed judgements are attached to their existing EvalTemplate via a
    run-scoped SimulateEvalConfig. Deterministic code checks have no template by
    design, so they receive a stable external-result ID and remain explicitly
    marked ``source=harness``.
    """
    metadata = call_execution.call_metadata or {}
    evaluations = metadata.get("harness_evaluations")
    if not isinstance(evaluations, list):
        return

    outputs = dict(call_execution.eval_outputs or {})
    run_test = call_execution.test_execution.run_test
    # Nobody reads the localizer on a fix's check run, so it is not paid for there.
    # Asked once, and only when a localizer would run.
    check_run: bool | None = None
    keeps_recordings: bool | None = None
    for evaluation in evaluations:
        if not isinstance(evaluation, dict):
            continue
        name = str(evaluation.get("name") or "").strip()[:255]
        if not name:
            continue
        kind = str(evaluation.get("kind") or "checkpoint").strip()[:50]
        subject = str(evaluation.get("subject") or "")
        worker = worker_subject_id(subject) or ""
        # A worker's own check is never the task's column: it gets its own id and no error localizer.
        template = (
            None
            if worker
            else _resolve_harness_eval_template(run_test, evaluation, name)
        )
        config = None
        if template is not None:
            config = _get_or_create_harness_eval_config(run_test, template, name)
            output_id = str(config.id)
        else:
            output_id = str(
                uuid.uuid5(
                    _HARNESS_EVAL_NAMESPACE,
                    f"{run_test.id}:{kind}:{subject}:{name}"
                    if worker
                    else f"{run_test.id}:{kind}:{name}",
                )
            )

        if bool(evaluation.get("grading_error")):
            outputs[output_id] = {
                "name": name,
                "output": None,
                "output_type": "Pass/Fail",
                "reason": str(evaluation.get("reason") or "")[:10000],
                **({"subject": subject} if worker else {}),
                "status": "failed",
                "source": "harness",
                "kind": kind,
                "platform_template": str(evaluation.get("platform_template") or "")[
                    :2000
                ],
                "grading_error": True,
            }
            continue

        if evaluation.get("score") is not None:
            try:
                output = float(evaluation["score"])
            except (TypeError, ValueError):
                output = evaluation["score"]
            output_type = "score"
        else:
            result = evaluation.get("result") or (
                "pass" if evaluation.get("passed") else "fail"
            )
            verdict = _HARNESS_OUTPUTS.get(str(result))
            if verdict is None:
                # A verdict this platform does not know is not a failure: it is left out, as an unmeasured one is.
                continue
            output = verdict
            output_type = "Pass/Fail"

        outputs[output_id] = {
            "name": name,
            "output": output,
            "output_type": output_type,
            **({"result": evaluation["result"]} if evaluation.get("result") else {}),
            "reason": str(evaluation.get("reason") or "")[:10000],
            # A worker's own check names its worker by subject; the reader's label is the client's.
            **({"subject": subject} if worker else {}),
            "status": "completed",
            "source": "harness",
            "kind": kind,
            "platform_template": str(evaluation.get("platform_template") or "")[:2000],
        }
        # Harness judgements are already computed and therefore bypass the
        # platform evaluator. Explicitly create the same durable localizer task
        # that the native evaluator would create; merely setting
        # SimulateEvalConfig.error_localizer does not dispatch one. The task's
        # deterministic (call, config) source ID keeps result retries idempotent.
        if localize_errors and config is not None and config.error_localizer:
            if check_run is None:
                check_run = is_fix_check_run(call_execution.test_execution_id)
            if keeps_recordings is None:
                from simulate.utils.recording_visibility import call_recordings_kept

                try:
                    keeps_recordings = call_recordings_kept(call_execution)
                except Exception:  # noqa: BLE001 - fail closed when visibility cannot be read
                    keeps_recordings = False
            transcript = (
                ""
                if check_run or not keeps_recordings
                else _render_harness_transcript(transcript_segments or [])
            )
            if transcript:
                from model_hub.tasks.user_evaluation import (
                    trigger_error_localization_for_simulate,
                )

                trigger_error_localization_for_simulate(
                    eval_template=template,
                    call_execution=call_execution,
                    eval_config=config,
                    value=output,
                    mapping={"transcript": transcript},
                    eval_explanation=str(evaluation.get("reason") or "")[:10000],
                    log_id=None,
                )
    call_execution.eval_outputs = outputs


def _resolve_harness_eval_template(
    run_test: RunTest,
    evaluation: dict[str, Any],
    fallback_name: str,
) -> EvalTemplate | None:
    """Find the reusable template that produced a harness judgement.

    New runners send ``platform_template`` explicitly. Built-in suite evals
    historically sent only their template name as ``name``, so eval-kind checks
    retain that exact-name fallback. We deliberately do not guess for code or
    locally judged checks.
    """
    template_name = str(evaluation.get("platform_template") or "").strip()
    if not template_name and evaluation.get("kind") == "eval":
        template_name = fallback_name
    if not template_name:
        return None

    visible_scope = Q(organization=run_test.organization) | Q(organization__isnull=True)
    workspace_scope = Q(workspace=run_test.workspace) | Q(workspace__isnull=True)
    return (
        EvalTemplate.no_workspace_objects.filter(
            visible_scope,
            workspace_scope,
            name=template_name,
            deleted=False,
        )
        .order_by("-organization_id", "-created_at")
        .first()
    )


def _get_or_create_harness_eval_config(
    run_test: RunTest,
    template: EvalTemplate,
    name: str,
) -> SimulateEvalConfig:
    """Idempotently bind one external result column to its originating run.

    The id is fixed by the run, the template and the name, so a column a
    person removed is found again here, soft deleted, rather than created a
    second time under the same primary key. The harness graded it again, so
    it is listed again.
    """
    config_id = uuid.uuid5(
        _HARNESS_EVAL_NAMESPACE,
        f"{run_test.id}:{template.id}:{name}",
    )
    config, _ = SimulateEvalConfig.all_objects.get_or_create(
        id=config_id,
        defaults={
            "eval_template": template,
            "name": name,
            "config": template.config or {},
            "mapping": {},
            "run_test": run_test,
            "filters": {},
            "model": template.model,
            "error_localizer": True,
            "harness_managed": True,
        },
    )
    update_fields: list[str] = []
    if config.deleted:
        config.deleted = False
        config.deleted_at = None
        update_fields.extend(["deleted", "deleted_at"])
    if not config.harness_managed:
        config.harness_managed = True
        update_fields.append("harness_managed")
    if update_fields:
        update_fields.append("updated_at")
        config.save(update_fields=update_fields)
    return config


def _dispatch_csat_once(
    call_execution: CallExecution, *, expected_reset: str | None = None
) -> None:
    existing_csat = (call_execution.conversation_metrics_data or {}).get("csat_score")
    now = timezone.now()

    def _mark(metadata: dict) -> bool:
        if existing_csat is not None:
            if metadata.get("csat_status") == "completed":
                return False
            metadata["csat_status"] = "completed"
            metadata.pop("csat_error", None)
            return True
        if metadata.get("csat_dispatched") and metadata.get("csat_status") not in {
            "failed"
        }:
            return False
        metadata["csat_dispatched"] = True
        metadata["csat_status"] = "pending"
        metadata[CSAT_STAMP_KEY] = now.isoformat()
        metadata.pop("csat_error", None)
        return True

    # One locked write, so a re-ingest holding an older copy cannot dispatch
    # twice; the caller's copy is rebound so its own later save keeps it.
    written = locked_call_metadata_update(
        call_execution.id, _mark, expected_reset=expected_reset
    )
    if written is None:
        return
    call_execution.call_metadata = written
    if existing_csat is not None:
        return
    try:
        from simulate.tasks.alk_sim import calculate_alk_voice_csat_score

        args = (
            (str(call_execution.id),)
            if expected_reset is None
            else (str(call_execution.id), expected_reset)
        )
        calculate_alk_voice_csat_score.apply_async(args=args)
    except Exception as dispatch_error:  # noqa: BLE001 - record broker failures on the call
        logger.exception(
            "alk_csat_dispatch_failed",
            call_execution_id=str(call_execution.id),
        )
        error_text = str(dispatch_error)

        def _release(metadata: dict) -> None:
            metadata["csat_dispatched"] = False
            metadata["csat_status"] = "failed"
            metadata["csat_error"] = error_text[:2000]
            metadata["csat_dispatch_failed"] = error_text

        written = locked_call_metadata_update(
            call_execution.id, _release, expected_reset=expected_reset
        )
        if written is not None:
            call_execution.call_metadata = written


def _selected_eval_config_ids(call_execution: CallExecution) -> list[str]:
    """Platform evals this run selected, empty when it selected none."""
    from simulate.services.harness_evals import runnable_eval_config_ids

    run_test_id = getattr(call_execution.test_execution, "run_test_id", None)
    if not run_test_id:
        return []
    return runnable_eval_config_ids(run_test_id)


def _dispatch_evaluations_once(
    call_execution: CallExecution,
    eval_config_ids: list[str] | None = None,
    *,
    expected_reset: str | None = None,
) -> bool:
    from simulate.services.harness_workers import current_reset_token

    now = timezone.now()
    claimed_reset = ""

    def _claim(metadata: dict) -> bool:
        nonlocal claimed_reset
        if metadata.get("eval_started"):
            return False
        claimed_reset = (
            current_reset_token(call_execution.id)
            if expected_reset is None
            else expected_reset
        )
        metadata["eval_started"] = True
        if eval_config_ids is not None:
            stamp_eval_queued(metadata, eval_config_ids, now=now)
        return True

    # The latch and the dispatch stamps are one locked write, so a redelivered
    # result holding an older copy of the row cannot dispatch a second job,
    # and the scoring clock starts from this dispatch.
    call_metadata = locked_call_metadata_update(
        call_execution.id, _claim, expected_reset=expected_reset
    )
    if call_metadata is None:
        return False
    call_execution.call_metadata = call_metadata
    run_test = getattr(
        getattr(call_execution, "test_execution", None), "run_test", None
    )
    org_id = getattr(run_test, "organization_id", None)
    if not org_id:
        try:
            org_id = (
                CallExecution.objects.filter(id=call_execution.id)
                .values_list("test_execution__run_test__organization_id", flat=True)
                .first()
            )
        except Exception:  # noqa: BLE001 - best-effort lookup for synthetic test objects
            org_id = None
    try:
        from simulate.services.eval_grading_fairness import (
            dispatch_eval_grading_with_fairness,
        )

        outcome = dispatch_eval_grading_with_fairness(
            str(call_execution.id),
            org_id=str(org_id) if org_id else None,
            eval_config_ids=eval_config_ids,
            skip_existing=False,
            expected_reset=claimed_reset,
            dispatch_fn=lambda cid, eval_config_ids=None, skip_existing=False, expected_reset=None: (
                _run_simulate_evaluations_task.apply_async(
                    args=(str(cid), eval_config_ids),
                    kwargs={"expected_reset": expected_reset},
                )
            ),
        )
        if not outcome["admitted"]:
            logger.info(
                "livekit_eval_dispatch_deferred",
                call_execution_id=str(call_execution.id),
                organization_id=str(org_id) if org_id else None,
                reason=outcome["reason"],
            )
        return True
    except Exception as dispatch_error:
        logger.exception(
            "livekit_eval_dispatch_failed",
            call_execution_id=str(call_execution.id),
        )
        error_text = str(dispatch_error)

        def _release(metadata: dict) -> None:
            metadata["eval_started"] = False
            metadata["eval_dispatch_failed"] = error_text

        # Locked too: a CSAT state or stamp written while the broker timed out
        # must survive this write, and a rerun reset must not be overwritten.
        released = locked_call_metadata_update(
            call_execution.id, _release, expected_reset=claimed_reset
        )
        if released is not None:
            call_execution.call_metadata = released
        return False


def store_alk_visual_evidence(
    call_execution: Any,
    *,
    surface: str = "browser",
    works_by: str | None = None,
    video_url: str | None = None,
    timeline: Mapping[str, Any] | list[dict[str, Any]] | None = None,
    screenshots: list[dict[str, Any]] | None = None,
    cua_guards: Mapping[str, Any] | None = None,
    site_changes: list[dict[str, Any]] | None = None,
    viewport: Mapping[str, Any] | None = None,
    allowed_sites: list[str] | None = None,
) -> dict[str, Any]:
    """Persist ALK Browser/Desktop visual artifacts onto ``call_execution.call_metadata``."""
    stored: dict[str, Any] = {}

    def _mutate(metadata: dict[str, Any]) -> None:
        existing = dict(metadata.get("alk_visual_artifacts") or {})
        existing["surface"] = surface
        if works_by is not None:
            existing["works_by"] = works_by
        if video_url is not None:
            existing["video_url"] = video_url
        if timeline is not None:
            existing["timeline"] = timeline
        if screenshots is not None:
            existing["screenshots"] = list(screenshots)
        if cua_guards is not None:
            existing["cua_guards"] = dict(cua_guards)
        if site_changes is not None:
            existing["site_changes"] = list(site_changes)
        if viewport is not None:
            existing["viewport"] = dict(viewport)
        if allowed_sites is not None:
            existing["allowed_sites"] = list(allowed_sites)
        metadata["alk_visual_artifacts"] = existing
        stored.clear()
        stored.update(existing)

    locked_call_metadata_update(call_execution.id, _mutate)
    return stored
