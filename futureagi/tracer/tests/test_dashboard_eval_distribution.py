"""Eval score distribution mode of the dashboard query endpoint."""

import uuid

import pytest

from tracer.serializers.dashboard import (
    DashboardPreviewQuerySerializer,
    DashboardQuerySerializer,
    DashboardWidgetSerializer,
)
from tracer.services.clickhouse.query_builders.dashboard import (
    InvalidMetricCombinationError,
    _distribution_edge,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.exact_aggregation_cache import exact_payload_is_complete
from tracer.views.dashboard import _normalize_dashboard_query_filters

_TEMPLATE_ID = str(uuid.uuid4())

# Canonical filters exactly as the widget editor sends them: one on the eval
# row itself, one that joins the trace's root span.
_FILTERS = [
    {
        "column_id": "eval_source",
        "property_id": "system_attribute:all:eval_source",
        "source": "all",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["tracer"],
            "col_type": "SYSTEM_METRIC",
        },
    },
    {
        "column_id": "is_final",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    },
]


def _config(query_mode=None, **metric_overrides):
    config = {
        "project_ids": [str(uuid.UUID(int=1))],
        "organization_id": str(uuid.UUID(int=2)),
        "workspace_id": str(uuid.UUID(int=3)),
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-01-01T00:00:00Z",
            "custom_end": "2026-01-08T00:00:00Z",
        },
        "metrics": [
            {
                "id": "quality",
                "name": "quality",
                "type": "eval_metric",
                "config_id": _TEMPLATE_ID,
                "output_type": "SCORE",
                "aggregation": "count",
                **metric_overrides,
            }
        ],
        "filters": _FILTERS,
    }
    if query_mode:
        config["query_mode"] = query_mode
    return _normalize_dashboard_query_filters(config)


def _build(query_mode=None, **metric_overrides):
    builder = DashboardQueryBuilderV2(_config(query_mode, **metric_overrides))
    # The public endpoint reads latest span state; build the same statement.
    builder._latest_state_spans_required = True
    return builder.build_metric_query(builder.metrics[0])


def _rows(*counts, low=0.0, high=1.0):
    return [
        {"bucket_index": index, "score_min": low, "score_max": high, "value": value}
        for index, value in counts
    ]


def _format(rows, **metric_info):
    builder = DashboardQueryBuilderV2(_config("distribution"))
    info = {"id": "quality", "name": "Quality", **metric_info}
    return builder.format_distribution_results([(info, rows)])


