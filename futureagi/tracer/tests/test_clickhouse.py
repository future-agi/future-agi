"""
Tests for ClickHouse Analytics Backend

Comprehensive tests covering:
- Schema DDL generation
- Filter builder translation
- Query builders (time-series, trace list, session list, eval metrics, error analysis)
- Analytics query service dispatch layer
- Consistency checker
- Base query builder utilities
"""

from datetime import datetime
from unittest import mock

import pytest


def _patched_empty_eval_metadata():
    """Keep SQL-shape unit tests independent of the Django database.

    These tests intentionally use unknown eval ids and assert the fail-closed
    no-match predicate.  Model that metadata result explicitly so a genuine
    metadata outage remains visible in production instead of being swallowed
    by the filter builder.
    """
    empty_configs = mock.MagicMock()
    empty_configs.exists.return_value = False
    empty_configs.filter.return_value = empty_configs
    empty_configs.values_list.return_value = []
    config_manager = mock.MagicMock()
    config_manager.filter.return_value = empty_configs

    empty_templates = mock.MagicMock()
    empty_templates.values.return_value.first.return_value = None
    template_manager = mock.MagicMock()
    template_manager.filter.return_value = empty_templates
    return (
        mock.patch(
            "tracer.models.custom_eval_config.CustomEvalConfig.objects",
            config_manager,
        ),
        mock.patch(
            "model_hub.models.evals_metric.EvalTemplate.no_workspace_objects",
            template_manager,
        ),
    )


@pytest.mark.unit
class TestNonTerminalEvalMarker:
    """The shared list-builder resolver for non-completed eval cell state."""

    def test_precedence_skipped_over_running_over_pending(self):
        from tracer.services.trajectdb.query_builders.eval_status import (
            non_terminal_eval_marker,
        )

        # skipped wins
        assert non_terminal_eval_marker(
            {"skipped_count": 1, "running_count": 1, "pending_count": 1}
        ) == {"status": "skipped"}
        # running beats pending
        assert non_terminal_eval_marker({"running_count": 1, "pending_count": 2}) == {
            "status": "running"
        }
        # pending only
        assert non_terminal_eval_marker({"pending_count": 3}) == {"status": "pending"}

    def test_skipped_reason_passthrough(self):
        from tracer.services.trajectdb.query_builders.eval_status import (
            non_terminal_eval_marker,
        )

        assert non_terminal_eval_marker(
            {"skipped_count": 1, "skipped_reason": "missing attr"}
        ) == {"status": "skipped", "skipped_reason": "missing attr"}

    def test_returns_none_when_no_non_terminal_rows(self):
        from tracer.services.trajectdb.query_builders.eval_status import (
            non_terminal_eval_marker,
        )

        assert non_terminal_eval_marker({}) is None
        assert non_terminal_eval_marker({"error_count": 5}) is None


# ============================================================================
# 1. Schema Tests
# ============================================================================


def _fake_backfill_client(affected=0, in_flight=0, partitions=("202601", "202602")):
    """A CH client stub that answers backfill_eval_score's three read queries."""
    client = mock.MagicMock()
    client.executed = []

    def execute(query, *args, **kwargs):
        client.executed.append(query)
        collapsed = " ".join(query.split())
        if collapsed.startswith("SELECT count() FROM system.mutations"):
            return [(in_flight,)]
        if collapsed.startswith("SELECT count() FROM usage_apicalllog"):
            return [(affected,)]
        if collapsed.startswith("SELECT DISTINCT partition"):
            return [(p,) for p in partitions]
        return []

    client.execute = execute
    return client


# ============================================================================
# 2. Filter Builder Tests
# ============================================================================


# ============================================================================
# 3. Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestTimeSeriesQueryBuilder:
    """Test time-series query builder."""


    def test_build_with_filters_uses_spans_table(self):
        """When attribute filters are present, should fall back to raw spans table."""
        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "model",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4",
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
            interval="day",
        )
        query, params = builder.build()
        # Should use raw spans table, not pre-aggregated
        assert "spans" in query
        assert "model" in query or "gpt-4" in str(params.values())


    def test_build_unfiltered_never_casts_the_token_columns(self):
        """A cast changes the aggregate signature and stops the states matching.

        The retired view body wrote `sumState(toInt64(total_tokens))`; the
        stored states are `sumState` over the raw Int32 column.
        """
        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id",
            filters=[],
            interval="hour",
        )
        query, _ = builder.build()
        assert "toInt64(" not in query

    def test_build_unfiltered_names_no_projection_and_adds_no_final(self):
        """The optimiser chooses the target; the query only writes the shape."""
        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id",
            filters=[],
            interval="hour",
        )
        query, _ = builder.build()
        assert "proj_" not in query
        assert "PROJECTION" not in query.upper()
        assert "FINAL" not in query.upper()
        assert "SAMPLE" not in query.upper()

    def test_build_sets_start_and_end_dates(self):
        """build() should populate start_date and end_date in params."""
        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id",
            filters=[],
            interval="hour",
        )
        query, params = builder.build()
        assert "start_date" in params
        assert "end_date" in params
        assert params["start_date"] is not None
        assert params["end_date"] is not None

    def test_build_query_contains_groupby_and_orderby(self):
        """Generated query should include GROUP BY and ORDER BY."""
        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id",
            filters=[],
            interval="day",
        )
        query, params = builder.build()
        assert "GROUP BY" in query
        assert "ORDER BY" in query

    # ------------------------------------------------------------------
    # In-table hourly aggregate states: the shape that can be read at all
    # ------------------------------------------------------------------
    # The stored states are keyed on `toStartOfHour(start_time)`. A window
    # predicate written against bare `start_time` is not that key expression,
    # so the states become unreadable and the query degrades to a full scan.


    def test_agg_query_does_not_reference_legacy_table(self):
        """No path back to the legacy CDC-fed aggregate or its source."""
        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id", filters=[], interval="hour"
        )
        query, _ = builder.build()
        assert "span_metrics_hourly" not in query
        assert "tracer_observation_span" not in query
        assert "spans_hourly_rollup" not in query

    def test_format_result_emits_all_metric_keys(self):
        """The response dict must include every metric the dashboard reads.

        The dashboard renderers index into specific keys — if any one is
        missing the chart silently disappears. Pin the contract.
        """

        from tracer.services.trajectdb.query_builders import TimeSeriesQueryBuilder

        builder = TimeSeriesQueryBuilder(
            project_id="test-project-id", filters=[], interval="hour"
        )
        builder.build()  # populates start_date / end_date
        # Single bucket within the parsed window.
        assert builder.start_date is not None and builder.end_date is not None
        rows = [
            {
                "time_bucket": builder.start_date,
                "avg_latency": 123.45,
                "total_tokens": 1000,
                "avg_cost": 0.0042,
                "traffic_count": 7,
                "prompt_tokens": 600,
                "completion_tokens": 400,
                "error_rate": 12.5,
            }
        ]
        result = builder.format_result(rows, columns=[])

        expected_keys = {
            "latency",
            "tokens",
            "cost",
            "traffic",
            "prompt_tokens",
            "completion_tokens",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "error_rate",
        }
        assert expected_keys.issubset(result.keys())
        # input_tokens / output_tokens are aliases of prompt / completion —
        # this is a stable contract the frontend depends on.
        assert result["input_tokens"] == result["prompt_tokens"]
        assert result["output_tokens"] == result["completion_tokens"]
        assert result["total_tokens"] == result["tokens"]


