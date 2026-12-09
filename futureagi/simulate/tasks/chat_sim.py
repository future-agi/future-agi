import os
import secrets
import uuid
from datetime import datetime, timedelta
from itertools import zip_longest
from typing import Any

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Exists, F, Min, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone
from temporalio import activity

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from evaluations.usage_step import activity_workflow_run
from simulate.models import (  # SimulatorAgent
    AgentDefinition,
    CallExecution,
    CallExecutionSnapshot,
    RunTest,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.test_execution import EvalExplanationSummaryStatus
from simulate.pydantic_schemas.chat import (
    ChatMessage,
    ChatRole,
)
from simulate.services.scoring_status import (
    CALL_SCORING_OPEN_Q,
    SCORING_SWEEP_BATCH_SIZE,
    SCORING_SWEEP_TIME_LIMIT_SECONDS,
    SETTLE_FROM_STATUSES,
    SWEEP_COUNT_KEYS,
    SWEEP_RUN_STATUSES,
    TRANSPORT_RUN_STATUSES,
    close_due_scoring,
    live_and_runnable_eval_names,
    needs_write,
    scoring_due,
    scoring_input_from_values,
    scoring_values,
    settle_run,
    settleable_run_ids,
)
from simulate.services.sdk_prompt_chat_send import sdk_prompt_terminal_payload
from simulate.services.test_executor import (
    PROMPT_CHAT_ACTIVITY_TIMEOUT,
    PROMPT_CHAT_CLAIM_KEY,
    PROMPT_CHAT_LEGACY_KEY,
    PROMPT_CHAT_RECEIPTS_KEY,
    PROMPT_CHAT_TERMINAL_KEY,
    PROMPT_CHAT_TURNS_KEY,
    PROMPT_CHAT_USAGE_RUN_KEY,
    USAGE_CHECK_FAILED,
    PromptChatUsage,
    PromptChatUsagePersistenceError,
    PromptChatUsagePublishError,
    TestExecutor,
    _run_simulate_evaluations_task,
    flush_prompt_chat_receipts,
    recover_prompt_chat_receipts,
)
from simulate.utils.chat_simulation import (
    _aggregate_chat_metrics,
    _calculate_tokens_from_messages,
)
from simulate.utils.ended_reason import EndedReasonSource, set_ended_reason
from simulate.utils.websocket_notifications import notify_simulation_update
from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)

# A started native chat with no activity for this long is failed by the sweep.
CHAT_TIMEOUT_MINUTES = 30
CHAT_TIMEOUT_ENDED_REASON = "Chat timed out: no activity for 30 minutes"
# A native chat that never started is closed once its whole run has had no
# activity for this long.
ABANDONED_CHAT_RUN_MINUTES = 120
ABANDONED_CHAT_ENDED_REASON = "Chat never started: its run had no activity for 2 hours"


def _chat_message_tokens(
    messages: list[dict], *, provider_tokens: float | int | None
) -> int:
    if provider_tokens is not None:
        return int(provider_tokens)
    contents = [message["content"] for message in messages if message.get("content")]
    return _calculate_tokens_from_messages(contents, messages)


