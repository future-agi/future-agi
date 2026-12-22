"""Unit tests for trace-level aggregated cost, token, latency, and count queries."""

from __future__ import annotations

import uuid

import pytest

from tracer.serializers.trace import TracePrototypeListResultSerializer
from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder


@pytest.mark.unit
class TestTraceListBuildAggregateQuery:
    def test_aggregates_fold_spans_per_trace_before_averaging(self) -> None:
        project_id = str(uuid.uuid4())
        builder = TraceListQueryBuilder(project_id=project_id)

        query, params = builder.build_aggregate_query()

        assert "WITH matching_traces AS" in query
        assert "FROM spans FINAL" in query
        assert "GROUP BY trace_id" in query
        assert "sum(cost) AS trace_cost" in query
        assert "sum(total_tokens) AS trace_tokens" in query
        assert "sum(latency_ms) AS trace_latency" in query
        assert "count() AS total_traces" in query
        assert "sum(trace_cost) AS total_cost" in query
        assert "avg(trace_cost) AS avg_cost" in query
        assert "avg(trace_tokens) AS avg_tokens" in query
        assert "avg(trace_latency) AS avg_latency" in query
        assert params["project_id"] == project_id

    def test_aggregates_preserve_multi_project_identity(self) -> None:
        project_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        builder = TraceListQueryBuilder(project_ids=project_ids)

        query, params = builder.build_aggregate_query()

        assert "SELECT DISTINCT project_id, trace_id" in query
        assert "GROUP BY project_id, trace_id" in query
        assert params["project_ids"] == tuple(project_ids)

    def test_aggregates_scope_by_project_version_id(self) -> None:
        project_id = str(uuid.uuid4())
        project_version_id = str(uuid.uuid4())
        builder = TraceListQueryBuilder(
            project_id=project_id,
            project_version_id=project_version_id,
        )

        query, params = builder.build_aggregate_query()

        assert "project_version_id = %(project_version_id)s" in query
        assert params["project_version_id"] == project_version_id

    def test_aggregates_block_unbounded_search(self) -> None:
        builder = TraceListQueryBuilder(
            project_id=str(uuid.uuid4()),
            search="needle",
        )

        with pytest.raises(ValueError, match="bounded_search_required"):
            builder.build_aggregate_query()


@pytest.mark.unit
class TestTracePrototypeListResultSerializerAggregates:
    def test_accepts_populated_and_null_aggregates(self) -> None:
        base_payload = {
            "column_config": [],
            "metadata": {"total_rows": 2},
            "table": [],
        }

        populated = TracePrototypeListResultSerializer(
            data={
                **base_payload,
                "aggregates": {
                    "total_traces": 2,
                    "total_cost": 0.1234,
                    "avg_cost": 0.0617,
                    "avg_tokens": 512.5,
                    "avg_latency": 240.0,
                },
            }
        )
        assert populated.is_valid(), populated.errors
        assert populated.validated_data["aggregates"]["total_traces"] == 2

        nullable = TracePrototypeListResultSerializer(
            data={**base_payload, "aggregates": None}
        )
        assert nullable.is_valid(), nullable.errors
        assert nullable.validated_data["aggregates"] is None
