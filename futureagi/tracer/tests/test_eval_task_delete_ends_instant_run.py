"""Deleting an eval task ends its Instant eval run.

A single delete and the bulk delete from the task list both mark the run
cancelled and make its cached answers stale. A run still pending or running
has its workflow told to pause, and only once the deletion commits.
"""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.instant_eval import InstantEvalRun

pytestmark = [pytest.mark.integration, pytest.mark.api]

BULK_DELETE = "/tracer/eval-task/mark_eval_tasks_deleted/"


@pytest.fixture
def paused(monkeypatch):
    """The task ids each workflow pause was sent for, in call order."""
    calls = []
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows",
        lambda task_ids: calls.append(list(task_ids)),
    )
    return calls


def _instant_task(project, task_status):
    task = EvalTask.objects.create(project=project, name="Ask run", status=task_status)
    run = InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization=project.organization,
        unit="sessions",
        row_type="sessions",
    )
    return task, run


def test_single_delete_ends_a_running_instant_run(
    auth_client, project, paused, django_capture_on_commit_callbacks
):
    task, run = _instant_task(project, EvalTaskStatus.RUNNING)

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.delete(f"/tracer/eval-task/{task.id}/")
        # Nothing is signalled before the deletion commits.
        assert paused == []

    assert response.status_code == status.HTTP_204_NO_CONTENT
    run.refresh_from_db()
    assert run.cancelled_at is not None
    assert run.answers_version == 1
    assert paused == [[str(task.id)]]


def test_bulk_delete_ends_each_instant_run(
    auth_client, project, paused, django_capture_on_commit_callbacks
):
    pending, pending_run = _instant_task(project, EvalTaskStatus.PENDING)
    finished, finished_run = _instant_task(project, EvalTaskStatus.COMPLETED)

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            BULK_DELETE,
            {"eval_task_ids": [str(pending.id), str(finished.id)]},
            format="json",
        )
        assert paused == []

    assert response.status_code == status.HTTP_200_OK
    for run in (pending_run, finished_run):
        run.refresh_from_db()
        assert run.cancelled_at is not None
        assert run.answers_version == 1
    # A finished run has no workflow left reading; only the pending one pauses.
    assert paused == [[str(pending.id)]]


def test_delete_keeps_an_earlier_cancel_time(
    auth_client, project, paused, django_capture_on_commit_callbacks
):
    task, run = _instant_task(project, EvalTaskStatus.PAUSED)
    cancelled_at = timezone.now() - timedelta(hours=1)
    InstantEvalRun.objects.filter(pk=run.pk).update(cancelled_at=cancelled_at)

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            BULK_DELETE, {"eval_task_ids": [str(task.id)]}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK
    run.refresh_from_db()
    assert run.cancelled_at == cancelled_at
    assert run.answers_version == 1
    # The cancel already paused its workflow.
    assert paused == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete", ["single", "bulk"])
def test_the_pause_runs_after_the_whole_deletion_commits(
    auth_client, project, monkeypatch, delete
):
    seen = []

    def pause(task_ids):
        tasks = EvalTask._base_manager.filter(pk__in=task_ids)
        seen.extend(tasks.values_list("deleted", flat=True))

    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", pause
    )
    task, _ = _instant_task(project, EvalTaskStatus.PENDING)

    if delete == "single":
        response = auth_client.delete(f"/tracer/eval-task/{task.id}/")
    else:
        response = auth_client.post(
            BULK_DELETE, {"eval_task_ids": [str(task.id)]}, format="json"
        )

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT)
    # Real commits here: a pause sent before the task row changed would see it live.
    assert seen == [True]


def test_delete_without_an_instant_run_pauses_nothing(
    auth_client, eval_task, paused, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.delete(f"/tracer/eval-task/{eval_task.id}/")

    assert response.status_code == status.HTTP_204_NO_CONTENT
    eval_task.refresh_from_db()
    assert eval_task.deleted is True
    assert paused == []
