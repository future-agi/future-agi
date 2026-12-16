"""Isolated gate tests: no application settings or external services required."""

import importlib.util
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest


def stub_module(monkeypatch, name, **values):
    module = ModuleType(name)
    module.__dict__.update(values)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.mark.parametrize(
    "target_type,source_field",
    [
        ("span", "observation_span_id"),
        ("trace", "trace_id"),
    ],
)
@pytest.mark.parametrize(
    "limit,upstream_status,upstream_value,attempt,expected,reason",
    [
        (None, "completed", True, 1, "completed", None),
        (2, "completed", True, 1, "completed", None),
        (0, "completed", True, 1, "skipped", "weekly spend limit reached"),
        (10, "completed", True, 1, "skipped", "spend unknown"),
        (None, "completed", False, 1, "skipped", "upstream condition not met"),
        # No upstream entry yet: retried by Temporal, then skipped.
        (None, None, None, 1, "deferred", None),
        (None, None, None, 3, "skipped", "upstream result missing"),
        # An upstream entry still in flight: the entry waits, on any attempt.
        (None, "running", None, 1, "pending", None),
        (None, "running", None, 3, "pending", None),
    ],
)
def test_real_entry_dispatch_gates_before_provider(
    monkeypatch,
    limit,
    upstream_status,
    upstream_value,
    attempt,
    expected,
    reason,
    target_type,
    source_field,
):
    g = gates()
    stub_module(
        monkeypatch,
        "tracer.services.eval_tasks.gates",
        **{
            name: getattr(g, name)
            for name in (
                "spend_gate",
                "upstream_gate",
                "upstream_backoff",
                "UPSTREAM_IN_FLIGHT",
                "UPSTREAM_MAX_WAIT",
                "UPSTREAM_MISSING",
            )
        },
    )
    now = datetime(2026, 11, 17, tzinfo=UTC)
    stub_module(monkeypatch, "django.utils", timezone=SimpleNamespace(now=lambda: now))
    task = SimpleNamespace(
        id="task",
        project=SimpleNamespace(id="p"),
        weekly_spend_limit_usd=limit,
        run_condition={
            "task_id": "up",
            "eval_config_id": "cfg",
            "operator": "eq",
            "value": True,
        },
    )
    config_manager = Mock()
    config_manager.select_related.return_value.get.return_value = SimpleNamespace(
        id="cfg", project_id="p"
    )
    stub_module(
        monkeypatch,
        "tracer.models.custom_eval_config",
        CustomEvalConfig=SimpleNamespace(objects=config_manager),
    )
    manager = Mock()
    manager.using.return_value.select_related.return_value.get.return_value = task
    cost_manager = Mock()
    cost_manager.using.return_value = cost_manager
    cost_manager.filter.return_value.values_list.return_value.iterator.side_effect = (
        lambda: iter([None] if reason == "spend unknown" else [])
    )
    stub_module(
        monkeypatch,
        "tracer.models.eval_task",
        EvalTask=SimpleNamespace(objects=manager),
        EvalTaskCost=SimpleNamespace(objects=cost_manager),
    )
    entry = SimpleNamespace(
        id="e",
        status="running",
        updated_at=now,
        custom_eval_config_id="cfg",
        eval_task_id="task",
        target_type=target_type,
        observation_span_id="source",
        trace_id="source",
        trace_session_id="source",
        error=False,
        output_metadata=None,
        refresh_from_db=Mock(),
    )
    upstream = (
        SimpleNamespace(
            status=upstream_status,
            error=False,
            output_bool=upstream_value,
            output_float=None,
            output_str_list=None,
            output_str=None,
        )
        if upstream_status
        else None
    )
    query = Mock()
    query.first.return_value = entry
    query.update.return_value = 1
    query.order_by.return_value.first.return_value = upstream
    query.values_list.return_value.iterator.return_value = iter([])
    log_manager = Mock(filter=Mock(return_value=query))
    statuses = SimpleNamespace(
        PENDING="pending",
        RUNNING="running",
        SKIPPED="skipped",
        COMPLETED="completed",
        ERRORED="errored",
    )
    stub_module(
        monkeypatch,
        "tracer.models.observation_span",
        EvalLogger=SimpleNamespace(objects=log_manager, all_objects=log_manager),
        EvalEntryStatus=statuses,
        EvalTargetType=SimpleNamespace(SPAN="span", TRACE="trace", SESSION="session"),
    )
    stub_module(
        monkeypatch,
        "tracer.services.clickhouse.v2.eval_loader",
        EvalTelemetryReadError=type("ReadError", (Exception,), {}),
    )
    stub_module(
        monkeypatch,
        "tracer.services.eval_tasks.config_hash",
        resolved_config_hash=lambda _: "hash",
    )
    terminal = Mock(return_value=True)
    stub_module(
        monkeypatch,
        "tracer.services.eval_tasks.entries",
        mark_terminal=terminal,
        persist_eval_result=Mock(),
        running_entry_epoch=lambda _: nullcontext(),
        writing_onto_entry=Mock(),
    )
    stub_module(
        monkeypatch,
        "tracer.services.eval_tasks.webhook",
        notify_eval_task_result=Mock(),
        _matches=lambda condition, value: value is True,
    )
    path = Path(__file__).parents[1] / "services/eval_tasks/run_entry.py"
    spec = importlib.util.spec_from_file_location("isolated_run_entry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    provider = module._run_for_target = Mock()
    module._reseed_eval_clustering = Mock()
    if expected == "deferred":
        with pytest.raises(g.UpstreamPending):
            module.run_entry(entry, upstream_attempt=attempt)
        terminal.assert_not_called()
        provider.assert_not_called()
        query.order_by.return_value.first.return_value = SimpleNamespace(
            status="completed",
            error=False,
            output_bool=True,
            output_float=None,
            output_str_list=None,
            output_str=None,
        )
        assert module.run_entry(entry, upstream_attempt=2) == "completed"
        expected = "completed"
    else:
        assert module.run_entry(entry, upstream_attempt=attempt) == expected
    if expected == "pending":
        terminal.assert_not_called()
        requeue = query.update.call_args.kwargs
        assert requeue["status"] == "pending"
        assert requeue["next_attempt_at"] == now + timedelta(seconds=5)
    assert provider.call_count == (1 if expected == "completed" else 0)
    if reason:
        assert terminal.call_args.kwargs["skipped_reason"] == reason
    # The upstream lookup also carries the scored-eval predicate as a
    # positional Q; the lookup itself is pinned by its keywords.
    lookup = {
        "eval_task_id": "up",
        "custom_eval_config_id": "cfg",
        "target_type": target_type,
        source_field: "source",
    }
    assert lookup in [call.kwargs for call in log_manager.filter.call_args_list]


@pytest.fixture
def condition_serializer(monkeypatch):
    from django.conf import settings
    from rest_framework import serializers

    if not settings.configured:
        settings.configure(USE_I18N=False)
    stub_module(
        monkeypatch,
        "tfc.utils.api_serializers",
        StrictInputSerializer=serializers.Serializer,
    )
    stub_module(monkeypatch, "tfc.utils.ssrf_guard", SsrfBlocked=ValueError)
    stub_module(monkeypatch, "tfc.utils.webhook_delivery", validate_webhook_url=Mock())
    manager = Mock()
    stub_module(
        monkeypatch,
        "tracer.models.eval_task",
        EvalTask=SimpleNamespace(no_workspace_objects=manager),
    )
    g = gates()
    stub_module(
        monkeypatch,
        "tracer.services.eval_tasks.gates",
        validate_dependency=g.validate_dependency,
    )
    # Mirrors entries._TARGET_TYPE; the real module needs Django models.
    stub_module(
        monkeypatch,
        "tracer.services.eval_tasks.entries",
        _TARGET_TYPE={
            "spans": "span",
            "voice_calls": "span",
            "traces": "trace",
            "sessions": "session",
        },
    )
    modules = []
    for name in ("eval_task_webhook", "eval_task_conditions"):
        fullname = "tracer.serializers." + name
        spec = importlib.util.spec_from_file_location(
            fullname, Path(__file__).parents[1] / "serializers" / (name + ".py")
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, fullname, module)
        spec.loader.exec_module(module)
        modules.append(module)
    return modules[-1], manager


@pytest.mark.parametrize(
    "operator,value,valid",
    [
        ("eq", True, True),
        ("fail", None, True),
        ("gt", 0.2, True),
        ("lt", "bad", False),
        ("eq", None, False),
        ("pass", True, False),
    ],
)
def test_condition_uses_webhook_operator_validation(
    condition_serializer, operator, value, valid
):
    module, _ = condition_serializer
    rule = {
        "task_id": "00000000-0000-0000-0000-000000000001",
        "eval_config_id": "00000000-0000-0000-0000-000000000002",
        "operator": operator,
        "value": value,
    }
    serializer = module.RunConditionSerializer(data=rule)
    assert serializer.is_valid() is valid, serializer.errors
    partial = module.RunConditionSerializer(
        data={"eval_config_id": rule["eval_config_id"], "operator": "fail"},
        partial=True,
    )
    assert not partial.is_valid()


@pytest.mark.parametrize("case", ["cross-project", "config-mismatch", "cycle", "valid"])
def test_dependency_serializer_project_config_cycle(condition_serializer, case):
    from rest_framework.exceptions import ValidationError

    module, manager = condition_serializer
    project = SimpleNamespace(id="p")
    task = SimpleNamespace(id="self", project=project, run_condition=None)
    upstream = SimpleNamespace(id="up", project_id="p", row_type="spans", evals=Mock())
    upstream.evals.filter.return_value.exists.return_value = case != "config-mismatch"
    manager.filter.return_value.first.return_value = (
        None if case == "cross-project" else upstream
    )
    manager.filter.return_value.values_list.return_value.first.return_value = (
        {"task_id": "self"} if case == "cycle" else None
    )
    attrs = {
        "run_condition": {"task_id": "up", "eval_config_id": "cfg", "operator": "fail"}
    }
    if case == "valid":
        module.validate_run_condition(attrs, task)
    else:
        with pytest.raises(ValidationError):
            module.validate_run_condition(attrs, task)
    manager.filter.assert_any_call(id="up", project=project, deleted=False)


@pytest.mark.parametrize(
    "up_type,down_type,ok",
    [
        ("spans", "traces", False),
        ("traces", "spans", False),
        ("voice_calls", "traces", False),
        ("traces", None, False),
        ("voice_calls", "spans", True),
        ("spans", "voice_calls", True),
        ("traces", "traces", True),
        ("spans", None, True),
    ],
)
def test_run_condition_requires_matching_target_type(
    condition_serializer, up_type, down_type, ok
):
    from rest_framework.exceptions import ValidationError

    module, manager = condition_serializer
    project = SimpleNamespace(id="p")
    task = SimpleNamespace(
        id="self", project=project, run_condition=None, row_type=down_type
    )
    upstream = SimpleNamespace(id="up", project_id="p", row_type=up_type, evals=Mock())
    upstream.evals.filter.return_value.exists.return_value = True
    manager.filter.return_value.first.return_value = upstream
    manager.filter.return_value.values_list.return_value.first.return_value = None
    attrs = {
        "run_condition": {"task_id": "up", "eval_config_id": "cfg", "operator": "fail"}
    }
    if ok:
        module.validate_run_condition(attrs, task)
    else:
        with pytest.raises(ValidationError, match="same type of rows"):
            module.validate_run_condition(attrs, task)


@pytest.mark.parametrize("case", ["remove", "move", "retain", "uuid-input"])
def test_incoming_dependency_survives_upstream_edits(condition_serializer, case):
    from rest_framework.exceptions import ValidationError

    module, manager = condition_serializer
    project = SimpleNamespace(id="p")
    task = SimpleNamespace(id="up", project=project, run_condition=None, evals=Mock())
    task.evals.all.return_value = [SimpleNamespace(id="cfg")]
    manager.filter.return_value.values_list.return_value = [
        ("p", {"task_id": "up", "eval_config_id": "cfg"})
    ]
    attrs = {"evals": [SimpleNamespace(id="other")]}
    if case == "move":
        attrs = {"project": SimpleNamespace(id="other")}
    elif case == "retain":
        attrs = {"evals": [SimpleNamespace(id="cfg")]}
    elif case == "uuid-input":
        attrs = {"evals": ["cfg"]}
    if case in ("remove", "move"):
        with pytest.raises(ValidationError, match="invalidate a dependent task"):
            module.validate_run_condition(attrs, task)
    else:
        module.validate_run_condition(attrs, task)
    manager.filter.assert_called_once_with(run_condition__task_id="up", deleted=False)


@pytest.mark.parametrize("moved", [False, True])
def test_graph_lock_orders_projects_and_refreshes_before_validation(
    condition_serializer, monkeypatch, moved
):
    from django.db import transaction
    from rest_framework.exceptions import ValidationError

    module, _ = condition_serializer
    events = []
    manager = Mock()
    manager.filter.return_value.order_by.return_value.select_for_update.return_value = []
    manager.filter.side_effect = lambda **kwargs: (
        events.append("lock"),
        manager.filter.return_value,
    )[1]
    stub_module(
        monkeypatch,
        "tracer.models.project",
        Project=SimpleNamespace(no_workspace_objects=manager),
    )
    monkeypatch.setattr(transaction, "atomic", nullcontext)
    task = SimpleNamespace(project_id="old")

    def refresh():
        events.append("refresh")
        if moved:
            task.project_id = "concurrently-moved"

    task.refresh_from_db = refresh

    def mutate():
        with module.lock_task_graph(task, SimpleNamespace(id="new")):
            events.append("validate-and-save")

    if moved:
        with pytest.raises(ValidationError, match="reload and retry"):
            mutate()
        assert events == ["lock", "refresh"]
    else:
        mutate()
        assert events == ["lock", "refresh", "validate-and-save"]
    manager.filter.assert_called_once_with(id__in={"old", "new"})
    manager.filter.return_value.order_by.assert_called_once_with("id")
    manager.filter.return_value.order_by.return_value.select_for_update.assert_called_once_with(
        of=("self",)
    )


def test_all_serializer_saves_revalidate_inside_graph_lock():
    import ast

    source = (Path(__file__).parents[1] / "serializers/eval_task.py").read_text()
    tree = ast.parse(source)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "EvalTaskSerializer"
    )
    save = next(
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == "save"
    )
    locked = next(node for node in save.body if isinstance(node, ast.With))
    assert (
        ast.unparse(locked.items[0].context_expr)
        == "lock_task_graph(self.instance, attrs.get('project'))"
    )
    assert ast.unparse(locked.body[0]) == "validate_run_condition(attrs, self.instance)"
    assert ast.unparse(locked.body[1]) == "return super().save(**kwargs)"


