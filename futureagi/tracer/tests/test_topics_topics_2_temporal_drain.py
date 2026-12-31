"""The live drain: ``TopicSweepWorkflow``, ``TopicDrainWorkflow`` and the
warm it starts (``TopicWarmExploreWorkflow``) on Temporal's test server with
stub activities, and their activity bodies run as plain functions against
the database."""

from __future__ import annotations

import os
import sys
import types
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.topics import drain as live
from tracer.models.topics import (
    TopicConfig,
    TopicConfigStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import unread
from tracer.services.topics.explore import hurt_snapshot
from tracer.tests._topics import elsewhere, switch_on
from tracer.tests._topics import live as live_config
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

QUEUE = "tasks_s"
# The drain's history: a step it ran, a workflow it tried to start, and one
# that started.
SCHEDULED = "activity_task_scheduled_event_attributes"
TRIED = "start_child_workflow_execution_initiated_event_attributes"
STARTED = "child_workflow_execution_started_event_attributes"


class Steps:
    def __init__(
        self,
        unit_ids,
        *,
        paused_at=None,
        watermark="2026-12-09T10:00:00+00:00",
        warm_due=True,
        warm_fails=False,
        left=None,
    ):
        self.unit_ids = unit_ids
        self.paused_at = paused_at
        self.watermark = watermark
        # What a batch adds to its answer, by its place, for units it left.
        self.left = left or {}
        # Whether the candidates step asks for a warm (``warm`` is the stub).
        self.warm_due = warm_due
        self.warm_fails = warm_fails
        self.calls = []
        # Read from the drain's history once it finished.
        self.scheduled = []
        self.tried = []
        self.children = []
        # What each warm the drain started returned.
        self.warmed = []
        self.still_running = None

    @activity.defn(name="topics_sweep_candidates")
    async def candidates(self, input: dict) -> dict:
        self.calls.append(("candidates", input["project_id"]))
        found = {"unit_ids": self.unit_ids, "watermark": self.watermark}
        if self.warm_due:
            found["warm"] = True
        return found

    @activity.defn(name="topics_drain_batch")
    async def batch(self, input: dict) -> dict:
        index = len([c for c in self.calls if c[0] == "batch"])
        self.calls.append(
            ("batch", tuple(input["unit_ids"]), input["reason"], input["lenses"])
        )
        paused = self.paused_at is not None and index == self.paused_at
        return {
            "read": 0 if paused else len(input["unit_ids"]),
            "summarised": 0 if paused else len(input["unit_ids"]),
            "basic": 0,
            "failed": 0,
            "billed_credits": 0.0,
            "paused": paused,
            **self.left.get(index, {}),
        }

    @activity.defn(name="topics_advance_watermark")
    async def advance(self, input: dict) -> dict:
        self.calls.append(("advance", input["watermark"]))
        return {"advanced": True}

    @activity.defn(name="topics_mark_paused")
    async def paused(self, input: dict) -> dict:
        self.calls.append(("paused", input["project_id"]))
        return {"paused": True}

    @activity.defn(name="topics_warm_explore")
    async def warm(self, input: dict) -> dict:
        self.calls.append(("warm", input["project_id"]))
        if self.warm_fails:
            raise ApplicationError("The cache is down.", non_retryable=True)
        return {"warmed": 2}

    @activity.defn(name="topics_sweep_projects")
    async def projects(self, input: dict) -> dict:
        self.calls.append(("projects", None))
        return {"projects": [{"project_id": "p1", "organization_id": "o1"}]}


def _env_options():
    if os.environ.get("TEMPORAL_TEST_SERVER"):
        return {"test_server_existing_path": os.environ["TEMPORAL_TEST_SERVER"]}
    return {}


def _read_history(steps, history):
    for event in history.events:
        if event.HasField(SCHEDULED):
            steps.scheduled.append(getattr(event, SCHEDULED).activity_type.name)
        elif event.HasField(TRIED):
            steps.tried.append(getattr(event, TRIED).workflow_id)
        elif event.HasField(STARTED):
            started = getattr(event, STARTED).workflow_execution
            steps.children.append(started.workflow_id)


async def _drain(steps, *, warm_running=False):
    """One drain of p1. Its history is read into ``steps``, then each warm it
    started is waited for: the drain itself never waits for one."""
    async with await WorkflowEnvironment.start_time_skipping(**_env_options()) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[live.TopicDrainWorkflow, live.TopicWarmExploreWorkflow],
            activities=[
                steps.candidates,
                steps.batch,
                steps.advance,
                steps.paused,
                steps.warm,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            running = None
            if warm_running:
                # A warm of p1 that is still running.
                running = await env.client.start_workflow(
                    live.TopicWarmExploreWorkflow.run,
                    {"project_id": "p1", "organization_id": "o1"},
                    id=live.warm_workflow_id("p1"),
                    task_queue="topics-nobody-listens",
                )
            handle = await env.client.start_workflow(
                live.TopicDrainWorkflow.run,
                {"project_id": "p1", "organization_id": "o1"},
                id=f"topics-drain-test-{uuid.uuid4()}",
                task_queue=QUEUE,
            )
            result = await handle.result()
            _read_history(steps, await handle.fetch_history())
            for child_id in steps.children:
                child = env.client.get_workflow_handle(child_id)
                steps.warmed.append(await child.result())
            if running is not None:
                status = (await running.describe()).status
                steps.still_running = status == WorkflowExecutionStatus.RUNNING
                await running.terminate()
            return result


@pytest.mark.asyncio
async def test_the_drain_reads_in_batches_of_50_then_moves_the_watermark():
    ids = [f"s{i}" for i in range(120)]
    steps = Steps(ids)
    result = await _drain(steps)
    batches = [c for c in steps.calls if c[0] == "batch"]
    assert [len(c[1]) for c in batches] == [50, 50, 20]
    assert all(c[2] == "live" and c[3] is None for c in batches)
    # A finished pass then starts the warm of Who is hit hardest.
    assert steps.calls[-2:] == [
        ("advance", "2026-12-09T10:00:00+00:00"),
        ("warm", "p1"),
    ]
    assert result["status"] == "done" and result["read"] == 120


@pytest.mark.asyncio
async def test_the_warm_runs_apart_from_the_drain():
    steps = Steps(["s1"])
    result = await _drain(steps)
    assert result["status"] == "done"
    # Not a step of the drain but its own workflow, which the drain does not
    # wait for: the drain's id is free for the sweep's next pass at once.
    assert steps.scheduled == [
        "topics_sweep_candidates",
        "topics_drain_batch",
        "topics_advance_watermark",
    ]
    assert steps.children == [live.warm_workflow_id("p1")]
    assert steps.warmed == [{"warmed": 2, "status": "done"}]


@pytest.mark.asyncio
async def test_no_warm_starts_unless_the_candidates_ask_for_one():
    steps = Steps(["s1"], warm_due=False)
    result = await _drain(steps)
    assert result["status"] == "done"
    assert [c[0] for c in steps.calls] == ["candidates", "batch", "advance"]
    assert steps.tried == []


@pytest.mark.asyncio
async def test_a_pause_stops_the_drain_and_keeps_the_watermark():
    steps = Steps([f"s{i}" for i in range(120)], paused_at=1)
    result = await _drain(steps)
    assert [c[0] for c in steps.calls] == ["candidates", "batch", "batch", "paused"]
    assert result["status"] == "paused"
    assert steps.tried == []


@pytest.mark.asyncio
async def test_a_scan_cut_short_moves_no_watermark():
    steps = Steps(["s1"], watermark=None)
    await _drain(steps)
    assert [c[0] for c in steps.calls] == ["candidates", "batch", "warm"]


EARLIER, LATER = "2026-12-09T09:58:00+00:00", "2026-12-09T10:00:00.500000+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left", "watermark", "outcome"),
    [
        # Units still going: found again from where the first of them began,
        # even when that batch was not the last.
        ({0: {"waits_from": EARLIER}, 1: {"waits_from": LATER}}, EARLIER, "done"),
        # One that began after this pass's window holds nothing back.
        ({1: {"waits_from": LATER}}, "2026-12-09T10:00:00+00:00", "done"),
        # A unit that got no answer holds back only what came after it.
        ({0: {"failed": 1, "waits_from": EARLIER}}, EARLIER, "retry"),
        # From where is not known, or a worker from before said nothing.
        ({0: {"failed": 1, "waits_from": None}}, None, "retry"),
        ({0: {"failed": 1}, 1: {"waits_from": EARLIER}}, None, "retry"),
    ],
)
async def test_the_watermark_moves_up_to_the_first_unit_left(left, watermark, outcome):
    steps = Steps([f"s{i}" for i in range(60)], left=left)
    result = await _drain(steps)
    assert result["status"] == outcome
    moved = [c[1] for c in steps.calls if c[0] == "advance"]
    assert moved == ([watermark] if watermark else [])


