"""Topics' workflow starters (CONTRACT §2.3): workflow ids, queues,
conflict policies and timeouts; workflows started by their registered name
with one plain dict; ``stop_project`` cancelling every id of a project. The
Temporal client is faked, so nothing connects."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from temporalio.common import WorkflowIDConflictPolicy

from tfc.temporal.common import client as temporal_client
from tfc.temporal.topics import starters
from tracer.models.topics import TopicConfig, TopicConfigStatus

PID = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"
ORG = "7f9d6b1c-2a3e-4d5f-8a9b-0c1d2e3f4a5b"
USE_EXISTING = WorkflowIDConflictPolicy.USE_EXISTING


class FakeClient:
    def __init__(self):
        self.started = []

    async def start_workflow(self, name, payload, **options):
        self.started.append({"name": name, "input": payload, **options})


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()

    async def get_client():
        return fake

    monkeypatch.setattr(temporal_client, "get_client", get_client)
    monkeypatch.setattr(starters, "_run", lambda make: asyncio.run(make()))
    return fake


def test_the_first_sort_starts_by_name_with_a_dict(client):
    workflow_id = starters.start_enable(PID, ORG, "preview-1")
    assert workflow_id == f"topics-enable-{PID}"
    assert client.started == [
        {
            "name": "TopicEnableWorkflow",
            "input": {
                "project_id": PID,
                "organization_id": ORG,
                "preview_id": "preview-1",
            },
            "id": workflow_id,
            "task_queue": "tasks_s",
            "id_conflict_policy": USE_EXISTING,
            "execution_timeout": timedelta(hours=24),
        }
    ]


def test_a_first_sort_without_a_preview_sends_none(client):
    starters.start_enable(PID, ORG, None)
    assert client.started[0]["input"]["preview_id"] is None


@pytest.mark.parametrize(
    "start, name, workflow_id, queue, payload, timeout",
    [
        (
            lambda: starters.start_lens_backfill(PID, ORG, "c1"),
            "TopicLensBackfillWorkflow",
            f"topics-lens-{PID}-c1",
            "tasks_s",
            {"project_id": PID, "organization_id": ORG, "lens": "c1"},
            timedelta(hours=24),
        ),
        (
            lambda: starters.start_resort(PID, ORG, "want", ["t1", "t2"], "edit-1"),
            "TopicResortWorkflow",
            f"topics-resort-{PID}-want",
            "tasks_s",
            {
                "project_id": PID,
                "organization_id": ORG,
                "lens": "want",
                "topic_ids": ["t1", "t2"],
                "edit_id": "edit-1",
            },
            None,
        ),
        (
            lambda: starters.start_refit(PID, ORG),
            "TopicRefitWorkflow",
            f"topics-refit-{PID}",
            "tasks_xl",
            {"project_id": PID, "organization_id": ORG},
            None,
        ),
        (
            lambda: starters.start_layout(PID, ORG, "did"),
            "TopicLayoutWorkflow",
            f"topics-layout-{PID}-did",
            "tasks_xl",
            {
                "project_id": PID,
                "organization_id": ORG,
                "lens": "did",
                "place_only": False,
            },
            None,
        ),
        (
            lambda: starters.start_layout(PID, ORG, "want", place_only=True),
            "TopicLayoutWorkflow",
            f"topics-layout-{PID}-want",
            "tasks_xl",
            {
                "project_id": PID,
                "organization_id": ORG,
                "lens": "want",
                "place_only": True,
            },
            None,
        ),
        (
            lambda: starters.start_drain(PID, ORG),
            "TopicDrainWorkflow",
            f"topics-drain-{PID}",
            "tasks_s",
            {"project_id": PID, "organization_id": ORG},
            None,
        ),
    ],
)
def test_each_starter_uses_its_id_queue_and_policy(
    client, start, name, workflow_id, queue, payload, timeout
):
    assert start() == workflow_id
    (started,) = client.started
    expected = {
        "name": name,
        "input": payload,
        "id": workflow_id,
        "task_queue": queue,
        # A start while one runs joins it; a re-sort already re-sorts the
        # whole lens.
        "id_conflict_policy": USE_EXISTING,
    }
    if timeout is not None:
        expected["execution_timeout"] = timeout
    assert started == expected


def test_a_grouping_switched_back_on_ends_the_sort_still_running(client):
    """Its sort starts over on the 30 days up to the switch-on: one still
    running pages the old window, so it ends rather than being joined."""
    workflow_id = starters.start_lens_backfill(PID, ORG, "c1", restart=True)

    (started,) = client.started
    assert started["id"] == workflow_id == f"topics-lens-{PID}-c1"
    assert started["name"] == "TopicLensBackfillWorkflow"
    assert started["id_conflict_policy"] == WorkflowIDConflictPolicy.TERMINATE_EXISTING


def test_ids_are_sent_as_strings(client):
    topic = uuid.uuid4()
    starters.start_resort(uuid.UUID(PID), uuid.UUID(ORG), "want", [topic], None)
    payload = client.started[0]["input"]
    assert payload == {
        "project_id": PID,
        "organization_id": ORG,
        "lens": "want",
        "topic_ids": [str(topic)],
        "edit_id": None,
    }
    assert client.started[0]["id"] == f"topics-resort-{PID}-want"


def test_the_module_holds_no_workflow_code():
    assert not [
        value
        for value in vars(starters).values()
        if isinstance(value, type) and value.__name__.endswith("Workflow")
    ]


def test_starts_run_on_the_clients_own_loop(monkeypatch):
    seen = []
    monkeypatch.setattr(
        temporal_client,
        "_run_async_in_sync_context",
        lambda make: seen.append(make) or "ran",
    )

    async def seven():
        return 7

    assert starters._run(seven) == "ran"
    assert seen == [seven]


def test_without_the_clients_helper_asgiref_runs_the_start(monkeypatch):
    monkeypatch.delattr(temporal_client, "_run_async_in_sync_context")

    async def seven():
        return 7

    assert starters._run(seven) == 7


# ─── Stopping a project (E06) ────────────────────────────────────────────────
def _ids(pid, lenses):
    ids = [f"topics-drain-{pid}", f"topics-enable-{pid}", f"topics-refit-{pid}"]
    for lens in lenses:
        ids += [
            f"topics-resort-{pid}-{lens}",
            f"topics-lens-{pid}-{lens}",
            f"topics-layout-{pid}-{lens}",
        ]
    return ids


@pytest.mark.django_db
def test_stop_ids_cover_every_saved_lens_and_the_map_only_one(observe_project):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=[
            {"id": "want", "enabled": False},
            "short",
            {"id": "c1", "question": "Which plan?", "mode": "auto"},
        ],
    )
    pid = str(observe_project.id)
    assert starters.stop_ids(pid) == _ids(pid, ["want", "short", "c1", "did"])


@pytest.mark.django_db
def test_stop_ids_without_saved_lenses_use_the_built_in_ones(observe_project):
    pid = str(observe_project.id)
    assert starters.stop_ids(pid) == _ids(pid, ["want", "short", "feel", "did"])


@pytest.mark.django_db
def test_stop_project_cancels_each_id_and_skips_one_not_running(
    observe_project, monkeypatch
):
    pid = str(observe_project.id)
    cancelled = []

    def cancel_workflow_sync(workflow_id):
        cancelled.append(workflow_id)
        if workflow_id == f"topics-enable-{pid}":
            raise RuntimeError("workflow not found")
        return True

    monkeypatch.setattr(temporal_client, "cancel_workflow_sync", cancel_workflow_sync)
    assert starters.stop_project(pid) is None
    assert cancelled == _ids(pid, ["want", "short", "feel", "did"])
