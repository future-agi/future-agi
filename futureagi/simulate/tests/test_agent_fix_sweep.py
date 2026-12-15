"""The sweep that ends a fix nothing drives any more."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    AgentFixRun,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import HashKind, VersionOrigin, VersionStatus
from simulate.services.agent_fix_runs import close_fix_run
from simulate.services.agent_fix_sweep import START_GRACE, sweep_lost_fix_runs
from simulate.tests.test_agent_fix_services import _fix_run
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

State = AgentFixRun.State
SWEEP = "simulate.services.agent_fix_sweep"
# _fix_run allows 30 minutes; the token grace is 10 more.
OVERDUE = timedelta(minutes=30 + 10 + 1)


@pytest.fixture
def workflows():
    """The fixes whose workflow still runs, and the sandboxes the sweep released."""
    running: set[str] = set()
    with (
        patch(
            f"{SWEEP}.agent_fix_workflow_running",
            side_effect=lambda fix_run_id: fix_run_id in running,
        ) as asked,
        patch(f"{SWEEP}.release") as release,
        patch(f"{SWEEP}.signal_agent_fix_admitted") as admit,
        patch(
            "simulate.services.agent_fix_sandbox.signal_agent_fix_admitted"
        ) as sandbox_admit,
    ):
        yield SimpleNamespace(
            running=running,
            asked=asked,
            release=release,
            admit=admit,
            sandbox_admit=sandbox_admit,
        )


def _aged(fix_run, age=START_GRACE + timedelta(minutes=1)):
    """The fix as if it was created, and started when it ran, ``age`` ago."""
    then = timezone.now() - age
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        created_at=then, started_at=then if fix_run.started_at else None
    )
    fix_run.refresh_from_db()
    return fix_run


def test_a_fix_its_workflow_still_drives_is_left_alone(source_run, workflows):
    fix_run = _aged(_fix_run(source_run))
    workflows.running.add(str(fix_run.id))

    assert sweep_lost_fix_runs() == {
        "checked": 1,
        "closed": 0,
        "variation_rows_left": 0,
    }

    fix_run.refresh_from_db()
    assert fix_run.state == State.RUNNING
    workflows.release.assert_not_called()


@pytest.mark.parametrize(
    ("state", "started", "ended", "code"),
    [
        (State.RUNNING, True, State.FAILED, "fix_workflow_lost"),
        (State.QUEUED, False, State.FAILED, "fix_dispatch_failed"),
        (State.STOPPING, True, State.STOPPED, None),
    ],
    ids=["running", "never-started", "stopping"],
)
def test_a_fix_whose_workflow_is_gone_ends_and_frees_its_sandbox(
    source_run, workflows, state, started, ended, code
):
    fix_run = _fix_run(source_run, state=state)
    if not started:
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(started_at=None)
        fix_run.refresh_from_db()
    fix_run = _aged(fix_run)

    assert sweep_lost_fix_runs() == {
        "checked": 1,
        "closed": 1,
        "variation_rows_left": 0,
    }

    fix_run.refresh_from_db()
    assert fix_run.state == ended
    assert (fix_run.failure or {}).get("code") == code
    assert fix_run.finished_at is not None
    assert fix_run.token_hash == ""
    workflows.release.assert_called_once_with(str(fix_run.id), segment=0)


def test_a_fix_past_its_deadline_ends_even_while_its_workflow_runs(
    source_run, workflows
):
    fix_run = _aged(_fix_run(source_run), OVERDUE)
    workflows.running.add(str(fix_run.id))

    assert sweep_lost_fix_runs() == {
        "checked": 1,
        "closed": 1,
        "variation_rows_left": 0,
    }

    fix_run.refresh_from_db()
    assert (fix_run.state, fix_run.failure["code"]) == (
        State.OUT_OF_TIME,
        "fix_deadline",
    )
    # A stuck workflow can still describe itself as running; it is not asked.
    workflows.asked.assert_not_called()


def test_a_queued_fix_is_swept_only_after_its_queue_wait_and_the_grace(
    source_run, workflows, settings
):
    # A 30-minute fix waits the hour the setting gives, so its sweep comes at 70 minutes.
    settings.AGENT_FIX_MAX_RUNNING = 0
    settings.AGENT_FIX_MAX_QUEUED_SECONDS = 3600
    fix_run = _fix_run(source_run, state=State.QUEUED)
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(started_at=None)
    fix_run.refresh_from_db()
    workflows.running.add(str(fix_run.id))

    _aged(fix_run, OVERDUE)
    waiting = sweep_lost_fix_runs()
    _aged(fix_run, timedelta(minutes=60 + 10 + 1))
    late = sweep_lost_fix_runs()

    fix_run.refresh_from_db()
    assert (waiting["closed"], late["closed"]) == (0, 1)
    assert (fix_run.state, fix_run.failure["code"]) == (
        State.FAILED,
        "fix_queue_timeout",
    )


def _active_fixes_on_copies(source_run, count, *, same_created_at=False):
    """``count`` running fixes, each on its own copy of the source run's environment
    (an environment holds one active fix), aged past the grace without hitting the
    fix deadline, returned in ``(created_at, id)`` order."""
    environment = HostedHarnessJob.no_workspace_objects.get(
        id=source_run.environment_id
    )
    env_fields = {
        field.attname: getattr(environment, field.attname)
        for field in HostedHarnessJob._meta.concrete_fields
    }
    copies = []
    for _ in range(count):
        copy_id = uuid.uuid4()
        copies.append(
            HostedHarnessJob(
                **{
                    **env_fields,
                    "id": copy_id,
                    "run_id": uuid.uuid4(),
                    "idempotency_key": f"copy-{copy_id.hex}",
                    "test_execution_id": None,
                }
            )
        )
    HostedHarnessJob.no_workspace_objects.bulk_create(copies)

    template = _fix_run(source_run)
    fix_fields = {
        field.attname: getattr(template, field.attname)
        for field in AgentFixRun._meta.concrete_fields
    }
    AgentFixRun.no_workspace_objects.filter(id=template.id).delete()

    if same_created_at:
        shared = timezone.now() - START_GRACE - timedelta(minutes=2)
        timestamps = [shared] * count
    else:
        oldest = timezone.now() - START_GRACE - timedelta(seconds=count + 60)
        timestamps = [oldest + timedelta(seconds=index) for index in range(count)]

    fix_runs = [
        AgentFixRun(
            **{
                **fix_fields,
                "id": uuid.uuid4(),
                "environment_id": copy.id,
                "started_at": created_at,
            }
        )
        for copy, created_at in zip(copies, timestamps, strict=True)
    ]
    AgentFixRun.no_workspace_objects.bulk_create(fix_runs)
    for fix_run, created_at in zip(fix_runs, timestamps, strict=True):
        fix_run.created_at = created_at
    AgentFixRun.no_workspace_objects.bulk_update(fix_runs, ["created_at"])
    return sorted(fix_runs, key=lambda run: (run.created_at, run.id))


def _closed_fixes_with_bound_variations(source_run, finished_ats):
    """Closed fixes on private variations suites whose dataset rows are still bound,
    returned in ``(finished_at, id)`` order."""
    environment = source_run.environment
    bound_scenario_id = (
        HostedHarnessScenario._base_manager.filter(
            job=environment, scenario__isnull=False
        )
        .values_list("scenario_id", flat=True)
        .first()
    )
    assert bound_scenario_id is not None
    fix_runs = []
    for finished_at in finished_ats:
        fix_run = _fix_run(source_run, state=State.STOPPED, finished_at=finished_at)
        scenario_key = f"var-{fix_run.id.hex}"
        suite = HarnessSuiteVersion.no_workspace_objects.create(
            job=environment,
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.FIX,
            hash=f"fix-suite-{fix_run.id.hex}",
            hash_kind=HashKind.TREE_V1,
            archive_object_key="",
            archive_sha256="",
            archive_size=0,
            fix_run=fix_run,
            documents={"variations": {scenario_key: "parent"}},
        )
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            suite_version=suite
        )
        HostedHarnessScenario._base_manager.create(
            job=environment,
            scenario_key=scenario_key,
            scenario_id=bound_scenario_id,
            deleted=True,
        )
        fix_runs.append(fix_run)
    return sorted(fix_runs, key=lambda run: (run.finished_at, run.id))


def test_the_sweep_checks_every_active_fix_past_one_batch(source_run, workflows):
    # More active fixes than one batch holds; only the newest one's workflow is gone.
    *driven, lost = _active_fixes_on_copies(source_run, 150)
    workflows.running.update(str(fix_run.id) for fix_run in driven)

    counts = sweep_lost_fix_runs()

    lost.refresh_from_db()
    assert counts == {"checked": 150, "closed": 1, "variation_rows_left": 0}
    assert (lost.state, lost.failure["code"]) == (State.FAILED, "fix_workflow_lost")
    workflows.release.assert_called_once_with(str(lost.id), segment=0)


def test_the_sweep_pages_across_identical_created_at_timestamps_without_skipping(
    source_run, workflows
):
    fix_runs = _active_fixes_on_copies(source_run, 5, same_created_at=True)
    workflows.running.update({str(fix_runs[1].id), str(fix_runs[3].id)})

    with patch(f"{SWEEP}._BATCH_LIMIT", 2):
        counts = sweep_lost_fix_runs()

    assert counts == {"checked": 5, "closed": 3, "variation_rows_left": 0}
    assert [call.args[0] for call in workflows.asked.call_args_list] == [
        str(run.id) for run in fix_runs
    ]
    for run in fix_runs:
        run.refresh_from_db()
    assert [run.state for run in fix_runs] == [
        State.FAILED,
        State.RUNNING,
        State.FAILED,
        State.RUNNING,
        State.FAILED,
    ]


def test_rows_closing_mid_sweep_do_not_skip_the_next_batch(source_run, workflows):
    fix_runs = _active_fixes_on_copies(source_run, 5)

    with patch(f"{SWEEP}._BATCH_LIMIT", 2):
        counts = sweep_lost_fix_runs()

    assert counts == {"checked": 5, "closed": 5, "variation_rows_left": 0}
    for run in fix_runs:
        run.refresh_from_db()
        assert (run.state, run.failure["code"]) == (State.FAILED, "fix_workflow_lost")
    assert workflows.release.call_count == 5


def test_a_failing_close_in_an_earlier_batch_does_not_block_later_batches(
    source_run, workflows
):
    fix_runs = _active_fixes_on_copies(source_run, 5)
    # Fail on the last row of the first batch (the cursor row itself).
    failing = fix_runs[1]

    def _close(fix_run_id, state, *, failure=None, expected_segment=None):
        if fix_run_id == failing.id:
            raise RuntimeError("close failed")
        return close_fix_run(
            fix_run_id, state, failure=failure, expected_segment=expected_segment
        )

    with (
        patch(f"{SWEEP}._BATCH_LIMIT", 2),
        patch(f"{SWEEP}.close_fix_run", side_effect=_close),
    ):
        counts = sweep_lost_fix_runs()

    assert counts == {"checked": 5, "closed": 4, "variation_rows_left": 0}
    for run in fix_runs:
        run.refresh_from_db()
    assert failing.state == State.RUNNING
    for run in fix_runs:
        if run.id != failing.id:
            assert (run.state, run.failure["code"]) == (
                State.FAILED,
                "fix_workflow_lost",
            )
    assert workflows.release.call_count == 4


def test_variation_row_sweep_pages_all_batches_and_a_failing_drop_does_not_starve_later_fixes(
    source_run, workflows
):
    now = timezone.now()
    tied = now - timedelta(minutes=10)
    fix_runs = _closed_fixes_with_bound_variations(
        source_run,
        [tied, tied, tied, now - timedelta(minutes=5), now - timedelta(minutes=1)],
    )
    # Every fix in the first batch fails cleanup; later batches must still run.
    failing_ids = {fix_runs[0].id, fix_runs[1].id}
    seen = []

    def _drop(fix_run):
        seen.append(fix_run.id)
        return fix_run.id not in failing_ids

    with (
        patch(f"{SWEEP}._BATCH_LIMIT", 2),
        patch(f"{SWEEP}.drop_variation_rows", side_effect=_drop),
    ):
        counts = sweep_lost_fix_runs()

    assert seen == [run.id for run in fix_runs]
    assert counts == {"checked": 0, "closed": 0, "variation_rows_left": 2}


def test_a_new_fix_is_given_time_to_start(source_run, workflows):
    _fix_run(source_run, state=State.QUEUED)

    assert sweep_lost_fix_runs() == {
        "checked": 0,
        "closed": 0,
        "variation_rows_left": 0,
    }

    workflows.asked.assert_not_called()


def test_a_fix_the_sweep_cannot_check_is_left_for_the_next_pass(source_run, workflows):
    fix_run = _aged(_fix_run(source_run))
    workflows.asked.side_effect = RuntimeError("temporal unavailable")

    assert sweep_lost_fix_runs() == {
        "checked": 1,
        "closed": 0,
        "variation_rows_left": 0,
    }

    fix_run.refresh_from_db()
    assert fix_run.state == State.RUNNING


def test_the_sweep_runs_every_five_minutes_as_a_registered_activity():
    from simulate.tasks.agent_fix import sweep_lost_agent_fixes
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES

    (config,) = [
        schedule
        for schedule in ALL_SCHEDULES
        if schedule.schedule_id == "sweep-lost-agent-fixes"
    ]
    assert (config.activity_name, config.interval_seconds, config.queue) == (
        sweep_lost_agent_fixes._activity_name,
        300,
        "default",
    )
    assert sweep_lost_agent_fixes._metadata["max_retries"] == 0
    activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS["sweep_lost_agent_fixes"] in activities


def test_sweep_reads_engine_notes_for_resumed_queued_grace_and_segment_workflow(
    source_run, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 0
    now = timezone.now()
    fix_run = _fix_run(source_run, state=State.QUEUED)
    # Created hours ago (segment 1), resumed in-place 10 seconds ago as segment 1.
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        created_at=now - timedelta(hours=6),
        started_at=now - timedelta(hours=5),
        engine_notes={
            "queued_at": (now - timedelta(seconds=10)).isoformat(),
            "segment_max_minutes": 30,
            "resume_segment": 1,
        },
    )
    called_segments: list[tuple[str, int]] = []

    def _running(fix_run_id, *, segment=0):
        called_segments.append((fix_run_id, segment))
        return True

    with (
        patch(f"{SWEEP}.agent_fix_workflow_running", side_effect=_running),
        patch(f"{SWEEP}.release"),
    ):
        counts = sweep_lost_fix_runs()

    fix_run.refresh_from_db()
    # Resumed within START_GRACE from queued_at -> NOT swept.
    assert counts["closed"] == 0
    assert fix_run.state == State.QUEUED

    # Once past START_GRACE from queued_at and running in segment 1, sweep queries segment=1!
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=State.RUNNING,
        engine_notes={
            "queued_at": (now - timedelta(minutes=10)).isoformat(),
            "segment_started_at": (now - timedelta(minutes=8)).isoformat(),
            "segment_max_minutes": 30,
            "resume_segment": 1,
        },
    )
    with (
        patch(f"{SWEEP}.agent_fix_workflow_running", side_effect=_running),
        patch(f"{SWEEP}.release"),
    ):
        counts2 = sweep_lost_fix_runs()

    assert counts2["closed"] == 0
    assert (str(fix_run.id), 1) in called_segments


def test_healthy_queued_fix_stays_alive_when_max_queued_seconds_is_zero(
    source_run, workflows, settings
):
    settings.AGENT_FIX_MAX_QUEUED_SECONDS = 0
    settings.AGENT_FIX_MAX_RUNNING = 0
    healthy = _fix_run(source_run, state=State.QUEUED)
    AgentFixRun.no_workspace_objects.filter(id=healthy.id).update(started_at=None)
    _aged(healthy, timedelta(hours=6))
    workflows.running.add(str(healthy.id))

    assert sweep_lost_fix_runs() == {
        "checked": 1,
        "closed": 0,
        "variation_rows_left": 0,
    }
    healthy.refresh_from_db()
    assert healthy.state == State.QUEUED

    workflows.running.discard(str(healthy.id))
    assert sweep_lost_fix_runs() == {
        "checked": 1,
        "closed": 1,
        "variation_rows_left": 0,
    }
    healthy.refresh_from_db()
    assert (healthy.state, healthy.failure["code"]) == (
        State.FAILED,
        "fix_dispatch_failed",
    )


def test_sweep_promotes_queued_and_resignals_unstarted_promoted_runs(
    source_run, workflows, settings, django_capture_on_commit_callbacks
):
    settings.AGENT_FIX_MAX_RUNNING = 5
    queued = _fix_run(source_run, state=State.QUEUED)
    AgentFixRun.no_workspace_objects.filter(id=queued.id).update(started_at=None)

    environment = HostedHarnessJob.no_workspace_objects.get(
        id=source_run.environment_id
    )
    env_fields = {
        field.attname: getattr(environment, field.attname)
        for field in HostedHarnessJob._meta.concrete_fields
    }
    env2 = HostedHarnessJob.no_workspace_objects.create(
        **{
            **env_fields,
            "id": uuid.uuid4(),
            "run_id": uuid.uuid4(),
            "idempotency_key": f"sweep-copy-{uuid.uuid4().hex}",
            "test_execution_id": None,
        }
    )
    unstarted = AgentFixRun.no_workspace_objects.create(
        organization_id=env2.organization_id,
        workspace_id=env2.workspace_id,
        environment=env2,
        source_run=source_run,
        base_agent_version_id=source_run.agent_version_id,
        state=State.RUNNING,
        request=queued.request,
        sandbox_attempt=0,
        stage="",
        step="",
        started_at=timezone.now() - timedelta(minutes=3),
    )
    workflows.running.add(str(unstarted.id))

    with django_capture_on_commit_callbacks(execute=True):
        counts = sweep_lost_fix_runs()

    assert counts == {"checked": 0, "closed": 0, "variation_rows_left": 0}
    queued.refresh_from_db()
    assert queued.state == State.RUNNING
    workflows.sandbox_admit.assert_called_once_with(str(queued.id))
    workflows.admit.assert_called_once_with(str(unstarted.id))
