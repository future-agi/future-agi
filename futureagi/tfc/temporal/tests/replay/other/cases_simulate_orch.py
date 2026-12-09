"""Replay cases for the simulate orchestrators (TestExecutionWorkflow, RerunCoordinatorWorkflow).

Activities are stubbed by name; the call-execution child is a tiny stub workflow registered under the same workflow
name as the real ``CallExecutionWorkflow`` (the real one is covered by another case file). Call ids steer the stub:
``ok-*`` completes, ``bad-*`` reports failure, ``slow-*`` waits a long time.
"""

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import activity, workflow

from tfc.temporal.tests.replay.other.harness import Case

with workflow.unsafe.imports_passed_through():
    from simulate.temporal.types.activities import (
        CancelPendingCallsInput,
        CancelPendingCallsOutput,
        CreateCallRecordsInput,
        CreateCallRecordsOutput,
        FinalizeInput,
        GetUnlaunchedCallsInput,
        GetUnlaunchedCallsOutput,
        ReportErrorInput,
        SetupTestInput,
        SetupTestOutput,
    )
    from simulate.temporal.types.call_execution import (
        CallExecutionInput,
        CallExecutionOutput,
    )
    from simulate.temporal.types.rerun import (
        CancelRerunCallsInput,
        FinalizeRerunInput,
        MergeCallsSignal,
        RerunCoordinatorInput,
    )
    from simulate.temporal.types.test_execution import (
        CallAnalyzingSignal,
        CallCompletedSignal,
        TestExecutionInput,
    )

TE_WF = ("simulate.temporal.workflows.test_execution_workflow", "TestExecutionWorkflow")
RR_WF = (
    "simulate.temporal.workflows.rerun_coordinator_workflow",
    "RerunCoordinatorWorkflow",
)
STUB_CHILD = (__name__, "StubCallExecutionWorkflow")


@workflow.defn(name="CallExecutionWorkflow")
class StubCallExecutionWorkflow:
    @workflow.run
    async def run(self, input: CallExecutionInput) -> CallExecutionOutput:
        parent = workflow.get_external_workflow_handle(input.test_workflow_id)
        if input.call_id.startswith("slow-"):
            await workflow.sleep(timedelta(minutes=30))
        if "-te-" in input.test_workflow_id and not input.call_id.startswith("bad-"):
            await parent.signal(
                "call_analyzing", CallAnalyzingSignal(call_id=input.call_id)
            )
        failed = input.call_id.startswith("bad-")
        await parent.signal(
            "call_completed",
            CallCompletedSignal(
                call_id=input.call_id,
                status="FAILED" if failed else "COMPLETED",
                failed=failed,
            ),
        )
        return CallExecutionOutput(
            status="FAILED" if failed else "COMPLETED", call_id=input.call_id
        )


# ---- activity stubs (names exactly as used by the workflows) ----


def _setup_factory(success: bool):
    @activity.defn(name="setup_test_execution")
    async def setup_test_execution(inp: SetupTestInput) -> SetupTestOutput:
        if not success:
            return SetupTestOutput(success=False, error="invalid configuration")
        return SetupTestOutput(
            success=True,
            scenarios=[{"id": "scn-1"}],
            simulator_agent={"id": "sim-1"},
            workspace_id="ws-synthetic",
        )

    return setup_test_execution


def _create_factory(call_ids: list[str], error: str | None = None, raise_=False):
    @activity.defn(name="create_call_execution_records")
    async def create_call_execution_records(
        inp: CreateCallRecordsInput,
    ) -> CreateCallRecordsOutput:
        if raise_:
            from temporalio.exceptions import ApplicationError

            raise ApplicationError("db unavailable", non_retryable=True)
        if error:
            return CreateCallRecordsOutput(error=error)
        return CreateCallRecordsOutput(call_ids=call_ids, total_created=len(call_ids))

    return create_call_execution_records


@activity.defn(name="get_unlaunched_call_ids")
async def get_unlaunched_call_ids(
    inp: GetUnlaunchedCallsInput,
) -> GetUnlaunchedCallsOutput:
    return GetUnlaunchedCallsOutput(call_ids=[])


@activity.defn(name="update_test_execution_counts")
async def update_test_execution_counts(
    test_execution_id: str, completed: int, failed: int
) -> None:
    return None


@activity.defn(name="finalize_test_execution")
async def finalize_test_execution(inp: FinalizeInput) -> None:
    return None


