"""Unit tests verifying AuditLog entries on eval-task sampling config changes."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from tracer.models.eval_task import EvalTask
from tracer.models.project import Project
from tracer.views.eval_task import EvalTaskViewSet

pytestmark = pytest.mark.django_db


def _make_task(
    organization, workspace, user, *, sampling_rate=0.5, sampling_policy=None
):
    project = Project.objects.create(
        name="Sampling Audit Project",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    return EvalTask.objects.create(
        name="Sampling Audit Task",
        project=project,
        sampling_rate=sampling_rate,
        sampling_policy=sampling_policy,
    )


def test_eval_task_sampling_update_records_audit_log(organization, workspace, user):
    task = _make_task(organization, workspace, user, sampling_rate=0.25)
    view = EvalTaskViewSet()
    view.request = SimpleNamespace(user=user)

    task.sampling_rate = 0.75
    task.save(update_fields=["sampling_rate"])
    view._record_sampling_audit(task, 0.25, None)

    logs = list(
        AuditLog.objects.filter(
            organization=organization,
            action=AuditAction.EVAL_TASK_SAMPLING_UPDATED,
            target_id=task.id,
        )
    )
    assert len(logs) == 1
    entry = logs[0]
    assert entry.actor_id == user.id
    assert entry.scope == AuditScope.WORKSPACE
    assert entry.metadata["task_id"] == str(task.id)
    assert entry.metadata["old_sampling_rate"] == 0.25
    assert entry.metadata["new_sampling_rate"] == 0.75
    assert entry.metadata["old_sampling_policy"] is None
    assert entry.metadata["new_sampling_policy"] is None


def test_eval_task_unchanged_sampling_does_not_write_audit_log(
    organization, workspace, user
):
    task = _make_task(organization, workspace, user, sampling_rate=0.5)
    view = EvalTaskViewSet()
    view.request = SimpleNamespace(user=user)

    view._record_sampling_audit(task, 0.5, None)

    assert not AuditLog.objects.filter(
        organization=organization,
        action=AuditAction.EVAL_TASK_SAMPLING_UPDATED,
        target_id=task.id,
    ).exists()


def test_eval_task_sampling_policy_change_records_audit_log(
    organization, workspace, user
):
    old_policy = {"mode": "percentage", "percentage": 10}
    new_policy = {"mode": "percentage", "percentage": 50}
    task = _make_task(
        organization, workspace, user, sampling_rate=0.1, sampling_policy=old_policy
    )
    view = EvalTaskViewSet()
    view.request = SimpleNamespace(user=user)

    task.sampling_policy = new_policy
    task.save(update_fields=["sampling_policy"])
    view._record_sampling_audit(task, 0.1, old_policy)

    entry = AuditLog.objects.get(
        organization=organization,
        action=AuditAction.EVAL_TASK_SAMPLING_UPDATED,
        target_id=task.id,
    )
    assert entry.actor_id == user.id
    assert entry.metadata["old_sampling_policy"] == old_policy
    assert entry.metadata["new_sampling_policy"] == new_policy
    assert entry.created_at is not None


def test_error_analysis_sampling_rate_update_records_audit_log(
    organization, workspace, user, monkeypatch
):
    from tracer.views import error_analysis

    project = Project.objects.create(
        name="Error Task Audit Project",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    fake_task = MagicMock()
    fake_task.id = project.id
    fake_task.sampling_rate = 0.2
    fake_task.status = "waiting"

    view = error_analysis.TraceErrorTaskUpdateView()
    view.db = MagicMock()
    view.db.get_or_create_task_for_project.return_value = (fake_task, False)

    qs = MagicMock()
    qs.get.return_value = project
    monkeypatch.setattr(error_analysis, "projects_for_config_request", lambda _req: qs)

    request = SimpleNamespace(
        user=user,
        validated_data={"sampling_rate": 0.6, "status": "waiting"},
    )
    response = view.post.__wrapped__(view, request, project_id=project.id)
    assert response.status_code == 200

    entry = AuditLog.objects.get(
        organization=organization,
        action=AuditAction.EVAL_TASK_SAMPLING_UPDATED,
        target_id=fake_task.id,
    )
    assert entry.actor_id == user.id
    assert entry.metadata["old_sampling_rate"] == 0.2
    assert entry.metadata["new_sampling_rate"] == 0.6
