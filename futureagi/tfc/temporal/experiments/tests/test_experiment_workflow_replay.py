"""Replay experiment workflow histories across row batching.

Histories recorded by frozen copies of the workflows as they ran before row
batching (per-row evals, no continue-as-new, no cleanup after a failed child)
replay on the current workflows, and fail to replay once the new path is
forced, so the patch guards are what keep them replaying. Histories the
current workflows record, continued runs included, replay on them too.
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError, WorkflowHistory
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from tfc.temporal.agent_playground.types import (
    ExecuteGraphInput as GraphInput,
)
from tfc.temporal.agent_playground.types import (
    ExecuteGraphOutput,
    OutputSinkConfig,
)
from tfc.temporal.experiments import workflows as wf
from tfc.temporal.experiments.types import (
    AnalyzeDependenciesInput,
    CheckStatusInput,
    CleanupRunningCellsInput,
    CreateErrorAgentCellsInput,
    CreateErrorEvalCellsInput,
    GetEvalTemplatesInput,
    MarkExperimentRunningInput,
    PrepareAgentRowInput,
    ProcessAgentWorkflowInput,
    ProcessAgentWorkflowOutput,
    ProcessBatchEvalInput,
    ProcessPromptInput,
    ProcessPromptV2WorkflowInput,
    ProcessPromptV2WorkflowOutput,
    ProcessPromptWorkflowInput,
    ProcessPromptWorkflowOutput,
    ProcessRowInput,
    RerunCellsV2WorkflowInput,
    RerunCellsV2WorkflowOutput,
    ResolveEdtColumnsInput,
    RunEvaluationInput,
    RunExperimentInput,
    RunExperimentOutput,
    SetupAgentInput,
    SetupExperimentInput,
    SetupPromptV2Input,
)

TASK_QUEUE = "experiment-replay"
# The patch ids are pinned here: a run recorded with a marker replays only on
# code that asks for the same id.
ROW_BATCHING_MARKER = "experiment-row-batching-v1"
CLEANUP_MARKER = "experiment-child-failure-cleanup-v1"
NATIVE_ADMISSION_MARKER = "native-admission-ack-v1"
AGENT_ROW_SETTLEMENT_MARKER = "agent-row-settlement-v1"
AGENT_ROW_BATCHING_MARKER = "agent-experiment-row-batching-v1"
COMPLETE_CONTROL_NO_LATE_STOP_MARKER = "complete-control-no-late-stop-v1"
FAILED_ROW = "row-1"
V1_ROWS = ["r-0", "r-1", "r-2"]
V2_ROWS = ["row-0", "row-1", "row-2", "row-3"]
SCHEDULED = EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
MARKER = EventType.EVENT_TYPE_MARKER_RECORDED
CONTINUED = EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW


@pytest.fixture
def temporal_test_server_options() -> dict[str, str]:
    """Use CI's verified binary; preserve the SDK default for local test runs.

    The fixture simulate/tests/conftest.py provides, which this directory does
    not see.
    """
    path = os.environ.get("TEMPORAL_TEST_SERVER")
    if path is None:
        return {}
    if not Path(path).is_file() or not os.access(path, os.X_OK):
        raise pytest.UsageError(
            f"TEMPORAL_TEST_SERVER is not an executable file: {path!r}"
        )
    # The SDK guarantees that existing_path never attempts a download.
    return {"test_server_existing_path": path}


@dataclass
class _PromptInputBeforeBatching:
    """ProcessPromptWorkflowInput before row batching: no continuation fields."""

    experiment_id: str
    dataset_id: str
    prompt_config: dict[str, Any]
    model: Any
    max_concurrent_rows: int = 10
    task_queue: str = "tasks_l"


@dataclass
class _PromptV2InputBeforeBatching:
    """ProcessPromptV2WorkflowInput before row batching."""

    experiment_id: str
    dataset_id: str
    experiment_prompt_config_id: str
    eval_template_ids: list[str] = field(default_factory=list)
    max_concurrent_rows: int = 10
    task_queue: str = "tasks_l"
    rerun_row_ids: list[str] = field(default_factory=list)
    failed_only: bool = False


async def _step(
    name: str,
    arg: object,
    *,
    timeout: timedelta,
    policy: RetryPolicy,
    heartbeat: timedelta | None = None,
) -> Any:
    """Run one activity with the options the workflows used before the change."""
    return await workflow.execute_activity(
        name,
        arg,
        start_to_close_timeout=timeout,
        heartbeat_timeout=heartbeat,
        retry_policy=policy,
    )


@workflow.defn(name="ProcessPromptWorkflow")
class _PromptBeforeBatching:
    """ProcessPromptWorkflow's command sequence before row batching.

    A frozen copy of its run before the change, with its activities, inputs and
    options: setup, rows in batches of max_concurrent_rows with no
    continue-as-new, evals in batches of 10 rows, then the status checks.
    """

    @workflow.run
    async def run(
        self, input: _PromptInputBeforeBatching
    ) -> ProcessPromptWorkflowOutput:
        prompt = await _step(
            "process_prompt_activity",
            ProcessPromptInput(
                experiment_id=input.experiment_id,
                dataset_id=input.dataset_id,
                prompt_config=input.prompt_config,
                model=input.model,
            ),
            timeout=timedelta(minutes=5),
            policy=wf.SETUP_RETRY_POLICY,
        )
        column_id = prompt["column_id"]
        row_ids = prompt["row_ids"]
        completed_row_ids: list[str] = []
        failed = 0
        size = input.max_concurrent_rows
        for start in range(0, len(row_ids), size):
            batch = row_ids[start : start + size]
            rows = []
            for row_id in batch:
                rows.append(
                    _step(
                        "process_row_activity",
                        ProcessRowInput(
                            row_id=row_id,
                            column_id=column_id,
                            dataset_id=input.dataset_id,
                            experiment_id=input.experiment_id,
                            messages=prompt["messages"],
                            model=prompt["model_name"],
                            model_config=prompt["model_config"],
                            output_format=prompt["output_format"],
                            run_prompt_config=prompt["run_prompt_config"],
                        ),
                        timeout=timedelta(hours=12),
                        policy=wf.ROW_PROCESSING_RETRY_POLICY,
                        heartbeat=timedelta(minutes=5),
                    )
                )
            results = await asyncio.gather(*rows, return_exceptions=True)
            for row_id, result in zip(batch, results, strict=True):
                if isinstance(result, dict) and result["status"] == "COMPLETED":
                    completed_row_ids.append(row_id)
                else:
                    failed += 1

        templates: list[str] = []
        if completed_row_ids:
            found = await _step(
                "get_eval_templates_activity",
                GetEvalTemplatesInput(
                    column_id=column_id,
                    experiment_id=input.experiment_id,
                ),
                timeout=timedelta(minutes=5),
                policy=wf.SETUP_RETRY_POLICY,
            )
            templates = found["eval_template_ids"]
        if completed_row_ids and templates:
            for start in range(0, len(completed_row_ids), 10):
                batch = completed_row_ids[start : start + 10]
                evals = []
                for template in templates:
                    evals.append(
                        _step(
                            "process_batch_template_eval_activity",
                            ProcessBatchEvalInput(
                                row_ids=batch,
                                column_id=column_id,
                                dataset_id=input.dataset_id,
                                experiment_id=input.experiment_id,
                                eval_template_id=template,
                            ),
                            timeout=timedelta(hours=12),
                            policy=wf.ROW_PROCESSING_RETRY_POLICY,
                            heartbeat=timedelta(minutes=5),
                        )
                    )
                await asyncio.gather(*evals, return_exceptions=True)

        await _step(
            "check_column_status_activity",
            CheckStatusInput(entity_type="column", entity_id=column_id),
            timeout=timedelta(minutes=5),
            policy=wf.STATUS_CHECK_RETRY_POLICY,
        )
        if prompt["experiment_dataset_id"]:
            await _step(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=prompt["experiment_dataset_id"],
                ),
                timeout=timedelta(minutes=5),
                policy=wf.STATUS_CHECK_RETRY_POLICY,
            )
        return ProcessPromptWorkflowOutput(
            experiment_id=input.experiment_id,
            column_id=column_id,
            total_rows=len(row_ids),
            completed_rows=len(completed_row_ids),
            failed_rows=failed,
            status="COMPLETED" if failed == 0 else "PARTIAL",
        )


@workflow.defn(name="ProcessPromptV2Workflow")
class _PromptV2BeforeBatching:
    """ProcessPromptV2Workflow's command sequence before row batching.

    A frozen copy of its run before the change, with its activities, inputs and
    options: setup, rows in batches of max_concurrent_rows, and after each
    batch one eval activity per completed row and template and one error
    activity per failed row, started without waiting; then the column check,
    the evals and the dataset check. No continue-as-new.
    """

    @workflow.run
    async def run(
        self, input: _PromptV2InputBeforeBatching
    ) -> ProcessPromptV2WorkflowOutput:
        setup = await _step(
            "setup_prompt_v2_activity",
            SetupPromptV2Input(
                experiment_id=input.experiment_id,
                dataset_id=input.dataset_id,
                experiment_prompt_config_id=input.experiment_prompt_config_id,
                rerun_row_ids=input.rerun_row_ids,
                failed_only=input.failed_only,
            ),
            timeout=timedelta(minutes=5),
            policy=wf.SETUP_RETRY_POLICY,
        )
        column_id = setup["column_id"]
        row_ids = setup["row_ids"]
        templates = input.eval_template_ids
        completed = 0
        failed = 0
        evals = []
        size = input.max_concurrent_rows
        for start in range(0, len(row_ids), size):
            batch = row_ids[start : start + size]
            rows = []
            for row_id in batch:
                rows.append(
                    _step(
                        "process_row_activity",
                        ProcessRowInput(
                            row_id=row_id,
                            column_id=column_id,
                            dataset_id=input.dataset_id,
                            experiment_id=input.experiment_id,
                            messages=setup["messages"],
                            model=setup["model_name"],
                            model_config=setup["model_config"],
                            output_format=setup["output_format"],
                            run_prompt_config=setup["run_prompt_config"],
                        ),
                        timeout=timedelta(hours=12),
                        policy=wf.ROW_PROCESSING_RETRY_POLICY,
                        heartbeat=timedelta(minutes=5),
                    )
                )
            results = await asyncio.gather(*rows, return_exceptions=True)
            for row_id, result in zip(batch, results, strict=True):
                if isinstance(result, dict) and result["status"] == "COMPLETED":
                    completed += 1
                    for template in templates:
                        evals.append(
                            workflow.start_activity(
                                "process_batch_template_eval_activity",
                                ProcessBatchEvalInput(
                                    row_ids=[row_id],
                                    column_id=column_id,
                                    dataset_id=input.dataset_id,
                                    experiment_id=input.experiment_id,
                                    eval_template_id=template,
                                ),
                                start_to_close_timeout=timedelta(hours=12),
                                heartbeat_timeout=timedelta(minutes=5),
                                retry_policy=wf.ROW_PROCESSING_RETRY_POLICY,
                            )
                        )
                else:
                    failed += 1
                    if templates:
                        evals.append(
                            workflow.start_activity(
                                "create_error_eval_cells_activity",
                                CreateErrorEvalCellsInput(
                                    failed_row_ids=[row_id],
                                    column_id=column_id,
                                    dataset_id=input.dataset_id,
                                    experiment_id=input.experiment_id,
                                    eval_template_ids=templates,
                                ),
                                start_to_close_timeout=timedelta(minutes=5),
                                retry_policy=wf.SETUP_RETRY_POLICY,
                            )
                        )

        await _step(
            "check_column_status_activity",
            CheckStatusInput(entity_type="column", entity_id=column_id),
            timeout=timedelta(minutes=5),
            policy=wf.STATUS_CHECK_RETRY_POLICY,
        )
        await asyncio.gather(*evals, return_exceptions=True)
        if setup["experiment_dataset_id"]:
            await _step(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=setup["experiment_dataset_id"],
                ),
                timeout=timedelta(minutes=5),
                policy=wf.STATUS_CHECK_RETRY_POLICY,
            )
        return ProcessPromptV2WorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_prompt_config_id=input.experiment_prompt_config_id,
            column_id=column_id,
            total_rows=len(row_ids),
            completed_rows=completed,
            failed_rows=failed,
            status="COMPLETED" if failed == 0 else "PARTIAL",
        )


@workflow.defn(name="RunExperimentV2Workflow")
class _ExperimentV2BeforeCleanup:
    """RunExperimentV2Workflow's command sequence before the child cleanup.

    A frozen copy of its run before the change, on a full run of one prompt
    config with no evals or agents: the startup cleanup, setup, the prompt
    child, then the final status check straight after the child's result.
    """

    @workflow.run
    async def run(self, input: RunExperimentInput) -> RunExperimentOutput:
        try:
            await _step(
                "cleanup_running_cells_activity",
                CleanupRunningCellsInput(experiment_id=input.experiment_id),
                timeout=timedelta(minutes=2),
                policy=wf.SETUP_RETRY_POLICY,
            )
        except Exception:
            pass
        setup = await _step(
            "setup_experiment_activity",
            SetupExperimentInput(experiment_id=input.experiment_id),
            timeout=timedelta(minutes=2),
            policy=wf.SETUP_RETRY_POLICY,
        )
        children = []
        for idx, epc_id in enumerate(setup["prompt_configs"]):
            children.append(
                await workflow.start_child_workflow(
                    "ProcessPromptV2Workflow",
                    ProcessPromptV2WorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=setup["dataset_id"],
                        experiment_prompt_config_id=epc_id,
                        eval_template_ids=[],
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                    ),
                    id=f"process-prompt-v2-{input.experiment_id}-{idx}-{epc_id[:8]}",
                    task_queue=input.task_queue,
                )
            )
        results = await asyncio.gather(*children, return_exceptions=True)
        status = await _step(
            "check_experiment_status_activity",
            CheckStatusInput(entity_type="experiment", entity_id=input.experiment_id),
            timeout=timedelta(minutes=2),
            policy=wf.STATUS_CHECK_RETRY_POLICY,
        )
        return RunExperimentOutput(
            experiment_id=input.experiment_id,
            status=status["status"],
            total_rows_processed=0,
            failed_rows=sum(isinstance(result, Exception) for result in results),
        )


@workflow.defn(name="ProcessPromptV2Workflow")
class _FailingPromptV2Child:
    """A prompt child that fails, as a crashed or terminated child does."""

    @workflow.run
    async def run(self, _input: dict[str, Any]) -> None:
        raise ApplicationError("child failed", non_retryable=True)


def _reply(name: str, **result: Any) -> Callable[..., Awaitable[Any]]:
    @activity.defn(name=name)
    async def respond(_arg: Any = None) -> dict[str, Any] | None:
        return result or None

    return respond


def _setup(name: str, row_ids: list[str]) -> Callable[..., Awaitable[Any]]:
    """A prompt setup activity: one result column over ``row_ids``."""
    return _reply(
        name,
        status="READY",
        column_id="col-1",
        experiment_dataset_id="edt-1",
        row_ids=row_ids,
        messages=[{"role": "user", "content": "hi"}],
        model_name="gpt-4o-mini",
        model_config={},
        output_format=None,
        run_prompt_config=None,
    )


@activity.defn(name="process_row_activity")
async def _process_row(arg: dict[str, Any]) -> dict[str, Any]:
    """Every row completes except FAILED_ROW, which reports a failure."""
    status = "FAILED" if arg["row_id"] == FAILED_ROW else "COMPLETED"
    return {"row_id": arg["row_id"], "column_id": arg["column_id"], "status": status}


def _prompt_activities(row_ids: list[str]) -> list[Callable[..., Awaitable[Any]]]:
    """Every activity ProcessPromptWorkflow schedules."""
    return [
        _setup("process_prompt_activity", row_ids),
        _process_row,
        _reply("get_eval_templates_activity", eval_template_ids=["eval-a"]),
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("check_column_status_activity", status="COMPLETED"),
        _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
    ]


def _prompt_v2_activities(row_ids: list[str]) -> list[Callable[..., Awaitable[Any]]]:
    """Every activity ProcessPromptV2Workflow schedules."""
    return [
        _setup("setup_prompt_v2_activity", row_ids),
        _process_row,
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("create_error_eval_cells_activity", status="COMPLETED"),
        _reply("check_column_status_activity", status="COMPLETED"),
        _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
    ]


def _cleanup(*, fails: bool) -> Callable[..., Awaitable[Any]]:
    @activity.defn(name="cleanup_running_cells_activity")
    async def cleanup(_arg: Any = None) -> dict[str, Any]:
        if fails:
            raise ApplicationError("cleanup failed", non_retryable=True)
        return {"status": "COMPLETED"}

    return cleanup


def _experiment_activities(
    cleanup: Callable[..., Awaitable[Any]],
) -> list[Callable[..., Awaitable[Any]]]:
    """Every activity RunExperimentV2Workflow can schedule; setup returns one
    prompt config, no agents, no evals and no base column."""
    return [
        cleanup,
        _reply(
            "setup_experiment_activity",
            status="READY",
            dataset_id="ds-1",
            prompt_configs=["epc-1"],
            agent_configs=[],
            eval_template_ids=[],
            has_base_column=False,
        ),
        _reply("mark_experiment_running_activity", status="READY"),
        _reply(
            "analyze_dependencies_activity",
            independent_eval_ids=[],
            dependent_eval_ids=[],
        ),
        _reply("resolve_edt_columns_activity", edt_column_ids=[], row_ids=[]),
        _reply("run_base_evaluation_activity", status="COMPLETED"),
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("check_experiment_status_activity", status="ERROR"),
        _reply("stop_experiment_cleanup_activity", status="COMPLETED"),
        _reply("mark_experiment_failed_activity"),
    ]


async def _record(
    options: dict[str, str],
    workflow_type: Any,
    workflow_input: Any,
    *,
    activities: list[Callable[..., Awaitable[Any]]],
    workflow_id: str,
    children: tuple[Any, ...] = (),
) -> tuple[Any, WorkflowHistory, WorkflowHistory]:
    """Run the workflow to its end; return its result and the histories of its
    first run and of its last run."""
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[workflow_type, *children],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                workflow_type.run,
                workflow_input,
                id=workflow_id,
                task_queue=TASK_QUEUE,
            )
            first_run_id = handle.result_run_id
            result = await asyncio.wait_for(handle.result(), timeout=60)
        first_run = await env.client.get_workflow_handle(
            workflow_id, run_id=first_run_id
        ).fetch_history()
        # A handle from start_workflow has no fixed run, so this is the last run.
        last_run = await handle.fetch_history()
        return result, first_run, last_run


def _replay(workflow_type: Any, history: WorkflowHistory) -> Awaitable[Any]:
    return Replayer(
        workflows=[workflow_type],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history, raise_on_replay_failure=False)


def _activity_name(event: Any) -> str:
    return event.activity_task_scheduled_event_attributes.activity_type.name


def _scheduled(history: WorkflowHistory) -> list[str]:
    return [
        _activity_name(event)
        for event in history.events
        if event.event_type == SCHEDULED
    ]


def _input(event: Any) -> dict[str, Any]:
    attributes = event.activity_task_scheduled_event_attributes
    return json.loads(attributes.input.payloads[0].data)


def _inputs(history: WorkflowHistory, name: str) -> list[dict[str, Any]]:
    """The decoded input of every ``name`` activity the run scheduled."""
    return [
        _input(event)
        for event in history.events
        if event.event_type == SCHEDULED and _activity_name(event) == name
    ]


def _start_input(history: WorkflowHistory) -> dict[str, Any]:
    """The input the run was started with, as recorded."""
    started = history.events[0].workflow_execution_started_event_attributes
    return json.loads(started.input.payloads[0].data)


def _marker_data(event: Any) -> bytes:
    details = event.marker_recorded_event_attributes.details.values()
    return b"".join(payload.data for detail in details for payload in detail.payloads)


def _markers(history: WorkflowHistory) -> list[bytes]:
    """The payload bytes of every marker the run recorded."""
    events = history.events
    return [_marker_data(event) for event in events if event.event_type == MARKER]


def _has_marker(history: WorkflowHistory, marker: str) -> bool:
    return any(marker.encode() in data for data in _markers(history))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prompt_history_before_batching_replays(
    temporal_test_server_options: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _PromptBeforeBatching,
        _PromptInputBeforeBatching(
            experiment_id="exp-1",
            dataset_id="ds-1",
            prompt_config={"name": "p1"},
            model="gpt-4o-mini",
            max_concurrent_rows=2,
            task_queue=TASK_QUEUE,
        ),
        activities=_prompt_activities(V1_ROWS),
        workflow_id="prompt-before-batching",
    )

    # What the old workflow recorded: an input without continuation fields,
    # both row batches in one run, and no marker.
    assert result.status == "COMPLETED"
    assert "row_offset" not in _start_input(history)
    assert _scheduled(history) == [
        "process_prompt_activity",
        "process_row_activity",
        "process_row_activity",
        "process_row_activity",
        "get_eval_templates_activity",
        "process_batch_template_eval_activity",
        "check_column_status_activity",
        "check_experiment_dataset_status_activity",
    ]
    assert _markers(history) == []

    with monkeypatch.context() as m:
        # The new path would continue as new after the first batch.
        m.setattr(wf, "DEFAULT_EXPERIMENT_CONTINUE_AS_NEW_BATCHES", 1)
        replay = await _replay(wf.ProcessPromptWorkflow, history)
        assert replay.replay_failure is None
        # Without the patch guard, the history would not replay.
        m.setattr(wf.workflow, "patched", lambda _patch_id: True)
        replay = await _replay(wf.ProcessPromptWorkflow, history)
        assert replay.replay_failure is not None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prompt_new_history_continues_as_new_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    result, first_run, last_run = await _record(
        temporal_test_server_options,
        wf.ProcessPromptWorkflow,
        ProcessPromptWorkflowInput(
            experiment_id="exp-1",
            dataset_id="ds-1",
            prompt_config={"name": "p1"},
            model="gpt-4o-mini",
            max_concurrent_rows=2,
            task_queue=TASK_QUEUE,
            continue_as_new_batch_threshold=1,
        ),
        activities=_prompt_activities(V1_ROWS),
        workflow_id="prompt-batched",
    )

    assert result.total_rows == 3
    assert result.completed_rows == 3
    assert result.status == "COMPLETED"
    # The first run set up the column, ran one batch and continued as new.
    assert first_run.events[-1].event_type == CONTINUED
    assert _scheduled(first_run) == [
        "process_prompt_activity",
        "process_row_activity",
        "process_row_activity",
    ]
    # The continued run skipped setup, ran the last row, then evaluated every
    # completed row.
    assert _scheduled(last_run) == [
        "process_row_activity",
        "get_eval_templates_activity",
        "process_batch_template_eval_activity",
        "check_column_status_activity",
        "check_experiment_dataset_status_activity",
    ]
    (evals,) = _inputs(last_run, "process_batch_template_eval_activity")
    assert evals["row_ids"] == V1_ROWS
    for history in (first_run, last_run):
        assert _has_marker(history, ROW_BATCHING_MARKER)
        replay = await _replay(wf.ProcessPromptWorkflow, history)
        assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prompt_v2_history_before_batching_replays(
    temporal_test_server_options: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _PromptV2BeforeBatching,
        _PromptV2InputBeforeBatching(
            experiment_id="exp-1",
            dataset_id="ds-1",
            experiment_prompt_config_id="epc-1",
            eval_template_ids=["eval-a"],
            max_concurrent_rows=2,
            task_queue=TASK_QUEUE,
        ),
        activities=_prompt_v2_activities(V2_ROWS),
        workflow_id="prompt-v2-before-batching",
    )

    # What the old workflow recorded: an input without continuation fields,
    # one eval activity per completed row, one error activity per failed row,
    # both row batches in one run, and no marker.
    assert result.completed_rows == 3
    assert result.failed_rows == 1
    assert "row_offset" not in _start_input(history)
    assert _scheduled(history) == [
        "setup_prompt_v2_activity",
        "process_row_activity",
        "process_row_activity",
        "process_batch_template_eval_activity",
        "create_error_eval_cells_activity",
        "process_row_activity",
        "process_row_activity",
        "process_batch_template_eval_activity",
        "process_batch_template_eval_activity",
        "check_column_status_activity",
        "check_experiment_dataset_status_activity",
    ]
    evals = _inputs(history, "process_batch_template_eval_activity")
    assert [arg["row_ids"] for arg in evals] == [["row-0"], ["row-2"], ["row-3"]]
    assert _markers(history) == []

    with monkeypatch.context() as m:
        # The new path would also drain and continue as new after one batch.
        m.setattr(wf, "DEFAULT_EXPERIMENT_CONTINUE_AS_NEW_BATCHES", 1)
        replay = await _replay(wf.ProcessPromptV2Workflow, history)
        assert replay.replay_failure is None
        # Without the patch guard, the history would not replay.
        m.setattr(wf.workflow, "patched", lambda _patch_id: True)
        replay = await _replay(wf.ProcessPromptV2Workflow, history)
        assert replay.replay_failure is not None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prompt_v2_new_history_batches_evals_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    result, first_run, last_run = await _record(
        temporal_test_server_options,
        wf.ProcessPromptV2Workflow,
        ProcessPromptV2WorkflowInput(
            experiment_id="exp-1",
            dataset_id="ds-1",
            experiment_prompt_config_id="epc-1",
            eval_template_ids=["eval-a"],
            max_concurrent_rows=2,
            task_queue=TASK_QUEUE,
            continue_as_new_batch_threshold=1,
        ),
        activities=_prompt_v2_activities(V2_ROWS),
        workflow_id="prompt-v2-batched",
    )

    assert result.total_rows == 4
    assert result.completed_rows == 3
    assert result.failed_rows == 1
    assert result.status == "PARTIAL"
    # The first run started one eval activity for its completed row and one
    # error activity for its failed row, drained them and continued as new.
    assert first_run.events[-1].event_type == CONTINUED
    assert _scheduled(first_run) == [
        "setup_prompt_v2_activity",
        "process_row_activity",
        "process_row_activity",
        "process_batch_template_eval_activity",
        "create_error_eval_cells_activity",
    ]
    # The continued run skipped setup and evaluated its batch in one activity.
    assert _scheduled(last_run) == [
        "process_row_activity",
        "process_row_activity",
        "process_batch_template_eval_activity",
        "check_column_status_activity",
        "check_experiment_dataset_status_activity",
    ]
    (evals,) = _inputs(last_run, "process_batch_template_eval_activity")
    assert evals["row_ids"] == ["row-2", "row-3"]
    for history in (first_run, last_run):
        assert _has_marker(history, ROW_BATCHING_MARKER)
        replay = await _replay(wf.ProcessPromptV2Workflow, history)
        assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_experiment_v2_history_before_cleanup_replays(
    temporal_test_server_options: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _ExperimentV2BeforeCleanup,
        RunExperimentInput(experiment_id="exp-1", task_queue=TASK_QUEUE),
        activities=_experiment_activities(_cleanup(fails=False)),
        workflow_id="experiment-before-cleanup",
        children=(_FailingPromptV2Child,),
    )

    # What the old workflow recorded: the child failed and the status check
    # followed its result directly.
    assert result.failed_rows == 1
    assert _scheduled(history) == [
        "cleanup_running_cells_activity",
        "setup_experiment_activity",
        "check_experiment_status_activity",
    ]
    assert _markers(history) == []

    replay = await _replay(wf.RunExperimentV2Workflow, history)
    assert replay.replay_failure is None
    # Without the patch guard, the history would not replay.
    with monkeypatch.context() as m:
        m.setattr(wf.workflow, "patched", lambda _patch_id: True)
        replay = await _replay(wf.RunExperimentV2Workflow, history)
        assert replay.replay_failure is not None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["cleanup-ok", "cleanup-fails"])
async def test_experiment_v2_new_history_cleans_up_after_child_failure(
    temporal_test_server_options: dict[str, str], fails: bool
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.RunExperimentV2Workflow,
        RunExperimentInput(experiment_id="exp-1", task_queue=TASK_QUEUE),
        activities=_experiment_activities(_cleanup(fails=fails)),
        workflow_id="experiment-cleanup",
        children=(_FailingPromptV2Child,),
    )

    # The cleanup runs after the child's failure, before the status check; a
    # failed cleanup is absorbed and the run still reports the checked status.
    assert result.status == "ERROR"
    assert result.failed_rows == 1
    assert _scheduled(history) == [
        "cleanup_running_cells_activity",
        "setup_experiment_activity",
        "cleanup_running_cells_activity",
        "check_experiment_status_activity",
    ]
    assert _has_marker(history, CLEANUP_MARKER)
    replay = await _replay(wf.RunExperimentV2Workflow, history)
    assert replay.replay_failure is None


@workflow.defn(name="ProcessPromptV2Workflow")
class _SucceedingPromptV2Child:
    """A prompt child that completes normally."""

    @workflow.run
    async def run(
        self, input: ProcessPromptV2WorkflowInput
    ) -> ProcessPromptV2WorkflowOutput:
        return ProcessPromptV2WorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_prompt_config_id=input.experiment_prompt_config_id,
            column_id="col-1",
            total_rows=1,
            completed_rows=1,
            failed_rows=0,
            status="COMPLETED",
        )


@workflow.defn(name="RunExperimentV2Workflow")
class _ExperimentV2BeforeNativeAdmission:
    """RunExperimentV2Workflow's dev command sequence with plan-bound native_runs.

    Before native admission gating, dev already passed plan_id inside
    input.native_runs, skipped admission_only setup, and ran cleanup -> setup ->
    prompt child -> final status check.
    """

    @workflow.run
    async def run(self, input: RunExperimentInput) -> RunExperimentOutput:
        try:
            await _step(
                "cleanup_running_cells_activity",
                CleanupRunningCellsInput(experiment_id=input.experiment_id),
                timeout=timedelta(minutes=2),
                policy=wf.SETUP_RETRY_POLICY,
            )
        except Exception:
            pass
        setup = await _step(
            "setup_experiment_activity",
            SetupExperimentInput(experiment_id=input.experiment_id),
            timeout=timedelta(minutes=2),
            policy=wf.SETUP_RETRY_POLICY,
        )
        children = []
        for idx, epc_id in enumerate(setup["prompt_configs"]):
            native_run_id, native_execution_id = wf._resolve_native_run_for_config(
                input.native_runs, epc_id
            )
            children.append(
                await workflow.start_child_workflow(
                    "ProcessPromptV2Workflow",
                    ProcessPromptV2WorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=setup["dataset_id"],
                        experiment_prompt_config_id=epc_id,
                        eval_template_ids=[],
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                        native_run_id=native_run_id,
                        native_execution_id=native_execution_id,
                    ),
                    id=f"process-prompt-v2-{input.experiment_id}-{idx}-{epc_id[:8]}",
                    task_queue=input.task_queue,
                )
            )
        results = await asyncio.gather(*children, return_exceptions=True)
        status = await _step(
            "check_experiment_status_activity",
            CheckStatusInput(entity_type="experiment", entity_id=input.experiment_id),
            timeout=timedelta(minutes=2),
            policy=wf.STATUS_CHECK_RETRY_POLICY,
        )
        return RunExperimentOutput(
            experiment_id=input.experiment_id,
            status=status["status"],
            total_rows_processed=sum(
                wf.get_result_field(result, "completed_rows", 0)
                for result in results
                if not isinstance(result, Exception)
            ),
            failed_rows=sum(isinstance(result, Exception) for result in results),
        )


@workflow.defn(name="RerunCellsV2Workflow")
class _RerunCellsV2BeforeNativeAdmission:
    """RerunCellsV2Workflow's dev command sequence with plan-bound native_runs."""

    @workflow.run
    async def run(self, input: RerunCellsV2WorkflowInput) -> RerunCellsV2WorkflowOutput:
        await _step(
            "mark_experiment_running_activity",
            MarkExperimentRunningInput(experiment_id=input.experiment_id),
            timeout=timedelta(minutes=2),
            policy=wf.SETUP_RETRY_POLICY,
        )
        dataset_id = input.dataset_id
        dependent_eval_ids: list[str] = []
        independent_eval_ids: list[str] = []
        if input.eval_template_ids:
            deps_result = await _step(
                "analyze_dependencies_activity",
                AnalyzeDependenciesInput(
                    experiment_id=input.experiment_id,
                    eval_template_ids=input.eval_template_ids,
                ),
                timeout=timedelta(minutes=2),
                policy=wf.SETUP_RETRY_POLICY,
            )
            dependent_eval_ids = wf.get_result_field(
                deps_result, "dependent_eval_ids", []
            )
            independent_eval_ids = wf.get_result_field(
                deps_result, "independent_eval_ids", []
            )
        all_child_eval_ids = dependent_eval_ids + independent_eval_ids
        if input.eval_only:
            eval_tasks = []
            row_ids = input.row_ids
            if not input.base_eval_only:
                edt_cols_result = await _step(
                    "resolve_edt_columns_activity",
                    ResolveEdtColumnsInput(experiment_id=input.experiment_id),
                    timeout=timedelta(minutes=2),
                    policy=wf.SETUP_RETRY_POLICY,
                )
                edt_column_ids = wf.get_result_field(
                    edt_cols_result, "edt_column_ids", []
                )
                edt_row_ids = wf.get_result_field(edt_cols_result, "row_ids", [])
                row_ids = input.row_ids if input.row_ids else edt_row_ids
                for col_id in edt_column_ids:
                    for eval_tid in input.eval_template_ids:
                        eval_tasks.append(
                            _step(
                                "process_batch_template_eval_activity",
                                ProcessBatchEvalInput(
                                    row_ids=row_ids,
                                    column_id=col_id,
                                    dataset_id=dataset_id,
                                    experiment_id=input.experiment_id,
                                    eval_template_id=eval_tid,
                                ),
                                timeout=timedelta(hours=12),
                                heartbeat=timedelta(minutes=5),
                                policy=wf.ROW_PROCESSING_RETRY_POLICY,
                            )
                        )
            for eval_tid in input.eval_template_ids:
                eval_tasks.append(
                    _step(
                        "run_base_evaluation_activity",
                        RunEvaluationInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            eval_template_id=eval_tid,
                            row_ids=row_ids,
                        ),
                        timeout=timedelta(hours=12),
                        heartbeat=timedelta(minutes=5),
                        policy=wf.ROW_PROCESSING_RETRY_POLICY,
                    )
                )
            await asyncio.gather(*eval_tasks, return_exceptions=True)
            total_rows_processed = 0
            total_failed_rows = 0
        else:
            prompt_handles = []
            for idx, epc_id in enumerate(input.prompt_config_ids):
                wf_id = f"rerun-prompt-v2-{input.experiment_id}-{idx}-{epc_id[:8]}"
                native_run_id, native_execution_id = wf._resolve_native_run_for_config(
                    input.native_runs, epc_id
                )
                prompt_handles.append(
                    await workflow.start_child_workflow(
                        "ProcessPromptV2Workflow",
                        ProcessPromptV2WorkflowInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            experiment_prompt_config_id=epc_id,
                            eval_template_ids=all_child_eval_ids,
                            max_concurrent_rows=input.max_concurrent_rows,
                            task_queue=input.task_queue,
                            rerun_row_ids=input.row_ids,
                            failed_only=input.failed_only,
                            native_run_id=native_run_id,
                            native_execution_id=native_execution_id,
                        ),
                        id=wf_id,
                        task_queue=input.task_queue,
                    )
                )
            results = await asyncio.gather(*prompt_handles, return_exceptions=True)
            total_rows_processed = sum(
                wf.get_result_field(result, "completed_rows", 0)
                for result in results
                if not isinstance(result, Exception)
            )
            total_failed_rows = sum(isinstance(result, Exception) for result in results)
        status = await _step(
            "check_experiment_status_activity",
            CheckStatusInput(entity_type="experiment", entity_id=input.experiment_id),
            timeout=timedelta(minutes=2),
            policy=wf.STATUS_CHECK_RETRY_POLICY,
        )
        return RerunCellsV2WorkflowOutput(
            experiment_id=input.experiment_id,
            status=status["status"],
            total_rows_processed=total_rows_processed,
            failed_rows=total_failed_rows,
        )


