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


def test_verdict_outcome_for_row_and_run_scenario_totals_respect_environment_errors():
    from simulate.services.run_reliability_v3 import (
        run_scenario_totals,
        verdict_outcome_for_row,
    )

    env_err_row = {
        "result_scenario_ref": "sc-env",
        "result_outcome": "error",
        "result_environment_error": True,
    }
    agent_err_row = {
        "result_scenario_ref": "sc-agent",
        "result_outcome": "error",
        "result_environment_error": False,
    }
    pass_row = {
        "result_scenario_ref": "sc-pass",
        "result_outcome": "passed",
        "result_environment_error": False,
    }

    assert verdict_outcome_for_row(env_err_row) == HOSTED_INFRA_ERROR_OUTCOME
    assert verdict_outcome_for_row(agent_err_row) == "error"
    assert verdict_outcome_for_row(pass_row) == "passed"

    totals = run_scenario_totals([env_err_row, agent_err_row, pass_row], ended=True)
    assert totals["scenarios_total"] == 3
    assert totals["scenarios_passed"] == 1
    assert totals["scenarios_failed"] == 1
    assert totals["scenarios_not_scored"] == 1
    assert totals["scenario_pass_rate"] == 50.0


def test_scenario_page_and_compare_scenario_result_respect_environment_errors():
    from simulate.services.run_compare_page import _scenario_result
    from simulate.services.run_results_v3_page import SCENARIO_METRICS, scenario_page

    metric_fields = dict.fromkeys(SCENARIO_METRICS.values(), None)
    rows = [
        {
            "id": "call-env",
            "result_scenario_ref": "sc-env",
            "result_scenario_name": "Env error",
            "result_goal": "",
            "result_trial_index": 1,
            "result_outcome": "error",
            "result_environment_error": True,
            **metric_fields,
        },
        {
            "id": "call-agent",
            "result_scenario_ref": "sc-agent",
            "result_scenario_name": "Agent error",
            "result_goal": "",
            "result_trial_index": 1,
            "result_outcome": "error",
            "result_environment_error": False,
            **metric_fields,
        },
    ]
    page = {"execution_rows": list(reversed(rows)), "rows": rows, "count": 2}
    query = {
        "page": 1,
        "page_size": 25,
        "sort_by": None,
        "sort_dir": "desc",
        "group_by": None,
        "filters": {},
    }
    sp = scenario_page(page, query, [], ended=True)
    by_key = {one["scenario_key"]: one for one in sp["scenarios"]}
    assert by_key["sc-env"]["result"] == "not_scored"
    assert by_key["sc-env"]["trials_scored"] == 0
    assert by_key["sc-agent"]["result"] == "failed"
    assert by_key["sc-agent"]["trials_scored"] == 1
    assert sp["result_counts"]["not_scored"] == 1
    assert sp["result_counts"]["failed"] == 1

    facts = {
        "call-env": {"trial_index": 1},
        "call-agent": {"trial_index": 1},
    }
    values = {row["id"]: row for row in rows}
    env_cmp = _scenario_result(["call-env"], facts, values, ended=True)
    agent_cmp = _scenario_result(["call-agent"], facts, values, ended=True)
    assert env_cmp["result"] == "not_scored"
    assert env_cmp["trials_scored"] == 0
    assert agent_cmp["result"] == "failed"
    assert agent_cmp["trials_scored"] == 1