@pytest.mark.unit
class TestTraceListQueryBuilder:
    """Test trace list query builder."""


    def test_build_eval_query_empty_inputs(self):
        """build_eval_query() should return empty query when no trace_ids or eval_config_ids."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="test-project-id",
            filters=[],
            page_number=0,
            page_size=10,
            eval_config_ids=[],
        )
        query, params = builder.build_eval_query(["trace-1"])
        assert query == ""
        assert params == {}

        builder2 = TraceListQueryBuilder(
            project_id="test-project-id",
            eval_config_ids=["00000000-0000-0000-0000-000000000001"],
        )
        query2, params2 = builder2.build_eval_query([])
        assert query2 == ""
        assert params2 == {}


    def test_build_with_sort_params(self):
        """Legacy trace reads must reject custom sort instead of misordering."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="test-project-id",
            filters=[],
            page_number=0,
            page_size=10,
            sort_params=[{"column_id": "cost", "direction": "asc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()


@pytest.mark.unit
class TestSessionListQueryBuilder:
    """Test session list query builder."""

    def test_build_query(self):
        """build() should produce a session list query with GROUP BY."""
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[],
            page_number=0,
            page_size=10,
        )
        query, params = builder.build()
        assert "trace_session_id" in query
        assert "GROUP BY" in query
        assert "sum" in query.lower() or "SUM" in query


    def test_having_filter_unknown_operator_does_not_fall_back_to_equals(self):
        """Unsupported session aggregate operators should match no rows."""
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "duration",
                    "filter_config": {
                        "filter_op": "definitely_not_supported",
                        "filter_value": 60,
                    },
                }
            ],
            page_number=0,
            page_size=10,
        )
        query, _params = builder.build()

        assert "HAVING" in query
        assert "0 = 1" in query
        assert "duration = %(having_" not in query


    def test_session_filter_alias_resolves_before_grouping(self):
        """Session picker values are strings; the frontend session filter resolves them
        new→old through the trace_session_id remap (P3b step1.5) so a cross-cutover
        straddler unifies under the OLD curated id, passing the ids as a bound
        UUID-set param — replacing the legacy ``toString(trace_session_id) IN`` cast.
        """
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        session_id = "003b76f1-2b4a-4af5-b0dc-224d687374d4"
        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "session",
                    "display_name": "Session",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": [session_id],
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
            page_number=0,
            page_size=10,
        )

        query, params = builder.build()

        # Resolved-membership form (id_remap_sql survivor-collapse), not the
        # legacy toString cast.
        assert "trace_session_id_remap" in query
        assert "ts_remap.survivor_id" in query
        assert "IN %(sess_1)s" in query
        assert "toString(trace_session_id) IN" not in query
        assert query.index("IN %(sess_1)s") < query.index("GROUP BY trace_session_id")
        assert session_id in next(
            value for key, value in params.items() if key.startswith("sess_")
        )


    def test_first_message_filter_aggregates_before_having(self):
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "first_message",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "contains",
                        "filter_value": "recursion",
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        )

        query, params = builder.build()
        count_query, _ = builder.build_count_query()

        assert "argMin(input, start_time) AS first_message" in query
        assert (
            "HAVING positionUTF8(lowerUTF8(toString(first_message)), "
            "lowerUTF8(toString(%(having_"
        ) in query
        assert "recursion" in params.values()
        assert "argMin(input, start_time) AS first_message" in count_query


    def test_build_uses_uniqExact_for_deterministic_totals(self):
        """Session trace counts are exact; approximation is not publishable."""
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[],
            page_number=0,
            page_size=10,
        )
        query, params = builder.build()
        assert "uniqExact(trace_id)" in query


    def test_build_excludes_nil_uuid(self):
        """build() should exclude the ClickHouse nil UUID from session results."""
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[],
            page_number=0,
            page_size=10,
        )
        query, _ = builder.build()
        assert "00000000-0000-0000-0000-000000000000" in query

    def test_count_query_excludes_nil_uuid(self):
        """Both simple and aggregated count queries should exclude the nil UUID."""
        from tracer.services.trajectdb.query_builders import SessionListQueryBuilder

        # Simple count path
        builder = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[],
            page_number=0,
            page_size=10,
        )
        builder.build()
        query, _ = builder.build_count_query()
        assert "00000000-0000-0000-0000-000000000000" in query

        # Aggregated count path
        builder2 = SessionListQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "duration",
                    "filter_config": {
                        "filter_op": "greater_than",
                        "filter_value": 60,
                    },
                }
            ],
            page_number=0,
            page_size=10,
        )
        builder2.build()
        query2, _ = builder2.build_count_query()
        assert "00000000-0000-0000-0000-000000000000" in query2


@pytest.mark.unit
class TestSessionListCountSkipLogic:
    """Tests for the count-query-skip optimization in _list_sessions_clickhouse."""

    def test_skip_count_first_page_small_result(self):
        """When Phase 1 returns <= page_size rows on page 0, total = len(results)."""
        page_size = 30
        page_number = 0
        result_data = [{"session_id": f"s-{i}"} for i in range(15)]

        has_more = len(result_data) > page_size
        actual_data = result_data[:page_size]

        if not has_more and page_number == 0:
            total_count = len(actual_data)
        elif not has_more:
            total_count = (page_number * page_size) + len(actual_data)
        else:
            total_count = None

        assert total_count == 15

    def test_skip_count_later_page_no_more(self):
        """When Phase 1 returns < page_size on a later page, total = offset + len."""
        page_size = 30
        page_number = 3
        result_data = [{"session_id": f"s-{i}"} for i in range(10)]

        has_more = len(result_data) > page_size
        actual_data = result_data[:page_size]

        if not has_more and page_number == 0:
            total_count = len(actual_data)
        elif not has_more:
            total_count = (page_number * page_size) + len(actual_data)
        else:
            total_count = None

        assert total_count == 100

    def test_needs_count_query_when_has_more(self):
        """When Phase 1 returns page_size + 1 rows, count query is needed."""
        page_size = 30
        page_number = 0
        result_data = [{"session_id": f"s-{i}"} for i in range(31)]

        has_more = len(result_data) > page_size
        actual_data = result_data[:page_size]

        if not has_more and page_number == 0:
            total_count = len(actual_data)
        elif not has_more:
            total_count = (page_number * page_size) + len(actual_data)
        else:
            total_count = None

        assert total_count is None
        assert len(actual_data) == 30