def _plan_native_runs(
    *, execution_mode: str = "prompt", selected_stored_outputs: bool = False
) -> dict[str, dict[str, Any]]:
    context: dict[str, Any] = {
        "plan_id": "plan-1",
        "plan_hash": "hash-1",
        "run_id": "run-1",
        "execution_id": "exec-1",
        "config_id": "epc-1",
        "output_column_id": "col-1",
        "execution_mode": execution_mode,
    }
    if selected_stored_outputs:
        context["selected_stored_outputs"] = True
    return {"epc-1": context}


def _rerun_activities(
    *, edt_column_ids: list[str] | None = None
) -> list[Callable[..., Awaitable[Any]]]:
    return [
        _cleanup(fails=False),
        _reply("setup_experiment_activity", status="READY"),
        _reply("mark_experiment_running_activity", status="READY", dataset_id="ds-1"),
        _reply(
            "analyze_dependencies_activity",
            independent_eval_ids=[],
            dependent_eval_ids=[],
        ),
        _reply(
            "resolve_edt_columns_activity",
            edt_column_ids=edt_column_ids if edt_column_ids is not None else ["col-1"],
            row_ids=["row-1"],
        ),
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("run_base_evaluation_activity", status="COMPLETED"),
        _reply("check_experiment_status_activity", status="COMPLETED"),
        _reply("stop_experiment_cleanup_activity", status="COMPLETED"),
        _reply("mark_experiment_failed_activity"),
    ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_experiment_v2_plan_bound_dev_history_replays(
    temporal_test_server_options: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _ExperimentV2BeforeNativeAdmission,
        RunExperimentInput(
            experiment_id="exp-plan-dev",
            task_queue=TASK_QUEUE,
            native_runs=_plan_native_runs(),
        ),
        activities=_experiment_activities(_cleanup(fails=False)),
        workflow_id="experiment-v2-plan-dev",
        children=(_SucceedingPromptV2Child,),
    )

    assert result.total_rows_processed == 1
    assert _scheduled(history) == [
        "cleanup_running_cells_activity",
        "setup_experiment_activity",
        "check_experiment_status_activity",
    ]
    assert _markers(history) == []

    replay = await _replay(wf.RunExperimentV2Workflow, history)
    assert replay.replay_failure is None
    with monkeypatch.context() as m:
        m.setattr(wf.workflow, "patched", lambda _patch_id: True)
        replay = await _replay(wf.RunExperimentV2Workflow, history)
        assert replay.replay_failure is not None
        assert "TMPRL1100" in str(replay.replay_failure)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_experiment_v2_plan_bound_new_history_runs_admission_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.RunExperimentV2Workflow,
        RunExperimentInput(
            experiment_id="exp-plan-new",
            task_queue=TASK_QUEUE,
            native_runs=_plan_native_runs(),
        ),
        activities=_experiment_activities(_cleanup(fails=False)),
        workflow_id="experiment-v2-plan-new",
        children=(_SucceedingPromptV2Child,),
    )

    assert result.total_rows_processed == 1
    assert _scheduled(history) == [
        "setup_experiment_activity",
        "cleanup_running_cells_activity",
        "setup_experiment_activity",
        "check_experiment_status_activity",
    ]
    admission_call, setup_call = _inputs(history, "setup_experiment_activity")
    assert admission_call["admission_only"] is True
    assert setup_call["admission_only"] is False
    assert _has_marker(history, NATIVE_ADMISSION_MARKER)
    replay = await _replay(wf.RunExperimentV2Workflow, history)
    assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_cells_v2_plan_bound_dev_history_replays(
    temporal_test_server_options: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _RerunCellsV2BeforeNativeAdmission,
        RerunCellsV2WorkflowInput(
            experiment_id="exp-rerun-dev",
            dataset_id="ds-1",
            prompt_config_ids=["epc-1"],
            row_ids=["row-1"],
            task_queue=TASK_QUEUE,
            native_runs=_plan_native_runs(),
        ),
        activities=_rerun_activities(),
        workflow_id="rerun-cells-v2-plan-dev",
        children=(_SucceedingPromptV2Child,),
    )

    assert result.total_rows_processed == 1
    assert _scheduled(history) == [
        "mark_experiment_running_activity",
        "check_experiment_status_activity",
    ]
    assert _markers(history) == []

    replay = await _replay(wf.RerunCellsV2Workflow, history)
    assert replay.replay_failure is None
    with monkeypatch.context() as m:
        m.setattr(wf.workflow, "patched", lambda _patch_id: True)
        replay = await _replay(wf.RerunCellsV2Workflow, history)
        assert replay.replay_failure is not None
        assert "TMPRL1100" in str(replay.replay_failure)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_cells_v2_eval_only_plan_bound_dev_history_replays(
    temporal_test_server_options: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _RerunCellsV2BeforeNativeAdmission,
        RerunCellsV2WorkflowInput(
            experiment_id="exp-rerun-eval-dev",
            dataset_id="ds-1",
            eval_only=True,
            eval_template_ids=["eval-a"],
            row_ids=["row-1"],
            task_queue=TASK_QUEUE,
            native_runs=_plan_native_runs(
                execution_mode="eval_only", selected_stored_outputs=True
            ),
        ),
        activities=_rerun_activities(edt_column_ids=["col-1"]),
        workflow_id="rerun-cells-v2-eval-plan-dev",
    )

    assert result.status == "COMPLETED"
    assert _scheduled(history) == [
        "mark_experiment_running_activity",
        "analyze_dependencies_activity",
        "resolve_edt_columns_activity",
        "process_batch_template_eval_activity",
        "run_base_evaluation_activity",
        "check_experiment_status_activity",
    ]
    assert _markers(history) == []

    replay = await _replay(wf.RerunCellsV2Workflow, history)
    assert replay.replay_failure is None
    with monkeypatch.context() as m:
        m.setattr(wf.workflow, "patched", lambda _patch_id: True)
        replay = await _replay(wf.RerunCellsV2Workflow, history)
        assert replay.replay_failure is not None
        assert "TMPRL1100" in str(replay.replay_failure)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_cells_v2_plan_bound_new_history_runs_admission_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.RerunCellsV2Workflow,
        RerunCellsV2WorkflowInput(
            experiment_id="exp-rerun-new",
            dataset_id="ds-1",
            prompt_config_ids=["epc-1"],
            row_ids=["row-1"],
            task_queue=TASK_QUEUE,
            native_runs=_plan_native_runs(),
        ),
        activities=_rerun_activities(),
        workflow_id="rerun-cells-v2-plan-new",
        children=(_SucceedingPromptV2Child,),
    )

    assert result.total_rows_processed == 1
    assert _scheduled(history) == [
        "setup_experiment_activity",
        "mark_experiment_running_activity",
        "check_experiment_status_activity",
    ]
    (admission_call,) = _inputs(history, "setup_experiment_activity")
    assert admission_call["admission_only"] is True
    assert _has_marker(history, NATIVE_ADMISSION_MARKER)
    replay = await _replay(wf.RerunCellsV2Workflow, history)
    assert replay.replay_failure is None


