from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    CancelledError,
    ChildWorkflowError,
    FailureError,
)

from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.certification import (
    ACTIVITY_MAX_ATTEMPTS,
    CertificationCampaignInput,
    CertificationCasesOutput,
    CertificationFinalizeOutput,
    CertificationResultInput,
    CertificationWorkflowInput,
    CertificationWorkflowOutput,
)
from simulate.temporal.workflows.certification_case_workflow import (
    CertificationCaseWorkflow,
)

_ACTIVITY_RETRY = RetryPolicy(
    maximum_attempts=ACTIVITY_MAX_ATTEMPTS,
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=15),
)
# Finalizing after a failure must outlast the outage that caused it, or the
# campaign stays active and blocks every later one.
_FINALIZE_AFTER_FAILURE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=5),
)


@workflow.defn
class ProductionCertificationWorkflow:
    """Durable parent: runs a campaign's cases as ordinary hosted jobs.

    At most ``max_active_cases`` cases are in flight, an individual case
    failure never stops the campaign (no behavioral retry — the hosted
    gateway already owns infrastructure retries), a cancel signal drains
    running cases through the same cancellation path as manual jobs, and
    exact-once job/notification behavior comes from the case idempotency
    keys and the notification outbox.
    """

    def __init__(self) -> None:
        self.cancel_requested = False
        self._state = "pending"
        self._running: dict = {}

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.query
    def status(self) -> dict:
        return {"state": self._state, "cancel_requested": self.cancel_requested}

    async def _cancel_case(self, case_input) -> None:
        """Stop a case's hosted job when its own workflow can no longer do it."""
        try:
            await workflow.execute_activity(
                "certification_cancel_case",
                case_input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=4),
                retry_policy=_ACTIVITY_RETRY,
            )
        except ActivityError as exc:
            workflow.logger.warning(
                "certification case %s cancel failed: %s", case_input.case_id, exc
            )

    async def _deliver_notifications(
        self, campaign_input: CertificationCampaignInput
    ) -> None:
        """Best-effort outbox flush; delivery failure must never alter campaign results."""
        try:
            await workflow.execute_activity(
                "certification_deliver_notifications",
                campaign_input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=_ACTIVITY_RETRY,
            )
        except ActivityError as exc:
            workflow.logger.warning(
                "certification_deliver_notifications_failed campaign_id=%s error=%s",
                campaign_input.campaign_id,
                exc,
            )

    @workflow.run
    async def run(
        self, input: CertificationWorkflowInput
    ) -> CertificationWorkflowOutput:
        campaign_input = CertificationCampaignInput(campaign_id=input.campaign_id)
        try:
            await self._run_cases(campaign_input)
            finalize = await workflow.execute_activity(
                "certification_finalize_campaign",
                campaign_input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=_ACTIVITY_RETRY,
                result_type=CertificationFinalizeOutput,
            )
        except (asyncio.CancelledError, CancelledError):
            self.cancel_requested = True
            for case_input, _ in list(self._running.values()):
                await self._cancel_case(case_input)
                try:
                    await workflow.execute_activity(
                        "certification_record_case_result",
                        CertificationResultInput(
                            case_id=case_input.case_id,
                            outcome="canceled",
                            failure_detail={"reason": "workflow_canceled"},
                        ),
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=_ACTIVITY_RETRY,
                    )
                except (ActivityError, asyncio.CancelledError, CancelledError) as exc:
                    workflow.logger.warning(
                        "certification_record_cancel_failed case_id=%s error=%s",
                        case_input.case_id,
                        exc,
                    )
            try:
                await workflow.execute_activity(
                    "certification_finalize_campaign",
                    campaign_input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_FINALIZE_AFTER_FAILURE_RETRY,
                )
            except (ActivityError, asyncio.CancelledError, CancelledError) as exc:
                workflow.logger.warning(
                    "certification_finalize_on_cancel_failed campaign_id=%s error=%s",
                    campaign_input.campaign_id,
                    exc,
                )
            raise
        except FailureError:
            for case_input, _ in list(self._running.values()):
                await self._cancel_case(case_input)
            await workflow.execute_activity(
                "certification_finalize_campaign",
                campaign_input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=_FINALIZE_AFTER_FAILURE_RETRY,
            )
            await self._deliver_notifications(campaign_input)
            raise
        await self._deliver_notifications(campaign_input)
        self._state = finalize.state
        return CertificationWorkflowOutput(
            campaign_id=input.campaign_id,
            state=finalize.state,
            cases_completed=finalize.cases_completed,
            cases_failed=finalize.cases_failed,
        )

    async def _run_cases(self, campaign_input: CertificationCampaignInput) -> None:
        loaded = await workflow.execute_activity(
            "certification_load_cases",
            campaign_input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=_ACTIVITY_RETRY,
            result_type=CertificationCasesOutput,
        )
        self._state = "running"
        # Flush the campaign_started outbox row immediately rather than waiting
        # for the first case to finish.
        await self._deliver_notifications(campaign_input)
        self.cancel_requested = self.cancel_requested or loaded.cancel_requested
        pending = list(loaded.pending_cases)
        resume_active = list(loaded.active_cases)
        max_active = max(1, loaded.max_active_cases)
        running = self._running
        cancel_handled = False

        async def wait_for_child(handle):
            return await handle

        async def start_case(case_input):
            handle = await workflow.start_child_workflow(
                CertificationCaseWorkflow.run,
                case_input,
                id=f"{workflow.info().workflow_id}-case-{case_input.case_id}",
                task_queue=QUEUE_RUNNER,
            )
            running[asyncio.create_task(wait_for_child(handle))] = (
                case_input,
                handle,
            )

        for case_input in resume_active:
            await start_case(case_input)

        while pending or running:
            while pending and len(running) < max_active and not self.cancel_requested:
                await start_case(pending.pop(0))
            if self.cancel_requested and not cancel_handled:
                for task, (case_input, handle) in running.items():
                    if task.done():
                        continue
                    try:
                        await handle.signal(CertificationCaseWorkflow.cancel)
                    except FailureError as exc:
                        # The case closed while the signal was in flight.
                        workflow.logger.warning(
                            "certification case %s cancel signal failed: %s",
                            case_input.case_id,
                            exc,
                        )
                for case_input in pending:
                    await workflow.execute_activity(
                        "certification_record_case_result",
                        CertificationResultInput(
                            case_id=case_input.case_id,
                            outcome="canceled",
                            failure_detail={"reason": "canceled_before_dispatch"},
                        ),
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=_ACTIVITY_RETRY,
                    )
                pending = []
                cancel_handled = True
            if not running:
                break

            def child_finished_or_cancel_requested(
                cancel_already_handled: bool = cancel_handled,
            ) -> bool:
                return (self.cancel_requested and not cancel_already_handled) or any(
                    task.done() for task in running
                )

            await workflow.wait_condition(child_finished_or_cancel_requested)
            done = [task for task in running if task.done()]
            for task in done:
                case_input, _ = running.pop(task)
                try:
                    task.result()
                except CancelledError:
                    raise
                except ChildWorkflowError as exc:
                    workflow.logger.error(
                        "certification case %s raised: %s", case_input.case_id, exc
                    )
                    await self._cancel_case(case_input)
                    await workflow.execute_activity(
                        "certification_record_case_result",
                        CertificationResultInput(
                            case_id=case_input.case_id,
                            outcome="failed",
                            failure_class="environment",
                            failure_detail={
                                "reason": "workflow_activity_exhausted",
                                "error": str(exc)[:500],
                            },
                        ),
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=_ACTIVITY_RETRY,
                    )
                # Flush outbox rows as cases land; delivery failure never
                # changes results.
                await self._deliver_notifications(campaign_input)