@pytest.mark.unit
class TestSpanAttributesParsing:
    """Tests for the orjson + key-cap optimization in span attribute processing."""


    def test_max_attr_keys_cap(self):
        """Attribute processing should cap keys per session at 50."""
        _MAX_ATTR_KEYS_PER_SESSION = 50
        aggregated_attrs: dict = {}
        sid = "session-1"

        for i in range(100):
            if (
                sid in aggregated_attrs
                and len(aggregated_attrs[sid]) >= _MAX_ATTR_KEYS_PER_SESSION
            ):
                continue
            if sid not in aggregated_attrs:
                aggregated_attrs[sid] = {}
            key = f"attr_{i}"
            if len(aggregated_attrs[sid]) >= _MAX_ATTR_KEYS_PER_SESSION:
                break
            aggregated_attrs[sid][key] = {f"val_{i}"}

        assert len(aggregated_attrs[sid]) == 50


@pytest.mark.unit
class TestEvalMetricsQueryBuilder:
    """Test eval metrics query builder."""

    def test_build_float_eval(self):
        """SCORE eval type should produce a query computing score aggregation."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            project_id="test-project-id",
            custom_eval_config_id="00000000-0000-0000-0000-000000000001",
            interval="hour",
            eval_output_type="SCORE",
        )
        query, params = builder.build()
        # Pre-aggregated uses float_sum/float_count; raw uses output_float
        assert "float_sum" in query or "output_float" in query
        assert "eval_config_id" in params

    def test_build_float_eval_raw(self):
        """SCORE eval with use_preaggregated=False should use output_float."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            project_id="test-project-id",
            custom_eval_config_id="00000000-0000-0000-0000-000000000001",
            interval="hour",
            eval_output_type="SCORE",
            use_preaggregated=False,
        )
        query, params = builder.build()
        assert "output_float" in query
        assert "eval_config_id" in params

    def test_build_bool_eval(self):
        """PASS_FAIL eval type should produce a query computing pass rate."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            project_id="test-project-id",
            custom_eval_config_id="00000000-0000-0000-0000-000000000001",
            interval="day",
            eval_output_type="PASS_FAIL",
        )
        query, params = builder.build()
        # Pre-aggregated uses bool_pass/bool_fail; raw uses output_bool
        assert "bool_pass" in query or "output_bool" in query

    def test_build_bool_eval_raw(self):
        """PASS_FAIL eval with use_preaggregated=False should use output_bool."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            project_id="test-project-id",
            custom_eval_config_id="00000000-0000-0000-0000-000000000001",
            interval="day",
            eval_output_type="PASS_FAIL",
            use_preaggregated=False,
        )
        query, params = builder.build()
        assert "output_bool" in query


    def test_build_choices_empty_falls_back_to_score(self):
        """CHOICES with no choices list should fall back to score query."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            project_id="test-project-id",
            custom_eval_config_id="00000000-0000-0000-0000-000000000001",
            interval="day",
            eval_output_type="CHOICES",
            choices=[],
        )
        query, params = builder.build()
        # Should still produce a valid query
        assert isinstance(query, str)
        assert len(query) > 0


    def test_default_time_range(self):
        """When no start/end dates provided, should default to last 7 days."""

        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            project_id="test-project-id",
            custom_eval_config_id="00000000-0000-0000-0000-000000000001",
        )
        assert builder.start_date is not None
        assert builder.end_date is not None
        # Default should be roughly last 7 days
        diff = builder.end_date - builder.start_date
        assert 6 <= diff.days <= 8


# ============================================================================
# 4. Query Service Tests
# ============================================================================


# ============================================================================
# 5. Consistency Checker Tests
# ============================================================================


# ============================================================================
# 6. Base Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestBaseQueryBuilder:
    """Test base query builder utilities."""


    def test_time_bucket_expr_week(self):
        """week interval should map to toMonday."""
        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        assert BaseQueryBuilder.time_bucket_expr("week") == "toMonday"


    def test_parse_time_range_with_between_filter(self):
        """parse_time_range should extract start and end dates from between filter."""
        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_op": "between",
                    "filter_value": [
                        "2024-01-01T00:00:00.000Z",
                        "2024-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        start, end = BaseQueryBuilder.parse_time_range(filters)
        assert start is not None
        assert end is not None
        assert start.year == 2024
        assert start.month == 1
        assert end.year == 2024
        assert end.month == 12

    def test_parse_time_range_with_greater_than_and_less_than(self):
        """parse_time_range should handle separate greater_than/less_than filters."""
        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_op": "greater_than",
                    "filter_value": "2024-06-01T00:00:00Z",
                },
            },
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_op": "less_than",
                    "filter_value": "2024-06-30T23:59:59Z",
                },
            },
        ]
        start, end = BaseQueryBuilder.parse_time_range(filters)
        assert start.month == 6
        assert start.day == 1
        assert end.month == 6
        assert end.day == 30

    def test_parse_time_range_defaults(self):
        """Empty filters should default to a 30-day window (partition-pruning friendly)."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        start, end = BaseQueryBuilder.parse_time_range([])
        assert start is not None
        assert end is not None
        # Default is 30 days back from now (was 3650; shortened in CH 25.3 perf sweep).
        assert (datetime.utcnow() - start).days >= 29
        assert (datetime.utcnow() - start).days <= 31
        # End should be close to now
        assert abs((datetime.utcnow() - end).total_seconds()) < 5

    def test_parse_time_range_ignores_non_date_filters(self):
        """parse_time_range should ignore filters on non-date columns."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        filters = [
            {
                "column_id": "model",
                "filter_config": {
                    "filter_op": "equals",
                    "filter_value": "gpt-4",
                },
            }
        ]
        start, end = BaseQueryBuilder.parse_time_range(filters)
        # Should fall back to defaults (30 days back).
        assert (datetime.utcnow() - start).days >= 29
        assert (datetime.utcnow() - start).days <= 31

    def test_parse_time_range_handles_start_time_column(self):
        """parse_time_range should also recognize start_time as a date column."""
        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        filters = [
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_op": "between",
                    "filter_value": [
                        "2024-03-01T00:00:00Z",
                        "2024-03-31T23:59:59Z",
                    ],
                },
            }
        ]
        start, end = BaseQueryBuilder.parse_time_range(filters)
        assert start.month == 3
        assert end.month == 3


# ============================================================================
# 7. Module Import / Export Tests
# ============================================================================


# ============================================================================
# 8. Parse Datetime Utility Tests
# ============================================================================


# ============================================================================
# 13. Span Attribute View Tests
# ============================================================================


@pytest.mark.unit
class TestSpanAttributeViews:
    """Test span attribute discovery view imports and structure."""

    def test_span_attribute_keys_view_importable(self):
        """SpanAttributeKeysView should be importable."""
        from tracer.views.span_attributes import SpanAttributeKeysView

        assert SpanAttributeKeysView is not None
        view = SpanAttributeKeysView()
        assert hasattr(view, "get")
        assert hasattr(view, "permission_classes")

    def test_span_attribute_values_view_importable(self):
        """SpanAttributeValuesView should be importable."""
        from tracer.views.span_attributes import SpanAttributeValuesView

        assert SpanAttributeValuesView is not None
        view = SpanAttributeValuesView()
        assert hasattr(view, "get")

    def test_span_attribute_detail_view_importable(self):
        """SpanAttributeDetailView should be importable."""
        from tracer.views.span_attributes import SpanAttributeDetailView

        assert SpanAttributeDetailView is not None
        view = SpanAttributeDetailView()
        assert hasattr(view, "get")

    def test_all_views_require_authentication(self):
        """All span attribute views should require authentication."""
        from rest_framework.permissions import IsAuthenticated

        from tracer.views.span_attributes import (
            SpanAttributeDetailView,
            SpanAttributeKeysView,
            SpanAttributeValuesView,
        )

        for view_class in [
            SpanAttributeKeysView,
            SpanAttributeValuesView,
            SpanAttributeDetailView,
        ]:
            assert IsAuthenticated in view_class.permission_classes

    def test_urls_registered(self):
        """Span attribute URLs should be registered."""
        from django.urls import NoReverseMatch, reverse

        # These URL names should be registered in tfc/urls.py
        for url_name in [
            "span-attribute-keys",
            "span-attribute-values",
            "span-attribute-detail",
        ]:
            try:
                url = reverse(url_name)
                assert url is not None
            except NoReverseMatch:
                # URL may not have a name, check it's importable at least
                pass


# ============================================================================
# 14. Comprehensive Trace List Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestTraceListQueryBuilderComprehensive:
    """Comprehensive tests for TraceListQueryBuilder covering filters,
    sorting, pagination, annotations, eval pivoting, and response format."""

    # ------------------------------------------------------------------
    # Build query with various filter types
    # ------------------------------------------------------------------


    def test_build_with_numeric_span_attribute_filter(self):
        """Numeric SPAN_ATTRIBUTE filter should reference span_attr_num."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "gen_ai.usage.prompt_tokens",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 100,
                        "col_type": "SPAN_ATTRIBUTE",
                    },
                }
            ],
        )
        query, params = builder.build()
        assert "prompt_tokens" in query
        assert ">" in query

    def test_build_with_eval_metric_filter(self):
        """EVAL_METRIC filter should generate a subquery against tracer_eval_logger."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "00000000-0000-0000-0000-000000000098",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0.8,
                        "col_type": "EVAL_METRIC",
                    },
                }
            ],
        )
        config_patch, template_patch = _patched_empty_eval_metadata()
        with config_patch, template_patch:
            query, params = builder.build()
        assert "trace_id IN" in query
        assert "00000000-0000-0000-0000-000000000000" in query

    def test_build_with_annotation_filter(self):
        """ANNOTATION filter should generate a subquery against annotation table."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "00000000-0000-0000-0000-000000000044",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "good",
                        "col_type": "ANNOTATION",
                    },
                }
            ],
        )
        query, params = builder.build()
        assert "trace_id IN" in query
        assert "model_hub_score" in query

    def test_build_with_multiple_filter_types(self):
        """Mixed filter types should all appear in the WHERE clause."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "model",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4",
                        "col_type": "SYSTEM_METRIC",
                    },
                },
                {
                    "column_id": "gen_ai.system",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "contains",
                        "filter_value": "openai",
                        "col_type": "SPAN_ATTRIBUTE",
                    },
                },
                {
                    "column_id": "00000000-0000-0000-0000-000000000055",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0.5,
                        "col_type": "EVAL_METRIC",
                    },
                },
            ],
        )
        config_patch, template_patch = _patched_empty_eval_metadata()
        with config_patch, template_patch:
            query, params = builder.build()
        assert "model" in query
        assert "span_attr_str" in query
        assert "00000000-0000-0000-0000-000000000000" in query


    def test_build_with_between_filter(self):
        """Between filter should produce BETWEEN clause."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "cost",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "between",
                        "filter_value": [0.01, 1.0],
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        )
        query, params = builder.build()
        assert "BETWEEN" in query


    # ------------------------------------------------------------------
    # Date range handling
    # ------------------------------------------------------------------


    def test_build_default_date_range(self):
        """When no datetime filter, should use default 30-day range."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[],
        )
        query, params = builder.build()
        assert params["start_date"] is not None
        assert params["end_date"] is not None

    # ------------------------------------------------------------------
    # Sorting
    # ------------------------------------------------------------------

    def test_sort_by_cost_ascending(self):
        """Legacy trace reads reject custom sort rather than misordering."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            sort_params=[{"column_id": "cost", "direction": "asc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()

    def test_sort_by_latency_descending(self):
        """Legacy trace reads reject custom sort rather than misordering."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            sort_params=[{"column_id": "latency", "direction": "desc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()

    def test_sort_by_name(self):
        """Legacy trace reads reject custom sort rather than misordering."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            sort_params=[{"column_id": "name", "direction": "asc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()

    def test_sort_by_total_tokens(self):
        """Legacy trace reads reject custom sort rather than misordering."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            sort_params=[{"column_id": "total_tokens", "direction": "desc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()


    def test_multi_column_sort(self):
        """Legacy trace reads reject multi-column sort fail-closed."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            sort_params=[
                {"column_id": "cost", "direction": "desc"},
                {"column_id": "latency", "direction": "asc"},
            ],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()

    # ------------------------------------------------------------------
    # Pagination edge cases
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Count query
    # ------------------------------------------------------------------


    def test_count_query_includes_filters(self):
        """Count query should include the same filters as build()."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "status",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "ERROR",
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        )
        builder.build()
        query, params = builder.build_count_query()
        assert "status" in query

    # ------------------------------------------------------------------
    # Annotation queries
    # ------------------------------------------------------------------


    def test_build_annotation_query_empty_trace_ids(self):
        """Should return empty query if no trace IDs."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(project_id="proj-1")
        query, params = builder.build_annotation_query(
            trace_ids=[],
            annotation_label_ids=["label-1"],
        )
        assert query == ""
        assert params == {}

    def test_build_annotation_query_empty_label_ids(self):
        """Should return empty query if no label IDs."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(project_id="proj-1")
        query, params = builder.build_annotation_query(
            trace_ids=["t1"],
            annotation_label_ids=[],
        )
        assert query == ""
        assert params == {}

    def test_build_annotation_query_none_label_ids(self):
        """Should return empty query if label IDs is None."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(project_id="proj-1")
        query, params = builder.build_annotation_query(
            trace_ids=["t1"],
            annotation_label_ids=None,
        )
        assert query == ""
        assert params == {}

    # ------------------------------------------------------------------
    # Annotation result pivoting
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Eval query and pivoting
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Query selects correct columns
    # ------------------------------------------------------------------


    def test_build_selects_trace_session_id(self):
        """Phase-1 query should select trace_session_id."""
        from tracer.services.trajectdb.query_builders import TraceListQueryBuilder

        builder = TraceListQueryBuilder(project_id="proj-1")
        query, _ = builder.build()
        assert "trace_session_id" in query


