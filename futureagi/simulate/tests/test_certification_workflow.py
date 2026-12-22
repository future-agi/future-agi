"""ProductionCertificationWorkflow behavior tests (mocked activities).

Proves the plan's workflow-level invariants without a real harness:

- at most ``max_active_cases`` cases are in flight at once
- an individual case failure never stops the campaign (no behavioral retry)
- the cancel signal drains running cases and skips pending ones
- each case is submitted exactly once (exact-once dispatch)
- notifications are delivered via the outbox activity and delivery failure
  never changes the campaign result
"""

import uuid

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.certification import (
    CertificationCampaignInput,
    CertificationCaseInput,
    CertificationCasesOutput,
    CertificationFinalizeOutput,
    CertificationNotifyOutput,
    CertificationPollOutput,
    CertificationReconcileOutput,
    CertificationResultInput,
    CertificationSubmitOutput,
    CertificationWorkflowInput,
)
from simulate.temporal.workflows.certification_case_workflow import (
    CertificationCaseWorkflow,
)
from simulate.temporal.workflows.certification_workflow import (
    ProductionCertificationWorkflow,
)


class RecordingActivities:
    """In-memory stand-ins for the DB-backed certification activities."""

    def __init__(
        self, case_ids, fail_case_ids=(), done_after=1, max_duration_seconds=7200
    ):
        self.case_ids = list(case_ids)
        self.fail_case_ids = set(fail_case_ids)
        self.done_after = done_after
        self.max_duration_seconds = max_duration_seconds
        self.submitted = []
        self.run_submitted = []
        self.canceled = []
        self.poll_calls = {}
        self.recorded = []
        self.recorded_details = []
        self.deliver_calls = 0
        self.finalized = False
        self.in_flight = 0
        self.max_in_flight = 0

    @activity.defn(name="certification_load_cases")
    async def load(self, _input: CertificationCampaignInput):
        return CertificationCasesOutput(
            pending_cases=[
                CertificationCaseInput(
                    case_id=case_id,
                    max_duration_seconds=self.max_duration_seconds,
                )
                for case_id in self.case_ids
            ],
            max_active_cases=2,
        )

    @activity.defn(name="certification_submit_case")
    async def submit(self, input: CertificationCaseInput):
        if input.case_id in self.fail_case_ids:
            raise ApplicationError("submission exploded")
        self.submitted.append(input.case_id)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        return CertificationSubmitOutput(hosted_harness_job_id=f"job-{input.case_id}")

    @activity.defn(name="certification_submit_run")
    async def submit_run(self, input: CertificationCaseInput):
        self.run_submitted.append(input.case_id)
        return CertificationSubmitOutput(
            hosted_harness_job_id=f"run-job-{input.case_id}"
        )

    @activity.defn(name="certification_poll_case")
    async def poll(self, input: CertificationCaseInput):
        self.poll_calls[input.case_id] = self.poll_calls.get(input.case_id, 0) + 1
        done = (
            input.case_id in self.canceled
            or self.poll_calls[input.case_id] >= self.done_after
        )
        if done:
            self.in_flight = max(0, self.in_flight - 1)
        return CertificationPollOutput(
            done=done,
            job_state="canceled" if input.case_id in self.canceled else "completed",
        )

    @activity.defn(name="certification_reconcile_case")
    async def reconcile(self, input: CertificationCaseInput):
        return CertificationReconcileOutput(ok=True, missing=[], failure_class=None)

    @activity.defn(name="certification_record_case_result")
    async def record(self, input: CertificationResultInput):
        self.recorded.append((input.case_id, input.outcome))
        self.recorded_details.append(input)

    @activity.defn(name="certification_deliver_notifications")
    async def deliver(self, _input: CertificationCampaignInput):
        self.deliver_calls += 1
        return CertificationNotifyOutput(delivered=1, failed=0, skipped=0)

    @activity.defn(name="certification_cancel_case")
    async def cancel(self, input: CertificationCaseInput):
        self.canceled.append(input.case_id)
        self.in_flight = max(0, self.in_flight - 1)

    @activity.defn(name="certification_finalize_campaign")
    async def finalize(self, _input: CertificationCampaignInput):
        self.finalized = True
        completed = sum(outcome == "completed" for _, outcome in self.recorded)
        failed = sum(outcome == "failed" for _, outcome in self.recorded)
        state = "completed_with_failures" if failed else "completed"
        return CertificationFinalizeOutput(
            state=state, cases_completed=completed, cases_failed=failed
        )

    def all(self):
        return [
            self.load,
            self.submit,
            self.submit_run,
            self.poll,
            self.reconcile,
            self.record,
            self.deliver,
            self.cancel,
            self.finalize,
        ]


