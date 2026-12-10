"""Window backfill for continuous eval tasks: candidates are mocked, since
ClickHouse is not available here; the database rules run for real."""

from __future__ import annotations

import io
import uuid
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

import tracer.services.eval_tasks.entries as entries_module
from tracer.management.commands import backfill_continuous_eval_window as command
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.selectors.eval_tasks.row_resolver import ResolvedRowSet
from tracer.services.eval_tasks.config_hash import resolved_config_hash

COMMAND = "backfill_continuous_eval_window"


class _FakeReader:
    def list_by_ids(self, ids, *, project_id, columns):
        return [{"id": span_id, "trace_id": str(uuid.uuid4())} for span_id in ids]

    def close(self):
        pass


class _Env:
    """A clock, a window inside the task's history, and the stubbed resolver."""

    def __init__(self, monkeypatch):
        self.now = timezone.now().replace(microsecond=0)
        self.start = self.now - timedelta(hours=3)
        self.end = self.now - timedelta(hours=2)
        self.cursor = self.now - timedelta(minutes=10)
        self.matched: dict[str, list[str]] = {}
        self.resolver_calls: list[dict] = []
        self.materialized: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(command, "resolve_desired_rows", self._resolve)
        monkeypatch.setattr(entries_module, "get_reader", lambda: _FakeReader())
        real = command.materialize_pending

        def spy(task, ids, **kwargs):
            self.materialized.append((str(task.id), sorted(ids)))
            return real(task, ids, **kwargs)

        monkeypatch.setattr(command, "materialize_pending", spy)

    def _resolve(self, task, *, ceiling=None):
        self.resolver_calls.append(
            {"task": task, "cursor": task.continuous_cursor, "ceiling": ceiling}
        )
        ids = tuple(self.matched.get(str(task.id), ()))
        return ResolvedRowSet(
            candidate_ids=ids,
            matched_ids=ids,
            full_state=False,
            covered_through=ceiling,
        )

    @property
    def window(self) -> str:
        return f"{self.start.isoformat()}/{self.end.isoformat()}"

    def task(self, project, config, **overrides) -> EvalTask:
        fields = {
            "project": project,
            "name": "window-backfill",
            "run_type": RunType.CONTINUOUS,
            "status": EvalTaskStatus.RUNNING,
            "row_type": RowType.SPANS,
            "start_time": self.now - timedelta(days=10),
            "continuous_cursor": self.cursor,
        }
        fields.update(overrides)
        task = EvalTask.objects.create(**fields)
        task.evals.add(config)
        return task

    def run(self, tasks, *extra, window=None) -> str:
        args = []
        for task in tasks:
            args += ["--task", str(task.id)]
        args += ["--window", window or self.window, *extra]
        out = io.StringIO()
        call_command(COMMAND, *args, stdout=out)
        return out.getvalue()


@pytest.fixture
def env(monkeypatch):
    return _Env(monkeypatch)


def _entry(task, config, span_id, *, deleted=False, status=EvalEntryStatus.COMPLETED):
    return EvalLogger.objects.create(
        trace_id=str(uuid.uuid4()),
        observation_span_id=span_id,
        target_type=EvalTargetType.SPAN,
        eval_task_id=str(task.id),
        custom_eval_config=config,
        status=status,
        config_hash=resolved_config_hash(config),
        deleted=deleted,
    )


def _rows(task):
    return EvalLogger.all_objects.filter(eval_task_id=str(task.id))


