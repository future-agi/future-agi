"""Every summary cached from graded verdicts carries the grading rules version, so the run page and the lists
miss together when the rules change."""

from __future__ import annotations

from unittest import mock

import pytest
from django.core.cache import cache

from simulate.models import RunTest, Scenarios, TestExecution
from simulate.models.test_execution import CallExecution
from simulate.services import run_results_v3_page
from simulate.services.run_results_v3_page import (
    GRADING_RULES_VERSION,
    RUN_SUMMARY_SHAPE,
    RUN_VERDICTS_SHAPE,
    SCENARIOS_SHAPE,
    TRIALS_SHAPE,
)


@pytest.mark.parametrize(
    "shape", [RUN_SUMMARY_SHAPE, RUN_VERDICTS_SHAPE, TRIALS_SHAPE, SCENARIOS_SHAPE]
)
def test_each_graded_shape_ends_with_the_grading_rules_version(shape):
    assert shape.endswith(GRADING_RULES_VERSION)
    assert shape.rsplit(":", 1)[1] == GRADING_RULES_VERSION


@pytest.fixture
def completed_run(organization, workspace):
    scenario = Scenarios.objects.create(
        name="Refund", source="test", organization=organization, workspace=workspace
    )
    run_test = RunTest.objects.create(
        name="Grading shape run", organization=organization, workspace=workspace
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    for outcome in ("passed", "failed"):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number="+1230001111",
            status="completed",
            call_metadata={"harness_outcome_status": outcome},
        )
    return execution


def _shapes_read_by(read):
    with mock.patch.object(
        run_results_v3_page, "_cache_key", wraps=run_results_v3_page._cache_key
    ) as spy:
        read()
    return {call.kwargs["shape"] for call in spy.call_args_list}


@pytest.mark.django_db
def test_run_page_and_list_readers_cache_under_the_shared_grading_shapes(
    completed_run,
):
    from simulate.services.run_reliability_v3 import (
        run_verdict_summaries,
        scenario_summaries,
        trial_passes,
    )

    executions = [completed_run]

    assert _shapes_read_by(
        lambda: run_results_v3_page.run_outcome_summaries(executions)
    ) == {RUN_SUMMARY_SHAPE}
    assert _shapes_read_by(lambda: run_verdict_summaries(executions)) == {
        RUN_VERDICTS_SHAPE
    }
    assert _shapes_read_by(lambda: trial_passes(executions)) == {TRIALS_SHAPE}
    trials = trial_passes(executions)
    assert _shapes_read_by(lambda: scenario_summaries(executions, trials)) == {
        SCENARIOS_SHAPE
    }


@pytest.mark.django_db
def test_verdicts_cached_under_the_earlier_grading_rules_are_not_served(completed_run):
    rows_key = run_results_v3_page._cache_key(completed_run, {}, [], shape="calls:v15")
    summary_key = run_results_v3_page._cache_key(
        completed_run, {}, [], shape="run-summary:v6"
    )
    cache.set_many(
        {
            rows_key: ["earlier"],
            run_results_v3_page._stamp_key(rows_key): "earlier",
            summary_key: "earlier",
        },
        timeout=60,
    )

    rows = run_results_v3_page.cached_execution_rows(
        [completed_run], {completed_run.id: []}
    )[completed_run.id]
    summary = run_results_v3_page.run_outcome_summaries([completed_run])[
        completed_run.id
    ]

    assert len(rows) == 2
    assert summary != "earlier"
