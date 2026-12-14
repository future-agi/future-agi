from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import Context, copy_context
from unittest.mock import Mock, sentinel

import pytest
from asgiref.sync import sync_to_async

from tfc.middleware.workspace_context import (
    _current_organization,
    _current_user,
    _current_workspace,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    restores_workspace_context,
    set_workspace_context,
)


def _current_context():
    return get_current_workspace(), get_current_organization(), get_current_user()


@pytest.mark.parametrize(
    ("ws", "org", "user"),
    [(sentinel.workspace, sentinel.organization, sentinel.user), (None, None, None)],
    ids=["bound", "empty"],
)
@pytest.mark.parametrize("raises", [False, True], ids=["return", "raise"])
def test_restores_workspace_context(ws, org, user, raises):
    @restores_workspace_context
    def change_context():
        set_workspace_context(workspace=object(), organization=object(), user=object())
        if raises:
            raise ValueError("changed context")
        return sentinel.result

    set_workspace_context(workspace=ws, organization=org, user=user)
    if raises:
        with pytest.raises(ValueError, match="changed context"):
            change_context()
    else:
        assert change_context() is sentinel.result

    assert get_current_workspace() is ws
    assert get_current_organization() is org
    assert get_current_user() is user


async def _coroutine_function():
    return None


async def _async_generator_function():
    yield None


def _generator_function():
    yield None


@pytest.mark.parametrize(
    "func",
    [_coroutine_function, _async_generator_function, _generator_function],
    ids=["coroutine", "async-generator", "generator"],
)
def test_rejects_functions_that_return_before_their_body_runs(func):
    with pytest.raises(TypeError, match="synchronous functions only"):
        restores_workspace_context(func)


def test_keeps_synchronous_functions_and_their_metadata():
    def compute(value):
        """Compute a value."""
        return value

    wrapped = restores_workspace_context(compute)

    assert wrapped(sentinel.value) is sentinel.value
    assert wrapped.__wrapped__ is compute
    assert wrapped.__name__ == "compute"
    assert wrapped.__doc__ == "Compute a value."


def test_restores_unset_and_explicit_none():
    @restores_workspace_context
    def change_context():
        set_workspace_context(workspace=object(), organization=object(), user=object())

    ctx = Context().run(copy_context)
    ctx.run(set_workspace_context, user=None)
    ctx.run(change_context)

    assert _current_workspace not in ctx
    assert _current_organization not in ctx
    assert ctx[_current_user] is None


def test_restored_workspace_context_only_binds_supplied_fields():
    from tfc.middleware.workspace_context import restored_workspace_context

    def change_context():
        set_workspace_context(organization=sentinel.org)
        with restored_workspace_context(workspace=None):
            assert copy_context()[_current_workspace] is None
            assert get_current_organization() is sentinel.org
            assert _current_user not in copy_context()
            set_workspace_context(workspace=sentinel.inner_ws)

    ctx = Context()
    ctx.run(change_context)
    assert _current_workspace not in ctx
    assert ctx[_current_organization] is sentinel.org
    assert _current_user not in ctx


@pytest.mark.parametrize("inner_raises", [False, True])
@pytest.mark.parametrize("outer_raises", [False, True])
def test_nested_calls_restore_each_caller(inner_raises, outer_raises):
    def expected_exit(raises, message):
        return pytest.raises(ValueError, match=message) if raises else nullcontext()

    @restores_workspace_context
    def inner():
        assert get_current_workspace() is sentinel.outer_ws
        assert get_current_user() is sentinel.outer_user
        set_workspace_context(workspace=sentinel.inner_ws, user=sentinel.inner_user)
        if inner_raises:
            raise ValueError("inner")

    @restores_workspace_context
    def outer():
        set_workspace_context(workspace=sentinel.outer_ws, user=sentinel.outer_user)
        with expected_exit(inner_raises, "inner"):
            inner()
        assert get_current_workspace() is sentinel.outer_ws
        assert get_current_user() is sentinel.outer_user
        if outer_raises:
            raise ValueError("outer")

    ctx = Context()
    ctx.run(set_workspace_context, workspace=sentinel.caller_ws)
    with expected_exit(outer_raises, "outer"):
        ctx.run(outer)
    assert ctx[_current_workspace] is sentinel.caller_ws
    assert _current_user not in ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("restores", [False, True], ids=["bare", "restored"])
async def test_sync_to_async_copies_back_the_finished_context(restores):
    # The "bare" case pins library behaviour (asgiref copies a finished worker's
    # context back to the caller); the "restored" case shows the fix undoes it.
    def worker():
        assert get_current_workspace() is sentinel.caller_ws
        set_workspace_context(workspace=sentinel.worker_ws)
        return get_current_workspace()

    set_workspace_context(workspace=sentinel.caller_ws)
    func = restores_workspace_context(worker) if restores else worker
    assert await sync_to_async(func, thread_sensitive=False)() is sentinel.worker_ws
    expected = sentinel.caller_ws if restores else sentinel.worker_ws
    assert get_current_workspace() is expected


