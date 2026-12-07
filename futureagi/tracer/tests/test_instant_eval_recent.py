"""Recent Instant eval questions across a workspace's projects, for the
Insights hub's Ask page: the switch that keeps the read off until the hub is
on for the organization, the projects it reads (the Observe projects the
project picker lists), the latest run of each of their newest questions, the
licence and the role it needs, and rows shaped as History's.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from analytics.posthog_util import posthog_tracker
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.project import Project
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import (
    assert_refused,
    enterprise,
    oss,
)
from tracer.tests.test_instant_eval_insights_roles import _signed_in
from tracer.views.instant_eval import InstantEvalRecentView

pytestmark = pytest.mark.django_db

RECENT = "/tracer/instant-eval/recent/"
RUNS = "/tracer/instant-eval/runs/"
PROJECT_FIELDS = ("project_id", "project_name")


@pytest.fixture(autouse=True)
def licensed():
    enterprise("instant_eval")


@pytest.fixture
def hub_on(settings):
    """A self-hosted install with the Insights hub switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.INSIGHTS_HUB = True


def _project(organization, workspace, name, trace_type="observe"):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
    )


def _run(project, template, *, hours_ago, question="Was it resolved?", **fields):
    """An Instant eval run of ``question`` on ``project``, started
    ``hours_ago``."""
    config = CustomEvalConfig.objects.create(
        name=f"{question} {uuid.uuid4().hex[:6]}",
        project=project,
        eval_template=template,
        config={
            "instant_eval": {
                "question": question,
                "reads": "transcript",
                "unit": "sessions",
            }
        },
        mapping={"transcript": "transcript"},
        filters={},
    )
    task = EvalTask.objects.create(
        project=project,
        name=fields.pop("name", f"Instant eval · {question}"),
        filters={},
        sampling_rate=100,
        spans_limit=10,
        run_type=fields.pop("run_type", RunType.HISTORICAL),
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.SESSIONS,
        **fields,
    )
    task.evals.add(config)
    EvalTask.no_workspace_objects.filter(id=task.id).update(
        created_at=timezone.now() - timedelta(hours=hours_ago)
    )
    return task


