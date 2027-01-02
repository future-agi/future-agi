"""Read-only per-trial live evidence selector (live turns pre-receipt, authoritative receipt post-receipt)."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, TypedDict, cast
from urllib.parse import urlsplit

from django.core.exceptions import ObjectDoesNotExist
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.constants.live_view import (
    TERMINAL_LIVE_RUN_STATUSES,
    LiveRunStatus,
    LiveToolCallStatus,
    LiveTrialEvalKind,
    LiveTrialState,
    LiveTrialSubGoalResult,
    LiveTurnRole,
    LiveViewEventType,
)
from simulate.models import (
    CallExecution,
    CallTranscript,
    ChatMessageModel,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.hosted_harness import HostedHarnessEvent
from simulate.selectors.call_transcripts import with_speakers
from simulate.selectors.live_run import (
    LiveRunAgent,
    _extract_persona_label,
    _is_current_receipt,
    _latest_attempt,
    _project_from_receipt,
    _project_without_receipt,
    _related_harness_job,
    _resolve_agent,
    _TrialEventState,
    derive_live_run_status,
)
from simulate.services.alk_simulate_ingestion import (
    _HARNESS_EVAL_NAMESPACE,
)
from simulate.services.harness_eval_suggestions import is_required
from simulate.services.hosted_harness_ingestion import (
    UNVERIFIED_KEY,
    WORLD_ACTIONS_KEY,
    graded_call_receipt,
    graded_receipt,
    sub_goal_result,
)
from simulate.services.hosted_harness_read_scrub import (
    ReadScrubContext,
    resolve_job_read_scrub_context,
    scrub_text_for_read,
    scrub_value_for_read,
)
from simulate.services.live_listen import (
    LiveTrialListenPayload,
)
from simulate.services.live_listen import (
    resolve_trial_listen as resolve_live_trial_listen,
)
from simulate.services.run_results_v3 import eval_rows
from simulate.services.run_results_v3_scoring import EvalScoringSpec
from simulate.services.scoring_status import (
    EVAL_STATUSES,
    CallScoring,
    ScoringInput,
    derive_call_scoring,
    normalize_eval_entry,
    scoring_input_from_call,
)
from simulate.types import worker_subject_id
from simulate.utils.eval_summary import iter_live_eval_outputs
from simulate.utils.speaker_roles import SpeakerRoleResolver
from simulate.utils.stored_transcript_roles import get_displayable_transcript_roles

_MAX_SCENARIO_KEY_LENGTH = 255
_MAX_PARTICIPANT_LENGTH = 120
_MAX_TURN_TEXT_LENGTH = 4000
_MAX_TOOL_CALLS_PER_TURN = 100
_MAX_TOOL_CALL_ID_LENGTH = 128
_MAX_TOOL_CALL_NAME_LENGTH = 255
_MAX_TOOL_PREVIEW_LENGTH = 500
_MAX_NAME_LENGTH = 255
_MAX_SNAPSHOT_RELOADS = 2

_TRIAL_LIVE_EVENT_TYPES: tuple[str, ...] = (
    LiveViewEventType.SCENARIO_STARTED.value,
    LiveViewEventType.SCENARIO_RETRIED.value,
    LiveViewEventType.CALL_CONNECTED.value,
    LiveViewEventType.SCENARIO_TURN.value,
    LiveViewEventType.SCENARIO_GRADING.value,
)
_CLASSIC_FINAL_CALL_STATUSES: frozenset[str] = frozenset(
    {
        CallExecution.CallStatus.COMPLETED.value,
        CallExecution.CallStatus.FAILED.value,
        CallExecution.CallStatus.CANCELLED.value,
    }
)
_LIVE_TURN_ROLE_VALUES: frozenset[str] = frozenset(LiveTurnRole.values)
_LIVE_TOOL_CALL_STATUS_VALUES: frozenset[str] = frozenset(LiveToolCallStatus.values)
_EVAL_STATUS_VALUES: frozenset[str] = frozenset(EVAL_STATUSES)
_DISPLAYABLE_TRANSCRIPT_ROLES: frozenset[str] = frozenset(
    (*get_displayable_transcript_roles(), CallTranscript.SpeakerRole.UNKNOWN.value)
)
_SUB_GOAL_RESULT_MAP: dict[str, LiveTrialSubGoalResult] = {
    "pass": LiveTrialSubGoalResult.PASSED,
    "passed": LiveTrialSubGoalResult.PASSED,
    "fail": LiveTrialSubGoalResult.FAILED,
    "failed": LiveTrialSubGoalResult.FAILED,
    "not_applicable": LiveTrialSubGoalResult.NOT_APPLICABLE,
    "inconclusive": LiveTrialSubGoalResult.INCONCLUSIVE,
    "unmeasured": LiveTrialSubGoalResult.UNMEASURED,
    "pending": LiveTrialSubGoalResult.PENDING,
}
_HTTP_URL_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_AGENT_ACTOR_ID = "agent"

LiveTurnHandoff = TypedDict("LiveTurnHandoff", {"from": str, "to": str})


class LiveTurnToolCall(TypedDict):
    id: str
    name: str
    status: str
    latency_ms: int | None
    args_preview: str
    result_preview: str


class LiveScenarioTurn(TypedDict):
    scenario_key: str
    turn: int
    role: str
    participant: str
    start_ms: int
    end_ms: int | None
    text: str
    truncated: bool
    interrupted: bool
    tool_calls: list[LiveTurnToolCall]
    handoff: LiveTurnHandoff | None


class LiveTrialSubGoal(TypedDict):
    name: str
    passed: bool | None
    result: str
    reason: str | None
    judged: bool


class LiveTrialEval(TypedDict):
    id: str
    name: str
    kind: str
    score: float | None
    passed: bool | None
    reason: str | None
    status: str
    required: bool


class LiveTrialRecording(TypedDict):
    combined_url: str | None
    stereo_url: str | None
    customer_url: str | None
    assistant_url: str | None
    duration_ms: int | None


LiveTrialListen = LiveTrialListenPayload


class LiveTrialEvidence(TypedDict):
    turns: list[LiveScenarioTurn]
    subgoals: list[LiveTrialSubGoal]
    evals: list[LiveTrialEval]
    recording: LiveTrialRecording | None
    listen: LiveTrialListen
    final: bool


@contextmanager
def consistent_live_trial_read() -> Iterator[None]:
    """Read trial, receipt, and transcript rows from one repeatable-read DB snapshot."""
    if connection.vendor == "postgresql" and not connection.in_atomic_block:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
            yield
        return
    yield


def scoped_live_trial_call(
    *,
    execution: TestExecution,
    call_execution_id: uuid.UUID | str,
) -> CallExecution | None:
    """Load one CallExecution guaranteed to belong to the scoped TestExecution."""
    return cast(
        CallExecution | None,
        CallExecution.no_workspace_objects.select_related(
            "scenario",
            "hosted_harness_execution",
            "hosted_harness_execution__source_scenario",
            "hosted_registration",
        )
        .filter(
            id=call_execution_id,
            test_execution_id=execution.id,
            deleted=False,
        )
        .first(),
    )


def resolve_trial_listen(
    *,
    execution: TestExecution,
    job: HostedHarnessJob | None,
    call_execution: CallExecution,
    scenario_key: str,
    trial_state: LiveTrialState,
    connected: bool,
    is_final: bool,
    run_status: LiveRunStatus,
    agent: LiveRunAgent,
    user_id: uuid.UUID | int | str | None = None,
) -> LiveTrialListen:
    """Resolve member-only live audio listen availability and capability/token handle."""
    del (
        connected
    )  # Listen availability is governed by active running state + monitor cache.
    trial_is_running = (
        not is_final
        and trial_state == LiveTrialState.RUNNING
        and run_status not in TERMINAL_LIVE_RUN_STATUSES
    )
    return resolve_live_trial_listen(
        job,
        call_execution,
        execution,
        trial_is_running=trial_is_running,
        scenario_key=scenario_key,
        agent=agent,
        trial_state=trial_state,
        user_id=user_id,
    )


def get_live_trial_evidence(
    execution: TestExecution,
    call_execution: CallExecution,
    *,
    user_id: uuid.UUID | int | str | None = None,
) -> LiveTrialEvidence:
    """Build strictly read-only live or receipt-authoritative evidence for one trial."""
    with consistent_live_trial_read():
        return _build_live_trial_evidence(
            execution,
            call_execution,
            user_id=user_id,
        )


def _build_live_trial_evidence(
    execution: TestExecution,
    call_execution: CallExecution,
    *,
    user_id: uuid.UUID | int | str | None = None,
) -> LiveTrialEvidence:
    job = _related_harness_job(execution)
    (
        job,
        call_execution,
        call_metadata,
        harness_execution,
        registration,
        scenario_key,
        receipt,
    ) = _load_consistent_trial_and_receipt(
        execution=execution,
        job=job,
        call_execution=call_execution,
    )
    attempt = _latest_attempt(job) if job is not None else None
    scrub_ctx = (
        resolve_job_read_scrub_context(
            job,
            attempt_id=attempt.id if attempt is not None else None,
            has_attempt=attempt is not None,
        )
        if job is not None
        else None
    )
    authored_persona = (
        harness_execution.source_scenario.persona
        if harness_execution is not None
        else (registration.persona if registration is not None else None)
    )
    persona_label = _extract_persona_label(authored_persona, call_execution)

    is_final = (
        receipt is not None
        if job is not None
        else call_execution.status in _CLASSIC_FINAL_CALL_STATUSES
    )
    run_status = derive_live_run_status(execution, job)
    is_terminal_run = run_status in TERMINAL_LIVE_RUN_STATUSES

    eval_configs = _load_eval_configs(execution)
    eval_specs: dict[str, EvalScoringSpec] = {}
    has_stale_prior_receipt = (
        job is not None
        and not is_final
        and bool(call_metadata.get("hosted_harness_receipt"))
    )
    planned_metadata = {} if has_stale_prior_receipt else call_metadata
    planned_subgoals = _resolve_planned_subgoals(
        job=job,
        call_execution=call_execution,
        call_metadata=planned_metadata,
        harness_execution=harness_execution,
        registration=registration,
    )
    planned_evals = _resolve_planned_harness_evals(
        job=job,
        call_execution=call_execution,
        call_metadata=planned_metadata,
    )

    if is_final:
        if receipt is not None:
            trial_state, _verdict, _reason, _started_at, _ended_at, _turn_count = (
                _project_from_receipt(
                    receipt=receipt,
                    call_execution=call_execution,
                    call_metadata=call_metadata,
                    trial_events=None,
                    run_status=run_status,
                    job=job,
                    eval_configs=eval_configs,
                    eval_specs=eval_specs,
                )
            )
        else:
            trial_state, _verdict, _reason, _started_at, _ended_at, _turn_count = (
                _project_without_receipt(
                    call_execution=call_execution,
                    trial_events=None,
                    run_status=run_status,
                    is_terminal_run=is_terminal_run,
                    job=None,
                    eval_configs=eval_configs,
                    eval_specs=eval_specs,
                )
            )
        graded_body = _graded_receipt_body(receipt, call_metadata)
        turns = _project_final_turns(
            execution=execution,
            call_execution=call_execution,
            call_metadata=call_metadata,
            receipt=receipt,
            scenario_key=scenario_key,
            persona_label=persona_label,
        )
        subgoals = _project_subgoals(
            graded_body=graded_body,
            call_metadata=call_metadata,
            has_receipt=receipt is not None,
            planned_subgoals=planned_subgoals,
            scrub_ctx=scrub_ctx,
        )
        evals = _project_evals(
            execution=execution,
            call_execution=call_execution,
            call_metadata=call_metadata,
            graded_body=graded_body,
            eval_configs=eval_configs,
            eval_specs=eval_specs,
            run_status=run_status,
            trial_state=trial_state,
            has_receipt=receipt is not None,
            planned_evals=planned_evals,
            include_call_outputs=True,
            scrub_ctx=scrub_ctx,
        )
        recording = _project_recording(
            call_execution=call_execution,
            call_metadata=call_metadata,
            receipt=receipt,
        )
        observed_multi_agent = any(
            turn["role"] == LiveTurnRole.WORKER.value or turn["handoff"] is not None
            for turn in turns
        )
        agent = _resolve_agent(
            execution=execution,
            job=job,
            observed_multi_agent=observed_multi_agent,
        )
        listen = resolve_trial_listen(
            execution=execution,
            job=job,
            call_execution=call_execution,
            scenario_key=scenario_key,
            trial_state=trial_state,
            connected=False,
            is_final=True,
            run_status=run_status,
            agent=agent,
            user_id=user_id,
        )
        return {
            "turns": turns,
            "subgoals": subgoals,
            "evals": evals,
            "recording": recording,
            "listen": listen,
            "final": True,
        }

    turns, trial_events, observed_multi_agent = _project_live_turns(
        attempt=attempt,
        scenario_key=scenario_key,
        scrub_ctx=scrub_ctx,
    )
    trial_state, _verdict, _reason, _started_at, _ended_at, _turn_count = (
        _project_without_receipt(
            call_execution=call_execution,
            trial_events=trial_events,
            run_status=run_status,
            is_terminal_run=is_terminal_run,
            job=job,
            eval_configs=eval_configs,
            eval_specs=eval_specs,
        )
    )
    subgoals = _project_subgoals(
        graded_body={},
        call_metadata=planned_metadata,
        has_receipt=False,
        planned_subgoals=planned_subgoals,
        scrub_ctx=scrub_ctx,
    )
    evals = _project_evals(
        execution=execution,
        call_execution=call_execution,
        call_metadata=planned_metadata,
        graded_body={},
        eval_configs=eval_configs,
        eval_specs=eval_specs,
        run_status=run_status,
        trial_state=trial_state,
        has_receipt=False,
        planned_evals=planned_evals,
        include_call_outputs=job is None,
        scrub_ctx=scrub_ctx,
    )
    agent = _resolve_agent(
        execution=execution,
        job=job,
        observed_multi_agent=observed_multi_agent,
    )
    listen = resolve_trial_listen(
        execution=execution,
        job=job,
        call_execution=call_execution,
        scenario_key=scenario_key,
        trial_state=trial_state,
        connected=trial_events.connected if trial_events is not None else False,
        is_final=False,
        run_status=run_status,
        agent=agent,
        user_id=user_id,
    )
    return {
        "turns": turns,
        "subgoals": subgoals,
        "evals": evals,
        "recording": None,
        "listen": listen,
        "final": False,
    }


def _load_consistent_trial_and_receipt(
    *,
    execution: TestExecution,
    job: HostedHarnessJob | None,
    call_execution: CallExecution,
) -> tuple[
    HostedHarnessJob | None,
    CallExecution,
    Mapping[str, Any],
    HostedHarnessExecution | None,
    HostedHarnessScenario | None,
    str,
    HostedHarnessReceipt | None,
]:
    """Ensure CallExecution metadata/fields match the receipt even across concurrent ingestion."""
    current_job = job
    current_call = call_execution
    for attempt_index in range(_MAX_SNAPSHOT_RELOADS):
        call_metadata = _as_mapping(current_call.call_metadata)
        harness_execution, registration = _resolve_trial_allocations(
            current_call, current_job
        )
        scenario_key = _resolve_scenario_key(
            call_execution=current_call,
            call_metadata=call_metadata,
            harness_execution=harness_execution,
            registration=registration,
        )
        receipt = (
            _load_current_trial_receipt(
                job=current_job,
                harness_execution=harness_execution,
                registration=registration,
                scenario_key=scenario_key,
            )
            if current_job is not None
            else None
        )
        if (
            receipt is None
            or not _call_is_stale_for_receipt(current_call, call_metadata, receipt)
            or attempt_index + 1 >= _MAX_SNAPSHOT_RELOADS
        ):
            return (
                current_job,
                current_call,
                call_metadata,
                harness_execution,
                registration,
                scenario_key,
                receipt,
            )

        reloaded_call = scoped_live_trial_call(
            execution=execution,
            call_execution_id=current_call.id,
        )
        if reloaded_call is None:
            return (
                current_job,
                current_call,
                call_metadata,
                harness_execution,
                registration,
                scenario_key,
                receipt,
            )
        current_call = reloaded_call
        if current_job is not None:
            reloaded_job = (
                HostedHarnessJob.no_workspace_objects.select_related(
                    "environment",
                    "agent_version",
                    "environment_version",
                    "suite_version",
                    "environment__environment_version",
                )
                .filter(id=current_job.id)
                .first()
            )
            if reloaded_job is not None:
                current_job = reloaded_job

    call_metadata = _as_mapping(current_call.call_metadata)
    harness_execution, registration = _resolve_trial_allocations(
        current_call, current_job
    )
    scenario_key = _resolve_scenario_key(
        call_execution=current_call,
        call_metadata=call_metadata,
        harness_execution=harness_execution,
        registration=registration,
    )
    return (
        current_job,
        current_call,
        call_metadata,
        harness_execution,
        registration,
        scenario_key,
        None,
    )


def _call_is_stale_for_receipt(
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt,
) -> bool:
    if not _metadata_matches_receipt(call_metadata, receipt):
        return True
    if (
        call_execution.updated_at is not None
        and receipt.updated_at is not None
        and call_execution.updated_at < receipt.updated_at
    ):
        return True
    return False


def _metadata_matches_receipt(
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt,
) -> bool:
    stored_receipt = _as_mapping(call_metadata.get("hosted_harness_receipt"))
    stored_digest = stored_receipt.get("digest")
    receipt_digest = receipt.digest
    if isinstance(receipt_digest, str) and receipt_digest:
        return stored_digest == receipt_digest
    return True


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _resolve_trial_allocations(
    call_execution: CallExecution,
    job: HostedHarnessJob | None,
) -> tuple[HostedHarnessExecution | None, HostedHarnessScenario | None]:
    if job is None:
        return None, None
    harness_execution: HostedHarnessExecution | None = None
    try:
        candidate_execution = call_execution.hosted_harness_execution
    except ObjectDoesNotExist:
        candidate_execution = None
    if candidate_execution is not None and candidate_execution.job_id == job.id:
        harness_execution = candidate_execution

    registration: HostedHarnessScenario | None = None
    try:
        candidate_registration = call_execution.hosted_registration
    except ObjectDoesNotExist:
        candidate_registration = None
    if candidate_registration is not None and candidate_registration.job_id == job.id:
        registration = candidate_registration

    return harness_execution, registration


def _resolve_scenario_key(
    *,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    harness_execution: HostedHarnessExecution | None,
    registration: HostedHarnessScenario | None,
) -> str:
    if harness_execution is not None and harness_execution.execution_key:
        return str(harness_execution.execution_key)[:_MAX_SCENARIO_KEY_LENGTH]
    if registration is not None and registration.scenario_key:
        return str(registration.scenario_key)[:_MAX_SCENARIO_KEY_LENGTH]
    metadata_key = call_metadata.get("harness_scenario_key")
    if isinstance(metadata_key, str) and metadata_key.strip():
        return metadata_key.strip()[:_MAX_SCENARIO_KEY_LENGTH]
    return str(call_execution.id)[:_MAX_SCENARIO_KEY_LENGTH]


def _load_current_trial_receipt(
    *,
    job: HostedHarnessJob,
    harness_execution: HostedHarnessExecution | None,
    registration: HostedHarnessScenario | None,
    scenario_key: str,
) -> HostedHarnessReceipt | None:
    receipt: HostedHarnessReceipt | None = None
    if harness_execution is not None:
        receipt = (
            HostedHarnessReceipt.no_workspace_objects.filter(
                job_id=job.id,
                execution_id=harness_execution.id,
            )
            .only(
                "id",
                "execution_id",
                "scenario_id",
                "attempt_number",
                "digest",
                "status",
                "body",
                "created_at",
                "updated_at",
            )
            .order_by("-attempt_number", "-created_at", "-id")
            .first()
        )
    elif registration is not None:
        receipt = (
            HostedHarnessReceipt.no_workspace_objects.filter(
                job_id=job.id,
                execution_id__isnull=True,
                scenario_id=registration.id,
            )
            .only(
                "id",
                "execution_id",
                "scenario_id",
                "attempt_number",
                "digest",
                "status",
                "body",
                "created_at",
                "updated_at",
            )
            .order_by("-attempt_number", "-created_at", "-id")
            .first()
        )
    if receipt is None:
        return None
    if not _is_current_receipt(job, receipt, scenario_key):
        return None
    return receipt


def _project_live_turns(
    *,
    attempt: HostedHarnessAttempt | None,
    scenario_key: str,
    scrub_ctx: ReadScrubContext | None,
) -> tuple[list[LiveScenarioTurn], _TrialEventState | None, bool]:
    if attempt is None:
        return [], None, False

    event_rows = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt_id=attempt.id,
            live_seq__isnull=False,
            accepted=True,
            event_type__in=_TRIAL_LIVE_EVENT_TYPES,
        )
        .annotate(_payload_scenario_key=KeyTextTransform("scenario_key", "payload"))
        .filter(_payload_scenario_key=scenario_key)
        .order_by("live_seq", "sequence")
        .values_list("event_type", "emitted_at", "payload")
    )
    if not event_rows:
        return [], None, False

    trial_events = _TrialEventState()
    turns_by_index: dict[int, LiveScenarioTurn] = {}
    observed_multi_agent = False

    for event_type, emitted_at, payload in event_rows:
        if not isinstance(payload, Mapping):
            continue
        if event_type == LiveViewEventType.SCENARIO_STARTED.value:
            trial_events.started = True
            trial_events.grading = False
            if trial_events.started_at is None:
                trial_events.started_at = emitted_at
        elif event_type == LiveViewEventType.SCENARIO_RETRIED.value:
            trial_events.started = True
            trial_events.connected = False
            trial_events.grading = False
            trial_events.turn_indices.clear()
            trial_events.fallback_turn_count = 0
            turns_by_index.clear()
        elif event_type == LiveViewEventType.CALL_CONNECTED.value:
            trial_events.started = True
            trial_events.connected = True
            if trial_events.started_at is None:
                trial_events.started_at = emitted_at
        elif event_type == LiveViewEventType.SCENARIO_GRADING.value:
            trial_events.started = True
            trial_events.grading = True
        elif event_type == LiveViewEventType.SCENARIO_TURN.value:
            trial_events.started = True
            if trial_events.started_at is None:
                trial_events.started_at = emitted_at
            # Before the text is cut to length: a cut value no longer matches.
            normalized = _normalize_live_turn(
                scrub_value_for_read(payload, scrub_ctx),
                fallback_scenario_key=scenario_key,
            )
            if normalized is None:
                continue
            turn_index = normalized["turn"]
            trial_events.turn_indices.add(turn_index)
            turns_by_index[turn_index] = normalized
            if (
                normalized["role"] == LiveTurnRole.WORKER.value
                or normalized["handoff"] is not None
            ):
                observed_multi_agent = True

    ordered_turns = [turns_by_index[index] for index in sorted(turns_by_index)]
    return ordered_turns, trial_events, observed_multi_agent


def _normalize_live_turn(
    payload: Mapping[str, Any],
    *,
    fallback_scenario_key: str,
) -> LiveScenarioTurn | None:
    turn_index = _non_negative_int(payload.get("turn"))
    if turn_index is None:
        return None
    raw_scenario_key = payload.get("scenario_key")
    scenario_key = (
        raw_scenario_key.strip()[:_MAX_SCENARIO_KEY_LENGTH]
        if isinstance(raw_scenario_key, str) and raw_scenario_key.strip()
        else fallback_scenario_key
    )
    role = _normalize_turn_role(payload.get("role"))
    raw_participant = payload.get("participant")
    participant = (
        raw_participant[:_MAX_PARTICIPANT_LENGTH]
        if isinstance(raw_participant, str)
        else ""
    )
    start_ms = _non_negative_int(payload.get("start_ms"))
    resolved_start_ms = start_ms if start_ms is not None else 0
    end_ms = _non_negative_int(payload.get("end_ms"))

    raw_text = payload.get("text")
    full_text = raw_text if isinstance(raw_text, str) else ""
    text_was_clipped = len(full_text) > _MAX_TURN_TEXT_LENGTH
    text = full_text[:_MAX_TURN_TEXT_LENGTH]

    tool_calls, preview_was_clipped = _normalize_tool_calls(payload.get("tool_calls"))
    truncated = (
        bool(payload.get("truncated", False)) or text_was_clipped or preview_was_clipped
    )
    interrupted = bool(payload.get("interrupted", False))
    handoff = _normalize_handoff(payload.get("handoff"))

    return {
        "scenario_key": scenario_key,
        "turn": turn_index,
        "role": role,
        "participant": participant,
        "start_ms": resolved_start_ms,
        "end_ms": end_ms,
        "text": text,
        "truncated": truncated,
        "interrupted": interrupted,
        "tool_calls": tool_calls,
        "handoff": handoff,
    }


def _normalize_turn_role(raw_role: Any) -> str:
    if isinstance(raw_role, str):
        lowered = raw_role.strip().lower()
        if lowered in _LIVE_TURN_ROLE_VALUES:
            return lowered
        if lowered in {"user", "customer", "human", "actor", "task"}:
            return LiveTurnRole.CALLER.value
        if lowered in {"assistant", "bot", "agent"}:
            return LiveTurnRole.AGENT.value
    return LiveTurnRole.SYSTEM.value


def _normalize_tool_calls(
    raw_tool_calls: Any,
) -> tuple[list[LiveTurnToolCall], bool]:
    if not isinstance(raw_tool_calls, Sequence) or isinstance(
        raw_tool_calls, (str, bytes)
    ):
        return [], False
    normalized: list[LiveTurnToolCall] = []
    any_clipped = False
    for index, raw_call in enumerate(raw_tool_calls[:_MAX_TOOL_CALLS_PER_TURN]):
        if not isinstance(raw_call, Mapping):
            continue
        tool_call, clipped = _normalize_single_tool_call(raw_call, index=index)
        normalized.append(tool_call)
        if clipped:
            any_clipped = True
    return normalized, any_clipped


def _normalize_single_tool_call(
    raw_call: Mapping[str, Any],
    *,
    index: int,
    id_prefix: str = "tool",
) -> tuple[LiveTurnToolCall, bool]:
    raw_id = (
        raw_call.get("id")
        or raw_call.get("call_id")
        or raw_call.get("action_id")
        or f"{id_prefix}-{index}"
    )
    tool_id = str(raw_id).strip()[:_MAX_TOOL_CALL_ID_LENGTH] or f"{id_prefix}-{index}"
    raw_name = (
        raw_call.get("name")
        or raw_call.get("tool")
        or raw_call.get("action")
        or raw_call.get("function")
        or "tool"
    )
    tool_name = str(raw_name).strip()[:_MAX_TOOL_CALL_NAME_LENGTH] or "tool"
    status = _normalize_tool_call_status(raw_call)
    latency_ms = _non_negative_int(
        raw_call.get("latency_ms")
        if raw_call.get("latency_ms") is not None
        else raw_call.get("duration_ms")
    )
    raw_args = (
        raw_call["args_preview"]
        if "args_preview" in raw_call
        else (
            raw_call.get("arguments")
            if raw_call.get("arguments") is not None
            else raw_call.get("args")
        )
    )
    raw_result = (
        raw_call["result_preview"]
        if "result_preview" in raw_call
        else (
            raw_call.get("result")
            if raw_call.get("result") is not None
            else (
                raw_call.get("output")
                if raw_call.get("output") is not None
                else (
                    raw_call.get("error")
                    if raw_call.get("error") is not None
                    else raw_call.get("refusal_code")
                )
            )
        )
    )
    args_preview, args_clipped = _preview_string(raw_args)
    result_preview, result_clipped = _preview_string(raw_result)
    return (
        {
            "id": tool_id,
            "name": tool_name,
            "status": status,
            "latency_ms": latency_ms,
            "args_preview": args_preview,
            "result_preview": result_preview,
        },
        args_clipped or result_clipped,
    )


def _normalize_tool_call_status(raw_call: Mapping[str, Any]) -> str:
    raw_status = raw_call.get("status")
    if isinstance(raw_status, str):
        lowered = raw_status.strip().lower()
        if lowered in _LIVE_TOOL_CALL_STATUS_VALUES:
            return lowered
        if lowered in {"failed", "faulted", "refused", "timeout", "timed_out"}:
            return LiveToolCallStatus.ERROR.value
        if lowered in {"succeeded", "completed", "committed", "success"}:
            return LiveToolCallStatus.OK.value
    if (
        raw_call.get("error")
        or raw_call.get("ok") is False
        or raw_call.get("refused") is True
        or raw_call.get("refusal_code")
    ):
        return LiveToolCallStatus.ERROR.value
    outcome = str(raw_call.get("outcome") or "").strip().lower()
    if outcome in {"failed", "faulted", "refused", "error"}:
        return LiveToolCallStatus.ERROR.value
    return LiveToolCallStatus.OK.value


def _preview_string(value: Any) -> tuple[str, bool]:
    if value is None:
        return "", False
    if isinstance(value, str):
        rendered = value
    else:
        try:
            rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            rendered = str(value)
    if len(rendered) > _MAX_TOOL_PREVIEW_LENGTH:
        return rendered[:_MAX_TOOL_PREVIEW_LENGTH], True
    return rendered, False


def _normalize_handoff(raw_handoff: Any) -> LiveTurnHandoff | None:
    if not isinstance(raw_handoff, Mapping):
        return None
    raw_from = raw_handoff.get("from")
    raw_to = raw_handoff.get("to")
    if not isinstance(raw_from, str) or not isinstance(raw_to, str):
        return None
    from_participant = raw_from.strip()[:_MAX_PARTICIPANT_LENGTH]
    to_participant = raw_to.strip()[:_MAX_PARTICIPANT_LENGTH]
    if not from_participant or not to_participant:
        return None
    return {"from": from_participant, "to": to_participant}


def _receipt_transcript_hashes(
    call_payload: Mapping[str, Any],
    call_metadata: Mapping[str, Any],
) -> set[str]:
    hashes: set[str] = set()
    raw_transcript = call_payload.get("transcript_artifact")
    if isinstance(raw_transcript, str) and raw_transcript.strip():
        hashes.add(raw_transcript.strip().removeprefix("sha256:"))
    raw_recovered = call_metadata.get("hosted_harness_recovered_artifact_ids")
    if isinstance(raw_recovered, list):
        for artifact_id in raw_recovered:
            if isinstance(artifact_id, str) and artifact_id.strip():
                hashes.add(artifact_id.strip().removeprefix("sha256:"))
    return hashes


def _receipt_has_transcript_provenance(
    *,
    call_payload: Mapping[str, Any],
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt,
) -> bool:
    """Verify persisted transcript/chat rows were ingested for this receipt or its recovered spool."""
    if not _metadata_matches_receipt(call_metadata, receipt):
        return False
    allowed_hashes = _receipt_transcript_hashes(call_payload, call_metadata)
    if not allowed_hashes:
        return False
    hosted_artifacts = _as_mapping(call_metadata.get("hosted_harness_artifacts"))
    transcript_artifact = hosted_artifacts.get("transcript")
    if not isinstance(transcript_artifact, Mapping):
        return False
    raw_sha = transcript_artifact.get("sha256")
    if not isinstance(raw_sha, str) or not raw_sha.strip():
        return False
    return raw_sha.strip().removeprefix("sha256:") in allowed_hashes


def _receipt_has_tool_trace_provenance(
    *,
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt,
) -> bool:
    """Verify recorded tool_trace calls belong to this receipt's attempt or recovered spool."""
    if not _metadata_matches_receipt(call_metadata, receipt):
        return False
    hosted_artifacts = _as_mapping(call_metadata.get("hosted_harness_artifacts"))
    tool_trace_artifact = hosted_artifacts.get("tool_trace")
    if not isinstance(tool_trace_artifact, Mapping):
        return False
    raw_sha = tool_trace_artifact.get("sha256")
    if not isinstance(raw_sha, str) or not raw_sha.strip():
        return False
    trace_sha = raw_sha.strip().removeprefix("sha256:")
    recorded_attempt_id = tool_trace_artifact.get("attempt_id")
    if isinstance(recorded_attempt_id, str) and recorded_attempt_id.strip():
        return recorded_attempt_id.strip() == str(receipt.attempt_id)
    raw_recovered = call_metadata.get("hosted_harness_recovered_artifact_ids")
    if isinstance(raw_recovered, list):
        recovered_hashes = {
            item.strip().removeprefix("sha256:")
            for item in raw_recovered
            if isinstance(item, str) and item.strip()
        }
        if trace_sha in recovered_hashes:
            return True
    return receipt.attempt_number == 1


