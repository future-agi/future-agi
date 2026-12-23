"""Incremental MVCC-versioned scanning for live/running v3 run results polls."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services import run_results_v3_scan as scan_module
from simulate.services.run_results_v3_page import run_calls_page
from simulate.services.run_results_v3_queries import run_calls_queryset
from simulate.services.run_results_v3_scan import scan_call_values
from simulate.services.run_results_v3_scoring import live_eval_specs

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _make_running_execution(organization, workspace, count: int = 4):
    scenario = Scenarios.objects.create(
        name="Incremental Poll Scenario",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Incremental Poll Run",
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    now = timezone.now()
    calls = [
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number=f"+1230002{idx:03d}",
            status=(
                CallExecution.CallStatus.COMPLETED
                if idx < count - 1
                else CallExecution.CallStatus.ONGOING
            ),
            started_at=now - timedelta(seconds=(count - idx) * 10),
            duration_seconds=30 + idx,
            call_metadata={"harness_outcome_status": "passed", "eval_completed": True},
        )
        for idx in range(count)
    ]
    return execution, scenario, calls


def test_unchanged_live_poll_skips_heavy_rescan(organization, workspace):
    execution, _scenario, _calls = _make_running_execution(organization, workspace, 5)

    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        first = scan_call_values(execution, [])
        assert db_scan.call_count == 1
        assert db_scan.call_args.kwargs["call_ids"] is None

        with CaptureQueriesContext(connection) as poll_queries:
            second = scan_call_values(execution, [])

    assert db_scan.call_count == 1
    assert second == first
    # Only HostedHarnessJob lookup + lightweight MVCC version scan execute; no JSONB detoast.
    assert not any(
        "jsonb_path_query_first" in q["sql"] for q in poll_queries.captured_queries
    )


def test_single_call_update_skipping_updated_at_rescans_only_changed_call(
    organization, workspace
):
    execution, _scenario, calls = _make_running_execution(organization, workspace, 5)
    initial = scan_call_values(execution, [])
    assert len(initial) == 5

    # Update a single call without touching updated_at (the live-writer pattern).
    target = calls[1]
    target.duration_seconds = 999
    target.save(update_fields=["duration_seconds"])

    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        updated = scan_call_values(execution, [])

    assert db_scan.call_count == 1
    assert db_scan.call_args.kwargs["call_ids"] == [str(target.id)]
    by_id = {row["id"]: row for row in updated}
    assert by_id[str(target.id)]["duration_seconds"] == 999
    for other in calls:
        if other.id != target.id:
            assert by_id[str(other.id)]["duration_seconds"] == other.duration_seconds


def test_queryset_eval_update_rescans_only_changed_call_and_updates_outcome(
    organization, workspace
):
    execution, _scenario, calls = _make_running_execution(organization, workspace, 3)
    template = EvalTemplate.objects.create(
        name="Pass Check",
        organization=organization,
        config={"output": "Pass/Fail"},
    )
    eval_cfg = SimulateEvalConfig.objects.create(
        run_test=execution.run_test,
        eval_template=template,
        name="Pass Check",
    )
    columns = [{"id": str(eval_cfg.id), "name": "Pass Check"}]
    live_evals = live_eval_specs(execution.run_test_id)

    before = scan_call_values(execution, columns, live_evals=live_evals)
    assert len(before) == 3

    target = calls[0]
    CallExecution.objects.filter(pk=target.pk).update(
        eval_outputs={str(eval_cfg.id): {"output": "Failed", "status": "completed"}}
    )

    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        after = scan_call_values(execution, columns, live_evals=live_evals)

    assert db_scan.call_count == 1
    assert db_scan.call_args.kwargs["call_ids"] == [str(target.id)]
    by_id = {row["id"]: row for row in after}
    assert by_id[str(target.id)]["result_outcome"] == "failed"


def test_added_and_deleted_calls_are_reflected_incrementally(organization, workspace):
    execution, scenario, calls = _make_running_execution(organization, workspace, 3)
    first = scan_call_values(execution, [])
    assert len(first) == 3

    added = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+1230002999",
        status=CallExecution.CallStatus.ONGOING,
        started_at=timezone.now() + timedelta(seconds=30),
        duration_seconds=12,
        call_metadata={"harness_outcome_status": "passed", "eval_completed": True},
    )
    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        after_add = scan_call_values(execution, [])

    assert db_scan.call_count == 1
    assert db_scan.call_args.kwargs["call_ids"] == [str(added.id)]
    assert [row["id"] for row in after_add][0] == str(added.id)
    assert len(after_add) == 4

    # Soft-deleting a call drops it without rescanning surviving calls.
    CallExecution.objects.filter(pk=calls[0].pk).update(deleted=True)
    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        after_delete = scan_call_values(execution, [])

    assert db_scan.call_count == 0
    assert len(after_delete) == 3
    assert str(calls[0].id) not in {row["id"] for row in after_delete}


def test_scenario_edit_invalidates_matching_calls(organization, workspace):
    execution, scenario, _calls = _make_running_execution(organization, workspace, 2)
    before = scan_call_values(execution, [])
    assert all(row["result_goal"] == "Incremental Poll Scenario" for row in before)

    scenario.name = "Renamed Scenario Goal"
    scenario.save(update_fields=["name"])

    after = scan_call_values(execution, [])
    assert all(row["result_goal"] == "Renamed Scenario Goal" for row in after)


def test_ordering_switch_reuses_cached_rows_without_rescan(organization, workspace):
    execution, _scenario, _calls = _make_running_execution(organization, workspace, 4)
    desc_rows = scan_call_values(execution, [], ordering="-started_at")

    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        asc_rows = scan_call_values(execution, [], ordering="started_at")

    assert db_scan.call_count == 0
    assert [row["id"] for row in asc_rows] == list(
        reversed([row["id"] for row in desc_rows])
    )


def test_execution_status_change_misses_incremental_cache(organization, workspace):
    execution, _scenario, _calls = _make_running_execution(organization, workspace, 2)
    scan_call_values(execution, [])

    execution.status = TestExecution.ExecutionStatus.CANCELLING
    execution.save(update_fields=["status"])

    with patch.object(
        scan_module, "_scan_rows_from_db", wraps=scan_module._scan_rows_from_db
    ) as db_scan:
        scan_call_values(execution, [])

    assert db_scan.call_count == 1
    assert db_scan.call_args.kwargs["call_ids"] is None


def test_incremental_scan_cache_errors_fail_open(organization, workspace, monkeypatch):
    execution, _scenario, _calls = _make_running_execution(organization, workspace, 2)

    class _BrokenCache:
        def get(self, *args, **kwargs):
            raise RuntimeError("cache unavailable")

        def set(self, *args, **kwargs):
            raise RuntimeError("cache unavailable")

    monkeypatch.setattr(scan_module, "cache", _BrokenCache())
    live_evals = live_eval_specs(execution.run_test_id)
    page = run_calls_page(
        execution,
        {
            "page": 1,
            "page_size": 50,
            "ordering": "-started_at",
            "search": "",
            "filters": {},
            "group_by": "",
            "group_key": None,
        },
        [],
        lambda: run_calls_queryset(execution, live_evals=live_evals),
        live_evals,
    )
    assert page["count"] == 2
    assert page["execution_rows_fresh"] is True


@pytest.mark.parametrize(
    "terminal_status",
    [
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_terminal_statuses_skip_incremental_scan_cache(
    organization, workspace, terminal_status
):
    execution, _scenario, _calls = _make_running_execution(organization, workspace, 2)
    execution.status = terminal_status
    execution.save(update_fields=["status"])

    with patch.object(scan_module.cache, "set") as cache_set:
        rows = scan_call_values(execution, [])

    assert len(rows) == 2
    assert cache_set.call_count == 0
