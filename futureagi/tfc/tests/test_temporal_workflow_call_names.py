"""Every activity and child workflow a registered workflow calls by name is registered with the worker.

Temporal resolves these names only when the call runs: a workflow that names an activity no worker
registers fails each such call at run time, after its retries, and nothing at start-up says so. This
reads the modules of every workflow the worker registers and checks each name they call against the
worker's own registry. A module that makes such a call but defines no registered workflow (a helper
a workflow calls into) is not read, so it fails the first test until it is.
"""

import ast
import inspect
import sys
from pathlib import Path

import pytest

ACTIVITY_CALLS = {
    "execute_activity",
    "start_activity",
    "execute_local_activity",
    "start_local_activity",
}
CHILD_WORKFLOW_CALLS = {"execute_child_workflow", "start_child_workflow"}

# Calls whose name is chosen when the workflow runs, so no reading of the source can check it.
# Each is (module, enclosing function). A call of this kind added anywhere else fails the last test.
NAMES_CHOSEN_AT_RUN_TIME = {
    # The drop-in workflows run whichever @temporal_activity their input names, through the
    # shared job runner; the decorator registers each one.
    ("tfc.temporal.drop_in.workflow", "run_job"),
    # A job's failure marker is named from the job's own name; @failure_marker registers it on
    # the queues the marking workflow runs on.
    ("tfc.temporal.drop_in.marks_failed", "_mark_failed"),
    # The SQL workbench runs the activity its input names on its own queue.
    ("tfc.temporal.sql_workbench", "run"),
}


def _files_calling_workflow_functions(root):
    """Source files under `root` that call `workflow.<an activity or child-workflow call>`.

    Interceptors call methods of the same names on another object (`self.next.execute_activity`);
    only calls on the `workflow` module count. Tests and migrations are left out."""
    calls = ACTIVITY_CALLS | CHILD_WORKFLOW_CALLS
    found = set()
    for path in root.rglob("*.py"):
        parts = set(path.relative_to(root).parts)
        if parts & {"tests", "migrations", ".venv"} or path.name.startswith("test_"):
            continue
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in calls
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "workflow"
            for node in ast.walk(tree)
        ):
            found.add(path.resolve())
    return found


def _activity_name(obj):
    definition = getattr(obj, "__temporal_activity_definition", None)
    return definition.name if definition else None


def _workflow_name(obj):
    definition = getattr(obj, "__temporal_workflow_definition", None)
    return definition.name if definition else None


def _kind(call):
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
        return None
    if call.func.attr in ACTIVITY_CALLS:
        return "activity"
    if call.func.attr in CHILD_WORKFLOW_CALLS:
        return "workflow"
    return None


def _first_argument(call, keyword):
    if call.args:
        return call.args[0]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _argument_for(call, function, parameter):
    """The node a call of `function` passes for `parameter`, or None."""
    for keyword in call.keywords:
        if keyword.arg == parameter:
            return keyword.value
    names = [a.arg for a in function.args.posonlyargs + function.args.args]
    index = names.index(parameter)
    if isinstance(call.func, ast.Attribute) and names and names[0] in ("self", "cls"):
        index -= 1
    return call.args[index] if 0 <= index < len(call.args) else None


def _calls_of(tree, function):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id == function.name)
            or (
                isinstance(node.func, ast.Attribute) and node.func.attr == function.name
            )
        ):
            yield node


def _resolve(module, kind, target, workflow_classes):
    """The registered name a target node stands for, or None if it can't be read.

    A workflow class imported inside a function is not on the module; it is looked up among the
    registered workflow classes by its class name instead (`workflow_classes`)."""
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        return target.value
    if kind == "activity":
        if isinstance(target, ast.Name):
            return _activity_name(getattr(module, target.id, None))
        return None
    if (
        isinstance(target, ast.Attribute)
        and target.attr == "run"
        and isinstance(target.value, ast.Name)
    ):
        target = target.value
    if isinstance(target, ast.Name):
        return _workflow_name(getattr(module, target.id, None)) or workflow_classes.get(
            target.id
        )
    return None


def _loop_literals(module, function, variable):
    """(name, line) for each name `variable` takes in a `for` in `function`, or None.

    The `for` runs over a literal tuple or list, or over a tuple or list of strings
    the module defines (`for stage in STAGES`): the names are fixed either way."""
    for node in ast.walk(function) if function else ():
        if not isinstance(node, ast.For):
            continue
        if isinstance(node.iter, ast.Name):
            names = getattr(module, node.iter.id, None)
            if (
                isinstance(node.target, ast.Name)
                and node.target.id == variable
                and isinstance(names, (tuple, list))
                and names
                and all(isinstance(name, str) for name in names)
            ):
                return [(name, node.lineno) for name in names]
            continue
        if not isinstance(node.iter, (ast.Tuple, ast.List)):
            continue
        if isinstance(node.target, ast.Name) and node.target.id == variable:
            items = node.iter.elts
        elif isinstance(node.target, ast.Tuple) and any(
            isinstance(e, ast.Name) and e.id == variable for e in node.target.elts
        ):
            index = next(
                i
                for i, e in enumerate(node.target.elts)
                if isinstance(e, ast.Name) and e.id == variable
            )
            items = [
                row.elts[index] if isinstance(row, ast.Tuple) else None
                for row in node.iter.elts
            ]
        else:
            continue
        if items and all(
            isinstance(i, ast.Constant) and isinstance(i.value, str) for i in items
        ):
            return [(i.value, i.lineno) for i in items]
    return None