def _project_final_turns(
    *,
    execution: TestExecution,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt | None,
    scenario_key: str,
    persona_label: str | None,
) -> list[LiveScenarioTurn]:
    has_transcript_provenance = True
    has_tool_trace_provenance = True
    if receipt is not None:
        receipt_body = _as_mapping(receipt.body)
        call_payload = receipt_body.get("call")
        if not isinstance(call_payload, Mapping):
            return []
        if not _metadata_matches_receipt(call_metadata, receipt):
            return []
        has_transcript_provenance = _receipt_has_transcript_provenance(
            call_payload=call_payload,
            call_metadata=call_metadata,
            receipt=receipt,
        )
        has_tool_trace_provenance = _receipt_has_tool_trace_provenance(
            call_metadata=call_metadata,
            receipt=receipt,
        )

    agent_label = _agent_participant_label(execution)
    caller_label = (persona_label or "Caller")[:_MAX_PARTICIPANT_LENGTH]
    is_hosted_call = receipt is not None or "hosted_harness_receipt" in call_metadata

    turns: list[LiveScenarioTurn] = []
    turn_actor_ids: list[str | None] = []
    if has_transcript_provenance:
        if call_execution.simulation_call_type == CallExecution.SimulationCallType.TEXT:
            turns, turn_actor_ids = _turns_from_chat_messages(
                call_execution=call_execution,
                scenario_key=scenario_key,
                caller_label=caller_label,
                agent_label=agent_label,
            )
            if not turns:
                turns, turn_actor_ids = _turns_from_call_transcripts(
                    call_execution=call_execution,
                    scenario_key=scenario_key,
                    caller_label=caller_label,
                    agent_label=agent_label,
                    is_hosted_call=is_hosted_call,
                )
        else:
            turns, turn_actor_ids = _turns_from_call_transcripts(
                call_execution=call_execution,
                scenario_key=scenario_key,
                caller_label=caller_label,
                agent_label=agent_label,
                is_hosted_call=is_hosted_call,
            )
            if not turns and receipt is None:
                turns, turn_actor_ids = _turns_from_chat_messages(
                    call_execution=call_execution,
                    scenario_key=scenario_key,
                    caller_label=caller_label,
                    agent_label=agent_label,
                )

    _attach_recorded_tool_calls_and_world_actions(
        turns=turns,
        turn_actor_ids=turn_actor_ids,
        call_execution=call_execution,
        call_metadata=call_metadata,
        scenario_key=scenario_key,
        agent_label=agent_label,
        include_recorded_tool_calls=has_tool_trace_provenance,
        include_world_actions=has_transcript_provenance,
    )
    return turns


