"""Boundary and monitor safety for native derived-metric results."""
import math
from fractions import Fraction
from types import SimpleNamespace

import pytest

from tracer.services.derived_metrics.formula import compile_formula
from tracer.services.derived_metrics.integrations import monitor_comparison_value
from tracer.services.derived_metrics.service import shape_result

pytestmark = pytest.mark.unit
BASE = {"group_key":"", "value":0.5, "numerator":1.0, "denominator":2.0, "status":"ok", "unit_count":2, "valid_count":2, "missing_count":0, "invalid_probability_count":0}
def test_large_census_cannot_supply_boundary_evidence():
    row = shape_result({**BASE, "ci_status":"not_estimable", "ci_reason":"unstable_variance"}, include_uncertainty=True)
    assert row["uncertainty"]["status"] == "not_estimable"
    assert row["uncertainty"]["ci_low"] is None
    assert row["uncertainty"]["ci_high"] is None
def test_fixed_population_draw_preserves_mixed_boundary_as_unknown():
    formula = compile_formula("ratio(success, total)", ["success", "total"])
    assert formula.rate_eligible is False
    assert formula.parts({"success": 0.0, "total": 0.0})[2] is True
    assert formula.parts({"success": None, "total": 1.0})[2] is False
def test_fraction_and_non_finite_inputs_never_become_confident_monitor_values():
    monitor = SimpleNamespace(alert_when="confident", threshold_operator="greater_than")
    assert monitor_comparison_value(monitor, {"value": 0.5, "uncertainty": {"status":"not_estimable", "ci_low":0.4, "ci_high":0.6}}) is None
    assert monitor_comparison_value(monitor, {"value": math.nan, "uncertainty": {"status":"ok", "ci_low":0.4, "ci_high":0.6}}) is None
    assert Fraction(1, 3) < 1

def test_confident_monitor_uses_conservative_boundary():
    monitor = SimpleNamespace(alert_when="confident", threshold_operator="greater_than")
    assert monitor_comparison_value(monitor, {"value":0.8, "uncertainty":{"status":"ok", "ci_low":0.7, "ci_high":0.9}}) == 0.7
    monitor.threshold_operator = "less_than"
    assert monitor_comparison_value(monitor, {"value":0.2, "uncertainty":{"status":"ok", "ci_low":0.1, "ci_high":0.3}}) == 0.3
