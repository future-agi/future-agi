"""A launch that cannot reach the agent's source: git's refusals end it at once with
their cause, a stalled git is bounded, and credentials never reach the recorded reason."""

import asyncio
import subprocess
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.models import HostedHarnessJob
from simulate.selectors.held_back import person_failure_message
from simulate.services.harness_versioning.assembly import CertifyWaitRequired
from simulate.services.hosted_harness import HostedHarnessError, request_cancellation
from simulate.services.hosted_harness_gateway import github_checkout, run_git
from simulate.temporal.activities import hosted_harness_gateway as activities
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessGatewayInput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryInput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    HostedHarnessGatewayWorkflow,
)

TOKEN = "ghs_installationtoken123"


def _git_fails_with(stderr):
    def run(command, **_kwargs):
        failing = "fetch" in command
        return subprocess.CompletedProcess(
            command, 128 if failing else 0, stdout="", stderr=stderr if failing else ""
        )

    return run


def _checkout(tmp_path, stderr, token=TOKEN):
    with (
        patch("shutil.which", return_value="/usr/bin/git"),
        patch("subprocess.run", side_effect=_git_fails_with(stderr)),
    ):
        github_checkout("acme/support-agent", "release-2", tmp_path / "source", token)


@pytest.mark.parametrize(
    "stderr",
    [
        "remote: Repository not found.\nfatal: repository 'https://github.com/acme/support-agent.git/' not found",
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
        "fatal: Authentication failed for 'https://github.com/acme/support-agent.git/'",
    ],
)
def test_an_unreadable_repository_is_not_retried(tmp_path, stderr):
    with pytest.raises(HostedHarnessError) as refused:
        _checkout(tmp_path, stderr)

    assert refused.value.code == "github_repository_not_found"
    assert refused.value.retryable is False


def test_a_missing_branch_is_named_and_not_retried(tmp_path):
    with pytest.raises(HostedHarnessError) as refused:
        _checkout(tmp_path, "fatal: couldn't find remote ref release-2")

    assert refused.value.code == "github_ref_not_found"
    assert refused.value.retryable is False
    assert refused.value.message == (
        "release-2 is not a branch, tag or commit of acme/support-agent"
    )


def test_a_transient_git_failure_is_still_retried_without_credentials(tmp_path):
    stderr = (
        f"fatal: unable to access 'https://x-access-token:{TOKEN}@github.com/acme/"
        "support-agent.git/': The requested URL returned error: 502"
    )

    with pytest.raises(HostedHarnessError) as failed:
        _checkout(tmp_path, stderr)

    assert failed.value.code == "github_clone_failed"
    assert failed.value.retryable is True
    assert TOKEN not in failed.value.message
    assert "x-access-token" not in failed.value.message
    assert "https://[REDACTED]@github.com/acme/support-agent.git/" in (
        failed.value.message
    )


def test_a_stalled_git_is_stopped_and_retried():
    stalled = subprocess.TimeoutExpired(cmd=["git"], timeout=300)

    with (
        patch("subprocess.run", side_effect=stalled),
        pytest.raises(HostedHarnessError) as failed,
    ):
        run_git(["git", "-C", "/tmp/source", "fetch", "origin", "main"], {}, TOKEN)

    assert failed.value.code == "github_clone_timed_out"
    assert failed.value.retryable is True
    assert failed.value.message.startswith("git fetch did not finish in 5 minutes")


def test_a_stalled_transfer_is_dropped_by_git_itself(tmp_path):
    seen = []

    def run(command, env, **_kwargs):
        seen.append(env)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    with (
        patch("shutil.which", return_value="/usr/bin/git"),
        patch("subprocess.run", side_effect=run),
    ):
        github_checkout("acme/support-agent", "main", tmp_path / "source", "")

    assert all(
        (one["GIT_HTTP_LOW_SPEED_LIMIT"], one["GIT_HTTP_LOW_SPEED_TIME"])
        == ("1000", "60")
        for one in seen
    )