@temporal_activity(
    time_limit=1800,
    queue="tasks_l",
)
def store_chat_messages(
    call_execution_id: str,
    organization_id: str,
    workspace_id: str,
    input_messages: list[ChatMessage | dict],
    output_messages: list[ChatMessage | dict],
    chat_ended: bool,
    chat_session_id: str | None,
    create_timestamp: datetime,
    metrics: dict[str, float | int | None] | None = None,
    *,
    prompt_usage: PromptChatUsage | None = None,
    prompt_attempt: dict[str, str | None] | None = None,
    finish_without_messages: bool = False,
    prompt_turn: int | None = None,
    flush_pending_usage: bool = False,
    replayed_sdk_receipt_key: str | None = None,
):
    from simulate.services.chat_sim import (
        _flush_sdk_prompt_chat_receipts,
        prompt_chat_write_is_current,
    )

    try:
        if prompt_usage is None and prompt_attempt is not None:
            prompt_usage = PromptChatUsage(**prompt_attempt)
            if chat_ended:
                delivered = CallExecution.objects.get(pk=call_execution_id)
                if (
                    delivered.status == CallExecution.CallStatus.COMPLETED
                    and prompt_usage.matches(delivered, session_id=chat_session_id)
                ):
                    return _finish_stored_prompt_chat(
                        delivered,
                        prompt_usage,
                        chat_session_id,
                        flush_pending_usage=flush_pending_usage,
                    )
                if (
                    prompt_usage.receipt_key is not None
                    and (
                        not prompt_usage.matches(delivered, session_id=chat_session_id)
                        or delivered.status
                        not in (
                            CallExecution.CallStatus.ONGOING,
                            CallExecution.CallStatus.ANALYZING,
                        )
                    )
                ):
                    key = None if flush_pending_usage else prompt_usage.receipt_key
                    flush_prompt_chat_receipts(delivered, key)

        organization = workspace = None
        if not finish_without_messages:
            organization = Organization.objects.get(id=organization_id)
            workspace = Workspace.objects.get(id=workspace_id)

        # Convert dicts to ChatMessage objects if needed (Temporal serialization)
        input_messages = [
            ChatMessage(**msg) if isinstance(msg, dict) else msg
            for msg in input_messages
        ]
        output_messages = [
            ChatMessage(**msg) if isinstance(msg, dict) else msg
            for msg in output_messages
        ]

        chats_messages = []
        # Extract content from messages regardless of role.
        # The role filtering was incorrect because:
        # - input_messages (from agent via SDK) come as role="user" (SDK converts assistant->user)
        # - output_messages (from simulator) are role="user" (simulator is the customer)
        # So we extract ALL content, not filtering by role.
        input_messages_content: list[str] = [
            (msg.content if hasattr(msg, "content") else msg.get("content", ""))
            for msg in input_messages
            if (msg.content if hasattr(msg, "content") else msg.get("content"))
        ]
        output_messages_content: list[str] = [
            (msg.content if hasattr(msg, "content") else msg.get("content", ""))
            for msg in output_messages
            if (msg.content if hasattr(msg, "content") else msg.get("content"))
        ]

        input_messages_dict = [
            message.model_dump(exclude_none=True) for message in input_messages
        ]
        output_messages_dict = [
            message.model_dump(exclude_none=True) for message in output_messages
        ]

        # Log metrics for debugging
        logger.debug(
            "store_chat_messages_metrics",
            call_execution_id=call_execution_id,
            has_metrics=metrics is not None,
            metrics=metrics,
        )

        # Use the same token rules for stored messages and the usage ledger.
        token_metrics = metrics if isinstance(metrics, dict) else {}
        input_tokens = _chat_message_tokens(
            input_messages_dict, provider_tokens=token_metrics.get("input_tokens")
        )
        output_tokens = _chat_message_tokens(
            output_messages_dict, provider_tokens=token_metrics.get("output_tokens")
        )

        # Extract latency from SDK metrics (if provided)
        latency_ms = None
        if metrics and isinstance(metrics, dict):
            if metrics.get("latency") is not None:
                latency_ms = int(metrics["latency"])
            elif metrics.get("latency_ms") is not None:
                latency_ms = int(metrics["latency_ms"])

        # IMPORTANT (dashboard convention):
        # - Simulator messages are stored as role="user"
        # - Agent-under-test messages are stored as role="assistant"
        input_chat_message_model = ChatMessageModel(
            id=uuid.uuid4(),
            role=ChatRole.ASSISTANT,
            call_execution_id=call_execution_id,
            messages=input_messages_content,
            content=input_messages_dict,
            session_id=chat_session_id,
            created_at=create_timestamp,
            organization=organization,
            workspace=workspace,
            tokens=input_tokens,
            latency_ms=latency_ms,  # SDK latency measures agent response latency
        )

        output_chat_message_model = ChatMessageModel(
            id=uuid.uuid4(),
            role=ChatRole.USER,
            call_execution_id=call_execution_id,
            messages=output_messages_content,
            content=output_messages_dict,
            session_id=chat_session_id,
            created_at=create_timestamp,
            organization=organization,
            workspace=workspace,
            tokens=output_tokens,
            latency_ms=None,
        )

        chats_messages.append(input_chat_message_model)
        chats_messages.append(output_chat_message_model)

        # Claim validation and persistence must see the same row version. A
        # rerun must not change the row between validation and the final write.
        with transaction.atomic():
            call_execution = (
                CallExecution.all_objects.select_for_update(of=("self",))
                .select_related("test_execution__run_test")
                .get(id=call_execution_id)
            )
            if flush_pending_usage and not chat_ended:
                # The accepted send's receipt still needs replay if the
                # transcript write is now fenced out.
                transaction.on_commit(lambda: _flush_sdk_prompt_chat_receipts(call_execution))
            if call_execution.deleted:
                return False
            metadata = call_execution.call_metadata or {}
            if prompt_usage is None and (
                PROMPT_CHAT_CLAIM_KEY in metadata
                or PROMPT_CHAT_USAGE_RUN_KEY in metadata
                or call_execution.test_execution.run_test.source_type
                == RunTest.SourceTypes.PROMPT
            ):
                # Older deliveries can finish their own session only on rows
                # that were claimed without a token.
                prompt_usage = PromptChatUsage(
                    run_id=metadata.get(PROMPT_CHAT_USAGE_RUN_KEY),
                    legacy_dispatch=metadata.get(PROMPT_CHAT_LEGACY_KEY),
                )
            if prompt_usage is not None:
                if not chat_session_id and not finish_without_messages:
                    logger.info(
                        "prompt_chat_stale_write_refused",
                        reason="session_mismatch",
                        call_execution_id=call_execution_id,
                    )
                    return False
                allowed = (
                    CallExecution.CallStatus.ONGOING,
                    CallExecution.CallStatus.ANALYZING,
                )
                if not chat_ended:
                    # A partial turn may finish during cancellation, but does
                    # not change the call row or reopen its conversation.
                    allowed = (*allowed, CallExecution.CallStatus.CANCELLED)
                if not prompt_chat_write_is_current(
                    call_execution,
                    prompt_usage,
                    allowed_statuses=allowed,
                    session_id=chat_session_id,
                ):
                    return False

            if not finish_without_messages:
                receipts = metadata.get(PROMPT_CHAT_RECEIPTS_KEY, {})
                sdk_receipt_key = replayed_sdk_receipt_key
                if flush_pending_usage and prompt_usage is not None:
                    sdk_receipt_key = prompt_usage.receipt_key
                has_sdk_receipt = sdk_receipt_key in receipts
                if (
                    flush_pending_usage
                    and prompt_usage is not None
                    and not chat_ended
                    and sdk_receipt_key is None
                ):
                    # Older queued nonterminal SDK deliveries passed only the
                    # flush flag, and only after committing their own receipt.
                    has_sdk_receipt = bool(receipts)
                for message in chats_messages:
                    message.has_sdk_prompt_receipt = has_sdk_receipt
                ChatMessageModel.objects.bulk_create(chats_messages)
                if prompt_usage is not None and prompt_turn is not None:
                    prompt_usage.mark_turn_stored(call_execution, prompt_turn)

            try:
                notify_simulation_update(
                    organization_id=organization_id,
                    run_test_id=str(call_execution.test_execution.run_test_id),
                    test_execution_id=str(call_execution.test_execution_id),
                )
            except Exception:
                logger.exception(
                    "stored_chat_notification_failed", call_execution_id=call_execution_id
                )
                if prompt_usage is None:
                    return None

            if chat_ended:
                # Aggregate metrics from all chat messages for this call execution
                _aggregate_chat_metrics(call_execution)

                if prompt_usage is not None:
                    terminal = metadata.get(PROMPT_CHAT_TERMINAL_KEY, {})
                    prompt_usage.receipt_key = terminal.get("receipt")
                    if prompt_usage.receipt_key is None:
                        # An older terminal payload, or settlement waiting for
                        # another delivery's in-flight simulator result.
                        prompt_usage.receipt_key = prompt_usage.freeze_receipt(call_execution)
                    if prompt_usage.receipt_key is not None:
                        TestExecutor._deduct_call_cost(
                            call_execution, prompt_usage=prompt_usage
                        )
                else:
                    TestExecutor._deduct_call_cost(call_execution)

                # Update CallExecution status to COMPLETED
                call_execution.status = CallExecution.CallStatus.COMPLETED
                call_execution.ended_at = timezone.now()
                if call_execution.started_at:
                    delta = call_execution.ended_at - call_execution.started_at
                    call_execution.duration_seconds = int(delta.total_seconds())
                else:
                    logger.warning(
                        "chat_call_missing_started_at",
                        call_execution_id=str(call_execution.id),
                    )

                # run evals for this call exec
                call_metadata = call_execution.call_metadata or {}
                should_start_evals = False

                if prompt_usage is not None:
                    # The SDK has no parent activity. Leave its handoff until
                    # receipt replay and evaluation preparation finish.
                    if sdk_prompt_terminal_payload(call_metadata) is None:
                        call_metadata.pop(PROMPT_CHAT_TERMINAL_KEY, None)
                elif not call_metadata.get("eval_started"):
                    call_metadata["eval_started"] = True
                    call_execution.call_metadata = call_metadata
                    should_start_evals = True

                call_execution.save(
                    update_fields=[
                        "status",
                        "ended_at",
                        "duration_seconds",
                        "call_metadata",
                        "conversation_metrics_data",
                        "overall_score",
                    ]
                )

        if chat_ended:
            if prompt_usage is not None:
                return _finish_stored_prompt_chat(
                    call_execution,
                    prompt_usage,
                    chat_session_id,
                    flush_pending_usage=flush_pending_usage,
                )
            _dispatch_chat_completion(call_execution, should_start_evals)

        return True
    except PromptChatUsagePublishError:
        raise
    except Exception as e:
        logger.exception(f"Error storing chat messages: {str(e)}")
        return None


