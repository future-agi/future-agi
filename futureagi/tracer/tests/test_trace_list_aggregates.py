"""Unit tests for trace-level aggregated cost, token, latency, and count queries."""

from __future__ import annotations

import uuid

import pytest

from tracer.serializers.trace import TracePrototypeListResultSerializer
from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)


@pytest.mark.unit
class TestTraceListBuildAggregateQuery:
    @pytest.mark.parametrize(
        "builder_cls",
        [TraceListQueryBuilder, TraceListQueryBuilderV2],
    )
    def test_single_pass_non_final_root_latency_and_empty_guard(
        self, builder_cls
    ) -> None:
        project_id = str(uuid.uuid4())
        builder = builder_cls(project_id=project_id)

        query, params = builder.build_aggregate_query()

        assert "FINAL" not in query
        assert "IN (" not in query
        assert "is_deleted = 0" in query
        assert "GROUP BY trace_id" in query
        assert "sum(cost) AS trace_cost" in query
        assert "sum(total_tokens) AS trace_tokens" in query
        assert "maxIf(" in query
        assert "latency_ms" in query
        assert "sum(latency_ms)" not in query
        assert (
            "HAVING countIf((parent_span_id IS NULL OR parent_span_id = '')) > 0"
            in query
        )
        assert "if(count() = 0, 0.0, avg(trace_cost)) AS avg_cost" in query
        assert "if(count() = 0, 0.0, avg(trace_tokens)) AS avg_tokens" in query
        assert "if(count() = 0, 0.0, avg(trace_latency)) AS avg_latency" in query
        assert params["project_id"] == project_id

    def test_root_filter_applied_in_having_keeps_child_spans_in_group_by(self) -> None:
        builder = TraceListQueryBuilderV2(
            project_id=str(uuid.uuid4()),
            filters=[
                {
                    "column_id": "trace_name",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "checkout",
                    },
                }
            ],
        )

        query, _params = builder.build_aggregate_query()

        where_part, having_part = query.split("GROUP BY", 1)
        assert "trace_name" not in where_part
        assert "HAVING countIf(" in having_part
        assert "trace_name" in having_part

    def test_aggregates_preserve_multi_project_identity(self) -> None:
        project_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        builder = TraceListQueryBuilder(project_ids=project_ids)

        query, params = builder.build_aggregate_query()

        assert "GROUP BY project_id, trace_id" in query
        assert params["project_ids"] == tuple(project_ids)

    def test_aggregates_scope_by_project_version_id(self) -> None:
        project_id = str(uuid.uuid4())
        project_version_id = str(uuid.uuid4())
        builder = TraceListQueryBuilderV2(
            project_id=project_id,
            project_version_id=project_version_id,
        )

        query, params = builder.build_aggregate_query()

        assert "project_version_id = %(project_version_id)s" in query
        assert params["project_version_id"] == project_version_id

    def test_aggregates_block_unbounded_search(self) -> None:
        builder = TraceListQueryBuilderV2(
            project_id=str(uuid.uuid4()),
            search="needle",
        )

        with pytest.raises(ValueError, match="bounded_search_required"):
            builder.build_aggregate_query()


@pytest.mark.unit
class TestTracePrototypeListResultSerializerAggregates:
    def test_accepts_populated_zero_and_null_aggregates(self) -> None:
        base_payload = {
            "column_config": [],
            "metadata": {"total_rows": 0},
            "table": [],
        }

        zeroed = TracePrototypeListResultSerializer(
            data={
                **base_payload,
                "aggregates": {
                    "total_traces": 0,
                    "total_cost": 0.0,
                    "avg_cost": 0.0,
                    "avg_tokens": 0.0,
                    "avg_latency": 0.0,
                },
            }
        )
        assert zeroed.is_valid(), zeroed.errors
        assert zeroed.validated_data["aggregates"]["total_traces"] == 0

        nullable = TracePrototypeListResultSerializer(
            data={**base_payload, "aggregates": None}
        )
        assert nullable.is_valid(), nullable.errors
        assert nullable.validated_data["aggregates"] is None
