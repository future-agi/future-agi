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
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from analytics.posthog_util import posthog_tracker
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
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
RECENT_FIELDS = ("project_id", "project_name", "answer_type", "labels")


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


def _question(project, template, question, meta):
    return CustomEvalConfig.objects.create(
        name=f"{question} {uuid.uuid4().hex[:6]}",
        project=project,
        eval_template=template,
        config={
            "instant_eval": {
                "question": question,
                "reads": "transcript",
                "unit": "sessions",
                **(meta or {}),
            }
        },
        mapping={"transcript": "transcript"},
        filters={},
    )


def _run(
    project,
    template,
    *,
    hours_ago,
    question="Was it resolved?",
    also=(),
    meta=None,
    **fields,
):
    """An Instant eval run of ``question`` on ``project``, started
    ``hours_ago``, then of each question in ``also``."""
    configs = [_question(project, template, q, meta) for q in (question, *also)]
    task = EvalTask.objects.create(
        project=project,
        name=fields.pop("name", f"Instant eval · {question}"),
        filters={"instant_config_ids": [str(c.id) for c in configs]} if also else {},
        sampling_rate=100,
        spans_limit=10,
        run_type=fields.pop("run_type", RunType.HISTORICAL),
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.SESSIONS,
        **fields,
    )
    task.evals.add(*configs)
    EvalTask.no_workspace_objects.filter(id=task.id).update(
        created_at=timezone.now() - timedelta(hours=hours_ago)
    )
    return task


def _answered(task, labels, **run):
    """Records ``task``'s run as one started from the Ask page, with a row
    answered with each label in ``labels``; returns its question's id."""
    InstantEvalRun.objects.create(
        eval_task=task,
        project=task.project,
        organization=task.project.organization,
        unit="sessions",
        row_type="sessions",
        answers_synced=True,
        **run,
    )
    config = CustomEvalConfig.no_workspace_objects.get(eval_tasks=task)
    answered_at = timezone.now() - timedelta(minutes=5)
    for label in labels:
        row = InstantEvalRow.objects.create(
            task=task, row_id=str(uuid.uuid4()), unit="sessions", time=answered_at
        )
        InstantEvalAnswer.objects.create(
            task=task,
            row=row,
            config_id=config.id,
            label=label,
            time=answered_at,
            answered_at=answered_at,
        )
    return str(config.id)