@activity.defn(name="report_workflow_error")
async def report_workflow_error(inp: ReportErrorInput) -> None:
    return None


@activity.defn(name="cancel_pending_calls")
async def cancel_pending_calls(
    inp: CancelPendingCallsInput,
) -> CancelPendingCallsOutput:
    return CancelPendingCallsOutput(cancelled_count=0)


@activity.defn(name="finalize_rerun_execution")
async def finalize_rerun_execution(inp: FinalizeRerunInput) -> None:
    return None


@activity.defn(name="finalize_rerun_execution")
async def finalize_rerun_execution_boom(inp: FinalizeRerunInput) -> None:
    from temporalio.exceptions import ApplicationError

    raise ApplicationError("finalize exploded", non_retryable=True)


@activity.defn(name="cancel_rerun_calls")
async def cancel_rerun_calls(inp: CancelRerunCallsInput) -> Any:
    return None


# ---- inputs ----


def _te_input(tag: str) -> TestExecutionInput:
    return TestExecutionInput(
        test_execution_id=f"te-{tag}",
        run_test_id=f"rt-{tag}",
        org_id="org-synthetic",
        scenario_ids=["scn-1"],
        simulator_id="sim-1",
    )


def _rr_input(ids: list[str], eval_only: bool = False) -> RerunCoordinatorInput:
    return RerunCoordinatorInput(
        test_execution_id="te-rr",
        call_execution_ids=ids,
        org_id="org-synthetic",
        workspace_id="ws-synthetic",
        rerun_id="r1",
        eval_only=eval_only,
    )


_TE_COMMON = [
    update_test_execution_counts,
    finalize_test_execution,
    report_workflow_error,
    cancel_pending_calls,
    get_unlaunched_call_ids,
]
_RR_COMMON = [finalize_test_execution, cancel_rerun_calls]


async def _cancel_via_handle(handle, env):
    await asyncio.sleep(1.0)
    await handle.cancel()


async def _rr_merge(handle, env):
    await asyncio.sleep(1.0)
    await handle.signal(
        "merge_calls",
        MergeCallsSignal(
            call_execution_ids=["ok-2", "bad-3", "slow-1"], eval_only=True
        ),
    )
    await handle.signal(
        "merge_calls", MergeCallsSignal(call_execution_ids=["slow-1"], eval_only=True)
    )
    await handle.signal(
        "call_completed",
        CallCompletedSignal(call_id="slow-1", status="COMPLETED", failed=False),
    )


async def _rr_cancel_signal(handle, env):
    await asyncio.sleep(1.0)
    await handle.signal("cancel")


async def _noop(handle, env):
    return None


def _on_app_queues(inner, activities):
    """Wrap a drive hook with extra workers for the queues the workflows hard-code.

    The harness only polls its own per-case queue, but these workflows pin activities and children to the
    ``tasks_l`` / ``tasks_s`` queues, so the case runs its own workers there and waits for the result itself.
    """

    async def drive(handle, env):
        from temporalio.worker import UnsandboxedWorkflowRunner, Worker

        workers = [
            Worker(
                env.client,
                task_queue=queue,
                workflows=[StubCallExecutionWorkflow] if queue == "tasks_l" else [],
                activities=activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            )
            for queue in ("tasks_l", "tasks_s")
        ]
        async with workers[0], workers[1]:
            await inner(handle, env)
            try:
                await asyncio.wait_for(asyncio.shield(handle.result()), 50)
            except Exception:
                pass

    return drive


