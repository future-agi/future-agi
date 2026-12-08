"""
Replay of graph runs that stop at analysis or input setup.

Histories are recorded in-test on a time-skipping Temporal test server and
replayed with ``temporalio.worker.Replayer``; no history fixture is checked
in. One history comes from a stand-in for the workflow as it was before
``FAIL_BEFORE_START_PATCH`` (it returns FAILED without recording the status),
the other from the current ``GraphExecutionWorkflow``. Both must replay on the
current workflow. Activities are fakes, so no database is used.
"""

import uuid
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from tfc.temporal.agent_playground.types import (
    AnalyzeGraphInput,
    ExecuteGraphInput,
    ExecuteGraphOutput,
    FinalizeGraphExecutionInput,
    InjectInputsInput,
)
from tfc.temporal.agent_playground.workflows import (
    FAIL_BEFORE_START_PATCH,
    SETUP_RETRY_POLICY,
    GraphExecutionWorkflow,
    get_result_field,
)

ANALYZE = "analyze_graph_activity"
INJECT = "inject_inputs_activity"
FINALIZE = "finalize_graph_execution_activity"
ANALYZE_ERROR = "Graph has no nodes"
INJECT_ERROR = "Input setup failed for this run"

# Activities each failing step schedules before it stops, and its error.
FAILING_STEPS = {
    "analyze": ([ANALYZE], ANALYZE_ERROR),
    "inject": ([ANALYZE, INJECT], INJECT_ERROR),
}


@workflow.defn(name="GraphExecutionWorkflow")
class _BeforeFailBeforeStartPatch:
    """
    Phases 1 and 2 of ``GraphExecutionWorkflow`` as they were before
    ``FAIL_BEFORE_START_PATCH``: a failed analysis or input setup returns
    FAILED without recording the status. Later phases are not reached by the
    histories recorded here.
    """

    @workflow.run
    async def run(self, input: ExecuteGraphInput) -> ExecuteGraphOutput:
        analyze_result = await workflow.execute_activity(
            ANALYZE,
            AnalyzeGraphInput(graph_version_id=input.graph_version_id),
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=SETUP_RETRY_POLICY,
        )

        if get_result_field(analyze_result, "status") == "FAILED":
            return ExecuteGraphOutput(
                graph_execution_id=input.graph_execution_id,
                status="FAILED",
                output_payload={},
                error=get_result_field(
                    analyze_result, "error", "Graph analysis failed"
                ),
            )

        topology_data = get_result_field(analyze_result, "topology_data", {})

        inject_result = await workflow.execute_activity(
            INJECT,
            InjectInputsInput(
                graph_execution_id=input.graph_execution_id,
                graph_version_id=input.graph_version_id,
                input_payload=input.input_payload,
                topology_data=topology_data,
            ),
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=SETUP_RETRY_POLICY,
        )

        if get_result_field(inject_result, "status") == "FAILED":
            return ExecuteGraphOutput(
                graph_execution_id=input.graph_execution_id,
                status="FAILED",
                output_payload={},
                error=get_result_field(
                    inject_result, "error", "Input injection failed"
                ),
            )

        # Not reached: every history recorded here fails in phase 1 or 2.
        return ExecuteGraphOutput(
            graph_execution_id=input.graph_execution_id,
            status="SUCCESS",
        )


def _activities(failing_step: str, finalized: list) -> list:
    """Fake setup activities where ``failing_step`` returns FAILED."""

    @activity.defn(name=ANALYZE)
    async def analyze(input: AnalyzeGraphInput) -> dict:
        if failing_step == "analyze":
            return {"status": "FAILED", "error": ANALYZE_ERROR}
        return {
            "status": "SUCCESS",
            "node_ids": [],
            "module_node_ids": [],
            "topology_data": {},
        }

    @activity.defn(name=INJECT)
    async def inject(input: InjectInputsInput) -> dict:
        return {"status": "FAILED", "error": INJECT_ERROR}

    @activity.defn(name=FINALIZE)
    async def finalize(input: FinalizeGraphExecutionInput) -> dict:
        finalized.append(input)
        return {"graph_execution_id": input.graph_execution_id, "status": input.status}

    return [analyze, inject, finalize]


