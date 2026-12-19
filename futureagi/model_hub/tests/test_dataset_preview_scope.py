"""Unit tests for dataset preview and compare-datasets evaluation scope propagation."""

from __future__ import annotations

import ast
from pathlib import Path

_VIEW_PATH = Path(__file__).resolve().parents[1] / "views" / "develop_dataset.py"


def _find_class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"Class {name} not found in {_VIEW_PATH}")


def _calls_named(node: ast.AST, name: str) -> list[ast.Call]:
    found: list[ast.Call] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            fn = child.func
            if (isinstance(fn, ast.Name) and fn.id == name) or (
                isinstance(fn, ast.Attribute) and fn.attr == name
            ):
                found.append(child)
    return found


def test_preview_run_eval_passes_dataset_organization_and_workspace_to_runner():
    tree = ast.parse(_VIEW_PATH.read_text(encoding="utf-8"))
    cls = _find_class(tree, "PreviewRunEvalView")
    runner_calls = _calls_named(cls, "EvaluationRunner")
    assert len(runner_calls) == 1
    kw_exprs = {
        kw.arg: ast.unparse(kw.value) for kw in runner_calls[0].keywords if kw.arg
    }
    assert kw_exprs.get("organization_id") == "dataset.organization_id"
    assert kw_exprs.get("workspace_id") == "dataset.workspace_id"


def test_compare_preview_run_eval_passes_scope_to_runner_and_row_worker():
    tree = ast.parse(_VIEW_PATH.read_text(encoding="utf-8"))
    cls = _find_class(tree, "ComparePreviewRunEvalView")

    runner_calls = _calls_named(cls, "EvaluationRunner")
    assert len(runner_calls) == 1
    runner_exprs = {
        kw.arg: ast.unparse(kw.value) for kw in runner_calls[0].keywords if kw.arg
    }
    assert runner_exprs.get("organization_id") == "compare_org_id"
    assert runner_exprs.get("workspace_id") == "compare_ws_id"

    submit_calls = _calls_named(cls, "submit")
    assert len(submit_calls) >= 1
    submit_exprs = {
        kw.arg: ast.unparse(kw.value) for kw in submit_calls[0].keywords if kw.arg
    }
    assert submit_exprs.get("organization") == "ds_org"
