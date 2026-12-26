"""Regression tests and micro-benchmark proving zero per-cell full GC in evals."""

from __future__ import annotations

import ast
import gc
import inspect
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


def _build_runner():
    from model_hub.views.eval_runner import EvaluationRunner

    runner = object.__new__(EvaluationRunner)
    runner.eval_template = SimpleNamespace(
        eval_class="builtin_eval",
        choice_scores=None,
    )
    runner.eval_output_type = "choices"
    return runner


def test_format_output_does_not_invoke_gc_collect_per_dataset_cell():
    runner = _build_runner()
    row = SimpleNamespace(id="row-1")

    with mock.patch.object(gc, "collect", wraps=gc.collect) as mock_collect:
        results = [
            runner.format_output(
                {"output": "choices", "data": f"cell-output-{i}", "reason": "ok"},
                row=row,
            )
            for i in range(50)
        ]

    assert len(results) == 50
    assert results[0] == "cell-output-0"
    assert results[-1] == "cell-output-49"
    assert mock_collect.call_count == 0


def test_format_output_benchmark_zero_gc_pauses():
    runner = _build_runner()
    row = SimpleNamespace(id="row-bench")

    gc_events = []

    def _cb(phase, info):
        if phase == "start" and info.get("generation", 0) == 2:
            gc_events.append(info)

    gc.callbacks.append(_cb)
    try:
        start = time.perf_counter()
        for i in range(100):
            out = runner.format_output(
                {"output": "choices", "data": f"val-{i}", "score": 0.9}, row=row
            )
            assert out == f"val-{i}"
        elapsed_ms = (time.perf_counter() - start) * 1000.0
    finally:
        gc.callbacks.remove(_cb)

    # Zero forced full generation-2 collections and well under 1 second for 100 cells.
    assert gc_events == []
    assert elapsed_ms < 1000.0


def test_eval_hotpath_modules_have_no_gc_collect_calls():
    from ee.evals.futureagi.eval_deterministic import evaluator as det_evaluator
    from model_hub.views import eval_runner
    from simulate.services import test_executor
    from tracer.tasks import error_analysis

    for mod in (eval_runner, det_evaluator, test_executor, error_analysis):
        src_path = Path(inspect.getsourcefile(mod))
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        gc_collect_calls = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "collect"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "gc"
        ]
        assert gc_collect_calls == [], (
            f"Unexpected gc.collect() in {src_path} at lines {gc_collect_calls}"
        )