@pytest.mark.asyncio
async def test_a_failed_warm_still_finishes_the_pass():
    steps = Steps(["s1"], warm_fails=True)
    result = await _drain(steps)
    assert [c[0] for c in steps.calls] == ["candidates", "batch", "advance", "warm"]
    assert result["status"] == "done" and result["read"] == 1
    assert steps.warmed == [{"warmed": 0, "status": "failed"}]


@pytest.mark.asyncio
async def test_a_warm_still_running_is_left_to_go_on():
    steps = Steps(["s1"])
    result = await _drain(steps, warm_running=True)
    assert result["status"] == "done"
    assert steps.tried == [live.warm_workflow_id("p1")]
    assert steps.children == []
    assert steps.still_running is True
    assert "warm" not in [c[0] for c in steps.calls]


def test_the_warm_stops_well_inside_its_step_limit():
    # A minute is left for a split already running when the deadline passes.
    limit = live.WARM_TIMEOUT.total_seconds()
    assert hurt_snapshot.WARM_DEADLINE_S <= limit - 60
    assert live.WARM_TIMEOUT < live.WARM_RUN_TIMEOUT


@pytest.mark.asyncio
async def test_the_sweep_starts_one_drain_per_project_and_skips_a_running_one():
    steps = Steps(["s1"])
    async with await WorkflowEnvironment.start_time_skipping(**_env_options()) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[
                live.TopicSweepWorkflow,
                live.TopicDrainWorkflow,
                live.TopicWarmExploreWorkflow,
            ],
            activities=[
                steps.projects,
                steps.candidates,
                steps.batch,
                steps.advance,
                steps.paused,
                steps.warm,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            # A drain of p1 that is still running.
            running = await env.client.start_workflow(
                live.TopicDrainWorkflow.run,
                {"project_id": "p1", "organization_id": "o1"},
                id=live.drain_workflow_id("p1"),
                task_queue="topics-nobody-listens",
            )
            result = await env.client.execute_workflow(
                live.TopicSweepWorkflow.run,
                {},
                id=f"topics-sweep-test-{uuid.uuid4()}",
                task_queue=QUEUE,
            )
            await running.terminate()
    assert result == {"started": [], "running": ["p1"]}


def test_batches():
    assert live.batches([]) == []
    assert [len(b) for b in live.batches(list(range(101)))] == [50, 50, 1]


# ─── The activity bodies, against the database ───────────────────────────────
@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


@pytest.mark.django_db
def test_the_sweep_lists_live_and_sorting_projects_of_organizations_with_topics(
    observe_project, organization, user, topics_on
):
    live_config(observe_project)
    sorting = elsewhere(organization, user)
    TopicConfig.objects.create(
        project=sorting, enabled=True, status=TopicConfigStatus.BACKFILLING
    )
    off = elsewhere(organization, user)
    TopicConfig.objects.create(project=off, enabled=False, status=TopicConfigStatus.OFF)
    paused = elsewhere(organization, user)
    TopicConfig.objects.create(
        project=paused, enabled=True, status=TopicConfigStatus.PAUSED_CREDITS
    )
    found = {p["project_id"] for p in live.run_sweep_projects({})["projects"]}
    assert found == {str(observe_project.id), str(sorting.id)}
    topics_on.TOPICS_TAB = False
    assert live.run_sweep_projects({})["projects"] == []


@pytest.mark.django_db
def test_the_sweep_lets_projects_paused_for_credits_go_on(
    observe_project, topics_on, monkeypatch
):
    config = TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status="paused_credits",
        paused_reason="credits",
    )
    seen = []
    billing = types.ModuleType("ee.agenthub.topics.billing")
    billing.resume_if_allowed = lambda c: seen.append(str(c.pk)) or True
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", billing)
    monkeypatch.setattr("ee.agenthub.topics.billing", billing, raising=False)
    live.run_sweep_projects({})
    assert seen == [str(config.pk)]