def _launch_raising(error):
    class Gateway:
        def launch(self, job, *, endpoint_base_url, **_kwargs):
            raise error

    return patch(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway", Gateway
    )


def _launch_input(job_id):
    return HostedHarnessGatewayInput(
        job_id=job_id,
        endpoint_base_url="https://example.test",
        max_infrastructure_attempts=2,
        initial_backoff_seconds=1,
        max_backoff_seconds=2,
    )


# The activities query on their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_the_launch_activity_ends_a_refused_source_at_once(organization, workspace):
    job = _job(organization, workspace)
    refusal = HostedHarnessError(
        "github_ref_not_found", "main is not a branch, tag or commit of acme/agent"
    )

    with _launch_raising(refusal), pytest.raises(ApplicationError) as raised:
        asyncio.run(activities.launch_hosted_harness_job(_launch_input(str(job.id))))

    assert raised.value.non_retryable is True
    assert raised.value.type == "github_ref_not_found"
    assert raised.value.details == (
        {
            "code": "github_ref_not_found",
            "message": "main is not a branch, tag or commit of acme/agent",
            "domain": "environment",
            "retryable": False,
        },
    )


# The activities query on their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_the_launch_activity_does_not_retry_a_stopped_launch(organization, workspace):
    from simulate.services.hosted_harness import LaunchStopped

    job = _job(organization, workspace)

    with _launch_raising(LaunchStopped()), pytest.raises(ApplicationError) as raised:
        asyncio.run(activities.launch_hosted_harness_job(_launch_input(str(job.id))))

    assert raised.value.non_retryable is True
    assert raised.value.type == "launch_stopped"


# The activities query on their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_the_launch_activity_leaves_a_transient_failure_to_retry(
    organization, workspace
):
    job = _job(organization, workspace)
    transient = HostedHarnessError(
        "github_clone_timed_out", "git fetch did not finish", retryable=True
    )

    with _launch_raising(transient), pytest.raises(ApplicationError) as raised:
        asyncio.run(activities.launch_hosted_harness_job(_launch_input(str(job.id))))

    assert raised.value.non_retryable is False
    assert raised.value.details[0]["domain"] == "infrastructure"
    assert raised.value.details[0]["retryable"] is True


class RefusedSourceActivities:
    def __init__(self, error) -> None:
        self.error = error
        self.launch_calls = 0
        self.recorded = None

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-1")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        self.launch_calls += 1
        raise self.error

    @activity.defn(name="record_hosted_harness_launch_failure")
    async def record(
        self, input: HostedHarnessLaunchFailureInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.recorded = input
        return HostedHarnessLaunchRecoveryOutput(state="failed")


async def _run_gateway(
    activities_under_test, job_id, temporal_test_server_options, *, cycle_start=None
):
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[
                activities_under_test.acquire,
                activities_under_test.recover,
                activities_under_test.launch,
                activities_under_test.record,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            return await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id=job_id,
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=3,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                    cycle_start=cycle_start,
                ),
                id=f"hosted-refused-source-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )


@pytest.mark.asyncio
async def test_a_refused_source_fails_on_its_first_launch_with_its_cause(
    temporal_test_server_options,
):
    cause = {
        "code": "github_repository_not_found",
        "message": "repository acme/agent was not found",
        "domain": "environment",
        "retryable": False,
    }
    refused = RefusedSourceActivities(
        ApplicationError(
            cause["message"], cause, type=cause["code"], non_retryable=True
        )
    )

    result = await _run_gateway(refused, "job-refused", temporal_test_server_options)

    assert result.state == "failed"
    assert refused.launch_calls == 1
    assert refused.recorded == HostedHarnessLaunchFailureInput(
        job_id="job-refused", slot_id="slot-1", **cause
    )


@pytest.mark.asyncio
async def test_a_transient_launch_failure_is_retried_and_its_last_cause_kept(
    temporal_test_server_options,
):
    cause = {
        "code": "github_clone_timed_out",
        "message": "git fetch did not finish in 5 minutes",
        "domain": "infrastructure",
        "retryable": True,
    }
    transient = RefusedSourceActivities(
        ApplicationError(cause["message"], cause, type=cause["code"])
    )

    await _run_gateway(transient, "job-transient", temporal_test_server_options)

    assert transient.launch_calls == 3
    assert transient.recorded == HostedHarnessLaunchFailureInput(
        job_id="job-transient", slot_id="slot-1", **cause
    )


def _job(organization, workspace):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )


