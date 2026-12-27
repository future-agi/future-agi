"""Instant eval retirement preserves an earlier cancel time on the run.

When a run already carries ``cancelled_at`` (for example after a user deleted
or cancelled the task), retiring that task keeps the original ``cancelled_at``
while still incrementing ``answers_version``. An uncancelled run still receives
a ``cancelled_at`` timestamp on retirement.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.services import analysis_retention as retention

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def no_workflow_pause(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows",
        lambda task_ids: None,
    )


def _instant_task(
    project,
    stamp,
    *,
    unit: str = "traces",
    row_id: str | None = None,
    trace_id: str | None = None,
    cancelled_at=None,
    answers_version: int = 0,
    deleted: bool = False,
):
    task = EvalTask.objects.create(
        project=project,
        name="Instant eval · question",
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        row_type=unit,
        status=EvalTaskStatus.DELETED if deleted else EvalTaskStatus.RUNNING,
    )
    if deleted:
        EvalTask._base_manager.filter(pk=task.pk).update(
            deleted=True,
            deleted_at=cancelled_at or stamp,
            status=EvalTaskStatus.DELETED,
        )
    run = InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization=project.organization,
        unit=unit,
        row_type=unit,
        rows_requested=1,
        population=1,
        questions=1,
        cancelled_at=cancelled_at,
        answers_version=answers_version,
    )
    row = InstantEvalRow.objects.create(
        task=task,
        row_id=row_id or str(uuid.uuid4()),
        unit=unit,
        time=stamp,
        source_created_at=stamp,
        trace_id=trace_id,
        excerpt="copied excerpt",
    )
    InstantEvalAnswer.objects.create(
        task=task,
        row=row,
        config_id=uuid.uuid4(),
        label="copied answer",
        time=stamp,
    )
    return task, run


def test_expire_retirement_keeps_earlier_cancel_time_and_bumps_answers_version(
    observe_project,
):
    now = timezone.now()
    cutoff = now - timedelta(days=30)
    earlier_cancel = now - timedelta(hours=2)
    task, run = _instant_task(
        observe_project,
        cutoff - timedelta(seconds=1),
        cancelled_at=earlier_cancel,
        answers_version=1,
    )

    result = retention.expire_analysis_data(
        organization_id=observe_project.organization_id,
        cutoff=cutoff,
    )

    assert result == {"instant_eval_runs": 1, "insight_runs": 0, "why_explanations": 0}
    run.refresh_from_db()
    assert run.cancelled_at == earlier_cancel
    assert run.answers_version == 2
    assert EvalTask._base_manager.get(pk=task.pk).deleted is True


def test_span_retirement_keeps_user_delete_cancel_time_and_bumps_answers_version(
    observe_project,
):
    now = timezone.now()
    trace_id = uuid.uuid4()
    earlier_cancel = now - timedelta(hours=3)
    task, run = _instant_task(
        observe_project,
        now - timedelta(days=1),
        unit="spans",
        row_id="span-1",
        trace_id=str(trace_id),
        cancelled_at=earlier_cancel,
        answers_version=1,
        deleted=False,
    )

    retention.retire_instant_tasks_for_spans(observe_project, [("span-1", trace_id)])

    run.refresh_from_db()
    assert run.cancelled_at == earlier_cancel
    assert run.answers_version == 2
    assert EvalTask._base_manager.get(pk=task.pk).deleted is True


def test_expire_retirement_sets_cancel_time_on_uncancelled_run(observe_project):
    before = timezone.now()
    cutoff = before - timedelta(days=30)
    task, run = _instant_task(observe_project, cutoff - timedelta(seconds=1))

    result = retention.expire_analysis_data(
        organization_id=observe_project.organization_id,
        cutoff=cutoff,
    )

    assert result == {"instant_eval_runs": 1, "insight_runs": 0, "why_explanations": 0}
    run.refresh_from_db()
    assert run.cancelled_at is not None
    assert run.cancelled_at >= before
    assert run.answers_version == 1
    assert EvalTask._base_manager.get(pk=task.pk).deleted is True


def test_retire_instant_task_keeps_deleted_tombstone_and_skips_pause_when_ended(
    observe_project, django_capture_on_commit_callbacks
):
    earlier = timezone.now() - timedelta(hours=4)
    task, run = _instant_task(
        observe_project,
        earlier,
        unit="spans",
        cancelled_at=earlier,
        answers_version=2,
        deleted=True,
    )
    before = EvalTask._base_manager.get(pk=task.pk)

    with mock.patch(
        "tracer.services.project_deletion._pause_eval_task_workflows"
    ) as pause:
        with django_capture_on_commit_callbacks(execute=True):
            retired = retention._retire_instant_task(
                task.pk, organization_id=observe_project.organization_id
            )

    assert retired == 1
    after = EvalTask._base_manager.get(pk=task.pk)
    assert after.deleted is True
    assert after.deleted_at == before.deleted_at
    assert after.updated_at == before.updated_at
    assert after.status == before.status
    run.refresh_from_db()
    assert run.cancelled_at == earlier
    assert run.answers_version == 3
    pause.assert_not_called()


def test_retire_instant_task_keeps_deleted_tombstone_but_pauses_live_run(
    observe_project, django_capture_on_commit_callbacks
):
    earlier = timezone.now() - timedelta(hours=4)
    task, run = _instant_task(
        observe_project,
        earlier,
        unit="spans",
        cancelled_at=None,
        answers_version=1,
        deleted=True,
    )
    before = EvalTask._base_manager.get(pk=task.pk)

    with mock.patch(
        "tracer.services.project_deletion._pause_eval_task_workflows"
    ) as pause:
        with django_capture_on_commit_callbacks(execute=True):
            retired = retention._retire_instant_task(
                task.pk, organization_id=observe_project.organization_id
            )

    assert retired == 1
    after = EvalTask._base_manager.get(pk=task.pk)
    assert after.deleted is True
    assert after.deleted_at == before.deleted_at
    assert after.updated_at == before.updated_at
    assert after.status == before.status
    run.refresh_from_db()
    assert run.cancelled_at is not None
    assert run.answers_version == 2
    pause.assert_called_once_with([str(task.pk)])
