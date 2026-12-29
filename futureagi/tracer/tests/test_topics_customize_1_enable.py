"""Turning Topics on and off (E05 POST setup/enable/, E06 POST setup/disable/).

E05 needs an explicit confirm, starts the enable workflow once (asking again
while it runs, or once live, starts nothing), sets the sweep's watermark so
no unit is read twice, refuses a project whose AI credits are used up, and
turns Topics back off when the workflow can't start. A model the
organization may not use does not stop it. E06 turns Topics off and stops
its workflows; what was sorted is kept.

Temporal is never reached: the starters are stubbed."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.services.topics import enable_state, setup_preview
from tracer.tests._topics import live, switch_on, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import enable as enable_views

pytestmark = pytest.mark.django_db

ENABLE = "/tracer/topics/setup/enable/"
DISABLE = "/tracer/topics/setup/disable/"


def absent(monkeypatch, dotted: str) -> None:
    parent, _, name = dotted.rpartition(".")
    monkeypatch.setitem(sys.modules, dotted, None)
    if parent in sys.modules and sys.modules[parent] is not None:
        monkeypatch.delattr(sys.modules[parent], name, raising=False)


class Starters:
    def __init__(self, monkeypatch):
        self.enabled = []
        self.stopped = []
        self.fail = False
        monkeypatch.setattr(enable_views, "_start_enable", self.start_enable)
        monkeypatch.setattr(enable_views, "_stop_project", self.stop_project)

    def start_enable(self, project_id, organization_id, preview_id):
        if self.fail:
            raise RuntimeError("temporal down")
        self.enabled.append((project_id, organization_id, preview_id))
        return f"topics-enable-{project_id}"

    def stop_project(self, project_id):
        self.stopped.append(project_id)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    monkeypatch.setattr(setup_preview, "default_unit", lambda project: "sessions")
    absent(monkeypatch, "ee.agenthub.topics.billing")
    absent(monkeypatch, "tracer.services.topics.sweep")
    monkeypatch.setattr(
        enable_views, "_coverage", lambda project: {"sessions_sorted": 1200}
    )
    cache.clear()
    return settings


@pytest.fixture
def starters(monkeypatch):
    return Starters(monkeypatch)


def turn_on(client, project, **body):
    payload = {"project_id": str(project.id), "confirm": True, **body}
    return client.post(ENABLE, payload, format="json")


def test_turning_on_needs_a_confirm(auth_client, observe_project, starters):
    refused = turn_on(auth_client, observe_project, confirm=False)

    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert starters.enabled == []
    assert not TopicConfig.objects.filter(enabled=True).exists()


def test_a_viewer_cannot_turn_topics_on(
    organization, workspace, observe_project, starters
):
    response = turn_on(viewer(organization, workspace), observe_project)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert starters.enabled == []


def test_turning_on_starts_the_first_sort(
    auth_client, observe_project, organization, starters
):
    preview_id = setup_preview.start(
        organization_id=organization.id,
        project_id=observe_project.id,
        sessions_per_month=52_000,
    )

    response = turn_on(auth_client, observe_project, preview_id=preview_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["status"] == "backfilling"
    # The first sort reads at most 20,000 units.
    assert result["progress"] == {"done": 0, "total": 20_000}
    assert result["workflow_id"] == f"topics-enable-{observe_project.id}"
    assert starters.enabled == [
        (str(observe_project.id), str(organization.id), preview_id)
    ]
    config = TopicConfig.objects.get(project=observe_project)
    assert config.enabled is True
    assert config.status == TopicConfigStatus.BACKFILLING
    assert config.backfill_progress["total"] == 20_000
    assert config.backfill_progress["started_at"]
    # Units ending after now are the sweep's.
    assert config.last_swept_at is not None


def _production_config(project) -> TopicConfig:
    return TopicConfig.objects.create(
        project=project,
        basic_only=True,
        reading_mode="basic",
        environment="production",
    )


@pytest.mark.parametrize("legacy", [False, True], ids=["every", "no-environment"])
def test_a_preview_of_another_environment_is_not_used(
    auth_client, observe_project, organization, starters, legacy
):
    """Read before the environment was saved: neither its month nor its
    sample is used, so the first sort is counted and sampled afresh."""
    _production_config(observe_project)
    preview_id = setup_preview.start(
        organization_id=organization.id,
        project_id=observe_project.id,
        sessions_per_month=52_000,
    )
    if legacy:
        # Kept before previews said their environment.
        entry = setup_preview.get(preview_id)
        del entry["environment"]
        cache.set(setup_preview._key(preview_id), entry, setup_preview.TTL_S)

    response = turn_on(auth_client, observe_project, preview_id=preview_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["progress"] == {"done": 0, "total": 0}
    assert starters.enabled == [(str(observe_project.id), str(organization.id), None)]
    config = TopicConfig.objects.get(project=observe_project)
    assert config.backfill_progress["total"] == 0


def test_a_preview_of_the_saved_environment_is_used(
    auth_client, observe_project, organization, starters
):
    _production_config(observe_project)
    preview_id = setup_preview.start(
        organization_id=organization.id,
        project_id=observe_project.id,
        sessions_per_month=12_000,
        environment="production",
    )

    response = turn_on(auth_client, observe_project, preview_id=preview_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["progress"] == {"done": 0, "total": 12_000}
    assert starters.enabled == [
        (str(observe_project.id), str(organization.id), preview_id)
    ]


def test_asking_again_while_it_runs_starts_nothing(
    auth_client, observe_project, starters
):
    first = turn_on(auth_client, observe_project)
    again = turn_on(auth_client, observe_project)

    assert again.status_code == status.HTTP_200_OK, again.content
    result = again.json()["result"]
    assert result["workflow_id"] == first.json()["result"]["workflow_id"]
    assert result["status"] == "backfilling"
    assert len(starters.enabled) == 1


def _stalled_start(project, minutes_ago=30):
    """A first sort marked backfilling 0/0 that nothing sorts any more."""
    started = timezone.now() - timedelta(minutes=minutes_ago)
    return TopicConfig.objects.create(
        project=project,
        enabled=True,
        status=TopicConfigStatus.BACKFILLING,
        basic_only=True,
        reading_mode="basic",
        backfill_progress={"done": 0, "total": 0, "started_at": started.isoformat()},
    )


def test_a_start_whose_workflow_is_gone_is_started_again(
    auth_client, observe_project, organization, starters, monkeypatch
):
    """Its workflow failed and so did the step that turns Topics back off,
    leaving "backfilling" with nothing sorting. Turn on records the failed
    start and starts the sort again, instead of answering "backfilling"."""
    _stalled_start(observe_project)
    asked = []

    def gone(project_id):
        asked.append(str(project_id))
        return True

    monkeypatch.setattr(enable_state, "_describe_gone", gone)

    response = turn_on(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["status"] == "backfilling"
    assert asked == [str(observe_project.id)]
    assert starters.enabled == [(str(observe_project.id), str(organization.id), None)]
    config = TopicConfig.objects.get(project=observe_project)
    assert config.status == TopicConfigStatus.BACKFILLING
    assert config.enabled is True
    assert config.paused_reason == ""
    started = datetime.fromisoformat(config.backfill_progress["started_at"])
    assert timezone.now() - started < timedelta(minutes=1)


def test_a_start_still_running_or_just_made_is_left_alone(
    auth_client, observe_project, starters, monkeypatch
):
    config = _stalled_start(observe_project)
    monkeypatch.setattr(enable_state, "_describe_gone", lambda project_id: False)

    running = turn_on(auth_client, observe_project)

    assert running.json()["result"]["status"] == "backfilling"
    assert starters.enabled == []
    # One started a moment ago may not have reached Temporal yet: never asked.
    config.backfill_progress = {
        "done": 0,
        "total": 0,
        "started_at": timezone.now().isoformat(),
    }
    config.save(update_fields=["backfill_progress"])
    cache.clear()

    def never(project_id):
        raise AssertionError("a new start is not asked about")

    monkeypatch.setattr(enable_state, "_describe_gone", never)
    assert enable_state.start_stalled(config) is False
    again = turn_on(auth_client, observe_project)
    assert again.json()["result"]["status"] == "backfilling"
    assert starters.enabled == []


def test_temporal_out_of_reach_never_settles_a_start(
    auth_client, observe_project, starters, monkeypatch
):
    _stalled_start(observe_project)

    def unreachable(project_id):
        raise RuntimeError("temporal down")

    monkeypatch.setattr(enable_state, "_describe_gone", unreachable)

    response = turn_on(auth_client, observe_project)

    assert response.json()["result"]["status"] == "backfilling"
    assert starters.enabled == []
    config = TopicConfig.objects.get(project=observe_project)
    assert config.status == TopicConfigStatus.BACKFILLING


def test_settling_a_stalled_start_writes_what_the_fail_step_writes(
    observe_project, monkeypatch
):
    from tfc.temporal.topics import enable as enable_workflow

    config = _stalled_start(observe_project)
    monkeypatch.setattr(enable_state, "_describe_gone", lambda project_id: True)

    assert enable_state.settle_stalled_start(config) is True

    assert config.status == TopicConfigStatus.OFF
    assert config.enabled is False
    assert config.backfill_progress == {}
    assert config.paused_reason == enable_workflow.TURN_ON_FAILED
    assert enable_state.STALLED_REASON == enable_workflow.TURN_ON_FAILED
    # Settled once: nothing left to settle.
    assert enable_state.settle_stalled_start(config) is False


def test_a_live_project_stays_live(auth_client, observe_project, starters):
    live(observe_project)

    response = turn_on(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["status"] == "live"
    assert response.json()["result"]["workflow_id"] == ""
    assert response.json()["result"]["progress"] == {"done": 1200, "total": 1200}
    assert starters.enabled == []


def test_a_start_that_fails_turns_topics_back_off(
    auth_client, observe_project, starters
):
    starters.fail = True

    response = turn_on(auth_client, observe_project)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    config = TopicConfig.objects.get(project=observe_project)
    assert config.enabled is False
    assert config.status == TopicConfigStatus.OFF
    assert config.backfill_progress == {}


def test_used_up_credits_refuse_turning_on(
    auth_client, observe_project, starters, monkeypatch
):
    module = type(sys)("ee.agenthub.topics.billing")
    TopicConfig.objects.create(
        project=observe_project, reading_mode="model", basic_only=False
    )
    module.cap_reached = lambda organization, project: True
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", module)
    parent = sys.modules.get("ee.agenthub.topics")
    if parent is not None:
        monkeypatch.setattr(parent, "billing", module, raising=False)

    response = turn_on(auth_client, observe_project)

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["code"] == "credits_exhausted"
    assert starters.enabled == []


def test_a_model_the_organization_may_not_use_does_not_stop_it(
    auth_client, observe_project, starters, monkeypatch
):
    monkeypatch.setattr("tfc.ee_gates.insights_turing_denied", lambda org_id: True)

    response = turn_on(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(starters.enabled) == 1


def test_a_preview_of_another_project_is_ignored(
    auth_client, observe_project, organization, starters
):
    other = setup_preview.start(
        organization_id=organization.id,
        project_id="00000000-0000-0000-0000-000000000001",
        sessions_per_month=999,
    )

    turn_on(auth_client, observe_project, preview_id=other)

    assert starters.enabled[0][2] is None


def test_turning_off_keeps_what_was_sorted(auth_client, observe_project, starters):
    live(observe_project, backfill_progress={"done": 5, "total": 5})

    response = auth_client.post(
        DISABLE, {"project_id": str(observe_project.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"status": "off"}
    config = TopicConfig.objects.get(project=observe_project)
    assert config.enabled is False
    assert config.status == TopicConfigStatus.OFF
    assert config.backfill_progress == {"done": 5, "total": 5}
    assert starters.stopped == [str(observe_project.id)]


def test_turning_off_a_project_that_never_had_topics(
    auth_client, observe_project, starters
):
    response = auth_client.post(
        DISABLE, {"project_id": str(observe_project.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"] == {"status": "off"}


def test_a_viewer_cannot_turn_topics_off(
    organization, workspace, observe_project, starters
):
    live(observe_project)

    response = viewer(organization, workspace).post(
        DISABLE, {"project_id": str(observe_project.id)}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert TopicConfig.objects.get(project=observe_project).enabled is True
