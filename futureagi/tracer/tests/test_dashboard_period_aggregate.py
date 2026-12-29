"""Whole-window ``aggregate_value`` per dashboard series.

A Metric card or pie slice shows one number per series. For distinct counts,
averages and percentiles that number cannot be derived from bucket values, so
the trace query adds a whole-window grouping set and the formatter publishes it.

Synthetic rows only; the ClickHouse-backed proof lives in
``integration/test_dashboard_period_aggregate_ch.py``.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings

from tracer.services.clickhouse.query_builders.dashboard import (
    DashboardQueryBuilder,
    rank_and_cap_series,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "44444444-4444-4444-8444-444444444444"
DAYS = [datetime(2026, 8, day, tzinfo=UTC) for day in (1, 2, 3)]
EVAL_TEMPLATE = "66666666-6666-4666-8666-666666666666"
ANNOTATION_LABEL = "77777777-7777-4777-8777-777777777777"


def _config(metrics, breakdowns=None, **extra):
    return {
        "project_ids": [PROJECT],
        "organization_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-08-01T00:00:00Z",
            "custom_end": "2026-08-04T00:00:00Z",
        },
        "metrics": metrics,
        "filters": [],
        "breakdowns": breakdowns or [],
        **extra,
    }


TRACE_COUNT = {
    "id": "trace_count",
    "name": "trace_count",
    "type": "system_metric",
    "source": "traces",
    "aggregation": "count_distinct",
}


def _custom_attr(aggregation):
    return {
        "id": f"latency_ms_{aggregation}",
        "name": "latency_ms",
        "type": "custom_attribute",
        "source": "traces",
        "attribute_key": "latency_ms",
        "attribute_type": "number",
        "aggregation": aggregation,
    }


MEASUREMENT_BREAKDOWN = {
    "type": "custom_attribute",
    "name": "measurement",
    "source": "traces",
    "attribute_type": "string",
}


def _builder(config, *, period=True):
    builder = DashboardQueryBuilderV2(config)
    builder._latest_state_spans_required = True
    builder.include_period_aggregate = period
    return builder


def _compact(sql):
    return " ".join(sql.split())


def _format(rows, *, metric=TRACE_COUNT, breakdowns=None, project_names=None):
    info = {
        "id": metric["id"],
        "name": metric["name"],
        "aggregation": metric["aggregation"],
    }
    return DashboardQueryBuilder(_config([metric], breakdowns)).format_results(
        [(info, rows)], project_name_map=project_names
    )["metrics"][0]


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------


class TestPeriodAggregateSql:
    def test_flag_off_keeps_the_plain_bucket_statement(self):
        sql, _ = _builder(_config([TRACE_COUNT]), period=False).build_metric_query(
            TRACE_COUNT
        )
        assert "GROUPING(time_bucket)" not in sql
        assert "is_period_aggregate" not in sql
        assert "optimize_aggregation_in_order = 1" in sql

    def test_system_metric_adds_the_window_grouping_set(self):
        sql, _ = _builder(_config([TRACE_COUNT])).build_metric_query(TRACE_COUNT)
        compact = _compact(sql)
        assert "GROUPING(time_bucket) AS is_period_aggregate" in compact
        assert "GROUP BY GROUPING SETS ((time_bucket), ())" in compact
        assert "optimize_aggregation_in_order = 0" in compact

    def test_breakdown_window_set_keeps_the_breakdown(self):
        config = _config([TRACE_COUNT], [{"name": "model", "type": "system_metric"}])
        sql, _ = _builder(config).build_metric_query(TRACE_COUNT)
        assert (
            "GROUP BY GROUPING SETS ((time_bucket, breakdown_value), "
            "(breakdown_value))" in _compact(sql)
        )

    def test_custom_attribute_adds_the_window_grouping_set(self):
        metric = _custom_attr("p95")
        config = _config([metric], [MEASUREMENT_BREAKDOWN])
        sql, _ = _builder(config).build_metric_query(metric)
        compact = _compact(sql)
        assert "GROUPING(time_bucket) AS is_period_aggregate" in compact
        assert (
            "GROUP BY GROUPING SETS ((time_bucket, breakdown_value), "
            "(breakdown_value))" in compact
        )

    @pytest.mark.parametrize(
        "output_type,aggregation",
        [("SCORE", "avg"), ("PASS_FAIL", "pass_rate")],
    )
    def test_eval_metric_keeps_the_bucket_fallback(
        self, monkeypatch, output_type, aggregation
    ):
        # Evals are elected once per bucket, so a window set over them would
        # count a trace re-evaluated in two buckets twice.
        # Template metadata lives in PostgreSQL, not in this SQL-only check.
        monkeypatch.setattr(
            DashboardQueryBuilderV2,
            "_resolve_eval_template_identity",
            lambda self, metric, fallback: fallback,
        )
        metric = {
            "id": f"quality_{aggregation}",
            "name": EVAL_TEMPLATE,
            "config_id": EVAL_TEMPLATE,
            "type": "eval_metric",
            "output_type": output_type,
            "aggregation": aggregation,
        }
        sql, _ = _builder(_config([metric])).build_metric_query(metric)
        compact = _compact(sql)
        assert "is_period_aggregate" not in sql
        assert "GROUPING(time_bucket)" not in sql
        # The visible-trace election keeps its own GROUPING SETS; only the
        # outer statement must stay a plain per-bucket GROUP BY.
        assert "GROUPING SETS ((time_bucket" not in compact
        assert "GROUP BY time_bucket ORDER BY time_bucket" in compact
        assert "optimize_aggregation_in_order = 1" in sql

    def test_annotation_metric_adds_the_window_grouping_set(self):
        metric = {
            "id": "rating",
            "name": ANNOTATION_LABEL,
            "label_id": ANNOTATION_LABEL,
            "type": "annotation_metric",
            "output_type": "star",
            "aggregation": "avg",
        }
        sql, _ = _builder(_config([metric])).build_metric_query(metric)
        compact = _compact(sql)
        assert "GROUPING(time_bucket) AS is_period_aggregate" in compact
        assert "GROUP BY GROUPING SETS ((time_bucket), ())" in compact

        plain, _ = _builder(_config([metric]), period=False).build_metric_query(metric)
        assert "is_period_aggregate" not in plain
        assert "GROUPING(time_bucket)" not in plain

    def test_grouped_metrics_keep_one_scan_and_their_breakdown(self):
        metrics = [_custom_attr(agg) for agg in ("avg", "p25", "p50")]
        builder = _builder(_config(metrics, [MEASUREMENT_BREAKDOWN]))
        prepared = tuple(
            (metric, *builder.build_metric_query(metric)) for metric in metrics
        )

        groups = builder.group_prepared_metric_queries(prepared)

        assert len(groups) == 1
        _indices, plan = groups[0]
        assert plan is not None
        assert plan.has_breakdown is True
        compact = _compact(plan.sql)
        assert "is_period_aggregate" in compact
        assert "quantilesExact(0.25, 0.5)" in compact
        assert "GROUP BY GROUPING SETS" in compact

    def test_grouped_metrics_without_breakdown_are_not_a_breakdown(self):
        metrics = [_custom_attr(agg) for agg in ("avg", "max")]
        builder = _builder(_config(metrics))
        prepared = tuple(
            (metric, *builder.build_metric_query(metric)) for metric in metrics
        )

        ((_indices, plan),) = builder.group_prepared_metric_queries(prepared)

        assert plan is not None
        assert plan.has_breakdown is False

    def test_group_results_carry_the_period_flag(self):
        metrics = [_custom_attr(agg) for agg in ("avg", "max")]
        builder = _builder(_config(metrics, [MEASUREMENT_BREAKDOWN]))
        prepared = tuple(
            (metric, *builder.build_metric_query(metric)) for metric in metrics
        )
        ((_indices, plan),) = builder.group_prepared_metric_queries(prepared)
        rows = [
            {
                "time_bucket": DAYS[0],
                "is_period_aggregate": 0,
                "breakdown_value": "a",
                "dashboard_metric_value_0": 1.0,
                "dashboard_metric_value_1": 2.0,
            },
            {
                "time_bucket": datetime(1970, 1, 1, tzinfo=UTC),
                "is_period_aggregate": 1,
                "breakdown_value": "a",
                "dashboard_metric_value_0": 5.0,
                "dashboard_metric_value_1": 9.0,
            },
        ]

        _complete, results = builder.metric_group_results(plan, rows)

        for _info, metric_rows in results:
            assert [row["is_period_aggregate"] for row in metric_rows] == [0, 1]
            assert all(row["breakdown_value"] == "a" for row in metric_rows)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _bucket_rows(values, breakdown=None):
    rows = []
    for day, value in zip(DAYS, values, strict=True):
        row = {"time_bucket": day, "value": value, "is_period_aggregate": 0}
        if breakdown is not None:
            row["breakdown_value"] = breakdown
        rows.append(row)
    return rows


def _period_row(value, breakdown=None):
    row = {
        "time_bucket": datetime(1970, 1, 1, tzinfo=UTC),
        "value": value,
        "is_period_aggregate": 1,
    }
    if breakdown is not None:
        row["breakdown_value"] = breakdown
    return row


class TestFormatPeriodAggregate:
    def test_window_value_is_published_and_buckets_stay_unchanged(self):
        metric = _format([*_bucket_rows([2, 2, 2]), _period_row(6)])

        (series,) = metric["series"]
        assert series["aggregate_value"] == 6
        # The period row never becomes a bucket.
        plain = _format(_bucket_rows([2, 2, 2]))
        assert series["data"] == plain["series"][0]["data"]
        assert [p["value"] for p in series["data"]][:3] == [2, 2, 2]
        assert metric["series_total"] == 1

    def test_no_period_row_means_no_key(self):
        metric = _format(
            [{"time_bucket": day, "value": 2} for day in DAYS],
        )
        assert "aggregate_value" not in metric["series"][0]

    def test_each_breakdown_series_gets_its_own_window_value(self):
        breakdowns = [{"name": "model", "type": "system_metric"}]
        rows = [
            *_bucket_rows([1, 1, 1], "gpt"),
            _period_row(2, "gpt"),
            *_bucket_rows([4, None, 4], "claude"),
            _period_row(5, "claude"),
        ]

        metric = _format(rows, breakdowns=breakdowns)

        by_name = {s["name"]: s for s in metric["series"]}
        assert by_name["gpt"]["aggregate_value"] == 2
        assert by_name["claude"]["aggregate_value"] == 5
        plain = _format(_bucket_rows([1, 1, 1]))
        assert all(
            len(s["data"]) == len(plain["series"][0]["data"]) for s in metric["series"]
        )

    def test_non_finite_window_value_is_null(self):
        metric = _format(
            [*_bucket_rows([None, None, None]), _period_row(float("nan"))],
            metric={**TRACE_COUNT, "aggregation": "avg"},
        )
        assert metric["series"][0]["aggregate_value"] is None

    def test_float_window_value_is_rounded_like_buckets(self):
        metric = _format(
            [*_bucket_rows([1.0, 2.0, 3.0]), _period_row(2.123456789)],
            metric={**TRACE_COUNT, "aggregation": "avg"},
        )
        assert metric["series"][0]["aggregate_value"] == 2.123457

    def test_two_projects_with_one_name_keep_the_fallback(self):
        breakdowns = [{"name": "project", "type": "system_metric"}]
        rows = [
            *_bucket_rows([1, 1, 1], PROJECT),
            _period_row(3, PROJECT),
            *_bucket_rows([2, 2, 2], OTHER_PROJECT),
            _period_row(4, OTHER_PROJECT),
        ]

        metric = _format(
            rows,
            breakdowns=breakdowns,
            project_names={PROJECT: "Same", OTHER_PROJECT: "Same"},
        )

        (series,) = metric["series"]
        assert series["name"] == "Same"
        assert "aggregate_value" not in series

    @pytest.mark.parametrize("aggregation", ["sum", "count"])
    def test_additive_window_value_matches_the_bucket_sum(self, aggregation):
        buckets = [3, 4, 5]
        metric = _format(
            [*_bucket_rows(buckets), _period_row(sum(buckets))],
            metric={**TRACE_COUNT, "aggregation": aggregation},
        )
        series = metric["series"][0]
        assert series["aggregate_value"] == sum(
            point["value"] for point in series["data"] if point["value"] is not None
        )


class TestRankByWindowValue:
    def test_higher_window_value_survives_the_cap(self):
        series = {
            "single": {"d1": 99},
            "spread": {"d1": 50, "d2": 50},
        }
        ranked, _ = rank_and_cap_series(
            series, period_values={"single": 99, "spread": 50}
        )
        assert list(ranked) == ["single", "spread"]

    def test_distinct_count_ranks_by_window_not_summed_buckets(self):
        ceiling = settings.DASHBOARD_BREAKDOWN_MAX_SERIES
        series = {f"filler{i}": {"d1": 10} for i in range(ceiling)}
        # Same users daily: summed buckets 15, window distinct 5.
        series["repeat"] = {"d1": 5, "d2": 5, "d3": 5}
        # New users daily: summed buckets 12, window distinct 12.
        series["fresh"] = {"d1": 4, "d2": 4, "d3": 4}
        period = dict.fromkeys(series, 10)
        period.update({"repeat": 5, "fresh": 12})

        ranked, total = rank_and_cap_series(series, period_values=period)

        assert total == ceiling + 2
        assert next(iter(ranked)) == "fresh"
        assert "repeat" not in ranked

    def test_without_period_values_ranks_by_summed_buckets(self):
        ranked, _ = rank_and_cap_series(
            {"single": {"d1": 99}, "spread": {"d1": 60, "d2": 60}}
        )
        assert list(ranked) == ["spread", "single"]


# ---------------------------------------------------------------------------
# View gate
# ---------------------------------------------------------------------------


def _run_trace_query(query_config, fetch_side_effect):
    workspace = SimpleNamespace(
        id=query_config["workspace_id"],
        organization_id=query_config["organization_id"],
    )
    query_config = dict(query_config)
    query_config.pop("organization_id")
    query_config.pop("workspace_id")
    project_queryset = MagicMock()
    project_queryset.filter.return_value = project_queryset
    project_queryset.count.return_value = 1
    project_queryset.values_list.return_value = []
    fetch_rows = MagicMock(side_effect=fetch_side_effect)

    from tracer.views.dashboard import DashboardWidgetViewSet

    with (
        patch(
            "tracer.views.dashboard._materialize_dashboard_query_scope",
            side_effect=lambda config, *_args, **_kwargs: config,
        ),
        patch(
            "tracer.views.dashboard._bind_dashboard_annotation_completeness",
            side_effect=lambda config, *_args, **_kwargs: config,
        ),
        patch(
            "tracer.views.dashboard._read_dashboard_rollup_fast_path",
            return_value=None,
        ),
        patch(
            "tracer.views.dashboard._project_queryset_for_dashboard_scope",
            return_value=project_queryset,
        ),
        patch(
            "tracer.views.dashboard.Project.objects.filter",
            return_value=project_queryset,
        ),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=MagicMock(),
        ),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", fetch_rows),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config, workspace, _exact_worker=True
        )
    return response, fetch_rows


class TestTraceOnlyViewPublishesWindowValue:
    def test_trace_only_query_returns_aggregate_value(self):
        def fetch(*, sql, params, **_kwargs):
            assert "GROUPING(time_bucket) AS is_period_aggregate" in sql
            return [*_bucket_rows([2, 2, 2]), _period_row(6)]

        response, fetch_rows = _run_trace_query(_config([TRACE_COUNT]), fetch)

        assert response.status_code == 200
        fetch_rows.assert_called_once()
        (series,) = response.data["result"]["metrics"][0]["series"]
        assert series["aggregate_value"] == 6
        assert [point["value"] for point in series["data"]][:3] == [2, 2, 2]
        assert all(point["value"] is None for point in series["data"][3:])


class TestGroupByPeriodAggregate:
    """Group-by widgets are trace-only, so the view turns the flag on for them."""

    LIMIT = 2

    def _payload(self):
        from tracer.serializers.dashboard import DashboardQuerySerializer

        serializer = DashboardQuerySerializer(
            data={
                "project_ids": [PROJECT],
                "time_range": {
                    "custom_start": "2026-08-01T00:00:00Z",
                    "custom_end": "2026-08-04T00:00:00Z",
                },
                "granularity": "day",
                "metrics": [
                    {
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
                "group_by": {
                    "type": "attribute",
                    "key": "customer.tier",
                    "limit": self.LIMIT,
                },
            }
        )
        assert serializer.is_valid(), serializer.errors
        return {
            **serializer.validated_data,
            "organization_id": "22222222-2222-4222-8222-222222222222",
            "workspace_id": "33333333-3333-4333-8333-333333333333",
        }

    def test_sql_and_row_bound_include_the_period_row(self):
        payload = self._payload()
        on = _builder(payload)
        off = _builder(payload, period=False)

        sql, params = on.build_metric_query(payload["metrics"][0])

        compact = _compact(sql)
        assert "GROUPING(time_bucket) AS is_period_aggregate" in compact
        assert (
            "GROUP BY GROUPING SETS ((time_bucket, breakdown_value), "
            "(breakdown_value))" in compact
        )
        # One extra (period) bucket per group-by series, Other included.
        assert on._group_by_row_bound() == off._group_by_row_bound() + (self.LIMIT + 1)
        assert params["group_by_max_rows"] == on._group_by_row_bound()

    def test_each_labelled_series_gets_its_window_value(self):
        payload = self._payload()
        metric = payload["metrics"][0]
        buckets = [
            *_bucket_rows([1, 1, 1], "value:gold"),
            *_bucket_rows([2, 2, 2], "value:other"),
            *_bucket_rows([3, 3, 3], "other"),
        ]
        periods = [
            _period_row(2, "value:gold"),
            _period_row(5, "value:other"),
            _period_row(7, "other"),
        ]

        formatted = _builder(payload).format_results([(metric, [*buckets, *periods])])
        plain = _builder(payload, period=False).format_results([(metric, buckets)])

        series = formatted["metrics"][0]["series"]
        by_name = {s["name"]: s["aggregate_value"] for s in series}
        assert by_name == {"gold": 2, "other (value)": 5, "other": 7}
        assert [(s["name"], s["data"]) for s in series] == [
            (s["name"], s["data"]) for s in plain["metrics"][0]["series"]
        ]

    def test_series_come_out_ranked_with_other_last(self):
        # SQL sends rows ORDER BY time_bucket, breakdown_value: 'other' first,
        # then the values by name. "late" is missing from the first bucket.
        payload = self._payload()
        metric = payload["metrics"][0]
        buckets = [
            *_bucket_rows([9, 9, 9], "other"),
            *_bucket_rows([2, 2, 2], "value:alpha"),
            *_bucket_rows([1, 1, 1], "value:beta"),
            *_bucket_rows([None, 5, None], "value:late"),
        ]
        periods = [
            _period_row(9, "other"),
            _period_row(2, "value:alpha"),
            _period_row(1, "value:beta"),
            _period_row(5, "value:late"),
        ]

        windowed = _builder(payload).format_results([(metric, [*buckets, *periods])])
        plain = _builder(payload, period=False).format_results([(metric, buckets)])

        # Window value ranks when present; summed buckets otherwise.
        assert [s["name"] for s in windowed["metrics"][0]["series"]] == [
            "late",
            "alpha",
            "beta",
            "other",
        ]
        assert [s["name"] for s in plain["metrics"][0]["series"]] == [
            "alpha",
            "late",
            "beta",
            "other",
        ]


DATASET_ROW_COUNT = {
    "id": "row_count",
    "name": "row_count",
    "type": "system_metric",
    "source": "datasets",
    "aggregation": "count",
}

EVAL_SCORE = {
    "id": "quality",
    "name": "55555555-5555-4555-8555-555555555555",
    "type": "eval_metric",
    "output_type": "SCORE",
    "aggregation": "count",
}


class TestOtherWidgetsKeepTheBucketFallback:
    """Mixed-source and distribution reads publish no window value (scope pin)."""

    @pytest.mark.parametrize(
        "query_config",
        [
            pytest.param(_config([TRACE_COUNT, DATASET_ROW_COUNT]), id="mixed"),
            pytest.param(
                _config([EVAL_SCORE], query_mode="distribution"), id="distribution"
            ),
        ],
    )
    def test_flag_off_and_no_aggregate_value(self, query_config):
        from tracer.views.dashboard import DashboardViewSet

        original_prepare = DashboardViewSet._prepare_metric_queries
        trace_flags = []

        def prepare(builder):
            if isinstance(builder, DashboardQueryBuilderV2):
                trace_flags.append(builder.include_period_aggregate)
            return original_prepare(builder)

        def fetch(*, sql, params, **_kwargs):
            # Other GROUPING SETS (the project scan CTE) are not the window row.
            assert "is_period_aggregate" not in sql
            assert "GROUPING(time_bucket)" not in sql
            if query_config.get("query_mode") == "distribution":
                return []
            return [{"time_bucket": day, "value": 2} for day in DAYS]

        with patch.object(
            DashboardViewSet, "_prepare_metric_queries", side_effect=prepare
        ):
            response, fetch_rows = _run_trace_query(query_config, fetch)

        assert trace_flags == [False]
        fetch_rows.assert_called_once()
        for metric in response.data["result"]["metrics"]:
            for series in metric.get("series", []):
                assert "aggregate_value" not in series