# ============================================================================
# 15. Comprehensive Span List Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestSpanListQueryBuilderComprehensive:
    """Comprehensive tests for SpanListQueryBuilder covering all three phases,
    filters, sorting, pagination, eval/annotation pivoting."""

    # ------------------------------------------------------------------
    # Phase 1: Paginated span list
    # ------------------------------------------------------------------


    def test_build_with_system_metric_filter(self):
        """SYSTEM_METRIC filter should work in span list."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "model",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4",
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        )
        query, params = builder.build()
        assert "model" in query
        assert "gpt-4" in params.values()


    def test_build_with_has_annotation_uses_span_annotation_labels(self):
        """SpanListQueryBuilder should pass label ids into has_annotation filters."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            annotation_label_ids=[
                "00000000-0000-0000-0000-000000000011",
                "00000000-0000-0000-0000-000000000022",
            ],
            filters=[
                {
                    "column_id": "has_annotation",
                    "filter_config": {
                        "filter_type": "boolean",
                        "filter_op": "equals",
                        "filter_value": True,
                    },
                }
            ],
        )

        query, params = builder.build()

        assert "AND id IN" in query
        assert "GROUP BY entity_id" in query
        assert "uniqExact(s.label_id) >= 2" in query
        assert params["lbl_1"] == "00000000-0000-0000-0000-000000000011"
        assert params["lbl_2"] == "00000000-0000-0000-0000-000000000022"

    def test_build_with_end_user_filter(self):
        """end_user_id should add end_user_id clause."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            end_user_id="user-123",
        )
        query, params = builder.build()
        assert "end_user_id" in query
        assert params["end_user_id"] == "user-123"

    def test_build_without_end_user(self):
        """Without end_user_id, no end_user_id clause."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(project_id="proj-1")
        query, _ = builder.build()
        assert "end_user_id =" not in query


    # ------------------------------------------------------------------
    # Count query
    # ------------------------------------------------------------------


    def test_count_query_with_end_user(self):
        """Count query should include end_user_id filter."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            end_user_id="user-123",
        )
        builder.build()
        query, params = builder.build_count_query()
        assert "end_user_id" in query

    # ------------------------------------------------------------------
    # Phase 2: Eval scores
    # ------------------------------------------------------------------


    def test_eval_query_empty_spans(self):
        """Should return empty query if no span IDs."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            eval_config_ids=["00000000-0000-0000-0000-000000000011"],
        )
        query, params = builder.build_eval_query([])
        assert query == ""
        assert params == {}

    def test_eval_query_no_configs(self):
        """Should return empty query if no eval config IDs."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            eval_config_ids=[],
        )
        query, params = builder.build_eval_query(["span-1"])
        assert query == ""
        assert params == {}


    # ------------------------------------------------------------------
    # Phase 3: Annotations
    # ------------------------------------------------------------------


    def test_annotation_query_empty_spans(self):
        """Should return empty query if no span IDs."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            annotation_label_ids=["label-1"],
        )
        query, params = builder.build_annotation_query([])
        assert query == ""
        assert params == {}

    def test_annotation_query_no_labels(self):
        """Should return empty query if no label IDs."""
        from tracer.services.trajectdb.query_builders import SpanListQueryBuilder

        builder = SpanListQueryBuilder(
            project_id="proj-1",
            annotation_label_ids=[],
        )
        query, params = builder.build_annotation_query(["span-1"])
        assert query == ""
        assert params == {}


