"""Exact direct-write and async-snapshot contracts for Agent Graph."""

from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tracer.services.trajectdb.query_builders.agent_graph import (
    AgentGraphQueryBuilderV2,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
WORKSPACE = SimpleNamespace(id=WORKSPACE_ID)
FINAL_STATUS_FILTER = {
    "column_id": "final_status",
    "display_name": "final_status",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["Rechazado"],
        "col_type": "SPAN_ATTRIBUTE",
    },
}
PROFILE_FILTER = {
    "column_id": "profile",
    "filter_config": {
        "filter_type": "map",
        "filter_op": "contains",
        "filter_value": {"tier": "gold", "enabled": True},
        "col_type": "SPAN_ATTRIBUTE",
    },
}


def _complete_payload():
    return {
        "nodes": [],
        "edges": [],
        "path_edges": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }


def _call_agent_graph(
    monkeypatch,
    *,
    side_effect=None,
    refresh=False,
    workspace=WORKSPACE,
    observe_type="trace",
):
    from tracer.views import trace as trace_view

    project_scope = MagicMock()
    project_scope.filter.return_value.first.return_value = object()
    fetch = MagicMock(return_value=_complete_payload())
    if side_effect is not None:
        fetch.side_effect = side_effect
    monkeypatch.setattr(
        trace_view, "_project_queryset_for_request", lambda _request: project_scope
    )
    monkeypatch.setattr(trace_view, "fetch_agent_graph_ch", fetch)
    monkeypatch.setattr(
        trace_view,
        "bind_request_my_annotations_principal",
        lambda _request, filters: filters,
    )

    request = SimpleNamespace(
        validated_query_data={
            "project_id": PROJECT_ID,
            "filters": [FINAL_STATUS_FILTER],
            "refresh": refresh,
            "observe_type": observe_type,
        },
        workspace=workspace,
    )
    view = trace_view.TraceView()
    view.request = request
    response = unwrap(trace_view.TraceView.agent_graph)(view, request)
    return response, fetch


@pytest.mark.unit
def test_agent_graph_http_path_schedules_exact_snapshot_without_sync_ch(monkeypatch):
    response, fetch = _call_agent_graph(monkeypatch, refresh=True)

    assert response.status_code == 200
    assert response.data["result"] == _complete_payload()
    fetch.assert_called_once_with(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        refresh=True,
        observe_type="trace",
        workspace_id=WORKSPACE_ID,
    )


@pytest.mark.unit
def test_agent_graph_http_path_forwards_the_span_grain(monkeypatch):
    response, fetch = _call_agent_graph(monkeypatch, observe_type="span")

    assert response.status_code == 200
    fetch.assert_called_once_with(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        refresh=False,
        observe_type="span",
        workspace_id=WORKSPACE_ID,
    )


@pytest.mark.unit
@pytest.mark.parametrize("refresh", [False, True])
def test_agent_graph_without_a_workspace_schedules_no_snapshot(monkeypatch, refresh):
    """Agent Graph snapshots are kept per workspace. A request with no
    workspace is answered at once and no snapshot is looked up or scheduled."""
    response, fetch = _call_agent_graph(monkeypatch, refresh=refresh, workspace=None)

    assert response.status_code == 400
    fetch.assert_not_called()


@pytest.mark.unit
def test_agent_graph_membership_is_global_but_unfiltered_scan_stays_bounded():
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = start + timedelta(hours=1)
    date_filter = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start, end],
        },
    }
    remote_child_filter = {
        "column_id": "span_name",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "remote-child",
        },
    }

    filtered_query, filtered_params = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[date_filter, remote_child_filter],
    ).build()
    filtered_prewhere = filtered_query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0]

    assert "graph_witness_start_date" not in filtered_query
    assert "graph_witness_end_date" not in filtered_query
    assert "graph_witness_start_date" not in filtered_params
    assert "graph_witness_end_date" not in filtered_params
    assert "start_time >=" not in filtered_prewhere
    assert "start_time <" not in filtered_prewhere
    assert "graph_root_in_output_window = 1" in filtered_query
    assert "groupArrayIf(" in filtered_query
    assert "start_time >= %(start_date)s" in filtered_query
    assert "start_time < %(end_date)s" in filtered_query

    unfiltered_query, _ = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[date_filter],
    ).build()
    unfiltered_prewhere = unfiltered_query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[
        0
    ]
    assert (
        "toStartOfHour(start_time) >= toStartOfHour(toDateTime64(%(start_date)s"
        in unfiltered_prewhere
    )
    assert (
        "toStartOfHour(start_time) < toDateTime64(%(end_date)s" in unfiltered_prewhere
    )


def _hour_window_filter():
    start = datetime(2026, 8, 1, tzinfo=UTC)
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start, start + timedelta(hours=1)],
        },
    }


COST_FILTER = {
    "column_id": "cost",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "number",
        "filter_op": "greater_than",
        "filter_value": 0.01,
    },
}


