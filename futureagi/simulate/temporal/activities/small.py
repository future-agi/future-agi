"""
Small queue activities (tasks_s).

Fast operations for signals, status updates, and quick database operations.
These activities run on the tasks_s queue with short timeouts.

All activities use async functions with Django's async ORM for non-blocking operations.

IMPORTANT: Each activity calls _close_old_connections() at the start to prevent
connection pool exhaustion when using PgBouncer. Without this, connections
accumulate and hit PgBouncer's pool limit (~20 by default).
"""

from uuid import UUID

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from temporalio import activity

from simulate.models.test_execution import CallExecution
from simulate.services.call_rerun import (
    extract_eval_only_child_rerun_id,
    is_eval_only_child_owner,
)
from simulate.temporal.types.activities import (
    CheckBalanceInput,
    CheckBalanceOutput,
    PersistProcessingSkipStateInput,
    ReleaseSlotInput,
    ReportErrorInput,
    RequestSlotInput,
    SignalCallAnalyzingInput,
    SignalCallCompleteInput,
    SignalSlotBatchInput,
    UpdateCallStatusInput,
)
from simulate.utils.processing_outcomes import (
    CONCURRENCY_LIMIT_REASON,
    build_skipped_eval_output_payload,
    is_concurrency_limit_failure,
    set_processing_skip_metadata,
)
from simulate.utils.verdicts import is_sealed_verdict, store_eval_row


def _current_eval_only_child_rerun_id() -> str | None:
    try:
        info = activity.info()
    except RuntimeError:
        return None
    raw_wf_id = getattr(info, "workflow_id", None)
    if not isinstance(raw_wf_id, str) or not raw_wf_id:
        return None
    return extract_eval_only_child_rerun_id(raw_wf_id)


def _update_call_status_locked(
    call_id: UUID,
    input: UpdateCallStatusInput,
    child_rerun_id: str | None,
) -> bool:
    from django.utils import timezone

    from simulate.models.run_test import CreateCallExecution
    from simulate.models.test_execution import TestExecution

    with transaction.atomic():
        call = CallExecution.objects.select_for_update().get(id=call_id)
        if child_rerun_id is not None:
            te_row = (
                TestExecution.no_workspace_objects.filter(id=call.test_execution_id)
                .values("status", "execution_metadata")
                .first()
            )
            if te_row is None or not is_eval_only_child_owner(
                call_status=call.status,
                call_metadata=call.call_metadata,
                test_execution_status=te_row["status"],
                test_execution_metadata=te_row["execution_metadata"],
                child_rerun_id=child_rerun_id,
            ):
                return False
        call.status = input.status
        update_fields = ["status"]
        # Zero included: a rerun that reuses the row never keeps the duration
        # of an earlier run.
        if input.duration_seconds is not None:
            call.duration_seconds = input.duration_seconds
            update_fields.append("duration_seconds")
        final_statuses = (
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.CANCELLED,
        )
        if input.status in final_statuses and input.result_storage_error:
            call.ended_reason = input.result_storage_error
            call.ended_at = call.ended_at or timezone.now()
            update_fields.extend(["ended_reason", "ended_at"])
            create_status = (
                CreateCallExecution.CallStatus.CANCELLED
                if input.status == CallExecution.CallStatus.CANCELLED
                else CreateCallExecution.CallStatus.FAILED
            )
            CreateCallExecution.objects.filter(call_execution_id=call_id).update(
                status=create_status
            )
        call.save(update_fields=update_fields)
        return True