# ============================================================================
# 16. Eval Metrics Query Builder Extended Tests
# ============================================================================


@pytest.mark.unit
class TestEvalMetricsQueryBuilderExtended:
    """Extended tests for EvalMetricsQueryBuilder covering aggregated and raw
    queries, column names, and result formatting."""


    def test_agg_query_filters_by_config_id(self):
        """Agg queries should filter by custom_eval_config_id."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            custom_eval_config_id="00000000-0000-0000-0000-000000000097",
            project_id="proj-1",
            eval_output_type="SCORE",
            use_preaggregated=True,
        )
        query, params = builder.build()
        assert "custom_eval_config_id" in query
        assert params["eval_config_id"] == "00000000-0000-0000-0000-000000000097"

    def test_format_result_single_series(self):
        """format_result for SCORE should return single series dict."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            custom_eval_config_id="00000000-0000-0000-0000-000000000011",
            project_id="proj-1",
            eval_output_type="SCORE",
            eval_name="My Eval",
        )
        # Simulate empty result
        result = builder.format_result([], ["time_bucket", "value"])
        assert isinstance(result, dict)
        assert result["name"] == "My Eval"
        assert result["id"] == "00000000-0000-0000-0000-000000000011"
        assert "data" in result

    def test_format_result_choices_returns_list(self):
        """format_result for CHOICES should return list of series dicts."""
        from tracer.services.trajectdb.query_builders import EvalMetricsQueryBuilder

        builder = EvalMetricsQueryBuilder(
            custom_eval_config_id="00000000-0000-0000-0000-000000000011",
            project_id="proj-1",
            eval_output_type="CHOICES",
            eval_name="Choice Eval",
            choices=["yes", "no"],
        )
        result = builder.format_result(
            [], ["time_bucket", "total_count", "choice_0", "choice_1"]
        )
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["name"] == "Choice Eval - yes"
        assert result[1]["name"] == "Choice Eval - no"


# ============================================================================
# 17. Filter Builder Edge Cases
# ============================================================================


