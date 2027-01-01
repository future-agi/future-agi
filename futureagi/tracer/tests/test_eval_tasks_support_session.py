"""Support sessions read eval tasks; people and API keys keep their own access."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.personal_keys import personal_key_for
from agentcc.permissions import RefusesSupportWritesMixin
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.views import eval_task as eval_task_views

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ROOT = "/tracer/eval-task/"
UPDATE = f"{ROOT}update_eval_task/"
DETAILS = f"{ROOT}get_eval_details/"
HOOK = "https://hooks.example.com/events?token=saved-token"
NEW_HOOK = "https://hooks.example.com/events?token=new-token"


@pytest.fixture(autouse=True)
def workflow(monkeypatch):
    """The workflow calls of the view, recorded instead of sent."""
    calls = SimpleNamespace(start=Mock(), pause=Mock())
    monkeypatch.setattr(eval_task_views, "start_eval_task_workflow_sync", calls.start)
    monkeypatch.setattr(eval_task_views, "signal_pause_eval_task_workflow", calls.pause)
    return calls


@pytest.fixture
def support(user, workspace):
    access = start_sos_session(user, source="eval-task-tests")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture(params=["sign_in", "api_key"])
def own_client(request, user, workspace):
    """The same person, on their own sign-in or their own API key."""
    if request.param == "sign_in":
        return sign_in(user, workspace=workspace)
    key = personal_key_for(user, workspace.organization, workspace=workspace)
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _condition(config):
    return {"eval_config_id": str(config.id), "operator": "fail", "value": None}


@pytest.fixture
def notifying(eval_task, custom_eval_config):
    """A saved task that sends its results to a webhook."""
    eval_task.webhook_url = HOOK
    eval_task.webhook_condition = _condition(custom_eval_config)
    eval_task.save(update_fields=["webhook_url", "webhook_condition"])
    return eval_task


def _task_body(project, config):
    return {
        "project": str(project.id),
        "name": "New task",
        "run_type": "continuous",
        "row_type": "spans",
        "sampling_rate": 100,
        "evals": [str(config.id)],
        "filters": {"project_id": str(project.id)},
        "webhook_url": NEW_HOOK,
        "webhook_condition": _condition(config),
    }


def _edit_body(task, config):
    return {
        "eval_task_id": str(task.id),
        "edit_type": "edit_rerun",
        "webhook_url": NEW_HOOK,
        "webhook_condition": _condition(config),
    }


def _stored_tasks():
    return list(EvalTask.no_workspace_objects.order_by("pk").values())


def _details(client, task):
    response = client.get(DETAILS, {"eval_id": str(task.id)})
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def test_the_view_lists_the_support_mixin_first():
    assert eval_task_views.EvalTaskView.__bases__[0] is RefusesSupportWritesMixin


@pytest.mark.parametrize(
    ("operation", "task_status"),
    [
        ("create", EvalTaskStatus.PENDING),
        ("put", EvalTaskStatus.PENDING),
        ("patch", EvalTaskStatus.PENDING),
        ("delete", EvalTaskStatus.PENDING),
        ("edit", EvalTaskStatus.PENDING),
        ("mark_deleted", EvalTaskStatus.PENDING),
        ("pause", EvalTaskStatus.RUNNING),
        ("resume", EvalTaskStatus.PAUSED),
        ("sampling_preview", EvalTaskStatus.PENDING),
    ],
)
def test_support_session_does_not_change_or_run_a_task(
    operation, task_status, support, notifying, project, custom_eval_config, workflow
):
    EvalTask.objects.filter(pk=notifying.pk).update(status=task_status)
    before = _stored_tasks()
    detail = f"{ROOT}{notifying.id}/"
    body = _task_body(project, custom_eval_config)
    requests = {
        "create": lambda: support.post(ROOT, body, format="json"),
        "put": lambda: support.put(detail, body, format="json"),
        "patch": lambda: support.patch(
            detail, {"webhook_url": NEW_HOOK}, format="json"
        ),
        "delete": lambda: support.delete(detail),
        "edit": lambda: support.patch(
            UPDATE, _edit_body(notifying, custom_eval_config), format="json"
        ),
        "mark_deleted": lambda: support.post(
            f"{ROOT}mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(notifying.id)]},
            format="json",
        ),
        "pause": lambda: support.post(
            f"{ROOT}pause_eval_task/?eval_task_id={notifying.id}", {}, format="json"
        ),
        "resume": lambda: support.post(
            f"{ROOT}unpause_eval_task/?eval_task_id={notifying.id}", {}, format="json"
        ),
        "sampling_preview": lambda: support.post(
            f"{ROOT}sampling_preview/", {}, format="json"
        ),
    }

    _assert_refused(requests[operation]())

    assert _stored_tasks() == before
    workflow.start.assert_not_called()
    workflow.pause.assert_not_called()


def test_support_session_reads_task_details_without_the_signing_key(support, notifying):
    shown = _details(support, notifying)

    assert shown["id"] == str(notifying.id)
    assert shown["webhook_configured"] is True
    assert shown["webhook_condition"] == notifying.webhook_condition
    assert shown["webhook_signing_secret"] is None


@pytest.mark.parametrize("path", ["", "{id}/"], ids=["list", "retrieve"])
def test_support_session_reads_tasks_without_webhook_credentials(
    path, support, notifying
):
    response = support.get(ROOT + path.format(id=notifying.id))

    assert response.status_code == status.HTTP_200_OK, response.content
    content = response.content.decode()
    assert str(notifying.id) in content
    assert "whsec_" not in content
    assert "saved-token" not in content


def test_own_access_reads_the_signing_key(own_client, notifying):
    shown = _details(own_client, notifying)

    assert shown["webhook_configured"] is True
    assert shown["webhook_signing_secret"].startswith("whsec_")


def test_own_access_edits_the_webhook(own_client, eval_task, custom_eval_config):
    response = own_client.patch(
        UPDATE, _edit_body(eval_task, custom_eval_config), format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    eval_task.refresh_from_db()
    assert eval_task.webhook_url == NEW_HOOK
    assert eval_task.webhook_condition == _condition(custom_eval_config)


def test_own_access_creates_a_task(own_client, project, custom_eval_config):
    response = own_client.post(
        ROOT, _task_body(project, custom_eval_config), format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    created = EvalTask.objects.get(id=response.json()["result"]["id"])
    assert created.webhook_url == NEW_HOOK