def _agent_participant_label(execution: TestExecution) -> str:
    if execution.agent_definition_id and execution.agent_definition is not None:
        name = getattr(execution.agent_definition, "name", None)
        if isinstance(name, str) and name.strip():
            return name.strip()[:_MAX_PARTICIPANT_LENGTH]
    return "Agent"


def _turns_from_call_transcripts(
    *,
    call_execution: CallExecution,
    scenario_key: str,
    caller_label: str,
    agent_label: str,
    is_hosted_call: bool,
) -> tuple[list[LiveScenarioTurn], list[str | None]]:
    rows = list(
        with_speakers(
            CallTranscript.no_workspace_objects.filter(
                call_execution_id=call_execution.id,
                speaker_role__in=_DISPLAYABLE_TRANSCRIPT_ROLES,
            )
        ).order_by("start_time_ms", "id")
    )
    if not rows:
        return [], []

    flip_classic_roles = False
    if not is_hosted_call:
        provider = SpeakerRoleResolver.detect_provider(
            call_execution.provider_call_data
        )
        is_outbound = SpeakerRoleResolver.detect_is_outbound(call_execution)
        flip_classic_roles = SpeakerRoleResolver.is_simulator(
            CallTranscript.SpeakerRole.ASSISTANT.value,
            provider=provider,
            is_outbound=is_outbound,
        )

    turns: list[LiveScenarioTurn] = []
    turn_actor_ids: list[str | None] = []
    for row in rows:
        role, participant = _resolve_transcript_speaker(
            speaker_role=row.speaker_role,
            speaker_name=getattr(row, "speaker_name", "") or "",
            caller_label=caller_label,
            agent_label=agent_label,
            flip_classic_roles=flip_classic_roles,
        )
        raw_actor_id = getattr(row, "actor_id", None)
        actor_id = (
            str(raw_actor_id).strip()
            if isinstance(raw_actor_id, str) and raw_actor_id.strip()
            else None
        )
        start_ms = max(0, int(row.start_time_ms or 0))
        raw_end_ms = row.end_time_ms
        end_ms = (
            max(start_ms, int(raw_end_ms))
            if raw_end_ms is not None and raw_end_ms >= 0
            else None
        )
        full_text = str(row.content or "")
        clipped = len(full_text) > _MAX_TURN_TEXT_LENGTH
        turns.append(
            {
                "scenario_key": scenario_key,
                "turn": len(turns),
                "role": role,
                "participant": participant,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": full_text[:_MAX_TURN_TEXT_LENGTH],
                "truncated": clipped,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            }
        )
        turn_actor_ids.append(actor_id)
    return turns, turn_actor_ids