# The activities query on their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_the_recorded_failure_is_the_launchs_own_cause(organization, workspace):
    job = _job(organization, workspace)

    asyncio.run(
        activities.record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(
                job_id=str(job.id),
                code="github_ref_not_found",
                message="release-2 is not a branch, tag or commit of acme/agent",
                domain="environment",
                retryable=False,
            )
        )
    )

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure == {
        "domain": "environment",
        "stage": "acquiring_source",
        "code": "github_ref_not_found",
        "message": "The hosted run could not launch: release-2 is not a branch, "
        "tag or commit of acme/agent",
        "retryable": False,
    }
    assert person_failure_message(job.failure) == job.failure["message"]


@pytest.mark.django_db(transaction=True)
def test_pre_attempt_stop_wins_over_launch_failure(
    organization, workspace, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.get_sandbox_provider", lambda: None
    )
    job = _job(organization, workspace)
    request_cancellation(job, "user_canceled")

    recovery = asyncio.run(
        activities.record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(job_id=str(job.id))
        )
    )

    job.refresh_from_db()
    assert recovery.state == job.state == HostedHarnessJob.State.CANCELED
    assert recovery.attempt_id is None
    assert job.terminal_at is not None
    assert job.failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["cleaning_up", "retry_wait"])
async def test_cancel_activity_keeps_waiting_for_a_terminal_job(monkeypatch, state):
    monkeypatch.setattr(activities, "_run_db", AsyncMock(return_value=state))
    outcome = await activities.cancel_hosted_harness_attempt(
        HostedHarnessAttemptInput(attempt_id="attempt-1")
    )
    assert not outcome.done
    assert outcome.state == state


# The platform's own refusal (an image without the sandbox SDK) is infrastructure, but
# no run again changes it: a person reads what is missing, not "run it again".
@pytest.mark.django_db(transaction=True)
def test_a_refused_launch_on_our_side_reads_in_its_own_words(organization, workspace):
    job = _job(organization, workspace)

    asyncio.run(
        activities.record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(
                job_id=str(job.id),
                code="sandbox_sdk_missing",
                message="the E2B SDK (`e2b`) is not installed in this backend image",
                domain="infrastructure",
                retryable=False,
            )
        )
    )

    job.refresh_from_db()
    assert job.failure["retryable"] is False
    assert person_failure_message(job.failure) == (
        "The hosted run could not launch: the E2B SDK (`e2b`) is not installed in "
        "this backend image"
    )


@pytest.mark.django_db(transaction=True)
def test_a_transient_launch_failure_keeps_the_run_again_wording(
    organization, workspace
):
    job = _job(organization, workspace)

    asyncio.run(
        activities.record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(
                job_id=str(job.id),
                code="github_clone_timed_out",
                message="git fetch did not finish in 5 minutes",
                domain="infrastructure",
            )
        )
    )

    job.refresh_from_db()
    assert "retryable" not in job.failure
    assert person_failure_message(job.failure).startswith(
        "Stopped — an issue occurred while running this."
    )


@pytest.mark.django_db(transaction=True)
def test_an_unnamed_launch_failure_keeps_the_generic_reason(organization, workspace):
    job = _job(organization, workspace)

    asyncio.run(
        activities.record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(job_id=str(job.id))
        )
    )

    job.refresh_from_db()
    assert job.failure["code"] == "hosted_launch_failed"
    assert job.failure["domain"] == "infrastructure"