@pytest.mark.django_db
def test_dry_run_writes_nothing(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a", "span-b"]

    output = env.run([task])

    assert "to_create=2" in output
    assert "dry run" in output
    assert env.materialized == []
    assert _rows(task).count() == 0


@pytest.mark.django_db
def test_apply_creates_pending_rows_only_for_spans_without_any_row(
    env, project, custom_eval_config
):
    task = env.task(project, custom_eval_config)
    _entry(task, custom_eval_config, "span-live")
    _entry(task, custom_eval_config, "span-removed", deleted=True)
    _entry(
        task,
        custom_eval_config,
        "span-errored",
        status=EvalEntryStatus.ERRORED,
    )
    env.matched[str(task.id)] = [
        "span-new-1",
        "span-new-2",
        "span-live",
        "span-removed",
        "span-errored",
    ]

    output = env.run([task], "--apply")

    assert "matched=5 already=3 to_create=2" in output
    assert env.materialized == [(str(task.id), ["span-new-1", "span-new-2"])]
    created = _rows(task).filter(status=EvalEntryStatus.PENDING)
    assert sorted(created.values_list("observation_span_id", flat=True)) == [
        "span-new-1",
        "span-new-2",
    ]
    # A soft-deleted result is not recreated.
    removed = _rows(task).filter(observation_span_id="span-removed")
    assert removed.count() == 1 and removed.get().deleted is True
    assert _rows(task).filter(observation_span_id="span-live").count() == 1


@pytest.mark.django_db
def test_a_span_in_two_windows_is_created_once(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a", "span-b"]
    other = f"{(env.start - timedelta(hours=1)).isoformat()}/{env.end.isoformat()}"
    out = io.StringIO()

    call_command(
        COMMAND,
        "--task",
        str(task.id),
        "--window",
        env.window,
        "--window",
        other,
        "--apply",
        stdout=out,
    )

    assert "total to_create=2" in out.getvalue()
    assert _rows(task).count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize("extra", [(), ("--apply",)])
def test_stored_task_is_never_saved_and_resolver_sees_window_bounds(
    env, project, custom_eval_config, monkeypatch, extra
):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]
    before = EvalTask.objects.get(id=task.id)

    def refuse_save(self, *args, **kwargs):
        raise AssertionError("the command must not save a task")

    monkeypatch.setattr(EvalTask, "save", refuse_save)

    env.run([task], *extra)

    [call] = env.resolver_calls
    assert call["cursor"] == env.start
    assert call["ceiling"] == env.end
    after = EvalTask.objects.get(id=task.id)
    assert after.continuous_cursor == env.cursor == before.continuous_cursor
    assert after.last_run is None
    assert after.updated_at == before.updated_at
    assert after.status == before.status
    assert after.filters == before.filters


@pytest.mark.django_db
def test_task_paused_between_plan_and_apply_is_refused_with_no_writes(
    env, project, custom_eval_config, monkeypatch
):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]
    real_lock = command._lock_task

    def change_then_lock(task_id):
        EvalTask.objects.filter(id=task_id).update(status=EvalTaskStatus.PAUSED)
        return real_lock(task_id)

    monkeypatch.setattr(command, "_lock_task", change_then_lock)

    with pytest.raises(CommandError, match="refused at apply"):
        env.run([task], "--apply")

    assert env.materialized == []
    assert _rows(task).count() == 0


@pytest.mark.django_db
def test_task_selection_changed_between_plan_and_apply_is_refused(
    env, project, custom_eval_config, monkeypatch
):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]
    real_lock = command._lock_task

    def change_then_lock(task_id):
        EvalTask.objects.filter(id=task_id).update(filters={"changed": True})
        return real_lock(task_id)

    monkeypatch.setattr(command, "_lock_task", change_then_lock)

    out = io.StringIO()
    with pytest.raises(CommandError, match="refused at apply"):
        call_command(
            COMMAND,
            "--task",
            str(task.id),
            "--window",
            env.window,
            "--apply",
            stdout=out,
        )

    assert "changed after the plan" in out.getvalue()
    assert env.materialized == []
    assert _rows(task).count() == 0


@pytest.mark.django_db
def test_failure_on_a_later_task_stops_and_keeps_earlier_commits(
    env, project, custom_eval_config, monkeypatch
):
    first = env.task(project, custom_eval_config)
    second = env.task(project, custom_eval_config)
    env.matched[str(first.id)] = ["span-a"]
    env.matched[str(second.id)] = ["span-b"]
    real = command.materialize_pending

    def fail_on_second(task, ids, **kwargs):
        if str(task.id) == str(second.id):
            raise RuntimeError("synthetic failure")
        return real(task, ids, **kwargs)

    monkeypatch.setattr(command, "materialize_pending", fail_on_second)

    with pytest.raises(CommandError, match="failed while applying") as raised:
        env.run([first, second], "--apply")

    assert str(first.id)[:8] in str(raised.value)
    assert _rows(first).count() == 1
    assert _rows(second).count() == 0


@pytest.mark.django_db
def test_repeated_task_ids_are_deduplicated_after_normalizing(
    env, project, custom_eval_config
):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]
    out = io.StringIO()

    call_command(
        COMMAND,
        "--task",
        str(task.id),
        "--task",
        str(task.id).upper(),
        "--task",
        str(task.id).replace("-", ""),
        "--window",
        env.window,
        "--apply",
        stdout=out,
    )

    assert "total to_create=1" in out.getvalue()
    assert len(env.resolver_calls) == 1
    assert _rows(task).count() == 1


