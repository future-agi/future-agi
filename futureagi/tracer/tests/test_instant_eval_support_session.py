"""A session support started for a person reads and prices Instant eval runs and
may pause one, but spends none of the organization's credits and ends no run: it
cannot start, resume, cancel, retry or extend one. The same person's own sign-in
still can, and a Viewer keeps the workspace write check's refusal.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.db import transaction
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from tfc.capabilities import service as capability_service
from tfc.capabilities.service import CapabilityDecision
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.observation_span import EvalLogger
from tracer.selectors.eval_tasks.row_resolver import resolve_desired_rows
from tracer.services.instant_eval_answers import record_answer
from tracer.tests.test_instant_eval_scale import (
    CONTROL,
    ESTIMATE,
    ROWS,
    START,
    WINDOW,
    _answer,
    _control,
    _start,
    _summary,
)
from tracer.tests.test_instant_eval_scale import billed as billed
from tracer.tests.test_instant_eval_scale import fake_view as fake_view
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)
from tracer.tests.test_instant_eval_scale import yes_no as yes_no
from tracer.views.instant_eval import InstantEvalRecentView, InstantEvalRunsView
from tracer.views.instant_eval_scale import (
    InstantEvalEstimateView,
    InstantEvalExportView,
    InstantEvalRowsView,
    InstantEvalStartView,
    InstantEvalSummaryView,
)

pytestmark = [pytest.mark.django_db, pytest.mark.api]

# Each control action on a run it works on: the task's status before, the run's
# status after, and what it sends to the workflow.
ACTIONS = {
    "pause": (EvalTaskStatus.RUNNING, "paused", "pause"),
    "resume": (EvalTaskStatus.PAUSED, "pending", "start"),
    "cancel": (EvalTaskStatus.RUNNING, "cancelled", "pause"),
    "retry_failed": (EvalTaskStatus.COMPLETED, "pending", "start"),
    "read_more": (EvalTaskStatus.COMPLETED, "pending", "start"),
}
REFUSED_ACTIONS = [action for action in ACTIONS if action != "pause"]


@pytest.fixture
def editor(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="instant-editor",
    )


@pytest.fixture
def viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="instant-viewer",
    )


@pytest.fixture(autouse=True)
def dispatched(editor, viewer, monkeypatch):
    """What reaches Temporal: each workflow start and pause signal, in order."""
    calls: list[tuple[str, str]] = []
    client = "tfc.temporal.eval_tasks.client"
    monkeypatch.setattr(
        f"{client}.start_eval_task_workflow_sync",
        lambda task, **_: calls.append(("start", str(task.id))),
    )
    monkeypatch.setattr(
        f"{client}.signal_pause_eval_task_workflow",
        lambda task_id: calls.append(("pause", str(task_id))),
    )
    # Tests run inside one transaction, so nothing ever commits.
    monkeypatch.setattr(transaction, "on_commit", lambda fn, *_, **__: fn())
    return calls


@pytest.fixture
def unlicensed(monkeypatch):
    monkeypatch.setattr(
        capability_service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=False, feature_id=feature_id
        ),
    )


@pytest.fixture
def make_run(editor, workspace, observe_project, yes_no, fake_view, dispatched):
    """Start a 6-row sample of the 40-row view as ``editor`` and leave its task
    in ``task_status``: one row failed, and the rest answered once it is done."""

    def make(task_status):
        client = sign_in(editor, workspace=workspace)
        started = _start(client, observe_project, [yes_no], sample_size=6)
        assert started.status_code == status.HTTP_200_OK, started.content
        task = EvalTask.objects.get(id=started.json()["result"]["task_id"])
        failed, *others = resolve_desired_rows(task).matched_ids
        done = task_status == EvalTaskStatus.COMPLETED
        entries = [_answer(task, yes_no, failed, error=True)]
        entries += [
            _answer(task, yes_no, row_id, "Yes" if done else None, pending=not done)
            for row_id in others
        ]
        for entry in EvalLogger.objects.bulk_create(entries):
            record_answer(entry.id)
        EvalTask.objects.filter(id=task.id).update(status=task_status)
        dispatched.clear()
        return task

    return make


def support_session(person, *, workspace):
    """A client in a session support started for ``person``."""
    access = start_sos_session(person, source="instant-eval-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _stored(project):
    """Every eval task, Instant eval run and answer entry of the project."""
    return [
        list(rows.order_by("pk").values())
        for rows in (
            EvalTask._base_manager.filter(project=project),
            InstantEvalRun._base_manager.filter(project=project),
            EvalLogger._base_manager.filter(custom_eval_config__project=project),
        )
    ]


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


# ─── Start ───────────────────────────────────────────────────────────────────
def test_a_support_session_cannot_start_a_run(
    editor, workspace, observe_project, yes_no, fake_view, dispatched
):
    client = support_session(editor, workspace=workspace)

    response = _start(client, observe_project, [yes_no], sample_size=6)

    _assert_support_refused(response)
    assert _stored(observe_project) == [[], [], []]
    assert dispatched == []


def test_the_same_person_signed_in_can_still_start_a_run(
    editor, workspace, observe_project, yes_no, fake_view, dispatched
):
    client = sign_in(editor, workspace=workspace)

    response = _start(client, observe_project, [yes_no], sample_size=6)

    assert response.status_code == status.HTTP_200_OK, response.content
    task_id = response.json()["result"]["task_id"]
    run = InstantEvalRun.objects.get(eval_task_id=task_id)
    assert run.created_by_id == editor.id
    assert dispatched == [("start", task_id)]


def test_a_start_is_refused_before_its_body_is_read(editor, workspace):
    own = sign_in(editor, workspace=workspace).post(START, {}, format="json")
    support = support_session(editor, workspace=workspace)

    assert own.status_code == status.HTTP_400_BAD_REQUEST, own.content
    _assert_support_refused(support.post(START, {}, format="json"))


def test_a_start_is_refused_before_the_licence_check(editor, workspace, unlicensed):
    own = sign_in(editor, workspace=workspace).post(START, {}, format="json")
    support = support_session(editor, workspace=workspace)

    assert own.status_code == status.HTTP_402_PAYMENT_REQUIRED, own.content
    _assert_support_refused(support.post(START, {}, format="json"))


# ─── Control ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("action", REFUSED_ACTIONS)
def test_a_support_session_cannot_spend_on_or_end_a_run(
    action, editor, workspace, observe_project, make_run, dispatched
):
    task = make_run(ACTIONS[action][0])
    before = _stored(observe_project)
    client = support_session(editor, workspace=workspace)

    response = _control(client, observe_project, task, action)

    _assert_support_refused(response)
    assert _stored(observe_project) == before
    assert dispatched == []


@pytest.mark.parametrize("action", list(ACTIONS))
def test_the_same_person_signed_in_can_still_control_a_run(
    action, editor, workspace, observe_project, make_run, dispatched
):
    task_status, after, sent = ACTIONS[action]
    task = make_run(task_status)
    client = sign_in(editor, workspace=workspace)

    response = _control(client, observe_project, task, action)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["status"] == after
    assert dispatched == [(sent, str(task.id))]


def test_a_support_session_can_pause_a_run_its_owner_then_resumes(
    editor, workspace, observe_project, make_run, dispatched
):
    task = make_run(EvalTaskStatus.RUNNING)
    support = support_session(editor, workspace=workspace)

    paused = _control(support, observe_project, task, "pause")

    assert paused.status_code == status.HTTP_200_OK, paused.content
    assert dispatched == [("pause", str(task.id))]
    task.refresh_from_db()
    assert task.status == EvalTaskStatus.PAUSED
    assert InstantEvalRun.objects.get(eval_task_id=task.id).cancelled_at is None

    own = sign_in(editor, workspace=workspace)
    resumed = _control(own, observe_project, task, "resume")
    assert resumed.status_code == status.HTTP_200_OK, resumed.content
    assert dispatched[1:] == [("start", str(task.id))]


def test_a_control_action_is_refused_after_its_body_and_before_its_run_is_read(
    editor, workspace, observe_project
):
    own = sign_in(editor, workspace=workspace)
    support = support_session(editor, workspace=workspace)
    missing = SimpleNamespace(id=uuid.uuid4())

    unknown_action = _control(support, observe_project, missing, "restart")
    assert unknown_action.status_code == status.HTTP_400_BAD_REQUEST

    not_found = _control(own, observe_project, missing, "resume")
    assert not_found.status_code == status.HTTP_404_NOT_FOUND
    _assert_support_refused(_control(support, observe_project, missing, "resume"))
    # Pausing goes on to look for the run.
    not_found = _control(support, observe_project, missing, "pause")
    assert not_found.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("action", list(ACTIONS))
def test_the_licence_check_comes_before_a_control_action_is_refused(
    action, editor, workspace, observe_project, unlicensed
):
    client = support_session(editor, workspace=workspace)
    missing = SimpleNamespace(id=uuid.uuid4())

    response = _control(client, observe_project, missing, action)

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, response.content


# ─── Viewers and callers who are not signed in ───────────────────────────────
@pytest.mark.parametrize("enter", [sign_in, support_session])
def test_a_viewer_keeps_the_workspace_write_refusal(
    enter, viewer, workspace, observe_project, yes_no, make_run, dispatched
):
    """The write check runs while signing in, so a support session for a Viewer
    gets it too, pausing included, before the support session refusal."""
    task = make_run(EvalTaskStatus.RUNNING)
    before = _stored(observe_project)
    client = enter(viewer, workspace=workspace)

    responses = [_start(client, observe_project, [yes_no], sample_size=6)]
    responses += [_control(client, observe_project, task, a) for a in ACTIONS]

    for response in responses:
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert WORKSPACE_WRITE_DENIED in str(response.data)
        assert response.json()["code"] != "support_session"
    assert _stored(observe_project) == before
    assert dispatched == []


@pytest.mark.parametrize("path", [START, CONTROL])
def test_a_caller_who_is_not_signed_in_gets_401(path):
    response = APIClient().post(path, {}, format="json")
    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content


# ─── Reads ───────────────────────────────────────────────────────────────────
def test_a_support_session_can_estimate_a_run(
    editor, workspace, observe_project, fake_view, dispatched
):
    response = support_session(editor, workspace=workspace).post(
        ESTIMATE,
        {
            "project_id": str(observe_project.id),
            "unit": "sessions",
            "filters": WINDOW,
            "sample_size": 10,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert (result["population"], result["rows_to_read"]) == (40, 10)
    assert _stored(observe_project) == [[], [], []]
    assert dispatched == []


def test_a_support_session_can_read_a_run(editor, workspace, observe_project, make_run):
    task = make_run(EvalTaskStatus.COMPLETED)
    client = support_session(editor, workspace=workspace)
    run = {"project_id": str(observe_project.id), "eval_task_id": str(task.id)}

    summary = _summary(client, observe_project, task)
    listed = client.get(ROWS, run)
    posted = client.post(ROWS, run, format="json")

    assert (summary["status"], summary["total"]) == ("completed", 6)
    for rows in (listed, posted):
        assert rows.status_code == status.HTTP_200_OK, rows.content
        assert rows.json()["result"]["total"] == 6


def _refuses_support(view_class, method):
    view = view_class()
    view.request = APIRequestFactory().generic(method, "/")
    return any(isinstance(p, RefusesSupportSession) for p in view.get_permissions())


@pytest.mark.parametrize(
    "view_class",
    [
        InstantEvalEstimateView,
        InstantEvalExportView,
        InstantEvalRecentView,
        InstantEvalRowsView,
        InstantEvalRunsView,
        InstantEvalSummaryView,
    ],
)
def test_views_that_only_read_stay_open_to_support(view_class):
    assert not _refuses_support(view_class, "GET")
    assert not _refuses_support(view_class, "POST")


def test_the_start_view_refuses_support_on_writes_only():
    assert not _refuses_support(InstantEvalStartView, "OPTIONS")
    assert _refuses_support(InstantEvalStartView, "POST")