def _resolve_transcript_speaker(
    *,
    speaker_role: str,
    speaker_name: str,
    caller_label: str,
    agent_label: str,
    flip_classic_roles: bool,
) -> tuple[str, str]:
    normalized = str(speaker_role or "").strip().lower()
    if normalized == CallTranscript.SpeakerRole.ACTOR.value:
        return (
            LiveTurnRole.CALLER.value,
            (speaker_name.strip() or caller_label)[:_MAX_PARTICIPANT_LENGTH],
        )
    if normalized == CallTranscript.SpeakerRole.TASK.value:
        return LiveTurnRole.CALLER.value, "Task"
    if normalized == CallTranscript.SpeakerRole.USER.value:
        if flip_classic_roles:
            return LiveTurnRole.AGENT.value, agent_label
        return LiveTurnRole.CALLER.value, caller_label
    if normalized == CallTranscript.SpeakerRole.ASSISTANT.value:
        if flip_classic_roles:
            return LiveTurnRole.CALLER.value, caller_label
        return LiveTurnRole.AGENT.value, agent_label
    return LiveTurnRole.SYSTEM.value, "System"


def _turns_from_chat_messages(
    *,
    call_execution: CallExecution,
    scenario_key: str,
    caller_label: str,
    agent_label: str,
) -> tuple[list[LiveScenarioTurn], list[str | None]]:
    rows = list(
        ChatMessageModel.no_workspace_objects.filter(
            call_execution_id=call_execution.id
        ).order_by("created_at", "id")
    )
    if not rows:
        return [], []

    base_started_at = call_execution.started_at or rows[0].created_at
    turns: list[LiveScenarioTurn] = []
    turn_actor_ids: list[str | None] = []

    for row in rows:
        row_start_ms = _offset_ms(base_started_at, row.created_at)
        row_tool_calls, row_tc_clipped = _normalize_tool_calls(row.tool_calls)
        content_items = row.content if isinstance(row.content, list) else []
        dict_items = [item for item in content_items if isinstance(item, Mapping)]

        if dict_items:
            row_turns_start = len(turns)
            for item in dict_items:
                item_kind = str(item.get("kind") or "").strip().lower()
                item_tool_calls, item_tc_clipped = _normalize_tool_calls(
                    item.get("tool_calls")
                )
                if item_kind in {
                    CallTranscript.SpeakerRole.TOOL_CALLS.value,
                    CallTranscript.SpeakerRole.TOOL_CALL_RESULT.value,
                }:
                    if item_tool_calls:
                        _append_tool_calls_to_latest_agent(
                            turns, item_tool_calls, clipped=item_tc_clipped
                        )
                    continue
                item_role, participant = _resolve_chat_item_speaker(
                    row_role=row.role,
                    item=item,
                    caller_label=caller_label,
                    agent_label=agent_label,
                )
                raw_actor = item.get("actor")
                actor_id = (
                    str(raw_actor).strip()
                    if isinstance(raw_actor, str) and raw_actor.strip()
                    else None
                )
                raw_item_start = _non_negative_int(item.get("start_time_ms"))
                start_ms = (
                    raw_item_start if raw_item_start is not None else row_start_ms
                )
                full_text = str(item.get("content") or "")
                text_clipped = len(full_text) > _MAX_TURN_TEXT_LENGTH
                turns.append(
                    {
                        "scenario_key": scenario_key,
                        "turn": len(turns),
                        "role": item_role,
                        "participant": participant,
                        "start_ms": start_ms,
                        "end_ms": None,
                        "text": full_text[:_MAX_TURN_TEXT_LENGTH],
                        "truncated": text_clipped or item_tc_clipped,
                        "interrupted": False,
                        "tool_calls": item_tool_calls,
                        "handoff": None,
                    }
                )
                turn_actor_ids.append(actor_id)
            if row_tool_calls:
                if len(turns) > row_turns_start:
                    _merge_tool_calls_onto_turn(
                        turns[-1], row_tool_calls, clipped=row_tc_clipped
                    )
                else:
                    _append_tool_calls_to_latest_agent(
                        turns, row_tool_calls, clipped=row_tc_clipped
                    )
            continue

        fallback_messages = row.messages if isinstance(row.messages, list) else []
        full_text = "\n".join(
            str(part) for part in fallback_messages if part is not None
        )
        if not full_text and not row_tool_calls:
            continue
        role, participant = _resolve_chat_row_speaker(
            row_role=row.role,
            caller_label=caller_label,
            agent_label=agent_label,
        )
        text_clipped = len(full_text) > _MAX_TURN_TEXT_LENGTH
        turns.append(
            {
                "scenario_key": scenario_key,
                "turn": len(turns),
                "role": role,
                "participant": participant,
                "start_ms": row_start_ms,
                "end_ms": None,
                "text": full_text[:_MAX_TURN_TEXT_LENGTH],
                "truncated": text_clipped or row_tc_clipped,
                "interrupted": False,
                "tool_calls": row_tool_calls,
                "handoff": None,
            }
        )
        turn_actor_ids.append(None)
    return turns, turn_actor_ids


