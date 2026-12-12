"""
Rerun-specific activities for RerunCoordinatorWorkflow.

Activities for finalizing reruns and cancelling rerun child workflows.
These run on tasks_l queue with moderate timeouts.

IMPORTANT: Each activity calls close_old_connections() at the start to prevent
connection pool exhaustion when using PgBouncer.
"""

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from temporalio import activity

from simulate.services.call_rerun import (
    BULK_RERUN_CLAIM_KEY,
    current_activity_workflow_id,
    is_finalizer_superseded,
)
from simulate.temporal.types.rerun import (
    CancelRerunCallsInput,
    FinalizeRerunInput,
)
from tfc.logging.temporal import get_logger

logger = get_logger(__name__)


@activity.defn(name="finalize_rerun_execution")
async def finalize_rerun_execution(input: FinalizeRerunInput) -> None:
    """
    Finalize rerun by recalculating TestExecution counts from DB.

    Since reruns update individual CallExecution statuses, we need to
    recalculate the total counts rather than incrementing.

    This activity checks if there are still CallExecutions in non-final states
    (PENDING, REGISTERED, ONGOING, ANALYZING) before marking as completed.
    This prevents race conditions when multiple rerun workflows are running.

    Also triggers the eval summary task if applicable.

    Timeout: 2 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        logger.info(
            "finalizing_rerun_execution",
            test_execution_id=input.test_execution_id,
        )

        from django.db.models import Count, Q
        from django.utils import timezone

        from simulate.models.test_execution import CallExecution, TestExecution

        # Aggregate counts from CallExecution statuses
        counts = await CallExecution.objects.filter(
            test_execution_id=input.test_execution_id
        ).aaggregate(
            completed=Count("id", filter=Q(status=CallExecution.CallStatus.COMPLETED)),
            failed=Count(
                "id",
                filter=Q(
                    status__in=[
                        CallExecution.CallStatus.FAILED,
                        CallExecution.CallStatus.CANCELLED,
                    ]
                ),
            ),
            # Count calls still in progress (call execution phase)
            in_progress=Count(
                "id",
                filter=Q(
                    status__in=[
                        CallExecution.CallStatus.PENDING,
                        CallExecution.CallStatus.REGISTERED,
                        CallExecution.CallStatus.ONGOING,
                    ]
                ),
            ),
            # Count calls still being analyzed (evaluation phase)
            analyzing=Count(
                "id",
                filter=Q(status=CallExecution.CallStatus.ANALYZING),
            ),
        )

        completed_count = counts.get("completed", 0)
        failed_count = counts.get("failed", 0)
        in_progress_count = counts.get("in_progress", 0)
        analyzing_count = counts.get("analyzing", 0)

        # Determine final status based on what's still running
        if in_progress_count > 0:
            # Still have calls in progress - set to RUNNING
            final_status = TestExecution.ExecutionStatus.RUNNING
            logger.info(
                "rerun_has_calls_in_progress",
                test_execution_id=input.test_execution_id,
                in_progress=in_progress_count,
            )
        elif analyzing_count > 0:
            # Calls done but evals still running - set to EVALUATING
            final_status = TestExecution.ExecutionStatus.EVALUATING
            logger.info(
                "rerun_has_calls_analyzing",
                test_execution_id=input.test_execution_id,
                analyzing=analyzing_count,
            )
        elif failed_count > 0 and completed_count == 0:
            # All finished, all failed
            final_status = TestExecution.ExecutionStatus.FAILED
        else:
            # All finished with at least some success
            final_status = TestExecution.ExecutionStatus.COMPLETED

        caller_workflow_id = current_activity_workflow_id()

        def _apply_finalize_locked() -> None:
            with transaction.atomic():
                locked = TestExecution.no_workspace_objects.select_for_update().get(
                    id=input.test_execution_id
                )
                if is_finalizer_superseded(locked, caller_workflow_id):
                    logger.info(
                        "skipped_superseded_rerun_finalize",
                        test_execution_id=input.test_execution_id,
                        caller_workflow_id=caller_workflow_id,
                    )
                    return

                is_terminal = final_status in (
                    TestExecution.ExecutionStatus.COMPLETED,
                    TestExecution.ExecutionStatus.FAILED,
                    TestExecution.ExecutionStatus.CANCELLED,
                )
                metadata = (
                    dict(locked.execution_metadata)
                    if isinstance(locked.execution_metadata, dict)
                    else {}
                )
                metadata_changed = False
                if input.clear_active_rerun and is_terminal:
                    if "active_rerun_workflow_id" in metadata:
                        metadata.pop("active_rerun_workflow_id", None)
                        metadata_changed = True
                        logger.info(
                            "cleared_active_rerun_workflow",
                            test_execution_id=input.test_execution_id,
                        )
                    if BULK_RERUN_CLAIM_KEY in metadata:
                        metadata.pop(BULK_RERUN_CLAIM_KEY, None)
                        metadata_changed = True

                # The calls say the run is done and not failed. Complete it if it is
                # still open, and release the rerun's hold on it atomically under lock.
                if final_status == TestExecution.ExecutionStatus.COMPLETED:
                    from simulate.services.scoring_status import (
                        SETTLE_FROM_STATUSES,
                        summary_status_once_graded,
                    )

                    now = timezone.now()
                    TestExecution.no_workspace_objects.filter(
                        id=locked.id, status__in=SETTLE_FROM_STATUSES
                    ).update(
                        status=final_status,
                        completed_calls=completed_count,
                        failed_calls=failed_count,
                        completed_at=now,
                        eval_explanation_summary_status=summary_status_once_graded(),
                    )
                    locked.picked_up_by_executor = False
                    released = ["picked_up_by_executor"]
                    if metadata_changed:
                        locked.execution_metadata = metadata
                        released.append("execution_metadata")
                    locked.save(update_fields=released)
                elif final_status == TestExecution.ExecutionStatus.FAILED:
                    from simulate.services.scoring_status import (
                        summary_status_once_graded,
                    )

                    now = timezone.now()
                    locked.status = final_status
                    locked.completed_calls = completed_count
                    locked.failed_calls = failed_count
                    locked.completed_at = now
                    locked.picked_up_by_executor = False
                    update_fields = [
                        "status",
                        "completed_calls",
                        "failed_calls",
                        "completed_at",
                        "picked_up_by_executor",
                    ]
                    if metadata_changed:
                        locked.execution_metadata = metadata
                        update_fields.append("execution_metadata")
                    locked.save(update_fields=update_fields)
                    TestExecution.no_workspace_objects.filter(id=locked.id).update(
                        eval_explanation_summary_status=summary_status_once_graded()
                    )
                else:
                    locked.status = final_status
                    locked.completed_calls = completed_count
                    locked.failed_calls = failed_count
                    locked.save(
                        update_fields=["status", "completed_calls", "failed_calls"]
                    )

        await sync_to_async(_apply_finalize_locked)()

        logger.info(
            "finalized_rerun_execution",
            test_execution_id=input.test_execution_id,
            completed=completed_count,
            failed=failed_count,
            in_progress=in_progress_count,
            analyzing=analyzing_count,
            status=final_status,
        )

    except Exception as e:
        logger.error(
            "failed_to_finalize_rerun",
            test_execution_id=input.test_execution_id,
            error=str(e),
        )
        logger.exception(
            "failed_to_finalize_rerun",
            test_execution_id=input.test_execution_id,
        )
        raise


@activity.defn(name="cancel_rerun_calls")
async def cancel_rerun_calls(input: CancelRerunCallsInput) -> None:
    """
    Cancel all rerun child workflows and update CallExecution statuses.

    Called when a RerunCoordinatorWorkflow is cancelled by the user.
    Cancels child Temporal workflows and updates DB records.

    Timeout: 2 minutes
    Queue: tasks_l
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        logger.info(
            "cancelling_rerun_calls",
            test_execution_id=input.test_execution_id,
            call_count=len(input.call_execution_ids),
            reason=input.reason,
        )

        from simulate.models.run_test import CreateCallExecution
        from simulate.models.test_execution import CallExecution, TestExecution
        from simulate.temporal.constants import RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX

        # Find calls that are not in a final state
        # Include ANALYZING: calls that finished voice but are still running evals
        non_final_statuses = [
            CallExecution.CallStatus.PENDING,
            CallExecution.CallStatus.REGISTERED,
            CallExecution.CallStatus.ONGOING,
            CallExecution.CallStatus.ANALYZING,
        ]

        # Cancel child Temporal workflows scoped to this rerun_id first (outside DB lock).
        # This is critical for eval-only reruns where CallExecution.status stays COMPLETED.
        try:
            from tfc.temporal.common.client import get_client

            client = await get_client()
            cancelled_workflows = 0

            for call_id in input.call_execution_ids:
                workflow_id = f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}-{input.rerun_id}"

                try:
                    handle = client.get_workflow_handle(workflow_id)
                    await handle.cancel()
                    cancelled_workflows += 1
                    logger.debug(
                        "cancelled_child_workflow",
                        workflow_id=workflow_id,
                    )
                except Exception as e:
                    # Workflow already completed/failed - slot already released
                    logger.debug(
                        "could_not_cancel_workflow",
                        workflow_id=workflow_id,
                        error=str(e),
                    )

            logger.info(
                "cancelled_rerun_child_workflows",
                test_execution_id=input.test_execution_id,
                cancelled_workflows=cancelled_workflows,
                total_calls=len(input.call_execution_ids),
            )

        except Exception as e:
            logger.error(
                "failed_to_cancel_child_workflows",
                test_execution_id=input.test_execution_id,
                error=str(e),
            )
            logger.exception(
                "failed_to_cancel_child_workflows",
                test_execution_id=input.test_execution_id,
            )

        # Lock TestExecution FIRST and verify ownership before cancelling ANY CallExecution,
        # CreateCallExecution, or TestExecution rows (canonical TestExecution -> CallExecution order).
        caller_workflow_id = current_activity_workflow_id()

        def _apply_cancel_locked() -> int:
            with transaction.atomic():
                locked = TestExecution.no_workspace_objects.select_for_update().get(
                    id=input.test_execution_id
                )
                if is_finalizer_superseded(locked, caller_workflow_id):
                    logger.info(
                        "skipped_superseded_rerun_cancel",
                        test_execution_id=input.test_execution_id,
                        caller_workflow_id=caller_workflow_id,
                    )
                    return 0

                locked_call_ids = list(
                    CallExecution.objects.select_for_update()
                    .filter(
                        id__in=input.call_execution_ids,
                        test_execution_id=locked.id,
                        status__in=non_final_statuses,
                    )
                    .order_by("id")
                    .values_list("id", flat=True)
                )
                cancelled_db_calls = 0
                if locked_call_ids:
                    cancelled_db_calls = CallExecution.objects.filter(
                        id__in=locked_call_ids
                    ).update(
                        status=CallExecution.CallStatus.CANCELLED,
                        ended_reason=input.reason,
                    )
                    CreateCallExecution.objects.filter(
                        call_execution_id__in=locked_call_ids,
                        status__in=non_final_statuses,
                    ).update(
                        status=CreateCallExecution.CallStatus.CANCELLED,
                    )

                update_fields = ["picked_up_by_executor"]
                # Never overwrite a COMPLETED execution to CANCELLED on delayed cleanup.
                if locked.status != TestExecution.ExecutionStatus.COMPLETED:
                    locked.status = TestExecution.ExecutionStatus.CANCELLED
                    update_fields.append("status")
                locked.picked_up_by_executor = False

                metadata = (
                    dict(locked.execution_metadata)
                    if isinstance(locked.execution_metadata, dict)
                    else {}
                )
                metadata_changed = False
                if "active_rerun_workflow_id" in metadata:
                    metadata.pop("active_rerun_workflow_id", None)
                    metadata_changed = True
                    logger.info(
                        "cleared_active_rerun_workflow",
                        test_execution_id=input.test_execution_id,
                    )
                if BULK_RERUN_CLAIM_KEY in metadata:
                    metadata.pop(BULK_RERUN_CLAIM_KEY, None)
                    metadata_changed = True
                if metadata_changed:
                    locked.execution_metadata = metadata
                    update_fields.append("execution_metadata")

                locked.save(update_fields=update_fields)
                return cancelled_db_calls

        cancelled_count = await sync_to_async(_apply_cancel_locked)()

        logger.info(
            "updated_call_execution_statuses",
            test_execution_id=input.test_execution_id,
            cancelled_count=cancelled_count,
        )

        logger.info(
            "cancelled_rerun_calls_complete",
            test_execution_id=input.test_execution_id,
            cancelled_count=cancelled_count,
        )

    except Exception as e:
        logger.error(
            "failed_to_cancel_rerun_calls",
            test_execution_id=input.test_execution_id,
            error=str(e),
        )
        logger.exception(
            "failed_to_cancel_rerun_calls",
            test_execution_id=input.test_execution_id,
        )
        raise
