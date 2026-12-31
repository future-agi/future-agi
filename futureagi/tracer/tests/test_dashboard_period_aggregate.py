"""Whole-window ``aggregate_value`` per dashboard series.

A Metric card or pie slice shows one number per series. For distinct counts,
averages and percentiles that number cannot be derived from bucket values, so
the trace query adds one row per series over the whole window and the formatter
publishes it.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.conf import settings

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    DashboardQueryBuilder,
    rank_and_cap_series,
)
from tracer.services.trajectdb.query_builders.why_events import to_ns
from tracer.tests._tdb_seed import seed_spans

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
    builder = DashboardQueryBuilder(config)
    builder._latest_state_spans_required = True
    builder.include_period_aggregate = period
    return builder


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


    # Two days of one spike: the average of the days is not that of the window.
    VALUES = ((DAYS[0], (1, 1, 1)), (DAYS[1], (9,)))

    def _read(self, config, metric, **attributes):
        """``{(day, series): value}`` and ``{series: value of the window}``."""
        project = str(uuid4())
        seed_spans(
            {
                "id": uuid4().hex[:16],
                "project_id": project,
                "trace_id": str(uuid4()),
                "observation_type": "llm",
                "start_time": day,
                "end_time": day + timedelta(milliseconds=value),
                "span_attributes": {"latency_ms": value, **attributes},
            }
            for day, values in self.VALUES
            for value in values
        )
        sql, params = _builder({**config, "project_ids": [project]}).build_metric_query(
            metric
        )
        days, window = {}, {}
        for row in get_trajectdb_client().query(sql, params).as_dicts():
            series = row["breakdown_value"]
            if row["is_period_aggregate"]:
                window[series] = row["value"]
            else:
                days[row["time_bucket"], series] = row["value"]
        return days, window

    @pytest.mark.integration
    @pytest.mark.parametrize("aggregation,whole", [("avg", 3.0), ("max", 9.0)])
    def test_custom_attribute_adds_the_value_of_the_window(self, aggregation, whole):
        metric = _custom_attr(aggregation)
        days, window = self._read(
            _config([metric], [MEASUREMENT_BREAKDOWN]), metric, measurement="a"
        )
        assert days == {(to_ns(DAYS[0]), "a"): 1.0, (to_ns(DAYS[1]), "a"): 9.0}
        assert window == {"a": whole}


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

    @pytest.mark.integration
    def test_each_group_gets_its_window_value_within_the_row_bound(self):
        payload = self._payload()
        on = _builder(payload)
        off = _builder(payload, period=False)
        # One extra (period) bucket per group-by series, Other included.
        assert on.group_by_row_bound() == off.group_by_row_bound() + (self.LIMIT + 1)
        _, params = on.build_metric_query(payload["metrics"][0])
        assert on.group_by_row_bound() in params.values()

        days, window = TestPeriodAggregateSql()._read(
            payload, payload["metrics"][0], **{"customer.tier": "gold"}
        )
        assert days == {
            (to_ns(DAYS[0]), "value:gold"): 1.0,
            (to_ns(DAYS[1]), "value:gold"): 9.0,
        }
        assert window == {"value:gold": 3.0}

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


