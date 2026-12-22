"""Unit tests for the eight CUA math CustomCodeEval YAML definitions and helpers."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from django.core.cache import cache

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    _yaml_to_template_fields,
    load_yaml_evals,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.system_evals.cua_math import (
    bbox_iou,
    operation_f1,
    point_in_bbox,
    step_match,
)

FUNCTION_DIR = Path(__file__).resolve().parent.parent / "function"

CUA_MATH_EVALS = {
    268: ("task_success_rate", "Task Success Rate"),
    269: ("step_success_rate", "Step Success Rate"),
    270: ("element_selection_accuracy", "Element Selection Accuracy"),
    271: ("operation_type_f1", "Operation Type F1"),
    272: ("gui_grounding_accuracy", "GUI Grounding Accuracy"),
    273: ("visual_grounding_iou", "Visual Grounding IoU"),
    275: ("weighted_efficiency_score", "Weighted Efficiency Score"),
    279: ("trajectory_length_ratio", "Trajectory Length Ratio"),
}


def _load_eval(name: str) -> tuple[dict[str, Any], Any]:
    path = FUNCTION_DIR / f"{name}.yaml"
    definition = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = definition["config"]["code"]
    ast.parse(code)
    namespace: dict[str, Any] = {}
    exec(compile(code, str(path), "exec"), namespace)  # noqa: S102
    return definition, namespace["evaluate"]


def test_cua_math_evals_load_with_unique_ids_and_metadata() -> None:
    evals = load_yaml_evals()
    ids = [entry["eval_id"] for entry in evals]
    names = [entry["name"] for entry in evals]
    assert len(ids) == len(set(ids))
    assert len(names) == len(set(names))
    assert SYSTEM_EVALS_VERSION >= 56

    by_name = {entry["name"]: entry for entry in evals}
    for eval_id, (name, display_name) in CUA_MATH_EVALS.items():
        entry = by_name[name]
        assert entry["eval_id"] == eval_id
        assert entry["display_name"] == display_name
        assert "_" not in entry["display_name"]
        assert entry["eval_tags"] == ["CUA", "Agent", "Trajectory"]
        assert entry["visible_ui"] is False
        assert entry["config"]["eval_type_id"] == "CustomCodeEval"
        fields = _yaml_to_template_fields(entry)
        assert fields["eval_id"] == eval_id
        assert fields["eval_type"] == "code"
        assert fields["eval_tags"] == ["CUA", "Agent", "Trajectory"]
        assert fields["config"]["display_name"] == display_name


@pytest.mark.django_db
def test_seeder_installs_cua_math_evals_from_version_55() -> None:
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        names = [spec[0] for spec in CUA_MATH_EVALS.values()]
        EvalTemplate.no_workspace_objects.filter(
            name__in=names, owner="system"
        ).delete()
        cache.set("system_evals_version", 55, timeout=None)

        created, _updated, _skipped = seed_evals()
        assert created == len(CUA_MATH_EVALS)
        for eval_id, (name, _) in CUA_MATH_EVALS.items():
            tpl = EvalTemplate.no_workspace_objects.get(
                name=name, owner="system", eval_id=eval_id
            )
            assert tpl.eval_type == "code"
            assert tpl.visible_ui is False
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)


class TestCuaMathHelpers:
    def test_bbox_iou_and_zero_area_union(self) -> None:
        assert bbox_iou([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
        assert bbox_iou([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0
        assert bbox_iou([0, 0, 0, 0], [0, 0, 0, 0]) == 0.0
        score = bbox_iou(
            {"x": 0, "y": 0, "width": 10, "height": 10},
            {"x1": 5, "y1": 0, "x2": 15, "y2": 10},
        )
        assert score == pytest.approx(1 / 3, abs=1e-4)

    def test_point_in_bbox_and_malformed_validation(self) -> None:
        assert point_in_bbox([5, 5], [0, 0, 10, 10]) is True
        assert point_in_bbox({"x": 10, "y": 10}, [0, 0, 10, 10]) is True
        assert point_in_bbox([11, 5], [0, 0, 10, 10]) is False
        with pytest.raises(ValueError, match="x2 >= x1"):
            point_in_bbox([5, 5], [10, 0, 5, 10])

    def test_operation_f1_and_step_match(self) -> None:
        assert operation_f1("TYPE", "type", "hello world", "hello") == pytest.approx(
            0.8, abs=1e-4
        )
        assert operation_f1("CLICK", "TYPE") == 0.0
        assert step_match(
            {"action": "CLICK", "element_id": "submit-btn"},
            {"op": "click", "element": "submit-btn"},
        )
        assert not step_match(
            {"op": "click", "element": "cancel-btn"},
            {"op": "click", "element": "submit-btn"},
        )


# 1. task_success_rate (268)
class TestTaskSuccessRate:
    def test_happy_path_bool_and_partial_scores(self) -> None:
        _, fn = _load_eval("task_success_rate")
        assert fn("", [{"passed": True}, {"passed": False}], "", "")["score"] == 0.5
        assert fn("", {"score": 1.0}, "", "")["score"] == 1.0
        assert fn("", "", "", "", verifier_result={"success": False})["score"] == 0.0

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("task_success_rate")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_invalid_bool_and_out_of_range_score_raise(self) -> None:
        _, fn = _load_eval("task_success_rate")
        with pytest.raises(ValueError, match="Invalid boolean"):
            fn("", [{"passed": "maybe"}], "", "")
        with pytest.raises(ValueError, match="finite"):
            fn("", [{"score": float("nan")}], "", "")


# 2. step_success_rate (269)
class TestStepSuccessRate:
    def test_happy_path_against_expected_and_flags(self) -> None:
        _, fn = _load_eval("step_success_rate")
        pred = [{"op": "CLICK", "element": "a"}, {"op": "TYPE", "value": "hi"}]
        exp = [{"op": "CLICK", "element": "a"}, {"op": "TYPE", "value": "bye"}]
        assert fn("", pred, exp, "")["score"] == 0.5
        flagged = [{"passed": True}, {"passed": True}, {"passed": False}]
        assert fn("", flagged, "", "")["score"] == pytest.approx(0.6667, abs=1e-4)

    def test_empty_trajectory_skips(self) -> None:
        _, fn = _load_eval("step_success_rate")
        res = fn("", [], [], "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_mismatched_lengths_penalize_missing_steps(self) -> None:
        _, fn = _load_eval("step_success_rate")
        pred = [{"op": "CLICK", "element": "a"}]
        exp = [{"op": "CLICK", "element": "a"}, {"op": "CLICK", "element": "b"}]
        assert fn("", pred, exp, "")["score"] == 0.5


# 3. element_selection_accuracy (270)
class TestElementSelectionAccuracy:
    def test_happy_path_and_candidate_list(self) -> None:
        _, fn = _load_eval("element_selection_accuracy")
        pred = [{"element": "btn-1"}, {"element": "btn-2"}]
        exp = [{"target_element": ["btn-1", "btn-alt"]}, {"element": "btn-3"}]
        assert fn("", pred, exp, "")["score"] == 0.5

    def test_empty_trajectory_skips(self) -> None:
        _, fn = _load_eval("element_selection_accuracy")
        res = fn("", [], [], "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_mismatched_lengths_and_paired_rows(self) -> None:
        _, fn = _load_eval("element_selection_accuracy")
        res = fn("", [{"element": "a"}], [{"element": "a"}, {"element": "b"}], "")
        assert res["score"] == 0.5
        paired = [{"predicted_element": "x", "expected_element": "x"}]
        assert fn("", json.dumps(paired), "", "")["score"] == 1.0


# 4. operation_type_f1 (271)
class TestOperationTypeF1:
    def test_happy_path_exact_and_partial_f1(self) -> None:
        _, fn = _load_eval("operation_type_f1")
        pred = [{"op": "TYPE", "value": "hello world"}]
        exp = [{"op": "TYPE", "value": "hello"}]
        assert fn("", pred, exp, "")["score"] == pytest.approx(0.8, abs=1e-4)
        assert fn("", [{"op": "CLICK"}], [{"op": "CLICK"}], "")["score"] == 1.0

    def test_empty_trajectory_skips(self) -> None:
        _, fn = _load_eval("operation_type_f1")
        res = fn("", [], [], "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_mismatched_lengths_and_disjoint_ops(self) -> None:
        _, fn = _load_eval("operation_type_f1")
        res = fn("", [{"op": "CLICK"}], [{"op": "CLICK"}, {"op": "SCROLL"}], "")
        assert res["score"] == 0.5
        assert fn("", [{"op": "CLICK"}], [{"op": "TYPE"}], "")["score"] == 0.0


# 5. gui_grounding_accuracy (272)
class TestGuiGroundingAccuracy:
    def test_happy_path_inside_and_outside_bbox(self) -> None:
        _, fn = _load_eval("gui_grounding_accuracy")
        assert fn("", [5, 5], [0, 0, 10, 10], "")["score"] == 1.0
        assert fn("", [15, 5], [0, 0, 10, 10], "")["score"] == 0.0
        rows = [
            {"point": [5, 5], "target_bbox": [0, 0, 10, 10]},
            {"x": 20, "y": 20, "bbox": {"x": 0, "y": 0, "width": 10, "height": 10}},
        ]
        assert fn("", rows, "", "")["score"] == 0.5

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("gui_grounding_accuracy")
        res = fn("", [], [], "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_malformed_bbox_and_mismatched_lengths(self) -> None:
        _, fn = _load_eval("gui_grounding_accuracy")
        with pytest.raises(ValueError, match="Malformed bbox"):
            fn("", [5, 5], [10, 0, 5, 10], "")
        assert fn("", [[5, 5]], [[0, 0, 10, 10], [0, 0, 10, 10]], "")["score"] == 0.5


# 6. visual_grounding_iou (273)
class TestVisualGroundingIoU:
    def test_happy_path_exact_partial_and_disjoint(self) -> None:
        _, fn = _load_eval("visual_grounding_iou")
        assert fn("", [0, 0, 10, 10], [0, 0, 10, 10], "")["score"] == 1.0
        partial = fn("", [0, 0, 10, 10], [5, 0, 15, 10], "")
        assert partial["score"] == pytest.approx(0.3333, abs=1e-4)
        assert fn("", [0, 0, 10, 10], [20, 20, 30, 30], "")["score"] == 0.0

    def test_empty_input_and_zero_area_union(self) -> None:
        _, fn = _load_eval("visual_grounding_iou")
        assert fn("", [], [], "")["status"] == "skipped"
        assert fn("", [0, 0, 0, 0], [0, 0, 0, 0], "")["score"] == 0.0

    def test_malformed_bbox_and_mismatched_lengths(self) -> None:
        _, fn = _load_eval("visual_grounding_iou")
        with pytest.raises(ValueError, match="Malformed bbox"):
            fn("", [0, 0, -5, 10], [0, 0, 10, 10], "")
        res = fn("", [[0, 0, 10, 10]], [[0, 0, 10, 10], [0, 0, 10, 10]], "")
        assert res["score"] == 0.5


# 7. weighted_efficiency_score (275)
class TestWeightedEfficiencyScore:
    def test_happy_path_passed_vs_failed_tasks(self) -> None:
        _, fn = _load_eval("weighted_efficiency_score")
        rows = [
            {"passed": True, "agent_steps": 5, "human_steps": 5},
            {"passed": True, "agent_steps": 10, "human_steps": 5},
            {"passed": False, "agent_steps": 5, "human_steps": 5},
        ]
        assert fn("", rows, "", "")["score"] == 0.5

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("weighted_efficiency_score")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_zero_steps_raises_value_error(self) -> None:
        _, fn = _load_eval("weighted_efficiency_score")
        with pytest.raises(ValueError, match="> 0"):
            fn("", [{"passed": True, "agent_steps": 0, "human_steps": 5}], "", "")


# 8. trajectory_length_ratio (279)
class TestTrajectoryLengthRatio:
    def test_happy_path_ratio_and_direction(self) -> None:
        _, fn = _load_eval("trajectory_length_ratio")
        assert fn("", {"agent_steps": 4, "human_steps": 5}, "", "")["score"] == 1.0
        assert fn("", {"agent_steps": 10, "human_steps": 5}, "", "")["score"] == 0.5
        assert fn("", {"agent_steps": 20, "human_steps": 5}, "", "")["score"] == 0.0
        assert fn("", [{"op": "a"}, {"op": "b"}], [{"op": "a"}], "")["score"] == 0.5

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("trajectory_length_ratio")
        res = fn("", [], [], "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_zero_human_steps_and_bad_max_ratio_raise(self) -> None:
        _, fn = _load_eval("trajectory_length_ratio")
        with pytest.raises(ValueError, match="human_steps > 0"):
            fn("", {"agent_steps": 5, "human_steps": 0}, "", "")
        with pytest.raises(ValueError, match="max_ratio"):
            fn("", {"agent_steps": 5, "human_steps": 5}, "", "", max_ratio=1.0)
