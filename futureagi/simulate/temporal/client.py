"""
Client helpers for starting Temporal workflows from Django views/services.

Provides async-to-sync wrappers for starting test execution workflows.
"""

import asyncio
from collections.abc import Sequence
from datetime import timedelta

import structlog
from asgiref.sync import async_to_sync

from simulate.temporal.constants import (
    QUEUE_DEFAULT,
    QUEUE_L,
    QUEUE_RUNNER,
    RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX,
    RERUN_COORDINATOR_WORKFLOW_ID_PREFIX,
    SIMULATION_RUNNER_WORKFLOW_ID_PREFIX,
    TEST_EXECUTION_WORKFLOW_ID_PREFIX,
)
from simulate.temporal.types.rerun import MergeCallsSignal, RerunCoordinatorInput
from simulate.temporal.types.test_execution import TestExecutionInput

logger = structlog.get_logger(__name__)


def start_test_execution_workflow(
    test_execution_id: str,
    run_test_id: str,
    org_id: str,
    scenario_ids: list[str],
    simulator_id: str | None = None,
) -> str:
    """
    Start a TestExecutionWorkflow from sync Django code.

    Args:
        test_execution_id: UUID of the TestExecution record
        run_test_id: UUID of the RunTest
        org_id: Organization ID
        scenario_ids: List of scenario IDs to execute
        simulator_id: Optional simulator agent ID

    Returns:
        Workflow ID of the started workflow

    Raises:
        Exception if workflow fails to start
    """
    return async_to_sync(_start_test_execution_workflow_async)(
        test_execution_id=test_execution_id,
        run_test_id=run_test_id,
        org_id=org_id,
        scenario_ids=scenario_ids,
        simulator_id=simulator_id,
    )


