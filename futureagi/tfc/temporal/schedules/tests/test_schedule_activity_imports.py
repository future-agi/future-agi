"""Every registered schedule must point at an activity that can run (OME-2632).

A schedule whose activity lazily imports a module the build does not ship fails
on every firing, forever (``agentcc-settled-entries-publish`` imported the
unshipped ``agentcc.services.settled_entries`` every 5 minutes). Optional
modules are fine when the import is guarded by ``except ImportError`` and the
activity skips; an unguarded import of a missing module is not.

These tests walk every ``ScheduleConfig`` (including the env-gated outbox CDC
schedules), resolve its activity in the decorator registry, and check that each
unguarded import inside the activity body resolves in this build.
"""

import ast
import importlib.util
import inspect
import textwrap

import pytest

from tfc.temporal.common import registry
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.outbox_cdc import outbox_cdc_schedules

_IMPORT_ERROR_NAMES = {
    "ImportError",
    "ModuleNotFoundError",
    "Exception",
    "BaseException",
}


def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:  # bare ``except:``
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    for node in types:
        name = (
            node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
        )
        if name in _IMPORT_ERROR_NAMES:
            return True
    return False


def _unguarded_imports(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    """Import statements not inside a ``try`` body whose handlers catch ImportError."""
    found: list[ast.Import | ast.ImportFrom] = []

    def visit(node: ast.AST, guarded: bool) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and not guarded:
            found.append(node)
        if isinstance(node, ast.Try):
            body_guarded = guarded or any(
                _handler_catches_import_error(h) for h in node.handlers
            )
            for child in node.body:
                visit(child, body_guarded)
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, guarded)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, guarded)

    visit(tree, False)
    return found


def _module_resolves(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        # A missing parent package raises instead of returning None.
        return False


def unresolvable_unguarded_imports(func) -> list[str]:
    """Modules an activity imports without an ImportError guard that do not resolve."""
    func = inspect.unwrap(func)
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    package = (func.__module__ or "").rpartition(".")[0]
    missing: list[str] = []
    for node in _unguarded_imports(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif node.level:
            base = package.split(".") if package else []
            if node.level > 1:
                base = base[: -(node.level - 1)]
            names = [".".join([*base, *([node.module] if node.module else [])])]
        else:
            names = [node.module]
        missing.extend(name for name in names if name and not _module_resolves(name))
    return missing


def _every_schedule():
    by_id = {config.schedule_id: config for config in ALL_SCHEDULES}
    for config in outbox_cdc_schedules():
        by_id.setdefault(config.schedule_id, config)
    return list(by_id.values())


SCHEDULES = _every_schedule()


@pytest.fixture(scope="module")
def activity_registry():
    """Activity name -> function, for both ways a schedule can reach an activity.

    Generic schedules run a ``@temporal_activity`` (drop-in registry) through
    ``TaskRunnerWorkflow``; schedules with a ``workflow_class`` run a native
    ``@activity.defn`` that the worker registers per queue.
    """
    registry._ensure_workflows_registered()
    registry._ensure_activities_registered()
    registry._import_temporal_activity_modules()
    functions = {}
    for activities in registry._activity_registry.values():
        for fn in activities:
            definition = getattr(fn, "__temporal_activity_definition", None)
            if definition is not None and definition.name:
                functions[definition.name] = fn
    for name, info in _ACTIVITY_REGISTRY.items():
        functions[name] = info["func"]
    return functions


@pytest.mark.parametrize("config", SCHEDULES, ids=lambda c: c.schedule_id)
def test_scheduled_activity_is_registered(config, activity_registry):
    assert config.activity_name in activity_registry, (
        f"schedule {config.schedule_id!r} points at activity "
        f"{config.activity_name!r}, which no activity module registers"
    )


@pytest.mark.parametrize("config", SCHEDULES, ids=lambda c: c.schedule_id)
def test_scheduled_activity_imports_resolve(config, activity_registry):
    func = activity_registry.get(config.activity_name)
    if func is None:
        pytest.fail(f"activity {config.activity_name!r} is not registered")
    missing = unresolvable_unguarded_imports(func)
    assert not missing, (
        f"schedule {config.schedule_id!r} runs {config.activity_name!r}, which "
        f"imports modules this build does not ship without an ImportError guard: "
        f"{missing}"
    )


# --- The checker itself must catch the OME-2632 shape and allow the guarded one.


def _unguarded_missing_import_activity():
    from agentcc.services.ome_2632_never_shipped import publish  # noqa: F401


def _guarded_missing_import_activity():
    try:
        from agentcc.services.ome_2632_never_shipped import publish  # noqa: F401
    except ImportError:
        return {"skipped": True}


def _missing_import_in_handler_activity():
    try:
        pass
    except ImportError:
        import ome_2632_never_shipped_top_level  # noqa: F401


def _shipped_import_activity():
    import json  # noqa: F401

    from tfc.temporal.schedules.config import ScheduleConfig  # noqa: F401


def test_checker_flags_unguarded_import_of_missing_module():
    assert unresolvable_unguarded_imports(_unguarded_missing_import_activity) == [
        "agentcc.services.ome_2632_never_shipped"
    ]


def test_checker_allows_import_error_guarded_import():
    assert unresolvable_unguarded_imports(_guarded_missing_import_activity) == []


def test_checker_treats_except_handler_body_as_unguarded():
    assert unresolvable_unguarded_imports(_missing_import_in_handler_activity) == [
        "ome_2632_never_shipped_top_level"
    ]


def test_checker_allows_shipped_modules():
    assert unresolvable_unguarded_imports(_shipped_import_activity) == []


def test_each_schedule_id_is_registered_once():
    """``get_all_schedules`` keeps the first entry with an id and drops the
    rest without a message, so a second one would never run."""
    ids = [schedule.schedule_id for schedule in ALL_SCHEDULES]
    assert [i for i in ids if ids.count(i) > 1] == []


def test_the_gateway_alert_and_webhook_schedules_are_registered(activity_registry):
    assert {"agentcc-alerts-evaluator", "agentcc-webhook-delivery"} <= {
        schedule.schedule_id for schedule in ALL_SCHEDULES
    }
    # These two have no schedule: they are started on demand, by name.
    assert {
        "dispatch_agentcc_email_alerts_activity",
        "deliver_agentcc_webhook_event_activity",
    } <= activity_registry.keys()
