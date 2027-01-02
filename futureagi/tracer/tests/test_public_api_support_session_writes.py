"""Public Observe writes reject support sessions while reads stay available."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.eval_task import EvalTask, EvalTaskStatus

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _support_client(user, workspace):
    access = start_sos_session(user, source="public-observe-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="Public Observe write key",
        organization=user.organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _monitor_url(project, monitor, action):
    return f"/tracer/public/v1/projects/{project.id}/monitors/{monitor.id}/{action}/"


def _monitor_detail_url(project, monitor):
    return f"/tracer/public/v1/projects/{project.id}/monitors/{monitor.id}/"


def _task_url(project, task=None, action=None):
    path = f"/tracer/public/v1/projects/{project.id}/eval-tasks/"
    if task is None:
        return path
    if action is None:
        return f"{path}{task}/"
    return f"{path}{task}/{action}/"


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def test_support_session_cannot_change_public_monitor_or_eval_task(
    user,
    workspace,
    observe_project,
    user_alert_monitor,
    project,
    eval_task,
    custom_eval_config,
):
    client = _support_client(user, workspace)
    user_alert_monitor.is_mute = True
    user_alert_monitor.save(update_fields=["is_mute"])
    task_count = EvalTask.objects.filter(project=project).count()

    _assert_refused(
        client.post(_monitor_url(observe_project, user_alert_monitor, "mute"))
    )
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is True

    _assert_refused(
        client.post(_monitor_url(observe_project, user_alert_monitor, "unmute"))
    )
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is True

    response = client.post(
        _task_url(project),
        {
            "name": "Support-created task",
            "eval_config_ids": [str(custom_eval_config.id)],
            "sampling_rate": 1,
            "run_type": "continuous",
        },
        format="json",
    )
    _assert_refused(response)
    assert EvalTask.objects.filter(project=project).count() == task_count

    EvalTask.objects.filter(pk=eval_task.pk).update(status=EvalTaskStatus.RUNNING)
    _assert_refused(
        client.post(_task_url(project, eval_task.id, "pause"), {}, format="json")
    )
    eval_task.refresh_from_db()
    assert eval_task.status == EvalTaskStatus.RUNNING

    EvalTask.objects.filter(pk=eval_task.pk).update(status=EvalTaskStatus.PAUSED)
    _assert_refused(
        client.post(_task_url(project, eval_task.id, "resume"), {}, format="json")
    )
    eval_task.refresh_from_db()
    assert eval_task.status == EvalTaskStatus.PAUSED


def test_support_session_can_read_public_monitors_and_eval_tasks(
    user,
    workspace,
    observe_project,
    user_alert_monitor,
    project,
    eval_task,
):
    client = _support_client(user, workspace)

    monitor_list = client.get(
        f"/tracer/public/v1/projects/{observe_project.id}/monitors/"
    )
    monitor_detail = client.get(
        _monitor_detail_url(observe_project, user_alert_monitor)
    )
    task_list = client.get(_task_url(project))
    task_detail = client.get(_task_url(project, eval_task.id))

    for response in (monitor_list, monitor_detail, task_list, task_detail):
        assert response.status_code == status.HTTP_200_OK, response.content


def test_member_session_and_api_key_can_still_write_public_monitors(
    user,
    workspace,
    observe_project,
    user_alert_monitor,
):
    member = sign_in(user, workspace=workspace)
    mute_response = member.post(
        _monitor_url(observe_project, user_alert_monitor, "mute")
    )
    assert mute_response.status_code == status.HTTP_200_OK, mute_response.content
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is True

    unmute_response = _api_key_client(user, workspace).post(
        _monitor_url(observe_project, user_alert_monitor, "unmute")
    )
    assert unmute_response.status_code == status.HTTP_200_OK, unmute_response.content
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is False


def test_member_session_and_api_key_can_write_public_eval_tasks(
    user,
    workspace,
    project,
    custom_eval_config,
):
    member = sign_in(user, workspace=workspace)
    api_key = _api_key_client(user, workspace)
    body = {
        "eval_config_ids": [str(custom_eval_config.id)],
        "sampling_rate": 1,
        "run_type": "continuous",
    }

    member_create = member.post(
        _task_url(project), {**body, "name": "Member-created task"}, format="json"
    )
    assert member_create.status_code == status.HTTP_201_CREATED, member_create.content
    member_task_id = member_create.json()["id"]

    api_key_create = api_key.post(
        _task_url(project), {**body, "name": "API-key-created task"}, format="json"
    )
    assert api_key_create.status_code == status.HTTP_201_CREATED, api_key_create.content
    api_key_task_id = api_key_create.json()["id"]

    EvalTask.objects.filter(pk__in=[member_task_id, api_key_task_id]).update(
        status=EvalTaskStatus.RUNNING
    )
    member_pause = member.post(
        _task_url(project, api_key_task_id, "pause"), {}, format="json"
    )
    assert member_pause.status_code == status.HTTP_200_OK, member_pause.content
    api_key_pause = api_key.post(
        _task_url(project, member_task_id, "pause"), {}, format="json"
    )
    assert api_key_pause.status_code == status.HTTP_200_OK, api_key_pause.content

    EvalTask.objects.filter(pk__in=[member_task_id, api_key_task_id]).update(
        status=EvalTaskStatus.PAUSED
    )
    member_resume = member.post(
        _task_url(project, api_key_task_id, "resume"), {}, format="json"
    )
    assert member_resume.status_code == status.HTTP_200_OK, member_resume.content
    api_key_resume = api_key.post(
        _task_url(project, member_task_id, "resume"), {}, format="json"
    )
    assert api_key_resume.status_code == status.HTTP_200_OK, api_key_resume.content

    assert EvalTask.objects.get(pk=member_task_id).status == EvalTaskStatus.PENDING
    assert EvalTask.objects.get(pk=api_key_task_id).status == EvalTaskStatus.PENDING
