import os
import uuid
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from typing import Any

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Exists, F, Min, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import (  # SimulatorAgent
    AgentDefinition,
    CallExecution,
    CallExecutionSnapshot,
    HostedHarnessJob,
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
from simulate.services.test_executor import (
    TestExecutor,
    _run_simulate_evaluations_task,
    emit_text_call_usage,
    text_call_emission_scope,
    text_call_usage_totals,
)
from simulate.utils.chat_simulation import (
    _aggregate_chat_metrics,
    _calculate_tokens_from_messages,
)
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

# Key in store_chat_messages' ``metrics`` carrying the start of the attempt
# whose chat-ended send wrote ANALYZING, as whole microseconds since the Unix
# epoch. An int, like the other metrics values, so the drop-in runner's JSON
# round trip keeps it exact. Workers without this fence read only the token
# and latency keys, so they ignore it; API clients cannot send it, as
# SendChatRequest accepts only its listed metric keys.
CHAT_STORE_ATTEMPT_START_KEY = "attempt_started_at_us"
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_MICROSECOND = timedelta(microseconds=1)


def chat_store_metrics(metrics, attempt_start):
    """``metrics`` for the chat-ended store of the attempt started at
    ``attempt_start``: a copy that also carries that start, so the store
    completes, charges and evaluates the call only while it is still that
    attempt's ANALYZING call. The caller's dict is not changed. Without an
    aware start, ``metrics`` as given: the store then behaves as before."""
    if not isinstance(attempt_start, datetime) or timezone.is_naive(attempt_start):
        return metrics
    carried = dict(metrics) if isinstance(metrics, dict) else {}
    since_epoch = attempt_start - _UNIX_EPOCH
    carried[CHAT_STORE_ATTEMPT_START_KEY] = since_epoch // _ONE_MICROSECOND
    return carried


def _attempt_start_from_metrics(metrics) -> datetime | None:
    """The attempt start a chat-ended store carries in ``metrics`` (see
    CHAT_STORE_ATTEMPT_START_KEY), or None when it carries none. Reads the
    int the sender writes, and also a datetime or its string form (what a
    JSON round trip with ``default=str`` leaves of one). An unreadable value
    is logged and read as none."""
    if not isinstance(metrics, dict):
        return None
    carried = metrics.get(CHAT_STORE_ATTEMPT_START_KEY)
    if carried is None:
        return None
    value = carried
    attempt_start = None
    try:
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        elif isinstance(value, str):
            text = value.strip()
            if text.lstrip("-").isdigit():
                value = int(text)
            else:
                value = datetime.fromisoformat(text)
        if isinstance(value, datetime):
            attempt_start = (
                value.replace(tzinfo=UTC) if timezone.is_naive(value) else value
            )
        elif isinstance(value, int) and not isinstance(value, bool):
            attempt_start = _UNIX_EPOCH + value * _ONE_MICROSECOND
    except (OverflowError, TypeError, ValueError):
        attempt_start = None
    if attempt_start is None:
        logger.warning(
            "chat_store_attempt_start_unreadable", value=repr(carried)[:100]
        )
    return attempt_start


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
    chat_session_id: str,
    create_timestamp: datetime,
    metrics: dict[str, float | int | None] | None = None,
):
    try:
        organization = Organization.objects.get(id=organization_id)
        workspace = Workspace.objects.get(id=workspace_id)
        call_execution = CallExecution.objects.get(id=call_execution_id)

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

        # Calculate tokens for input messages (user)
        # Use metrics from LLM provider if available (more accurate), otherwise estimate
        if (
            metrics
            and isinstance(metrics, dict)
            and metrics.get("input_tokens") is not None
        ):
            input_tokens = int(metrics["input_tokens"])
            logger.debug(
                "using_llm_input_tokens",
                call_execution_id=call_execution_id,
                input_tokens=input_tokens,
            )
        else:
            input_tokens = _calculate_tokens_from_messages(
                input_messages_content, input_messages_dict
            )
            logger.debug(
                "estimated_input_tokens",
                call_execution_id=call_execution_id,
                input_tokens=input_tokens,
            )

        # Calculate tokens for output messages (assistant)
        # Use metrics from LLM provider if available (more accurate), otherwise estimate
        if (
            metrics
            and isinstance(metrics, dict)
            and metrics.get("output_tokens") is not None
        ):
            output_tokens = int(metrics["output_tokens"])
            logger.debug(
                "using_llm_output_tokens",
                call_execution_id=call_execution_id,
                output_tokens=output_tokens,
            )
        else:
            output_tokens = _calculate_tokens_from_messages(
                output_messages_content, output_messages_dict
            )
            logger.debug(
                "estimated_output_tokens",
                call_execution_id=call_execution_id,
                output_tokens=output_tokens,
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
            call_execution=call_execution,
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
            call_execution=call_execution,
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

        ChatMessageModel.objects.bulk_create(chats_messages)

        # Notify frontend so the simulation runs grid refreshes
        notify_simulation_update(
            organization_id=organization_id,
            run_test_id=str(call_execution.test_execution.run_test_id),
            test_execution_id=str(call_execution.test_execution_id),
        )

        if chat_ended:
            # A store that carries its attempt's start completes, charges and
            # evaluates the call only while the call still holds that start
            # and the ANALYZING its chat-ended send wrote: a call another
            # attempt started again, or one cancelled or closed meanwhile,
            # keeps its outcome. A store without it behaves as before.
            attempt_start = _attempt_start_from_metrics(metrics)
            own_attempt_calls = None
            if attempt_start is not None:
                own_attempt_calls = CallExecution.objects.filter(
                    id=call_execution.id,
                    started_at=attempt_start,
                    status=CallExecution.CallStatus.ANALYZING,
                )
                if not own_attempt_calls.exists():
                    logger.info(
                        "chat_ended_store_on_a_call_no_longer_its_own",
                        call_execution_id=str(call_execution.id),
                    )
                    return True

            # Aggregate metrics from all chat messages for this call execution
            # (sets them on call_execution; they are written with the status)
            _aggregate_chat_metrics(call_execution)

            if own_attempt_calls is None:
                # cut cost for chat sim: this attempt's messages only, as a
                # rerun keeps the earlier attempts' messages
                TestExecutor._deduct_call_cost(
                    call_execution, attempt_messages_only=True
                )
                logger.info(
                    f"Successfully deducted cost for chat call {call_execution.id}"
                )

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

            if not call_metadata.get("eval_started"):
                call_metadata["eval_started"] = True
                call_execution.call_metadata = call_metadata
                should_start_evals = True

            completed_fields = [
                "status",
                "ended_at",
                "duration_seconds",
                "call_metadata",
                "conversation_metrics_data",
                "overall_score",
            ]
            if own_attempt_calls is None:
                call_execution.save(update_fields=completed_fields)
            else:
                # Claim the call before charging it: the completion is a
                # conditional write, and only the store that made it charges.
                if not own_attempt_calls.update(
                    **{name: getattr(call_execution, name) for name in completed_fields}
                ):
                    # Started again, cancelled or closed after the check above
                    # (the aggregate's CSAT evaluation can take seconds).
                    logger.info(
                        "chat_ended_store_on_a_call_no_longer_its_own",
                        call_execution_id=str(call_execution.id),
                    )
                    return True
                # The charge reads only started_at and the stored messages,
                # so charging after the completion counts the same messages.
                TestExecutor._deduct_call_cost(
                    call_execution, attempt_messages_only=True
                )
                logger.info(
                    f"Successfully deducted cost for chat call {call_execution.id}"
                )

            if should_start_evals:
                try:
                    _run_simulate_evaluations_task.apply_async(
                        args=(str(call_execution.id),)
                    )
                    logger.info(
                        f"Started evaluations for call after completion {call_execution.id}"
                    )
                except Exception as dispatch_error:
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

        return True
    except Exception as e:
        logger.exception(f"Error storing chat messages: {str(e)}")
        return None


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
            # Lazy import to avoid circular dependency
            from simulate.tasks.eval_summary_tasks import run_eval_summary_task

            run_eval_summary_task.apply_async(args=(str(test_execution.id),))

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
        # Each path rolls up the runs of the chats it failed before the next
        # path runs, so a run whose last open chat was failed settles or fails
        # instead of waiting.
        _roll_up_chat_runs(
            _fail_native_chats(
                _idle_started_chats(now - timedelta(minutes=CHAT_TIMEOUT_MINUTES)),
                CHAT_TIMEOUT_ENDED_REASON,
                now,
            )
        )
        # Before the abandoned pass, so it cannot close them as never started.
        _roll_up_chat_runs(_restore_stranded_retry_claims(now))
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


def _restore_stranded_retry_claims(now) -> list[Any]:
    """Put back FAILED with no start, as its own release would, up to 50 failed
    starts whose retry claim was left PENDING with no message since (its
    initiate died before releasing it). They keep the failure's reason and end,
    so stay retryable. Returns their (id, test_execution_id)."""
    # Lazy import to avoid circular dependency
    from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT, _messages_since

    stranded = _native_text_calls().filter(
        ~Exists(_messages_since(OuterRef("started_at"))),
        status=CallExecution.CallStatus.PENDING,
        started_at__lte=now - CHAT_START_CLAIM_TIMEOUT,
        ended_at__isnull=False,
    )
    oldest = stranded.order_by("created_at", "id")
    rows = list(oldest.values_list("id", "test_execution_id")[:50])
    # Decided again in the update, so a claim that moved on since is kept.
    stranded.filter(id__in=[row[0] for row in rows]).update(
        status=CallExecution.CallStatus.FAILED, started_at=None
    )
    return rows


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

            # Pick calls respecting per-org limit.  Organisations already at the
            # cap are left out before the batch limit; each other organisation
            # locks only as many of its own oldest calls as it has room for.
            with_room = [
                org_id for org_id in org_ids if org_ongoing.get(org_id, 0) < MAX_PER_ORG
            ][:PROMPT_SIM_DISPATCH_BATCH_SIZE]
            candidates: list[tuple[Any, Any]] = []
            for org_id in with_room:
                room = min(
                    MAX_PER_ORG - org_ongoing.get(org_id, 0),
                    PROMPT_SIM_DISPATCH_BATCH_SIZE,
                )
                locked = (
                    waiting.filter(**{_PROMPT_SIM_ORG_FIELD: org_id})
                    .select_for_update(skip_locked=True, of=("self",))
                    .order_by("created_at", "id")
                    .values_list("id", flat=True)[:room]
                )
                candidates.extend((org_id, call_id) for call_id in locked)
            # One organisation at a time, so the batch limit is shared fairly.
            call_ids = _one_org_at_a_time(candidates, PROMPT_SIM_DISPATCH_BATCH_SIZE)

            if call_ids:
                # The claim stamps updated_at, so the chat timeout sweep times
                # a claimed chat from its claim until its worker sets
                # started_at, not from when it was queued.
                CallExecution.objects.filter(id__in=call_ids).update(
                    status=CallExecution.CallStatus.ONGOING,
                    updated_at=timezone.now(),
                )

        logger.info(
            f"Found {len(call_ids)} REGISTERED prompt-based chat simulations to process"
        )

        for call_id in call_ids:
            run_single_prompt_chat.apply_async(args=(str(call_id),))

        return len(call_ids)
    except Exception as e:
        logger.exception(f"Error processing prompt-based chat simulations: {str(e)}")
        return 0


def _prompt_chat_outcome(status: str) -> str:
    """The ``outcome`` of an attempt whose conversation returned without its
    completed charge, read from the call's status.

    ANALYZING or COMPLETED means the chat ended (chat-ended store or
    finalize step) but that step's charge was not emitted here: the store,
    or the finalize step's metrics step, raised first ("store_error" covers
    both). FAILED is a failed conversation; anything else (cancelled, reset
    by a rerun, or still ongoing) is a chat stopped from elsewhere."""
    if status == CallExecution.CallStatus.FAILED:
        return "failed"
    if status in (
        CallExecution.CallStatus.ANALYZING,
        CallExecution.CallStatus.COMPLETED,
    ):
        return "store_error"
    return "stopped"


def _charge_unbilled_prompt_chat(
    call_execution_id: str,
    emitted: set[str],
    *,
    started_at: Any,
    outcome: str | None = None,
    until: Any = None,
) -> None:
    """Charge the tokens a prompt-chat attempt used so far, unless its TEXT_CALL
    event was already emitted in this attempt.

    ``started_at`` is the attempt's own start, as its run wrote it: the
    charge counts the messages stored since then, and its event id is keyed
    on it, as the completed charge's is. The row is not read for it, since a
    rerun may reset or rewrite it while the attempt runs. Without a start
    datetime nothing is charged. With an ``until`` datetime, messages stored
    after it are not counted.

    ``emitted`` is the attempt's ``text_call_emission_scope``: the chat-ended
    store and the finalize step both run synchronously in this thread, so a
    completed charge of this attempt is always recorded there, whatever
    status the call shows afterwards (a finalize error after its charge
    turns ANALYZING into FAILED). The event uses the attempt's event id, so
    a charge this attempt could not see (made in another process) is still
    one charge to the consumer. ``outcome`` defaults to the one read from
    the call's status. No tokens, no event: an amount of 0 is not usage.
    Never raises."""
    if not isinstance(started_at, datetime):
        return
    try:
        call_execution = CallExecution.objects.select_related(
            "test_execution__run_test"
        ).get(id=call_execution_id)
        if str(call_execution.id) in emitted:
            return
        # Not saved: keys the totals and the event id to this attempt.
        call_execution.started_at = started_at
        turns, total_tokens = text_call_usage_totals(
            call_execution, since_start=True, until=until
        )
        emit_text_call_usage(
            call_execution,
            org_id=str(call_execution.test_execution.run_test.organization_id),
            total_tokens=total_tokens,
            turns=turns,
            outcome=outcome or _prompt_chat_outcome(call_execution.status),
        )
    except Exception:
        logger.exception(
            "prompt_chat_partial_usage_event_failed",
            call_execution_id=call_execution_id,
        )


def _charge_interrupted_prompt_chat(
    call_execution: CallExecution, read_at: datetime
) -> None:
    """Charge an earlier run of this activity for the call that stopped
    without charging: its worker died, or it outran the time limit, and
    Temporal runs the activity again.

    Runs whatever the call's status: while the earlier run was dead, a stop
    (CANCELLED), the chat timeout monitor (FAILED) or its own chat-ended
    store (ANALYZING) may have moved the call out of ONGOING, and this run
    returns at the ONGOING check without starting. The messages stored since
    the row's ``started_at`` are that earlier attempt's. They are charged
    under its event id (keyed on that ``started_at``, as its completed
    charge was) before this attempt moves ``started_at``: if the earlier
    attempt did charge, this is the same event id, which the consumer
    de-duplicates. On a first run ``started_at`` is the registration time
    (or unset) and no message is stored after it, so nothing is sent. Its
    own emission scope: this charge is not the new attempt's.

    ``read_at`` is a time taken before ``call_execution`` was read: only
    messages stored by then are counted. A run still live (the retry
    replaced it after a time-out) may write a new ``started_at`` after this
    read and store messages under it; those are its own attempt's, charged
    under its id, not under the start read here."""
    with text_call_emission_scope() as earlier:
        _charge_unbilled_prompt_chat(
            str(call_execution.id),
            earlier,
            started_at=call_execution.started_at,
            outcome="failed",
            until=read_at,
        )


def _claim_prompt_chat_attempt(call_execution: CallExecution) -> bool:
    """Start this attempt: write a new ``started_at`` if the call is still
    ONGOING with the start this run read. False when another run moved
    either first.

    The check and the write are one UPDATE, so two runs that read the same
    row (a Temporal retry and the run it replaced) cannot both start, and a
    run whose earlier attempt charged after the read (it leaves ONGOING
    first) does not start a second conversation."""
    seen = call_execution.started_at
    started_at = timezone.now()
    claim = CallExecution.objects.filter(
        id=call_execution.id, status=CallExecution.CallStatus.ONGOING
    )
    if seen is None:
        claim = claim.filter(started_at__isnull=True)
    else:
        claim = claim.filter(started_at=seen)
    if not claim.update(started_at=started_at):
        return False
    call_execution.started_at = started_at
    return True


@temporal_activity(
    time_limit=1800,
    queue="tasks_l",
)
def run_single_prompt_chat(call_execution_id: str):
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
        ChatStartClaimLost,
        _fail_unless_finished,
        initiate_chat,
        run_prompt_based_conversation,
    )

    # Set once this attempt has claimed the call: only then can it have used
    # tokens. attempt_start is the start its messages and event id are keyed on.
    attempt_started = False
    attempt_start = None
    # Set once the call was read: read_start is the start this run saw before
    # any claim. A failure before the claim is fenced on it.
    call_read = False
    read_start = None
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
        call_read = True
        read_start = call_execution.started_at

        # A run of this activity that stopped before charging (a retry is
        # running now): charge its tokens before the status check or a
        # blocked usage check returns, or this attempt moves started_at.
        _charge_interrupted_prompt_chat(call_execution, read_at)

        # Only process calls claimed by the dispatcher (ONGOING)
        if call_execution.status != CallExecution.CallStatus.ONGOING:
            logger.info(
                f"CallExecution {call_execution_id} not in expected ONGOING status (status={call_execution.status})"
            )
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

        if check_usage is not None and BillingEventType is not None:
            usage_check = check_usage(str(organization.id), BillingEventType.TEXT_CALL)
            if not usage_check.allowed:
                # Only the ONGOING call this run read, under the start it
                # read: a call that finished, ended its chat or was started
                # again by another run since keeps that.
                CallExecution.objects.filter(
                    id=call_execution.id,
                    status=CallExecution.CallStatus.ONGOING,
                    started_at=read_start,
                ).update(
                    status=CallExecution.CallStatus.FAILED,
                    ended_reason=usage_check.reason or "Usage limit exceeded",
                )
                return False

        logger.info(
            "prompt_chat_simulation_starting",
            call_execution_id=call_execution_id,
        )

        # Record start time for duration calculation, claiming the attempt
        if not _claim_prompt_chat_attempt(call_execution):
            logger.info(
                "prompt_chat_attempt_not_claimed",
                call_execution_id=call_execution_id,
            )
            return False
        attempt_started = True
        attempt_start = call_execution.started_at

        # Step 1: Initiate the chat, fenced on this attempt's claim (as the
        # SDK path is): a call cancelled, closed or started again meanwhile
        # is never written to.
        try:
            initiate_chat(call_execution, organization, workspace, attempt_start)
        except ChatStartClaimLost:
            # A stopped attempt: no status is written. Only one whose own
            # start landed (initiate_chat's, which moves started_at off the
            # claim) can have stored a message; before it, every message
            # since the claim is another attempt's.
            logger.info(
                "prompt_chat_start_claim_lost",
                call_execution_id=call_execution_id,
            )
            if call_execution.started_at != attempt_start:
                _charge_unbilled_prompt_chat(
                    call_execution_id, emitted, started_at=call_execution.started_at
                )
            return False
        finally:
            # initiate_chat writes its own start before its first message;
            # the conversation may reload the row, so keep it here.
            attempt_start = call_execution.started_at

        # Step 2: Run the full conversation
        success = run_prompt_based_conversation(
            call_execution=call_execution,
            organization=organization,
            workspace=workspace,
            max_turns=10,
        )

        # A completed conversation was charged, with its TEXT_CALL event, by
        # TestExecutor._deduct_call_cost (from the chat-ended store or the
        # finalize step). A failed, stopped or store-errored one is charged
        # here for the tokens used so far, only if that did not happen.
        _charge_unbilled_prompt_chat(
            call_execution_id, emitted, started_at=attempt_start
        )

        logger.info(
            "prompt_chat_simulation_completed",
            call_execution_id=call_execution_id,
            success=success,
        )

        return success

    except Exception as e:
        logger.exception(
            f"Error running prompt-based chat simulation {call_execution_id}: {str(e)}"
        )
        # Mark as failed if not already, only under the start this run holds,
        # so another run's call (a live run this one replaced after a
        # time-out, or a retry that started the call again) is never failed.
        # Once claimed, the attempt's own ANALYZING is not a finished call,
        # as in run_prompt_based_conversation; before the claim every
        # finished status, ANALYZING included, is kept. A run that could not
        # read the call holds no start and writes nothing: the chat timeout
        # sweep closes a call left ONGOING.
        try:
            if attempt_started:
                _fail_unless_finished(
                    call_execution,
                    str(e),
                    started_at=attempt_start,
                    protected=(
                        CallExecution.CallStatus.COMPLETED,
                        CallExecution.CallStatus.FAILED,
                        CallExecution.CallStatus.CANCELLED,
                    ),
                )
            elif call_read:
                _fail_unless_finished(call_execution, str(e), started_at=read_start)
        except Exception:
            pass
        if attempt_started:
            # The attempt failed, whichever status the save above left.
            _charge_unbilled_prompt_chat(
                call_execution_id,
                emitted,
                started_at=attempt_start,
                outcome="failed",
            )
        return False