def _persist_processing_skip_state_locked(
    input: PersistProcessingSkipStateInput,
    child_rerun_id: str | None,
) -> bool:
    from simulate.models import SimulateEvalConfig
    from simulate.models.test_execution import TestExecution

    with transaction.atomic():
        call = CallExecution.objects.select_for_update().get(id=input.call_id)
        te_row = (
            TestExecution.no_workspace_objects.filter(id=call.test_execution_id)
            .values("status", "execution_metadata", "run_test_id")
            .first()
        )
        if child_rerun_id is not None:
            if te_row is None or not is_eval_only_child_owner(
                call_status=call.status,
                call_metadata=call.call_metadata,
                test_execution_status=te_row["status"],
                test_execution_metadata=te_row["execution_metadata"],
                child_rerun_id=child_rerun_id,
            ):
                return False

        call_metadata = (
            dict(call.call_metadata) if isinstance(call.call_metadata, dict) else {}
        )
        update_fields: list[str] = []

        processing_skipped = input.processing_skipped
        skip_reason = input.processing_skip_reason

        if is_concurrency_limit_failure(
            call.ended_reason, call.error_message, skip_reason
        ):
            if processing_skipped and not is_concurrency_limit_failure(skip_reason):
                skip_reason = CONCURRENCY_LIMIT_REASON
            if not (call.error_message or "").strip():
                call.error_message = CONCURRENCY_LIMIT_REASON
                update_fields.append("error_message")

        if processing_skipped is not None:
            call_metadata = set_processing_skip_metadata(
                call_metadata,
                skipped=bool(processing_skipped),
                reason=skip_reason,
            )
            update_fields.append("call_metadata")

        if (
            input.mark_eval_outputs_skipped
            and bool(processing_skipped)
            and te_row is not None
            and te_row["run_test_id"] is not None
        ):
            eval_outputs = (
                dict(call.eval_outputs) if isinstance(call.eval_outputs, dict) else {}
            )
            eval_configs = SimulateEvalConfig.objects.filter(
                run_test_id=te_row["run_test_id"],
                deleted=False,
            ).values("id", "name")

            for eval_config in eval_configs:
                eval_id = str(eval_config["id"])
                # Never overwrite a sealed platform or harness verdict with skipped.
                if is_sealed_verdict(eval_outputs.get(eval_id)):
                    continue
                store_eval_row(
                    eval_outputs,
                    eval_id,
                    build_skipped_eval_output_payload(
                        eval_name=eval_config["name"],
                        reason=skip_reason,
                    ),
                )

            call.eval_outputs = eval_outputs
            call_metadata["eval_completed"] = True
            if "eval_outputs" not in update_fields:
                update_fields.append("eval_outputs")
            if "call_metadata" not in update_fields:
                update_fields.append("call_metadata")

        if update_fields:
            call.call_metadata = call_metadata
            call.save(update_fields=list(set(update_fields)))
        return True


