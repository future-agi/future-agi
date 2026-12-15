"""
Rerun-specific activities for RerunCoordinatorWorkflow.

Activities for finalizing reruns and cancelling rerun child workflows.
These run on tasks_l queue with moderate timeouts.

IMPORTANT: Each activity calls close_old_connections() at the start to prevent
connection pool exhaustion when using PgBouncer.
"""

from typing import Any

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from temporalio import activity

from simulate.services.call_rerun import has_active_eval_only_claim
from simulate.temporal.constants import RERUN_COORDINATOR_WORKFLOW_ID_PREFIX
from simulate.temporal.retry_policies import DB_RETRY_POLICY
from simulate.temporal.types.rerun import (
    CancelRerunCallsInput,
    FinalizeRerunInput,
)
from tfc.logging.temporal import get_logger

logger = get_logger(__name__)

EVAL_ONLY_RERUN_WORKFLOW_ID_PREFIX = f"{RERUN_COORDINATOR_WORKFLOW_ID_PREFIX}-eval-"


class _EvalOnlyRerunClaimInFlight(RuntimeError):
    """Retryable signal that the dispatch's post-RPC claim commit has not landed yet."""


def _current_activity_context() -> tuple[str | None, int | None]:
    try:
        info = activity.info()
    except RuntimeError:
        return None, None
    raw_wf_id = getattr(info, "workflow_id", None)
    wf_id = raw_wf_id if isinstance(raw_wf_id, str) and raw_wf_id else None
    raw_attempt = getattr(info, "attempt", None)
    attempt = (
        raw_attempt
        if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool)
        else None
    )
    return wf_id, attempt


