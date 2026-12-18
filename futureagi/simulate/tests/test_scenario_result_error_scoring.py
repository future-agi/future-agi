"""Tests for non-hosted error scoring in scenario_result and scenarios cache shapes."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from simulate.services.run_reliability_v3 import (
    HOSTED_INFRA_ERROR_OUTCOME,
    RUN_VERDICTS_CACHE_VERSION,
    SCENARIOS_CACHE_VERSION,
    build_reliability,
    run_verdicts_cache_shape,
    scenario_counts,
    scenario_result,
    scenarios_cache_shape,
)
from simulate.services.run_results_v3_page import (
    GRADING_RULES_VERSION,
    RUN_VERDICTS_SHAPE,
    SCENARIOS_SHAPE,
)


def _reliability_from_rows(rows, *, trials: int = 1, ended: bool = True):
    queryset = MagicMock()
    values = queryset.order_by.return_value.annotate.return_value.values_list
    values.return_value.iterator.return_value = iter(rows)
    return build_reliability(queryset, trials=trials, ended=ended)


def test_non_hosted_error_calls_count_as_failed_for_50_percent_pass_rate():
    # 5 passed + 5 non-hosted errored calls -> 50% pass rate and 5 failed.
    results = [scenario_result(["passed"], ended=True) for _ in range(5)] + [
        scenario_result(["error"], ended=True) for _ in range(5)
    ]
    counts = scenario_counts(results)
    assert counts["scenarios_passed"] == 5
    assert counts["scenarios_failed"] == 5
    assert counts["scenarios_not_scored"] == 0
    assert counts["scenario_pass_rate"] == 50.0

    rows = [
        (f"pass-{i}", f"s-pass-{i}", f"Pass {i}", "passed", 1, True, None, False)
        for i in range(5)
    ] + [
        (f"err-{i}", f"s-err-{i}", f"Err {i}", "error", 1, True, None, False)
        for i in range(5)
    ]
    reliability = _reliability_from_rows(rows, trials=1, ended=True)
    assert reliability["consistent_pass"] == 5
    assert reliability["scenarios_failed"] == 5
    assert reliability["not_scored"] == 0
    assert reliability["scenario_pass_rate"] == 50.0


def test_hosted_infrastructure_errors_remain_not_scored():
    assert scenario_result([HOSTED_INFRA_ERROR_OUTCOME], ended=True) == "not_scored"
    assert (
        scenario_result([HOSTED_INFRA_ERROR_OUTCOME, "no_score"], ended=True)
        == "not_scored"
    )

    rows = [
        (f"pass-{i}", f"s-pass-{i}", f"Pass {i}", "passed", 1, True, None, False)
        for i in range(5)
    ] + [
        (
            f"infra-{i}",
            f"s-infra-{i}",
            f"Infra {i}",
            "error",
            1,
            True,
            "sandbox_failed",
            True,
        )
        for i in range(5)
    ]
    reliability = _reliability_from_rows(rows, trials=1, ended=True)
    assert reliability["consistent_pass"] == 5
    assert reliability["scenarios_failed"] == 0
    assert reliability["not_scored"] == 5
    assert reliability["scenario_pass_rate"] == 100.0


@pytest.mark.parametrize(
    "outcomes",
    [
        ["inconclusive"],
        ["cancelled"],
        ["no_score"],
        ["inconclusive", "cancelled", "no_score"],
        [HOSTED_INFRA_ERROR_OUTCOME, "inconclusive"],
    ],
)
def test_inconclusive_cancelled_and_no_score_remain_not_scored(outcomes):
    assert scenario_result(outcomes, ended=True) == "not_scored"


def test_scenarios_and_run_verdicts_cache_shape_version_bumped():
    assert SCENARIOS_CACHE_VERSION == "v6"
    assert RUN_VERDICTS_CACHE_VERSION == "v3"
    assert scenarios_cache_shape() == f"scenarios:v6:{GRADING_RULES_VERSION}"
    assert run_verdicts_cache_shape() == f"run-verdicts:v3:{GRADING_RULES_VERSION}"
    assert scenarios_cache_shape() != SCENARIOS_SHAPE
    assert run_verdicts_cache_shape() != RUN_VERDICTS_SHAPE
