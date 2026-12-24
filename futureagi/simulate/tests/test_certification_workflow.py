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


@pytest.mark.asyncio
async def test_settled_and_build_only_cases_and_replayer_determinism(
    temporal_test_server_options,
):
    """Verify settled skips poll+run, run_after_build=False skips submit_run,
    peak concurrency respects max_active=4 over 12 cases, and Replayer replays
    captured parent + child histories cleanly."""
    from temporalio.worker import Replayer

    case_ids = [f"case-{i}" for i in range(12)]
    acts = RecordingActivities(case_ids, done_after=1)

    @activity.defn(name="certification_load_cases")
    async def load_12(_input: CertificationCampaignInput):
        return CertificationCasesOutput(
            pending_cases=[
                CertificationCaseInput(case_id=cid, max_duration_seconds=3600)
                for cid in case_ids
            ],
            max_active_cases=4,
        )

    @activity.defn(name="certification_submit_case")
    async def submit_mixed(input: CertificationCaseInput):
        acts.submitted.append(input.case_id)
        if input.case_id == "case-0":
            return CertificationSubmitOutput(
                hosted_harness_job_id="", settled=True, run_after_build=False
            )
        acts.in_flight += 1
        acts.max_in_flight = max(acts.max_in_flight, acts.in_flight)
        return CertificationSubmitOutput(
            hosted_harness_job_id=f"job-{input.case_id}",
            settled=False,
            run_after_build=(input.case_id == "case-1"),
        )

    activities = [
        load_12,
        submit_mixed,
        acts.submit_run,
        acts.poll,
        acts.reconcile,
        acts.record,
        acts.deliver,
        acts.cancel,
        acts.finalize,
    ]
    parent_wf_id = f"cert-replay-{uuid.uuid4()}"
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
            handle = await env.client.start_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-12"),
                id=parent_wf_id,
                task_queue=QUEUE_RUNNER,
            )
            output = await handle.result()
            parent_history = await handle.fetch_history()
            child_handle = env.client.get_workflow_handle(f"{parent_wf_id}-case-case-1")
            child_history = await child_handle.fetch_history()

    assert output.state == "completed"
    assert output.cases_completed == 12
    assert acts.max_in_flight <= 4
    assert "case-0" not in acts.poll_calls
    assert acts.run_submitted == ["case-1"]

    replayer = Replayer(
        workflows=[ProductionCertificationWorkflow, CertificationCaseWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(parent_history)
    await replayer.replay_workflow(child_history)


@pytest.mark.asyncio
async def test_parked_case_fails_fast_and_cancels_parked_job(
    temporal_test_server_options,
):
    acts = RecordingActivities(["case-parked"], done_after=1)

    @activity.defn(name="certification_submit_case")
    async def submit_build_only(input: CertificationCaseInput):
        acts.submitted.append(input.case_id)
        return CertificationSubmitOutput(
            hosted_harness_job_id="job-parked", settled=False, run_after_build=False
        )

    @activity.defn(name="certification_poll_case")
    async def poll_parked(_input: CertificationCaseInput):
        return CertificationPollOutput(done=True, job_state="parked")

    @activity.defn(name="certification_reconcile_case")
    async def reconcile_parked(_input: CertificationCaseInput):
        return CertificationReconcileOutput(
            ok=False, missing=["job_not_parked"], failure_class="configuration"
        )

    activities = [
        submit_build_only,
        acts.submit_run,
        poll_parked,
        reconcile_parked,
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
            outcome = await env.client.execute_workflow(
                CertificationCaseWorkflow.run,
                CertificationCaseInput(
                    case_id="case-parked", max_duration_seconds=3600
                ),
                id=f"cert-parked-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert outcome == "failed"
    assert acts.canceled == ["case-parked"]
    assert acts.recorded_details[0].failure_class == "configuration"


@pytest.mark.asyncio
async def test_case_workflow_shares_single_deadline_across_build_and_run(
    temporal_test_server_options,
):
    """S4: Build + run phases share one max_duration_seconds budget rather than
    granting a fresh deadline per phase."""
    polls = {"build": 0, "run": 0}
    phase = {"current": "build"}
    recorded: list[CertificationResultInput] = []
    canceled: list[str] = []

    @activity.defn(name="certification_submit_case")
    async def submit_build(_input: CertificationCaseInput):
        return CertificationSubmitOutput(
            hosted_harness_job_id="job-b", settled=False, run_after_build=True
        )

    @activity.defn(name="certification_submit_run")
    async def submit_run(_input: CertificationCaseInput):
        phase["current"] = "run"
        return CertificationSubmitOutput(
            hosted_harness_job_id="job-r", settled=False, run_after_build=False
        )

    @activity.defn(name="certification_poll_case")
    async def poll_case(_input: CertificationCaseInput):
        polls[phase["current"]] += 1
        # Build finishes on poll #3 (after 2 x 300s sleeps = 600s); run never finishes.
        if phase["current"] == "build" and polls["build"] >= 3:
            return CertificationPollOutput(done=True, job_state="completed")
        return CertificationPollOutput(done=False, job_state="running")

    @activity.defn(name="certification_cancel_case")
    async def cancel_case(input: CertificationCaseInput):
        canceled.append(input.case_id)

    @activity.defn(name="certification_record_case_result")
    async def record_case(input: CertificationResultInput):
        recorded.append(input)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow],
            activities=[submit_build, submit_run, poll_case, cancel_case, record_case],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            outcome = await env.client.execute_workflow(
                CertificationCaseWorkflow.run,
                CertificationCaseInput(
                    case_id="case-shared-budget", max_duration_seconds=900
                ),
                id=f"cert-shared-budget-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert outcome == "failed"
    # Build spent ~600s (polls 1..3), leaving ~300s for run -> run hits deadline at poll 2
    # (not poll 4+ as it would if the 900s deadline had reset).
    assert polls["run"] <= 2
    assert canceled == ["case-shared-budget"]
    assert recorded[-1].failure_detail["reason"] == "case_deadline_exceeded"


@pytest.mark.asyncio
async def test_workflow_level_cancel_cancels_children_and_finalizes_campaign(
    temporal_test_server_options,
):
    """S4: Canceling ProductionCertificationWorkflow at the Temporal level cancels
    running child cases and finalizes the campaign so it never stays stuck RUNNING."""
    from temporalio.client import WorkflowFailureError

    acts = RecordingActivities(["case-cancel-wf"], done_after=99)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[ProductionCertificationWorkflow, CertificationCaseWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-cancel-wf"),
                id=f"cert-wf-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            # Wait briefly in virtual time so case-cancel-wf is running, then cancel workflow.
            await env.sleep(10)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await handle.result()

    assert acts.finalized is True
    assert "case-cancel-wf" in acts.canceled
    assert any(
        d.case_id == "case-cancel-wf" and d.outcome == "canceled"
        for d in acts.recorded_details
    )


@pytest.mark.asyncio
async def test_flushes_campaign_started_notification_before_first_case_finishes(
    temporal_test_server_options,
):
    """campaign_started outbox row is flushed immediately after load_cases,
    before any case finishes."""
    events: list[str] = []
    acts = RecordingActivities(["case-slow"], done_after=2)

    @activity.defn(name="certification_deliver_notifications")
    async def track_deliver(_input: CertificationCampaignInput):
        events.append("deliver")
        acts.deliver_calls += 1
        return CertificationNotifyOutput(delivered=1, failed=0, skipped=0)

    @activity.defn(name="certification_submit_case")
    async def track_submit(input: CertificationCaseInput):
        events.append(f"submit:{input.case_id}")
        acts.submitted.append(input.case_id)
        return CertificationSubmitOutput(
            hosted_harness_job_id=f"job-{input.case_id}",
            settled=False,
            run_after_build=False,
        )

    @activity.defn(name="certification_record_case_result")
    async def track_record(input: CertificationResultInput):
        events.append(f"record:{input.case_id}")
        acts.recorded.append((input.case_id, input.outcome))

    activities = [
        acts.load,
        track_submit,
        acts.submit_run,
        acts.poll,
        acts.reconcile,
        track_record,
        track_deliver,
        acts.cancel,
        acts.finalize,
    ]
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[ProductionCertificationWorkflow, CertificationCaseWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            output = await env.client.execute_workflow(
                ProductionCertificationWorkflow.run,
                CertificationWorkflowInput(campaign_id="camp-start-flush"),
                id=f"cert-start-flush-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert output.state == "completed"
    assert events[0] == "deliver"
    assert events.index("deliver") < events.index("submit:case-slow")
    assert events.index("deliver") < events.index("record:case-slow")


@pytest.mark.asyncio
async def test_cancel_settles_with_short_poll_interval(
    temporal_test_server_options,
):
    """After cancel is signaled to the hosted job, CertificationCaseWorkflow
    polls again after 15s (with bounded backoff) instead of sleeping 300s."""
    client = {}
    poll_count = 0
    canceled_ids: list[str] = []
    recorded: list[CertificationResultInput] = []

    @activity.defn(name="certification_submit_case")
    async def submit_build(_input: CertificationCaseInput):
        return CertificationSubmitOutput(
            hosted_harness_job_id="job-fast-cancel",
            settled=False,
            run_after_build=False,
        )

    @activity.defn(name="certification_poll_case")
    async def poll_case(_input: CertificationCaseInput):
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            info = activity.info()
            await client["c"].get_workflow_handle(info.workflow_id).signal("cancel")
            return CertificationPollOutput(done=False, job_state="running")
        if poll_count == 2:
            # First poll after cancel_signaled still settling -> tests backoff path.
            return CertificationPollOutput(done=False, job_state="running")
        return CertificationPollOutput(done=True, job_state="canceled")

    @activity.defn(name="certification_cancel_case")
    async def cancel_case(input: CertificationCaseInput):
        canceled_ids.append(input.case_id)

    @activity.defn(name="certification_reconcile_case")
    async def reconcile_case(_input: CertificationCaseInput):
        return CertificationReconcileOutput(ok=True, missing=[], failure_class=None)

    @activity.defn(name="certification_record_case_result")
    async def record_case(input: CertificationResultInput):
        recorded.append(input)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        client["c"] = env.client
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[CertificationCaseWorkflow],
            activities=[
                submit_build,
                poll_case,
                cancel_case,
                reconcile_case,
                record_case,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                CertificationCaseWorkflow.run,
                CertificationCaseInput(
                    case_id="case-fast-cancel", max_duration_seconds=3600
                ),
                id=f"cert-fast-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            outcome = await handle.result()
            history = await handle.fetch_history()

    timer_seconds = [
        ev.timer_started_event_attributes.start_to_fire_timeout.seconds
        for ev in history.events
        if ev.HasField("timer_started_event_attributes")
    ]
    assert outcome == "canceled"
    assert canceled_ids == ["case-fast-cancel"]
    assert poll_count == 3
    assert timer_seconds == [15, 30]
    assert recorded[-1].outcome == "canceled"