@workflow.defn(name="GraphExecutionWorkflow")
class _SucceedingGraphChild:
    """A graph child that completes normally."""

    @workflow.run
    async def run(self, input: GraphInput) -> ExecuteGraphOutput:
        return ExecuteGraphOutput(
            graph_execution_id=input.graph_execution_id,
            status="SUCCESS",
        )


@workflow.defn(name="ProcessAgentWorkflow")
class _AgentBeforeRowSettlement:
    """ProcessAgentWorkflow's dev command sequence before row settlement.

    Before agent row settlement, preparation returning non-READY returned
    FAILED without scheduling create_error_agent_cells_activity, uncaught row
    exceptions were swallowed by asyncio.gather(return_exceptions=True), and
    only a non-SUCCESS graph result scheduled create_error_agent_cells_activity.
    """

    @workflow.run
    async def run(self, input: ProcessAgentWorkflowInput) -> ProcessAgentWorkflowOutput:
        setup = await _step(
            "setup_agent_activity",
            SetupAgentInput(
                experiment_id=input.experiment_id,
                dataset_id=input.dataset_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                rerun_row_ids=input.rerun_row_ids,
                failed_only=input.failed_only,
            ),
            timeout=timedelta(minutes=5),
            policy=wf.SETUP_RETRY_POLICY,
        )
        if wf.get_result_field(setup, "status") == "FAILED":
            return ProcessAgentWorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="FAILED",
            )

        experiment_dataset_id = wf.get_result_field(setup, "experiment_dataset_id")
        graph_version_id = wf.get_result_field(setup, "graph_version_id")
        node_column_mapping = wf.get_result_field(setup, "node_column_mapping", {})
        row_ids = wf.get_result_field(setup, "row_ids", [])
        total_rows = len(row_ids)
        if total_rows == 0:
            return ProcessAgentWorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        completed_count = 0
        failed_count = 0
        batch_size = input.max_concurrent_rows
        for batch_start in range(0, total_rows, batch_size):
            batch_row_ids = row_ids[batch_start : batch_start + batch_size]
            tasks = [
                self._process_row(
                    row_id=row_id,
                    dataset_id=input.dataset_id,
                    experiment_id=input.experiment_id,
                    graph_version_id=graph_version_id,
                    node_column_mapping=node_column_mapping,
                    task_queue=input.task_queue,
                    experiment_agent_config_id=input.experiment_agent_config_id,
                )
                for row_id in batch_row_ids
            ]
            batch_results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in batch_results:
                if not isinstance(result, Exception) and result == "COMPLETED":
                    completed_count += 1
                else:
                    failed_count += 1

        for col_id in node_column_mapping.values():
            await _step(
                "check_column_status_activity",
                CheckStatusInput(entity_type="column", entity_id=str(col_id)),
                timeout=timedelta(minutes=5),
                policy=wf.STATUS_CHECK_RETRY_POLICY,
            )

        if experiment_dataset_id:
            await _step(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                ),
                timeout=timedelta(minutes=5),
                policy=wf.STATUS_CHECK_RETRY_POLICY,
            )

        return ProcessAgentWorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_agent_config_id=input.experiment_agent_config_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )

    async def _process_row(
        self,
        *,
        row_id: str,
        dataset_id: str,
        experiment_id: str,
        graph_version_id: str,
        node_column_mapping: dict[str, str],
        task_queue: str,
        experiment_agent_config_id: str,
    ) -> str:
        prep = await _step(
            "prepare_agent_row_activity",
            PrepareAgentRowInput(
                row_id=row_id,
                dataset_id=dataset_id,
                experiment_id=experiment_id,
                graph_version_id=graph_version_id,
            ),
            timeout=timedelta(minutes=5),
            policy=wf.SETUP_RETRY_POLICY,
        )
        if wf.get_result_field(prep, "status") != "READY":
            return "FAILED"

        node_sink_overrides = {
            node_id: [
                OutputSinkConfig(
                    name="cell",
                    config={
                        "dataset_id": dataset_id,
                        "column_id": col_id,
                        "row_id": row_id,
                        "experiment_id": experiment_id,
                    },
                )
            ]
            for node_id, col_id in node_column_mapping.items()
        }
        graph_result = await workflow.execute_child_workflow(
            "GraphExecutionWorkflow",
            GraphInput(
                graph_execution_id=wf.get_result_field(prep, "graph_execution_id"),
                graph_version_id=graph_version_id,
                input_payload=wf.get_result_field(prep, "input_payload"),
                task_queue=task_queue,
                node_sink_overrides=node_sink_overrides,
            ),
            id=(
                f"graph-exec-{experiment_id[:8]}-{row_id[:8]}-"
                f"{experiment_agent_config_id[:8]}"
            ),
            task_queue=task_queue,
        )
        if wf.get_result_field(graph_result, "status") != "SUCCESS":
            await _step(
                "create_error_agent_cells_activity",
                CreateErrorAgentCellsInput(
                    row_id=row_id,
                    dataset_id=dataset_id,
                    experiment_id=experiment_id,
                    node_column_mapping=node_column_mapping,
                    error_message=wf.get_result_field(
                        graph_result, "error", "Agent execution failed"
                    ),
                ),
                timeout=timedelta(minutes=2),
                policy=wf.SETUP_RETRY_POLICY,
            )
            return "FAILED"
        return "COMPLETED"


