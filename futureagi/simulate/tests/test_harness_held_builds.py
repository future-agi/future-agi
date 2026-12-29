"""A build naming an agent version whose check is still pending is held: made and
bound, never started, until the check settles. A pass starts it once; a failure or
a check that never settles ends it with the reason."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.agent_version_steps import fail
from simulate.services.harness_build_retry import retry_failed_build, retryable
from simulate.services.harness_design_review import (
    AWAITING_APPROVAL,
    AWAITING_STAGE,
    READING,
    READING_STAGE,
    REVIEW_KEY,
)
from simulate.services.harness_held_builds import (
    HOLD_DEADLINE,
    HOLD_KEY,
    HOLD_STAGE,
    NOT_HELD,
    STARTED,
    release_held_build,
    release_held_builds,
    sweep_held_builds,
)
from simulate.services.hosted_harness import HostedHarnessError, delete_environment
from simulate.tests.test_build_from_agent import (
    NUDGE,
    _creation,
)
from simulate.tests.test_build_from_agent import (
    agent as agent,  # noqa: F401 - fixture
)
from simulate.tests.test_build_from_agent import (
    production as production,  # noqa: F401 - fixture
)
from simulate.tests.test_build_from_agent import (
    versioning_on as versioning_on,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import URL, _job, _post
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect
from simulate.tests.test_harness_design_review import CONTRACT

pytestmark = pytest.mark.django_db

Status = HarnessAgentVersionRuntime.PreflightStatus

AUTHORING = "simulate.services.harness_usage.require_harness_authoring"
CANCEL = "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
READ_CONTRACT = "simulate.services.agent_contracts.stored_read_contract"
KEEP_CONTRACT = "simulate.services.agent_contracts.store_environment_contract"
SCHEDULE_READING = "simulate.tasks.harness_agent_versions.schedule_design_reading"


@pytest.fixture
def pending(agent, production):  # noqa: F811
    with patch(NUDGE):
        return _connect(agent, parent=production, commit="b")


@pytest.fixture
def review_on(settings, pending):
    settings.HARNESS_DESIGN_REVIEW_ENABLED = True
    settings.HARNESS_SEED_CONTRACT_ENABLED = True
    settings.ALK_HOSTED_BUILDER_SESSION = True
    settings.HARNESS_HOSTED_DESIGN_REVIEW_ENABLED = False
    with patch(READ_CONTRACT, return_value=None) as contract:
        yield contract


def _hold_requested(agent, version):  # noqa: F811
    return {
        **_creation(agent, agent_version_id=str(version.id)),
        "hold_until_checked": True,
    }


def _held_build(client, workspace, agent, version):  # noqa: F811
    job = _job(_post(client, workspace, _hold_requested(agent, version)))
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert job.current_stage == HOLD_STAGE
    return job


def _refuses_retry(job, user):
    assert not retryable(job)
    with patch(AUTHORING), pytest.raises(HostedHarnessError) as refused:
        retry_failed_build(job, user=user, base_url="https://platform.example.com")
    assert (refused.value.code, refused.value.status_code) == (
        "build_retry_version_not_checked",
        409,
    )


def test_a_held_build_whose_check_fails_ends_with_the_checks_reason(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    django_capture_on_commit_callbacks,
):
    job = _held_build(client, workspace, agent, pending)

    with django_capture_on_commit_callbacks(execute=True):
        fail(
            pending.id,
            code="credentials_rejected",
            message="Rejected by the provider: ANTHROPIC_API_KEY",
            retryable=False,
        )

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure["stage"] == HOLD_STAGE
    assert job.failure["code"] == "credentials_rejected"
    assert "Rejected by the provider: ANTHROPIC_API_KEY" in job.failure["message"]
    assert HOLD_KEY not in job.payload["metadata"]
    gates.start.assert_not_called()
    _refuses_retry(job, user)
    gates.start.assert_not_called()


def test_a_build_naming_a_version_whose_check_already_failed_is_still_refused(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    fail(pending.id, code="credentials_rejected", message="Rejected", retryable=False)
    jobs = HostedHarnessJob.no_workspace_objects.count()

    refused = _post(client, workspace, _hold_requested(agent, pending))

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["error"] == "version_not_ready"
    assert HostedHarnessJob.no_workspace_objects.count() == jobs
    gates.start.assert_not_called()


def test_a_build_naming_a_pending_version_without_asking_to_hold_is_refused(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    jobs = HostedHarnessJob.no_workspace_objects.count()

    refused = _post(
        client, workspace, _creation(agent, agent_version_id=str(pending.id))
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["error"] == "version_not_ready"
    assert body["preflight_status"] == Status.PENDING
    assert "nothing was built" in body["message"]
    assert HostedHarnessJob.no_workspace_objects.count() == jobs
    gates.start.assert_not_called()


def test_a_held_build_starts_once_when_its_check_passes(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    django_capture_on_commit_callbacks,
):
    job = _held_build(client, workspace, agent, pending)
    seen = []
    gates.start.side_effect = lambda *args: seen.append(
        HostedHarnessJob.no_workspace_objects.get(id=job.id).state
    )

    with django_capture_on_commit_callbacks(execute=True), patch(NUDGE):
        _preflight(pending)

    assert seen == [HostedHarnessJob.State.QUEUED]
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.current_stage == "queued"
    assert HOLD_KEY not in job.payload["metadata"]
    assert gates.start.call_count == 1
    assert gates.start.call_args.args[0] == str(job.id)

    # A second settle, or a second worker, finds nothing held.
    release_held_builds(pending.id)
    assert release_held_build(job.id) == NOT_HELD
    assert gates.start.call_count == 1


def test_a_held_build_stays_held_when_its_start_cannot_be_scheduled(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    job = _held_build(client, workspace, agent, pending)
    deadline = job.deadline_at
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=pending
    ).update(preflight_status=Status.PASSED)
    gates.start.side_effect = RuntimeError("temporal down")

    release_held_build(job.id)

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert job.current_stage == HOLD_STAGE
    assert job.payload["metadata"][HOLD_KEY]["agent_version_id"] == str(pending.id)
    assert job.deadline_at == deadline


def test_stopping_a_held_build_ends_it_with_no_workflow_and_no_retry(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    job = _held_build(client, workspace, agent, pending)

    with patch(CANCEL) as cancel:
        response = client.post(
            f"{URL}{job.id}/cancel/",
            {},
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    cancel.assert_not_called()
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.current_stage == HostedHarnessJob.State.CANCELED
    assert job.terminal_at is not None
    _refuses_retry(job, user)

    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=pending
    ).update(preflight_status=Status.PASSED)
    assert release_held_build(job.id) == NOT_HELD
    gates.start.assert_not_called()


def test_deleting_a_held_build_closes_it_in_place(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    job = _held_build(client, workspace, agent, pending)

    with patch(CANCEL) as cancel:
        delete_environment(job)

    cancel.assert_not_called()
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.deleted
    assert job.terminal_at is not None
    assert HOLD_KEY not in job.payload["metadata"]
    assert not retryable(job)
    gates.start.assert_not_called()


def test_the_sweep_fails_a_build_held_past_its_deadline(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    job = _held_build(client, workspace, agent, pending)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        created_at=timezone.now() - HOLD_DEADLINE - timedelta(minutes=1)
    )

    counts = sweep_held_builds()

    job.refresh_from_db()
    assert counts["failed"] == 1
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure["code"] == "agent_check_timed_out"
    assert "check didn't finish in time" in job.failure["message"]
    gates.start.assert_not_called()


def test_the_sweep_keeps_a_build_held_within_its_deadline(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    job = _held_build(client, workspace, agent, pending)

    counts = sweep_held_builds()

    job.refresh_from_db()
    assert counts == {"checked": 1, "started": 0, "failed": 0}
    assert job.state == HostedHarnessJob.State.RECEIVED
    gates.start.assert_not_called()


def test_the_sweep_starts_a_held_build_whose_settle_was_missed(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    job = _held_build(client, workspace, agent, pending)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=pending
    ).update(preflight_status=Status.PASSED)

    counts = sweep_held_builds()

    job.refresh_from_db()
    assert counts["started"] == 1
    assert job.state == HostedHarnessJob.State.QUEUED
    gates.start.assert_called_once()


def test_a_reviewed_code_agent_build_is_held_without_beginning_its_review(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    review_on,
):
    job = _held_build(client, workspace, agent, pending)

    assert job.agent_version_id == pending.id
    assert job.payload["metadata"][HOLD_KEY]["agent_version_id"] == str(pending.id)
    assert REVIEW_KEY not in job.payload["metadata"]
    gates.start.assert_not_called()


def test_a_held_reviewed_build_opens_its_design_review_when_its_check_passes(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    review_on,
):
    job = _held_build(client, workspace, agent, pending)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=pending
    ).update(preflight_status=Status.PASSED)
    review_on.return_value = CONTRACT

    with patch(KEEP_CONTRACT, return_value="kept.json"):
        assert release_held_build(job.id) == STARTED

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert job.current_stage == AWAITING_STAGE
    assert HOLD_KEY not in job.payload["metadata"]
    review = job.payload["metadata"][REVIEW_KEY]
    assert review["status"] == AWAITING_APPROVAL
    assert review["agent_version_id"] == str(pending.id)
    gates.start.assert_not_called()

    assert release_held_build(job.id) == NOT_HELD
    gates.start.assert_not_called()


@pytest.mark.parametrize("stored_contract", [None, CONTRACT], ids=["none", "stored"])
def test_a_held_clone_of_a_connected_agent_is_queued_not_reviewed_when_released(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    review_on,
    stored_contract,
    django_capture_on_commit_callbacks,
):
    job = _held_build(client, workspace, agent, pending)
    job.payload["agent"]["mode"] = "provider_import"
    job.save(update_fields=["payload"])
    review_on.return_value = stored_contract

    with django_capture_on_commit_callbacks(execute=True), patch(NUDGE):
        _preflight(pending)

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.current_stage == "queued"
    assert HOLD_KEY not in job.payload["metadata"]
    assert REVIEW_KEY not in job.payload["metadata"]
    assert gates.start.call_count == 1
    assert gates.start.call_args.args[0] == str(job.id)


def test_a_held_reviewed_build_reads_its_design_once_when_none_is_stored(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    review_on,
    django_capture_on_commit_callbacks,
):
    job = _held_build(client, workspace, agent, pending)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=pending
    ).update(preflight_status=Status.PASSED)

    with (
        patch(SCHEDULE_READING) as schedule,
        django_capture_on_commit_callbacks(execute=True),
    ):
        release_held_builds(pending.id)
        release_held_builds(pending.id)

    schedule.assert_called_once_with(str(job.id))
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert job.current_stage == READING_STAGE
    assert HOLD_KEY not in job.payload["metadata"]
    review = job.payload["metadata"][REVIEW_KEY]
    assert review["status"] == READING
    assert review["agent_version_id"] == str(pending.id)
    gates.start.assert_not_called()


def test_a_held_reviewed_build_whose_check_fails_ends_with_the_checks_reason(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    review_on,
    django_capture_on_commit_callbacks,
):
    job = _held_build(client, workspace, agent, pending)

    with django_capture_on_commit_callbacks(execute=True):
        fail(
            pending.id,
            code="credentials_rejected",
            message="Rejected by the provider: ANTHROPIC_API_KEY",
            retryable=False,
        )

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.failure["stage"] == HOLD_STAGE
    assert job.failure["code"] == "credentials_rejected"
    assert "Rejected by the provider: ANTHROPIC_API_KEY" in job.failure["message"]
    assert HOLD_KEY not in job.payload["metadata"]
    assert REVIEW_KEY not in job.payload["metadata"]
    _refuses_retry(job, user)
    gates.start.assert_not_called()


def test_a_reviewed_code_agent_build_of_a_pending_version_without_a_hold_is_refused(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
    review_on,
):
    jobs = HostedHarnessJob.no_workspace_objects.count()

    refused = _post(
        client, workspace, _creation(agent, agent_version_id=str(pending.id))
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    body = refused.json()
    assert body["error"] == "version_not_ready"
    assert body["preflight_status"] == Status.PENDING
    assert HostedHarnessJob.no_workspace_objects.count() == jobs
    gates.start.assert_not_called()


def test_the_held_build_sweep_runs_every_five_minutes_as_a_registered_activity():
    from simulate.tasks.harness_agent_versions import (
        sweep_held_builds as sweep_task,
    )
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES

    (config,) = [
        schedule
        for schedule in ALL_SCHEDULES
        if schedule.schedule_id == "sweep-held-builds"
    ]
    assert (config.activity_name, config.interval_seconds, config.queue) == (
        sweep_task._activity_name,
        300,
        "default",
    )
    assert sweep_task._metadata["max_retries"] == 0
    default_activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS[sweep_task._activity_name] in default_activities
