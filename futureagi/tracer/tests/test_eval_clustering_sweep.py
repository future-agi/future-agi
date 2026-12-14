"""Tests for the periodic eval-clustering safety-net sweep and schedule."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from temporalio.common import WorkflowIDConflictPolicy

from model_hub.models.ai_model import AIModel
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.project import Project
from tracer.tasks.eval_clustering import (
    _SWEEP_LOOKBACK_HOURS,
    sweep_eval_clustering,
)


@pytest.fixture
def _clean_eval_tasks(db, monkeypatch):
    """Clear leftover EvalTask rows inside this test's transaction.

    Patch ``close_old_connections`` to a no-op so calling the activity body
    inline inside pytest-django's TestCase transaction does not close the
    test database connection mid-test.
    """
    monkeypatch.setattr(
        "tracer.tasks.eval_clustering.close_old_connections", lambda: None
    )
    EvalTask.all_objects.all().delete()


@pytest.fixture
def make_project(db, organization, workspace):
    def _make(name: str) -> Project:
        return Project.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="experiment",
            config=[],
        )

    return _make


@pytest.fixture
def make_eval_task(db):
    def _make(
        project: Project,
        *,
        name: str = "eval task",
        status: str = EvalTaskStatus.COMPLETED,
        run_type: str = RunType.HISTORICAL,
        updated_hours_ago: float | None = None,
        created_hours_ago: float | None = None,
        deleted: bool = False,
    ) -> EvalTask:
        task = EvalTask.objects.create(
            project=project,
            name=name,
            filters={},
            sampling_rate=100.0,
            spans_limit=100,
            run_type=run_type,
            status=status,
            row_type=RowType.SPANS,
            deleted=deleted,
        )
        updates = {}
        now = timezone.now()
        if updated_hours_ago is not None:
            updates["updated_at"] = now - timedelta(hours=updated_hours_ago)
        if created_hours_ago is not None:
            updates["created_at"] = now - timedelta(hours=created_hours_ago)
        if updates:
            EvalTask.all_objects.filter(pk=task.pk).update(**updates)
            task.refresh_from_db()
        return task

    return _make


def test_sweep_schedule_is_registered_on_tasks_s_queue_and_never_retried():
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import (
        _ACTIVITY_WRAPPERS,
        get_activity_by_name,
    )
    from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow
    from tfc.temporal.schedules.tracer import TRACER_SCHEDULES

    schedule = next(
        row for row in TRACER_SCHEDULES if row.schedule_id == "sweep-eval-clustering"
    )
    assert schedule.interval_seconds == 900
    assert schedule.queue == "tasks_s"
    assert schedule.activity_name == "sweep_eval_clustering"

    activities = registry.get_activities_for_queue(schedule.queue)
    wrapper = _ACTIVITY_WRAPPERS[sweep_eval_clustering.name]
    assert wrapper in activities
    assert TaskRunnerWorkflow in registry.get_workflows_for_queue(schedule.queue)
    assert get_activity_by_name(sweep_eval_clustering.name)["queue"] == schedule.queue
    assert sweep_eval_clustering._metadata["max_retries"] == 0
    assert _SWEEP_LOOKBACK_HOURS == 24


@pytest.mark.django_db
def test_sweep_dispatches_distinct_projects_via_coalescing_gate_not_inline(
    _clean_eval_tasks, make_project, make_eval_task
):
    proj_multi = make_project("multi-task-project")
    proj_single = make_project("single-task-project")
    proj_stale = make_project("stale-project")
    proj_deleted = make_project("deleted-project")

    # Multiple recent tasks with distinct created_at timestamps on the same
    # project must collapse to a single dispatch (EvalTask.Meta.ordering must
    # not defeat DISTINCT on project_id).
    make_eval_task(
        proj_multi,
        name="t1",
        status=EvalTaskStatus.COMPLETED,
        run_type=RunType.HISTORICAL,
        created_hours_ago=5,
        updated_hours_ago=1,
    )
    make_eval_task(
        proj_multi,
        name="t2",
        status=EvalTaskStatus.RUNNING,
        run_type=RunType.CONTINUOUS,
        created_hours_ago=3,
        updated_hours_ago=0.5,
    )
    make_eval_task(
        proj_multi,
        name="t3",
        status=EvalTaskStatus.FAILED,
        run_type=RunType.HISTORICAL,
        created_hours_ago=1,
        updated_hours_ago=0.2,
    )

    make_eval_task(
        proj_single,
        name="single",
        status=EvalTaskStatus.COMPLETED,
        updated_hours_ago=2,
    )
    make_eval_task(
        proj_stale,
        name="stale",
        status=EvalTaskStatus.COMPLETED,
        updated_hours_ago=48,
    )
    make_eval_task(
        proj_deleted,
        name="status-deleted",
        status=EvalTaskStatus.DELETED,
        updated_hours_ago=0.5,
    )
    make_eval_task(
        proj_deleted,
        name="soft-deleted",
        status=EvalTaskStatus.COMPLETED,
        updated_hours_ago=0.5,
        deleted=True,
    )

    dispatches: list[dict] = []

    def _capture_apply_async(**kwargs):
        dispatches.append(kwargs)

    with (
        patch(
            "tracer.tasks.eval_clustering.cluster_eval_results_task.apply_async",
            side_effect=_capture_apply_async,
        ),
        patch("tracer.utils.eval_clustering.cluster_eval_results") as inline_cluster,
    ):
        result = sweep_eval_clustering._original_func()

    inline_cluster.assert_not_called()
    assert result == {"projects": 2, "dispatched": 2, "failed": 0}
    assert len(dispatches) == 2

    expected = {
        str(proj_multi.id): {
            "args": (str(proj_multi.id),),
            "task_id": f"eval-cluster-{proj_multi.id}",
            "id_conflict_policy": WorkflowIDConflictPolicy.USE_EXISTING,
        },
        str(proj_single.id): {
            "args": (str(proj_single.id),),
            "task_id": f"eval-cluster-{proj_single.id}",
            "id_conflict_policy": WorkflowIDConflictPolicy.USE_EXISTING,
        },
    }
    dispatched_by_pid = {call["args"][0]: call for call in dispatches}
    assert dispatched_by_pid == expected


@pytest.mark.django_db
def test_sweep_continues_remaining_projects_when_one_dispatch_fails(
    _clean_eval_tasks, make_project, make_eval_task
):
    proj_a = make_project("project-a")
    proj_b = make_project("project-b")
    make_eval_task(proj_a, updated_hours_ago=1)
    make_eval_task(proj_b, updated_hours_ago=1)

    attempted: list[str] = []

    def _flaky_apply_async(**kwargs):
        pid = kwargs["args"][0]
        attempted.append(pid)
        if len(attempted) == 1:
            raise RuntimeError("temporal unavailable")

    with patch(
        "tracer.tasks.eval_clustering.cluster_eval_results_task.apply_async",
        side_effect=_flaky_apply_async,
    ):
        result = sweep_eval_clustering._original_func()

    assert set(attempted) == {str(proj_a.id), str(proj_b.id)}
    assert result == {"projects": 2, "dispatched": 1, "failed": 1}


@pytest.mark.django_db
def test_sweep_discovers_projects_from_eval_task_without_scanning_eval_logger(
    _clean_eval_tasks, make_project, make_eval_task
):
    proj = make_project("sql-scope-project")
    make_eval_task(proj, updated_hours_ago=1)

    with (
        patch("tracer.tasks.eval_clustering.cluster_eval_results_task.apply_async"),
        CaptureQueriesContext(connection) as queries,
    ):
        result = sweep_eval_clustering._original_func()

    assert result == {"projects": 1, "dispatched": 1, "failed": 0}
    sql_statements = [q["sql"].lower() for q in queries]
    assert any(
        "tracer_eval_task" in sql and "distinct" in sql for sql in sql_statements
    )
    assert all("eval_logger" not in sql for sql in sql_statements)


@pytest.mark.django_db
def test_sweep_respects_custom_lookback_hours(
    _clean_eval_tasks, make_project, make_eval_task
):
    proj_recent = make_project("recent-project")
    proj_older = make_project("older-project")
    make_eval_task(proj_recent, updated_hours_ago=1)
    make_eval_task(proj_older, updated_hours_ago=6)

    dispatched: list[str] = []

    with patch(
        "tracer.tasks.eval_clustering.cluster_eval_results_task.apply_async",
        side_effect=lambda **kw: dispatched.append(kw["args"][0]),
    ):
        result = sweep_eval_clustering._original_func(lookback_hours=2)

    assert dispatched == [str(proj_recent.id)]
    assert result == {"projects": 1, "dispatched": 1, "failed": 0}