def _finish_stored_prompt_chat(
    call_execution: CallExecution,
    prompt_usage: PromptChatUsage,
    session_id: str | None,
    *,
    flush_pending_usage: bool = False,
) -> bool:
    from simulate.services.chat_sim import prompt_chat_write_is_current

    key = None if flush_pending_usage else prompt_usage.receipt_key
    flush_prompt_chat_receipts(call_execution, key)
    with transaction.atomic():
        call_execution.refresh_from_db(
            fields=["status", "call_metadata", "deleted"],
            from_queryset=CallExecution.all_objects.select_for_update(),
        )
        if not prompt_chat_write_is_current(
            call_execution,
            prompt_usage,
            allowed_statuses=(CallExecution.CallStatus.COMPLETED,),
            session_id=session_id,
        ):
            return False
        metadata = call_execution.call_metadata
        sdk_terminal = sdk_prompt_terminal_payload(metadata)
        if sdk_terminal is not None:
            metadata.pop(PROMPT_CHAT_TERMINAL_KEY)
        if metadata.get("eval_started"):
            if sdk_terminal is not None:
                call_execution.save(update_fields=["call_metadata"])
            return True
        metadata["eval_started"] = True
        call_execution.save(update_fields=["call_metadata"])
    _dispatch_chat_completion(call_execution, True, prompt_usage, session_id)
    return True


def _dispatch_chat_completion(
    call_execution: CallExecution,
    should_start_evals: bool,
    prompt_usage: PromptChatUsage | None = None,
    chat_session_id: str | None = None,
) -> None:
    from simulate.services.chat_sim import prompt_chat_write_is_current

    if should_start_evals:
        try:
            _run_simulate_evaluations_task.apply_async(
                args=(str(call_execution.id),)
            )
            logger.info(
                f"Started evaluations for call after completion {call_execution.id}"
            )
        except Exception as dispatch_error:
            with transaction.atomic():
                call_execution.refresh_from_db(
                    fields=["status", "call_metadata"],
                    from_queryset=CallExecution.objects.select_for_update(),
                )
                if prompt_usage is None or prompt_chat_write_is_current(
                    call_execution,
                    prompt_usage,
                    allowed_statuses=(CallExecution.CallStatus.COMPLETED,),
                    session_id=chat_session_id,
                ):
                    call_metadata = call_execution.call_metadata or {}
                    call_metadata["eval_started"] = False
                    call_metadata["eval_dispatch_failed"] = str(dispatch_error)
                    call_execution.call_metadata = call_metadata
                    call_execution.save(update_fields=["call_metadata"])
            logger.exception(
                "chat_eval_dispatch_failed",
                call_execution_id=str(call_execution.id),
                error=str(dispatch_error),
            )

    logger.info(f"CallExecution {call_execution.id} marked as COMPLETED")

    # Trigger test execution monitoring to update TestExecution status
    try:
        monitor_test_execution_for_chat.apply_async(
            args=(str(call_execution.test_execution_id),)
        )
    except Exception as dispatch_error:
        monitor_original = getattr(
            monitor_test_execution_for_chat, "_original_func", None
        )
        if callable(monitor_original):
            try:
                monitor_original(str(call_execution.test_execution_id))
            except Exception as monitor_error:
                test_execution = call_execution.test_execution
                test_execution.execution_metadata = (
                    test_execution.execution_metadata or {}
                )
                test_execution.execution_metadata[
                    "chat_monitor_dispatch_failed"
                ] = str(monitor_error)
                test_execution.picked_up_by_executor = False
                test_execution.save(
                    update_fields=[
                        "execution_metadata",
                        "picked_up_by_executor",
                    ]
                )
                logger.exception(
                    "chat_monitor_sync_fallback_failed",
                    test_execution_id=str(call_execution.test_execution_id),
                    error=str(monitor_error),
                )
        else:
            test_execution = call_execution.test_execution
            test_execution.execution_metadata = (
                test_execution.execution_metadata or {}
            )
            test_execution.execution_metadata[
                "chat_monitor_dispatch_failed"
            ] = str(dispatch_error)
            test_execution.picked_up_by_executor = False
            test_execution.save(
                update_fields=["execution_metadata", "picked_up_by_executor"]
            )
        logger.exception(
            "chat_monitor_dispatch_failed_falling_back_sync",
            test_execution_id=str(call_execution.test_execution_id),
            error=str(dispatch_error),
        )

CHAT_MONITOR_BATCH_SIZE = 10
CHAT_MONITOR_CURSOR_KEY = "simulate:monitor_chat_test_executions:cursor"

# A position in the monitor's (created_at, id) order.
_ChatMonitorKey = tuple[datetime, uuid.UUID]