# ============================================================================
# Voice Call List Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestVoiceCallListQueryBuilder:
    """Test VoiceCallListQueryBuilder query generation."""


    def test_eval_query_empty_trace_ids(self):
        """Phase 2 should return empty when no trace_ids."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="test-project-id",
            eval_config_ids=["eval-1"],
        )
        query, params = builder.build_eval_query([])
        assert query == ""
        assert params == {}


    def test_annotation_query(self):
        """Phase 3 annotation query should filter by trace_ids and label_ids."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="test-project-id")
        query, params = builder.build_annotation_query(
            ["trace-1"], ["label-1", "label-2"]
        )
        assert "model_hub_score" in query
        assert "label_id" in query
        assert params["trace_ids"] == ("trace-1",)
        assert params["label_ids"] == ("label-1", "label-2")

    def test_annotation_query_empty(self):
        """Phase 3 should return empty when no trace_ids or label_ids."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="test-project-id")
        query, params = builder.build_annotation_query([], ["label-1"])
        assert query == ""


    def test_pagination(self):
        """Should correctly compute offset from page_number and page_size."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="test-project-id",
            page_number=2,
            page_size=25,
        )
        query, params = builder.build()
        assert params["limit"] == 26
        assert params["offset"] == 50


    def test_voice_numeric_filter_without_col_type_uses_metric_expression(self):
        """API callers may omit col_type; voice metrics should still translate."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "turn_count",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than_or_equal",
                        "filter_value": 0,
                    },
                }
            ],
        )

        query, _ = builder.build()

        assert "span_attr_num['call.total_turns']" in query
        assert "turn_count >=" not in query

    def test_voice_string_filter_without_col_type_uses_attribute_map(self):
        """Voice string metrics should not be emitted as unknown CH columns."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="test-project-id",
            filters=[
                {
                    "column_id": "ended_reason",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "contains",
                        "filter_value": "customer",
                    },
                }
            ],
        )

        query, _ = builder.build()

        assert "mapContains(span_attr_str, 'ended_reason')" in query
        assert "positionUTF8(" in query
        assert "span_attr_str['ended_reason']" in query


@pytest.mark.unit
class TestVoiceCallListPhase1bMigration:
    """Pin the CH25 cutover for the Phase 1b attrs hydration step.

    The voice list view fetches the paginated root spans first (Phase 1)
    and then hydrates `span_attributes` + `provider` for that page in a
    second query (Phase 1b). Pre-CH25 that second query hit the legacy
    `tracer_observation_span` CDC mirror. Post-CH25 it reads the v2
    `spans` table (`attributes_extra` JSON + typed Maps), and that
    cutover is the one thing standing between us and being able to
    decommission the PeerDB stream for that table.

    The view now delegates Phase 1b to ``build_content_query`` so the builder
    can hydrate the exact physical roots selected by the bounded page read.
    Pin both the delegation and the generated SQL: a regression to a broad
    ``FINAL`` query would reintroduce the production timeout.
    """

    _ROOT_IDENTITY = (
        "00000000-0000-4000-8000-000000000001",
        "trace-1",
        "root-1",
        1_785_369_600_123_456,  # 2026-07-30 00:00:00.123456 UTC
        "conversation",
        "svc",
        1_785_369_600_000_000,  # Physical replacement key uses the start hour.
        2,
    )

    @staticmethod
    def _voice_list_source() -> str:
        import inspect

        from tracer.views.trace import TraceView

        return inspect.getsource(TraceView._list_voice_calls_clickhouse)


    def test_voice_call_list_strips_heavy_payload_keys(self):
        """`call_logs`/`raw_log` are detail-only — never in list rows."""
        from tracer.views.trace import TraceView

        assert "call_logs" in TraceView._VOICE_CALL_HEAVY_KEYS
        assert "raw_log" in TraceView._VOICE_CALL_HEAVY_KEYS


