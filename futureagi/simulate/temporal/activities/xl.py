"""
XL queue activities (tasks_xl).

Resource-intensive operations for evaluations, LLM analysis, and computationally
expensive tasks. These activities run on the tasks_xl queue with long timeouts
(up to 30 minutes) and use activity heartbeats for reliability.

All activities use async functions with Django's async ORM for non-blocking operations.

NOTE: This module reuses existing evaluation logic from:
- simulate.services.test_executor._run_simulate_evaluations_task (Celery task)
- simulate.tasks.eval_summary_tasks.run_eval_summary_task (Celery task)

These are already decorated with @temporal_activity and can be called directly
from Temporal workflows.

IMPORTANT: Each activity calls _close_old_connections() at the start to prevent
connection pool exhaustion when using PgBouncer. Without this, connections
accumulate and hit PgBouncer's pool limit (~20 by default).
"""

import asyncio
import json
import threading
import time
import traceback
from collections.abc import Mapping
from functools import partial
from typing import Any
from uuid import uuid4

import structlog
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import DatabaseError, close_old_connections, transaction
from django.db import Error as DjangoDBError
from django.utils import timezone
from temporalio import activity

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from evaluations.usage_step import (
    UsageStep,
    error_localizer_step,
    log_unreadable_step,
    step_event_id,
    usage_event_id_kwargs,
)
from model_hub.utils.eval_input_validation import MissingEvalInputError
from simulate.models.chat_message import ChatMessageModel
from simulate.models.eval_config import resolve_eval_config_kb_id
from simulate.models.test_execution import CallExecution, CallTranscript, TestExecution
from simulate.selectors.call_transcripts import with_speakers
from simulate.services.agent_definition import (
    mask_websocket_headers,
    mask_websocket_url,
    resolve_api_key_for_version,
)
from simulate.services.eval_rate_limit_retry import run_with_rate_limit_retry
from simulate.services.evaluation_denials import record_evaluation_denial
from simulate.services.execution_metadata import (
    append_tool_columns_to_execution_metadata,
)
from simulate.services.harness_evals import effective_simulation_mapping
from simulate.services.livekit_tool_evaluation import (
    LiveKitToolPreparationError,
    is_livekit_voice_call,
    livekit_tool_input,
    prepare_livekit_tools,
    store_livekit_tools,
)
from simulate.services.scoring_status import (
    REASON_EVAL_GRADING_FAILED,
    REASON_EVAL_RESULT_NOT_SAVED,
    update_eval_config_status_if_changed,
)
from simulate.temporal.types.activities import (
    RunSimulateEvaluationsInput,
    RunSimulateEvaluationsOutput,
    RunToolCallEvaluationInput,
    RunToolCallEvaluationOutput,
)
from simulate.utils.eval_summary import derive_kpi_output_type
from simulate.utils.processing_outcomes import (
    build_skipped_eval_output_payload,
    record_missing_eval_input,
)
from simulate.utils.recording_sources import RECORDING_KEYS, RECORDING_URL_FIELDS
from simulate.utils.stored_transcript_roles import call_actor_label
from simulate.utils.template_rows import is_detached_from_template_row
from simulate.utils.test_execution_utils import (
    accrue_run_eval_cost,
    eval_source,
)
from simulate.utils.verdicts import (
    eval_config_revision,
    has_stored_verdict,
    is_pending_placeholder,
    store_eval_row,
)
from tfc.constants.api_calls import FIX_CHECK_RUN_EVAL_SOURCE
from tfc.logging.temporal import try_activity_info
from tfc.utils.case import to_camel_case, to_snake_case
from tfc.utils.evaluation_denials import EvaluationDenied, record_usage_limit_denial
from tfc.utils.safe_traceback import sanitized_exception_traceback
from tfc.utils.storage_client import server_reachable_url

logger = structlog.get_logger(__name__)


def _usage_run() -> tuple[str, str] | None:
    """The call workflow run this activity is part of, or None when it cannot
    be read.

    A retry of the activity is in the run of its first attempt. A rerun a
    person starts is a new run, also when it reuses the call's row and the
    workflow's id. With no run to key them to, the usage events of this
    attempt get fresh event ids and are billed.
    """
    try:
        info = try_activity_info()
        if info is None or not (info.workflow_id and info.workflow_run_id):
            return None
        return info.workflow_id, info.workflow_run_id
    except Exception:  # noqa: BLE001 - fail open so step-id lookup never blocks eval billing
        log_unreadable_step()
        return None


def _usage_step(
    call_execution, usage_run: tuple[str, str] | None, evaluator: tuple[str, str]
) -> UsageStep | None:
    """One evaluation step of a call, as its usage events are keyed: the call,
    the call workflow run that evaluates it and what evaluates it (an
    evaluation config, or a tool call by its place in the call). None when the
    run is unknown; the step's events then get fresh event ids."""
    if usage_run is None:
        return None
    return {
        "evaluated": ("simulate_call", str(call_execution.id)),
        "run": usage_run,
        "evaluator": evaluator,
    }


# ============================================================================
# EVALUATION ACTIVITIES
# ============================================================================
# NOTE: Evaluation activities are already implemented as Celery tasks with
# @temporal_activity decorator in:
# - simulate.services.test_executor._run_simulate_evaluations_task
# - simulate.tasks.eval_summary_tasks.run_eval_summary_task
#
# These can be called directly from workflows. No additional wrapper needed.
#
# Example usage in workflow:
#   from simulate.services.test_executor import _run_simulate_evaluations_task
#   result = await workflow.execute_activity(
#       _run_simulate_evaluations_task,
#       args=[call_id],
#       start_to_close_timeout=timedelta(minutes=30),
#       task_queue="tasks_xl"
#   )
# ============================================================================


def _current_eval_only_child_rerun_id() -> str | None:
    try:
        info = activity.info()
    except RuntimeError:
        return None
    raw_wf_id = getattr(info, "workflow_id", None)
    if not isinstance(raw_wf_id, str) or not raw_wf_id:
        return None
    from simulate.services.call_rerun import extract_eval_only_child_rerun_id

    return extract_eval_only_child_rerun_id(raw_wf_id)


def _is_persisted_call_execution(call_execution) -> bool:
    return (
        isinstance(call_execution, CallExecution)
        and call_execution.pk is not None
        and not call_execution._state.adding
    )


def _is_eval_only_owner_for_locked_call(
    locked_call: CallExecution,
    child_rerun_id: str | None,
) -> bool:
    if child_rerun_id is None:
        return True
    from simulate.services.call_rerun import is_eval_only_child_owner

    te_row = (
        TestExecution.no_workspace_objects.filter(id=locked_call.test_execution_id)
        .values("status", "execution_metadata")
        .first()
    )
    if te_row is None:
        return False
    return is_eval_only_child_owner(
        call_status=locked_call.status,
        call_metadata=locked_call.call_metadata,
        test_execution_status=te_row["status"],
        test_execution_metadata=te_row["execution_metadata"],
        child_rerun_id=child_rerun_id,
    )


def _enter_analyzing_locked(
    call_id,
    child_rerun_id: str | None,
) -> tuple[bool, str | None]:
    with transaction.atomic():
        locked = CallExecution.objects.select_for_update().get(id=call_id)
        if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
            return False, None
        prior_status = locked.status
        locked.status = CallExecution.CallStatus.ANALYZING
        locked.save(update_fields=["status"])
        return True, prior_status


def _skip_refused_evaluations(
    call_execution_id: str, reason: str, child_rerun_id: str | None
) -> None:
    """Say on every evaluation of a refused call why it has no score.

    The call workflow only logs the refusal and completes the call, which
    would leave the scores empty with nothing to explain it.
    """
    from simulate.temporal.activities.small import (
        _persist_processing_skip_state_locked,
    )
    from simulate.temporal.types.activities import PersistProcessingSkipStateInput

    _persist_processing_skip_state_locked(
        PersistProcessingSkipStateInput(
            call_id=str(call_execution_id),
            processing_skipped=True,
            processing_skip_reason=reason,
            mark_eval_outputs_skipped=True,
        ),
        child_rerun_id,
    )


def _leave_analyzing_on_abort_locked(
    call_id,
    child_rerun_id: str | None,
    prior_status: str | None,
) -> None:
    from simulate.services.call_rerun import (
        EVAL_ONLY_RERUN_ID_KEY,
        resolve_eval_only_prior_status,
    )

    with transaction.atomic():
        locked = CallExecution.objects.select_for_update().filter(id=call_id).first()
        if locked is None or locked.status != CallExecution.CallStatus.ANALYZING:
            return
        meta = locked.call_metadata if isinstance(locked.call_metadata, dict) else {}
        if (
            child_rerun_id is not None
            and meta.get(EVAL_ONLY_RERUN_ID_KEY) != child_rerun_id
        ):
            return
        te_row = (
            TestExecution.no_workspace_objects.filter(id=locked.test_execution_id)
            .values("status")
            .first()
        )
        run_cancelled = te_row is not None and te_row["status"] in (
            TestExecution.ExecutionStatus.CANCELLING,
            TestExecution.ExecutionStatus.CANCELLED,
        )
        target: str
        if run_cancelled:
            target = CallExecution.CallStatus.CANCELLED
        elif child_rerun_id is not None:
            target = resolve_eval_only_prior_status(meta, fallback_status=prior_status)
        else:
            return
        locked.status = target
        locked.save(update_fields=["status"])