CASES = [
    Case(
        "simorch-te-happy",
        TE_WF,
        args=[_te_input("happy")],
        activities=[
            _setup_factory(True),
            _create_factory(["ok-1", "ok-2", "bad-3"]),
            *_TE_COMMON,
        ],
        children=[STUB_CHILD],
        drive=_on_app_queues(
            _noop,
            [
                _setup_factory(True),
                _create_factory(["ok-1", "ok-2", "bad-3"]),
                *_TE_COMMON,
            ],
        ),
    ),
    Case(
        "simorch-te-many-calls",
        TE_WF,
        args=[_te_input("many")],
        activities=[
            _setup_factory(True),
            _create_factory([f"ok-{i}" for i in range(12)]),
            *_TE_COMMON,
        ],
        children=[STUB_CHILD],
        drive=_on_app_queues(
            _noop,
            [
                _setup_factory(True),
                _create_factory([f"ok-{i}" for i in range(12)]),
                *_TE_COMMON,
            ],
        ),
    ),
    Case(
        "simorch-te-all-fail",
        TE_WF,
        args=[_te_input("allfail")],
        activities=[
            _setup_factory(True),
            _create_factory(["bad-1", "bad-2"]),
            *_TE_COMMON,
        ],
        children=[STUB_CHILD],
        drive=_on_app_queues(
            _noop,
            [
                _setup_factory(True),
                _create_factory(["bad-1", "bad-2"]),
                *_TE_COMMON,
            ],
        ),
    ),
    Case(
        "simorch-te-setup-rejected",
        TE_WF,
        args=[_te_input("setup")],
        activities=[_setup_factory(False), _create_factory([]), *_TE_COMMON],
        drive=_on_app_queues(
            _noop, [_setup_factory(False), _create_factory([]), *_TE_COMMON]
        ),
    ),
    Case(
        "simorch-te-create-error",
        TE_WF,
        args=[_te_input("create")],
        activities=[
            _setup_factory(True),
            _create_factory([], error="no scenario rows"),
            *_TE_COMMON,
        ],
        drive=_on_app_queues(
            _noop,
            [
                _setup_factory(True),
                _create_factory([], error="no scenario rows"),
                *_TE_COMMON,
            ],
        ),
    ),
    Case(
        "simorch-te-activity-raises",
        TE_WF,
        args=[_te_input("raise")],
        activities=[
            _setup_factory(True),
            _create_factory([], raise_=True),
            *_TE_COMMON,
        ],
        drive=_on_app_queues(
            _noop,
            [
                _setup_factory(True),
                _create_factory([], raise_=True),
                *_TE_COMMON,
            ],
        ),
    ),
    Case(
        "simorch-te-cancelled",
        TE_WF,
        args=[_te_input("cancel")],
        activities=[
            _setup_factory(True),
            _create_factory(["slow-1", "slow-2"]),
            *_TE_COMMON,
        ],
        children=[STUB_CHILD],
        drive=_on_app_queues(
            _cancel_via_handle,
            [
                _setup_factory(True),
                _create_factory(["slow-1", "slow-2"]),
                *_TE_COMMON,
            ],
        ),
    ),
    Case(
        "simorch-rr-happy",
        RR_WF,
        args=[_rr_input(["ok-1", "bad-2", "ok-3"])],
        activities=[finalize_rerun_execution, *_RR_COMMON],
        children=[STUB_CHILD],
        legacy=True,
        drive=_on_app_queues(_noop, [finalize_rerun_execution, *_RR_COMMON]),
    ),
    Case(
        "simorch-rr-all-fail",
        RR_WF,
        args=[_rr_input(["bad-1"], eval_only=True)],
        activities=[finalize_rerun_execution, *_RR_COMMON],
        children=[STUB_CHILD],
        legacy=True,
        drive=_on_app_queues(_noop, [finalize_rerun_execution, *_RR_COMMON]),
    ),
    Case(
        "simorch-rr-fails",
        RR_WF,
        args=[_rr_input(["ok-1", "ok-2"])],
        activities=[finalize_rerun_execution_boom, *_RR_COMMON],
        children=[STUB_CHILD],
        legacy=True,
        drive=_on_app_queues(_noop, [finalize_rerun_execution_boom, *_RR_COMMON]),
    ),
    Case(
        "simorch-rr-merge",
        RR_WF,
        args=[_rr_input(["slow-1"])],
        activities=[finalize_rerun_execution, *_RR_COMMON],
        children=[STUB_CHILD],
        drive=_on_app_queues(_rr_merge, [finalize_rerun_execution, *_RR_COMMON]),
        legacy=True,
    ),
    Case(
        "simorch-rr-cancel-signal",
        RR_WF,
        args=[_rr_input(["slow-1", "slow-2"])],
        activities=[finalize_rerun_execution, *_RR_COMMON],
        children=[STUB_CHILD],
        drive=_on_app_queues(
            _rr_cancel_signal, [finalize_rerun_execution, *_RR_COMMON]
        ),
        legacy=True,
    ),
    Case(
        "simorch-rr-cancelled",
        RR_WF,
        args=[_rr_input(["slow-1"])],
        activities=[finalize_rerun_execution, *_RR_COMMON],
        children=[STUB_CHILD],
        drive=_on_app_queues(
            _cancel_via_handle, [finalize_rerun_execution, *_RR_COMMON]
        ),
        legacy=True,
    ),
]
