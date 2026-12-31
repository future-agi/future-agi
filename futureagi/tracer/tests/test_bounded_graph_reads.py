"""What a graph response may say, and what the graph views answer on a failure.

The reads themselves run on a store in
``tracer/services/trajectdb/query_builders/tests/test_graph_contract_live.py``.
"""

import inspect

import pytest

from tracer.services.trajectdb import graph_dispatch


@pytest.mark.unit
def test_graph_response_contract_distinguishes_sampled_from_degraded():
    from tracer.serializers.filters import ObserveGraphDataResultSerializer

    complete = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
        }
    )
    degraded = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [],
            "query_complete": False,
            "query_status": "degraded",
            "query_error_code": "sample_limit",
        }
    )
    sampled = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [
                {
                    "timestamp": "2026-08-03T00:00:00Z",
                    "value": 12,
                    "primary_traffic": 1,
                }
            ],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_sampled": True,
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 8,
        }
    )
    invalid_sampled_data = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [
                {
                    "timestamp": "2026-08-03T00:00:00Z",
                    "value": 999,
                    "primary_traffic": 999,
                }
            ],
            "query_complete": False,
            "query_status": "degraded",
            "query_error_code": "sample_limit",
        }
    )
    incomplete_sample_coverage = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 1,
        }
    )
    assert complete.is_valid(), complete.errors
    assert degraded.is_valid(), degraded.errors
    assert sampled.is_valid(), sampled.errors
    assert not invalid_sampled_data.is_valid()
    assert "data" in invalid_sampled_data.errors
    assert not incomplete_sample_coverage.is_valid()
    assert "query_sampling_strata_completed" in incomplete_sample_coverage.errors


@pytest.mark.unit
@pytest.mark.parametrize("allow_sampled", [False, True])
def test_a_graph_of_sampled_points_is_never_publishable(allow_sampled):
    graph = graph_dispatch.enforce_exact_graph_data_contract(
        {
            "metric_name": "latency",
            "data": [{"timestamp": "2026-08-03T00:00:00Z", "value": 999}],
            "query_complete": False,
            "query_status": "sampled",
        }
    )
    assert not graph_dispatch.graph_payload_is_publishable(
        graph, allow_sampled=allow_sampled
    )


@pytest.mark.unit
def test_graph_views_read_the_store_and_tell_nothing_of_a_failure():
    from tracer.views.observation_span import ObservationSpanView
    from tracer.views.trace import TraceView

    for view in (TraceView, ObservationSpanView):
        source = inspect.getsource(view.get_graph_methods)
        assert "TraceViewQueryService()" in source
        assert "_system_metric_graph_postgres" not in source
        assert "str(e)" not in source
        # The sole exception text exposed here is the typed principal-context
        # validation error returned as a 400. The store's and unexpected server
        # failures keep the static public message below.
        assert source.count("str(exc)") == 1
        principal_handler = source.split(
            "except FilterPrincipalContextError as exc:", 1
        )[1]
        assert "bad_request(str(exc))" in principal_handler
        assert '"Graph data could not be loaded"' in source
        assert "isinstance(exc, BoundedGraphReadError)" in source
        assert "raise" in source


@pytest.mark.unit
def test_graph_namespace_validation_never_exposes_parser_exception_text():
    from tracer.views.observation_span import ObservationSpanView
    from tracer.views.project import ProjectView
    from tracer.views.trace import TraceView
    from tracer.views.trace_session import TraceSessionView

    graph_methods = (
        TraceView.get_graph_methods,
        ObservationSpanView.get_graph_methods,
        TraceSessionView.get_session_graph_data,
        ProjectView.get_users_aggregate_graph_data,
    )
    for method in graph_methods:
        source = inspect.getsource(method)
        namespace_handler = source.split("except ValueError:", 1)[1].split(
            "metric_type =", 1
        )[0]
        assert '"property_id is not valid for this graph endpoint"' in (
            namespace_handler
        )
        assert "str(" not in namespace_handler