def _listed(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return [
        (row["project_id"], row["task_id"]) for row in response.json()["result"]["runs"]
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


def test_the_switch_reads_no_organization_as_off(hub_on, monkeypatch):
    """The switch alone: no organization to decide for reads as off, even
    with the setting on. Signing in comes first and refuses such a caller
    (below), so this is the switch's answer, not the endpoint's."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_, **__: None)
    user = SimpleNamespace(is_authenticated=True, pk=1, organization=None)
    request = APIRequestFactory().get(RECENT)
    force_authenticate(request, user=user)
    response = InstantEvalRecentView.as_view()(request)
    assert response.status_code == status.HTTP_404_NOT_FOUND


def _org_viewer(organization):
    """A Viewer of ``organization`` with no workspace of their own."""
    member = User.objects.create_user(
        email=f"recent-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Recent reader",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    return member


def _signed_in_without_a_workspace(member, organization):
    """``member`` signed in through the real login, naming no workspace."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": member.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    return client


def test_signing_in_refuses_a_caller_without_an_organization(
    hub_on, organization, observe_project, eval_template
):
    """Through the real sign-in a caller with no organization is refused
    before the switch is asked: a 403, with no runs."""
    _run(observe_project, eval_template, hours_ago=1)
    member = _org_viewer(organization)
    client = _signed_in_without_a_workspace(member, organization)
    OrganizationMembership.no_workspace_objects.filter(user=member).update(
        is_active=False
    )

    response = client.get(RECENT)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert "runs" not in str(response.content)


def _signed_in_through_the_identity_provider(member, organization):
    """``member`` signed in through ``organization``'s identity provider: a
    session bound to that organization."""
    provider = SAMLMetadataModel.objects.create(
        id=str(uuid.uuid4()),
        organization=organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=str(uuid.uuid4()),
    )
    session = AuthToken.objects.create(
        user=member,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=provider,
        origin_idp_generation=provider.security_generation,
    )
    token = generate_encrypted_message(
        {"user_id": str(member.id), "id": str(session.id)}
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def test_recent_lists_nothing_without_a_workspace(
    hub_on, user, organization, observe_project, eval_template
):
    """A Viewer with no workspace of their own signs in through the
    organization's identity provider, and the sign-in finds them no
    workspace: sign-in refuses them before Recent runs, so no project's runs
    are read, in the default workspace or any other."""
    here = _run(observe_project, eval_template, hours_ago=2)
    elsewhere_space = Workspace.no_workspace_objects.create(
        name="Elsewhere",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    elsewhere = _project(organization, elsewhere_space, "Elsewhere project")
    there = _run(elsewhere, eval_template, hours_ago=1)
    client = _signed_in_through_the_identity_provider(
        _org_viewer(organization), organization
    )

    response = client.get(RECENT)
    # The no-workspace refusal of sign-in, with no run in it.
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "no_workspace_access", response.content
    body = str(response.content)
    assert "runs" not in body
    for task in (here, there):
        assert str(task.id) not in body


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


def test_a_long_streak_of_one_question_does_not_hide_the_next(
    hub_on, auth_client, observe_project, eval_template
):
    latest = _run(observe_project, eval_template, hours_ago=1)
    for hours in range(2, 10):
        _run(observe_project, eval_template, hours_ago=hours)
    other = _run(observe_project, eval_template, hours_ago=10, question="Refund?")

    listed = _listed(auth_client.get(RECENT))
    assert listed == _ids((observe_project, latest), (observe_project, other))


def test_a_run_is_listed_under_the_question_it_asked_first(
    hub_on, auth_client, observe_project, eval_template
):
    both = _run(
        observe_project,
        eval_template,
        hours_ago=1,
        question="Resolved?",
        also=("Refund?",),
    )
    _run(observe_project, eval_template, hours_ago=2, question="Resolved?")
    refund = _run(observe_project, eval_template, hours_ago=3, question="Refund?")

    rows = auth_client.get(RECENT).json()["result"]["runs"]
    assert [(row["task_id"], row["questions"]) for row in rows] == [
        (str(both.id), ["Resolved?", "Refund?"]),
        (str(refund.id), ["Refund?"]),
    ]


def test_runs_are_read_only_for_the_projects_listed(
    hub_on,
    auth_client,
    organization,
    workspace,
    observe_project,
    eval_template,
    monkeypatch,
):
    for n in range(3):
        older = _project(organization, workspace, f"Older {n}")
        for hours in range(10 + n * 5, 14 + n * 5):
            _run(older, eval_template, hours_ago=hours, question=f"Q{hours}?")
    newest = _run(observe_project, eval_template, hours_ago=1)
    # Every run the request loads from the database, by its project.
    loaded: list = []
    from_db = EvalTask.from_db.__func__

    def counted(cls, db, field_names, values):
        task = from_db(cls, db, field_names, values)
        loaded.append(task.project_id)
        return task

    monkeypatch.setattr(EvalTask, "from_db", classmethod(counted))
    listed = _listed(auth_client.get(RECENT, {"projects": 1}))
    assert listed == _ids((observe_project, newest))
    assert loaded == [observe_project.id]


def test_a_malformed_saved_question_is_passed_over(
    hub_on, auth_client, organization, workspace, observe_project, eval_template
):
    support = _project(organization, workspace, "Support agent")
    valid = _run(support, eval_template, hours_ago=3)
    mixed = _run(
        support, eval_template, hours_ago=4, question="Escalated?", also=([1, 2],)
    )
    _run(observe_project, eval_template, hours_ago=1, question=["Was it", "resolved?"])
    odd = _run(observe_project, eval_template, hours_ago=2)
    CustomEvalConfig.no_workspace_objects.filter(eval_tasks=odd).update(
        config={"instant_eval": "Was it resolved?"}
    )

    response = auth_client.get(RECENT)
    assert _listed(response) == _ids((support, valid), (support, mixed))
    rows = response.json()["result"]["runs"]
    assert rows[1]["questions"] == ["Escalated?"]
    assert len(rows[1]["config_ids"]) == 1


def test_a_project_ranks_by_its_newest_run_with_a_question_to_show(
    hub_on, auth_client, organization, workspace, observe_project, eval_template
):
    """Newer runs whose question is saved as anything but text do not move
    their project ahead of one whose newest shown question is newer."""
    support = _project(organization, workspace, "Support agent")
    for hours, question in enumerate((None, ["Was it", "resolved?"], "   ", 7), 1):
        _run(observe_project, eval_template, hours_ago=hours, question=question)
    _run(observe_project, eval_template, hours_ago=7 * 24)
    yesterday = _run(support, eval_template, hours_ago=24, question="Did it refund?")

    listed = _listed(auth_client.get(RECENT, {"projects": 1}))
    assert listed == _ids((support, yesterday))


def test_saved_questions_with_the_same_wording_are_listed_apart(
    hub_on, auth_client, observe_project, eval_template
):
    """Saved questions with the same wording but other answers or another
    unit are different questions; a repeat of one is listed once."""
    wording = "How did it end?"
    categories = _run(
        observe_project,
        eval_template,
        hours_ago=1,
        question=wording,
        meta={"answer_type": "category", "labels": ["Solved", "Escalated"]},
    )
    of_users = _run(
        observe_project,
        eval_template,
        hours_ago=2,
        question=wording,
        meta={"unit": "users"},
    )
    yes_no = _run(observe_project, eval_template, hours_ago=3, question=wording)
    _run(observe_project, eval_template, hours_ago=4, question=wording)

    rows = auth_client.get(RECENT, {"per_project": 5}).json()["result"]["runs"]
    assert [(row["task_id"], row["answer_type"], row["unit"]) for row in rows] == [
        (str(categories.id), "category", "sessions"),
        (str(of_users.id), "yes_no", "users"),
        (str(yes_no.id), "yes_no", "sessions"),
    ]


def _user_question_run(project, template, *, hours_ago, question):
    """A finished run of a user question that also asked a question saved as
    a number. Its one user's session has an answer to the first question
    only, so the user still waits for the second."""
    task = _run(project, template, hours_ago=hours_ago, question=question, also=(42,))
    InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization=project.organization,
        unit="users",
        row_type="sessions",
        questions=2,
        answers_synced=True,
    )
    answered_at = timezone.now() - timedelta(minutes=5)
    row = InstantEvalRow.objects.create(
        task=task,
        row_id=str(uuid.uuid4()),
        unit="sessions",
        time=answered_at,
        end_user_id=uuid.uuid4(),
    )
    InstantEvalAnswer.objects.create(
        task=task,
        row=row,
        config_id=task.filters["instant_config_ids"][0],
        label="Yes",
        time=answered_at,
        answered_at=answered_at,
    )
    return task


def test_recent_and_history_count_a_run_over_the_same_questions(
    hub_on, auth_client, observe_project, eval_template
):
    """Recent shows only the questions written as text, but counts a run's
    totals over every question History counts it by, so both show (and
    keep) the same totals, whichever of them is opened first."""

    def totals(response, task):
        assert response.status_code == status.HTTP_200_OK, response.content
        runs = response.json()["result"]["runs"]
        row = next(r for r in runs if r["task_id"] == str(task.id))
        return row["answered"], row["pending"], row["status"]

    def history(task):
        return auth_client.get(
            RUNS, {"project_id": str(observe_project.id), "task_id": str(task.id)}
        )

    waiting = (0, 1, "stalled")
    # Recent first, then History.
    first = _user_question_run(
        observe_project, eval_template, hours_ago=2, question="Was it resolved?"
    )
    recent = auth_client.get(RECENT)
    assert totals(recent, first) == waiting
    assert recent.json()["result"]["runs"][0]["questions"] == ["Was it resolved?"]
    assert totals(history(first), first) == waiting
    # History first, then Recent.
    second = _user_question_run(
        observe_project, eval_template, hours_ago=1, question="Was it refunded?"
    )
    assert totals(history(second), second) == waiting
    assert totals(auth_client.get(RECENT), second) == waiting


def test_a_row_names_its_questions_answer_type_and_labels(
    hub_on, auth_client, observe_project, eval_template
):
    labels = ["Billing", "Refund", "Other"]
    category = _run(
        observe_project,
        eval_template,
        hours_ago=1,
        question="What was it about?",
        meta={"answer_type": "category", "labels": labels},
    )
    yes_no = _run(observe_project, eval_template, hours_ago=2)
    partly = _run(
        observe_project,
        eval_template,
        hours_ago=3,
        question="Which team took it?",
        meta={"answer_type": "category", "labels": labels},
    )
    partly_config = _answered(partly, ["Billing", "Billing", "Refund"])

    rows = {
        r["task_id"]: r
        for r in auth_client.get(RECENT, {"per_project": 3}).json()["result"]["runs"]
    }
    # Every label it was given, though no answer has used one yet.
    assert rows[str(category.id)]["counts"] == {}
    assert rows[str(category.id)]["answer_type"] == "category"
    assert rows[str(category.id)]["labels"] == labels
    assert rows[str(yes_no.id)]["answer_type"] == "yes_no"
    assert rows[str(yes_no.id)]["labels"] == ["Yes", "No"]
    # Every label it was given, though answers have used only some.
    assert rows[str(partly.id)]["counts"] == {
        partly_config: {"Billing": 2, "Refund": 1}
    }
    assert rows[str(partly.id)]["answer_type"] == "category"
    assert rows[str(partly.id)]["labels"] == labels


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
    # Another organization's older project with no workspace stays theirs.
    their_legacy = _project(other_org, other_org_space, "Their legacy")
    _run(their_legacy, eval_template, hours_ago=1)
    Project.no_workspace_objects.filter(id=their_legacy.id).update(workspace=None)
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
    hub_on, auth_client, observe_project, eval_template, monkeypatch
):
    from tracer.views import instant_eval_scale

    monkeypatch.setattr(instant_eval_scale, "shown_credits_per_answer", lambda: 0.6)
    # One run started from the Ask page, billed and answered; one with no
    # record of its start.
    tasks = [
        _run(observe_project, eval_template, hours_ago=h, question=f"Q{h}?")
        for h in (1, 2)
    ]
    config_id = _answered(
        tasks[0],
        ["Yes", "Yes", "No"],
        population=40,
        rows_requested=3,
        credits_estimate=1.8,
    )

    rows = auth_client.get(RECENT).json()["result"]["runs"]
    assert [row["task_id"] for row in rows] == [str(t.id) for t in tasks]
    assert rows[0]["credits_estimate"] == 1.8
    assert rows[0]["population"] == 40
    assert rows[0]["is_sample"] is True
    assert (rows[0]["rows"], rows[0]["answered"], rows[0]["pending"]) == (3, 3, 0)
    assert rows[0]["counts"] == {config_id: {"Yes": 2, "No": 1}}
    assert rows[1]["credits_estimate"] is None

    history = auth_client.get(RUNS, {"project_id": str(observe_project.id)})
    assert history.status_code == status.HTTP_200_OK, history.content
    expected = {row["task_id"]: row for row in history.json()["result"]["runs"]}
    for row in rows:
        assert row["project_id"] == str(observe_project.id)
        assert row["project_name"] == observe_project.name
        bare = {k: v for k, v in row.items() if k not in RECENT_FIELDS}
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
