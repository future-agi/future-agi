"""
Temporal workflows for experiment runner.

These workflows orchestrate the experiment execution process.

V1 flow (original Celery-compatible):
1. Setup experiment (load, set RUNNING, prepare eval columns)
2. Process prompts AND run base evaluations IN PARALLEL
3. Wait for all to complete
4. Check and update final experiment status

V2 flow (optimized dependency-aware eval execution):
1. Setup experiment (load EPC/EAC records, set RUNNING)
2. Analyze eval dependencies → split into independent vs dependent
3. Start in parallel:
   a. Independent evals (don't reference 'output')
   b. ProcessPromptV2Workflow per EPC — runs dependent evals per-row immediately
   c. ProcessAgentWorkflow per EAC — same pattern
4. Wait for all to complete
5. Check final experiment status

Note: Activity results are deserialized as dicts by Temporal, so we access
results using dict keys (e.g., result["status"]) rather than attributes.

IMPORTANT: Do NOT use workflow.logger in workflows - it uses Python's stdlib
logging which acquires locks and causes deadlocks. Logging should be done
in activities instead.
"""

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, TemporalError
from temporalio.exceptions import CancelledError as TemporalCancelledError


def _is_cancellation_error(exc: BaseException) -> bool:
    """Return True if workflow cancellation was requested or the exception chain
    contains a cancellation error (including wrapped ActivityError/ChildWorkflowError)."""
    is_cancel_requested = getattr(workflow, "is_cancel_requested", None)
    if callable(is_cancel_requested):
        try:
            if is_cancel_requested():
                return True
        except RuntimeError:
            # Outside an active Temporal workflow event loop (e.g. unit tests).
            pass
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (asyncio.CancelledError, TemporalCancelledError)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def _run_stop_experiment_cleanup(experiment_id: str) -> None:
    """Best-effort shielded stop cleanup so a cancelled experiment never stays running."""
    try:
        await asyncio.shield(
            workflow.execute_activity(
                "stop_experiment_cleanup_activity",
                StopExperimentCleanupInput(experiment_id=experiment_id),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=SETUP_RETRY_POLICY,
            )
        )
    except Exception as cleanup_error:  # noqa: BLE001 - best-effort cancellation cleanup
        workflow.logger.warning(
            "stop_experiment_cleanup_failed",
            extra={
                "experiment_id": experiment_id,
                "error_type": type(cleanup_error).__name__,
            },
        )


# Import types from separate module (no Django imports, safe for sandbox)
with workflow.unsafe.imports_passed_through():
    from tfc.temporal.agent_playground.types import ExecuteGraphInput as GraphInput
    from tfc.temporal.agent_playground.types import (
        OutputSinkConfig,
    )
    from tfc.temporal.experiments.types import (  # V2 types; Rerun cells types; Stop experiment types; Error eval cells types; Error agent cells types
        AnalyzeDependenciesInput,
        CheckStatusInput,
        CleanupRunningCellsInput,
        CreateErrorAgentCellsInput,
        CreateErrorEvalCellsInput,
        GetEvalTemplatesInput,
        HttpRowInput,
        HttpSourceInput,
        HttpSourceWorkflowInput,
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
        ResolveEdtColumnsExcludingInput,
        ResolveEdtColumnsInput,
        RunEvaluationInput,
        RunExperimentInput,
        RunExperimentOutput,
        SetupAgentInput,
        SetupExperimentInput,
        SetupPromptV2Input,
        StartWaitingRerunInput,
        StopExperimentCleanupInput,
        WaitThenRerunInput,
    )


class ControlledRun:
    def __init__(self):
        self._control_enabled = False
        self._control_stopped = False
        self._control_drained = False
        self._control_finished = False
        self._control_identity = {}

    @workflow.signal(name="set_run_stopped")
    def set_run_stopped(self, stopped: bool):
        if self._control_enabled and not self._control_finished:
            self._control_stopped = stopped
            if not stopped:
                self._control_drained = False

    @workflow.query(name="run_control")
    def run_control(self) -> dict:
        if not self._control_enabled:
            status = "UNAVAILABLE"
        elif self._control_finished:
            status = "COMPLETED"
        elif self._control_stopped:
            status = "STOPPED" if self._control_drained else "STOPPING"
        else:
            status = "RUNNING"
        return {**self._control_identity, "status": status}

    async def bind_control(self, experiment_id: str, config_id: str, kind: str):
        # Old histories continue without introducing non-deterministic commands.
        if not workflow.patched("cooperative-run-control-v1"):
            return
        self._control_enabled = True
        info = workflow.info()
        self._control_identity = {
            "experiment_id": experiment_id,
            "config_id": config_id,
            "kind": kind,
            "workflow_id": info.workflow_id,
            "workflow_run_id": info.run_id,
        }
        await workflow.execute_activity(
            "bind_experiment_run_activity",
            self._control_identity,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def control_checkpoint(self, pending=()):
        if not self._control_stopped:
            return
        # Never report STOPPED while a prompt, graph sink or eval can still write.
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        while self._control_stopped:
            await self.persist_control("STOPPED")
            if self._control_stopped:
                self._control_drained = True
                await workflow.wait_condition(lambda: not self._control_stopped)
            self._control_drained = False
            await self.persist_control("RUNNING")

    async def persist_control(self, phase):
        if self._control_enabled:
            await workflow.execute_activity(
                "persist_experiment_run_state_activity",
                {**self._control_identity, "phase": phase},
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

    def _should_pause_on_late_stop(self) -> bool:
        """Return True only when replaying a pre-patch history that paused on
        a late stop signal after all work had already finished."""
        if not self._control_stopped:
            return False
        return workflow.in_workflow() and not workflow.patched(
            _COMPLETE_CONTROL_NO_LATE_STOP_PATCH
        )

    async def post_loop_control_checkpoint(self, pending=()):
        """Honor legacy post-loop pauses during replay only; new runs finish
        rather than blocking forever once all rows have completed."""
        if self._should_pause_on_late_stop():
            await self.control_checkpoint(pending)

    async def complete_control(self):
        if self._should_pause_on_late_stop():
            await self.control_checkpoint()
        self._control_stopped = False
        self._control_drained = False
        self._control_finished = True
        await self.persist_control("COMPLETED")


# =============================================================================
# Retry Policies
# =============================================================================

# Retry policy for setup activities (fast, few retries)
SETUP_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=10),
    maximum_attempts=3,
    backoff_coefficient=2.0,
)

# Retry policy for row processing (longer, more retries for LLM calls)
ROW_PROCESSING_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=3,
    backoff_coefficient=2.0,
    # Don't retry validation errors. A catalog miss and a missing provider key
    # are ValueError subclasses; the names match exactly.
    non_retryable_error_types=[
        "ValueError",
        "JudgeTemplateRenderError",
        "ModelNotInCatalog",
        "MissingProviderKeyError",
    ],
)

# Retry policy for status checks (quick retries)
STATUS_CHECK_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=5),
    maximum_attempts=5,
    backoff_coefficient=1.5,
)


# =============================================================================
# Helper functions
# =============================================================================


def _resolve_native_run_for_config(
    native_runs: dict | None, config_id: str
) -> tuple[str | None, str | None]:
    """Extract exact admitted (run_id, execution_id) for one prompt config id."""
    if not isinstance(native_runs, dict) or not config_id:
        return None, None
    key = str(config_id)
    context = native_runs.get(key)
    if not isinstance(context, dict):
        matches = [
            ctx
            for ctx in native_runs.values()
            if isinstance(ctx, dict) and str(ctx.get("config_id") or "") == key
        ]
        context = matches[0] if len(matches) == 1 else None
    if not isinstance(context, dict):
        return None, None
    raw_run_id = context.get("run_id")
    raw_exec_id = context.get("execution_id")
    run_id = str(raw_run_id).strip() if raw_run_id else None
    exec_id = str(raw_exec_id).strip() if raw_exec_id else None
    return (run_id or None), (exec_id or None)


def _is_plan_bound_native_context(context: object) -> bool:
    """Return True when a native_runs entry carries a committed execution plan."""
    return isinstance(context, dict) and bool(context.get("plan_id"))


def _extract_plan_native_runs(native_runs: dict | None) -> dict[str, dict]:
    """Return only full plan-bound native execution contexts from native_runs."""
    if not isinstance(native_runs, dict):
        return {}
    return {
        str(k): v for k, v in native_runs.items() if _is_plan_bound_native_context(v)
    }


def _active_plan_native_runs(native_runs: dict | None) -> dict[str, dict]:
    """Return plan-bound native contexts only when the admission patch is active."""
    plan_native_runs = _extract_plan_native_runs(native_runs)
    if not plan_native_runs:
        return {}
    if workflow.in_workflow() and not workflow.patched(_NATIVE_ADMISSION_ACK_PATCH):
        return {}
    return plan_native_runs


def _safe_workflow_id() -> str | None:
    """Return current Temporal workflow_id when available, else None outside runtime."""
    try:
        return workflow.info().workflow_id
    except TemporalError:
        return None


DEFAULT_EXPERIMENT_CONTINUE_AS_NEW_BATCHES = 50
MAX_PENDING_EVAL_ACTIVITIES = 100

# Row batching changed the commands ProcessPromptWorkflow and
# ProcessPromptV2Workflow schedule: a run continues as new every few batches and
# the continued run skips setup, and the V2 run starts one eval activity per
# template per batch (not per row) and drains them before a continue-as-new or
# at MAX_PENDING_EVAL_ACTIVITIES. Each run picks its path once, before its first
# command, and workflow.patched memoizes the answer for the run. A history
# recorded without the marker replays on the code it was recorded with, run as
# it was (setup, every row, per-row evals, no continue-as-new), even when an
# older worker took a continued run and ignored its continuation fields. A run
# open when this ships keeps that path until it ends; runs started after it,
# and the runs they continue into, take the new one. Keep the old path until no
# history without the marker can still be replayed.
_ROW_BATCHING_PATCH = "experiment-row-batching-v1"
# RunExperimentV2Workflow now cleans up RUNNING cells after a child workflow
# failed, before its final status check, where a history recorded before has the
# status check. The marker is recorded only with the cleanup it gates.
_CHILD_FAILURE_CLEANUP_PATCH = "experiment-child-failure-cleanup-v1"
# Plan-bound native runs (RunExperimentV2Workflow and RerunCellsV2Workflow)
# now wait for a committed admission acknowledgement before cleanup/setup and
# take the plan-bound eval-only/target-check/output-filter path. Pre-patch
# histories can already carry plan_id in input.native_runs, so replaying
# them without this marker preserves their recorded command sequence.
_NATIVE_ADMISSION_ACK_PATCH = "native-admission-ack-v1"
# ProcessAgentWorkflow now settles preparation failures and exceptions via
# create_error_agent_cells_activity and fails the batch if settlement does not
# finish. Pre-patch dev histories do not schedule that activity on preparation
# failures or raise on uncaught row exceptions, so replaying them without this
# marker preserves their recorded command sequence.
_AGENT_ROW_SETTLEMENT_PATCH = "agent-row-settlement-v1"
# ProcessAgentWorkflow now batches dependent evals per batch, caps/drains
# pending eval handles at MAX_PENDING_EVAL_ACTIVITIES, and continues as new
# across batch hops (skipping setup on continued runs). Checked before the
# first command so pre-patch histories replay on the legacy path unchanged.
_AGENT_ROW_BATCHING_PATCH = "agent-experiment-row-batching-v1"
# A late stop signal arriving during the final batch (or after all rows are
# already done) must not block completion waiting forever for a resume signal
# that can never arrive once the run is completed. Pre-patch histories that
# paused at post-loop or complete_control replay on the old path when this
# marker is absent.
_COMPLETE_CONTROL_NO_LATE_STOP_PATCH = "complete-control-no-late-stop-v1"


def _should_continue_as_new(batches: int, threshold: int | None) -> bool:
    """Return True when Temporal suggests continue-as-new or batch cap is reached."""
    if workflow.info().is_continue_as_new_suggested():
        return True
    return threshold is not None and threshold > 0 and batches >= threshold


def get_result_field(result, field: str, default=None):
    """Get a field from an activity result, handling both dict and dataclass."""
    if isinstance(result, dict):
        return result.get(field, default)
    return getattr(result, field, default)


def get_model_name(model: Any) -> str:
    """Extract model name from model specification (can be str or dict)."""
    if isinstance(model, str):
        return model
    if isinstance(model, dict):
        return model.get("name", str(model))
    return str(model)


def rerun_config_ids_of_mixed_save(
    *,
    is_selective,
    configs_being_rerun,
    rerun_eval_template_ids,
    prompt_config_ids,
    agent_config_ids,
):
    """The re-run prompts and agents of a save that also edits evaluations.

    Saving an evaluation clears its cells on every variant, but only the
    re-run variants score them again in their own runs. The other variants
    get the eval-only batches of an evaluation-only save; these ids are left
    out of them. None when the save is not such a mixed save.
    """
    if not (is_selective and configs_being_rerun and rerun_eval_template_ids):
        return None
    return sorted({*prompt_config_ids, *agent_config_ids})


#: The activity that resolves the output columns of the variants a mixed save
#: does not re-run. A name of its own, so a worker that predates the
#: exclusion never runs it (it would return the re-run variants too).
RESOLVE_UNCHANGED_VARIANTS_ACTIVITY = "resolve_edt_columns_excluding_activity"


def unchanged_variants_columns_call(experiment_id, exclude_config_ids):
    """(activity name, input) the mixed-save step resolves its columns with."""
    return (
        RESOLVE_UNCHANGED_VARIANTS_ACTIVITY,
        ResolveEdtColumnsExcludingInput(
            experiment_id=experiment_id,
            exclude_config_ids=exclude_config_ids,
        ),
    )


def eval_only_batches(*, is_selective, rerun_eval_template_ids, edt_column_ids):
    """(output column, evaluation) pairs scored with eval-only batches."""
    if not (is_selective and rerun_eval_template_ids):
        return []
    return [
        (column_id, eval_template_id)
        for column_id in edt_column_ids
        for eval_template_id in rerun_eval_template_ids
    ]


# =============================================================================
# Workflows
# =============================================================================