def _latest_row_tuple(query):
    return query.split("argMax(", 1)[1].split("AS graph_latest_row", 1)[0]


def _prewhere(query):
    return query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0]


@pytest.mark.unit
def test_span_grain_agent_graph_admits_a_trace_by_one_matching_span_row():
    filters = [_hour_window_filter(), COST_FILTER]

    span_query, _ = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID, filters=filters, observe_type="span"
    ).build()

    root_wrap = "(parent_span_id IS NULL OR parent_span_id = '') AND ("
    assert root_wrap not in _latest_row_tuple(span_query)
    assert "graph_root_in_output_window" not in span_query
    assert "graph_match_0" not in span_query
    assert span_query.count("graph_span_match") == 2
    assert "HAVING (length(graph_spans) > 0) AND (graph_span_match = 1)\n" in span_query
    span_match = span_query.split("AS graph_span_match", 1)[0].rsplit(
        "max(toUInt8(ifNull((", 1
    )[1]
    assert "start_time >= %(start_date)s AND start_time < %(end_date)s" in span_match
    assert "graph_row_match_0 = 1" in span_match
    assert (
        "toStartOfHour(start_time) >= toStartOfHour(toDateTime64(%(start_date)s"
        in _prewhere(span_query)
    )

    trace_query, _ = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID, filters=filters
    ).build()

    assert root_wrap in _latest_row_tuple(trace_query)
    assert "graph_root_in_output_window = 1" in trace_query
    assert "graph_span_match" not in trace_query
    assert "toStartOfHour(start_time)" not in _prewhere(trace_query)


@pytest.mark.unit
def test_span_grain_absence_leaf_is_a_zero_match_on_the_witness_row():
    from unittest.mock import patch

    has_eval = {
        "column_id": "has_eval",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": False,
        },
    }
    configs = MagicMock()
    configs.filter.return_value.values_list.return_value = [
        "22222222-2222-4222-8222-222222222222"
    ]
    with patch("tracer.models.custom_eval_config.CustomEvalConfig.objects", configs):
        query, _ = AgentGraphQueryBuilderV2(
            project_id=PROJECT_ID,
            filters=[_hour_window_filter(), has_eval],
            observe_type="span",
        ).build()

    span_match = query.split("AS graph_span_match", 1)[0].rsplit(
        "max(toUInt8(ifNull((", 1
    )[1]
    assert "graph_row_match_0 = 0" in span_match
    assert "tuple(trace_id, id) IN (" in _latest_row_tuple(query)


def _topic_units(column_id):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": [
                "44444444-4444-4444-8444-444444444444",
                "55555555-5555-4555-8555-555555555555",
            ],
        },
    }


@pytest.mark.unit
def test_agent_graph_formatter_never_relabels_parent_edges_as_path_edges():
    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])
    payload = builder.format_result(
        [
            {
                "row_kind": "node",
                "source_node": "agent",
                "source_type": "agent",
                "target_node": "",
                "target_type": "",
                "item_count": 4,
                "avg_latency_ms": 12.5,
                "total_tokens": 8,
                "total_cost": 0.25,
                "error_count": 1,
                "trace_count": 3,
            },
            {
                "row_kind": "hierarchy",
                "source_node": "agent",
                "source_type": "agent",
                "target_node": "lookup",
                "target_type": "tool",
                "item_count": 2,
                "avg_latency_ms": 5,
                "total_tokens": 0,
                "total_cost": 0,
                "error_count": 0,
                "trace_count": 2,
            },
            {
                "row_kind": "path",
                "source_node": "agent",
                "source_type": "agent",
                "target_node": "lookup",
                "target_type": "tool",
                "item_count": 2,
                "avg_latency_ms": 5,
                "total_tokens": 0,
                "total_cost": 0,
                "error_count": 0,
                "trace_count": 2,
            },
        ],
        [],
    )

    assert payload["nodes"] == [
        {
            "id": "agent:agent",
            "name": "agent",
            "type": "agent",
            "span_count": 4,
            "avg_latency_ms": 12.5,
            "total_tokens": 8,
            "total_cost": 0.25,
            "error_count": 1,
            "trace_count": 3,
        }
    ]
    assert payload["edges"][0]["source"] == "agent:agent"
    assert payload["edges"][0]["target"] == "tool:lookup"
    assert payload["path_edges"] == []
    assert payload["graph_collapsed"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "recorded_parent_edges",
    [
        pytest.param(
            [
                ("chain:rag-pipeline", "chain:query-enhancement"),
                ("chain:rag-pipeline", "retriever:retrieval"),
                ("chain:rag-pipeline", "reranker:reranking"),
                ("chain:rag-pipeline", "chain:generation"),
                ("chain:generation", "llm:GenerateContent"),
                ("chain:rag-pipeline", "evaluator:evaluations"),
            ],
            id="rag-pipeline",
        ),
        pytest.param(
            [
                ("agent:invoke_agent weather-agent", "llm:chat gemini-2.5-flash"),
                (
                    "llm:chat gemini-2.5-flash",
                    "unknown:model_step weather-agent",
                ),
                (
                    "unknown:model_step weather-agent",
                    "unknown:model_inference weather-agent",
                ),
                (
                    "unknown:model_step weather-agent",
                    "tool:execute_tool weatherTool",
                ),
            ],
            id="weather-agent",
        ),
    ],
)
def test_agent_graph_real_shapes_never_invent_sibling_chains(recorded_parent_edges):
    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])

    rows = []
    for source, target in recorded_parent_edges:
        source_type, source_name = source.split(":", 1)
        target_type, target_name = target.split(":", 1)
        common = {
            "source_node": source_name,
            "source_type": source_type,
            "target_node": target_name,
            "target_type": target_type,
            "item_count": 40,
            "avg_latency_ms": 10,
            "total_tokens": 0,
            "total_cost": 0,
            "error_count": 0,
            "trace_count": 40,
        }
        rows.append({**common, "row_kind": "hierarchy"})

    payload = builder.format_result(rows, [])

    expected = set(recorded_parent_edges)
    assert {(edge["source"], edge["target"]) for edge in payload["edges"]} == expected
    assert payload["path_edges"] == []