@pytest.mark.asyncio
async def test_caps_concurrency_at_two_and_completes_every_case(
    temporal_test_server_options,
):
    # Two polls per case forces overlap. With 8 cases, more than two concurrent would
    # exceed the cap if the parent didn't gate dispatch.
    acts = RecordingActivities([f"case-{i}" for i in range(8)], done_after=2)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-1"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.cases_completed == 8
    assert result.cases_failed == 0
    assert acts.max_in_flight <= 2
    assert sorted(acts.submitted) == sorted(acts.case_ids)  # exactly-once each
    assert sorted(acts.run_submitted) == sorted(acts.case_ids)
    assert len(acts.recorded) == 8
    assert acts.finalized


@pytest.mark.asyncio
async def test_case_failure_does_not_stop_the_campaign(
    temporal_test_server_options,
):
    acts = RecordingActivities(["case-a", "case-b", "case-c"], fail_case_ids={"case-b"})
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-2"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    # The failed case never reached submission, but the campaign kept going.
    assert result.cases_completed == 2
    assert result.cases_failed == 1
    assert sorted(acts.submitted) == ["case-a", "case-c"]
    assert acts.finalized


@pytest.mark.asyncio
async def test_cancel_signal_drains_running_and_skips_pending(
    temporal_test_server_options,
):
    acts = RecordingActivities(
        ["case-a", "case-b", "case-c", "case-d", "case-e", "case-f"],
        done_after=999_999,  # cases never finish on their own
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-3"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            # Let the first batch dispatch, then cancel.
            for _ in range(50):
                if len(acts.submitted) == 4:
                    break
                import asyncio

                await asyncio.sleep(0.05)
            await handle.signal("cancel")
            result = await handle.result()

    assert result.cases_completed == 0
    # Only dispatched cases get the cancel activity; pending ones never ran.
    assert sorted(acts.canceled) == sorted(acts.submitted)
    assert acts.finalized


@pytest.mark.asyncio
async def test_reconcile_failure_marks_case_failed_but_campaign_continues(
    temporal_test_server_options,
):
    acts = RecordingActivities(["case-a", "case-b"])

    @activity.defn(name="certification_reconcile_case")
    async def flaky_reconcile(input: CertificationCaseInput):
        if input.case_id == "case-a":
            return CertificationReconcileOutput(
                ok=False, missing=["transcripts"], failure_class="evidence"
            )
        return CertificationReconcileOutput(ok=True, missing=[], failure_class=None)

    activity_list = [
        acts.load,
        acts.submit,
        acts.submit_run,
        acts.poll,
        flaky_reconcile,
        acts.record,
        acts.deliver,
        acts.cancel,
        acts.finalize,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=activity_list,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-4"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.cases_completed == 1
    assert result.cases_failed == 1
    # Result recording still ran for the failed case with its failure class.
    assert ("case-a", "failed") in acts.recorded
    assert ("case-b", "completed") in acts.recorded


@pytest.mark.asyncio
async def test_case_deadline_cancels_stuck_job_and_fails_case(
    temporal_test_server_options,
):
    acts = RecordingActivities(
        ["case-stuck"],
        done_after=999_999,
        max_duration_seconds=60,
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-deadline"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert acts.canceled == ["case-stuck"]
    assert ("case-stuck", "failed") in acts.recorded
    assert result.cases_failed == 1


@pytest.mark.asyncio
async def test_parent_history_does_not_grow_with_case_duration(
    temporal_test_server_options,
):
    acts = RecordingActivities(
        ["case-a", "case-b"],
        done_after=24,
        max_duration_seconds=7200,
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-long-running"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert result.cases_completed == 2
    assert len(history.events) < 200


@pytest.mark.asyncio
async def test_submission_refusal_is_recorded_as_configuration_failure(
    temporal_test_server_options,
):
    acts = RecordingActivities(["case-refused"])

    @activity.defn(name="certification_submit_case")
    async def refused_submit(_input: CertificationCaseInput):
        raise ApplicationError(
            "invalid certification configuration",
            type="CertificationConfigurationError",
            non_retryable=True,
        )

    activities = [
        refused_submit,
        acts.poll,
        acts.reconcile,
        acts.record,
        acts.cancel,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                CertificationCaseWorkflow.run,
                CertificationCaseInput(case_id="case-refused"),
                id=f"cert-case-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result == "failed"
    assert acts.recorded == [("case-refused", "failed")]
    assert acts.recorded_details[0].failure_class == "configuration"


@pytest.mark.asyncio
async def test_cancel_race_uses_terminal_job_state_when_workflow_already_closed(
    temporal_test_server_options,
):
    acts = RecordingActivities(["case-race"])
    client = {}
    polls = []
    reconciled = []

    @activity.defn(name="certification_submit_run")
    async def submit_run_then_cancel(input: CertificationCaseInput):
        # The cancel lands while the run is in flight.
        info = activity.info()
        await client["c"].get_workflow_handle(info.workflow_id).signal("cancel")
        return CertificationSubmitOutput(hosted_harness_job_id="run-job")

    @activity.defn(name="certification_cancel_case")
    async def closed_cancel(_input: CertificationCaseInput):
        raise ApplicationError("workflow already closed", non_retryable=True)

    @activity.defn(name="certification_poll_case")
    async def poll(_input: CertificationCaseInput):
        polls.append(1)
        # Environment done; run still running; run finished before the cancel landed.
        done = len(polls) != 2
        return CertificationPollOutput(
            done=done, job_state="completed" if done else "running"
        )

    @activity.defn(name="certification_reconcile_case")
    async def capture_reconcile(input: CertificationCaseInput):
        reconciled.append(input.expected_terminal)
        return CertificationReconcileOutput(ok=True, missing=[], failure_class=None)

    activities = [
        acts.submit,
        submit_run_then_cancel,
        poll,
        capture_reconcile,
        acts.record,
        closed_cancel,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        client["c"] = env.client
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                CertificationCaseWorkflow.run,
                CertificationCaseInput(case_id="case-race"),
                id=f"cert-case-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result == "completed"
    assert reconciled == ["completed"]
    assert acts.recorded == [("case-race", "completed")]


@pytest.mark.asyncio
async def test_cancel_after_the_environment_completes_skips_the_run(
    temporal_test_server_options,
):
    acts = RecordingActivities(["case-built"])
    client = {}
    reconciled = []

    @activity.defn(name="certification_poll_case")
    async def completing_poll_with_cancel(_input: CertificationCaseInput):
        # The cancel lands as the environment build finishes.
        info = activity.info()
        await client["c"].get_workflow_handle(info.workflow_id).signal("cancel")
        return CertificationPollOutput(done=True, job_state="completed")

    @activity.defn(name="certification_reconcile_case")
    async def capture_reconcile(input: CertificationCaseInput):
        reconciled.append(input.expected_terminal)
        return CertificationReconcileOutput(ok=True, missing=[], failure_class=None)

    activities = [
        acts.submit,
        acts.submit_run,
        completing_poll_with_cancel,
        capture_reconcile,
        acts.record,
        acts.cancel,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        client["c"] = env.client
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                CertificationCaseWorkflow.run,
                CertificationCaseInput(case_id="case-built"),
                id=f"cert-case-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result == "canceled"
    assert acts.run_submitted == []
    assert reconciled == []
    assert acts.recorded == [("case-built", "canceled")]


@pytest.mark.asyncio
async def test_broken_notification_outbox_never_fails_the_campaign(
    temporal_test_server_options,
):
    # Delivery failure must never abort in-flight cases or fail the campaign.
    acts = RecordingActivities(["case-a", "case-b"], done_after=1)
    delivery_calls = 0

    @activity.defn(name="certification_deliver_notifications")
    async def broken_deliver(_input: CertificationCampaignInput):
        nonlocal delivery_calls
        delivery_calls += 1
        raise ApplicationError("outbox unavailable", non_retryable=True)

    activities = [
        acts.load,
        acts.submit,
        acts.submit_run,
        acts.poll,
        acts.reconcile,
        acts.record,
        broken_deliver,
        acts.cancel,
        acts.finalize,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            output = await env.client.execute_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-broken-outbox"),
                id=f"cert-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert output.state == "completed"
    assert output.cases_completed == 2
    assert output.cases_failed == 0
    assert delivery_calls >= 1
    assert acts.canceled == []
    assert acts.finalized is True


@pytest.mark.asyncio
async def test_parent_failure_still_finalizes_the_campaign(
    temporal_test_server_options,
):
    # When a non-notification orchestration activity fails, the parent must
    # still finalize the campaign so it never stays active and blocks the next
    # deployment.
    acts = RecordingActivities(["case-a", "case-b"], done_after=1)

    @activity.defn(name="certification_load_cases")
    async def broken_load(_input: CertificationCampaignInput):
        raise ApplicationError("database unavailable", non_retryable=True)

    activities = [
        broken_load,
        acts.submit,
        acts.submit_run,
        acts.poll,
        acts.reconcile,
        acts.record,
        acts.deliver,
        acts.cancel,
        acts.finalize,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow, ProductionCertificationWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with pytest.raises(WorkflowFailureError):
                await env.client.execute_workflow(
                    ProductionCertificationWorkflow.run,
                    CertificationWorkflowInput(campaign_id="camp-parent-crash"),
                    id=f"cert-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )

    assert acts.finalized is True