@pytest.mark.django_db
@pytest.mark.parametrize("metered", [True, False], ids=["sent", "meter-down"])
def test_the_sweep_sends_the_charges_left_behind_once_a_pass(
    organization, user, observe_project, topics_on, monkeypatch, metered
):
    """With the first page of projects, not with every page; and a failure to
    send them holds up no project."""
    passes = []

    def send_unsent():
        passes.append(1)
        if not metered:
            raise ConnectionError("down")
        return 1

    billing = types.ModuleType("ee.agenthub.topics.billing")
    billing.send_unsent = send_unsent
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", billing)
    monkeypatch.setattr("ee.agenthub.topics.billing", billing, raising=False)
    monkeypatch.setattr(live, "PROJECT_PAGE", 1)
    projects = [observe_project, elsewhere(organization, user)]
    for project in projects:
        live_config(project)

    first = live.run_sweep_projects({})
    second = live.run_sweep_projects({"after": first["after"]})

    found = {p["project_id"] for p in first["projects"] + second["projects"]}
    assert found == {str(project.id) for project in projects}
    assert len(passes) == 1


@pytest.mark.django_db
def test_candidates_come_with_the_watermark(observe_project, topics_on, monkeypatch):
    config = live_config(observe_project, readiness_s=600)
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (["a", "b"], True)
    )
    found = live.run_sweep_candidates({"project_id": str(observe_project.id)})
    assert found["unit_ids"] == ["a", "b"]
    assert found["watermark"] is not None
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (["a"], False)
    )
    assert (
        live.run_sweep_candidates({"project_id": str(observe_project.id)})["watermark"]
        is None
    )
    TopicConfig.objects.filter(pk=config.pk).update(status=TopicConfigStatus.OFF)
    assert live.run_sweep_candidates({"project_id": str(observe_project.id)}) == {
        "unit_ids": [],
        "watermark": None,
    }


