"""Regression tests for terminal and live watermark caching on v3 run results."""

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


def _make_execution(organization, workspace, *, status: str, call_statuses: list[str]):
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
                call_metadata={"harness_outcome_status": "passed"},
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


def test_terminal_failed_run_with_active_calls_uses_short_live_ttl(
    organization, workspace
):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.FAILED,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.ONGOING,
        ],
    )
    recorded_timeouts: list[int] = []
    orig_set_many = run_results_v3_page.cache.set_many

    def _spy_set_many(data, timeout=None):
        recorded_timeouts.append(timeout)
        return orig_set_many(data, timeout=timeout)

    with patch.object(run_results_v3_page.cache, "set_many", side_effect=_spy_set_many):
        _poll_page_and_facets(execution)

    assert recorded_timeouts == [run_results_v3_page.LIVE_CACHE_TIMEOUT]


def test_running_run_reuses_cached_rows_and_facets_when_watermark_unchanged(
    organization, workspace
):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.RUNNING,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.ONGOING,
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
    assert page1["execution_summary"] == page2["execution_summary"]
    assert facets1 == facets2


def test_running_run_cache_misses_when_call_updates(organization, workspace):
    execution, calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.RUNNING,
        call_statuses=[
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.ONGOING,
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
        page1, _facets1 = _poll_page_and_facets(execution)
        assert page1["execution_rows_fresh"] is True
        assert scan_spy.call_count == 1
        assert facet_spy.call_count == 1

        # Advance the ongoing call -> watermark changes -> both caches must miss.
        CallExecution.objects.filter(pk=calls[1].pk).update(
            status=CallExecution.CallStatus.COMPLETED,
            updated_at=timezone.now() + timedelta(seconds=2),
        )

        page2, _facets2 = _poll_page_and_facets(execution)
        assert page2["execution_rows_fresh"] is True
        assert scan_spy.call_count == 2
        assert facet_spy.call_count == 2


def test_live_cache_uses_short_ttl_on_rows_and_facets(organization, workspace):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.RUNNING,
        call_statuses=[CallExecution.CallStatus.ONGOING],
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

    assert row_ttls == [run_results_v3_page.LIVE_CACHE_TIMEOUT]
    assert facet_ttls == [run_results_v3_page.LIVE_CACHE_TIMEOUT]


def test_cache_backend_errors_fail_open_for_rows_and_facets(
    organization, workspace, monkeypatch
):
    execution, _calls = _make_execution(
        organization,
        workspace,
        status=TestExecution.ExecutionStatus.RUNNING,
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

    assert page["execution_summary"]["total"] == 1
    assert isinstance(facets, dict)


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
