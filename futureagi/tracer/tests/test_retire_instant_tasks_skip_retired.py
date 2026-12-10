"""Retiring spans leaves already-retired instant evaluations alone."""

import uuid
from unittest import mock

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask
from tracer.services import analysis_retention as retention
from tracer.tests.test_analysis_retention import instant

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


def test_already_retired_task_is_not_retired_or_paused_again(observe_project):
    span_id = str(uuid.uuid4())
    task, _, _ = instant(observe_project, timezone.now(), unit="spans", row_id=span_id)
    # Keep the copied row so only the deleted flag tells the lookup to skip it.
    EvalTask._base_manager.filter(pk=task.pk).update(deleted=True)

    with (
        mock.patch.object(retention, "_retire_instant_task") as retire,
        mock.patch(
            "tracer.services.project_deletion._pause_eval_task_workflows"
        ) as pause,
    ):
        retention.retire_instant_tasks_for_spans(
            observe_project, [(span_id, uuid.uuid4())]
        )

    retire.assert_not_called()
    pause.assert_not_called()


def test_live_task_is_retired_once(observe_project):
    span_id = str(uuid.uuid4())
    task, _, _ = instant(observe_project, timezone.now(), unit="spans", row_id=span_id)

    with mock.patch.object(retention, "_retire_instant_task") as retire:
        retention.retire_instant_tasks_for_spans(
            observe_project, [(span_id, uuid.uuid4())]
        )

    retire.assert_called_once_with(
        task.pk, organization_id=observe_project.organization_id
    )
