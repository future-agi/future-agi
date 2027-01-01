"""Exact direct-write and async-snapshot contracts for Agent Graph."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from clickhouse_driver.errors import ServerException

from tracer.services.clickhouse.query_builders.agent_graph import (
    AGENT_GRAPH_MAX_RESULT_BYTES,
    AGENT_GRAPH_MAX_VISIBLE_NODES,
    AGENT_GRAPH_OTHER_NODE_ID,
    AGENT_GRAPH_RESULT_ROW_SENTINEL,
)
from tracer.services.clickhouse.v2.query_builders.agent_graph import (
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
def test_agent_graph_cache_identity_invalidates_retired_path_payloads(monkeypatch):
    from tracer.services.clickhouse import graph_dispatch

    schedule = MagicMock(return_value=_complete_payload())
    monkeypatch.setattr(graph_dispatch, "read_or_schedule_exact_snapshot", schedule)

    result = graph_dispatch.fetch_agent_graph_ch(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
    )

    assert result == _complete_payload()
    identity = schedule.call_args.args[1]
    assert identity == {
        "project_id": PROJECT_ID,
        "filters": [FINAL_STATUS_FILTER],
        "payload_version": 9,
    }


@pytest.mark.unit
def test_agent_graph_cache_identity_keys_only_the_span_grain(monkeypatch):
    from tracer.services.clickhouse import graph_dispatch

    schedule = MagicMock(return_value=_complete_payload())
    monkeypatch.setattr(graph_dispatch, "read_or_schedule_exact_snapshot", schedule)

    graph_dispatch.fetch_agent_graph_ch(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        observe_type="span",
    )
    assert schedule.call_args.args[1] == {
        "project_id": PROJECT_ID,
        "filters": [FINAL_STATUS_FILTER],
        "payload_version": 9,
        "observe_type": "span",
    }

    graph_dispatch.fetch_agent_graph_ch(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        observe_type="trace",
    )
    assert schedule.call_args.args[1] == {
        "project_id": PROJECT_ID,
        "filters": [FINAL_STATUS_FILTER],
        "payload_version": 9,
    }


@pytest.mark.unit
def test_agent_graph_is_one_latest_state_v2_statement():
    builder = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER, PROFILE_FILTER],
    )
    query, params = builder.build()

    assert query.count("FROM spans") == 1
    assert "argMax(" in query
    assert "_version" in query
    assert "AS graph_physical_versions" in query
    assert "WHERE tupleElement(graph_latest_row," in query
    assert "FROM spans FINAL" not in query
    assert "attrs_string" in query
    assert "attributes_extra" in query
    assert "span_attr_str" not in query
    assert "span_attributes_raw" not in query
    assert "arrayJoin(arrayConcat(" in query
    assert "'node'" in query
    assert "'hierarchy'" in query
    assert "'path'" not in query
    assert "arrayFirst(" not in query
    assert "arrayExists(c -> c.2 = s.1" in query  # Pydantic usage proof only
    assert "indexOfAssumeSorted(" in query
    # GenAI usage ancestry is bounded to branch spans; never restore the old
    # chronological fold over every leaf. Start times order only adjacent
    # siblings, in the 'sequence' rows asserted below.
    assert "range(length(usage_branches))" in query
    assert "range(length(usage_spans))" not in query
    assert "graph_execution_groups" not in query
    # Path edges come only from adjacent children of one recorded parent,
    # ordered by (start microsecond, span id); never from a whole-trace
    # chronological fold that would link spans across levels.
    assert "graph_chronological_spans" not in query
    assert "range(1, length(graph_chronological_spans))" not in query
    assert "'sequence'" in query
    assert "range(1, length(graph_sequence))" in query
    assert "graph_sequence[graph_step], 12" in query
    assert query.count("FROM spans") == 1
    assert "uniqExact(trace_id)" not in query
    assert "graph_trace_events AS" in query
    assert "graph_ranked_events AS" in query
    assert "graph_fold_inputs AS" in query
    assert "graph_mapped_events AS" in query
    assert "groupArrayIf(" in query
    assert "graph_global_rank <= %(graph_visible_keep_count)s" in query
    assert "max_result_rows =" not in query
    assert "max_result_bytes =" not in query
    assert "max_threads = 1" in query
    assert params["project_id"] == PROJECT_ID
    assert params["graph_visible_keep_count"] == AGENT_GRAPH_MAX_VISIBLE_NODES - 1

    # Mutable Map/JSON values are consumed inside argMax. They must not be
    # applied as PREWHERE predicates where an old matching version could hide
    # a newer correction or tombstone.
    prewhere = query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0]
    assert "attrs_string" not in prewhere
    assert "attributes_extra" not in prewhere
    collapse_suffix = query.split(") AS graph_physical_versions", 1)[1]
    assert "attrs_string" not in collapse_suffix
    assert "attributes_extra" not in collapse_suffix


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


@pytest.mark.unit
def test_agent_graph_refuses_an_unknown_grain():
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
    )

    with pytest.raises(UnsupportedFilterShapeError):
        AgentGraphQueryBuilderV2(
            project_id=PROJECT_ID, filters=[], observe_type="voice"
        ).build()


@pytest.mark.unit
def test_trace_grain_or_group_having_text_is_unchanged():
    has_annotation = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": False,
        },
    }
    query, _ = AgentGraphQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_hour_window_filter(), has_annotation],
        annotation_label_ids=[
            "33333333-3333-4333-8333-333333333333",
            "55555555-5555-4555-8555-555555555555",
        ],
    ).build()

    indent = " " * 12
    assert (
        f"{indent}max(toUInt8(ifNull((graph_row_match_0 = 1), 0))) AS graph_match_0,\n"
        f"{indent}max(toUInt8(ifNull((graph_row_match_1 = 1), 0))) AS graph_match_1\n"
    ) in query
    assert (
        "HAVING (length(graph_spans) > 0) AND (graph_root_in_output_window = 1) "
        "AND ((graph_match_0 = 0 OR graph_match_1 = 0))\n"
    ) in query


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
@pytest.mark.parametrize("column_id", ["trace_id", "session_id"])
def test_agent_graph_of_a_topic_reads_only_its_period(column_id):
    """A topic's units are of the traces whose root is in the window, so the
    read keeps the window. Trace ids narrow it too: every span has its own
    trace's. A session's may be on the root alone, and stays a match."""

    def prewhere(filters):
        query, params = AgentGraphQueryBuilderV2(
            project_id=PROJECT_ID, filters=filters, topic_units=[units]
        ).build()
        # The plan names a filter's ids by its place; the topic's is last.
        ids = f"%(graph_filter_{len(filters)}_col_1)s"
        assert list(params[ids[2:-2]]) == units["filter_config"]["filter_value"]
        assert query.count("FROM spans") == 1
        assert ids in query.split("PREWHERE", 1)[0]
        return query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0], ids

    start = datetime(2026, 8, 1, tzinfo=UTC)
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start, start + timedelta(hours=1)],
        },
    }
    units = _topic_units(column_id)
    by_trace = column_id == "trace_id"

    read, ids = prewhere([window])
    assert "toStartOfHour(start_time) >= " in read
    assert "toStartOfHour(start_time) < " in read
    assert (f"trace_id IN {ids}" in read) is by_trace
    assert "trace_session_id" not in read

    # Another filter's match may be a span outside the window.
    read, ids = prewhere([window, FINAL_STATUS_FILTER])
    assert "start_time" not in read
    assert (f"trace_id IN {ids}" in read) is by_trace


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


@pytest.mark.unit
def test_agent_graph_formatter_collapses_overflow_without_dropping_counts():
    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])
    rows = []
    for index in range(AGENT_GRAPH_MAX_VISIBLE_NODES + 6):
        rows.append(
            {
                "row_kind": "node",
                "source_node": f"node-{index:03d}",
                "source_type": "tool",
                "target_node": "",
                "target_type": "",
                "item_count": index + 1,
                "avg_latency_ms": index + 0.5,
                "total_tokens": index,
                "total_cost": index / 100,
                "error_count": index % 2,
                "trace_count": 1,
            }
        )
    rows.append(
        {
            "row_kind": "hierarchy",
            "source_node": "node-000",
            "source_type": "tool",
            "target_node": "node-001",
            "target_type": "tool",
            "item_count": 3,
            "avg_latency_ms": 7,
            "total_tokens": 5,
            "total_cost": 0.1,
            "error_count": 1,
            "trace_count": 2,
        }
    )

    payload = builder.format_result(rows, [])

    assert payload["graph_collapsed"] is True
    assert payload["omitted_node_count"] == 7
    assert len(payload["nodes"]) == AGENT_GRAPH_MAX_VISIBLE_NODES
    other = next(
        node for node in payload["nodes"] if node["id"] == AGENT_GRAPH_OTHER_NODE_ID
    )
    assert other["span_count"] == sum(range(1, 8))
    assert other["trace_count"] is None
    assert payload["path_edges"] == []
    assert payload["edges"][0]["source"] == AGENT_GRAPH_OTHER_NODE_ID
    assert payload["edges"][0]["target"] == AGENT_GRAPH_OTHER_NODE_ID
    assert payload["edges"][0]["transition_count"] == 3


@pytest.mark.unit
def test_agent_graph_formatter_preserves_sql_side_exact_other_fold():
    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])
    common = {
        "graph_total_nodes": 70,
        "aggregate_member_count": 7,
        "source_endpoint_exact": 0,
        "target_endpoint_exact": 1,
        "trace_count": None,
        "trace_count_exact": 0,
    }
    payload = builder.format_result(
        [
            {
                **common,
                "row_kind": "node",
                "source_node": "__other_nodes__",
                "source_type": "aggregate",
                "target_node": "",
                "target_type": "",
                "item_count": 99,
                "avg_latency_ms": 8,
                "total_tokens": 4,
                "total_cost": 0.2,
                "error_count": 3,
            },
            {
                **common,
                "row_kind": "hierarchy",
                "source_node": "__other_nodes__",
                "source_type": "aggregate",
                "target_node": "answer",
                "target_type": "llm",
                "item_count": 11,
                "avg_latency_ms": 5,
                "total_tokens": 2,
                "total_cost": 0.1,
                "error_count": 1,
            },
        ],
        [],
    )

    assert payload["graph_collapsed"] is True
    assert payload["omitted_node_count"] == 7
    assert payload["nodes"] == [
        {
            "id": AGENT_GRAPH_OTHER_NODE_ID,
            "name": "Other nodes",
            "type": "aggregate",
            "span_count": 99,
            "avg_latency_ms": 8.0,
            "total_tokens": 4,
            "total_cost": 0.2,
            "error_count": 3,
            "trace_count": None,
            "trace_count_exact": False,
            "is_aggregate": True,
            "member_count": 7,
        }
    ]
    assert payload["edges"][0] == {
        "source": AGENT_GRAPH_OTHER_NODE_ID,
        "target": "llm:answer",
        "transition_count": 11,
        "avg_latency_ms": 5.0,
        "total_tokens": 2,
        "total_cost": 0.1,
        "error_count": 1,
        "trace_count": None,
        "is_self_loop": False,
        "trace_count_exact": False,
        "is_aggregate": True,
    }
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


@pytest.mark.unit
def test_agent_graph_formatter_publishes_sibling_sequences_as_path_edges():
    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])
    payload = builder.format_result(
        [
            _sequence_row("llm:think", "tool:search", 3, 2),
            _sequence_row("tool:search", "llm:think", 1, 1),
            _sequence_row("tool:search", "tool:search", 1, 1),
            _sequence_row(
                "aggregate:__other_nodes__",
                "llm:think",
                4,
                None,
                source_endpoint_exact=0,
                target_endpoint_exact=1,
                trace_count_exact=0,
            ),
        ],
        [],
    )

    assert payload["path_ordering_basis"] == "observed_start_order"
    # Sequence rows never leak into topology, and topology usage never leaks
    # into the ordering-only projection.
    assert payload["edges"] == []
    assert payload["path_edges"] == [
        {
            "source": "llm:think",
            "target": "tool:search",
            "transition_count": 3,
            "trace_count": 2,
            "is_self_loop": False,
            "ordering_basis": "observed_start_order",
        },
        {
            "source": "tool:search",
            "target": "llm:think",
            "transition_count": 1,
            "trace_count": 1,
            "is_self_loop": False,
            "ordering_basis": "observed_start_order",
        },
        {
            "source": "tool:search",
            "target": "tool:search",
            "transition_count": 1,
            "trace_count": 1,
            "is_self_loop": True,
            "ordering_basis": "observed_start_order",
        },
        {
            "source": AGENT_GRAPH_OTHER_NODE_ID,
            "target": "llm:think",
            "transition_count": 4,
            "trace_count": None,
            "is_self_loop": False,
            "ordering_basis": "observed_start_order",
            "trace_count_exact": False,
            "is_aggregate": True,
        },
    ]


@pytest.mark.unit
def test_agent_graph_formatter_collapses_path_edges_without_inventing_usage():
    builder = AgentGraphQueryBuilderV2(project_id=PROJECT_ID, filters=[])
    rows = [
        {
            "row_kind": "node",
            "source_node": f"node-{index:03d}",
            "source_type": "tool",
            "target_node": "",
            "target_type": "",
            "item_count": index + 1,
            "avg_latency_ms": 1,
            "total_tokens": 0,
            "total_cost": 0,
            "error_count": 0,
            "trace_count": 1,
        }
        for index in range(AGENT_GRAPH_MAX_VISIBLE_NODES + 6)
    ]
    rows.append(_sequence_row("tool:node-000", "tool:node-001", 2, 1))
    rows.append(_sequence_row("tool:node-001", "tool:node-000", 3, 1))

    payload = builder.format_result(rows, [])

    assert payload["graph_collapsed"] is True
    # The Python fold is a second return path; it must stamp the marker too.
    assert payload["path_ordering_basis"] == "observed_start_order"
    assert payload["path_edges"] == [
        {
            "source": AGENT_GRAPH_OTHER_NODE_ID,
            "target": AGENT_GRAPH_OTHER_NODE_ID,
            "transition_count": 5,
            "trace_count": None,
            "trace_count_exact": False,
            "is_self_loop": True,
            "is_aggregate": True,
            "ordering_basis": "observed_start_order",
        }
    ]


@pytest.mark.unit
def test_agent_graph_snapshot_and_contract_accept_moneyless_path_edges():
    from tracer.serializers.trace import TraceAgentGraphResponseSerializer
    from tracer.services.clickhouse import graph_dispatch

    coverage = {
        "status": "complete",
        "known_subtotal": 0.0,
        "known_fact_count": 0,
        "unknown_fact_count": 0,
    }
    path_edge = {
        "source": "llm:think",
        "target": "llm:think",
        "transition_count": 2,
        "trace_count": 1,
        "is_self_loop": True,
        "ordering_basis": "observed_start_order",
    }
    payload = {
        "nodes": [
            {
                "id": "llm:think",
                "name": "think",
                "type": "llm",
                "span_count": 3,
                "avg_latency_ms": 1.0,
                "total_tokens": 0,
                "total_cost": 0.0,
                "cost_coverage": coverage,
                "error_count": 0,
                "trace_count": 1,
            }
        ],
        "edges": [],
        "path_edges": [path_edge],
        "path_ordering_basis": "observed_start_order",
    }

    # Path edges are ordering-only; the stale-worker money guard must not
    # reject a snapshot because they carry no cost coverage.
    assert graph_dispatch._snapshot_has_monetary_coverage(
        "observe-agent-graph", None, payload
    )
    payload_without_node_money = {
        **payload,
        "nodes": [
            {k: v for k, v in payload["nodes"][0].items() if k != "cost_coverage"}
        ],
    }
    assert not graph_dispatch._snapshot_has_monetary_coverage(
        "observe-agent-graph", None, payload_without_node_money
    )

    serializer = TraceAgentGraphResponseSerializer(
        data={"status": True, "result": payload}
    )
    assert serializer.is_valid(), serializer.errors
    serializer = TraceAgentGraphResponseSerializer(
        data={
            "status": True,
            "result": {
                **payload,
                "path_edges": [{**path_edge, "ordering_basis": "causal"}],
            },
        }
    )
    assert not serializer.is_valid()
    serializer = TraceAgentGraphResponseSerializer(
        data={
            "status": True,
            "result": {**payload, "path_ordering_basis": "causal"},
        }
    )
    assert not serializer.is_valid()


def _current_agent_graph_snapshot():
    """A snapshot as a current worker caches it, before any grain marker."""
    from tracer.services.clickhouse import graph_dispatch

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
def test_agent_graph_snapshot_without_path_order_marker_is_a_miss(monkeypatch):
    from tracer.services.clickhouse import graph_dispatch

    schedule = MagicMock(return_value=_complete_payload())
    monkeypatch.setattr(graph_dispatch, "read_or_schedule_exact_snapshot", schedule)
    graph_dispatch.fetch_agent_graph_ch(
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
    )
    accept = schedule.call_args.kwargs["accept_snapshot"]
    current = _current_agent_graph_snapshot()
    # An older worker ignores payload_version and writes the same graph
    # without the marker (its path_edges always empty); with the money
    # companion present, only the missing marker can reject it.
    stale = {
        key: value for key, value in current.items() if key != "path_ordering_basis"
    }
    stale["path_edges"] = []

    assert accept(current)
    assert not accept(stale)
    assert not accept({**stale, "path_ordering_basis": "causal"})


@pytest.mark.unit
def test_span_grain_snapshot_without_grain_marker_is_a_miss(monkeypatch):
    from tracer.services.clickhouse import graph_dispatch

    schedule = MagicMock(return_value=_complete_payload())
    monkeypatch.setattr(graph_dispatch, "read_or_schedule_exact_snapshot", schedule)

    def fetch(observe_type):
        result = graph_dispatch.fetch_agent_graph_ch(
            project_id=PROJECT_ID,
            filters=[FINAL_STATUS_FILTER],
            observe_type=observe_type,
        )
        return result, schedule.call_args.kwargs["accept_snapshot"]

    current = _current_agent_graph_snapshot()
    stamped = graph_dispatch.stamp_graph_observe_type(
        "observe-agent-graph", "span", current
    )
    assert stamped[graph_dispatch.GRAPH_OBSERVE_TYPE_FIELD] == "span"

    # An older worker caches a trace-grain graph under the span key unstamped.
    _result, accept = fetch("span")
    assert not accept(current)
    assert accept(stamped)

    _result, accept = fetch("trace")
    assert accept(current)

    schedule.return_value = stamped
    served, _accept = fetch("span")
    assert graph_dispatch.GRAPH_OBSERVE_TYPE_FIELD not in served
    assert served["nodes"] == current["nodes"]


@pytest.mark.unit
def test_graph_observe_type_stamp_marks_only_span_agent_graphs():
    from tracer.services.clickhouse import graph_dispatch

    payload = {"query_status": "complete"}
    field = graph_dispatch.GRAPH_OBSERVE_TYPE_FIELD

    assert field == "graph_observe_type"
    for namespace, observe_type in [
        ("observe-agent-graph", "trace"),
        ("observe-agent-graph", None),
        ("observe-system-graph", "span"),
        ("dashboard-query", "span"),
    ]:
        assert (
            graph_dispatch.stamp_graph_observe_type(namespace, observe_type, payload)
            is payload
        )
        assert graph_dispatch._snapshot_matches_observe_type(
            namespace, {"observe_type": observe_type}, payload
        )
    stamped = graph_dispatch.stamp_graph_observe_type(
        "observe-agent-graph", "span", payload
    )
    assert payload == {"query_status": "complete"}
    assert stamped == {"query_status": "complete", field: "span"}
    assert not graph_dispatch._snapshot_matches_observe_type(
        "observe-agent-graph", {"observe_type": "span"}, payload
    )
    assert graph_dispatch._snapshot_matches_observe_type(
        "observe-agent-graph", {"observe_type": "span"}, stamped
    )
    assert graph_dispatch._without_graph_observe_type(stamped) == payload
    assert graph_dispatch._without_graph_observe_type(payload) is payload


@pytest.mark.unit
def test_exact_agent_graph_reader_executes_only_one_statement():
    from tracer.services.clickhouse.exact_graph_reads import read_exact_agent_graph

    analytics = MagicMock()
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[], columns=[], row_count=0
    )
    result = read_exact_agent_graph(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
    )

    assert analytics.execute_ch_query.call_count == 1
    call = analytics.execute_ch_query.call_args
    assert call.kwargs["settings"]["max_threads"] == 1
    assert call.kwargs["settings"]["max_result_rows"] == AGENT_GRAPH_RESULT_ROW_SENTINEL
    assert call.kwargs["settings"]["max_result_bytes"] == AGENT_GRAPH_MAX_RESULT_BYTES
    assert call.args[0].count("FROM spans") == 1
    assert result["query_complete"] is True
    assert result["query_status"] == "complete"
    assert result["query_sampled"] is False
    assert result["path_ordering_basis"] == "observed_start_order"


@pytest.mark.unit
def test_exact_agent_graph_reader_keeps_a_topics_read_to_its_period(monkeypatch):
    """The reader hands the builder the topic's ids apart from the filters:
    among them they would open the read to the project's whole history."""
    from tracer.services.clickhouse import exact_graph_reads

    named = {"column_id": "insights_topic", "filter_config": {}}
    units = _topic_units("trace_id")
    monkeypatch.setattr(
        exact_graph_reads,
        "_with_topic_units",
        lambda _project_id, filters, _started: [
            units if item is named else item for item in filters
        ],
    )
    analytics = MagicMock()
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[], columns=[], row_count=0
    )

    def prewhere(filters):
        exact_graph_reads.read_exact_agent_graph(
            analytics=analytics, project_id=PROJECT_ID, filters=filters
        )
        query = analytics.execute_ch_query.call_args.args[0]
        return query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0]

    read = prewhere([named])
    assert "toStartOfHour(start_time) >= " in read
    assert "trace_id IN %(" in read

    read = prewhere([named, FINAL_STATUS_FILTER])
    assert "start_time" not in read
    assert "trace_id IN %(" in read