class TestDistributionBuckets:
    def test_bucket_edges_split_min_to_max_into_ten_with_closed_last_bucket(self):
        [metric] = _format(_rows((0, 2), (3, 1), (9, 4)))["metrics"]
        points = metric["series"][0]["data"]

        tenths = [round(step / 10, 1) for step in range(11)]
        assert [point["bucket_start"] for point in points] == tenths[:-1]
        assert [point["bucket_end"] for point in points] == tenths[1:]
        assert [point["value"] for point in points] == [2, 0, 0, 1, 0, 0, 0, 0, 0, 4]
        assert metric["unscored_count"] == 0
        assert metric["aggregation"] == "count"

    def test_bucket_edges_follow_a_negative_minimum(self):
        [metric] = _format(_rows((0, 1), (9, 1), low=-1.0, high=4.0))["metrics"]
        points = metric["series"][0]["data"]

        assert [point["bucket_start"] for point in points][:3] == [-1.0, -0.5, 0.0]
        assert points[-1] == {"bucket_start": 3.5, "bucket_end": 4.0, "value": 1}

    def test_equal_scores_keep_ten_zero_width_buckets_with_rows_in_the_first(self):
        [metric] = _format(_rows((0, 2), low=0.5, high=0.5))["metrics"]
        points = metric["series"][0]["data"]

        assert {(p["bucket_start"], p["bucket_end"]) for p in points} == {(0.5, 0.5)}
        assert [point["value"] for point in points] == [2] + [0] * 9

    def test_scores_on_edges_land_in_the_bucket_whose_reported_edges_hold_them(self):
        # The SQL counts the interior edges a score reaches, using the same
        # edge formula the formatter reports.
        sql = _build("distribution")[0]
        for i in range(1, 10):
            assert f"(dist_score >= (dist_lo * {10 - i} + dist_hi * {i}) / 10)" in sql

        [metric] = _format(_rows((0, 1), (5, 1), (9, 1), low=0.2, high=1.0))["metrics"]
        points = metric["series"][0]["data"]
        assert (points[0]["bucket_start"], points[-1]["bucket_end"]) == (0.2, 1.0)
        # 0.6 is an interior edge: it ends bucket 4 and starts bucket 5.
        assert points[4]["bucket_end"] == points[5]["bucket_start"] == 0.6

        edges = [point["bucket_start"] for point in points]
        for score in (0.2, 0.6, 1.0, *edges):
            # Python mirror of the SQL bucket rule.
            index = sum(score >= _distribution_edge(0.2, 1.0, i) for i in range(1, 10))
            point = points[index]
            assert point["bucket_start"] <= score
            assert score < point["bucket_end"] or (index == 9 and score == 1.0)
        assert sum(0.6 >= edge for edge in edges[1:]) == 5

    def test_empty_data_returns_no_buckets_and_no_unscored_rows(self):
        [metric] = _format([])["metrics"]

        assert metric["series"] == [{"name": "total", "data": []}]
        assert metric["unscored_count"] == 0

    def test_all_unscored_rows_are_counted_without_buckets(self):
        rows = [{"bucket_index": -1, "score_min": None, "score_max": None, "value": 3}]
        [metric] = _format(rows)["metrics"]

        assert metric["series"][0]["data"] == []
        assert metric["unscored_count"] == 3

    def test_scored_and_unscored_rows_add_up_and_keep_exactness_metadata(self):
        exact = {
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        payload = _format(_rows((-1, 1), (0, 1), (9, 1)), **exact)
        [metric] = payload["metrics"]

        points = metric["series"][0]["data"]
        assert sum(point["value"] for point in points) + metric["unscored_count"] == 3
        assert {key: metric[key] for key in exact} == exact
        assert exact_payload_is_complete({**payload, **exact})


class TestDistributionQueryParity:
    def test_distribution_reads_the_same_population_as_the_count_series(self):
        series_sql, series_params = _build()
        distribution_sql, distribution_params = _build("distribution")

        population = series_sql[
            series_sql.index("\nFROM ") : series_sql.rindex("\nGROUP BY ")
        ]
        assert "e.source" in population
        assert "mapContains(attrs_bool" in population
        assert population in distribution_sql
        assert distribution_params == series_params
        assert "count() AS dist_rows" in distribution_sql
        assert "GROUP BY dist_score" in distribution_sql
        # One scan of the eval rows: bounds come from a window, not a re-read.
        assert distribution_sql.count("FROM usage_apicalllog AS usage_main_scan") == 1

    def test_count_series_has_no_distribution_wrapper(self):
        assert "dist_score" not in _build()[0]

    @pytest.mark.parametrize(
        "metric_overrides",
        [
            {"aggregation": "avg"},
            {"output_type": "CHOICE"},
            {"output_type": "PASS_FAIL"},
        ],
    )
    def test_builder_rejects_non_numeric_or_non_count_metrics(self, metric_overrides):
        with pytest.raises(InvalidMetricCombinationError):
            _build("distribution", **metric_overrides)


class TestDistributionValidation:
    _METRIC = {
        "name": _TEMPLATE_ID,
        "type": "eval_metric",
        "output_type": "SCORE",
        "aggregation": "count",
    }
    _QUERY = {
        "query_mode": "distribution",
        "time_range": {"preset": "7D"},
        "metrics": [_METRIC],
    }

    def test_one_counted_numeric_trace_eval_is_accepted(self):
        serializer = DashboardQuerySerializer(data=self._QUERY)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["query_mode"] == "distribution"

    def test_saved_widgets_and_preview_accept_a_distribution_chart(self):
        widget = {
            "name": "Scores",
            "position": 0,
            "width": 6,
            "height": 4,
            "query_config": self._QUERY,
            "chart_config": {"chart_type": "distribution"},
        }
        saved = DashboardWidgetSerializer(data=widget)
        assert saved.is_valid(), saved.errors
        assert saved.validated_data["query_config"]["query_mode"] == "distribution"
        assert saved.validated_data["chart_config"]["chart_type"] == "distribution"

        time_series = {k: v for k, v in self._QUERY.items() if k != "query_mode"}
        unchanged = DashboardWidgetSerializer(
            data={
                **widget,
                "query_config": time_series,
                "chart_config": {"chart_type": "column"},
            }
        )
        assert unchanged.is_valid(), unchanged.errors

        preview = DashboardPreviewQuerySerializer(data={"query_config": self._QUERY})
        assert preview.is_valid(), preview.errors
        assert preview.validated_data["query_config"]["query_mode"] == "distribution"

    def test_saved_widgets_still_validate_the_distribution_query(self):
        averaged = {**self._METRIC, "aggregation": "avg"}
        widget = {
            "name": "Scores",
            "position": 0,
            "width": 6,
            "height": 4,
            "query_config": {**self._QUERY, "metrics": [averaged]},
            "chart_config": {"chart_type": "distribution"},
        }
        refused = DashboardWidgetSerializer(data=widget)

        assert not refused.is_valid()
        assert "query_mode" in str(refused.errors["query_config"])

    def test_omitted_mode_adds_no_key_to_the_validated_config(self):
        data = dict(self._QUERY)
        del data["query_mode"]
        serializer = DashboardQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        assert "query_mode" not in serializer.validated_data

    @pytest.mark.parametrize(
        "change",
        [
            {"metrics": [_METRIC, {**_METRIC, "name": str(uuid.uuid4())}]},
            {"metrics": [{**_METRIC, "aggregation": "avg"}]},
            {"metrics": [{**_METRIC, "output_type": "CHOICE"}]},
            {"metrics": [{**_METRIC, "source": "datasets"}]},
            {"metrics": [{"name": "latency", "type": "system_metric"}]},
            {"breakdowns": [{"name": "model", "type": "system_metric"}]},
        ],
    )
    def test_other_shapes_are_rejected(self, change):
        serializer = DashboardQuerySerializer(data={**self._QUERY, **change})

        assert not serializer.is_valid()
        assert "query_mode" in serializer.errors