def test_thread_pool_has_its_own_context():
    # Library behaviour the fix relies on, not the fix itself: work handed to a
    # thread pool starts from an empty context and cannot change the caller's.
    def worker():
        assert get_current_workspace() is None
        set_workspace_context(workspace=sentinel.worker_ws)
        return get_current_workspace()

    set_workspace_context(workspace=sentinel.caller_ws)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(worker).result() is sentinel.worker_ws
    assert get_current_workspace() is sentinel.caller_ws


def test_composite_session_restores_caller_context(monkeypatch):
    import model_hub.tasks  # noqa: F401 (initialize before tracer.utils.eval)
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils import composite_execution
    from tracer.utils.eval import _execute_composite_on_session

    links = Mock()
    links.select_related.return_value.order_by.return_value = [sentinel.child]
    monkeypatch.setattr(CompositeEvalChild.objects, "filter", Mock(return_value=links))
    project = Mock(workspace=sentinel.project_ws, organization=sentinel.project_org)

    observed = []

    def run_children(**kwargs):
        observed.append((get_current_workspace(), get_current_organization()))
        return Mock(aggregate_score=1.0, summary="evaluated", child_results=[])

    monkeypatch.setattr(
        composite_execution, "execute_composite_children_sync", run_children
    )
    set_workspace_context(
        workspace=sentinel.caller_ws, organization=sentinel.caller_org
    )
    _execute_composite_on_session(
        trace_session=Mock(project=project),
        custom_eval_config=Mock(),
        eval_task_id=None,
    )

    assert observed == [(project.workspace, project.organization)]
    assert get_current_workspace() is sentinel.caller_ws
    assert get_current_organization() is sentinel.caller_org


@pytest.mark.django_db
@pytest.mark.parametrize("exit_path", ["return", "engine_error", "persist_error"])
def test_inline_recalculation_restores_caller_context(
    monkeypatch,
    project,
    trace,
    user,
    custom_eval_config,
    eval_task,
    stub_cost_log,
    stub_run_eval,
    exit_path,
):
    from evaluations.engine import run_eval as stubbed_engine
    from tracer.models.eval_task import RowType
    from tracer.models.observation_span import (
        EvalLogger,
        EvalTargetType,
        ObservationSpan,
    )
    from tracer.services.clickhouse.v2 import eval_loader
    from tracer.services.eval_tasks.recalculate import begin_recalculation
    from tracer.utils import eval as eval_utils
    from tracer.views.observation_span import (
        _RecalculateLeftNoResult,
        _recompute_task_result,
    )

    eval_task.row_type = RowType.TRACES
    eval_task.save(update_fields=["row_type"])
    anchor = ObservationSpan.objects.create(
        id="root", project=project, trace=trace, name="root", observation_type="llm"
    )
    # Resolve the trace and its anchor from the local test rows.
    monkeypatch.setattr(eval_loader, "_read_source", lambda: "postgres")
    previous = EvalLogger.objects.create(
        target_type=EvalTargetType.TRACE,
        trace=trace,
        observation_span=anchor,
        custom_eval_config=custom_eval_config,
        eval_task_id=str(eval_task.id),
    )
    entry = begin_recalculation(previous)
    observed = []

    def run_eval(request):
        observed.append(_current_context())
        if exit_path == "engine_error":
            raise RuntimeError("engine unavailable")
        return stubbed_engine(request)

    monkeypatch.setattr("evaluations.engine.run_eval", run_eval)
    monkeypatch.setattr(eval_utils, "_emit_eval_billing", Mock())
    if exit_path == "persist_error":
        monkeypatch.setattr(
            eval_utils,
            "_persist_eval_logger",
            Mock(side_effect=RuntimeError("result write failed")),
        )
    set_workspace_context(workspace=None, organization=None, user=user)
    caller = _current_context()
    if exit_path == "return":
        assert _recompute_task_result(previous, entry, feedback_id="feedback")
    else:
        with pytest.raises(_RecalculateLeftNoResult):
            _recompute_task_result(previous, entry, feedback_id="feedback")
        entry.refresh_from_db()
        from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

        if exit_path == "engine_error":
            # The evaluator handled the engine error and wrote an error result
            # with the fixed reason, not the error's own text.
            assert entry.output_metadata["error"] == EVALUATION_FAILED_REASON
        else:
            # The write raised out of the evaluator and run_entry recorded the
            # fixed reason, not the error's own text.
            assert entry.error_message == EVALUATION_FAILED_REASON

    assert observed == [(project.workspace, project.organization, user)]
    assert _current_context() == caller


@pytest.mark.parametrize(
    "name",
    [
        "_execute_composite_on_trace",
        "_execute_composite_on_session",
        "_execute_evaluation_for_trace",
        "_execute_evaluation_for_session",
    ],
)
def test_every_eval_function_that_binds_the_project_restores_the_caller(name):
    from tracer.utils import eval as eval_module

    evaluator = getattr(eval_module, name)
    restoring_wrapper = restores_workspace_context(lambda: None)

    # Each function body binds the project's context, so each must run inside
    # the restoring wrapper (the same wrapper code as any decorated function).
    assert evaluator.__code__ is restoring_wrapper.__code__
    assert evaluator.__wrapped__.__name__ == name