def _agent_activities(*, prep_failure: str) -> list[Callable[..., Awaitable[Any]]]:
    @activity.defn(name="prepare_agent_row_activity")
    async def prepare_agent_row(arg: dict[str, Any]) -> dict[str, Any]:
        row_id = arg["row_id"]
        if row_id == "row-1":
            if prep_failure == "raises":
                raise ApplicationError("prep failed", non_retryable=True)
            return {"status": "FAILED", "error": "prep failed"}
        return {
            "status": "READY",
            "graph_execution_id": f"ge-{row_id}",
            "input_payload": {"row": row_id},
        }

    return [
        _reply("bind_experiment_run_activity", status="OK"),
        _reply("persist_experiment_run_state_activity", status="OK"),
        _reply(
            "setup_agent_activity",
            status="READY",
            experiment_dataset_id="edt-agent-1",
            graph_version_id="gv-1",
            node_column_mapping={"node-1": "col-agent-1"},
            terminal_column_ids=["col-agent-1"],
            row_ids=["row-1", "row-2"],
        ),
        prepare_agent_row,
        _reply(
            "create_error_agent_cells_activity",
            status="SUCCESS",
            row_status="FAILED",
        ),
        _reply("check_column_status_activity", status="COMPLETED"),
        _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
    ]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("prep_failure", ["non_ready", "raises"])
