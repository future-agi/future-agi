"""Replay call-execution histories across the trusted Vapi call result change.

Histories recorded by a frozen copy of the current command sequence replay on
the new workflow without a new marker; histories the new workflow records
replay on it; and a run in flight at the change takes the new path once a new
worker processes its result.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHistory
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_L, QUEUE_S, QUEUE_XL
from simulate.temporal.retry_policies import (
    DB_RETRY_POLICY,
    EVAL_RETRY_POLICY,
    NO_RETRY_POLICY,
    PROVIDER_RETRY_POLICY,
    SIGNAL_RETRY_POLICY,
)
from simulate.temporal.types import activities as args
from simulate.temporal.types.call_execution import (
    CallExecutionInput,
    CallExecutionOutput,
)

voice = pytest.importorskip("ee.voice.temporal.workflows.call_execution_workflow")
gating = pytest.importorskip("ee.voice.utils.processing_gating")

TRUST_MARKER = "call-result-trust-v1"
MONITOR_MARKER = "monitor-unreadable-bill-v1"
CANCEL_MARKER = "cancel-vapi-result-read-v1"
# Markers the current workflow evaluates on an admitted inbound Vapi call.
ADMITTED = {
    "native-run-credit-limit",
    "livekit-provider",
    "monitor-call-max-duration-30min",
    "monitor-call-timeout-30min",
}
CALL_INPUT = CallExecutionInput("call", "org", "workspace", "parent", "test")
SPOKEN = {"message_count": 2, "has_agent_message": True, "has_customer_message": True}
SCHEDULED = EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
COMPLETED = EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
MARKER = EventType.EVENT_TYPE_MARKER_RECORDED


async def _dev_step(
    name: str,
    queue: str,
    arg: object,
    *,
    seconds: float,
    policy: RetryPolicy,
    heartbeat: float | None = None,
) -> Any:
    """Schedule one activity with the options the current workflow uses."""
    return await workflow.execute_activity(
        name,
        arg,
        task_queue=queue,
        start_to_close_timeout=timedelta(seconds=seconds),
        heartbeat_timeout=timedelta(seconds=heartbeat) if heartbeat else None,
        retry_policy=policy,
    )


@workflow.defn(name="CallExecutionWorkflow")
class _CurrentInboundVapiCall:
    """The current command sequence for an admitted inbound Vapi call.

    A frozen copy of call_execution_workflow.py run (lines 142-1004) and _fail
    (lines 1329-1530) on this path, with its markers, inputs and options. The
    memo may shorten the result read so a timeout is reached in CI.
    """

    def __init__(self) -> None:
        self.admitted = False
        self.slot_released = False

    @workflow.signal
    async def slot_granted(self, call_id: str) -> None:
        self.admitted = True

    @workflow.run
    async def run(self, input: CallExecutionInput) -> CallExecutionOutput:
        call = input.call_id
        workflow_id = workflow.info().workflow_id
        status: dict[str, Any] = {
            "call_id": call,
            "test_execution_id": input.test_execution_id,
            "result_storage_error": None,
        }
        try:
            workflow.patched("native-run-credit-limit")
            balance = args.CheckBalanceInput(
                org_id=input.org_id,
                estimated_duration_minutes=30,
                test_execution_id=input.test_execution_id,
                call_id=call,
            )
            await _dev_step(
                "check_call_balance",
                QUEUE_S,
                balance,
                seconds=30,
                policy=DB_RETRY_POLICY,
            )
            prepared = await _dev_step(
                "prepare_call",
                QUEUE_S,
                args.PrepareCallInput(call, input.workspace_id),
                seconds=120,
                policy=DB_RETRY_POLICY,
            )
            workflow.patched("livekit-provider")
            await _dev_step(
                "request_call_slot",
                QUEUE_S,
                args.RequestSlotInput(workflow_id, call, input.org_id),
                seconds=10,
                policy=SIGNAL_RETRY_POLICY,
            )
            await workflow.wait_condition(lambda: self.admitted)
            await _dev_step(
                "check_call_balance",
                QUEUE_S,
                balance,
                seconds=30,
                policy=DB_RETRY_POLICY,
            )
            await _dev_step(
                "initiate_call",
                QUEUE_L,
                args.InitiateCallInput(
                    call,
                    {},
                    metadata={"workflow_id": workflow_id},
                    provider="vapi",
                ),
                seconds=120,
                heartbeat=60,
                policy=PROVIDER_RETRY_POLICY,
            )
            await _dev_step(
                "update_call_status",
                QUEUE_S,
                {**status, "status": "ongoing"},
                seconds=30,
                policy=DB_RETRY_POLICY,
            )
            workflow.patched("monitor-call-max-duration-30min")
            workflow.patched("monitor-call-timeout-30min")
            monitor = await _dev_step(
                "monitor_call_until_complete",
                QUEUE_L,
                args.MonitorCallInput(call, "call", "inbound", "vapi"),
                seconds=5 * 3600,
                heartbeat=60,
                policy=NO_RETRY_POLICY,
            )
            if not monitor["success"]:
                return await self._fail(
                    input, f"Call monitoring failed: {monitor.get('error')}"
                )
            await _dev_step(
                "release_call_slot",
                QUEUE_L,
                args.ReleaseSlotInput(call),
                seconds=10,
                policy=SIGNAL_RETRY_POLICY,
            )
            self.slot_released = True
            await _dev_step(
                "update_call_status",
                QUEUE_S,
                {**status, "status": "analyzing"},
                seconds=30,
                policy=DB_RETRY_POLICY,
            )
            await _dev_step(
                "signal_call_analyzing",
                QUEUE_L,
                args.SignalCallAnalyzingInput(input.test_workflow_id, call),
                seconds=10,
                policy=SIGNAL_RETRY_POLICY,
            )
            short_read = workflow.memo().get("short_read", False)
            try:
                result = await _dev_step(
                    "fetch_and_persist_call_result",
                    QUEUE_L,
                    args.FetchAndPersistCallResultInput(
                        call,
                        monitor["status"],
                        "call",
                        "vapi",
                        "inbound",
                        duration_seconds=monitor.get("duration_seconds"),
                    ),
                    seconds=1 if short_read else 300,
                    heartbeat=None if short_read else 60,
                    policy=NO_RETRY_POLICY if short_read else PROVIDER_RETRY_POLICY,
                )
            except ActivityError as exc:
                if workflow.memo().get("record_trust_marker", False):
                    workflow.patched(TRUST_MARKER)
                    raise
                cause = exc.cause
                if not (
                    isinstance(cause, ApplicationError)
                    and cause.type == "VapiCallDataFetchError"
                    and workflow.patched("require-fetched-call-data")
                ):
                    raise
                result = {"success": False}

            tasks: list[Awaitable[Any]] = [
                _dev_step(
                    "deduct_call_cost",
                    QUEUE_L,
                    args.DeductCostInput(call, input.org_id, 0),
                    seconds=60,
                    policy=DB_RETRY_POLICY,
                ),
                _dev_step(
                    "calculate_conversation_metrics",
                    QUEUE_L,
                    args.CalculateConversationMetricsInput(call, provider="vapi"),
                    seconds=120,
                    policy=DB_RETRY_POLICY,
                ),
            ]
            workflow.patched("fetch-client-data-for-web-bridge")
            if prepared.get("enable_tool_evaluation") and prepared.get(
                "client_uses_own_provider"
            ):
                tasks.append(
                    _dev_step(
                        "fetch_client_call_data",
                        QUEUE_XL,
                        {"call_id": call},
                        seconds=600,
                        heartbeat=120,
                        policy=PROVIDER_RETRY_POLICY,
                    )
                )
            await asyncio.gather(*tasks, return_exceptions=True)
            if not result["success"] and workflow.patched("require-fetched-call-data"):
                return await self._fail(
                    input,
                    "Could not fetch or store the call result.",
                    result_storage_failed=True,
                )

            workflow.patched("conversation-validity-gating-v2")
            decision = gating.decide_processing_skip(
                message_count=int(result.get("message_count", 0) or 0),
                has_agent_message=bool(result.get("has_agent_message", False)),
                has_customer_message=bool(result.get("has_customer_message", False)),
                duration_seconds=monitor.get("duration_seconds"),
            )
            if not decision.processing_skipped:
                started = [
                    workflow.start_activity(
                        "calculate_voice_csat_score",
                        args.CalculateVoiceCSATInput(call_id=call),
                        task_queue=QUEUE_XL,
                        start_to_close_timeout=timedelta(minutes=10),
                        heartbeat_timeout=timedelta(minutes=2),
                        retry_policy=EVAL_RETRY_POLICY,
                    )
                ]
                workflow.patched("eval-timeout-3h")
                for name, evaluation in (
                    ("run_simulate_evaluations", args.RunSimulateEvaluationsInput),
                    ("run_tool_call_evaluation", args.RunToolCallEvaluationInput),
                ):
                    started.append(
                        workflow.start_activity(
                            name,
                            evaluation(call_execution_id=call),
                            task_queue=QUEUE_XL,
                            start_to_close_timeout=timedelta(hours=3),
                            heartbeat_timeout=timedelta(minutes=2),
                            retry_policy=EVAL_RETRY_POLICY,
                        )
                    )
                await asyncio.gather(*started, return_exceptions=True)
            skipped = decision.processing_skipped
            await _dev_step(
                "persist_processing_skip_state",
                QUEUE_S,
                args.PersistProcessingSkipStateInput(
                    call_id=call,
                    processing_skipped=skipped,
                    processing_skip_reason=decision.processing_skip_reason,
                    mark_eval_outputs_skipped=skipped,
                ),
                seconds=30,
                policy=DB_RETRY_POLICY,
            )
            await _dev_step(
                "update_call_status",
                QUEUE_S,
                {**status, "status": "completed"},
                seconds=30,
                policy=DB_RETRY_POLICY,
            )
            await _dev_step(
                "signal_call_completed",
                QUEUE_L,
                args.SignalCallCompleteInput(
                    input.test_workflow_id, call, "completed", False
                ),
                seconds=10,
                policy=SIGNAL_RETRY_POLICY,
            )
            return CallExecutionOutput("completed", call, provider_call_id="call")
        except ActivityError as exc:
            workflow.start_activity(
                "report_workflow_error",
                args.ReportErrorInput(
                    workflow_name="CallExecutionWorkflow",
                    workflow_id=workflow_id,
                    error_message=str(exc),
                    error_type=type(exc).__name__,
                    context={"call_id": call, "org_id": input.org_id},
                ),
                task_queue=QUEUE_S,
                start_to_close_timeout=timedelta(seconds=10),
            )
            return await self._fail(input, str(exc))

    async def _fail(
        self,
        input: CallExecutionInput,
        error: str,
        *,
        result_storage_failed: bool = False,
    ) -> CallExecutionOutput:
        call = input.call_id
        await _dev_step(
            "update_call_status",
            QUEUE_S,
            {
                "call_id": call,
                "test_execution_id": input.test_execution_id,
                "status": "failed",
                "result_storage_error": error if result_storage_failed else None,
            },
            seconds=30,
            policy=DB_RETRY_POLICY,
        )
        release = []
        if not self.slot_released:
            release.append(
                _dev_step(
                    "release_call_slot",
                    QUEUE_L,
                    args.ReleaseSlotInput(call),
                    seconds=10,
                    policy=SIGNAL_RETRY_POLICY,
                )
            )
        workflow.patched("phone-dispatcher")
        if release:
            await asyncio.gather(*release, return_exceptions=True)
        if not result_storage_failed:
            await _dev_step(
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
                seconds=120,
                heartbeat=60,
                policy=DB_RETRY_POLICY,
            )
        workflow.patched("conversation-validity-gating-v2")
        await _dev_step(
            "persist_processing_skip_state",
            QUEUE_S,
            args.PersistProcessingSkipStateInput(
                call_id=call,
                processing_skipped=True,
                processing_skip_reason=f"Call failed before evaluations: {error}",
                mark_eval_outputs_skipped=True,
            ),
            seconds=30,
            policy=DB_RETRY_POLICY,
        )
        await _dev_step(
            "signal_call_completed",
            QUEUE_L,
            args.SignalCallCompleteInput(input.test_workflow_id, call, "failed", True),
            seconds=10,
            policy=SIGNAL_RETRY_POLICY,
        )
        return CallExecutionOutput("failed", call, provider_call_id="call", error=error)


def _reply(name: str, **result: Any) -> Callable[..., Awaitable[Any]]:
    @activity.defn(name=name)
    async def respond(_arg: Any = None) -> dict[str, Any] | None:
        return result or None

    return respond


Answer = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _fetch(main: Answer) -> Callable[..., Awaitable[Any]]:
    """The result read: ``main`` answers the main read, the cleanup succeeds."""

    @activity.defn(name="fetch_and_persist_call_result")
    async def fetch(arg: dict[str, Any]) -> dict[str, Any]:
        if arg.get("allow_missing_provider_data"):
            return {"success": True}
        return await main(arg)

    return fetch


def _answer(**result: Any) -> Answer:
    async def answer(_arg: dict[str, Any]) -> dict[str, Any]:
        return result

    return answer


async def _unavailable(_arg: dict[str, Any]) -> dict[str, Any]:
    raise ApplicationError(
        "VAPI call data unavailable.",
        type="VapiCallDataFetchError",
        non_retryable=True,
    )


async def _hangs(_arg: dict[str, Any]) -> dict[str, Any]:
    await asyncio.sleep(3)
    return {"success": True}


def _queue_s(
    update: Callable[..., Awaitable[Any]] | None = None, **prepare: Any
) -> list[Callable[..., Awaitable[Any]]]:
    return [
        _reply("check_call_balance", sufficient=True),
        _reply("prepare_call", is_outbound=False, provider="vapi", **prepare),
        _reply("request_call_slot"),
        update or _reply("update_call_status"),
        _reply("report_workflow_error"),
        _reply("persist_processing_skip_state"),
    ]


def _queue_l(
    fetch: Callable[..., Awaitable[Any]], **monitor: Any
) -> list[Callable[..., Awaitable[Any]]]:
    monitored: dict[str, Any] = {
        "success": True,
        "status": "analyzing",
        "duration_seconds": 120,
    }
    monitored.update(monitor)
    return [
        _reply("initiate_call", success=True, provider_call_id="call"),
        _reply("monitor_call_until_complete", **monitored),
        _reply("release_call_slot"),
        _reply("signal_call_analyzing"),
        fetch,
        _reply("deduct_call_cost"),
        _reply("calculate_conversation_metrics"),
        _reply("signal_call_completed"),
    ]


def _queue_xl(*, enrichment: bool = True) -> list[Callable[..., Awaitable[Any]]]:
    replies = [
        _reply("calculate_voice_csat_score", success=True),
        _reply("run_simulate_evaluations", success=True),
        _reply("run_tool_call_evaluation", success=True),
        _reply("fetch_client_call_data", success=True),
    ]
    if enrichment:
        replies.append(_reply("fetch_verified_client_call_data", success=True))
    return replies


async def _record(
    env: WorkflowEnvironment,
    workflow_type: Any,
    *,
    queue_s: list[Callable[..., Awaitable[Any]]],
    queue_l: list[Callable[..., Awaitable[Any]]],
    queue_xl: list[Callable[..., Awaitable[Any]]],
    workflow_id: str,
    memo: dict[str, Any] | None = None,
) -> tuple[CallExecutionOutput, WorkflowHistory]:
    async with (
        Worker(
            env.client,
            task_queue=QUEUE_L,
            workflows=[workflow_type],
            activities=queue_l,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
        Worker(env.client, task_queue=QUEUE_S, activities=queue_s),
        Worker(env.client, task_queue=QUEUE_XL, activities=queue_xl),
    ):
        handle = await env.client.start_workflow(
            workflow_type.run,
            CALL_INPUT,
            id=workflow_id,
            task_queue=QUEUE_L,
            memo=memo or {},
        )
        await handle.signal("slot_granted", "call")
        result = await asyncio.wait_for(handle.result(), timeout=60)
        return result, await handle.fetch_history()


def _marker_data(event: Any) -> bytes:
    details = event.marker_recorded_event_attributes.details.values()
    return b"".join(payload.data for detail in details for payload in detail.payloads)


def _markers(history: WorkflowHistory) -> list[bytes]:
    """The payload bytes of every marker the run recorded."""
    events = history.events
    return [_marker_data(event) for event in events if event.event_type == MARKER]


def _activity_name(event: Any) -> str:
    return event.activity_task_scheduled_event_attributes.activity_type.name


def _assert_markers(history: WorkflowHistory, expected: set[str]) -> None:
    """Exactly ``expected``: one marker each and no other marker."""
    recorded = _markers(history)
    assert len(recorded) == len(expected), recorded
    for marker in expected:
        assert any(marker.encode() in data for data in recorded), marker


def _scheduled(history: WorkflowHistory) -> list[str]:
    return [
        _activity_name(event)
        for event in history.events
        if event.event_type == SCHEDULED
    ]


def _event_ids(history: WorkflowHistory, name: str) -> tuple[int, int]:
    """The scheduled and completed event ids of the one ``name`` activity."""
    (source,) = [
        event.event_id
        for event in history.events
        if event.event_type == SCHEDULED and _activity_name(event) == name
    ]
    for event in history.events:
        attributes = event.activity_task_completed_event_attributes
        if event.event_type == COMPLETED and attributes.scheduled_event_id == source:
            return source, event.event_id
    raise AssertionError(f"{name} did not complete")


async def _replay(history: WorkflowHistory) -> None:
    await Replayer(
        workflows=[voice.CallExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


_CURRENT_HISTORIES: dict[str, dict[str, Any]] = {
    "verified-read-with-enrichment": {
        "main": _answer(success=True, **SPOKEN),
        "prepare": {"enable_tool_evaluation": True, "client_uses_own_provider": True},
        "status": "completed",
        "markers": ADMITTED
        | {
            "fetch-client-data-for-web-bridge",
            "conversation-validity-gating-v2",
            "eval-timeout-3h",
        },
        "after_read": [
            "deduct_call_cost",
            "calculate_conversation_metrics",
            "fetch_client_call_data",
            "calculate_voice_csat_score",
            "run_simulate_evaluations",
            "run_tool_call_evaluation",
            "persist_processing_skip_state",
            "update_call_status",
            "signal_call_completed",
        ],
    },
    "read-failed-storage-path": {
        "main": _unavailable,
        "status": "failed",
        "markers": ADMITTED
        | {
            "require-fetched-call-data",
            "fetch-client-data-for-web-bridge",
            "phone-dispatcher",
            "conversation-validity-gating-v2",
        },
        "after_read": [
            "deduct_call_cost",
            "calculate_conversation_metrics",
            "update_call_status",
            "persist_processing_skip_state",
            "signal_call_completed",
        ],
    },
    "read-timeout-generic-failure": {
        "main": _hangs,
        "memo": {"short_read": True},
        "status": "failed",
        "markers": ADMITTED | {"phone-dispatcher", "conversation-validity-gating-v2"},
        "after_read": [
            "report_workflow_error",
            "update_call_status",
            "fetch_and_persist_call_result",
            "persist_processing_skip_state",
            "signal_call_completed",
        ],
    },
    "zero-monitor-no-transcript": {
        "main": _answer(success=True, message_count=0),
        "monitor": {"duration_seconds": 0},
        "status": "completed",
        "markers": ADMITTED
        | {"fetch-client-data-for-web-bridge", "conversation-validity-gating-v2"},
        "after_read": [
            "deduct_call_cost",
            "calculate_conversation_metrics",
            "persist_processing_skip_state",
            "update_call_status",
            "signal_call_completed",
        ],
    },
    "monitoring-failed": {
        "main": _answer(success=True, **SPOKEN),
        "monitor": {"success": False, "error": "Monitoring timeout after 14400s"},
        "status": "failed",
        "markers": ADMITTED | {"phone-dispatcher", "conversation-validity-gating-v2"},
        "after_read": None,
    },
}


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_CURRENT_HISTORIES))
async def test_current_history_replays_without_a_new_marker(
    temporal_test_server_options: dict[str, str], case: str
) -> None:
    scenario = _CURRENT_HISTORIES[case]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        result, history = await _record(
            env,
            _CurrentInboundVapiCall,
            queue_s=_queue_s(**scenario.get("prepare", {})),
            queue_l=_queue_l(_fetch(scenario["main"]), **scenario.get("monitor", {})),
            queue_xl=_queue_xl(enrichment=False),
            memo=scenario.get("memo"),
            workflow_id=f"current-{case}",
        )

    assert result.status == scenario["status"]
    _assert_markers(history, scenario["markers"])
    scheduled = _scheduled(history)
    if scenario["after_read"] is None:
        # Monitoring failed: no deduct, the failure cleanup read only.
        assert "deduct_call_cost" not in scheduled
        assert scheduled.count("fetch_and_persist_call_result") == 1
    else:
        read = scheduled.index("fetch_and_persist_call_result")
        assert scheduled[read + 1 :] == scenario["after_read"]
    await _replay(history)


def _scheduled_attributes(history: WorkflowHistory, name: str) -> list[Any]:
    return [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.event_type == SCHEDULED and _activity_name(event) == name
    ]


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_recorded_inputs_and_options_do_not_affect_replay(
    temporal_test_server_options: dict[str, str],
) -> None:
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        _result, history = await _record(
            env,
            _CurrentInboundVapiCall,
            queue_s=_queue_s(),
            queue_l=_queue_l(_fetch(_answer(success=True, **SPOKEN))),
            queue_xl=_queue_xl(enrichment=False),
            workflow_id="current-options",
        )

    (read,) = _scheduled_attributes(history, "fetch_and_persist_call_result")
    # The recorded read differs from the new one in timeouts and retry policy.
    assert read.start_to_close_timeout.ToTimedelta() == timedelta(minutes=5)
    assert read.retry_policy.maximum_attempts == 3
    analyzing = [
        payload.data
        for status in _scheduled_attributes(history, "update_call_status")
        for payload in status.input.payloads
        if b"analyzing" in payload.data
    ]
    # The recorded status write carries no duration.
    assert analyzing and all(b"duration_seconds" not in data for data in analyzing)
    await _replay(history)


VERIFIED = _answer(success=True, verified_provider_call_id="call", **SPOKEN)
TOOL_EVAL = {
    "enable_tool_evaluation": True,
    "client_uses_own_provider": True,
    "client_api_key": "customer-key",
}


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("main", "status", "after_read"),
    [
        pytest.param(
            _unavailable,
            "failed",
            [
                "deduct_call_cost",
                "update_call_status",
                "persist_processing_skip_state",
                "signal_call_completed",
            ],
            id="unavailable",
        ),
        pytest.param(
            VERIFIED,
            "completed",
            [
                "deduct_call_cost",
                "calculate_conversation_metrics",
                "fetch_verified_client_call_data",
                "calculate_voice_csat_score",
                "run_simulate_evaluations",
                "run_tool_call_evaluation",
                "persist_processing_skip_state",
                "update_call_status",
                "signal_call_completed",
            ],
            id="verified-with-sequenced-enrichment",
        ),
    ],
)
async def test_new_histories_replay(
    temporal_test_server_options: dict[str, str],
    main: Answer,
    status: str,
    after_read: list[str],
) -> None:
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        result, history = await _record(
            env,
            voice.CallExecutionWorkflow,
            queue_s=_queue_s(**TOOL_EVAL),
            queue_l=_queue_l(_fetch(main)),
            queue_xl=_queue_xl(),
            workflow_id=f"new-{status}",
        )

    assert result.status == status
    scheduled = _scheduled(history)
    read = scheduled.index("fetch_and_persist_call_result")
    assert scheduled[read + 1 :] == after_read
    if "fetch_verified_client_call_data" in after_read:
        # Enrichment is scheduled only after the metrics activity completed.
        _, metrics_done = _event_ids(history, "calculate_conversation_metrics")
        enrichment, _ = _event_ids(history, "fetch_verified_client_call_data")
        assert metrics_done < enrichment
    assert any(TRUST_MARKER.encode() in data for data in _markers(history))
    await _replay(history)


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("main", "status"),
    [(VERIFIED, "completed"), (_answer(success=True, **SPOKEN), "failed")],
    ids=["verified", "unverified"],
)
async def test_run_in_flight_takes_the_new_path_after_its_read(
    temporal_test_server_options: dict[str, str], main: Answer, status: str
) -> None:
    reading = asyncio.Event()
    release = asyncio.Event()

    async def held(arg: dict[str, Any]) -> dict[str, Any]:
        reading.set()
        await release.wait()
        return await main(arg)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with (
            Worker(env.client, task_queue=QUEUE_L, activities=_queue_l(_fetch(held))),
            Worker(env.client, task_queue=QUEUE_S, activities=_queue_s()),
            Worker(env.client, task_queue=QUEUE_XL, activities=_queue_xl()),
        ):
            try:
                # The run starts on the current workflow and reaches the read.
                async with Worker(
                    env.client,
                    task_queue=QUEUE_L,
                    workflows=[_CurrentInboundVapiCall],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                    max_cached_workflows=0,
                ):
                    handle = await env.client.start_workflow(
                        _CurrentInboundVapiCall.run,
                        CALL_INPUT,
                        id=f"in-flight-{status}",
                        task_queue=QUEUE_L,
                    )
                    await handle.signal("slot_granted", "call")
                    await asyncio.wait_for(reading.wait(), timeout=30)
            finally:
                release.set()
            # A new worker processes the result.
            async with Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[voice.CallExecutionWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                result = await asyncio.wait_for(handle.result(), timeout=60)
                history = await handle.fetch_history()

    assert result.status == status
    events = list(history.events)
    names = {
        event.event_id: _activity_name(event)
        for event in events
        if event.event_type == SCHEDULED
    }
    read_id = next(
        i for i, name in names.items() if name == "fetch_and_persist_call_result"
    )

    def completes_the_read(event: Any) -> bool:
        attributes = event.activity_task_completed_event_attributes
        return (
            event.event_type == COMPLETED and attributes.scheduled_event_id == read_id
        )

    read_done = next(i for i, event in enumerate(events) if completes_the_read(event))
    # The trust marker is the first command after the read's result.
    first_command = next(
        event for event in events[read_done:] if event.event_type in (MARKER, SCHEDULED)
    )
    assert first_command.event_type == MARKER
    assert TRUST_MARKER.encode() in _marker_data(first_command)
    scheduled = _scheduled(history)
    assert "fetch_client_call_data" not in scheduled
    if status == "completed":
        assert scheduled.count("calculate_conversation_metrics") == 1
    else:
        assert "calculate_conversation_metrics" not in scheduled
        assert "run_simulate_evaluations" not in scheduled
    await _replay(history)


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_refused_poll_bills_then_fails_without_a_read(
    temporal_test_server_options: dict[str, str],
) -> None:
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        result, history = await _record(
            env,
            voice.CallExecutionWorkflow,
            queue_s=_queue_s(),
            queue_l=_queue_l(
                _fetch(_answer(success=True, **SPOKEN)),
                success=False,
                unreadable=True,
                duration_seconds=40,
                error="Failed to get call: Access denied.",
            ),
            queue_xl=_queue_xl(),
            workflow_id="refused-poll",
        )

    assert result.status == "failed"
    assert result.error.startswith("Call monitoring failed:")
    assert any(MONITOR_MARKER.encode() in data for data in _markers(history))
    scheduled = _scheduled(history)
    monitor = scheduled.index("monitor_call_until_complete")
    assert scheduled[monitor + 1] == "deduct_call_cost"
    assert scheduled.count("deduct_call_cost") == 1
    # The only read is the failure cleanup (one guarded GET the guard refuses, then
    # a status-only write; see TestVapiCleanupRead); nothing is evaluated.
    (read,) = _scheduled_attributes(history, "fetch_and_persist_call_result")
    cleanup = json.loads(read.input.payloads[0].data)
    assert cleanup["allow_missing_provider_data"] is True
    assert cleanup["status"] == "failed"
    assert cleanup["end_reason"] == result.error
    assert not {
        "calculate_conversation_metrics",
        "calculate_voice_csat_score",
        "run_simulate_evaluations",
    }.intersection(scheduled)
    await _replay(history)


@dataclass
class _OlderFetchOutput:
    """The read result an older worker returns: no verified call id."""

    success: bool
    message_count: int = 0
    has_agent_message: bool = False
    has_customer_message: bool = False
    error: str | None = None


@dataclass
class _OlderUpdateCallStatusInput:
    """The status write an older worker accepts: no duration."""

    call_id: str
    status: str
    test_execution_id: str | None = None
    result_storage_error: str | None = None


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_older_workers_result_is_unverified(
    temporal_test_server_options: dict[str, str],
) -> None:
    @activity.defn(name="fetch_and_persist_call_result")
    async def older_fetch(
        arg: args.FetchAndPersistCallResultInput,
    ) -> _OlderFetchOutput:
        return _OlderFetchOutput(success=True, **SPOKEN)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        result, history = await _record(
            env,
            voice.CallExecutionWorkflow,
            queue_s=_queue_s(**TOOL_EVAL),
            queue_l=_queue_l(older_fetch),
            queue_xl=_queue_xl(),
            workflow_id="older-fetch",
        )

    assert result.status == "failed"
    assert result.error == "The call result could not be verified."
    scheduled = _scheduled(history)
    read = scheduled.index("fetch_and_persist_call_result")
    assert scheduled[read + 1 :] == [
        "deduct_call_cost",
        "update_call_status",
        "persist_processing_skip_state",
        "signal_call_completed",
    ]


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_older_status_write_never_sees_the_duration(
    temporal_test_server_options: dict[str, str],
) -> None:
    received: list[dict[str, Any]] = []

    @activity.defn(name="update_call_status")
    async def older_update(arg: _OlderUpdateCallStatusInput) -> None:
        received.append(vars(arg))

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        result, history = await _record(
            env,
            voice.CallExecutionWorkflow,
            queue_s=_queue_s(update=older_update),
            queue_l=_queue_l(_fetch(_unavailable)),
            queue_xl=_queue_xl(),
            workflow_id="older-status-write",
        )

    assert result.status == "failed"
    sent = [
        json.loads(payload.data)
        for status in _scheduled_attributes(history, "update_call_status")
        for payload in status.input.payloads
        if b"analyzing" in payload.data
    ]
    # The new workflow sends the monitored duration with ANALYZING.
    assert [arg["duration_seconds"] for arg in sent] == [120]
    analyzing = next(arg for arg in received if arg["status"] == "analyzing")
    # The older worker's input drops it, so that worker stores no duration
    # and the deduct bills nothing.
    assert set(analyzing) == {
        "call_id",
        "status",
        "test_execution_id",
        "result_storage_error",
    }
    assert _scheduled(history).count("deduct_call_cost") == 1


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_enrichment_not_registered_is_retried_then_skipped(
    temporal_test_server_options: dict[str, str],
) -> None:
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        result, history = await _record(
            env,
            voice.CallExecutionWorkflow,
            queue_s=_queue_s(**TOOL_EVAL),
            queue_l=_queue_l(_fetch(VERIFIED)),
            # An older tasks_xl worker: the new enrichment activity is absent.
            queue_xl=_queue_xl(enrichment=False),
            workflow_id="enrichment-on-older-worker",
        )

    assert result.status == "completed"
    failed = next(
        event.activity_task_failed_event_attributes
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED
    )
    assert "not registered" in failed.failure.message
    assert not failed.failure.application_failure_info.non_retryable
    scheduled = _scheduled(history)
    assert scheduled.count("fetch_verified_client_call_data") == 1
    assert {"calculate_voice_csat_score", "run_simulate_evaluations"} <= set(scheduled)
    await _replay(history)


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_cancelling_vapi_result_read_bills_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    pending = asyncio.Event()
    release = asyncio.Event()
    updates: list[dict[str, Any]] = []

    async def held(_arg: dict[str, Any]) -> dict[str, Any]:
        pending.set()
        await release.wait()
        return {"success": True}

    @activity.defn(name="update_call_status")
    async def record_update(arg: dict[str, Any]) -> None:
        updates.append(arg)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[voice.CallExecutionWorkflow],
                activities=_queue_l(_fetch(held)),
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=QUEUE_S,
                activities=_queue_s(update=record_update),
            ),
            Worker(env.client, task_queue=QUEUE_XL, activities=_queue_xl()),
        ):
            handle = await env.client.start_workflow(
                voice.CallExecutionWorkflow.run,
                CALL_INPUT,
                id="cancel-vapi-result-read",
                task_queue=QUEUE_L,
            )
            try:
                await handle.signal("slot_granted", "call")
                await asyncio.wait_for(pending.wait(), timeout=30)
                await handle.cancel()
                result = await asyncio.wait_for(handle.result(), timeout=60)
            finally:
                release.set()
            history = await handle.fetch_history()

    assert result.status == "cancelled"
    recorded = _markers(history)
    assert any(TRUST_MARKER.encode() in data for data in recorded)
    assert any(CANCEL_MARKER.encode() in data for data in recorded)
    assert not any(b"livekit-cancel-cleanup" in data for data in recorded)
    scheduled = _scheduled(history)
    read = scheduled.index("fetch_and_persist_call_result")
    assert scheduled[read + 1 :] == [
        "deduct_call_cost",
        "update_call_status",
        "signal_call_completed",
    ]
    assert scheduled.count("fetch_and_persist_call_result") == 1
    assert updates[-1]["status"] == "cancelled"
    assert updates[-1]["result_storage_error"] == "cancelled"
    await _replay(history)


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "with_trust_marker",
    [False, True],
    ids=["pre-trust", "post-trust-pre-cancel"],
)
async def test_pre_cancel_patch_cancelled_result_read_replays_cleanly(
    temporal_test_server_options: dict[str, str], with_trust_marker: bool
) -> None:
    pending = asyncio.Event()
    release = asyncio.Event()

    async def held(_arg: dict[str, Any]) -> dict[str, Any]:
        pending.set()
        await release.wait()
        return {"success": True}

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[_CurrentInboundVapiCall],
                activities=_queue_l(_fetch(held)),
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(env.client, task_queue=QUEUE_S, activities=_queue_s()),
            Worker(
                env.client,
                task_queue=QUEUE_XL,
                activities=_queue_xl(enrichment=False),
            ),
        ):
            handle = await env.client.start_workflow(
                _CurrentInboundVapiCall.run,
                CALL_INPUT,
                id=f"pre-cancel-read-{with_trust_marker}",
                task_queue=QUEUE_L,
                memo={"record_trust_marker": True} if with_trust_marker else {},
            )
            try:
                await handle.signal("slot_granted", "call")
                await asyncio.wait_for(pending.wait(), timeout=30)
                await handle.cancel()
                result = await asyncio.wait_for(handle.result(), timeout=60)
            finally:
                release.set()
            history = await handle.fetch_history()

    assert result.status == "failed"
    recorded = _markers(history)
    assert any(TRUST_MARKER.encode() in data for data in recorded) is with_trust_marker
    assert not any(CANCEL_MARKER.encode() in data for data in recorded)
    scheduled = _scheduled(history)
    read = scheduled.index("fetch_and_persist_call_result")
    assert scheduled[read + 1 :] == [
        "report_workflow_error",
        "update_call_status",
        "fetch_and_persist_call_result",
        "persist_processing_skip_state",
        "signal_call_completed",
    ]
    await _replay(history)


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.asyncio
async def test_in_flight_cancelled_vapi_read_takes_the_new_path(
    temporal_test_server_options: dict[str, str],
) -> None:
    pending = asyncio.Event()
    release = asyncio.Event()

    async def held(_arg: dict[str, Any]) -> dict[str, Any]:
        pending.set()
        await release.wait()
        return {"success": True}

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with (
            Worker(env.client, task_queue=QUEUE_L, activities=_queue_l(_fetch(held))),
            Worker(env.client, task_queue=QUEUE_S, activities=_queue_s()),
            Worker(env.client, task_queue=QUEUE_XL, activities=_queue_xl()),
        ):
            try:
                async with Worker(
                    env.client,
                    task_queue=QUEUE_L,
                    workflows=[_CurrentInboundVapiCall],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                    max_cached_workflows=0,
                ):
                    handle = await env.client.start_workflow(
                        _CurrentInboundVapiCall.run,
                        CALL_INPUT,
                        id="in-flight-cancelled-read",
                        task_queue=QUEUE_L,
                    )
                    await handle.signal("slot_granted", "call")
                    await asyncio.wait_for(pending.wait(), timeout=30)
                async with Worker(
                    env.client,
                    task_queue=QUEUE_L,
                    workflows=[voice.CallExecutionWorkflow],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    await handle.cancel()
                    result = await asyncio.wait_for(handle.result(), timeout=60)
                    history = await handle.fetch_history()
            finally:
                release.set()

    assert result.status == "cancelled"
    recorded = _markers(history)
    assert any(TRUST_MARKER.encode() in data for data in recorded)
    assert any(CANCEL_MARKER.encode() in data for data in recorded)
    scheduled = _scheduled(history)
    read = scheduled.index("fetch_and_persist_call_result")
    assert scheduled[read + 1 :] == [
        "deduct_call_cost",
        "update_call_status",
        "signal_call_completed",
    ]
    await _replay(history)
