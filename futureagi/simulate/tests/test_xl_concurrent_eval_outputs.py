"""Regression tests for concurrent grader writes in xl._run_single_evaluation."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

XL_PATH = Path(__file__).resolve().parents[1] / "temporal" / "activities" / "xl.py"


def _run_single_eval_ast():
    tree = ast.parse(XL_PATH.read_text())
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_single_evaluation"
    )


def test_run_single_evaluation_routes_all_verdict_writes_through_locked_store():
    """_run_single_evaluation must never save call_execution.eval_outputs directly."""
    fn = _run_single_eval_ast()
    locked_calls = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "locked_store_eval_row"
    ]
    direct_store_calls = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "store_eval_row"
    ]
    assert len(locked_calls) == 3
    assert direct_store_calls == []


def test_concurrent_graders_preserve_both_verdicts_via_row_lock():
    """Two graders starting from the same stale CallExecution snapshot keep both verdicts."""
    from simulate.temporal.activities.xl import _run_single_evaluation

    db_row_eval_outputs: dict[str, dict] = {}

    def _simulated_locked_store(call_exec, eval_config_id, row, *, expected_reset=None):
        latest = dict(db_row_eval_outputs)
        latest[str(eval_config_id)] = dict(row)
        db_row_eval_outputs.clear()
        db_row_eval_outputs.update(latest)
        call_exec.eval_outputs = dict(latest)
        return True

    def _make_call_snapshot():
        call = MagicMock()
        call.id = "call-1"
        call.eval_outputs = {}
        call.test_execution_id = "te-1"
        call.test_execution.scenario_ids = []
        call.test_execution.run_test.organization = SimpleNamespace(id="org-1")
        call.test_execution.run_test.project_id = "proj-1"
        call.test_execution.run_test.is_check_run = False
        return call

    def _make_eval_config(cfg_id: str, name: str):
        cfg = MagicMock()
        cfg.id = cfg_id
        cfg.name = name
        cfg.mapping = {}
        cfg.config = {}
        cfg.eval_template = SimpleNamespace(
            id=f"tpl-{cfg_id}",
            name=name,
            config={},
            eval_class="llm",
        )
        return cfg

    call_a = _make_call_snapshot()
    call_b = _make_call_snapshot()
    cfg_a = _make_eval_config("eval-a", "Faithfulness")
    cfg_b = _make_eval_config("eval-b", "Helpfulness")

    with (
        patch("simulate.temporal.activities.xl.close_old_connections"),
        patch(
            "simulate.temporal.activities.xl.effective_simulation_mapping",
            return_value={},
        ),
        patch(
            "simulate.temporal.activities.xl.resolve_simulation_eval_mapping",
            return_value={},
        ),
        patch(
            "simulate.temporal.activities.xl.assert_recording_slot_available",
        ),
        patch(
            "simulate.services.scoring_status.locked_store_eval_row",
            side_effect=_simulated_locked_store,
        ) as locked_mock,
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=[
                {"output": True, "reason": "grounded", "output_type": "boolean"},
                {"output": 0.95, "reason": "helpful", "output_type": "score"},
            ],
        ),
        patch(
            "model_hub.services.error_localizer_service.error_localizer_enabled",
            return_value=False,
        ),
    ):
        _run_single_evaluation(cfg_a, call_a, {"transcript": []})
        assert call_b.eval_outputs == {}
        _run_single_evaluation(cfg_b, call_b, {"transcript": []})

    assert locked_mock.call_count == 2
    assert set(db_row_eval_outputs.keys()) == {"eval-a", "eval-b"}
    assert db_row_eval_outputs["eval-a"]["output"] is True
    assert db_row_eval_outputs["eval-b"]["output"] == 0.95


def test_concurrent_grader_failure_preserves_sibling_verdict():
    """A failing grader persists its error verdict without erasing a sibling's completed verdict."""
    from simulate.temporal.activities.xl import _run_single_evaluation

    db_row_eval_outputs: dict[str, dict] = {
        "eval-a": {"output": True, "reason": "grounded", "name": "Faithfulness"}
    }

    def _simulated_locked_store(call_exec, eval_config_id, row, *, expected_reset=None):
        latest = dict(db_row_eval_outputs)
        latest[str(eval_config_id)] = dict(row)
        db_row_eval_outputs.clear()
        db_row_eval_outputs.update(latest)
        call_exec.eval_outputs = dict(latest)
        return True

    call_b = MagicMock()
    call_b.id = "call-1"
    call_b.eval_outputs = {}
    call_b.test_execution_id = "te-1"
    call_b.test_execution.scenario_ids = []
    call_b.test_execution.run_test.organization = SimpleNamespace(id="org-1")
    call_b.test_execution.run_test.project_id = "proj-1"
    call_b.test_execution.run_test.is_check_run = False

    cfg_b = MagicMock()
    cfg_b.id = "eval-b"
    cfg_b.name = "Helpfulness"
    cfg_b.mapping = {}
    cfg_b.config = {}
    cfg_b.eval_template = SimpleNamespace(
        id="tpl-b",
        name="Helpfulness",
        config={},
        eval_class="llm",
    )

    with (
        patch("simulate.temporal.activities.xl.close_old_connections"),
        patch(
            "simulate.temporal.activities.xl.effective_simulation_mapping",
            return_value={},
        ),
        patch(
            "simulate.temporal.activities.xl.resolve_simulation_eval_mapping",
            return_value={},
        ),
        patch("simulate.temporal.activities.xl.assert_recording_slot_available"),
        patch(
            "simulate.services.scoring_status.locked_store_eval_row",
            side_effect=_simulated_locked_store,
        ),
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=RuntimeError("judge timeout"),
        ),
        patch(
            "model_hub.views.utils.evals.failed_evaluation_reason",
            return_value="Evaluation timed out",
        ),
        patch(
            "simulate.temporal.activities.xl.derive_kpi_output_type",
            return_value="boolean",
        ),
    ):
        with pytest.raises(RuntimeError, match="judge timeout"):
            _run_single_evaluation(cfg_b, call_b, {"transcript": []})

    assert set(db_row_eval_outputs.keys()) == {"eval-a", "eval-b"}
    assert db_row_eval_outputs["eval-a"]["output"] is True
    assert db_row_eval_outputs["eval-b"]["error"] == "error"