async def _record(temporal_test_server_options, workflow_class, failing_step: str):
    """
    Run one execution on its own time-skipping test server; return its
    result, history and finalize inputs.
    """
    finalized: list[FinalizeGraphExecutionInput] = []
    task_queue = f"fail-before-start-{uuid.uuid4().hex}"
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[workflow_class],
            activities=_activities(failing_step, finalized),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                "GraphExecutionWorkflow",
                ExecuteGraphInput(
                    graph_execution_id=str(uuid.uuid4()),
                    graph_version_id=str(uuid.uuid4()),
                    input_payload={},
                    task_queue=task_queue,
                ),
                id=f"graph-execution-{uuid.uuid4()}",
                task_queue=task_queue,
                result_type=ExecuteGraphOutput,
            )
            result = await handle.result()
            history = await handle.fetch_history()
    return result, history, finalized


def _scheduled_activities(history) -> list[str]:
    return [
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]


def _has_patch_marker(history) -> bool:
    return any(
        FAIL_BEFORE_START_PATCH.encode() in payload.data
        for event in history.events
        for detail in event.marker_recorded_event_attributes.details.values()
        for payload in detail.payloads
    )


async def _replay(history):
    return await Replayer(
        workflows=[GraphExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history, raise_on_replay_failure=False)


@pytest.mark.parametrize("failing_step", ["analyze", "inject"])
async def test_run_recorded_before_patch_replays_unchanged(
    temporal_test_server_options, failing_step, monkeypatch
):
    """A run recorded without the patch replays on the current workflow."""
    result, history, finalized = await _record(
        temporal_test_server_options, _BeforeFailBeforeStartPatch, failing_step
    )
    steps, error = FAILING_STEPS[failing_step]

    assert result.status == "FAILED"
    assert result.error == error
    assert finalized == []
    assert _scheduled_activities(history) == steps
    assert not _has_patch_marker(history)

    assert (await _replay(history)).replay_failure is None
    # Without the patch gate the current workflow would also schedule the
    # finalize activity, which this history does not hold.
    with monkeypatch.context() as m:
        m.setattr(workflow, "patched", lambda _patch_id: True)
        assert (await _replay(history)).replay_failure is not None


@pytest.mark.parametrize("failing_step", ["analyze", "inject"])
async def test_unpatched_branch_matches_run_recorded_before_patch(
    temporal_test_server_options, failing_step, monkeypatch
):
    """With the patch reported absent, the current workflow acts as before."""
    with monkeypatch.context() as m:
        m.setattr(
            workflow,
            "patched",
            lambda patch_id: patch_id != FAIL_BEFORE_START_PATCH,
        )
        result, history, finalized = await _record(
            temporal_test_server_options, GraphExecutionWorkflow, failing_step
        )
    before_result, before_history, _ = await _record(
        temporal_test_server_options, _BeforeFailBeforeStartPatch, failing_step
    )

    assert finalized == []
    assert not _has_patch_marker(history)
    assert _scheduled_activities(history) == _scheduled_activities(before_history)
    assert result.status == before_result.status == "FAILED"
    assert result.output_payload == before_result.output_payload == {}
    assert result.error == before_result.error


@pytest.mark.parametrize("failing_step", ["analyze", "inject"])
async def test_new_run_records_failed_status_and_replays(
    temporal_test_server_options, failing_step
):
    """A new run records its FAILED status once and replays cleanly."""
    result, history, finalized = await _record(
        temporal_test_server_options, GraphExecutionWorkflow, failing_step
    )
    steps, error = FAILING_STEPS[failing_step]

    assert result.status == "FAILED"
    assert result.error == error
    calls = [
        (call.graph_execution_id, call.status, call.output_payload, call.error)
        for call in finalized
    ]
    assert calls == [(result.graph_execution_id, "FAILED", {}, error)]
    assert _scheduled_activities(history) == [*steps, FINALIZE]
    assert _has_patch_marker(history)
    assert (await _replay(history)).replay_failure is None