@pytest.mark.django_db(transaction=True)
def test_the_launch_activity_returns_wait_seconds_for_sibling_certification(
    organization, workspace
):
    job = _job(organization, workspace)
    wait_exc = CertifyWaitRequired(
        bundle_id="bundle-1", leader_job_id="leader-1", wait_seconds=5.0
    )

    with _launch_raising(wait_exc):
        output = asyncio.run(
            activities.launch_hosted_harness_job(_launch_input(str(job.id)))
        )

    assert output == HostedHarnessLaunchOutput(attempt_id=None, wait_seconds=5.0)


@pytest.mark.django_db(transaction=True)
def test_launch_activity_heartbeats_while_blocking_launch_runs(organization, workspace):
    import dataclasses
    import threading

    from temporalio.testing import ActivityEnvironment

    job = _job(organization, workspace)
    started = threading.Event()
    release = threading.Event()
    heartbeats: list[tuple] = []

    class BlockingGateway:
        def launch(self, job, *, endpoint_base_url, cancel_event=None):
            started.set()
            release.wait(timeout=5)
            return type("Attempt", (), {"id": uuid.uuid4()})()

    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, heartbeat_timeout=timedelta(seconds=0.4))

    def _on_heartbeat(*details):
        heartbeats.append(details)
        if len(heartbeats) >= 3:
            release.set()

    env.on_heartbeat = _on_heartbeat

    async def _run():
        with patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
            BlockingGateway,
        ):
            return await env.run(
                activities.launch_hosted_harness_job,
                _launch_input(str(job.id)),
            )

    output = asyncio.run(_run())
    assert output.attempt_id
    assert started.is_set()
    assert len(heartbeats) >= 3


@pytest.mark.django_db(transaction=True)
def test_launch_activity_cancellation_propagates_through_sync_to_async(
    organization, workspace
):
    import threading

    from temporalio.testing import ActivityEnvironment

    from simulate.services.hosted_harness_gateway import _LaunchCancelled

    job = _job(organization, workspace)
    in_launch = threading.Event()
    saw_cancel = threading.Event()
    launch_exited = threading.Event()

    class BlockingGateway:
        def launch(self, job, *, endpoint_base_url, cancel_event=None):
            assert cancel_event is not None
            try:
                in_launch.set()
                if cancel_event.wait(timeout=5):
                    saw_cancel.set()
                    raise _LaunchCancelled()
                return type("Attempt", (), {"id": uuid.uuid4()})()
            finally:
                launch_exited.set()

    env = ActivityEnvironment()

    async def _run():
        with patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
            BlockingGateway,
        ):
            task = asyncio.create_task(
                env.run(
                    activities.launch_hosted_harness_job,
                    _launch_input(str(job.id)),
                )
            )
            while not in_launch.is_set():
                await asyncio.sleep(0.01)
            env.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

    asyncio.run(_run())
    assert saw_cancel.wait(timeout=5)
    assert launch_exited.wait(timeout=5)
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.RECEIVED


@pytest.mark.django_db
@pytest.mark.parametrize("cancel_stage", ["after_create", "before_exec"])
def test_launch_cancellation_deletes_sandbox_without_poisoning_job(
    organization, workspace, monkeypatch, cancel_stage
):
    import threading

    from simulate.services.harness_capacity import SandboxCapacity
    from simulate.services.hosted_harness import create_hosted_job
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _LaunchCancelled,
    )
    from simulate.tests.test_hosted_harness_gateway import _Daytona, _payload

    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"cancel-launch-{cancel_stage}",
        workspace=workspace,
    )
    client = _Daytona()
    cancel_event = threading.Event()
    exec_called = []

    orig_create = client.create

    def _create_and_maybe_cancel(*args, **kwargs):
        sandbox = orig_create(*args, **kwargs)
        if cancel_stage == "after_create":
            cancel_event.set()
        return sandbox

    orig_upload = client.sandbox.fs.upload_file

    def _upload_and_maybe_cancel(content, path):
        orig_upload(content, path)
        if cancel_stage == "before_exec":
            cancel_event.set()

    orig_exec = client.sandbox.process.execute_session_command

    def _track_exec(*args, **kwargs):
        exec_called.append((args, kwargs))
        return orig_exec(*args, **kwargs)

    client.create = _create_and_maybe_cancel
    client.sandbox.fs.upload_file = _upload_and_maybe_cancel
    client.sandbox.process.execute_session_command = _track_exec

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "a" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda _self, _job: (b"archive", "a" * 40),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 2, 4_096, 10, 1)
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        patch(
            "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort"
        ) as release_claim,
        pytest.raises(_LaunchCancelled),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            cancel_event=cancel_event,
        )

    release_claim.assert_not_called()
    assert client.deleted is True
    assert exec_called == []
    job.refresh_from_db()
    assert job.state not in {
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.RETRY_WAIT,
    }