def test_save_rechecks_graph_after_waiting_for_lock(condition_serializer, monkeypatch):
    import ast
    from contextlib import contextmanager

    from rest_framework.exceptions import ValidationError

    module, manager = condition_serializer
    project = SimpleNamespace(id="p")
    instance = SimpleNamespace(id="a", project=project, run_condition=None)
    upstream = SimpleNamespace(id="b", project_id="p", row_type="spans", evals=Mock())
    upstream.evals.filter.return_value.exists.return_value = True
    manager.filter.return_value.first.return_value = upstream
    manager.filter.return_value.values_list.return_value.first.return_value = None
    attrs = {
        "run_condition": {"task_id": "b", "eval_config_id": "cfg", "operator": "fail"}
    }
    module.validate_run_condition(attrs, instance)  # Initial request validation passed.

    @contextmanager
    def concurrent_edit_commits(*args):
        manager.filter.return_value.values_list.return_value.first.return_value = {
            "task_id": "a"
        }
        yield

    monkeypatch.setattr(module, "lock_task_graph", concurrent_edit_commits)
    source = (Path(__file__).parents[1] / "serializers/eval_task.py").read_text()
    tree = ast.parse(source)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "EvalTaskSerializer"
    )
    save = next(
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == "save"
    )
    persisted = Mock()
    base = type("Base", (), {"save": persisted})
    cls.bases = [ast.Name(id="Base", ctx=ast.Load())]
    cls.body = [save]
    namespace = {"Base": base, "validate_run_condition": module.validate_run_condition}
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
            "serializer-save",
            "exec",
        ),
        namespace,
    )
    serializer = namespace["EvalTaskSerializer"]()
    serializer.instance = instance
    serializer.validated_data = attrs
    with pytest.raises(ValidationError):
        serializer.save()
    persisted.assert_not_called()