def _sequence_row(source, target, count, traces, **extra):
    source_type, source_name = source.split(":", 1)
    target_type, target_name = target.split(":", 1)
    return {
        "row_kind": "sequence",
        "source_node": source_name,
        "source_type": source_type,
        "target_node": target_name,
        "target_type": target_type,
        "item_count": count,
        "avg_latency_ms": 0,
        "total_tokens": 0,
        "total_cost": 0,
        "error_count": 0,
        "trace_count": traces,
        "cost_known_subtotal": 0,
        "known_cost_fact_count": 0,
        "unknown_cost_fact_count": 0,
        **extra,
    }


def _current_agent_graph_snapshot():
    """A snapshot as a current worker caches it, before any grain marker."""
    from tracer.services.trajectdb import graph_dispatch

    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])
    return graph_dispatch.stamp_exact_window_bounds(
        "observe-agent-graph",
        builder.format_result(
            [
                {
                    "row_kind": "node",
                    "source_node": "think",
                    "source_type": "llm",
                    "target_node": "",
                    "target_type": "",
                    "item_count": 2,
                    "avg_latency_ms": 1,
                    "total_tokens": 0,
                    "total_cost": 0,
                    "error_count": 0,
                    "trace_count": 1,
                    "known_cost_fact_count": 0,
                },
                _sequence_row("llm:think", "llm:think", 1, 1),
            ],
            [],
        ),
    )


@pytest.mark.unit
def test_agent_graph_formatter_labels_blank_span_name():
    from tracer.serializers.trace import TraceAgentGraphResultSerializer

    builder = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
    )
    rows = [
        {
            "row_kind": "node",
            "source_node": "root",
            "source_type": "agent",
            "target_node": "",
            "target_type": "unknown",
            "item_count": 2,
            "avg_latency_ms": 12.5,
            "total_tokens": 100,
            "total_cost": 0.001,
            "error_count": 0,
            "trace_count": 1,
            "trace_count_exact": True,
            "graph_total_nodes": 2,
            "aggregate_member_count": 1,
            "source_endpoint_exact": True,
            "target_endpoint_exact": True,
        },
        {
            "row_kind": "node",
            "source_node": "",
            "source_type": "llm",
            "target_node": "",
            "target_type": "unknown",
            "item_count": 1,
            "avg_latency_ms": 5.0,
            "total_tokens": 25,
            "total_cost": 0.0002,
            "error_count": 0,
            "trace_count": 1,
            "trace_count_exact": True,
            "graph_total_nodes": 2,
            "aggregate_member_count": 1,
            "source_endpoint_exact": True,
            "target_endpoint_exact": True,
        },
        {
            "row_kind": "hierarchy",
            "source_node": "root",
            "source_type": "agent",
            "target_node": "",
            "target_type": "llm",
            "item_count": 1,
            "avg_latency_ms": 5.0,
            "total_tokens": 25,
            "total_cost": 0.0002,
            "error_count": 0,
            "trace_count": 1,
            "trace_count_exact": True,
            "graph_total_nodes": 2,
            "aggregate_member_count": 1,
            "source_endpoint_exact": True,
            "target_endpoint_exact": True,
        },
    ]

    payload = builder.format_result(rows)
    unnamed_node = next(node for node in payload["nodes"] if node["id"] == "llm:")
    assert unnamed_node["name"] == "(unnamed)"
    assert unnamed_node["type"] == "llm"
    assert payload["edges"][0]["source"] == "agent:root"
    assert payload["edges"][0]["target"] == "llm:"

    serializer = TraceAgentGraphResultSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
