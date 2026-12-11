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
from simulate.services.harness_build_retry import retryable
from simulate.services.harness_held_builds import (
    HOLD_DEADLINE,
    HOLD_KEY,
    HOLD_STAGE,
    NOT_HELD,
    release_held_build,
    release_held_builds,
    sweep_held_builds,
)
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
from simulate.tests.test_harness_agent_creation import _job, _post
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect

pytestmark = pytest.mark.django_db

Status = HarnessAgentVersionRuntime.PreflightStatus


@pytest.fixture
def pending(agent, production):  # noqa: F811
    with patch(NUDGE):
        return _connect(agent, parent=production, commit="b")


def _held_build(client, workspace, agent, version):  # noqa: F811
    job = _job(
        _post(client, workspace, _creation(agent, agent_version_id=str(version.id)))
    )
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert job.current_stage == HOLD_STAGE
    return job


def test_a_held_build_whose_check_fails_ends_with_the_checks_reason(
    client,  # noqa: F811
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
    assert not retryable(job)


def test_a_build_naming_a_version_whose_check_already_failed_is_still_refused(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    agent,  # noqa: F811
    pending,
):
    fail(pending.id, code="credentials_rejected", message="Rejected", retryable=False)
    jobs = HostedHarnessJob.no_workspace_objects.count()

    refused = _post(
        client, workspace, _creation(agent, agent_version_id=str(pending.id))
    )

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["error"] == "version_not_ready"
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

    with django_capture_on_commit_callbacks(execute=True), patch(NUDGE):
        _preflight(pending)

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
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=pending
    ).update(preflight_status=Status.PASSED)
    gates.start.side_effect = RuntimeError("temporal down")

    release_held_build(job.id)

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.RECEIVED
    assert job.current_stage == HOLD_STAGE
    assert job.payload["metadata"][HOLD_KEY]["agent_version_id"] == str(pending.id)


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
