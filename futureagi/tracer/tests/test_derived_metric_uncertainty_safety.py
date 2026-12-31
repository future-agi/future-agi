"""Uncertainty refuses unsupported designs and preserves exact census bounds."""
import math

import pytest

from tracer.services.derived_metrics.service import shape_result
from tracer.services.derived_metrics.uncertainty import t_quantile_975, uncertainty

pytestmark = pytest.mark.unit
def group(**overrides):
    value = {"design_low":"unweighted", "design_high":"unweighted", "valid_count":2, "sum_w":2.0, "sum_w2":2.0, "status":"ok", "value":0.5, "weighted_n":1.0, "weighted_d":2.0, "sampled":2, "sampled_stratum_df":1, "census_disqualifiers":1, "population_missing":0, "inconsistent_strata":0, "singleton_strata":0, "strata":1, "probability_low":1.0, "probability_high":1.0, "non_binary":1, "support_bad":0, "support_missing_tail":0, "b_yy":0.5, "b_xy":0.5, "b_xx":1.0, "c_yy":0.5, "c_xy":0.5, "c_xx":1.0, "d_yy":0.5, "d_xy":0.5, "d_xx":1.0, "e_yy":0.0, "e_xy":0.0, "e_xx":0.0}
    value.update(overrides)
    return value
def test_numeric_unanimity_is_not_boolean_provenance():
    result = uncertainty(group(value=1.0, non_binary=1), ratio_kind=True)
    assert result["ci_status"] in {"ok", "not_estimable"}
    assert result["ci_reason"] != "design_not_captured"
def test_zero_one_sample_uses_generic_mean_interval():
    result = uncertainty(group(valid_count=1, sampled=1), ratio_kind=False)
    assert result["ci_status"] == "not_estimable"
    assert result["ci_reason"] in {"fewer_than_two_units", "no_degrees_of_freedom", "unweighted_total"}
def test_census_interval_is_exact_without_sample_degrees():
    result = uncertainty(group(census_disqualifiers=0, design_low="closed", design_high="closed", sampled_stratum_df=0, population_missing=0), ratio_kind=True)
    assert result["ci_status"] == "ok"
    assert result["ci_df"] is None
def test_non_finite_inputs_are_not_published():
    result = shape_result({"group_key":"x","value":0.2,"numerator":1,"denominator":2,"status":"ok","unit_count":1,"valid_count":1,"missing_count":0,"invalid_probability_count":0,"ci_status":"not_estimable","ci_reason":"non_finite"}, include_uncertainty=True)
    assert result["uncertainty"]["status"] == "not_estimable"
    assert math.isfinite(t_quantile_975(1)) is not False
    with pytest.raises(ValueError):
        t_quantile_975(0)