@pytest.mark.unit
def test_exact_aggregation_worker_routes_agent_graph_without_interval(monkeypatch):
    from tracer.services.clickhouse import exact_graph_reads
    from tracer.tasks import exact_aggregation

    analytics = object()
    reader = MagicMock(return_value=_complete_payload())
    monkeypatch.setattr(
        exact_aggregation,
        "_exact_observe_analytics",
        lambda: nullcontext(analytics),
    )
    monkeypatch.setattr(exact_graph_reads, "read_exact_agent_graph", reader)
    monkeypatch.setattr(
        exact_aggregation,
        "_reauthorize_exact_observe_project",
        lambda _identity: None,
    )

    payload = exact_aggregation._observe_payload(
        "observe-agent-graph",
        {"project_id": PROJECT_ID, "filters": [FINAL_STATUS_FILTER]},
    )

    assert payload == _complete_payload()
    reader.assert_called_once_with(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        observe_type="trace",
    )


@pytest.mark.unit
def test_exact_aggregation_worker_routes_and_stamps_the_span_grain(monkeypatch):
    from tracer.services.clickhouse import exact_graph_reads, graph_dispatch
    from tracer.tasks import exact_aggregation

    analytics = object()
    reader = MagicMock(return_value=_complete_payload())
    monkeypatch.setattr(
        exact_aggregation,
        "_exact_observe_analytics",
        lambda: nullcontext(analytics),
    )
    monkeypatch.setattr(exact_graph_reads, "read_exact_agent_graph", reader)
    monkeypatch.setattr(
        exact_aggregation,
        "_reauthorize_exact_observe_project",
        lambda _identity: None,
    )

    payload = exact_aggregation._load_exact_payload(
        "observe-agent-graph",
        {
            "project_id": PROJECT_ID,
            "filters": [FINAL_STATUS_FILTER],
            "observe_type": "span",
        },
    )

    reader.assert_called_once_with(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[FINAL_STATUS_FILTER],
        observe_type="span",
    )
    assert payload[graph_dispatch.GRAPH_OBSERVE_TYPE_FIELD] == "span"

    reader.reset_mock()
    payload = exact_aggregation._load_exact_payload(
        "observe-agent-graph",
        {"project_id": PROJECT_ID, "filters": [FINAL_STATUS_FILTER]},
    )
    assert reader.call_args.kwargs["observe_type"] == "trace"
    assert graph_dispatch.GRAPH_OBSERVE_TYPE_FIELD not in payload


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (ServerException("private timeout SQL", code=159), 503),
        (ServerException("private memory SQL", code=241), 503),
        (ServerException("private byte-limit SQL", code=307), 503),
        (ServerException("private heterogeneous SQL", code=386), 503),
        (ServerException("private unknown-column SQL", code=47), 500),
    ],
    ids=["code-159", "code-241", "code-307", "code-386", "code-47"],
)
def test_agent_graph_error_boundary_is_typed_and_sanitized(
    monkeypatch, failure, expected_status
):
    response, _fetch = _call_agent_graph(monkeypatch, side_effect=failure)

    assert response.status_code == expected_status
    assert "private" not in str(response.data)
    if expected_status == 503:
        assert response.data["code"] == "service_unavailable"
    else:
        assert response.data["code"] == "server_error"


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
