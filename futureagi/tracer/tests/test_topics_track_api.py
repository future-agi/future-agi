"""Tracking a topic: POST /tracer/topics/track/.

An Insights category or an Ask answer becomes a candidate topic of a lens,
once; tracking it again returns the same topic. Tracking needs Topics live
for the project (409 until then), the model gate (402), a place in the
organization's hourly bound (429) and write access (Viewers get 403).
"""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicEdit,
    TopicOrigin,
    TopicStatus,
)
from tracer.tests._topics import elsewhere, live, switch_on, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics import track as track_views

pytestmark = pytest.mark.django_db

TRACK = "/tracer/topics/track/"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


@pytest.fixture
def report(observe_project):
    config = InsightConfig.objects.create(
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        name="What do users want?",
        unit="sessions",
        lens="usage",
        question="What do users want?",
    )
    run = InsightRun.objects.create(
        config=config,
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        unit="sessions",
        status="completed",
        result={
            "categories": [
                {"id": "c1", "name": "Refunds", "level": 1},
                {"id": "c2", "name": "Orders", "level": 1},
            ]
        },
    )
    return config, run


@pytest.fixture
def question(observe_project):
    """An Ask question on the project, answered Yes once."""
    template = EvalTemplate.objects.create(
        name="Asked for a refund?",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        config={"type": "pass_fail", "criteria": "Asked for a refund"},
    )
    config = CustomEvalConfig.objects.create(
        name="Asked for a refund?",
        project=observe_project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    task = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · sessions",
        filters={},
        run_type=RunType.HISTORICAL,
        row_type="sessions",
        status=EvalTaskStatus.COMPLETED,
    )
    task.evals.add(config)
    InstantEvalRun.objects.create(
        eval_task=task,
        project=observe_project,
        organization=observe_project.organization,
        unit="sessions",
        row_type="sessions",
    )
    row = InstantEvalRow.objects.create(task_id=task.id, row_id="s1", unit="sessions")
    InstantEvalAnswer.objects.create(
        task_id=task.id, row=row, config_id=config.id, label="Yes"
    )
    return task, config


def from_report(report, category_id="c1"):
    config, run = report
    return {
        "kind": "insights",
        "config_id": str(config.id),
        "run_id": str(run.id),
        "category_id": category_id,
    }


def from_question(question, answer="Yes"):
    task, config = question
    return {
        "kind": "ask",
        "task_id": str(task.id),
        "config_id": str(config.id),
        "answer": answer,
    }


def track(client, project, source, lens="want", name="Refunds"):
    return client.post(
        TRACK,
        {
            "project_id": str(project.id),
            "lens": lens,
            "name": name,
            "description": "Users asking for their money back.",
            "from": source,
        },
        format="json",
    )


def test_tracking_needs_topics_live(auth_client, observe_project, report):
    refused = track(auth_client, observe_project, from_report(report))
    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["code"] == "topics_off"
    TopicConfig.objects.create(project=observe_project)
    refused = track(auth_client, observe_project, from_report(report))
    assert refused.status_code == status.HTTP_409_CONFLICT
    assert not Topic.objects.exists()


def test_a_category_is_tracked_once(auth_client, observe_project, report, user):
    live(observe_project)

    first = track(auth_client, observe_project, from_report(report))

    assert first.status_code == status.HTTP_200_OK, first.content
    result = first.json()["result"]
    assert result["status"] == "sorting"
    assert result["already_exists"] is False
    tracked = Topic.objects.get(id=result["topic_id"])
    assert tracked.lens == "want"
    assert tracked.name == "Refunds"
    assert tracked.status == TopicStatus.CANDIDATE
    assert tracked.origin == TopicOrigin.INSIGHTS
    assert tracked.origin_ref == from_report(report)
    recorded = TopicEdit.objects.get(project=observe_project)
    assert recorded.op == "add"
    assert recorded.actor == user
    assert recorded.payload["topic_id"] == result["topic_id"]

    again = track(auth_client, observe_project, from_report(report), name="Again")
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["result"] == {
        "topic_id": result["topic_id"],
        "status": "sorting",
        "already_exists": True,
    }
    assert Topic.objects.count() == 1
    assert TopicEdit.objects.count() == 1

    # Another category is another topic.
    other = track(auth_client, observe_project, from_report(report, "c2"))
    assert other.json()["result"]["already_exists"] is False
    assert Topic.objects.count() == 2


def test_an_ask_yes_answer_is_tracked(auth_client, observe_project, question):
    live(observe_project)
    response = track(auth_client, observe_project, from_question(question))
    assert response.status_code == status.HTTP_200_OK, response.content
    tracked = Topic.objects.get(id=response.json()["result"]["topic_id"])
    assert tracked.origin == TopicOrigin.ASK
    assert tracked.origin_ref == from_question(question)
    again = track(auth_client, observe_project, from_question(question))
    assert again.json()["result"]["already_exists"] is True


def _missing(report, question, what):
    elsewhere_id = str(uuid.uuid4())
    if what == "category":
        return from_report(report, "c9")
    if what == "run":
        return {**from_report(report), "run_id": elsewhere_id}
    if what == "question":
        return {**from_question(question), "config_id": elsewhere_id}
    # An answer the question never gave, or a row that failed.
    return from_question(question, what)


@pytest.mark.parametrize("what", ["category", "run", "question", "No", "__error__"])
def test_a_source_that_is_not_there_is_not_found(
    auth_client, observe_project, report, question, what
):
    live(observe_project)
    response = track(auth_client, observe_project, _missing(report, question, what))
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert not Topic.objects.exists()


def test_a_source_of_another_project_is_not_found(
    auth_client, observe_project, organization, workspace, user, report, question
):
    second = Project.objects.create(
        name="Second",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live(second)
    # The report and the question are the first project's.
    for source in (from_report(report), from_question(question)):
        response = track(auth_client, second, source)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    # A project in a workspace the caller can't read is not found either.
    hidden = elsewhere(organization, user)
    live(hidden)
    response = track(auth_client, hidden, from_report(report))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not Topic.objects.exists()


def test_the_lens_must_be_one_of_the_projects(auth_client, observe_project, report):
    live(observe_project)
    response = track(auth_client, observe_project, from_report(report), lens="tone")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not Topic.objects.exists()


def test_a_viewer_cannot_track(organization, workspace, observe_project, report):
    live(observe_project)
    client = viewer(organization, workspace)
    response = track(client, observe_project, from_report(report))
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert not Topic.objects.exists()


@pytest.mark.requires_ee
def test_tracking_needs_the_model_gate(auth_client, observe_project, report):
    enterprise("topics")
    live(observe_project)
    response = track(auth_client, observe_project, from_report(report))
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["code"] == "CAPABILITY_DENIED"
    assert not Topic.objects.exists()


def test_tracking_past_the_hourly_bound_is_refused(
    auth_client, observe_project, report, monkeypatch
):
    live(observe_project)
    monkeypatch.setattr(track_views, "TRACKS_PER_HOUR", 1)
    first = track(auth_client, observe_project, from_report(report))
    assert first.status_code == status.HTTP_200_OK, first.content
    refused = track(auth_client, observe_project, from_report(report, "c2"))
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert Topic.objects.count() == 1


def test_tracking_needs_the_topics_feature(auth_client, observe_project, report):
    enterprise("turing_models")
    live(observe_project)
    response = track(auth_client, observe_project, from_report(report))
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["error"]["detail"]["feature"] == "insights"