@workflow.defn
class ProcessPromptWorkflow:
    """
    Child workflow to process a single prompt configuration.

    Handles:
    - Creating column and cells via process_prompt_activity
    - Processing all rows with controlled concurrency
    - Reporting completion status
    """

    @workflow.run
    async def run(
        self, input: ProcessPromptWorkflowInput
    ) -> ProcessPromptWorkflowOutput:
        # Before the first command, so the whole run takes one path: a
        # continued run's first divergent command is the setup it skips.
        if workflow.patched(_ROW_BATCHING_PATCH):
            return await self._run_batched(input)
        else:
            return await self._run_before_batching(input)

    async def _run_batched(
        self, input: ProcessPromptWorkflowInput
    ) -> ProcessPromptWorkflowOutput:
        # NOTE: Do NOT use workflow.logger - it causes deadlocks due to stdlib logging locks
        model_name = get_model_name(input.model)

        if input.column_id is not None and input.row_ids is not None:
            column_id = input.column_id
            experiment_dataset_id = input.experiment_dataset_id
            row_ids = list(input.row_ids)
            messages = list(input.messages or [])
            actual_model_name = input.model_name or model_name
            model_config = dict(input.model_config or {})
            output_format = input.output_format
            run_prompt_config = input.run_prompt_config
        else:
            # Step 1: Setup column and get row IDs
            prompt_result = await workflow.execute_activity(
                "process_prompt_activity",
                ProcessPromptInput(
                    experiment_id=input.experiment_id,
                    dataset_id=input.dataset_id,
                    prompt_config=input.prompt_config,
                    model=input.model,  # Pass as-is (can be str or dict)
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=SETUP_RETRY_POLICY,
            )

            # Access result as dict (Temporal deserializes as dict)
            if get_result_field(prompt_result, "status") == "FAILED":
                return ProcessPromptWorkflowOutput(
                    experiment_id=input.experiment_id,
                    column_id=get_result_field(prompt_result, "column_id", ""),
                    total_rows=0,
                    completed_rows=0,
                    failed_rows=0,
                    status="FAILED",
                )

            column_id = get_result_field(prompt_result, "column_id")
            experiment_dataset_id = get_result_field(
                prompt_result, "experiment_dataset_id"
            )
            row_ids = get_result_field(prompt_result, "row_ids", [])

            # Get processing parameters from activity result
            messages = get_result_field(prompt_result, "messages", [])
            actual_model_name = get_result_field(
                prompt_result, "model_name", model_name
            )
            model_config = get_result_field(prompt_result, "model_config", {})
            output_format = get_result_field(prompt_result, "output_format")
            run_prompt_config = get_result_field(prompt_result, "run_prompt_config")

        total_rows = len(row_ids)

        if total_rows == 0:
            return ProcessPromptWorkflowOutput(
                experiment_id=input.experiment_id,
                column_id=column_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        # Step 2a: Process all rows first (without evals)
        # Process in batches and continue-as-new periodically so history stays bounded.
        completed_count = input.completed_count
        failed_count = input.failed_count
        completed_row_ids = list(input.completed_row_ids or [])

        batch_size = max(1, input.max_concurrent_rows)
        batches_in_run = 0
        can_threshold = (
            input.continue_as_new_batch_threshold
            if input.continue_as_new_batch_threshold is not None
            else DEFAULT_EXPERIMENT_CONTINUE_AS_NEW_BATCHES
        )

        for batch_start in range(input.row_offset, total_rows, batch_size):
            batch_end = min(batch_start + batch_size, total_rows)
            batch_row_ids = row_ids[batch_start:batch_end]
            # Create activity tasks for this batch only
            batch_tasks = []
            for row_id in batch_row_ids:
                batch_tasks.append(
                    workflow.execute_activity(
                        "process_row_activity",
                        ProcessRowInput(
                            row_id=row_id,
                            column_id=column_id,
                            dataset_id=input.dataset_id,
                            experiment_id=input.experiment_id,
                            messages=messages,
                            model=actual_model_name,
                            model_config=model_config,
                            output_format=output_format,
                            run_prompt_config=run_prompt_config,
                        ),
                        start_to_close_timeout=timedelta(hours=12),
                        heartbeat_timeout=timedelta(minutes=5),
                        retry_policy=ROW_PROCESSING_RETRY_POLICY,
                    )
                )

            # Process batch concurrently
            batch_results = await asyncio.gather(*batch_tasks, return_exceptions=True)

            # Collect results from this batch
            for row_id, result in zip(batch_row_ids, batch_results, strict=False):
                if isinstance(result, Exception):
                    failed_count += 1
                else:
                    status = get_result_field(result, "status")
                    if status == "COMPLETED":
                        completed_count += 1
                        completed_row_ids.append(row_id)
                    else:
                        failed_count += 1

            batches_in_run += 1
            if batch_end < total_rows and _should_continue_as_new(
                batches_in_run, can_threshold
            ):
                workflow.continue_as_new(
                    ProcessPromptWorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=input.dataset_id,
                        prompt_config=input.prompt_config,
                        model=input.model,
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                        row_offset=batch_end,
                        column_id=column_id,
                        experiment_dataset_id=experiment_dataset_id,
                        row_ids=row_ids,
                        messages=messages,
                        model_name=actual_model_name,
                        model_config=model_config,
                        output_format=output_format,
                        run_prompt_config=run_prompt_config,
                        completed_count=completed_count,
                        failed_count=failed_count,
                        completed_row_ids=completed_row_ids,
                        continue_as_new_batch_threshold=input.continue_as_new_batch_threshold,
                    )
                )

        # NOTE: Do NOT check column status here!
        # Evaluations still need to run. If we check column status now,
        # the result column will be marked COMPLETED (all cells are PASS/ERROR),
        # which cascades to mark experiment_dataset and experiment as COMPLETED
        # BEFORE evaluations finish.

        # Step 2b: Get eval template IDs
        eval_template_ids = []
        if completed_row_ids:
            eval_templates_result = await workflow.execute_activity(
                "get_eval_templates_activity",
                GetEvalTemplatesInput(
                    column_id=column_id,
                    experiment_id=input.experiment_id,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=SETUP_RETRY_POLICY,
            )
            eval_template_ids = get_result_field(
                eval_templates_result, "eval_template_ids", []
            )

        # Step 2c: Process evals in batches of 10 rows
        if completed_row_ids and eval_template_ids:
            batch_size = 10
            for i in range(0, len(completed_row_ids), batch_size):
                batch_row_ids = completed_row_ids[i : i + batch_size]
                # Create activity tasks for each template (all process same batch)
                template_tasks = []
                for eval_template_id in eval_template_ids:
                    template_tasks.append(
                        workflow.execute_activity(
                            "process_batch_template_eval_activity",
                            ProcessBatchEvalInput(
                                row_ids=batch_row_ids,
                                column_id=column_id,
                                dataset_id=input.dataset_id,
                                experiment_id=input.experiment_id,
                                eval_template_id=eval_template_id,
                            ),
                            start_to_close_timeout=timedelta(hours=12),
                            heartbeat_timeout=timedelta(minutes=5),
                            retry_policy=ROW_PROCESSING_RETRY_POLICY,
                        )
                    )

                # Process all templates for this batch in parallel
                await asyncio.gather(*template_tasks, return_exceptions=True)

        # Step 2d: Update column and experiment_dataset status AFTER all evals complete
        # This must happen outside the eval_template_ids block to handle both cases:
        # - With evals: status is checked after all eval batches finish
        # - Without evals: status is checked after all rows finish
        await workflow.execute_activity(
            "check_column_status_activity",
            CheckStatusInput(entity_type="column", entity_id=column_id),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=STATUS_CHECK_RETRY_POLICY,
        )

        # Update experiment_dataset status to trigger cascade to experiment
        if experiment_dataset_id:
            await workflow.execute_activity(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        return ProcessPromptWorkflowOutput(
            experiment_id=input.experiment_id,
            column_id=column_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )

    async def _run_before_batching(
        self, input: ProcessPromptWorkflowInput
    ) -> ProcessPromptWorkflowOutput:
        """The run as it was before row batching, for histories without the
        marker: setup, every row, no continue-as-new. Frozen; do not edit."""
        # NOTE: Do NOT use workflow.logger - it causes deadlocks due to stdlib logging locks
        model_name = get_model_name(input.model)

        # Step 1: Setup column and get row IDs
        prompt_result = await workflow.execute_activity(
            "process_prompt_activity",
            ProcessPromptInput(
                experiment_id=input.experiment_id,
                dataset_id=input.dataset_id,
                prompt_config=input.prompt_config,
                model=input.model,  # Pass as-is (can be str or dict)
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=SETUP_RETRY_POLICY,
        )

        # Access result as dict (Temporal deserializes as dict)
        if get_result_field(prompt_result, "status") == "FAILED":
            return ProcessPromptWorkflowOutput(
                experiment_id=input.experiment_id,
                column_id=get_result_field(prompt_result, "column_id", ""),
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="FAILED",
            )

        column_id = get_result_field(prompt_result, "column_id")
        experiment_dataset_id = get_result_field(prompt_result, "experiment_dataset_id")
        row_ids = get_result_field(prompt_result, "row_ids", [])
        total_rows = len(row_ids)

        # Get processing parameters from activity result
        messages = get_result_field(prompt_result, "messages", [])
        actual_model_name = get_result_field(prompt_result, "model_name", model_name)
        model_config = get_result_field(prompt_result, "model_config", {})
        output_format = get_result_field(prompt_result, "output_format")
        run_prompt_config = get_result_field(prompt_result, "run_prompt_config")

        if total_rows == 0:
            return ProcessPromptWorkflowOutput(
                experiment_id=input.experiment_id,
                column_id=column_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        # Step 2a: Process all rows first (without evals)
        # Process in batches to avoid deadlock from creating too many coroutines at once
        completed_count = 0
        failed_count = 0
        completed_row_ids = []

        batch_size = input.max_concurrent_rows  # Process this many rows concurrently

        for batch_start in range(0, total_rows, batch_size):
            batch_end = min(batch_start + batch_size, total_rows)
            batch_row_ids = row_ids[batch_start:batch_end]
            # Create activity tasks for this batch only
            batch_tasks = []
            for row_id in batch_row_ids:
                batch_tasks.append(
                    workflow.execute_activity(
                        "process_row_activity",
                        ProcessRowInput(
                            row_id=row_id,
                            column_id=column_id,
                            dataset_id=input.dataset_id,
                            experiment_id=input.experiment_id,
                            messages=messages,
                            model=actual_model_name,
                            model_config=model_config,
                            output_format=output_format,
                            run_prompt_config=run_prompt_config,
                        ),
                        start_to_close_timeout=timedelta(hours=12),
                        heartbeat_timeout=timedelta(minutes=5),
                        retry_policy=ROW_PROCESSING_RETRY_POLICY,
                    )
                )

            # Process batch concurrently
            batch_results = await asyncio.gather(*batch_tasks, return_exceptions=True)

            # Collect results from this batch
            for row_id, result in zip(batch_row_ids, batch_results):  # noqa: B905
                if isinstance(result, Exception):
                    failed_count += 1
                else:
                    status = get_result_field(result, "status")
                    if status == "COMPLETED":
                        completed_count += 1
                        completed_row_ids.append(row_id)
                    else:
                        failed_count += 1

        # NOTE: Do NOT check column status here!
        # Evaluations still need to run. If we check column status now,
        # the result column will be marked COMPLETED (all cells are PASS/ERROR),
        # which cascades to mark experiment_dataset and experiment as COMPLETED
        # BEFORE evaluations finish.

        # Step 2b: Get eval template IDs
        eval_template_ids = []
        if completed_row_ids:
            eval_templates_result = await workflow.execute_activity(
                "get_eval_templates_activity",
                GetEvalTemplatesInput(
                    column_id=column_id,
                    experiment_id=input.experiment_id,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=SETUP_RETRY_POLICY,
            )
            eval_template_ids = get_result_field(
                eval_templates_result, "eval_template_ids", []
            )

        # Step 2c: Process evals in batches of 10 rows
        if completed_row_ids and eval_template_ids:
            batch_size = 10
            for i in range(0, len(completed_row_ids), batch_size):
                batch_row_ids = completed_row_ids[i : i + batch_size]
                # Create activity tasks for each template (all process same batch)
                template_tasks = []
                for eval_template_id in eval_template_ids:
                    template_tasks.append(
                        workflow.execute_activity(
                            "process_batch_template_eval_activity",
                            ProcessBatchEvalInput(
                                row_ids=batch_row_ids,
                                column_id=column_id,
                                dataset_id=input.dataset_id,
                                experiment_id=input.experiment_id,
                                eval_template_id=eval_template_id,
                            ),
                            start_to_close_timeout=timedelta(hours=12),
                            heartbeat_timeout=timedelta(minutes=5),
                            retry_policy=ROW_PROCESSING_RETRY_POLICY,
                        )
                    )

                # Process all templates for this batch in parallel
                await asyncio.gather(*template_tasks, return_exceptions=True)

        # Step 2d: Update column and experiment_dataset status AFTER all evals complete
        # This must happen outside the eval_template_ids block to handle both cases:
        # - With evals: status is checked after all eval batches finish
        # - Without evals: status is checked after all rows finish
        await workflow.execute_activity(
            "check_column_status_activity",
            CheckStatusInput(entity_type="column", entity_id=column_id),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=STATUS_CHECK_RETRY_POLICY,
        )

        # Update experiment_dataset status to trigger cascade to experiment
        if experiment_dataset_id:
            await workflow.execute_activity(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        return ProcessPromptWorkflowOutput(
            experiment_id=input.experiment_id,
            column_id=column_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )


@workflow.defn
class RunExperimentWorkflow:
    """
    Main workflow to run an experiment.

    Orchestrates (matching original Celery flow):
    1. Setup experiment (load, set status to RUNNING, prepare eval columns)
    2. Process each prompt_config x model combination (child workflows) IN PARALLEL with
    3. Run base column evaluations IN PARALLEL
    4. Wait for all to complete
    5. Check and update final experiment status
    """

    @workflow.run
    async def run(self, input: RunExperimentInput) -> RunExperimentOutput:
        # NOTE: Do NOT use workflow.logger - it causes deadlocks due to stdlib logging locks

        total_rows_processed = 0
        total_failed_rows = 0

        try:
            # Step 0: Cleanup any stale running cells from previous terminated/failed runs
            # This ensures a clean slate before starting the experiment
            try:
                await workflow.execute_activity(
                    "cleanup_running_cells_activity",
                    CleanupRunningCellsInput(experiment_id=input.experiment_id),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            except Exception:
                pass  # Continue even if cleanup fails

            # Step 1: Setup experiment
            setup_result = await workflow.execute_activity(
                "setup_experiment_activity",
                SetupExperimentInput(experiment_id=input.experiment_id),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=SETUP_RETRY_POLICY,
            )

            # Access result as dict (Temporal deserializes as dict)
            if get_result_field(setup_result, "status") != "READY":
                raise Exception(
                    f"Failed to setup experiment: {get_result_field(setup_result, 'status')}"
                )

            prompt_configs = get_result_field(setup_result, "prompt_configs", [])
            eval_template_ids = get_result_field(setup_result, "eval_template_ids", [])
            dataset_id = get_result_field(setup_result, "dataset_id")

            # Step 2 & 3: Launch prompt processing AND base evaluations IN PARALLEL
            # This matches the original Celery behavior
            _all_tasks: list[Any] = []

            # Step 2: Start child workflows for each prompt_config x model combination
            child_workflow_handles = []
            for prompt_idx, prompt_config in enumerate(prompt_configs):
                _prompt_name = prompt_config.get("name", f"prompt-{prompt_idx}")
                models = prompt_config.get("model", [])

                for model_idx, model in enumerate(models):
                    model_name = get_model_name(model)

                    # Sanitize model name for workflow ID (remove special chars)
                    safe_model_name = "".join(
                        c if c.isalnum() or c in "-_" else "-" for c in model_name[:30]
                    )
                    workflow_id = (
                        f"process-prompt-{input.experiment_id}-"
                        f"{prompt_idx}-{model_idx}-{safe_model_name}"
                    )

                    handle = await workflow.start_child_workflow(
                        ProcessPromptWorkflow.run,
                        ProcessPromptWorkflowInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            prompt_config=prompt_config,
                            model=model,  # Pass as-is (can be str or dict)
                            max_concurrent_rows=input.max_concurrent_rows,
                            task_queue=input.task_queue,
                        ),
                        id=workflow_id,
                        task_queue=input.task_queue,
                    )
                    child_workflow_handles.append(handle)

            # Step 3: Start base column evaluations IN PARALLEL with prompt processing
            eval_tasks = []
            for eval_template_id in eval_template_ids:
                eval_tasks.append(
                    workflow.execute_activity(
                        "run_base_evaluation_activity",
                        RunEvaluationInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            eval_template_id=eval_template_id,
                        ),
                        start_to_close_timeout=timedelta(hours=12),
                        heartbeat_timeout=timedelta(minutes=5),
                        retry_policy=ROW_PROCESSING_RETRY_POLICY,
                    )
                )

            # Wait for all child workflows AND evaluations to complete
            # First, gather all child workflow results
            prompt_results = []
            for handle in child_workflow_handles:
                try:
                    result = await handle
                    prompt_results.append(result)
                    total_rows_processed += get_result_field(
                        result, "completed_rows", 0
                    )
                    total_failed_rows += get_result_field(result, "failed_rows", 0)
                except Exception:
                    total_failed_rows += 1

            # Wait for base evaluations to complete (they run in parallel)
            if eval_tasks:
                await asyncio.gather(*eval_tasks, return_exceptions=True)

            # Step 4: Check and update experiment status
            status_result = await workflow.execute_activity(
                "check_experiment_status_activity",
                CheckStatusInput(
                    entity_type="experiment",
                    entity_id=input.experiment_id,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

            final_status = get_result_field(status_result, "status", "UNKNOWN")

            return RunExperimentOutput(
                experiment_id=input.experiment_id,
                status=final_status,
                total_rows_processed=total_rows_processed,
                failed_rows=total_failed_rows,
            )

        except Exception:
            # Cleanup: Mark any remaining running cells as error
            try:
                await workflow.execute_activity(
                    "cleanup_running_cells_activity",
                    CleanupRunningCellsInput(experiment_id=input.experiment_id),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            except Exception:
                pass

            # Mark experiment as failed in database
            try:
                await workflow.execute_activity(
                    "mark_experiment_failed_activity",
                    input.experiment_id,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            except Exception:
                pass

            # Re-raise to mark workflow as Failed in Temporal UI
            raise


# =============================================================================
# V2 Workflows (dependency-aware, per-row eval execution)
# =============================================================================


@workflow.defn
class ProcessPromptV2Workflow(ControlledRun):
    """
    V2 child workflow to process a single ExperimentPromptConfig.

    Optimized flow with decoupled eval execution:
    1. Setup column + cells via setup_prompt_v2_activity
    2. Process rows in batches — only prompts gate batch progression
       Evals fire off in background as soon as each row's prompt completes
    3. Await all eval tasks, then check column/EDT status
    """

    @workflow.run
    async def run(
        self, input: ProcessPromptV2WorkflowInput
    ) -> ProcessPromptV2WorkflowOutput:
        # Before the first command, so the whole run takes one path: a
        # continued run's first divergent command is the setup it skips.
        if workflow.patched(_ROW_BATCHING_PATCH):
            return await self._run_batched(input)
        else:
            return await self._run_before_batching(input)

    async def _run_batched(
        self, input: ProcessPromptV2WorkflowInput
    ) -> ProcessPromptV2WorkflowOutput:
        if (
            input.native_context is not None
            and input.row_offset == 0
            and (input.native_context or {}).get("task_kind") != "external"
        ):
            await self.bind_control(
                input.experiment_id,
                input.experiment_prompt_config_id,
                "agent"
                if (input.native_context or {}).get("task_kind") == "graph"
                else "prompt",
            )
        if input.column_id is not None and input.row_ids is not None:
            column_id = input.column_id
            experiment_dataset_id = input.experiment_dataset_id
            row_ids = list(input.row_ids)
            messages = list(input.messages or [])
            model_name: Any = input.model_name
            model_config = dict(input.model_config or {})
            output_format = input.output_format
            run_prompt_config = input.run_prompt_config
        else:
            # Step 1: Setup column + cells
            setup_result = await workflow.execute_activity(
                "setup_prompt_v2_activity",
                SetupPromptV2Input(
                    experiment_id=input.experiment_id,
                    dataset_id=input.dataset_id,
                    experiment_prompt_config_id=input.experiment_prompt_config_id,
                    rerun_row_ids=input.rerun_row_ids,
                    failed_only=input.failed_only,
                    native_context=input.native_context,
                    native_run_id=input.native_run_id,
                    native_execution_id=input.native_execution_id,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=SETUP_RETRY_POLICY,
            )

            if get_result_field(setup_result, "status") == "FAILED":
                return ProcessPromptV2WorkflowOutput(
                    experiment_id=input.experiment_id,
                    experiment_prompt_config_id=input.experiment_prompt_config_id,
                    column_id=get_result_field(setup_result, "column_id", ""),
                    total_rows=0,
                    completed_rows=0,
                    failed_rows=0,
                    status="FAILED",
                )

            column_id = get_result_field(setup_result, "column_id")
            experiment_dataset_id = get_result_field(
                setup_result, "experiment_dataset_id"
            )
            row_ids = get_result_field(setup_result, "row_ids", [])
            messages = get_result_field(setup_result, "messages", [])
            model_name = get_result_field(setup_result, "model_name")
            model_config = get_result_field(setup_result, "model_config", {})
            output_format = get_result_field(setup_result, "output_format")
            run_prompt_config = get_result_field(setup_result, "run_prompt_config")

        total_rows = len(row_ids)

        if total_rows == 0:
            if (
                input.native_context is not None
                and experiment_dataset_id
                and workflow.patched("carried-variant-status-v1")
            ):
                await workflow.execute_activity(
                    "check_experiment_dataset_status_activity",
                    CheckStatusInput(
                        entity_type="experiment_dataset",
                        entity_id=experiment_dataset_id,
                        native_context=input.native_context,
                    ),
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=STATUS_CHECK_RETRY_POLICY,
                )
            if input.native_context is not None:
                await self.complete_control()
            return ProcessPromptV2WorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_prompt_config_id=input.experiment_prompt_config_id,
                column_id=column_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        # Dependent eval template IDs (passed from parent via dependency analysis)
        eval_template_ids = input.eval_template_ids

        # Step 2: Process rows in batches, batching eval activities per template
        # per batch (instead of 1 activity per row x template) and draining /
        # continuing-as-new periodically so Temporal history and pending activity
        # counts remain strictly bounded on large datasets.
        completed_count = input.completed_count
        failed_count = input.failed_count
        batch_size = max(1, input.max_concurrent_rows)
        eval_handles: list[Any] = []
        batches_in_run = 0
        can_threshold = (
            input.continue_as_new_batch_threshold
            if input.continue_as_new_batch_threshold is not None
            else DEFAULT_EXPERIMENT_CONTINUE_AS_NEW_BATCHES
        )

        for batch_start in range(input.row_offset, total_rows, batch_size):
            if input.native_context is not None:
                await self.control_checkpoint(eval_handles)
            batch_end = min(batch_start + batch_size, total_rows)
            batch_row_ids = row_ids[batch_start:batch_end]

            prompt_tasks = []
            for row_id in batch_row_ids:
                prompt_tasks.append(
                    self._process_prompt_for_row(
                        row_id=row_id,
                        column_id=column_id,
                        dataset_id=input.dataset_id,
                        experiment_id=input.experiment_id,
                        messages=messages,
                        model=model_name,
                        model_config=model_config,
                        output_format=output_format,
                        run_prompt_config=run_prompt_config,
                        native_context=input.native_context,
                    )
                )

            batch_results = await asyncio.gather(*prompt_tasks, return_exceptions=True)

            # Group batch outcomes so evals are dispatched per-batch (one activity
            # per eval template per batch) instead of per-row.
            batch_completed_row_ids = []
            batch_failed_row_ids = []
            for row_id, result in zip(batch_row_ids, batch_results, strict=False):
                if not isinstance(result, Exception) and result == "COMPLETED":
                    completed_count += 1
                    batch_completed_row_ids.append(row_id)
                else:
                    failed_count += 1
                    batch_failed_row_ids.append(row_id)

            if eval_template_ids and input.native_context is None:
                if batch_completed_row_ids:
                    for eval_template_id in eval_template_ids:
                        eval_handles.append(
                            workflow.start_activity(
                                "process_batch_template_eval_activity",
                                ProcessBatchEvalInput(
                                    row_ids=batch_completed_row_ids,
                                    column_id=column_id,
                                    dataset_id=input.dataset_id,
                                    experiment_id=input.experiment_id,
                                    eval_template_id=eval_template_id,
                                ),
                                start_to_close_timeout=timedelta(hours=12),
                                heartbeat_timeout=timedelta(minutes=5),
                                retry_policy=ROW_PROCESSING_RETRY_POLICY,
                            )
                        )
                if batch_failed_row_ids:
                    eval_handles.append(
                        workflow.start_activity(
                            "create_error_eval_cells_activity",
                            CreateErrorEvalCellsInput(
                                failed_row_ids=batch_failed_row_ids,
                                column_id=column_id,
                                dataset_id=input.dataset_id,
                                experiment_id=input.experiment_id,
                                eval_template_ids=eval_template_ids,
                            ),
                            start_to_close_timeout=timedelta(minutes=5),
                            retry_policy=SETUP_RETRY_POLICY,
                        )
                    )

            batches_in_run += 1
            should_can = batch_end < total_rows and _should_continue_as_new(
                batches_in_run, can_threshold
            )

            # Drain pending eval handles when approaching pending-activity cap or
            # before continuing as new so no child activities are orphaned.
            if eval_handles and (
                should_can or len(eval_handles) >= MAX_PENDING_EVAL_ACTIVITIES
            ):
                await asyncio.gather(*eval_handles, return_exceptions=True)
                eval_handles = []

            if should_can:
                workflow.continue_as_new(
                    ProcessPromptV2WorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=input.dataset_id,
                        experiment_prompt_config_id=input.experiment_prompt_config_id,
                        eval_template_ids=list(eval_template_ids),
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                        rerun_row_ids=list(input.rerun_row_ids),
                        failed_only=input.failed_only,
                        row_offset=batch_end,
                        column_id=column_id,
                        experiment_dataset_id=experiment_dataset_id,
                        row_ids=row_ids,
                        messages=messages,
                        model_name=model_name,
                        model_config=model_config,
                        output_format=output_format,
                        run_prompt_config=run_prompt_config,
                        completed_count=completed_count,
                        failed_count=failed_count,
                        continue_as_new_batch_threshold=input.continue_as_new_batch_threshold,
                        native_context=input.native_context,
                        native_run_id=input.native_run_id,
                        native_execution_id=input.native_execution_id,
                    )
                )

        # All prompt rows are done — update prompt column status immediately
        # so the UI reflects completion while evals may still be running
        await workflow.execute_activity(
            "check_column_status_activity",
            CheckStatusInput(
                entity_type="column",
                entity_id=column_id,
                native_context=input.native_context,
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=STATUS_CHECK_RETRY_POLICY,
        )

        # Await all eval handles before final status checks
        if eval_handles:
            await asyncio.gather(*eval_handles, return_exceptions=True)

        # Step 3: Check EDT status after ALL rows and evals complete
        if experiment_dataset_id:
            await workflow.execute_activity(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                    native_context=input.native_context,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        if input.native_context is not None:
            await self.complete_control()

        return ProcessPromptV2WorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_prompt_config_id=input.experiment_prompt_config_id,
            column_id=column_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )

    async def _run_before_batching(
        self, input: ProcessPromptV2WorkflowInput
    ) -> ProcessPromptV2WorkflowOutput:
        """The run as it was before row batching, for histories without the
        marker: setup, every row, per-row evals, no continue-as-new. Frozen; do
        not edit."""
        # Step 1: Setup column + cells
        setup_result = await workflow.execute_activity(
            "setup_prompt_v2_activity",
            SetupPromptV2Input(
                experiment_id=input.experiment_id,
                dataset_id=input.dataset_id,
                experiment_prompt_config_id=input.experiment_prompt_config_id,
                rerun_row_ids=input.rerun_row_ids,
                failed_only=input.failed_only,
                native_context=input.native_context,
                native_run_id=input.native_run_id,
                native_execution_id=input.native_execution_id,
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=SETUP_RETRY_POLICY,
        )

        if get_result_field(setup_result, "status") == "FAILED":
            return ProcessPromptV2WorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_prompt_config_id=input.experiment_prompt_config_id,
                column_id=get_result_field(setup_result, "column_id", ""),
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="FAILED",
            )

        column_id = get_result_field(setup_result, "column_id")
        experiment_dataset_id = get_result_field(setup_result, "experiment_dataset_id")
        row_ids = get_result_field(setup_result, "row_ids", [])
        messages = get_result_field(setup_result, "messages", [])
        model_name = get_result_field(setup_result, "model_name")
        model_config = get_result_field(setup_result, "model_config", {})
        output_format = get_result_field(setup_result, "output_format")
        run_prompt_config = get_result_field(setup_result, "run_prompt_config")
        total_rows = len(row_ids)

        if total_rows == 0:
            if (
                input.native_context is not None
                and experiment_dataset_id
                and workflow.patched("carried-variant-status-v1")
            ):
                # Every row was carried: no row is dispatched, but the variant
                # still reports its status from its carried results.
                await workflow.execute_activity(
                    "check_experiment_dataset_status_activity",
                    CheckStatusInput(
                        entity_type="experiment_dataset",
                        entity_id=experiment_dataset_id,
                        native_context=input.native_context,
                    ),
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=STATUS_CHECK_RETRY_POLICY,
                )
            await self.complete_control()
            return ProcessPromptV2WorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_prompt_config_id=input.experiment_prompt_config_id,
                column_id=column_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        # Dependent eval template IDs (passed from parent via dependency analysis)
        # Native rows seal output and all pinned evaluator outcomes together.
        # Never schedule a second, unreceipted classic evaluation for them.
        eval_template_ids = (
            [] if input.native_context is not None else input.eval_template_ids
        )

        # Step 2: Process rows in batches — only prompts gate batches,
        # evals are scheduled immediately via start_activity and never block prompts
        completed_count = 0
        failed_count = 0
        batch_size = input.max_concurrent_rows
        eval_handles: list[Any] = []

        for batch_start in range(0, total_rows, batch_size):
            await self.control_checkpoint(eval_handles)
            batch_end = min(batch_start + batch_size, total_rows)
            batch_row_ids = row_ids[batch_start:batch_end]

            prompt_tasks = []
            for row_id in batch_row_ids:
                prompt_tasks.append(
                    self._process_prompt_for_row(
                        row_id=row_id,
                        column_id=column_id,
                        dataset_id=input.dataset_id,
                        experiment_id=input.experiment_id,
                        messages=messages,
                        model=model_name,
                        model_config=model_config,
                        output_format=output_format,
                        run_prompt_config=run_prompt_config,
                        native_context=input.native_context,
                    )
                )

            batch_results = await asyncio.gather(*prompt_tasks, return_exceptions=True)

            # Schedule evals for each row:
            # - Completed rows: run eval normally
            # - Failed rows: create eval cells in ERROR state with descriptive message
            for row_id, result in zip(batch_row_ids, batch_results, strict=False):
                if not isinstance(result, Exception) and result == "COMPLETED":
                    completed_count += 1
                    if eval_template_ids:
                        for eval_template_id in eval_template_ids:
                            eval_handles.append(
                                workflow.start_activity(
                                    "process_batch_template_eval_activity",
                                    ProcessBatchEvalInput(
                                        row_ids=[row_id],
                                        column_id=column_id,
                                        dataset_id=input.dataset_id,
                                        experiment_id=input.experiment_id,
                                        eval_template_id=eval_template_id,
                                    ),
                                    start_to_close_timeout=timedelta(hours=12),
                                    heartbeat_timeout=timedelta(minutes=5),
                                    retry_policy=ROW_PROCESSING_RETRY_POLICY,
                                )
                            )
                else:
                    failed_count += 1
                    if eval_template_ids:
                        eval_handles.append(
                            workflow.start_activity(
                                "create_error_eval_cells_activity",
                                CreateErrorEvalCellsInput(
                                    failed_row_ids=[row_id],
                                    column_id=column_id,
                                    dataset_id=input.dataset_id,
                                    experiment_id=input.experiment_id,
                                    eval_template_ids=eval_template_ids,
                                ),
                                start_to_close_timeout=timedelta(minutes=5),
                                retry_policy=SETUP_RETRY_POLICY,
                            )
                        )

        await self.control_checkpoint(eval_handles)

        # All prompt rows are done — update prompt column status immediately
        # so the UI reflects completion while evals may still be running
        await workflow.execute_activity(
            "check_column_status_activity",
            CheckStatusInput(entity_type="column", entity_id=column_id),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=STATUS_CHECK_RETRY_POLICY,
        )

        # Await all eval handles before final status checks
        if eval_handles:
            await asyncio.gather(*eval_handles, return_exceptions=True)

        # Step 3: Check EDT status after ALL rows and evals complete
        if experiment_dataset_id:
            await workflow.execute_activity(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                    native_context=input.native_context,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        await self.complete_control()
        return ProcessPromptV2WorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_prompt_config_id=input.experiment_prompt_config_id,
            column_id=column_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )

    async def _process_prompt_for_row(
        self,
        row_id: str,
        column_id: str,
        dataset_id: str,
        experiment_id: str,
        messages: list,
        model: str,
        model_config: dict,
        output_format,
        run_prompt_config,
        native_context=None,
    ) -> str:
        """Run the LLM prompt for a single row. Returns 'COMPLETED' or 'FAILED'."""
        row_result = await workflow.execute_activity(
            "process_row_activity",
            ProcessRowInput(
                row_id=row_id,
                column_id=column_id,
                dataset_id=dataset_id,
                experiment_id=experiment_id,
                messages=messages,
                model=model,
                model_config=model_config,
                output_format=output_format,
                run_prompt_config=run_prompt_config,
                native_context=native_context,
            ),
            start_to_close_timeout=timedelta(hours=12),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=ROW_PROCESSING_RETRY_POLICY,
        )

        status = get_result_field(row_result, "status")
        return "COMPLETED" if status == "COMPLETED" else "FAILED"


@workflow.defn
class ProcessAgentWorkflow(ControlledRun):
    """
    V2 child workflow to process a single ExperimentAgentConfig.

    Optimized flow with decoupled eval execution:
    1. Setup agent columns + cells via setup_agent_activity
    2. Process rows in batches — only agent execution gates batch progression
       Evals fire off in background as soon as each row's agent completes
    3. Await all eval tasks, then check EDT status
    """

    @workflow.run
    async def run(self, input: ProcessAgentWorkflowInput) -> ProcessAgentWorkflowOutput:
        # Before the first command, so the whole run takes one path: a
        # continued run's first divergent command is the setup it skips.
        if workflow.patched(_AGENT_ROW_BATCHING_PATCH):
            return await self._run_batched(input)
        return await self._run_before_batching(input)

    async def _run_batched(
        self, input: ProcessAgentWorkflowInput
    ) -> ProcessAgentWorkflowOutput:
        await self.bind_control(
            input.experiment_id, input.experiment_agent_config_id, "agent"
        )
        if (
            input.row_ids is not None
            and input.graph_version_id is not None
            and input.node_column_mapping is not None
        ):
            experiment_dataset_id = input.experiment_dataset_id
            graph_version_id = input.graph_version_id
            node_column_mapping = dict(input.node_column_mapping)
            terminal_column_ids = list(input.terminal_column_ids or [])
            row_ids = list(input.row_ids)
        else:
            # Step 1: Setup agent columns + cells
            setup_result = await workflow.execute_activity(
                "setup_agent_activity",
                SetupAgentInput(
                    experiment_id=input.experiment_id,
                    dataset_id=input.dataset_id,
                    experiment_agent_config_id=input.experiment_agent_config_id,
                    rerun_row_ids=input.rerun_row_ids,
                    failed_only=input.failed_only,
                    native_context=input.native_context,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=SETUP_RETRY_POLICY,
            )

            if get_result_field(setup_result, "status") == "TERMINAL":
                rows = get_result_field(setup_result, "row_ids", [])
                completed = get_result_field(setup_result, "terminal_completed_rows", 0)
                experiment_dataset_id = get_result_field(
                    setup_result, "experiment_dataset_id"
                )
                if (
                    not rows
                    and input.native_context is not None
                    and experiment_dataset_id
                    and workflow.patched("carried-variant-status-v1")
                ):
                    # Every row was carried and the run was sealed at admission:
                    # the variant still reports its status from those results.
                    await workflow.execute_activity(
                        "check_experiment_dataset_status_activity",
                        CheckStatusInput(
                            entity_type="experiment_dataset",
                            entity_id=experiment_dataset_id,
                            native_context=input.native_context,
                        ),
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=STATUS_CHECK_RETRY_POLICY,
                    )
                return ProcessAgentWorkflowOutput(
                    experiment_id=input.experiment_id,
                    experiment_agent_config_id=input.experiment_agent_config_id,
                    total_rows=len(rows),
                    completed_rows=completed,
                    failed_rows=len(rows) - completed,
                    status="COMPLETED" if completed == len(rows) else "PARTIAL",
                )
            if get_result_field(setup_result, "status") == "FAILED":
                return ProcessAgentWorkflowOutput(
                    experiment_id=input.experiment_id,
                    experiment_agent_config_id=input.experiment_agent_config_id,
                    total_rows=0,
                    completed_rows=0,
                    failed_rows=0,
                    status="FAILED",
                )

            experiment_dataset_id = get_result_field(
                setup_result, "experiment_dataset_id"
            )
            graph_version_id = get_result_field(setup_result, "graph_version_id")
            node_column_mapping = get_result_field(
                setup_result, "node_column_mapping", {}
            )
            terminal_column_ids = get_result_field(
                setup_result, "terminal_column_ids", []
            )
            row_ids = get_result_field(setup_result, "row_ids", [])

        total_rows = len(row_ids)

        if total_rows == 0:
            await self.complete_control()
            return ProcessAgentWorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        eval_template_ids = (
            [] if input.native_context is not None else input.eval_template_ids
        )

        # Step 2: Process rows in batches — only agent execution gates batches,
        # evals are scheduled per batch and drained before continue-as-new or cap
        completed_count = input.completed_count
        failed_count = input.failed_count
        batch_size = input.max_concurrent_rows
        eval_handles: list[Any] = []
        # Use terminal columns (end nodes) for eval; fallback to last column
        if not terminal_column_ids and node_column_mapping:
            terminal_column_ids = [list(node_column_mapping.values())[-1]]

        use_row_settlement = (
            workflow.patched(_AGENT_ROW_SETTLEMENT_PATCH)
            if workflow.in_workflow()
            else True
        )

        batches_in_run = 0
        can_threshold = (
            input.continue_as_new_batch_threshold
            if input.continue_as_new_batch_threshold is not None
            else DEFAULT_EXPERIMENT_CONTINUE_AS_NEW_BATCHES
        )

        for batch_start in range(input.row_offset, total_rows, batch_size):
            await self.control_checkpoint(eval_handles)
            batch_end = min(batch_start + batch_size, total_rows)
            batch_row_ids = row_ids[batch_start:batch_end]

            agent_tasks = []
            for row_id in batch_row_ids:
                agent_tasks.append(
                    self._process_agent_for_row(
                        row_id=row_id,
                        dataset_id=input.dataset_id,
                        experiment_id=input.experiment_id,
                        graph_version_id=graph_version_id,
                        node_column_mapping=node_column_mapping,
                        task_queue=input.task_queue,
                        experiment_agent_config_id=input.experiment_agent_config_id,
                        native_context=input.native_context,
                        use_row_settlement=use_row_settlement,
                    )
                )

            batch_results = await asyncio.gather(*agent_tasks, return_exceptions=True)
            if use_row_settlement:
                # Ordinary execution failures return only after output settlement.
                # Remaining exceptions are persistence/authorization failures.
                for result in batch_results:
                    if isinstance(result, BaseException):
                        raise RuntimeError(
                            "Agent output settlement did not finish"
                        ) from result

            # Group batch outcomes so evals are dispatched per batch per
            # (template, terminal_column) rather than one activity per row.
            batch_completed_row_ids: list[str] = []
            batch_failed_row_ids: list[str] = []
            for row_id, result in zip(batch_row_ids, batch_results, strict=False):
                if not isinstance(result, Exception) and result == "COMPLETED":
                    completed_count += 1
                    batch_completed_row_ids.append(row_id)
                else:
                    failed_count += 1
                    batch_failed_row_ids.append(row_id)

            if eval_template_ids and terminal_column_ids:
                if batch_completed_row_ids:
                    for eval_template_id in eval_template_ids:
                        for eval_col_id in terminal_column_ids:
                            eval_handles.append(
                                workflow.start_activity(
                                    "process_batch_template_eval_activity",
                                    ProcessBatchEvalInput(
                                        row_ids=batch_completed_row_ids,
                                        column_id=eval_col_id,
                                        dataset_id=input.dataset_id,
                                        experiment_id=input.experiment_id,
                                        eval_template_id=eval_template_id,
                                    ),
                                    start_to_close_timeout=timedelta(hours=12),
                                    heartbeat_timeout=timedelta(minutes=5),
                                    retry_policy=ROW_PROCESSING_RETRY_POLICY,
                                )
                            )
                if batch_failed_row_ids:
                    for eval_col_id in terminal_column_ids:
                        eval_handles.append(
                            workflow.start_activity(
                                "create_error_eval_cells_activity",
                                CreateErrorEvalCellsInput(
                                    failed_row_ids=batch_failed_row_ids,
                                    column_id=eval_col_id,
                                    dataset_id=input.dataset_id,
                                    experiment_id=input.experiment_id,
                                    eval_template_ids=eval_template_ids,
                                ),
                                start_to_close_timeout=timedelta(minutes=5),
                                retry_policy=SETUP_RETRY_POLICY,
                            )
                        )

            batches_in_run += 1
            should_can = batch_end < total_rows and _should_continue_as_new(
                batches_in_run, can_threshold
            )

            # Drain pending eval handles when approaching pending-activity cap or
            # before continuing as new so no child activities are orphaned.
            if eval_handles and (
                should_can or len(eval_handles) >= MAX_PENDING_EVAL_ACTIVITIES
            ):
                await asyncio.gather(*eval_handles, return_exceptions=True)
                eval_handles = []

            if should_can:
                await self.control_checkpoint()
                workflow.continue_as_new(
                    ProcessAgentWorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=input.dataset_id,
                        experiment_agent_config_id=input.experiment_agent_config_id,
                        eval_template_ids=list(eval_template_ids),
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                        rerun_row_ids=list(input.rerun_row_ids),
                        failed_only=input.failed_only,
                        native_context=input.native_context,
                        row_offset=batch_end,
                        experiment_dataset_id=experiment_dataset_id,
                        graph_version_id=graph_version_id,
                        node_column_mapping=node_column_mapping,
                        terminal_column_ids=terminal_column_ids,
                        row_ids=row_ids,
                        completed_count=completed_count,
                        failed_count=failed_count,
                        continue_as_new_batch_threshold=input.continue_as_new_batch_threshold,
                    )
                )

        await self.post_loop_control_checkpoint(eval_handles)

        # All agent rows are done — update agent output column statuses immediately
        # so the UI reflects completion while evals may still be running
        for col_id in node_column_mapping.values():
            await workflow.execute_activity(
                "check_column_status_activity",
                CheckStatusInput(entity_type="column", entity_id=str(col_id)),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        # Await all eval handles before final status checks
        if eval_handles:
            await asyncio.gather(*eval_handles, return_exceptions=True)

        # Step 3: Check EDT status
        if experiment_dataset_id:
            await workflow.execute_activity(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                    native_context=input.native_context,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        await self.complete_control()
        return ProcessAgentWorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_agent_config_id=input.experiment_agent_config_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )

    async def _run_before_batching(
        self, input: ProcessAgentWorkflowInput
    ) -> ProcessAgentWorkflowOutput:
        await self.bind_control(
            input.experiment_id, input.experiment_agent_config_id, "agent"
        )
        # Step 1: Setup agent columns + cells
        setup_result = await workflow.execute_activity(
            "setup_agent_activity",
            SetupAgentInput(
                experiment_id=input.experiment_id,
                dataset_id=input.dataset_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                rerun_row_ids=input.rerun_row_ids,
                failed_only=input.failed_only,
                native_context=input.native_context,
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=SETUP_RETRY_POLICY,
        )

        if get_result_field(setup_result, "status") == "TERMINAL":
            rows = get_result_field(setup_result, "row_ids", [])
            completed = get_result_field(setup_result, "terminal_completed_rows", 0)
            experiment_dataset_id = get_result_field(
                setup_result, "experiment_dataset_id"
            )
            if (
                not rows
                and input.native_context is not None
                and experiment_dataset_id
                and workflow.patched("carried-variant-status-v1")
            ):
                # Every row was carried and the run was sealed at admission:
                # the variant still reports its status from those results.
                await workflow.execute_activity(
                    "check_experiment_dataset_status_activity",
                    CheckStatusInput(
                        entity_type="experiment_dataset",
                        entity_id=experiment_dataset_id,
                        native_context=input.native_context,
                    ),
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=STATUS_CHECK_RETRY_POLICY,
                )
            return ProcessAgentWorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                total_rows=len(rows),
                completed_rows=completed,
                failed_rows=len(rows) - completed,
                status="COMPLETED" if completed == len(rows) else "PARTIAL",
            )
        if get_result_field(setup_result, "status") == "FAILED":
            return ProcessAgentWorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="FAILED",
            )

        experiment_dataset_id = get_result_field(setup_result, "experiment_dataset_id")
        graph_version_id = get_result_field(setup_result, "graph_version_id")
        node_column_mapping = get_result_field(setup_result, "node_column_mapping", {})
        row_ids = get_result_field(setup_result, "row_ids", [])
        total_rows = len(row_ids)

        if total_rows == 0:
            await self.complete_control()
            return ProcessAgentWorkflowOutput(
                experiment_id=input.experiment_id,
                experiment_agent_config_id=input.experiment_agent_config_id,
                total_rows=0,
                completed_rows=0,
                failed_rows=0,
                status="COMPLETED",
            )

        eval_template_ids = (
            [] if input.native_context is not None else input.eval_template_ids
        )

        # Step 2: Process rows in batches — only agent execution gates batches,
        # evals are scheduled immediately via start_activity and never block agents
        completed_count = 0
        failed_count = 0
        batch_size = input.max_concurrent_rows
        eval_handles: list[Any] = []
        # Use terminal columns (end nodes) for eval; fallback to last column
        terminal_column_ids = get_result_field(setup_result, "terminal_column_ids", [])
        if not terminal_column_ids and node_column_mapping:
            terminal_column_ids = [list(node_column_mapping.values())[-1]]

        use_row_settlement = (
            workflow.patched(_AGENT_ROW_SETTLEMENT_PATCH)
            if workflow.in_workflow()
            else True
        )

        for batch_start in range(0, total_rows, batch_size):
            await self.control_checkpoint(eval_handles)
            batch_end = min(batch_start + batch_size, total_rows)
            batch_row_ids = row_ids[batch_start:batch_end]

            agent_tasks = []
            for row_id in batch_row_ids:
                agent_tasks.append(
                    self._process_agent_for_row(
                        row_id=row_id,
                        dataset_id=input.dataset_id,
                        experiment_id=input.experiment_id,
                        graph_version_id=graph_version_id,
                        node_column_mapping=node_column_mapping,
                        task_queue=input.task_queue,
                        experiment_agent_config_id=input.experiment_agent_config_id,
                        native_context=input.native_context,
                        use_row_settlement=use_row_settlement,
                    )
                )

            batch_results = await asyncio.gather(*agent_tasks, return_exceptions=True)
            if use_row_settlement:
                # Ordinary execution failures return only after output settlement.
                # Remaining exceptions are persistence/authorization failures.
                for result in batch_results:
                    if isinstance(result, BaseException):
                        raise RuntimeError(
                            "Agent output settlement did not finish"
                        ) from result

            # Schedule evals for each row:
            # - Completed rows: run eval normally against each terminal column
            # - Failed rows: create eval cells in ERROR state with descriptive message
            for row_id, result in zip(batch_row_ids, batch_results, strict=False):
                if not isinstance(result, Exception) and result == "COMPLETED":
                    completed_count += 1
                    if eval_template_ids and terminal_column_ids:
                        for eval_template_id in eval_template_ids:
                            for eval_col_id in terminal_column_ids:
                                eval_handles.append(
                                    workflow.start_activity(
                                        "process_batch_template_eval_activity",
                                        ProcessBatchEvalInput(
                                            row_ids=[row_id],
                                            column_id=eval_col_id,
                                            dataset_id=input.dataset_id,
                                            experiment_id=input.experiment_id,
                                            eval_template_id=eval_template_id,
                                        ),
                                        start_to_close_timeout=timedelta(hours=12),
                                        heartbeat_timeout=timedelta(minutes=5),
                                        retry_policy=ROW_PROCESSING_RETRY_POLICY,
                                    )
                                )
                else:
                    failed_count += 1
                    if eval_template_ids and terminal_column_ids:
                        for eval_col_id in terminal_column_ids:
                            eval_handles.append(
                                workflow.start_activity(
                                    "create_error_eval_cells_activity",
                                    CreateErrorEvalCellsInput(
                                        failed_row_ids=[row_id],
                                        column_id=eval_col_id,
                                        dataset_id=input.dataset_id,
                                        experiment_id=input.experiment_id,
                                        eval_template_ids=eval_template_ids,
                                    ),
                                    start_to_close_timeout=timedelta(minutes=5),
                                    retry_policy=SETUP_RETRY_POLICY,
                                )
                            )

        await self.post_loop_control_checkpoint(eval_handles)

        # All agent rows are done — update agent output column statuses immediately
        # so the UI reflects completion while evals may still be running
        for col_id in node_column_mapping.values():
            await workflow.execute_activity(
                "check_column_status_activity",
                CheckStatusInput(entity_type="column", entity_id=str(col_id)),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        # Await all eval handles before final status checks
        if eval_handles:
            await asyncio.gather(*eval_handles, return_exceptions=True)

        # Step 3: Check EDT status
        if experiment_dataset_id:
            await workflow.execute_activity(
                "check_experiment_dataset_status_activity",
                CheckStatusInput(
                    entity_type="experiment_dataset",
                    entity_id=experiment_dataset_id,
                    native_context=input.native_context,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

        await self.complete_control()
        return ProcessAgentWorkflowOutput(
            experiment_id=input.experiment_id,
            experiment_agent_config_id=input.experiment_agent_config_id,
            total_rows=total_rows,
            completed_rows=completed_count,
            failed_rows=failed_count,
            status="COMPLETED" if failed_count == 0 else "PARTIAL",
        )

    async def _execute_agent_for_row(
        self,
        row_id: str,
        dataset_id: str,
        experiment_id: str,
        graph_version_id: str,
        node_column_mapping: dict,
        task_queue: str = "tasks_l",
        experiment_agent_config_id: str = "",
        native_context: dict | None = None,
        *,
        legacy_graph_failure_only: bool = False,
        failure: dict[str, str] | None = None,
    ) -> str:
        """Prepare and execute graph for a single row. Returns 'COMPLETED' or 'FAILED'.

        ``failure`` gets the graph's own reason, such as the missing input.
        """

        # Step 1: Prepare row data + create GraphExecution
        prep_result = await workflow.execute_activity(
            "prepare_agent_row_activity",
            PrepareAgentRowInput(
                row_id=row_id,
                dataset_id=dataset_id,
                experiment_id=experiment_id,
                graph_version_id=graph_version_id,
                experiment_agent_config_id=experiment_agent_config_id,
                native_context=native_context,
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=SETUP_RETRY_POLICY,
        )

        if get_result_field(prep_result, "status") == "TERMINAL":
            return "FAILED" if get_result_field(prep_result, "error") else "COMPLETED"
        if get_result_field(prep_result, "status") != "READY":
            return "FAILED"

        graph_execution_id = get_result_field(prep_result, "graph_execution_id")
        input_payload = get_result_field(prep_result, "input_payload")

        # Step 2: Build per-node CellOutputSink overrides from node_column_mapping
        # Each LLM node gets a sink that writes its output to the corresponding cell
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

        # Step 3: Execute graph via child workflow — sinks write cells automatically
        graph_result = await workflow.execute_child_workflow(
            "GraphExecutionWorkflow",
            GraphInput(
                graph_execution_id=graph_execution_id,
                graph_version_id=graph_version_id,
                input_payload=input_payload,
                task_queue=task_queue,
                node_sink_overrides={}
                if native_context is not None
                else node_sink_overrides,
                native_context=(
                    {
                        "experiment_id": experiment_id,
                        "dataset_id": dataset_id,
                        "row_id": row_id,
                        "dispatch": native_context,
                    }
                    if native_context is not None
                    else None
                ),
            ),
            id=(
                f"native-graph-{graph_execution_id}"
                if native_context is not None
                else f"graph-exec-{experiment_id[:8]}-{row_id[:8]}-{experiment_agent_config_id[:8]}"
            ),
            task_queue=task_queue,
        )

        graph_status = get_result_field(graph_result, "status")
        if graph_status != "SUCCESS":
            if failure is not None:
                failure["reason"] = str(get_result_field(graph_result, "error") or "")
            if legacy_graph_failure_only:
                # Write error cells for agent output columns still in RUNNING state
                await workflow.execute_activity(
                    "create_error_agent_cells_activity",
                    CreateErrorAgentCellsInput(
                        row_id=row_id,
                        dataset_id=dataset_id,
                        experiment_id=experiment_id,
                        node_column_mapping=node_column_mapping,
                        error_message=get_result_field(
                            graph_result, "error", "Agent execution failed"
                        ),
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            return "FAILED"
        return "COMPLETED"

    async def _process_agent_for_row(
        self,
        *,
        row_id,
        dataset_id,
        experiment_id,
        graph_version_id,
        node_column_mapping,
        task_queue="tasks_l",
        experiment_agent_config_id="",
        native_context=None,
        use_row_settlement=None,
    ):
        """Preparation and child transport refusals share output settlement.

        Cancellation is a BaseException and is not converted into failure here.
        Stop retains ownership of its markers and cleanup.
        """
        if use_row_settlement is None:
            use_row_settlement = (
                workflow.patched(_AGENT_ROW_SETTLEMENT_PATCH)
                if workflow.in_workflow()
                else True
            )
        if not use_row_settlement:
            return await self._execute_agent_for_row(
                row_id=row_id,
                dataset_id=dataset_id,
                experiment_id=experiment_id,
                graph_version_id=graph_version_id,
                node_column_mapping=node_column_mapping,
                task_queue=task_queue,
                experiment_agent_config_id=experiment_agent_config_id,
                native_context=native_context,
                legacy_graph_failure_only=True,
            )
        failure: dict[str, str] = {}
        try:
            result = await self._execute_agent_for_row(
                row_id=row_id,
                dataset_id=dataset_id,
                experiment_id=experiment_id,
                graph_version_id=graph_version_id,
                node_column_mapping=node_column_mapping,
                task_queue=task_queue,
                experiment_agent_config_id=experiment_agent_config_id,
                native_context=native_context,
                failure=failure,
            )
        except Exception:  # noqa: BLE001
            result = "FAILED"
        if result != "COMPLETED":
            settled = await workflow.execute_activity(
                "create_error_agent_cells_activity",
                CreateErrorAgentCellsInput(
                    row_id=row_id,
                    dataset_id=dataset_id,
                    experiment_id=experiment_id,
                    node_column_mapping=node_column_mapping,
                    experiment_agent_config_id=experiment_agent_config_id,
                    native_context=native_context,
                    error_message=failure.get("reason")
                    or "Agent preparation or execution failed",
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=SETUP_RETRY_POLICY,
            )
            if get_result_field(settled, "status") != "SUCCESS":
                raise RuntimeError("Agent output settlement did not finish")
            result = get_result_field(settled, "row_status") or result
        return result


@workflow.defn
class RunExperimentV2Workflow:
    """
    V2 main workflow to run an experiment.

    Dependency-aware orchestration:
    1. Setup experiment → get EPC/EAC IDs + eval template IDs
    2. Analyze eval dependencies → split into independent vs dependent
    3. Start ALL in parallel using asyncio.gather:
       - Child workflows for each EPC (with dependent eval IDs)
       - Child workflows for each EAC (with dependent eval IDs)
       - Independent eval activities (don't reference 'output')
    4. Wait for all to complete
    5. Check final experiment status
    """

    @workflow.run
    async def run(self, input: RunExperimentInput) -> RunExperimentOutput:
        if workflow.in_workflow():
            http_enabled = workflow.patched("http-experiment-sources-v1")
            http_admission_id = (
                workflow.memo().get("experiment_submission_id", "")
                if http_enabled
                else ""
            )
        else:
            http_enabled = False
            http_admission_id = ""
        native_runs = input.native_runs or {}
        plan_native_runs = _active_plan_native_runs(native_runs)
        total_rows_processed = 0
        total_failed_rows = 0

        try:
            # Admission is a durable handshake, not a three-retry setup error.
            # Wait before any cleanup, control binding, cell mutation or child.
            if plan_native_runs or (
                http_admission_id and workflow.patched("http-admission-ack-v1")
            ):
                pending_polls = 0
                while True:
                    admission = await workflow.execute_activity(
                        "setup_experiment_activity",
                        SetupExperimentInput(
                            experiment_id=input.experiment_id,
                            native_runs=plan_native_runs,
                            admission_only=True,
                            http_admission_id=http_admission_id,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                    phase = get_result_field(admission, "status")
                    if phase == "ADMISSION_CANCELLED":
                        return RunExperimentOutput(
                            experiment_id=input.experiment_id,
                            status="CANCELLED",
                            total_rows_processed=0,
                            failed_rows=0,
                        )
                    if phase == "READY":
                        break
                    if phase != "ADMISSION_PENDING":
                        raise RuntimeError(
                            "Native admission acknowledgement is unavailable"
                        )
                    pending_polls += 1
                    if pending_polls >= 120:
                        # Bound history without replacing the committed run IDs.
                        admission_id = (
                            next(iter(plan_native_runs.values()))["execution_id"]
                            if plan_native_runs
                            else http_admission_id
                        )
                        workflow.continue_as_new(
                            input,
                            memo={"experiment_submission_id": admission_id},
                        )
                    await workflow.sleep(timedelta(seconds=30))

            # Step 0: Cleanup stale running cells
            try:
                await workflow.execute_activity(
                    "cleanup_running_cells_activity",
                    CleanupRunningCellsInput(
                        experiment_id=input.experiment_id,
                        http_admission_id=http_admission_id,
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            except Exception:
                pass

            # Detect column-change-only mode: base column changed but no
            # prompt/agent/eval changes.  Uses lightweight setup to avoid
            # resetting per-EDT eval cells.
            is_column_change_only = (
                input.column_changed
                and not input.rerun_prompt_config_ids
                and not input.rerun_agent_config_ids
                and not input.rerun_eval_template_ids
            )

            # Pre-compute selective flag: any rerun list populated means
            # this is a selective re-run from a PUT update.
            is_selective = bool(
                input.rerun_prompt_config_ids
                or input.rerun_agent_config_ids
                or input.rerun_eval_template_ids
            )

            # Step 1: Setup experiment
            if is_column_change_only or is_selective:
                # Lightweight setup — mark RUNNING without resetting eval
                # columns.  For selective re-runs the child workflows
                # (setup_prompt_v2_activity / setup_agent_activity) reset
                # only their own cells; blanket-resetting everything via
                # setup_experiment_activity would wipe cells that no
                # workflow will re-populate.
                setup_result = await workflow.execute_activity(
                    "mark_experiment_running_activity",
                    MarkExperimentRunningInput(experiment_id=input.experiment_id),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            else:
                setup_result = await workflow.execute_activity(
                    "setup_experiment_activity",
                    SetupExperimentInput(
                        experiment_id=input.experiment_id,
                        http_admission_id=(
                            workflow.memo().get("experiment_submission_id", "")
                            if http_enabled
                            else ""
                        ),
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )

            setup_status = get_result_field(setup_result, "status")
            if setup_status == "CANCELLED":
                await _run_stop_experiment_cleanup(input.experiment_id)
                return RunExperimentOutput(
                    experiment_id=input.experiment_id,
                    status="CANCELLED",
                    total_rows_processed=total_rows_processed,
                    failed_rows=total_failed_rows,
                )

            if setup_status != "READY":
                raise Exception(f"Failed to setup experiment: {setup_status}")

            prompt_config_ids = get_result_field(setup_result, "prompt_configs", [])
            agent_config_ids = get_result_field(setup_result, "agent_configs", [])
            http_source_ids = (
                get_result_field(setup_result, "http_sources", [])
                if http_enabled
                else []
            )
            eval_template_ids = get_result_field(setup_result, "eval_template_ids", [])
            dataset_id = get_result_field(setup_result, "dataset_id")
            has_base_column = get_result_field(setup_result, "has_base_column", True)

            # Step 1.5: Selective re-run filtering (used by V2 update flow).
            #
            # When rerun_*_ids are populated (from PUT diff), we only re-execute
            # the configs/evals that actually changed. This avoids re-running
            # the entire experiment when only a subset of configs was modified.
            #
            # Three scenarios:
            # 1. Only prompt/agent configs changed:
            #    - Re-run those configs → child workflows run ALL dependent evals
            #      (because prompt output changed, all dependent evals are stale)
            #    - Skip independent evals (they don't depend on prompt output)
            #
            # 2. Only evals changed (no config re-run):
            #    - No child workflows started (prompt/agent data already exists)
            #    - Changed evals run as independent activities against existing data
            #    - Even evals classified as "dependent" can run independently here
            #      since the output columns already have data from the previous run
            #
            # 3. Both configs and evals changed:
            #    - Re-run changed configs with ALL dependent evals
            #    - Also run new independent evals that were explicitly specified
            #
            # 4. Column changed (no other changes):
            #    - No child workflows (prompt/agent outputs are valid)
            #    - Re-run ALL base evals against the new base column
            #    - Skip per-EDT evals (prompt outputs haven't changed)
            #
            # When all rerun lists are empty and column_changed is False
            # → full run (normal flow, no filtering)
            # (is_selective already computed above before setup step)

            if is_column_change_only:
                # Column changed only — don't run prompt/agent workflows
                prompt_config_ids = []
                agent_config_ids = []
            elif is_selective:
                # Filter prompt configs: only re-run specified ones
                if input.rerun_prompt_config_ids:
                    prompt_config_ids = [
                        p
                        for p in prompt_config_ids
                        if p in input.rerun_prompt_config_ids
                    ]
                else:
                    prompt_config_ids = []

                # Filter agent configs: only re-run specified ones
                if input.rerun_agent_config_ids:
                    agent_config_ids = [
                        a for a in agent_config_ids if a in input.rerun_agent_config_ids
                    ]
                else:
                    agent_config_ids = []

            if is_column_change_only or is_selective:
                http_source_ids = []  # Classic selectors never schedule HTTP.
                # HTTP mutations enumerate their committed plan during setup.
            configs_being_rerun = (
                bool(prompt_config_ids)
                or bool(agent_config_ids)
                or bool(http_source_ids)
            )

            # Step 2: Analyze eval dependencies
            dependent_eval_ids = []
            independent_eval_ids = []

            if eval_template_ids:
                deps_result = await workflow.execute_activity(
                    "analyze_dependencies_activity",
                    AnalyzeDependenciesInput(
                        experiment_id=input.experiment_id,
                        eval_template_ids=eval_template_ids,
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
                independent_eval_ids = get_result_field(
                    deps_result, "independent_eval_ids", []
                )
                dependent_eval_ids = get_result_field(
                    deps_result, "dependent_eval_ids", []
                )

            # Step 2.5: Apply selective eval filters after dependency analysis.
            # Pre-initialize per-EDT vars (populated only in specific paths).
            edt_column_ids = []
            edt_row_ids = []

            if input.column_changed:
                # Column changed — keep ALL eval IDs (independent + dependent)
                # as-is so ALL evals run as base evals against the new column.
                # If eval metrics also changed, resolve EDT columns so per-EDT
                # evals for changed metrics can also run.
                if (
                    is_selective
                    and not configs_being_rerun
                    and input.rerun_eval_template_ids
                ):
                    edt_cols_result = await workflow.execute_activity(
                        "resolve_edt_columns_activity",
                        ResolveEdtColumnsInput(
                            experiment_id=input.experiment_id,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                    edt_column_ids = get_result_field(
                        edt_cols_result, "edt_column_ids", []
                    )
                    edt_row_ids = get_result_field(edt_cols_result, "row_ids", [])
            elif is_selective:
                if configs_being_rerun:
                    # Prompt/agent output is changing → keep ALL dependent evals
                    # (they'll re-run inside child workflows since output is stale).
                    # For independent evals: only run ones explicitly requested.
                    if input.rerun_eval_template_ids:
                        independent_eval_ids = [
                            e
                            for e in independent_eval_ids
                            if e in input.rerun_eval_template_ids
                        ]
                    else:
                        independent_eval_ids = []
                else:
                    # No configs re-running → experiment output data already exists.
                    # Run specified evals as independent activities (safe because
                    # the output columns they reference are already populated).
                    # Also run per-EDT evals via resolve_edt_columns_activity.
                    rerun_eval_ids_set = set(input.rerun_eval_template_ids)
                    independent_eval_ids = [
                        e for e in eval_template_ids if e in rerun_eval_ids_set
                    ]
                    dependent_eval_ids = []

                    # Resolve EDT output columns so we can run dependent evals
                    # (those referencing "output") against each prompt's output.
                    edt_cols_result = await workflow.execute_activity(
                        "resolve_edt_columns_activity",
                        ResolveEdtColumnsInput(
                            experiment_id=input.experiment_id,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                    edt_column_ids = get_result_field(
                        edt_cols_result, "edt_column_ids", []
                    )
                    edt_row_ids = get_result_field(edt_cols_result, "row_ids", [])

            # A save that edits evaluations AND re-runs prompts or agents
            # cleared the edited evaluations' cells on every variant. The
            # re-run variants score them in their own runs; the others get the
            # eval-only batches of Step 3.5, as an evaluation-only save does.
            mixed_rerun_config_ids = rerun_config_ids_of_mixed_save(
                is_selective=is_selective,
                configs_being_rerun=configs_being_rerun,
                rerun_eval_template_ids=input.rerun_eval_template_ids,
                prompt_config_ids=prompt_config_ids,
                agent_config_ids=agent_config_ids,
            )
            if mixed_rerun_config_ids is not None and workflow.patched(
                "edit-rerun-scores-unchanged-variants-v1"
            ):
                _, activity_input = unchanged_variants_columns_call(
                    input.experiment_id, mixed_rerun_config_ids
                )
                edt_cols_result = await workflow.execute_activity(
                    "resolve_edt_columns_excluding_activity",
                    activity_input,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
                edt_column_ids = get_result_field(edt_cols_result, "edt_column_ids", [])
                edt_row_ids = get_result_field(edt_cols_result, "row_ids", [])

            # Step 3: Start child workflows (they begin executing immediately)
            # Pass ALL eval template IDs (both dependent and independent) to
            # child workflows so per-EDT eval columns get populated for every
            # eval metric. Independent evals don't need prompt output but still
            # need per-EDT cells created. The base eval path (below) only
            # handles base-column evals; per-EDT columns are filled here.
            all_child_eval_ids = dependent_eval_ids + independent_eval_ids

            native_eval_ids = sorted(
                key
                for key, context in plan_native_runs.items()
                if context.get("execution_mode") == "eval_only"
            )
            dispatch_prompt_ids = prompt_config_ids + [
                key for key in native_eval_ids if key not in prompt_config_ids
            ]
            graph_ids = {
                key
                for key, context in plan_native_runs.items()
                if context.get("execution_mode") == "graph"
            }
            if (
                graph_ids - set(agent_config_ids)
                or (set(plan_native_runs) - graph_ids) - set(dispatch_prompt_ids)
                or graph_ids & set(dispatch_prompt_ids)
            ):
                raise ValueError(
                    "An admitted native target is missing from the execution plan"
                )
            native_output_ids = {
                context.get("output_column_id") for context in plan_native_runs.values()
            }
            edt_column_ids = [
                column for column in edt_column_ids if column not in native_output_ids
            ]
            prompt_handles = []
            for idx, epc_id in enumerate(dispatch_prompt_ids):
                workflow_id = (
                    f"process-prompt-v2-{input.experiment_id}-{idx}-{epc_id[:8]}"
                )
                native_run_id, native_execution_id = _resolve_native_run_for_config(
                    native_runs, epc_id
                )
                handle = await workflow.start_child_workflow(
                    ProcessPromptV2Workflow.run,
                    ProcessPromptV2WorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=dataset_id,
                        experiment_prompt_config_id=epc_id,
                        native_context=plan_native_runs.get(epc_id),
                        eval_template_ids=all_child_eval_ids,
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                        native_run_id=native_run_id,
                        native_execution_id=native_execution_id,
                    ),
                    id=workflow_id,
                    task_queue=input.task_queue,
                )
                prompt_handles.append(handle)

            agent_handles = []
            for idx, eac_id in enumerate(agent_config_ids):
                workflow_id = f"process-agent-{input.experiment_id}-{idx}-{eac_id[:8]}"
                handle = await workflow.start_child_workflow(
                    ProcessAgentWorkflow.run,
                    ProcessAgentWorkflowInput(
                        experiment_id=input.experiment_id,
                        dataset_id=dataset_id,
                        experiment_agent_config_id=eac_id,
                        native_context=plan_native_runs.get(eac_id),
                        eval_template_ids=all_child_eval_ids,
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                    ),
                    id=workflow_id,
                    task_queue=input.task_queue,
                )
                agent_handles.append(handle)

            http_handles = []
            for source_id in http_source_ids:
                admission_id = workflow.memo().get("experiment_submission_id")
                if not admission_id:
                    raise ValueError(
                        "HTTP execution requires a committed submission identity"
                    )
                handle = await workflow.start_child_workflow(
                    ProcessHttpSourceWorkflow.run,  # type: ignore[arg-type]
                    HttpSourceWorkflowInput(
                        experiment_id=input.experiment_id,
                        source_id=source_id,
                        admission_id=admission_id,
                        eval_template_ids=all_child_eval_ids,
                        max_concurrent_rows=input.max_concurrent_rows,
                        task_queue=input.task_queue,
                    ),
                    id=f"http-source-{input.experiment_id}-{admission_id}-{source_id}",
                    task_queue=input.task_queue,
                )
                http_handles.append(handle)

            # Independent eval activity coroutines (start when gathered)
            # Only run base column evaluations if the experiment has a base column.
            independent_eval_tasks = []
            if has_base_column:
                for eval_template_id in independent_eval_ids:
                    independent_eval_tasks.append(
                        workflow.execute_activity(
                            "run_base_evaluation_activity",
                            RunEvaluationInput(
                                experiment_id=input.experiment_id,
                                dataset_id=dataset_id,
                                eval_template_id=eval_template_id,
                            ),
                            start_to_close_timeout=timedelta(hours=12),
                            heartbeat_timeout=timedelta(minutes=5),
                            retry_policy=ROW_PROCESSING_RETRY_POLICY,
                        )
                    )

                # Also run dependent evals against the experiment's base column
                # (experiment.column). The base column data already exists in the
                # snapshot, so these can run in parallel. _run_base_evaluation_sync
                # sets runner.column to experiment.column so "output" resolves to it.
                for eval_template_id in dependent_eval_ids:
                    independent_eval_tasks.append(
                        workflow.execute_activity(
                            "run_base_evaluation_activity",
                            RunEvaluationInput(
                                experiment_id=input.experiment_id,
                                dataset_id=dataset_id,
                                eval_template_id=eval_template_id,
                            ),
                            start_to_close_timeout=timedelta(hours=12),
                            heartbeat_timeout=timedelta(minutes=5),
                            retry_policy=ROW_PROCESSING_RETRY_POLICY,
                        )
                    )

            # Step 3.5: Eval-only re-run — run changed evals against each
            # existing EDT output column that no prompt or agent re-run
            # scores: every column of an evaluation-only save, the unchanged
            # variants' columns of a mixed save (prompt outputs already exist).
            per_edt_eval_tasks = []
            for col_id, eval_tid in eval_only_batches(
                is_selective=is_selective,
                rerun_eval_template_ids=input.rerun_eval_template_ids,
                edt_column_ids=edt_column_ids,
            ):
                per_edt_eval_tasks.append(
                    workflow.execute_activity(
                        "process_batch_template_eval_activity",
                        ProcessBatchEvalInput(
                            row_ids=edt_row_ids,
                            column_id=col_id,
                            dataset_id=dataset_id,
                            experiment_id=input.experiment_id,
                            eval_template_id=eval_tid,
                            # Stop between batches after a Stop.
                            rows_per_batch=10,
                        ),
                        start_to_close_timeout=timedelta(hours=12),
                        heartbeat_timeout=timedelta(minutes=5),
                        retry_policy=ROW_PROCESSING_RETRY_POLICY,
                    )
                )

            # Step 4: Wait for ALL in parallel via single asyncio.gather
            # Child workflow handles are already executing; eval tasks start here
            all_results = await asyncio.gather(
                *prompt_handles,
                *agent_handles,
                *http_handles,
                *independent_eval_tasks,
                *per_edt_eval_tasks,
                return_exceptions=True,
            )

            # An activity/child failure is not terminal canonical trial evidence.
            # Abort unfinished native runs rather than report a successful bridge.
            for epc_id, result in zip(
                dispatch_prompt_ids, all_results[: len(prompt_handles)], strict=False
            ):
                if epc_id in plan_native_runs and isinstance(result, BaseException):
                    raise RuntimeError(
                        "Native prompt evidence did not finish"
                    ) from result

            # Process results — first N are prompts, next M are agents, rest are evals
            num_prompts = len(prompt_handles)
            num_agents = len(agent_handles)
            any_child_failed = False

            http_start = num_prompts + num_agents
            for result in all_results[http_start : http_start + len(http_handles)]:
                if isinstance(result, BaseException):
                    raise RuntimeError("HTTP source did not finish") from result
            for _i, result in enumerate(
                all_results[: num_prompts + num_agents + len(http_handles)]
            ):
                if isinstance(result, Exception):
                    total_failed_rows += 1
                    any_child_failed = True
                else:
                    total_rows_processed += get_result_field(
                        result, "completed_rows", 0
                    )
                    total_failed_rows += get_result_field(result, "failed_rows", 0)

            if any_child_failed and workflow.patched(_CHILD_FAILURE_CLEANUP_PATCH):
                # If a child workflow failed or was terminated, mark any leftover
                # RUNNING cells as ERROR so the experiment does not stay stuck.
                try:
                    await workflow.execute_activity(
                        "cleanup_running_cells_activity",
                        CleanupRunningCellsInput(experiment_id=input.experiment_id),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                except ActivityError as cleanup_error:
                    # A stop that lands during the cleanup still ends the run
                    # as CANCELLED through the stop cleanup below.
                    if _is_cancellation_error(cleanup_error):
                        raise
                    if workflow.in_workflow():
                        workflow.logger.warning(
                            "cleanup_running_cells_failed experiment_id=%s error=%s",
                            input.experiment_id,
                            cleanup_error,
                        )

            # Step 5: Check final experiment status
            status_result = await workflow.execute_activity(
                "check_experiment_status_activity",
                CheckStatusInput(
                    entity_type="experiment",
                    entity_id=input.experiment_id,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

            final_status = get_result_field(status_result, "status", "UNKNOWN")

            return RunExperimentOutput(
                experiment_id=input.experiment_id,
                status=final_status,
                total_rows_processed=total_rows_processed,
                failed_rows=total_failed_rows,
            )

        except asyncio.CancelledError:
            # Handle Temporal cancellation (from handle.cancel())
            # Shield the cleanup activity so it isn't cancelled too.
            try:
                await asyncio.shield(
                    workflow.execute_activity(
                        "stop_experiment_cleanup_activity",
                        StopExperimentCleanupInput(
                            experiment_id=input.experiment_id,
                            native_runs=plan_native_runs,
                            http_admission_id=http_admission_id,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                )
            except Exception:
                pass

            return RunExperimentOutput(
                experiment_id=input.experiment_id,
                status="CANCELLED",
                total_rows_processed=total_rows_processed,
                failed_rows=total_failed_rows,
            )

        except Exception as e:
            if _is_cancellation_error(e):
                await _run_stop_experiment_cleanup(input.experiment_id)
                return RunExperimentOutput(
                    experiment_id=input.experiment_id,
                    status="CANCELLED",
                    total_rows_processed=total_rows_processed,
                    failed_rows=total_failed_rows,
                )

            # Cleanup: Mark remaining running cells as error
            try:
                await workflow.execute_activity(
                    "cleanup_running_cells_activity",
                    CleanupRunningCellsInput(
                        experiment_id=input.experiment_id,
                        native_runs=plan_native_runs,
                        http_admission_id=http_admission_id,
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            except Exception:
                pass

            # Mark experiment as failed
            try:
                if not plan_native_runs:
                    if http_admission_id:
                        await workflow.execute_activity(
                            "mark_http_experiment_failed_activity",
                            HttpSourceInput(input.experiment_id, "", http_admission_id),
                            start_to_close_timeout=timedelta(seconds=30),
                            retry_policy=SETUP_RETRY_POLICY,
                        )
                    else:
                        await workflow.execute_activity(
                            "mark_experiment_failed_activity",
                            input.experiment_id,
                            start_to_close_timeout=timedelta(seconds=30),
                            retry_policy=SETUP_RETRY_POLICY,
                        )
            except Exception:
                pass

            raise


@workflow.defn
class RerunCellsV2Workflow:
    """
    Workflow for cell-level and column-level reruns.

    Unlike RunExperimentV2Workflow, this does NOT call setup_experiment_activity
    (which resets ALL eval columns). Cell and eval cell resets are handled by
    the API view before starting this workflow.

    Flow:
    1. Mark experiment RUNNING (lightweight, no eval column reset)
    2. Analyze eval dependencies
    3. Start child workflows per EPC/EAC with rerun_row_ids
    4. Wait for all to complete
    5. Check final experiment status

    A plan-bound native subset (input.native_runs) first waits, read-only, for
    its committed admission acknowledgement. Each config then schedules only
    the rows of its persisted immutable plan, resolved by its own setup
    activity, never a union of selected rows and never a failed-only re-scan.
    """

    @workflow.run
    async def run(self, input: RerunCellsV2WorkflowInput) -> RerunCellsV2WorkflowOutput:
        native_runs = input.native_runs or {}
        plan_native_runs = _active_plan_native_runs(native_runs)
        total_rows_processed = 0
        total_failed_rows = 0

        try:
            if plan_native_runs:
                eval_ids = {
                    key
                    for key, context in plan_native_runs.items()
                    if context.get("execution_mode") == "eval_only"
                }
                graph_ids = {
                    key
                    for key, context in plan_native_runs.items()
                    if context.get("execution_mode") == "graph"
                }
                generated_ids = set(plan_native_runs) - eval_ids - graph_ids
                if (
                    input.base_eval_only
                    or graph_ids != set(input.agent_config_ids)
                    or generated_ids != set(input.prompt_config_ids)
                    or graph_ids & generated_ids
                    or (input.eval_only and (generated_ids or graph_ids))
                    or (not input.eval_only and (eval_ids or input.edt_ids))
                ):
                    raise ValueError(
                        "A native subset must contain exactly its admitted target/evaluator plan"
                    )
                first = next(iter(plan_native_runs.values()))
                pending_polls = 0
                while True:
                    admission = await workflow.execute_activity(
                        "setup_experiment_activity",
                        SetupExperimentInput(
                            experiment_id=input.experiment_id,
                            native_runs=plan_native_runs,
                            admission_only=True,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                    phase = get_result_field(admission, "status")
                    if phase == "ADMISSION_CANCELLED":
                        return RerunCellsV2WorkflowOutput(
                            experiment_id=input.experiment_id,
                            status="CANCELLED",
                            total_rows_processed=0,
                            failed_rows=0,
                        )
                    if phase == "READY":
                        break
                    if phase != "ADMISSION_PENDING":
                        raise RuntimeError(
                            "Native admission acknowledgement is unavailable"
                        )
                    pending_polls += 1
                    if pending_polls >= 120:
                        # Bound history without replacing the committed plan.
                        workflow.continue_as_new(
                            input,
                            memo={
                                "experiment_submission_id": first["plan_id"],
                                "execution_plan_hash": first["plan_hash"],
                            },
                        )
                    await workflow.sleep(timedelta(seconds=30))

            # Step 1: Mark experiment RUNNING (no eval column reset)
            mark_result = await workflow.execute_activity(
                "mark_experiment_running_activity",
                MarkExperimentRunningInput(
                    experiment_id=input.experiment_id,
                    refuse_if_stopped=True,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=SETUP_RETRY_POLICY,
            )

            mark_status = get_result_field(mark_result, "status")
            if mark_status == "CANCELLED":
                await _run_stop_experiment_cleanup(input.experiment_id)
                return RerunCellsV2WorkflowOutput(
                    experiment_id=input.experiment_id,
                    status="CANCELLED",
                    total_rows_processed=total_rows_processed,
                    failed_rows=total_failed_rows,
                )

            if mark_status != "READY":
                raise Exception(
                    f"Failed to mark experiment running: "
                    f"{get_result_field(mark_result, 'error', 'unknown')}"
                )

            dataset_id = input.dataset_id

            # Step 2: Analyze eval dependencies
            eval_template_ids = input.eval_template_ids
            dependent_eval_ids = []
            independent_eval_ids = []

            if eval_template_ids:
                deps_result = await workflow.execute_activity(
                    "analyze_dependencies_activity",
                    AnalyzeDependenciesInput(
                        experiment_id=input.experiment_id,
                        eval_template_ids=eval_template_ids,
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
                dependent_eval_ids = get_result_field(
                    deps_result, "dependent_eval_ids", []
                )
                independent_eval_ids = get_result_field(
                    deps_result, "independent_eval_ids", []
                )

            # All evals should run in child workflows for per-EDT columns
            all_child_eval_ids = dependent_eval_ids + independent_eval_ids

            if input.eval_only:
                # Native eval-only work uses the same row receipts and finalizer;
                # its child reads pinned output, never runs prompt generation.
                eval_tasks = []
                native_eval_handles = []
                for target_key, context in sorted(plan_native_runs.items()):
                    native_run_id, native_execution_id = _resolve_native_run_for_config(
                        native_runs, context["config_id"]
                    )
                    handle = await workflow.start_child_workflow(
                        ProcessPromptV2Workflow.run,
                        ProcessPromptV2WorkflowInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            experiment_prompt_config_id=context["config_id"],
                            native_context=context,
                            eval_template_ids=input.eval_template_ids,
                            max_concurrent_rows=input.max_concurrent_rows,
                            task_queue=input.task_queue,
                            native_run_id=native_run_id,
                            native_execution_id=native_execution_id,
                        ),
                        id=(
                            f"rerun-eval-v2-{input.experiment_id}-"
                            f"{context['plan_id']}-{target_key}"
                        ),
                        task_queue=input.task_queue,
                    )
                    native_eval_handles.append(handle)
                row_ids = input.row_ids
                selected_stored_outputs = any(
                    context.get("selected_stored_outputs")
                    for context in plan_native_runs.values()
                )

                if not input.base_eval_only and not selected_stored_outputs:
                    # Per-EDT evals: resolve EDT columns and run
                    edt_cols_result = await workflow.execute_activity(
                        "resolve_edt_columns_activity",
                        ResolveEdtColumnsInput(
                            experiment_id=input.experiment_id,
                            edt_ids=input.edt_ids,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                    edt_column_ids = get_result_field(
                        edt_cols_result, "edt_column_ids", []
                    )
                    edt_row_ids = get_result_field(edt_cols_result, "row_ids", [])
                    row_ids = input.row_ids if input.row_ids else edt_row_ids

                    native_output_ids = {
                        context.get("output_column_id")
                        for context in plan_native_runs.values()
                    }
                    for col_id in edt_column_ids:
                        if col_id in native_output_ids:
                            continue
                        for eval_tid in input.eval_template_ids:
                            eval_tasks.append(
                                workflow.execute_activity(
                                    "process_batch_template_eval_activity",
                                    ProcessBatchEvalInput(
                                        row_ids=row_ids,
                                        column_id=col_id,
                                        dataset_id=dataset_id,
                                        experiment_id=input.experiment_id,
                                        eval_template_id=eval_tid,
                                        # Stop between batches after a Stop.
                                        rows_per_batch=10,
                                    ),
                                    start_to_close_timeout=timedelta(hours=12),
                                    heartbeat_timeout=timedelta(minutes=5),
                                    retry_policy=ROW_PROCESSING_RETRY_POLICY,
                                )
                            )

                # Explicit stored selections dispatch only their sealed native targets.
                # Unmarked bulk/base requests keep their existing evaluation scope.
                base_eval_ids = (
                    [] if selected_stored_outputs else input.eval_template_ids
                )
                for eval_tid in base_eval_ids:
                    eval_tasks.append(
                        workflow.execute_activity(
                            "run_base_evaluation_activity",
                            RunEvaluationInput(
                                experiment_id=input.experiment_id,
                                dataset_id=dataset_id,
                                eval_template_id=eval_tid,
                                row_ids=row_ids,
                            ),
                            start_to_close_timeout=timedelta(hours=12),
                            heartbeat_timeout=timedelta(minutes=5),
                            retry_policy=ROW_PROCESSING_RETRY_POLICY,
                        )
                    )

                eval_results = await asyncio.gather(
                    *native_eval_handles, *eval_tasks, return_exceptions=True
                )
                for result in eval_results[: len(native_eval_handles)]:
                    if isinstance(result, BaseException):
                        raise RuntimeError(
                            "Native evaluator evidence did not finish"
                        ) from result
                    total_rows_processed += get_result_field(
                        result, "completed_rows", 0
                    )
                    total_failed_rows += get_result_field(result, "failed_rows", 0)

            else:
                # Step 3: Start child workflows per EPC with rerun_row_ids
                prompt_handles = []
                for idx, epc_id in enumerate(input.prompt_config_ids):
                    native_context = plan_native_runs.get(epc_id)
                    native_run_id, native_execution_id = _resolve_native_run_for_config(
                        native_runs, epc_id
                    )
                    config_rows = input.row_ids
                    if native_context is None and input.row_ids_by_config is not None:
                        config_rows = input.row_ids_by_config.get(epc_id, [])
                        if not config_rows:
                            continue
                    if native_context is None:
                        wf_id = (
                            f"rerun-prompt-v2-{input.experiment_id}-{idx}-{epc_id[:8]}"
                        )
                        # Preserve recorded child IDs on pre-patch history replay.
                        if workflow.patched("legacy-rerun-parent-child-id-v1"):
                            parent_wf_id = _safe_workflow_id()
                            if parent_wf_id:
                                wf_id = f"{wf_id}-{parent_wf_id}"
                    else:
                        # Plan identity keeps retries and later plans distinct.
                        wf_id = (
                            f"rerun-prompt-v2-{input.experiment_id}-"
                            f"{native_context['plan_id']}-{idx}-{epc_id[:8]}"
                        )
                    handle = await workflow.start_child_workflow(
                        ProcessPromptV2Workflow.run,
                        ProcessPromptV2WorkflowInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            experiment_prompt_config_id=epc_id,
                            native_context=native_context,
                            eval_template_ids=all_child_eval_ids,
                            max_concurrent_rows=input.max_concurrent_rows,
                            task_queue=input.task_queue,
                            # Native rows/failed-only were resolved at admission.
                            rerun_row_ids=[] if native_context else config_rows,
                            failed_only=False if native_context else input.failed_only,
                            native_run_id=native_run_id,
                            native_execution_id=native_execution_id,
                        ),
                        id=wf_id,
                        task_queue=input.task_queue,
                    )
                    prompt_handles.append(handle)

                # Step 3b: Start child workflows per EAC with rerun_row_ids
                agent_handles = []
                for idx, eac_id in enumerate(input.agent_config_ids):
                    native_context = plan_native_runs.get(eac_id)
                    config_rows = input.row_ids
                    if native_context is None and input.row_ids_by_config is not None:
                        config_rows = input.row_ids_by_config.get(eac_id, [])
                        if not config_rows:
                            continue
                    wf_id = (
                        f"rerun-agent-{input.experiment_id}-{native_context['plan_id']}-{eac_id}"
                        if native_context
                        else f"rerun-agent-{input.experiment_id}-{idx}-{eac_id[:8]}"
                    )
                    # Native plan IDs and pre-patch history IDs stay unchanged.
                    if not native_context and workflow.patched(
                        "legacy-rerun-parent-child-id-v1"
                    ):
                        parent_wf_id = _safe_workflow_id()
                        if parent_wf_id:
                            wf_id = f"{wf_id}-{parent_wf_id}"
                    handle = await workflow.start_child_workflow(
                        ProcessAgentWorkflow.run,
                        ProcessAgentWorkflowInput(
                            experiment_id=input.experiment_id,
                            dataset_id=dataset_id,
                            experiment_agent_config_id=eac_id,
                            native_context=native_context,
                            eval_template_ids=all_child_eval_ids,
                            max_concurrent_rows=input.max_concurrent_rows,
                            task_queue=input.task_queue,
                            rerun_row_ids=[] if native_context else config_rows,
                            failed_only=False if native_context else input.failed_only,
                        ),
                        id=wf_id,
                        task_queue=input.task_queue,
                    )
                    agent_handles.append(handle)

                # Step 4: Wait for all
                all_results = await asyncio.gather(
                    *prompt_handles,
                    *agent_handles,
                    return_exceptions=True,
                )

                # A failed child is not terminal canonical trial evidence.
                for epc_id, result in zip(
                    input.prompt_config_ids,
                    all_results[: len(prompt_handles)],
                    strict=False,
                ):
                    if epc_id in plan_native_runs and isinstance(result, BaseException):
                        raise RuntimeError(
                            "Native prompt evidence did not finish"
                        ) from result

                for eac_id, result in zip(
                    input.agent_config_ids,
                    all_results[
                        len(prompt_handles) : len(prompt_handles) + len(agent_handles)
                    ],
                    strict=False,
                ):
                    if eac_id in plan_native_runs and isinstance(result, BaseException):
                        raise RuntimeError(
                            "Native graph evidence did not finish"
                        ) from result

                for result in all_results:
                    if isinstance(result, Exception):
                        total_failed_rows += 1
                    else:
                        total_rows_processed += get_result_field(
                            result, "completed_rows", 0
                        )
                        total_failed_rows += get_result_field(result, "failed_rows", 0)

            # Step 5: Check final experiment status
            status_result = await workflow.execute_activity(
                "check_experiment_status_activity",
                CheckStatusInput(
                    entity_type="experiment",
                    entity_id=input.experiment_id,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STATUS_CHECK_RETRY_POLICY,
            )

            final_status = get_result_field(status_result, "status", "UNKNOWN")

            return RerunCellsV2WorkflowOutput(
                experiment_id=input.experiment_id,
                status=final_status,
                total_rows_processed=total_rows_processed,
                failed_rows=total_failed_rows,
            )

        except asyncio.CancelledError:
            # Handle Temporal cancellation (from handle.cancel())
            # Shield the cleanup activity so it isn't cancelled too.
            try:
                await asyncio.shield(
                    workflow.execute_activity(
                        "stop_experiment_cleanup_activity",
                        StopExperimentCleanupInput(
                            experiment_id=input.experiment_id,
                            native_runs=plan_native_runs,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                )
            except Exception:
                pass

            return RerunCellsV2WorkflowOutput(
                experiment_id=input.experiment_id,
                status="CANCELLED",
                total_rows_processed=total_rows_processed,
                failed_rows=total_failed_rows,
            )

        except Exception as e:
            if _is_cancellation_error(e):
                await _run_stop_experiment_cleanup(input.experiment_id)
                return RerunCellsV2WorkflowOutput(
                    experiment_id=input.experiment_id,
                    status="CANCELLED",
                    total_rows_processed=total_rows_processed,
                    failed_rows=total_failed_rows,
                )
            if plan_native_runs:
                # Abort unfinished native runs; never report partial evidence
                # as a successful bridge. An unconfirmed draft stays untouched.
                try:
                    await workflow.execute_activity(
                        "cleanup_running_cells_activity",
                        CleanupRunningCellsInput(
                            experiment_id=input.experiment_id,
                            native_runs=plan_native_runs,
                        ),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
                except Exception:  # noqa: BLE001, S110
                    pass

            # On failure, mark experiment as failed
            try:
                if not plan_native_runs:
                    await workflow.execute_activity(
                        "mark_experiment_failed_activity",
                        input.experiment_id,
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=SETUP_RETRY_POLICY,
                    )
            except Exception:
                pass

            raise


# A look that fails is taken again: the rerun was accepted, so a restart of the
# database or of this service must not lose it.
WAITING_RERUN_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=60,
    backoff_coefficient=2.0,
)
# How long a run may have no workflow before it counts as lost.
LOST_RUN_AFTER = timedelta(minutes=2)


@workflow.defn
class WaitThenRerunWorkflow:
    """Starts an accepted rerun when the run that is going has ended.

    A Stop cancels it like any other rerun, and ends the note that it waits.
    It ran nothing, so there is nothing else to clean up.
    """

    @workflow.run
    async def run(self, input: WaitThenRerunInput) -> str:
        info = workflow.info()
        pause = 2.0
        quiet_since = None
        for _ in range(300):
            outcome: str = await workflow.execute_activity(
                "start_waiting_rerun_activity",
                StartWaitingRerunInput(
                    rerun=input,
                    execution_key=f"{info.workflow_id}:{info.run_id}",
                    take_over=(
                        quiet_since is not None
                        and workflow.now() - quiet_since >= LOST_RUN_AFTER
                    ),
                ),
                result_type=str,
                start_to_close_timeout=timedelta(minutes=10),
                retry_policy=WAITING_RERUN_RETRY_POLICY,
            )
            if outcome == "DONE":
                return outcome
            if outcome != "QUIET":
                quiet_since = None
            elif quiet_since is None:
                quiet_since = workflow.now()
            await workflow.sleep(timedelta(seconds=pause))
            pause = min(pause * 1.5, 10.0)
        # Bound the history of a long wait.
        workflow.continue_as_new(input)


# Export workflows
__all__ = [
    "RunExperimentInput",
    "RunExperimentOutput",
    "ProcessPromptWorkflowInput",
    "ProcessPromptWorkflowOutput",
    "ProcessPromptWorkflow",
    "RunExperimentWorkflow",
    # V2
    "ProcessPromptV2WorkflowInput",
    "ProcessPromptV2WorkflowOutput",
    "ProcessPromptV2Workflow",
    "ProcessAgentWorkflowInput",
    "ProcessAgentWorkflowOutput",
    "ProcessAgentWorkflow",
    "RunExperimentV2Workflow",
    # Rerun cells
    "RerunCellsV2Workflow",
    "RerunCellsV2WorkflowInput",
    "RerunCellsV2WorkflowOutput",
    "WaitThenRerunWorkflow",
]


# A timeout or worker loss can follow an externally committed POST. Activity
# delivery retries must never turn an unknown outcome into another request.
HTTP_REQUEST_RETRY_POLICY = RetryPolicy(maximum_attempts=1)
# How often a running voice call is read.
VOICE_POLL_SECONDS = 20


@workflow.defn
class ProcessHttpSourceWorkflow:
    @workflow.run
    async def run(self, input: HttpSourceWorkflowInput) -> dict:
        identity = HttpSourceInput(
            input.experiment_id, input.source_id, input.admission_id
        )
        plan = await workflow.execute_activity(
            "setup_http_source_activity",
            identity,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=SETUP_RETRY_POLICY,
        )
        column_id = get_result_field(plan, "column_id")
        dataset_id = get_result_field(plan, "dataset_id")
        row_ids = get_result_field(plan, "row_ids", [])
        http_context = {
            "experiment_id": input.experiment_id,
            "source_id": input.source_id,
            "admission_id": input.admission_id,
            "dataset_id": dataset_id,
            "column_id": column_id,
        }
        width = max(1, min(input.max_concurrent_rows, 32))

        async def run_row(row_id):
            request = HttpRowInput(
                input.experiment_id, input.source_id, input.admission_id, row_id
            )
            try:
                result = await workflow.execute_activity(
                    "process_http_row_activity",
                    request,
                    start_to_close_timeout=timedelta(seconds=90),
                    retry_policy=HTTP_REQUEST_RETRY_POLICY,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                result = {"status": "BLOCKED"}
            # A voice call takes minutes: the row activity only started it.
            # Read the call on a timer (idempotent, never starts a call) until
            # the row is terminal; the activity enforces the row's deadline.
            while get_result_field(result, "status") == "RUNNING":
                await workflow.sleep(timedelta(seconds=VOICE_POLL_SECONDS))
                result = await workflow.execute_activity(
                    "settle_voice_row_activity",
                    request,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            if get_result_field(result, "status") == "BLOCKED":
                # A duplicate is not success. Recover only a committed terminal
                # result, or record an unknown outcome without calling HTTP.
                result = await workflow.execute_activity(
                    "settle_http_row_activity",
                    request,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=SETUP_RETRY_POLICY,
                )
            if get_result_field(result, "status") not in {"COMPLETED", "FAILED"}:
                raise RuntimeError("HTTP attempt has no terminal evidence")
            return row_id, get_result_field(result, "status")

        for offset in range(0, len(row_ids), width):
            outcomes = await asyncio.gather(
                *(run_row(row) for row in row_ids[offset : offset + width])
            )
            succeeded = [row for row, status in outcomes if status == "COMPLETED"]
            failed = [row for row, status in outcomes if status == "FAILED"]
            for eval_id in input.eval_template_ids:
                if succeeded:
                    result = await workflow.execute_activity(
                        "process_batch_template_eval_activity",
                        ProcessBatchEvalInput(
                            succeeded,
                            column_id,
                            dataset_id,
                            input.experiment_id,
                            eval_id,
                            http_context=http_context,
                        ),
                        start_to_close_timeout=timedelta(hours=12),
                        heartbeat_timeout=timedelta(minutes=5),
                        retry_policy=ROW_PROCESSING_RETRY_POLICY,
                    )
                    if get_result_field(result, "status") != "COMPLETED":
                        raise RuntimeError("HTTP output evaluation did not complete")
            if failed and input.eval_template_ids:
                result = await workflow.execute_activity(
                    "create_error_eval_cells_activity",
                    CreateErrorEvalCellsInput(
                        failed,
                        column_id,
                        dataset_id,
                        input.experiment_id,
                        input.eval_template_ids,
                        "Evaluation skipped: HTTP source failed. Check the row error before rerunning.",
                        http_context=http_context,
                    ),
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=SETUP_RETRY_POLICY,
                )
                if get_result_field(result, "status") != "COMPLETED":
                    raise RuntimeError("HTTP failed-row policy did not settle")
        result = await workflow.execute_activity(
            "finish_http_source_activity",
            identity,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=SETUP_RETRY_POLICY,
        )
        await workflow.execute_activity(
            "check_experiment_dataset_status_activity",
            CheckStatusInput(
                entity_type="experiment_dataset", entity_id=input.source_id
            ),
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=STATUS_CHECK_RETRY_POLICY,
        )
        return result  # type: ignore[no-any-return]
