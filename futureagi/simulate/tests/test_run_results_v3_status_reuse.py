"""Single-request row reuse for status-only filters on v3 run results."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from simulate.services import run_results_v3_page
from simulate.services.run_results_v3_queries import (
    apply_run_call_query,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scoring import live_eval_specs

pytestmark = [pytest.mark.django_db]


def _make_running_execution(organization, workspace):
    scenario = Scenarios.objects.create(
        name="Status Reuse Scenario",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Status Reuse Run",
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    passed_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+1230002001",
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={"harness_outcome_status": "passed", "eval_completed": True},
    )
    failed_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+1230002002",
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={"harness_outcome_status": "failed", "eval_completed": True},
    )
    ongoing_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+1230002003",
        status=CallExecution.CallStatus.ONGOING,
        call_metadata={"eval_completed": False},
    )
    return execution, passed_call, failed_call, ongoing_call


def _query(filters: dict, ordering: str = "-started_at") -> dict:
    return {
        "page": 1,
        "page_size": 50,
        "ordering": ordering,
        "search": "",
        "filters": filters,
        "group_by": "",
        "group_key": None,
    }


def test_status_only_filter_reuses_single_scan_without_orm_rescan(
    organization, workspace
):
    execution, passed_call, failed_call, _ongoing_call = _make_running_execution(
        organization, workspace
    )
    live_evals = live_eval_specs(execution.run_test_id)

    with (
        patch.object(
            run_results_v3_page,
            "scan_call_values",
            wraps=run_results_v3_page.scan_call_values,
        ) as scan_spy,
        patch.object(
            run_results_v3_page,
            "_call_values",
            wraps=run_results_v3_page._call_values,
        ) as orm_spy,
    ):
        page = run_results_v3_page.run_calls_page(
            execution,
            _query({"status": ["passed"]}),
            [],
            lambda: run_calls_queryset(execution, live_evals=live_evals),
            live_evals,
        )

    assert scan_spy.call_count == 1
    assert orm_spy.call_count == 0
    assert page["execution_rows_fresh"] is True
    assert [row["id"] for row in page["rows"]] == [str(passed_call.id)]
    assert page["execution_summary"]["total"] == 3
    assert page["status_counts"]["passed"] == 1
    assert page["status_counts"]["failed"] == 1
    assert str(failed_call.id) not in page["page_ids"]


def test_status_not_filter_reuses_single_scan_and_keeps_other_outcomes(
    organization, workspace
):
    execution, passed_call, failed_call, ongoing_call = _make_running_execution(
        organization, workspace
    )
    live_evals = live_eval_specs(execution.run_test_id)

    query = _query({"status_not": ["failed"]})
    with (
        patch.object(
            run_results_v3_page,
            "scan_call_values",
            wraps=run_results_v3_page.scan_call_values,
        ) as scan_spy,
        patch.object(
            run_results_v3_page,
            "_call_values",
            wraps=run_results_v3_page._call_values,
        ) as orm_spy,
    ):
        page = run_results_v3_page.run_calls_page(
            execution,
            query,
            [],
            lambda: run_calls_queryset(execution, live_evals=live_evals),
            live_evals,
        )

    assert scan_spy.call_count == 1
    assert orm_spy.call_count == 0
    ids = [row["id"] for row in page["rows"]]
    expected_ids = [
        str(call_id)
        for call_id in apply_run_call_query(
            run_calls_queryset(execution, live_evals=live_evals), query
        ).values_list("id", flat=True)
    ]
    assert str(failed_call.id) not in ids
    assert ids == expected_ids