@pytest.mark.django_db
def test_a_unit_whose_reading_failed_comes_back_with_the_sweep(
    observe_project, topics_on, monkeypatch
):
    now = timezone.now()

    def note(tries, wait):
        return {"tries": tries, "after": (now + wait).isoformat()}

    ago, ahead = timedelta(minutes=-1), timedelta(hours=1)
    live_config(
        observe_project,
        backfill_progress={
            "done": 5,
            "unread": {
                "due": note(1, ago),
                "longer": note(2, 60 * ago),
                "waiting": note(3, ahead),
                "given-up": note(unread.TRIES, ago),
            },
        },
    )
    scanned = ["a", "waiting", "due"]
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (scanned, True)
    )
    found = live.run_sweep_candidates({"project_id": str(observe_project.id)})
    # The longest waiting first, each once; one still waiting stays out even
    # if the scan meets it.
    assert found["unit_ids"] == ["longer", "due", "a"]
    assert found["watermark"] is not None


@pytest.mark.django_db
def test_a_noted_failure_does_not_hold_the_watermark(
    observe_project, topics_on, monkeypatch
):
    live_config(observe_project)
    monkeypatch.setattr(
        "ee.agenthub.topics.drain.drain_units",
        lambda *_args, **_kwargs: {"read": 1, "failed": 3, "noted": 2},
    )
    result = live.run_drain_batch(
        {"project_id": str(observe_project.id), "unit_ids": ["a", "b", "c", "d"]}
    )
    assert result == {"read": 1, "failed": 1, "noted": 2}


@pytest.mark.django_db
def test_the_watermark_only_moves_forward(observe_project, topics_on):
    config = live_config(observe_project, last_swept_at=timezone.now())
    earlier = (config.last_swept_at - timedelta(minutes=5)).isoformat()
    assert live.run_advance_watermark(
        {"project_id": str(observe_project.id), "watermark": earlier}
    ) == {"advanced": False}
    later = (config.last_swept_at + timedelta(minutes=5)).isoformat()
    assert live.run_advance_watermark(
        {"project_id": str(observe_project.id), "watermark": later}
    ) == {"advanced": True}
    config.refresh_from_db()
    assert config.last_swept_at.isoformat() == later