async def _start_test_execution_workflow_async(
    test_execution_id: str,
    run_test_id: str,
    org_id: str,
    scenario_ids: list[str],
    simulator_id: str | None = None,
) -> str:
    """Async implementation for starting test execution workflow."""
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.workflows.test_execution_workflow import (
        TestExecutionWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()

    workflow_id = f"{TEST_EXECUTION_WORKFLOW_ID_PREFIX}-{test_execution_id}"

    logger.info(
        f"Starting TestExecutionWorkflow: {workflow_id}, scenarios={len(scenario_ids)}"
    )

    await client.start_workflow(
        TestExecutionWorkflow.run,
        TestExecutionInput(
            test_execution_id=test_execution_id,
            run_test_id=run_test_id,
            org_id=org_id,
            scenario_ids=scenario_ids,
            simulator_id=simulator_id,
        ),
        id=workflow_id,
        task_queue=QUEUE_L,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )

    logger.info(f"Started TestExecutionWorkflow: {workflow_id}")

    return workflow_id


def start_simulation_runner_workflow(
    test_execution_id: str,
    run_test_id: str,
    org_id: str,
    scenario_ids: list[str],
    mode: str = "chat",
    simulator_id: str | None = None,
    call_execution_ids: list[str] | None = None,
) -> str:
    """Start a hosted SimulationRunnerWorkflow from sync Django code.

    Unlike ``start_test_execution_workflow`` this does not launch native
    per-call workflows — it dispatches the released SDK to the simulation-runner
    worker, which submits results back through the ALK ingestion API.

    ``call_execution_ids`` scopes a rerun to only the given calls (the job builds
    just their cases); omit it for a full-execution run.
    """
    return async_to_sync(_start_simulation_runner_workflow_async)(
        test_execution_id=test_execution_id,
        run_test_id=run_test_id,
        org_id=org_id,
        scenario_ids=scenario_ids,
        mode=mode,
        simulator_id=simulator_id,
        call_execution_ids=call_execution_ids,
    )


async def _start_simulation_runner_workflow_async(
    test_execution_id: str,
    run_test_id: str,
    org_id: str,
    scenario_ids: list[str],
    mode: str = "chat",
    simulator_id: str | None = None,
    call_execution_ids: list[str] | None = None,
) -> str:
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.hosted_runner import SimulationRunnerInput
    from simulate.temporal.workflows.simulation_runner_workflow import (
        SimulationRunnerWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"{SIMULATION_RUNNER_WORKFLOW_ID_PREFIX}-{test_execution_id}"

    await client.start_workflow(
        SimulationRunnerWorkflow.run,
        SimulationRunnerInput(
            test_execution_id=test_execution_id,
            run_test_id=run_test_id,
            org_id=org_id,
            scenario_ids=scenario_ids,
            mode=mode,
            simulator_id=simulator_id,
            call_execution_ids=list(call_execution_ids or []),
        ),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )

    logger.info(f"Started SimulationRunnerWorkflow: {workflow_id}")
    return workflow_id


def get_test_execution_status(test_execution_id: str) -> dict:
    """
    Query TestExecutionWorkflow status.

    Args:
        test_execution_id: UUID of the TestExecution

    Returns:
        Status dict with progress information
    """
    return async_to_sync(_get_test_execution_status_async)(test_execution_id)


async def _get_test_execution_status_async(test_execution_id: str) -> dict:
    """Async implementation for querying workflow status."""
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"{TEST_EXECUTION_WORKFLOW_ID_PREFIX}-{test_execution_id}"

    try:
        handle = client.get_workflow_handle(workflow_id)
        status = await handle.query("get_status")
        status_dict = status.__dict__ if hasattr(status, "__dict__") else status
        return {
            "source": "temporal",
            "workflow_id": workflow_id,
            **status_dict,
        }
    except Exception as e:
        logger.warning(f"Could not query workflow status: {str(e)}")
        return {
            "source": "temporal",
            "workflow_id": workflow_id,
            "error": str(e),
        }


def cancel_test_execution(test_execution_id: str) -> bool:
    """
    Cancel a running TestExecutionWorkflow.

    Args:
        test_execution_id: UUID of the TestExecution

    Returns:
        True if cancellation signal sent successfully
    """
    return async_to_sync(_cancel_test_execution_async)(test_execution_id)


def cancel_simulation_runner_workflow(test_execution_id: str) -> bool:
    """Cancel the hosted runner workflow for a test execution."""
    return async_to_sync(_cancel_simulation_runner_workflow_async)(test_execution_id)


async def _cancel_simulation_runner_workflow_async(test_execution_id: str) -> bool:
    """Async implementation for cancelling a hosted runner workflow."""
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"{SIMULATION_RUNNER_WORKFLOW_ID_PREFIX}-{test_execution_id}"
    return await _cancel_with_retries(client, workflow_id)


async def _cancel_test_execution_async(test_execution_id: str) -> bool:
    """Async implementation for cancelling workflow using Temporal's cancellation.

    Retries on transient errors (h2 protocol, timeout) to avoid silent fallback
    to DB-only cancellation which doesn't stop the Temporal workflows.
    """
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"{TEST_EXECUTION_WORKFLOW_ID_PREFIX}-{test_execution_id}"

    return await _cancel_with_retries(client, workflow_id)


def cancel_workflow(workflow_id: str, cancel_signal: str | None = None) -> bool:
    """
    Cancel a Temporal workflow by its full workflow ID.

    Works for any workflow type (TestExecution, RerunCoordinator, etc.).

    Args:
        workflow_id: Full Temporal workflow ID.
        cancel_signal: Optional cooperative cancel signal name to send before
            handle.cancel(). This sets a flag in the workflow for immediate
            loop exit, while handle.cancel() raises CancelledError at the
            next await as a safety net.
    """
    return async_to_sync(_cancel_workflow_async)(workflow_id, cancel_signal)


async def _cancel_workflow_async(
    workflow_id: str, cancel_signal: str | None = None
) -> bool:
    """Async implementation for cancelling any workflow by ID.

    TODO: Re-evaluate cooperative signal for outbound call flow.
    Previously sent cooperative signal + handle.cancel(), but sending both
    caused a double-CancelledError that aborted _handle_cancellation cleanup.
    Using handle.cancel() alone for now.
    """
    from tfc.temporal.common.client import get_client

    client = await get_client()

    # TODO: cooperative signal disabled — see docstring above.
    # if cancel_signal:
    #     try:
    #         handle = client.get_workflow_handle(workflow_id)
    #         await handle.signal(cancel_signal)
    #         return True
    #     except Exception:
    #         pass  # fall through to handle.cancel()

    return await _cancel_with_retries(client, workflow_id)


async def _cancel_with_retries(client, workflow_id: str, max_retries: int = 3) -> bool:
    """Cancel a workflow with retries on transient errors.

    Transient RPC failures (UNAVAILABLE, DEADLINE_EXCEEDED, RESOURCE_EXHAUSTED,
    ABORTED) are retried, because failing to cancel means workflows keep
    running and overwrite the CANCELLED status in DB. Retry decisions use the
    Temporal RPC status, never the exception message; any other error returns
    False at once.
    """
    from temporalio.service import RPCError, RPCStatusCode

    retryable_statuses = {
        RPCStatusCode.UNAVAILABLE,
        RPCStatusCode.DEADLINE_EXCEEDED,
        RPCStatusCode.RESOURCE_EXHAUSTED,
        RPCStatusCode.ABORTED,
    }
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            handle = client.get_workflow_handle(workflow_id)
            await handle.cancel()
            logger.info(f"Cancelled workflow: {workflow_id}")
            return True
        except RPCError as e:
            last_error = e
            is_transient = e.status in retryable_statuses
            if is_transient and attempt < max_retries - 1:
                wait = (attempt + 1) * 2  # 2s, 4s
                logger.warning(
                    f"Transient error cancelling {workflow_id} (attempt {attempt + 1}), "
                    f"retrying in {wait}s: {e}"
                )
                await asyncio.sleep(wait)
                continue
            # Non-transient or final attempt
            logger.warning(f"Could not cancel workflow {workflow_id}: {e}")
            return False
        except Exception as e:
            last_error = e
            logger.warning(
                "workflow_cancel_failed", workflow_id=workflow_id, error=str(e)
            )
            return False

    logger.warning(
        f"Failed to cancel workflow {workflow_id} after {max_retries} attempts: {last_error}"
    )
    return False


async def _terminate_with_retries(
    client, workflow_id: str, *, reason: str, max_retries: int = 3
) -> tuple[bool, bool]:
    """Terminate a workflow with retries on transient RPC errors.

    Returns ``(stopped, existed)``. ``NOT_FOUND`` returns ``(True, False)``;
    ``FAILED_PRECONDITION`` (already closed) returns ``(True, True)``.
    """
    from temporalio.exceptions import TemporalError
    from temporalio.service import RPCError, RPCStatusCode

    retryable_statuses = {
        RPCStatusCode.UNAVAILABLE,
        RPCStatusCode.DEADLINE_EXCEEDED,
        RPCStatusCode.RESOURCE_EXHAUSTED,
        RPCStatusCode.ABORTED,
    }
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            handle = client.get_workflow_handle(workflow_id)
            await handle.terminate(reason=reason)
            logger.info("terminated_workflow", workflow_id=workflow_id, reason=reason)
            return True, True
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return True, False
            if e.status == RPCStatusCode.FAILED_PRECONDITION:
                return True, True
            last_error = e
            if e.status in retryable_statuses and attempt < max_retries - 1:
                wait = (attempt + 1) * 2
                logger.warning(
                    "transient_error_terminating_workflow",
                    workflow_id=workflow_id,
                    attempt=attempt + 1,
                    wait_seconds=wait,
                    error=str(e),
                )
                await asyncio.sleep(wait)
                continue
            logger.warning(
                "could_not_terminate_workflow",
                workflow_id=workflow_id,
                error=str(e),
            )
            return False, True
        except (OSError, RuntimeError, TemporalError) as e:
            last_error = e
            logger.warning(
                "workflow_terminate_failed",
                workflow_id=workflow_id,
                error=str(e),
            )
            return False, True

    logger.warning(
        "failed_to_terminate_workflow",
        workflow_id=workflow_id,
        attempts=max_retries,
        error=str(last_error),
    )
    return False, True


def terminate_eval_only_rerun_workflow(
    workflow_id: str,
    *,
    call_execution_ids: Sequence[str] = (),
    rerun_id: str | None = None,
    child_workflow_ids: Sequence[str] = (),
    reason: str = "eval-only rerun aborted before dispatch was recorded",
) -> bool:
    """Terminate an unrecorded eval-only coordinator and any children it already launched.

    Uses synchronous Temporal termination rather than cooperative cancellation so an
    already-started eval-only child cannot enter its failure handler after the request
    returns and overwrite restored platform verdicts. Safe because eval-only workflows
    hold no call, room, or rate-limit slot resources.
    """
    return async_to_sync(_terminate_eval_only_rerun_workflow_async)(
        workflow_id,
        call_execution_ids=call_execution_ids,
        rerun_id=rerun_id,
        child_workflow_ids=child_workflow_ids,
        reason=reason,
    )


async def _terminate_eval_only_rerun_workflow_async(
    workflow_id: str,
    *,
    call_execution_ids: Sequence[str] = (),
    rerun_id: str | None = None,
    child_workflow_ids: Sequence[str] = (),
    reason: str = "eval-only rerun aborted before dispatch was recorded",
) -> bool:
    from temporalio.exceptions import TemporalError
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    parent_stopped, parent_existed = await _terminate_with_retries(
        client, workflow_id, reason=reason
    )
    if not parent_stopped:
        return False

    resolved_child_workflow_ids: list[str] = []
    history_fetched = False
    try:
        history = await client.get_workflow_handle(workflow_id).fetch_history()
        history_fetched = True
        seen: set[str] = set()
        for event in history.events:
            if event.HasField(
                "start_child_workflow_execution_initiated_event_attributes"
            ):
                child_wf_id = event.start_child_workflow_execution_initiated_event_attributes.workflow_id
                if child_wf_id and child_wf_id not in seen:
                    seen.add(child_wf_id)
                    resolved_child_workflow_ids.append(child_wf_id)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND and not parent_existed:
            return True
        logger.warning(
            "eval_only_rerun_fetch_history_failed",
            workflow_id=workflow_id,
            error=str(exc),
        )
    except (OSError, RuntimeError, TemporalError) as exc:
        logger.warning(
            "eval_only_rerun_fetch_history_failed",
            workflow_id=workflow_id,
            error=str(exc),
        )

    if not history_fetched:
        fallback_seen: set[str] = set()
        for child_wf_id in child_workflow_ids:
            if child_wf_id and child_wf_id not in fallback_seen:
                fallback_seen.add(child_wf_id)
                resolved_child_workflow_ids.append(child_wf_id)
        if call_execution_ids:
            resolved_rerun_id = rerun_id or workflow_id.rsplit("-", 1)[-1]
            if resolved_rerun_id:
                for call_id in call_execution_ids:
                    base_wf_id = (
                        f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-"
                        f"{call_id}-{resolved_rerun_id}"
                    )
                    if base_wf_id not in fallback_seen:
                        fallback_seen.add(base_wf_id)
                        resolved_child_workflow_ids.append(base_wf_id)

    if not resolved_child_workflow_ids:
        return True

    sem = asyncio.Semaphore(20)

    async def _terminate_child(child_wf_id: str) -> bool:
        async with sem:
            stopped, _ = await _terminate_with_retries(
                client, child_wf_id, reason=reason
            )
            return stopped

    results = await asyncio.gather(
        *(_terminate_child(child_wf_id) for child_wf_id in resolved_child_workflow_ids)
    )
    return all(results)


def _validate_rerun_id_args(
    rerun_id: str | None, active_workflow_id: str | None
) -> None:
    if rerun_id is None:
        return
    if not isinstance(rerun_id, str) or not rerun_id or "-" in rerun_id:
        raise ValueError("rerun_id must be a non-empty hyphen-free string")
    if active_workflow_id:
        raise ValueError("rerun_id cannot be combined with active_workflow_id")


def rerun_call_executions(
    test_execution_id: str,
    call_execution_ids: list[str],
    org_id: str,
    workspace_id: str,
    eval_only: bool = False,
    active_workflow_id: str | None = None,
    rerun_id: str | None = None,
) -> dict:
    """
    Rerun specific call executions via RerunCoordinatorWorkflow.

    Creates a real parent workflow that receives completion signals
    from child CallExecutionWorkflows. This fixes the issue where
    the old implementation used a pseudo-parent that never existed.

    Implements merge strategy: if there's an active rerun workflow for this
    TestExecution with matching eval_only mode, new calls are merged into it
    via signal instead of starting a new workflow.

    Args:
        test_execution_id: UUID of the parent TestExecution
        call_execution_ids: List of CallExecution IDs to rerun
        org_id: Organization ID
        workspace_id: Workspace ID
        eval_only: If True, only rerun evaluations (no call execution)
        active_workflow_id: Optional workflow ID of active rerun to merge into
        rerun_id: Optional caller-generated hyphen-free rerun identifier

    Returns:
        Dict with workflow_id, rerun_id, and rerun details.
        Includes 'merged': True if calls were merged into existing workflow.
    """
    _validate_rerun_id_args(rerun_id, active_workflow_id)
    return async_to_sync(_rerun_call_executions_async)(
        test_execution_id=test_execution_id,
        call_execution_ids=call_execution_ids,
        org_id=org_id,
        workspace_id=workspace_id,
        eval_only=eval_only,
        active_workflow_id=active_workflow_id,
        rerun_id=rerun_id,
    )


async def _rerun_call_executions_async(
    test_execution_id: str,
    call_execution_ids: list[str],
    org_id: str,
    workspace_id: str,
    eval_only: bool = False,
    active_workflow_id: str | None = None,
    rerun_id: str | None = None,
) -> dict:
    """
    Async implementation for rerunning call executions.

    Implements merge strategy: if there's an active rerun workflow for this
    TestExecution with matching eval_only mode, merge the new calls into it
    instead of starting a new workflow.
    """
    import time

    from temporalio.common import WorkflowIDReusePolicy
    from temporalio.service import RPCError

    from simulate.services.call_rerun import is_eval_only_coordinator_workflow_id
    from simulate.temporal.workflows.rerun_coordinator_workflow import (
        RerunCoordinatorWorkflow,
    )
    from tfc.temporal.common.client import get_client

    _validate_rerun_id_args(rerun_id, active_workflow_id)
    client = await get_client()

    # Check if there's an active rerun workflow we can merge into (same mode only)
    if (
        active_workflow_id
        and is_eval_only_coordinator_workflow_id(active_workflow_id) == eval_only
    ):
        try:
            handle = client.get_workflow_handle(active_workflow_id)
            # Check if workflow is still running by querying its status
            status = await handle.query("get_status")

            # If workflow is in a terminal state, we can't merge - start new
            terminal_states = [
                "COMPLETED",
                "FAILED",
                "CANCELLED",
                "completed",
                "failed",
                "cancelled",
            ]
            workflow_status = getattr(status, "status", None)

            if workflow_status not in terminal_states:
                # Workflow is still running - send merge signal
                logger.info(
                    "merging_calls_into_existing_rerun",
                    workflow_id=active_workflow_id,
                    test_execution_id=test_execution_id,
                    call_count=len(call_execution_ids),
                    eval_only=eval_only,
                )

                await handle.signal(
                    "merge_calls",
                    MergeCallsSignal(
                        call_execution_ids=call_execution_ids,
                        eval_only=eval_only,
                    ),
                )

                logger.info(
                    "merged_calls_into_existing_rerun",
                    workflow_id=active_workflow_id,
                    test_execution_id=test_execution_id,
                    call_count=len(call_execution_ids),
                )

                # Return existing workflow info with merged flag
                return {
                    "workflow_id": active_workflow_id,
                    "rerun_id": active_workflow_id.split("-")[
                        -1
                    ],  # Extract rerun_id from workflow_id
                    "successful": call_execution_ids,
                    "failed": [],
                    "total": len(call_execution_ids),
                    "eval_only": eval_only,
                    "merged": True,
                }

        except RPCError as e:
            # Workflow not found or already completed - start new
            logger.info(
                "active_rerun_workflow_not_available",
                workflow_id=active_workflow_id,
                error=str(e),
            )
        except Exception as e:
            # Query failed - start new workflow
            logger.warning(
                "failed_to_query_active_rerun_workflow",
                workflow_id=active_workflow_id,
                error=str(e),
            )

    # Start new rerun workflow
    rerun_id = rerun_id or str(int(time.time() * 1000))

    # Use different prefix for eval-only reruns for clarity
    prefix = (
        f"{RERUN_COORDINATOR_WORKFLOW_ID_PREFIX}-eval"
        if eval_only
        else RERUN_COORDINATOR_WORKFLOW_ID_PREFIX
    )
    workflow_id = f"{prefix}-{test_execution_id}-{rerun_id}"

    logger.info(
        "starting_rerun_coordinator_workflow",
        workflow_id=workflow_id,
        test_execution_id=test_execution_id,
        call_count=len(call_execution_ids),
        eval_only=eval_only,
    )

    await client.start_workflow(
        RerunCoordinatorWorkflow.run,
        RerunCoordinatorInput(
            test_execution_id=test_execution_id,
            call_execution_ids=call_execution_ids,
            org_id=org_id,
            workspace_id=workspace_id,
            rerun_id=rerun_id,
            eval_only=eval_only,
        ),
        id=workflow_id,
        task_queue=QUEUE_L,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )

    logger.info(
        "started_rerun_coordinator_workflow",
        workflow_id=workflow_id,
        test_execution_id=test_execution_id,
        eval_only=eval_only,
    )

    return {
        "workflow_id": workflow_id,
        "rerun_id": rerun_id,
        "successful": call_execution_ids,
        "failed": [],
        "total": len(call_execution_ids),
        "eval_only": eval_only,
        "merged": False,
    }


def cancel_rerun_execution(test_execution_id: str, rerun_id: str) -> bool:
    """
    Cancel a running RerunCoordinatorWorkflow.

    Args:
        test_execution_id: UUID of the TestExecution
        rerun_id: The rerun_id from the original rerun_call_executions call

    Returns:
        True if cancellation signal sent successfully
    """
    return async_to_sync(_cancel_rerun_execution_async)(test_execution_id, rerun_id)


async def _cancel_rerun_execution_async(test_execution_id: str, rerun_id: str) -> bool:
    """Async implementation for cancelling rerun workflow."""
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = (
        f"{RERUN_COORDINATOR_WORKFLOW_ID_PREFIX}-{test_execution_id}-{rerun_id}"
    )

    try:
        handle = client.get_workflow_handle(workflow_id)
        await handle.cancel()
        logger.info(
            "cancelled_rerun_coordinator_workflow",
            workflow_id=workflow_id,
            test_execution_id=test_execution_id,
        )
        return True
    except Exception as e:
        logger.warning(
            "could_not_cancel_rerun_workflow",
            workflow_id=workflow_id,
            error=str(e),
        )
        return False


def rerun_evaluations_only(
    test_execution_id: str,
    call_execution_ids: list[str],
    org_id: str,
    workspace_id: str,
) -> dict:
    """
    Rerun evaluations only for specific call executions.

    Uses the RerunCoordinatorWorkflow with eval_only=True to run
    evaluations via Temporal activities instead of Celery.

    Args:
        test_execution_id: UUID of the parent TestExecution
        call_execution_ids: List of CallExecution IDs to rerun evals for
        org_id: Organization ID
        workspace_id: Workspace ID

    Returns:
        Dict with workflow_id, rerun_id, and rerun details
    """
    return rerun_call_executions(
        test_execution_id=test_execution_id,
        call_execution_ids=call_execution_ids,
        org_id=org_id,
        workspace_id=workspace_id,
        eval_only=True,
    )


def start_hosted_harness_gateway_workflow(
    job_id: str,
    endpoint_base_url: str,
    max_infrastructure_attempts: int,
    initial_backoff_seconds: float,
    max_backoff_seconds: float,
    allow_completed_replay: bool = True,
) -> str:
    from simulate.testing.fake_guest.driver import (
        dispatch_fake_guest_workflow,
        is_fake_guest_driver_active,
    )

    if is_fake_guest_driver_active():
        return dispatch_fake_guest_workflow(
            job_id,
            endpoint_base_url=endpoint_base_url,
            allow_completed_replay=allow_completed_replay,
        )

    from simulate.models import HostedHarnessJob
    from simulate.services.hosted_harness import launch_cycle

    job = HostedHarnessJob.no_workspace_objects.only("payload").get(pk=job_id)
    return async_to_sync(_start_hosted_harness_gateway_workflow_async)(
        job_id,
        endpoint_base_url,
        max_infrastructure_attempts,
        initial_backoff_seconds,
        max_backoff_seconds,
        allow_completed_replay,
        launch_cycle(job),
    )


async def _start_hosted_harness_gateway_workflow_async(
    job_id: str,
    endpoint_base_url: str,
    max_infrastructure_attempts: int,
    initial_backoff_seconds: float,
    max_backoff_seconds: float,
    allow_completed_replay: bool = True,
    cycle_start: int | None = None,
) -> str:
    from django.conf import settings
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessGatewayInput,
    )
    from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
        HostedHarnessGatewayWorkflow,
    )
    from tfc.temporal.common.client import get_client

    launch_queue = (
        getattr(settings, "SIMULATION_RUNNER_LAUNCH_TASK_QUEUE", QUEUE_RUNNER)
        or QUEUE_RUNNER
    )
    poll_queue = (
        getattr(settings, "SIMULATION_RUNNER_POLL_TASK_QUEUE", QUEUE_RUNNER)
        or QUEUE_RUNNER
    )
    client = await get_client()
    workflow_id = f"hosted-harness-{job_id}"
    await client.start_workflow(
        HostedHarnessGatewayWorkflow.run,
        HostedHarnessGatewayInput(
            job_id=job_id,
            endpoint_base_url=endpoint_base_url,
            max_infrastructure_attempts=max_infrastructure_attempts,
            initial_backoff_seconds=initial_backoff_seconds,
            max_backoff_seconds=max_backoff_seconds,
            launch_task_queue=launch_queue,
            poll_task_queue=poll_queue,
            cycle_start=cycle_start,
        ),
        id=workflow_id,
        task_queue=poll_queue,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE
        if allow_completed_replay
        else WorkflowIDReusePolicy.REJECT_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def cancel_hosted_harness_gateway_workflow(job_id: str) -> None:
    from simulate.testing.fake_guest.driver import (
        is_fake_guest_driver_active,
        signal_fake_guest_cancel,
    )

    if is_fake_guest_driver_active():
        signal_fake_guest_cancel(job_id)
        return
    async_to_sync(_cancel_hosted_harness_gateway_workflow_async)(job_id)


async def _cancel_hosted_harness_gateway_workflow_async(job_id: str) -> None:
    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(f"hosted-harness-{job_id}")
    await handle.signal("cancel")


def _deferred_hosted_harness_cancel_task_queue() -> str:
    from tfc.temporal import embedded

    if not embedded.enabled():
        return QUEUE_RUNNER
    excluded = embedded.excluded_queues()
    if QUEUE_RUNNER in excluded and QUEUE_DEFAULT not in excluded:
        return QUEUE_DEFAULT
    return QUEUE_RUNNER


def start_deferred_hosted_harness_cancel_workflow(
    job_id: str, *, reason: str = "user_canceled"
) -> str:
    return async_to_sync(_start_deferred_hosted_harness_cancel_workflow_async)(
        job_id, reason=reason
    )


async def _start_deferred_hosted_harness_cancel_workflow_async(
    job_id: str, *, reason: str = "user_canceled"
) -> str:
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.hosted_harness_gateway import (
        DeferredHostedHarnessCancelInput,
    )
    from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
        DeferredHostedHarnessCancelWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"hosted-harness-cancel-deferred-{job_id}"
    await client.start_workflow(
        DeferredHostedHarnessCancelWorkflow.run,
        DeferredHostedHarnessCancelInput(job_id=job_id, reason=reason),
        id=workflow_id,
        task_queue=_deferred_hosted_harness_cancel_task_queue(),
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


_TERMINAL_SIGNAL_TIMEOUT_SECONDS = 1.5


def signal_hosted_harness_terminal(
    job_id: str, *, attempt_id: str | None = None
) -> None:
    """Wake a running HostedHarnessGatewayWorkflow when a terminal event or manifest lands.

    Uses the persistent Temporal sync bridge with a bounded timeout so a Temporal
    outage never stalls HTTP ingestion.
    """
    from tfc.temporal.common.client import _run_async_in_sync_context

    _run_async_in_sync_context(
        lambda: _signal_hosted_harness_terminal_async(job_id, attempt_id=attempt_id),
        timeout=_TERMINAL_SIGNAL_TIMEOUT_SECONDS,
    )


async def _signal_hosted_harness_terminal_async(
    job_id: str, *, attempt_id: str | None = None
) -> None:
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(f"hosted-harness-{job_id}")
    rpc_timeout = timedelta(seconds=_TERMINAL_SIGNAL_TIMEOUT_SECONDS)
    try:
        if attempt_id is None:
            await handle.signal("terminal_received", rpc_timeout=rpc_timeout)
        else:
            await handle.signal(
                "terminal_received", str(attempt_id), rpc_timeout=rpc_timeout
            )
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            # Workflow already completed or not yet started; fallback poll reconciles DB state.
            return
        raise


def start_evidence_reproduce_workflow(evidence_import_id: str) -> str:
    return async_to_sync(_start_evidence_reproduce_workflow_async)(evidence_import_id)


async def _start_evidence_reproduce_workflow_async(evidence_import_id: str) -> str:
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.evidence_reproduce import EvidenceReproduceInput
    from simulate.temporal.workflows.evidence_reproduce_workflow import (
        EvidenceReproduceWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"evidence-reproduce-{evidence_import_id}"
    await client.start_workflow(
        EvidenceReproduceWorkflow.run,
        EvidenceReproduceInput(evidence_import_id=str(evidence_import_id)),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        execution_timeout=timedelta(minutes=120),
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def start_agent_fix_issue_workflow(job_id: str) -> str:
    from simulate.testing.fake_guest.driver import (
        dispatch_fake_agent_fix_issue_workflow,
        is_fake_guest_driver_active,
    )

    if is_fake_guest_driver_active():
        return dispatch_fake_agent_fix_issue_workflow(job_id)
    return async_to_sync(_start_agent_fix_issue_workflow_async)(job_id)


async def _start_agent_fix_issue_workflow_async(job_id: str) -> str:
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.agent_fix import AgentFixIssueInput
    from simulate.temporal.workflows.agent_fix_issue_workflow import (
        AgentFixIssueWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"agent-fix-issue-{job_id}"
    await client.start_workflow(
        AgentFixIssueWorkflow.run,
        AgentFixIssueInput(job_id=job_id),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def agent_fix_workflow_id(fix_run_id: str, segment: int = 0) -> str:
    return (
        f"agent-fix-{fix_run_id}-s{segment}"
        if segment > 0
        else f"agent-fix-{fix_run_id}"
    )


def start_agent_fix_workflow(fix_run_id: str, *, segment: int = 0) -> str:
    return async_to_sync(_start_agent_fix_workflow_async)(fix_run_id, segment=segment)


async def _start_agent_fix_workflow_async(fix_run_id: str, *, segment: int = 0) -> str:
    from django.conf import settings
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.agent_fix import AgentFixInput
    from simulate.temporal.workflows.agent_fix_workflow import AgentFixWorkflow
    from tfc.temporal.common.client import get_client

    launch_queue = (
        getattr(settings, "SIMULATION_RUNNER_LAUNCH_TASK_QUEUE", QUEUE_RUNNER)
        or QUEUE_RUNNER
    )
    client = await get_client()
    workflow_id = agent_fix_workflow_id(fix_run_id, segment)
    await client.start_workflow(
        AgentFixWorkflow.run,
        AgentFixInput(
            fix_run_id=fix_run_id,
            segment=segment,
            launch_task_queue=launch_queue,
        ),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def start_agent_fix_verify_workflow(
    fix_run_id: str, *, needs_recheck_prepare: bool = False
) -> str:
    return async_to_sync(_start_agent_fix_verify_workflow_async)(
        fix_run_id, needs_recheck_prepare=needs_recheck_prepare
    )


async def _start_agent_fix_verify_workflow_async(
    fix_run_id: str, *, needs_recheck_prepare: bool = False
) -> str:
    from datetime import timedelta

    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.agent_fix import AgentFixVerifyInput
    from simulate.temporal.workflows.agent_fix_verify_workflow import (
        AgentFixVerifyWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    # Shares the agent-fix-<id> prefix so cancel_agent_fix_workflow signals it automatically.
    workflow_id = f"agent-fix-{fix_run_id}"
    await client.start_workflow(
        AgentFixVerifyWorkflow.run,
        AgentFixVerifyInput(
            fix_run_id=fix_run_id,
            needs_recheck_prepare=needs_recheck_prepare,
        ),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        execution_timeout=timedelta(hours=12),
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def start_agent_version_workflow(version_id: str) -> str:
    return async_to_sync(_start_agent_version_workflow_async)(version_id)


async def _start_agent_version_workflow_async(version_id: str) -> str:
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.agent_version import AgentVersionInput
    from simulate.temporal.workflows.agent_version_workflow import (
        AgentVersionWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"agent-version-{version_id}"
    # A run already going is joined (a second Sync coalesces); a finished one is
    # started again (a retry).
    await client.start_workflow(
        AgentVersionWorkflow.run,
        AgentVersionInput(version_id=str(version_id)),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def cancel_agent_version_workflow(version_id: str) -> None:
    """Ask a version's workflow to stop between steps; nothing when it has none."""
    from temporalio.service import RPCError, RPCStatusCode

    try:
        async_to_sync(_cancel_agent_version_workflow_async)(version_id)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            logger.info(
                "agent_version_workflow_not_running", version_id=str(version_id)
            )
            return
        logger.warning(
            "agent_version_workflow_cancel_failed",
            version_id=str(version_id),
            exc_info=True,
        )
    except Exception:  # noqa: BLE001 - the discard is committed; never undo it here
        logger.warning(
            "agent_version_workflow_cancel_failed",
            version_id=str(version_id),
            exc_info=True,
        )


async def _cancel_agent_version_workflow_async(version_id: str) -> None:
    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(f"agent-version-{version_id}")
    await handle.signal("cancel")


def cancel_agent_fix_workflow(fix_run_id: str, *, segment: int = 0) -> None:
    async_to_sync(_cancel_agent_fix_workflow_async)(fix_run_id, segment=segment)


async def _cancel_agent_fix_workflow_async(
    fix_run_id: str, *, segment: int = 0
) -> None:
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(agent_fix_workflow_id(fix_run_id, segment))
    try:
        await handle.signal("cancel")
    except RPCError as exc:
        if segment > 0 and exc.status == RPCStatusCode.NOT_FOUND:
            fallback = client.get_workflow_handle(agent_fix_workflow_id(fix_run_id, 0))
            await fallback.signal("cancel")
            return
        raise


def signal_agent_fix_admitted(fix_run_id: str, *, segment: int = 0) -> None:
    """Wake a queued AgentFixWorkflow immediately after slot admission."""
    async_to_sync(_signal_agent_fix_admitted_async)(fix_run_id, segment=segment)


async def _signal_agent_fix_admitted_async(
    fix_run_id: str, *, segment: int = 0
) -> None:
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(agent_fix_workflow_id(fix_run_id, segment))
    try:
        await handle.signal("admit")
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            # Workflow has not started yet or already exited; its activity checks DB state.
            return
        raise


def signal_agent_fix_ended(
    fix_run_id: str, *, segment: int = 0, state: str = ""
) -> None:
    """Wake a running AgentFixWorkflow immediately after a terminal state commits."""
    async_to_sync(_signal_agent_fix_ended_async)(
        fix_run_id, segment=segment, state=state
    )


async def _signal_agent_fix_ended_async(
    fix_run_id: str, *, segment: int = 0, state: str = ""
) -> None:
    from temporalio.service import RPCError, RPCStatusCode

    from simulate.temporal.types.agent_fix import AgentFixEndedSignal
    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(agent_fix_workflow_id(fix_run_id, segment))
    try:
        await handle.signal(
            "ended",
            AgentFixEndedSignal(segment=segment, state=state),
        )
    except RPCError as exc:
        if exc.status in (
            RPCStatusCode.NOT_FOUND,
            RPCStatusCode.FAILED_PRECONDITION,
        ):
            # Workflow has not started yet or already exited; fallback watch checks DB state.
            return
        raise


def agent_fix_workflow_running(fix_run_id: str, *, segment: int = 0) -> bool:
    return async_to_sync(_agent_fix_workflow_running_async)(fix_run_id, segment=segment)


async def _agent_fix_workflow_running_async(
    fix_run_id: str, *, segment: int = 0
) -> bool:
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(agent_fix_workflow_id(fix_run_id, segment))
    try:
        description = await handle.describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return description.status == WorkflowExecutionStatus.RUNNING


def hosted_harness_gateway_workflow_running(job_id: str) -> bool:
    from simulate.testing.fake_guest.driver import (
        is_fake_guest_driver_active,
        is_fake_guest_workflow_running,
    )

    if is_fake_guest_driver_active():
        return is_fake_guest_workflow_running(job_id)
    return async_to_sync(_hosted_harness_gateway_workflow_running_async)(job_id)


async def _hosted_harness_gateway_workflow_running_async(job_id: str) -> bool:
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(f"hosted-harness-{job_id}")
    try:
        description = await handle.describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return description.status == WorkflowExecutionStatus.RUNNING


def workflow_running_by_id(workflow_id: str) -> bool:
    """Return True if the named Temporal workflow is currently RUNNING.

    Returns False only when Temporal confirms NOT_FOUND or a non-RUNNING status.
    Any other RPC or transport error is re-raised so callers can fail safe.
    """
    return async_to_sync(_workflow_running_by_id_async)(workflow_id)


async def _workflow_running_by_id_async(workflow_id: str) -> bool:
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(workflow_id)
    try:
        description = await handle.describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return description.status == WorkflowExecutionStatus.RUNNING


def test_execution_workflow_running(test_execution_id: str) -> bool:
    """Return True if either the native or hosted-runner workflow is RUNNING."""
    return async_to_sync(_test_execution_workflow_running_async)(test_execution_id)


async def _test_execution_workflow_running_async(test_execution_id: str) -> bool:
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_ids = (
        f"{TEST_EXECUTION_WORKFLOW_ID_PREFIX}-{test_execution_id}",
        f"{SIMULATION_RUNNER_WORKFLOW_ID_PREFIX}-{test_execution_id}",
    )
    for workflow_id in workflow_ids:
        handle = client.get_workflow_handle(workflow_id)
        try:
            description = await handle.describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                continue
            raise
        if description.status == WorkflowExecutionStatus.RUNNING:
            return True
    return False


def start_certification_workflow(campaign_id: str) -> str:
    return async_to_sync(_start_certification_workflow_async)(campaign_id)


async def _start_certification_workflow_async(campaign_id: str) -> str:
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from simulate.temporal.types.certification import CertificationWorkflowInput
    from simulate.temporal.workflows.certification_workflow import (
        ProductionCertificationWorkflow,
    )
    from tfc.temporal.common.client import get_client

    client = await get_client()
    workflow_id = f"certification-{campaign_id}"
    await client.start_workflow(
        ProductionCertificationWorkflow.run,
        CertificationWorkflowInput(campaign_id=campaign_id),
        id=workflow_id,
        task_queue=QUEUE_RUNNER,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return workflow_id


def cancel_certification_workflow(campaign_id: str) -> None:
    async_to_sync(_cancel_certification_workflow_async)(campaign_id)


async def _cancel_certification_workflow_async(campaign_id: str) -> None:
    from tfc.temporal.common.client import get_client

    client = await get_client()
    handle = client.get_workflow_handle(f"certification-{campaign_id}")
    await handle.signal("cancel")