def _named_calls(module, workflow_classes):
    """(kind, name, line) for each call that can be read, and (module, function) for each that can't."""
    tree = ast.parse(inspect.getsource(module))
    enclosing = {}
    # ast.walk reaches an outer function before the ones inside it, so the innermost one is kept.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if child is not node:
                    enclosing[child] = node

    named, unread = [], set()
    for call in ast.walk(tree):
        kind = _kind(call)
        if kind is None:
            continue
        target = _first_argument(call, kind)
        name = _resolve(module, kind, target, workflow_classes)
        if name:
            named.append((kind, name, call.lineno))
            continue
        function = enclosing.get(call)
        # A name a `for` takes from fixed names: the call is made with each of them.
        literals = isinstance(target, ast.Name) and _loop_literals(
            module, function, target.id
        )
        if literals:
            named.extend((kind, value, line) for value, line in literals)
            continue
        parameters = (
            {
                a.arg
                for a in function.args.posonlyargs
                + function.args.args
                + function.args.kwonlyargs
            }
            if function
            else set()
        )
        if isinstance(target, ast.Name) and target.id in parameters:
            # A helper that takes the name as a parameter: read each call of the helper instead,
            # including a call inside a `for` over literal names.
            found, complete = [], True
            for helper_call in _calls_of(tree, function):
                node = _argument_for(helper_call, function, target.id)
                resolved = _resolve(module, kind, node, workflow_classes)
                if resolved:
                    found.append((kind, resolved, node.lineno))
                    continue
                literals = isinstance(node, ast.Name) and _loop_literals(
                    module, enclosing.get(helper_call), node.id
                )
                if not literals:
                    complete = False
                    break
                found.extend((kind, value, line) for value, line in literals)
            if found and complete:
                named.extend(found)
                continue
        unread.add((module.__name__, function.name if function else "<module>"))
    return named, unread


@pytest.fixture(scope="module")
def registry():
    from tfc.temporal.common.registry import get_all_activities, get_all_workflows

    workflows = get_all_workflows()
    workflow_classes = {w.__name__: _workflow_name(w) for w in workflows}
    modules = {
        sys.modules[cls.__module__]
        for w in workflows
        for cls in w.__mro__
        if cls is not object and cls.__module__ in sys.modules
    }
    named, unread = [], set()
    for module in modules:
        module_named, module_unread = _named_calls(module, workflow_classes)
        named.extend((module.__name__, *call) for call in module_named)
        unread |= module_unread
    return {
        "workflows": workflows,
        "activity": {_activity_name(a) for a in get_all_activities()} - {None},
        "workflow": {_workflow_name(w) for w in workflows} - {None},
        "named": named,
        "unread": unread,
        "read_files": {Path(inspect.getsourcefile(m)).resolve() for m in modules},
    }


def test_the_worker_registers_workflows_and_activities_and_their_calls_are_read(
    registry,
):
    assert registry["workflows"]
    assert registry["activity"]
    assert {kind for _, kind, _, _ in registry["named"]} == {"activity", "workflow"}
    import tfc

    backend = Path(tfc.__file__).resolve().parent.parent
    calling = _files_calling_workflow_functions(backend)
    assert calling & registry["read_files"]
    not_read = calling - registry["read_files"]
    assert sorted(str(p.relative_to(backend)) for p in not_read) == []


def test_a_helper_module_that_calls_an_activity_is_found(tmp_path):
    """The check above, on a tree with a workflow module, a helper it calls into and an interceptor."""
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "workflows.py").write_text(
        "from temporalio import workflow\n"
        "from flows import helpers\n"
        "@workflow.defn\n"
        "class Flow:\n"
        "    @workflow.run\n"
        "    async def run(self):\n"
        "        await helpers.grade()\n"
    )
    (tmp_path / "flows" / "helpers.py").write_text(
        "from temporalio import workflow\n"
        "async def grade():\n"
        '    await workflow.execute_activity("grade_activity", {})\n'
    )
    (tmp_path / "flows" / "interceptor.py").write_text(
        "class Outbound:\n"
        "    async def execute_activity(self, input):\n"
        "        return await self.next.execute_activity(input)\n"
    )
    read = {(tmp_path / "flows" / "workflows.py").resolve()}

    assert _files_calling_workflow_functions(tmp_path) - read == {
        (tmp_path / "flows" / "helpers.py").resolve()
    }


def test_every_name_a_registered_workflow_calls_is_registered(registry):
    unregistered = sorted(
        f"{module}:{line} calls {kind} {name!r}"
        for module, kind, name, line in registry["named"]
        if name not in registry[kind]
    )
    assert unregistered == []


def test_only_the_known_calls_choose_their_name_at_run_time(registry):
    assert registry["unread"] == NAMES_CHOSEN_AT_RUN_TIME