async def test_agent_prep_failed_dev_history_replays(
    temporal_test_server_options: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    prep_failure: str,
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        _AgentBeforeRowSettlement,
        ProcessAgentWorkflowInput(
            experiment_id="exp-agent-dev",
            dataset_id="ds-1",
            experiment_agent_config_id="eac-1",
            task_queue=TASK_QUEUE,
        ),
        activities=_agent_activities(prep_failure=prep_failure),
        workflow_id=f"process-agent-dev-{prep_failure}",
        children=(_SucceedingGraphChild,),
    )

    assert result.completed_rows == 1
    assert result.failed_rows == 1
    assert result.status == "PARTIAL"
    assert "create_error_agent_cells_activity" not in _scheduled(history)
    assert _markers(history) == []

    replay = await _replay(wf.ProcessAgentWorkflow, history)
    assert replay.replay_failure is None
    with monkeypatch.context() as m:
        m.setattr(
            wf.workflow,
            "patched",
            lambda patch_id: patch_id == AGENT_ROW_SETTLEMENT_MARKER,
        )
        replay = await _replay(wf.ProcessAgentWorkflow, history)
        assert replay.replay_failure is not None
        assert "TMPRL1100" in str(replay.replay_failure)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("prep_failure", ["non_ready", "raises"])