@pytest.mark.django_db
def test_mark_paused(observe_project, topics_on, monkeypatch):
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", None)
    config = live_config(observe_project)
    assert live.run_mark_paused({"project_id": str(observe_project.id)}) == {
        "paused": True
    }
    config.refresh_from_db()
    assert config.status == "paused_credits" and config.paused_reason == "credits"


@pytest.mark.django_db
def test_the_batch_runs_the_drain(observe_project, topics_on, monkeypatch):
    live_config(observe_project)
    seen = {}

    def drain_units(project_id, unit_ids, *, reason, lenses=None, heartbeat=None):
        seen.update(
            project_id=project_id, unit_ids=unit_ids, reason=reason, lenses=lenses
        )
        return {"read": 2}

    monkeypatch.setattr("ee.agenthub.topics.drain.drain_units", drain_units)
    result = live.run_drain_batch(
        {
            "project_id": str(observe_project.id),
            "unit_ids": ["a", "b"],
            "reason": "backfill",
            "lenses": ["c1"],
        }
    )
    assert result == {"read": 2}
    assert seen == {
        "project_id": str(observe_project.id),
        "unit_ids": ["a", "b"],
        "reason": "backfill",
        "lenses": ["c1"],
    }


@pytest.mark.django_db
def test_a_denied_licence_stops_the_batch(observe_project, topics_on, monkeypatch):
    from tfc import ee_gating

    live_config(observe_project)

    def denied(feature, *, org_id=None, activity=False):
        raise ee_gating.FeatureUnavailable(feature)

    monkeypatch.setattr(ee_gating, "check_ee_feature", denied)
    with pytest.raises(ApplicationError) as raised:
        live.run_drain_batch({"project_id": str(observe_project.id), "unit_ids": ["a"]})
    assert raised.value.non_retryable is True


@pytest.mark.django_db
def test_project_fanout_pages_by_stable_id(
    organization, user, observe_project, topics_on, monkeypatch
):
    monkeypatch.setattr(live, "PROJECT_PAGE", 1)
    other = elsewhere(organization, user)
    live_config(observe_project)
    live_config(other)
    first = live.run_sweep_projects()
    second = live.run_sweep_projects({"after": first["after"]})
    assert "after" not in second
    ids = [item["project_id"] for item in first["projects"] + second["projects"]]
    assert ids == sorted([str(observe_project.id), str(other.id)])


@pytest.mark.django_db
def test_sweep_requires_the_original_organization(observe_project, topics_on):
    config = live_config(observe_project)
    scope = {
        "project_id": str(observe_project.id),
        "organization_id": str(uuid.uuid4()),
    }
    assert live.run_sweep_candidates(scope) == {"unit_ids": [], "watermark": None}
    assert not live.run_advance_watermark(
        {**scope, "watermark": timezone.now().isoformat()}
    )["advanced"]
    config.refresh_from_db()
    assert config.last_swept_at is None


@pytest.mark.django_db
def test_a_few_sessions_wait_a_little_for_more(observe_project, topics_on, monkeypatch):
    """A question that sorts sessions costs about the same for one of them as
    for several: they are read and sorted together, a few minutes later."""
    from ee.agenthub.topics import choose

    assert live.QUESTION == choose.BATCH
    now = timezone.now()
    monkeypatch.setattr(live, "_now", lambda: now)
    config = live_config(observe_project, readiness_s=600)
    TopicTaxonomyVersion.objects.create(project=observe_project, lens="want", version=1)
    ready = ["a", "b", "c"]
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (list(ready), True)
    )

    def read(behind, readiness_s=600, **fields):
        """The units a pass reads with the watermark ``behind`` minutes."""
        last = now - timedelta(seconds=readiness_s, minutes=behind)
        TopicConfig.objects.filter(pk=config.pk).update(
            last_swept_at=last, readiness_s=readiness_s, **fields
        )
        found = live.run_sweep_candidates({"project_id": str(observe_project.id)})
        # Left where it is, the watermark brings them back.
        assert bool(found["watermark"]) == bool(found["unit_ids"])
        return found["unit_ids"]

    assert read(4) == [] and read(5) == ready
    # A question's worth never waits.
    ready.extend(str(n) for n in range(live.QUESTION - 4))
    assert read(1) == []
    ready.append("last")
    assert read(1) == ready
    # Never longer than the project waits for a session to end.
    del ready[3:]
    assert read(0.5, readiness_s=60) == [] and read(1, readiness_s=60) == ready
    # No model, no question.
    assert read(1, basic_only=True) == ready
    # The first ones make the project's topics.
    TopicTaxonomyVersion.objects.filter(project=observe_project).delete()
    assert read(1, basic_only=False) == ready