def _read_chat_monitor_cursor() -> tuple[_ChatMonitorKey, _ChatMonitorKey] | None:
    """The (position, lap end) of the chat monitor's rotation: the last run it
    dispatched and the newest open run when the current lap started. None
    starts a new lap from the oldest open run. An unreachable cache starts a
    new lap too, so a tick is never skipped."""
    try:
        cursor = cache.get(CHAT_MONITOR_CURSOR_KEY)
    except Exception as e:  # noqa: BLE001 - any cache failure starts a new lap
        logger.warning("chat_monitor_cursor_read_failed", error=str(e))
        return None
    if not cursor:
        return None
    try:
        return (
            (
                datetime.fromisoformat(cursor["created_at"]),
                uuid.UUID(cursor["id"]),
            ),
            (
                datetime.fromisoformat(cursor["lap_end_created_at"]),
                uuid.UUID(cursor["lap_end_id"]),
            ),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _write_chat_monitor_cursor(
    position: _ChatMonitorKey, lap_end: _ChatMonitorKey
) -> None:
    try:
        cache.set(
            CHAT_MONITOR_CURSOR_KEY,
            {
                "created_at": position[0].isoformat(),
                "id": str(position[1]),
                "lap_end_created_at": lap_end[0].isoformat(),
                "lap_end_id": str(lap_end[1]),
            },
            timeout=None,
        )
    except Exception as e:  # noqa: BLE001 - a lost cursor only restarts the lap
        logger.warning("chat_monitor_cursor_write_failed", error=str(e))


@temporal_activity(
    time_limit=3600,
    queue="tasks_s",
)
def monitor_chat_test_executions():
    try:
        # Get all active test executions
        # Filter by the agent type actually used for this execution (AgentVersion snapshot),
        # not the current AgentDefinition value (which may change over time).
        agent_type_text = AgentDefinition.AgentTypeChoices.TEXT
        active_test_executions = (
            TestExecution.objects.filter(
                status__in=[
                    TestExecution.ExecutionStatus.PENDING,
                    TestExecution.ExecutionStatus.RUNNING,
                    TestExecution.ExecutionStatus.EVALUATING,
                ],
                picked_up_by_executor=False,
            )
            .filter(
                Q(agent_version__configuration_snapshot__agent_type=agent_type_text)
                | Q(agent_version__configuration_snapshot__agentType=agent_type_text)
                # Backward-compat fallback for older executions without agent_version populated.
                | Q(
                    agent_version__isnull=True,
                    agent_definition__agent_type=agent_type_text,
                )
                # Include prompt-based simulations (source_type="prompt")
                | Q(run_test__source_type=RunTest.SourceTypes.PROMPT)
            )
            .order_by("created_at", "id")
        )

        # A bounded batch per tick that rotates through every open run in
        # laps, so runs that never close cannot keep other runs from being
        # monitored. A lap runs from the oldest open run to the newest open
        # run when the lap started; each tick continues after the last run
        # the previous tick dispatched. Runs opened during a lap wait for the
        # next one, so a lap ends after at most ceil(N / batch size) ticks
        # for N open runs whatever the arrival rate, and every open run is
        # dispatched at least once every two laps.
        rows = active_test_executions.values_list("created_at", "id")
        cursor = _read_chat_monitor_cursor()
        current_batch = []
        lap_end = None
        if cursor is not None:
            (after_created_at, after_id), lap_end = cursor
            lap_end_created_at, lap_end_id = lap_end
            current_batch = list(
                rows.filter(
                    Q(created_at__gt=after_created_at)
                    | Q(created_at=after_created_at, id__gt=after_id)
                ).filter(
                    Q(created_at__lt=lap_end_created_at)
                    | Q(created_at=lap_end_created_at, id__lte=lap_end_id)
                )[:CHAT_MONITOR_BATCH_SIZE]
            )
        if len(current_batch) < CHAT_MONITOR_BATCH_SIZE:
            # The lap is over: start the next one from the oldest open run,
            # bounded by the newest open run now.
            lap_end = rows.order_by("-created_at", "-id").first()
            taken = {row_id for _, row_id in current_batch}
            for row in rows[:CHAT_MONITOR_BATCH_SIZE]:
                if len(current_batch) >= CHAT_MONITOR_BATCH_SIZE:
                    break
                if row[1] not in taken:
                    current_batch.append(row)

        for _, test_execution_id in current_batch:
            monitor_test_execution_for_chat.apply_async(args=(str(test_execution_id),))

        if current_batch and lap_end is not None:
            _write_chat_monitor_cursor(current_batch[-1], lap_end)

        return
    except Exception as e:
        logger.exception(f"Error monitoring chat call executions: {str(e)}")
        return


@temporal_activity(
    time_limit=1800,
    queue="tasks_s",
)
def monitor_test_execution_for_chat(test_execution_id: str):
    try:
        test_execution = TestExecution.objects.get(id=test_execution_id)

        # A stopped run is finished by the settle once its scoring is closed,
        # never moved from here.
        if test_execution.status in (
            TestExecution.ExecutionStatus.CANCELLED,
            TestExecution.ExecutionStatus.CANCELLING,
        ):
            return None

        call_executions = CallExecution.objects.filter(
            test_execution=test_execution
        ).exclude(status=CallExecution.CallStatus.CANCELLED)

        if (
            not call_executions.exists()
            and test_execution.status != TestExecution.ExecutionStatus.CANCELLED
        ):
            test_execution.status = TestExecution.ExecutionStatus.COMPLETED
            test_execution.save()

            logger.info(f"Test execution {test_execution.id} marked as completed")

            test_execution.eval_explanation_summary_status = (
                EvalExplanationSummaryStatus.PENDING
            )
            test_execution.save(update_fields=["eval_explanation_summary_status"])

            return

        all_terminal = True
        has_any_completed = False
        has_any_failed = False

        for call_execution in call_executions:
            if call_execution.status not in [
                CallExecution.CallStatus.COMPLETED,
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.CANCELLED,
            ]:
                all_terminal = False

            if call_execution.status == CallExecution.CallStatus.FAILED:
                has_any_failed = True

            if call_execution.status == CallExecution.CallStatus.COMPLETED:
                has_any_completed = True

        if all_terminal and has_any_completed:
            # Every call has left transport, but scoring may still be open: the
            # run is evaluating until the native settle says it is done.
            moved = TestExecution.objects.filter(
                id=test_execution.id, status__in=TRANSPORT_RUN_STATUSES
            ).update(status=TestExecution.ExecutionStatus.EVALUATING)
            settle_run(test_execution.id)
            if moved:
                notify_simulation_update(
                    organization_id=test_execution.run_test.organization_id,
                    run_test_id=str(test_execution.run_test_id),
                    test_execution_id=str(test_execution.id),
                )

        # All calls reached a terminal state but none completed successfully
        elif all_terminal and not has_any_completed and has_any_failed:
            # Only a run still open takes this verdict: the status read above
            # may be stale, and a run since stopped or finished must not be
            # overwritten. A scoring run counts as open: with no completed
            # call left the settle can never complete it, and it would take
            # a dispatcher slot on every pass for good.
            moved = TestExecution.objects.filter(
                id=test_execution.id, status__in=SETTLE_FROM_STATUSES
            ).update(status=TestExecution.ExecutionStatus.FAILED)
            if moved:
                logger.info(
                    f"Test execution {test_execution.id} marked as FAILED (all calls failed)"
                )
                notify_simulation_update(
                    organization_id=test_execution.run_test.organization_id,
                    run_test_id=str(test_execution.run_test_id),
                    test_execution_id=str(test_execution.id),
                )

        else:
            logger.info(
                f"Test execution {test_execution.id} set to {test_execution.status} status"
            )

    except Exception as e:
        logger.exception(f"Error monitoring test execution for chat: {str(e)}")
        return None


@temporal_activity(
    time_limit=1800,
    queue="tasks_s",
)
def monitor_chat_timeout_call_executions():
    """Fail native chats that started and then went quiet for 30 minutes, and
    close native chats left unstarted by a run that has gone quiet.

    A started chat (ONGOING) is timed from its last activity: its newest chat
    message, else its start. A native SDK row that never started (PENDING) is
    closed only when its whole run has had no activity for two hours, so a
    batch the SDK works through one chat at a time is left alone. Prompt rows
    waiting for the dispatcher (REGISTERED) and calls a hosted runner drives
    are never touched: their own runner closes them.
    """
    try:
        now = timezone.now()
        cutoff = now - timedelta(minutes=30)
        # A re-run queues a prompt-based call again on its old row, so its 30
        # minutes count from the re-run's snapshot, as a new call's count from
        # its row.
        requeued_since_cutoff = CallExecutionSnapshot.all_objects.filter(
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            created_at__gt=cutoff,
            call_execution__test_execution__run_test__source_type=(
                RunTest.SourceTypes.PROMPT
            ),
        ).values("call_execution_id")

        with transaction.atomic():
            # lock rows to avoid races if multiple workers run this
            ids = list[Any](
                CallExecution.objects.select_for_update(skip_locked=True)
                .filter(
                    simulation_call_type=CallExecution.SimulationCallType.TEXT,
                    completed_at__isnull=True,
                    created_at__lte=cutoff,
                )
                .exclude(
                    status__in=[
                        CallExecution.CallStatus.COMPLETED,
                        CallExecution.CallStatus.FAILED,
                        CallExecution.CallStatus.CANCELLED,
                    ]
                )
                .exclude(id__in=requeued_since_cutoff)
                .order_by("created_at", "id")
                .values_list("id", flat=True)[:50]
            )
        )
        _roll_up_chat_runs(
            _fail_native_chats(
                _abandoned_unstarted_chats(
                    now - timedelta(minutes=ABANDONED_CHAT_RUN_MINUTES)
                ),
                ABANDONED_CHAT_ENDED_REASON,
                now,
            )
        )
        return
    except Exception as e:
        logger.exception(f"Error monitoring chat call executions: {str(e)}")
        return