@activity.defn(name="run_simulate_evaluations")
async def run_simulate_evaluations(
    input: RunSimulateEvaluationsInput,
) -> RunSimulateEvaluationsOutput:
    """
    Standalone evaluation activity — runs all configured SimulateEvalConfig
    evaluations for a call execution without using TestExecutor.

    Replaces the previous TestExecutor wrapper. Tool evaluation is now handled
    by the separate run_tool_call_evaluation activity.

    Timeout: up to 3 hours (with heartbeats every ~30 seconds)
    Queue: tasks_xl
    """
    close_old_connections()

    from tfc.temporal.common.heartbeat import Heartbeater

    child_rerun_id = _current_eval_only_child_rerun_id()
    cancel_event = threading.Event()
    owner_lost = threading.Event()
    may_have_entered_analyzing = False
    prior_status: str | None = None
    call_execution: CallExecution | None = None

    async with Heartbeater(factor=4) as heartbeater:
        heartbeater.details = (f"running evaluations for {input.call_execution_id}",)

        try:
            activity.logger.info(
                f"Running simulate evaluations for call execution "
                f"{input.call_execution_id}"
            )

            # Check for cancellation before starting
            if activity.is_cancelled():
                activity.logger.info(
                    f"Activity cancelled before starting evaluations for "
                    f"{input.call_execution_id}"
                )
                raise asyncio.CancelledError("Activity cancelled before starting")

            # Fetch call execution asynchronously.
            # The related objects below are consumed inside
            # _run_single_evaluation to build the eval `context_map` — any
            # field accessed there needs to be prefetched here to avoid
            # N+1 queries and sync I/O inside the loop.
            heartbeater.details = ("fetching_call_execution", input.call_execution_id)
            call_execution = await CallExecution.objects.select_related(
                "test_execution",
                "test_execution__agent_definition",
                "test_execution__agent_version",
                "test_execution__run_test",
                "test_execution__run_test__organization",
                "test_execution__run_test__workspace",
                "test_execution__run_test__agent_definition",
                "test_execution__run_test__simulator_agent",
                "test_execution__run_test__prompt_template",
                "agent_version",
                "scenario",
            ).aget(id=input.call_execution_id)

            try:
                from ee.voice.services.result_verification import (
                    verify_stored_call_result_for_eval,
                )
            except ImportError:
                unverified_reason = None
            else:
                unverified_reason = verify_stored_call_result_for_eval(call_execution)
            if unverified_reason is not None:
                activity.logger.warning(
                    "Refusing evaluations for unverified call %s: %s",
                    input.call_execution_id,
                    unverified_reason,
                )
                await sync_to_async(_skip_refused_evaluations)(
                    input.call_execution_id, unverified_reason, child_rerun_id
                )
                return RunSimulateEvaluationsOutput(
                    success=False,
                    error=unverified_reason,
                )

            # Update status to ANALYZING under row lock so stale eval-only
            # children cannot flip restored or superseded calls back.
            may_have_entered_analyzing = True
            entered, prior_status = await sync_to_async(_enter_analyzing_locked)(
                call_execution.id, child_rerun_id
            )
            if not entered:
                may_have_entered_analyzing = False
                activity.logger.info(
                    "Skipped stale eval-only run_simulate_evaluations "
                    f"for {input.call_execution_id}"
                )
                return RunSimulateEvaluationsOutput(success=True)
            call_execution.status = CallExecution.CallStatus.ANALYZING
            activity.logger.info(
                f"Set call execution {input.call_execution_id} status to ANALYZING"
            )

            # Check for cancellation before running evaluations
            if activity.is_cancelled():
                activity.logger.info(
                    f"Activity cancelled before running evaluations for "
                    f"{input.call_execution_id}"
                )
                cancel_event.set()
                if child_rerun_id is None:
                    call_execution.status = CallExecution.CallStatus.CANCELLED
                    await call_execution.asave(update_fields=["status"])
                else:
                    await sync_to_async(_leave_analyzing_on_abort_locked)(
                        call_execution.id, child_rerun_id, prior_status
                    )
                may_have_entered_analyzing = False
                raise asyncio.CancelledError("Activity cancelled before evaluations")

            # Run evaluations standalone (no TestExecutor)
            heartbeater.details = ("running_evaluations", input.call_execution_id)
            usage_run = _usage_run()

            def run_evaluations_sync():
                try:
                    _run_evaluations_standalone(
                        call_execution,
                        eval_config_ids=input.eval_config_ids,
                        skip_existing=input.skip_existing,
                        usage_run=usage_run,
                        child_rerun_id=child_rerun_id,
                        cancel_event=cancel_event,
                        owner_lost=owner_lost,
                    )
                finally:
                    close_old_connections()

            await sync_to_async(run_evaluations_sync, thread_sensitive=False)()

            if owner_lost.is_set() and may_have_entered_analyzing:
                await sync_to_async(_leave_analyzing_on_abort_locked)(
                    call_execution.id, child_rerun_id, prior_status
                )

            # NOTE: Do NOT update status to COMPLETED here!
            # This activity runs in parallel with CSAT calculation.
            # The workflow will update status to COMPLETED after all activities finish.

            activity.logger.info(
                f"Successfully completed simulate evaluations for call execution "
                f"{input.call_execution_id}"
            )
            return RunSimulateEvaluationsOutput(success=True)

        except asyncio.CancelledError:
            cancel_event.set()
            if may_have_entered_analyzing and call_execution is not None:
                try:
                    await sync_to_async(_leave_analyzing_on_abort_locked)(
                        call_execution.id, child_rerun_id, prior_status
                    )
                except Exception:  # noqa: BLE001 - best-effort abort cleanup
                    logger.warning(
                        "eval_abort_analyzing_cleanup_failed",
                        call_execution_id=str(input.call_execution_id),
                    )
            activity.logger.info(
                f"Evaluations cancelled for call execution {input.call_execution_id}"
            )
            raise

        except CallExecution.DoesNotExist:
            activity.logger.error(
                f"Call execution not found for evaluations: {input.call_execution_id}"
            )
            return RunSimulateEvaluationsOutput(
                success=False,
                error=f"Call execution not found: {input.call_execution_id}",
            )

        except Exception as e:
            from model_hub.views.utils.evals import failed_evaluation_reason

            cancel_event.set()
            if may_have_entered_analyzing and call_execution is not None:
                try:
                    await sync_to_async(_leave_analyzing_on_abort_locked)(
                        call_execution.id, child_rerun_id, prior_status
                    )
                except Exception:  # noqa: BLE001 - best-effort abort cleanup
                    logger.warning(
                        "eval_abort_analyzing_cleanup_failed",
                        call_execution_id=str(input.call_execution_id),
                    )
            logger.error(
                "simulate_evaluations_activity_failed",
                call_execution_id=str(input.call_execution_id),
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            return RunSimulateEvaluationsOutput(
                success=False,
                error=failed_evaluation_reason(e),
            )

        finally:
            close_old_connections()


# ============================================================================
# STANDALONE EVALUATION HELPERS
# ============================================================================
# These functions replicate the evaluation logic from TestExecutor without
# depending on the TestExecutor class. They are called by the activities above.
# ============================================================================


def hosted_assistant_recording(call_execution):
    metadata = call_execution.call_metadata or {}
    artifacts = metadata.get("hosted_harness_artifacts") or {}
    recording = artifacts.get("recording_assistant")
    if not isinstance(recording, dict):
        return ""
    return server_reachable_url(recording.get("url") or "")


_EVAL_TOOL_CALL_LIMIT = 50
_EVAL_TOOL_TEXT_LIMIT = 200


def sealed_tool_call_lines(provider_call_data) -> list[str]:
    livekit = (
        provider_call_data.get("livekit")
        if isinstance(provider_call_data, dict)
        else None
    )
    calls = livekit.get("tool_calls") if isinstance(livekit, dict) else None
    if not isinstance(calls, list):
        return []
    lines = []
    for call in calls[:_EVAL_TOOL_CALL_LIMIT]:
        if not isinstance(call, dict):
            continue
        arguments = json.dumps(call.get("arguments") or {}, default=str, sort_keys=True)
        arguments = arguments[:_EVAL_TOOL_TEXT_LIMIT]
        if call.get("refused"):
            outcome = "refused"
        elif call.get("ok") is False:
            outcome = "failed"
        else:
            outcome = "ok"
        error = " ".join(str(call.get("error") or "").split())
        line = f"{call.get('name') or 'unknown_tool'}({arguments}) -> {outcome}"
        if outcome != "ok":
            line += f": {error[:_EVAL_TOOL_TEXT_LIMIT] or 'no error given'}"
        lines.append(line)
    return lines


# What the judges read of one field (``_MAX_CONTEXT_CHARS`` of the evaluators). A
# lower limit here would hide part of a conversation the judge can still read.
MAX_EVAL_TRANSCRIPT_CHARS = 200_000


def _bound_eval_transcript(
    text: str, *, max_chars: int = MAX_EVAL_TRANSCRIPT_CHARS
) -> str:
    """Bound an evaluation transcript to ``max_chars`` while keeping opening and end.

    The text starts with the agent's and the simulator's prompts, so they count too.
    """
    if not text:
        return text
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    marker = "\n... [transcript truncated to fit evaluation budget] ...\n"
    if max_chars <= len(marker) + 2:
        return text[:max_chars]
    remaining = max_chars - len(marker)
    head_len = remaining // 2
    tail_len = remaining - head_len
    return f"{text[:head_len]}{marker}{text[-tail_len:]}"


_PROVIDER_USER_ROLES = frozenset({"user", "human", "customer", "caller", "client"})
_PROVIDER_ASSISTANT_ROLES = frozenset({"assistant", "agent", "bot", "ai", "model"})


def _normalize_provider_speaker_role(raw_role):
    if not isinstance(raw_role, str):
        return None
    role = raw_role.strip().lower()
    if role in _PROVIDER_USER_ROLES:
        return CallTranscript.SpeakerRole.USER
    if role in _PROVIDER_ASSISTANT_ROLES:
        return CallTranscript.SpeakerRole.ASSISTANT
    return None


def _extract_provider_transcript_lines(call_execution, provider, is_outbound):
    """Extract formatted transcript lines from ``provider_call_data`` when
    ``CallTranscript`` rows were not ingested for a voice call."""
    from simulate.utils.speaker_roles import SpeakerRoleResolver

    raw = call_execution.provider_call_data
    if not isinstance(raw, dict) or not raw:
        return []

    containers = []
    for key in ("vapi", "retell", "bland", "livekit", "elevenlabs", "pipecat"):
        nested = raw.get(key)
        if isinstance(nested, dict):
            artifact = nested.get("artifact")
            if isinstance(artifact, dict):
                containers.append(artifact)
            containers.append(nested)
    artifact = raw.get("artifact")
    if isinstance(artifact, dict):
        containers.append(artifact)
    containers.append(raw)

    # 1. Prefer structured message/turn lists so speaker labels align with CallTranscript.
    for container in containers:
        for list_key in (
            "transcript_with_tool_calls",
            "transcript_object",
            "transcripts",
            "messages",
            "transcript",
        ):
            entries = container.get(list_key)
            if not isinstance(entries, list) or not entries:
                continue
            lines = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                content = (
                    entry.get("content")
                    or entry.get("message")
                    or entry.get("text")
                    or ""
                )
                if not isinstance(content, str) or not content.strip():
                    continue
                raw_role = (
                    entry.get("role") or entry.get("speaker") or entry.get("user") or ""
                )
                speaker_role = _normalize_provider_speaker_role(raw_role)
                if speaker_role is None:
                    continue
                eval_role = SpeakerRoleResolver.get_eval_role_label(
                    speaker_role,
                    provider=provider,
                    is_outbound=is_outbound,
                )
                lines.append(f"{eval_role}: {content.strip()}")
            if lines:
                return lines

    # 2. Fall back to flat transcript strings when no structured turns exist.
    for container in containers:
        for str_key in ("transcript", "concatenated_transcript"):
            value = container.get(str_key)
            if isinstance(value, str) and value.strip():
                return [value.strip()]

    return []


def _build_transcript_data(call_execution):
    """
    Build transcript data dict from DB records.

    Assembles transcript text from CallTranscript (VOICE) or ChatMessageModel (TEXT)
    records, and reads recording URLs from call_execution fields.
    """

    transcript_data = {
        "transcript": "",
        "voice_recording": "",
        "assistant_recording": "",
        "customer_recording": "",
        "stereo_recording": "",
        "user_chat_transcript": "",
        "assistant_chat_transcript": "",
    }

    try:
        # Build transcript text from DB records
        is_text = (
            call_execution.simulation_call_type == CallExecution.SimulationCallType.TEXT
        )

        if is_text:
            transcripts = call_execution.chat_messages.order_by(
                *ChatMessageModel.TRANSCRIPT_ORDER
            )
        else:
            transcripts = with_speakers(call_execution.transcripts.all()).order_by(
                "start_time_ms"
            )

        has_db_transcripts = transcripts.exists()
        fallback_voice_lines = []
        if not has_db_transcripts and not is_text:
            from simulate.utils.speaker_roles import SpeakerRoleResolver

            fallback_provider = SpeakerRoleResolver.detect_provider(
                call_execution.provider_call_data,
                call_metadata=call_execution.call_metadata or {},
            )
            fallback_is_outbound = SpeakerRoleResolver.detect_is_outbound(
                call_execution
            )
            fallback_voice_lines = _extract_provider_transcript_lines(
                call_execution,
                provider=fallback_provider,
                is_outbound=fallback_is_outbound,
            )

        if has_db_transcripts or fallback_voice_lines:
            transcript_text = []
            user_chat_transcript_text = []
            assistant_chat_transcript_text = []

            # Add context information for evaluation agent
            from simulate.services.call_metadata_prompts import (
                resolve_call_metadata_prompt,
            )

            context_info = []
            call_metadata = call_execution.call_metadata or {}
            exec_meta = (
                getattr(call_execution.test_execution, "execution_metadata", None)
                if getattr(call_execution, "test_execution_id", None)
                else None
            )
            agent_desc = resolve_call_metadata_prompt(
                call_metadata, "agent_description", execution_metadata=exec_meta
            )
            if agent_desc:
                context_info.append(f"AGENT PROMPT: {agent_desc}")
            dyn_prompt = resolve_call_metadata_prompt(
                call_metadata, "dynamic_prompt", execution_metadata=exec_meta
            )
            if dyn_prompt:
                context_info.append(f"SIMULATOR AGENT PROMPT USED: {dyn_prompt}")
            if call_metadata.get("language"):
                context_info.append(
                    f"LANGUAGE REQUESTED: {call_metadata.get('language')}"
                )
            if call_metadata.get("initial_message"):
                context_info.append(
                    f"INITIAL MESSAGE REQUESTED: {call_metadata.get('initial_message')}"
                )

            if context_info:
                transcript_text.append("=== CALL CONTEXT ===")
                transcript_text.extend(context_info)
                transcript_text.append("=== TRANSCRIPT ===")

            if is_text:
                chat_messages_list = list(transcripts)
                for chat_message in chat_messages_list:
                    if isinstance(chat_message, str):
                        continue
                    if not hasattr(chat_message, "role") or not hasattr(
                        chat_message, "messages"
                    ):
                        continue
                    if chat_message.messages:
                        for message in chat_message.messages:
                            if not isinstance(message, str):
                                message = str(message)
                            transcript_text.append(f"{chat_message.role}: {message}")
                            if chat_message.role == "user":
                                user_chat_transcript_text.append(message)
                            elif chat_message.role == "assistant":
                                assistant_chat_transcript_text.append(message)
            elif has_db_transcripts:
                from simulate.utils.speaker_roles import SpeakerRoleResolver

                provider = SpeakerRoleResolver.detect_provider(
                    call_execution.provider_call_data,
                    call_metadata=call_metadata,
                )
                # Use the resolver's own direction detection, which defaults to
                # outbound on missing metadata. The prior inline check defaulted
                # to inbound, which — combined with a provider that fell back to
                # VAPI — swapped the agent/customer labels on the eval transcript.
                is_outbound = SpeakerRoleResolver.detect_is_outbound(call_execution)
                conversational_roles = SpeakerRoleResolver.get_conversational_roles()
                for transcript in transcripts:
                    if not transcript.content.strip():
                        continue
                    if transcript.speaker_role == CallTranscript.SpeakerRole.ACTOR:
                        speaker = call_actor_label(transcript.speaker_name)
                        transcript_text.append(f"{speaker}: {transcript.content}")
                        continue
                    if transcript.speaker_role not in conversational_roles:
                        continue
                    eval_role = SpeakerRoleResolver.get_eval_role_label(
                        transcript.speaker_role,
                        provider=provider,
                        is_outbound=is_outbound,
                    )
                    transcript_text.append(f"{eval_role}: {transcript.content}")
            else:
                transcript_text.extend(fallback_voice_lines)

            tool_lines = sealed_tool_call_lines(call_execution.provider_call_data)
            if tool_lines:
                transcript_text.append("=== TOOL CALLS ===")
                transcript_text.extend(tool_lines)

            transcript_data["transcript"] = _bound_eval_transcript(
                "\n".join(transcript_text)
            )
            transcript_data["user_chat_transcript"] = _bound_eval_transcript(
                "\n".join(user_chat_transcript_text)
            )
            transcript_data["assistant_chat_transcript"] = _bound_eval_transcript(
                "\n".join(assistant_chat_transcript_text)
            )

        # Read recording URLs from call_execution fields (already stored by Phase 4)
        if call_execution.recording_url:
            transcript_data["voice_recording"] = call_execution.recording_url
        if call_execution.stereo_recording_url:
            transcript_data["stereo_recording"] = call_execution.stereo_recording_url

        # Read assistant/customer recordings from provider_call_data
        if call_execution.provider_call_data:
            for (
                _provider_key,
                provider_data,
            ) in call_execution.provider_call_data.items():
                if not isinstance(provider_data, dict):
                    continue

                # Only consume normalized URLs. Raw artifact URLs may point to
                # provider storage and must not leak into eval inputs.
                recording = provider_data.get("recording", {})
                if isinstance(recording, dict):
                    if (
                        recording.get("assistant")
                        and not transcript_data["assistant_recording"]
                    ):
                        transcript_data["assistant_recording"] = recording["assistant"]
                    if (
                        recording.get("customer")
                        and not transcript_data["customer_recording"]
                    ):
                        transcript_data["customer_recording"] = recording["customer"]
                    if (
                        recording.get("stereo")
                        and not transcript_data["stereo_recording"]
                    ):
                        transcript_data["stereo_recording"] = recording["stereo"]
                    if (
                        recording.get("combined")
                        and not transcript_data["voice_recording"]
                    ):
                        transcript_data["voice_recording"] = recording["combined"]

        if not transcript_data["assistant_recording"]:
            transcript_data["assistant_recording"] = hosted_assistant_recording(
                call_execution
            )

    except Exception as e:
        logger.error(f"Error building transcript data: {str(e)}")
        traceback.print_exc()

    return transcript_data


# Each context_map entry is emitted under BOTH the legacy underscore key
# and the dot-hierarchy key. Saved configs from before 2026-04-13 persist
# underscore strings (`agent_name`), new configs persist the dot form
# (`agent.name`); both must resolve. Keep additions in sync with the
# frontend flatteners in SimulationTestMode.jsx /
# CreateSimulationPreviewMode.jsx and the syntheticEvalVocabulary list in
# CreateRunTestPage.jsx.
CONTEXT_MAP_DOT_ALIASES = {
    "simulation_name": "simulation.name",
    "simulation_type": "simulation.type",
    "simulation_call_type": "simulation.call_type",
    "agent_name": "agent.name",
    "agent_type": "agent.type",
    "agent_provider": "agent.provider",
    "agent_contact_number": "agent.contact_number",
    "agent_model": "agent.model",
    "agent_language": "agent.language",
    "agent_description": "agent.description",
    "persona_name": "persona.name",
    "persona_prompt": "persona.prompt",
    "persona_description": "persona.description",
    "persona_voice_name": "persona.voice_name",
    "persona_model": "persona.model",
    "persona_initial_message": "persona.initial_message",
    "prompt_template": "prompt.name",
    "prompt_template_name": "prompt.name",
    "prompt_template_description": "prompt.description",
    "scenario_info_name": "scenario.info.name",
    "scenario_info_description": "scenario.info.description",
    "scenario_info_type": "scenario.info.type",
    "scenario_info_source": "scenario.info.source",
    "call_summary": "call.summary",
    "ended_reason": "call.ended_reason",
    "duration_seconds": "call.duration_seconds",
    "status": "call.status",
    "phone_number": "call.phone_number",
    "overall_score": "call.overall_score",
    "recording_url": "call.recording_url",
    "stereo_recording_url": "call.stereo_recording_url",
    "response_time": "call.response_time",
    "response_time_ms": "call.response_time_ms",
    "avg_agent_latency": "call.avg_agent_latency",
    "avg_agent_latency_ms": "call.avg_agent_latency_ms",
    "avg_latency_ms": "call.avg_latency_ms",
    "avg_stop_time_after_interruption": "call.avg_stop_time_after_interruption",
    "avg_stop_time_after_interruption_ms": "call.avg_stop_time_after_interruption_ms",
    "user_interruption_count": "call.user_interruption_count",
    "user_interruption_rate": "call.user_interruption_rate",
    "user_wpm": "call.user_wpm",
    "bot_wpm": "call.bot_wpm",
    "talk_ratio": "call.talk_ratio",
    "ai_interruption_count": "call.ai_interruption_count",
    "ai_interruption_rate": "call.ai_interruption_rate",
    "total_tokens": "call.total_tokens",
    "input_tokens": "call.input_tokens",
    "output_tokens": "call.output_tokens",
    "turn_count": "call.turn_count",
    "agent_talk_percentage": "call.agent_talk_percentage",
    "csat_score": "call.csat_score",
    "cost_cents": "call.cost_cents",
    "customer_cost_cents": "call.customer_cost_cents",
    "provider": "call.provider",
}


# Local sibling of `tracer.utils.eval._walk_raw_log`; adds attribute access.
PATH_MISSING = object()
_STEP_MISS = object()


def stringify_leaf(v):
    return "" if v is None else str(v)


# Blocked at both attribute and dict-key layers to keep secret-shaped values out of eval prompts.
_BLOCKED_ATTRS = frozenset(
    {
        "api_key",
        "api_secret",
        "secret",
        "secret_key",
        "password",
        "token",
        "access_token",
        "refresh_token",
        "access_key",
        "private_key",
        "credentials",
        "credentials_legacy",
    }
)


def _as_shown(name, value):
    """`value` as an evaluation reads it: the agent's header values and endpoint URL are
    masked as on its page, the URL also inside a version snapshot."""
    if name == "websocket_headers":
        return mask_websocket_headers(value)
    if name == "websocket_url" and isinstance(value, str):
        return mask_websocket_url(value)
    if isinstance(value, dict) and isinstance(value.get("websocket_url"), str):
        return {**value, "websocket_url": mask_websocket_url(value["websocket_url"])}
    return value


# Stored records of a hosted run and of an agent version that name the agent's
# endpoint URL, and the keys they name it under.
_AGENT_RECORDS = frozenset({"payload", "document", "agent_payload"})
_ENDPOINT_URL_KEYS = frozenset(
    {
        "url",
        "endpoint",
        "endpoint_url",
        "websocket_url",
        "source_target_id",
        "provider_target_id",
    }
)


def _record_as_shown(value):
    """A copy of a stored record as an evaluation reads it: its endpoint URLs are
    masked as on the agent's page."""
    if isinstance(value, dict):
        return {
            key: mask_websocket_url(item)
            if key in _ENDPOINT_URL_KEYS and isinstance(item, str) and "://" in item
            else _record_as_shown(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_record_as_shown(item) for item in value]
    return value


def _step_segment(current, part):
    """One hop through `current`: dict key / list index / attribute, with snake<->camel coercion."""
    if current is None:
        return _STEP_MISS
    candidates = (part, to_snake_case(part), to_camel_case(part))
    if any(c in _BLOCKED_ATTRS for c in candidates):
        return _STEP_MISS
    if isinstance(current, dict):
        for candidate in candidates:
            if candidate in current:
                return _as_shown(candidate, current[candidate])
        return _STEP_MISS
    if isinstance(current, list):
        try:
            return current[int(part)]
        except (ValueError, IndexError):
            return _STEP_MISS
    # Reject dunder / private attrs and callables to block escapes to module globals.
    if part.startswith("_"):
        return _STEP_MISS
    for candidate in candidates:
        if hasattr(current, candidate):
            value = getattr(current, candidate)
            if callable(value):
                return _STEP_MISS
            if candidate in _AGENT_RECORDS:
                value = _record_as_shown(value)
            return _as_shown(candidate, value)
    return _STEP_MISS


_MAX_PATH_SEGMENTS = 32  # cap traversal depth to bound FK descriptor chains


def walk_subject_path(subjects, path):
    """Resolve a dotted path against any registered subject root at any depth."""
    if not isinstance(path, str) or not path:
        return PATH_MISSING
    if path.count(".") + 1 > _MAX_PATH_SEGMENTS:
        return PATH_MISSING
    head, _, rest = path.partition(".")
    if head in subjects:
        current = subjects[head]
    else:
        current = _STEP_MISS
        for root in subjects.values():
            stepped = _step_segment(root, head)
            if stepped is not _STEP_MISS:
                current = stepped
                break
        if current is _STEP_MISS:
            return PATH_MISSING
    if not rest:
        return current
    for part in rest.split("."):
        current = _step_segment(current, part)
        if current is _STEP_MISS:
            return None
    return current


# Runtime keys built by `_build_transcript_data` (not on the CallExecution
# model). Mapping translates the dot-form a new frontend config emits into
# the transcript_data key the resolver already knows how to look up.
TRANSCRIPT_DOT_ALIASES = {
    "call.transcript": "transcript",
    "call.voice_recording": "voice_recording",
    "call.stereo_recording": "stereo_recording",
    "call.assistant_recording": "assistant_recording",
    "call.customer_recording": "customer_recording",
    "call.user_chat_transcript": "user_chat_transcript",
    "call.assistant_chat_transcript": "assistant_chat_transcript",
    # agent_prompt is resolved from the agent_version snapshot, not
    # transcript_data — handled inline in _run_single_evaluation.
    "call.agent_prompt": "agent_prompt",
}

# Recording variable sources (bare transcript_data keys + their dot-form
# aliases). An eval variable bound to one of these that resolves empty gets an
# actionable error instead of the eval engine's opaque "No input received".
_RECORDING_KEYS = RECORDING_KEYS
_RECORDING_SOURCES = _RECORDING_KEYS | frozenset(
    dot for dot, legacy in TRANSCRIPT_DOT_ALIASES.items() if legacy in _RECORDING_KEYS
)


def assert_recording_slot_available(
    mapping_key, source_value, resolved_value, transcript_data
):
    """Raise an actionable error when an eval variable is mapped to a recording
    the call has no audio for. Without this the eval engine only reports an
    opaque "No input received for '<var>'".
    """
    if source_value not in _RECORDING_SOURCES or resolved_value:
        return
    available = sorted(k for k in _RECORDING_KEYS if transcript_data.get(k))
    if not available:
        raise EvalConfigError(
            f"'{mapping_key}' is mapped to '{source_value}', but this call has no "
            f"recordings. Choose an input that meets this eval's requirements."
        )
    reason = (
        "this call only has a combined recording"
        if available == ["voice_recording"]
        else "this call's provider did not produce that recording track"
    )
    hint = f"Available recordings: {', '.join(available)}."
    raise EvalConfigError(
        f"'{mapping_key}' is mapped to '{source_value}', but this call has no such "
        f"recording ({reason}). {hint} Choose a recording that meets this eval's "
        f"input requirements."
    )


def build_simulation_context_map(call_execution, agent_version):
    """
    Build a flat {key: string} map of simulation context that eval configs
    can bind variables to. The key set is the contract with the frontend
    variable-mapping dropdown in `SimulationTestMode.jsx`; only keys present
    here are resolvable at run time. All FK access relies on the
    select_related in `run_simulate_evaluations` — do NOT add fields here
    without also prefetching them there.

    Each logical field is exposed under BOTH its legacy underscore key
    (`agent_name`) and its dot-hierarchy key (`agent.name`) so pre-migration
    saved eval configs and new dot-notation configs both resolve.

    Also returns a `subjects` dispatch table for the walker; both come from
    the same FK-chain walk.
    """
    test_execution = call_execution.test_execution
    run_test = test_execution.run_test
    agent_def = test_execution.agent_definition or run_test.agent_definition
    simulator_agent = run_test.simulator_agent
    prompt_template = run_test.prompt_template
    config_snapshot = (
        agent_version.configuration_snapshot
        if agent_version and agent_version.configuration_snapshot
        else {}
    )

    def _s(v):
        return "" if v is None else str(v)

    # Call-level keys use the raw CallExecution field names so they line up
    # with what the frontend dropdown shows (SimulationTestMode.jsx feeds
    # raw `canonicalEntries(callData)` into the callDetail table). Hand-
    # flattened keys below (simulation_*, agent_*, persona_*, prompt_*)
    # match the explicit flattening block in the frontend, not the raw
    # serializer field names.
    conv_metrics = call_execution.conversation_metrics_data or {}
    # Cross-modality fallbacks: voice fields live on model, chat in conv_metrics.
    _cm_lat = conv_metrics.get("avg_latency_ms")
    _cm_atp = conv_metrics.get("agent_talk_percentage")
    _cm_csat = conv_metrics.get("csat_score")
    _tr = call_execution.talk_ratio
    _rtm = call_execution.response_time_ms
    _aal = call_execution.avg_agent_latency_ms
    rtm = _rtm if _rtm is not None else _cm_lat
    agent_latency_ms = _aal if _aal is not None else _cm_lat
    avg_latency_ms = _cm_lat if _cm_lat is not None else agent_latency_ms
    talk_ratio = (
        _tr if _tr is not None else (_cm_atp / 100.0 if _cm_atp is not None else None)
    )
    agent_talk_percentage = (
        _cm_atp if _cm_atp is not None else (_tr * 100.0 if _tr is not None else None)
    )
    csat_score = _cm_csat if _cm_csat is not None else call_execution.overall_score
    response_time_seconds = rtm / 1000.0 if rtm is not None else None
    from simulate.serializers.test_execution import CallExecutionDetailSerializer

    _detail_serializer = CallExecutionDetailSerializer()
    provider_name = _detail_serializer.get_provider(call_execution)

    ctx = {
        "simulation_name": _s(run_test.name),
        "simulation_type": _s(run_test.source_type),
        "call_summary": _s(call_execution.call_summary),
        "ended_reason": _s(call_execution.ended_reason),
        "duration_seconds": _s(call_execution.duration_seconds),
        "duration": _s(_detail_serializer.get_duration(call_execution)),
        "call_type": _s(_detail_serializer.get_call_type(call_execution)),
        # Addressed for a server-side fetch; an unreachable URL is sniffed as text.
        **{
            key: _s(server_reachable_url(getattr(call_execution, field) or ""))
            for key, field in RECORDING_URL_FIELDS.items()
        },
        "status": _s(call_execution.status),
        "simulation_call_type": _s(call_execution.simulation_call_type),
        "phone_number": _s(call_execution.phone_number),
        "overall_score": _s(call_execution.overall_score),
        "response_time": _s(response_time_seconds),
        "response_time_ms": _s(rtm),
        "avg_agent_latency": _s(agent_latency_ms),
        "avg_agent_latency_ms": _s(agent_latency_ms),
        "avg_latency_ms": _s(avg_latency_ms),
        "avg_stop_time_after_interruption": _s(
            call_execution.avg_stop_time_after_interruption_ms
        ),
        "avg_stop_time_after_interruption_ms": _s(
            call_execution.avg_stop_time_after_interruption_ms
        ),
        "user_interruption_count": _s(call_execution.user_interruption_count),
        "user_interruption_rate": _s(call_execution.user_interruption_rate),
        "user_wpm": _s(call_execution.user_wpm),
        "bot_wpm": _s(call_execution.bot_wpm),
        "talk_ratio": _s(talk_ratio),
        "ai_interruption_count": _s(call_execution.ai_interruption_count),
        "ai_interruption_rate": _s(call_execution.ai_interruption_rate),
        "total_tokens": _s(conv_metrics.get("total_tokens")),
        "input_tokens": _s(conv_metrics.get("input_tokens")),
        "output_tokens": _s(conv_metrics.get("output_tokens")),
        "turn_count": _s(conv_metrics.get("turn_count")),
        "agent_talk_percentage": _s(agent_talk_percentage),
        "csat_score": _s(csat_score),
        "cost_cents": _s(call_execution.cost_cents),
        "customer_cost_cents": _s(call_execution.customer_cost_cents),
        "provider": _s(provider_name),
    }

    if agent_def:
        ctx["agent_name"] = _s(agent_def.agent_name)
        ctx["agent_type"] = _s(agent_def.agent_type)
        ctx["agent_provider"] = _s(agent_def.provider)
        ctx["agent_contact_number"] = _s(agent_def.contact_number)
        ctx["agent_language"] = _s(agent_def.language)
        ctx["agent_description"] = _s(getattr(agent_def, "description", ""))
        ctx["agent_model"] = _s(getattr(agent_def, "model", ""))

    # Snapshot fields override the live AgentDefinition when present, so
    # evals see the exact prompt/model the call actually ran with instead
    # of whatever the definition has drifted to since.
    if config_snapshot:
        snap_model = config_snapshot.get("model")
        snap_desc = config_snapshot.get("description")
        if snap_model:
            ctx["agent_model"] = _s(snap_model)
        if snap_desc:
            ctx["agent_description"] = _s(snap_desc)

    ctx.setdefault("agent_model", "")
    ctx.setdefault("agent_description", "")

    if simulator_agent:
        ctx["persona_name"] = _s(simulator_agent.name)
        ctx["persona_prompt"] = _s(simulator_agent.prompt)
        # Back-compat alias: the UI dropdown has historically shown
        # "persona_description" (serializer exposed `prompt` under a
        # `description` alias). Keep the mapping value resolvable.
        ctx["persona_description"] = _s(simulator_agent.prompt)
        ctx["persona_voice_name"] = _s(simulator_agent.voice_name)
        ctx["persona_model"] = _s(simulator_agent.model)
        ctx["persona_initial_message"] = _s(simulator_agent.initial_message)

    if prompt_template:
        ctx["prompt_template_name"] = _s(prompt_template.name)
        ctx["prompt_template_description"] = _s(prompt_template.description)
        # Back-compat alias: the frontend flattens this as "prompt_template".
        ctx["prompt_template"] = _s(prompt_template.name)

    # Scenario-row metadata (Scenarios FK on CallExecution). Dataset cell
    # values are still resolved via the scenario-column-UUID branch in the
    # main loop — these keys only cover the Scenarios row itself, prefixed
    # `scenario_info_` so they don't collide with user-named dataset
    # columns like `scenario_name`.
    scenario = getattr(call_execution, "scenario", None)
    if scenario:
        ctx["scenario_info_name"] = _s(scenario.name)
        ctx["scenario_info_description"] = _s(scenario.description)
        ctx["scenario_info_type"] = _s(scenario.scenario_type)
        ctx["scenario_info_source"] = _s(scenario.source)

    ctx["simulator_agent_name"] = _s(simulator_agent.name) if simulator_agent else ""
    ctx["agent_definition_used_name"] = _s(agent_def.agent_name) if agent_def else ""
    ctx["scenario"] = _s(scenario.name) if scenario else ""

    for underscore_key, dot_key in CONTEXT_MAP_DOT_ALIASES.items():
        if underscore_key in ctx:
            ctx[dot_key] = ctx[underscore_key]

    try:
        scenario_columns_subject = (
            _detail_serializer.get_scenario_columns(call_execution) or {}
        )
        scenario_graph_subject = (
            _detail_serializer.get_scenario_graph(call_execution) or {}
        )
    except Exception:
        logger.warning(
            "eval_ctx.subject_build_failed",
            call_execution_id=str(call_execution.id),
            exc_info=True,
        )
        scenario_columns_subject = scenario_graph_subject = {}

    # Walker dispatch roots; order is load-bearing (`call` first for bare heads).
    subjects = {
        "call": call_execution,
        "agent": agent_def,
        "agent_version": agent_version,
        "persona": simulator_agent,
        "prompt": prompt_template,
        "scenario": scenario,
        "scenario_columns": scenario_columns_subject,
        "scenario_graph": scenario_graph_subject,
        "simulation": run_test,
    }
    return ctx, subjects


def _run_single_evaluation(
    eval_config,
    call_execution,
    transcript_data,
    usage_run=None,
    *,
    child_rerun_id: str | None = None,
    cancel_event=None,
    owner_lost=None,
):
    """
    Run a single SimulateEvalConfig evaluation.

    Replicates TestExecutor._run_single_simulate_evaluation() logic.
    ``usage_run`` is the call workflow run the evaluation is part of. Its
    usage event is keyed to the call, that run and the config, so an
    evaluation the activity runs again after a retry is billed once. So is
    the localization of each error localization task it makes (the playground
    task run_eval_func makes and the call's own task), each keyed to that
    step and its task source.
    """
    from model_hub.models.choices import StatusType
    from model_hub.models.develop_dataset import Cell, Column
    from model_hub.tasks.user_evaluation import trigger_error_localization_for_simulate
    from model_hub.views.utils.evals import failed_evaluation_reason, run_eval_func
    from simulate.models import Scenarios
    from simulate.models.scenarios import (
        run_test_column_scope,
        run_test_scenario_scope,
    )

    try:
        close_old_connections()

        eval_template = eval_config.eval_template

        # Prepare mapping with transcript and recording data
        mapping = effective_simulation_mapping(eval_template, eval_config.mapping or {})

        # Get scenario column order
        scenario_ids = call_execution.test_execution.scenario_ids or []
        scenario_column_order_qs = (
            Scenarios.objects.filter(
                run_test_scenario_scope(call_execution.test_execution.run_test),
                id__in=scenario_ids,
                deleted=False,
            )
            .select_related("dataset")
            .values_list("dataset__column_order", flat=True)
            if scenario_ids
            else ()
        )
        scenario_column_order_list = [
            col
            for order in scenario_column_order_qs
            if isinstance(order, (list, tuple))
            for col in order
        ]

        # Get agent_version with fallback
        # Prefer test_execution.agent_definition, fallback to run_test.agent_definition
        agent_version = call_execution.agent_version
        if not agent_version:
            agent_def = call_execution.test_execution.agent_definition
            if not agent_def:
                agent_def = call_execution.test_execution.run_test.agent_definition
            if agent_def:
                agent_version = agent_def.latest_version

        # Pre-fetch data to avoid N+1 queries inside the loop
        known_keys = {
            "transcript",
            "user_chat_transcript",
            "assistant_chat_transcript",
            "agent_prompt",
        } | RECORDING_KEYS
        scenario_column_order_set = set(scenario_column_order_list)

        # Build the simulation-context map. These keys are exposed to the
        # eval variable-mapping dropdown in the frontend
        # (SimulationTestMode.jsx) so users can evaluate against agent,
        # persona, prompt, and call metadata — not just transcripts and
        # scenario columns. The keys here MUST stay in sync with what the
        # frontend flattens; when adding a new key, add it in both places.
        context_map, subjects = build_simulation_context_map(
            call_execution, agent_version
        )

        # Collect column IDs that need cell lookups vs mismatch lookups
        cell_column_ids = []
        mismatch_column_ids = []
        for value in mapping.values():
            if not value or value == "" or value in known_keys:
                continue
            if value in TRANSCRIPT_DOT_ALIASES:
                continue
            if value in context_map:
                continue
            if value in scenario_column_order_set:
                cell_column_ids.append(value)
            elif walk_subject_path(subjects, value) is not PATH_MISSING:
                continue
            else:
                mismatch_column_ids.append(value)

        # Batch-fetch cells for scenario columns
        cells_by_column = {}
        metadata = call_execution.call_metadata or {}
        row_id = (
            None
            if is_detached_from_template_row(metadata, call_execution)
            else (getattr(call_execution, "row_id", None) or metadata.get("row_id"))
        )
        if row_id and cell_column_ids:
            for cell in Cell.objects.filter(
                row=row_id, column__in=cell_column_ids, deleted=False
            ):
                cells_by_column[str(cell.column_id)] = cell.value

        # Batch-fetch columns for mismatch detection
        columns_by_id = {}
        if mismatch_column_ids:
            for col in Column.objects.select_related("dataset").filter(
                run_test_column_scope(call_execution.test_execution.run_test),
                id__in=mismatch_column_ids,
                deleted=False,
            ):
                columns_by_id[str(col.id)] = col

        # Batch-fetch scenarios by dataset for mismatch columns
        dataset_ids = [
            col.dataset_id for col in columns_by_id.values() if col.dataset_id
        ]
        scenario_by_dataset = {}
        if dataset_ids:
            for scn in Scenarios.objects.filter(
                run_test_scenario_scope(call_execution.test_execution.run_test),
                dataset_id__in=dataset_ids,
            ):
                scenario_by_dataset[scn.dataset_id] = scn

        # Pre-fetch test scenario names (used in mismatch error messages)
        test_scenarios = (
            list(
                Scenarios.objects.filter(
                    run_test_scenario_scope(call_execution.test_execution.run_test),
                    id__in=scenario_ids,
                    deleted=False,
                ).values_list("name", flat=True)
            )
            if scenario_ids
            else []
        )
        test_scenarios_str = (
            ", ".join(test_scenarios) if test_scenarios else "unknown scenarios"
        )

        # Build updated mapping
        updated_mapping = {}
        for key, value in mapping.items():
            if not value or value == "":
                continue

            if value == "transcript":
                updated_mapping[key] = transcript_data["transcript"]
            elif value in RECORDING_KEYS:
                updated_mapping[key] = transcript_data[value]
            elif value == "user_chat_transcript":
                updated_mapping[key] = transcript_data["user_chat_transcript"]
            elif value == "assistant_chat_transcript":
                updated_mapping[key] = transcript_data["assistant_chat_transcript"]
            elif value == "agent_prompt":
                if agent_version and agent_version.configuration_snapshot:
                    snapshot = agent_version.configuration_snapshot
                    updated_mapping[key] = snapshot.get("description", "")
                else:
                    updated_mapping[key] = ""
            elif value in TRANSCRIPT_DOT_ALIASES:
                # Resolve dot-form aliases back to transcript_data / the
                # agent snapshot. Keeps the branches for the legacy
                # underscore keys above untouched.
                legacy_key = TRANSCRIPT_DOT_ALIASES[value]
                if legacy_key == "agent_prompt":
                    if agent_version and agent_version.configuration_snapshot:
                        snapshot = agent_version.configuration_snapshot
                        updated_mapping[key] = snapshot.get("description", "")
                    else:
                        updated_mapping[key] = ""
                else:
                    updated_mapping[key] = transcript_data.get(legacy_key, "")
            elif value in context_map:
                updated_mapping[key] = context_map[value]
            elif value in scenario_column_order_set:
                if not row_id:
                    updated_mapping[key] = ""
                    continue
                updated_mapping[key] = cells_by_column.get(value, "")
            elif (walked := walk_subject_path(subjects, value)) is not PATH_MISSING:
                updated_mapping[key] = stringify_leaf(walked)
            else:
                # Check if it's a valid column from a different scenario (mismatch)
                column_obj = columns_by_id.get(value)
                column_name = column_obj.name if column_obj else None
                column_scenario_name = None
                if column_obj and column_obj.dataset_id:
                    col_scenario = scenario_by_dataset.get(column_obj.dataset_id)
                    if col_scenario:
                        column_scenario_name = col_scenario.name

                if column_name and column_scenario_name:
                    error_message = (
                        f"Column mapping mismatch: The evaluation '{eval_config.name}' uses column '{column_name}' "
                        f"from scenario '{column_scenario_name}', but the test is running with different scenario(s): [{test_scenarios_str}]. "
                        f"Please reconfigure the evaluation to use columns from the test scenarios."
                    )
                else:
                    error_message = (
                        f"Column mapping mismatch: Column '{value}' is not available in the test scenario(s): [{test_scenarios_str}]. "
                        f"Please reconfigure the evaluation '{eval_config.name}' to use valid columns."
                    )

                logger.warning(
                    f"Error running evaluation {eval_config.id}: Invalid column mapping. "
                    f"Key: '{key}', Value: '{value}'"
                )

                error_result = {
                    "reason": error_message,
                    "error": "error",
                    "name": eval_config.name,
                    "timestamp": timezone.now().isoformat(),
                    "output": None,
                    "output_type": derive_kpi_output_type(eval_template),
                    "status": StatusType.FAILED.value,
                }
                if _is_persisted_call_execution(call_execution):
                    with transaction.atomic():
                        locked = CallExecution.objects.select_for_update().get(
                            id=call_execution.pk
                        )
                        if cancel_event is not None and cancel_event.is_set():
                            return
                        if not _is_eval_only_owner_for_locked_call(
                            locked, child_rerun_id
                        ):
                            if owner_lost is not None:
                                owner_lost.set()
                            return
                        locked_outputs = (
                            dict(locked.eval_outputs)
                            if isinstance(locked.eval_outputs, dict)
                            else {}
                        )
                        if store_eval_row(
                            locked_outputs, str(eval_config.id), error_result
                        ):
                            locked.eval_outputs = locked_outputs
                            locked.save(update_fields=["eval_outputs"])
                    call_execution.eval_outputs = locked_outputs
                else:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if not call_execution.eval_outputs:
                        call_execution.eval_outputs = {}
                    if store_eval_row(
                        call_execution.eval_outputs, str(eval_config.id), error_result
                    ):
                        call_execution.save(update_fields=["eval_outputs"])

                update_eval_config_status_if_changed(
                    eval_config, StatusType.FAILED.value
                )

                raise EvalConfigError(error_message)

        # A recording variable that resolved empty (e.g. stereo on a
        # combined-only provider) fails here with an actionable message instead
        # of an opaque "No input received" from the eval engine downstream.
        for map_key, map_value in mapping.items():
            assert_recording_slot_available(
                map_key, map_value, updated_mapping.get(map_key), transcript_data
            )

        # Prepare config and run evaluation
        config = eval_config.config.copy() if eval_config.config else {}
        organization = call_execution.test_execution.run_test.organization

        # Build call_context for data_injection support — gives the eval
        # agent access to the full call data via explore_trace tool.
        # Only built when the eval's data_injection.call_context flag is on,
        # because the payload contains PII (phone_number, recording_url) and
        # we shouldn't ship it into the LLM prompt unless explicitly enabled.
        from common.utils.data_injection import is_enabled as _di_enabled

        _di_cfg = (
            (config or {}).get("run_config", {}).get("data_injection")
            or (config or {}).get("data_injection")
            or {}
        )
        _call_context = None
        if _di_enabled(_di_cfg, "call_context"):
            _call_context = {
                "id": str(call_execution.id),
                "status": call_execution.status,
                "call_type": call_execution.call_type,
                "simulation_call_type": call_execution.simulation_call_type,
                "phone_number": call_execution.phone_number,
                "started_at": str(call_execution.started_at)
                if call_execution.started_at
                else None,
                "ended_at": str(call_execution.ended_at)
                if call_execution.ended_at
                else None,
                "duration_seconds": call_execution.duration_seconds,
                "recording_url": call_execution.recording_url,
                "call_summary": call_execution.call_summary,
                "ended_reason": call_execution.ended_reason,
                "error_message": call_execution.error_message,
                "message_count": call_execution.message_count,
                "overall_score": float(call_execution.overall_score)
                if call_execution.overall_score is not None
                else None,
            }
        # A hosted call adds its scenario for an eval that reads it; any other eval keeps the block above.
        from simulate.services.harness_call_context import (
            call_context_for,
            is_harness_call,
        )
        from simulate.services.harness_evals import resolve_simulation_eval_model

        effective_model = resolve_simulation_eval_model(
            eval_config.model, eval_config.mapping
        )
        if is_harness_call(call_execution):
            _call_context = (
                call_context_for(call_execution, config, eval_template, effective_model)
                or _call_context
            )

        source = eval_source(call_execution.test_execution_id)
        # A fix's check run counts what its evals bill, and nobody reads its localizer.
        check_run = source == FIX_CHECK_RUN_EVAL_SOURCE
        usage_step = _usage_step(
            call_execution,
            usage_run,
            ("simulate_eval_config", str(eval_config.id)),
        )
        if (cancel_event is not None and cancel_event.is_set()) or (
            owner_lost is not None and owner_lost.is_set()
        ):
            return

        def _not_stopped() -> bool:
            return not (
                (cancel_event is not None and cancel_event.is_set())
                or (owner_lost is not None and owner_lost.is_set())
            )

        eval_result = run_with_rate_limit_retry(
            lambda: run_eval_func(
                config=config,
                mappings=updated_mapping,
                template=eval_template,
                org=organization,
                model=effective_model,
                kb_id=resolve_eval_config_kb_id(eval_config),
                error_localizer=eval_config.error_localizer and not check_run,
                workspace=call_execution.test_execution.run_test.workspace,
                source=source,
                call_context=_call_context,
                usage_properties={
                    "test_execution_id": str(call_execution.test_execution_id),
                    "call_execution_id": str(call_execution.id),
                },
                on_billed=partial(
                    accrue_run_eval_cost, call_execution.test_execution_id
                ),
                usage_step=usage_step,
            ),
            before_retry=_not_stopped,
            # A cancelled call stops waiting at once instead of sleeping out the reset.
            sleep=cancel_event.wait if cancel_event is not None else time.sleep,
            call_execution_id=str(call_execution.id),
            eval_config_id=str(eval_config.id),
        )

        if isinstance(eval_result, str):
            # The string is not recorded: each failure gets the backend's own
            # fixed text, which the shared reason keeps.
            from tfc.utils.error_codes import get_error_message

            if "insufficient_credits" in eval_result.lower():
                raise EvalConfigError(get_error_message("INSUFFICIENT_CREDITS"))
            if "limit reached" in eval_result.lower():
                raise EvalConfigError(get_error_message("RATE_LIMIT_REACHED"))
            raise EvalConfigError(
                "Evaluation failed. Please contact Future AGI support."
            )

        # Store evaluation result
        if eval_result:
            eval_output = eval_result.get("output")
            eval_reason = eval_result.get("reason", "")
            verdict_row = {
                "output": eval_output,
                "reason": eval_reason,
                "output_type": eval_result.get("output_type"),
                "name": eval_config.name,
                "eval_revision": eval_config_revision(eval_config),
            }

            if _is_persisted_call_execution(call_execution):
                with transaction.atomic():
                    locked = CallExecution.objects.select_for_update().get(
                        id=call_execution.pk
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                        if owner_lost is not None:
                            owner_lost.set()
                        return
                    locked_outputs = (
                        dict(locked.eval_outputs)
                        if isinstance(locked.eval_outputs, dict)
                        else {}
                    )
                    store_eval_row(locked_outputs, str(eval_config.id), verdict_row)
                    locked.eval_outputs = locked_outputs
                    locked.save(update_fields=["eval_outputs"])
                call_execution.eval_outputs = locked_outputs
            else:
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not call_execution.eval_outputs:
                    call_execution.eval_outputs = {}
                store_eval_row(
                    call_execution.eval_outputs, str(eval_config.id), verdict_row
                )
                call_execution.save(update_fields=["eval_outputs"])

            from model_hub.services.error_localizer_service import (
                error_localizer_enabled,
            )

            el_enabled = error_localizer_enabled(eval_config)
            if el_enabled and not check_run and eval_output is not None:
                try:
                    trigger_error_localization_for_simulate(
                        eval_template=eval_template,
                        call_execution=call_execution,
                        eval_config=eval_config,
                        value=eval_output,
                        mapping=updated_mapping,
                        eval_explanation=eval_reason,
                        log_id=None,
                        usage_event_id=step_event_id(
                            error_localizer_step(usage_step, "simulate")
                        ),
                    )
                except Exception as e:
                    logger.error(
                        "error_localization_trigger_failed",
                        eval_config_id=str(eval_config.id),
                        error=str(e),
                    )

            update_eval_config_status_if_changed(
                eval_config, StatusType.COMPLETED.value
            )

    except EvaluationDenied as denial:
        record_evaluation_denial(
            call_execution,
            eval_config,
            denial,
            child_rerun_id=child_rerun_id,
            cancel_event=cancel_event,
            owner_lost=owner_lost,
        )
        raise
    except MissingEvalInputError as missing:
        # An empty input on this call: not graded, and not an error.
        record_missing_eval_input(
            call_execution,
            eval_config,
            missing,
            child_rerun_id=child_rerun_id,
            cancel_event=cancel_event,
            owner_lost=owner_lost,
        )
        logger.info(
            "simulate_eval_input_missing",
            call_execution_id=str(call_execution.id),
            eval_config_id=str(eval_config.id),
            fields=list(missing.fields),
        )
    except Exception as e:
        # The judge's text can quote a provider's reply: log the class only.
        logger.error(
            "simulate_evaluation_failed",
            eval_config_id=str(eval_config.id),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )

        error_result = {
            "reason": failed_evaluation_reason(e),
            "error": "error",
            "name": eval_config.name,
            "timestamp": timezone.now().isoformat(),
            "output": None,
            "output_type": derive_kpi_output_type(eval_config.eval_template),
            "status": StatusType.FAILED.value,
        }
        if _is_persisted_call_execution(call_execution):
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=call_execution.pk
                )
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                    if owner_lost is not None:
                        owner_lost.set()
                    return
                locked_outputs = (
                    dict(locked.eval_outputs)
                    if isinstance(locked.eval_outputs, dict)
                    else {}
                )
                if store_eval_row(locked_outputs, str(eval_config.id), error_result):
                    locked.eval_outputs = locked_outputs
                    locked.save(update_fields=["eval_outputs"])
            call_execution.eval_outputs = locked_outputs
        else:
            if cancel_event is not None and cancel_event.is_set():
                return
            if not call_execution.eval_outputs:
                call_execution.eval_outputs = {}
            if store_eval_row(
                call_execution.eval_outputs, str(eval_config.id), error_result
            ):
                call_execution.save(update_fields=["eval_outputs"])

        update_eval_config_status_if_changed(eval_config, StatusType.FAILED.value)

        raise


def _build_failed_eval_row(
    eval_config, *, reason: str, timestamp: str
) -> dict[str, Any]:
    from model_hub.models.choices import StatusType

    return {
        "reason": reason,
        "error": "error",
        "name": eval_config.name,
        "timestamp": timestamp,
        "output": None,
        "output_type": derive_kpi_output_type(eval_config.eval_template),
        "status": StatusType.FAILED.value,
    }


def _has_existing_eval_row(existing: Any) -> bool:
    """True for any non-empty dict row (verdicts, harness, Failed, skipped, pending)."""
    return isinstance(existing, dict) and bool(existing)


def _staged_at_token(call_metadata: Any) -> Any:
    from simulate.services.call_rerun import EVAL_ONLY_STAGED_AT_KEY

    return (
        call_metadata.get(EVAL_ONLY_STAGED_AT_KEY)
        if isinstance(call_metadata, dict)
        else None
    )


def _can_write_standalone_failure_rows(
    locked_call: CallExecution | None,
    te_row: Mapping[str, Any] | None,
    *,
    initial_staged_at: Any = None,
) -> bool:
    """Inside-lock gate for standalone failure-row fallback and recovery."""
    from simulate.models import TestExecution
    from simulate.services.call_rerun import _CALL_PHASE_STATUSES

    if locked_call is None or te_row is None:
        return False
    if te_row["status"] in (
        TestExecution.ExecutionStatus.CANCELLING,
        TestExecution.ExecutionStatus.CANCELLED,
    ):
        return False
    if locked_call.status in _CALL_PHASE_STATUSES:
        return False
    if _staged_at_token(locked_call.call_metadata) != initial_staged_at:
        return False
    return True


def _check_eval_completion(
    call_execution,
    eval_config_ids=None,
    run_test=None,
    *,
    child_rerun_id: str | None = None,
    cancel_event=None,
    owner_lost=None,
):
    """
    Check if all expected eval configs have completed and set eval_completed flag.

    Replicates TestExecutor._check_and_update_eval_completion() logic,
    but does NOT update test_execution status (workflow/rerun handles that).
    """
    from simulate.models import SimulateEvalConfig

    try:
        if (cancel_event is not None and cancel_event.is_set()) or (
            owner_lost is not None and owner_lost.is_set()
        ):
            return

        call_execution.refresh_from_db()

        if not run_test:
            run_test = call_execution.test_execution.run_test

        from simulate.services.harness_evals import filter_configs_for_recordings

        if eval_config_ids is not None:
            raw_expected = SimulateEvalConfig.objects.filter(
                id__in=eval_config_ids, deleted=False
            )
        else:
            raw_expected = SimulateEvalConfig.objects.filter(
                run_test=run_test, deleted=False
            )
        expected_eval_configs = filter_configs_for_recordings(
            raw_expected, getattr(run_test, "id", None)
        )

        if not expected_eval_configs:
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=call_execution.id
                )
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                    if owner_lost is not None:
                        owner_lost.set()
                    return
                locked_meta = (
                    dict(locked.call_metadata)
                    if isinstance(locked.call_metadata, dict)
                    else {}
                )
                locked_meta["eval_completed"] = True
                locked.call_metadata = locked_meta
                locked.save(update_fields=["call_metadata"])
            call_execution.call_metadata = locked_meta
            return

        # Check if all expected eval configs have completed results
        eval_outputs = call_execution.eval_outputs or {}
        all_configs_completed = True

        for eval_config in expected_eval_configs:
            eval_config_id_str = str(eval_config.id)
            eval_result = eval_outputs.get(eval_config_id_str)
            if not eval_result or eval_result.get("status") == "pending":
                all_configs_completed = False
                break

        if all_configs_completed:
            try:
                with transaction.atomic():
                    call_execution_locked = (
                        CallExecution.objects.select_for_update().get(
                            id=call_execution.id
                        )
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if not _is_eval_only_owner_for_locked_call(
                        call_execution_locked, child_rerun_id
                    ):
                        if owner_lost is not None:
                            owner_lost.set()
                        return
                    locked_meta = (
                        dict(call_execution_locked.call_metadata)
                        if isinstance(call_execution_locked.call_metadata, dict)
                        else {}
                    )
                    if not locked_meta.get("eval_completed", False):
                        eval_outputs_locked = call_execution_locked.eval_outputs or {}
                        all_configs_still_completed = all(
                            eval_outputs_locked.get(str(ec.id)) is not None
                            and eval_outputs_locked.get(str(ec.id), {}).get("status")
                            != "pending"
                            for ec in expected_eval_configs
                        )
                        if all_configs_still_completed:
                            locked_meta["eval_completed"] = True
                            call_execution_locked.call_metadata = locked_meta
                            call_execution_locked.save(update_fields=["call_metadata"])
                            logger.info(
                                "simulate_evaluations_completed",
                                call_execution_id=str(call_execution_locked.id),
                                eval_config_count=len(expected_eval_configs),
                            )
            except Exception as e:
                if child_rerun_id is not None or (
                    cancel_event is not None and cancel_event.is_set()
                ):
                    logger.warning(
                        "eval_completed_unlocked_fallback_skipped",
                        call_execution_id=str(call_execution.id),
                        error=str(e),
                    )
                    return
                # Fallback to regular update if select_for_update fails
                logger.warning(
                    f"Could not use select_for_update for call {call_execution.id}, "
                    f"falling back to regular update: {str(e)}"
                )
                call_execution.refresh_from_db()
                meta = (
                    dict(call_execution.call_metadata)
                    if isinstance(call_execution.call_metadata, dict)
                    else {}
                )
                if not meta.get("eval_completed", False):
                    eval_outputs_final = call_execution.eval_outputs or {}
                    all_still_completed = all(
                        eval_outputs_final.get(str(ec.id)) is not None
                        and eval_outputs_final.get(str(ec.id), {}).get("status")
                        != "pending"
                        for ec in expected_eval_configs
                    )
                    if all_still_completed:
                        meta["eval_completed"] = True
                        call_execution.call_metadata = meta
                        call_execution.save(update_fields=["call_metadata"])
                        logger.info(
                            f"All evaluations completed for call {call_execution.id} "
                            f"({len(expected_eval_configs)} eval configs) "
                            "- fallback path"
                        )

    except Exception as e:
        logger.error(
            f"Error checking eval completion for call {call_execution.id}: {str(e)}"
        )
        traceback.print_exc()


def _run_evaluations_standalone(
    call_execution,
    eval_config_ids=None,
    skip_existing=False,
    usage_run=None,
    *,
    child_rerun_id: str | None = None,
    cancel_event=None,
    owner_lost=None,
):
    """
    Standalone evaluation orchestrator — replaces TestExecutor._run_simulate_evaluations().

    Runs all configured SimulateEvalConfig evaluations for a call execution.
    Does NOT run tool evaluation (handled by separate activity).
    Does NOT update test_execution status (workflow/rerun handles that).
    With ``skip_existing`` on, a config that already holds a sealed verdict
    is neither re-graded nor rewritten, mirroring
    ``TestExecutor._run_simulate_evaluations``'s guard.
    ``usage_run`` is the call workflow run the evaluations are part of; each
    evaluation's usage event is keyed to it.
    """
    from simulate.models import SimulateEvalConfig

    run_test: Any = None
    configs: list[Any] | None = None
    failed_without_row: list[Any] = []
    initial_staged_at = _staged_at_token(getattr(call_execution, "call_metadata", None))

    try:
        close_old_connections()
        run_test = call_execution.test_execution.run_test

        if cancel_event is not None and cancel_event.is_set():
            return

        # Refresh from DB to get latest data
        call_execution.refresh_from_db()
        initial_staged_at = _staged_at_token(
            getattr(call_execution, "call_metadata", None)
        )

        # Mark evaluations as started under row lock with ownership check.
        with transaction.atomic():
            locked = CallExecution.objects.select_for_update().get(id=call_execution.id)
            if cancel_event is not None and cancel_event.is_set():
                return
            if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                if owner_lost is not None:
                    owner_lost.set()
                return
            meta = (
                dict(locked.call_metadata)
                if isinstance(locked.call_metadata, dict)
                else {}
            )
            meta["eval_started"] = True
            locked.call_metadata = meta
            locked.save(update_fields=["call_metadata"])

        call_execution.refresh_from_db()
        logger.info(f"Starting evaluations for call {call_execution.id}")

        # Get eval configs
        if eval_config_ids is not None:
            eval_configs = SimulateEvalConfig.objects.filter(
                id__in=eval_config_ids, deleted=False
            ).select_related("eval_template")
        else:
            eval_configs = SimulateEvalConfig.objects.filter(
                run_test=run_test, deleted=False
            ).select_related("eval_template")

        from simulate.services.harness_evals import filter_configs_for_recordings

        configs = filter_configs_for_recordings(
            eval_configs, getattr(run_test, "id", None)
        )
        if not configs:
            logger.info(f"No evaluation configs found for run test {run_test.id}")
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=call_execution.id
                )
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                    if owner_lost is not None:
                        owner_lost.set()
                    return
                meta = (
                    dict(locked.call_metadata)
                    if isinstance(locked.call_metadata, dict)
                    else {}
                )
                meta["eval_completed"] = True
                locked.call_metadata = meta
                locked.save(update_fields=["call_metadata"])
            call_execution.call_metadata = meta
            return

        # Build transcript data from DB
        transcript_data = _build_transcript_data(call_execution)

        # Handle no transcript
        if not transcript_data["transcript"]:
            logger.info(
                "simulate_evaluations_skipped_no_transcript",
                call_execution_id=str(call_execution.id),
            )
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=call_execution.id
                )
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                    if owner_lost is not None:
                        owner_lost.set()
                    return
                locked_outputs = (
                    dict(locked.eval_outputs)
                    if isinstance(locked.eval_outputs, dict)
                    else {}
                )
                for eval_config in configs:
                    # A stored verdict is sealed: with skip-existing on, write
                    # the "no transcript" payload only for a config whose row is
                    # still empty.
                    if skip_existing and has_stored_verdict(locked, eval_config.id):
                        logger.info(
                            f"Keeping the stored verdict for {eval_config.id} on call "
                            f"{call_execution.id} - no-transcript payload not written"
                        )
                        continue
                    skipped_payload = build_skipped_eval_output_payload(
                        eval_name=eval_config.name,
                        reason="No transcript data available",
                    )
                    skipped_payload["output_type"] = derive_kpi_output_type(
                        eval_config.eval_template
                    )
                    store_eval_row(locked_outputs, str(eval_config.id), skipped_payload)
                meta = (
                    dict(locked.call_metadata)
                    if isinstance(locked.call_metadata, dict)
                    else {}
                )
                meta["eval_completed"] = True
                locked.eval_outputs = locked_outputs
                locked.call_metadata = meta
                locked.save(update_fields=["call_metadata", "eval_outputs"])
            call_execution.eval_outputs = locked_outputs
            call_execution.call_metadata = meta
            return

        # Run each evaluation
        for eval_config in configs:
            if (cancel_event is not None and cancel_event.is_set()) or (
                owner_lost is not None and owner_lost.is_set()
            ):
                break
            try:
                # A stored verdict is sealed: with skip-existing on, this
                # eval is not re-graded and nothing is written for it.
                if skip_existing and has_stored_verdict(call_execution, eval_config.id):
                    logger.info(
                        f"Skipping evaluation {eval_config.id} for call "
                        f"{call_execution.id} - already exists"
                    )
                    continue

                if (
                    call_execution.eval_outputs
                    and str(eval_config.id) in call_execution.eval_outputs
                ):
                    logger.info(
                        "simulate_evaluation_overwriting_existing",
                        eval_config_id=str(eval_config.id),
                        call_execution_id=str(call_execution.id),
                    )

                test_execution = TestExecution.objects.filter(
                    id=call_execution.test_execution_id
                ).get()
                if test_execution.status in (
                    TestExecution.ExecutionStatus.CANCELLED,
                    TestExecution.ExecutionStatus.CANCELLING,
                ):
                    if child_rerun_id is not None:
                        if owner_lost is not None:
                            owner_lost.set()
                        break
                    continue

                if child_rerun_id is not None:
                    from simulate.services.call_rerun import is_eval_only_child_owner

                    fresh_call = (
                        CallExecution.objects.filter(id=call_execution.id)
                        .values("status", "call_metadata")
                        .first()
                    )
                    if fresh_call is None or not is_eval_only_child_owner(
                        call_status=fresh_call["status"],
                        call_metadata=fresh_call["call_metadata"],
                        test_execution_status=test_execution.status,
                        test_execution_metadata=test_execution.execution_metadata,
                        child_rerun_id=child_rerun_id,
                    ):
                        if owner_lost is not None:
                            owner_lost.set()
                        break

                _run_single_evaluation(
                    eval_config,
                    call_execution,
                    transcript_data,
                    usage_run=usage_run,
                    child_rerun_id=child_rerun_id,
                    cancel_event=cancel_event,
                    owner_lost=owner_lost,
                )
                logger.info(
                    "simulate_evaluation_completed",
                    eval_name=eval_config.name,
                    eval_config_id=str(eval_config.id),
                    call_execution_id=str(call_execution.id),
                )
            except EvaluationDenied as denial:
                logger.warning("simulation_evaluation_denied", code=denial.code)
            except Exception as e:
                # The judge's text can quote a provider's reply: log the class only.
                logger.error(
                    "simulate_evaluation_loop_failed",
                    eval_config_id=str(eval_config.id),
                    error_type=type(e).__name__,
                    exception_traceback=sanitized_exception_traceback(e),
                )
                existing_row = (
                    call_execution.eval_outputs.get(str(eval_config.id))
                    if isinstance(call_execution.eval_outputs, dict)
                    else None
                )
                if not _has_existing_eval_row(existing_row) or isinstance(
                    e, DjangoDBError
                ):
                    failed_without_row.append(eval_config)
            if (cancel_event is not None and cancel_event.is_set()) or (
                owner_lost is not None and owner_lost.is_set()
            ):
                break

        if (cancel_event is not None and cancel_event.is_set()) or (
            owner_lost is not None and owner_lost.is_set()
        ):
            return

        if failed_without_row:
            try:
                close_old_connections()
                with transaction.atomic():
                    locked_row = (
                        CallExecution.objects.select_for_update()
                        .filter(id=call_execution.id)
                        .first()
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if (
                        locked_row is not None
                        and not _is_eval_only_owner_for_locked_call(
                            locked_row, child_rerun_id
                        )
                    ):
                        if owner_lost is not None:
                            owner_lost.set()
                        return
                    te_row = (
                        TestExecution.objects.filter(id=locked_row.test_execution_id)
                        .values("status")
                        .first()
                        if locked_row is not None
                        else None
                    )
                    if locked_row is not None and _can_write_standalone_failure_rows(
                        locked_row,
                        te_row,
                        initial_staged_at=initial_staged_at,
                    ):
                        outputs = (
                            dict(locked_row.eval_outputs)
                            if isinstance(locked_row.eval_outputs, dict)
                            else {}
                        )
                        now_iso = timezone.now().isoformat()
                        changed = False
                        for failed_config in failed_without_row:
                            eval_id = str(failed_config.id)
                            if _has_existing_eval_row(outputs.get(eval_id)):
                                continue
                            if store_eval_row(
                                outputs,
                                eval_id,
                                _build_failed_eval_row(
                                    failed_config,
                                    reason=REASON_EVAL_RESULT_NOT_SAVED,
                                    timestamp=now_iso,
                                ),
                            ):
                                changed = True
                        if changed:
                            locked_row.eval_outputs = outputs
                            locked_row.save(
                                update_fields=["eval_outputs", "updated_at"]
                            )
                            call_execution.eval_outputs = outputs
            except Exception as recovery_err:  # noqa: BLE001 - best-effort recovery
                logger.warning(
                    "standalone_per_eval_failure_row_write_failed",
                    call_execution_id=str(call_execution.id),
                    error_type=type(recovery_err).__name__,
                    exception_traceback=sanitized_exception_traceback(recovery_err),
                )

        # Check completion — sets call_metadata.eval_completed = True
        _check_eval_completion(
            call_execution,
            eval_config_ids=eval_config_ids,
            run_test=run_test,
            child_rerun_id=child_rerun_id,
            cancel_event=cancel_event,
            owner_lost=owner_lost,
        )

    except Exception as e:
        logger.error(
            "simulate_evaluations_standalone_failed",
            call_execution_id=str(call_execution.id),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        if (cancel_event is not None and cancel_event.is_set()) or (
            owner_lost is not None and owner_lost.is_set()
        ):
            return
        try:
            close_old_connections()
            target_configs: list[Any] | None = configs
            if target_configs is None:
                from simulate.services.harness_evals import (
                    filter_configs_for_recordings,
                )

                run_test_id = (
                    run_test.id
                    if run_test is not None
                    else CallExecution.objects.filter(id=call_execution.id)
                    .values_list("test_execution__run_test_id", flat=True)
                    .first()
                )
                if eval_config_ids is not None:
                    target_configs = filter_configs_for_recordings(
                        SimulateEvalConfig.objects.filter(
                            id__in=eval_config_ids, deleted=False
                        ).select_related("eval_template"),
                        run_test_id,
                    )
                elif run_test_id is not None:
                    target_configs = filter_configs_for_recordings(
                        SimulateEvalConfig.objects.filter(
                            run_test_id=run_test_id, deleted=False
                        ).select_related("eval_template"),
                        run_test_id,
                    )

            if target_configs is not None:
                with transaction.atomic():
                    locked_row = (
                        CallExecution.objects.select_for_update()
                        .filter(id=call_execution.id)
                        .first()
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if (
                        locked_row is not None
                        and not _is_eval_only_owner_for_locked_call(
                            locked_row, child_rerun_id
                        )
                    ):
                        if owner_lost is not None:
                            owner_lost.set()
                        return
                    te_row = (
                        TestExecution.objects.filter(id=locked_row.test_execution_id)
                        .values("status")
                        .first()
                        if locked_row is not None
                        else None
                    )
                    if locked_row is None or not _can_write_standalone_failure_rows(
                        locked_row,
                        te_row,
                        initial_staged_at=initial_staged_at,
                    ):
                        logger.info(
                            "standalone_eval_failure_rows_skipped_gate",
                            call_execution_id=str(call_execution.id),
                        )
                        return

                    outputs = (
                        dict(locked_row.eval_outputs)
                        if isinstance(locked_row.eval_outputs, dict)
                        else {}
                    )
                    metadata = (
                        dict(locked_row.call_metadata)
                        if isinstance(locked_row.call_metadata, dict)
                        else {}
                    )
                    now_iso = timezone.now().isoformat()
                    outputs_changed = False
                    for eval_config in target_configs:
                        eval_id = str(eval_config.id)
                        if _has_existing_eval_row(outputs.get(eval_id)):
                            continue
                        if store_eval_row(
                            outputs,
                            eval_id,
                            _build_failed_eval_row(
                                eval_config,
                                reason=REASON_EVAL_GRADING_FAILED,
                                timestamp=now_iso,
                            ),
                        ):
                            outputs_changed = True

                    all_done = all(
                        _has_existing_eval_row(outputs.get(str(ec.id)))
                        and not is_pending_placeholder(outputs.get(str(ec.id)))
                        for ec in target_configs
                    )
                    update_fields: list[str] = []
                    if outputs_changed:
                        locked_row.eval_outputs = outputs
                        update_fields.append("eval_outputs")
                    if all_done and not metadata.get("eval_completed", False):
                        metadata["eval_completed"] = True
                        locked_row.call_metadata = metadata
                        update_fields.append("call_metadata")
                    if update_fields:
                        update_fields.append("updated_at")
                        locked_row.save(update_fields=update_fields)
                        if outputs_changed:
                            call_execution.eval_outputs = outputs
                        if "call_metadata" in update_fields:
                            call_execution.call_metadata = metadata
        except Exception as recovery_err:  # noqa: BLE001 - best-effort recovery
            logger.warning(
                "standalone_eval_failure_row_write_failed",
                call_execution_id=str(call_execution.id),
                error_type=type(recovery_err).__name__,
                exception_traceback=sanitized_exception_traceback(recovery_err),
            )


# ============================================================================
# TOOL CALL EVALUATION ACTIVITY
# ============================================================================


@activity.defn(name="run_tool_call_evaluation")
async def run_tool_call_evaluation(
    input: RunToolCallEvaluationInput,
) -> RunToolCallEvaluationOutput:
    """
    Standalone tool evaluation activity.

    Evaluates tool calls made during a call execution using ToolEvalAgent.
    Checks enable_tool_evaluation flag internally and skips if disabled.
    Uses customer_call_id already set by fetch_client_call_data (Phase 5).

    Timeout: up to 3 hours (with heartbeats every ~30 seconds)
    Queue: tasks_xl
    """
    close_old_connections()

    from tfc.temporal.common.heartbeat import Heartbeater

    child_rerun_id = _current_eval_only_child_rerun_id()
    cancel_event = threading.Event()

    async with Heartbeater(factor=4) as heartbeater:
        heartbeater.details = (
            f"running tool evaluation for {input.call_execution_id}",
        )

        try:
            activity.logger.info(
                f"Running tool call evaluation for call execution {input.call_execution_id}"
            )

            # Check for cancellation before starting
            if activity.is_cancelled():
                raise asyncio.CancelledError("Activity cancelled before starting")

            # Fetch call execution with related objects
            heartbeater.details = (
                "fetching_call_execution",
                input.call_execution_id,
            )
            call_execution = await CallExecution.objects.select_related(
                "test_execution",
                "test_execution__agent_definition",
                "test_execution__run_test",
                "test_execution__run_test__organization",
                "test_execution__run_test__workspace",
                "test_execution__run_test__agent_definition",
            ).aget(id=input.call_execution_id)

            test_execution = call_execution.test_execution

            # Check if tool evaluation is enabled
            if not test_execution.run_test.enable_tool_evaluation:
                activity.logger.info(
                    f"Tool evaluation disabled for run test {test_execution.run_test.id}, skipping"
                )
                return RunToolCallEvaluationOutput(success=True)

            try:
                from ee.voice.services.result_verification import (
                    verify_stored_call_result_for_eval,
                )
            except ImportError:
                unverified_reason = None
            else:
                unverified_reason = verify_stored_call_result_for_eval(call_execution)
            if unverified_reason is not None:
                activity.logger.warning(
                    "Refusing tool evaluation for unverified call %s: %s",
                    input.call_execution_id,
                    unverified_reason,
                )
                return RunToolCallEvaluationOutput(
                    success=False,
                    error=unverified_reason,
                )

            # Run tool evaluation in sync context
            heartbeater.details = (
                "running_tool_evaluation",
                input.call_execution_id,
            )
            usage_run = _usage_run()

            def run_tool_eval_sync():
                try:
                    _run_tool_evaluation_standalone(
                        call_execution,
                        test_execution,
                        usage_run=usage_run,
                        child_rerun_id=child_rerun_id,
                        cancel_event=cancel_event,
                    )
                finally:
                    close_old_connections()

            await sync_to_async(run_tool_eval_sync, thread_sensitive=False)()

            activity.logger.info(
                f"Successfully completed tool call evaluation for call execution "
                f"{input.call_execution_id}"
            )
            return RunToolCallEvaluationOutput(success=True)

        except LiveKitToolPreparationError:
            # Allow the workflow's evaluation retry policy to retry before billing.
            raise
        except asyncio.CancelledError:
            cancel_event.set()
            activity.logger.info(
                f"Tool evaluation cancelled for call execution {input.call_execution_id}"
            )
            raise

        except CallExecution.DoesNotExist:
            activity.logger.error(
                f"Call execution not found for tool evaluation: {input.call_execution_id}"
            )
            return RunToolCallEvaluationOutput(
                success=False,
                error=f"Call execution not found: {input.call_execution_id}",
            )

        except Exception as e:
            from model_hub.views.utils.evals import failed_evaluation_reason

            cancel_event.set()
            logger.error(
                "simulate_tool_call_evaluation_activity_failed",
                call_execution_id=str(input.call_execution_id),
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            return RunToolCallEvaluationOutput(
                success=False,
                error=failed_evaluation_reason(e),
            )

        finally:
            close_old_connections()


async def _inject_client_tool_calls(call: CallExecution, client_raw_data: dict) -> None:
    """Extract tool_calls / tool_call_result from client's provider data
    and insert them into CallTranscript so the full conversation
    (including customer's tool calls) is visible in our transcript.

    Uses secondsFromStart (converted to ms) so timestamps align with
    the LiveKit agent worker's offset-from-call-start convention.
    """
    import json

    from simulate.models.test_execution import CallTranscript

    artifact = client_raw_data.get("artifact")
    if not isinstance(artifact, dict):
        return
    messages = artifact.get("messages") or []
    if not isinstance(messages, list) or not messages:
        return

    transcript_records = []

    for message in messages:
        role = message.get("role", "")

        if role == "tool_calls" and message.get("toolCalls"):
            # Extract tool name(s) for display in transcript UI
            tool_names = [
                tc.get("function", {}).get("name", "unknown")
                for tc in message.get("toolCalls", [])
            ]
            content = ", ".join(tool_names)
            start_ms = int(message.get("secondsFromStart", 0) * 1000)

            transcript_records.append(
                CallTranscript(
                    call_execution=call,
                    speaker_role=CallTranscript.SpeakerRole.TOOL_CALLS,
                    content=content,
                    start_time_ms=start_ms,
                    end_time_ms=start_ms,
                )
            )

        elif role == "tool_call_result":
            result = message.get("result", "")
            if not isinstance(result, str):
                result = json.dumps(result)
            start_ms = int(message.get("secondsFromStart", 0) * 1000)

            transcript_records.append(
                CallTranscript(
                    call_execution=call,
                    speaker_role=CallTranscript.SpeakerRole.TOOL_CALL_RESULT,
                    content=result,
                    start_time_ms=start_ms,
                    end_time_ms=start_ms,
                )
            )

    if transcript_records:
        tool_roles = (
            CallTranscript.SpeakerRole.TOOL_CALLS,
            CallTranscript.SpeakerRole.TOOL_CALL_RESULT,
        )

        def persist_tool_calls() -> bool:
            with transaction.atomic():
                # Take the same CallExecution row lock as VapiService persist()
                # so enrichment retries replace tool-call rows once.
                locked = list(
                    CallExecution.objects.select_for_update()
                    .filter(pk=call.pk)
                    .values_list("pk", flat=True)
                )
                if not locked:
                    return False
                CallTranscript.objects.filter(
                    call_execution_id=call.pk,
                    speaker_role__in=tool_roles,
                ).delete()
                CallTranscript.objects.bulk_create(transcript_records)
                return True

        if await sync_to_async(persist_tool_calls)():
            activity.logger.info(
                f"Injected {len(transcript_records)} tool call transcript(s) "
                f"for call_id={call.id}"
            )


def _run_tool_evaluation_standalone(
    call_execution,
    test_execution,
    usage_run=None,
    *,
    child_rerun_id: str | None = None,
    cancel_event=None,
):
    """
    Standalone tool evaluation — replaces TestExecutor._run_tool_evaluation().

    Uses customer_call_id already set on CallExecution by fetch_client_call_data (Phase 5).
    Does NOT call find_client_call_id again.
    ``usage_run`` is the call workflow run the evaluation is part of; each
    tool call's usage event is keyed to the call, that run and the tool call.
    """
    try:
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent
    except ImportError:
        if settings.DEBUG:
            logger.warning(
                "Could not import ee.agenthub.tool_eval_agent.tool_eval_agent",
                exc_info=True,
            )
        return
    from model_hub.models.choices import EvalOutputType
    from model_hub.views.utils.evals import failed_evaluation_reason
    from sdk.utils.helpers import _get_api_call_type
    from simulate.models import AgentDefinition
    from tfc.constants.api_calls import APICallStatusChoices
    from tracer.models.observability_provider import ProviderChoices

    try:
        from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
    except ImportError:
        log_and_deduct_cost_for_api_request = None

    try:
        if cancel_event is not None and cancel_event.is_set():
            return
        if child_rerun_id is not None and _is_persisted_call_execution(call_execution):
            fresh_call = (
                CallExecution.objects.filter(id=call_execution.pk)
                .only("id", "status", "call_metadata", "test_execution_id")
                .first()
            )
            if fresh_call is None or not _is_eval_only_owner_for_locked_call(
                fresh_call, child_rerun_id
            ):
                return

        livekit = is_livekit_voice_call(call_execution, test_execution)
        if livekit:
            prepared = livekit_tool_input(call_execution, test_execution)
            if prepared is None:
                return
            reset, messages = prepared
        elif (
            call_execution.simulation_call_type != CallExecution.SimulationCallType.TEXT
            and not call_execution.service_provider_call_id
        ):
            logger.info(
                f"Skipping tool evaluation for call {call_execution.id} - no service_provider_call_id"
            )
            return

        logger.info(f"Running tool evaluation for call execution {call_execution.id}")

        agent = ToolEvalAgent()

        # Get agent version and snapshot — prefer test_execution.agent_definition
        agent_definition = test_execution.agent_definition
        if not agent_definition:
            agent_definition = test_execution.run_test.agent_definition
        agent_type = agent_definition.agent_type if agent_definition else None
        is_text_agent = (
            agent_type == AgentDefinition.AgentTypeChoices.TEXT
            or call_execution.simulation_call_type
            == CallExecution.SimulationCallType.TEXT
        )

        if is_text_agent and not livekit:
            logger.info("Processing TEXT agent - using chat session data")
            try:
                from ee.agenthub.tool_eval_agent.adapters import (
                    ChatToolCallAdapter,
                )
            except ImportError:
                if settings.DEBUG:
                    logger.warning(
                        "Could not import ee.agenthub.tool_eval_agent.adapters",
                        exc_info=True,
                    )
                return

            try:
                adapter = ChatToolCallAdapter()
                messages = adapter.get_tool_call_transcript(call_execution)
            except Exception as e:
                logger.error(f"Error fetching chat data from database: {str(e)}")
                return
        elif not livekit:
            selected_version = test_execution.agent_version
            agent_version = (
                agent_definition.get_version(selected_version.id)
                if selected_version
                else agent_definition.latest_version
            )
            snapshot = agent_version.configuration_snapshot if agent_version else {}
            # VOICE agent — use customer_call_id already set by Phase 5
            try:
                from ee.agenthub.tool_eval_agent.adapters import (
                    get_tool_call_adapter,
                )
            except ImportError:
                if settings.DEBUG:
                    logger.warning(
                        "Could not import ee.agenthub.tool_eval_agent.adapters",
                        exc_info=True,
                    )
                return

            # Only VAPI fetches a customer call. A different recorded target
            # must not fall through to a LiveKit snapshot on a partial rerun.
            customer_provider = snapshot.get("provider", ProviderChoices.VAPI)
            if customer_provider != ProviderChoices.VAPI:
                return

            customer_api_key = resolve_api_key_for_version(agent_version)
            customer_assistant_id = (
                snapshot.get("assistant_id")
                if snapshot and snapshot.get("assistant_id")
                else None
            )

            if not customer_api_key or not customer_assistant_id:
                logger.info(
                    "No customer credentials provided, skipping tool evaluation"
                )
                return

            # Use customer_call_id already set by fetch_client_call_data (Phase 5)
            customer_call_id = call_execution.customer_call_id
            if not customer_call_id:
                logger.warning(
                    f"No customer_call_id found for call {call_execution.id}, skipping tool evaluation"
                )
                return

            logger.info(f"Using customer_call_id: {customer_call_id}")

            voice_adapter = get_tool_call_adapter(customer_provider)
            messages = voice_adapter.get_tool_call_transcript(
                call_execution=call_execution,
                customer_call_id=customer_call_id,
                api_key=customer_api_key,
            )

        # Unified path: extract tool calls + context from normalized messages
        extracted = agent.evaluate_tool_calls(messages)
        tool_calls_data = extracted["tool_calls_data"]
        conversation_context = extracted["conversation_context"]

        if not tool_calls_data:
            # No tool calls — store empty tool_column_order under row lock.
            if _is_persisted_call_execution(call_execution):
                with transaction.atomic():
                    locked = CallExecution.objects.select_for_update().get(
                        id=call_execution.pk
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                        return
                    if livekit:
                        call_execution.evaluation_data = {
                            **(call_execution.evaluation_data or {}),
                            "tool_column_order": [],
                        }
                        store_livekit_tools(call_execution, expected_reset=reset)
                        return
                    eval_data = (
                        dict(locked.evaluation_data)
                        if isinstance(locked.evaluation_data, dict)
                        else {}
                    )
                    eval_data["tool_column_order"] = []
                    locked.evaluation_data = eval_data
                    locked.save(update_fields=["evaluation_data"])
                call_execution.evaluation_data = eval_data
            else:
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not call_execution.evaluation_data:
                    call_execution.evaluation_data = {}
                call_execution.evaluation_data["tool_column_order"] = []
                call_execution.save(update_fields=["evaluation_data"])
            return

        # Initialize tool_outputs
        if call_execution.tool_outputs:
            logger.info(
                "simulate_tool_outputs_already_exist",
                call_execution_id=str(call_execution.id),
            )
            return

        # PHASE 1: Build column_order
        stored_meta = (
            test_execution.execution_metadata
            if isinstance(test_execution.execution_metadata, dict)
            else {}
        )
        stored_order = stored_meta.get("column_order")
        test_column_order = list(stored_order) if isinstance(stored_order, list) else []
        # Build lookup for existing tool_evaluation columns by name.
        # Handle both new snake_case and legacy camelCase stored records.
        existing_tool_cols = {
            (col.get("column_name") or col.get("columnName")): col
            for col in test_column_order
            if isinstance(col, dict)
            and col.get("type") == "tool_evaluation"
            and (col.get("column_name") or col.get("columnName"))
        }
        call_column_order = []
        tool_eval_ids_map = {}
        new_tool_columns: list[dict[str, object]] = []
        phase1_tool_outputs: dict[str, dict[str, object]] = {}
        tool_name_counts = {}

        for idx, tool_call in enumerate(tool_calls_data):
            try:
                tool_name = tool_call.get("tool_name", "Unknown")
                tool_call_id = tool_call.get("tool_call_id", f"unknown_{idx}")

                tool_occurrence = tool_name_counts.get(tool_name, 0) + 1
                tool_name_counts[tool_name] = tool_occurrence
                column_name = f"{tool_name} #{tool_occurrence}"

                # Check if column already exists in test_execution
                existing_col = existing_tool_cols.get(column_name)
                raw_existing_id = (
                    existing_col.get("id") if isinstance(existing_col, dict) else None
                )

                if not existing_col or not isinstance(raw_existing_id, str):
                    tool_eval_id = str(uuid4())
                    column_def = {
                        "column_name": column_name,
                        "id": tool_eval_id,
                        "eval_config": {
                            "eval_type_id": "tool_evaluation",
                            "tool_name": tool_name,
                            "tool_call_id": tool_call_id,
                            "tool_index": tool_occurrence,
                            "name": column_name,
                        },
                        "visible": True,
                        "type": "tool_evaluation",
                    }
                    test_column_order.append(column_def)
                    new_tool_columns.append(column_def)
                else:
                    tool_eval_id = raw_existing_id
                    column_def = existing_col

                call_column_order.append(column_def)

                tool_eval_ids_map[idx] = {
                    "tool_eval_id": tool_eval_id,
                    "column_name": column_name,
                    "tool_name": tool_name,
                    "tool_call": tool_call,
                }

                phase1_tool_outputs[tool_eval_id] = {
                    "value": "",
                    "reason": "",
                    "type": EvalOutputType.PASS_FAIL.value,
                    "name": column_name,
                    "error": False,
                    "status": "running",
                }

            except Exception as e:
                logger.error(
                    "simulate_tool_call_init_failed",
                    call_execution_id=str(call_execution.id),
                    tool_call_index=idx + 1,
                    error_type=type(e).__name__,
                    exception_traceback=sanitized_exception_traceback(e),
                )

        if cancel_event is not None and cancel_event.is_set():
            return
        if child_rerun_id is not None and _is_persisted_call_execution(call_execution):
            fresh_call = (
                CallExecution.objects.filter(id=call_execution.pk)
                .only("id", "status", "call_metadata", "test_execution_id")
                .first()
            )
            if fresh_call is None or not _is_eval_only_owner_for_locked_call(
                fresh_call, child_rerun_id
            ):
                return

        def reconcile_columns(merged_meta):
            nonlocal call_column_order
            merged_order = merged_meta.get("column_order")
            if isinstance(merged_order, list):
                canonical_by_name = {
                    (col.get("column_name") or col.get("columnName")): col
                    for col in merged_order
                    if isinstance(col, dict)
                    and col.get("type") == "tool_evaluation"
                    and (col.get("column_name") or col.get("columnName"))
                }
                call_column_order = [
                    canonical_by_name.get(
                        col.get("column_name") or col.get("columnName")
                    )
                    or col
                    if isinstance(col, dict)
                    else col
                    for col in call_column_order
                ]
                for info in tool_eval_ids_map.values():
                    canonical = canonical_by_name.get(info["column_name"])
                    canonical_id = (
                        canonical.get("id") if isinstance(canonical, dict) else None
                    )
                    if (
                        isinstance(canonical_id, str)
                        and canonical_id
                        and canonical_id != info["tool_eval_id"]
                    ):
                        old_id = info["tool_eval_id"]
                        info["tool_eval_id"] = canonical_id
                        if old_id in phase1_tool_outputs:
                            phase1_tool_outputs[canonical_id] = phase1_tool_outputs.pop(
                                old_id
                            )

        claim_livekit = livekit and child_rerun_id is None
        if new_tool_columns and not claim_livekit:
            reconcile_columns(
                append_tool_columns_to_execution_metadata(
                    test_execution, new_tool_columns
                )
            )

        if claim_livekit:
            # Resolve concurrent column IDs in the same transaction as the
            # claim. A stale attempt must not publish columns or incur cost.
            try:
                with transaction.atomic():
                    call_execution.evaluation_data = {
                        **(call_execution.evaluation_data or {}),
                        "tool_column_order": call_column_order,
                    }
                    call_execution.tool_outputs = dict(phase1_tool_outputs)
                    if (
                        cancel_event is not None and cancel_event.is_set()
                    ) or not prepare_livekit_tools(
                        call_execution, test_execution, new_tool_columns, reset
                    ):
                        return
                    if new_tool_columns:
                        reconcile_columns(test_execution.execution_metadata)
                        if (
                            phase1_tool_outputs.keys()
                            != call_execution.tool_outputs.keys()
                        ):
                            call_execution.refresh_from_db(fields=["evaluation_data"])
                            call_execution.evaluation_data["tool_column_order"] = (
                                call_column_order
                            )
                            call_execution.tool_outputs = dict(phase1_tool_outputs)
                            call_execution.save(
                                update_fields=["evaluation_data", "tool_outputs"]
                            )
                    running = dict(call_execution.tool_outputs)
            except (DatabaseError, RuntimeError):
                call_execution.refresh_from_db(
                    fields=["tool_outputs", "evaluation_data"]
                )
                test_execution.refresh_from_db(fields=["execution_metadata"])
                raise LiveKitToolPreparationError(
                    "Could not prepare LiveKit tool evaluation"
                ) from None
        elif _is_persisted_call_execution(call_execution):
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=call_execution.pk
                )
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                    return
                if locked.tool_outputs:
                    logger.info(
                        "simulate_tool_outputs_already_exist",
                        call_execution_id=str(call_execution.id),
                    )
                    return
                eval_data = (
                    dict(locked.evaluation_data)
                    if isinstance(locked.evaluation_data, dict)
                    else {}
                )
                eval_data["tool_column_order"] = call_column_order
                locked.evaluation_data = eval_data
                update_fields = ["evaluation_data"]
                if child_rerun_id is None:
                    locked.tool_outputs = dict(phase1_tool_outputs)
                    update_fields.append("tool_outputs")
                locked.save(update_fields=update_fields)
            if child_rerun_id is None:
                call_execution.tool_outputs = dict(phase1_tool_outputs)
            call_execution.evaluation_data = eval_data
        else:
            if not call_execution.evaluation_data:
                call_execution.evaluation_data = {}
            call_execution.evaluation_data["tool_column_order"] = call_column_order
            update_fields = ["evaluation_data"]
            if child_rerun_id is None:
                call_execution.tool_outputs = dict(phase1_tool_outputs)
                update_fields.append("tool_outputs")
            call_execution.save(update_fields=update_fields)

        phase2_tool_outputs = dict(phase1_tool_outputs)

        # PHASE 2: Evaluate each tool call
        for idx, tool_eval_info in tool_eval_ids_map.items():
            if cancel_event is not None and cancel_event.is_set():
                return
            if child_rerun_id is not None and _is_persisted_call_execution(
                call_execution
            ):
                fresh_call = (
                    CallExecution.objects.filter(id=call_execution.pk)
                    .only("id", "status", "call_metadata", "test_execution_id")
                    .first()
                )
                if fresh_call is None or not _is_eval_only_owner_for_locked_call(
                    fresh_call, child_rerun_id
                ):
                    return
            try:
                tool_eval_id = tool_eval_info["tool_eval_id"]
                column_name = tool_eval_info["column_name"]
                tool_name = tool_eval_info["tool_name"]
                tool_call = tool_eval_info["tool_call"]

                organization = test_execution.run_test.organization
                workspace = test_execution.run_test.workspace

                model = agent.llm.model_name if hasattr(agent, "llm") else None

                source_config = {
                    "source": "simulate_tool_evaluation",
                    "test_execution_id": str(test_execution.id),
                    "call_execution_id": str(call_execution.id),
                    "tool_name": tool_name,
                    "tool_call_id": tool_call.get("tool_call_id", f"unknown_{idx}"),
                    "tool_index": idx + 1,
                }
                if model:
                    source_config["model"] = model

                api_call_type = _get_api_call_type(model=None)

                try:
                    from ee.usage.services.metering import check_usage
                except ImportError:
                    check_usage = None

                usage_check = check_usage(str(organization.id), api_call_type)
                if not usage_check.allowed:
                    record_usage_limit_denial(organization.id, usage_check)
                    raise EvalConfigError(usage_check.reason or "Usage limit exceeded")

                api_call_log_row = log_and_deduct_cost_for_api_request(
                    organization=organization,
                    api_call_type=api_call_type,
                    config=source_config,
                    source=eval_source(test_execution.id, "simulate_tool_evaluation"),
                    source_id=str(test_execution.id),
                    workspace=workspace,
                )

                if not api_call_log_row:
                    logger.error(
                        "simulate_tool_eval_api_call_disallowed",
                        tool_name=tool_name,
                        tool_call_index=idx + 1,
                    )
                    phase2_tool_outputs[tool_eval_id] = {
                        "value": "",
                        "reason": "API call not allowed - cost validation failed",
                        "type": EvalOutputType.PASS_FAIL.value,
                        "name": column_name,
                        "error": True,
                        "status": "failed",
                    }
                    continue

                if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                    logger.error(
                        f"API call not allowed - status: {api_call_log_row.status}"
                    )
                    phase2_tool_outputs[tool_eval_id] = {
                        "value": "",
                        "reason": (
                            f"API call not allowed - status: {api_call_log_row.status}"
                        ),
                        "type": EvalOutputType.PASS_FAIL.value,
                        "name": column_name,
                        "error": True,
                        "status": "failed",
                    }
                    continue

                cost_before = (
                    float(
                        (getattr(agent.llm, "cost", None) or {}).get("total_cost", 0)
                        or 0
                    )
                    if hasattr(agent, "llm") and agent.llm
                    else 0.0
                )
                evaluation = agent._evaluate_single_tool_call(
                    tool_call=tool_call,
                    conversation_context=conversation_context,
                    all_tool_calls=tool_calls_data,
                )

                phase2_tool_outputs[tool_eval_id] = {
                    "value": evaluation.get("result", "Failed"),
                    "reason": evaluation.get("summary", ""),
                    "type": EvalOutputType.PASS_FAIL.value,
                    "name": column_name,
                    "error": False,
                    "status": "completed",
                }

                result_status = "PASSED" if evaluation.get("result") else "FAILED"
                logger.info(
                    "simulate_tool_call_evaluated",
                    column_name=column_name,
                    call_execution_id=str(call_execution.id),
                    result_status=result_status,
                )

                # Dual-write: emit cost-based usage event
                try:
                    try:
                        from ee.usage.schemas.events import UsageEvent
                    except ImportError:
                        UsageEvent = None
                    try:
                        from ee.usage.services.config import BillingConfig
                    except ImportError:
                        BillingConfig = None
                    try:
                        from ee.usage.services.emitter import emit
                    except ImportError:
                        emit = None
                    try:
                        from ee.usage.utils.event_properties import llm_usage_properties
                    except ImportError:

                        def llm_usage_properties(obj):
                            return {}

                    cost_after = (
                        float(
                            (getattr(agent.llm, "cost", None) or {}).get(
                                "total_cost", 0
                            )
                            or 0
                        )
                        if hasattr(agent, "llm") and agent.llm
                        else 0.0
                    )
                    actual_cost = max(0.0, cost_after - cost_before)
                    credits = BillingConfig.get().calculate_ai_credits(actual_cost)
                    step_id = step_event_id(
                        _usage_step(
                            call_execution,
                            usage_run,
                            ("simulate_tool_evaluation", str(idx)),
                        )
                    )

                    event_props = {
                        "source": "simulate_tool_evaluation",
                        "source_id": str(test_execution.id),
                        "workspace_id": str(getattr(workspace, "id", None) or ""),
                        "raw_cost_usd": str(actual_cost),
                        **llm_usage_properties(agent),
                    }
                    emit(
                        UsageEvent(
                            **usage_event_id_kwargs(step_id),
                            org_id=str(organization.id),
                            event_type=api_call_type,
                            amount=credits,
                            properties=event_props,
                        )
                    )
                    from ee.usage.services.plan_credits import billed_credits

                    accrue_run_eval_cost(
                        test_execution.id,
                        billed_credits(
                            organization.id, credits, api_call_type, event_props
                        ),
                    )
                except Exception:
                    pass  # Metering failure must not break the action

            except Exception as e:
                logger.error(
                    "simulate_tool_evaluation_failed",
                    call_execution_id=str(call_execution.id),
                    tool_call_index=idx + 1,
                    error_type=type(e).__name__,
                    exception_traceback=sanitized_exception_traceback(e),
                )

                if idx in tool_eval_ids_map:
                    tool_eval_id = tool_eval_ids_map[idx]["tool_eval_id"]
                    tool_name = tool_eval_ids_map[idx]["tool_name"]
                    phase2_tool_outputs[tool_eval_id] = {
                        "value": "",
                        "reason": failed_evaluation_reason(e),
                        "type": EvalOutputType.PASS_FAIL.value,
                        "name": f"{tool_name} #{idx + 1}",
                        "error": True,
                        "status": "failed",
                    }

        # Save all results under row lock with ownership check.
        if _is_persisted_call_execution(call_execution):
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=call_execution.pk
                )
                if cancel_event is not None and cancel_event.is_set():
                    return
                if not _is_eval_only_owner_for_locked_call(locked, child_rerun_id):
                    return
                if livekit and child_rerun_id is None:
                    call_execution.tool_outputs = phase2_tool_outputs
                    store_livekit_tools(
                        call_execution, expected_reset=reset, running=running
                    )
                    return
                merged_tool_outputs = (
                    dict(locked.tool_outputs)
                    if isinstance(locked.tool_outputs, dict)
                    else {}
                )
                merged_tool_outputs.update(phase2_tool_outputs)
                locked.tool_outputs = merged_tool_outputs
                locked.save(update_fields=["tool_outputs", "updated_at"])
            call_execution.tool_outputs = merged_tool_outputs
        else:
            if cancel_event is not None and cancel_event.is_set():
                return
            call_execution.tool_outputs = dict(phase2_tool_outputs)
            call_execution.save(update_fields=["tool_outputs", "updated_at"])
        logger.info(
            f"Successfully completed tool evaluation for call {call_execution.id} "
            f"- evaluated {len(tool_calls_data)} tool call(s)"
        )

    except LiveKitToolPreparationError:
        raise
    except Exception as e:
        # The evaluation body can raise with a judge's text in the message, so
        # only the class and frame locations are logged.
        logger.error(
            "simulate_tool_evaluation_run_failed",
            call_execution_id=str(call_execution.id),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