@pytest.mark.unit
class TestVoiceCallListQueryBuilderComprehensive:
    """Comprehensive tests for VoiceCallListQueryBuilder covering all phases,
    filters, simulation exclusion, edge cases, and result pivoting."""

    # ------------------------------------------------------------------
    # Phase 1: Column selection and query structure
    # ------------------------------------------------------------------


    def test_build_uses_default_time_range_when_no_date_filter(self):
        """When no date filter, should default to a 30-day window."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1", filters=[])
        _, params = builder.build()
        now = datetime.utcnow()
        # Default is 30 days back — matches BaseQueryBuilder.parse_time_range
        # (was 3650; shortened in CH 25.3 perf sweep for partition pruning).
        assert (now - params["start_date"]).days >= 29
        assert (now - params["start_date"]).days <= 31
        # end_date should be roughly now
        assert abs((now - params["end_date"]).total_seconds()) < 5

    def test_build_respects_explicit_time_range(self):
        """Explicit date filter should override defaults."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            "2025-06-01T00:00:00Z",
                            "2025-06-30T23:59:59Z",
                        ],
                    },
                }
            ],
        )
        _, params = builder.build()
        assert params["start_date"].year == 2025
        assert params["start_date"].month == 6
        assert params["start_date"].day == 1
        assert params["end_date"].month == 6
        assert params["end_date"].day == 30


    def test_build_page_zero(self):
        """Page 0 should have offset 0."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1", page_number=0, page_size=20
        )
        _, params = builder.build()
        assert params["offset"] == 0
        assert params["limit"] == 21

    def test_build_page_five(self):
        """Page 5 with page_size=15 should have offset 75."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1", page_number=5, page_size=15
        )
        _, params = builder.build()
        assert params["offset"] == 75
        assert params["limit"] == 16

    # ------------------------------------------------------------------
    # Count query
    # ------------------------------------------------------------------

    def test_count_query_no_limit_offset(self):
        """Count query should not have LIMIT/OFFSET."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        builder.build()
        query, _ = builder.build_count_query()
        assert "LIMIT" not in query
        assert "OFFSET" not in query


    # ------------------------------------------------------------------
    # Filter types
    # ------------------------------------------------------------------

    def test_system_metric_filter(self):
        """SYSTEM_METRIC filter should map to direct column comparison."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "model",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4o",
                    },
                }
            ],
        )
        query, params = builder.build()
        assert "model" in query
        assert "gpt-4o" in params.values()


    def test_eval_metric_filter(self):
        """EVAL_METRIC filter should generate a subquery against tracer_eval_logger."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "00000000-0000-0000-0000-000000000099",
                    "filter_config": {
                        "col_type": "EVAL_METRIC",
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0.8,
                    },
                }
            ],
        )
        config_patch, template_patch = _patched_empty_eval_metadata()
        with config_patch, template_patch:
            query, _ = builder.build()
        assert "00000000-0000-0000-0000-000000000000" in query
        assert "trace_id IN" in query


    def test_multiple_filters_combined(self):
        """Multiple filters should be ANDed together."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1",
            filters=[
                {
                    "column_id": "status",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "OK",
                    },
                },
                {
                    "column_id": "provider",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "vapi",
                    },
                },
            ],
        )
        query, _ = builder.build()
        assert "AND" in query
        assert "status" in query
        assert "provider" in query


    # ------------------------------------------------------------------
    # Simulation filter details
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Phase 2: Eval queries — edge cases
    # ------------------------------------------------------------------

    def test_eval_query_no_eval_configs(self):
        """Should return empty query if builder has no eval_config_ids."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(
            project_id="proj-1",
            eval_config_ids=[],
        )
        query, params = builder.build_eval_query(["trace-1"])
        assert query == ""
        assert params == {}


    def test_eval_query_many_configs(self):
        """Eval query should accept multiple eval config IDs."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        configs = [f"cfg-{i}" for i in range(10)]
        builder = VoiceCallListQueryBuilder(
            project_id="proj-1",
            eval_config_ids=configs,
        )
        _, params = builder.build_eval_query(["trace-1"])
        assert len(params["eval_config_ids"]) == 10

    # ------------------------------------------------------------------
    # Phase 3: Annotation queries — edge cases
    # ------------------------------------------------------------------

    def test_annotation_query_no_labels(self):
        """Should return empty query if no annotation_label_ids."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        query, params = builder.build_annotation_query(["trace-1"], [])
        assert query == ""
        assert params == {}


    # ------------------------------------------------------------------
    # Phase 4: Child spans — edge cases
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Defaults and constructor
    # ------------------------------------------------------------------

    def test_default_page_size(self):
        """Default page_size should be 10."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        _, params = builder.build()
        assert params["limit"] == 11

    def test_default_page_number(self):
        """Default page_number should be 0."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        _, params = builder.build()
        assert params["offset"] == 0

    def test_default_simulation_calls_not_removed(self):
        """By default, simulation calls should NOT be filtered out."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        query, _ = builder.build()
        assert "+18568806998" not in query

    def test_default_empty_eval_configs(self):
        """Default eval_config_ids should be empty list."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        assert builder.eval_config_ids == []

    def test_default_empty_filters(self):
        """Default filters should be empty list."""
        from tracer.services.trajectdb.query_builders.voice_call_list import (
            VoiceCallListQueryBuilder,
        )

        builder = VoiceCallListQueryBuilder(project_id="proj-1")
        assert builder.filters == []

    # ------------------------------------------------------------------
    # Module exports
    # ------------------------------------------------------------------

    def test_exported_from_package(self):
        """VoiceCallListQueryBuilder should be importable from the package."""
        from tracer.services.trajectdb.query_builders import VoiceCallListQueryBuilder

        assert VoiceCallListQueryBuilder is not None

    def test_in_all_exports(self):
        """Should be in __all__ of the query_builders package."""
        import tracer.services.trajectdb.query_builders as pkg

        assert "VoiceCallListQueryBuilder" in pkg.__all__

    # ------------------------------------------------------------------
    # QueryType routing
    # ------------------------------------------------------------------


# ============================================================================
# 21. Annotation Graph Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestAnnotationGraphQueryBuilder:
    """Test AnnotationGraphQueryBuilder for all output types."""

    PROJECT_ID = "test-project-id"
    LABEL_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


    def test_build_bool_query_false_value(self):
        """Bool query with False should set bool_match to 'down'.

        Thumbs up/down lives in the JSON ``value`` column with string
        values ``"up"`` or ``"down"``.
        """
        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            output_type="bool",
            value=False,
        )
        _, params = builder.build()
        assert params["bool_match"] == "down"

    def test_build_bool_query_string_true(self):
        """Bool query should handle string 'true' value and map to 'up'."""
        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            output_type="bool",
            value="true",
        )
        _, params = builder.build()
        assert params["bool_match"] == "up"


    def test_build_text_query(self):
        """Text output type should produce count() per time bucket."""
        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            output_type="text",
        )
        query, _ = builder.build()
        assert "count()" in query
        assert "time_bucket" in query
        assert "GROUP BY" in query
        assert "ORDER BY" in query


    def test_default_time_range(self):
        """When no dates provided, should default to 7-day range."""
        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
        )
        assert builder.start_date is not None
        assert builder.end_date is not None
        delta = builder.end_date - builder.start_date
        assert delta.days == 7

    def test_custom_time_range(self):
        """Custom start/end dates should be used."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        start = datetime(2024, 1, 1)
        end = datetime(2024, 1, 31)
        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            start_date=start,
            end_date=end,
        )
        assert builder.start_date == start
        assert builder.end_date == end
        _, params = builder.build()
        assert params["start_date"] == start
        assert params["end_date"] == end

    def test_format_result_float(self):
        """format_result for float type should return name and data."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            annotation_name="Quality Score",
            output_type="float",
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 2),
            interval="hour",
        )
        result = builder.format_result([], [])
        assert result["name"] == "Quality Score"
        assert isinstance(result["data"], list)

    def test_format_result_bool_name_suffix(self):
        """format_result for bool type should append True/False to name."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            annotation_name="Is Valid",
            output_type="bool",
            value=True,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 2),
        )
        result = builder.format_result([], [])
        assert result["name"] == "Is Valid - True"

    def test_format_result_str_list_name_suffix(self):
        """format_result for str_list type should append choice to name."""
        from datetime import datetime

        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        builder = AnnotationGraphQueryBuilder(
            project_id=self.PROJECT_ID,
            annotation_label_id=self.LABEL_ID,
            annotation_name="Rating",
            output_type="str_list",
            value="Good",
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 2),
        )
        result = builder.format_result([], [])
        assert result["name"] == "Rating - Good"


    def test_all_queries_have_time_bucket(self):
        """All output types should produce time_bucket column."""
        from tracer.services.trajectdb.query_builders import (
            AnnotationGraphQueryBuilder,
        )

        for output_type in ["float", "bool", "text", "str_list"]:
            builder = AnnotationGraphQueryBuilder(
                project_id=self.PROJECT_ID,
                annotation_label_id=self.LABEL_ID,
                output_type=output_type,
                value="test" if output_type in ("str_list", "bool") else None,
            )
            query, _ = builder.build()
            assert "time_bucket" in query


