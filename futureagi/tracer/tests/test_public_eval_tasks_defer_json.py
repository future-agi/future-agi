"""Tests that public eval-task endpoints defer unused large JSON columns."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.views import public_eval_tasks

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

UNSHOWN_COLUMNS = ("failed_spans", "evals_details", "filters")


def _eval_task_select_queries(captured) -> list[str]:
    table = EvalTask._meta.db_table
    marker = f'FROM "{table}"'
    return [
        entry["sql"]
        for entry in captured
        if entry["sql"].lstrip().upper().startswith("SELECT") and marker in entry["sql"]
    ]


def test_public_list_does_not_read_unshown_json(auth_client, project, eval_task):
    EvalTask.objects.filter(pk=eval_task.pk).update(
        failed_spans=[{"error": "x" * 2000} for _ in range(5)],
        evals_details=[{"name": "eval-1"}],
        filters={"status": "error"},
    )

    with CaptureQueriesContext(connection) as captured:
        resp = auth_client.get(
            f"/tracer/public/v1/projects/{project.id}/eval-tasks/",
        )

    assert resp.status_code == 200, resp.content
    rows = resp.json()["data"]
    assert len(rows) == 1
    assert rows[0]["id"] == str(eval_task.id)
    assert rows[0]["name"] == eval_task.name

    selects = _eval_task_select_queries(captured)
    assert selects, "Expected at least one SELECT from tracer_eval_task"
    for sql in selects:
        for col in UNSHOWN_COLUMNS:
            assert f'"{col}"' not in sql, f"Unexpected {col} in SQL: {sql}"


def test_public_detail_does_not_read_unshown_json(auth_client, project, eval_task):
    EvalTask.objects.filter(pk=eval_task.pk).update(
        failed_spans=[{"error": "y" * 2000} for _ in range(5)],
        evals_details=[{"name": "eval-2"}],
        filters={"status": "error"},
    )

    with CaptureQueriesContext(connection) as captured:
        resp = auth_client.get(
            f"/tracer/public/v1/projects/{project.id}/eval-tasks/{eval_task.id}/",
        )

    assert resp.status_code == 200, resp.content
    assert resp.json()["id"] == str(eval_task.id)

    selects = _eval_task_select_queries(captured)
    assert selects, "Expected at least one SELECT from tracer_eval_task"
    for sql in selects:
        for col in UNSHOWN_COLUMNS:
            assert f'"{col}"' not in sql, f"Unexpected {col} in SQL: {sql}"


def test_public_pause_keeps_concurrent_failed_spans(
    auth_client, project, eval_task, monkeypatch
):
    first_entry = {"span_id": "span-a", "error": "boom-a"}
    second_entry = {"span_id": "span-b", "error": "boom-b"}
    EvalTask.objects.filter(pk=eval_task.pk).update(
        status=EvalTaskStatus.RUNNING,
        failed_spans=[first_entry],
    )

    real_pause = public_eval_tasks.pause_eval_task

    def wrapped_pause(task, *args, **kwargs):
        EvalTask.objects.filter(pk=task.pk).update(
            failed_spans=[first_entry, second_entry]
        )
        return real_pause(task, *args, **kwargs)

    monkeypatch.setattr(public_eval_tasks, "pause_eval_task", wrapped_pause)
    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.signal_pause_eval_task_workflow",
        lambda _tid: None,
    )

    resp = auth_client.post(
        f"/tracer/public/v1/projects/{project.id}/eval-tasks/{eval_task.id}/pause/",
        {},
        format="json",
    )

    assert resp.status_code == 200, resp.content
    assert resp.json()["task"]["status"] == EvalTaskStatus.PAUSED
    eval_task.refresh_from_db()
    assert eval_task.failed_spans == [first_entry, second_entry]