def _listed(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return [
        (row["project_id"], row["task_id"])
        for row in response.json()["result"]["runs"]
    ]


def _ids(*pairs):
    return [(str(project.id), str(task.id)) for project, task in pairs]


# ─── The switch ──────────────────────────────────────────────────────────────
OFF = ("self_hosted_off", "hosted_not_in_group", "hosted_posthog_off", "hosted_raises")
ON = ("self_hosted_on", "hosted_in_group")


def _switch(mode, settings, monkeypatch, organization):
    """Sets the deployment up for ``mode``; returns the flags asked of PostHog."""
    asked: list = []
    hosted = mode.startswith("hosted")
    settings.CLOUD_DEPLOYMENT = "DEV" if hosted else ""
    # A hosted deployment ignores the setting, so it is on where it must not
    # matter.
    settings.INSIGHTS_HUB = mode != "self_hosted_off"
    if mode in ("hosted_in_group", "hosted_not_in_group"):

        def flag(name, distinct_id, groups=None):
            asked.append((name, groups))
            wanted = {"organization": str(organization.id)}
            return mode == "hosted_in_group" and groups == wanted

        monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    elif mode == "self_hosted_off":
        # The flag is on, so the 404 shows a self-hosted install never asks.
        monkeypatch.setattr(
            posthog_tracker, "is_feature_enabled", lambda *_, **__: True
        )
    elif mode == "hosted_posthog_off":
        monkeypatch.setattr(posthog_tracker, "client", None)
    elif mode == "hosted_raises":

        def unreachable(*args, **kwargs):
            asked.append(("raised", None))
            raise RuntimeError("flag service unreachable")

        monkeypatch.setattr(posthog_tracker, "is_feature_enabled", unreachable)
    return asked


@pytest.mark.parametrize("mode", OFF)
def test_recent_answers_404_while_the_hub_is_off(
    mode,
    auth_client,
    organization,
    observe_project,
    eval_template,
    settings,
    monkeypatch,
):
    _run(observe_project, eval_template, hours_ago=1)
    asked = _switch(mode, settings, monkeypatch, organization)

    for query in ({}, {"per_project": 2, "projects": 20}, {"per_project": 99}):
        # Refused before the query is read: a bad one is a 404 too.
        response = auth_client.get(RECENT, query)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert "runs" not in str(response.content)
    if mode == "hosted_not_in_group":
        group = {"organization": str(organization.id)}
        assert asked and all(entry == ("insightsHub", group) for entry in asked)
    if mode == "hosted_raises":
        # The setting is on, so only a failed flag check can explain the 404.
        assert asked and all(entry == ("raised", None) for entry in asked)
    # History itself does not depend on the hub.
    runs = auth_client.get(RUNS, {"project_id": str(observe_project.id)})
    assert runs.status_code == status.HTTP_200_OK, runs.content


@pytest.mark.parametrize("mode", ON)
def test_recent_answers_once_the_hub_is_on(
    mode,
    auth_client,
    organization,
    observe_project,
    eval_template,
    settings,
    monkeypatch,
):
    task = _run(observe_project, eval_template, hours_ago=1)
    _switch(mode, settings, monkeypatch, organization)
    assert _listed(auth_client.get(RECENT)) == _ids((observe_project, task))


def test_recent_answers_404_without_an_organization(hub_on, monkeypatch):
    """No organization to decide for reads as off, even with the setting on."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_, **__: None)
    user = SimpleNamespace(is_authenticated=True, pk=1, organization=None)
    request = APIRequestFactory().get(RECENT)
    force_authenticate(request, user=user)
    response = InstantEvalRecentView.as_view()(request)
    assert response.status_code == status.HTTP_404_NOT_FOUND


# ─── What it lists ───────────────────────────────────────────────────────────
def test_the_newest_runs_of_each_project_newest_project_first(
    hub_on, auth_client, organization, workspace, observe_project, eval_template
):
    support = _project(organization, workspace, "Support agent")
    older = [
        _run(observe_project, eval_template, hours_ago=h, question=f"Q{h}?")
        for h in (2, 3, 4)
    ]
    newest = _run(support, eval_template, hours_ago=1, question="Did it refund?")

    listed = _listed(auth_client.get(RECENT))
    # Two of each project's runs by default, the project with the newest run
    # first.
    assert listed == _ids(
        (support, newest), (observe_project, older[0]), (observe_project, older[1])
    )
    runs = auth_client.get(RECENT).json()["result"]["runs"]
    assert runs[0]["project_name"] == "Support agent"
    assert runs[0]["questions"] == ["Did it refund?"]
    assert runs[1]["project_name"] == observe_project.name

    many = _listed(auth_client.get(RECENT, {"per_project": 5}))
    assert many == _ids((support, newest), *((observe_project, t) for t in older))
    one = _listed(auth_client.get(RECENT, {"per_project": 1, "projects": 1}))
    assert one == _ids((support, newest))


def test_a_project_moves_up_with_its_newest_run(
    hub_on, auth_client, organization, workspace, observe_project, eval_template
):
    support = _project(organization, workspace, "Support agent")
    first = _run(support, eval_template, hours_ago=3)
    latest = _run(observe_project, eval_template, hours_ago=1)
    top = _listed(auth_client.get(RECENT, {"projects": 1}))
    assert top == _ids((observe_project, latest))
    newer = _run(support, eval_template, hours_ago=0, question="Did it refund?")
    top = _listed(auth_client.get(RECENT, {"projects": 1}))
    assert top == _ids((support, newer), (support, first))


def test_a_repeated_question_is_listed_once_with_its_latest_run(
    hub_on, auth_client, observe_project, eval_template
):
    latest = _run(observe_project, eval_template, hours_ago=1)
    _run(observe_project, eval_template, hours_ago=2)
    other = _run(observe_project, eval_template, hours_ago=3, question="Refund?")
    _run(observe_project, eval_template, hours_ago=4, question="Escalated?")

    listed = _listed(auth_client.get(RECENT))
    assert listed == _ids((observe_project, latest), (observe_project, other))


def test_keep_answering_and_other_tasks_are_not_runs(
    hub_on, auth_client, observe_project, eval_template
):
    kept = [
        _run(observe_project, eval_template, hours_ago=h, question=f"Q{h}?")
        for h in (3, 4)
    ]
    # Newer, but none of them is a run History lists.
    _run(
        observe_project,
        eval_template,
        hours_ago=0,
        name="Instant eval (live) · q",
        run_type=RunType.CONTINUOUS,
    )
    _run(observe_project, eval_template, hours_ago=1, name="Nightly eval")
    gone = _run(observe_project, eval_template, hours_ago=2)
    EvalTask.no_workspace_objects.filter(id=gone.id).update(deleted=True)

    listed = _listed(auth_client.get(RECENT))
    assert listed == _ids(*((observe_project, t) for t in kept))


def test_only_the_callers_organization_and_workspace_are_read(
    hub_on, auth_client, user, organization, workspace, observe_project, eval_template
):
    mine = _run(observe_project, eval_template, hours_ago=5)
    # Newer runs everywhere the caller must not see from this workspace.
    other_org = Organization.objects.create(name="Other Organization")
    other_org_space = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    theirs = _project(other_org, other_org_space, "Their project")
    _run(theirs, eval_template, hours_ago=1)
    second_space = Workspace.no_workspace_objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    next_door = _project(organization, second_space, "Next door")
    next_door_run = _run(next_door, eval_template, hours_ago=1)
    removed = _project(organization, workspace, "Removed")
    _run(removed, eval_template, hours_ago=1)
    Project.no_workspace_objects.filter(id=removed.id).update(deleted=True)
    experiment = _project(organization, workspace, "Experiment", "experiment")
    _run(experiment, eval_template, hours_ago=1)
    # An older project with no workspace belongs to the default one, as in
    # the project picker.
    legacy = _project(organization, workspace, "Legacy")
    legacy_run = _run(legacy, eval_template, hours_ago=6)
    Project.no_workspace_objects.filter(id=legacy.id).update(workspace=None)

    listed = _listed(auth_client.get(RECENT))
    assert listed == _ids((observe_project, mine), (legacy, legacy_run))

    # The same caller in the other workspace sees only its project.
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(second_space)
    assert _listed(client.get(RECENT)) == _ids((next_door, next_door_run))


def test_no_projects_lists_nothing(hub_on, auth_client):
    assert _listed(auth_client.get(RECENT)) == []


@pytest.mark.parametrize(
    "query",
    [{"per_project": 0}, {"per_project": 6}, {"projects": 0}, {"projects": 21}],
)
def test_the_query_is_bounded(hub_on, auth_client, query):
    response = auth_client.get(RECENT, query)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_a_row_is_historys_row_with_its_project(
    hub_on, auth_client, observe_project, eval_template
):
    tasks = [
        _run(observe_project, eval_template, hours_ago=h, question=f"Q{h}?")
        for h in (1, 2)
    ]
    history = auth_client.get(RUNS, {"project_id": str(observe_project.id)})
    assert history.status_code == status.HTTP_200_OK, history.content
    expected = {row["task_id"]: row for row in history.json()["result"]["runs"]}

    rows = auth_client.get(RECENT).json()["result"]["runs"]
    assert [row["task_id"] for row in rows] == [str(t.id) for t in tasks]
    for row in rows:
        assert row["project_id"] == str(observe_project.id)
        assert row["project_name"] == observe_project.name
        bare = {k: v for k, v in row.items() if k not in PROJECT_FIELDS}
        assert bare == expected[row["task_id"]]


# ─── Licence and roles ───────────────────────────────────────────────────────
@pytest.mark.parametrize("hub", [True, False])
def test_the_licence_refuses_recent_as_it_refuses_history(
    hub, auth_client, observe_project, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.INSIGHTS_HUB = hub
    project = {"project_id": str(observe_project.id)}
    for setup, code in (
        (oss, "EE_CODE_UNAVAILABLE"),
        (lambda: enterprise("insights"), "LICENSE_FEATURE_MISSING"),
    ):
        setup()
        recent = auth_client.get(RECENT)
        history = auth_client.get(RUNS, project)
        assert_refused(recent, "instant_eval", code)
        assert_refused(history, "instant_eval", code)
        assert set(recent.json()) == set(history.json())


def test_a_viewer_reads_recent_questions(
    hub_on, organization, workspace, observe_project, eval_template
):
    task = _run(observe_project, eval_template, hours_ago=1)
    viewer = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )
    assert _listed(viewer.get(RECENT)) == _ids((observe_project, task))