def test_custom_update_locks_graph_before_task_and_uses_module_exception():
    import ast

    source = (Path(__file__).parents[1] / "views/eval_task.py").read_text()
    tree = ast.parse(source)
    update = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "update_eval_task"
    )
    assert not any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "ValidationError" for alias in node.names)
        for node in ast.walk(update)
    )
    lock = next(
        node
        for node in ast.walk(update)
        if isinstance(node, ast.With)
        and ast.unparse(node.items[0].context_expr) == "lock_task_graph(graph_task)"
    )
    body = ast.unparse(lock)
    assert (
        body.index("select_for_update")
        < body.index("validate_run_condition")
        < body.index("task_serializer.save()")
    )


def gates():
    path = Path(__file__).parents[1] / "services/eval_tasks/gates.py"
    spec = importlib.util.spec_from_file_location("task_gates", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "limit,total,blocked",
    [(None, 99, False), (0, 0, True), (2, 1, False), (2, 2, True), (2, 3, True)],
)
def test_spend_gate(limit, total, blocked):
    g = gates()
    task = SimpleNamespace(id="task-a", weekly_spend_limit_usd=limit)
    reader = Mock(return_value=total)
    assert g.spend_limit_reached(task, reader=reader) is blocked
    if limit is None:
        reader.assert_not_called()
    else:
        assert reader.call_args.args[0] == "task-a"