@pytest.mark.django_db
def test_launch_cancellation_before_acquire_does_not_release_certify_claim(
    organization, workspace, monkeypatch
):
    import threading

    from simulate.services.hosted_harness import create_hosted_job
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _LaunchCancelled,
    )
    from simulate.tests.test_hosted_harness_gateway import _Daytona, _payload

    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="cancel-launch-before-acquire",
        workspace=workspace,
    )
    cancel_event = threading.Event()
    cancel_event.set()
    acquire_called = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda _self, _job: acquire_called.append(_job.id) or (b"archive", "a" * 40),
    )

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "a" * 64

    with (
        patch(
            "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort"
        ) as release_claim,
        pytest.raises(_LaunchCancelled),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            cancel_event=cancel_event,
        )

    release_claim.assert_not_called()
    assert acquire_called == []


@pytest.mark.django_db
def test_worker_death_mid_launch_retries_cleanly_without_orphaning_or_duplicating(
    organization, workspace, monkeypatch
):
    from simulate.models import HostedHarnessAttempt
    from simulate.services.harness_capacity import SandboxCapacity
    from simulate.services.hosted_harness import create_hosted_job, register_attempt
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.tests.test_hosted_harness_gateway import _Daytona, _payload

    # Case 1: worker died after recording provider_ref while still PROVISIONING.
    job1, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="worker-death-provisioning",
        workspace=workspace,
    )
    first_attempt = register_attempt(
        job1.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="orphan-sandbox-1",
        snapshot_name="alk-hosted-v1",
    ).attempt
    first_attempt.state = HostedHarnessAttempt.State.PROVISIONING
    first_attempt.save(update_fields=["state", "updated_at"])

    client = _Daytona()
    deleted_refs: list[str] = []
    orig_get = client.get
    orig_delete = client.delete

    def _track_get(sandbox_id, **kwargs):
        sandbox = orig_get(sandbox_id, **kwargs)
        sandbox.id = sandbox_id
        return sandbox

    def _track_delete(sandbox_or_id, **kwargs):
        ref = getattr(sandbox_or_id, "id", str(sandbox_or_id))
        deleted_refs.append(ref)
        return orig_delete(sandbox_or_id, **kwargs)

    client.get = _track_get
    client.delete = _track_delete
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "c" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda _self, _job: (b"archive", "a" * 40),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 2, 4_096, 10, 1)
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        second_attempt = gateway.launch(
            job1, endpoint_base_url="https://platform.example.com"
        )

    assert second_attempt.id != first_attempt.id
    assert second_attempt.attempt_number == 2
    assert "orphan-sandbox-1" in deleted_refs

    # Case 2: worker died after RUNNING transition before returning to Temporal.
    create_calls = []
    orig_create = client.create

    def _track_create(spec):
        create_calls.append(spec)
        return orig_create(spec)

    client.create = _track_create
    adopted = gateway.launch(job1, endpoint_base_url="https://platform.example.com")
    assert adopted.id == second_attempt.id
    assert create_calls == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete_fails", [False, True])