def _native_text_calls():
    """TEXT calls the platform itself drives. A call marked for an external
    runner, or on a run that has a hosted harness job, is closed by that
    runner. The job link also covers a repository run's calls after a rerun
    cleared their metadata."""
    # Any job row, soft-deleted or not, makes the run a hosted one.
    hosted_run = HostedHarnessJob._base_manager.filter(
        test_execution_id=OuterRef("test_execution_id")
    )
    return (
        CallExecution.objects.filter(
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            completed_at__isnull=True,
        )
        .exclude(call_metadata__contains={"external_runner": "alk"})
        .exclude(Exists(hosted_run))
    )


def _idle_started_chats(cutoff):
    latest_message_at = Subquery(
        ChatMessageModel.objects.filter(call_execution_id=OuterRef("pk"))
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    # A chat claimed by the prompt dispatcher is ONGOING a moment before its
    # worker stamps started_at; the claim stamps updated_at, so that is its
    # start until then.
    started = Coalesce(F("started_at"), F("updated_at"))
    return (
        _native_text_calls()
        .annotate(
            last_activity_at=Greatest(started, Coalesce(latest_message_at, started))
        )
        .filter(
            status=CallExecution.CallStatus.ONGOING,
            last_activity_at__lte=cutoff,
        )
    )


def _abandoned_unstarted_chats(cutoff):
    run_calls = CallExecution.objects.filter(
        test_execution_id=OuterRef("test_execution_id")
    )
    # The run's last activity: its newest chat message, call start, new call
    # or rerun reset. updated_at is left out, so the sweep's own writes do
    # not count.
    newest_created = Subquery(
        run_calls.order_by("-created_at").values("created_at")[:1]
    )
    newest_start = Subquery(
        run_calls.filter(started_at__isnull=False)
        .order_by("-started_at")
        .values("started_at")[:1]
    )
    newest_message = Subquery(
        ChatMessageModel.objects.filter(
            call_execution__test_execution_id=OuterRef("test_execution_id")
        )
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    newest_reset = Subquery(
        CallExecutionSnapshot.objects.filter(
            call_execution__test_execution_id=OuterRef("test_execution_id")
        )
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    return (
        _native_text_calls()
        .filter(status=CallExecution.CallStatus.PENDING)
        .exclude(
            test_execution__status__in=[
                TestExecution.ExecutionStatus.CANCELLING,
                TestExecution.ExecutionStatus.CANCELLED,
                TestExecution.ExecutionStatus.COMPLETED,
                TestExecution.ExecutionStatus.FAILED,
            ]
        )
        .annotate(
            run_last_activity_at=Greatest(
                newest_created,
                Coalesce(newest_start, newest_created),
                Coalesce(newest_message, newest_created),
                Coalesce(newest_reset, newest_created),
            )
        )
        .filter(run_last_activity_at__lte=cutoff)
    )


def _fail_native_chats(stale, ended_reason: str, now) -> list[Any]:
    """Fail up to 50 of ``stale`` and return their (id, test_execution_id)."""
    # Picked unlocked, with the run join, then locked and decided again, so a
    # chat that moved on since is left alone.
    candidate_ids = list(
        stale.order_by("created_at", "id").values_list("id", flat=True)[:50]
    )
    if not candidate_ids:
        return []

    with transaction.atomic():
        # Lock only the call rows, not the runs they are filtered by.
        failed = list[Any](
            stale.select_for_update(skip_locked=True, of=("self",))
            .filter(id__in=candidate_ids)
            .order_by("created_at", "id")
            .values_list("id", "test_execution_id")
        )
        CallExecution.objects.filter(id__in=[row[0] for row in failed]).update(
            status=CallExecution.CallStatus.FAILED,
            completed_at=now,
            ended_reason=ended_reason,
            updated_at=now,  # because .update() won't auto-update updated_at
        )
    return failed


def _roll_up_chat_runs(rows: list[Any]) -> None:
    """Roll up each run among failed (id, test_execution_id) rows once."""
    for test_execution_id in dict.fromkeys(row[1] for row in rows):
        _roll_up_chat_run(str(test_execution_id))


def _roll_up_chat_run(test_execution_id: str) -> None:
    """Queue the chat run monitor, or run it inline if it cannot be queued."""
    try:
        monitor_test_execution_for_chat.apply_async(args=(test_execution_id,))
    except Exception:
        logger.exception(
            "chat_timeout_monitor_dispatch_failed",
            test_execution_id=test_execution_id,
        )
        monitor_original = getattr(
            monitor_test_execution_for_chat, "_original_func", None
        )
        if callable(monitor_original):
            monitor_original(test_execution_id)


_SWEEP_CALL_FIELDS = (
    "id",
    "status",
    "call_metadata",
    "eval_outputs",
    "conversation_metrics_data",
    "overall_score",
    "completed_at",
    "ended_at",
    "created_at",
    "test_execution",
    "test_execution__status",
    "test_execution__run_test",
)


def _sweep_stuck_scoring_pass(now: datetime) -> dict[str, int]:
    """One pass of the scoring sweeper at ``now``; returns the sweep counts."""
    counts = dict.fromkeys(SWEEP_COUNT_KEYS, 0)
    # Runs are chosen by status alone, with no age limit, so a run stuck
    # since any date is still reached.
    open_calls = CallExecution.objects.filter(
        CALL_SCORING_OPEN_Q,
        test_execution__status__in=SWEEP_RUN_STATUSES,
        status=CallExecution.CallStatus.COMPLETED,
        deleted=False,
    )
    rows = list(
        scoring_values(
            open_calls.order_by("created_at", "id"),
            "test_execution__status",
            "test_execution__run_test_id",
        )
    )
    counts["scanned"] = len(rows)
    live_names, names = live_and_runnable_eval_names(
        {row["test_execution__run_test_id"] for row in rows}
    )
    # Due calls are picked unlocked, before the batch cut, so open calls that
    # are not due never take a slot from calls that are.
    due_ids = []
    for row in rows:
        inp = scoring_input_from_values(row)
        due = scoring_due(
            inp,
            runnable_ids=names.get(row["test_execution__run_test_id"], {}).keys(),
            live_ids=live_names.get(row["test_execution__run_test_id"], {}).keys(),
            cancelled=row["test_execution__status"] == "cancelling",
            now=now,
        )
        if needs_write(inp, due):
            due_ids.append(row["id"])
    counts["due"] = len(due_ids)
    if due_ids:
        with transaction.atomic():
            locked = (
                open_calls.select_for_update(skip_locked=True, of=("self",))
                .select_related("test_execution")
                .filter(id__in=due_ids[:SCORING_SWEEP_BATCH_SIZE])
                .only(*_SWEEP_CALL_FIELDS)
                .order_by("created_at", "id")
            )
            for call in locked:
                try:
                    # A savepoint per row, so one bad row cannot sink the
                    # batch; the locked copy is decided again, not trusted.
                    with transaction.atomic():
                        run_test_id = call.test_execution.run_test_id
                        key = close_due_scoring(
                            call,
                            names.get(run_test_id, {}),
                            now,
                            live_names.get(run_test_id, {}),
                        )
                except Exception:
                    counts["errors"] += 1
                    logger.exception(
                        "simulate_scoring_sweep_call_failed",
                        call_execution_id=str(call.id),
                    )
                    continue
                if key:
                    counts[key] += 1
    # Retries every settle that was missed: two calls closing in parallel,
    # a settle that swallowed an error, or this pass dying after its commit.
    # One run that raises must not starve the runs after it.
    for test_execution_id in list(settleable_run_ids()[:SCORING_SWEEP_BATCH_SIZE]):
        try:
            # Strict, so a settle that fails is counted and logged here
            # instead of being swallowed, and only a run it moved is counted.
            moved = settle_run(test_execution_id, strict=True)
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "simulate_scoring_sweep_settle_failed",
                test_execution_id=str(test_execution_id),
            )
            continue
        if moved:
            counts["settled"] += 1
    logger.info("simulate_scoring_sweep_finished", **counts)
    return counts


# No retry: the body catches its own errors, so only a pass that outlives its
# time limit would be retried, and that retry would start beside the thread of
# the pass it replaces. The next minute's pass picks the work up instead.
@temporal_activity(
    time_limit=SCORING_SWEEP_TIME_LIMIT_SECONDS,
    max_retries=0,
    queue="tasks_s",
)
def sweep_stuck_scoring() -> dict[str, int]:
    """Time out stuck eval and CSAT scoring in evaluating and cancelling runs."""
    try:
        return _sweep_stuck_scoring_pass(timezone.now())
    except Exception:
        logger.exception("simulate_scoring_sweep_failed")
        return dict.fromkeys(SWEEP_COUNT_KEYS, 0)


# Most prompt-based chat calls one dispatcher pass claims, across all organisations.
PROMPT_SIM_DISPATCH_BATCH_SIZE = 50
_PROMPT_SIM_ORG_FIELD = "test_execution__run_test__organization_id"


def _one_org_at_a_time(rows: list[tuple[Any, Any]], limit: int) -> list[Any]:
    """Up to ``limit`` ids from ``(organization, id)`` rows, taking one id from each
    organization in turn and keeping the given order within each organization."""
    by_organization: dict[Any, list[Any]] = {}
    for organization_id, one in rows:
        by_organization.setdefault(organization_id, []).append(one)
    return [
        one
        for turn in zip_longest(*by_organization.values())
        for one in turn
        if one is not None
    ][:limit]


@temporal_activity(
    time_limit=3600,
    queue="tasks_s",
)
def process_prompt_based_chat_simulations():
    """
    Process REGISTERED CallExecutions for prompt-based simulations.

    This activity picks up CallExecutions that:
    - Have status REGISTERED
    - Are TEXT type simulations
    - Belong to prompt-based RunTests (source_type="prompt")

    For each CallExecution, it initiates the chat and runs the full conversation.
    """
    # Lazy import: simulate.services.chat_sim imports from this module (circular)

    try:
        # Per-organisation concurrency limit.  Each org uses its own LLM API
        # keys, so there is no need for an application-wide cap.
        MAX_PER_ORG = int(os.getenv("PROMPT_SIM_MAX_CONCURRENT_PER_ORG", "10"))

        # Atomically claim REGISTERED CallExecutions to prevent duplicates on retry
        with transaction.atomic():
            waiting = CallExecution.objects.filter(
                status=CallExecution.CallStatus.REGISTERED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                test_execution__run_test__source_type=RunTest.SourceTypes.PROMPT,
            )
            # Organisations with queued calls, longest waiting first.  Calls are
            # chosen per organisation, so one organisation's backlog can never
            # keep another organisation's calls out of the batch.
            oldest_first = (
                waiting.values(_PROMPT_SIM_ORG_FIELD)
                .annotate(oldest=Min("created_at"))
                .order_by("oldest", _PROMPT_SIM_ORG_FIELD)
                .values_list(_PROMPT_SIM_ORG_FIELD, "oldest")
            )
            org_ids = [org_id for org_id, _oldest in oldest_first]

            if not org_ids:
                return 0

            # Per-org ongoing counts (single query)
            org_ongoing = dict(
                CallExecution.objects.filter(
                    status=CallExecution.CallStatus.ONGOING,
                    simulation_call_type=CallExecution.SimulationCallType.TEXT,
                    test_execution__run_test__source_type=RunTest.SourceTypes.PROMPT,
                    test_execution__run_test__organization_id__in=org_ids,
                )
                .values_list("test_execution__run_test__organization_id")
                .annotate(cnt=Count("id"))
                .values_list("test_execution__run_test__organization_id", "cnt")
            )

            # Give each dispatch its own claim on the reusable call row.
            claimed = []
            for ce in registered:
                org_id = ce.test_execution.run_test.organization_id
                current = org_ongoing.get(org_id, 0)
                if current < MAX_PER_ORG:
                    PromptChatUsage.from_call(ce).detach_recorded_usage(ce)
                    ce.status = CallExecution.CallStatus.ONGOING
                    ce.call_metadata = {
                        **(ce.call_metadata or {}),
                        PROMPT_CHAT_CLAIM_KEY: secrets.token_hex(32),
                    }
                    # Reset transient keys only; keep receipts and provider-turn history.
                    for key in (
                        PROMPT_CHAT_USAGE_RUN_KEY,
                        PROMPT_CHAT_LEGACY_KEY,
                        PROMPT_CHAT_TERMINAL_KEY,
                        "chat_session_id",
                        "vapi_chat_session_id",
                    ):
                        ce.call_metadata.pop(key, None)
                    claimed.append(ce)
                    org_ongoing[org_id] = current + 1

            CallExecution.objects.bulk_update(claimed, ["status", "call_metadata"])

        logger.info(
            f"Found {len(claimed)} REGISTERED prompt-based chat simulations to process"
        )

        for call in claimed:
            try:
                flush_prompt_chat_receipts(call)
            except PromptChatUsagePublishError:
                # Leave pending receipts for the activity, which can retry.
                pass
            run_single_prompt_chat.apply_async(
                args=(str(call.id),),
                kwargs={"claim_token": call.call_metadata[PROMPT_CHAT_CLAIM_KEY]},
            )

        return len(claimed)
    except Exception as e:
        logger.exception(f"Error processing prompt-based chat simulations: {str(e)}")
        return 0


def _owns_ongoing_prompt_claim(
    call_execution: CallExecution, usage: PromptChatUsage
) -> bool:
    metadata = call_execution.call_metadata or {}
    if metadata.get(PROMPT_CHAT_CLAIM_KEY) != usage.claim_token:
        reason = "claim_superseded"
    elif call_execution.deleted or call_execution.status != CallExecution.CallStatus.ONGOING:
        reason = "status_closed"
    elif (
        usage.claim_token is not None
        and usage.run_id is not None
        and metadata.get(PROMPT_CHAT_USAGE_RUN_KEY) is not None
        and metadata[PROMPT_CHAT_USAGE_RUN_KEY] != usage.run_id
    ):
        reason = "run_mismatch"
    else:
        return True
    logger.info(
        "prompt_chat_stale_write_refused",
        reason=reason,
        call_execution_id=str(call_execution.id),
    )
    return False


class PromptChatTerminalStoreError(RuntimeError):
    """The terminal payload is still available for another store attempt."""


def resume_prompt_terminal(
    call_execution: CallExecution, prompt_usage: PromptChatUsage
) -> bool | None:
    metadata = call_execution.call_metadata or {}
    terminal = metadata[PROMPT_CHAT_TERMINAL_KEY]
    run_test = call_execution.test_execution.run_test
    turn = terminal.get("turn")
    organization_id = run_test.organization_id
    workspace_id = run_test.workspace_id
    store = store_chat_messages
    sdk_terminal = sdk_prompt_terminal_payload(metadata)
    if sdk_terminal is not None:
        # Reuse the storage code without entering another activity wrapper's
        # connection lifecycle inside the scheduled sweep.
        store = store_chat_messages._original_func
        # Use the originally authorized workspace even for older runs whose
        # workspace is unset; the request could have used the org default.
        workspace_id = terminal.get("workspace_id") or workspace_id
        workspaces = Workspace.objects.filter(organization_id=organization_id)
        if workspace_id is None:
            workspace_id = (
                workspaces.filter(is_default=True).values_list("pk", flat=True).first()
            )
        elif not workspaces.filter(pk=workspace_id).exists():
            return None
        if workspace_id is None:
            return None
    return store(
        str(call_execution.id),
        str(organization_id),
        str(workspace_id),
        turn["input"] if turn else [],
        turn["output"] if turn else [],
        True,
        terminal["session"],
        datetime.fromisoformat(turn["timestamp"])
        if turn
        else call_execution.completed_at,
        turn["metrics"] if turn else None,
        prompt_usage=prompt_usage,
        finish_without_messages=turn is None,
        replayed_sdk_receipt_key=sdk_terminal["receipt"] if sdk_terminal else None,
    )


def recover_sdk_prompt_terminal(call_execution: CallExecution) -> bool | None:
    """Replay a terminal SDK handoff without relying on a delivery or a retry."""
    terminal = sdk_prompt_terminal_payload(call_execution.call_metadata or {})
    if call_execution.deleted or terminal is None:
        return False
    usage = PromptChatUsage.from_call(call_execution)
    usage.receipt_key = terminal["receipt"]
    if call_execution.status == CallExecution.CallStatus.ANALYZING:
        return resume_prompt_terminal(call_execution, usage)
    if call_execution.status == CallExecution.CallStatus.COMPLETED:
        return _finish_stored_prompt_chat(call_execution, usage, terminal["session"])
    return False


def _can_recover_prompt_chat(
    call_execution: CallExecution, claim_token: str | None
) -> bool:
    metadata = call_execution.call_metadata or {}
    if call_execution.deleted or metadata.get(PROMPT_CHAT_CLAIM_KEY) != claim_token:
        return False
    return (
        call_execution.status == CallExecution.CallStatus.COMPLETED
        or (
            call_execution.status == CallExecution.CallStatus.ANALYZING
            and PROMPT_CHAT_TERMINAL_KEY in metadata
        )
    )


def _recover_prompt_chat(call_execution: CallExecution) -> bool:
    from simulate.services.chat_sim import _metadata_session_id

    # The claim matched; use the original stored run and session for writes,
    # regardless of whether Temporal can supply the workflow run this time.
    usage = PromptChatUsage.from_call(call_execution)
    session_id = _metadata_session_id(call_execution.call_metadata or {})
    if call_execution.status == CallExecution.CallStatus.ANALYZING:
        resumed = resume_prompt_terminal(call_execution, usage)
        if resumed is None:
            raise PromptChatTerminalStoreError("Prompt chat terminal store failed")
        if resumed:
            return True
        # Another worker may have finished storage since our snapshot. Finish
        # evaluation dispatch only if the saved claim, run and session still own it.
    return _finish_stored_prompt_chat(call_execution, usage, session_id)


def _settle_unstored_prompt_usage(
    call_execution: CallExecution, usage: PromptChatUsage, *, session_id: str | None
) -> None:
    # Usage belongs to the provider work already done, even if the conversation
    # was refused, stopped, or superseded. Only append to the locked ledger.
    if usage.settlement_deferred:
        return
    with transaction.atomic():
        current = CallExecution.all_objects.select_for_update().get(pk=call_execution.pk)
        receipt_key = usage.freeze_recorded_receipt(current, session_id=session_id)
    if receipt_key is None:
        return
    if usage.terminal and not usage.legacy_attempted:
        TestExecutor._deduct_call_cost(current, prompt_usage=usage)
    flush_prompt_chat_receipts(call_execution, receipt_key)


@temporal_activity(
    time_limit=PROMPT_CHAT_ACTIVITY_TIMEOUT,
    queue="tasks_l",
)
def run_single_prompt_chat(call_execution_id: str, *, claim_token: str | None = None):
    """
    Run a single prompt-based chat simulation.

    This activity:
    1. Initiates the chat session
    2. Runs the full conversation loop
    3. Charges the attempt exactly once: a completed chat by its chat-ended
       store or finalize step, a failed, stopped or store-errored one here,
       for the tokens it used so far
    """
    with text_call_emission_scope() as emitted:
        return _run_single_prompt_chat(call_execution_id, emitted)


def _run_single_prompt_chat(call_execution_id: str, emitted: set[str]):
    # Lazy import: simulate.services.chat_sim imports from this module (circular)
    from simulate.services.chat_sim import (
        CHAT_STOPPED,
        _mark_chat_failed,
        _metadata_session_id,
        initiate_chat,
        run_prompt_based_conversation,
    )

    # Set once this attempt has claimed the call: only then can it have used
    # tokens. attempt_start is the start its messages and event id are keyed on.
    attempt_started = False
    attempt_start = None
    try:
        # Before the read: bounds the catch-up charge below to the messages
        # stored by the time this run saw the row.
        read_at = timezone.now()
        call_execution = CallExecution.objects.select_related(
            "test_execution",
            "test_execution__run_test",
            "test_execution__run_test__organization",
            "scenario",
        ).get(id=call_execution_id)
    except CallExecution.DoesNotExist:
        logger.info("prompt_chat_delivery_refused", reason="call_missing")
        return False

    delivery = PromptChatUsage(run_id=activity_workflow_run(), claim_token=claim_token)
    if (call_execution.call_metadata or {}).get(PROMPT_CHAT_TURNS_KEY):
        with transaction.atomic():
            current = CallExecution.all_objects.select_for_update().get(
                pk=call_execution.pk
            )
            recovery_delivery = delivery
            if delivery.claim_token is None:
                # Recover with the saved identity, not this delivery's view
                # of the workflow. Do not bind a new identity until start.
                recovery_delivery = PromptChatUsage.saved_legacy_dispatch(
                    current
                ) or PromptChatUsage(run_id=delivery.run_id)
            recover_prompt_chat_receipts(current, delivery=recovery_delivery)

    # Any delivery can acknowledge usage, including a delivery whose own
    # claim was superseded. An outage must trigger retry.
    flush_prompt_chat_receipts(call_execution)
    call_execution.refresh_from_db(
        fields=["status", "call_metadata", "completed_at", "deleted"],
        from_queryset=CallExecution.all_objects.all(),
    )
    if _can_recover_prompt_chat(call_execution, claim_token):
        return _recover_prompt_chat(call_execution)

    # Old payloads without a token can start only on unversioned claims.
    if not _owns_ongoing_prompt_claim(call_execution, delivery):
        return False

    organization = call_execution.test_execution.run_test.organization
    workspace = call_execution.test_execution.run_test.workspace

    try:
        from ee.usage.schemas.event_types import BillingEventType
    except ImportError:
        BillingEventType = None
    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None

    usage_check_failed = False
    usage_refused = None
    if check_usage is not None and BillingEventType is not None:
        try:
            usage_check = check_usage(
                str(organization.id), BillingEventType.TEXT_CALL
            )
        except Exception:
            # The call shows the fixed sentence; the error goes to the log.
            logger.exception(
                "prompt_chat_usage_check_failed",
                call_execution_id=call_execution_id,
            )
            usage_check_failed = True
        else:
            if not usage_check.allowed:
                usage_refused = usage_check.reason or "Usage limit exceeded"

    # Recheck under lock: an overlapping delivery may have committed its
    # terminal payload while this one was doing the usage check.
    with transaction.atomic():
        call_execution.refresh_from_db(
            fields=["status", "call_metadata", "completed_at", "deleted"],
            from_queryset=CallExecution.all_objects.select_for_update(),
        )
        recover = _can_recover_prompt_chat(call_execution, claim_token)
        if not recover:
            if not _owns_ongoing_prompt_claim(call_execution, delivery):
                return False
            if usage_check_failed or usage_refused is not None:
                call_execution.status = CallExecution.CallStatus.FAILED
                if usage_check_failed:
                    set_ended_reason(
                        call_execution, USAGE_CHECK_FAILED, EndedReasonSource.FIXED
                    )
                else:
                    set_ended_reason(
                        call_execution, usage_refused, EndedReasonSource.USAGE
                    )
                logger.info(
                    "prompt_chat_start_refused",
                    reason=("usage_check_failed" if usage_check_failed else "usage_refused"),
                )
                call_execution.save(
                    update_fields=["status", "ended_reason", "call_metadata"]
                )
                return False
            metadata = call_execution.call_metadata or {}
            if delivery.claim_token is None:
                # This payload has no dispatcher claim. The first start pins
                # its receipt identity even if the workflow run was unreadable.
                delivery = PromptChatUsage.saved_legacy_dispatch(
                    call_execution, allow_reopen=not activity.in_activity()
                ) or delivery
                if delivery.run_id is None and delivery.legacy_dispatch is None:
                    delivery.bind_legacy_dispatch(metadata)
            else:
                # A claimed dispatch can adopt a readable run only before
                # any prior delivery created durable work for the claim.
                saved_run = metadata.get(PROMPT_CHAT_USAGE_RUN_KEY)
                if saved_run is not None or delivery.has_recorded_turns(call_execution):
                    delivery.run_id = saved_run
            if PROMPT_CHAT_USAGE_RUN_KEY in metadata:
                # Only a prior workflow start can own this stored prefix. Pin
                # it before new provider work so recovery needs no redelivery.
                delivery.seed_pre_journal_transcript(call_execution)
            call_execution.call_metadata = {
                **metadata,
                PROMPT_CHAT_USAGE_RUN_KEY: delivery.run_id,
            }
            call_execution.call_metadata.pop(PROMPT_CHAT_TERMINAL_KEY, None)
            call_execution.started_at = timezone.now()
            call_execution.save(update_fields=["started_at", "call_metadata"])

    if recover:
        return _recover_prompt_chat(call_execution)

    logger.info(
        "prompt_chat_simulation_starting",
        call_execution_id=call_execution_id,
    )

    session_id = _metadata_session_id(call_execution.call_metadata or {})
    try:
        initial_messages = initiate_chat(
            call_execution, organization, workspace, prompt_usage=delivery
        )
        success = False
        if initial_messages is not None:
            session_id = _metadata_session_id(call_execution.call_metadata or {})
            with delivery.maintain_turn_liveness(call_execution):
                success = run_prompt_based_conversation(
                    call_execution=call_execution,
                    organization=organization,
                    workspace=workspace,
                    max_turns=10,
                    prompt_usage=delivery,
                )
    except (
        PromptChatUsagePersistenceError,
        PromptChatUsagePublishError,
        PromptChatTerminalStoreError,
    ):
        raise
    except Exception:
        logger.exception(
            "prompt_chat_activity_failed", call_execution_id=call_execution_id
        )
        try:
            _mark_chat_failed(
                call_execution,
                CHAT_STOPPED,
                EndedReasonSource.FIXED,
                attempt=delivery,
                session_id=session_id,
            )
        except Exception:
            logger.exception(
                "prompt_chat_failure_update_failed", call_execution_id=call_execution_id
            )
        success = False

    # Receipt persistence and publication failures must reach the activity retry.
    _settle_unstored_prompt_usage(call_execution, delivery, session_id=session_id)
    logger.info(
        "prompt_chat_simulation_completed",
        call_execution_id=call_execution_id,
        success=success,
    )
    return success