def _resolve_chat_item_speaker(
    *,
    row_role: str,
    item: Mapping[str, Any],
    caller_label: str,
    agent_label: str,
) -> tuple[str, str]:
    item_role = str(item.get("role") or "").strip().lower()
    if item.get("actor"):
        actor_name = str(item.get("name") or caller_label).strip()
        return LiveTurnRole.CALLER.value, actor_name[:_MAX_PARTICIPANT_LENGTH]
    if item_role == CallTranscript.SpeakerRole.TASK.value:
        return LiveTurnRole.CALLER.value, "Task"
    if item_role == LiveTurnRole.WORKER.value:
        worker_name = str(
            item.get("name") or item.get("participant") or "Worker"
        ).strip()
        return LiveTurnRole.WORKER.value, worker_name[:_MAX_PARTICIPANT_LENGTH]
    if item_role in {"user", "customer", "caller"}:
        return LiveTurnRole.CALLER.value, caller_label
    if item_role in {"assistant", "agent", "bot"}:
        return LiveTurnRole.AGENT.value, agent_label
    if item_role == LiveTurnRole.SYSTEM.value:
        return LiveTurnRole.SYSTEM.value, "System"
    return _resolve_chat_row_speaker(
        row_role=row_role,
        caller_label=caller_label,
        agent_label=agent_label,
    )


def _resolve_chat_row_speaker(
    *,
    row_role: str,
    caller_label: str,
    agent_label: str,
) -> tuple[str, str]:
    if row_role == ChatMessageModel.RoleChoices.USER.value:
        return LiveTurnRole.CALLER.value, caller_label
    if row_role == ChatMessageModel.RoleChoices.ASSISTANT.value:
        return LiveTurnRole.AGENT.value, agent_label
    return LiveTurnRole.SYSTEM.value, "System"


