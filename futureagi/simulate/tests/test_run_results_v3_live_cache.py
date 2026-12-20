"""Caching of settled FAILED/CANCELLED runs on v3 run results; live runs stay uncached."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from simulate.services import (
    run_results_v3_page,
    run_results_v3_queries,
)
from simulate.services.run_results_v3_queries import (
    run_call_facets,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scoring import live_eval_specs
from simulate.views import run_results_v3 as v3_views

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _make_execution(
    organization,
    workspace,
    *,
    status: str,
    call_statuses: list[str],
    scoring_closed: bool = True,
):
    scenario = Scenarios.objects.create(
        name=f"Scenario-{status}",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name=f"Run-{status}",
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=status,
        completed_at=(
            timezone.now()
            if status
            in (
                TestExecution.ExecutionStatus.COMPLETED,
                TestExecution.ExecutionStatus.FAILED,
                TestExecution.ExecutionStatus.CANCELLED,
            )
            else None
        ),
    )
    calls = []
    for idx, call_status in enumerate(call_statuses):
        calls.append(
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                phone_number=f"+1230001{idx:03d}",
                status=call_status,
                call_metadata={
                    "harness_outcome_status": "passed",
                    "eval_completed": scoring_closed,
                },
            )
        )
    return execution, calls


def _default_query() -> dict:
    return {
        "page": 1,
        "page_size": 50,
        "ordering": "-started_at",
        "search": "",
        "filters": {},
        "group_by": "",
        "group_key": None,
    }


def _poll_page_and_facets(execution: TestExecution):
    live_evals = live_eval_specs(execution.run_test_id)
    calls_page = run_results_v3_page.run_calls_page(
        execution,
        _default_query(),
        [],
        lambda: run_calls_queryset(execution, live_evals=live_evals),
        live_evals,
    )
    facets_key, facets_timeout = run_results_v3_page.facets_cache_spec(
        execution,
        total=calls_page["execution_summary"]["total"],
        watermark=calls_page.get("watermark"),
    )
    facets = run_call_facets(
        lambda: v3_views._facet_rows(calls_page, execution, None, live_evals),
        lambda: v3_views._facet_calls(execution, None),
        facets_key,
        timeout=facets_timeout,
    )
    return calls_page, facets


@pytest.mark.parametrize(
    "status",
    [
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_terminal_failed_and_cancelled_runs_hit_rows_and_facets_cache(
    organization, workspace, status
):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=status,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
        ],
    )

    with (
        patch.object(
            run_results_v3_page,
            "scan_call_values",
            wraps=run_results_v3_page.scan_call_values,
        ) as scan_spy,
        patch.object(
            run_results_v3_queries,
            "_sub_goal_facet",
            wraps=run_results_v3_queries._sub_goal_facet,
        ) as facet_spy,
    ):
        page1, facets1 = _poll_page_and_facets(execution)
        page2, facets2 = _poll_page_and_facets(execution)

    assert page1["execution_rows_fresh"] is True
    assert page2["execution_rows_fresh"] is False
    assert scan_spy.call_count == 1
    assert facet_spy.call_count == 1
    assert facets1 == facets2


def _spies():
    return (
        patch.object(
            run_results_v3_page,
            "scan_call_values",
            wraps=run_results_v3_page.scan_call_values,
        ),
        patch.object(
            run_results_v3_queries,
            "_sub_goal_facet",
            wraps=run_results_v3_queries._sub_goal_facet,
        ),
    )


def test_failed_run_with_calls_in_flight_is_never_cached(organization, workspace):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.FAILED,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.ONGOING,
        ],
    )
    scan, facet = _spies()
    with scan as scan_spy, facet as facet_spy:
        page1, _ = _poll_page_and_facets(execution)
        page2, _ = _poll_page_and_facets(execution)

    assert page1["execution_rows_fresh"] is True
    assert page2["execution_rows_fresh"] is True
    assert scan_spy.call_count == 2
    assert facet_spy.call_count == 2
    key, _timeout = run_results_v3_page.facets_cache_spec(execution)
    assert key is None


@pytest.mark.parametrize(
    "status",
    [
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_stopped_run_with_finished_calls_still_scoring_is_never_cached(
    organization, workspace, status
):
    # A runner can fail or stop a run while evals of its finished calls are
    # open; those eval writes leave updated_at alone, so the page must not cache.
    execution, calls = _make_execution(
        organization,
        workspace,
        status=status,
        call_statuses=[CallExecution.CallStatus.COMPLETED],
        scoring_closed=False,
    )
    scan, facet = _spies()
    with scan as scan_spy, facet as facet_spy:
        _poll_page_and_facets(execution)
        _poll_page_and_facets(execution)
        assert scan_spy.call_count == 2
        assert facet_spy.call_count == 2
        assert run_results_v3_page.facets_cache_spec(execution)[0] is None

        # Scoring closes the way the eval writer does it: no updated_at move.
        call = calls[0]
        call.call_metadata = {**call.call_metadata, "eval_completed": True}
        call.save(update_fields=["call_metadata"])

        page3, _ = _poll_page_and_facets(execution)
        page4, _ = _poll_page_and_facets(execution)
    assert page3["execution_rows_fresh"] is True
    assert page4["execution_rows_fresh"] is False
    assert scan_spy.call_count == 3


@pytest.mark.parametrize(
    "status",
    [
        TestExecution.ExecutionStatus.RUNNING,
        TestExecution.ExecutionStatus.CANCELLING,
        TestExecution.ExecutionStatus.EVALUATING,
    ],
)
def test_live_run_is_never_cached(organization, workspace, status):
    execution, calls = _make_execution(
        organization,
        workspace,
        status=status,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.ONGOING,
        ],
    )
    scan, facet = _spies()
    with (
        scan as scan_spy,
        facet as facet_spy,
        patch.object(
            run_results_v3_page,
            "run_call_watermark",
            wraps=run_results_v3_page.run_call_watermark,
        ) as watermark_spy,
    ):
        _poll_page_and_facets(execution)
        # A metric write that leaves updated_at alone must still show at once.
        calls[0].duration_seconds = 600
        calls[0].save(update_fields=["duration_seconds"])
        page2, _ = _poll_page_and_facets(execution)

    assert page2["execution_rows_fresh"] is True
    assert scan_spy.call_count == 2
    assert facet_spy.call_count == 2
    # A live run pays no watermark aggregate either.
    assert watermark_spy.call_count == 0
    assert run_results_v3_page.facets_cache_spec(execution)[0] is None


def test_settled_cancelled_run_misses_when_a_call_changes(organization, workspace):
    execution, calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.CANCELLED,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.CANCELLED,
        ],
    )
    scan, facet = _spies()
    with scan as scan_spy, facet as facet_spy:
        page1, _ = _poll_page_and_facets(execution)
        assert page1["execution_rows_fresh"] is True

        CallExecution.objects.filter(pk=calls[1].pk).update(
            status=CallExecution.CallStatus.FAILED,
            updated_at=timezone.now() + timedelta(seconds=2),
        )

        page2, _ = _poll_page_and_facets(execution)
        assert page2["execution_rows_fresh"] is True
        assert scan_spy.call_count == 2
        assert facet_spy.call_count == 2

        page3, _ = _poll_page_and_facets(execution)
        assert page3["execution_rows_fresh"] is False
        assert scan_spy.call_count == 2


def test_settled_failed_run_caches_rows_and_facets_for_the_page_ttl(
    organization, workspace
):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.FAILED,
        call_statuses=[CallExecution.CallStatus.FAILED],
    )
    row_ttls: list[int] = []
    facet_ttls: list[int] = []
    orig_set_many = run_results_v3_page.cache.set_many
    orig_set = run_results_v3_queries.cache.set

    def _spy_set_many(data, timeout=None):
        row_ttls.append(timeout)
        return orig_set_many(data, timeout=timeout)

    def _spy_set(key, value, timeout=None):
        facet_ttls.append(timeout)
        return orig_set(key, value, timeout=timeout)

    with (
        patch.object(run_results_v3_page.cache, "set_many", side_effect=_spy_set_many),
        patch.object(run_results_v3_queries.cache, "set", side_effect=_spy_set),
    ):
        _poll_page_and_facets(execution)

    assert row_ttls == [run_results_v3_page.CACHE_TIMEOUT]
    assert facet_ttls == [run_results_v3_page.CACHE_TIMEOUT]


@pytest.mark.parametrize(
    "status",
    [
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_facets_key_carries_the_grading_rules_version(organization, workspace, status):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=status,
        call_statuses=[CallExecution.CallStatus.COMPLETED],
    )
    key, _timeout = run_results_v3_page.facets_cache_spec(execution, total=1)
    assert key is not None
    assert key.startswith(
        "simulate:v3:facets:outcomes-v7:"
        f"{run_results_v3_page.GRADING_RULES_VERSION}:{execution.id}:"
    )


def test_completed_run_facets_key_is_unchanged(organization, workspace):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.COMPLETED,
        call_statuses=[CallExecution.CallStatus.COMPLETED],
    )
    key, timeout = run_results_v3_page.facets_cache_spec(execution, total=1)
    assert key == (
        "simulate:v3:facets:outcomes-v7:"
        f"{run_results_v3_page.GRADING_RULES_VERSION}:{execution.id}"
        f":{execution.completed_at.timestamp()}:1"
    )
    assert timeout == 60 * 60


def test_cache_backend_errors_fail_open_for_rows_and_facets(
    organization, workspace, monkeypatch
):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.CANCELLED,
        call_statuses=[CallExecution.CallStatus.COMPLETED],
    )

    class _BrokenCache:
        def get(self, *args, **kwargs):
            raise RuntimeError("cache down")

        def get_many(self, *args, **kwargs):
            raise RuntimeError("cache down")

        def set(self, *args, **kwargs):
            raise RuntimeError("cache down")

        def set_many(self, *args, **kwargs):
            raise RuntimeError("cache down")

    broken = _BrokenCache()
    monkeypatch.setattr(run_results_v3_page, "cache", broken)
    monkeypatch.setattr(run_results_v3_queries, "cache", broken)

    page, facets = _poll_page_and_facets(execution)
    summaries = run_results_v3_page.run_outcome_summaries([execution])

    assert page["execution_summary"]["total"] == 1
    assert isinstance(facets, dict)
    assert execution.id in summaries


def test_run_outcome_summaries_caches_terminal_failed_and_cancelled_runs(
    organization, workspace
):
    failed_exec, _ = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.FAILED,
        call_statuses=[CallExecution.CallStatus.FAILED],
    )
    cancelled_exec, _ = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.CANCELLED,
        call_statuses=[CallExecution.CallStatus.CANCELLED],
    )

    with patch.object(
        run_results_v3_page,
        "run_calls_queryset",
        wraps=run_results_v3_page.run_calls_queryset,
    ) as qs_spy:
        first = run_results_v3_page.run_outcome_summaries([failed_exec, cancelled_exec])
        second = run_results_v3_page.run_outcome_summaries(
            [failed_exec, cancelled_exec]
        )

    assert qs_spy.call_count == 1
    assert first == second


def test_run_outcome_summaries_never_cache_a_running_run(organization, workspace):
    execution, _ = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.RUNNING,
        call_statuses=[CallExecution.CallStatus.ONGOING],
    )

    with patch.object(
        run_results_v3_page,
        "run_calls_queryset",
        wraps=run_results_v3_page.run_calls_queryset,
    ) as qs_spy:
        run_results_v3_page.run_outcome_summaries([execution])
        run_results_v3_page.run_outcome_summaries([execution])

    assert qs_spy.call_count == 2