@pytest.mark.django_db
def test_new_project_discovers_first_eligible_batch(
    observe_project, topics_on, monkeypatch
):
    live_config(observe_project, basic_only=True)
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda _c, _now: (["first"], True)
    )
    assert (
        live.run_sweep_candidates({"project_id": str(observe_project.pk)})["bootstrap"]
        is True
    )


@pytest.mark.django_db
def test_the_warm_reads_only_a_live_viewed_project_with_explore_on(
    observe_project, organization, user, topics_on, monkeypatch
):
    warmed = []

    def warm_project(project, config, now, *, force=False):
        warmed.append(str(project.pk))
        return 2

    monkeypatch.setattr(hurt_snapshot, "warm_project", warm_project)
    topics_on.TOPICS_EXPLORE = True
    config = live_config(observe_project)
    scope = {"project_id": str(observe_project.id)}

    # The landing was not read lately: nothing is worked out ahead.
    assert live.run_warm_explore(scope) == {"warmed": 0}
    hurt_snapshot.mark_viewed(observe_project.id)
    assert live.run_warm_explore(scope) == {"warmed": 2}
    assert warmed == [str(observe_project.id)]

    # Explore off, or Topics off, for the organization.
    topics_on.TOPICS_EXPLORE = False
    assert live.run_warm_explore(scope) == {"warmed": 0}
    topics_on.TOPICS_EXPLORE = True
    topics_on.TOPICS_TAB = False
    assert live.run_warm_explore(scope) == {"warmed": 0}
    topics_on.TOPICS_TAB = True

    # Another organization's schedule never reaches it.
    stray = {**scope, "organization_id": str(uuid.uuid4())}
    assert live.run_warm_explore(stray) == {"warmed": 0}

    # Paused, still sorting its first days, or off.
    for state in (
        TopicConfigStatus.PAUSED_CREDITS,
        TopicConfigStatus.BACKFILLING,
        TopicConfigStatus.OFF,
    ):
        TopicConfig.objects.filter(pk=config.pk).update(status=state)
        assert live.run_warm_explore(scope) == {"warmed": 0}

    # A viewed project whose Topics is not switched on.
    other = elsewhere(organization, user)
    TopicConfig.objects.create(
        project=other, enabled=False, status=TopicConfigStatus.LIVE
    )
    hurt_snapshot.mark_viewed(other.id)
    assert live.run_warm_explore({"project_id": str(other.id)}) == {"warmed": 0}
    assert warmed == [str(observe_project.id)]


@pytest.mark.django_db
def test_a_warm_is_not_started_again_within_5_minutes(
    observe_project, topics_on, monkeypatch
):
    from tracer.services.topics import measures
    from tracer.services.topics.explore import hurt

    reads = []

    def precompute(project, *, row_lens, **kwargs):
        reads.append(row_lens)
        return {"state": "cannot_draw"}

    monkeypatch.setattr(
        measures, "catalog", lambda project, lens: {"default": "resolution_rate"}
    )
    monkeypatch.setattr(hurt, "precompute", precompute)
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (["a"], True)
    )
    topics_on.TOPICS_EXPLORE = True
    live_config(observe_project)
    hurt_snapshot.mark_viewed(observe_project.id)
    scope = {"project_id": str(observe_project.id)}
    assert live.run_sweep_candidates(scope)["warm"] is True
    assert live.run_warm_explore(scope) == {"warmed": 0}
    first = list(reads)
    assert first
    # Nothing was kept, yet no pass in the next 5 minutes starts a warm, and
    # a warm started anyway reads nothing again.
    assert "warm" not in live.run_sweep_candidates(scope)
    assert live.run_warm_explore(scope) == {"warmed": 0}
    assert reads == first