@pytest.mark.django_db
def test_cursor_is_unchanged_after_apply(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a", "span-b"]

    output = env.run([task], "--apply")

    fresh = EvalTask.objects.get(id=task.id)
    assert fresh.continuous_cursor == env.cursor
    assert fresh.last_run is None
    assert "continuous_cursor unchanged" in output
    assert "pending=2" in output


@pytest.mark.django_db
def test_cap_is_summed_over_tasks_and_aborts_before_any_write(
    env, project, custom_eval_config
):
    first = env.task(project, custom_eval_config)
    second = env.task(project, custom_eval_config)
    env.matched[str(first.id)] = ["span-a", "span-b"]
    env.matched[str(second.id)] = ["span-c", "span-d"]

    with pytest.raises(CommandError, match="exceeds --max-spans 3"):
        env.run([first, second], "--apply", "--max-spans", "3")

    assert env.materialized == []
    assert _rows(first).count() == 0 and _rows(second).count() == 0


@pytest.mark.django_db
def test_total_equal_to_the_cap_is_applied(env, project, custom_eval_config):
    first = env.task(project, custom_eval_config)
    second = env.task(project, custom_eval_config)
    env.matched[str(first.id)] = ["span-a", "span-b"]
    env.matched[str(second.id)] = ["span-c", "span-d"]

    env.run([first, second], "--apply", "--max-spans", "4")

    assert _rows(first).count() == 2 and _rows(second).count() == 2


@pytest.mark.django_db
def test_default_cap_is_100(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = [f"span-{n}" for n in range(101)]

    with pytest.raises(CommandError, match="exceeds --max-spans 100"):
        env.run([task], "--apply")

    assert _rows(task).count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("value", ["501", "0", "-1"])
def test_max_spans_outside_one_to_500_is_refused(
    env, project, custom_eval_config, value
):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]

    with pytest.raises(CommandError, match="--max-spans must be between 1 and 500"):
        env.run([task], "--apply", "--max-spans", value)

    assert _rows(task).count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"sampling_policy": {"mode": "closed"}}, "sampling policy"),
        ({"run_type": RunType.HISTORICAL}, "run type is not continuous"),
        ({"status": EvalTaskStatus.PAUSED}, "status is not running"),
        ({"row_type": RowType.TRACES}, "row type is not spans"),
        ({"continuous_cursor": None}, "no continuous cursor"),
    ],
)
def test_ineligible_task_is_refused(
    env, project, custom_eval_config, overrides, reason
):
    task = env.task(project, custom_eval_config, **overrides)
    env.matched[str(task.id)] = ["span-a"]

    with pytest.raises(CommandError, match=reason) as raised:
        env.run([task], "--apply")

    assert str(task.id)[:8] in str(raised.value)
    assert str(task.id) not in str(raised.value)
    assert env.resolver_calls == []
    assert _rows(task).count() == 0


@pytest.mark.django_db
def test_task_without_evals_is_refused(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    task.evals.clear()

    with pytest.raises(CommandError, match="no evals"):
        env.run([task], "--apply")

    assert env.resolver_calls == []


@pytest.mark.django_db
def test_window_ending_after_the_cursor_is_refused(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]
    late = f"{env.start.isoformat()}/{(env.cursor + timedelta(seconds=1)).isoformat()}"

    with pytest.raises(CommandError, match="ends after the continuous cursor"):
        env.run([task], "--apply", window=late)

    assert env.resolver_calls == []
    assert _rows(task).count() == 0


@pytest.mark.django_db
def test_window_ending_at_the_cursor_is_allowed(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    env.matched[str(task.id)] = ["span-a"]
    exact = f"{env.start.isoformat()}/{env.cursor.isoformat()}"

    env.run([task], "--apply", window=exact)

    assert _rows(task).count() == 1


@pytest.mark.django_db
def test_window_starting_before_the_task_start_is_refused(
    env, project, custom_eval_config
):
    task = env.task(project, custom_eval_config, start_time=env.start + timedelta(1))
    env.matched[str(task.id)] = ["span-a"]

    with pytest.raises(CommandError, match="before the task start"):
        env.run([task], "--apply")

    assert env.resolver_calls == []


@pytest.mark.django_db
def test_partially_covered_window_is_refused(
    env, project, custom_eval_config, monkeypatch
):
    task = env.task(project, custom_eval_config)

    def partial(_task, *, ceiling=None):
        return ResolvedRowSet(
            candidate_ids=("span-a",),
            matched_ids=("span-a",),
            full_state=False,
            covered_through=ceiling - timedelta(minutes=1),
        )

    monkeypatch.setattr(command, "resolve_desired_rows", partial)

    with pytest.raises(CommandError, match="too dense"):
        env.run([task], "--apply")

    assert _rows(task).count() == 0


@pytest.mark.django_db
def test_output_has_counts_only(env, project, custom_eval_config):
    task = env.task(project, custom_eval_config)
    _entry(task, custom_eval_config, "span-secret-existing")
    env.matched[str(task.id)] = ["span-secret-existing", "span-secret-new"]

    output = env.run([task], "--apply")

    assert str(task.id)[:8] in output
    assert str(task.id) not in output
    assert "span-secret" not in output
    assert str(project.id) not in output
    assert "matched=2 already=1 to_create=1" in output
    assert "completed=1" in output and "pending=1" in output