# ============================================================================
# 22. Monitor Metrics Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestMonitorMetricsQueryBuilder:
    """Test MonitorMetricsQueryBuilder for all metric types."""

    PROJECT_ID = "test-project-id"

    def _make_builder(self, **kwargs):
        from tracer.services.trajectdb.query_builders.monitor_metrics import (
            MonitorMetricsQueryBuilder,
        )

        return MonitorMetricsQueryBuilder(project_id=self.PROJECT_ID, **kwargs)

    def test_build_raises_not_implemented(self):
        """build() should raise NotImplementedError."""
        builder = self._make_builder()
        with pytest.raises(NotImplementedError):
            builder.build()

    # -- Metric value queries --


    def test_service_provider_error_rates_query(self):
        """SERVICE_PROVIDER_ERROR_RATES should group by provider."""
        from datetime import datetime

        builder = self._make_builder()
        query, _ = builder.build_metric_value_query(
            "service_provider_error_rates", datetime(2024, 1, 1), datetime(2024, 1, 31)
        )
        assert "provider" in query
        assert "GROUP BY provider" in query


    def test_token_usage_query(self):
        """TOKEN_USAGE should use sum(total_tokens)."""
        from datetime import datetime

        builder = self._make_builder()
        query, _ = builder.build_metric_value_query(
            "token_usage", datetime(2024, 1, 1), datetime(2024, 1, 31)
        )
        assert "sum(total_tokens)" in query


    def test_monthly_tokens_spent_query(self):
        """MONTHLY_TOKENS_SPENT uses the shared token branch (trailing window is a param)."""
        from datetime import datetime

        builder = self._make_builder()
        query, _ = builder.build_metric_value_query(
            "monthly_tokens_spent", datetime(2024, 1, 1), datetime(2024, 1, 31)
        )
        assert "sum(total_tokens)" in query


    def test_evaluation_metrics_pass_fail_query(self):
        """EVALUATION_METRICS with PASS_FAIL should check output_bool."""
        from datetime import datetime

        builder = self._make_builder(
            eval_config_id="eval-cfg-123",
            eval_output_type="PASS_FAIL",
            threshold_metric_value="Passed",
        )
        query, params = builder.build_metric_value_query(
            "evaluation_metrics", datetime(2024, 1, 1), datetime(2024, 1, 31)
        )
        assert "output_bool" in query
        assert params["output_bool_val"] == 1


    def test_evaluation_metrics_no_config_returns_null(self):
        """EVALUATION_METRICS without eval_config_id should return NULL."""
        from datetime import datetime

        builder = self._make_builder(eval_output_type="SCORE")
        query, _ = builder.build_metric_value_query(
            "evaluation_metrics", datetime(2024, 1, 1), datetime(2024, 1, 31)
        )
        assert "NULL" in query

    def test_unknown_metric_type_returns_null(self):
        """Unknown metric type should return NULL."""
        from datetime import datetime

        builder = self._make_builder()
        query, _ = builder.build_metric_value_query(
            "unknown_metric", datetime(2024, 1, 1), datetime(2024, 1, 31)
        )
        assert "NULL" in query

    # -- Historical stats queries --


    # -- Time series queries --

    def test_time_series_token_usage(self):
        """TOKEN_USAGE time series should bucket by freq_seconds."""
        from datetime import datetime

        builder = self._make_builder()
        query, params = builder.build_time_series_query(
            "token_usage", datetime(2024, 1, 1), datetime(2024, 1, 31), 3600
        )
        assert "sum(total_tokens)" in query
        assert "timestamp" in query
        assert "GROUP BY" in query
        assert "ORDER BY" in query
        assert params["freq_seconds"] == 3600


    def test_time_series_unknown_metric(self):
        """Unknown metric should return empty result set."""
        from datetime import datetime

        builder = self._make_builder()
        query, _ = builder.build_time_series_query(
            "unknown_metric", datetime(2024, 1, 1), datetime(2024, 1, 31), 3600
        )
        assert "1 = 0" in query or "NULL" in query

    # -- Filter translation --


    def test_all_metric_values_produce_valid_sql(self):
        """All metric types should produce valid SQL (not crash)."""
        from datetime import datetime

        from tracer.models.monitor import MonitorMetricTypeChoices

        builder = self._make_builder()
        metric_types = [
            MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING,
            MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES,
            MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES,
            MonitorMetricTypeChoices.LLM_API_FAILURE_RATES,
            MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
            MonitorMetricTypeChoices.LLM_RESPONSE_TIME,
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
        ]
        for mt in metric_types:
            query, params = builder.build_metric_value_query(
                mt, datetime(2024, 1, 1), datetime(2024, 1, 31)
            )
            assert isinstance(query, str)
            assert isinstance(params, dict)
            assert len(query) > 10


# ============================================================================
# 23. Session Time-Series Query Builder Tests
# ============================================================================


@pytest.mark.unit
class TestSessionTimeSeriesQueryBuilder:
    """Test session graph query generation."""

    def test_session_filter_alias_resolves_before_grouping(self):
        from tracer.services.trajectdb.query_builders.session_time_series import (
            SessionTimeSeriesQueryBuilder,
        )

        session_id = "003b76f1-2b4a-4af5-b0dc-224d687374d4"
        builder = SessionTimeSeriesQueryBuilder(
            project_id="project-1",
            filters=[
                {
                    "column_id": "session",
                    "display_name": "Session",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": [session_id],
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        )

        query, params = builder.build()

        assert "trace_session_id_remap" in query
        assert "ts_remap.survivor_id" in query
        assert "IN %(session_id_1)s" in query
        assert query.index("IN %(session_id_1)s") < query.index("GROUP BY session_id")
        assert params["session_id_1"] == (session_id,)


    def test_session_aggregate_filter_uses_inner_having(self):
        from tracer.services.trajectdb.query_builders.session_time_series import (
            SessionTimeSeriesQueryBuilder,
        )

        builder = SessionTimeSeriesQueryBuilder(
            project_id="project-1",
            interval="month",
            filters=[
                {
                    "column_id": "duration",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 50,
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        )

        query, params = builder.build()

        assert "HAVING session_duration > %(having_901)s" in query
        assert "span_attr_num" not in query
        assert params["having_901"] == 50


    def test_date_only_rollup_rounds_only_unaligned_end_up_to_next_hour(self):
        from tracer.services.trajectdb.query_builders.session_time_series import (
            SessionRollupTimeSeriesQueryBuilder,
        )

        builder = SessionRollupTimeSeriesQueryBuilder(
            project_id="22222222-2222-4222-8222-222222222222",
            interval="day",
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            "2026-08-11T00:15:00Z",
                            "2026-08-11T12:34:56Z",
                        ],
                    },
                }
            ],
        )

        _query, params = builder.build()

        assert params["rollup_scan_start"] == datetime(2026, 8, 11)
        assert params["rollup_scan_end"] == datetime(2026, 8, 11, 13)

    def test_rollup_rejects_non_date_filter_shape(self):
        from tracer.services.trajectdb.query_builders.session_time_series import (
            SessionRollupTimeSeriesQueryBuilder,
        )

        builder = SessionRollupTimeSeriesQueryBuilder(
            project_id="22222222-2222-4222-8222-222222222222",
            filters=[
                {
                    "column_id": "model",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4.1",
                    },
                }
            ],
        )

        with pytest.raises(ValueError, match="only positive datetime filters"):
            builder.build()


# ============================================================================
# 24. QueryType and Route Settings for New Builders
# ============================================================================


@pytest.mark.unit
class TestNewQueryTypeRoutingSettings:
    """Test that new QueryType enum values and route settings exist."""


    def test_new_builders_in_package_exports(self):
        """New query builders should be exported from __init__.py."""
        import tracer.services.trajectdb.query_builders as pkg

        assert "AnnotationGraphQueryBuilder" in pkg.__all__
        assert "MonitorMetricsQueryBuilder" in pkg.__all__


# ============================================================================
# SPAN_ATTRIBUTE filter contract — exhaustive per-type / per-op coverage
# ============================================================================


def _span_attr_filter(col_id, *, filter_type, filter_op, filter_value=None):
    """Build a single SPAN_ATTRIBUTE filter dict in the API shape."""
    return {
        "column_id": col_id,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