@pytest.mark.parametrize(
    "status,value,attempt,expected",
    [
        ("completed", True, 1, None),
        ("completed", False, 1, "upstream condition not met"),
        ("running", None, 1, "deferred"),
        (None, None, 3, "upstream result missing"),
        ("errored", None, 1, "upstream condition not met"),
    ],
)
def test_upstream_gate(status, value, attempt, expected):
    g = gates()
    upstream = (
        None
        if status is None
        else SimpleNamespace(
            status=status,
            error=False,
            output_bool=value,
            output_float=None,
            output_str_list=None,
            output_str=None,
        )
    )
    assert (
        g.upstream_decision(
            {"operator": "eq", "value": True},
            upstream,
            attempt=attempt,
            matcher=lambda rule, actual: actual is True,
        )
        == expected
    )


def test_pending_then_completed():
    g = gates()
    entry = SimpleNamespace(
        status="running",
        error=False,
        output_bool=True,
        output_float=None,
        output_str_list=None,
        output_str=None,
    )
    assert g.upstream_decision({}, entry, matcher=lambda *args: True) == "deferred"
    entry.status = "completed"
    assert g.upstream_decision({}, entry, attempt=2, matcher=lambda *args: True) is None


@pytest.mark.parametrize(
    "project,links",
    [("other", {}), ("p", {"up": "self"}), ("p", {"up": "next", "next": "up"})],
)
def test_invalid_dependency(project, links):
    g = gates()
    with pytest.raises(ValueError):
        g.validate_dependency("self", "p", "up", project, lambda key: links.get(key))