@pytest.mark.django_db
def test_candidates_ask_for_a_warm_only_when_one_is_due(
    observe_project, topics_on, monkeypatch
):
    config = live_config(observe_project)
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (["a"], True)
    )
    topics_on.TOPICS_EXPLORE = True
    topics_on.TOPICS_MAP = False
    scope = {"project_id": str(observe_project.id)}

    # The landing was not read lately.
    assert "warm" not in live.run_sweep_candidates(scope)
    hurt_snapshot.mark_viewed(observe_project.id)
    assert live.run_sweep_candidates(scope)["warm"] is True

    # Self-hosted with Explore off: nothing else is read for it.
    asked = []
    monkeypatch.setattr(
        hurt_snapshot, "warm_due", lambda project_id: asked.append(project_id) or True
    )
    topics_on.TOPICS_EXPLORE = False
    assert "warm" not in live.run_sweep_candidates(scope)
    assert asked == []
    topics_on.TOPICS_EXPLORE = True
    assert live.run_sweep_candidates(scope)["warm"] is True

    # Warmed in the last 5 minutes.
    monkeypatch.setattr(hurt_snapshot, "warm_due", lambda project_id: False)
    assert "warm" not in live.run_sweep_candidates(scope)
    monkeypatch.setattr(hurt_snapshot, "warm_due", lambda project_id: True)

    # Still sorting its first days, in basic mode.
    TopicConfig.objects.filter(pk=config.pk).update(
        status=TopicConfigStatus.BACKFILLING, basic_only=True
    )
    assert "warm" not in live.run_sweep_candidates(scope)
    TopicConfig.objects.filter(pk=config.pk).update(status=TopicConfigStatus.LIVE)

    # A check that fails never stops the pass.
    def down(project_id):
        raise ConnectionError("cache down")

    monkeypatch.setattr(hurt_snapshot, "warm_due", down)
    found = live.run_sweep_candidates(scope)
    assert found["unit_ids"] == ["a"] and "warm" not in found


@pytest.mark.django_db
def test_hosted_the_flag_is_asked_only_for_a_landing_read_lately(
    observe_project, organization, user, topics_on, monkeypatch
):
    from tracer.services.topics_bridge import gate

    live_config(observe_project)
    topics_on.TOPICS_MAP = False
    monkeypatch.setattr(
        "tracer.services.topics.sweep.scan", lambda c, now: (["a"], True)
    )
    flag = {"on": False, "asked": 0}

    def enabled_for(org, user=None):
        flag["asked"] += 1
        return flag["on"]

    monkeypatch.setattr(gate, "hosted", lambda: True)
    monkeypatch.setattr(gate, "enabled_for", enabled_for)
    scope = {"project_id": str(observe_project.id)}
    # The landing was not read lately: the flag is not asked.
    assert "warm" not in live.run_sweep_candidates(scope)
    assert flag["asked"] == 0
    # Off for the organization: asked once, then not for the next 5 minutes.
    hurt_snapshot.mark_viewed(observe_project.id)
    assert "warm" not in live.run_sweep_candidates(scope)
    assert "warm" not in live.run_sweep_candidates(scope)
    assert flag["asked"] == 1
    # On: a landing read lately asks for a warm.
    flag["on"] = True
    other = elsewhere(organization, user)
    live_config(other)
    hurt_snapshot.mark_viewed(other.id)
    assert live.run_sweep_candidates({"project_id": str(other.id)})["warm"] is True
    assert flag["asked"] == 2


@pytest.mark.asyncio
async def test_a_partial_model_failure_preserves_the_watermark(monkeypatch):
    calls = []

    async def step(name, _payload, **_kwargs):
        calls.append(name)
        if name == "topics_sweep_candidates":
            return {
                "unit_ids": ["one", "two"],
                "watermark": "2026-12-01T00:00:00+00:00",
            }
        if name == "topics_drain_batch":
            return {"read": 1, "failed": 1}
        pytest.fail(f"Unexpected step: {name}")

    monkeypatch.setattr(live.workflow, "execute_activity", step)
    outcome = await live.TopicDrainWorkflow().run({"project_id": "p"})
    assert outcome["status"] == "retry"
    assert calls == ["topics_sweep_candidates", "topics_drain_batch"]
