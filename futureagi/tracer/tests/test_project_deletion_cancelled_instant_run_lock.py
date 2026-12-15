"""Deleting a project row-locks every Instant eval run, including one the user
already cancelled, before its task is marked deleted. An answer copy holds that
lock, so it either finishes first or is refused after the deletion."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import DatabaseError, connection, connections, transaction

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.project import Project
from tracer.services import instant_eval_answers, project_deletion
from tracer.tests.test_project_deletion_instant_insights import _instant_run


def _try_lock_run(run_id) -> bool:
    """True when another connection could lock the run right now."""
    try:
        with transaction.atomic():
            list(
                InstantEvalRun.objects.select_for_update(nowait=True, of=("self",))
                .filter(pk=run_id)
                .values_list("pk", flat=True)
            )
        return True
    except DatabaseError:
        return False
    finally:
        connections["default"].close()


@pytest.mark.django_db(transaction=True)
def test_cancelled_run_is_locked_before_its_task_is_marked_deleted(
    observe_project, monkeypatch
):
    monkeypatch.setattr(
        project_deletion, "_pause_eval_task_workflows", lambda ids: None
    )
    monkeypatch.setattr(
        project_deletion, "publish_project_invalidation", lambda ids, **_kw: None
    )
    task, cancelled = _instant_run(
        observe_project, status=EvalTaskStatus.COMPLETED, cancelled=True
    )
    cancelled_at = cancelled.cancelled_at
    task_table = connection.ops.quote_name(EvalTask._meta.db_table)
    probed = []

    def probe(execute, sql, params, many, context):
        if not probed and sql.startswith(f"UPDATE {task_table} SET"):
            # A second connection stands in for an answer copy in flight.
            with ThreadPoolExecutor(max_workers=1) as pool:
                probed.append(pool.submit(_try_lock_run, cancelled.pk).result(5))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(probe):
        project_deletion.soft_delete_projects(
            Project._base_manager.filter(pk=observe_project.id), "observe"
        )

    # The copy could not take the run lock while the task was being marked
    # deleted.
    assert probed == [False]
    cancelled.refresh_from_db()
    assert cancelled.cancelled_at == cancelled_at
    assert EvalTask.all_objects.get(id=task.id).deleted is True
    # After the deletion commits, the lock is free and the copy is refused.
    assert _try_lock_run(cancelled.pk) is True
    with transaction.atomic():
        assert instant_eval_answers._lock_retained_run(task.id) is False
