"""Eval score distribution mode of the dashboard query endpoint."""

import uuid

import pytest

from tracer.models.dashboard import DashboardWidget
from tracer.serializers.dashboard import (
    DISTRIBUTION_CHART_NEEDS_QUERY,
    DashboardPreviewQuerySerializer,
    DashboardQuerySerializer,
    DashboardWidgetSerializer,
)
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
)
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
    builder = DashboardQueryBuilder(_config(query_mode, **metric_overrides))
    # The public endpoint reads latest span state; build the same statement.
    builder._latest_state_spans_required = True
    return builder.build_metric_query(builder.metrics[0])


def _rows(*counts, low=0.0, high=1.0):
    return [
        {"bucket_index": index, "score_min": low, "score_max": high, "value": value}
        for index, value in counts
    ]


def _format(rows, **metric_info):
    builder = DashboardQueryBuilder(_config("distribution"))
    info = {"id": "quality", "name": "Quality", **metric_info}
    return builder.format_distribution_results([(info, rows)])


class TestDistributionQueryParity:
    def test_distribution_reads_the_same_population_as_the_count_series(self):
        series_sql, series_params = _build()
        distribution_sql, distribution_params = _build("distribution")

        population = series_sql[
            series_sql.index("\nFROM ") + 1 : series_sql.rindex("\nGROUP BY ")
        ]
        assert "e.source IN {v_5:Array(String)}" in population
        # The filter on the trace's root span.
        assert "FROM spans" in population and "is_final" in series_params.values()
        # One read of the eval rows: bounds come from a window, not a re-read.
        assert distribution_sql.count(population) == 1
        assert distribution_sql.count("FROM pg_usage_apicalllog") == series_sql.count(
            "FROM pg_usage_apicalllog"
        )
        # Only the series caps its result rows.
        assert distribution_params == {
            name: value for name, value in series_params.items() if name != "result_rows"
        }

    def test_count_series_has_no_distribution_wrapper(self):
        assert "bucket_index" not in _build()[0]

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

    def test_a_distribution_chart_needs_a_distribution_query(self):
        time_series = {k: v for k, v in self._QUERY.items() if k != "query_mode"}
        refused = DashboardWidgetSerializer(
            data={
                "name": "Scores",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": time_series,
                "chart_config": {"chart_type": "distribution"},
            }
        )

        assert not refused.is_valid()
        assert refused.errors["chart_config"] == [DISTRIBUTION_CHART_NEEDS_QUERY]

    def test_a_partial_update_is_checked_against_the_stored_widget(self):
        time_series = {k: v for k, v in self._QUERY.items() if k != "query_mode"}
        stored = DashboardWidget(
            name="Scores",
            query_config=time_series,
            chart_config={"chart_type": "column"},
        )
        distribution_chart = {"chart_config": {"chart_type": "distribution"}}

        refused = DashboardWidgetSerializer(
            stored, data=distribution_chart, partial=True
        )
        assert not refused.is_valid()
        assert refused.errors["chart_config"] == [DISTRIBUTION_CHART_NEEDS_QUERY]

        stored.query_config = self._QUERY
        accepted = DashboardWidgetSerializer(
            stored, data=distribution_chart, partial=True
        )
        assert accepted.is_valid(), accepted.errors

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


