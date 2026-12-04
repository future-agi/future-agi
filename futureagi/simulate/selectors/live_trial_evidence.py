"""Read-only per-trial live evidence selector (live turns pre-receipt, authoritative receipt post-receipt)."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, TypedDict, cast
from urllib.parse import urlsplit

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import F

from simulate.constants.live_view import (
    TERMINAL_LIVE_RUN_STATUSES,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenUnavailableReason,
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
from simulate.services.hosted_harness_ingestion import (
    UNVERIFIED_KEY,
    graded_call_receipt,
    graded_receipt,
    sub_goal_result,
)
from simulate.services.run_results_v3 import eval_rows, recorded_calls
from simulate.services.run_results_v3_scoring import EvalScoringSpec
from simulate.services.scoring_status import EVAL_STATUSES, normalize_eval_entry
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
_HARNESS_EVAL_NAMESPACE = uuid.UUID("72a9069a-293c-4f7c-b3a4-d2d2a799f49e")
_HTTP_URL_SCHEMES: frozenset[str] = frozenset({"http", "https"})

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


class LiveTrialListen(TypedDict):
    available: bool
    url: str | None
    reason: str | None


class LiveTrialEvidence(TypedDict):
    turns: list[LiveScenarioTurn]
    subgoals: list[LiveTrialSubGoal]
    evals: list[LiveTrialEval]
    recording: LiveTrialRecording | None
    listen: LiveTrialListen
    final: bool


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
) -> LiveTrialListen:
    """Hook for per-trial live audio listen availability.

    Never reads cached listen capability URLs in this base selector; gated listen
    passthrough layers on top of this hook.
    """
    if (
        is_final
        or trial_state
        in {
            LiveTrialState.DONE,
            LiveTrialState.GRADING,
            LiveTrialState.INTERRUPTED,
        }
        or run_status in TERMINAL_LIVE_RUN_STATUSES
    ):
        return {
            "available": False,
            "url": None,
            "reason": LiveListenUnavailableReason.CALL_ENDED.value,
        }
    is_vapi = (
        agent["connector"] == LiveAgentConnector.VAPI.value
        or agent["provider"] == CallMonitorProvider.VAPI.value
    )
    if not is_vapi:
        return {
            "available": False,
            "url": None,
            "reason": LiveListenUnavailableReason.PROVIDER_UNSUPPORTED.value,
        }
    if (
        trial_state in {LiveTrialState.QUEUED, LiveTrialState.NOT_STARTED}
        or not connected
    ):
        return {
            "available": False,
            "url": None,
            "reason": LiveListenUnavailableReason.NOT_CONNECTED.value,
        }
    return {
        "available": False,
        "url": None,
        "reason": LiveListenUnavailableReason.UNAVAILABLE.value,
    }


def get_live_trial_evidence(
    execution: TestExecution,
    call_execution: CallExecution,
) -> LiveTrialEvidence:
    """Build strictly read-only live or receipt-authoritative evidence for one trial."""
    job = _related_harness_job(execution)
    call_metadata = _as_mapping(call_execution.call_metadata)
    harness_execution, registration = _resolve_trial_allocations(call_execution, job)
    scenario_key = _resolve_scenario_key(
        call_execution=call_execution,
        call_metadata=call_metadata,
        harness_execution=harness_execution,
        registration=registration,
    )
    authored_persona = (
        harness_execution.source_scenario.persona
        if harness_execution is not None
        else (registration.persona if registration is not None else None)
    )
    persona_label = _extract_persona_label(authored_persona, call_execution)

    receipt = (
        _load_current_trial_receipt(
            job=job,
            harness_execution=harness_execution,
            registration=registration,
            scenario_key=scenario_key,
        )
        if job is not None
        else None
    )
    is_final = (
        receipt is not None
        if job is not None
        else call_execution.status in _CLASSIC_FINAL_CALL_STATUSES
    )
    run_status = derive_live_run_status(execution, job)
    is_terminal_run = run_status in TERMINAL_LIVE_RUN_STATUSES

    if is_final:
        eval_configs = _load_eval_configs_if_needed(execution, call_execution)
        eval_specs: dict[str, EvalScoringSpec] = {}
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
        )
        evals = _project_evals(
            execution=execution,
            call_execution=call_execution,
            graded_body=graded_body,
            eval_configs=eval_configs,
            eval_specs=eval_specs,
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
        job=job,
        scenario_key=scenario_key,
    )
    trial_state, _verdict, _reason, _started_at, _ended_at, _turn_count = (
        _project_without_receipt(
            call_execution=call_execution,
            trial_events=trial_events,
            run_status=run_status,
            is_terminal_run=is_terminal_run,
            job=job,
            eval_configs={},
            eval_specs={},
        )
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
    )
    return {
        "turns": turns,
        "subgoals": [],
        "evals": [],
        "recording": None,
        "listen": listen,
        "final": False,
    }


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
                "status",
                "body",
                "created_at",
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
                "status",
                "body",
                "created_at",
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
    job: HostedHarnessJob | None,
    scenario_key: str,
) -> tuple[list[LiveScenarioTurn], _TrialEventState | None, bool]:
    if job is None:
        return [], None, False
    attempt = _latest_attempt(job)
    if attempt is None:
        return [], None, False

    event_rows = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt_id=attempt.id,
            accepted=True,
            event_type__in=_TRIAL_LIVE_EVENT_TYPES,
            payload__scenario_key=scenario_key,
        )
        .order_by(F("live_seq").asc(nulls_last=True), "sequence")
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
            normalized = _normalize_live_turn(
                payload,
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
) -> tuple[LiveTurnToolCall, bool]:
    raw_id = raw_call.get("id") or raw_call.get("call_id") or f"tool-{index}"
    tool_id = str(raw_id).strip()[:_MAX_TOOL_CALL_ID_LENGTH] or f"tool-{index}"
    raw_name = (
        raw_call.get("name")
        or raw_call.get("tool")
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
                else raw_call.get("error")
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
    if raw_call.get("error"):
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


def _project_final_turns(
    *,
    execution: TestExecution,
    call_execution: CallExecution,
    call_metadata: Mapping[str, Any],
    receipt: HostedHarnessReceipt | None,
    scenario_key: str,
    persona_label: str | None,
) -> list[LiveScenarioTurn]:
    if receipt is not None:
        receipt_body = _as_mapping(receipt.body)
        if not isinstance(receipt_body.get("call"), Mapping):
            return []

    agent_label = _agent_participant_label(execution)
    caller_label = (persona_label or "Caller")[:_MAX_PARTICIPANT_LENGTH]
    is_hosted_call = receipt is not None or "hosted_harness_receipt" in call_metadata

    if call_execution.simulation_call_type == CallExecution.SimulationCallType.TEXT:
        turns = _turns_from_chat_messages(
            call_execution=call_execution,
            scenario_key=scenario_key,
            caller_label=caller_label,
            agent_label=agent_label,
        )
        if not turns:
            turns = _turns_from_call_transcripts(
                call_execution=call_execution,
                scenario_key=scenario_key,
                caller_label=caller_label,
                agent_label=agent_label,
                is_hosted_call=is_hosted_call,
            )
    else:
        turns = _turns_from_call_transcripts(
            call_execution=call_execution,
            scenario_key=scenario_key,
            caller_label=caller_label,
            agent_label=agent_label,
            is_hosted_call=is_hosted_call,
        )
        if not turns:
            turns = _turns_from_chat_messages(
                call_execution=call_execution,
                scenario_key=scenario_key,
                caller_label=caller_label,
                agent_label=agent_label,
            )

    _attach_recorded_tool_calls(
        turns=turns,
        call_execution=call_execution,
        scenario_key=scenario_key,
        agent_label=agent_label,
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
) -> list[LiveScenarioTurn]:
    rows = list(
        with_speakers(
            CallTranscript.no_workspace_objects.filter(
                call_execution_id=call_execution.id,
                speaker_role__in=_DISPLAYABLE_TRANSCRIPT_ROLES,
            )
        ).order_by("start_time_ms", "id")
    )
    if not rows:
        return []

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
    for row in rows:
        role, participant = _resolve_transcript_speaker(
            speaker_role=row.speaker_role,
            speaker_name=getattr(row, "speaker_name", "") or "",
            caller_label=caller_label,
            agent_label=agent_label,
            flip_classic_roles=flip_classic_roles,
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
    return turns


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
) -> list[LiveScenarioTurn]:
    rows = list(
        ChatMessageModel.no_workspace_objects.filter(
            call_execution_id=call_execution.id
        ).order_by("created_at", "id")
    )
    if not rows:
        return []

    base_started_at = call_execution.started_at or rows[0].created_at
    turns: list[LiveScenarioTurn] = []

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
    return turns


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


def _attach_recorded_tool_calls(
    *,
    turns: list[LiveScenarioTurn],
    call_execution: CallExecution,
    scenario_key: str,
    agent_label: str,
) -> None:
    raw_calls = recorded_calls(
        call_execution.provider_call_data,
        call_execution.call_metadata,
    )
    if not raw_calls:
        return

    existing_ids: set[str] = {
        tool_call["id"] for turn in turns for tool_call in turn["tool_calls"]
    }
    agent_indices = [
        index
        for index, turn in enumerate(turns)
        if turn["role"] in {LiveTurnRole.AGENT.value, LiveTurnRole.WORKER.value}
    ]

    unattached: list[tuple[LiveTurnToolCall, bool, int]] = []
    for index, raw_call in enumerate(raw_calls):
        tool_call, clipped = _normalize_single_tool_call(raw_call, index=index)
        if tool_call["id"] in existing_ids:
            continue
        existing_ids.add(tool_call["id"])
        call_start_ms = _non_negative_int(raw_call.get("start_time_ms"))
        if not agent_indices:
            unattached.append((tool_call, clipped, call_start_ms or 0))
            continue
        target_index = _match_agent_turn_index(
            turns=turns,
            agent_indices=agent_indices,
            call_start_ms=call_start_ms,
        )
        _merge_tool_calls_onto_turn(turns[target_index], [tool_call], clipped=clipped)

    if unattached:
        capped_calls = [item[0] for item in unattached[:_MAX_TOOL_CALLS_PER_TURN]]
        any_clipped = any(item[1] for item in unattached[:_MAX_TOOL_CALLS_PER_TURN])
        turns.append(
            {
                "scenario_key": scenario_key,
                "turn": len(turns),
                "role": LiveTurnRole.AGENT.value,
                "participant": agent_label,
                "start_ms": unattached[0][2],
                "end_ms": None,
                "text": "",
                "truncated": any_clipped,
                "interrupted": False,
                "tool_calls": capped_calls,
                "handoff": None,
            }
        )


def _match_agent_turn_index(
    *,
    turns: Sequence[LiveScenarioTurn],
    agent_indices: Sequence[int],
    call_start_ms: int | None,
) -> int:
    if call_start_ms is None:
        return agent_indices[-1]
    matched = agent_indices[0]
    for index in agent_indices:
        if turns[index]["start_ms"] <= call_start_ms:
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
    existing_ids = {tool_call["id"] for tool_call in turn["tool_calls"]}
    for tool_call in tool_calls:
        if len(turn["tool_calls"]) >= _MAX_TOOL_CALLS_PER_TURN:
            break
        if tool_call["id"] in existing_ids:
            continue
        turn["tool_calls"].append(tool_call)
        existing_ids.add(tool_call["id"])
    if clipped:
        turn["truncated"] = True


def _graded_receipt_body(
    receipt: HostedHarnessReceipt | None,
    call_metadata: Mapping[str, Any],
) -> Mapping[str, Any]:
    if receipt is not None and isinstance(receipt.body, Mapping):
        unverified = call_metadata.get(UNVERIFIED_KEY)
        if isinstance(unverified, list) and unverified:
            return graded_receipt(dict(receipt.body), unverified)
        return receipt.body
    stored_receipt = graded_call_receipt(call_metadata)
    return stored_receipt if isinstance(stored_receipt, Mapping) else {}


def _project_subgoals(
    *,
    graded_body: Mapping[str, Any],
    call_metadata: Mapping[str, Any],
    has_receipt: bool,
) -> list[LiveTrialSubGoal]:
    raw_subgoals = graded_body.get("sub_goals")
    if not isinstance(raw_subgoals, list) and not has_receipt:
        raw_subgoals = call_metadata.get("sub_goals")
    if not isinstance(raw_subgoals, list):
        return []

    subgoals: list[LiveTrialSubGoal] = []
    for item in raw_subgoals:
        if isinstance(item, Mapping):
            raw_name = item.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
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
                    "name": raw_name.strip()[:_MAX_NAME_LENGTH],
                    "passed": passed,
                    "result": mapped_result.value,
                    "reason": reason,
                    "judged": bool(item.get("judged", False)),
                }
            )
        elif isinstance(item, str) and item.strip():
            subgoals.append(
                {
                    "name": item.strip()[:_MAX_NAME_LENGTH],
                    "passed": None,
                    "result": LiveTrialSubGoalResult.PENDING.value,
                    "reason": None,
                    "judged": False,
                }
            )
    return subgoals


def _load_eval_configs_if_needed(
    execution: TestExecution,
    call_execution: CallExecution,
) -> dict[str, SimulateEvalConfig]:
    if not call_execution.eval_outputs:
        return {}
    return {
        str(config.id): config
        for config in SimulateEvalConfig.no_workspace_objects.filter(
            run_test_id=execution.run_test_id,
            deleted=False,
        ).select_related("eval_template")
    }


def _project_evals(
    *,
    execution: TestExecution,
    call_execution: CallExecution,
    graded_body: Mapping[str, Any],
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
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

    raw_outputs = (
        dict(iter_live_eval_outputs(call_execution.eval_outputs, set(eval_configs)))
        if call_execution.eval_outputs
        else {}
    )
    computed_rows = (
        eval_rows(call_execution, eval_configs, eval_specs) if raw_outputs else []
    )

    projected: list[LiveTrialEval] = []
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

        eval_kind = _resolve_eval_kind(raw_kind=raw_kind, raw_entry=raw_entry)
        normalized_status = (
            "failed"
            if is_harness and name in grading_error_eval_names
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
                "passed": row["passed"]
                if isinstance(row.get("passed"), bool)
                else None,
                "reason": reason,
                "status": normalized_status,
                "required": bool(row.get("required", False)),
            }
        )

    for item in receipt_eval_items:
        name = str(item["name"]).strip()[:_MAX_NAME_LENGTH]
        if name in seen_harness_eval_names:
            continue
        raw_kind = str(item.get("kind") or "").strip().lower()
        eval_kind = _resolve_eval_kind(raw_kind=raw_kind, raw_entry=item)
        eval_id = str(
            uuid.uuid5(
                _HARNESS_EVAL_NAMESPACE,
                f"{execution.run_test_id}:{raw_kind or eval_kind.value}:{name}",
            )
        )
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
                "id": eval_id[:_MAX_NAME_LENGTH],
                "name": name,
                "kind": eval_kind.value,
                "score": score,
                "passed": passed,
                "reason": reason,
                "status": "failed"
                if item.get("grading_error") is True
                else "succeeded",
                "required": False,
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
    provider_data = _as_mapping(call_execution.provider_call_data)
    shortcut: Mapping[str, Any] = {}
    for bucket in provider_data.values():
        if isinstance(bucket, Mapping) and isinstance(bucket.get("recording"), Mapping):
            shortcut = bucket["recording"]
            break

    hosted_artifacts = _as_mapping(call_metadata.get("hosted_harness_artifacts"))
    hosted_combined = _artifact_url(hosted_artifacts.get("recording_combined"))
    hosted_stereo = _artifact_url(hosted_artifacts.get("recording_stereo"))
    hosted_customer = _artifact_url(hosted_artifacts.get("recording_customer"))
    hosted_assistant = _artifact_url(hosted_artifacts.get("recording_assistant"))

    combined_url = _valid_http_url(
        call_execution.recording_url or hosted_combined or shortcut.get("combined")
    )
    stereo_url = _valid_http_url(
        call_execution.stereo_recording_url or hosted_stereo or shortcut.get("stereo")
    )

    customer_url = hosted_customer
    assistant_url = hosted_assistant
    used_hosted_speaker_tracks = bool(hosted_customer or hosted_assistant)
    if not used_hosted_speaker_tracks:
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
            receipt=receipt,
        ),
    }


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


def _artifact_url(artifact: Any) -> str | None:
    if isinstance(artifact, Mapping):
        return _valid_http_url(artifact.get("url"))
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
