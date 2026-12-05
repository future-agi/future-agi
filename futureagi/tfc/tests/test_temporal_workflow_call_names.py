"""Every activity and child workflow a registered workflow calls by name is registered with the worker.

Temporal resolves these names only when the call runs: a workflow that names an activity no worker
registers fails each such call at run time, after its retries, and nothing at start-up says so. This
reads the modules of every workflow the worker registers and checks each name they call against the
worker's own registry.
"""

import ast
import inspect
import sys

import pytest

ACTIVITY_CALLS = {
    "execute_activity",
    "start_activity",
    "execute_local_activity",
    "start_local_activity",
}
CHILD_WORKFLOW_CALLS = {"execute_child_workflow", "start_child_workflow"}


def _activity_name(fn):
    definition = getattr(fn, "__temporal_activity_definition", None)
    return definition.name if definition else None


def _workflow_name(cls):
    definition = getattr(cls, "__temporal_workflow_definition", None)
    return definition.name if definition else None


def _named_calls(module):
    """(kind, name, line) for each call in the module that names its activity or child workflow."""
    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr in ACTIVITY_CALLS:
            kind, keyword = "activity", "activity"
        elif node.func.attr in CHILD_WORKFLOW_CALLS:
            kind, keyword = "workflow", "workflow"
        else:
            continue
        target = node.args[0] if node.args else None
        if target is None:
            target = next((k.value for k in node.keywords if k.arg == keyword), None)
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            yield kind, target.value, node.lineno
        elif isinstance(target, ast.Name):
            # A function or class passed directly: the worker knows it by its definition's name.
            obj = getattr(module, target.id, None)
            name = _activity_name(obj) if kind == "activity" else _workflow_name(obj)
            if name:
                yield kind, name, node.lineno


@pytest.fixture(scope="module")
def registry():
    from tfc.temporal.common.registry import get_all_activities, get_all_workflows

    workflows = get_all_workflows()
    return {
        "workflows": workflows,
        "activity": {_activity_name(a) for a in get_all_activities()} - {None},
        "workflow": {_workflow_name(w) for w in workflows} - {None},
    }


def test_the_worker_registers_workflows_and_activities(registry):
    assert registry["workflows"]
    assert registry["activity"]


def test_every_name_a_registered_workflow_calls_is_registered(registry):
    modules = {sys.modules[w.__module__] for w in registry["workflows"]}
    unregistered = sorted(
        f"{module.__name__}:{line} calls {kind} {name!r}"
        for module in modules
        for kind, name, line in _named_calls(module)
        if name not in registry[kind]
    )
    assert unregistered == []
