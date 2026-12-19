"""Behavioral unit tests for atomic add/remove project tag updates."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import types
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROJECT_TAGS_PATH = _REPO_ROOT / "tracer" / "utils" / "project_tags.py"
_PROJECT_VIEW_PATH = _REPO_ROOT / "tracer" / "views" / "project.py"


def _load_project_tags_module() -> Any:
    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            return importlib.import_module("tracer.utils.project_tags")

    spec = importlib.util.spec_from_file_location(
        "tracer.utils.project_tags", _PROJECT_TAGS_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _call_update_tags(
    payload: Any,
    *,
    initial_tags: list[object] | None,
    stale_tags: list[object] | None = None,
) -> tuple[tuple[str, Any], dict[str, Any]]:
    """Invoke ProjectViewSet.update_tags with a fake row-locking Project manager.

    ``stale_tags`` simulates what ``self.get_object()`` read before a concurrent
    writer committed ``initial_tags`` to the database.
    """
    tags_mod = _load_project_tags_module()
    stale_project = types.SimpleNamespace(
        id="proj-1",
        pk="proj-1",
        tags=list(stale_tags) if stale_tags is not None else list(initial_tags or []),
        save=MagicMock(),
    )
    locked_project = types.SimpleNamespace(
        id="proj-1",
        pk="proj-1",
        tags=list(initial_tags) if initial_tags is not None else [],
        save=MagicMock(),
    )

    qs = MagicMock()
    qs.select_for_update.return_value = qs
    qs.get.return_value = locked_project
    fake_project_cls = types.SimpleNamespace(no_workspace_objects=qs)

    class _FakeGM:
        def bad_request(self, message: Any) -> tuple[str, Any]:
            return ("bad_request", message)

        def success_response(self, data: Any) -> tuple[str, Any]:
            return ("ok", data)

    request = types.SimpleNamespace(data=payload)
    state = {
        "stale_project": stale_project,
        "locked_project": locked_project,
        "qs": qs,
    }

    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            view_mod = importlib.import_module("tracer.views.project")
            view = view_mod.ProjectViewSet()
            view._gm = _FakeGM()
            with (
                patch.object(view, "get_object", return_value=stale_project),
                patch.object(view_mod, "Project", fake_project_cls),
                patch.object(view_mod.transaction, "atomic", lambda: nullcontext()),
            ):
                return view.update_tags(request), state

    tree = ast.parse(_PROJECT_VIEW_PATH.read_text(encoding="utf-8"))
    target_fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "update_tags":
            target_fn = ast.FunctionDef(
                name=node.name,
                args=node.args,
                body=node.body,
                decorator_list=[],
                returns=node.returns,
                type_comment=node.type_comment,
                type_params=[],
            )
            break
    assert target_fn is not None, "update_tags not found in tracer/views/project.py"

    mod_ast = ast.Module(body=[target_fn], type_ignores=[])
    ast.fix_missing_locations(mod_ast)
    ns: dict[str, Any] = {
        "Project": fake_project_cls,
        "transaction": types.SimpleNamespace(atomic=lambda: nullcontext()),
        "TAGS_TOO_DEEP_TO_STORE": tags_mod.TAGS_TOO_DEEP_TO_STORE,
        "tag_validation_error": tags_mod.tag_validation_error,
        "apply_project_tag_ops": getattr(tags_mod, "apply_project_tag_ops", None),
    }
    exec(compile(mod_ast, str(_PROJECT_VIEW_PATH), "exec"), ns)  # noqa: S102
    fake_view = types.SimpleNamespace(
        _gm=_FakeGM(),
        get_object=lambda: stale_project,
    )
    return ns["update_tags"](fake_view, request), state


def test_apply_project_tag_ops_preserves_order_removes_and_deduplicates() -> None:
    tags_mod = _load_project_tags_module()
    result = tags_mod.apply_project_tag_ops(
        ["alpha", "beta", "gamma"],
        add=["beta", "delta", "delta"],
        remove=["alpha"],
    )
    assert result == ["beta", "gamma", "delta"]


def test_update_tags_add_op_merges_against_locked_row_without_dropping_concurrent_tag() -> (
    None
):
    # Stale read only saw ["base"], while concurrent writer already committed ["base", "peer"].
    (kind, data), state = _call_update_tags(
        {"add": ["mine"]},
        initial_tags=["base", "peer"],
        stale_tags=["base"],
    )
    assert kind == "ok"
    assert data == {"id": "proj-1", "tags": ["base", "peer", "mine"]}
    state["qs"].select_for_update.assert_called_once_with()
    state["qs"].get.assert_called_once_with(pk="proj-1")
    state["locked_project"].save.assert_called_once_with(
        update_fields=["tags", "updated_at"]
    )


def test_update_tags_remove_and_add_ops_apply_atomically() -> None:
    (kind, data), state = _call_update_tags(
        {"add": ["new-tag"], "remove": ["old-tag"]},
        initial_tags=["keep", "old-tag"],
    )
    assert kind == "ok"
    assert data == {"id": "proj-1", "tags": ["keep", "new-tag"]}
    state["locked_project"].save.assert_called_once_with(
        update_fields=["tags", "updated_at"]
    )


def test_update_tags_full_replacement_remains_backward_compatible() -> None:
    (kind, data), state = _call_update_tags(
        {"tags": ["x", "y"]},
        initial_tags=["old"],
    )
    assert kind == "ok"
    assert data == {"id": "proj-1", "tags": ["x", "y"]}
    state["qs"].select_for_update.assert_called_once_with()
    state["locked_project"].save.assert_called_once_with(
        update_fields=["tags", "updated_at"]
    )


def test_update_tags_rejects_mixed_tags_and_ops_or_invalid_op_types() -> None:
    (kind1, _msg1), state1 = _call_update_tags(
        {"tags": ["a"], "add": ["b"]},
        initial_tags=[],
    )
    assert kind1 == "bad_request"
    state1["locked_project"].save.assert_not_called()

    (kind2, _msg2), state2 = _call_update_tags(
        {"add": "not-a-list"},
        initial_tags=[],
    )
    assert kind2 == "bad_request"
    state2["locked_project"].save.assert_not_called()

    (kind3, _msg3), state3 = _call_update_tags(
        {"remove": ["bad\x00tag"]},
        initial_tags=["ok"],
    )
    assert kind3 == "bad_request"
    state3["locked_project"].save.assert_not_called()