async def test_agent_new_history_settles_prep_failure_and_replays(
    temporal_test_server_options: dict[str, str],
    prep_failure: str,
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.ProcessAgentWorkflow,
        ProcessAgentWorkflowInput(
            experiment_id="exp-agent-new",
            dataset_id="ds-1",
            experiment_agent_config_id="eac-1",
            task_queue=TASK_QUEUE,
        ),
        activities=_agent_activities(prep_failure=prep_failure),
        workflow_id=f"process-agent-new-{prep_failure}",
        children=(_SucceedingGraphChild,),
    )

    assert result.completed_rows == 1
    assert result.failed_rows == 1
    assert result.status == "PARTIAL"
    assert _scheduled(history).count("create_error_agent_cells_activity") == 1
    (settled_call,) = _inputs(history, "create_error_agent_cells_activity")
    assert settled_call["row_id"] == "row-1"
    assert settled_call["error_message"] == "Agent preparation or execution failed"
    assert _has_marker(history, AGENT_ROW_SETTLEMENT_MARKER)

    replay = await _replay(wf.ProcessAgentWorkflow, history)
    assert replay.replay_failure is None


MISSING_INPUT = "Required input 'question' not provided in input_payload"


@workflow.defn(name="GraphExecutionWorkflow")
class _GraphChildWithoutItsInput:
    """A graph child whose row has no column for a required input."""

    @workflow.run
    async def run(self, input: GraphInput) -> ExecuteGraphOutput:
        return ExecuteGraphOutput(
            graph_execution_id=input.graph_execution_id,
            status="FAILED",
            error=MISSING_INPUT,
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_agent_cells_say_which_input_is_missing(
    temporal_test_server_options: dict[str, str],
) -> None:
    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.ProcessAgentWorkflow,
        ProcessAgentWorkflowInput(
            experiment_id="exp-agent-input",
            dataset_id="ds-1",
            experiment_agent_config_id="eac-1",
            task_queue=TASK_QUEUE,
        ),
        activities=_agent_activities(prep_failure="non_ready"),
        workflow_id="process-agent-missing-input",
        children=(_GraphChildWithoutItsInput,),
    )

    assert result.failed_rows == 2
    messages = {
        call["row_id"]: call["error_message"]
        for call in _inputs(history, "create_error_agent_cells_activity")
    }
    assert messages == {
        "row-1": "Agent preparation or execution failed",
        "row-2": MISSING_INPUT,
    }

    replay = await _replay(wf.ProcessAgentWorkflow, history)
    assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prompt_v2_plan_bound_native_run_dispatches_all_rows_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    admitted_rows = ["row-a", "row-b"]
    native_context = _plan_native_runs()["epc-1"]
    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.ProcessPromptV2Workflow,
        ProcessPromptV2WorkflowInput(
            experiment_id="exp-native-prompt",
            dataset_id="ds-1",
            experiment_prompt_config_id="epc-1",
            max_concurrent_rows=2,
            task_queue=TASK_QUEUE,
            native_context=native_context,
            native_run_id="run-1",
            native_execution_id="exec-1",
        ),
        activities=[
            *_prompt_v2_activities(admitted_rows),
            _reply("bind_experiment_run_activity", status="BOUND"),
            _reply("persist_experiment_run_state_activity", status="OK"),
        ],
        workflow_id="prompt-v2-plan-bound-native-new",
    )

    assert result.status == "COMPLETED"
    assert result.total_rows == 2
    assert result.completed_rows == 2
    assert result.failed_rows == 0
    process_calls = _inputs(history, "process_row_activity")
    assert sorted(call["row_id"] for call in process_calls) == admitted_rows
    assert all(call["native_context"] == native_context for call in process_calls)
    assert _scheduled(history) == [
        "bind_experiment_run_activity",
        "setup_prompt_v2_activity",
        "process_row_activity",
        "process_row_activity",
        "check_column_status_activity",
        "check_experiment_dataset_status_activity",
        "persist_experiment_run_state_activity",
    ]
    replay = await _replay(wf.ProcessPromptV2Workflow, history)
    assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_cells_v2_plan_bound_prompt_dispatches_all_rows_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    admitted_rows = ["row-a", "row-b"]
    dispatched_rows: list[str] = []

    @activity.defn(name="process_row_activity")
    async def record_process_row(arg: dict[str, Any]) -> dict[str, Any]:
        dispatched_rows.append(arg["row_id"])
        return {
            "row_id": arg["row_id"],
            "column_id": arg["column_id"],
            "status": "COMPLETED",
        }

    result, history, _last_run = await _record(
        temporal_test_server_options,
        wf.RerunCellsV2Workflow,
        RerunCellsV2WorkflowInput(
            experiment_id="exp-rerun-native-prompt",
            dataset_id="ds-1",
            prompt_config_ids=["epc-1"],
            row_ids=admitted_rows,
            task_queue=TASK_QUEUE,
            native_runs=_plan_native_runs(),
        ),
        activities=[
            *_rerun_activities(),
            _setup("setup_prompt_v2_activity", admitted_rows),
            record_process_row,
            _reply("check_column_status_activity", status="COMPLETED"),
            _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
            _reply("bind_experiment_run_activity", status="BOUND"),
            _reply("persist_experiment_run_state_activity", status="OK"),
        ],
        workflow_id="rerun-cells-v2-plan-bound-prompt-new",
        children=(wf.ProcessPromptV2Workflow,),
    )

    assert result.status == "COMPLETED"
    assert result.total_rows_processed == 2
    assert result.failed_rows == 0
    assert sorted(dispatched_rows) == admitted_rows
    replay = await _replay(wf.RerunCellsV2Workflow, history)
    assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prompt_v2_plan_bound_native_run_pause_resume_and_cancel(
    temporal_test_server_options: dict[str, str],
) -> None:
    admitted_rows = ["row-a", "row-b"]
    native_context = _plan_native_runs()["epc-1"]

    async def _run_paused_scenario(*, resume: bool) -> tuple[list[str], list[str], Any]:
        dispatched_rows: list[str] = []
        persisted_phases: list[str] = []
        row_a_started = asyncio.Event()
        release_row_a = asyncio.Event()
        stopped_persisted = asyncio.Event()

        @activity.defn(name="process_row_activity")
        async def gated_process_row(arg: dict[str, Any]) -> dict[str, Any]:
            dispatched_rows.append(arg["row_id"])
            if arg["row_id"] == "row-a":
                row_a_started.set()
                await asyncio.wait_for(release_row_a.wait(), timeout=15)
            return {
                "row_id": arg["row_id"],
                "column_id": arg["column_id"],
                "status": "COMPLETED",
            }

        @activity.defn(name="persist_experiment_run_state_activity")
        async def record_persist_state(arg: dict[str, Any]) -> dict[str, Any]:
            persisted_phases.append(arg["phase"])
            if arg["phase"] == "STOPPED":
                stopped_persisted.set()
            return {"status": "OK"}

        activities: list[Callable[..., Awaitable[Any]]] = [
            _setup("setup_prompt_v2_activity", admitted_rows),
            gated_process_row,
            _reply("check_column_status_activity", status="COMPLETED"),
            _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
            _reply("bind_experiment_run_activity", status="BOUND"),
            record_persist_state,
        ]
        workflow_id = (
            "prompt-v2-native-pause-resume"
            if resume
            else "prompt-v2-native-pause-cancel"
        )
        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[wf.ProcessPromptV2Workflow],
                activities=activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                handle = await env.client.start_workflow(
                    wf.ProcessPromptV2Workflow.run,
                    ProcessPromptV2WorkflowInput(
                        experiment_id="exp-native-control",
                        dataset_id="ds-1",
                        experiment_prompt_config_id="epc-1",
                        max_concurrent_rows=1,
                        task_queue=TASK_QUEUE,
                        native_context=native_context,
                        native_run_id="run-1",
                        native_execution_id="exec-1",
                    ),
                    id=workflow_id,
                    task_queue=TASK_QUEUE,
                )
                await asyncio.wait_for(row_a_started.wait(), timeout=15)
                await handle.signal("set_run_stopped", True)
                release_row_a.set()
                await asyncio.wait_for(stopped_persisted.wait(), timeout=15)

                control_state: dict[str, Any] = {}
                for _ in range(40):
                    control_state = await handle.query("run_control")
                    if control_state.get("status") == "STOPPED":
                        break
                    await asyncio.sleep(0.05)
                assert control_state["status"] == "STOPPED"
                assert dispatched_rows == ["row-a"]

                if resume:
                    await handle.signal("set_run_stopped", False)
                    result = await asyncio.wait_for(handle.result(), timeout=30)
                    return dispatched_rows, persisted_phases, result

                await handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(handle.result(), timeout=30)
                return dispatched_rows, persisted_phases, None

    resumed_rows, resumed_phases, resumed_result = await _run_paused_scenario(
        resume=True
    )
    assert resumed_result.status == "COMPLETED"
    assert resumed_result.completed_rows == 2
    assert resumed_rows == admitted_rows
    assert resumed_phases == ["STOPPED", "RUNNING", "COMPLETED"]

    cancelled_rows, cancelled_phases, _ = await _run_paused_scenario(resume=False)
    assert cancelled_rows == ["row-a"]
    assert cancelled_phases == ["STOPPED"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_agent_batched_continue_as_new_history_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    setup_calls = 0

    @activity.defn(name="setup_agent_activity")
    async def setup_agent(_arg: dict[str, Any]) -> dict[str, Any]:
        nonlocal setup_calls
        setup_calls += 1
        return {
            "status": "READY",
            "experiment_dataset_id": "edt-agent-can-1",
            "graph_version_id": "gv-1",
            "node_column_mapping": {"node-1": "col-agent-1"},
            "terminal_column_ids": ["col-agent-1"],
            "row_ids": V2_ROWS,
        }

    @activity.defn(name="prepare_agent_row_activity")
    async def prepare_agent_row(arg: dict[str, Any]) -> dict[str, Any]:
        if arg["row_id"] == FAILED_ROW:
            return {"status": "FAILED", "error": "prep failed"}
        return {
            "status": "READY",
            "graph_execution_id": f"ge-{arg['row_id']}",
            "input_payload": {"row_id": arg["row_id"]},
        }

    activities: list[Callable[..., Awaitable[Any]]] = [
        _reply("bind_experiment_run_activity", status="OK"),
        _reply("persist_experiment_run_state_activity", status="OK"),
        setup_agent,
        prepare_agent_row,
        _reply(
            "create_error_agent_cells_activity",
            status="SUCCESS",
            row_status="FAILED",
        ),
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("create_error_eval_cells_activity", status="COMPLETED"),
        _reply("check_column_status_activity", status="COMPLETED"),
        _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
    ]

    result, first_history, last_history = await _record(
        temporal_test_server_options,
        wf.ProcessAgentWorkflow,
        ProcessAgentWorkflowInput(
            experiment_id="exp-agent-can",
            dataset_id="ds-1",
            experiment_agent_config_id="eac-1",
            eval_template_ids=["eval-a", "eval-b"],
            max_concurrent_rows=2,
            task_queue=TASK_QUEUE,
            continue_as_new_batch_threshold=1,
        ),
        activities=activities,
        workflow_id="process-agent-batched-can",
        children=(_SucceedingGraphChild,),
    )

    assert setup_calls == 1
    assert result.total_rows == 4
    assert result.completed_rows == 3
    assert result.failed_rows == 1
    assert result.status == "PARTIAL"
    assert any(e.event_type == CONTINUED for e in first_history.events)
    assert _has_marker(first_history, AGENT_ROW_BATCHING_MARKER)
    assert _has_marker(last_history, AGENT_ROW_BATCHING_MARKER)
    assert "setup_agent_activity" in _scheduled(first_history)
    assert "setup_agent_activity" not in _scheduled(last_history)

    eval_inputs_hop2 = _inputs(last_history, "process_batch_template_eval_activity")
    assert len(eval_inputs_hop2) == 2
    assert all(call["row_ids"] == ["row-2", "row-3"] for call in eval_inputs_hop2)

    for history in (first_history, last_history):
        replay = await _replay(wf.ProcessAgentWorkflow, history)
        assert replay.replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_experiment_v2_late_stop_during_final_batch_completes_and_allows_rerun(
    temporal_test_server_options: dict[str, str],
) -> None:
    """A stop signal arriving during the final batch must let the child and
    parent experiment workflows complete and close without waiting for resume,
    so an immediate re-run on the same experiment workflow ID succeeds."""
    admitted_rows = ["row-a", "row-b"]
    native_runs = _plan_native_runs()
    parent_workflow_id = "experiment-late-stop-rerun"
    bound_child: dict[str, str] = {}
    persisted_phases: list[str] = []
    dispatched_rows: list[str] = []
    row_b_started = asyncio.Event()
    release_row_b = asyncio.Event()
    gate_final_batch = True

    @activity.defn(name="bind_experiment_run_activity")
    async def record_bind(arg: dict[str, Any]) -> dict[str, Any]:
        bound_child["workflow_id"] = arg["workflow_id"]
        bound_child["workflow_run_id"] = arg["workflow_run_id"]
        return {"status": "BOUND"}

    @activity.defn(name="process_row_activity")
    async def gated_process_row(arg: dict[str, Any]) -> dict[str, Any]:
        dispatched_rows.append(arg["row_id"])
        if gate_final_batch and arg["row_id"] == "row-b":
            row_b_started.set()
            await asyncio.wait_for(release_row_b.wait(), timeout=15)
        return {
            "row_id": arg["row_id"],
            "column_id": arg["column_id"],
            "status": "COMPLETED",
        }

    @activity.defn(name="persist_experiment_run_state_activity")
    async def record_persist_state(arg: dict[str, Any]) -> dict[str, Any]:
        persisted_phases.append(arg["phase"])
        return {"status": "OK"}

    activities: list[Callable[..., Awaitable[Any]]] = [
        _cleanup(fails=False),
        _reply(
            "setup_experiment_activity",
            status="READY",
            dataset_id="ds-1",
            prompt_configs=["epc-1"],
            agent_configs=[],
            eval_template_ids=[],
            has_base_column=False,
        ),
        _reply("mark_experiment_running_activity", status="READY"),
        _reply(
            "analyze_dependencies_activity",
            independent_eval_ids=[],
            dependent_eval_ids=[],
        ),
        _reply("resolve_edt_columns_activity", edt_column_ids=[], row_ids=[]),
        _reply("run_base_evaluation_activity", status="COMPLETED"),
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("check_experiment_status_activity", status="COMPLETED"),
        _reply("stop_experiment_cleanup_activity", status="COMPLETED"),
        _reply("mark_experiment_failed_activity"),
        _setup("setup_prompt_v2_activity", admitted_rows),
        gated_process_row,
        _reply("create_error_eval_cells_activity", status="COMPLETED"),
        _reply("check_column_status_activity", status="COMPLETED"),
        _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
        record_bind,
        record_persist_state,
    ]

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[wf.RunExperimentV2Workflow, wf.ProcessPromptV2Workflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            first_handle = await env.client.start_workflow(
                wf.RunExperimentV2Workflow.run,
                RunExperimentInput(
                    experiment_id="exp-late-stop",
                    max_concurrent_rows=1,
                    task_queue=TASK_QUEUE,
                    native_runs=native_runs,
                ),
                id=parent_workflow_id,
                task_queue=TASK_QUEUE,
            )
            await asyncio.wait_for(row_b_started.wait(), timeout=15)
            child_handle = env.client.get_workflow_handle(
                bound_child["workflow_id"],
                run_id=bound_child["workflow_run_id"],
            )
            await child_handle.signal("set_run_stopped", True)
            release_row_b.set()

            first_result = await asyncio.wait_for(first_handle.result(), timeout=30)
            assert first_result.status == "COMPLETED"
            assert first_result.total_rows_processed == 2
            assert dispatched_rows == admitted_rows
            assert persisted_phases == ["COMPLETED"]

            child_history = await child_handle.fetch_history()
            assert _has_marker(child_history, COMPLETE_CONTROL_NO_LATE_STOP_MARKER)
            replay = await _replay(wf.ProcessPromptV2Workflow, child_history)
            assert replay.replay_failure is None

            # Because parent and child workflows closed cleanly, an immediate
            # re-run using the exact same parent workflow ID starts without
            # WorkflowAlreadyStartedError and finishes normally.
            gate_final_batch = False
            rerun_handle = await env.client.start_workflow(
                wf.RunExperimentV2Workflow.run,
                RunExperimentInput(
                    experiment_id="exp-late-stop",
                    max_concurrent_rows=1,
                    task_queue=TASK_QUEUE,
                    native_runs=native_runs,
                ),
                id=parent_workflow_id,
                task_queue=TASK_QUEUE,
            )
            rerun_result = await asyncio.wait_for(rerun_handle.result(), timeout=30)
            assert rerun_result.status == "COMPLETED"
            assert rerun_result.total_rows_processed == 2
            assert persisted_phases == ["COMPLETED", "COMPLETED"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_agent_late_stop_during_final_batch_completes_and_replays(
    temporal_test_server_options: dict[str, str],
) -> None:
    """A late stop during the final agent batch must skip the post-loop and
    complete_control pauses so ProcessAgentWorkflow finishes and replays."""
    persisted_phases: list[str] = []
    row_2_started = asyncio.Event()
    release_row_2 = asyncio.Event()

    @activity.defn(name="prepare_agent_row_activity")
    async def gated_prepare_agent(arg: dict[str, Any]) -> dict[str, Any]:
        row_id = arg["row_id"]
        if row_id == "row-2":
            row_2_started.set()
            await asyncio.wait_for(release_row_2.wait(), timeout=15)
        return {
            "status": "READY",
            "graph_execution_id": f"ge-{row_id}",
            "input_payload": {"row_id": row_id},
        }

    @activity.defn(name="persist_experiment_run_state_activity")
    async def record_persist_state(arg: dict[str, Any]) -> dict[str, Any]:
        persisted_phases.append(arg["phase"])
        return {"status": "OK"}

    activities: list[Callable[..., Awaitable[Any]]] = [
        _reply("bind_experiment_run_activity", status="OK"),
        record_persist_state,
        _reply(
            "setup_agent_activity",
            status="READY",
            experiment_dataset_id="edt-agent-late-stop",
            graph_version_id="gv-1",
            node_column_mapping={"node-1": "col-agent-1"},
            terminal_column_ids=["col-agent-1"],
            row_ids=["row-1", "row-2"],
        ),
        gated_prepare_agent,
        _reply("process_batch_template_eval_activity", status="COMPLETED"),
        _reply("create_error_eval_cells_activity", status="COMPLETED"),
        _reply("check_column_status_activity", status="COMPLETED"),
        _reply("check_experiment_dataset_status_activity", status="COMPLETED"),
    ]

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[wf.ProcessAgentWorkflow, _SucceedingGraphChild],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                wf.ProcessAgentWorkflow.run,
                ProcessAgentWorkflowInput(
                    experiment_id="exp-agent-late-stop",
                    dataset_id="ds-1",
                    experiment_agent_config_id="eac-1",
                    eval_template_ids=["eval-a"],
                    max_concurrent_rows=1,
                    task_queue=TASK_QUEUE,
                ),
                id="process-agent-late-stop",
                task_queue=TASK_QUEUE,
            )
            await asyncio.wait_for(row_2_started.wait(), timeout=15)
            await handle.signal("set_run_stopped", True)
            release_row_2.set()

            result = await asyncio.wait_for(handle.result(), timeout=30)
            assert result.status == "COMPLETED"
            assert result.completed_rows == 2
            assert result.failed_rows == 0
            assert persisted_phases == ["COMPLETED"]

            history = await handle.fetch_history()
            assert _has_marker(history, COMPLETE_CONTROL_NO_LATE_STOP_MARKER)
            replay = await _replay(wf.ProcessAgentWorkflow, history)
            assert replay.replay_failure is None
