"""An evaluation task's webhook URL is write-only on every read.

Slack, Discord and Teams incoming webhooks carry their token in the URL path,
and generic receivers often take ``?token=``. Reads report ``webhook_configured``
instead of the URL; writes keep accepting ``webhook_url``.
"""

from unittest.mock import patch

import pytest

from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.serializers.eval_task import EvalTaskSerializer

TOKEN = "tok-9f2c1e7a5b"
SECRET_URL = f"https://hooks.example.test/services/T01/B02/{TOKEN}?token={TOKEN}"


@pytest.fixture
def secret_task(project, custom_eval_config):
    task = EvalTask.objects.create(
        project=project,
        name="Secret webhook task",
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.PAUSED,
        webhook_url=SECRET_URL,
        webhook_condition={
            "eval_config_id": str(custom_eval_config.id),
            "operator": "gt",
            "value": 0.5,
        },
    )
    task.evals.add(custom_eval_config)
    return task


def _assert_hidden(response, task):
    assert response.status_code == 200, response.content[:500]
    body = response.content.decode()
    # The task is in the body, so an empty page cannot pass for a hidden URL.
    assert str(task.id) in body
    assert TOKEN not in body
    assert "hooks.example.test" not in body


def _edit(auth_client, task, **fields):
    with (
        patch("tracer.views.eval_task.start_eval_task_workflow_sync"),
        patch(
            "tracer.views.eval_task.transaction.on_commit",
            side_effect=lambda callback: callback(),
        ),
    ):
        return auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {"eval_task_id": str(task.id), "edit_type": "edit_rerun", **fields},
            format="json",
        )


@pytest.mark.django_db
def test_serializer_reports_presence_and_omits_url(secret_task):
    data = EvalTaskSerializer(secret_task).data
    assert "webhook_url" not in data
    assert data["webhook_configured"] is True
    assert data["webhook_condition"] == secret_task.webhook_condition
    secret_task.webhook_url = ""
    assert EvalTaskSerializer(secret_task).data["webhook_configured"] is False


@pytest.mark.django_db
def test_detail_read_omits_stored_url(secret_task, auth_client):
    response = auth_client.get(
        "/tracer/eval-task/get_eval_details/", {"eval_id": str(secret_task.id)}
    )
    _assert_hidden(response, secret_task)
    result = response.data["result"]
    assert "webhook_url" not in result
    assert result["webhook_configured"] is True
    assert result["webhook_condition"] == secret_task.webhook_condition


@pytest.mark.django_db
def test_detail_read_reports_unset_webhook(secret_task, auth_client):
    secret_task.webhook_url = ""
    secret_task.webhook_condition = None
    secret_task.save(update_fields=["webhook_url", "webhook_condition"])
    response = auth_client.get(
        "/tracer/eval-task/get_eval_details/", {"eval_id": str(secret_task.id)}
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["webhook_configured"] is False


@pytest.mark.django_db
def test_list_and_retrieve_omit_stored_url(secret_task, auth_client, project):
    listed = auth_client.get("/tracer/eval-task/", {"project_id": str(project.id)})
    _assert_hidden(listed, secret_task)
    retrieved = auth_client.get(f"/tracer/eval-task/{secret_task.id}/")
    _assert_hidden(retrieved, secret_task)
    assert "webhook_url" not in retrieved.data
    assert retrieved.data["webhook_configured"] is True


@pytest.mark.django_db
def test_edit_without_url_keeps_stored_url(secret_task, auth_client):
    rule = {**secret_task.webhook_condition, "operator": "lt", "value": 0.2}
    response = _edit(auth_client, secret_task, webhook_condition=rule)
    assert response.status_code == 200, response.data
    assert TOKEN not in response.content.decode()
    secret_task.refresh_from_db()
    assert secret_task.webhook_url == SECRET_URL
    assert secret_task.webhook_condition == rule


@pytest.mark.django_db
def test_detail_patch_without_url_keeps_stored_url(secret_task, auth_client):
    response = auth_client.patch(
        f"/tracer/eval-task/{secret_task.id}/", {"name": "Renamed"}, format="json"
    )
    _assert_hidden(response, secret_task)
    assert response.data["webhook_configured"] is True
    secret_task.refresh_from_db()
    assert secret_task.name == "Renamed"
    assert secret_task.webhook_url == SECRET_URL


@pytest.mark.django_db
def test_edit_with_empty_url_clears_webhook(secret_task, auth_client):
    response = _edit(auth_client, secret_task, webhook_url="", webhook_condition=None)
    assert response.status_code == 200, response.data
    secret_task.refresh_from_db()
    assert secret_task.webhook_url == ""
    assert secret_task.webhook_condition is None
    details = auth_client.get(
        "/tracer/eval-task/get_eval_details/", {"eval_id": str(secret_task.id)}
    )
    assert details.data["result"]["webhook_configured"] is False


@pytest.mark.django_db
def test_edit_with_new_url_replaces_it_without_echo(secret_task, auth_client):
    new_url = "https://hooks.example.test/receivers/next?token=tok-next-1c2d"
    response = _edit(
        auth_client,
        secret_task,
        webhook_url=new_url,
        webhook_condition=secret_task.webhook_condition,
    )
    assert response.status_code == 200, response.data
    assert "tok-next-1c2d" not in response.content.decode()
    secret_task.refresh_from_db()
    assert secret_task.webhook_url == new_url