@activity.defn(name="update_call_status")
async def update_call_status(input: UpdateCallStatusInput) -> None:
    """
    Update CallExecution status in database.

    Updates intermediate workflow progress (REGISTERED, ONGOING, etc.).
    Result persistence normally finalizes CreateCallExecution. If that step failed
    or was cancelled, finalize the linked row here without repeating provider writes.

    If test_execution_id is provided and status is REGISTERED, also updates
    TestExecution status from PENDING to RUNNING (first slot allocated).

    Timeout: 30 seconds
    Queue: tasks_s
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(f"Updating call status: {input.call_id} -> {input.status}")

        from simulate.models.test_execution import TestExecution

        try:
            call_id = UUID(input.call_id)
        except ValueError as exc:
            raise ValueError("call_id must be a valid UUID") from exc

        child_rerun_id = _current_eval_only_child_rerun_id()
        updated = await sync_to_async(_update_call_status_locked)(
            call_id, input, child_rerun_id
        )
        if not updated:
            activity.logger.info(
                f"Skipped stale eval-only update_call_status for {input.call_id}"
            )
            return

        activity.logger.info(f"Updated call status: {input.call_id} -> {input.status}")

        # If test_execution_id provided and status is ONGOING, mark TestExecution as RUNNING
        # This handles the transition from PENDING -> RUNNING when first call starts
        status_value = (
            input.status.value if hasattr(input.status, "value") else input.status
        )
        if input.test_execution_id and status_value in [
            CallExecution.CallStatus.ONGOING,
        ]:
            moved_to_running = await TestExecution.objects.filter(
                id=input.test_execution_id,
                status=TestExecution.ExecutionStatus.PENDING,
            ).aupdate(status=TestExecution.ExecutionStatus.RUNNING)
            if moved_to_running:
                from simulate.utils.websocket_notifications import (
                    schedule_test_execution_update,
                )

                await sync_to_async(schedule_test_execution_update)(
                    input.test_execution_id,
                    state=TestExecution.ExecutionStatus.RUNNING,
                )
            activity.logger.info(
                f"Marked test execution {input.test_execution_id} as RUNNING (if was PENDING)"
            )

        # If status is ANALYZING, check if all calls are now analyzing
        # If so, mark TestExecution as EVALUATING
        if input.test_execution_id and status_value in [
            CallExecution.CallStatus.ANALYZING,
        ]:
            # Count how many calls are NOT in a "done with voice call" state
            # A call is "done with voice" if it's analyzing, completed, failed, or cancelled
            non_analyzing_count = (
                await CallExecution.objects.filter(
                    test_execution_id=input.test_execution_id,
                    deleted=False,
                )
                .exclude(
                    status__in=[
                        CallExecution.CallStatus.ANALYZING,
                        CallExecution.CallStatus.COMPLETED,
                        CallExecution.CallStatus.FAILED,
                        CallExecution.CallStatus.CANCELLED,
                    ]
                )
                .acount()
            )

            if non_analyzing_count == 0:
                # All calls are analyzing or in final state - transition to EVALUATING
                moved_to_evaluating = await TestExecution.objects.filter(
                    id=input.test_execution_id,
                    status=TestExecution.ExecutionStatus.RUNNING,
                ).aupdate(status=TestExecution.ExecutionStatus.EVALUATING)
                if moved_to_evaluating:
                    from simulate.utils.websocket_notifications import (
                        schedule_test_execution_update,
                    )

                    await sync_to_async(schedule_test_execution_update)(
                        input.test_execution_id,
                        state=TestExecution.ExecutionStatus.EVALUATING,
                    )
                activity.logger.info(
                    f"Marked test execution {input.test_execution_id} as EVALUATING "
                    f"(all calls are analyzing or complete)"
                )

    except CallExecution.DoesNotExist as err:
        activity.logger.error(f"Call not found: {input.call_id}")
        activity.logger.exception(f"Call not found: {input.call_id}")
        raise Exception(f"Call not found: {input.call_id}") from err

    except Exception as e:
        activity.logger.error(f"Failed to update call status: {str(e)}")
        activity.logger.exception(f"Failed to update call status: {str(e)}")
        raise


@activity.defn(name="persist_processing_skip_state")
async def persist_processing_skip_state(input: PersistProcessingSkipStateInput) -> None:
    """Persist post-call processing skip state.

    Stores a general processing skip marker + reason in call_metadata and
    optionally marks all evaluation cells as skipped for clear UI rendering.
    """
    close_old_connections()

    try:
        child_rerun_id = _current_eval_only_child_rerun_id()
        applied = await sync_to_async(_persist_processing_skip_state_locked)(
            input, child_rerun_id
        )
        if not applied:
            activity.logger.info(
                "persist_processing_skip_state_skipped_stale_owner "
                f"call_id={input.call_id}"
            )

    except CallExecution.DoesNotExist as err:
        activity.logger.error(f"Call not found while setting outcomes: {input.call_id}")
        raise Exception(f"Call not found: {input.call_id}") from err
    except Exception as e:
        activity.logger.error(f"Failed to set call processing outcomes: {str(e)}")
        activity.logger.exception(f"Failed to set call processing outcomes: {str(e)}")
        raise


@activity.defn(name="check_call_balance")
async def check_call_balance(input: CheckBalanceInput) -> CheckBalanceOutput:
    """
    Check if organization can make a call (free tier limit check).

    Uses the postpaid metering system. Free plans have hard caps on
    voice_sim_minutes / text_sim_tokens. Paid plans always pass.

    Timeout: 30 seconds
    Queue: tasks_s
    """
    close_old_connections()

    try:
        activity.logger.info(f"Checking call usage for org_id={input.org_id}")

        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            check_usage = None

        # Meter the call as its usage is recorded (text_call or voice_call).
        if check_usage is not None:
            action = "voice_call"
            if input.call_id:
                from simulate.services.harness_usage import native_call_action_for_call

                action = await sync_to_async(native_call_action_for_call)(input.call_id)
            result = await sync_to_async(check_usage)(input.org_id, action)

            if not result.allowed:
                activity.logger.warning(
                    f"Call blocked for org {input.org_id}: {result.reason}"
                )
                if input.test_execution_id or input.call_id:
                    from simulate.services.harness_usage import (
                        record_native_org_usage_refusal,
                    )

                    try:
                        await sync_to_async(record_native_org_usage_refusal)(
                            input.test_execution_id,
                            call_id=input.call_id,
                            error_code=getattr(result, "error_code", None),
                            reason=result.reason or "Usage limit exceeded",
                        )
                    except Exception:  # noqa: BLE001 - recording refusal metadata must not mask the org limit refusal
                        activity.logger.exception(
                            "Failed to record native org usage refusal for execution=%s call=%s",
                            input.test_execution_id,
                            input.call_id,
                        )
                return CheckBalanceOutput(
                    sufficient=False,
                    error=result.reason or "Usage limit exceeded",
                    error_code=getattr(result, "error_code", None),
                )

        if input.test_execution_id:
            from simulate.services.harness_usage import check_native_run_usage

            run_decision = await sync_to_async(check_native_run_usage)(
                input.test_execution_id, call_id=input.call_id
            )
            if not run_decision.get("allowed", True):
                activity.logger.warning(
                    "Call blocked by native run limit for test_execution=%s: %s",
                    input.test_execution_id,
                    run_decision.get("reason"),
                )
                return CheckBalanceOutput(
                    sufficient=False,
                    error=run_decision.get("reason")
                    or "This run reached its credit limit.",
                    error_code=run_decision.get("error_code"),
                )

        return CheckBalanceOutput(sufficient=True)

    except Exception as e:
        activity.logger.error(f"Failed to check balance: {str(e)}")
        activity.logger.exception(f"Failed to check balance: {str(e)}")
        return CheckBalanceOutput(
            sufficient=False,
            error=str(e),
        )


@activity.defn(name="release_call_slot")
async def release_call_slot(input: ReleaseSlotInput) -> None:
    """
    Signal the dispatcher to release this call's rate limit slot.

    Sends signal to CallDispatcherWorkflow to free up capacity.

    Timeout: 10 seconds
    Queue: tasks_s
    """
    # Release stale DB connections to prevent PgBouncer pool exhaustion
    close_old_connections()

    try:
        activity.logger.info(f"Releasing call slot for call_id={input.call_id}")

        from simulate.temporal.signals import SIGNAL_RELEASE_SLOT
        from tfc.temporal.common.client import get_client

        # Get singleton Temporal client
        client = await get_client()

        # Send signal to dispatcher
        handle = client.get_workflow_handle("call-dispatcher-singleton")
        await handle.signal(SIGNAL_RELEASE_SLOT, input.call_id)

        activity.logger.info(f"Released call slot for call_id={input.call_id}")

    except Exception as e:
        activity.logger.error(f"Failed to release call slot: {str(e)}")
        activity.logger.exception(f"Failed to release call slot: {str(e)}")
        # Re-raise so Temporal's SIGNAL_RETRY_POLICY can retry the signal delivery.
        # Swallowing this exception causes permanent slot leaks in the dispatcher.
        raise


@activity.defn(name="signal_call_completed")
async def signal_call_completed(input: SignalCallCompleteInput) -> None:
    """
    Signal parent workflow that this call completed.

    Sends minimal completion data to TestExecutionWorkflow.

    Timeout: 10 seconds
    Queue: tasks_s
    """
    try:
        activity.logger.info(
            f"Signaling call completion: call_id={input.call_id}, status={input.status}"
        )

        from simulate.temporal.signals import SIGNAL_CALL_COMPLETED
        from tfc.temporal.common.client import get_client

        # Get singleton Temporal client
        client = await get_client()

        from simulate.temporal.types.test_execution import CallCompletedSignal

        # Send signal to parent workflow
        # Note: signal() only accepts one argument after signal name, so we use a dataclass
        handle = client.get_workflow_handle(input.workflow_id)
        await handle.signal(
            SIGNAL_CALL_COMPLETED,
            CallCompletedSignal(
                call_id=input.call_id,
                status=input.status,
                failed=input.failed,
            ),
        )

        activity.logger.info(f"Signaled call completion for call_id={input.call_id}")

    except Exception as e:
        activity.logger.error(f"Failed to signal call completion: {str(e)}")
        activity.logger.exception(f"Failed to signal call completion: {str(e)}")
        # Re-raise so SIGNAL_RETRY_POLICY can retry delivery.
        # Swallowing this causes the parent to wait indefinitely for signals
        # that were "sent" but never received.
        raise


@activity.defn(name="signal_call_analyzing")
async def signal_call_analyzing(input: SignalCallAnalyzingInput) -> None:
    """
    Signal parent workflow that this call has entered ANALYZING state.

    Sent when a call completes and begins processing results/evaluations.
    This allows the parent TestExecutionWorkflow to transition to EVALUATING
    status when all calls have entered this state.

    Timeout: 10 seconds
    Queue: tasks_s
    """
    try:
        activity.logger.info(f"Signaling call analyzing: call_id={input.call_id}")

        from simulate.temporal.signals import SIGNAL_CALL_ANALYZING
        from tfc.temporal.common.client import get_client

        # Get singleton Temporal client
        client = await get_client()

        from simulate.temporal.types.test_execution import CallAnalyzingSignal

        # Send signal to parent workflow
        handle = client.get_workflow_handle(input.workflow_id)
        await handle.signal(
            SIGNAL_CALL_ANALYZING,
            CallAnalyzingSignal(call_id=input.call_id),
        )

        activity.logger.info(f"Signaled call analyzing for call_id={input.call_id}")

    except Exception as e:
        activity.logger.error(f"Failed to signal call analyzing: {str(e)}")
        activity.logger.exception(f"Failed to signal call analyzing: {str(e)}")
        # Re-raise so SIGNAL_RETRY_POLICY can retry delivery.
        # Swallowing this causes the parent to deadlock waiting for
        # call_analyzing signals that were never received.
        raise


@activity.defn(name="signal_slots_granted_batch")
async def signal_slots_granted_batch(input: SignalSlotBatchInput) -> None:
    """
    Signal multiple workflows that their slots are granted.

    Batch signaling for efficiency - dispatcher grants multiple slots at once.
    Uses asyncio.gather for parallel signaling to avoid sequential bottleneck.

    If a grant signal fails (workflow not found/already completed), we release
    the slot back to the dispatcher to prevent permanent slot leaks.

    Timeout: 30 seconds
    Queue: tasks_s
    """
    import asyncio

    try:
        activity.logger.info(f"Signaling {len(input.grants)} slot grants in parallel")

        from simulate.temporal.signals import SIGNAL_RELEASE_SLOT, SIGNAL_SLOT_GRANTED
        from tfc.temporal.common.client import get_client

        # Get singleton Temporal client
        client = await get_client()

        async def signal_one(grant: dict) -> tuple[str, bool, str]:
            """Signal a single workflow, return (call_id, success, error)."""
            try:
                handle = client.get_workflow_handle(grant["workflow_id"])
                await handle.signal(SIGNAL_SLOT_GRANTED, grant["call_id"])
                return (grant["call_id"], True, "")
            except Exception as e:
                return (grant["call_id"], False, str(e))

        # Signal all workflows in parallel
        results = await asyncio.gather(
            *[signal_one(grant) for grant in input.grants],
            return_exceptions=True,
        )

        # Log results and collect failed grant call_ids for cleanup
        success_count = 0
        failed_call_ids = []
        for result in results:
            if isinstance(result, Exception):
                activity.logger.error(
                    f"Signal task failed with exception: {str(result)}"
                )
            elif result[1]:  # success
                success_count += 1
            else:  # failed
                activity.logger.error(
                    f"Failed to signal slot grant for call {result[0]}: {result[2]}"
                )
                failed_call_ids.append(result[0])

        activity.logger.info(
            f"Completed signaling {success_count}/{len(input.grants)} slot grants"
        )

        # Release slots for failed grants back to the dispatcher.
        # Without this, the dispatcher thinks these calls are active but the
        # workflows never received the grant — causing permanent slot leaks.
        if failed_call_ids:
            activity.logger.warning(
                f"Releasing {len(failed_call_ids)} slots for failed grant signals: {failed_call_ids}"
            )
            dispatcher_handle = client.get_workflow_handle("call-dispatcher-singleton")
            release_tasks = [
                dispatcher_handle.signal(SIGNAL_RELEASE_SLOT, call_id)
                for call_id in failed_call_ids
            ]
            release_results = await asyncio.gather(
                *release_tasks, return_exceptions=True
            )
            for i, release_result in enumerate(release_results):
                if isinstance(release_result, Exception):
                    activity.logger.error(
                        f"Failed to release slot for failed grant {failed_call_ids[i]}: {release_result}"
                    )

    except Exception as e:
        activity.logger.error(f"Failed to signal slot grants: {str(e)}")
        activity.logger.exception(f"Failed to signal slot grants: {str(e)}")
        # CRITICAL: Re-raise so Temporal knows activity failed.
        # The dispatcher keeps pending_grants for retry on next iteration (line 496).
        # Without re-raising, Temporal considers the activity "succeeded" and
        # the dispatcher clears pending_grants - causing permanent slot leaks.
        raise


@activity.defn(name="request_call_slot")
async def request_call_slot(input: RequestSlotInput) -> None:
    """
    Request rate limit slot from dispatcher workflow.

    Signals the CallDispatcherWorkflow to request a slot for this call.
    Auto-starts the dispatcher if it doesn't exist (singleton pattern).
    Workflow waits for SLOT_GRANTED signal before proceeding with call execution.

    Timeout: 10 seconds
    Queue: tasks_s
    """
    try:
        activity.logger.info(
            f"Requesting slot for call_id={input.call_id}, "
            f"workflow_id={input.workflow_id}, org_id={input.org_id}"
        )

        from temporalio.common import WorkflowIDConflictPolicy
        from temporalio.service import RPCError

        from ee.voice.temporal.workflows.call_dispatcher_workflow import (
            CallDispatcherWorkflow,
        )
        from simulate.temporal.constants import QUEUE_L
        from simulate.temporal.signals import SIGNAL_REQUEST_SLOT
        from tfc.temporal.common.client import get_client

        client = await get_client()
        dispatcher_id = "call-dispatcher-singleton"

        # Retry logic for transient failures
        max_attempts = 3
        last_error = None

        for attempt in range(max_attempts):
            try:
                # Start dispatcher if not running, or get existing handle
                # USE_EXISTING policy returns existing workflow handle if already running
                handle = await client.start_workflow(
                    CallDispatcherWorkflow.run,
                    None,  # No initial state
                    id=dispatcher_id,
                    task_queue=QUEUE_L,
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )

                # Signal the dispatcher to request a slot
                signal_data = {
                    "workflow_id": input.workflow_id,
                    "call_id": input.call_id,
                    "org_id": input.org_id,
                    "priority": 0,
                }
                if input.agent_definition_id:
                    signal_data["agent_definition_id"] = input.agent_definition_id
                    signal_data["agent_concurrency_limit"] = (
                        input.agent_concurrency_limit
                    )
                await handle.signal(SIGNAL_REQUEST_SLOT, signal_data)
                activity.logger.info(f"Requested slot for call_id={input.call_id}")
                return  # Success

            except RPCError as e:
                last_error = e
                activity.logger.warning(
                    f"Failed to signal dispatcher (attempt {attempt + 1}/{max_attempts}): {str(e)}"
                )
                # Loop will retry

        raise RuntimeError(
            f"Failed to signal dispatcher after {max_attempts} attempts: {last_error}"
        )

    except Exception as e:
        activity.logger.error(f"Failed to request call slot: {str(e)}")
        activity.logger.exception(f"Failed to request call slot: {str(e)}")
        # Re-raise so Temporal can retry the activity
        raise


@activity.defn(name="report_workflow_error")
async def report_workflow_error(input: ReportErrorInput) -> None:
    """
    Report workflow exceptions via structlog.

    Workflows can't directly report errors because workflow.logger doesn't
    have error tracking integration. This activity runs outside the workflow
    sandbox and uses structlog which captures exceptions.

    Timeout: 10 seconds
    Queue: tasks_s
    """
    from tfc.logging.temporal import get_logger

    logger = get_logger(__name__)
    logger.exception(
        f"{input.workflow_name} error: {input.error_message}",
        workflow_name=input.workflow_name,
        workflow_id=input.workflow_id,
        error_type=input.error_type,
        **input.context,
    )