def test_before_exec_launch_cancellation_marks_deleted_sandbox_cleaned_and_releases_semaphore(
    organization, workspace, monkeypatch, delete_fails
):
    import threading

    from simulate.services.harness_capacity import SandboxCapacity
    from simulate.services.hosted_harness import create_hosted_job
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _LaunchCancelled,
    )
    from simulate.tests.test_hosted_harness_gateway import _Daytona, _payload

    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"cancel-before-exec-cleanup-{delete_fails}",
        workspace=workspace,
    )
    client = _Daytona()
    cancel_event = threading.Event()

    orig_upload = client.sandbox.fs.upload_file

    def _upload_and_cancel(content, path):
        orig_upload(content, path)
        cancel_event.set()

    client.sandbox.fs.upload_file = _upload_and_cancel
    if delete_fails:

        def _fail_delete(*_args, **_kwargs):
            raise RuntimeError("provider unreachable")

        client.delete = _fail_delete

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda _self, _job: (b"archive", "a" * 40),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 2, 4_096, 10, 1)
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
        ) as release_sem,
        pytest.raises(_LaunchCancelled),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            cancel_event=cancel_event,
        )

    assert release_sem.call_count == 1
    attempt = job.attempts.order_by("-attempt_number").first()
    assert attempt is not None
    assert attempt.provider_ref
    if delete_fails:
        assert attempt.cleanup_verified_at is None
    else:
        assert attempt.cleanup_verified_at is not None
        recovery = asyncio.run(
            activities.record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(
                    job_id=str(job.id), message="heartbeat timeout"
                )
            )
        )
        assert recovery.attempt_id is None
        assert recovery.state == HostedHarnessJob.State.FAILED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete_fails", [False, True])
def test_after_create_launch_cancellation_releases_slot_and_semaphore(
    organization, workspace, monkeypatch, delete_fails
):
    import threading

    from simulate.models import SandboxSlot
    from simulate.services.harness_capacity import SandboxCapacity
    from simulate.services.hosted_harness import create_hosted_job
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _LaunchCancelled,
    )
    from simulate.tests.test_hosted_harness_gateway import _Daytona, _payload

    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"cancel-after-create-cleanup-{delete_fails}",
        workspace=workspace,
    )
    client = _Daytona()
    cancel_event = threading.Event()
    orig_create = client.create

    def _create_and_cancel(*args, **kwargs):
        sandbox = orig_create(*args, **kwargs)
        cancel_event.set()
        return sandbox

    client.create = _create_and_cancel
    if delete_fails:

        def _fail_delete(*_args, **_kwargs):
            raise RuntimeError("provider unreachable")

        client.delete = _fail_delete

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda _self, _job: (b"archive", "a" * 40),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        },
    )
    selected_capacity = SandboxCapacity("selected", 2, 4_096, 10, 1)
    with (
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
        ) as release_sem,
        pytest.raises(_LaunchCancelled),
    ):
        gateway.launch(
            job,
            endpoint_base_url="https://platform.example.com",
            cancel_event=cancel_event,
        )

    assert release_sem.call_count == 1
    assert job.attempts.count() == 0
    slot = SandboxSlot.no_workspace_objects.get(
        kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(job.id)
    )
    if delete_fails:
        assert slot.state == SandboxSlot.State.ACTIVE
        assert slot.provider_ref
    else:
        assert client.deleted is True
        assert slot.state == SandboxSlot.State.RELEASED
        assert slot.release_reason == "launch_cancelled"


@pytest.mark.django_db(transaction=True)
def test_record_hosted_harness_launch_failure_releases_remote_browser_semaphore(
    organization, workspace
):
    job = _job(organization, workspace)
    with patch(
        "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
    ) as release_sem:
        recovery = asyncio.run(
            activities.record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(
                    job_id=str(job.id),
                    code="hosted_launch_failed",
                    message="retries exhausted",
                )
            )
        )

    assert recovery.attempt_id is None
    assert recovery.state == HostedHarnessJob.State.FAILED
    assert release_sem.call_count == 1