def _apply_finalize_rerun_updates(
    test_execution_id: Any, updates: dict[str, Any]
) -> None:
    from simulate.models.test_execution import TestExecution
    from simulate.utils.websocket_notifications import schedule_test_execution_update

    updated = TestExecution.objects.filter(id=test_execution_id).update(**updates)
    if updated and (
        "status" in updates
        or "completed_calls" in updates
        or "failed_calls" in updates
    ):
        schedule_test_execution_update(test_execution_id, state=updates.get("status"))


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

        from simulate.services.scoring_status import (
            SETTLE_FROM_STATUSES,
            summary_status_once_graded,
        )

        current_wf_id, attempt = _current_activity_context()

        def _finalize_locked() -> bool:
            with transaction.atomic():
                test_execution = (
                    TestExecution.objects.select_for_update()
                    .filter(id=input.test_execution_id)
                    .first()
                )
                if test_execution is None:
                    raise TestExecution.DoesNotExist(
                        f"TestExecution {input.test_execution_id} not found"
                    )

                now = timezone.now()
                raw_meta = test_execution.execution_metadata
                metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                active_wf = metadata.get("active_rerun_workflow_id")
                claim_active = has_active_eval_only_claim(metadata, now=now)

                if current_wf_id is not None:
                    if active_wf and active_wf != current_wf_id:
                        logger.info(
                            "finalize_rerun_execution_skipped_stale_owner",
                            test_execution_id=input.test_execution_id,
                            workflow_id=current_wf_id,
                            active_workflow_id=active_wf,
                        )
                        return False
                    if not active_wf:
                        if claim_active:
                            if (
                                attempt is not None
                                and attempt < DB_RETRY_POLICY.maximum_attempts
                            ):
                                raise _EvalOnlyRerunClaimInFlight(
                                    "eval_only_rerun_claim_in_flight"
                                )
                            logger.info(
                                "finalize_rerun_execution_skipped_claim_active",
                                test_execution_id=input.test_execution_id,
                                workflow_id=current_wf_id,
                                attempt=attempt,
                            )
                            return False
                        if current_wf_id.startswith(EVAL_ONLY_RERUN_WORKFLOW_ID_PREFIX):
                            logger.info(
                                "finalize_rerun_execution_skipped_no_active_owner",
                                test_execution_id=input.test_execution_id,
                                workflow_id=current_wf_id,
                            )
                            return False
                elif claim_active:
                    logger.info(
                        "finalize_rerun_execution_skipped_claim_active",
                        test_execution_id=input.test_execution_id,
                    )
                    return False

                updates: dict[str, Any] = {}
                if input.clear_active_rerun and "active_rerun_workflow_id" in metadata:
                    metadata.pop("active_rerun_workflow_id", None)
                    updates["execution_metadata"] = metadata
                    logger.info(
                        "cleared_active_rerun_workflow",
                        test_execution_id=input.test_execution_id,
                    )

                is_terminal = final_status in (
                    TestExecution.ExecutionStatus.COMPLETED,
                    TestExecution.ExecutionStatus.FAILED,
                )
                if is_terminal:
                    updates["picked_up_by_executor"] = False

                if test_execution.status in SETTLE_FROM_STATUSES:
                    updates["status"] = final_status
                    updates["completed_calls"] = completed_count
                    updates["failed_calls"] = failed_count
                    if is_terminal:
                        updates["completed_at"] = now
                        updates["eval_explanation_summary_status"] = (
                            summary_status_once_graded()
                        )

                if updates:
                    _apply_finalize_rerun_updates(test_execution.id, updates)
                return True

        applied = await sync_to_async(_finalize_locked)()
        if not applied:
            return

        logger.info(
            "finalized_rerun_execution",
            test_execution_id=input.test_execution_id,
            completed=completed_count,
            failed=failed_count,
            in_progress=in_progress_count,
            analyzing=analyzing_count,
            status=final_status,
        )

    except _EvalOnlyRerunClaimInFlight:
        logger.info(
            "finalize_rerun_execution_waiting_for_claim",
            test_execution_id=input.test_execution_id,
            workflow_id=current_wf_id,
            attempt=attempt,
        )
        raise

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

        from django.utils import timezone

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

        # Cancel ALL child Temporal workflows regardless of DB status.
        # Child workflow IDs include input.rerun_id, so cancelling them never
        # interferes with a newer rerun coordinator's children.
        try:
            from tfc.temporal.common.client import get_client

            client = await get_client()
            cancelled_workflows = 0

            for call_id in input.call_execution_ids:
                workflow_id = f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}-{input.rerun_id}"

                try:
                    handle = client.get_workflow_handle(workflow_id)
                    # TODO: Re-evaluate cooperative signal for outbound call flow.
                    # Previously sent handle.signal(SIGNAL_CANCEL_CALL) here to
                    # set _cancelled=True and unblock wait_condition, but sending
                    # both signal + handle.cancel() caused a double-CancelledError
                    # that aborted _handle_cancellation cleanup (room not deleted,
                    # DB status not updated).  Using handle.cancel() alone for now.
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

        current_wf_id, _ = _current_activity_context()

        def _cancel_locked() -> int | None:
            with transaction.atomic():
                test_execution = (
                    TestExecution.objects.select_for_update()
                    .filter(id=input.test_execution_id)
                    .first()
                )
                if test_execution is None:
                    raise TestExecution.DoesNotExist(
                        f"TestExecution {input.test_execution_id} not found"
                    )

                raw_meta = test_execution.execution_metadata
                metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                active_wf = metadata.get("active_rerun_workflow_id")
                claim_active = has_active_eval_only_claim(metadata, now=timezone.now())
                if claim_active or (
                    current_wf_id is not None and active_wf != current_wf_id
                ):
                    logger.info(
                        "cancel_rerun_calls_skipped_stale_owner",
                        test_execution_id=input.test_execution_id,
                        workflow_id=current_wf_id,
                        active_workflow_id=active_wf,
                        claim_active=claim_active,
                    )
                    return None

                cancelled = CallExecution.objects.filter(
                    id__in=input.call_execution_ids,
                    status__in=non_final_statuses,
                ).update(
                    status=CallExecution.CallStatus.CANCELLED,
                    ended_reason=input.reason,
                )
                CreateCallExecution.objects.filter(
                    call_execution_id__in=input.call_execution_ids,
                    status__in=non_final_statuses,
                ).update(
                    status=CreateCallExecution.CallStatus.CANCELLED,
                )

                test_execution.status = TestExecution.ExecutionStatus.CANCELLED
                test_execution.picked_up_by_executor = False
                update_fields = ["status", "picked_up_by_executor"]
                if "active_rerun_workflow_id" in metadata:
                    metadata.pop("active_rerun_workflow_id", None)
                    test_execution.execution_metadata = metadata
                    update_fields.append("execution_metadata")
                    logger.info(
                        "cleared_active_rerun_workflow",
                        test_execution_id=input.test_execution_id,
                    )
                test_execution.save(update_fields=update_fields)
                from simulate.utils.websocket_notifications import (
                    schedule_test_execution_update,
                )

                schedule_test_execution_update(
                    test_execution.id,
                    state=test_execution.status,
                )
                return cancelled

        cancelled_count = await sync_to_async(_cancel_locked)()
        if cancelled_count is None:
            return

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