def _split_recorded_agent_and_world_calls(
    provider_data: Any,
    call_metadata: Mapping[str, Any],
    *,
    include_recorded_tool_calls: bool = True,
    include_world_actions: bool = True,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    agent_calls: list[Mapping[str, Any]] = []
    world_actions: list[Mapping[str, Any]] = []

    if include_recorded_tool_calls and isinstance(provider_data, Mapping):
        for payload in provider_data.values():
            if not isinstance(payload, Mapping):
                continue
            tool_calls = payload.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for item in tool_calls:
                if not isinstance(item, Mapping):
                    continue
                if _is_world_actor_entry(item):
                    world_actions.append(item)
                else:
                    agent_calls.append(item)

    if include_world_actions:
        raw_world_actions = call_metadata.get(WORLD_ACTIONS_KEY)
        if isinstance(raw_world_actions, list):
            for item in raw_world_actions:
                if isinstance(item, Mapping):
                    world_actions.append(item)

    return agent_calls, world_actions


def _is_world_actor_entry(entry: Mapping[str, Any]) -> bool:
    actor_id = entry.get("actor_id")
    return (
        isinstance(actor_id, str)
        and bool(actor_id.strip())
        and actor_id.strip().lower() != _AGENT_ACTOR_ID
    )


def _actor_names_from_metadata(call_metadata: Mapping[str, Any]) -> dict[str, str]:
    names: dict[str, str] = {}
    call_actors = call_metadata.get("harness_call_actors")
    if not isinstance(call_actors, Mapping):
        return names
    for list_key, id_key in (
        ("resolved", "id"),
        ("summary", "actor"),
        ("events", "actor"),
    ):
        entries = call_actors.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw_id = entry.get(id_key)
            raw_name = entry.get("name")
            actor_id = raw_id.strip() if isinstance(raw_id, str) else ""
            actor_name = raw_name.strip() if isinstance(raw_name, str) else ""
            if actor_id and actor_name:
                names.setdefault(actor_id, actor_name)
    return names


def _attach_recorded_tool_calls_and_world_actions(
    *,
    turns: list[LiveScenarioTurn],
    turn_actor_ids: list[str | None],
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    scenario_key: str,
    agent_label: str,
    include_recorded_tool_calls: bool = True,
    include_world_actions: bool = True,
) -> None:
    agent_calls, world_actions = _split_recorded_agent_and_world_calls(
        call_execution.provider_call_data,
        call_metadata,
        include_recorded_tool_calls=include_recorded_tool_calls,
        include_world_actions=include_world_actions,
    )
    if not agent_calls and not world_actions:
        return

    existing_positions: dict[str, tuple[int, int]] = {}
    for turn_index, turn in enumerate(turns):
        for tool_index, tool_call in enumerate(turn["tool_calls"]):
            existing_positions[tool_call["id"]] = (turn_index, tool_index)

    agent_indices = [
        index
        for index, turn in enumerate(turns)
        if turn["role"] in {LiveTurnRole.AGENT.value, LiveTurnRole.WORKER.value}
    ]
    unattached_agent_calls: list[tuple[LiveTurnToolCall, bool, int]] = []
    unattached_agent_index_by_id: dict[str, int] = {}

    for index, raw_call in enumerate(agent_calls):
        tool_call, clipped = _normalize_single_tool_call(raw_call, index=index)
        tool_id = tool_call["id"]
        if tool_id in existing_positions:
            turn_index, tool_index = existing_positions[tool_id]
            turns[turn_index]["tool_calls"][tool_index] = _merge_recorded_tool_outcome(
                turns[turn_index]["tool_calls"][tool_index],
                tool_call,
            )
            if clipped:
                turns[turn_index]["truncated"] = True
            continue
        if tool_id in unattached_agent_index_by_id:
            slot = unattached_agent_index_by_id[tool_id]
            prev_call, prev_clipped, prev_start = unattached_agent_calls[slot]
            unattached_agent_calls[slot] = (
                _merge_recorded_tool_outcome(prev_call, tool_call),
                prev_clipped or clipped,
                prev_start,
            )
            continue

        call_start_ms = _non_negative_int(raw_call.get("start_time_ms"))
        if not agent_indices:
            unattached_agent_index_by_id[tool_id] = len(unattached_agent_calls)
            unattached_agent_calls.append((tool_call, clipped, call_start_ms or 0))
            continue

        raw_worker = raw_call.get("worker")
        worker_name = (
            raw_worker.strip()
            if isinstance(raw_worker, str) and raw_worker.strip()
            else None
        )
        target_index = _match_agent_turn_index(
            turns=turns,
            agent_indices=agent_indices,
            call_start_ms=call_start_ms,
            worker_name=worker_name,
        )
        if len(turns[target_index]["tool_calls"]) < _MAX_TOOL_CALLS_PER_TURN:
            new_tool_index = len(turns[target_index]["tool_calls"])
            turns[target_index]["tool_calls"].append(tool_call)
            existing_positions[tool_id] = (target_index, new_tool_index)
        if clipped:
            turns[target_index]["truncated"] = True

    if unattached_agent_calls:
        capped_calls = [
            item[0] for item in unattached_agent_calls[:_MAX_TOOL_CALLS_PER_TURN]
        ]
        any_clipped = any(
            item[1] for item in unattached_agent_calls[:_MAX_TOOL_CALLS_PER_TURN]
        )
        turns.append(
            {
                "scenario_key": scenario_key,
                "turn": len(turns),
                "role": LiveTurnRole.AGENT.value,
                "participant": agent_label,
                "start_ms": unattached_agent_calls[0][2],
                "end_ms": None,
                "text": "",
                "truncated": any_clipped,
                "interrupted": False,
                "tool_calls": capped_calls,
                "handoff": None,
            }
        )
        turn_actor_ids.append(None)

    if world_actions:
        _attach_world_actor_actions(
            turns=turns,
            turn_actor_ids=turn_actor_ids,
            world_actions=world_actions,
            actor_names=_actor_names_from_metadata(call_metadata),
            scenario_key=scenario_key,
        )


def _merge_recorded_tool_outcome(
    existing: LiveTurnToolCall,
    recorded: LiveTurnToolCall,
) -> LiveTurnToolCall:
    if recorded["status"] == LiveToolCallStatus.ERROR.value:
        merged_status = LiveToolCallStatus.ERROR.value
    elif (
        existing["status"] == LiveToolCallStatus.PENDING.value
        or recorded["status"] != LiveToolCallStatus.PENDING.value
    ):
        merged_status = recorded["status"]
    else:
        merged_status = existing["status"]

    merged_name = (
        recorded["name"]
        if existing["name"] == "tool" and recorded["name"] != "tool"
        else existing["name"]
    )
    return {
        "id": existing["id"],
        "name": merged_name,
        "status": merged_status,
        "latency_ms": (
            recorded["latency_ms"]
            if recorded["latency_ms"] is not None
            else existing["latency_ms"]
        ),
        "args_preview": recorded["args_preview"] or existing["args_preview"],
        "result_preview": recorded["result_preview"] or existing["result_preview"],
    }


def _attach_world_actor_actions(
    *,
    turns: list[LiveScenarioTurn],
    turn_actor_ids: list[str | None],
    world_actions: Sequence[Mapping[str, Any]],
    actor_names: Mapping[str, str],
    scenario_key: str,
) -> None:
    new_world_turns: list[LiveScenarioTurn] = []

    for index, raw_action in enumerate(world_actions):
        action_call, clipped = _normalize_single_tool_call(
            raw_action,
            index=index,
            id_prefix="world-action",
        )
        raw_actor_id = str(raw_action.get("actor_id") or "").strip()
        raw_actor_name = str(raw_action.get("actor_name") or "").strip()
        actor_label = (
            raw_actor_name
            or (actor_names.get(raw_actor_id) if raw_actor_id else "")
            or raw_actor_id
            or "World Actor"
        )[:_MAX_PARTICIPANT_LENGTH]
        action_start_ms = _non_negative_int(raw_action.get("start_time_ms"))

        matching_actor_turns = [
            turn_index
            for turn_index, turn in enumerate(turns)
            if turn["role"] == LiveTurnRole.CALLER.value
            and raw_actor_id
            and turn_actor_ids[turn_index] == raw_actor_id
        ]
        if matching_actor_turns:
            target_index = _match_turn_index_by_time(
                turns=turns,
                candidate_indices=matching_actor_turns,
                start_ms=action_start_ms,
            )
            _merge_tool_calls_onto_turn(
                turns[target_index],
                [action_call],
                clipped=clipped,
            )
            continue

        new_world_turns.append(
            {
                "scenario_key": scenario_key,
                "turn": 0,
                "role": LiveTurnRole.SYSTEM.value,
                "participant": actor_label,
                "start_ms": (
                    action_start_ms
                    if action_start_ms is not None
                    else (turns[-1]["start_ms"] if turns else 0)
                ),
                "end_ms": None,
                "text": "",
                "truncated": clipped,
                "interrupted": False,
                "tool_calls": [action_call],
                "handoff": None,
            }
        )

    if new_world_turns:
        combined: list[tuple[int, int, LiveScenarioTurn]] = [
            (turn["start_ms"], index, turn) for index, turn in enumerate(turns)
        ]
        base_order = len(turns)
        for offset, world_turn in enumerate(new_world_turns):
            combined.append((world_turn["start_ms"], base_order + offset, world_turn))
        combined.sort(key=lambda item: (item[0], item[1]))
        turns[:] = [item[2] for item in combined]
        for turn_index, turn in enumerate(turns):
            turn["turn"] = turn_index


def _match_agent_turn_index(
    *,
    turns: Sequence[LiveScenarioTurn],
    agent_indices: Sequence[int],
    call_start_ms: int | None,
    worker_name: str | None = None,
) -> int:
    if worker_name:
        worker_indices = [
            index
            for index in agent_indices
            if turns[index]["role"] == LiveTurnRole.WORKER.value
            and turns[index]["participant"] == worker_name
        ]
        if worker_indices:
            return _match_turn_index_by_time(
                turns=turns,
                candidate_indices=worker_indices,
                start_ms=call_start_ms,
            )
    return _match_turn_index_by_time(
        turns=turns,
        candidate_indices=agent_indices,
        start_ms=call_start_ms,
    )


def _match_turn_index_by_time(
    *,
    turns: Sequence[LiveScenarioTurn],
    candidate_indices: Sequence[int],
    start_ms: int | None,
) -> int:
    if start_ms is None:
        return candidate_indices[-1]
    matched = candidate_indices[0]
    for index in candidate_indices:
        if turns[index]["start_ms"] <= start_ms:
            matched = index
        else:
            break
    return matched


def _append_tool_calls_to_latest_agent(
    turns: list[LiveScenarioTurn],
    tool_calls: Sequence[LiveTurnToolCall],
    *,
    clipped: bool,
) -> None:
    for turn in reversed(turns):
        if turn["role"] in {LiveTurnRole.AGENT.value, LiveTurnRole.WORKER.value}:
            _merge_tool_calls_onto_turn(turn, tool_calls, clipped=clipped)
            return


def _merge_tool_calls_onto_turn(
    turn: LiveScenarioTurn,
    tool_calls: Sequence[LiveTurnToolCall],
    *,
    clipped: bool,
) -> None:
    existing_index_by_id = {
        tool_call["id"]: index for index, tool_call in enumerate(turn["tool_calls"])
    }
    for tool_call in tool_calls:
        tool_id = tool_call["id"]
        if tool_id in existing_index_by_id:
            slot = existing_index_by_id[tool_id]
            turn["tool_calls"][slot] = _merge_recorded_tool_outcome(
                turn["tool_calls"][slot],
                tool_call,
            )
            continue
        if len(turn["tool_calls"]) >= _MAX_TOOL_CALLS_PER_TURN:
            break
        existing_index_by_id[tool_id] = len(turn["tool_calls"])
        turn["tool_calls"].append(tool_call)
    if clipped:
        turn["truncated"] = True


def _graded_receipt_body(
    receipt: HostedHarnessReceipt | None,
    call_metadata: Mapping[str, Any],
) -> Mapping[str, Any]:
    if receipt is not None and isinstance(receipt.body, Mapping):
        unverified = (
            call_metadata.get(UNVERIFIED_KEY)
            if _metadata_matches_receipt(call_metadata, receipt)
            else None
        )
        if isinstance(unverified, list) and unverified:
            return graded_receipt(dict(receipt.body), unverified)
        return receipt.body
    stored_receipt = graded_call_receipt(call_metadata)
    return stored_receipt if isinstance(stored_receipt, Mapping) else {}


def _extract_named_item(item: Any) -> str | None:
    if isinstance(item, Mapping):
        raw_name = item.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            return raw_name.strip()[:_MAX_NAME_LENGTH]
        return None
    if isinstance(item, str) and item.strip():
        return item.strip()[:_MAX_NAME_LENGTH]
    return None


def _resolve_planned_subgoals(
    *,
    job: HostedHarnessJob | None,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    harness_execution: HostedHarnessExecution | None,
    registration: HostedHarnessScenario | None,
) -> list[Any]:
    explicit_empty_scenario_subgoals = False

    if harness_execution is not None:
        source_subgoals = harness_execution.source_scenario.sub_goals
        if isinstance(source_subgoals, list):
            if source_subgoals:
                return list(source_subgoals)
            explicit_empty_scenario_subgoals = True

    if registration is not None:
        registration_subgoals = registration.sub_goals
        if isinstance(registration_subgoals, list):
            if registration_subgoals:
                return list(registration_subgoals)
            explicit_empty_scenario_subgoals = True

    metadata_subgoals = call_metadata.get("sub_goals")
    if isinstance(metadata_subgoals, list) and metadata_subgoals:
        return list(metadata_subgoals)

    if call_execution.scenario_id is not None:
        scenario_metadata = _as_mapping(call_execution.scenario.metadata)
        scenario_subgoals = scenario_metadata.get("sub_goals")
        if isinstance(scenario_subgoals, list) and scenario_subgoals:
            return list(scenario_subgoals)

    if job is not None:
        payload = _as_mapping(job.payload)
        payload_metadata = _as_mapping(payload.get("metadata"))
        for candidate in (payload_metadata.get("sub_goals"), payload.get("sub_goals")):
            if isinstance(candidate, list) and candidate:
                return list(candidate)

        if (
            not explicit_empty_scenario_subgoals
            and job.environment_version_id is not None
        ):
            env_version = job.environment_version
            if env_version is not None:
                version_subgoals = _as_mapping(env_version.documents).get("sub_goals")
                if isinstance(version_subgoals, list) and version_subgoals:
                    return list(version_subgoals)

    return []


def _resolve_planned_harness_evals(
    *,
    job: HostedHarnessJob | None,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
) -> list[Any]:
    candidates: list[Any] = []
    metadata_evals = call_metadata.get("evaluations")
    if isinstance(metadata_evals, list):
        candidates.extend(metadata_evals)

    if call_execution.scenario_id is not None:
        scenario_evals = _as_mapping(call_execution.scenario.metadata).get(
            "evaluations"
        )
        if isinstance(scenario_evals, list):
            candidates.extend(scenario_evals)

    if job is not None:
        payload = _as_mapping(job.payload)
        payload_metadata = _as_mapping(payload.get("metadata"))
        for source in (
            payload_metadata.get("evaluations"),
            payload.get("evaluations"),
        ):
            if isinstance(source, list):
                candidates.extend(source)

    return candidates


def _pending_subgoal_entry(name: str) -> LiveTrialSubGoal:
    return {
        "name": name,
        "passed": None,
        "result": LiveTrialSubGoalResult.PENDING.value,
        "reason": None,
        "judged": False,
    }


def _reason_for_read(
    reason: str | None,
    scrub_ctx: ReadScrubContext | None,
    *,
    from_job: bool = True,
) -> str | None:
    """A verdict's reason as a reader may see it; a run without a hosted job keeps its own."""
    if reason is None or scrub_ctx is None:
        return reason
    return scrub_text_for_read(reason, scrub_ctx, safe_when_unavailable=not from_job)


def _project_subgoals(
    *,
    graded_body: Mapping[str, Any],
    call_metadata: Mapping[str, Any],
    has_receipt: bool,
    planned_subgoals: Sequence[Any] = (),
    scrub_ctx: ReadScrubContext | None = None,
) -> list[LiveTrialSubGoal]:
    raw_subgoals = graded_body.get("sub_goals")
    if not isinstance(raw_subgoals, list) and not has_receipt:
        raw_subgoals = call_metadata.get("sub_goals")

    subgoals: list[LiveTrialSubGoal] = []
    seen_names: set[str] = set()

    if isinstance(raw_subgoals, list):
        for item in raw_subgoals:
            if isinstance(item, Mapping):
                name = _extract_named_item(item)
                if name is None or name in seen_names:
                    continue
                seen_names.add(name)
                raw_result = sub_goal_result(dict(item))
                mapped_result = _SUB_GOAL_RESULT_MAP.get(
                    str(raw_result or "").strip().lower(),
                    LiveTrialSubGoalResult.PENDING,
                )
                passed = (
                    True
                    if mapped_result == LiveTrialSubGoalResult.PASSED
                    else False
                    if mapped_result == LiveTrialSubGoalResult.FAILED
                    else None
                )
                raw_reason = item.get("reason")
                reason = (
                    raw_reason
                    if isinstance(raw_reason, str) and raw_reason.strip()
                    else None
                )
                subgoals.append(
                    {
                        "name": name,
                        "passed": passed,
                        "result": mapped_result.value,
                        "reason": _reason_for_read(reason, scrub_ctx),
                        "judged": bool(item.get("judged", False)),
                    }
                )
            else:
                name = _extract_named_item(item)
                if name is None or name in seen_names:
                    continue
                seen_names.add(name)
                subgoals.append(_pending_subgoal_entry(name))

    planned_names: list[str] = []
    seen_planned: set[str] = set()
    for item in planned_subgoals:
        name = _extract_named_item(item)
        if name is None or name in seen_planned:
            continue
        seen_planned.add(name)
        planned_names.append(name)

    should_merge_planned = not has_receipt or bool(seen_names & seen_planned)
    if should_merge_planned:
        for name in planned_names:
            if name in seen_names:
                continue
            seen_names.add(name)
            subgoals.append(_pending_subgoal_entry(name))

    return subgoals


def _load_eval_configs(
    execution: TestExecution,
) -> dict[str, SimulateEvalConfig]:
    return {
        str(config.id): config
        for config in SimulateEvalConfig.no_workspace_objects.filter(
            run_test_id=execution.run_test_id,
            deleted=False,
        )
        .select_related("eval_template")
        .order_by("created_at", "id")
    }


def _eval_config_display_name(config: SimulateEvalConfig) -> str:
    raw_name = config.name
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()[:_MAX_NAME_LENGTH]
    if config.eval_template_id is not None:
        template_name = config.eval_template.name
        if isinstance(template_name, str) and template_name.strip():
            return template_name.strip()[:_MAX_NAME_LENGTH]
    return str(config.id)[:_MAX_NAME_LENGTH]


def _is_runnable_eval_config(config: SimulateEvalConfig) -> bool:
    return isinstance(config.mapping, Mapping) and bool(config.mapping)


def _scoring_run_status(
    execution: TestExecution,
    run_status: LiveRunStatus,
) -> str:
    if run_status in {LiveRunStatus.STOPPED, LiveRunStatus.STOP_REQUESTED}:
        return "cancelled"
    raw_status = str(execution.status)
    if run_status in TERMINAL_LIVE_RUN_STATUSES and raw_status not in {
        "completed",
        "failed",
        "cancelled",
    }:
        return "failed"
    return raw_status


def _build_trial_scoring(
    *,
    execution: TestExecution,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    eval_configs: dict[str, SimulateEvalConfig],
    run_status: LiveRunStatus,
    trial_state: LiveTrialState,
    include_call_outputs: bool,
) -> CallScoring:
    runnable_ids = [
        config_id
        for config_id, config in eval_configs.items()
        if _is_runnable_eval_config(config)
    ]
    if include_call_outputs:
        scoring_input = scoring_input_from_call(call_execution, metadata=call_metadata)
    else:
        effective_call_status = (
            CallExecution.CallStatus.ANALYZING.value
            if trial_state == LiveTrialState.GRADING
            else CallExecution.CallStatus.ONGOING.value
            if trial_state == LiveTrialState.RUNNING
            else CallExecution.CallStatus.CANCELLED.value
            if trial_state in {LiveTrialState.INTERRUPTED, LiveTrialState.NOT_STARTED}
            else CallExecution.CallStatus.PENDING.value
        )
        scoring_input = ScoringInput(
            call_status=effective_call_status,
            metadata={},
            eval_entries={},
            csat_scored=False,
            has_csat_value=False,
            anchor=call_execution.created_at,
        )
    return derive_call_scoring(
        scoring_input,
        visible_ids=eval_configs.keys(),
        runnable_ids=runnable_ids,
        run_status=_scoring_run_status(execution, run_status),
        now=timezone.now(),
    )


def _harness_eval_template_name(
    item_mapping: Mapping[str, Any],
    fallback_name: str,
) -> str | None:
    template_name = str(item_mapping.get("platform_template") or "").strip()
    if not template_name and item_mapping.get("kind") == "eval":
        template_name = fallback_name
    return template_name or None


def _load_harness_eval_templates(
    *,
    execution: TestExecution,
    candidates: Sequence[tuple[Mapping[str, Any], str]],
) -> dict[str, EvalTemplate]:
    template_names: set[str] = set()
    for item_mapping, name in candidates:
        subject = str(item_mapping.get("subject") or "")
        if worker_subject_id(subject):
            continue
        template_name = _harness_eval_template_name(item_mapping, name)
        if template_name is not None:
            template_names.add(template_name)
    if not template_names:
        return {}

    run_test = execution.run_test
    visible_scope = Q(organization_id=run_test.organization_id) | Q(
        organization_id__isnull=True
    )
    workspace_scope = Q(workspace_id=run_test.workspace_id) | Q(
        workspace_id__isnull=True
    )
    templates_by_name: dict[str, EvalTemplate] = {}
    for template in (
        EvalTemplate.no_workspace_objects.filter(
            visible_scope,
            workspace_scope,
            name__in=template_names,
            deleted=False,
        )
        .only("id", "name", "organization_id", "created_at")
        .order_by("-organization_id", "-created_at")
    ):
        templates_by_name.setdefault(template.name, template)
    return templates_by_name


def _harness_eval_identity(
    *,
    run_test_id: uuid.UUID,
    item_mapping: Mapping[str, Any],
    name: str,
    templates_by_name: Mapping[str, EvalTemplate],
) -> tuple[str, LiveTrialEvalKind]:
    canonical_kind = str(item_mapping.get("kind") or "checkpoint").strip()[:50]
    subject = str(item_mapping.get("subject") or "")
    worker = worker_subject_id(subject) or ""

    template_name = _harness_eval_template_name(item_mapping, name)
    template = (
        templates_by_name.get(template_name)
        if not worker and template_name is not None
        else None
    )
    if template is not None:
        eval_id = str(
            uuid.uuid5(
                _HARNESS_EVAL_NAMESPACE,
                f"{run_test_id}:{template.id}:{name}",
            )
        )
    else:
        eval_id = str(
            uuid.uuid5(
                _HARNESS_EVAL_NAMESPACE,
                f"{run_test_id}:{canonical_kind}:{subject}:{name}"
                if worker
                else f"{run_test_id}:{canonical_kind}:{name}",
            )
        )
    eval_kind = _resolve_eval_kind(
        raw_kind=canonical_kind.lower(),
        raw_entry=item_mapping,
    )
    return eval_id[:_MAX_NAME_LENGTH], eval_kind


def _project_evals(
    *,
    execution: TestExecution,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    graded_body: Mapping[str, Any],
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
    run_status: LiveRunStatus,
    trial_state: LiveTrialState,
    has_receipt: bool = False,
    planned_evals: Sequence[Any] = (),
    include_call_outputs: bool = True,
    scrub_ctx: ReadScrubContext | None = None,
) -> list[LiveTrialEval]:
    raw_receipt_subgoals = graded_body.get("sub_goals")
    subgoal_names = {
        str(item["name"]).strip()
        for item in (
            raw_receipt_subgoals if isinstance(raw_receipt_subgoals, list) else []
        )
        if isinstance(item, Mapping)
        and isinstance(item.get("name"), str)
        and item["name"].strip()
    }
    raw_receipt_evals = graded_body.get("evaluations")
    receipt_eval_items = [
        item
        for item in (raw_receipt_evals if isinstance(raw_receipt_evals, list) else [])
        if isinstance(item, Mapping)
        and isinstance(item.get("name"), str)
        and item["name"].strip()
    ]
    receipt_eval_names = {str(item["name"]).strip() for item in receipt_eval_items}
    grading_error_eval_names = {
        str(item["name"]).strip()
        for item in receipt_eval_items
        if item.get("grading_error") is True
    }

    eval_names = {
        config_id: _eval_config_display_name(config)
        for config_id, config in eval_configs.items()
    }
    scoring = _build_trial_scoring(
        execution=execution,
        call_execution=call_execution,
        call_metadata=call_metadata,
        eval_configs=eval_configs,
        run_status=run_status,
        trial_state=trial_state,
        include_call_outputs=include_call_outputs,
    )

    raw_outputs = (
        dict(iter_live_eval_outputs(call_execution.eval_outputs, set(eval_configs)))
        if include_call_outputs and call_execution.eval_outputs
        else {}
    )
    if include_call_outputs:
        computed_rows = eval_rows(
            call_execution,
            eval_configs,
            eval_specs,
            scoring=scoring,
            names=eval_names,
        )
    else:
        missing_set = set(scoring.missing)
        computed_rows = [
            {
                "id": config_id,
                "name": eval_names[config_id],
                "score": None,
                "passed": None,
                "reason": scoring.evals[config_id].reason or "",
                "status": scoring.evals[config_id].status,
                "required": is_required(config),
            }
            for config_id, config in eval_configs.items()
            if config_id in missing_set
        ]

    projected: list[LiveTrialEval] = []
    seen_eval_ids: set[str] = set()
    seen_eval_names: set[str] = set()
    seen_harness_eval_names: set[str] = set()

    for row in computed_rows:
        eval_id = str(row["id"])
        raw_entry = _as_mapping(raw_outputs.get(eval_id))
        name = str(row.get("name") or eval_id).strip()[:_MAX_NAME_LENGTH]
        is_harness = raw_entry.get("source") == "harness"
        raw_kind = str(raw_entry.get("kind") or "").strip().lower()

        # Sub-goals are returned in their dedicated `subgoals` array; skip their
        # harness-mirrored eval_outputs duplicates unless also declared in `evaluations`.
        if (
            is_harness
            and name in subgoal_names
            and name not in receipt_eval_names
            and raw_kind in {"checkpoint", "judge"}
        ):
            continue

        if is_harness:
            seen_harness_eval_names.add(name)
        seen_eval_ids.add(eval_id)
        seen_eval_names.add(name)

        eval_kind = _resolve_eval_kind(raw_kind=raw_kind, raw_entry=raw_entry)
        row_status = str(row.get("status") or "").strip().lower()
        normalized_status = (
            "failed"
            if is_harness and name in grading_error_eval_names
            else row_status
            if row_status in _EVAL_STATUS_VALUES
            else normalize_eval_entry(raw_entry)
        )
        if normalized_status not in _EVAL_STATUS_VALUES:
            normalized_status = "succeeded"

        raw_score = row.get("score")
        score = (
            float(raw_score)
            if isinstance(raw_score, (int, float))
            and not isinstance(raw_score, bool)
            and math.isfinite(raw_score)
            else None
        )
        raw_reason = row.get("reason")
        reason = (
            str(raw_reason)
            if isinstance(raw_reason, str) and raw_reason.strip()
            else None
        )
        projected.append(
            {
                "id": eval_id[:_MAX_NAME_LENGTH],
                "name": name,
                "kind": eval_kind.value,
                "score": score,
                "passed": (
                    row["passed"] if isinstance(row.get("passed"), bool) else None
                ),
                "reason": _reason_for_read(reason, scrub_ctx, from_job=is_harness),
                "status": normalized_status,
                "required": bool(row.get("required", False)),
            }
        )

    pending_receipt_items = [
        (item, str(item["name"]).strip()[:_MAX_NAME_LENGTH])
        for item in receipt_eval_items
        if str(item["name"]).strip()[:_MAX_NAME_LENGTH] not in seen_harness_eval_names
    ]
    pending_planned_items: list[tuple[Mapping[str, Any], str]] = []
    if not has_receipt:
        seen_planned_names: set[str] = set()
        for item in planned_evals:
            planned_name = _extract_named_item(item)
            if (
                planned_name is None
                or planned_name in seen_planned_names
                or planned_name in seen_harness_eval_names
                or planned_name in seen_eval_names
                or planned_name in subgoal_names
            ):
                continue
            seen_planned_names.add(planned_name)
            pending_planned_items.append((_as_mapping(item), planned_name))

    templates_by_name = _load_harness_eval_templates(
        execution=execution,
        candidates=[*pending_receipt_items, *pending_planned_items],
    )

    for item, name in pending_receipt_items:
        eval_id, eval_kind = _harness_eval_identity(
            run_test_id=execution.run_test_id,
            item_mapping=item,
            name=name,
            templates_by_name=templates_by_name,
        )
        seen_eval_ids.add(eval_id)
        seen_eval_names.add(name)
        seen_harness_eval_names.add(name)
        raw_score = item.get("score")
        score = (
            round(float(raw_score), 4)
            if isinstance(raw_score, (int, float))
            and not isinstance(raw_score, bool)
            and math.isfinite(raw_score)
            else None
        )
        passed = item["passed"] if isinstance(item.get("passed"), bool) else None
        raw_reason = item.get("reason")
        reason = (
            raw_reason if isinstance(raw_reason, str) and raw_reason.strip() else None
        )
        projected.append(
            {
                "id": eval_id,
                "name": name,
                "kind": eval_kind.value,
                "score": score,
                "passed": passed,
                "reason": _reason_for_read(reason, scrub_ctx),
                "status": (
                    "failed" if item.get("grading_error") is True else "succeeded"
                ),
                "required": False,
            }
        )

    for item_mapping, planned_name in pending_planned_items:
        eval_id, eval_kind = _harness_eval_identity(
            run_test_id=execution.run_test_id,
            item_mapping=item_mapping,
            name=planned_name,
            templates_by_name=templates_by_name,
        )
        if eval_id in seen_eval_ids:
            continue
        seen_eval_ids.add(eval_id)
        seen_eval_names.add(planned_name)
        seen_harness_eval_names.add(planned_name)
        projected.append(
            {
                "id": eval_id,
                "name": planned_name,
                "kind": eval_kind.value,
                "score": None,
                "passed": None,
                "reason": None,
                "status": "pending",
                "required": bool(item_mapping.get("required", False)),
            }
        )

    return projected


def _resolve_eval_kind(
    *,
    raw_kind: str,
    raw_entry: Mapping[str, Any],
) -> LiveTrialEvalKind:
    if raw_kind == LiveTrialEvalKind.METRIC.value:
        return LiveTrialEvalKind.METRIC
    if raw_kind == LiveTrialEvalKind.CHECKPOINT.value:
        return LiveTrialEvalKind.CHECKPOINT
    if raw_entry.get("source") == "harness" and raw_entry.get("output_type") == "score":
        return LiveTrialEvalKind.METRIC
    return LiveTrialEvalKind.EVALUATION


def _project_recording(
    *,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt | None,
) -> LiveTrialRecording | None:
    if receipt is not None:
        return _project_hosted_receipt_recording(
            call_execution=call_execution,
            call_metadata=call_metadata,
            receipt=receipt,
        )

    provider_data = _as_mapping(call_execution.provider_call_data)
    shortcut: Mapping[str, Any] = {}
    for bucket in provider_data.values():
        if isinstance(bucket, Mapping) and isinstance(bucket.get("recording"), Mapping):
            shortcut = bucket["recording"]
            break

    combined_url = _valid_http_url(
        call_execution.recording_url or shortcut.get("combined")
    )
    stereo_url = _valid_http_url(
        call_execution.stereo_recording_url or shortcut.get("stereo")
    )

    customer_url: str | None = None
    assistant_url: str | None = None
    shortcut_customer = _valid_http_url(shortcut.get("customer"))
    shortcut_assistant = _valid_http_url(shortcut.get("assistant"))
    if shortcut_customer or shortcut_assistant:
        provider = SpeakerRoleResolver.detect_provider(
            call_execution.provider_call_data
        )
        is_outbound = SpeakerRoleResolver.detect_is_outbound(call_execution)
        if SpeakerRoleResolver.is_simulator(
            CallTranscript.SpeakerRole.ASSISTANT.value,
            provider=provider,
            is_outbound=is_outbound,
        ):
            customer_url = shortcut_assistant
            assistant_url = shortcut_customer
        else:
            customer_url = shortcut_customer
            assistant_url = shortcut_assistant

    if not any((combined_url, stereo_url, customer_url, assistant_url)):
        return None

    return {
        "combined_url": combined_url,
        "stereo_url": stereo_url,
        "customer_url": customer_url,
        "assistant_url": assistant_url,
        "duration_ms": _resolve_recording_duration_ms(
            call_execution=call_execution,
            receipt=None,
        ),
    }


def _project_hosted_receipt_recording(
    *,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt,
) -> LiveTrialRecording | None:
    """Resolve recordings strictly bound to this receipt; never leak prior rerun recordings."""
    receipt_body = _as_mapping(receipt.body)
    call_payload = receipt_body.get("call")
    if not isinstance(call_payload, Mapping):
        return None

    metadata_matches = _metadata_matches_receipt(call_metadata, receipt)
    if not metadata_matches:
        return None

    allowed_hashes = _receipt_recording_hashes(call_payload, call_metadata)
    if not allowed_hashes:
        return None

    hosted_artifacts = _as_mapping(call_metadata.get("hosted_harness_artifacts"))
    combined_url = _verified_hosted_artifact_url(
        hosted_artifacts.get("recording_combined"),
        allowed_hashes=allowed_hashes,
    )
    stereo_url = _verified_hosted_artifact_url(
        hosted_artifacts.get("recording_stereo"),
        allowed_hashes=allowed_hashes,
    )
    customer_url = _verified_hosted_artifact_url(
        hosted_artifacts.get("recording_customer"),
        allowed_hashes=allowed_hashes,
    )
    assistant_url = _verified_hosted_artifact_url(
        hosted_artifacts.get("recording_assistant"),
        allowed_hashes=allowed_hashes,
    )

    if not any((combined_url, stereo_url, customer_url, assistant_url)):
        return None

    return {
        "combined_url": combined_url,
        "stereo_url": stereo_url,
        "customer_url": customer_url,
        "assistant_url": assistant_url,
        "duration_ms": _resolve_recording_duration_ms(
            call_execution=call_execution,
            receipt=receipt,
        ),
    }


def _receipt_recording_hashes(
    call_payload: Mapping[str, Any],
    call_metadata: Mapping[str, Any],
) -> set[str]:
    hashes: set[str] = set()
    raw_recording_artifacts = call_payload.get("recording_artifacts")
    if isinstance(raw_recording_artifacts, list):
        for artifact_id in raw_recording_artifacts:
            if isinstance(artifact_id, str) and artifact_id.strip():
                hashes.add(artifact_id.strip().removeprefix("sha256:"))
    raw_recovered = call_metadata.get("hosted_harness_recovered_artifact_ids")
    if isinstance(raw_recovered, list):
        for artifact_id in raw_recovered:
            if isinstance(artifact_id, str) and artifact_id.strip():
                hashes.add(artifact_id.strip().removeprefix("sha256:"))
    return hashes


def _verified_hosted_artifact_url(
    artifact: Any,
    *,
    allowed_hashes: set[str],
) -> str | None:
    if not isinstance(artifact, Mapping):
        return None
    raw_sha = artifact.get("sha256")
    if not isinstance(raw_sha, str) or not raw_sha.strip():
        return None
    if raw_sha.strip().removeprefix("sha256:") not in allowed_hashes:
        return None
    return _valid_http_url(artifact.get("url"))


def _resolve_recording_duration_ms(
    *,
    call_execution: CallExecution,
    receipt: HostedHarnessReceipt | None,
) -> int | None:
    if receipt is not None and isinstance(receipt.body, Mapping):
        call_payload = _as_mapping(receipt.body.get("call"))
        receipt_duration = _non_negative_int(call_payload.get("duration_ms"))
        if receipt_duration is not None:
            return receipt_duration
    if (
        isinstance(call_execution.duration_seconds, (int, float))
        and not isinstance(call_execution.duration_seconds, bool)
        and call_execution.duration_seconds >= 0
    ):
        return int(round(call_execution.duration_seconds * 1000))
    if call_execution.started_at is not None and call_execution.ended_at is not None:
        delta_ms = int(
            round(
                (call_execution.ended_at - call_execution.started_at).total_seconds()
                * 1000
            )
        )
        if delta_ms >= 0:
            return delta_ms
    return None


def _valid_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in _HTTP_URL_SCHEMES or not parsed.netloc:
        return None
    return cleaned


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(round(value))
    return None


def _offset_ms(base: datetime | None, timestamp: datetime | None) -> int:
    if base is None or timestamp is None:
        return 0
    delta_ms = int(round((timestamp - base).total_seconds() * 1000))
    return max(0, delta_ms)
