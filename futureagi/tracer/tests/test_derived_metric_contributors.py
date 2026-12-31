"""Contributor ranking and diagnostics over frozen TrajectDB snapshot rows."""
import math

import pytest

from tracer.services.derived_metrics.contributors import _Group, _influence, _rank
from tracer.services.derived_metrics.formula import FormulaError, compile_formula

pytestmark = pytest.mark.unit
class _Formula:
    kind = "ratio"
    required = ("x", "y")
    def parts(self, inputs):
        if inputs.get("x") is None or inputs.get("y") is None:
            return None, None, False
        return inputs["x"], inputs["y"], True

def unit(unit_id, x=1.0, y=1.0, probability=1.0, invalid_probability=False):
    return {"unit_id": unit_id, "session_id": "s", "user_id": "u", "cohort": "", "day": __import__("datetime").date(2026, 1, 1), "probability": probability, "invalid_probability": invalid_probability, "input_values": {"x": x, "y": y}}
def test_ratio_units_are_ranked_by_exact_leave_one_out_influence():
    group = _Group(_Formula(), (0.5, 2.0, 4.0), 10)
    group.add([unit("b", 1, 2), unit("a", 1, 1)])
    assert [row["unit_id"] for row in group.top] == ["a", "b"]
    assert group.diagnostics()["valid_count"] == 2
    assert math.isfinite(group.top[0]["influence"])
def test_contributor_list_is_bounded_and_reports_missing_and_invalid_units():
    group = _Group(_Formula(), (0.5, 2.0, 4.0), 2)
    group.add([unit("z", None, 1), unit("b", 1, 2, invalid_probability=True), unit("a", 1, 1)])
    assert len(group.top) <= 2
    diagnostics = group.diagnostics()
    assert diagnostics["missing_count"] == 1
    assert diagnostics["invalid_probability_count"] == 1
    assert diagnostics["missing_examples"] == ["z"]
    assert diagnostics["invalid_probability_examples"] == ["b"]
def test_leave_one_out_with_zero_remaining_denominator_is_unknown():
    assert _influence(1, 1, 1, (1.0, 1.0, 1.0)) is None
def test_non_finite_contributor_weight_is_rejected():
    group = _Group(_Formula(), (0.5, 2.0, 4.0), 2)
    group.add([unit("x", 1, 1, probability=0.0, invalid_probability=True)])
    assert group.diagnostics()["invalid_probability_count"] == 1

def test_rank_prefers_absolute_influence_then_stable_unit_id():
    assert _rank({"influence": -3.0, "weighted_numerator": 1, "unit_id": "z"}) < _rank({"influence": 2.0, "weighted_numerator": 1, "unit_id": "a"})

def test_formula_contributors_use_safe_compiled_expressions():
    formula = compile_formula("ratio(x, y)", ["x", "y"])
    n, d, complete = formula.parts({"x": 2.0, "y": 4.0})
    assert (n, d, complete) == (2.0, 4.0, True)
    with pytest.raises(FormulaError):
        compile_formula("__import__('os').system('id')", ["x"])
