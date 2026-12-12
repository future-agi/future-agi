"""The live drain: ``TopicSweepWorkflow`` and ``TopicDrainWorkflow`` on
Temporal's test server with stub activities, and their activity bodies run
as plain functions against the database."""

from __future__ import annotations

import os
import sys
import types
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.topics import drain as live
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.tests._topics import elsewhere, switch_on
from tracer.tests._topics import live as live_config
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

QUEUE = "tasks_s"


class Steps:
    def __init__(
        self, unit_ids, *, paused_at=None, watermark="2026-12-09T10:00:00+00:00"
    ):
        self.unit_ids = unit_ids
        self.paused_at = paused_at
        self.watermark = watermark
        self.calls = []

    @activity.defn(name="topics_sweep_candidates")
    async def candidates(self, input: dict) -> dict:
        self.calls.append(("candidates", input["project_id"]))
        return {"unit_ids": self.unit_ids, "watermark": self.watermark}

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
        }

    @activity.defn(name="topics_advance_watermark")
    async def advance(self, input: dict) -> dict:
        self.calls.append(("advance", input["watermark"]))
        return {"advanced": True}

    @activity.defn(name="topics_mark_paused")
    async def paused(self, input: dict) -> dict:
        self.calls.append(("paused", input["project_id"]))
        return {"paused": True}

    @activity.defn(name="topics_sweep_projects")
    async def projects(self, input: dict) -> dict:
        self.calls.append(("projects", None))
        return {"projects": [{"project_id": "p1", "organization_id": "o1"}]}


def _env_options():
    if os.environ.get("TEMPORAL_TEST_SERVER"):
        return {"test_server_existing_path": os.environ["TEMPORAL_TEST_SERVER"]}
    return {}


async def _drain(steps):
    async with await WorkflowEnvironment.start_time_skipping(**_env_options()) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[live.TopicDrainWorkflow],
            activities=[steps.candidates, steps.batch, steps.advance, steps.paused],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            return await env.client.execute_workflow(
                live.TopicDrainWorkflow.run,
                {"project_id": "p1", "organization_id": "o1"},
                id=f"topics-drain-test-{uuid.uuid4()}",
                task_queue=QUEUE,
            )


@pytest.mark.asyncio
async def test_the_drain_reads_in_batches_of_50_then_moves_the_watermark():
    ids = [f"s{i}" for i in range(120)]
    steps = Steps(ids)
    result = await _drain(steps)
    batches = [c for c in steps.calls if c[0] == "batch"]
    assert [len(c[1]) for c in batches] == [50, 50, 20]
    assert all(c[2] == "live" and c[3] is None for c in batches)
    assert steps.calls[-1] == ("advance", "2026-12-09T10:00:00+00:00")
    assert result["status"] == "done" and result["read"] == 120


@pytest.mark.asyncio
async def test_a_pause_stops_the_drain_and_keeps_the_watermark():
    steps = Steps([f"s{i}" for i in range(120)], paused_at=1)
    result = await _drain(steps)
    assert [c[0] for c in steps.calls] == ["candidates", "batch", "batch", "paused"]
    assert result["status"] == "paused"


@pytest.mark.asyncio
async def test_a_scan_cut_short_moves_no_watermark():
    steps = Steps(["s1"], watermark=None)
    await _drain(steps)
    assert [c[0] for c in steps.calls] == ["candidates", "batch"]


@pytest.mark.asyncio
async def test_the_sweep_starts_one_drain_per_project_and_skips_a_running_one():
    steps = Steps(["s1"])
    async with await WorkflowEnvironment.start_time_skipping(**_env_options()) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[live.TopicSweepWorkflow, live.TopicDrainWorkflow],
            activities=[
                steps.projects,
                steps.candidates,
                steps.batch,
                steps.advance,
                steps.paused,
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
    from temporalio.exceptions import ApplicationError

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
