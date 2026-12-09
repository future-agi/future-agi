"""Replay the failure cleanup recorded for a markerless Vapi result timeout."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.exceptions import ActivityError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_L, QUEUE_S
from simulate.temporal.retry_policies import NO_RETRY_POLICY
from simulate.temporal.types import activities as args
from simulate.temporal.types.call_execution import (
    CallExecutionInput,
    CallExecutionOutput,
)

voice = pytest.importorskip("ee.voice.temporal.workflows.call_execution_workflow")


async def _step(name: str, queue: str, arg: object, *, seconds: int = 30) -> None:
    """Record one server attempt so the result fetch reaches its deadline in CI."""
    await workflow.execute_activity(
        name,
        arg,
        task_queue=queue,
        start_to_close_timeout=timedelta(seconds=seconds),
        retry_policy=NO_RETRY_POLICY,
    )


@workflow.defn(name="CallExecutionWorkflow")
class _MarkerlessInboundCall:
    """Frozen command sequence for an admitted inbound call whose result times out."""

    def __init__(self) -> None:
        self.admitted = False

    @workflow.signal
    async def slot_granted(self, call_id: str) -> None:
        self.admitted = True

    @workflow.run
    async def run(self, input: CallExecutionInput) -> CallExecutionOutput:
        call = input.call_id
        workflow_id = workflow.info().workflow_id
        balance = args.CheckBalanceInput(
            org_id=input.org_id,
            estimated_duration_minutes=30,
            test_execution_id=input.test_execution_id,
            call_id=call,
        )
        status = {
            "call_id": call,
            "test_execution_id": input.test_execution_id,
            "result_storage_error": None,
        }
        workflow.patched("native-run-credit-limit")
        await _step("check_call_balance", QUEUE_S, balance)
        await _step(
            "prepare_call",
            QUEUE_S,
            args.PrepareCallInput(call, input.workspace_id),
        )
        workflow.patched("livekit-provider")
        await _step(
            "request_call_slot",
            QUEUE_S,
            args.RequestSlotInput(workflow_id, call, input.org_id),
        )
        await workflow.wait_condition(lambda: self.admitted)
        await _step("check_call_balance", QUEUE_S, balance)
        await _step(
            "initiate_call",
            QUEUE_L,
            args.InitiateCallInput(
                call,
                {},
                metadata={"workflow_id": workflow_id},
                provider="vapi",
            ),
        )
        await _step("update_call_status", QUEUE_S, {**status, "status": "ongoing"})
        workflow.patched("monitor-call-max-duration-30min")
        workflow.patched("monitor-call-timeout-30min")
        await _step(
            "monitor_call_until_complete",
            QUEUE_L,
            args.MonitorCallInput(call, "call", "inbound", "vapi"),
        )
        await _step("release_call_slot", QUEUE_L, args.ReleaseSlotInput(call))
        await _step("update_call_status", QUEUE_S, {**status, "status": "analyzing"})
        await _step(
            "signal_call_analyzing",
            QUEUE_L,
            args.SignalCallAnalyzingInput(input.test_workflow_id, call),
        )
        try:
            await _step(
                "fetch_and_persist_call_result",
                QUEUE_L,
                args.FetchAndPersistCallResultInput(
                    call,
                    "ended",
                    "call",
                    "vapi",
                    "inbound",
                    duration_seconds=120,
                ),
                seconds=1,
            )
        except ActivityError as exc:
            error = str(exc)
        else:
            return CallExecutionOutput("completed", call)

        workflow.start_activity(
            "report_workflow_error",
            args.ReportErrorInput(
                workflow_name="CallExecutionWorkflow",
                workflow_id=workflow_id,
                error_message=error,
                error_type="ActivityError",
                context={"call_id": call, "org_id": input.org_id},
            ),
            task_queue=QUEUE_S,
            start_to_close_timeout=timedelta(seconds=10),
        )
        await _step("update_call_status", QUEUE_S, {**status, "status": "failed"})
        workflow.patched("phone-dispatcher")
        await _step(
            "fetch_and_persist_call_result",
            QUEUE_L,
            args.FetchAndPersistCallResultInput(
                call,
                "failed",
                "call",
                "vapi",
                "inbound",
                allow_missing_provider_data=True,
                end_reason=error,
            ),
        )
        workflow.patched("conversation-validity-gating-v2")
        await _step(
            "persist_processing_skip_state",
            QUEUE_S,
            args.PersistProcessingSkipStateInput(
                call_id=call,
                processing_skipped=True,
                processing_skip_reason=(
                    "Call transcript is unavailable and we could not determine call "
                    "duration, so processing was skipped."
                ),
                mark_eval_outputs_skipped=True,
            ),
        )
        await _step(
            "signal_call_completed",
            QUEUE_L,
            args.SignalCallCompleteInput(input.test_workflow_id, call, "failed", True),
        )
        return CallExecutionOutput("failed", call, provider_call_id="call", error=error)


def _reply(name: str, **result: Any) -> Callable[..., Awaitable[dict[str, Any] | None]]:
    @activity.defn(name=name)
    async def respond(arg: dict[str, Any]) -> dict[str, Any] | None:
        if name == "fetch_and_persist_call_result" and not arg.get(
            "allow_missing_provider_data"
        ):
            await asyncio.sleep(3)
        return result or None

    return respond


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_markerless_fetch_timeout_replays_failure_cleanup(
    temporal_test_server_options: dict[str, str],
) -> None:
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options,
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[_MarkerlessInboundCall],
                activities=[
                    _reply("initiate_call", success=True, provider_call_id="call"),
                    _reply(
                        "monitor_call_until_complete",
                        success=True,
                        status="ended",
                        duration_seconds=120,
                    ),
                    _reply("release_call_slot"),
                    _reply("signal_call_analyzing"),
                    _reply("fetch_and_persist_call_result", success=True),
                    _reply("signal_call_completed"),
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=QUEUE_S,
                activities=[
                    _reply("check_call_balance", sufficient=True),
                    _reply("prepare_call", is_outbound=False, provider="vapi"),
                    _reply("request_call_slot"),
                    _reply("update_call_status"),
                    _reply("report_workflow_error"),
                    _reply("persist_processing_skip_state"),
                ],
            ),
        ):
            handle = await env.client.start_workflow(
                _MarkerlessInboundCall.run,
                CallExecutionInput("call", "org", "workspace", "parent", "test"),
                id="call-result-timeout",
                task_queue=QUEUE_L,
            )
            await handle.signal("slot_granted", "call")
            result = await asyncio.wait_for(handle.result(), timeout=30)
            assert result.status == "failed"
            history = await handle.fetch_history()

    assert not any(
        b"account-for-fetch-timeout" in payload.data
        for event in history.events
        for detail in event.marker_recorded_event_attributes.details.values()
        for payload in detail.payloads
    )
    (timeout,) = [
        event
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT
    ]
    assert not any(
        e.event_type == EventType.EVENT_TYPE_TIMER_STARTED for e in history.events
    )
    scheduled = {
        event.event_id: event.activity_task_scheduled_event_attributes.activity_type
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    }
    fetch_id = timeout.activity_task_timed_out_event_attributes.scheduled_event_id
    assert scheduled[fetch_id].name == "fetch_and_persist_call_result"
    assert [act.name for seq, act in scheduled.items() if seq > timeout.event_id] == [
        "report_workflow_error",
        "update_call_status",
        "fetch_and_persist_call_result",
        "persist_processing_skip_state",
        "signal_call_completed",
    ]

    await Replayer(
        workflows=[voice.CallExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)