def test_recorded_cost_reader_is_task_and_week_scoped(monkeypatch):
    g = gates()
    manager = Mock()
    manager.using.return_value = manager
    start = datetime(2026, 11, 16, tzinfo=UTC)
    from decimal import Decimal

    manager.filter.return_value.values_list.return_value.iterator.return_value = iter(
        [Decimal("0.1"), Decimal("0.2"), Decimal("0")]
    )
    stub_module(
        monkeypatch,
        "tracer.models.eval_task",
        EvalTaskCost=SimpleNamespace(objects=manager),
    )
    assert g.recorded_spend("task-a", start) == Decimal("0.3")
    manager.using.assert_called_once_with("default")
    manager.filter.assert_called_once_with(
        task_id="task-a",
        incurred_at__gte=start,
        incurred_at__lt=start + timedelta(days=7),
    )
    manager.filter.return_value.values_list.assert_called_once_with("cost", flat=True)


def test_utc_week_rollover():
    g = gates()
    sunday = datetime(2026, 11, 15, 23, 59, tzinfo=UTC)
    monday = sunday + timedelta(minutes=1)
    assert g.week_start(sunday) == datetime(2026, 11, 9, tzinfo=UTC)
    assert g.week_start(monday) == monday
    reader = lambda task_id, start: 10 if start < monday and task_id == "a" else 0  # noqa: E731
    task = SimpleNamespace(id="a", weekly_spend_limit_usd=5)
    assert g.spend_limit_reached(task, now=sunday, reader=reader)
    assert not g.spend_limit_reached(task, now=monday, reader=reader)
    task.id = "b"
    assert not g.spend_limit_reached(task, now=sunday, reader=reader)


def test_session_run_condition_never_allows_a_paid_run():
    """Session results are per revision and not matched yet: fail closed."""
    rule = {"task_id": "up", "eval_config_id": "cfg", "operator": "eq", "value": True}
    entry = SimpleNamespace(target_type="session", trace_session_id="s-1")
    assert (
        gates().upstream_gate(SimpleNamespace(run_condition=rule), entry)
        == "upstream condition not met"
    )
