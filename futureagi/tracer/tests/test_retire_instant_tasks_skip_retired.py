"""Retiring spans removes copied content, even from user-deleted tasks, and pauses
any task whose run is still live."""

import uuid
from unittest import mock

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.services import analysis_retention as retention
from tracer.tests.test_analysis_retention import instant

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

PAUSE = "tracer.services.project_deletion._pause_eval_task_workflows"


def _deleted(task, run, *, run_ended):
    """A task a user deleted. Deleting a task now also ends its run; one deleted
    before that keeps a live run."""
    if run_ended:
        InstantEvalRun.objects.filter(pk=run.pk).update(cancelled_at=timezone.now())
    EvalTask._base_manager.filter(pk=task.pk).update(deleted=True)
    return EvalTask._base_manager.get(pk=task.pk)


def test_deleted_task_loses_copied_rows_but_is_not_updated_or_paused(
    observe_project, django_capture_on_commit_callbacks
):
    span_id = str(uuid.uuid4())
    task, run, _ = instant(
        observe_project, timezone.now(), unit="spans", row_id=span_id
    )
    before = _deleted(task, run, run_ended=True)

    with mock.patch(PAUSE) as pause:
        with django_capture_on_commit_callbacks(execute=True):
            retention.retire_instant_tasks_for_spans(
                observe_project, [(span_id, uuid.uuid4())]
            )

    assert not InstantEvalRow.objects.filter(task_id=task.pk).exists()
    assert not InstantEvalAnswer.objects.filter(task_id=task.pk).exists()
    after = EvalTask._base_manager.get(pk=task.pk)
    assert after.deleted_at == before.deleted_at
    assert after.updated_at == before.updated_at
    assert after.status == before.status
    pause.assert_not_called()


def test_deleted_task_with_a_live_run_loses_copied_rows_and_is_paused(
    observe_project, django_capture_on_commit_callbacks
):
    span_id = str(uuid.uuid4())
    task, run, _ = instant(
        observe_project, timezone.now(), unit="spans", row_id=span_id
    )
    before = _deleted(task, run, run_ended=False)

    with mock.patch(PAUSE) as pause:
        with django_capture_on_commit_callbacks(execute=True):
            retention.retire_instant_tasks_for_spans(
                observe_project, [(span_id, uuid.uuid4())]
            )

    assert not InstantEvalRow.objects.filter(task_id=task.pk).exists()
    assert not InstantEvalAnswer.objects.filter(task_id=task.pk).exists()
    after = EvalTask._base_manager.get(pk=task.pk)
    assert after.deleted_at == before.deleted_at
    assert after.updated_at == before.updated_at
    assert after.status == before.status
    pause.assert_called_once_with([str(task.pk)])


def test_live_task_is_retired_and_paused(
    observe_project, django_capture_on_commit_callbacks
):
    span_id = str(uuid.uuid4())
    task, _, _ = instant(observe_project, timezone.now(), unit="spans", row_id=span_id)

    with mock.patch(PAUSE) as pause:
        with django_capture_on_commit_callbacks(execute=True):
            retention.retire_instant_tasks_for_spans(
                observe_project, [(span_id, uuid.uuid4())]
            )

    assert not InstantEvalRow.objects.filter(task_id=task.pk).exists()
    assert not InstantEvalAnswer.objects.filter(task_id=task.pk).exists()
    assert EvalTask._base_manager.get(pk=task.pk).deleted is True
    pause.assert_called_once_with([str(task.pk)])
